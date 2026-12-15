"""Findings 4 and 10: a failed entity task / dropped chunk is alerted and never counted done."""

import asyncio
import json
from unittest.mock import patch

import pytest

from src.extraction import batch_parallel as bp
from src.grok_client import BatchModeCollecting, GrokTruncationError
from src.utils import chunked_extract as ce
from src.utils.grok_models import GrokModelUnavailable


def _ok(n=1):
    return {"count": n, "links": {}}


def _run_extract_all(tmp_path, results, write_ok=True):
    ev = tmp_path / "c1-event.json"
    pf = tmp_path / "c1-parsed.json"
    ev.write_text(json.dumps({"Event": {"Sub-events": []}}))
    pf.write_text(json.dumps({"book": "b"}))

    async def fake(*a, **k):
        return results.pop(0)

    names = [
        "extract_dates_batch_async",
        "extract_places_batch_async",
        "extract_people_groups_batch_async",
        "extract_people_batch_async",
    ]
    ctx = [patch.object(bp, n, fake) for n in names]
    ctx.append(patch.object(bp, "write_json_with_lock", return_value=write_ok))
    for c in ctx:
        c.start()
    try:
        with patch.object(bp, "observe_error") as oe:
            try:
                out = asyncio.run(bp.extract_all_async(ev, pf, None, tmp_path, {}))
            except BaseException as e:  # noqa: BLE001
                return e, oe
            return out, oe
    finally:
        for c in ctx:
            c.stop()


def test_entity_exception_alerts_and_fails_chapter(tmp_path):
    out, oe = _run_extract_all(tmp_path, [_ok(), RuntimeError("boom"), _ok(), _ok()])
    assert isinstance(out, bp.EntityTasksFailed)
    call = oe.call_args_list[0]
    assert call.args[:2] == ("phase2", "entity_failed")
    assert call.kwargs["entity"] == "places"
    assert call.kwargs["error"] == "RuntimeError"
    assert call.kwargs["note"]


def test_failed_entity_chapter_is_not_counted_processed():
    results = {"processed": 0, "failed": 0, "chapters": []}
    tasks = [("book", "c1", None)]
    with patch.object(bp, "observe_error"):
        bp._process_batch_results(tasks, [bp.EntityTasksFailed("x")], results)
    assert results["processed"] == 0 and results["failed"] == 1


def test_refused_event_write_is_failure(tmp_path):
    out, oe = _run_extract_all(tmp_path, [_ok(), _ok(), _ok(), _ok()], write_ok=False)
    assert isinstance(out, bp.EntityTasksFailed)
    assert oe.call_args_list[0].args[:2] == ("phase2", "event_write_refused")


def test_all_ok_returns_counts(tmp_path):
    out, oe = _run_extract_all(tmp_path, [_ok(1), _ok(2), _ok(3), _ok(4)])
    assert out == {"dates": 1, "places": 2, "groups": 3, "people": 4}
    oe.assert_not_called()


def test_run_stop_still_propagates(tmp_path):
    out, _ = _run_extract_all(
        tmp_path, [_ok(), GrokModelUnavailable("gone"), RuntimeError("x"), _ok()]
    )
    assert isinstance(out, GrokModelUnavailable)


# ---- chunk halving ----------------------------------------------------------------------------


def test_size_one_truncation_is_dropped_alerted_and_counted():
    def fn(chunk):
        raise GrokTruncationError("t")

    with patch.object(ce, "observe_warn_counted") as oe:
        res = ce.extract_with_chunk_halving([["a", "b"]], fn, "casualties")
    assert res == {} and res.dropped == 2
    assert oe.call_args.args[:2] == ("chunk", "item_dropped")
    assert oe.call_args.kwargs["entity"] == "casualties"
    assert oe.call_args.kwargs["size"] == 1
    assert oe.call_args.kwargs["note"]


def test_other_exception_is_dropped_alerted_and_counted():
    def fn(chunk):
        if chunk == ["bad"]:
            raise ValueError("x")
        return {chunk[0]: 1}

    with patch.object(ce, "observe_warn_counted") as oe:
        res = ce.extract_with_chunk_halving([["ok"], ["bad"]], fn, "logistics")
    assert res == {"ok": 1} and res.dropped == 1
    assert oe.call_args.args[:2] == ("chunk", "skipped")
    with patch.object(ce, "observe_error") as err, pytest.raises(ce.ChunksDropped):
        ce.raise_if_dropped(res, "logistics", "f")
    assert err.call_args.args[:2] == ("chunk", "event_chunks_dropped")
    assert err.call_args.kwargs["dropped"] == 1 and err.call_args.kwargs["note"]


def test_nothing_dropped_no_alert_no_raise():
    with (
        patch.object(ce, "observe_error") as oe,
        patch.object(ce, "observe_warn_counted") as ow,
    ):
        res = ce.extract_with_chunk_halving([["a"]], lambda c: {c[0]: 1}, "x")
        assert res == {"a": 1} and res.dropped == 0
        ce.raise_if_dropped(res, "x", "f")
    oe.assert_not_called()
    ow.assert_not_called()
    ce.raise_if_dropped(res, "x", "f")
    ce.raise_if_dropped({}, "x", "f")  # a plain dict never raises


def test_collecting_still_propagates_after_all_chunks_asked():
    asked = []

    def fn(chunk):
        asked.append(chunk)
        raise BatchModeCollecting()

    with pytest.raises(BatchModeCollecting):
        ce.extract_with_chunk_halving([["a"], ["b"]], fn, "x")
    assert len(asked) == 2


def test_carry_dropped_keeps_count():
    src = ce.ChunkResults()
    src.dropped = 3
    assert ce.carry_dropped(src, {"k": 1}).dropped == 3
    assert ce.carry_dropped({}, {"k": 1}).dropped == 0


# ---- callers do not stamp processed when something was dropped -------------------------------


@pytest.mark.parametrize("entity", ["casualties", "logistics"])
@pytest.mark.parametrize("dropped", [0, 2])
def test_caller_stamps_only_when_nothing_dropped(tmp_path, entity, dropped):
    import logging

    import phase2_extract as p2

    found = ce.ChunkResults()
    found.dropped = dropped
    event_file = tmp_path / "c1-event.json"
    event_file.write_text(
        json.dumps({"Event": {"EventID": "E", "Sub-events": []}, "Chapter": "c"})
    )
    (tmp_path / entity).mkdir()
    cfg = {entity: {"enabled": True}}
    target = (
        "_batch_extract_casualties"
        if entity == "casualties"
        else "_batch_extract_logistics"
    )
    mod = f"src.extraction.{entity}"
    runner = getattr(p2, f"_extract_{entity}")
    with (
        patch(f"{mod}.{target}", return_value=found),
        patch("src.extraction.windows.window_event_for", return_value=None),
        patch.object(p2, "_observe_optional_error"),
        patch.object(p2, "_observe_optional_ok"),
    ):
        runner(event_file, object(), tmp_path, cfg, logging.getLogger("t"))
    assert p2._is_processed(tmp_path, entity, event_file.name) is (dropped == 0)


# ---- review fixes -------------------------------------------------------------------------------


def test_cancelled_entity_task_fails_chapter(tmp_path):
    out, oe = _run_extract_all(
        tmp_path, [_ok(), asyncio.CancelledError(), _ok(), _ok()]
    )
    assert isinstance(out, bp.EntityTasksFailed)
    call = oe.call_args_list[0]
    assert call.args[:2] == ("phase2", "entity_failed")
    assert call.kwargs["error"] == "CancelledError"


def test_none_result_fails_chapter(tmp_path):
    out, _ = _run_extract_all(tmp_path, [_ok(), None, _ok(), _ok()])
    assert isinstance(out, bp.EntityTasksFailed)


def test_collecting_result_is_not_a_failure(tmp_path):
    out, oe = _run_extract_all(tmp_path, [_ok(), BatchModeCollecting(), _ok(), _ok()])
    assert not isinstance(out, BaseException)
    oe.assert_not_called()


def test_many_dropped_chunks_one_error_per_event_and_counted_warns():
    from src.utils import observe as ob

    ob.reset_counted_warnings()

    def fn(chunk):
        raise ValueError("outage")

    with (
        patch.object(ce, "observe_error") as err,
        patch.object(ob, "observe_warn") as warn,
    ):
        res = ce.extract_with_chunk_halving([[str(i)] for i in range(60)], fn, "x")
        assert res.dropped == 60
        err.assert_not_called()  # per-chunk lines are not errors
        assert warn.call_count == 3  # count 1, 25, 50
        with pytest.raises(ce.ChunksDropped):
            ce.raise_if_dropped(res, "x", "c1-event.json")
    assert err.call_count == 1
    assert err.call_args.kwargs["dropped"] == 60
    ob.reset_counted_warnings()


@pytest.mark.parametrize(
    "start,dropped,expected",
    [(None, 2, None), ({}, 2, 2), ({"calls": 1}, 3, 3), ({"calls": 5}, 2, 5)],
)
def test_weather_count_dropped(start, dropped, expected):
    from src.extraction import weather_central as wc

    found = ce.ChunkResults()
    found.dropped = dropped
    failures = None if start is None else dict(start)
    wc._count_dropped(found, failures)
    assert failures == (None if expected is None else {"calls": expected})


def test_weather_count_dropped_nothing_dropped_leaves_count():
    from src.extraction import weather_central as wc

    failures = {"calls": 1}
    wc._count_dropped(ce.ChunkResults(), failures)
    assert failures == {"calls": 1}
    wc._count_dropped({}, failures)
    assert failures == {"calls": 1}

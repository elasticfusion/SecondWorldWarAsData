"""Backlog batch A (G1): batch answers reach the cache of the book that asked, a results envelope
problem does not cause a paid live retry of everything, vision/structured requests are paid once,
and a retrieved batch whose answers did not map is never marked retrieved."""

import os
import threading
import time
import types
from unittest import mock

import pytest
from pydantic import BaseModel

import src.grok_client as gc
from src.utils import batch_api as ba
from src.utils.batch_api import BatchCollector, BatchRequest, BatchResult

pytestmark = pytest.mark.usefixtures("no_cache_table")


@pytest.fixture(autouse=True)
def _no_book():
    token = gc.current_book.set(None)
    yield
    gc.current_book.reset(token)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GROK_API_KEY", "test-not-a-key")
    monkeypatch.delenv("GROK_CACHE_DISABLED", raising=False)
    monkeypatch.setenv("BATCH_STATS", "0")
    c = gc.GrokClient(tmp_path / "c", batch_mode=True)
    c.cache_dir = tmp_path / "c"
    return c


def _br(rid, content, finish="stop"):
    return BatchResult(request_id=rid, content=content, finish_reason=finish)


# --- batch_api (1653) -----------------------------------------------------------------------------


def test_content_filter_is_not_an_ok_answer():
    br = _br("a", '{"x": 1}', "content_filter")
    assert not br.ok and br.status == "error"
    assert _br("a", '{"x": 1}', "stop").ok


def test_a_nan_retry_after_falls_back_to_the_backoff():
    resp = types.SimpleNamespace(headers={"Retry-After": "nan"})
    assert ba._xai_wait(resp, 1) == 8.0


def test_a_bad_env_limit_alerts_and_uses_the_default(monkeypatch, tmp_path):
    monkeypatch.setenv("BATCH_MAX_REQUESTS", "lots")
    coll = BatchCollector()
    coll.add(BatchRequest("k", [{"role": "user", "content": "p"}], "m", 0.1, "events"))
    with mock.patch.object(ba, "observe") as obs:
        assert coll.write_jsonl(tmp_path / "b.jsonl") == 1
    assert any(c.args[1] == "env_invalid" for c in obs.call_args_list)


def test_the_byte_cap_leaves_no_partial_file(monkeypatch, tmp_path):
    monkeypatch.setenv("BATCH_MAX_BYTES", "300")
    coll = BatchCollector()
    for i in range(10):
        coll.add(
            BatchRequest(
                f"k{i}", [{"role": "user", "content": "p" * 80}], "m", 0.1, "e"
            )
        )
    path = tmp_path / "b.jsonl"
    with mock.patch("src.utils.observe.observe_error"):
        with pytest.raises(ba.BatchSubmissionError):
            coll.write_jsonl(path)
    assert not path.exists() and not list(tmp_path.glob("*.tmp"))


def _page(results, token=None):
    resp = mock.Mock()
    resp.json.return_value = {"results": results, "pagination_token": token}
    return resp


def test_a_repeated_pagination_token_stops_the_paging():
    item = {
        "batch_request_id": "a",
        "batch_result": {
            "response": {
                "chat_get_completion": {
                    "choices": [{"message": {"content": "x"}, "finish_reason": "stop"}]
                }
            }
        },
    }
    with (
        mock.patch.object(ba, "xai_request", return_value=_page([item], "same")) as req,
        mock.patch.object(ba, "observe_error") as err,
    ):
        out = ba.retrieve_results_ordered("k", "b1")
    assert req.call_count == 2 and len(out) == 2
    assert err.call_args.args[:2] == ("batch", "pagination_loop")


def test_a_null_response_and_a_dict_error_do_not_raise():
    items = [
        {"batch_request_id": "a", "batch_result": {"response": None}},
        {"batch_request_id": "b", "batch_result": {"error": {"code": 7}}},
        {"batch_request_id": "c", "batch_result": None},
    ]
    with mock.patch.object(ba, "xai_request", return_value=_page(items)):
        out = ba.retrieve_results_ordered("k", "b1")
    assert [r.request_id for r in out] == ["a", "b", "c"]
    assert "7" in out[1].error and all(not r.ok for r in out)


# --- 340: the answer lands in the asking book's cache ----------------------------------------------


def _fake_batch(monkeypatch, results_for):
    from src.utils import credit_gate

    monkeypatch.setattr(credit_gate, "reserve", lambda *a, **k: True)
    monkeypatch.setattr(credit_gate, "release", lambda *a, **k: None)
    return [
        mock.patch("src.utils.batch_api.submit_batch", return_value="batch_t"),
        mock.patch("src.utils.batch_api.poll_batch", return_value={"state": {}}),
        mock.patch(
            "src.utils.batch_api.retrieve_results_ordered", side_effect=results_for
        ),
        mock.patch("src.grok_client._save_metrics"),
        mock.patch("src.utils.job_queue.mark_retrieved_in_task"),
    ]


def test_a_request_records_its_book_and_the_answer_is_cached_there(client, monkeypatch):
    with gc.book_scope("BookA"):
        with pytest.raises(gc.BatchModeCollecting):
            client.extract_json("P", cache_type="events")
    (req,) = client._batch_collector.requests
    assert req.book == "BookA"
    patches = _fake_batch(
        monkeypatch, lambda *a: [_br(req.request_id, '{"dates": [1]}')]
    )
    for p in patches:
        p.start()
    try:
        client.submit_batch()  # outside the book's scope
    finally:
        mock.patch.stopall()
    with gc.book_scope("BookA"):
        assert client._get_cache("events")[req.request_id] == '{"dates": [1]}'
    assert req.request_id not in client._get_cache("events")  # not in the global cache


def test_a_live_retry_is_cached_in_the_requests_book(client):
    req = BatchRequest(
        "k1", [{"role": "user", "content": "p"}], "m", 0.1, "events", "B"
    )
    with mock.patch.object(
        client,
        "_call_api",
        return_value={"choices": [{"message": {"content": '{"a": 1}'}}]},
    ):
        client._answer_live(req, "k1")
    with gc.book_scope("B"):
        assert client._get_cache("events")["k1"] == '{"a": 1}'
    assert "k1" not in client._get_cache("events")


def test_phase3_submits_each_round_in_the_books_scope(tmp_path, monkeypatch):
    import phase3_enrich_data as P
    from src.utils import batch_rounds, round_approval

    monkeypatch.delenv("BATCH_ROUND_START", raising=False)
    monkeypatch.setenv("BOOK_NAME", "BookZ")
    monkeypatch.setattr(batch_rounds, "publish_alert", lambda s, m: None)
    monkeypatch.setattr(round_approval, "approved_extra", lambda phase, scope: 0)
    seen = []

    class Grok:
        batch_mode = True
        _batch_collector = BatchCollector()

        def fire_batch(self, batch_name, on_fired=None):
            seen.append(gc.current_book.get())
            self._batch_collector = BatchCollector()
            if on_fired is not None:
                on_fired("b1")
            return ["b1"]

    g = Grok()
    g._batch_collector.add(
        BatchRequest("k", [{"role": "user", "content": "k"}], "m", 0.1, "p")
    )
    monkeypatch.setattr(P, "_run_enrichment_steps", lambda *a: 0)
    monkeypatch.setattr(P, "wait_for_fired", lambda ids, minutes: [])
    from src.utils import job_queue

    monkeypatch.setattr(job_queue, "update_job_status", lambda *a, **k: None)
    P._run_batch_rounds(types.SimpleNamespace(output_dir=tmp_path), {}, g, {}, 1, 0)
    assert seen == ["BookZ"]


# --- 1217: a results envelope problem ------------------------------------------------------------


def test_a_short_results_list_is_fetched_once_more_before_anything_is_retried(client):
    full = [_br("a", "{}"), _br("b", "{}")]
    with mock.patch(
        "src.utils.batch_api.retrieve_results_ordered", side_effect=[full[:1], full]
    ) as r:
        assert client._retrieve_complete("b1", 2) == full
    assert r.call_count == 2


def test_forced_live_retries_are_capped_and_alerted(client):
    ids = [f"k{i}" for i in range(gc.FORCED_RETRY_CAP + 7)]
    by_id = {
        i: BatchRequest(i, [{"role": "user", "content": i}], "m", 0.1, "e") for i in ids
    }
    metrics = ba.BatchMetrics(batch_id="b1")
    with (
        mock.patch.object(client, "_answer_live", return_value="x") as live,
        mock.patch.object(gc, "observe_error") as err,
    ):
        client._retry_failed_batch(ids, by_id, metrics, len(ids), force=True)
    assert live.call_count == gc.FORCED_RETRY_CAP
    assert err.call_args.args[:2] == ("batch", "forced_retry_capped")
    assert err.call_args.kwargs["left_for_next_round"] == 7


# --- 1538: kinds without an echo need the batch's ids ---------------------------------------------


def test_unbound_kinds_need_id_alignment():
    has_unechoed_kind = ba.has_unechoed_kind
    assert has_unechoed_kind([("a", "translation")])
    assert has_unechoed_kind([("a", "events"), ("b", "language_detect")])
    assert not has_unechoed_kind([("a", "events"), ("b", "license_check")])


# --- 1218: vision ------------------------------------------------------------------------------


PNG = "iVBORw0KGgo" + "A" * 40


def _vision_reply(content='{"ok": true}'):
    return {"choices": [{"message": {"content": content}}]}


def test_the_vision_key_is_unchanged_so_stored_captions_still_hit(client):
    # the system prompt stays OUT of the key (constant per kind): stored answers keep hitting
    client.batch_mode = False
    with mock.patch.object(client, "_call_api", return_value=_vision_reply()) as api:
        client.extract_json_with_image_base64("p", PNG, system_prompt="one")
        client.extract_json_with_image_base64("p", PNG, system_prompt="one")
    assert api.call_count == 1


def test_identical_concurrent_vision_requests_are_paid_once(client):
    client.batch_mode = False

    def slow(*a, **k):
        time.sleep(0.3)
        return _vision_reply()

    with mock.patch.object(client, "_call_api", side_effect=slow) as api:
        out = []
        ts = [
            threading.Thread(
                target=lambda: out.append(
                    client.extract_json_with_image_base64("p", PNG)
                )
            )
            for _ in range(4)
        ]
        [t.start() for t in ts]
        [t.join() for t in ts]
    assert api.call_count == 1 and out == [{"ok": True}] * 4


# --- 1219: extract_structured ------------------------------------------------------------------


class Out(BaseModel):
    n: int


def test_extract_structured_consumes_the_batch_answer(client):
    key = client.cache_key_for("P", None, "places")
    client._get_cache("places")[key] = '{"n": 3}'
    assert client.extract_structured("P", Out, cache_type="places").n == 3
    assert not client._batch_collector.requests  # nothing queued: the answer was read


def test_extract_structured_queues_under_the_key_the_batch_fills(client):
    with pytest.raises(gc.BatchModeCollecting):
        client.extract_structured("P", Out, cache_type="places")
    (req,) = client._batch_collector.requests
    assert req.request_id == client.cache_key_for("P", None, "places")


def test_an_invalid_structured_answer_is_evicted_once_without_an_alert(client):
    # the first invalid answer is a re-ask (see tests/test_review_followups_*.py for the cap)
    key = client.cache_key_for("P", None, "places")
    client._get_cache("places")[key] = '{"n": "not a number"}'
    with mock.patch.object(gc, "observe_error") as err:
        with pytest.raises(Exception):
            client.extract_structured("P", Out, cache_type="places")
    assert not err.called
    assert key not in client._get_cache("places")


# --- 1539: unproven answers are counted and escalate ------------------------------------------------


def test_unproven_answers_warn_once_per_kind_and_escalate(client, monkeypatch):
    monkeypatch.setattr(gc, "IDENTITY_UNPROVEN_ERROR_AT", 4)
    with (
        mock.patch.object(gc, "observe_warn") as warn,
        mock.patch.object(gc, "observe_error") as err,
    ):
        for _ in range(4):
            client._observe_identity("missing", "events", "r", retried=True)
    assert warn.call_count == 1
    assert err.call_args.args[:2] == ("grok", "identity_missing_repeated")


# --- 1698 --------------------------------------------------------------------------------------


def test_a_short_response_evicts_the_key_it_was_stored_under(client):
    cache = client._get_cache("events")
    cache["stable"] = "{"
    with pytest.raises(gc.GrokAPIError):
        client._handle_short_response_error("{", "bad", "events", "P", 0.1, "stable")
    assert "stable" not in cache


def test_concurrent_counter_bumps_are_not_lost(client):
    def bump():
        for _ in range(2000):
            client._bump("_json_clean")

    ts = [threading.Thread(target=bump) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert client._json_clean == 8000


def test_a_scalar_conflict_between_merged_objects_is_reported(client):
    with mock.patch.object(gc, "observe_warn_counted") as warn:
        merged = client._merge_object_list([{"a": 1, "l": [1]}, {"a": 2, "l": [2]}])
    assert merged == {"a": 1, "l": [1, 2]}
    assert warn.call_args.args[:2] == ("grok", "merge_scalar_conflict")


# --- 335: a retrieved batch whose answers did not map -------------------------------------------------


@pytest.fixture
def ep(monkeypatch):
    os.environ.setdefault("S3_BUCKET", "test-bucket")
    import ecs_entrypoint

    return ecs_entrypoint


def test_a_count_mismatch_is_alerted_and_raises(ep):
    mapped = ba.MappedResults(failed_ids=["a", "b"], count_mismatch=True)
    with mock.patch.object(ep, "observe_error") as err:
        with pytest.raises(ep.BatchAnswersNotMapped):
            ep._check_batch_answers("b1", [("a", "e"), ("b", "e")], mapped, 0)
    assert err.call_args.args[:2] == ("batch", "answers_not_cached")


def test_no_submitted_ids_and_nothing_stored_raise(ep):
    with mock.patch.object(ep, "observe_error"):
        with pytest.raises(ep.BatchAnswersNotMapped):
            ep._check_batch_answers("b1", [], ba.MappedResults(), 0)
        with pytest.raises(ep.BatchAnswersNotMapped):
            ep._check_batch_answers("b1", [("a", "e")], ba.MappedResults(), 0)


def test_partly_cached_answers_alert_but_let_the_resume_ask_the_rest(ep):
    with mock.patch.object(ep, "observe_error") as err:
        ep._check_batch_answers(
            "b1", [("a", "e"), ("b", "e")], ba.MappedResults(failed_ids=["b"]), 1
        )
    assert err.call_args.args[:2] == ("batch", "answers_partly_cached")


def test_all_cached_is_silent(ep):
    with mock.patch.object(ep, "observe_error") as err:
        ep._check_batch_answers("b1", [("a", "e")], ba.MappedResults(), 1)
    err.assert_not_called()


def test_a_phase3_resume_is_not_started_when_the_answers_did_not_map(ep, monkeypatch):
    import src.utils.job_queue as jq

    status = []
    monkeypatch.setattr(jq, "update_job_status", lambda b, s: status.append((b, s)))
    monkeypatch.setattr(ep, "_download_s3_prefix", lambda *a: None)
    monkeypatch.setattr(ep, "_s3_client", lambda: None)
    monkeypatch.setattr(
        ep,
        "_cache_batch_answers",
        mock.Mock(side_effect=ep.BatchAnswersNotMapped("x")),
    )
    begin = mock.Mock()
    monkeypatch.setattr(ep, "_begin_phase3_resume", begin)
    assert ep._load_retrieved_answers("phase3_enrich_data.py", "b1") is False
    assert status == [("b1", "failed")]  # never "retrieved"
    begin.assert_not_called()


def test_the_retrieve_mapper_still_returns_just_the_answers(ep):
    sub = [("id-a", "events")]
    out = ep._map_batch_results_by_index(sub, [_br("id-a", '{"x": 1}')], "b")
    assert out == {"events": {"id-a": '{"x": 1}'}}
    assert isinstance(
        ep._map_batch_results(sub, [_br("id-a", "{}")], "b"), ba.MappedResults
    )

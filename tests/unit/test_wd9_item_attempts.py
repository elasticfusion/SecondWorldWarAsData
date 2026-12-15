"""WD9: bounded retries for "deferred, never dropped" items (src/utils/item_attempts) and each use;
plus the defensive read of openserp_searched_at."""

import json
import logging
import os
from unittest import mock
from unittest.mock import patch

import pytest

from src.utils import item_attempts as ia

_REAL_LIMIT = ia.max_failed_runs


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    """A new run per test, limit 3, no S3 (the conftest gives each test a private local backend)."""
    monkeypatch.setenv(ia.RUN_ID_ENV, ia.new_run_id())
    ia.reset_run_state()
    monkeypatch.setattr(ia, "max_failed_runs", lambda config=None: 3)
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (None, ""))
    yield
    ia.reset_run_state()


def _new_run():
    """A new run: a new run id (what ecs_entrypoint does per phase run)."""
    os.environ[ia.RUN_ID_ENV] = ia.new_run_id()
    ia.reset_run_state()


def _fail_runs(kind, key, n, reason="boom"):
    count = 0
    for _ in range(n):
        _new_run()
        count = ia.record_failure(kind, key, reason)
    return count


# ---- the mechanism ----------------------------------------------------------------------------


def test_counts_failed_runs_and_holds_at_the_limit():
    with patch.object(ia, "observe_error") as err:
        counts = []
        for _ in range(3):
            _new_run()
            counts.append(ia.record_failure("k", "item", "boom"))
            assert ia.is_held("k", "item") is (len(counts) == 3)
        assert counts == [1, 2, 3]
        assert err.call_count == 1


def test_limit_comes_from_item_attempts_config():
    assert ia.DEFAULT_MAX_FAILED_RUNS == 3
    assert _REAL_LIMIT({"item_attempts": {"max_failed_runs": 5}}) == 5
    assert _REAL_LIMIT({"item_attempts": {"max_failed_runs": "x"}}) == 3
    assert _REAL_LIMIT({"item_attempts": {"max_failed_runs": 0}}) == 3
    assert _REAL_LIMIT({}) == 3


def test_once_per_run_retries_inside_a_run_do_not_count():
    with patch.object(ia, "observe_error") as err:
        for _ in range(10):
            assert ia.record_failure("k", "i", "x") == 1
        assert not ia.is_held("k", "i")
        err.assert_not_called()


def test_held_alert_is_actionable_and_sent_once():
    with patch.object(ia, "observe_error") as err:
        _fail_runs("k", "i", 3)
        _fail_runs("k", "i", 2)  # held already: no second alert, no more counting
    assert err.call_count == 1
    assert err.call_args.args[:2] == ("item_attempts", "held_for_review")
    note = err.call_args.kwargs["note"]
    assert "release k" in note and "NOT asked again" in note


def test_success_clears_the_count():
    with patch.object(ia, "observe_error"):
        _fail_runs("k", "i", 2)
        ia.record_success("k", "i")
        assert _fail_runs("k", "i", 1) == 1
        assert not ia.is_held("k", "i")


def test_success_does_not_free_a_held_item_release_does():
    with patch.object(ia, "observe_error"):
        _fail_runs("k", "i", 3)
        ia.record_success("k", "i")
        assert ia.is_held("k", "i")
        ia.release("k", "i")
    assert not ia.is_held("k", "i")
    with patch.object(ia, "observe_error") as err:
        assert _fail_runs("k", "i", 1) == 1
        err.assert_not_called()


def test_kinds_and_keys_are_independent():
    with patch.object(ia, "observe_error"):
        _fail_runs("a", "i", 3)
    assert ia.is_held("a", "i")
    assert not ia.is_held("b", "i")
    assert not ia.is_held("a", "other")


def test_durable_through_the_backend_stub(monkeypatch):
    """The state is only in the shared backend: a fresh process (run state reset) sees it."""
    from src.utils import search_cache

    store = {}

    class Stub:
        def get(self, key):
            return store.get(key)

        def put(self, key, value, ttl_days=30):
            store[key] = value

    monkeypatch.setattr(search_cache, "_get_backend", lambda: Stub())
    with patch.object(ia, "observe_error"):
        _fail_runs("k", "i", 3)
    (key,) = store
    assert key == ia.cache_key("k", "i") and key.startswith("attempts#k#")
    rec = json.loads(store[key])
    assert rec["kind"] == "k" and rec["key"] == "i" and rec["reason"] == "boom"
    assert rec["count"] == 3 and rec["held"] and rec["first_at"] and rec["last_at"]
    assert ia.is_held("k", "i")


def test_needs_review_marker_written_when_a_bucket_exists(monkeypatch):
    s3 = mock.Mock()
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (s3, "bkt"))
    with patch.object(ia, "observe_error"):
        _fail_runs("k", "i", 3)
    kw = s3.put_object.call_args.kwargs
    assert kw["Bucket"] == "bkt" and kw["Key"].startswith("needs-review/held-items/k-")
    assert json.loads(kw["Body"])["disposition"] == "needs-review-held-item"
    ia.release("k", "i")
    assert s3.delete_object.call_args.kwargs["Key"] == kw["Key"]


def test_marker_failure_is_a_counted_warning_not_a_crash(monkeypatch):
    s3 = mock.Mock()
    s3.put_object.side_effect = RuntimeError("denied")
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (s3, "bkt"))
    with (
        patch.object(ia, "observe_error"),
        patch.object(ia, "observe_warn_counted") as warn,
    ):
        _fail_runs("k", "i", 3)
    assert ia.is_held("k", "i")
    assert warn.call_args.args[:2] == ("item_attempts", "marker_not_written")
    assert warn.call_args.kwargs["note"]


def test_cli_release(capsys):
    with patch.object(ia, "observe_error"):
        _fail_runs("k", "i", 3)
    assert ia._main(["release", "k", "i"]) == 0
    assert not ia.is_held("k", "i")
    assert ia._main(["bad"]) == 2


# ---- translation ------------------------------------------------------------------------------


def test_translation_rejected_chunk_is_held_then_not_asked(monkeypatch):
    from src.ingestion import translation as tr

    monkeypatch.setenv("BOOK_NAME", "bk")
    asked = []

    def rejected(chunk, *a, **k):
        asked.append(chunk)
        raise tr.TranslationRejected("refusal")

    monkeypatch.setattr(tr, "_translate_chunk", rejected)
    with patch.object(ia, "observe_error") as err:
        for _ in range(3):
            _new_run()
            with pytest.raises(tr.TranslationRejected):
                tr._translate_tracked("Guten Tag", "German", None, "s", True)
        assert len(asked) == 3 and err.call_count == 1
        _new_run()
        with pytest.raises(tr.TranslationRejected, match="held for review"):
            tr._translate_tracked("Guten Tag", "German", None, "s", True)
    assert len(asked) == 3  # no Grok call while held
    key = tr._chunk_attempt_key("Guten Tag")
    assert key.startswith("bk/")
    ia.release("translation", key)
    _new_run()
    with pytest.raises(tr.TranslationRejected, match="refusal"):
        tr._translate_tracked("Guten Tag", "German", None, "s", True)
    assert len(asked) == 4


def test_translation_success_clears_and_returns(monkeypatch):
    from src.ingestion import translation as tr

    results = [tr.TranslationRejected("x"), "Good day"]

    def fn(*a, **k):
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(tr, "_translate_chunk", fn)
    with pytest.raises(tr.TranslationRejected):
        tr._translate_tracked("c", "German", None, "s", True)
    _new_run()
    assert tr._translate_tracked("c", "German", None, "s", True) == "Good day"
    key = tr._chunk_attempt_key("c")
    assert json.loads(_rec("translation", key))["count"] == 0


def _rec(kind, key):
    from src.utils import search_cache

    return search_cache._get_backend().get(ia.cache_key(kind, key))


def test_translation_outage_is_not_counted(monkeypatch):
    from src.ingestion import translation as tr
    from src.utils.grok_models import GrokUnreachable

    def outage(*a, **k):
        raise GrokUnreachable("down")

    monkeypatch.setattr(tr, "_translate_chunk", outage)
    with pytest.raises(GrokUnreachable):
        tr._translate_tracked("c", "German", None, "s", True)
    assert _rec("translation", tr._chunk_attempt_key("c")) is None


# ---- chunk drops (phase2_extract) -------------------------------------------------------------


def _drop_run(p2, tmp_path, entity, monkeypatch):
    from src.utils import chunked_extract as ce

    event_file = tmp_path / "c1-event.json"
    event_file.write_text(json.dumps({"Event": {"EventID": "E", "Sub-events": []}}))
    (tmp_path / entity).mkdir(exist_ok=True)
    mod = f"src.extraction.{entity}"
    target = (
        "_batch_extract_casualties"
        if entity == "casualties"
        else "_batch_extract_logistics"
    )
    found = ce.ChunkResults()
    found.dropped = 2
    with (
        patch(f"{mod}.{target}", return_value=found),
        patch("src.extraction.windows.window_event_for", return_value=None),
        patch.object(p2, "_observe_optional_error") as oerr,
        patch.object(p2, "_observe_optional_ok"),
    ):
        getattr(p2, f"_extract_{entity}")(
            event_file,
            object(),
            tmp_path,
            {entity: {"enabled": True}},
            logging.getLogger("t"),
        )
    return event_file, oerr


@pytest.mark.parametrize("entity", ["casualties", "logistics"])
def test_chunk_drop_held_stamps_processed_with_note(tmp_path, monkeypatch, entity):
    import phase2_extract as p2

    monkeypatch.setenv("BOOK_NAME", "bk")
    with patch.object(ia, "observe_error") as held_alert:
        for run in range(3):
            _new_run()
            event_file, oerr = _drop_run(p2, tmp_path, entity, monkeypatch)
            if run < 2:
                assert not p2._is_processed(tmp_path, entity, event_file.name)
                assert (
                    oerr.call_count == 1
                )  # below the limit: the usual per-event error
    assert p2._is_processed(tmp_path, entity, event_file.name)  # held: stamped
    assert p2._read_drop_notes(tmp_path, entity) == {
        event_file.name: "dropped, needs review"
    }
    assert held_alert.call_count == 1
    assert held_alert.call_args.kwargs["kind"] == "chunk_drop"
    # held: never re-asked even when reprocessing is forced
    _new_run()
    with patch("src.utils.config.should_reprocess", return_value=True):
        with patch(
            f"src.extraction.{entity}.extract_{'casualties' if entity == 'casualties' else 'logistics_from_event'}"
        ) as ask:
            getattr(p2, f"_extract_{entity}")(
                event_file,
                object(),
                tmp_path,
                {entity: {"enabled": True}},
                logging.getLogger("t"),
            )
    ask.assert_not_called()


def test_chunk_drop_release_unstamps_the_event(tmp_path, monkeypatch):
    import phase2_extract as p2

    monkeypatch.setenv("BOOK_NAME", "bk")
    with patch.object(ia, "observe_error"):
        for _ in range(3):
            _new_run()
            event_file, _ = _drop_run(p2, tmp_path, "casualties", monkeypatch)
    ia.release("chunk_drop", p2._drop_key(tmp_path, "casualties", event_file.name))
    assert p2._dropped_hold(tmp_path, "casualties", event_file.name) is False
    assert not p2._is_processed(tmp_path, "casualties", event_file.name)
    assert p2._read_drop_notes(tmp_path, "casualties") == {}


def test_chunk_drop_success_resets_count(tmp_path, monkeypatch):
    import phase2_extract as p2

    monkeypatch.setenv("BOOK_NAME", "bk")
    with patch.object(ia, "observe_error"):
        for _ in range(2):
            _new_run()
            event_file, _ = _drop_run(p2, tmp_path, "casualties", monkeypatch)
    p2._drop_recovered(tmp_path, "casualties", event_file.name)
    _new_run()
    with patch.object(ia, "observe_error") as err:
        _drop_run(p2, tmp_path, "casualties", monkeypatch)
        err.assert_not_called()


# ---- map verification -------------------------------------------------------------------------


def test_map_verify_unknown_is_held_then_rejected(monkeypatch):
    from src.extraction import search_external_maps as sem

    calls = []

    def unknown(url, *a, **k):
        calls.append(url)
        raise sem.VerificationUnavailable("page", "fetch failed")

    monkeypatch.setattr(sem, "_verify_map_relevance_once", unknown)
    with patch.object(ia, "observe_error") as err:
        for _ in range(2):
            _new_run()
            with pytest.raises(sem.VerificationUnavailable):
                sem._verify_map_relevance(
                    "https://gone.org/a", "t", "d", "P", None, "c", None
                )
        _new_run()  # third failed run: held, treated as rejected for this place
        assert sem._verify_map_relevance(
            "https://gone.org/a", "t", "d", "P", None, "c", None
        ) == (
            False,
            False,
            None,
            None,
            None,
        )
        assert err.call_count == 1
        # only the URL is held: another page of the same host is still verified
        _new_run()
        with pytest.raises(sem.VerificationUnavailable):
            sem._verify_map_relevance(
                "https://gone.org/b", "t", "d", "P", None, "c", None
            )
    assert calls == ["https://gone.org/a"] * 3 + ["https://gone.org/b"]
    ia.release("map_verify", "url:https://gone.org/a")
    _new_run()
    with pytest.raises(sem.VerificationUnavailable):
        sem._verify_map_relevance("https://gone.org/a", "t", "d", "P", None, "c", None)


def test_map_verify_vision_failure_is_held_per_url(monkeypatch):
    from src.extraction import search_external_maps as sem

    def unknown(url, *a, **k):
        raise sem.VerificationUnavailable("vision", "unusable answer")

    monkeypatch.setattr(sem, "_verify_map_relevance_once", unknown)
    with patch.object(ia, "observe_error"):
        for _ in range(3):
            _new_run()
            try:
                sem._verify_map_relevance(
                    "https://ok.org/a", "t", "d", "P", None, "c", None
                )
            except sem.VerificationUnavailable:
                pass
    assert ia.is_held("map_verify", "url:https://ok.org/a")
    assert not ia.is_held("map_verify", "host:ok.org")  # no host-level holds exist


def test_map_verify_answer_clears_failures(monkeypatch):
    from src.extraction import search_external_maps as sem

    answers = [sem.VerificationUnavailable("page", "x"), (True, False, "u", None, "r")]

    def once(url, *a, **k):
        a_ = answers.pop(0)
        if isinstance(a_, Exception):
            raise a_
        return a_

    monkeypatch.setattr(sem, "_verify_map_relevance_once", once)
    with pytest.raises(sem.VerificationUnavailable):
        sem._verify_map_relevance("https://h.org/a", "t", "d", "P", None, "c", None)
    _new_run()
    assert (
        sem._verify_map_relevance(map_url="https://h.org/a", map_title="t")[0] is True
    )
    assert json.loads(_rec("map_verify", "url:https://h.org/a"))["count"] == 0


# ---- OpenSERP summarize + searched_at ---------------------------------------------------------


def _summarize_env(monkeypatch, fetched):
    import src.enrichment.openserp_enrichment as oe
    from src.utils import url_fetch, url_registry

    monkeypatch.setattr(
        url_fetch,
        "fetch",
        lambda url: fetched.append(url)
        or mock.Mock(source="live", content="<p>x</p>", url=url),
    )
    monkeypatch.setattr(url_registry, "release", lambda u: None)
    return oe


def test_summarize_error_held_after_limit_and_not_fetched(monkeypatch):
    fetched = []
    oe = _summarize_env(monkeypatch, fetched)

    def boom(*a, **k):
        raise RuntimeError("grok 500")

    monkeypatch.setattr(oe, "_grok_summarize_html", boom)
    with patch.object(ia, "observe_error") as err:
        for _ in range(3):
            _new_run()
            assert (
                oe._summarize_url_page("http://a", "ctx", object())
                == oe._RETRY_SENTINEL
            )
        assert err.call_count == 1
        _new_run()
        assert oe._summarize_url_page("http://a", "ctx", object()) == oe._SKIP_SENTINEL
    assert fetched == ["http://a"] * 3  # held: no fetch, no Grok call
    ia.release("openserp_summarize", oe._summarize_key("http://a"))
    _new_run()
    assert oe._summarize_url_page("http://a", "ctx", object()) == oe._RETRY_SENTINEL
    assert len(fetched) == 4


@pytest.mark.parametrize(
    "stamp,expected",
    [
        ("abc", False),
        ("", False),
        (None, False),
        ([1], False),
        (0, False),
    ],
)
def test_recently_searched_bad_stamp_is_not_searched(stamp, expected):
    import src.enrichment.openserp_enrichment as oe

    data = {"openserp_searched": True, "openserp_searched_at": stamp}
    with patch.object(oe, "observe_warn_counted") as warn:
        assert oe._openserp_recently_searched(data) is expected
    if stamp in ("abc", [1]):
        assert warn.call_args.args[:2] == ("openserp", "searched_at_unreadable")
        assert warn.call_args.kwargs["note"]


def test_recently_searched_numeric_and_numeric_string():
    import time

    import src.enrichment.openserp_enrichment as oe

    now = time.time()
    assert oe._openserp_recently_searched(
        {"openserp_searched": True, "openserp_searched_at": now - 10}
    )
    assert oe._openserp_recently_searched(
        {"openserp_searched": True, "openserp_searched_at": str(now - 10)}
    )
    assert not oe._openserp_recently_searched(
        {"openserp_searched": True, "openserp_searched_at": now - 91 * 86400}
    )


def test_a_string_searched_at_never_crashes_the_driver():
    """The schemas still allow a string stamp (narrowing the type would be a BREAKING schema step
    that holds all work until a release upgrade), so the read must tolerate one."""
    from src.enrichment.openserp_enrichment import _openserp_recently_searched

    assert (
        _openserp_recently_searched(
            {"openserp_searched": True, "openserp_searched_at": "not a time"}
        )
        is False
    )
    import time

    fresh = {"openserp_searched": True, "openserp_searched_at": str(time.time())}
    assert _openserp_recently_searched(fresh) is True

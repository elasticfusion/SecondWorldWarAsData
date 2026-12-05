"""RD: review fixes of src/utils/item_attempts and its users (host holds, run id, storage errors,
read cost, scrubbing, hold expiry, shared host gate, discoverable marker)."""

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.utils import item_attempts as ia


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setenv(ia.RUN_ID_ENV, ia.new_run_id())
    ia.reset_run_state()
    monkeypatch.setattr(ia, "max_failed_runs", lambda config=None: 3)
    monkeypatch.setattr(ia, "hold_days", lambda config=None: 30)
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (None, ""))
    yield
    ia.reset_run_state()


def _new_run():
    os.environ[ia.RUN_ID_ENV] = ia.new_run_id()
    ia.reset_run_state()


def _raw(kind, key):
    from src.utils import search_cache

    return json.loads(search_cache._get_backend().get(ia.cache_key(kind, key)))


# 1. no host-level holds, holds expire
def test_host_outage_never_holds_other_pages_of_the_host(monkeypatch):
    from src.extraction import search_external_maps as sem

    def down(url, *a, **k):
        raise sem.VerificationUnavailable("page", "fetch failed")

    monkeypatch.setattr(sem, "_verify_map_relevance_once", down)
    with patch.object(ia, "observe_error"):
        for _ in range(4):  # more runs than the limit, every page of the host failing
            _new_run()
            for page in ("a", "b", "c"):
                try:
                    sem._verify_map_relevance(
                        f"https://loc.gov/{page}", "t", "d", "P", None, "c", None
                    )
                except sem.VerificationUnavailable:
                    pass
    assert not ia.is_held("map_verify", "host:loc.gov")
    assert sem._map_attempt_key("https://loc.gov/a") == "url:https://loc.gov/a"
    # a page that never failed is not held
    assert not ia.is_held("map_verify", "url:https://loc.gov/zzz")


def test_held_record_expires_after_hold_days(monkeypatch):
    with patch.object(ia, "observe_error"):
        for _ in range(3):
            _new_run()
            ia.record_failure("k", "i", "boom")
    assert ia.is_held("k", "i")
    old = _raw("k", "i")
    old["held_at"] = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    ia._write("k", "i", old)
    _new_run()
    assert ia.is_held("k", "i") is False
    assert _raw("k", "i")["count"] == 0  # fresh count after the expiry


def test_held_record_is_written_with_hold_days_ttl(monkeypatch):
    backend = MagicMock()
    backend.get.return_value = None
    monkeypatch.setattr("src.utils.search_cache._get_backend", lambda: backend)
    ia._write("k", "i", {"held": True})
    assert backend.put.call_args.kwargs["ttl_days"] == 30


def test_hold_days_config():
    import importlib

    mod = importlib.reload(ia)
    try:
        assert mod.hold_days({}) == 30
        assert mod.hold_days({"item_attempts": {"hold_days": 7}}) == 7
        assert mod.hold_days({"item_attempts": {"hold_days": "x"}}) == 30
        assert mod.hold_days({"item_attempts": {"hold_days": 0}}) == 30
    finally:
        importlib.reload(ia)


# 2. once per RUN ID, across processes
def test_same_run_id_counts_once_even_after_state_reset():
    ia.record_failure("k", "i", "a")
    ia.reset_run_state()  # a second process of the same run: empty memory, same run id
    assert ia.record_failure("k", "i", "b") == 1


def test_new_run_id_counts_again_in_a_long_lived_process():
    assert ia.record_failure("k", "i", "a") == 1
    os.environ[ia.RUN_ID_ENV] = ia.new_run_id()  # no reset_run_state call
    assert ia.record_failure("k", "i", "a") == 2


def test_submit_and_retrieve_tasks_of_a_book_share_the_days_run(monkeypatch):
    """A submit task and the retrieve rounds after it are ONE run (same id), so an item failing
    in each round counts once, not once per round."""
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    import ecs_entrypoint as ee

    monkeypatch.setenv("BOOK_NAME", "XChannel")
    ee._start_item_attempts_run("phase2_extract")  # the submit task
    first = os.environ[ia.RUN_ID_ENV]
    assert ia.record_failure("k", "i", "a") == 1
    ee._start_item_attempts_run("phase2_extract")  # a retrieve round, same day
    assert os.environ[ia.RUN_ID_ENV] == first
    assert ia.record_failure("k", "i", "a") == 1  # not counted again
    assert ia.run_id_for("phase2_extract", "Other") != first


def test_is_held_never_raises_on_a_storage_error(monkeypatch):
    monkeypatch.setattr(
        ia, "_read", lambda kind, key: (_ for _ in ()).throw(OSError("down"))
    )
    with patch.object(ia, "observe_warn_counted") as warn:
        assert ia.is_held("k", "i") is False
    assert warn.called


def test_credentials_in_the_reason_are_redacted():
    ia.record_failure("k", "i", "fetch failed for https://x.org/a?token=SECRET&id=1")
    rec = _raw("k", "i")
    assert "SECRET" not in rec["reason"] and "id=1" in rec["reason"]


def test_held_item_keys_carry_no_secrets():
    from src.extraction import search_external_maps as sem

    key = sem._map_attempt_key("https://x.org/m.png?utm_source=a&token=SECRET&id=1")
    assert "SECRET" not in key and "utm_source" not in key and "id=1" in key


# 3. storage errors never replace the caller's exception
def test_record_failure_storage_error_is_a_counted_warning(monkeypatch):
    monkeypatch.setattr(ia, "_write", MagicMock(side_effect=OSError("table down")))
    with patch.object(ia, "observe_warn_counted") as warn:
        assert ia.record_failure("k", "i", "boom") == 0
    assert warn.call_args.args[:2] == ("item_attempts", "storage_error")
    assert warn.call_args.kwargs["note"]


def test_original_exception_survives_a_storage_error(monkeypatch):
    from src.ingestion import translation as tr

    monkeypatch.setattr(ia, "_read", MagicMock(side_effect=OSError("down")))
    monkeypatch.setattr(ia, "is_held", lambda k, key: False)
    monkeypatch.setattr(
        tr, "_translate_chunk", MagicMock(side_effect=tr.TranslationRejected("bad"))
    )
    with patch.object(ia, "observe_warn_counted"):
        with pytest.raises(tr.TranslationRejected, match="bad"):
            tr._translate_tracked("chunk", "de", object(), "sys", False)


def test_record_success_storage_error_is_swallowed(monkeypatch):
    monkeypatch.setattr(ia, "_read", MagicMock(side_effect=OSError("down")))
    with patch.object(ia, "observe_warn_counted") as warn:
        ia.record_success("k", "i")
    assert warn.called


# 4. read cost
def test_each_item_is_read_once_per_run_and_success_writes_nothing(monkeypatch):
    backend = MagicMock()
    backend.get.return_value = None
    monkeypatch.setattr("src.utils.search_cache._get_backend", lambda: backend)
    for _ in range(5):
        assert ia.is_held("translation", "b/x") is False
        ia.record_success("translation", "b/x")
    assert backend.get.call_count == 1
    backend.put.assert_not_called()


def test_new_run_rereads_the_row(monkeypatch):
    backend = MagicMock()
    backend.get.return_value = None
    monkeypatch.setattr("src.utils.search_cache._get_backend", lambda: backend)
    ia.is_held("k", "i")
    _new_run()
    ia.is_held("k", "i")
    assert backend.get.call_count == 2


def test_map_verify_reads_once_per_candidate(monkeypatch):
    from src.extraction import search_external_maps as sem

    backend = MagicMock()
    backend.get.return_value = None
    monkeypatch.setattr("src.utils.search_cache._get_backend", lambda: backend)
    monkeypatch.setattr(
        sem, "_verify_map_relevance_once", lambda *a, **k: (True, False, "u", None, "r")
    )
    sem._verify_map_relevance("https://h.org/a", "t")
    assert backend.get.call_count == 1
    backend.put.assert_not_called()


# 5. scrubbing and caps
def test_reason_and_key_are_scrubbed_and_capped():
    nasty = "bad\nFAKE LINE\x1b[31m" + "x" * 2000
    with patch.object(ia, "observe_error") as err:
        for _ in range(3):
            _new_run()
            ia.record_failure("k", "key\nwith\rbreaks" + "y" * 500, nasty)
    rec = _raw("k", "key\nwith\rbreaks" + "y" * 500)
    assert "\n" not in rec["reason"] and "\x1b" not in rec["reason"]
    assert len(rec["reason"]) <= 500 and len(rec["key"]) <= 300
    kw = err.call_args.kwargs
    assert "\n" not in kw["item"] and len(kw["item"]) <= 300
    assert "\n" not in kw["note"] and "\x1b" not in kw["note"]
    assert len(kw["note"]) < 900


# 6. shared host gate
def test_host_gate_delegates_to_fetch_refusal(monkeypatch):
    from src.extraction import search_external_maps as sem

    seen = []
    monkeypatch.setattr(
        "src.extraction.search_external_maps.fetch_refusal",
        lambda u: seen.append(u) or "transient",
    )
    assert sem._host_gate("https://x.org/") == "transient"
    assert seen == ["https://x.org/"]
    assert (sem._GATE_OK, sem._GATE_BLOCKED, sem._GATE_TRANSIENT) == (
        "ok",
        "blocked",
        "transient",
    )


def test_host_gate_has_no_private_resolver():
    import inspect

    from src.extraction import search_external_maps as sem

    assert "getaddrinfo" not in inspect.getsource(sem._host_gate)


# 7. discoverable held state
def test_marker_carries_book_event_entity(monkeypatch):
    s3 = MagicMock()
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (s3, "bkt"))
    with patch.object(ia, "observe_error"):
        for _ in range(3):
            _new_run()
            ia.record_failure(
                "chunk_drop",
                "bookA/event_1.json/people",
                "dropped",
                details={"book": "bookA", "event": "event_1.json", "entity": "people"},
            )
    body = json.loads(s3.put_object.call_args.kwargs["Body"])
    assert body["details"] == {
        "book": "bookA",
        "event": "event_1.json",
        "entity": "people",
    }
    assert body["key"] == "bookA/event_1.json/people"
    assert body["disposition"] == "needs-review-held-item"
    assert s3.put_object.call_args.kwargs["Key"].startswith(ia.MARKER_PREFIX)


def test_phase2_chunk_drop_passes_details(tmp_path, monkeypatch):
    import phase2_extract as p2

    monkeypatch.setenv("BOOK_NAME", "bookA")
    calls = []
    monkeypatch.setattr(ia, "record_failure", lambda *a, **k: calls.append((a, k)) or 1)
    monkeypatch.setattr(ia, "is_held", lambda *a: False)
    ev = tmp_path / "event_1.json"
    with patch.object(p2, "_observe_optional_error"):
        p2._on_chunks_dropped(tmp_path, "people", ev, RuntimeError("x"), MagicMock())
    assert calls[0][1]["details"] == {
        "book": "bookA",
        "event": "event_1.json",
        "entity": "people",
    }

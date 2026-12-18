"""AV review round 4 (fix/av-scan): the per-key cap on held uploads (a once-a-day alert, a retry
ALONE after two SCAN_DEADLINE holds, quarantine of a singleton that still times out after four),
the held retry only for the drainer that held the lock, and Phase 1's partial-parse report.
"""

import json
import os
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from src.ingestion.av_scan import Verdict, scan_and_gate
from tests import test_av_review_round3 as r3
from tests.test_av_scan_integrity import Bucket

KEYS, UPLOAD, _events = r3.KEYS, r3.UPLOAD, r3._events
clock, alerts = r3.clock, r3.alerts  # the round-3 fixtures

DAY = 24 * 3600


class Fixed:
    """A scanner that answers every key with one ERROR detail (a dead task, a stale database...)."""

    def __init__(self, detail):
        self.detail = detail
        self.calls = []

    def scan(self, bucket, keys):
        self.calls.append(list(keys))
        return [av.ScanResult(k, Verdict.ERROR, detail=self.detail) for k in keys]


def alive(b, clock):
    """The scanner produced a real verdict now (``av-scan/last_verdict.json``)."""
    clock.now += 10
    b.objs[av.LAST_VERDICT_KEY] = json.dumps({"at": clock.time()}).encode()
    clock.now += 10


def hold_alive(b, clock, keys, reason, times):
    """``times`` holds of ``keys`` with a real verdict in between (so each deadline after the first
    counts against the file: the scanner was alive while it timed out)."""
    for _ in range(times):
        av.hold_for_retry(b, "b", keys, reason)
        alive(b, clock)


def _marker(b, key=UPLOAD):
    return json.loads(b.objs[av.held_marker(key)])


def _set_marker(b, key=UPLOAD, **fields):
    rec = _marker(b, key)
    rec.update(fields)
    b.objs[av.held_marker(key)] = json.dumps(rec).encode()


@pytest.fixture(autouse=True)
def _no_review(monkeypatch):
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "marker")
    monkeypatch.setattr(av, "freeze_submitter", lambda *a, **k: None)


# --- 1. the per-key cap ------------------------------------------------------------------------


def test_every_hold_keeps_first_at_and_counts_attempts(clock):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    first = _marker(b)
    assert first["attempts"] == 1 and first["first_at"] == first["at"]
    clock.now += 600
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    second = _marker(b)
    assert second["attempts"] == 2
    assert second["first_at"] == first["first_at"] and second["at"] > first["at"]


def test_a_replaced_object_starts_its_hold_history_over(clock):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    b.objs[UPLOAD] = b"other bytes"
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    assert _marker(b)["attempts"] == 1


def test_a_key_held_three_times_is_alerted_once_a_day(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    for _ in range(2):
        av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    av.take_held(b, "b")
    assert _events(alerts, "held_too_long") == []  # two holds: not yet
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    av.take_held(b, "b")
    ((_, _, kw),) = _events(alerts, "held_too_long")
    assert kw["keys"] == UPLOAD and kw["reasons"] == av.DB_STALE and kw["count"] == 1
    assert (
        "oldest_h" in kw and UPLOAD in kw["note"] and "not about the file" in kw["note"]
    )
    av.take_held(b, "b")  # the next drain, same day: quiet
    assert len(_events(alerts, "held_too_long")) == 1
    clock.now += DAY + 1  # the next day: again
    av.take_held(b, "b")
    assert len(_events(alerts, "held_too_long")) == 2


def test_a_key_held_for_a_day_is_alerted_even_after_one_hold(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.SCAN_BUDGET)
    av.take_held(b, "b")
    assert _events(alerts, "held_too_long") == []
    clock.now += DAY + 1
    av.take_held(b, "b")
    ((_, _, kw),) = _events(alerts, "held_too_long")
    assert kw["count"] == 1 and kw["oldest_h"] >= 24


def test_a_failed_day_mark_is_said_and_never_raises(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    for _ in range(3):
        av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    real = b.put_object

    def put(**kw):
        raise RuntimeError("denied")

    b.put_object = put
    assert av.take_held(b, "b") == [UPLOAD]
    b.put_object = real
    assert _events(alerts, "held_alert_mark_failed")


def test_a_scan_deadline_key_is_retried_alone_after_two_holds(clock):
    held = [
        av.HeldKey(UPLOAD, av.SCAN_DEADLINE, 1, 1),
        av.HeldKey(UPLOAD, av.SCAN_DEADLINE, 2, 2),
        av.HeldKey(UPLOAD, av.DB_STALE, 9),
        av.HeldKey(UPLOAD, av.SCAN_BUDGET, 9),
        av.HeldKey(UPLOAD, av.SCAN_NO_TIME, 9),
    ]
    assert [h.alone for h in held] == [False, True, False, False, False]


def test_the_trigger_retries_the_alone_keys_one_by_one(clock, monkeypatch):
    from lambda_handlers import trigger_handler as th

    keys = KEYS[:4]
    b = Bucket({k: b"doc" for k in keys})
    av.hold_for_retry(b, "b", keys[:2], av.DB_STALE)
    hold_alive(b, clock, keys[2:], av.SCAN_DEADLINE, 3)  # deadline_attempts 2: alone
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    handled = []
    monkeypatch.setattr(
        th, "_handle_content_topic", lambda ks, **kw: handled.append(list(ks))
    )
    th._retry_held_uploads(time.monotonic() + 100)
    assert handled == [
        [keys[2]],
        [keys[3]],
        keys[:2],
    ]  # the two alone first, then the others together


def test_the_alone_retries_stop_at_the_deadline(clock, monkeypatch):
    from lambda_handlers import trigger_handler as th

    keys = KEYS[:3]
    b = Bucket({k: b"doc" for k in keys})
    hold_alive(b, clock, keys, av.SCAN_DEADLINE, 3)
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    deadline = time.monotonic() + 100
    handled = []

    def handle(ks, **kw):
        handled.append(list(ks))
        monkeypatch.setattr(th.time, "monotonic", lambda: deadline + 1)

    monkeypatch.setattr(th, "_handle_content_topic", handle)
    th._retry_held_uploads(deadline)
    assert len(handled) == 1  # the rest waits for the next drain (markers stay)
    assert all(av.held_marker(k) in b.objs for k in keys)


def _singleton_hold(b, scanner, prior, detail=av.SCAN_DEADLINE, clock=None):
    """``prior`` holds, then the singleton scan; the scanner is alive in between (when a ``clock``
    is given), so every deadline but the very first counts against the file."""
    for _ in range(prior):
        av.hold_for_retry(b, "b", [UPLOAD], detail)
        if clock is not None:
            alive(b, clock)
    return scan_and_gate(b, "b", [UPLOAD], scanner)


def test_a_singleton_that_times_out_the_fourth_time_is_quarantined(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    out = _singleton_hold(b, Fixed(av.SCAN_DEADLINE), prior=4, clock=clock)
    assert (
        UPLOAD not in b.objs and f"quarantine/{UPLOAD}" in b.objs
    )  # moved, not deleted
    assert av.held_marker(UPLOAD) not in b.objs  # nothing retries it any more
    assert out.unscanned_keys == [UPLOAD] and out.clean_keys == []
    ((_, _, kw),) = _events(alerts, "held_quarantined")
    assert (
        kw["key"] == UPLOAD and kw["deadline_attempts"] == av.HELD_QUARANTINE_ATTEMPTS
    )


def test_a_singleton_on_its_third_deadline_is_still_held(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    out = _singleton_hold(b, Fixed(av.SCAN_DEADLINE), prior=3, clock=clock)
    assert UPLOAD in b.objs and _marker(b)["attempts"] == 4
    assert _marker(b)["deadline_attempts"] == 3
    assert out.unscanned_keys == [UPLOAD]
    assert _events(alerts, "held_quarantined") == []


@pytest.mark.parametrize("detail", [av.DB_STALE, av.BIND_UNCHECKED, av.SCAN_BUDGET])
def test_the_other_holds_alert_but_never_quarantine(clock, alerts, detail):
    b = Bucket({UPLOAD: b"doc"})
    out = _singleton_hold(b, Fixed(detail), prior=9)
    assert UPLOAD in b.objs and f"quarantine/{UPLOAD}" not in b.objs
    assert _marker(b)["attempts"] == 10 and out.quarantined_keys == []
    av.take_held(b, "b")
    assert len(_events(alerts, "held_too_long")) == 1
    assert _events(alerts, "held_quarantined") == []


def test_a_batch_that_times_out_is_never_quarantined_only_a_singleton(clock, alerts):
    keys = KEYS[:2]
    b = Bucket({k: b"doc" for k in keys})
    hold_alive(b, clock, keys, av.SCAN_DEADLINE, 9)
    scan_and_gate(b, "b", keys, Fixed(av.SCAN_DEADLINE))
    assert all(k in b.objs for k in keys)  # a batch's timeout is not the file's fault
    assert _events(alerts, "held_quarantined") == []


def test_one_poison_file_does_not_hold_the_others(clock, alerts):
    """Retried alone, the clean file is cleared and only the poison one is quarantined."""
    good, poison = KEYS[0], KEYS[1]
    b = Bucket({good: b"doc", poison: b"doc"})
    hold_alive(b, clock, [good, poison], av.SCAN_DEADLINE, 4)

    class OneBad:
        def scan(self, bucket, keys):
            return [
                (
                    av.ScanResult(k, Verdict.ERROR, detail=av.SCAN_DEADLINE)
                    if k == poison
                    else av.ScanResult(
                        k, Verdict.CLEAN, etag=av._current_etag(b, "b", k)
                    )
                )
                for k in keys
            ]

    for k in (good, poison):  # each alone, as the drain does
        scan_and_gate(b, "b", [k], OneBad())
    assert good in b.objs and av.held_marker(good) not in b.objs
    assert poison not in b.objs and f"quarantine/{poison}" in b.objs


# --- 7. a foreign held marker ------------------------------------------------------------------


def test_a_foreign_held_marker_is_alerted_once_and_deleted(clock, alerts):
    b = Bucket({"output/x/a.pdf": b"doc"})
    marker = av.held_marker("output/x/a.pdf")
    b.objs[marker] = b"{}"
    assert av.take_held(b, "b") == []
    assert (
        marker not in b.objs and "output/x/a.pdf" in b.objs
    )  # the object is untouched
    ((_, _, kw),) = _events(alerts, "held_marker_foreign")
    assert kw["marker"] == marker
    av.take_held(b, "b")
    assert len(_events(alerts, "held_marker_foreign")) == 1


# --- 2. a lost lock does not retry held keys --------------------------------------------------


def test_the_lock_flag_is_set_only_when_the_drain_held_the_lock(monkeypatch):
    b = Bucket({})
    monkeypatch.setattr(av, "_acquire_drain_lock", lambda *a: None)
    assert av.drain_unscanned(b, "b", Fixed(av.DB_STALE)).lock_held is False
    assert av.AvOutcome().lock_held is False


def test_a_drain_that_held_the_lock_flags_it(monkeypatch):
    b = Bucket({})
    out = av.drain_unscanned(b, "b", Fixed(av.DB_STALE))
    assert out.lock_held is True


# --- 6. Phase 1 reports a partial parse -------------------------------------------------------


def test_phase1_reports_a_partial_parse_when_files_were_held(monkeypatch):
    from lambda_handlers import phase1_handler as p1

    monkeypatch.setattr("src.utils.config.load_config", lambda: {})
    monkeypatch.setattr(p1, "get_aws_region", lambda c=None: "us-east-1")
    monkeypatch.setattr(p1, "_extract_s3_records", lambda e: [("b", "k")])
    monkeypatch.setattr(p1, "_safe_book_name", lambda k: "Book")
    monkeypatch.setattr("src.utils.storage.S3Storage", lambda **kw: SimpleNamespace())
    monkeypatch.setattr(p1, "_download_book", lambda *a: 2)
    monkeypatch.setattr(p1, "_run_parse", lambda *a: None)
    seen = []
    monkeypatch.setattr(
        p1, "observe_warn_counted", lambda s, e, **k: seen.append((e, k)) or 1
    )
    res = p1.handler({}, None)
    assert res["processed"] == 1 and res["held"] == 2
    assert res["partial"] == "partial parse, 2 held"
    ((event, kw),) = seen
    assert event == "partial_parse" and kw["held"] == 2 and kw["book"] == "Book"


def test_phase1_result_is_unchanged_when_nothing_was_held(monkeypatch):
    from lambda_handlers import phase1_handler as p1

    monkeypatch.setattr("src.utils.config.load_config", lambda: {})
    monkeypatch.setattr(p1, "get_aws_region", lambda c=None: "us-east-1")
    monkeypatch.setattr(p1, "_extract_s3_records", lambda e: [("b", "k")])
    monkeypatch.setattr(p1, "_safe_book_name", lambda k: "Book")
    monkeypatch.setattr("src.utils.storage.S3Storage", lambda **kw: SimpleNamespace())
    monkeypatch.setattr(p1, "_download_book", lambda *a: 0)
    monkeypatch.setattr(p1, "_run_parse", lambda *a: None)
    assert p1.handler({}, None) == {"processed": 1, "failed": 0}


def test_download_book_counts_the_refused_files(tmp_path, monkeypatch):
    from lambda_handlers import phase1_handler as p1

    class Storage:
        s3 = object()
        bucket = "b"

        def list_files(self, prefix, pattern):
            return [f"{prefix}/chapter1/a.md", f"{prefix}/chapter1/b.md"]

        def read_bytes(self, path):
            return b"x"

    monkeypatch.setattr(
        "src.ingestion.av_scan.refuse_blocked", lambda s3, bucket, keys, **k: keys[:1]
    )
    assert p1._download_book(Storage(), "Book", tmp_path) == 1

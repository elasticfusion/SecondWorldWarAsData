"""AV review round 5 (fix/av-scan): holds unrelated to a file never quarantine it (SCAN_NO_TIME,
``deadline_attempts``), no duplicate held retries (per-key claim, retry before the continue-drain,
conditional marker writes), the held_too_long alert marked only when delivered, the held retry is
never starved by a drain backlog, and a poison file is reviewed as ``av-unscannable``.
"""

import json
import os
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from src.ingestion.av_scan import EcsClamavScanner, Verdict, scan_and_gate
from tests import test_av_review_round3 as r3
from tests.test_av_review_round4 import alive, hold_alive
from tests.test_av_scan_integrity import Bucket

KEYS, UPLOAD = r3.KEYS, r3.UPLOAD
clock, alerts, _events = r3.clock, r3.alerts, r3._events
DAY = 24 * 3600


class Fixed:
    def __init__(self, detail):
        self.detail, self.calls = detail, []

    def scan(self, bucket, keys):
        self.calls.append(list(keys))
        return [av.ScanResult(k, Verdict.ERROR, detail=self.detail) for k in keys]


def _marker(b, key=UPLOAD):
    return json.loads(b.objs[av.held_marker(key)])


@pytest.fixture(autouse=True)
def _reviews(monkeypatch):
    seen = []
    monkeypatch.setattr(
        av, "reject_to_review", lambda *a, **k: seen.append((a[2], k)) or "marker"
    )
    return seen


# --- 1. holds that are not about the file never quarantine it ------------------------------------


def test_three_stale_db_holds_and_one_deadline_singleton_is_not_quarantined(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    for _ in range(3):
        av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    alive(b, clock)
    out = scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
    assert UPLOAD in b.objs and f"quarantine/{UPLOAD}" not in b.objs
    m = _marker(b)
    assert m["attempts"] == 4 and m["deadline_attempts"] == 1
    assert out.quarantined_keys == [] and _events(alerts, "held_quarantined") == []


def test_a_late_single_binary_with_no_time_is_no_time_and_not_counted(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    hold_alive(b, clock, [UPLOAD], av.SCAN_DEADLINE, 2)  # one counted real deadline
    launched = []
    # the caller's own end is 20 s away: no time for a wave
    scanner = EcsClamavScanner(
        lambda *a, **k: launched.append(1), b, "td", deadline=clock.monotonic() + 20
    )
    for _ in range(6):  # however often it is late in a batch
        out = scan_and_gate(b, "b", [UPLOAD], scanner)
    assert launched == []  # nothing launched
    m = _marker(b)
    # no time says nothing about the file: neither counter moves
    assert m["reason"] == av.SCAN_NO_TIME and m["attempts"] == 2
    assert m["deadline_attempts"] == 1  # only the real deadline counted
    assert UPLOAD in b.objs and out.quarantined_keys == []
    assert _events(alerts, "held_quarantined") == []


def test_four_full_window_singleton_deadlines_quarantine(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    for i in range(
        4
    ):  # the first deadline has no earlier hold to be alive since: not counted
        scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
        assert _marker(b)["deadline_attempts"] == i and UPLOAD in b.objs
        alive(b, clock)  # the scanner answers other files in between
    scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
    assert (
        UPLOAD not in b.objs and f"quarantine/{UPLOAD}" in b.objs
    )  # moved, never deleted
    assert av.held_marker(UPLOAD) not in b.objs
    ((_, _, kw),) = _events(alerts, "held_quarantined")
    assert kw["deadline_attempts"] == av.HELD_QUARANTINE_ATTEMPTS


def test_a_marker_without_deadline_attempts_counts_none(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    etag = Bucket.etag_of(b"doc")
    b.objs[av.held_marker(UPLOAD)] = json.dumps(
        {
            "key": UPLOAD,
            "reason": av.SCAN_DEADLINE,
            "etag": etag,
            "at": 1,
            "attempts": 9,
        }
    ).encode()
    alive(b, clock)
    scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
    assert UPLOAD in b.objs and _marker(b)["deadline_attempts"] == 1


def test_a_poll_the_caller_cut_short_is_no_time_a_full_window_is_deadline(
    clock, alerts, monkeypatch
):
    monkeypatch.setattr(av, "chunk_keys", lambda ks: [[k] for k in ks])
    s3 = r3.ResultsS3(clock)
    full = EcsClamavScanner(r3._task(s3, clock), s3, "td").scan("b", KEYS[:1])
    assert [r.detail for r in full] == [av.SCAN_DEADLINE]
    cut = EcsClamavScanner(
        r3._task(s3, clock), s3, "td", deadline=clock.now + 400
    ).scan("b", KEYS[:1])
    assert [r.detail for r in cut] == [av.SCAN_NO_TIME]


# --- 2. no duplicate held retries -----------------------------------------------------------------


def test_a_held_key_is_claimed_by_one_invocation_only(clock):
    b = Bucket({UPLOAD: b"doc"})
    assert av.claim_held_keys(b, "b", [UPLOAD]) == [UPLOAD]
    assert av.claim_held_keys(b, "b", [UPLOAD]) == []  # the second invocation skips it
    av.release_held_claims(b, "b", [UPLOAD])
    assert av.claim_held_keys(b, "b", [UPLOAD]) == [UPLOAD]  # free again


def test_a_stale_claim_of_a_crashed_invocation_is_taken_over(clock):
    b = Bucket({UPLOAD: b"doc"})
    av.claim_held_keys(b, "b", [UPLOAD])
    clock.now += av.HELD_CLAIM_TTL_S - 1
    assert av.claim_held_keys(b, "b", [UPLOAD]) == []
    clock.now += 2
    assert av.claim_held_keys(b, "b", [UPLOAD]) == [UPLOAD]
    assert av.claim_held_keys(b, "b", [UPLOAD]) == []  # and the new claim is fresh


def test_a_claim_that_cannot_be_written_skips_the_key_and_says_so(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})

    def deny(**kw):
        raise RuntimeError("denied")

    b.put_object = deny
    assert av.claim_held_keys(b, "b", [UPLOAD]) == []
    assert _events(alerts, "held_claim_failed")


def test_the_claim_is_not_a_held_marker(clock):
    b = Bucket({UPLOAD: b"doc"})
    av.claim_held_keys(b, "b", [UPLOAD])
    assert not av.held_claim(UPLOAD).startswith(av.HELD_MARKERS)
    assert av.take_held(b, "b") == []


def _th(monkeypatch, b):
    from lambda_handlers import trigger_handler as th

    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    return th


def test_two_invocations_never_retry_the_same_key(clock, monkeypatch):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    th = _th(monkeypatch, b)
    handled = []

    def handle(keys, **kw):
        handled.append(list(keys))
        if len(handled) == 1:  # the other invocation runs while the first is mid-retry
            th._retry_held_uploads(time.monotonic() + 100)

    monkeypatch.setattr(th, "_handle_content_topic", handle)
    th._retry_held_uploads(time.monotonic() + 100)
    assert handled == [[UPLOAD]]
    assert av.held_claim(UPLOAD) not in b.objs  # released afterwards


def test_the_claim_is_released_when_the_retry_fails(clock, monkeypatch):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    th = _th(monkeypatch, b)
    monkeypatch.setattr(
        th, "_handle_content_topic", lambda *a, **k: (_ for _ in ()).throw(OSError())
    )
    th._retry_held_uploads(time.monotonic() + 100)
    assert av.held_claim(UPLOAD) not in b.objs and av.held_marker(UPLOAD) in b.objs


def test_the_held_retry_runs_before_the_continue_drain_starts(monkeypatch):
    from lambda_handlers import trigger_handler as th
    from src.utils import av_totals

    calls = []
    monkeypatch.setattr(th, "_retry_held_uploads", lambda *a: calls.append("retry"))
    monkeypatch.setattr(th, "_start_av_drain", lambda why: calls.append(f"drain:{why}"))
    monkeypatch.setattr(th, "_say_drain_left", lambda *a, **k: None)
    monkeypatch.setattr(th, "_add_av_totals", lambda *a, **k: None)
    monkeypatch.setattr(av_totals, "set_last_errors", lambda *a: None)
    monkeypatch.setattr(av_totals, "alert_if_stuck", lambda *a: None)
    monkeypatch.setattr(av_totals, "remind_held", lambda *a: None)
    monkeypatch.setattr(th, "_make_av_scanner", lambda *a: None)
    out = av.AvOutcome(lock_held=True, more=True, clean_keys=["x"])
    monkeypatch.setattr("src.ingestion.av_scan.drain_unscanned", lambda *a, **k: out)
    th._run_av_drain(None)
    assert calls == ["retry", "drain:continue"]


def test_concurrent_holds_lose_no_attempt(clock):
    b = Bucket({UPLOAD: b"doc"})
    b.objs[av.LAST_VERDICT_KEY] = json.dumps({"at": 9e12}).encode()  # alive throughout
    av.hold_for_retry(b, "b", [UPLOAD], av.SCAN_DEADLINE)

    def other_invocation(key):  # wins the race between our read and our write
        b.before_put = None
        av.hold_for_retry(b, "b", [UPLOAD], av.SCAN_DEADLINE)

    b.before_put = other_invocation
    av.hold_for_retry(b, "b", [UPLOAD], av.SCAN_DEADLINE)
    m = _marker(b)
    assert (
        m["attempts"] == 3 and m["deadline_attempts"] == 2
    )  # none lost (the 1st never counts)


def test_a_hold_that_keeps_losing_the_race_is_said(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)

    def always_stale(**kw):
        raise _precondition()

    b.put_object = always_stale
    assert av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE) == 0
    assert _events(alerts, "hold_marker_failed")


def _precondition():
    from tests.test_av_scan_integrity import _client_error

    return _client_error("PreconditionFailed", "PutObject")


def test_the_day_mark_keeps_a_hold_written_meanwhile(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    for _ in range(3):
        av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)

    def hold_meanwhile(key):
        b.before_put = None
        av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)

    b.before_put = hold_meanwhile
    av.take_held(b, "b")  # alerts, then marks the day
    m = _marker(b)
    assert m["attempts"] == 4 and m["alerted"]  # the increment and the day both kept


def test_the_quarantine_of_a_key_already_gone_blocks_nothing(clock, alerts):
    b = Bucket()  # another invocation already moved it
    moved = av._quarantine(
        b, "b", UPLOAD, reason="av-unscannable: x", region="", sleep=lambda s: None
    )
    assert moved is False
    assert (
        av.blocked_marker(UPLOAD) not in b.objs
    )  # no _block_in_place on a missing key


def test_the_quarantine_of_a_present_key_that_fails_still_blocks(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    b.fail_copy_to = ("quarantine/",)
    assert not av._quarantine(
        b, "b", UPLOAD, reason="av-unscannable: x", region="", sleep=lambda s: None
    )
    assert av.blocked_marker(UPLOAD) in b.objs


# --- 3. the held_too_long day mark ---------------------------------------------------------------


def test_a_rate_limited_held_alert_is_not_marked_and_repeats(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    for _ in range(3):
        av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    alerts.deliver = False  # observe_alert says: rate-limited, not delivered
    av.take_held(b, "b")
    assert _marker(b)["alerted"] == ""
    ((_, _, kw),) = _events(alerts, "held_too_long")
    assert kw["dedup_key"] == "held_too_long"  # one alert per drain, not per key
    alerts.deliver = True
    av.take_held(b, "b")  # the next drain alerts again, and now it is marked
    assert len(_events(alerts, "held_too_long")) == 2
    assert _marker(b)["alerted"] and _marker(b)["attempts"] == 3
    av.take_held(b, "b")
    assert len(_events(alerts, "held_too_long")) == 2  # quiet for the day


# --- 4. the held retry is not starved --------------------------------------------------------------


def test_the_drain_scans_stop_before_the_time_the_held_retry_needs(monkeypatch):
    from lambda_handlers import trigger_handler as th

    assert th._AV_HELD_RESERVE_S >= av._AV_MIN_WAVE_S  # one scan wave of the held retry
    built = []
    monkeypatch.setattr(th, "_make_av_scanner", lambda d=None: built.append(d))
    monkeypatch.setattr("src.ingestion.av_scan.drain_unscanned", lambda *a, **k: None)
    monkeypatch.setattr(th, "_after_av_drain", lambda out: {})
    monkeypatch.setattr("src.utils.av_totals.alert_if_stuck", lambda *a: None)
    monkeypatch.setattr("src.utils.av_totals.remind_held", lambda *a: None)
    ctx = SimpleNamespace(get_remaining_time_in_millis=lambda: 900_000)
    end = time.monotonic() + 900
    th._run_av_drain(ctx)
    assert built[0] == pytest.approx(end - th._AV_HELD_RESERVE_S, abs=2)
    # the held retry's scanner (the gate) keeps the full Lambda end
    assert th._before(None, 300) is None


def test_a_backlog_that_used_all_the_time_still_retries_one_held_unit(
    clock, monkeypatch
):
    keys = KEYS[:3]
    b = Bucket({k: b"doc" for k in keys})
    for _ in range(2):
        av.hold_for_retry(b, "b", keys, av.SCAN_DEADLINE)  # each retried alone
    th = _th(monkeypatch, b)
    handled = []
    monkeypatch.setattr(
        th, "_handle_content_topic", lambda ks, **kw: handled.append(list(ks))
    )
    th._retry_held_uploads(time.monotonic() - 50, time.monotonic() + 300)
    assert len(handled) == 1  # the drain's deadline passed: one unit, not the rest
    assert all(
        av.held_marker(k) in b.objs for k in keys
    )  # the others wait, never dropped


def test_the_held_retry_passes_the_lambda_deadline_to_the_gate(clock, monkeypatch):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    th = _th(monkeypatch, b)
    seen = []
    monkeypatch.setattr(
        th, "_handle_content_topic", lambda ks, **kw: seen.append(kw["deadline"])
    )
    th._retry_held_uploads(time.monotonic() + 5, 12345.0)
    assert seen == [12345.0]


# --- 5. a poison file is not "infected" -------------------------------------------------------------


def test_a_quarantined_poison_file_is_reviewed_as_unscannable(clock, alerts, _reviews):
    b = Bucket({UPLOAD: b"doc"})
    for _ in range(4):
        scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
        alive(b, clock)
    scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
    ((_, kw),) = _reviews
    assert kw["category"] == "av-unscannable"


def test_an_infected_file_is_still_reviewed_as_infected(clock, alerts, _reviews):
    b = Bucket({UPLOAD: b"doc"})

    class Infected:
        def scan(self, bucket, keys):
            return [
                av.ScanResult(
                    k,
                    Verdict.INFECTED,
                    signature="Eicar",
                    etag=Bucket.etag_of(b.objs[k]),
                )
                for k in keys
            ]

    scan_and_gate(b, "b", [UPLOAD], Infected())
    assert [kw["category"] for _, kw in _reviews] == ["av-infected"]


def test_the_review_category_follows_the_reason():
    assert av._review_category("av-unscannable (fail-closed): x") == "av-unscannable"
    assert av._review_category("av-infected: Eicar") == "av-infected"

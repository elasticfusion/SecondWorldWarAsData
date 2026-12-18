"""AV review round 6 (fix/av-scan): a scanner outage never quarantines files (the scan deadline counts
against a file only while the scanner is shown alive), a marker deleted under a conditional write is a
lost race, a claimed key is re-checked, no-time holds do not count, one aggregated held alert per drain,
the longest-held keys are retried first and bounded per drain, the day mark only for the bytes alerted.
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from src.ingestion.av_scan import EcsClamavScanner, scan_and_gate
from tests import test_av_review_round3 as r3
from tests.test_av_review_round4 import Fixed, alive
from tests.test_av_scan_integrity import Bucket, _client_error

KEYS, UPLOAD = r3.KEYS, r3.UPLOAD
clock, alerts, _events = r3.clock, r3.alerts, r3._events
DAY = 24 * 3600


def _marker(b, key=UPLOAD):
    return json.loads(b.objs[av.held_marker(key)])


@pytest.fixture(autouse=True)
def _reviews(monkeypatch):
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "marker")
    monkeypatch.setattr(av, "freeze_submitter", lambda *a, **k: None)


# --- C-M1: a scanner outage never quarantines ------------------------------------------------------


def test_full_window_deadlines_with_no_verdict_in_between_never_quarantine(
    clock, alerts
):
    keys = KEYS[:3]
    b = Bucket({k: b"doc" for k in keys})
    for _ in range(
        6
    ):  # six drains, every singleton times out, the scanner answers nothing
        for k in keys:
            scan_and_gate(b, "b", [k], Fixed(av.SCAN_DEADLINE))
        clock.now += 900
    assert all(k in b.objs and f"quarantine/{k}" not in b.objs for k in keys)
    assert all(_marker(b, k)["deadline_attempts"] == 0 for k in keys)
    assert all(
        _marker(b, k)["attempts"] == 6 for k in keys
    )  # still held, still retried
    assert _events(alerts, "held_quarantined") == []


def test_an_outage_after_one_verdict_counts_at_most_one_deadline(clock, alerts):
    """A verdict long ago proves nothing about now: it can only count for the first hold after it."""
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.SCAN_DEADLINE)
    alive(b, clock)  # the scanner's last verdict, then it dies
    for _ in range(8):
        scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
        clock.now += 900
    assert UPLOAD in b.objs and _marker(b)["deadline_attempts"] == 1


def test_a_scanner_that_answers_other_files_still_quarantines_the_poison_file(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    for _ in range(4):
        scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
        alive(b, clock)
    scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
    assert UPLOAD not in b.objs and f"quarantine/{UPLOAD}" in b.objs


def test_a_real_verdict_read_records_the_scanner_alive_time(clock):
    b = Bucket({UPLOAD: b"doc"})
    scanner = EcsClamavScanner(lambda *a, **k: None, b, "td")
    etag = av._current_etag(b, "b", UPLOAD)
    payload = {
        "db": {"built_at": clock.time(), "version": "1"},
        "results": {UPLOAD: {"verdict": "clean", "etag": etag}},
    }
    scanner._results([UPLOAD], payload, "av-scan/results/r.json", "b")
    assert json.loads(b.objs[av.LAST_VERDICT_KEY])["at"] == clock.time()
    assert av.scanner_alive_at(b, "b") == clock.time()


def test_a_result_without_a_real_verdict_does_not_record_it(clock):
    b = Bucket({UPLOAD: b"doc"})
    scanner = EcsClamavScanner(lambda *a, **k: None, b, "td")
    for payload in (
        {"db": {"built_at": clock.time()}, "results": {UPLOAD: {"verdict": "error"}}},
        {"db": {"built_at": clock.time()}, "results": {}},
        "not a result",
    ):
        scanner._results([UPLOAD], payload, "av-scan/results/r.json", "b")
    assert av.LAST_VERDICT_KEY not in b.objs
    assert av.scanner_alive_at(b, "b") == 0.0


def test_a_failed_verdict_write_is_said_and_never_raises(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    b.put_object = lambda **k: (_ for _ in ()).throw(
        _client_error("AccessDenied", "PutObject")
    )
    av.record_verdict_seen(b, "b", 1.0)
    ((_, e, kw),) = alerts
    assert e == "last_verdict_write_failed" and "s3:PutObject" in kw["note"]


def test_an_unreadable_verdict_time_is_said_and_counts_as_not_alive(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    b.get_object = lambda **k: (_ for _ in ()).throw(
        _client_error("AccessDenied", "GetObject")
    )
    assert av.scanner_alive_at(b, "b") == 0.0
    assert [e for _, e, _ in alerts] == ["last_verdict_read_failed"]


def test_a_silent_scanner_is_alerted_with_the_time_and_where_to_look(clock, alerts):
    keys = KEYS[:3]
    b = Bucket({k: b"doc" for k in keys})
    for k in keys:
        av.hold_for_retry(b, "b", [k], av.SCAN_DEADLINE)
    av.take_held_detailed(b, "b")
    ((_, _, kw),) = _events(alerts, "scanner_silent")
    assert kw["count"] == 3 and kw["since"].startswith("the beginning")
    assert "no scan task has returned a canary or file verdict since" in kw["note"]
    assert "ClamAV task" in kw["note"]
    assert "Fargate" in kw["note"] and "image pull" in kw["note"]
    # a verdict since the holds: the scanner is alive, no alert
    alive(b, clock)
    alerts.clear()
    av.take_held_detailed(b, "b")
    assert _events(alerts, "scanner_silent") == []


def test_the_silent_alert_names_the_last_verdict_time(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    alive(b, clock)
    av.hold_for_retry(b, "b", [UPLOAD], av.SCAN_DEADLINE)
    av.take_held_detailed(b, "b")
    ((_, _, kw),) = _events(alerts, "scanner_silent")
    assert kw["since"].endswith("UTC") and "2023-" in kw["since"]


# --- C-D1: a marker deleted between the read and the conditional put ------------------------------


@pytest.mark.parametrize("code", ["NoSuchKey", "404", "NotFound"])
def test_a_marker_deleted_under_an_if_match_put_is_a_lost_race(code):
    b = Bucket({UPLOAD: b"doc"})
    marker = "av-scan/held/x.json"
    b.objs[marker] = json.dumps({"n": 1}).encode()
    real, state = b.put_object, {"raced": False}

    def put(Bucket, Key, Body=b"", **kw):
        if kw.get("IfMatch") and not state["raced"]:
            state["raced"] = True
            b.objs.pop(Key)  # deleted between the read and the put
            raise ClientError({"Error": {"Code": code, "Message": "gone"}}, "PutObject")
        return real(Bucket=Bucket, Key=Key, Body=Body, **kw)

    b.put_object = put
    assert av._update_marker(b, "b", marker, lambda r: dict(r, n=r.get("n", 0) + 1))
    assert state["raced"] and json.loads(b.objs[marker]) == {
        "n": 1
    }  # re-read: none, so created


@pytest.mark.parametrize("code", ["AccessDenied", "500", "SlowDown"])
def test_other_errors_of_the_conditional_put_still_propagate(code):
    b = Bucket()
    b.objs["m"] = b"{}"
    b.put_object = lambda **k: (_ for _ in ()).throw(_client_error(code, "PutObject"))
    with pytest.raises(ClientError):
        av._update_marker(b, "b", "m", lambda r: {"x": 1})


@pytest.mark.parametrize(
    "code", ["PreconditionFailed", "412", "ConditionalRequestConflict"]
)
def test_the_real_precondition_shapes_are_lost_races(code):
    b = Bucket()
    b.objs["m"] = b"{}"
    real, state = b.put_object, {"n": 0}

    def put(**kw):
        state["n"] += 1
        if state["n"] == 1:
            raise ClientError(
                {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": 412}},
                "PutObject",
            )
        return real(**kw)

    b.put_object = put
    assert av._update_marker(b, "b", "m", lambda r: {"x": 1}) and state["n"] == 2


def test_a_missing_marker_created_with_if_none_match_is_not_retried_as_gone():
    """The 404 reading of an IfNoneMatch create is a real error (no ETag was matched)."""
    b = Bucket()
    b.put_object = lambda **k: (_ for _ in ()).throw(
        _client_error("NoSuchKey", "PutObject")
    )
    with pytest.raises(ClientError):
        av._update_marker(b, "b", "new", lambda r: {"x": 1})


# --- C-D2: the claimed key's marker is read again --------------------------------------------------


def _held_with_etags(b, keys):
    av.hold_for_retry(b, "b", keys, av.DB_STALE)
    return {h.key: h.marker_etag for h in av.take_held_detailed(b, "b")}


def test_a_claimed_key_whose_marker_is_unchanged_is_kept(clock):
    b = Bucket({UPLOAD: b"doc"})
    markers = _held_with_etags(b, [UPLOAD])
    assert markers[UPLOAD]
    assert av.claim_held_keys(b, "b", [UPLOAD], markers) == [UPLOAD]


def test_a_key_another_invocation_retried_meanwhile_is_dropped_and_its_claim_released(
    clock,
):
    b = Bucket({UPLOAD: b"doc"})
    markers = _held_with_etags(b, [UPLOAD])
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)  # held again: a new marker ETag
    assert av.claim_held_keys(b, "b", [UPLOAD], markers) == []
    assert av.held_claim(UPLOAD) not in b.objs  # not left to block the next drain


def test_a_key_whose_marker_was_settled_meanwhile_is_dropped(clock):
    b = Bucket({UPLOAD: b"doc"})
    markers = _held_with_etags(b, [UPLOAD])
    b.objs.pop(av.held_marker(UPLOAD))  # cleared by the other invocation
    assert av.claim_held_keys(b, "b", [UPLOAD], markers) == []
    assert av.held_claim(UPLOAD) not in b.objs


def test_the_trigger_does_not_retry_a_key_whose_marker_changed_after_the_listing(
    clock, monkeypatch
):
    from lambda_handlers import trigger_handler as th

    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    real = av.take_held_detailed

    def listing_then_race(*a, **k):
        out = real(*a, **k)
        av.hold_for_retry(
            b, "b", [UPLOAD], av.DB_STALE
        )  # another invocation retried it
        return out

    monkeypatch.setattr(av, "take_held_detailed", listing_then_race)
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    handled = []
    monkeypatch.setattr(
        th, "_handle_content_topic", lambda ks, **kw: handled.append(ks)
    )
    th._retry_held_uploads(time.monotonic() + 100)
    assert handled == []


# --- C-D3: no time is not about the file; one aggregated alert ---------------------------------------


def test_a_no_time_hold_does_not_count_an_attempt(clock):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    for _ in range(5):
        av.hold_for_retry(b, "b", [UPLOAD], av.SCAN_NO_TIME)
    m = _marker(b)
    assert m["attempts"] == 1 and m["reason"] == av.SCAN_NO_TIME
    assert m["deadline_attempts"] == 0 and m["first_at"] > 0


def test_a_key_that_was_only_ever_held_for_no_time_is_alerted_by_age_with_its_own_note(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.SCAN_NO_TIME)
    assert _marker(b)["attempts"] == 0
    av.take_held_detailed(b, "b")
    assert _events(alerts, "held_too_long") == []  # neither often nor long yet
    clock.now += DAY + 1
    av.take_held_detailed(b, "b")
    ((_, _, kw),) = _events(alerts, "held_too_long")
    assert "no invocation had time left" in kw["note"] and "vCPU quota" in kw["note"]
    assert "not about the file" not in kw["note"]


def test_every_key_held_too_long_is_in_one_alert_per_drain(clock, alerts):
    keys = KEYS[:3]
    b = Bucket({k: b"doc" for k in keys})
    for _ in range(3):
        av.hold_for_retry(b, "b", keys, av.DB_STALE)
    av.take_held_detailed(b, "b")
    ((_, _, kw),) = _events(alerts, "held_too_long")
    assert kw["count"] == 3 and all(k in kw["keys"] and k in kw["note"] for k in keys)
    assert all(_marker(b, k)["alerted"] for k in keys)  # all marked once delivered
    av.take_held_detailed(b, "b")
    assert len(_events(alerts, "held_too_long")) == 1  # quiet for the day


def test_the_aggregated_alert_names_a_limited_number_of_keys(clock, alerts):
    keys = [f"contentrepository/user-x/f{i}.pdf" for i in range(30)]
    b = Bucket({k: b"doc" for k in keys})
    for _ in range(3):
        av.hold_for_retry(b, "b", keys, av.DB_STALE)
    av.take_held_detailed(b, "b", 100)
    ((_, _, kw),) = _events(alerts, "held_too_long")
    assert kw["count"] == 30 and len(kw["keys"].split(",")) == av._HELD_ALERT_KEYS_MAX


# --- C-minor4: the day mark only for the bytes that were alerted --------------------------------------


def test_the_day_mark_is_not_written_on_a_marker_of_replacement_bytes(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    for _ in range(3):
        av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)

    real = alerts.__class__.append

    def replaced_while_alerting(self, item):
        real(self, item)
        if (
            item[1] == "held_too_long"
        ):  # the object is replaced and held again, meanwhile
            b.objs[UPLOAD] = b"replacement"
            av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)

    alerts.__class__.append = replaced_while_alerting
    try:
        av.take_held_detailed(b, "b")
    finally:
        alerts.__class__.append = real
    m = _marker(b)
    assert m["etag"].strip('"') == Bucket.etag_of(b"replacement").strip('"')
    assert (
        m["alerted"] == "" and m["attempts"] == 1
    )  # a new history, not marked as alerted


# --- C-minor2: the longest-held first, and only as many reads as needed ------------------------------


class Aged(Bucket):
    """Marker listings carry a LastModified per key (``ages``: seconds before a fixed day)."""

    def __init__(self, objs=None):
        super().__init__(objs)
        self.ages = {}
        self.gets = []

    def get_object(self, Bucket, Key, **kw):
        self.gets.append(Key)
        return super().get_object(Bucket, Key, **kw)

    def get_paginator(self, name):
        objs, ages = self.objs, self.ages

        class P:
            def paginate(self, Bucket, Prefix):
                base = datetime(2026, 1, 1, tzinfo=timezone.utc)
                yield {
                    "Contents": [
                        {
                            "Key": k,
                            "LastModified": base - timedelta(seconds=ages.get(k, 0)),
                        }
                        for k in sorted(objs)
                        if k.startswith(Prefix)
                    ]
                }

        return P()


def test_the_longest_held_keys_come_first_and_only_the_needed_markers_are_read(clock):
    keys = [f"contentrepository/user-x/f{i}.pdf" for i in range(10)]
    b = Aged({k: b"doc" for k in keys})
    av.hold_for_retry(b, "b", keys, av.DB_STALE)
    for i, k in enumerate(keys):  # f9 was held longest ago, f0 most recently
        b.ages[av.held_marker(k)] = i * 100
    b.gets.clear()
    got = av.take_held_detailed(b, "b", 3)
    assert [h.key for h in got] == [keys[9], keys[8], keys[7]]
    assert len(b.gets) == 3  # not one read per marker in the bucket


def test_a_marker_that_is_dropped_does_not_use_up_the_limit(clock):
    keys = [f"contentrepository/user-x/f{i}.pdf" for i in range(4)]
    b = Aged({k: b"doc" for k in keys})
    av.hold_for_retry(b, "b", keys, av.DB_STALE)
    for i, k in enumerate(keys):
        b.ages[av.held_marker(k)] = (i + 1) * 100  # f3 oldest
    b.objs.pop(keys[3])  # the oldest key is gone
    got = av.take_held_detailed(b, "b", 2)
    assert [h.key for h in got] == [keys[2], keys[1]]
    assert av.held_marker(keys[3]) not in b.objs  # dropped


# --- C-minor1 / S-M3: alone first, bounded per drain -----------------------------------------------------


def _hk(key, alone=False):
    return av.HeldKey(
        key, av.SCAN_DEADLINE if alone else av.DB_STALE, 3, 2 if alone else 0
    )


def test_the_alone_units_run_first_then_the_rest_together():
    from lambda_handlers import trigger_handler as th

    held = [
        _hk("contentrepository/a", False),
        _hk("contentrepository/p1", True),
        _hk("contentrepository/p2", True),
    ]
    assert th._held_units(held) == [
        ["contentrepository/p1"],
        ["contentrepository/p2"],
        ["contentrepository/a"],
    ]


def test_the_scan_tasks_of_a_held_retry_are_capped_and_the_together_unit_keeps_one():
    from lambda_handlers import trigger_handler as th

    poison = [_hk(f"contentrepository/p{i}", True) for i in range(10)]
    rest = [_hk("contentrepository/a"), _hk("contentrepository/b")]
    units = th._held_units(poison + rest, 4)
    assert units == [[f"contentrepository/p{i}"] for i in range(3)] + [
        ["contentrepository/a", "contentrepository/b"]
    ]
    only_alone = th._held_units(poison, 4)
    assert only_alone == [[f"contentrepository/p{i}"] for i in range(4)]
    assert th._held_units([], 4) == []


def test_the_together_unit_is_cut_to_the_remaining_tasks(monkeypatch):
    from lambda_handlers import trigger_handler as th

    monkeypatch.setattr(
        av, "chunk_keys", lambda ks: [[k] for k in ks]
    )  # one task per key
    held = [_hk(f"contentrepository/k{i}") for i in range(9)]
    (unit,) = th._held_units(held, 5)
    assert unit == [f"contentrepository/k{i}" for i in range(5)]


@pytest.mark.parametrize(
    "value, want",
    [(3, 3), (2, 2), (1, 2), (0, 2), (-2, 2), (True, 8), ("4", 8), (None, 8)],
)
def test_the_task_cap_comes_from_config_with_a_default(monkeypatch, value, want):
    from lambda_handlers import trigger_handler as th

    monkeypatch.setattr(
        th, "_trigger_config", lambda: {"av": {"held_retry_max_tasks": value}}
    )
    assert th._held_task_cap() == want
    monkeypatch.setattr(th, "_trigger_config", lambda: {})
    assert th._held_task_cap() == th._AV_HELD_RETRY_TASKS


def test_the_held_retry_launches_no_more_units_than_the_cap(clock, monkeypatch):
    from lambda_handlers import trigger_handler as th

    keys = [f"contentrepository/user-x/f{i}.pdf" for i in range(6)]
    b = Bucket({k: b"doc" for k in keys})
    b.objs[av.LAST_VERDICT_KEY] = json.dumps({"at": 9e12}).encode()
    for _ in range(3):
        av.hold_for_retry(b, "b", keys, av.SCAN_DEADLINE)  # every key: alone
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    monkeypatch.setattr(
        th, "_trigger_config", lambda: {"av": {"held_retry_max_tasks": 2}}
    )
    handled = []
    monkeypatch.setattr(
        th, "_handle_content_topic", lambda ks, **kw: handled.append(list(ks))
    )
    th._retry_held_uploads(time.monotonic() + 100)
    assert len(handled) == 2 and all(len(h) == 1 for h in handled)

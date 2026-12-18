"""AV review round 8 (fix/av-scan): clean verdicts of a task whose canary failed are not trusted,
the release script trusts the trigger's quarantine-reason record (not the needs-review marker),
a refused copy clears the release stamp, the probe has a cadence, and the heartbeat merge keeps
the alert marks.
"""

import json
import os

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from scripts import av_release as rel
from src.ingestion.av_scan import EcsClamavScanner, Verdict, scan_and_gate
from tests import test_av_review_round3 as r3
from tests.test_av_release import (
    KEY,
    Q,
    WHO,
    WHY,
    VBucket,
    _apply,
    _quiet,  # noqa: F401 - autouse fixture of the release tests
    _reason,
    _reason_body,
    _record,
)
from tests.test_av_scan_integrity import Bucket, _client_error

UPLOAD = r3.UPLOAD
clock, alerts, _events = r3.clock, r3.alerts, r3._events


@pytest.fixture(autouse=True)
def _reviews(monkeypatch):
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "marker")
    monkeypatch.setattr(av, "freeze_submitter", lambda *a, **k: None)


def _canary(ok=True):
    return {"verdict": "infected" if ok else "clean", "signature": "Eicar", "ok": ok}


def _scanner(b):
    return EcsClamavScanner(lambda *a, **k: None, b, "td")


class ResultScanner:
    """The real ``_results`` reading of a scan task's result JSON, as the gate's scanner."""

    def __init__(self, b, clock, entries, canary="absent"):
        self.b, self.clock, self.entries, self.canary = b, clock, entries, canary

    def scan(self, bucket, keys):
        payload = {"db": {"built_at": self.clock.time()}, "results": self.entries}
        if self.canary != "absent":
            payload["canary"] = self.canary
        return _scanner(self.b)._results(keys, payload, "av-scan/results/r.json", "b")


# --- C-M1: a failed canary discards the task's clean verdicts -----------------------------------------


def _clean_entry(b):
    return {"verdict": "clean", "etag": av._current_etag(b, "b", UPLOAD)}


def test_a_clean_verdict_of_a_task_whose_canary_failed_is_an_error_that_is_held(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    sc = ResultScanner(b, clock, {UPLOAD: _clean_entry(b)}, _canary(ok=False))
    (r,) = sc.scan("b", [UPLOAD])
    assert r.verdict is Verdict.ERROR and r.detail == av.CANARY_FAILED
    assert av.CANARY_FAILED in av._HOLD_DETAILS
    out = scan_and_gate(b, "b", [UPLOAD], sc)
    assert out.clean_keys == [] and out.quarantined_keys == []
    assert out.unscanned_keys == [UPLOAD] and UPLOAD in b.objs  # held in place
    assert json.loads(b.objs[av.held_marker(UPLOAD)])["reason"] == av.CANARY_FAILED
    assert f"quarantine/{UPLOAD}" not in b.objs
    assert av.scanner_alive_at(b, "b") == 0.0
    ((_, _, kw),) = _events(alerts, "canary_failed")
    assert "CLEAN verdicts were discarded" in kw["note"] and "HELD" in kw["note"]


def test_an_infected_verdict_of_a_task_whose_canary_failed_still_quarantines(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    entry = dict(_clean_entry(b), verdict="infected", signature="Win.Test")
    sc = ResultScanner(b, clock, {UPLOAD: entry}, _canary(ok=False))
    (r,) = sc.scan("b", [UPLOAD])
    assert r.verdict is Verdict.INFECTED and r.signature == "Win.Test"
    out = scan_and_gate(b, "b", [UPLOAD], sc)
    assert out.quarantined_keys == [UPLOAD] and f"quarantine/{UPLOAD}" in b.objs


def test_a_result_with_no_canary_is_trusted_as_before(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    sc = ResultScanner(b, clock, {UPLOAD: _clean_entry(b)})
    (r,) = sc.scan("b", [UPLOAD])
    assert r.verdict is Verdict.CLEAN
    assert scan_and_gate(b, "b", [UPLOAD], sc).clean_keys == [UPLOAD]
    assert _events(alerts, "canary_failed") == []


def test_a_correct_canary_trusts_the_clean_verdict(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    sc = ResultScanner(b, clock, {UPLOAD: _clean_entry(b)}, _canary())
    assert sc.scan("b", [UPLOAD])[0].verdict is Verdict.CLEAN


def test_a_stale_database_still_wins_over_the_canary_reason():
    assert av._not_clean_reason("clean", "e", "old", True) == av.DB_STALE
    assert av._not_clean_reason("clean", "e", "", True) == av.CANARY_FAILED
    assert av._not_clean_reason("infected", "e", "", True) == ""
    assert av._not_clean_reason("clean", "e", "", False) == ""


# --- C-m2 / C-m4 / C-m5: probe cadence, heartbeat merge, silent note ---------------------------------------


class _Ecs(EcsClamavScanner):
    def __init__(self, b):
        super().__init__(lambda *a, **k: None, b, "td")
        self.launched = []

    def _launch(self, keys, result_key):
        self.launched.append((keys, result_key))


@pytest.fixture
def probing(monkeypatch):
    monkeypatch.setattr(
        av, "_poll_av_result", lambda *a, **k: {"results": {}, "canary": _canary()}
    )


def _heartbeat(b):
    return json.loads(b.objs[av.LAST_VERDICT_KEY])


def test_a_probe_is_attempted_at_most_once_per_cadence(clock, alerts, probing):
    b = Bucket()
    sc = _Ecs(b)
    assert sc.probe("b") == av.PROBE_ALIVE
    assert _heartbeat(b)["last_probe_at"] == clock.time()
    clock.sleep(av._AV_PROBE_EVERY_S - 1)
    assert sc.probe("b") == av.PROBE_SKIPPED and len(sc.launched) == 1
    clock.sleep(2)
    assert sc.probe("b") == av.PROBE_ALIVE and len(sc.launched) == 2


def test_a_probe_that_failed_to_launch_is_not_retried_every_drain(clock, alerts):
    b = Bucket()
    sc = _Ecs(b)
    sc._launch = lambda *a: (_ for _ in ()).throw(RuntimeError("no capacity"))
    assert sc.probe("b") == av.PROBE_SILENT
    assert sc.probe("b") == av.PROBE_SKIPPED  # attempted = marked


def test_a_probe_needs_time_for_itself_and_a_wave_and_marks_nothing_when_skipped(
    clock, alerts, probing
):
    b = Bucket()
    sc = _Ecs(b)
    need = av._AV_CALLER_MARGIN_S + av._AV_PROBE_MIN_S + av._AV_MIN_WAVE_S
    sc._deadline = clock.monotonic() + need - 1
    assert sc.probe("b") == av.PROBE_SKIPPED
    assert sc.launched == [] and av.LAST_VERDICT_KEY not in b.objs
    sc._deadline = clock.monotonic() + need + 1
    assert sc.probe("b") == av.PROBE_ALIVE


def test_an_unwritable_probe_mark_still_probes_and_says_so(clock, alerts, probing):
    b = Bucket()
    real = b.put_object

    def put(**k):
        if k["Key"] == av.LAST_VERDICT_KEY:
            raise _client_error("AccessDenied", "PutObject")
        return real(**k)

    b.put_object = put
    sc = _Ecs(b)
    assert sc.probe("b") in (av.PROBE_ALIVE, av.PROBE_SILENT)
    assert len(sc.launched) == 1
    warns = _events(alerts, "probe_mark_failed")
    assert warns and "s3:PutObject" in warns[0][2]["note"]


def test_a_verdict_seen_keeps_the_alert_marks_and_the_probe_time(clock, alerts):
    b = Bucket()
    b.objs[av.LAST_VERDICT_KEY] = json.dumps(
        {
            "at": 1.0,
            "silent_alerted": "2026-01-01",
            "canary_alerted": "2026-01-02",
            "last_probe_at": 5.0,
        }
    ).encode()
    av.record_verdict_seen(b, "b", 99.0)
    assert _heartbeat(b) == {
        "at": 99.0,
        "silent_alerted": "2026-01-01",
        "canary_alerted": "2026-01-02",
        "last_probe_at": 5.0,
    }
    assert av.scanner_alive_at(b, "b") == 99.0


def test_a_verdict_seen_creates_the_record_and_a_failed_write_is_said(clock, alerts):
    b = Bucket()
    av.record_verdict_seen(b, "b", 7.0)
    assert _heartbeat(b) == {"at": 7.0}
    b.put_object = lambda **k: (_ for _ in ()).throw(_client_error("AccessDenied", "x"))
    av.record_verdict_seen(b, "b", 8.0)
    ((_, _, kw),) = _events(alerts, "last_verdict_write_failed")
    assert "s3:PutObject" in kw["note"]


def test_the_silent_alert_names_freshclam_and_the_signature_store(clock, alerts):
    b = Bucket()
    av._alert_scanner_silent(b, "b", 0.0, [UPLOAD])
    ((_, _, kw),) = _events(alerts, "scanner_silent")
    assert "freshclam / clamav-sigs/ (no signatures loaded)" in kw["note"]


# --- S-M1: the quarantine-reason record -----------------------------------------------------------------------


def test_a_quarantine_writes_the_reason_record_with_category_version_and_etag(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    etag = b.etag_of(b"doc")
    assert av._quarantine(
        b,
        "b",
        UPLOAD,
        reason="av-unscannable: x",
        region="",
        expected_etag=etag,
        version_id="v7",
    )
    rec = json.loads(b.objs[av.quarantine_reason_marker(UPLOAD)])
    assert rec["category"] == "av-unscannable" and rec["version_id"] == "v7"
    assert rec["reason"] == "av-unscannable: x" and rec["etag"] == av._etag(etag)
    assert rec["at"] == clock.time()
    assert av.quarantine_reason_marker(UPLOAD).startswith("av-scan/quarantine-reason/")


def test_an_infected_quarantine_is_recorded_as_infected(alerts):
    b = Bucket({UPLOAD: b"doc"})
    av._quarantine(b, "b", UPLOAD, reason="Win.Test", region="")
    assert (
        json.loads(b.objs[av.quarantine_reason_marker(UPLOAD)])["category"]
        == "av-infected"
    )


def test_a_failed_move_writes_no_reason_record(alerts):
    b = Bucket({UPLOAD: b"doc"})
    b.fail_copy_to = ("quarantine/",)
    assert not av._quarantine(b, "b", UPLOAD, reason="Win.Test", region="")
    assert av.quarantine_reason_marker(UPLOAD) not in b.objs


def test_an_unwritable_reason_record_is_alerted_but_the_file_is_still_quarantined(
    alerts,
):
    b = Bucket({UPLOAD: b"doc"})
    real = b.put_object

    def put(**k):
        if k["Key"].startswith(av.QUARANTINE_REASONS):
            raise _client_error("AccessDenied", "PutObject")
        return real(**k)

    b.put_object = put
    assert av._quarantine(b, "b", UPLOAD, reason="av-unscannable: x", region="")
    assert f"quarantine/{UPLOAD}" in b.objs
    ((_, _, kw),) = _events(alerts, "quarantine_reason_write_failed")
    assert "s3:PutObject on av-scan/quarantine-reason/" in kw["note"]


def test_the_release_ignores_the_needs_review_marker_and_trusts_the_reason_record():
    """A pipeline role can write needs-review/av-unscannable/...: it proves nothing."""
    from src.ingestion.review_reject import review_marker_key

    b = VBucket({Q: b"doc"}, category="av-infected")
    b.objs[review_marker_key(av._book_from_key(KEY), "av-unscannable", KEY)] = b"{}"
    with pytest.raises(rel.ReleaseError, match="INFECTED"):
        rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)


def test_a_missing_reason_record_is_refused_with_where_it_is_written_and_the_override_works():
    b = VBucket({Q: b"doc"}, category="")
    with pytest.raises(rel.ReleaseError, match="quarantine-reason") as e:
        rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    assert "--i-know-infected" in str(e.value)
    dry = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY, i_know_infected=True)
    out = rel.release_quarantined(
        b,
        "b",
        KEY,
        who=WHO,
        why=WHY,
        version_id=dry["version_id"],
        apply=True,
        i_know_infected=True,
    )
    assert out["applied"] and _record(b)["i_know_infected"] is True


def test_a_reason_record_of_another_object_is_not_trusted():
    b = VBucket({Q: b"doc"})
    b.objs[_reason(KEY)] = _reason_body("av-unscannable", etag=b.etag_of(b"other"))
    with pytest.raises(rel.ReleaseError, match="no usable quarantine-reason record"):
        rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    b.objs[_reason(KEY)] = _reason_body(
        "av-unscannable", etag=b.etag_of(b"doc"), qv=b.versions[Q]
    )
    assert rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)["review_category"]


def test_an_unknown_category_in_the_record_is_refused():
    b = VBucket({Q: b"doc"})
    b.objs[_reason(KEY)] = _reason_body("whatever")
    with pytest.raises(rel.ReleaseError):
        rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)


def test_an_unreadable_reason_record_is_an_error_not_a_release():
    b = VBucket({Q: b"doc"})
    real = b.get_object

    def get(Bucket, Key, **kw):
        if Key == _reason(KEY):
            raise _client_error("AccessDenied", "GetObject")
        return real(Bucket, Key, **kw)

    b.get_object = get
    with pytest.raises(Exception, match="AccessDenied"):
        rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    assert KEY not in b.objs


# --- C-m1: the release stamp --------------------------------------------------------------------------------


def test_a_refused_copy_rewrites_the_pending_record_as_copy_failed_without_the_stamp():
    b = VBucket({Q: b"doc"})
    b.fail_copy_to = (
        "contentrepository/",
    )  # AccessDenied: S3 answered, nothing copied
    with pytest.raises(rel.CopyRefused):
        _apply(b)
    rec = _record(b)
    assert rec["phase"] == rel.PHASE_COPY_FAILED and "copy_started_at" not in rec
    assert rec["version_ids"] == [] and rec["history"] == []
    assert Q in b.objs and KEY not in b.objs and b.deletes == []
    # a rerun after the permission is fixed releases; the failed attempt is not a release in history
    b.fail_copy_to = ()
    out = _apply(b)
    assert out["applied"] and _record(b)["history"] == []


def test_an_indeterminate_copy_failure_keeps_the_stamp():
    b = VBucket({Q: b"doc"})
    b.copy_object = lambda **k: (_ for _ in ()).throw(ConnectionError("reset"))
    with pytest.raises(rel.ReleaseError) as e:
        _apply(b)
    assert not isinstance(e.value, rel.CopyRefused)
    assert (
        _record(b)["phase"] == rel.PHASE_PENDING and _record(b)["copy_started_at"] > 0
    )


def test_a_failure_to_clear_the_stamp_is_alerted(_quiet):  # noqa: F811 - the fixture
    b = VBucket({Q: b"doc"})
    b.fail_copy_to = ("contentrepository/",)
    real, n = b.put_object, {"n": 0}

    def put(**k):
        if k["Key"] == av.released_marker(KEY):
            n["n"] += 1
            if n["n"] >= 2:
                raise _client_error("AccessDenied", "PutObject")
        return real(**k)

    b.put_object = put
    with pytest.raises(rel.CopyRefused):
        _apply(b)
    assert "release_stamp_not_cleared" in [e for e, _ in _quiet]


def _flaky_second_write(b, failures):
    real, n = b.put_object, {"n": 0}

    def put(**k):
        if k["Key"] == av.released_marker(KEY):
            n["n"] += 1
            if 2 <= n["n"] < 2 + failures:
                raise _client_error("InternalError", "PutObject")
        return real(**k)

    b.put_object = put
    return n


def test_the_second_record_write_is_retried_up_to_three_times():
    b = VBucket({Q: b"doc"})
    n = _flaky_second_write(b, failures=2)
    out = _apply(b)
    assert out["applied"] and n["n"] == 4 and Q not in b.objs
    assert _record(b)["version_ids"] == [out["released_version_id"]]


def test_a_second_record_write_that_keeps_failing_leaves_the_quarantine_copy():
    b = VBucket({Q: b"doc"})
    n = _flaky_second_write(b, failures=99)
    with pytest.raises(Exception, match="InternalError"):
        _apply(b)
    assert n["n"] == 1 + rel._RECORD_TRIES and Q in b.objs and b.deletes == []


# --- AvAdminArns: deploy keeps the administrator list --------------------------------------------------------


def test_the_admin_list_is_kept_on_update_unless_given_and_is_passed_to_the_stack():
    from pathlib import Path

    from scripts import deploy_aws

    live = [{"ParameterKey": "AvAdminArns", "ParameterValue": "x"}]
    f = deploy_aws.av_admins_param
    assert f("update", None, live) == {
        "ParameterKey": "AvAdminArns",
        "UsePreviousValue": True,
    }
    assert f("update", "", live) == {
        "ParameterKey": "AvAdminArns",
        "ParameterValue": "",
    }
    sso = "arn:aws:iam::123456789012:role/aws-reserved/sso.amazonaws.com/AWSReservedSSO_A_1"
    assert f("update", sso, live)["ParameterValue"] == sso
    # new to the stack (nothing live to keep): the empty default, never UsePreviousValue
    assert f("update", None, []) == {
        "ParameterKey": "AvAdminArns",
        "ParameterValue": "",
    }
    assert f("create", None, live)["ParameterValue"] == ""
    text = Path(deploy_aws.__file__).read_text()
    assert "av_admins_param(" in text and '"--av-admins"' in text
    root = Path(deploy_aws.__file__).resolve().parent.parent / "cloudformation"
    assert (
        "AvAdminArns: !Join [',', !Ref AvAdminArns]" in (root / "main.yaml").read_text()
    )

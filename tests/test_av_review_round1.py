"""AV review round 1 (fix/av-scan): requirements pin, the gate's sniff pool and budget, details that
HOLD an upload (and the retry), VersionId/ChecksumSHA256 binding, STAGED_PREFIXES enforcement, the
oversize/encrypted/broken alert once per (key, ETag) and the weekly reminder, every reader of
contentrepository/ refusing a blocked upload.
"""

import json
import os
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from src.ingestion.av_scan import (
    ScanResult,
    Verdict,
    scan_and_gate,
    scan_staged_binaries,
)
from tests.test_av_scan_integrity import Bucket, Scanner, _client_error

ROOT = Path(__file__).resolve().parent.parent
UPLOAD = "contentrepository/user-x/book.pdf"
TEXT = "contentrepository/user-x/notes.txt"
STAGED = "unscanned/output/maps/files/a.jpg"
PROD = "output/maps/files/a.jpg"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "marker")
    monkeypatch.setattr(av, "freeze_submitter", lambda *a, **k: None)
    monkeypatch.setattr(av._time, "sleep", lambda s: None)
    av._MOVE_ALERTS.reset()


@pytest.fixture
def alerts(monkeypatch):
    seen = []

    def err(scope, event, **k):
        seen.append(("error", event, k))
        k.get("_delivered", []).append(True)

    monkeypatch.setattr("src.utils.observe.observe_error", err)
    monkeypatch.setattr(av, "observe_error", err)
    monkeypatch.setattr(
        av, "observe_warn", lambda s, e, **k: seen.append(("warn", e, k))
    )
    monkeypatch.setattr(
        av, "observe_warn_counted", lambda s, e, **k: seen.append(("warn", e, k))
    )
    monkeypatch.setattr(
        av, "observe", lambda s, e, **k: seen.append((k.get("status", ""), e, k))
    )
    return seen


def _events(alerts, event):
    return [a for a in alerts if a[1] == event]


def _etag(body):
    return Bucket.etag_of(body)


class Fixed:
    """A scanner returning prepared ScanResults (what the task's result JSON said)."""

    def __init__(self, results):
        self.results = results
        self.requested = []

    def scan(self, bucket, keys):
        self.requested.append(list(keys))
        return [r for r in self.results if r.key in keys]


# --- B1: the Lambda packages a boto3 that knows the conditional delete -----------------------------


def test_requirements_lambda_pins_boto3_and_botocore_for_the_conditional_delete():
    lines = (ROOT / "requirements-lambda.txt").read_text().splitlines()
    pins = {l.split(">=")[0]: l.split(">=")[1] for l in lines if ">=1.4" in l}
    assert set(pins) >= {"boto3", "botocore"}
    assert all(tuple(map(int, v.split(".")[:2])) >= (1, 42) for v in pins.values())


def test_the_installed_botocore_s_delete_object_takes_if_match():
    import botocore.session

    model = botocore.session.get_session().get_service_model("s3")
    assert "IfMatch" in model.operation_model("DeleteObject").input_shape.members
    # the checksum / version binding needs these too
    head = model.operation_model("HeadObject").input_shape.members
    assert "ChecksumMode" in head
    assert "ChecksumSHA256" in model.operation_model("HeadObject").output_shape.members
    assert "ChecksumSHA256" in model.operation_model("GetObject").output_shape.members


def test_both_lambda_build_paths_install_the_requirements_file():
    for rel in ("scripts/update_lambdas.sh", ".github/workflows/deploy.yml"):
        assert "requirements-lambda.txt" in (ROOT / rel).read_text(), rel


def test_the_lambda_precondition_codes_are_one_list():
    from src.utils import shared_record_upload as sru
    from src.utils.aws_clients import PRECONDITION_CODES

    assert av.PRECONDITION_CODES is PRECONDITION_CODES
    assert sru._CHANGED_CODES is PRECONDITION_CODES


# --- M1 / SEC M1: the verdict is bound by VersionId and SHA-256 as well as the ETag ---------------


def _bound_result(b, key, **kw):
    return ScanResult(key, Verdict.CLEAN, etag=_etag(b.objs[key]), **kw)


def test_a_clean_verdict_for_the_same_version_and_checksum_is_cleared():
    b = Bucket({UPLOAD: b"doc"})
    b.versions[UPLOAD], b.checksums[UPLOAD] = "v1", "sum="
    r = _bound_result(b, UPLOAD, version_id="v1", checksum_sha256="sum=")
    out = scan_and_gate(b, "b", [UPLOAD], Fixed([r]))
    assert out.clean_keys == [UPLOAD]


def test_another_current_version_is_not_cleared_even_with_the_same_etag(alerts):
    b = Bucket({UPLOAD: b"doc"})
    b.versions[UPLOAD] = "v2"  # re-uploaded identical bytes: a new version
    r = _bound_result(b, UPLOAD, version_id="v1")
    out = scan_and_gate(b, "b", [UPLOAD], Fixed([r]))
    assert out.clean_keys == [] and out.unscanned_keys == [UPLOAD]
    assert "quarantine/" + UPLOAD not in b.objs  # held, not quarantined
    ((_, _, kw),) = _events(alerts, "scan_not_bound")
    assert "version v1" in kw["problem"]


def test_a_different_checksum_is_not_cleared_even_with_the_same_etag_and_version(
    alerts,
):
    b = Bucket({UPLOAD: b"doc"})
    b.versions[UPLOAD], b.checksums[UPLOAD] = "v1", "other="
    r = _bound_result(b, UPLOAD, version_id="v1", checksum_sha256="sum=")
    out = scan_and_gate(b, "b", [UPLOAD], Fixed([r]))
    assert out.clean_keys == [] and out.unscanned_keys == [UPLOAD]
    assert "checksum" in _events(alerts, "scan_not_bound")[0][2]["problem"]


def test_a_checksum_the_scan_recorded_but_s3_no_longer_has_is_not_cleared():
    b = Bucket({UPLOAD: b"doc"})
    r = _bound_result(b, UPLOAD, checksum_sha256="sum=")  # the HEAD shows none now
    assert scan_and_gate(b, "b", [UPLOAD], Fixed([r])).clean_keys == []


def test_an_upload_without_a_checksum_or_version_falls_back_to_the_etag():
    b = Bucket({UPLOAD: b"doc"})
    out = scan_and_gate(b, "b", [UPLOAD], Fixed([_bound_result(b, UPLOAD)]))
    assert out.clean_keys == [UPLOAD]  # an unversioned bucket, no checksum: ETag alone


def test_the_head_before_the_clear_asks_for_the_checksum():
    b = Bucket({UPLOAD: b"doc"})
    seen = []
    real = b.head_object
    b.head_object = lambda **kw: seen.append(kw) or real(**kw)
    scan_and_gate(b, "b", [UPLOAD], Fixed([_bound_result(b, UPLOAD)]))
    assert any(kw.get("ChecksumMode") == "ENABLED" for kw in seen)


def test_a_transient_head_error_holds_and_does_not_quarantine(alerts):
    """code minor 2: not being able to read the object back is not a property of the file."""
    b = Bucket({UPLOAD: b"doc"})
    r = _bound_result(b, UPLOAD)
    b.head_error = (UPLOAD, "503")
    out = scan_and_gate(b, "b", [UPLOAD], Fixed([r]))
    assert out.clean_keys == [] and out.unscanned_keys == [UPLOAD]
    assert out.quarantined_keys == [] and "quarantine/" + UPLOAD not in b.objs
    # a retry marker (when the HEAD works again the drain re-runs the gate)
    b.head_error = None
    assert json.loads(b.objs[av.held_marker(UPLOAD)])["reason"] == av.BIND_UNCHECKED
    assert av.take_held(b, "b") == [UPLOAD]


# --- M4: DB_STALE / RESULT_MALFORMED / SCAN_BUDGET are held in place, with a retry path ----------


@pytest.mark.parametrize("detail", [av.DB_STALE, av.RESULT_MALFORMED, av.SCAN_BUDGET])
def test_an_unjudged_upload_is_held_in_place_not_quarantined(detail, alerts):
    b = Bucket({UPLOAD: b"doc"})
    r = ScanResult(UPLOAD, Verdict.ERROR, detail=detail, etag=_etag(b"doc"))
    out = scan_and_gate(b, "b", [UPLOAD], Fixed([r]))
    assert out.unscanned_keys == [UPLOAD] and out.clean_keys == []
    assert out.quarantined_keys == []
    assert b.objs[UPLOAD] == b"doc" and "quarantine/" + UPLOAD not in b.objs
    assert b.copies == []  # not even a copy attempt
    marker = json.loads(b.objs[av.held_marker(UPLOAD)])
    assert marker["etag"] == _etag(b"doc").strip('"') and marker["reason"] == detail
    assert _events(alerts, "verdict")[0][2]["result"] == "held"


def test_a_file_that_is_the_problem_is_still_quarantined_at_the_gate():
    """limits / encrypted / broken ARE properties of the file (contrast with the holds)."""
    for detail in av.UNSCANNABLE_FILE_DETAILS:
        b = Bucket({UPLOAD: b"doc"})
        r = ScanResult(UPLOAD, Verdict.ERROR, detail=detail, etag=_etag(b"doc"))
        out = scan_and_gate(b, "b", [UPLOAD], Fixed([r]))
        assert out.unscanned_keys == [UPLOAD]
        assert "quarantine/" + UPLOAD in b.objs, detail
        assert av.held_marker(UPLOAD) not in b.objs


def test_an_object_changed_result_needs_no_marker_its_replacement_has_an_event():
    b = Bucket({UPLOAD: b"doc"})
    r = ScanResult(UPLOAD, Verdict.CLEAN, etag='"stale"')
    out = scan_and_gate(b, "b", [UPLOAD], Fixed([r]))
    assert out.unscanned_keys == [UPLOAD]
    assert av.held_marker(UPLOAD) not in b.objs


def test_the_retry_takes_the_live_markers_and_drops_gone_and_replaced_ones():
    b = Bucket(
        {
            UPLOAD: b"doc",
            "contentrepository/u/b.pdf": b"x",
            "contentrepository/u/c.pdf": b"y",
        }
    )
    av.hold_for_retry(
        b,
        "b",
        [UPLOAD, "contentrepository/u/b.pdf", "contentrepository/u/c.pdf"],
        "db_stale",
    )
    del b.objs["contentrepository/u/b.pdf"]  # gone
    b.objs["contentrepository/u/c.pdf"] = b"replaced"  # replaced: its own upload event
    assert av.take_held(b, "b") == [UPLOAD]
    assert av.held_marker("contentrepository/u/b.pdf") not in b.objs
    assert av.held_marker("contentrepository/u/c.pdf") not in b.objs
    assert av.held_marker(UPLOAD) in b.objs  # kept until the gate settles it


def test_the_retry_is_limited_per_drain():
    b = Bucket({f"contentrepository/u/{i}.pdf": b"x" for i in range(5)})
    av.hold_for_retry(b, "b", list(k for k in b.objs), "db_stale")
    assert len(av.take_held(b, "b", limit=3)) == 3


def test_a_held_upload_cleared_on_the_retry_loses_its_marker():
    b = Bucket({UPLOAD: b"doc"})
    stale = ScanResult(UPLOAD, Verdict.ERROR, detail=av.DB_STALE, etag=_etag(b"doc"))
    scan_and_gate(b, "b", [UPLOAD], Fixed([stale]))
    assert av.held_marker(UPLOAD) in b.objs
    fresh = ScanResult(UPLOAD, Verdict.CLEAN, etag=_etag(b"doc"))
    out = scan_and_gate(b, "b", av.take_held(b, "b"), Fixed([fresh]))
    assert out.clean_keys == [UPLOAD]
    assert av.held_marker(UPLOAD) not in b.objs  # settled: not retried again


def test_a_held_upload_held_again_keeps_exactly_one_marker():
    b = Bucket({UPLOAD: b"doc"})
    stale = ScanResult(UPLOAD, Verdict.ERROR, detail=av.DB_STALE, etag=_etag(b"doc"))
    for _ in range(2):
        scan_and_gate(b, "b", [UPLOAD], Fixed([stale]))
    assert [k for k in b.objs if k.startswith(av.HELD_MARKERS)] == [
        av.held_marker(UPLOAD)
    ]


def test_a_marker_that_cannot_be_written_is_alerted_with_the_fix(alerts):
    b = Bucket({UPLOAD: b"doc"})

    def boom(Bucket, Key, **kw):
        raise _client_error("AccessDenied", "PutObject")

    b.put_object = boom
    av.hold_for_retry(b, "b", [UPLOAD], "db_stale")
    ((_, _, kw),) = _events(alerts, "hold_marker_failed")
    assert "s3:PutObject on av-scan/" in kw["note"] and "re-upload" in kw["note"]


def test_the_trigger_drain_reruns_the_gate_over_held_uploads(monkeypatch):
    from lambda_handlers import trigger_handler as th

    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], "db_stale")
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    handled = []
    monkeypatch.setattr(
        th, "_handle_content_topic", lambda keys, **kw: handled.append(keys)
    )
    th._retry_held_uploads(time.monotonic() + 100)
    assert handled == [[UPLOAD]]
    handled.clear()
    # no time left in this invocation: the FIRST unit still runs (a drain backlog never starves
    # the held uploads), a later one does not
    th._retry_held_uploads(time.monotonic() - 1)
    assert handled == [[UPLOAD]]


def test_a_failing_held_retry_is_alerted_and_keeps_the_markers(monkeypatch):
    from lambda_handlers import trigger_handler as th

    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], "db_stale")
    seen = []
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    monkeypatch.setattr(th, "observe_error", lambda s, e, **k: seen.append(e))
    monkeypatch.setattr(
        th, "_handle_content_topic", mock.Mock(side_effect=RuntimeError)
    )
    th._retry_held_uploads(time.monotonic() + 100)
    assert seen == ["held_retry_failed"] and av.held_marker(UPLOAD) in b.objs


def test_the_run_drain_retries_held_uploads_and_reminds(monkeypatch):
    from lambda_handlers import trigger_handler as th
    from src.utils import av_totals

    calls = []
    monkeypatch.setattr(th, "_retry_held_uploads", lambda *a: calls.append("held"))
    monkeypatch.setattr(av_totals, "alert_if_stuck", lambda *a: calls.append("stuck"))
    monkeypatch.setattr(av_totals, "remind_held", lambda *a: calls.append("remind"))
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    monkeypatch.setattr(
        "src.ingestion.av_scan.drain_unscanned",
        lambda *a, **k: av.AvOutcome(lock_held=True),
    )
    monkeypatch.setattr(th, "_after_av_drain", lambda out: {"ok": True})
    monkeypatch.setattr(th, "_make_av_scanner", lambda *a: None)
    th._run_av_drain(None)
    assert calls == ["held", "stuck", "remind"]


def test_a_drain_that_lost_the_lock_does_not_retry_held_uploads(monkeypatch):
    """Another drainer holds the S3 lock: this invocation must not run the held keys again."""
    from lambda_handlers import trigger_handler as th
    from src.utils import av_totals

    calls = []
    monkeypatch.setattr(th, "_retry_held_uploads", lambda *a: calls.append("held"))
    monkeypatch.setattr(av_totals, "alert_if_stuck", lambda *a: calls.append("stuck"))
    monkeypatch.setattr(av_totals, "remind_held", lambda *a: calls.append("remind"))
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    b = Bucket({UPLOAD: b"doc"})
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(
        "src.ingestion.av_scan._acquire_drain_lock", lambda *a, **k: None
    )  # held by another drainer
    monkeypatch.setattr(th, "_after_av_drain", lambda out: {"ok": True})
    monkeypatch.setattr(th, "_make_av_scanner", lambda *a: None)
    th._run_av_drain(None)
    assert calls == ["stuck", "remind"]  # the backstops run, the held retry does not


# --- M3: the text sniff runs in a bounded pool inside a time budget ------------------------------


def test_text_keys_are_sniffed_in_parallel_with_a_bounded_pool():
    keys = [f"contentrepository/u/n{i}.txt" for i in range(24)]
    b = Bucket({k: b"plain text" for k in keys})
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}
    # four reads must be in flight at once to pass the barrier: serial sniffing would time out
    barrier = threading.Barrier(4, timeout=10)
    real = b.get_object

    def slow(Bucket, Key, **kw):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        barrier.wait()
        with lock:
            state["now"] -= 1
        return real(Bucket=Bucket, Key=Key, **kw)

    b.get_object = slow
    assert av._gate_binaries(b, "b", keys) == set()  # all real text: nothing scanned
    assert 4 <= state["peak"] <= av._SNIFF_WORKERS


def test_the_sniff_pool_keeps_the_verdict_of_each_key():
    b = Bucket(
        {
            "contentrepository/u/real.md": b"# hi\n",
            "contentrepository/u/fake.txt": b"MZ\x90\x00",
            "contentrepository/u/x.pdf": b"%PDF-",
        }
    )
    got = av._gate_binaries(b, "b", list(b.objs))
    assert got == {"contentrepository/u/fake.txt", "contentrepository/u/x.pdf"}


def test_the_sniff_pool_is_capped_at_eight_workers():
    assert av._SNIFF_WORKERS == 8


def test_keys_not_sniffed_within_the_budget_are_scanned_the_safe_direction(
    monkeypatch, alerts
):
    keys = [f"contentrepository/u/n{i}.txt" for i in range(6)]
    b = Bucket({k: b"plain text" for k in keys})
    monkeypatch.setattr(av, "_SNIFF_BUDGET_S", -1.0)  # already over budget
    assert av._gate_binaries(b, "b", keys) == set(keys)
    assert _events(alerts, "sniff_budget_exhausted")
    assert av._gate_needs_scan(b, "b", keys[0], deadline=time.monotonic() - 1) is True


def test_no_sniff_pool_when_no_key_needs_reading(monkeypatch):
    monkeypatch.setattr(
        av, "ThreadPoolExecutor", mock.Mock(side_effect=AssertionError("no pool"))
    )
    b = Bucket({UPLOAD: b"x"})
    assert av._gate_binaries(b, "b", [UPLOAD, "unscanned/x.pdf"]) == {UPLOAD}


def test_a_sniff_budget_env_default():
    assert av._SNIFF_BUDGET_S > 0


# --- SEC M2: nothing is promoted outside STAGED_PREFIXES -----------------------------------------


def test_a_clean_staged_file_outside_the_staged_prefixes_is_not_promoted(alerts):
    key = "unscanned/contentrepository/evil/x.pdf"  # prod path: contentrepository/...
    b = Bucket({key: b"clean?"})
    out = scan_staged_binaries(b, "b", [key], Scanner(b, {key: Verdict.CLEAN}))
    assert key in b.objs and "contentrepository/evil/x.pdf" not in b.objs
    assert out.clean_keys == [] and out.unscanned_keys == [key]
    ((_, _, kw),) = _events(alerts, "promotion_refused")
    assert (
        "STAGED_PREFIXES" in kw["note"]
        and kw["target"] == "contentrepository/evil/x.pdf"
    )


@pytest.mark.parametrize("prefix", av.STAGED_PREFIXES)
def test_every_staged_prefix_still_promotes(prefix):
    key = f"unscanned/{prefix}files/a.png"
    b = Bucket({key: b"ok"})
    out = scan_staged_binaries(b, "b", [key], Scanner(b, {key: Verdict.CLEAN}))
    assert out.clean_keys == [f"{prefix}files/a.png"]


def test_move_key_refuses_a_destination_outside_the_staged_prefixes(alerts):
    b = Bucket({"unscanned/x/a.bin": b"ok"})
    assert av._move_key(b, "b", "unscanned/x/a.bin", "x/a.bin") is False
    assert "x/a.bin" not in b.objs and b.copies == []
    assert _events(alerts, "promotion_refused")


def test_a_destination_with_a_dotdot_segment_is_refused():
    assert av._refuse_target("unscanned/output/../x", "output/../x") is True
    assert av._refuse_target("unscanned/output/a.png", "output/a.png") is False


def test_an_infected_file_outside_the_staged_prefixes_is_still_quarantined():
    key = "unscanned/contentrepository/evil/x.pdf"
    b = Bucket({key: b"virus"})
    out = scan_staged_binaries(b, "b", [key], Scanner(b, {key: Verdict.INFECTED}))
    assert out.quarantined_keys == ["quarantine/contentrepository/evil/x.pdf"]


# --- unscannable files (limits / encrypted / broken): alerted once, held ------------------------


@pytest.mark.parametrize(
    "detail, words",
    [
        (av.LIMITS_EXCEEDED, "size/scan/recursion limit"),
        (av.UNSCANNABLE_ENCRYPTED, "password-protected"),
        (av.UNSCANNABLE_BROKEN, "corrupt"),
    ],
)
def test_an_unscannable_file_alerts_once_and_the_drain_then_holds_it(
    detail, words, alerts
):
    b = Bucket({STAGED: b"x"})
    r = ScanResult(STAGED, Verdict.ERROR, detail=detail, etag=_etag(b"x"), size=7)
    for _ in range(2):
        scan_staged_binaries(b, "b", [STAGED], Fixed([r]))
    (alert,) = [
        a for a in alerts if a[1] in ("file_too_large_to_scan", "file_unscannable")
    ]
    assert words in alert[2]["note"] and "ONLY alert" in alert[2]["note"]
    assert "weekly reminder" in alert[2]["note"]
    # from now on the drain skips these exact bytes
    scan, held = av.split_held_oversize(b, "b", {STAGED: _etag(b"x")})
    assert (scan, held) == ([], [STAGED])


def test_the_oversize_note_says_what_happened_at_the_gate_and_in_the_drain(alerts):
    r = ScanResult(UPLOAD, Verdict.ERROR, detail=av.LIMITS_EXCEEDED, etag='"e"', size=9)
    gate = av._unscannable_note(r, "upload gate", "bkt", "av-scan/oversize/m.json")
    drain = av._unscannable_note(
        r, "unscanned/ drain", "bkt", "av-scan/oversize/m.json"
    )
    assert "moved to quarantine/" in gate and "skips this exact file" not in gate
    assert "AV_MAX_FILESIZE" not in gate and "stays in unscanned/" not in gate
    assert (
        "stays in unscanned/" in drain and "s3://bkt/av-scan/oversize/m.json" in drain
    )
    assert "AV_MAX_FILESIZE" in drain


def test_the_gate_alert_for_an_encrypted_upload_does_not_promise_a_drain_skip(alerts):
    b = Bucket({UPLOAD: b"zip"})
    r = ScanResult(
        UPLOAD, Verdict.ERROR, detail=av.UNSCANNABLE_ENCRYPTED, etag=_etag(b"zip")
    )
    scan_and_gate(b, "b", [UPLOAD], Fixed([r]))
    (alert,) = _events(alerts, "file_unscannable")
    assert "quarantine/" in alert[2]["note"] and "drain skips" not in alert[2]["note"]
    assert "quarantine/" + UPLOAD in b.objs


def _staged_pipeline(tmp_keys):
    return Bucket({k: b"x" for k in tmp_keys})


def test_the_weekly_reminder_lists_the_held_files_once_a_week(monkeypatch):
    from src.utils import av_totals

    b = _staged_pipeline([STAGED, "unscanned/output/maps/files/b.jpg"])
    for key in b.objs.copy():
        r = ScanResult(key, Verdict.ERROR, detail=av.LIMITS_EXCEEDED, etag=_etag(b"x"))
        av._alert_oversize_once(b, "b", r, "unscanned/ drain")
    claims = []
    monkeypatch.setattr(
        "src.utils.alert_window.claim",
        lambda t, k, s, n=None: claims.append((k, s)) or True,
    )
    sent = []
    monkeypatch.setattr(
        av_totals, "observe_alert", lambda s, e, **k: sent.append((e, k)) or True
    )
    assert av_totals.remind_held(object(), b, "b") is True
    ((event, kw),) = sent
    assert event == "held_unscannable_reminder" and kw["files"] == 2
    assert STAGED in kw["note"] and "oversize/ marker" in kw["note"].replace(
        "av-scan/", ""
    )
    assert claims == [(av_totals.HELD_REMIND_KEY, 7 * 24 * 3600)]  # once a WEEK


def test_the_reminder_is_capped_and_says_how_many_more(monkeypatch):
    from src.utils import av_totals

    keys = [f"unscanned/output/maps/files/{i:03d}.jpg" for i in range(30)]
    b = _staged_pipeline(keys)
    for key in keys:
        r = ScanResult(key, Verdict.ERROR, detail=av.LIMITS_EXCEEDED, etag=_etag(b"x"))
        av._alert_oversize_once(b, "b", r, "unscanned/ drain")
    monkeypatch.setattr("src.utils.alert_window.claim", lambda *a, **k: True)
    sent = []
    monkeypatch.setattr(
        av_totals, "observe_alert", lambda s, e, **k: sent.append(k) or True
    )
    av_totals.remind_held(object(), b, "b")
    note = sent[0]["note"]
    assert note.count("unscanned/output/maps/files/") == av_totals.MAX_REMINDED
    assert "(and 10 more)" in note and sent[0]["files"] == 30


def test_no_reminder_without_held_files_or_inside_the_week(monkeypatch):
    from src.utils import av_totals

    sent = []
    monkeypatch.setattr(
        av_totals, "observe_alert", lambda s, e, **k: sent.append(k) or True
    )
    assert (
        av_totals.remind_held(object(), _staged_pipeline([STAGED]), "b") is False
    )  # none held
    b = _staged_pipeline([STAGED])
    av._alert_oversize_once(
        b,
        "b",
        ScanResult(STAGED, Verdict.ERROR, detail=av.LIMITS_EXCEEDED, etag=_etag(b"x")),
        "d",
    )
    monkeypatch.setattr("src.utils.alert_window.claim", lambda *a, **k: False)
    assert av_totals.remind_held(object(), b, "b") is False and sent == []


def test_an_undelivered_reminder_gives_its_week_back(monkeypatch):
    from src.utils import av_totals

    b = _staged_pipeline([STAGED])
    av._alert_oversize_once(
        b,
        "b",
        ScanResult(STAGED, Verdict.ERROR, detail=av.LIMITS_EXCEEDED, etag=_etag(b"x")),
        "d",
    )
    released = []
    monkeypatch.setattr("src.utils.alert_window.claim", lambda *a, **k: True)
    monkeypatch.setattr(
        "src.utils.alert_window.release", lambda t, k: released.append(k)
    )
    monkeypatch.setattr(av_totals, "observe_alert", lambda *a, **k: False)
    assert av_totals.remind_held(object(), b, "b") is False
    assert released == [av_totals.HELD_REMIND_KEY]


def test_a_reminder_that_fails_never_breaks_the_drain(monkeypatch):
    from src.utils import av_totals

    seen = []
    monkeypatch.setattr(
        av_totals, "observe_warn_counted", lambda s, e, **k: seen.append(e)
    )
    b = mock.Mock()
    b.get_paginator.side_effect = RuntimeError("boom")
    assert av_totals.remind_held(object(), b, "b") is False
    assert seen == ["held_reminder_failed"]


# --- every reader of contentrepository/ refuses a blocked upload ---------------------------------


def _blocked_world():
    b = Bucket({UPLOAD: b"virus", "contentrepository/user-x/ok.md": b"# ok\n"})
    b.fail_copy_to = ("quarantine/",)
    scan_and_gate(b, "b", [UPLOAD], Scanner(b, {UPLOAD: Verdict.INFECTED}))
    assert av.blocked_marker(UPLOAD) in b.objs
    return b


def test_the_trigger_refuses_it(monkeypatch):
    from lambda_handlers import trigger_handler as th

    b = _blocked_world()
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    assert th._av_refuse_blocked([UPLOAD, "contentrepository/user-x/ok.md"]) == [
        "contentrepository/user-x/ok.md"
    ]


def _unlistable(b):
    b.get_paginator = mock.Mock(
        side_effect=_client_error("AccessDenied", "ListObjectsV2")
    )


def test_the_trigger_raises_when_the_markers_cannot_be_read_and_does_nothing_else(
    monkeypatch, alerts
):
    """MINOR 3: an unreadable marker listing used to give [] = "nothing to do": the SQS record was
    acked and the upload lost. It raises now (the record is retried), after the alert.
    """
    from lambda_handlers import trigger_handler as th

    b = Bucket({UPLOAD: b"%PDF-"})
    _unlistable(b)
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    gate, ocr = mock.Mock(), mock.Mock()
    monkeypatch.setattr(th, "_av_gate", gate)
    monkeypatch.setattr(th, "_submit_ocr_batch", ocr)
    with pytest.raises(av.BlockedCheckFailed):
        th._handle_content_topic([UPLOAD])
    gate.assert_not_called()
    ocr.assert_not_called()
    ((_, _, kw),) = _events(alerts, "blocked_check_failed")
    assert "retried" in kw["note"] and "re-upload" not in kw["note"]
    assert "s3:ListBucket" in kw["note"]


def test_a_sqs_record_whose_markers_cannot_be_read_goes_back_to_the_queue(monkeypatch):
    from lambda_handlers import trigger_handler as th

    b = Bucket({UPLOAD: b"%PDF-"})
    _unlistable(b)
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(th, "_alert_record_failed", lambda *a: None)
    monkeypatch.setattr(
        th, "_process_records", lambda e: th._handle_content_topic([UPLOAD])
    )
    got = th._handle_sqs_batch([{"messageId": "m1"}])
    assert got == {"batchItemFailures": [{"itemIdentifier": "m1"}]}


def test_phase1_fails_instead_of_parsing_zero_files_when_the_markers_cannot_be_read(
    tmp_path, alerts
):
    from lambda_handlers import phase1_handler as ph

    b = Bucket({"contentrepository/user-x/ok.md": b"# ok\n"})
    _unlistable(b)

    class Storage:
        s3, bucket = b, "b"

        def list_files(self, prefix, pattern):
            return ["contentrepository/user-x/ok.md"]

        def read_bytes(self, path):  # pragma: no cover - must not be reached
            raise AssertionError("downloaded without the blocked check")

    with pytest.raises(av.BlockedCheckFailed):
        ph._download_book(Storage(), "user-x", tmp_path)
    ((_, _, kw),) = _events(alerts, "blocked_check_failed")
    assert "not recorded as parsed" in kw["note"] and "re-upload" not in kw["note"]
    assert not list(tmp_path.rglob("*.md"))


def _ecs(monkeypatch, b, tmp_path):
    import ecs_entrypoint as ecs

    class Client:
        def __init__(self, bucket):
            self.b, self.downloaded = bucket, []

        def get_paginator(self, name):
            return self.b.get_paginator(name)

        def download_file(self, bucket, key, dest):
            self.downloaded.append(key)
            Path(dest).write_bytes(self.b.objs[key])

        def head_object(self, **kw):
            return self.b.head_object(**kw)

        def get_object(self, **kw):
            return self.b.get_object(**kw)

    client = Client(b)
    monkeypatch.setattr(ecs, "_s3_client", lambda: client)
    monkeypatch.setattr(ecs, "BUCKET", "b")
    return ecs, client


def test_the_phase_task_s_book_sync_never_downloads_a_blocked_upload(
    monkeypatch, tmp_path
):
    b = _blocked_world()
    ecs, client = _ecs(monkeypatch, b, tmp_path)
    n = ecs.s3_sync_down("contentrepository/user-x/", tmp_path)
    assert client.downloaded == ["contentrepository/user-x/ok.md"] and n == 1


def test_the_phase_task_s_chapter_download_never_downloads_a_blocked_upload(
    monkeypatch, tmp_path
):
    b = _blocked_world()
    b.objs["contentrepository/user-x/chapter1/a.md"] = b"# a\n"
    b.objs["contentrepository/user-x/chapter1/bad.pdf"] = b"v"
    av._block_in_place(b, "b", "contentrepository/user-x/chapter1/bad.pdf", "av")
    ecs, client = _ecs(monkeypatch, b, tmp_path)
    ecs._download_keys(["contentrepository/user-x/chapter1/a.md"], tmp_path)
    assert client.downloaded == ["contentrepository/user-x/chapter1/a.md"]


def test_other_prefixes_cost_no_marker_listing(monkeypatch, tmp_path):
    b = Bucket({"output/x/a.json": b"{}"})
    ecs, client = _ecs(monkeypatch, b, tmp_path)
    b.get_paginator = mock.Mock(wraps=b.get_paginator)
    ecs.s3_sync_down("output/x/", tmp_path)
    prefixes = [c for c in b.get_paginator.call_args_list]
    assert len(prefixes) == 1  # the data listing only; no av-scan/blocked/ listing
    assert client.downloaded == ["output/x/a.json"]


def test_the_phase_task_stops_loudly_when_it_cannot_read_the_markers(
    monkeypatch, tmp_path
):
    b = _blocked_world()
    ecs, client = _ecs(monkeypatch, b, tmp_path)
    real = b.get_paginator

    def paginator(name):
        class P:
            def paginate(self, Bucket, Prefix):
                if Prefix == av.BLOCKED_MARKERS:
                    raise _client_error("AccessDenied", "ListObjectsV2")
                return real(name).paginate(Bucket=Bucket, Prefix=Prefix)

        return P()

    b.get_paginator = paginator
    with pytest.raises(av.BlockedCheckFailed):
        ecs.s3_sync_down("contentrepository/user-x/", tmp_path)
    assert client.downloaded == []


def test_the_legacy_phase1_handler_refuses_it(monkeypatch, tmp_path):
    from lambda_handlers import phase1_handler as ph

    b = _blocked_world()

    class Storage:
        s3, bucket = b, "b"

        def list_files(self, prefix, pattern):
            return [
                k
                for k in b.objs
                if k.startswith(prefix) and not k.startswith("av-scan")
            ]

        def read_bytes(self, path):
            return b.objs[path]

    ph._download_book(Storage(), "user-x", tmp_path)
    assert (tmp_path / "contentrepository/user-x/ok.md").exists()
    assert not (tmp_path / UPLOAD).exists()


def test_no_other_code_lists_or_downloads_contentrepository_directly():
    """The review's "find EVERY path": the readers of contentrepository/ objects are exactly these
    modules; each makes the blocked check (the tests above). A new reader must be added here and
    call ``av_scan.refuse_blocked`` / ``blocked_keys``. (``ocr_promote._warn_stale`` lists the
    chapter NAMES of a book to warn about stale ones, ``book_figures`` finds the PDF in the folder
    Phase 1 synced: neither reads an object from S3.)"""
    import re

    pattern = re.compile(
        r"Prefix=f?[\"']contentrepository/|prefix = f?[\"']contentrepository/"
        r"|s3_sync_down\(\s*f?[\"']contentrepository"
    )
    readers = set()
    sources = [ROOT / "ecs_entrypoint.py"]
    sources += (ROOT / "lambda_handlers").glob("*.py")
    sources += (ROOT / "src").rglob("*.py")
    for path in sources:
        if pattern.search(path.read_text()):
            readers.add(str(path.relative_to(ROOT)))
    assert readers == {
        "ecs_entrypoint.py",
        "lambda_handlers/phase1_handler.py",
        "src/ingestion/ocr_promote.py",
        "src/ingestion/book_figures.py",  # builds a key for a file Phase 1 already synced
    }, readers
    for rel in ("ecs_entrypoint.py", "lambda_handlers/phase1_handler.py"):
        text = (ROOT / rel).read_text()
        assert "refused_keys" in text or "refuse_blocked" in text, rel


# --- end to end with the real EcsClamavScanner: a stale database holds, a fresh one clears -------


def _real_scanner(bucket, payload_for):
    from src.ingestion.av_scan import EcsClamavScanner

    def run_task(task_def, group, extra_env=None):
        env = {e["name"]: e["value"] for e in extra_env}
        keys = json.loads(env["AV_KEYS"])
        bucket.objs[env["AV_RESULT_KEY"]] = json.dumps(payload_for(keys)).encode()

    return EcsClamavScanner(run_task, bucket, "td")


def test_a_stale_signature_database_holds_the_upload_and_a_fresh_one_clears_it_later(
    alerts,
):
    b = Bucket({UPLOAD: b"doc"})

    def payload(db_age_days):
        def make(keys):
            results = {
                k: {"verdict": "clean", "signature": "", "etag": _etag(b.objs[k])}
                for k in keys
            }
            built = time.time() - db_age_days * 86400
            return {
                "db": {"built_at": built, "version": 1},
                "results": results,
                **results,
            }

        return make

    out = scan_and_gate(b, "b", [UPLOAD], _real_scanner(b, payload(10)))
    assert out.clean_keys == [] and out.unscanned_keys == [UPLOAD]
    assert b.objs[UPLOAD] == b"doc" and "quarantine/" + UPLOAD not in b.objs
    assert json.loads(b.objs[av.held_marker(UPLOAD)])["reason"] == av.DB_STALE
    assert _events(alerts, "db_stale")  # said once
    # freshclam is fixed; the drain's retry sends the held key through the gate again
    again = scan_and_gate(b, "b", av.take_held(b, "b"), _real_scanner(b, payload(0.1)))
    assert again.clean_keys == [UPLOAD]
    assert av.held_marker(UPLOAD) not in b.objs


def test_a_legacy_flat_result_holds_the_upload_with_one_alert(alerts):
    b = Bucket({UPLOAD: b"doc"})

    def legacy(keys):
        return {k: {"verdict": "clean", "etag": _etag(b.objs[k])} for k in keys}

    out = scan_and_gate(b, "b", [UPLOAD], _real_scanner(b, legacy))
    assert out.unscanned_keys == [UPLOAD] and "quarantine/" + UPLOAD not in b.objs
    assert [a[1] for a in alerts if a[1] == av.RESULT_MALFORMED] == [
        av.RESULT_MALFORMED
    ]


def test_the_binary_gate_alerts_and_raises_on_a_launch_failure_capped_keys(
    monkeypatch, alerts
):
    from lambda_handlers import trigger_handler as th

    many = [f"contentrepository/a/f{i}.pdf" for i in range(50)]
    b = Bucket({k: b"%PDF-" for k in many})
    before = dict(b.objs)
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "BUCKET", "b")
    monkeypatch.setattr(
        th, "observe_error", lambda s, e, **k: alerts.append(("error", e, k))
    )
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", True)
    monkeypatch.setattr(
        th, "_av_scan_and_filter", mock.Mock(side_effect=RuntimeError("boom"))
    )
    with pytest.raises(RuntimeError, match="boom"):  # SQS retries the record
        th._av_gate(many, [], [])
    ((_, _, kw),) = _events(alerts, "gate_failed")
    assert kw["what"] == "binaries" and kw["count"] == 50
    assert len(kw["keys"].split(",")) == 20  # capped
    assert "trigger-dlq-not-empty" in kw["note"] and "none was moved" in kw["note"]
    assert b.objs == before  # no quarantine, move, marker or delete


def test_a_gate_failure_returns_only_that_record_to_the_queue(monkeypatch):
    """_handle_sqs_batch narrows a failing batch to the failing record (ReportBatchItemFailures)."""
    from lambda_handlers import trigger_handler as th

    def process(event, deadline=None):
        if any(r["messageId"] == "bad" for r in event["Records"]):
            raise RuntimeError("gate")

    monkeypatch.setattr(th, "_process_records", process)
    monkeypatch.setattr(th, "_alert_record_failed", lambda *a, **k: None)
    out = th._handle_sqs_batch([{"messageId": "ok"}, {"messageId": "bad"}])
    assert out == {"batchItemFailures": [{"itemIdentifier": "bad"}]}

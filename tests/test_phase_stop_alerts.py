"""Task 1.1 (2026-11-18): every way a phase stops or degrades silently now sends ONE actionable
alert through the existing path (observe_error -> phase2-complete topic -> email + Slack).

Covered: preflight aborts (no credits, bad key, NAT never ready), a SIGTERM'd task, a crashed
wrapper, OpenSERP unavailable, the reconcile failing or its barrier timing out, a short
bibliography download, a failed or skipped post-sync validation. The watchdog (which already
notifies) is not alerted twice. No AWS call is made: observe_error is captured.
"""

import os
import signal
from types import SimpleNamespace
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ee  # noqa: E402


@pytest.fixture(autouse=True)
def _sigterm_flag_reset():
    """The SIGTERM handler leaves its running flag set (the process exits); a test must not."""
    yield
    ee._sigterm_running.clear()


@pytest.fixture
def alerts(monkeypatch):
    """Capture observe_error calls in ecs_entrypoint; reset the once-per-task flag."""
    sent = []

    def _capture(scope, event, *, note="", **fields):
        sent.append({"scope": scope, "event": event, "note": note, **fields})
        return "error"

    monkeypatch.setattr(ee, "observe_error", _capture)
    # the stop alert reports delivery (task 1.1b): captured the same way
    monkeypatch.setattr(
        ee, "observe_alert", lambda *a, **k: _capture(*a, **k) and False
    )
    monkeypatch.setattr(ee, "_stop_alerted", False)
    monkeypatch.setattr(ee, "_current_phase_script", "phase3_enrich_data.py")
    monkeypatch.setenv("BOOK_NAME", "USA-E-XChannel")
    return sent


def _one(sent, event):
    hits = [a for a in sent if a["event"] == event]
    assert len(hits) == 1, sent
    a = hits[0]
    assert (
        a["note"] and len(a["note"]) <= 300
    ), "note must say what to do and fit observe's cap"
    return a


@pytest.mark.parametrize(
    "status,text,event",
    [(402, "", "grok_credits_depleted"), (403, "no credit left", "grok_credits_depleted"),
     (401, "", "grok_key_invalid")],
)  # fmt: skip
def test_a_preflight_abort_alerts(alerts, monkeypatch, status, text, event):
    monkeypatch.setenv("GROK_API_KEY", "k")
    # what happens next comes from the queue deferral (task 1.2b, tests/test_queue_deferral.py)
    monkeypatch.setattr(
        ee, "_queue_followup", lambda cause, reason, **k: f"NEXT-{cause}"
    )
    resp = SimpleNamespace(status_code=status, text=text)
    with mock.patch("requests.post", return_value=resp):
        with pytest.raises(SystemExit):
            ee._preflight_credit_check()
    a = _one(alerts, event)
    assert a["scope"] == "phase"
    assert a["book"] == "USA-E-XChannel" and a["phase"] == "phase3_enrich_data"
    cause = "funding" if event == "grok_credits_depleted" else "config"
    assert a["note"].endswith(f"NEXT-{cause}")


def test_nat_never_ready_alerts(alerts, monkeypatch):
    monkeypatch.setenv("NAT_READY_MAX_ATTEMPTS", "1")
    monkeypatch.setattr(ee.time, "sleep", lambda *_: None)
    lam = mock.MagicMock()
    lam.invoke.side_effect = RuntimeError("boom")
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: lam)
    monkeypatch.setattr(ee, "_remove_lock", lambda *_: None)
    with pytest.raises(SystemExit):
        ee._ensure_nat_if_needed("phase3_enrich_data.py")
    assert _one(alerts, "nat_not_ready")["attempts"] == 1


def test_sigterm_alerts_once(alerts, monkeypatch):
    for name in ("_final_sync", "_remove_lock", "_release_nat_lease"):
        monkeypatch.setattr(ee, name, lambda *a, **k: None)
    monkeypatch.setattr(ee, "_requeue_interrupted_resume", lambda: None)
    with pytest.raises(SystemExit) as stop:
        ee._handle_sigterm(signal.SIGTERM, None)
    assert stop.value.code == 143
    _one(alerts, "task_stopped")
    ee._sigterm_running.clear()  # a second task's stop: the flag is per process
    with pytest.raises(SystemExit):
        ee._handle_sigterm(signal.SIGTERM, None)
    assert len(alerts) == 1, "a second stop of the same task must not alert again"


def test_a_stop_already_notified_is_not_alerted_again(alerts, monkeypatch):
    """The watchdog calls _notify_failure, then SIGTERMs itself: one alert, not two."""
    published = []
    monkeypatch.setattr(ee, "publish_alert", lambda s, m: published.append(s) or True)
    ee._notify_failure("phase3_enrich_data.py", -1)
    for name in ("_final_sync", "_remove_lock", "_release_nat_lease"):
        monkeypatch.setattr(ee, name, lambda *a, **k: None)
    monkeypatch.setattr(ee, "_requeue_interrupted_resume", lambda: None)
    with pytest.raises(SystemExit):
        ee._handle_sigterm(signal.SIGTERM, None)
    assert len(published) == 1 and "FAILED" in published[0]
    assert alerts == []


def test_the_failure_notice_names_the_book(monkeypatch):
    published = []
    monkeypatch.setattr(
        ee, "publish_alert", lambda s, m: published.append((s, m)) or True
    )
    monkeypatch.setenv("BOOK_NAME", "USA-E-XChannel")
    ee._notify_failure("phase3_enrich_data.py", 2)
    subject, message = published[0]
    assert (
        "FAILED" in subject and "USA-E-XChannel" in message and "exit code 2" in message
    )


def test_a_wrapper_crash_alerts_and_reraises(alerts, monkeypatch):
    monkeypatch.setattr(ee, "run_phase", mock.MagicMock(side_effect=KeyError("x")))
    with pytest.raises(KeyError):
        ee._dispatch(["ecs_entrypoint.py", "phase3_enrich_data.py"])
    assert _one(alerts, "crashed")["error"] == "KeyError"


def test_a_deliberate_exit_is_not_a_crash(alerts, monkeypatch):
    monkeypatch.setattr(ee, "run_phase", mock.MagicMock(side_effect=SystemExit(1)))
    with pytest.raises(SystemExit):
        ee._dispatch(["ecs_entrypoint.py", "phase3_enrich_data.py"])
    assert alerts == []


def test_main_goes_through_the_dispatch():
    src = ee.Path(ee.__file__).read_text(encoding="utf-8")
    assert "    _dispatch(sys.argv)\n" in src[src.index('if __name__ == "__main__":') :]


@pytest.mark.parametrize("failure", ["timeout", "error"])
def test_openserp_unavailable_alerts(alerts, monkeypatch, failure):
    ecs = mock.MagicMock()
    ecs.describe_services.return_value = {
        "services": [{"runningCount": 0, "desiredCount": 0}]
    }
    if failure == "error":
        ecs.describe_services.side_effect = RuntimeError("denied")
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: ecs)
    monkeypatch.setattr(ee, "_get_openserp_alb_dns", lambda: "")
    monkeypatch.setattr("time.sleep", lambda *_: None)
    monkeypatch.setattr(
        ee, "_queue_followup", lambda cause, reason, **k: f"NEXT-{cause}"
    )
    monkeypatch.setattr(ee, "_remove_lock", lambda *a: None)
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: None)
    monkeypatch.setattr(
        ee,
        "_config_or_empty",
        lambda: {"supplemental_material": {"use_openserp": True}},
    )
    # owner decision D8c (task 1.2f): the phase stops before any work and the book is deferred
    with pytest.raises(SystemExit):
        ee._start_openserp_if_needed("phase3_enrich_data.py")
    a = _one(alerts, "openserp_unavailable")
    assert a["scope"] == "phase" and a["book"] == "USA-E-XChannel"
    assert a["note"].endswith("NEXT-connectivity")


def test_openserp_switched_off_does_not_stop_the_phase(alerts, monkeypatch):
    ecs = mock.MagicMock()
    ecs.describe_services.side_effect = RuntimeError("no service")
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: ecs)
    monkeypatch.setattr(
        ee,
        "_config_or_empty",
        lambda: {"supplemental_material": {"use_openserp": False}},
    )
    ee._start_openserp_if_needed("phase3_enrich_data.py")
    assert alerts == []


def test_openserp_is_not_checked_outside_phase3(alerts):
    ee._start_openserp_if_needed("phase2_extract.py")
    assert alerts == []


def test_a_failed_reconcile_alerts(alerts, monkeypatch):
    s3 = mock.MagicMock()
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    monkeypatch.setattr(
        ee, "_clear_reconcile_barrier", mock.MagicMock(side_effect=RuntimeError("x"))
    )
    ee._reconcile_bibliography_full_corpus()
    assert _one(alerts, "failed")["scope"] == "reconcile"


def test_a_failed_post_sync_validation_alerts(alerts, monkeypatch):
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", lambda *_: None)
    monkeypatch.setattr(ee, "_refresh_validation_corpus", lambda **_: None)
    with mock.patch(
        "src.utils.provenance_integrity.run_for_phase", lambda *a, **k: None
    ):
        with mock.patch("scripts.validate_phase3.run", return_value=1):
            check = ee._phase3_durable_referential_fix()
    # logged, not sent: the quarantine (tests/unit/test_phase3_quarantine.py) sends the one alert
    assert _one(alerts, "validation_failed")["exit_code"] == 1 and check.problem == ""


def test_a_passing_post_sync_validation_is_silent(alerts, monkeypatch):
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", lambda *_: None)
    monkeypatch.setattr(ee, "_refresh_validation_corpus", lambda **_: None)
    with mock.patch(
        "src.utils.provenance_integrity.run_for_phase", lambda *a, **k: None
    ):
        with mock.patch("scripts.validate_phase3.run", return_value=0):
            ee._phase3_durable_referential_fix()
    assert alerts == []


def test_a_validation_that_could_not_run_alerts(alerts, monkeypatch):
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", lambda *_: None)
    monkeypatch.setattr(
        ee, "_refresh_validation_corpus", mock.MagicMock(side_effect=OSError("x"))
    )
    with mock.patch(
        "src.utils.provenance_integrity.run_for_phase", lambda *a, **k: None
    ):
        check = ee._phase3_durable_referential_fix()
    _one(alerts, "validation_not_run")
    assert check.problem


@pytest.mark.parametrize(
    "pending,event", [(0, "barrier_timeout"), (2, "barrier_timeout_incomplete")]
)
def test_a_reconcile_barrier_timeout_alerts(alerts, monkeypatch, pending, event):
    monkeypatch.setenv("RECONCILE_BARRIER_WAIT_SECS", "1")
    s3 = mock.MagicMock()
    s3.get_object.side_effect = Exception("404")
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    monkeypatch.setattr(ee.time, "sleep", lambda n: None)
    monkeypatch.setattr(ee, "_pending_batches_for_book", lambda: pending)
    status = ee._wait_for_reconcile_barrier()
    assert status == ("timeout_incomplete" if pending else "timeout")
    assert _one(alerts, event)["scope"] == "reconcile"


def _stub_sigterm_steps(monkeypatch, *, sync_fails=False, requeue_fails=False):
    order = []

    def _sync(*_a, **_k):
        order.append("sync")
        if sync_fails:
            raise OSError("s3 down")

    def _requeue():
        order.append("requeue")
        if requeue_fails:
            raise RuntimeError("dynamo down")

    monkeypatch.setattr(ee, "_final_sync", _sync)
    monkeypatch.setattr(ee, "_remove_lock", lambda *a, **k: order.append("lock"))
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: order.append("lease"))
    monkeypatch.setattr(ee, "_requeue_interrupted_resume", _requeue)
    return order


def test_sigterm_requeues_before_alerting(alerts, monkeypatch):
    order = _stub_sigterm_steps(monkeypatch)
    real = ee._alert_phase_stopped
    monkeypatch.setattr(
        ee,
        "_alert_phase_stopped",
        lambda *a, **k: (order.append("alert"), real(*a, **k)),
    )
    with pytest.raises(SystemExit):
        ee._handle_sigterm(signal.SIGTERM, None)
    assert order == ["sync", "lock", "lease", "requeue", "alert"]
    assert _one(alerts, "task_stopped")["synced"] is True


def test_sigterm_still_alerts_when_the_sync_fails(alerts, monkeypatch):
    order = _stub_sigterm_steps(monkeypatch, sync_fails=True, requeue_fails=True)
    with pytest.raises(SystemExit) as stop:
        ee._handle_sigterm(signal.SIGTERM, None)
    assert stop.value.code == 143
    # the lock and the NAT lease are released even though the upload failed
    assert order == [
        "sync",
        "sync",
        "lock",
        "lease",
        "requeue",
    ]  # sync retried once (fast fail)
    a = _one(alerts, "task_stopped")
    assert a["synced"] is False and "upload failed" in a["note"]


def test_a_suppressed_stop_alert_is_logged(alerts, monkeypatch, caplog):
    monkeypatch.setattr(ee, "_stop_alerted", True)
    with caplog.at_level("INFO"):
        ee._alert_phase_stopped("task_stopped", "x")
    assert alerts == []
    assert "phase.stop_alert_suppressed status=ok event_=task_stopped" in caplog.text


def test_a_failed_failure_notice_does_not_suppress_the_next_alert(
    alerts, monkeypatch, caplog
):
    monkeypatch.setattr(ee, "publish_alert", lambda s, m: False)
    with caplog.at_level("WARNING"):
        ee._notify_failure("phase3_enrich_data.py", -1)
    assert "phase.failure_notice status=warn" in caplog.text
    _stub_sigterm_steps(monkeypatch)
    with pytest.raises(SystemExit):
        ee._handle_sigterm(signal.SIGTERM, None)
    _one(alerts, "task_stopped")


def test_the_failure_notice_keeps_the_book_on_one_line(monkeypatch):
    published = []
    monkeypatch.setattr(ee, "publish_alert", lambda s, m: published.append(m) or True)
    monkeypatch.setenv("BOOK_NAME", "Book\nInjected: line")
    ee._notify_failure("phase3_enrich_data.py", 1)
    first = published[0].splitlines()[0]
    assert "Book Injected: line" in first


def test_a_failing_alert_does_not_block_the_exit(monkeypatch):
    monkeypatch.setattr(ee, "_stop_alerted", False)
    monkeypatch.setattr(
        ee, "observe_error", mock.MagicMock(side_effect=RuntimeError("x"))
    )
    _stub_sigterm_steps(monkeypatch)
    with pytest.raises(SystemExit) as stop:
        ee._handle_sigterm(signal.SIGTERM, None)
    assert stop.value.code == 143


def test_an_undeliverable_nat_alert_is_left_for_the_trigger_to_relay(
    alerts, monkeypatch
):
    """No NAT = no route to SNS: the alert goes on the task's stop marker (DynamoDB gateway
    endpoint), which the trigger Lambda relays when ECS reports the stop."""
    monkeypatch.setenv("NAT_READY_MAX_ATTEMPTS", "1")
    monkeypatch.setattr(ee.time, "sleep", lambda *_: None)
    lam = mock.MagicMock()
    lam.invoke.side_effect = RuntimeError("boom")
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: lam)
    monkeypatch.setattr(ee, "_remove_lock", lambda *_: None)
    marked = []
    monkeypatch.setattr(ee, "_mark_task", lambda **f: marked.append(f) or True)
    with pytest.raises(SystemExit):
        ee._ensure_nat_if_needed("phase3_enrich_data.py")
    [fields] = marked
    assert fields["unsent_event"] == "nat_not_ready"
    assert fields["unsent_note"].startswith("NAT never became ready")


def test_a_delivered_stop_alert_marks_the_task_alerted(monkeypatch):
    monkeypatch.setattr(ee, "_stop_alerted", False)
    monkeypatch.setattr(ee, "observe_alert", lambda *a, **k: True)
    marked = []
    monkeypatch.setattr(ee, "_mark_task", lambda **f: marked.append(f) or True)
    ee._alert_phase_stopped("nat_not_ready", "why")
    assert marked == [{"alerted": True}]


def test_an_alert_that_raises_is_left_for_the_trigger_too(monkeypatch):
    from src.utils import task_marker

    monkeypatch.setattr(ee, "_stop_alerted", False)
    monkeypatch.setattr(
        ee, "observe_alert", mock.MagicMock(side_effect=RuntimeError("sns"))
    )
    marked = []
    monkeypatch.setattr(ee, "_mark_task", lambda **f: marked.append(f) or True)
    ee._alert_phase_stopped("grok_key_invalid", "n" * 500)
    assert len(marked[0]["unsent_note"]) == task_marker.UNSENT_NOTE_MAX


def test_the_validation_note_names_the_real_log_marker(capsys):
    from scripts import _validate_common as vc

    def failing(_root, rep):
        rep.fail("A1", "x")

    vc.run_checks("phase3", str(ee.Path(ee.__file__).parent), [("A1", failing)])
    assert "=== PHASE3 VALIDATION FAIL" in capsys.readouterr().out


# --- the emergency (SIGTERM) sync is retried once when it fails fast (task 1.2f) -------------


def _sync_outcomes(monkeypatch, outcomes, took=0.0):
    """_final_sync answers from ``outcomes`` (an exception raises), each taking ``took`` s."""
    calls = []
    now = {"t": 0.0}

    def sync(_script):
        calls.append(1)
        now["t"] += took
        out = outcomes[len(calls) - 1]
        if isinstance(out, Exception):
            raise out

    monkeypatch.setattr(ee, "_final_sync", sync)
    monkeypatch.setattr(ee.time, "monotonic", lambda: now["t"])
    return calls


def test_a_fast_failing_emergency_sync_is_retried(monkeypatch):
    calls = _sync_outcomes(monkeypatch, [RuntimeError("s3 blip"), None])
    assert ee._emergency_sync() is True and len(calls) == 2


def test_a_slow_failing_emergency_sync_is_not_retried(monkeypatch, caplog):
    monkeypatch.delenv(
        "BOOK_NAME", raising=False
    )  # the line below asserts book= (none)
    calls = _sync_outcomes(
        monkeypatch, [RuntimeError("slow"), None], took=ee.EMERGENCY_RETRY_IF_UNDER_S
    )
    assert ee._emergency_sync() is False and len(calls) == 1
    assert (
        "OBSERV phase.emergency_sync_failed status=error book= attempt=1" in caplog.text
    )


def test_an_emergency_sync_that_fails_twice_reports_unsynced(monkeypatch):
    calls = _sync_outcomes(monkeypatch, [RuntimeError("a"), RuntimeError("b")])
    assert ee._emergency_sync() is False and len(calls) == 2


def test_a_hung_retry_is_abandoned_at_the_deadline(monkeypatch, caplog):
    """The cleanup (lock, NAT lease) and the stop alert must still fit in ECS's 30 s."""
    import threading

    release = threading.Event()
    calls = []

    def sync(_script):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("blip")
        release.wait(5)  # the retry hangs

    monkeypatch.setattr(ee, "_final_sync", sync)
    monkeypatch.setattr(ee, "EMERGENCY_SYNC_BUDGET_S", 0.2)
    try:
        assert ee._emergency_sync() is False
        assert "err=deadline" in caplog.text
    finally:
        release.set()

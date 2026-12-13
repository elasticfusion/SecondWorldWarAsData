"""Phase 3 notification fixes, batch C (2026-12-13).

#5  run-health heartbeat: one "still running" notice when a run is long or costly, then at most
    one per interval; silent otherwise.
#6  repeat alerts collapse: OpenSERP breaker (first open, hourly "still down", one "recovered"),
    record_lock.not_mergeable (one per record per task), av.quarantine_move_failed (per file/hour).
#9  everything publishes through publish_alert; the dead "batch submitted" notice is gone.
#10 the URL review notice runs after the outcome and says so; a completed run folds it in.
B   follow-ups: the clean sentence names links still not ready; non-dict source stats are guarded.
"""

import os
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import grok_balance  # noqa: E402
from src.utils import observe as obs  # noqa: E402
from src.utils import outage_alert  # noqa: E402
from src.utils import phase3_heartbeat as hb  # noqa: E402
from src.utils import phase3_summary as ps  # noqa: E402

H = 3600.0


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


# --- #5 heartbeat --------------------------------------------------------------------------------


def test_settings_default_and_reject_bad_values():
    assert hb.settings(None) == hb.DEFAULTS
    assert hb.settings({"phase3": "junk"}) == hb.DEFAULTS
    cfg = {
        "phase3": {
            "heartbeat_after_hours": "x",
            "heartbeat_spend_usd": -3,
            "heartbeat_every_hours": 2,
        }
    }
    got = hb.settings(cfg)
    assert got["heartbeat_after_hours"] == 6.0  # not a number
    assert got["heartbeat_spend_usd"] == 10.0  # not positive
    assert got["heartbeat_every_hours"] == 2.0  # soft-coded value used


@pytest.fixture
def pub(monkeypatch):
    p = mock.Mock(return_value=True)
    monkeypatch.setattr(hb, "publish_alert", p)
    monkeypatch.setenv("BOOK_NAME", "USA-E-XChannel")
    monkeypatch.setenv("ECS_TASK_ID", "abc123")
    monkeypatch.setenv("ENV_NAME", "dev")
    return p


def _beat(clock, config=None, start=100.0, path=""):
    return hb.Heartbeat(config, clock(), start, progress_path=path, clock=clock)


def test_a_normal_run_is_silent(pub):
    clock = Clock()
    beat = _beat(clock)
    clock.advance(2 * H)
    assert beat.tick(98.0) is False  # 2 h, $2: neither threshold
    pub.assert_not_called()


def test_a_long_run_sends_one_then_one_per_interval(pub):
    clock = Clock()
    beat = _beat(clock)
    clock.advance(6 * H)
    assert beat.tick(99.0) is True
    clock.advance(15 * 60)
    assert beat.tick(99.0) is False  # the next balance read: held
    clock.advance(5 * H)
    assert beat.tick(99.0) is False  # 5 h 15 min since the last
    clock.advance(0.75 * H)
    assert beat.tick(99.0) is True  # >= 6 h since the last
    assert pub.call_count == 2


def test_a_costly_run_sends_before_the_hours_pass(pub):
    clock = Clock()
    beat = _beat(clock)
    clock.advance(1 * H)
    assert beat.tick(89.0) is True  # $11 spent in 1 h
    assert "$11.00" in pub.call_args.args[0]


def test_a_rising_balance_is_not_a_spend(pub):
    clock = Clock()
    beat = _beat(clock)
    clock.advance(1 * H)
    assert beat.tick(500.0) is False  # a top-up: not "spend"


def test_thresholds_come_from_config(pub):
    clock = Clock()
    beat = _beat(clock, {"phase3": {"heartbeat_after_hours": 1}})
    clock.advance(1 * H)
    assert beat.tick(100.0) is True


def test_a_failed_publish_is_tried_at_the_next_read(pub):
    clock = Clock()
    beat = _beat(clock)
    clock.advance(7 * H)
    pub.return_value = False
    assert beat.tick(99.0) is False
    pub.return_value = True
    clock.advance(15 * 60)
    assert beat.tick(99.0) is True


def test_the_message_is_actionable_and_complete(pub, tmp_path, monkeypatch):
    path = tmp_path / "p.json"
    monkeypatch.setenv(ps.PROGRESS_ENV, str(path))
    ps.record_progress("geocoding", "running", {"people": {"enriched": 40}, "x": 5})
    clock = Clock()
    beat = _beat(clock, path=path)
    clock.advance(7.5 * H)
    assert beat.tick(94.5) is True
    subject, body = pub.call_args.args
    assert subject == (
        "WWII Pipeline: Phase 3 still running — USA-E-XChannel (7:30, $5.50)"
    )
    assert "Running: 7:30" in body and "Grok spend so far: $5.50" in body
    assert "Step: geocoding (running)" in body
    assert "Entities enriched so far: 40" in body  # the non-dict stat is not counted
    assert "OpenSERP breaker opens:" in body
    assert "Nothing to do unless this is unexpected" in body
    assert "aws ecs stop-task --cluster dev-wwii-pipeline --task abc123" in body
    assert "6 h" in body  # when the next one can come


def test_the_message_says_unknown_when_the_phase_reported_nothing(pub, tmp_path):
    clock = Clock()
    beat = _beat(clock, path=tmp_path / "missing.json", start=None)
    clock.advance(7 * H)
    assert beat.tick(50.0) is True  # no start balance: only the hours can trigger
    body = pub.call_args.args[1]
    assert "Step: unknown" in body and "enriched so far: unknown" in body
    assert "Grok spend so far: n/a" in body


def test_a_heartbeat_bug_never_reaches_the_run(pub):
    pub.side_effect = RuntimeError("boom")
    clock = Clock()
    beat = _beat(clock)
    clock.advance(7 * H)
    assert beat.tick(99.0) is False


def test_progress_round_trip_and_unreadable(tmp_path, monkeypatch):
    path = tmp_path / "p.json"
    monkeypatch.setenv(ps.PROGRESS_ENV, str(path))
    ps.record_progress("people", "done", {"people": {"enriched": 3}})
    got = ps.read_progress(path)
    assert (got["step"], got["state"], got["enriched"]) == ("people", "done", 3)
    assert "breaker_opened" in got["search"] or got["search"] == {}
    path.write_text("not json")
    assert ps.read_progress(path) == {}
    assert ps.read_progress(tmp_path / "nope") == {}
    monkeypatch.delenv(ps.PROGRESS_ENV)
    ps.record_progress("x", "running", {})  # no path: nothing written, no error


def test_the_phase_reports_progress_for_each_step(tmp_path, monkeypatch):
    import phase3_enrich_data as p3

    path = tmp_path / "p.json"
    monkeypatch.setenv(ps.PROGRESS_ENV, str(path))
    seen = []

    def step():
        seen.append(ps.read_progress(path))
        return 4

    stats = {}
    p3.run_enrichment_step(stats, "people", step)
    assert seen[0]["step"] == "people" and seen[0]["state"] == "running"
    done = ps.read_progress(path)
    assert done["state"] == "done" and done["enriched"] == 4


def test_the_monitor_calls_on_read_each_read_and_survives_its_failure():
    reads, said = [], []

    def boom(usd):
        reads.append(usd)
        raise RuntimeError("x")

    m = grok_balance.LowBalanceMonitor(
        50.0, 15, lambda u: None, lambda r: None, read=lambda: 80.0, on_read=boom
    )
    assert m.check() == 80.0
    assert reads == [80.0]
    m2 = grok_balance.LowBalanceMonitor(
        50.0,
        15,
        lambda u: None,
        lambda r: None,
        read=lambda: 70.0,
        on_read=said.append,
    )
    m2.check()
    m2.stop()
    m2.check()  # the phase ended: no more heartbeats
    assert said == [70.0]


def test_only_phase3_gets_a_heartbeat(monkeypatch):
    assert ee._heartbeat_for("phase2_extract.py") is None
    assert callable(ee._heartbeat_for("phase3_enrich_data.py"))


def test_the_child_gets_the_progress_path(monkeypatch):
    seen = {}

    class P:
        returncode = 0

        def wait(self):
            return 0

    def popen(cmd, cwd=None, env=None):
        seen.update(env)
        return P()

    monkeypatch.setattr(ee.subprocess, "Popen", popen)
    ee._run_child(["x"], {})
    assert seen[ps.PROGRESS_ENV] == str(ee._PHASE_PROGRESS)


# --- #6 collapse repeats -------------------------------------------------------------------------


def test_repeat_window_allows_one_per_key_per_window():
    clock = Clock()
    w = outage_alert.RepeatWindow(3600, clock)
    assert w.allow("a") == (True, 0)
    assert w.allow("a") == (False, 0)
    assert w.allow("b") == (True, 0)
    clock.advance(3601)
    assert w.allow("a") == (True, 1)  # one repeat was held back
    w.reset()
    assert w.allow("a") == (True, 0)


def test_repeat_window_table_is_bounded():
    w = outage_alert.RepeatWindow(3600, Clock())
    for i in range(outage_alert._MAX_KEYS + 5):
        w.allow(f"k{i}")
    assert len(w._state) <= outage_alert._MAX_KEYS


def test_a_full_repeat_window_drops_only_its_oldest_key():
    clock = Clock()
    w = outage_alert.RepeatWindow(3600, clock)
    for i in range(outage_alert._MAX_KEYS):
        w.allow(f"k{i}")
    w.allow("new")  # evicts k0 only
    assert w.allow("k1") == (False, 0)  # still held: not every key alerts again
    assert w.allow("k0") == (True, 0)


class FakeObserve:
    """Stands in for observe(): records every line; a status=error line reports ``deliver``."""

    def __init__(self, deliver=True):
        self.deliver = deliver
        self.errors, self.quiet = [], []

    def __call__(
        self, scope, event, *, status="ok", note="", _delivered=None, **fields
    ):
        if status == "error":
            self.errors.append((event, note, fields))
            if _delivered is not None:
                _delivered.append(self.deliver)
        else:
            self.quiet.append((event, status, fields))
        return status

    def error(self, scope, event, *, note="", **fields):
        return self(scope, event, status="error", note=note, **fields)


@pytest.fixture
def outage(monkeypatch):
    obs_fake, sent = FakeObserve(), mock.Mock(return_value=True)
    monkeypatch.setattr(outage_alert, "observe", obs_fake)
    monkeypatch.setattr(outage_alert, "observe_error", obs_fake.error)
    monkeypatch.setattr(outage_alert, "publish_alert", sent)
    clock = Clock()
    alerter = outage_alert.OutageAlerter(
        "bib",
        "openserp_breaker_open",
        "OpenSERP",
        recovered_note="Retried.",
        clock=clock,
    )
    return alerter, clock, obs_fake, sent


def settle(alerter, clock):
    """Answer once, then again after the settle time: returns the second answer's result."""
    first = alerter.recovered()
    clock.advance(outage_alert.SETTLE_S)
    return first, alerter.recovered()


def test_twelve_opens_in_74_minutes_send_two_alerts(outage):
    alerter, clock, fake, sent = outage
    kinds = []
    for _ in range(12):  # a 300 s cool-down each, as in the real outage
        kinds.append(alerter.opened(note="check the service"))
        clock.advance(370)
    assert kinds.count("first") == 1 and kinds.count("repeat") == 1
    assert kinds.count("quiet") == 10
    assert len(fake.errors) == 2  # the first open and ONE hourly "still down"
    assert fake.errors[0][0] == "openserp_breaker_open"
    event, note, fields = fake.errors[1]
    assert event == "openserp_breaker_open_still_down"
    assert note.startswith("OpenSERP still down (11 opens, 61 min).")
    assert len(fake.quiet) == 10  # the quiet ones are logged, not sent
    assert {status for _e, status, _f in fake.quiet} == {
        "ok"
    }  # logged, not a benign warn


def test_recovery_is_sent_once_after_the_settle_time(outage):
    alerter, clock, _fake, sent = outage
    alerter.opened(note="n")
    clock.advance(600)
    assert settle(alerter, clock) == (False, True)
    subject, body = sent.call_args.args
    assert subject == "WWII Pipeline: OpenSERP recovered"
    assert "10 min down" in body and "Retried." in body
    assert sent.call_args.kwargs == {"attempts": 3}
    assert alerter.recovered() is False  # once
    assert sent.call_count == 1


def test_a_flapping_service_is_one_outage_not_a_loop(outage):
    """Answer, fail again inside the settle time, answer...: no recovered/first loop."""
    alerter, clock, fake, sent = outage
    for _ in range(10):
        alerter.opened(note="n")
        clock.advance(300)
        assert alerter.recovered() is False  # answered after the cool-down probe
        clock.advance(100)  # ... and failed again inside the settle time
    assert len(fake.errors) == 2  # the first + one hourly "still down" in 66 min
    sent.assert_not_called()


def test_a_success_with_no_outage_is_silent(outage):
    alerter, _clock, _fake, sent = outage
    assert alerter.recovered() is False
    sent.assert_not_called()


def test_a_new_outage_after_recovery_alerts_again(outage):
    alerter, clock, fake, _sent = outage
    alerter.opened(note="n")
    settle(alerter, clock)
    assert alerter.opened(note="n") == "first"
    assert len(fake.errors) == 2


def test_an_undelivered_first_alert_is_retried_and_never_orphans_a_recovery(outage):
    alerter, clock, fake, sent = outage
    fake.deliver = False
    alerter.opened(note="n")
    assert settle(alerter, clock) == (False, False)  # nobody was told it was down
    sent.assert_not_called()
    alerter.opened(note="n")
    fake.deliver = True
    assert alerter.opened(note="n") == "first"  # the dropped first alert is tried again
    assert len(fake.errors) == 3


def test_an_undelivered_repeat_is_retried_at_the_next_open(outage):
    alerter, clock, fake, _sent = outage
    alerter.opened(note="n")
    clock.advance(3600)
    fake.deliver = False
    assert alerter.opened(note="n") == "repeat"
    fake.deliver = True
    clock.advance(60)
    assert alerter.opened(note="n") == "repeat"  # not another hour of silence


def test_the_bibliography_breaker_alerts_once_per_outage(monkeypatch):
    from src.enrichment import bibliography_resolver as br

    clock = Clock()
    fake, sent = FakeObserve(), mock.Mock(return_value=True)
    monkeypatch.setattr(outage_alert, "observe", fake)
    monkeypatch.setattr(outage_alert, "observe_error", fake.error)
    monkeypatch.setattr(outage_alert, "publish_alert", sent)
    alerter = outage_alert.OutageAlerter(
        "bib", "openserp_breaker_open", "OpenSERP", clock=clock
    )
    monkeypatch.setattr(br, "_OPENSERP_OUTAGE", alerter)
    monkeypatch.setattr(br, "_openserp_url_in_use", lambda: "")
    monkeypatch.setattr(br, "_mark_backend_down", lambda e: None)
    monkeypatch.setattr(br, "_OPENSERP_BREAKER_THRESHOLD", 1)
    from src.utils import service_outage

    monkeypatch.setattr(service_outage, "failed", lambda *a, **k: None)
    monkeypatch.setattr(service_outage, "ok", lambda *a, **k: None)
    for _ in range(4):
        br._openserp_open_until = 0.0  # the cool-down passed
        br._openserp_transport_failed("timeout", None)
        clock.advance(400)
    assert len(fake.errors) == 1  # not one per open
    br._openserp_answered()
    clock.advance(outage_alert.SETTLE_S)
    br._openserp_answered()
    assert sent.call_args.args[0] == "WWII Pipeline: OpenSERP recovered"


def test_one_not_mergeable_alert_per_record_per_task(monkeypatch):
    from src.utils import shared_record_upload as sru

    sru._ALERTED.clear()
    err, warn = mock.Mock(), mock.Mock(return_value=2)
    monkeypatch.setattr(sru, "observe_error", err)
    monkeypatch.setattr(sru, "observe_warn_counted", warn)
    refusal = sru.NotMergeable("not_mergeable", "check the held copy")
    key = "output/bibliography/review_queue.json"
    for held in ("held/a", "held/b", "held/c"):  # a changed local copy each sync
        sru._alert_quarantine(refusal, key, held)
    assert err.call_count == 1
    assert warn.call_count == 2
    assert warn.call_args.kwargs["key"] == (key, "not_mergeable")
    assert "repeat" in warn.call_args.kwargs["note"] or "counted" in (
        warn.call_args.kwargs["note"]
    )
    sru._alert_quarantine(sru.NotMergeable("key_collision", "x"), key, "held/d")
    assert err.call_count == 2  # a different reason is its own alert


def _delivering_error(delivered=True):
    """An observe_error stand-in that reports an escalated alert as delivered (or not)."""

    def fake(*args, escalate=True, _delivered=None, **kwargs):
        if escalate and _delivered is not None:
            _delivered.append(delivered)
        return "error"

    return mock.Mock(side_effect=fake)


def test_a_failing_quarantine_move_alerts_once_per_file_per_hour(monkeypatch):
    from src.ingestion import av_scan

    clock = Clock()
    monkeypatch.setattr(av_scan, "_MOVE_ALERTS", outage_alert.RepeatWindow(3600, clock))
    s3 = mock.Mock()
    s3.head_object.side_effect = RuntimeError("denied")
    s3.copy_object.side_effect = RuntimeError("denied")
    err = _delivering_error()
    monkeypatch.setattr("src.utils.observe.observe_error", err)

    def move(src="unscanned/a.pdf"):
        return av_scan._move_object(
            s3, "b", src, "quarantine/x", alert=True, sleep=lambda s: None
        )

    for _ in range(3):  # three 15-minute drains
        assert move() is False
        clock.advance(900)
    assert move("unscanned/other.pdf") is False  # a different file: its own alert
    flags = [c.kwargs["escalate"] for c in err.call_args_list]
    assert flags == [True, False, False, True]
    clock.advance(3600)
    move()
    assert err.call_args.kwargs["escalate"] is True
    assert err.call_args.kwargs["repeats_held_back"] == 2


def test_the_drain_leftovers_are_not_escalated_per_pass(monkeypatch):
    """av.phase_drain_unscanned is logged (the stuck backstop and the end-of-run total alert):
    only the upload gate's leftovers escalate."""
    from lambda_handlers import trigger_handler as th

    err = mock.Mock()
    monkeypatch.setattr(th, "observe_error", err)
    out = mock.Mock(unscanned_keys=["a", "b"], promote_failed_keys=["a"])
    th._say_drain_left(out)
    assert [c.kwargs["escalate"] for c in err.call_args_list] == [False, False]


# --- #9 one publisher ----------------------------------------------------------------------------


def test_the_dedup_gate_notice_goes_through_publish_alert(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:t")
    sent = mock.Mock(return_value=True)
    monkeypatch.setattr(ee, "publish_alert", sent)
    monkeypatch.setattr(ee.boto3, "client", mock.Mock())
    monkeypatch.setattr(ee, "_topic_has_confirmed_sub", lambda *a: True)
    ee._notify_dedup_gate("block", "why")
    assert sent.call_args.kwargs["topic_arn"] == "arn:t"
    assert sent.call_args.kwargs["attempts"] == 3
    ee.boto3.client.return_value.publish.assert_not_called()  # no raw publish


def test_an_undelivered_gate_notice_is_said_and_never_raises(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:t")
    monkeypatch.setattr(ee, "publish_alert", mock.Mock(return_value=False))
    seen = mock.Mock()
    monkeypatch.setattr(ee, "observe", seen)
    ee._notify_dedup_gate("block", "why")
    assert seen.call_args.args[:2] == ("dedup_gate", "notify_failed")
    assert "nobody was told" in seen.call_args.kwargs["note"]


def test_the_dead_batch_submitted_notice_is_gone():
    assert not hasattr(ee, "_notify_batch_submitted")
    import inspect

    assert "notify" not in inspect.signature(ee._enqueue_from_metrics).parameters


def test_the_batch_poller_notice_goes_through_publish_alert(monkeypatch):
    from lambda_handlers import batch_poller as bp

    sent = mock.Mock(return_value=True)
    monkeypatch.setattr(bp, "publish_alert", sent)
    monkeypatch.setattr(bp, "NOTIFICATION_TOPIC_ARN", "arn:t")
    bp._notify("Batch b1 FAILED")
    assert sent.call_args.args == ("WWII Pipeline: Batch Status", "Batch b1 FAILED")
    assert sent.call_args.kwargs["topic_arn"] == "arn:t"
    assert (
        sent.call_args.kwargs["attempts"] == 3
    )  # a Lambda with time: survives one SNS blip


def test_the_systematic_failure_alert_goes_through_publish_alert(monkeypatch):
    from src.utils import validation_stats as vs

    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:t")
    sent = mock.Mock(return_value=True)
    monkeypatch.setattr(obs, "publish_alert", sent)
    cluster = {"entity": "people", "keyword": "k", "entity_total": 10, "rate": 0.5}
    vs._alert_systematic([cluster | {"count": 5}], 0.5)
    assert sent.call_args.args[0].startswith("WWII Pipeline: DATA QUALITY")
    assert sent.call_args.kwargs["topic_arn"] == "arn:t"
    sent.return_value = False
    err = mock.Mock()
    monkeypatch.setattr(obs, "observe_error", err)
    vs._alert_systematic([cluster | {"count": 5}], 0.5)  # said, not raised
    assert err.call_args.args[:2] == ("validation_stats", "alert_failed")


def test_the_freeze_notice_goes_through_publish_alert(monkeypatch):
    from src.ingestion import av_scan

    sent = mock.Mock(return_value=True)
    monkeypatch.setattr(av_scan, "publish_alert", sent)
    av_scan.freeze_submitter(
        mock.Mock(),
        "b",
        "user-1",
        key="unscanned/x",
        signature="Eicar",
        region="us-east-1",
    )
    assert sent.call_args.args[0] == "WWII Pipeline: submitter frozen (infected upload)"
    assert "user-1" in sent.call_args.args[1]


def _raw_sns_publishes(text: str) -> list:
    """Line numbers of ``<x>.publish(...)`` calls with SNS keywords (TopicArn/TargetArn/Message/
    Subject), found by AST so a variable ARN or a different keyword order is still caught.
    """
    import ast

    hits = []
    for node in ast.walk(ast.parse(text)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "publish"
            and {k.arg for k in node.keywords}
            & {"TopicArn", "TargetArn", "Message", "Subject"}
        ):
            hits.append(node.lineno)
    return hits


def test_the_raw_publish_finder_sees_variable_arns_and_any_keyword_order():
    assert _raw_sns_publishes("sns.publish(Subject='s', TopicArn=t, Message=m)") == [1]
    assert _raw_sns_publishes("c.publish(\n    Message=m,\n)") == [1]
    assert _raw_sns_publishes("publish_alert('s', 'm')") == []


def test_no_raw_sns_publish_is_left_in_the_phase3_paths():
    """Scoped to the Phase 3 / intake paths batch C converted. Other Lambdas (s3_validation_backstop,
    nat_manager, idle_backstop_reaper, dispatcher_handlers, ocr_spot_controller, phase0_video,
    phase2_handler, dedup_ui_handler) still publish directly: a separate follow-up."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    paths = [
        "ecs_entrypoint.py",
        "phase3_enrich_data.py",
        "lambda_handlers/batch_poller.py",
        "lambda_handlers/trigger_handler.py",
        "src/ingestion/av_scan.py",
        "src/ingestion/review_reject.py",
        "src/utils/shared_record_upload.py",
        "src/utils/validation_stats.py",
        "src/utils/phase3_heartbeat.py",
        "src/utils/outage_alert.py",
    ]
    for rel in paths:
        text = (root / rel).read_text(encoding="utf-8")
        assert _raw_sns_publishes(text) == [], rel
        assert "SNS_TOPIC_ARN" not in text.replace("NOTIFICATION_TOPIC_ARN", ""), rel


# --- #10 URL review notice -----------------------------------------------------------------------


def _stub_post(monkeypatch, check, held, order):
    monkeypatch.setenv("BOOK_NAME", "B")
    monkeypatch.setattr(ee, "_phase3_durable_referential_fix", lambda: check)
    monkeypatch.setattr(ee, "_quarantine_records", lambda c: None)
    monkeypatch.setattr(ee, "_clear_validation_failures", lambda: None)
    monkeypatch.setattr(ee, "_retry_or_quarantine_book", lambda c: False)
    monkeypatch.setattr(ee, "_offramp_doc_needs_review", lambda r: None)
    monkeypatch.setattr(ee, "_advance_doc_lifecycle", lambda p: None)
    monkeypatch.setattr(ee, "_finish_own_enrich_row", lambda **k: None)
    monkeypatch.setattr(ee, "_get_next_pending_enrich", lambda: "")
    monkeypatch.setattr(ee, "_remove_lock", lambda p: order.append("unlock"))
    monkeypatch.setattr(
        ee,
        "_provenance_gate",
        lambda *a, **k: order.append("gate") or (not held, ""),
    )
    monkeypatch.setattr(ee, "_phase_end_held", lambda gate, name: held)
    monkeypatch.setattr(
        ee, "_notify_url_review_pending", lambda outcome: order.append(outcome)
    )


def test_the_url_notice_comes_after_the_gate_and_carries_the_outcome(monkeypatch):
    order = []
    _stub_post(monkeypatch, ee._PostSyncCheck(False, ""), True, order)
    assert ee._post_process_phase3("phase3_enrich_data.py") == ee._OUTCOME_HELD
    assert order == [
        "gate",
        "unlock",
        ee._OUTCOME_HELD,
    ]  # never "complete" before the gate


def test_a_completed_run_passes_complete_so_no_second_notice(monkeypatch):
    order = []
    _stub_post(monkeypatch, ee._PostSyncCheck(False, ""), False, order)
    assert ee._post_process_phase3("phase3_enrich_data.py") == ee._OUTCOME_COMPLETE
    assert order[-1] == ee._OUTCOME_COMPLETE


def test_the_completion_notice_carries_the_url_finds_and_the_link(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:t")
    monkeypatch.setenv("BOOK_NAME", "B")
    monkeypatch.setenv("URL_REVIEW_URL", "https://review/urls")
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    monkeypatch.setattr(ee, "_av_section", lambda: "")
    monkeypatch.setattr(ee, "_grok_spend", lambda: 1.0)
    monkeypatch.setattr(ee, "_pending_url_finds", lambda: 4)
    sent = mock.Mock(return_value=True)
    monkeypatch.setattr(ee, "publish_alert", sent)
    ee._notify_complete("phase3_enrich_data.py", ee._OUTCOME_COMPLETE)
    body = sent.call_args.args[1]
    assert "URL finds awaiting review: 4" in body
    assert "Next: review 4 URL find(s): https://review/urls" in body


def test_a_single_find_reads_properly(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:t")
    monkeypatch.setenv("BOOK_NAME", "B")
    monkeypatch.setattr("src.enrichment.fetch_review.list_pending", lambda: [{}])
    sent = mock.Mock(return_value=True)
    monkeypatch.setattr(ee, "publish_alert", sent)
    ee._notify_url_review_pending(ee._OUTCOME_HELD)
    assert sent.call_args.args[0] == "WWII Pipeline: 1 URL find awaits review (B)"


# --- B follow-ups --------------------------------------------------------------------------------


def test_the_clean_sentence_names_links_still_not_ready():
    results = {
        "source_stats": {"people": {"enriched": 1}},
        "run_summary": {"search": {"queries_issued": 5}, "warnings": {}},
    }
    assert ps.clean_run(results) is True
    assert "no links still not ready" in ee._result_claim(results)
    results["run_summary"]["search"]["goto_still_not_ready"] = 1
    assert ps.clean_run(results) is False  # the same condition the sentence names


def test_non_dict_source_stats_do_not_crash_the_notice():
    assert ee._source_line("people", 7).startswith("\n  ? people: 7")
    assert ee._source_line("people", None).startswith("\n  ? people: None")
    assert ee._source_lines({"source_stats": ["junk"]}) == []
    lines = ee._source_lines({"source_stats": {"a": 3, "b": {"enriched": 2}}})
    assert any("✓ b: 2" in ln for ln in lines) and any("? a: 3" in ln for ln in lines)


def test_non_dict_stats_do_not_crash_the_phase_helpers():
    import phase3_enrich_data as p3

    stats = {"a": 5, "b": {"status": "error"}, "c": None, "d": {"status": "pending"}}
    assert p3._sources_with(stats, "error") == ["b"]
    assert p3._sources_with(stats, "pending") == ["d"]
    assert p3._stat_enriched(stats, "a") == 0
    assert p3._stat_enriched({"b": {"enriched": 7}}, "b") == 7
    assert ps.enriched_so_far({"a": 5, "b": {"enriched": 2}, "c": "x"}) == 2
    assert ps.enriched_so_far(None) == 0


# ---- #9 the last raw SNS publishes route through publish_alert ----------------------------


def test_trigger_anomaly_alert_goes_through_publish_alert(monkeypatch):
    from lambda_handlers import trigger_handler as th

    sent = []
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:aws:sns:us-east-1:1:t")
    monkeypatch.setattr(
        th, "publish_alert", lambda s, m, **kw: sent.append((s, m, kw)) or True
    )
    th._alert_anomaly("ocr_drop", "claim without a job for BookX")
    assert sent == [
        (
            "WWII Pipeline ANOMALY: ocr_drop",
            "Anomaly [ocr_drop] at intake:\n\nclaim without a job for BookX",
            {"topic_arn": "arn:aws:sns:us-east-1:1:t", "attempts": 3},
        )
    ]


def test_phase1_busy_notice_names_the_busy_task_and_what_to_check(monkeypatch):
    from lambda_handlers import trigger_handler as th

    sent = []
    monkeypatch.setattr(th, "CLUSTER", "dev-wwii-pipeline")
    monkeypatch.setattr(
        th, "publish_alert", lambda s, m, **kw: sent.append((s, m)) or True
    )
    th._notify_phase1_busy("dev-wwii-phase3-enrich")
    ((subject, message),) = sent
    assert subject == "WWII Pipeline: Content queued"
    assert "dev-wwii-phase3-enrich task active" in message
    assert "dev-wwii-pipeline" in message and "not stuck" in message


def test_reject_to_review_alerts_through_publish_alert(monkeypatch):
    from src.ingestion import review_reject as rr

    sent = []
    monkeypatch.setattr(
        rr, "publish_alert", lambda s, m, **kw: sent.append((s, m, kw)) or True
    )
    s3 = mock.MagicMock()
    marker = rr.reject_to_review(
        s3, "bkt", "contentrepository/x.bin", "Book_X", "wrong type", region="us-east-1"
    )
    ((subject, message, kw),) = sent
    assert subject == "WWII Pipeline: intake rejected to review"
    assert f"s3://bkt/{marker}" in message and "wrong type" in message
    assert kw == {"region": "us-east-1", "attempts": 3}


def test_reject_to_review_survives_a_failed_publish(monkeypatch):
    """publish_alert never raises; a False answer must not stop the reject."""
    from src.ingestion import review_reject as rr

    monkeypatch.setattr(rr, "publish_alert", lambda *a, **k: False)
    marker = rr.reject_to_review(
        mock.MagicMock(), "bkt", "k.bin", "B", "r", region="us-east-1"
    )
    assert marker.startswith("needs-review/intake/B-")


# ---- review follow-ups ----------------------------------------------------------------------


def test_the_busy_notice_is_sent_once_per_task_family_per_hour(monkeypatch):
    from lambda_handlers import trigger_handler as th

    sent = []
    monkeypatch.setattr(th, "_BUSY_NOTICES", outage_alert.RepeatWindow(3600, Clock()))
    monkeypatch.setattr(th, "publish_alert", lambda s, m, **kw: sent.append(m) or True)
    for _ in range(3):
        th._notify_phase1_busy("dev-wwii-phase3-enrich")
    th._notify_phase1_busy("dev-wwii-phase2")
    assert len(sent) == 2  # one per family


def test_the_heartbeat_ticks_when_the_balance_is_unreadable():
    seen = []

    def unreadable_read():
        raise grok_balance.BalanceUnreadable("http_500")

    m = grok_balance.LowBalanceMonitor(
        50.0,
        5,
        alert=lambda usd: None,
        unreadable=lambda r: None,
        read=unreadable_read,
        on_read=seen.append,
    )
    assert m.check() is None
    m2 = grok_balance.LowBalanceMonitor(
        50.0,
        5,
        alert=lambda usd: None,
        unreadable=lambda r: None,
        read=lambda: 1 / 0,
        on_read=seen.append,
    )
    assert m2.check() is None
    assert seen == [None, None]  # the time trigger still runs while xAI is down


def test_a_long_run_heartbeats_on_time_alone_with_no_balance(pub):
    clock = Clock()
    beat = _beat(clock, start=None)
    clock.advance(7 * H)
    assert beat.tick(None) is True


def test_two_heartbeats_in_one_process_share_the_interval(pub):
    clock = Clock()
    first = _beat(clock)
    clock.advance(7 * H)
    assert first.tick(100.0) is True
    rerun = hb.Heartbeat(
        None, clock() - 7 * H, 100.0, clock=clock
    )  # the retrieve re-run
    clock.advance(60)
    assert rerun.tick(100.0) is False  # not a second notice minutes later
    clock.advance(6 * H)
    assert rerun.tick(100.0) is True


def test_hostile_sidecar_values_are_coerced(pub, tmp_path, monkeypatch):
    import json

    side = tmp_path / "p.json"
    side.write_text(
        json.dumps(
            {
                "step": "x" * 500,
                "state": ["?"] * 50,
                "enriched": "lots",
                "search": {"breaker_opened": -3},
            }
        )
    )
    monkeypatch.setenv("ECS_TASK_ID", "abc; rm -rf /")
    monkeypatch.setenv("ENV_NAME", "dev")
    clock = Clock()
    _subject, body = _beat(clock, path=str(side)).message(None, 7 * H)
    step_line = next(line for line in body.splitlines() if line.startswith("Step: "))
    assert len(step_line) < 120
    assert "Entities enriched so far: unknown" in body
    assert "OpenSERP breaker opens: unknown" in body
    assert "rm -rf" not in body and "--task <task-id>" in body


def test_an_oversized_sidecar_is_ignored(tmp_path):
    side = tmp_path / "p.json"
    side.write_text('{"step": "' + "x" * (ps._PROGRESS_MAX_BYTES + 10) + '"}')
    assert ps.read_progress(side) == {}


def test_progress_writes_leave_no_temp_files(tmp_path, monkeypatch):
    side = tmp_path / "p.json"
    monkeypatch.setenv(ps.PROGRESS_ENV, str(side))
    ps.record_progress("people", "running", {})
    ps.record_progress("people", "done", {})
    assert ps.read_progress(side)["state"] == "done"
    assert [p.name for p in tmp_path.iterdir()] == ["p.json"]


def test_av_move_failures_of_different_steps_alert_separately(monkeypatch):
    from src.ingestion import av_scan

    clock = Clock()
    monkeypatch.setattr(av_scan, "_MOVE_ALERTS", outage_alert.RepeatWindow(3600, clock))
    err = _delivering_error()
    monkeypatch.setattr("src.utils.observe.observe_error", err)
    monkeypatch.setattr(av_scan, "_ensure_prefix", lambda *a: False)
    av_scan._move_infected(
        mock.Mock(), "b", "unscanned/a.pdf", "quarantine/a.pdf", "Eicar"
    )
    s3 = mock.Mock()
    s3.head_object.side_effect = RuntimeError("denied")
    s3.copy_object.side_effect = RuntimeError("denied")
    av_scan._move_object(
        s3, "b", "unscanned/a.pdf", "quarantine/x", alert=True, sleep=lambda s: None
    )
    assert [c.kwargs["escalate"] for c in err.call_args_list] == [True, True]


def test_the_retried_outcome_url_notice_reads_in_the_singular(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "B")
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:t")
    monkeypatch.setattr("src.enrichment.fetch_review.list_pending", lambda: [{"id": 1}])
    sent = mock.Mock(return_value=True)
    monkeypatch.setattr(ee, "publish_alert", sent)
    ee._notify_url_review_pending("retried")
    subject, body = sent.call_args.args
    assert subject == "WWII Pipeline: 1 URL find awaits review (B)"
    assert "outcome: retried" in body


def test_repeat_window_forget_releases_the_key_and_keeps_the_count():
    w = outage_alert.RepeatWindow(3600, Clock())
    assert w.allow("a") == (True, 0)
    assert w.allow("a") == (False, 0)
    w.forget("a")
    assert w.allow("a") == (True, 1)
    w.forget("never-seen")  # no-op


def test_an_undelivered_quarantine_move_alert_is_retried_at_the_next_drain(monkeypatch):
    from src.ingestion import av_scan

    clock = Clock()
    monkeypatch.setattr(av_scan, "_MOVE_ALERTS", outage_alert.RepeatWindow(3600, clock))
    s3 = mock.Mock()
    s3.head_object.side_effect = RuntimeError("denied")
    s3.copy_object.side_effect = RuntimeError("denied")
    err = _delivering_error(delivered=False)
    monkeypatch.setattr("src.utils.observe.observe_error", err)

    def move():
        return av_scan._move_object(
            s3, "b", "unscanned/a.pdf", "quarantine/x", alert=True, sleep=lambda s: None
        )

    move()
    clock.advance(900)
    move()  # SNS was down: the next 15-minute drain tries the alert again
    assert [c.kwargs["escalate"] for c in err.call_args_list] == [True, True]


def test_an_undelivered_infected_prefix_alert_is_retried(monkeypatch):
    from src.ingestion import av_scan

    monkeypatch.setattr(
        av_scan, "_MOVE_ALERTS", outage_alert.RepeatWindow(3600, Clock())
    )
    err = _delivering_error(delivered=False)
    monkeypatch.setattr("src.utils.observe.observe_error", err)
    monkeypatch.setattr(av_scan, "_ensure_prefix", lambda *a: False)
    for _ in range(2):
        av_scan._move_infected(
            mock.Mock(), "b", "unscanned/a.pdf", "quarantine/a", "Eicar"
        )
    assert [c.kwargs["escalate"] for c in err.call_args_list] == [True, True]


def test_an_undelivered_busy_notice_is_retried(monkeypatch):
    from lambda_handlers import trigger_handler as th

    calls = []
    monkeypatch.setattr(th, "_BUSY_NOTICES", outage_alert.RepeatWindow(3600, Clock()))
    monkeypatch.setattr(th, "publish_alert", lambda *a, **k: calls.append(1) and False)
    th._notify_phase1_busy("fam")
    th._notify_phase1_busy("fam")
    assert len(calls) == 2


def test_the_heartbeat_tick_type_matches_the_monitor():
    import typing

    hints = typing.get_type_hints(ee._heartbeat_for)
    assert (
        hints["return"]
        == typing.Optional[typing.Callable[[typing.Optional[float]], typing.Any]]
    )

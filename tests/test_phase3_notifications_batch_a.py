"""Phase 3 notification fixes, batch A (2026-12-13).

#1 one alert per stopped task: every SIGTERM stop of 2026-12-11/12 reached EventBridge (rule
   dev-wwii-task-failure, TriggeredRules 1) but the rule had no Lambda permission, so every
   delivery was a FailedInvocation and no stop alert existed. The stop alert now also names the
   run time, cause, sync result, queue state and next step.
#2 a book becoming held raises one alert; the daily reminder carries since / cause / attempts / why.
#8 the failure alert names the exit code's meaning, the stop detail, the first error, the state.
"""

import os
import re
import time
from pathlib import Path
from unittest import mock

import boto3
import pytest
import yaml
from moto import mock_aws

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import observe as obs  # noqa: E402
from src.utils import pending_queue as pq  # noqa: E402
from src.utils import stop_cause, task_marker  # noqa: E402

TABLE = "dev-wwii-api-cache"


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        yield boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )


@pytest.fixture
def held_alerts(monkeypatch):
    """The queue's alerts (observe_alert is imported where it is used)."""
    sent = []
    monkeypatch.setattr(
        "src.utils.observe.observe_alert",
        lambda scope, event, **k: sent.append((event, k)) or True,
    )
    return sent


# --- #1 root cause: the rule must be allowed to invoke the trigger -------------------------------


def _cfn():
    class Loader(yaml.SafeLoader):
        pass

    Loader.add_multi_constructor(
        "!",
        lambda loader, suffix, node: {
            suffix: (
                loader.construct_scalar(node)
                if isinstance(node, yaml.ScalarNode)
                else loader.construct_sequence(node, deep=True)
            )
        },
    )
    path = Path(__file__).resolve().parent.parent / "cloudformation" / "compute.yaml"
    return yaml.load(path.read_text(encoding="utf-8"), Loader=Loader)["Resources"]


def test_every_rule_that_targets_a_lambda_is_allowed_to_invoke_it():
    """Without an AWS::Lambda::Permission EventBridge matches the event and the invocation
    fails (FailedInvocations): the dev-wwii-task-failure rule had none, so five Phase 3 SIGTERM
    stops were never alerted."""
    res = _cfn()
    allowed = {
        (
            p["Properties"]["FunctionName"].get("Ref"),
            p["Properties"]["SourceArn"].get("GetAtt"),
        )
        for p in res.values()
        if p["Type"] == "AWS::Lambda::Permission"
        and isinstance(p["Properties"].get("SourceArn"), dict)
    }
    missing = []
    for name, rule in res.items():
        if rule["Type"] != "AWS::Events::Rule":
            continue
        for target in rule["Properties"].get("Targets", []):
            arn = target.get("Arn")
            if isinstance(arn, dict) and str(arn.get("GetAtt", "")).endswith(".Arn"):
                fn = arn["GetAtt"].split(".")[0]
                if (
                    res.get(fn, {}).get("Type") == "AWS::Lambda::Function"
                    and (
                        fn,
                        f"{name}.Arn",
                    )
                    not in allowed
                ):
                    missing.append((name, fn))
    assert not missing, missing


def test_the_task_failure_rule_permission_names_the_trigger():
    perm = _cfn()["TaskFailureRulePermission"]["Properties"]
    assert perm["FunctionName"] == {"Ref": "TriggerFunction"}
    assert perm["SourceArn"] == {"GetAtt": "TaskFailureRule.Arn"}
    assert perm["Principal"] == "events.amazonaws.com"


# --- #1 the stop alert's content -------------------------------------------------------------------


@pytest.fixture
def trigger(table, monkeypatch):
    import lambda_handlers.trigger_handler as th

    monkeypatch.setattr(th, "dynamo", table)
    monkeypatch.setattr(th, "_alert_dynamo", lambda: table)
    th.real_scheduled_check = th._handle_scheduled_check
    monkeypatch.setattr(th, "_handle_scheduled_check", lambda: {"action": "checked"})
    monkeypatch.setattr(th, "_trigger_config", lambda: {})
    alerts = []

    def capture(scope, event, note="", **k):
        alerts.append((event, note, k))
        return True

    monkeypatch.setattr(th, "observe_alert", capture)
    th.alerts = alerts
    return th


def _stopped(
    code="UserInitiated", exit_code=143, task="c4b78fce", book="USA-E-XChannel"
):
    import lambda_handlers.trigger_handler as th

    return {
        "source": "aws.ecs",
        "detail-type": "ECS Task State Change",
        "detail": {
            "taskArn": f"arn:aws:ecs:us-east-1:1:task/dev-wwii-pipeline/{task}",
            "group": f"family:{th.TASK_FAMILIES[th.PHASE3_TASK_DEF]}",
            "stopCode": code,
            "stoppedReason": "Task stopped by user",
            "startedAt": "2026-12-12T12:03:00.000Z",
            "stoppedAt": "2026-12-12T19:15:32.000Z",
            "containers": [{"exitCode": exit_code}],
            "overrides": {
                "containerOverrides": [
                    {"environment": [{"name": "BOOK_NAME", "value": book}]}
                ]
            },
        },
    }


def test_a_sigterm_stop_is_one_complete_alert(trigger, table):
    """The 2026-12-12 19:15 stop: SIGTERM, emergency sync failed, book held after the stop."""
    pq.claim_attempt(table, "USA-E-XChannel", 3, task_id="c4b78fce")
    pq.hold_for_operator(
        table, "USA-E-XChannel", "failure", "step failed 3 times", alert=False
    )
    task_marker.mark(table, "c4b78fce", sigterm=True, synced=False)
    trigger.handler(_stopped(), None)
    [(event, note, fields)] = trigger.alerts
    assert event == "task_stopped"
    assert fields["book"] == "USA-E-XChannel" and fields["task"] == "c4b78fce"
    assert "Phase 3 (enrich) STOPPED after 7h12m" in note
    assert "SIGTERM, stopCode UserInitiated, exit 143" in note
    assert "Its emergency upload FAILED" in note and "work lost" in note
    assert "HELD (failure since" in note
    assert f"`{pq.RESUME_COMMAND} USA-E-XChannel`" in note
    from src.utils.observe import NOTE_LIMIT

    assert len(note) <= NOTE_LIMIT


def test_a_stop_of_a_queued_book_says_it_relaunches(trigger, table):
    pq.claim_attempt(table, "USA-E-XChannel", 3, task_id="c4b78fce")
    task_marker.mark(table, "c4b78fce", sigterm=True, synced=True)
    trigger.handler(_stopped(), None)
    [(_, note, _)] = trigger.alerts
    assert "Its emergency upload worked" in note
    assert "queued (1 of 3 attempts used)" in note and "relaunches on its own" in note
    assert pq.RESUME_COMMAND not in note


def test_a_stop_on_the_last_attempt_warns_of_the_hold(trigger, table):
    for _ in range(3):
        pq.claim_attempt(table, "USA-E-XChannel", 9)
    task_marker.mark(table, "c4b78fce", sigterm=True, synced=True)
    trigger.handler(_stopped(), None)
    [(_, note, _)] = trigger.alerts
    assert "LAST attempt (3 of 3)" in note and pq.RESUME_COMMAND in note


def test_a_stop_without_a_queue_row_says_to_retrigger(trigger):
    trigger.handler(_stopped(code="EssentialContainerExited", exit_code=137), None)
    [(event, note, _)] = trigger.alerts
    assert event == "task_stopped_unreported"
    assert (
        "It was killed before its emergency upload" in note
        and "re-trigger the phase" in note
    )


def test_an_unreadable_queue_row_still_alerts(trigger, monkeypatch):
    broken = mock.Mock()
    broken.get_item.side_effect = RuntimeError("ddb down")
    monkeypatch.setattr(trigger, "_alert_dynamo", lambda: broken)
    facts = trigger._stop_facts(
        _stopped(code="EssentialContainerExited", exit_code=137)["detail"]
    )
    assert trigger._alert_unreported_stop(facts, {}, False) is True
    [(_, note, _)] = trigger.alerts
    assert "list` shows the book's state" in note


def test_run_time_is_formatted(trigger):
    assert trigger._duration_text(None) == "an unknown time"
    assert trigger._duration_text(300) == "5m"
    assert trigger._duration_text(7 * 3600 + 12 * 60) == "7h12m"
    assert trigger._run_seconds({"startedAt": "x", "stoppedAt": "y"}) is None


def test_emergency_sync_failed_carries_the_book(monkeypatch, caplog):
    monkeypatch.setenv("BOOK_NAME", "USA-E-XChannel")
    monkeypatch.setattr(
        ee, "_final_sync", mock.Mock(side_effect=RuntimeError("s3")), raising=True
    )
    assert ee._sync_attempt(1) is False
    assert "emergency_sync_failed status=error book=USA-E-XChannel" in caplog.text


# --- #2 the hold alert and the reminder ------------------------------------------------------------


def test_an_operator_hold_alerts_once_with_reason_attempts_and_resume(
    table, held_alerts
):
    pq.claim_attempt(table, "Utah", 3)
    assert pq.hold_for_operator(table, "Utah", "config", "bad API key")
    [(event, k)] = held_alerts
    assert event == "held" and k["book"] == "Utah" and k["cause"] == "config"
    assert k["attempts"] == 1
    note = k["note"]
    assert "bad API key" in note and "HELD" in note and "1 attempt(s)" in note
    assert f"`{pq.RESUME_COMMAND} Utah`" in note


def test_a_hold_with_its_own_alert_is_not_alerted_twice(table, held_alerts):
    pq.queue_enrich(table, "Utah")
    assert pq.hold_for_operator(table, "Utah", "validation", "quarantined", alert=False)
    assert pq.hold_for_review(table, "Utah", "x") is False  # already held: untouched
    pq.queue_enrich(table, "Omaha")
    assert pq.hold_for_review(table, "Omaha", "duplicate groups")
    assert held_alerts == []


def test_a_book_without_a_row_is_not_alerted(table, held_alerts):
    assert pq.hold_for_operator(table, "Gone", "config", "x") is False
    assert held_alerts == []


def test_defer_to_a_held_cause_alerts_unless_asked_not_to(table, held_alerts):
    pq.queue_enrich(table, "Utah")
    pq.queue_enrich(table, "Omaha")
    assert pq.defer(table, "Utah", "config", "bad model") == "config"
    assert pq.defer(table, "Omaha", "config", "bad model", alert=False) == "config"
    assert [k["book"] for _, k in held_alerts] == ["Utah"]


def test_repeated_connectivity_stops_past_the_cap_alert_once_as_a_hold(
    table, held_alerts
):
    pq.queue_enrich(table, "Utah")
    for _ in range(3):
        pq.defer(table, "Utah", "connectivity", "grok down", max_connectivity=2)
    [(event, k)] = held_alerts  # the first two are plain deferrals: nothing to do yet
    assert event == "held" and k["cause"] == "failure"
    assert "connectivity 3 times" in k["note"]


def test_the_attempt_cap_hold_has_the_refused_tasks_own_alert(table, held_alerts):
    for _ in range(4):
        attempts, allowed = pq.claim_attempt(table, "Utah", 3)
    assert allowed is False and attempts == 4
    assert held_alerts == []  # ecs_entrypoint's queue.enrich_deferred is the alert


def test_automatic_deferrals_are_not_holds(table, held_alerts):
    pq.queue_enrich(table, "Utah")
    pq.defer(table, "Utah", "funding", "credit")
    assert held_alerts == []


def test_the_daily_reminder_says_since_when_why_and_how_many_attempts(
    table, held_alerts
):
    pq.claim_attempt(table, "Utah", 3)
    pq.hold_for_operator(
        table, "Utah", "failure", "Phase 3 failed 3 times", alert=False
    )
    assert pq.remind_held(table, "enrich", ["Utah"], now=time.time())
    [(event, k)] = held_alerts
    assert event == "held_reminder"
    note = k["note"]
    assert "held since 20" in note and "cause failure" in note
    assert "1 attempt(s)" in note and "Phase 3 failed 3 times" in note
    assert f"{pq.RESUME_COMMAND} <book>" in note


def test_the_reminder_still_goes_out_when_the_rows_cannot_be_read(
    table, held_alerts, monkeypatch
):
    monkeypatch.setattr(
        pq, "deferred_rows", mock.Mock(side_effect=RuntimeError("scan"))
    )
    assert pq.remind_held(table, "enrich", ["Utah"], now=time.time())
    assert "Utah" in held_alerts[0][1]["note"]


# --- state and next-step text ----------------------------------------------------------------------


def test_state_and_next_step_texts():
    held = {
        "exists": True,
        "attempts": 2,
        "cause": "failure",
        "reason": "r",
        "deferred_at": 0,
    }
    assert pq.state_text(held, 3).startswith("HELD (failure since 1970-01-01 00:00Z")
    assert pq.RESUME_COMMAND in pq.next_step_text("B", held, 3)
    auto = dict(held, cause="funding")
    assert "retried automatically" in pq.state_text(auto, 3)
    assert "nothing to re-trigger" in pq.next_step_text("B", auto, 3)
    queued = dict(held, cause="", attempts=1)
    assert pq.state_text(queued, 3) == "queued (1 of 3 attempts used)"
    assert "nothing to run" in pq.next_step_text("B", queued, 3)
    assert "no Phase 3 queue row" in pq.state_text({"exists": False}, 3)


# --- #8 the failure alert --------------------------------------------------------------------------


@pytest.fixture
def failure(monkeypatch, tmp_path, table):
    sent = []
    monkeypatch.setattr(
        ee, "publish_alert", lambda subj, msg, **k: sent.append(msg) or True
    )
    monkeypatch.setattr(ee, "_STOP_DETAIL", tmp_path / "stop.json")
    monkeypatch.setattr(ee, "_FIRST_ERROR", tmp_path / "first_error.txt")
    monkeypatch.setattr(ee, "_av_section", lambda: "")
    monkeypatch.setattr(ee, "_mark_stop_alerted", lambda: None)
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setattr(ee, "_alert_table", lambda: table)
    monkeypatch.setattr(ee, "_config_or_empty", lambda: {})
    monkeypatch.setattr(ee, "_current_phase_script", "phase3_enrich_data.py")
    monkeypatch.setenv("BOOK_NAME", "Utah")
    obs.reset_first_error()
    yield sent
    obs.reset_first_error()


def test_the_failure_alert_names_cause_first_error_state_and_next_step(
    failure, tmp_path, table
):
    pq.claim_attempt(table, "Utah", 3)
    # the sidecar the phase process writes (stop_cause.record_stop):
    (tmp_path / "stop.json").write_text(
        '{"cause": "connectivity", "detail": "openserp: 5 consecutive failed searches"}'
    )
    # the sidecar the phase process writes (observe._note_first_error): the phase's own first error
    (tmp_path / "first_error.txt").write_text(
        "bib.openserp_down: OpenSERP /health refused"
    )
    ee._notify_failure("phase3_enrich_data.py", stop_cause.EXIT_CONNECTIVITY)
    [msg] = failure
    assert "exit code 81, Grok or OpenSERP was unreachable (connectivity)" in msg
    assert "Stop cause: connectivity - openserp: 5 consecutive failed searches" in msg
    assert "First error of this run: bib.openserp_down: OpenSERP /health refused" in msg
    assert "Book state: queued (1 of 3 attempts used)" in msg
    assert "Next: The book stays queued" in msg and "Check logs:" in msg


def test_the_failure_alert_uses_the_callers_next_step(failure, table):
    pq.claim_attempt(table, "Utah", 3)
    ee._notify_failure("phase3_enrich_data.py", 1, "Run `X` after the fix")
    [msg] = failure
    assert "Next: Run `X` after the fix." in msg and "stays queued" not in msg
    assert "the phase crashed with an unhandled error" in msg


def test_a_held_book_failure_alert_has_the_resume_command(failure, table):
    pq.claim_attempt(table, "Utah", 3)
    pq.hold_for_operator(table, "Utah", "config", "no budget", alert=False)
    ee._notify_failure("phase3_enrich_data.py", stop_cause.EXIT_CONFIG)
    assert f"{pq.RESUME_COMMAND} Utah" in failure[0] and "HELD (config" in failure[0]


def test_the_watchdog_failure_alert_reads_nothing_remote(failure, table, monkeypatch):
    monkeypatch.setattr(
        ee, "_alert_table", mock.Mock(side_effect=AssertionError("DDB read"))
    )
    ee._notify_failure("phase3_enrich_data.py", -1, av_line=False)
    assert "stalled" in failure[0] and "Book state" not in failure[0]


def test_an_unreadable_book_state_does_not_stop_the_failure_alert(
    failure, monkeypatch, caplog
):
    monkeypatch.setattr(ee, "_alert_table", mock.Mock(side_effect=RuntimeError("ddb")))
    ee._notify_failure("phase3_enrich_data.py", stop_cause.EXIT_FUNDING)
    assert "xAI credit ran out" in failure[0] and "Book state" not in failure[0]
    assert "OBSERV phase.failure_state_unreadable" in caplog.text


def test_exit_code_meanings_cover_every_stop_code():
    for code in (
        stop_cause.EXIT_FUNDING,
        stop_cause.EXIT_CONNECTIVITY,
        stop_cause.EXIT_STEP_FAILED,
        stop_cause.EXIT_DATA_CORRUPT,
        stop_cause.EXIT_CONFIG,
        137,
        143,
        -1,
    ):
        assert stop_cause.describe_exit(code) != "an unrecognised exit code"
    assert stop_cause.describe_exit(99) == "an unrecognised exit code"


def test_only_the_first_error_is_kept():
    obs.reset_first_error()
    obs.observe_error("a", "one", note="first", escalate=False)
    obs.observe_error("b", "two", note="second", escalate=False)
    obs.observe_warn("c", "three", note="a warn is not an error")
    assert obs.first_error() == "a.one: first"
    obs.reset_first_error()
    assert obs.first_error() == ""


# --- review fixes: the phase's first error reaches the wrapper ----------------------------------


def test_the_phase_process_writes_its_first_error_once(tmp_path, monkeypatch):
    path = tmp_path / "first.txt"
    monkeypatch.setenv(obs.FIRST_ERROR_ENV, str(path))
    obs.reset_first_error()
    obs.observe_error("a", "one", note="x" * 400, escalate=False)
    obs.observe_error("b", "two", note="second", escalate=False)
    text = path.read_text()
    assert text.startswith("a.one: xxx") and len(text) <= obs.FIRST_ERROR_LIMIT
    assert obs.read_first_error(path) == text
    obs.reset_first_error()


def test_the_first_error_file_is_masked_and_one_line(tmp_path, monkeypatch):
    path = tmp_path / "first.txt"
    monkeypatch.setenv(obs.FIRST_ERROR_ENV, str(path))
    obs.reset_first_error()
    obs.observe_error(
        "a", "one", note="bad\nline Authorization: Bearer abcdef123456", escalate=False
    )
    text = path.read_text()
    assert "abcdef123456" not in text and "\n" not in text
    obs.reset_first_error()


def test_an_unwritable_first_error_path_never_breaks_the_log_line(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(obs.FIRST_ERROR_ENV, str(tmp_path / "no" / "such" / "dir.txt"))
    obs.reset_first_error()
    assert obs.observe_error("a", "one", note="boom", escalate=False) == "error"
    assert obs.first_error() == "a.one: boom"  # still kept in memory
    obs.reset_first_error()


def test_a_missing_first_error_file_reads_as_empty(tmp_path):
    assert obs.read_first_error(tmp_path / "none.txt") == ""


def test_the_failure_alert_prefers_the_phases_first_error(failure, tmp_path):
    (tmp_path / "first_error.txt").write_text("bib.crash: the phase's own error")
    obs.observe_error("wrapper", "noise", note="the wrapper's", escalate=False)
    section = ee._failure_cause_section()
    assert "First error of this run: bib.crash: the phase's own error" in section
    assert "wrapper" not in section


def test_the_wrapper_fallback_is_labeled_as_the_wrappers(failure):
    obs.observe_error("wrapper", "noise", note="its own", escalate=False)
    section = ee._failure_cause_section()
    assert "First error in the ECS wrapper (not the phase): wrapper.noise" in section
    assert "First error of this run" not in section


def test_each_phase_run_clears_the_first_error_and_gets_its_path(monkeypatch, tmp_path):
    stale = tmp_path / "first.txt"
    stale.write_text("an earlier run's error")
    monkeypatch.setattr(ee, "_FIRST_ERROR", stale)
    monkeypatch.setattr(ee, "_STOP_DETAIL", tmp_path / "stop.json")
    seen = {}

    class _Proc:
        returncode = 0

        def wait(self):
            return 0

    def popen(cmd, cwd, env):
        seen["env"] = env
        assert not stale.exists()
        return _Proc()

    monkeypatch.setattr(ee.subprocess, "Popen", popen)
    ee._run_child(["true"], {})
    assert seen["env"][obs.FIRST_ERROR_ENV] == str(stale)


# --- review fixes: the reminder and the stop alert fit observe.NOTE_LIMIT -------------------------


def test_the_held_reminder_fits_the_note_limit_and_keeps_the_resume_command():
    books = [f"Book-with-a-long-name-{i:02d}" for i in range(10)]
    info = {
        b: {
            "book": b,
            "cause": "failure",
            "attempts": 3,
            "deferred_at": 1_700_000_000,
            "reason": "stopped for connectivity 4 times since the last resume: "
            + "x" * 90,
        }
        for b in books
    }
    note = pq._held_note(books, info)
    assert len(note) <= obs.NOTE_LIMIT
    assert f"`{pq.RESUME_COMMAND} <book>`" in note and note.index(
        "After the fix"
    ) < note.index("Book-with-a-long-name-00")
    assert re.search(r"\(\+\d+ more\)$", note)
    assert "Book-with-a-long-name-00" in note


def test_a_book_whose_line_does_not_fit_is_still_named():
    info = {"B": {"cause": "failure", "attempts": 1, "reason": "y" * 100}}
    note = pq._held_note(["B"], info, limit=250)
    assert note.endswith("Held: B") and len(note) <= 250


@pytest.mark.parametrize("exit_code", [143, 137])
def test_the_longest_stop_note_fits_and_keeps_the_next_step(trigger, table, exit_code):
    from src.utils.observe import NOTE_LIMIT

    pq.queue_enrich(table, "Utah")
    pq.defer(table, "Utah", "connectivity", "openserp: 5 consecutive failed searches")
    task_marker.mark(table, "c4b78fce", sigterm=True, synced=False)
    detail = _stopped(exit_code=exit_code, book="Utah")["detail"]
    detail["stoppedReason"] = "r" * 400
    facts = trigger._stop_facts(detail)
    assert len(facts["reason"]) == 160
    note = trigger._stop_note(facts, {"sigterm": True})
    assert len(note) <= NOTE_LIMIT
    assert "retried in" in note and "nothing to re-trigger" in note  # the step is whole


def test_the_stop_note_drops_the_state_and_reason_before_the_next_step(
    trigger, monkeypatch
):
    from src.utils.observe import NOTE_LIMIT

    monkeypatch.setattr(
        trigger, "_queue_parts", lambda f: ("S" * 150, "N" * 300 + " `resume` Utah.")
    )
    facts = trigger._stop_facts(_stopped(exit_code=143)["detail"])
    note = trigger._stop_note(facts, {"sigterm": True})
    assert len(note) <= NOTE_LIMIT and note.endswith("`resume` Utah.")


def test_one_sync_text_serves_both_alerts(trigger):
    facts = {"code": "UserInitiated"}
    assert trigger._sync_text(facts, {"sigterm": True, "synced": True}).startswith(
        "its emergency upload worked"
    )
    assert not hasattr(trigger, "_stop_sync_text")


# --- review fixes: hold alert wording and the rule -------------------------------------------------


def test_the_hold_alert_wording_follows_the_cause(held_alerts):
    pq.alert_held("Utah", "failure", "r", 3)
    pq.alert_held("Utah", "schema_upgrade", "r", 0)
    (_, manual), (_, release) = held_alerts
    assert (
        "until you resume it" in manual["note"] and pq.RESUME_COMMAND in manual["note"]
    )
    assert "until the hold is released" in release["note"]
    assert "resumes when the upgrade release finishes" in release["note"]
    assert "will not run until you resume" not in release["note"]


def test_a_hold_with_no_caller_alert_is_announced_once_and_a_covered_one_is_not(
    table, held_alerts
):
    pq.queue_enrich(table, "A")
    pq.queue_enrich(table, "B")
    pq.hold_for_operator(table, "A", "failure", "why")  # the default: never silent
    pq.hold_for_operator(table, "B", "failure", "why", alert=False)  # the caller alerts
    assert [k["book"] for _, k in held_alerts] == ["A"]


def test_no_production_caller_asks_for_a_hold_alert():
    """The rule: every hold in the task passes alert=False (its failure notice / quarantine alert
    is the message); the default True is for an operator script's direct hold."""
    src = Path(ee.__file__).read_text()
    assert "alert_hold" not in src and "alert=True" not in src


# --- review fixes: alert-path DynamoDB reads are bounded ------------------------------------------


def test_the_alert_path_tables_use_the_short_client_config(monkeypatch):
    from src.utils import aws_clients

    got = {}

    def fake(name=None, *, region=None, config=None, client_config=None):
        got["cfg"] = client_config
        return "table"

    monkeypatch.setattr(aws_clients, "get_dynamo_table", fake)
    assert aws_clients.get_bounded_dynamo_table("t", region="us-east-1") == "table"
    assert got["cfg"].connect_timeout == 2 and got["cfg"].read_timeout == 3
    assert got["cfg"].retries["max_attempts"] == 1
    assert ee._SIGTERM_DDB_CONFIG is aws_clients.SHORT_DDB_CONFIG


def test_the_alert_table_builders_are_bounded(monkeypatch):
    import lambda_handlers.trigger_handler as th

    built = []
    monkeypatch.setattr(
        th, "get_bounded_dynamo_table", lambda *a, **k: built.append(a) or "t"
    )
    monkeypatch.setattr(th, "_ALERT_DYNAMO", None)
    assert th._alert_dynamo() == "t" and th._alert_dynamo() == "t"
    assert len(built) == 1  # once per container
    monkeypatch.setattr(
        ee, "get_bounded_dynamo_table", lambda *a, **k: built.append(a) or "e"
    )
    assert ee._alert_table() == "e"


# --- review fixes: both rules firing for one stop ---------------------------------------------------


def test_both_rules_for_one_stop_report_once_and_launch_once(
    trigger, table, monkeypatch
):
    """SpotTerminationRule and TaskFailureRule deliver the same stop: one alert, and the recovery
    (stale-lock check + queue drain) of the second delivery launches nothing more."""
    monkeypatch.setattr(
        trigger, "_handle_scheduled_check", trigger.real_scheduled_check
    )
    monkeypatch.setattr(trigger, "_release_credit_holds", lambda: None)
    monkeypatch.setattr(trigger, "_launch_held", lambda *a, **k: False)
    monkeypatch.setattr(trigger, "_cancel_delayed_teardown", lambda: None)
    monkeypatch.setattr(trigger, "_fire_nat_warmup", lambda family: None)
    launched = []
    monkeypatch.setattr(trigger, "_launch_ecs_task", lambda *a, **k: launched.append(a))
    # the worst case: ECS lists no RUNNING task, even right after the launch
    monkeypatch.setattr(
        trigger, "ecs", mock.Mock(list_tasks=lambda **k: {"taskArns": []})
    )
    pq.queue_enrich(table, "Utah")
    task_marker.mark(table, "c4b78fce", sigterm=True, synced=True)
    event = _stopped(book="Utah")
    event["detail"]["stoppedReason"] = "Your Spot Task was interrupted"
    trigger.handler(event, None)  # SpotTerminationRule
    trigger.handler(event, None)  # TaskFailureRule, same task
    assert len(trigger.alerts) == 1
    assert (
        len(launched) == 1
    )  # the second recovery found the lock held (fresh): no relaunch
    assert table.get_item(
        Key={"cache_key": "lock#" + trigger.TASK_FAMILIES[trigger.PHASE3_TASK_DEF]}
    ).get("Item")

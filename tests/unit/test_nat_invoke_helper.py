"""code-lambda-ecs M2: every synchronous nat-manager invoke goes through ``nat_lease`` (read timeout
above the callee's 300 s, no botocore retries, FunctionError checked)."""

import io
import json
import os
from unittest import mock

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("ENV_NAME", "dev")

from src.utils import nat_lease  # noqa: E402


def _lam(body=b'{"status": "ready"}', function_error=None):
    lam = mock.Mock()
    resp = {"Payload": io.BytesIO(body)}
    if function_error:
        resp["FunctionError"] = function_error
    lam.invoke.return_value = resp
    return lam


def test_the_client_outwaits_the_callee_and_never_retries(monkeypatch):
    seen = {}
    monkeypatch.setattr("boto3.client", lambda name, **k: seen.update(name=name, **k))
    nat_lease.nat_manager_client()
    cfg = seen["config"]
    assert seen["name"] == "lambda"
    assert cfg.read_timeout > 300  # nat-manager's Timeout (compute.yaml)
    assert cfg.retries["max_attempts"] == 1


def test_invoke_returns_the_answer_and_names_the_function():
    lam = _lam()
    out = nat_lease.invoke_nat_manager(
        {"action": "create"}, env_name="prod", client=lam
    )
    assert out == {"status": "ready"}
    kw = lam.invoke.call_args.kwargs
    assert kw["FunctionName"] == "prod-wwii-nat-manager"
    assert kw["InvocationType"] == "RequestResponse"
    assert json.loads(kw["Payload"]) == {"action": "create"}


def test_a_function_error_is_none_and_said(monkeypatch):
    said = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted",
        lambda scope, event, **kw: said.append((scope, event, kw)),
    )
    lam = _lam(
        b'{"errorMessage": "boom secret-value", "errorType": "KeyError", '
        b'"stackTrace": ["File x.py line 3"]}',
        function_error="Unhandled",
    )
    assert nat_lease.invoke_nat_manager({"action": "create"}, client=lam) is None
    scope, event, kw = said[0]
    assert (scope, event, kw["action"]) == ("nat", "manager_function_error", "create")
    # the error TYPE only: the message and the stack trace can carry values
    assert kw["error"] == "KeyError" and "detail" not in kw and kw["note"]
    assert "boom" not in str(kw) and "stackTrace" not in str(kw)


def test_a_non_json_answer_is_an_empty_dict():
    assert nat_lease.invoke_nat_manager({"action": "x"}, client=_lam(b"nope")) == {}
    assert nat_lease.invoke_nat_manager({"action": "x"}, client=_lam(b"[1]")) == {}


def test_an_invoke_error_is_raised_for_the_caller_to_decide():
    lam = mock.Mock()
    lam.invoke.side_effect = RuntimeError("read timeout")
    with pytest.raises(RuntimeError):
        nat_lease.invoke_nat_manager({"action": "create"}, client=lam)


# --- the call sites ---------------------------------------------------------------------------


def test_batch_poller_submit_does_not_start_a_task_after_a_failed_create(monkeypatch):
    from lambda_handlers import batch_poller

    monkeypatch.setattr(batch_poller, "_credit_hold_reply", lambda p, b: {})
    monkeypatch.setattr(nat_lease, "invoke_nat_manager", lambda *a, **k: None)
    errors = []
    monkeypatch.setattr(
        batch_poller, "observe_error", lambda s, e, **kw: errors.append((e, kw))
    )
    ecs = mock.Mock()
    monkeypatch.setattr(batch_poller.boto3, "client", lambda *a, **k: ecs)
    out = batch_poller._handle_submit({"phase": "phase3", "book": "B"})
    assert "FunctionError" in out["error"]
    ecs.run_task.assert_not_called()
    assert errors[0][0] == "submit_nat_create_failed" and errors[0][1]["note"]


def test_batch_poller_submit_does_not_start_a_task_when_the_invoke_raises(monkeypatch):
    from lambda_handlers import batch_poller

    monkeypatch.setattr(batch_poller, "_credit_hold_reply", lambda p, b: {})

    def boom(*a, **k):
        raise RuntimeError("timeout")

    monkeypatch.setattr(nat_lease, "invoke_nat_manager", boom)
    errors = []
    monkeypatch.setattr(
        batch_poller, "observe_error", lambda s, e, **kw: errors.append(e)
    )
    ecs = mock.Mock()
    monkeypatch.setattr(batch_poller.boto3, "client", lambda *a, **k: ecs)
    assert "networking failed" in batch_poller._handle_submit({"book": "B"})["error"]
    ecs.run_task.assert_not_called()
    assert errors == ["submit_nat_invoke_failed"]


def test_batch_poller_wait_for_nat_never_outruns_the_lambda(monkeypatch):
    import time

    from lambda_handlers import batch_poller

    monkeypatch.setattr(batch_poller, "_DEADLINE", [time.time() + 90])
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = {"NatGateways": []}
    monkeypatch.setattr(batch_poller.boto3, "client", lambda *a, **k: ec2)
    slept = []
    monkeypatch.setattr(batch_poller.time, "sleep", slept.append)
    batch_poller._wait_for_nat(180)
    assert len(slept) <= 3  # 90 s left - 60 s margin = 30 s, not 180 s


def test_batch_poller_wait_for_nat_says_a_failed_check(monkeypatch):
    from lambda_handlers import batch_poller

    monkeypatch.setattr(batch_poller, "_DEADLINE", [0.0])
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.side_effect = RuntimeError("denied")
    monkeypatch.setattr(batch_poller.boto3, "client", lambda *a, **k: ec2)
    monkeypatch.setattr(batch_poller.time, "sleep", lambda s: None)
    said = []
    monkeypatch.setattr(
        batch_poller,
        "observe_warn_counted",
        lambda s, e, **kw: said.append((e, kw["note"])),
    )
    batch_poller._wait_for_nat(10)
    assert said and said[0][0] == "nat_check_failed" and said[0][1]


def test_nat_teardown_uses_the_helper_and_alerts_a_function_error(monkeypatch):
    import lambda_handlers.nat_teardown as nt

    calls = []

    def fake(request, **kw):
        calls.append((request, kw))
        return None

    monkeypatch.setattr(nat_lease, "invoke_nat_manager", fake)
    errors = []
    monkeypatch.setattr(nt, "observe_error", lambda s, e, **kw: errors.append((e, kw)))
    ctx = mock.Mock(get_remaining_time_in_millis=lambda: 200_000)
    out = nt._teardown(ctx)
    assert calls[0][0] == {"action": "delete"}
    assert calls[0][1]["read_timeout_s"] == 180  # never past this Lambda's own deadline
    assert out["nat_manager_status"] == "function_error"
    assert errors[0][0] == "delete_failed" and "billing" in errors[0][1]["note"]


def test_nat_teardown_read_timeout_is_not_a_second_delete(monkeypatch):
    import lambda_handlers.nat_teardown as nt

    n = []

    def fake(request, **kw):
        n.append(1)
        raise TimeoutError("read timeout")

    monkeypatch.setattr(nat_lease, "invoke_nat_manager", fake)
    warns = []
    monkeypatch.setattr(nt, "observe_warn", lambda s, e, **kw: warns.append(e))
    failed = []
    monkeypatch.setattr(nt, "_failed_attempt", lambda *a: failed.append(a))
    out = nt._teardown(None, "123")
    assert failed == [("delete_unconfirmed", "123")]  # re-armed, marker left
    assert n == [1] and out["nat_manager_status"] is None  # one invoke, no retry
    assert warns == ["delete_unconfirmed"]


def test_nat_teardown_alerts_an_incomplete_delete(monkeypatch):
    import lambda_handlers.nat_teardown as nt

    monkeypatch.setattr(
        nat_lease,
        "invoke_nat_manager",
        lambda *a, **k: {"status": "delete_failed", "endpoints": ["e1"]},
    )
    errors = []
    monkeypatch.setattr(nt, "observe_error", lambda s, e, **kw: errors.append((e, kw)))
    monkeypatch.setattr(nt, "_failed_attempt", lambda *a: None)
    nt._teardown(None)
    assert errors[0][0] == "delete_incomplete" and errors[0][1]["endpoints"] == "e1"


def test_the_task_entrypoint_uses_the_helper(monkeypatch):
    import ecs_entrypoint as ee

    seen = {}

    def fake(request, **kw):
        seen.update(request=request, **kw)
        return None

    monkeypatch.setattr(nat_lease, "invoke_nat_manager", fake)
    monkeypatch.setenv("ENV_NAME", "stg")
    assert ee._invoke_nat_manager({"action": "create"}) is None
    assert seen["request"] == {"action": "create"} and seen["env_name"] == "stg"


# --- fix/lambda-ecs round 1 MAJOR 1: the read timeout stays below what is left of the Lambda --


@pytest.mark.parametrize(
    "left,margin,expected",
    [
        (None, 60, 310),  # no deadline known: nat-manager's own timeout
        (300, 60, 240),  # a fresh 300 s poller: below the Lambda, 60 s kept
        (500, 60, 310),  # never above nat-manager's timeout
        (90, 60, 30),  # the floor, when it fits
        (89, 60, 0),  # it does not fit: no invoke
        (70, 60, 0),
        (10, 60, 0),
        (30.9, 0, 30),
        (200, 20, 180),  # the teardown decider's margin
    ],
)
def test_read_timeout_for_stays_below_the_callers_remaining_time(
    left, margin, expected
):
    assert nat_lease.read_timeout_for(left, margin) == expected


@pytest.mark.parametrize("remaining", [300, 200, 120])
def test_batch_poller_create_calls_pass_a_timeout_below_the_remaining_time(
    monkeypatch, remaining
):
    """Both call sites (_handle_submit and _trigger_retrieve) pass read_timeout_s."""
    import time

    from lambda_handlers import batch_poller

    monkeypatch.setattr(batch_poller, "_DEADLINE", [time.time() + remaining])
    monkeypatch.setattr(batch_poller, "_credit_hold_reply", lambda p, b: {})
    monkeypatch.setattr(batch_poller, "_claim_retrieve", lambda b: True)
    monkeypatch.setattr(batch_poller, "_get_network_config", lambda: {})
    monkeypatch.setattr(batch_poller, "_wait_for_nat", lambda *a: None)
    monkeypatch.setattr(batch_poller, "_notify", lambda *a: None)
    monkeypatch.setattr(batch_poller, "_release_retrieve", lambda *a: None)
    monkeypatch.setattr(batch_poller, "_hold_retrieve", lambda *a: True)
    ecs = mock.Mock()
    ecs.run_task.return_value = {"tasks": [{"taskArn": "t"}], "failures": []}
    monkeypatch.setattr(batch_poller.boto3, "client", lambda *a, **k: ecs)
    timeouts = []

    def fake(request, **kw):
        timeouts.append(kw["read_timeout_s"])
        return {"status": "ready"}

    monkeypatch.setattr(nat_lease, "invoke_nat_manager", fake)
    batch_poller._handle_submit({"book": "B"})
    batch_poller._trigger_retrieve({"batch_id": "b1", "book": "B"})
    assert len(timeouts) == 2
    for t in timeouts:
        assert t < remaining and t <= nat_lease.NAT_MANAGER_READ_TIMEOUT_S
        want = max(30, min(310, remaining - batch_poller._DEADLINE_MARGIN_S))
        assert want - 3 <= t <= want  # a moment of the test's own time has passed


def test_nat_teardown_uses_the_shared_timeout_helper():
    import lambda_handlers.nat_teardown as nt

    assert not hasattr(nt, "_delete_read_timeout_s")  # one helper, in nat_lease


# --- round 2 MINOR: the text the NatLeaseFailures metric filter counts -----------------------


def test_a_failed_lease_logs_the_filtered_text_once_per_failure(monkeypatch, caplog):
    """cloudformation/events.yaml NatLeaseFailures counts the text "Failed to acquire NAT lease":
    one line per failure (not throttled), so the alarm (5 in 5 min) can fire."""
    import logging

    boom = mock.Mock()
    boom.put_item.side_effect = RuntimeError("denied")
    monkeypatch.setattr(nat_lease, "_table", lambda region=None: boom)
    with caplog.at_level(logging.WARNING):
        for n in range(12):  # past the counted warning's 1st-and-every-10th throttle
            assert nat_lease.acquire_lease(task_id=f"t{n}") is False
    lines = [
        r for r in caplog.records if "Failed to acquire NAT lease" in r.getMessage()
    ]
    assert len(lines) == 12
    assert lines[0].getMessage() == "Failed to acquire NAT lease: t0 (RuntimeError)"


def test_the_events_template_filters_on_that_exact_text():
    import pathlib

    text = (
        pathlib.Path(__file__).parents[2] / "cloudformation/events.yaml"
    ).read_text()
    assert "FilterPattern: '\"Failed to acquire NAT lease\"'" in text


@pytest.mark.parametrize("remaining", [85, 60, 20])
def test_the_poller_skips_the_create_and_reports_not_ready_when_no_time_fits(
    monkeypatch, remaining
):
    import time

    from lambda_handlers import batch_poller

    monkeypatch.setattr(batch_poller, "_DEADLINE", [time.time() + remaining])
    monkeypatch.setattr(batch_poller, "_credit_hold_reply", lambda p, b: {})
    invoked = mock.Mock()
    monkeypatch.setattr(nat_lease, "invoke_nat_manager", invoked)
    seen = []
    monkeypatch.setattr(
        batch_poller, "observe_error", lambda s, e, **kw: seen.append(e)
    )
    out = batch_poller._handle_submit({"book": "B"})
    assert out["status"] == "not_ready" and seen == ["submit_nat_no_time"]
    invoked.assert_not_called()


def test_the_retrieve_skips_the_create_when_no_time_fits_and_waits_instead(monkeypatch):
    import time

    from lambda_handlers import batch_poller

    monkeypatch.setattr(batch_poller, "_DEADLINE", [time.time() + 50])
    monkeypatch.setattr(batch_poller, "_claim_retrieve", lambda b: True)
    monkeypatch.setattr(batch_poller, "_get_network_config", lambda: {})
    waited = mock.Mock()
    monkeypatch.setattr(batch_poller, "_wait_for_nat", waited)
    monkeypatch.setattr(batch_poller, "_notify", lambda *a: None)
    monkeypatch.setattr(batch_poller, "_release_retrieve", lambda *a: None)
    monkeypatch.setattr(batch_poller, "_hold_retrieve", lambda *a: True)
    ecs = mock.Mock()
    ecs.run_task.return_value = {"tasks": [{"taskArn": "t"}], "failures": []}
    monkeypatch.setattr(batch_poller.boto3, "client", lambda *a, **k: ecs)
    invoked = mock.Mock()
    monkeypatch.setattr(nat_lease, "invoke_nat_manager", invoked)
    batch_poller._trigger_retrieve({"batch_id": "b1", "book": "B"})
    invoked.assert_not_called()
    waited.assert_called_once()


def test_the_teardown_skips_the_delete_and_reports_not_ready_when_no_time_fits(
    monkeypatch,
):
    import lambda_handlers.nat_teardown as nt

    invoked = mock.Mock()
    monkeypatch.setattr("src.utils.nat_lease.invoke_nat_manager", invoked)
    ctx = mock.Mock(
        get_remaining_time_in_millis=lambda: (nt.TEARDOWN_MARGIN_S + 5) * 1000
    )
    out = nt._teardown(ctx)
    assert out == {"action": "delete", "nat_manager_status": "not_ready"}
    invoked.assert_not_called()


@pytest.fixture(autouse=True)
def _no_aws_marker_or_recheck(monkeypatch):
    """nat_teardown's failure path writes a DynamoDB marker and arms a scheduler recheck. These
    tests assert other things, so neither may reach AWS (test_nat_teardown.py covers them).
    """
    import lambda_handlers.nat_teardown as nt

    monkeypatch.setattr(nt, "get_dynamo_table", lambda region=None: mock.MagicMock())
    monkeypatch.setattr(nt, "_schedule_recheck", lambda account_id: None)

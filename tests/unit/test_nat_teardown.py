"""nat_teardown cron decider — the SOLE NAT teardown owner.

Verifies the owner's model: do NOTHING while the queue has work OR a container is
processing (recheck in 10 min); tear down ONLY when queue empty AND no container; and
never tear down on uncertainty.
"""

import os
import sys
from unittest.mock import MagicMock, patch

os.environ.setdefault("ENV_NAME", "dev")
os.environ.setdefault("AWS_REGION", "us-east-1")

import lambda_handlers.nat_teardown as nt  # noqa: E402


def _ec2_with_nat(present: bool):
    ec2 = MagicMock()
    ec2.describe_nat_gateways.return_value = {
        "NatGateways": [{"NatGatewayId": "nat-1"}] if present else []
    }
    return ec2


def test_no_nat_does_nothing():
    with (
        patch("boto3.client", return_value=_ec2_with_nat(False)),
        patch.object(nt, "_ddb_networking_signal", return_value=True),
    ):
        out = nt.handler({})
    assert out["action"] == "none"
    assert "already down" in out["reason"]


def test_demand_present_reschedules_recheck_not_teardown():
    """Queue work / running container present -> recheck in 10 min, NEVER delete."""
    with (
        patch("boto3.client", return_value=_ec2_with_nat(True)),
        patch.object(nt, "_ddb_networking_signal", return_value=True),
        patch("lambda_handlers.nat_manager._nat_demand_present", return_value=True),
        patch.object(nt, "_schedule_recheck") as sched,
        patch.object(nt, "_teardown") as teardown,
    ):
        out = nt.handler({})
    assert out["action"] == "recheck"
    sched.assert_called_once()
    teardown.assert_not_called()  # phases/queue-busy must NEVER tear down


def test_idle_tears_down():
    """Queue empty AND no container -> tear down (invoke nat_manager delete)."""
    with (
        patch("boto3.client", return_value=_ec2_with_nat(True)),
        patch.object(nt, "_ddb_networking_signal", return_value=True),
        patch("lambda_handlers.nat_manager._nat_demand_present", return_value=False),
        patch.object(nt, "_containers_busy", return_value=False),
        patch.object(nt, "_teardown", return_value={"action": "delete"}) as teardown,
        patch.object(nt, "_schedule_recheck") as sched,
    ):
        out = nt.handler({})
    assert out["action"] == "delete"
    teardown.assert_called_once()
    sched.assert_not_called()


def test_ddb_signal_false_exits_without_ec2():
    """Free-endpoint pre-gate: when DynamoDB shows no lease/batch/lock, exit BEFORE any
    EC2 call (the dynamic ec2 endpoint is gone while NAT is down)."""
    ec2 = MagicMock()
    with (
        patch("boto3.client", return_value=ec2),
        patch.object(nt, "_ddb_networking_signal", return_value=False),
    ):
        out = nt.handler({})
    assert out["action"] == "none"
    assert "ddb" in out["reason"]
    ec2.describe_nat_gateways.assert_not_called()  # never touched EC2


def test_error_is_failsafe_no_teardown():
    """Any error -> no teardown (never destroy on uncertainty)."""
    with patch("boto3.client", side_effect=RuntimeError("boom")):
        out = nt.handler({})
    assert out["action"] == "none"
    assert "error" in out["reason"]


def test_schedule_recheck_rearms_on_conflict():
    """The 10-min re-arm must UPDATE (not leave) a conflicting one-shot so the recheck
    chain is deterministic — exercises _schedule_recheck itself (not mocked)."""
    import datetime as _dt

    sched = MagicMock()
    sched.exceptions.ConflictException = type("Conflict", (Exception,), {})
    sched.exceptions.ResourceNotFoundException = type("NotFound", (Exception,), {})
    sched.create_schedule.side_effect = sched.exceptions.ConflictException()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {"Account": "123456789012"}

    def _client(name, **kw):
        return {"scheduler": sched, "sts": sts}[name]

    with patch("boto3.client", side_effect=_client):
        nt._schedule_recheck("123456789012")
    # Conflict -> must re-arm via update_schedule (deterministic chain), not silently leave it.
    sched.update_schedule.assert_called_once()
    assert "nat-teardown-recheck" in sched.update_schedule.call_args.kwargs["Name"]


# --- a failed teardown re-arms the recheck and leaves a marker the DynamoDB gate honours ---------

import time  # noqa: E402

import pytest  # noqa: E402


class _Table:
    """The cache table rows nat_teardown touches: put/delete by key, and scan_prefix reads."""

    def __init__(self, items=()):
        self.items = {i["cache_key"]: dict(i) for i in items}

    def put_item(self, Item):
        self.items[Item["cache_key"]] = dict(Item)

    def delete_item(self, Key):
        self.items.pop(Key["cache_key"], None)

    def scan(self, **kw):
        prefixes = [
            v
            for k, v in kw["ExpressionAttributeValues"].items()
            if k.startswith(":scan_prefix")
        ]
        rows = [
            i
            for i in self.items.values()
            if any(i["cache_key"].startswith(p) for p in prefixes)
        ]
        return {"Items": rows}


@pytest.fixture
def table(monkeypatch):
    t = _Table()
    monkeypatch.setattr(nt, "get_dynamo_table", lambda region=None: t)
    return t


def _teardown_with(answer=None, exc=None, remaining_ms=300_000):
    ctx = MagicMock()
    ctx.get_remaining_time_in_millis.return_value = remaining_ms
    with (
        patch("src.utils.nat_lease.invoke_nat_manager") as inv,
        patch.object(nt, "_schedule_recheck") as sched,
    ):
        if exc:
            inv.side_effect = exc
        else:
            inv.return_value = answer
        out = nt._teardown(ctx, "123456789012")
    return out, sched


@pytest.mark.parametrize(
    "case,answer,exc,remaining_ms,reason",
    [
        ("no_time", None, None, 5_000, "delete_no_time"),
        ("unconfirmed", None, TimeoutError("read"), 300_000, "delete_unconfirmed"),
        ("function_error", None, None, 300_000, "function_error"),
        (
            "incomplete",
            {"status": "delete_failed", "endpoints": ["vpce-1"]},
            None,
            300_000,
            "delete_incomplete",
        ),
    ],
)
def test_every_failed_attempt_rearms_the_recheck_and_leaves_the_marker(
    table, case, answer, exc, remaining_ms, reason
):
    out, sched = _teardown_with(answer, exc, remaining_ms)
    sched.assert_called_once_with("123456789012")
    row = table.items[nt.FAILED_MARKER_KEY]
    assert row["reason"] == reason and row["ttl"] > time.time()
    assert out["action"] == "delete"


def test_a_clean_delete_neither_rearms_nor_keeps_a_marker(table):
    table.put_item({"cache_key": nt.FAILED_MARKER_KEY, "ttl": int(time.time()) + 99})
    out, sched = _teardown_with({"status": "deleted"})
    assert out["nat_manager_status"] == "deleted"
    sched.assert_not_called()
    assert nt.FAILED_MARKER_KEY not in table.items


def test_a_marker_write_failure_still_rearms_the_recheck(monkeypatch):
    broken = MagicMock()
    broken.put_item.side_effect = RuntimeError("denied")
    monkeypatch.setattr(nt, "get_dynamo_table", lambda region=None: broken)
    _out, sched = _teardown_with(None)
    sched.assert_called_once()


def test_the_ddb_gate_reads_nothing_to_do_without_a_marker(table):
    assert nt._ddb_networking_signal() is False


def test_a_live_marker_opens_the_gate_and_an_expired_one_does_not(table):
    table.put_item({"cache_key": nt.FAILED_MARKER_KEY, "ttl": int(time.time()) + 600})
    assert nt._ddb_networking_signal() is True
    table.put_item({"cache_key": nt.FAILED_MARKER_KEY, "ttl": int(time.time()) - 1})
    assert nt._ddb_networking_signal() is False


def test_an_idle_nat_left_up_by_a_failed_attempt_is_deleted_next_run(table):
    """No lease/lock/batch rows, only the marker: the gate falls through, the EC2 check finds the
    NAT, nothing runs, so the NAT is deleted (and the marker cleared by the clean delete).
    """
    table.put_item({"cache_key": nt.FAILED_MARKER_KEY, "ttl": int(time.time()) + 600})
    ctx = MagicMock()
    ctx.invoked_function_arn = "arn:aws:lambda:us-east-1:123456789012:function:f"
    ctx.get_remaining_time_in_millis.return_value = 300_000
    with (
        patch("boto3.client", return_value=_ec2_with_nat(True)),
        patch("lambda_handlers.nat_manager._nat_demand_present", return_value=False),
        patch.object(nt, "_containers_busy", return_value=False),
        patch(
            "src.utils.nat_lease.invoke_nat_manager", return_value={"status": "deleted"}
        ) as inv,
        patch.object(nt, "_schedule_recheck"),
    ):
        out = nt.handler({"source": "recheck"}, ctx)
    inv.assert_called_once()
    assert out["action"] == "delete" and out["nat_manager_status"] == "deleted"
    assert nt.FAILED_MARKER_KEY not in table.items


@pytest.mark.parametrize("busy", ["demand", "container"])
def test_a_marker_never_lets_the_nat_be_deleted_while_demand_exists(table, busy):
    table.put_item({"cache_key": nt.FAILED_MARKER_KEY, "ttl": int(time.time()) + 600})
    with (
        patch("boto3.client", return_value=_ec2_with_nat(True)),
        patch(
            "lambda_handlers.nat_manager._nat_demand_present",
            return_value=busy == "demand",
        ),
        patch.object(nt, "_containers_busy", return_value=busy == "container"),
        patch("src.utils.nat_lease.invoke_nat_manager") as inv,
        patch.object(nt, "_schedule_recheck") as sched,
    ):
        out = nt.handler({"source": "recheck"}, None)
    inv.assert_not_called()
    sched.assert_called_once()
    assert out["action"] == "recheck"


def test_a_marker_for_a_nat_that_is_already_down_is_cleared(table):
    table.put_item({"cache_key": nt.FAILED_MARKER_KEY, "ttl": int(time.time()) + 600})
    with patch("boto3.client", return_value=_ec2_with_nat(False)):
        out = nt.handler({}, None)
    assert "already down" in out["reason"]
    assert nt.FAILED_MARKER_KEY not in table.items

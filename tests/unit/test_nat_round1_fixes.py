"""fix/lambda-ecs round 1 (security H1/M1/M2/M3/L1, code MINORs): nat-manager tags and releases only
its own Elastic IPs, refuses a forged ``force``, counts failed creates, and does not wait on a
failover; its waits and repeated faults are counted or said once a day."""

import os
import time
from unittest import mock

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from lambda_handlers import nat_manager as nm  # noqa: E402


def _tag():
    """Read at call time: another test may reload the module with a different ENV_NAME."""
    return [{"Key": "ManagedBy", "Value": nm.MANAGED_TAG}]


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        tbl = boto3.resource("dynamodb", region_name="us-east-1").Table("t")
        monkeypatch.setattr(nm, "_az_table", lambda: tbl)
        monkeypatch.setattr(nm, "_DEADLINE", [0.0])
        yield tbl


@pytest.fixture
def seen(monkeypatch):
    out = []
    for name in ("observe_warn", "observe_error", "observe_warn_counted"):
        monkeypatch.setattr(
            nm,
            name,
            lambda scope, event, _n=name, **kw: out.append((_n, event, kw)),
        )
    monkeypatch.setattr(
        nm,
        "observe_error_daily",
        lambda _t, scope, event, **kw: out.append(("observe_error_daily", event, kw)),
    )
    return out


def _addr(alloc, tags=None, associated=False):
    addr = {"AllocationId": alloc, "Tags": _tag() if tags is None else list(tags)}
    if associated:
        addr["AssociationId"] = "eipassoc-1"
    return addr


def _row(table, key):
    return table.get_item(Key={"cache_key": key}).get("Item")


# --- H1: the address is tagged when allocated ---------------------------------------------------


def test_the_address_is_tagged_managed_by_when_it_is_allocated(table, monkeypatch):
    monkeypatch.setattr(nm, "PUBLIC_SUBNETS", ["subnet-a"])
    ec2 = mock.Mock()
    ec2.describe_addresses.return_value = {"Addresses": []}
    ec2.allocate_address.return_value = {"AllocationId": "eipalloc-1"}
    ec2.create_nat_gateway.return_value = {"NatGateway": {"NatGatewayId": "nat-1"}}
    assert nm._create_nat(ec2, "subnet-a") == "nat-1"
    spec = ec2.allocate_address.call_args.kwargs["TagSpecifications"]
    assert spec == [{"ResourceType": "elastic-ip", "Tags": _tag()}]


# --- H1: release only when unassociated AND tagged -----------------------------------------------


def _ec2_with(addr=None, describe_error=None):
    ec2 = mock.Mock()
    if describe_error:
        ec2.describe_addresses.side_effect = describe_error
    else:
        ec2.describe_addresses.return_value = {"Addresses": [addr] if addr else []}
    return ec2


def test_a_tagged_unassociated_address_is_released(seen):
    ec2 = _ec2_with(_addr("eip-1"))
    assert nm._release_managed_eip(ec2, "eip-1") == "released"
    ec2.describe_addresses.assert_called_once_with(AllocationIds=["eip-1"])
    ec2.release_address.assert_called_once_with(AllocationId="eip-1")


def test_an_associated_address_is_not_released_and_stays_pending(seen):
    ec2 = _ec2_with(_addr("eip-1", associated=True))
    assert nm._release_managed_eip(ec2, "eip-1") == "pending"
    ec2.release_address.assert_not_called()


@pytest.mark.parametrize(
    "tags",
    [[], [{"Key": "ManagedBy", "Value": "someone-else"}], [{"Key": "x", "Value": "y"}]],
)
def test_an_address_not_tagged_ours_is_dropped_with_an_actionable_warning(seen, tags):
    ec2 = _ec2_with(_addr("eip-9", tags=tags))
    assert nm._release_managed_eip(ec2, "eip-9") == "dropped"
    ec2.release_address.assert_not_called()
    kind, event, kw = seen[0]
    assert (kind, event, kw["allocation"]) == (
        "observe_warn_counted",
        "eip_not_ours",
        "eip-9",
    )
    assert "EC2 console" in kw["note"] and nm.MANAGED_TAG in kw["note"]


def test_an_address_that_is_gone_counts_as_released(seen):
    gone = ClientError(
        {"Error": {"Code": "InvalidAllocationID.NotFound", "Message": "x"}},
        "DescribeAddresses",
    )
    ec2 = _ec2_with(describe_error=gone)
    assert nm._release_managed_eip(ec2, "eip-2") == "released"
    ec2.release_address.assert_not_called()


def test_the_retry_drops_an_untagged_row_and_keeps_an_associated_one(table, seen):
    nm._record_pending_eip(table, "eip-untagged")
    nm._record_pending_eip(table, "eip-busy")
    nm._record_pending_eip(table, "eip-ours")
    ec2 = mock.Mock()
    book = {
        "eip-untagged": _addr("eip-untagged", tags=[]),
        "eip-busy": _addr("eip-busy", associated=True),
        "eip-ours": _addr("eip-ours"),
    }
    ec2.describe_addresses.side_effect = lambda AllocationIds: {
        "Addresses": [book[AllocationIds[0]]]
    }
    assert nm._retry_pending_eip_releases(ec2, table) == 1
    assert _row(table, "nat#eip#eip-untagged") is None  # dropped, said
    assert _row(table, "nat#eip#eip-busy") is not None  # retried later
    assert _row(table, "nat#eip#eip-ours") is None
    ec2.release_address.assert_called_once_with(AllocationId="eip-ours")
    assert [e for _k, e, _ in seen] == ["eip_not_ours"]


def test_a_stuck_pending_release_is_said_once_before_its_row_expires(table, seen):
    nm._record_pending_eip(table, "eip-busy")
    table.update_item(  # recorded 6.5 days ago
        Key={"cache_key": "nat#eip#eip-busy"},
        UpdateExpression="SET #t = :t",
        ExpressionAttributeNames={"#t": "ttl"},
        ExpressionAttributeValues={
            ":t": int(time.time()) + nm.EIP_PENDING_TTL_S - int(6.5 * 86400)
        },
    )
    ec2 = _ec2_with(_addr("eip-busy", associated=True))
    nm._retry_pending_eip_releases(ec2, table)
    nm._retry_pending_eip_releases(ec2, table)  # the second run does not repeat it
    stuck = [s for s in seen if s[1] == "eip_release_stuck"]
    assert len(stuck) == 1 and stuck[0][0] == "observe_error"
    assert "EC2 console" in stuck[0][2]["note"]


def test_a_young_pending_release_is_not_alerted(table, seen):
    nm._record_pending_eip(table, "eip-busy")
    nm._retry_pending_eip_releases(_ec2_with(_addr("eip-busy", associated=True)), table)
    assert seen == []


# --- M1: the orphan sweep releases only tagged addresses -------------------------------------


def test_the_orphan_sweep_releases_only_tagged_unassociated_addresses(table, seen):
    ec2 = mock.Mock()
    ec2.describe_addresses.return_value = {
        "Addresses": [
            _addr("eip-ours"),
            _addr("eip-ours-busy", associated=True),
            _addr("eip-human", tags=[]),
            _addr("eip-other", tags=[{"Key": "ManagedBy", "Value": "other-stack"}]),
        ]
    }
    nm._release_orphan_eips(ec2)
    ec2.release_address.assert_called_once_with(AllocationId="eip-ours")


def test_untagged_unassociated_addresses_are_listed_once_never_released(table, seen):
    ec2 = mock.Mock()
    ec2.describe_addresses.return_value = {
        "Addresses": [_addr("eip-old-nat", tags=[]), _addr("eip-ours")]
    }
    nm._release_orphan_eips(ec2)
    nm._release_orphan_eips(ec2)  # a second sweep says nothing new
    errors = [s for s in seen if s[1] == "untagged_eips"]
    assert len(errors) == 1 and errors[0][2]["allocations"] == "eip-old-nat"
    assert (
        "ManagedBy" in errors[0][2]["note"] and "release them" in errors[0][2]["note"]
    )
    assert [c.kwargs for c in ec2.release_address.call_args_list] == [
        {"AllocationId": "eip-ours"},
        {"AllocationId": "eip-ours"},
    ]
    ec2.describe_addresses.return_value = {
        "Addresses": [_addr("eip-old-nat", tags=[]), _addr("eip-new", tags=[])]
    }
    nm._release_orphan_eips(ec2)  # a NEW untagged address is said
    assert [s[2]["allocations"] for s in seen if s[1] == "untagged_eips"] == [
        "eip-old-nat",
        "eip-new",
    ]


# --- M2: force only with the function's ALLOW_FORCE_DELETE=1 (round 2: not the payload shape) --------------------------------------------

SCHEDULED = {"source": "aws.events", "detail-type": "Scheduled Event"}


def _run_delete(event, monkeypatch):
    got = {}
    monkeypatch.setattr(
        nm, "_delete_all", lambda ec2, region, force=False: got.update(force=force)
    )
    monkeypatch.setattr(nm, "get_aws_region", lambda: "us-east-1")
    with mock.patch("boto3.client"):
        nm.handler(event, None)
    return got["force"]


@pytest.mark.parametrize(
    "event,env,allowed",
    [
        ({"action": "delete", "force": True}, None, False),
        ({"action": "delete", "force": True}, "1", True),
        ({"action": "delete", "force": True}, "0", False),
        ({"action": "delete", "force": True}, "true", False),
        ({"action": "delete"}, "1", False),  # the variable alone forces nothing
        ({"action": "delete", **SCHEDULED, "force": True}, None, False),  # forged shape
        ({"action": "delete", **SCHEDULED, "force": True}, "1", True),
    ],
)
def test_force_is_honoured_only_with_the_function_env_break_glass(
    event, env, allowed, monkeypatch, seen
):
    monkeypatch.delenv("ALLOW_FORCE_DELETE", raising=False)
    if env is not None:
        monkeypatch.setenv("ALLOW_FORCE_DELETE", env)
    assert _run_delete(event, monkeypatch) is allowed
    refused = [s for s in seen if s[1] == "force_refused"]
    assert bool(refused) == (bool(event.get("force")) and not allowed)
    if refused:
        assert "RUNBOOK" in refused[0][2]["note"]


def test_a_forged_scheduled_event_shape_without_the_env_var_is_refused(
    monkeypatch, seen
):
    monkeypatch.delenv("ALLOW_FORCE_DELETE", raising=False)
    forged = {"action": "delete", "force": True, **SCHEDULED, "id": "x", "detail": {}}
    assert _run_delete(forged, monkeypatch) is False
    assert [s[1] for s in seen] == ["force_refused"]


def test_a_refused_force_still_runs_the_demand_check(monkeypatch, seen):
    monkeypatch.delenv("ALLOW_FORCE_DELETE", raising=False)
    monkeypatch.setattr(nm, "_nat_demand_present", lambda: True)
    monkeypatch.setattr(nm, "get_aws_region", lambda: "us-east-1")
    with mock.patch("boto3.client"):
        out = nm.handler({"action": "delete", "force": True}, None)
    assert out == {"action": "none", "reason": "nat demand present"}


def test_the_teardown_cron_sends_no_force(monkeypatch):
    from lambda_handlers import nat_teardown as nt

    sent = []
    monkeypatch.setattr(
        "src.utils.nat_lease.invoke_nat_manager",
        lambda request, **kw: sent.append(request) or {"status": "deleted"},
    )
    nt._teardown(None)
    assert sent == [{"action": "delete"}]


# --- M3: the create circuit breaker ---------------------------------------------------------


def test_n_failed_creates_in_an_hour_alert_once_naming_the_action(table, seen):
    for _ in range(nm.CREATE_FAILURES_ALERT - 1):
        nm._record_create_outcome(table, "create", False, "RuntimeError")
    assert seen == []
    nm._record_create_outcome(table, "create", False, "RuntimeError")
    nm._record_create_outcome(table, "create", False, "RuntimeError")  # not repeated
    alerts = [s for s in seen if s[1] == "create_failing"]
    assert len(alerts) == 1 and alerts[0][0] == "observe_error"
    assert (
        alerts[0][2]["action"] == "create"
        and alerts[0][2]["failures"] == nm.CREATE_FAILURES_ALERT
    )
    assert "action=create" in alerts[0][2]["note"]


def test_a_ready_create_resets_the_count(table, seen):
    for _ in range(nm.CREATE_FAILURES_ALERT - 1):
        nm._record_create_outcome(table, "failover", False)
    nm._record_create_outcome(table, "failover", True)
    assert (_row(table, nm.AZ_STATE_KEY) or {}).get("create_failures") == {}
    nm._record_create_outcome(table, "failover", False)
    assert seen == []


def test_failures_older_than_an_hour_start_a_new_count(table, seen):
    for _ in range(nm.CREATE_FAILURES_ALERT - 1):
        nm._record_create_outcome(table, "create", False)
    state = _row(table, nm.AZ_STATE_KEY)
    state["create_failures"]["first"] = (
        int(time.time()) - nm.CREATE_FAILURES_WINDOW_S - 5
    )
    table.put_item(Item=state)
    nm._record_create_outcome(table, "create", False)
    assert seen == []


def test_create_all_records_each_outcome_with_its_action(table, monkeypatch, seen):
    ec2 = mock.Mock()
    monkeypatch.setattr(nm, "_retry_pending_eip_releases", lambda *a: 0)
    monkeypatch.setattr(nm, "_notify", lambda m: None)
    calls = []
    monkeypatch.setattr(nm, "_record_create_outcome", lambda *a: calls.append(a[1:]))
    monkeypatch.setattr(
        nm, "_create_locked", lambda *a: {"status": "not_ready", "reason": "pending"}
    )
    nm._create_all(ec2, "us-east-1", failover_from="nat-1")
    monkeypatch.setattr(nm, "_create_locked", mock.Mock(side_effect=ValueError("x")))
    with pytest.raises(ValueError):
        nm._create_all(ec2, "us-east-1")
    assert calls == [("failover", False, "pending"), ("create", False, "ValueError")]


# --- minor: a failover does not wait for the deletion -----------------------------------------


def _nat_ec2():
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = {
        "NatGateways": [
            {
                "NatGatewayId": "nat-1",
                "NatGatewayAddresses": [{"AllocationId": "eip-1"}],
            }
        ]
    }
    return ec2


def test_a_failover_delete_records_the_address_and_does_not_wait(table, seen):
    ec2 = _nat_ec2()
    nm._fail_subnet(ec2, table, {"id": "nat-1", "subnet": "subnet-a"}, "no egress")
    ec2.get_waiter.assert_not_called()
    ec2.release_address.assert_not_called()
    assert _row(table, "nat#eip#eip-1")["response"] == "eip-1"
    assert [s for s in seen if s[1] == "eip_release_pending"] == []  # nothing is wrong


def test_only_action_delete_waits_for_the_deletion(table, monkeypatch, seen):
    ec2 = _nat_ec2()
    ec2.describe_addresses.return_value = {"Addresses": [_addr("eip-1")]}
    monkeypatch.setattr(nm, "_find_nat", lambda _e: "nat-1")
    monkeypatch.setattr(nm, "_nat_details", lambda *_: {})
    monkeypatch.setattr(nm, "_say_nat_down", lambda *a, **k: None)
    assert nm._delete_nat_and_say(ec2, False) is True
    ec2.get_waiter.assert_called_once_with("nat_gateway_deleted")
    ec2.release_address.assert_called_once_with(AllocationId="eip-1")


# --- minor: _wait_for_nat and the counted warnings --------------------------------------------


def test_a_client_error_while_waiting_is_not_available_and_counted(seen):
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = {
        "NatGateways": [{"NatGatewayId": "nat-1", "State": "pending"}]
    }
    ec2.get_waiter.return_value.wait.side_effect = ClientError(
        {"Error": {"Code": "RequestLimitExceeded", "Message": "slow down"}},
        "DescribeNatGateways",
    )
    assert nm._wait_for_nat(ec2) is False
    kind, event, kw = seen[0]
    assert (kind, event, kw["error"]) == (
        "observe_warn_counted",
        "wait_error",
        "RequestLimitExceeded",
    )
    assert "DescribeNatGateways" in kw["note"]


def test_the_wait_warnings_are_counted_not_plain(monkeypatch):
    """wait_failed, wait_expired and endpoints_pending go through observe_warn_counted."""
    from botocore.exceptions import WaiterError

    counted = []
    monkeypatch.setattr(
        nm, "observe_warn_counted", lambda s, e, **kw: counted.append(e)
    )
    monkeypatch.setattr(nm, "observe_warn", lambda *a, **k: counted.append("PLAIN"))
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = {
        "NatGateways": [{"NatGatewayId": "nat-1", "State": "failed"}]
    }
    ec2.get_waiter.return_value.wait.side_effect = WaiterError("n", "failed", {})
    nm._wait_for_nat(ec2)  # wait_failed
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 5])
    nm._wait_for_nat(ec2)  # wait_expired (no time left)
    ec2.describe_vpc_endpoints.return_value = {
        "VpcEndpoints": [
            {"VpcEndpointId": "e", "ServiceName": "a.b", "State": "pending"}
        ]
    }
    nm._wait_endpoints_available(ec2)  # endpoints_pending
    assert counted == ["wait_failed", "wait_expired", "endpoints_pending"]


# --- once a day: endpoint_delete_failed -------------------------------------------------------


def test_a_refused_endpoint_delete_uses_the_daily_alert(table, seen):
    ec2 = mock.Mock()
    ec2.describe_vpc_endpoints.return_value = {
        "VpcEndpoints": [
            {"VpcEndpointId": "e1", "ServiceName": "a.ecr", "State": "available"}
        ]
    }
    ec2.delete_vpc_endpoints.return_value = {
        "Unsuccessful": [{"ResourceId": "e1", "Error": {"Code": "DependencyViolation"}}]
    }
    assert nm._delete_managed_endpoints(ec2) == (0, ["e1"])
    assert seen[0][:2] == ("observe_error_daily", "endpoint_delete_failed")


# --- round 2 MINOR: one failed release does not abort the sweep; the untagged list keeps the newest


def test_a_failed_release_does_not_abort_the_sweep_or_skip_the_untagged_alert(
    table, seen
):
    ec2 = mock.Mock()
    ec2.describe_addresses.return_value = {
        "Addresses": [_addr("eip-a"), _addr("eip-b"), _addr("eip-human", tags=[])]
    }
    ec2.release_address.side_effect = [RuntimeError("denied"), None]
    nm._release_orphan_eips(ec2)
    assert [c.kwargs["AllocationId"] for c in ec2.release_address.call_args_list] == [
        "eip-a",
        "eip-b",
    ]
    events = [s[1] for s in seen]
    assert "orphan_eip_release_failed" in events and "untagged_eips" in events
    failed = [s for s in seen if s[1] == "orphan_eip_release_failed"]
    assert failed[0][2]["allocation"] == "eip-a"


def test_the_untagged_list_keeps_the_newest_fifty_by_first_seen_not_by_name(
    table, seen
):
    old = [f"eip-z{n:02d}" for n in range(50)]  # sorts AFTER the new ones, seen first
    nm._alert_untagged_eips(table, old)
    new = ["eip-a1", "eip-a2"]
    nm._alert_untagged_eips(table, old + new)
    kept = _row(table, nm.AZ_STATE_KEY)["untagged_eips"]
    assert len(kept) == 50 and kept[-2:] == new and "eip-z00" not in kept
    assert kept[0] == "eip-z02"
    before = len([s for s in seen if s[1] == "untagged_eips"])
    nm._alert_untagged_eips(table, new)  # known: not said again
    assert len([s for s in seen if s[1] == "untagged_eips"]) == before


@pytest.fixture(autouse=True)
def _no_aws_marker_or_recheck(monkeypatch):
    """nat_teardown's failure path writes a DynamoDB marker and arms a scheduler recheck. These
    tests assert other things, so neither may reach AWS (test_nat_teardown.py covers them).
    """
    import lambda_handlers.nat_teardown as nt

    monkeypatch.setattr(nt, "get_dynamo_table", lambda region=None: mock.MagicMock())
    monkeypatch.setattr(nt, "_schedule_recheck", lambda account_id: None)

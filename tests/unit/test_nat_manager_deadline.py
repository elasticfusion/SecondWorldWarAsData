"""nat-manager (code-lambda-ecs M1 + deep-trigger-nat M1/M2/M10/M11): every wait honours the Lambda
deadline, the create lock lapses on its own, an endpoint delete reports what AWS refused, and an
Elastic IP is released only once its NAT is gone (or retried by the next invocation)."""

import os
import time
from unittest import mock

import boto3
import pytest
from botocore.exceptions import WaiterError
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from lambda_handlers import nat_manager as nm  # noqa: E402


@pytest.fixture
def table(monkeypatch):
    """A real (moto) DynamoDB table, so the lock's ConditionExpression is really evaluated."""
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
        yield tbl


@pytest.fixture(autouse=True)
def _no_deadline(monkeypatch):
    monkeypatch.setattr(nm, "_DEADLINE", [0.0])


@pytest.fixture
def events(monkeypatch):
    seen = []
    monkeypatch.setattr(
        nm, "observe_warn", lambda scope, event, **kw: seen.append(("warn", event, kw))
    )
    monkeypatch.setattr(
        nm,
        "observe_error",
        lambda scope, event, **kw: seen.append(("error", event, kw)),
    )
    # counted warnings and the once-a-day error are the same kind of line for these tests
    monkeypatch.setattr(
        nm,
        "observe_warn_counted",
        lambda scope, event, **kw: seen.append(("warn", event, kw)),
    )
    monkeypatch.setattr(
        nm,
        "observe_error_daily",
        lambda _table, scope, event, **kw: seen.append(("error", event, kw)),
    )
    return seen


# --- M1: the waits ----------------------------------------------------------------------------


def test_wait_for_nat_returns_false_and_says_why_on_a_failed_nat(monkeypatch, events):
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = {
        "NatGateways": [{"NatGatewayId": "nat-1", "State": "failed"}]
    }
    ec2.get_waiter.return_value.wait.side_effect = WaiterError(
        "NatGatewayAvailable", "failed", {}
    )
    slept = []
    monkeypatch.setattr(nm.time, "sleep", slept.append)
    assert nm._wait_for_nat(ec2) is False
    assert slept == []  # no hot or sleeping retry loop on a terminal waiter error
    kind, event, kw = events[0]
    assert (kind, event, kw["nat"], kw["state"]) == (
        "warn",
        "wait_failed",
        "nat-1",
        "failed",
    )
    assert kw["note"] and len(events) == 1


def test_wait_for_nat_true_when_available(monkeypatch):
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = {
        "NatGateways": [{"NatGatewayId": "nat-1", "State": "available"}]
    }
    assert nm._wait_for_nat(ec2) is True


def test_wait_for_nat_never_starts_a_wait_past_the_deadline(monkeypatch, events):
    ec2 = mock.Mock()
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 10])  # inside the margin
    slept = []
    monkeypatch.setattr(nm.time, "sleep", slept.append)
    assert nm._wait_for_nat(ec2) is False
    ec2.get_waiter.assert_not_called()
    assert slept == [] and events[0][1] == "wait_expired"


def test_the_nat_waiter_attempts_are_bounded_by_the_deadline(monkeypatch):
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = {
        "NatGateways": [{"NatGatewayId": "nat-1", "State": "pending"}]
    }
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 100])
    nm._wait_for_nat(ec2)
    cfg = ec2.get_waiter.return_value.wait.call_args.kwargs["WaiterConfig"]
    assert cfg["MaxAttempts"] * cfg["Delay"] <= 100 - nm.DEADLINE_MARGIN_S + 10


def test_a_waiter_that_timed_out_answers_not_ready_not_ready_blindly(monkeypatch):
    ec2 = mock.Mock()
    with (
        mock.patch.object(nm, "_wait_for_nat", return_value=False),
        mock.patch.object(nm, "_find_nat", return_value="nat-1"),
        mock.patch.object(nm, "_update_route") as route,
        mock.patch.object(nm, "_verify_ready", return_value=(False, ["nat"])),
    ):
        out = nm._await_other_instance(ec2, "us-east-1")
    route.assert_not_called()  # a NAT that is not available cannot be routed to
    assert out["status"] == "not_ready"


def test_sleep_within_deadline_refuses_when_the_margin_is_gone(monkeypatch):
    slept = []
    monkeypatch.setattr(nm.time, "sleep", slept.append)
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 45])
    assert nm._sleep_within_deadline(10) is False and slept == []
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 200])
    assert nm._sleep_within_deadline(10) is True and slept == [10]
    monkeypatch.setattr(nm, "_DEADLINE", [0.0])  # unknown deadline: unbounded as before
    assert nm._sleep_within_deadline(10) is True


def test_wait_out_deleting_raises_not_ready_at_the_deadline(monkeypatch):
    ec2 = mock.Mock()
    ec2.describe_vpc_endpoints.return_value = {"VpcEndpoints": [{"State": "deleting"}]}
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 45])
    monkeypatch.setattr(
        nm.time, "sleep", lambda s: pytest.fail("slept past the deadline")
    )
    with pytest.raises(nm.NatNotReady, match="still deleting"):
        nm._wait_out_deleting(ec2, "us-east-1", "ecr.api")


def test_ensure_endpoints_final_wait_stops_at_the_deadline(monkeypatch, events):
    ec2 = mock.Mock()
    eps = [
        {
            "ServiceName": f"com.amazonaws.us-east-1.{s}",
            "State": "pending",
            "VpcEndpointId": s,
        }
        for s in nm.INTERFACE_ENDPOINTS
    ]
    monkeypatch.setattr(nm, "_find_endpoints", lambda _e: eps)
    monkeypatch.setattr(nm, "_wait_out_deleting", lambda *_a: None)
    monkeypatch.setattr(nm, "_endpoint_present_untagged", lambda *_a: True)
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 45])
    monkeypatch.setattr(
        nm.time, "sleep", lambda s: pytest.fail("slept past the deadline")
    )
    nm._ensure_endpoints(ec2, "us-east-1")
    assert events[0][1] == "endpoints_pending" and events[0][2]["note"]


def test_create_endpoint_retry_stops_at_the_deadline(monkeypatch):
    from botocore.exceptions import ClientError

    ec2 = mock.Mock()
    ec2.create_vpc_endpoint.side_effect = ClientError(
        {"Error": {"Code": "InvalidParameter", "Message": "conflicting DNS domain"}},
        "CreateVpcEndpoint",
    )
    ec2.describe_vpc_endpoints.return_value = {"VpcEndpoints": []}
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 49])
    monkeypatch.setattr(nm.time, "sleep", lambda s: None)
    with pytest.raises(nm.NatNotReady):
        nm._create_endpoint(ec2, "us-east-1", "ecr.api")
    assert ec2.create_vpc_endpoint.call_count == 1  # it did not go on to more attempts


# --- M1: the create lock ----------------------------------------------------------------------


def _row(table, key="lock#nat-manager"):
    return table.get_item(Key={"cache_key": key}).get("Item")


def test_the_lock_is_taken_once_and_released_by_its_owner(table):
    token = nm._take_create_lock(table)
    assert token and _row(table)["owner"] == token
    assert _row(table)["expires_at"] > time.time()
    assert nm._take_create_lock(table) == ""  # a live holder
    nm._release_create_lock(table, token)
    assert _row(table) is None


def test_an_expired_lock_does_not_block_a_create(table):
    """A Lambda that timed out never ran its finally: its row (TTL not yet reaped) must lapse."""
    table.put_item(
        Item={
            "cache_key": "lock#nat-manager",
            "owner": "dead",
            "expires_at": int(time.time()) - 1,
            "ttl": int(time.time()) + 3600,
        }
    )
    token = nm._take_create_lock(table)
    assert token and _row(table)["owner"] == token


def test_a_legacy_lock_row_is_judged_by_its_ttl(table):
    table.put_item(
        Item={"cache_key": "lock#nat-manager", "ttl": int(time.time()) + 300}
    )
    assert nm._take_create_lock(table) == ""  # old format, still live
    table.put_item(Item={"cache_key": "lock#nat-manager", "ttl": int(time.time()) - 5})
    assert nm._take_create_lock(table)  # old format, expired


def test_a_holder_that_overran_does_not_delete_the_new_holders_lock(table):
    old = nm._take_create_lock(table)
    table.put_item(
        Item={
            "cache_key": "lock#nat-manager",
            "owner": "new",
            "expires_at": int(time.time()) + 300,
        }
    )
    nm._release_create_lock(table, old)
    assert _row(table)["owner"] == "new"


def test_a_dynamodb_error_other_than_the_condition_is_raised(monkeypatch):
    bad = mock.Mock()
    bad.put_item.side_effect = RuntimeError("throttled")
    with pytest.raises(RuntimeError):
        nm._take_create_lock(bad)


# --- M10: the endpoint delete -----------------------------------------------------------------


def _eps(*pairs):
    return [{"VpcEndpointId": i, "State": s} for i, s in pairs]


def test_delete_skips_endpoints_already_deleting_and_counts_real_deletes(events):
    ec2 = mock.Mock()
    ec2.describe_vpc_endpoints.return_value = {
        "VpcEndpoints": _eps(("e1", "available"), ("e2", "deleting"))
    }
    ec2.delete_vpc_endpoints.return_value = {}
    assert nm._delete_managed_endpoints(ec2) == (1, [])
    ec2.delete_vpc_endpoints.assert_called_once_with(VpcEndpointIds=["e1"])
    assert events == []


def test_delete_with_only_deleting_endpoints_deletes_nothing_and_says_nothing(events):
    ec2 = mock.Mock()
    ec2.describe_vpc_endpoints.return_value = {"VpcEndpoints": _eps(("e2", "deleting"))}
    assert nm._delete_managed_endpoints(ec2) == (0, [])
    ec2.delete_vpc_endpoints.assert_not_called()


def test_a_refused_endpoint_delete_is_an_actionable_error(events):
    ec2 = mock.Mock()
    ec2.describe_vpc_endpoints.return_value = {
        "VpcEndpoints": _eps(("e1", "available"), ("e2", "available"))
    }
    ec2.delete_vpc_endpoints.return_value = {
        "Unsuccessful": [
            {
                "ResourceId": "e2",
                "Error": {"Code": "DependencyViolation", "Message": "x"},
            }
        ]
    }
    assert nm._delete_managed_endpoints(ec2) == (1, ["e2"])
    kind, event, kw = events[0]
    assert (kind, event, kw["endpoints"], kw["codes"]) == (
        "error",
        "endpoint_delete_failed",
        "e2",
        "DependencyViolation",
    )
    assert "console" in kw["note"]


def test_delete_all_reports_a_failed_endpoint_delete_not_deleted(monkeypatch, events):
    ec2 = mock.Mock()
    monkeypatch.setattr(nm, "_nat_demand_present", lambda: False)
    monkeypatch.setattr(nm, "_delete_nat_and_say", lambda *_: False)
    monkeypatch.setattr(nm, "_delete_managed_endpoints", lambda *_: (0, ["e2"]))
    monkeypatch.setattr(nm, "_retry_pending_eip_releases", lambda *_: 0)
    monkeypatch.setattr(nm, "_az_table", lambda: mock.Mock())
    notes = []
    monkeypatch.setattr(nm, "_notify", notes.append)
    out = nm._delete_all(ec2, "us-east-1")
    assert out == {"status": "delete_failed", "endpoints": ["e2"]}
    assert notes == []  # no "DOWN" notice for endpoints that are still up


def test_a_repeated_delete_does_not_repeat_the_down_notice(monkeypatch):
    ec2 = mock.Mock()
    ec2.describe_vpc_endpoints.return_value = {"VpcEndpoints": _eps(("e2", "deleting"))}
    monkeypatch.setattr(nm, "_nat_demand_present", lambda: False)
    monkeypatch.setattr(nm, "_find_nat", lambda _e: None)
    monkeypatch.setattr(nm, "_az_table", lambda: mock.Mock())
    monkeypatch.setattr(nm, "_retry_pending_eip_releases", lambda *_: 0)
    notes = []
    monkeypatch.setattr(nm, "_notify", notes.append)
    assert nm._delete_all(ec2, "us-east-1") == {"status": "deleted"}
    assert notes == []


# --- M11: the Elastic IP ----------------------------------------------------------------------


def _addr(alloc="eip-1", tagged=True, associated=False, other_tag=None):
    tags = (
        [{"Key": "ManagedBy", "Value": other_tag or nm.MANAGED_TAG}] if tagged else []
    )
    addr = {"AllocationId": alloc, "Tags": tags}
    if associated:
        addr["AssociationId"] = "eipassoc-1"
    return addr


def _nat_ec2(release_error=None, address=None):
    ec2 = mock.Mock()
    ec2.describe_addresses.return_value = {"Addresses": [address or _addr()]}
    ec2.describe_nat_gateways.return_value = {
        "NatGateways": [
            {
                "NatGatewayId": "nat-1",
                "NatGatewayAddresses": [{"AllocationId": "eip-1"}],
            }
        ]
    }
    order = []
    ec2.delete_nat_gateway.side_effect = lambda **k: order.append("delete")
    ec2.get_waiter.return_value.wait.side_effect = lambda **k: order.append("waited")
    if release_error:
        ec2.release_address.side_effect = release_error
    else:
        ec2.release_address.side_effect = lambda **k: order.append("release")
    return ec2, order


def test_the_eip_is_released_only_after_the_nat_is_deleted(table, events):
    ec2, order = _nat_ec2()
    assert nm._delete_nat_gateway(ec2, "nat-1", wait=True) is True
    assert order == ["delete", "waited", "release"]
    ec2.get_waiter.assert_called_with("nat_gateway_deleted")
    assert events == [] and _row(table, "nat#eip#eip-1") is None


def test_an_eip_that_cannot_be_released_is_recorded_said_and_retried(table, events):
    from botocore.exceptions import ClientError

    inuse = ClientError(
        {"Error": {"Code": "InvalidIPAddress.InUse", "Message": "in use"}},
        "ReleaseAddress",
    )
    ec2, _ = _nat_ec2(release_error=inuse)
    nm._delete_nat_gateway(ec2, "nat-1", wait=True)
    assert _row(table, "nat#eip#eip-1")["response"] == "eip-1"
    kind, event, kw = events[0]
    assert (kind, event, kw["allocation"]) == ("warn", "eip_release_pending", "eip-1")
    # the next invocation retries and clears the record
    later = mock.Mock()
    later.describe_addresses.return_value = {"Addresses": [_addr()]}
    assert nm._retry_pending_eip_releases(later, table) == 1
    later.release_address.assert_called_once_with(AllocationId="eip-1")
    assert _row(table, "nat#eip#eip-1") is None


def test_a_nat_that_never_reaches_deleted_keeps_its_eip_pending(table, events):
    ec2, order = _nat_ec2()
    ec2.get_waiter.return_value.wait.side_effect = WaiterError(
        "NatGatewayDeleted", "timeout", {}
    )
    nm._delete_nat_gateway(ec2, "nat-1", wait=True)
    ec2.release_address.assert_not_called()  # never released while the NAT still holds it
    assert _row(table, "nat#eip#eip-1") and events[0][2]["nat_deleted"] is False


def test_an_unrecordable_eip_is_an_error(events):
    bad = mock.Mock()
    bad.put_item.side_effect = RuntimeError("denied")
    nm._record_pending_eip(bad, "eip-9")
    assert events[0][:2] == ("error", "eip_pending_not_recorded")
    assert "EC2 console" in events[0][2]["note"]


def test_a_pending_eip_already_gone_is_cleared(table):
    from botocore.exceptions import ClientError

    nm._record_pending_eip(table, "eip-2")
    gone = mock.Mock()
    gone.describe_addresses.side_effect = ClientError(
        {"Error": {"Code": "InvalidAllocationID.NotFound", "Message": "x"}},
        "DescribeAddresses",
    )
    assert nm._retry_pending_eip_releases(gone, table) == 1
    assert _row(table, "nat#eip#eip-2") is None


def test_wait_route_active_stops_at_the_deadline_instead_of_sleeping_past_it(
    monkeypatch,
):
    monkeypatch.setattr(nm, "_route_active", lambda ec2, nat_id: False)
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 45])  # inside the margin
    monkeypatch.setattr(
        nm.time, "sleep", lambda s: pytest.fail("slept past the deadline")
    )
    assert nm._wait_route_active(mock.Mock(), "nat-1") is False


def test_wait_route_active_polls_with_the_bounded_sleep_until_active(monkeypatch):
    answers = iter([False, False, True])
    monkeypatch.setattr(nm, "_route_active", lambda ec2, nat_id: next(answers))
    slept = []
    monkeypatch.setattr(nm.time, "sleep", slept.append)
    monkeypatch.setattr(nm, "_DEADLINE", [time.time() + 600])
    assert nm._wait_route_active(mock.Mock(), "nat-1") is True
    assert slept == [5, 5]

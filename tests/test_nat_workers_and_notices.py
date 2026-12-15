"""The NAT and the public-IP OpenSERP workers (owner 2026-12-14).

The workers run in the public subnets with their own IPs, so they are not NAT demand: neither the
demand check nor the teardown decider's container poll may count them (the poll would read a
worker, which has no /status API, as "busy" and pin the NAT up). The owner watches the NAT go up
and down: each change is one notice (Slack + email) naming the NAT, its public IP, what wanted it,
and, when it goes, how long it was up and that time's hourly charge.
"""

import datetime as dt
import os
from unittest import mock

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from lambda_handlers import nat_manager as nm  # noqa: E402
from lambda_handlers import nat_teardown as nt  # noqa: E402

ENV = nm.ENV_NAME


def _task(group, arn="arn:aws:ecs:r:a:task/c/t1", ip="10.0.1.5"):
    return {
        "group": group,
        "taskArn": arn,
        "attachments": [{"details": [{"name": "privateIPv4Address", "value": ip}]}],
    }


def _ecs(tasks):
    ecs = mock.Mock()
    ecs.list_tasks.return_value = {"taskArns": [t["taskArn"] for t in tasks]}
    ecs.describe_tasks.return_value = {"tasks": tasks}
    return ecs


def test_the_workers_and_the_browser_service_are_not_nat_demand():
    assert nm.nat_free_groups() == {
        f"service:{ENV}-wwii-openserp",
        f"service:{ENV}-wwii-openserp-worker",
    }


def test_running_workers_do_not_keep_the_nat_up(monkeypatch):
    workers = [
        _task(f"service:{ENV}-wwii-openserp-worker", arn=f"a/t{i}") for i in range(10)
    ]
    monkeypatch.setattr(nm, "_ecs_client", lambda: _ecs(workers))
    assert nm._nat_pipeline_task_present() is False


def test_a_phase_task_still_keeps_the_nat_up(monkeypatch):
    tasks = [
        _task(f"service:{ENV}-wwii-openserp-worker", arn="a/w"),
        _task(f"family:{ENV}-wwii-phase3-enrich", arn="a/p"),
    ]
    monkeypatch.setattr(nm, "_ecs_client", lambda: _ecs(tasks))
    assert nm._nat_pipeline_task_present() is True


def test_the_teardown_poll_skips_the_workers(monkeypatch):
    tasks = [
        _task(f"service:{ENV}-wwii-openserp-worker", arn="a/w", ip="10.0.0.9"),
        _task(f"family:{ENV}-wwii-phase3-enrich", arn="a/p", ip="10.0.1.7"),
    ]
    monkeypatch.setattr("boto3.client", lambda name, **k: _ecs(tasks))
    assert nt._running_pipeline_task_ips() == [("p", "10.0.1.7")]


# --- the up / down notices ------------------------------------------------------------------------


@pytest.fixture
def sent(monkeypatch):
    out = []
    import src.utils.observe as obs

    monkeypatch.setattr(
        obs, "publish_alert", lambda s, m, **k: out.append((s, m, k)) or True
    )
    monkeypatch.setattr(nm, "observe", lambda *a, **k: None)
    return out


def _gw(nat_id="nat-1", ip="3.221.74.9", subnet="subnet-a", hours_ago=2.0):
    created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)
    return {
        "NatGateways": [
            {
                "NatGatewayId": nat_id,
                "SubnetId": subnet,
                "CreateTime": created,
                "NatGatewayAddresses": [{"PublicIp": ip}],
            }
        ]
    }


def test_the_up_notice_names_the_nat_its_ip_and_what_wanted_it(sent, monkeypatch):
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = _gw()
    monkeypatch.setattr(nm, "_find_nat", lambda ec2: "nat-1")
    monkeypatch.setattr(
        nm, "_demand_reasons", lambda: "leases: openserp-updater; tasks: none"
    )
    nm._say_nat_up(ec2, "nat-1")
    ((subject, body, kw),) = sent
    assert subject == "WWII Pipeline: Networking UP"
    assert "nat-1" in body and "3.221.74.9" in body and "subnet-a" in body
    assert "leases: openserp-updater" in body
    assert kw == {"attempts": 3}


def test_the_down_notice_says_how_long_and_the_hourly_charge(sent):
    nat = nm._nat_details(
        mock.Mock(describe_nat_gateways=lambda **k: _gw(hours_ago=10)), "nat-1"
    )
    nm._say_nat_down(nat)
    ((subject, body, _kw),) = sent
    assert subject == "WWII Pipeline: Networking DOWN"
    assert "nat-1" in body and "3.221.74.9" in body
    assert "10.0 h" in body and "$0.45" in body  # 10 h x $0.045


def test_a_delete_describes_the_nat_before_it_is_gone(sent, monkeypatch):
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = _gw(hours_ago=1)
    monkeypatch.setattr(nm, "_nat_demand_present", lambda: False)
    monkeypatch.setattr(nm, "_find_nat", lambda ec2: "nat-1")
    monkeypatch.setattr(nm, "_find_endpoints", lambda ec2: [])
    monkeypatch.setattr(nm.time, "sleep", lambda s: None)
    assert nm._delete_all(ec2, "us-east-1") == {"status": "deleted"}
    ((subject, body, _kw),) = sent
    assert subject == "WWII Pipeline: Networking DOWN" and "1.0 h" in body
    ec2.delete_nat_gateway.assert_called_once_with(NatGatewayId="nat-1")


def test_demand_reasons_never_raise(monkeypatch):
    monkeypatch.setattr(nm, "_lease_table", mock.Mock(side_effect=RuntimeError("ddb")))
    monkeypatch.setattr(nm, "_ecs_client", mock.Mock(side_effect=RuntimeError("ecs")))
    out = nm._demand_reasons()
    assert "leases: unreadable" in out and "tasks: unreadable" in out


def test_notices_go_through_the_one_publisher(sent):
    nm._notify("Networking FAILED — boom")
    ((subject, body, _kw),) = sent
    assert subject == "WWII Pipeline: Networking FAILED" and body.endswith("boom")


class StateTable:
    """The NAT state row (nat#azstate) in memory."""

    def __init__(self):
        self.item = {}

    def get_item(self, Key):
        return {"Item": dict(self.item)} if self.item else {}

    def put_item(self, Item):
        self.item = dict(Item)


def test_a_nat_left_by_a_timed_out_create_is_still_announced_once(sent, monkeypatch):
    """The first create timed out (NatNotReady) after the NAT was made; a later call finds it
    already there and must still say UP, once."""
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = _gw()
    monkeypatch.setattr(nm, "_find_nat", lambda ec2: "nat-1")
    monkeypatch.setattr(nm, "_demand_reasons", lambda: "leases: t1; tasks: none")
    table = StateTable()
    nm._announce_nat_once(ec2, table)
    nm._announce_nat_once(ec2, table)  # a later create / verify of the same NAT
    assert [m[0] for m in sent] == ["WWII Pipeline: Networking UP"]
    assert table.item["announced_nat"] == "nat-1"
    monkeypatch.setattr(nm, "_find_nat", lambda ec2: "nat-2")  # a replacement NAT
    nm._announce_nat_once(ec2, table)
    assert len(sent) == 2


def test_the_down_notice_survives_a_failed_endpoint_delete(sent, monkeypatch):
    ec2 = mock.Mock()
    ec2.describe_nat_gateways.return_value = _gw()
    ec2.delete_vpc_endpoints.side_effect = RuntimeError("UnauthorizedOperation")
    monkeypatch.setattr(nm, "_nat_demand_present", lambda: False)
    monkeypatch.setattr(nm, "_find_nat", lambda ec2: "nat-1")
    monkeypatch.setattr(
        nm, "_find_endpoints", lambda ec2: [{"VpcEndpointId": "vpce-1"}]
    )
    monkeypatch.setattr(nm.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError):
        nm._delete_all(ec2, "us-east-1")
    assert [m[0] for m in sent] == ["WWII Pipeline: Networking DOWN"]


def test_no_nat_means_no_nat_notice(sent, monkeypatch):
    ec2 = mock.Mock()
    monkeypatch.setattr(nm, "_nat_demand_present", lambda: False)
    monkeypatch.setattr(nm, "_find_nat", lambda ec2: None)
    monkeypatch.setattr(nm, "_find_endpoints", lambda ec2: [])
    nm._delete_all(ec2, "us-east-1")
    ec2.delete_nat_gateway.assert_not_called()
    assert sent == []


def test_a_forced_delete_says_so(sent):
    nm._say_nat_down({"id": "nat-1", "ip": "1.2.3.4"}, forced=True)
    assert "FORCED" in sent[0][1] and "Nothing held a lease" not in sent[0][1]


def test_a_long_demand_list_says_how_many_more():
    assert (
        nm._listed([f"t{i}" for i in range(10)])
        == "t0, t1, t2, t3, t4, t5, t6, t7 +2 more"
    )
    assert nm._listed([]) == "none"

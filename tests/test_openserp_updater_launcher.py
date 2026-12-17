"""The daily OpenSERP updater gets egress first (owner 2026-12-13, option A).

The NAT and its interface endpoints exist only while there is demand, so the schedule runs a
launcher outside the VPC: NAT lease -> NAT up and ready -> start the build; the build releases the
lease. nat_manager also adds VpcEndpointSG to the endpoints it manages, so the build (admitted
only there) reaches ECS.
"""

import importlib.util
import json
import os
from pathlib import Path
from unittest import mock

import pytest
import yaml

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from lambda_handlers import nat_manager as nm  # noqa: E402
from lambda_handlers import openserp_updater_launcher as launcher  # noqa: E402
from src.utils import nat_lease  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "openserp_update", ROOT / "scripts" / "openserp_updater" / "update.py"
)
up = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(up)


# --- launcher -----------------------------------------------------------------------------------


@pytest.fixture
def launch(monkeypatch):
    monkeypatch.setenv("UPDATER_PROJECT", "dev-wwii-openserp-updater")
    calls = {"acquired": [], "released": [], "alerts": [], "started": []}
    monkeypatch.setattr(
        nat_lease,
        "acquire_lease",
        lambda ttl_seconds, task_id: calls["acquired"].append((task_id, ttl_seconds))
        or True,
    )
    monkeypatch.setattr(
        nat_lease, "release_lease", lambda task_id: calls["released"].append(task_id)
    )
    monkeypatch.setattr(nat_lease, "ensure_nat_ready", lambda *a, **k: True)
    monkeypatch.setattr(
        launcher,
        "publish_alert",
        lambda s, m, **k: calls["alerts"].append((s, m)) or True,
    )
    cb = mock.Mock()
    cb.start_build.side_effect = lambda projectName, **kw: (
        calls["started"].append(projectName) or {"build": {"id": "b:1"}}
    )
    monkeypatch.setattr("boto3.client", lambda name, **k: cb)
    return calls, cb


def test_the_lease_comes_first_then_the_nat_then_the_build(launch):
    calls, _cb = launch
    assert launcher.handler({}, None) == {"status": "started", "build": "b:1"}
    assert calls["acquired"] == [("openserp-updater", launcher.LEASE_TTL_S)]
    assert launcher.LEASE_TTL_S > 60 * 60  # outlives the build's 60-minute timeout
    assert calls["started"] == ["dev-wwii-openserp-updater"]
    assert calls["released"] == [] and calls["alerts"] == []  # the build releases it


def test_a_nat_that_does_not_come_up_releases_the_lease_and_alerts(launch, monkeypatch):
    calls, _cb = launch
    monkeypatch.setattr(nat_lease, "ensure_nat_ready", lambda *a, **k: False)
    assert launcher.handler({}, None)["status"] == "failed"
    assert calls["released"] == ["openserp-updater"] and calls["started"] == []
    ((subject, body),) = calls["alerts"]
    assert subject == "WWII Pipeline: OpenSERP updater did not start"
    assert "nat-manager" in body and "Action:" in body


def test_a_build_that_does_not_start_releases_the_lease_and_alerts(launch):
    calls, cb = launch
    cb.start_build.side_effect = RuntimeError("AccessDenied")
    assert launcher.handler({}, None)["status"] == "failed"
    assert calls["released"] == ["openserp-updater"]
    assert "codebuild:StartBuild" in calls["alerts"][0][1]


def test_an_unwritable_lease_alerts_and_starts_nothing(launch, monkeypatch):
    calls, _cb = launch
    monkeypatch.setattr(nat_lease, "acquire_lease", lambda **k: False)
    assert launcher.handler({}, None)["status"] == "failed"
    assert calls["started"] == [] and "dynamodb:PutItem" in calls["alerts"][0][1]


# --- the shared NAT-ready helper ----------------------------------------------------------------


def _lambda(answers):
    lam = mock.Mock()
    payloads = iter(answers)

    def invoke(**kw):
        answer = next(payloads)
        if isinstance(answer, Exception):
            raise answer
        return {"Payload": mock.Mock(read=lambda: json.dumps(answer).encode())}

    lam.invoke.side_effect = invoke
    return lam


def test_ready_on_create(monkeypatch):
    lam = _lambda([{"status": "ready"}])
    seen = {}
    monkeypatch.setattr("boto3.client", lambda name, **k: seen.update(k) or lam)
    assert nat_lease.ensure_nat_ready(30, env_name="dev") is True
    assert lam.invoke.call_args.kwargs["FunctionName"] == "dev-wwii-nat-manager"
    cfg = seen["config"]
    assert (
        cfg.read_timeout == 60
    )  # the default: the autoscaler's 120 s Lambda must not block
    assert cfg.retries["max_attempts"] == 1  # never a second create


def test_the_launcher_lets_a_create_block_for_its_full_300_s(launch, monkeypatch):
    seen = {}

    def ready(t, env_name, read_timeout_s):
        seen.update(t=t, read=read_timeout_s)
        return True

    monkeypatch.setattr(nat_lease, "ensure_nat_ready", ready)
    ctx = mock.Mock(get_remaining_time_in_millis=lambda: 900_000)
    launcher.handler({"id": "evt-1"}, ctx)
    assert seen["read"] >= 300 and seen["t"] == launcher.NAT_READY_TIMEOUT_S


def _ctx(seconds):
    return mock.Mock(get_remaining_time_in_millis=lambda: int(seconds * 1000))


def test_the_create_read_timeout_is_derived_from_the_lambdas_remaining_time():
    full = nat_lease.NAT_MANAGER_READ_TIMEOUT_S
    # the function's Timeout (900 s, cloudformation/openserp_updater.yaml): the full create fits
    assert launcher._create_read_s(_ctx(900)) == full
    assert launcher._create_read_s(None) == full
    # 400 s left: the create gets what is left after the readiness wait and the reserve
    tight = launcher._create_read_s(_ctx(400))
    assert tight == 400 - launcher.NAT_READY_TIMEOUT_S - launcher.RESERVE_S < full
    # too little time: no invoke at all
    assert launcher._create_read_s(_ctx(60)) == 0


def test_the_wait_is_cut_to_fit_the_lambdas_remaining_time():
    for left in (400, 500, 900):
        read_s = launcher._create_read_s(_ctx(left))
        budget = launcher._ready_budget_s(_ctx(left), read_s)
        assert budget + read_s + launcher.RESERVE_S <= left
    assert launcher._ready_budget_s(_ctx(0.001), 310) == 0
    assert launcher._ready_budget_s(None, 310) == launcher.NAT_READY_TIMEOUT_S


def test_a_tight_run_passes_the_cut_read_timeout_to_the_create(launch, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        nat_lease,
        "ensure_nat_ready",
        lambda t, env_name, read_timeout_s: seen.update(t=t, read=read_timeout_s)
        or True,
    )
    launcher.handler({}, _ctx(400))
    assert seen["read"] == 130 and seen["t"] == launcher.NAT_READY_TIMEOUT_S


def test_no_time_left_asks_for_no_nat_releases_the_lease_and_alerts(
    launch, monkeypatch
):
    calls, cb = launch
    monkeypatch.setattr(
        nat_lease,
        "ensure_nat_ready",
        lambda *a, **k: pytest.fail("must not invoke nat-manager"),
    )
    assert launcher.handler({}, _ctx(60))["status"] == "failed"
    assert calls["released"] == ["openserp-updater"] and calls["started"] == []
    assert "Lambda time" in calls["alerts"][0][1]


def test_a_duplicate_schedule_delivery_does_not_start_a_second_build(launch):
    _calls, cb = launch
    launcher.handler({"id": "evt-123"}, None)
    assert cb.start_build.call_args.kwargs["idempotencyToken"] == "evt-123"


def test_ready_after_verify_and_false_on_errors(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(
        "boto3.client",
        lambda name, **k: _lambda(
            [{"status": "not_ready"}, {"ready": False}, {"ready": True}]
        ),
    )
    assert nat_lease.ensure_nat_ready(60, env_name="dev") is True
    monkeypatch.setattr("boto3.client", lambda name, **k: _lambda([RuntimeError("x")]))
    assert nat_lease.ensure_nat_ready(60, env_name="dev") is False


# --- the build releases its lease ---------------------------------------------------------------


def test_the_build_deletes_exactly_its_lease(monkeypatch):
    calls = []
    monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
    monkeypatch.setattr(up, "aws", lambda *a: calls.append(a) or {})
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    monkeypatch.setattr(up, "_budget_s", 0.0)  # the steps used their budgets
    up.release_nat_lease()
    (args,) = calls
    assert args[:4] == ("dynamodb", "delete-item", "--table-name", "dev-wwii-api-cache")
    assert json.loads(args[5]) == {"cache_key": {"S": "nat#lease#openserp-updater"}}


def test_a_failed_release_never_fails_the_build(monkeypatch):
    monkeypatch.setenv("CACHE_TABLE", "t")
    logged = []
    monkeypatch.setattr(
        up, "aws", mock.Mock(side_effect=up.AwsError("denied", "AccessDenied"))
    )
    monkeypatch.setattr(up, "log", lambda event, **k: logged.append(event))
    up.release_nat_lease()
    assert logged == ["lease_not_released"]


def test_every_run_releases_the_lease(monkeypatch):
    released = []
    monkeypatch.setattr(up, "build_if_new", lambda work: None)
    monkeypatch.setattr(
        up,
        "ensure_dev_runs_latest",
        lambda: (_ for _ in ()).throw(up.UpdaterError("boom", "check")),
    )
    monkeypatch.setattr(up, "_say_failure", lambda what, action: 1)
    monkeypatch.setattr(up, "release_nat_lease", lambda: released.append(1))
    monkeypatch.setenv("WORK_DIR", "/tmp/openserp-updater-test")
    assert up.main() == 1 and released == [1]


# --- nat_manager admits the updater at the endpoints it manages ---------------------------------


def _endpoint(eid, groups, state="available"):
    return {
        "VpcEndpointId": eid,
        "State": state,
        "Groups": [{"GroupId": g} for g in groups],
    }


def test_endpoint_sg_is_added_where_missing(monkeypatch):
    monkeypatch.setattr(nm, "ENDPOINT_SG", "sg-endpoints")
    eps = [
        _endpoint("vpce-ecs", ["sg-lambda", "sg-openserp"]),
        _endpoint("vpce-has", ["sg-lambda", "sg-endpoints"]),
        _endpoint("vpce-going", ["sg-lambda"], state="deleting"),
    ]
    monkeypatch.setattr(nm, "_find_endpoints", lambda ec2: eps)
    ec2 = mock.Mock()
    assert nm._add_endpoint_sg(ec2) == 1
    ec2.modify_vpc_endpoint.assert_called_once_with(
        VpcEndpointId="vpce-ecs", AddSecurityGroupIds=["sg-endpoints"]
    )


def test_a_failed_endpoint_sg_add_is_said_and_never_raises(monkeypatch):
    monkeypatch.setattr(nm, "ENDPOINT_SG", "sg-endpoints")
    monkeypatch.setattr(
        nm, "_find_endpoints", lambda ec2: [_endpoint("vpce-1", ["sg-a"])]
    )
    seen = []
    monkeypatch.setattr(nm, "observe", lambda scope, event, **k: seen.append(event))
    ec2 = mock.Mock()
    ec2.modify_vpc_endpoint.side_effect = RuntimeError("UnauthorizedOperation")
    assert nm._add_endpoint_sg(ec2) == 0
    assert seen == ["endpoint_sg_not_added"]


def test_no_endpoint_sg_configured_changes_nothing(monkeypatch):
    monkeypatch.setattr(nm, "ENDPOINT_SG", "")
    ec2 = mock.Mock()
    assert nm._add_endpoint_sg(ec2) == 0
    ec2.modify_vpc_endpoint.assert_not_called()


def test_new_endpoints_get_the_endpoint_sg(monkeypatch):
    monkeypatch.setattr(nm, "ENDPOINT_SG", "sg-endpoints")
    monkeypatch.setattr(nm, "SECURITY_GROUP", "sg-lambda")
    monkeypatch.setattr(nm, "OPENSERP_SG", "sg-openserp")
    ec2 = mock.Mock()
    nm._create_endpoint(ec2, "us-east-1", "ecs")
    assert ec2.create_vpc_endpoint.call_args.kwargs["SecurityGroupIds"] == [
        "sg-lambda",
        "sg-openserp",
        "sg-endpoints",
    ]


# --- CloudFormation wiring ----------------------------------------------------------------------


class _Loader(yaml.SafeLoader):
    pass


def _tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _tag)


def _template(name):
    return yaml.load((ROOT / "cloudformation" / name).read_text(), Loader=_Loader)


def test_the_schedule_runs_the_launcher_not_the_build():
    res = _template("openserp_updater.yaml")["Resources"]
    (target,) = res["UpdaterSchedule"]["Properties"]["Targets"]
    assert target["Arn"] == {"GetAtt": "LauncherFunction.Arn"}
    assert "ScheduleRole" not in res
    fn = res["LauncherFunction"]["Properties"]
    assert fn["Handler"] == "lambda_handlers.openserp_updater_launcher.handler"
    assert (
        "VpcConfig" not in fn
    )  # outside the VPC: reaches Lambda/CodeBuild without the NAT
    assert fn["Timeout"] >= (
        nat_lease.NAT_MANAGER_READ_TIMEOUT_S
        + launcher.NAT_READY_TIMEOUT_S
        + launcher.RESERVE_S
    )
    project = res["UpdaterProject"]["Properties"]
    # a build that queued and then ran its full timeout is still inside its lease
    assert (project["QueuedTimeoutInMinutes"] + project["TimeoutInMinutes"]) * 60 < (
        launcher.LEASE_TTL_S
    )
    assert res["LauncherSchedulePermission"]["Properties"]["SourceArn"] == {
        "GetAtt": "UpdaterSchedule.Arn"
    }


def test_the_lease_permissions_are_limited_to_the_updaters_lease():
    res = _template("openserp_updater.yaml")["Resources"]
    for role, sid, actions in (
        ("LauncherRole", "NatLease", {"dynamodb:PutItem", "dynamodb:DeleteItem"}),
        ("UpdaterRole", "ReleaseNatLease", {"dynamodb:DeleteItem"}),
    ):
        stmts = res[role]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        st = next(s for s in stmts if s.get("Sid") == sid)
        got = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        assert set(got) == actions
        keys = st["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"]
        assert keys == ["nat#lease#openserp-updater"]
    env = res["UpdaterProject"]["Properties"]["Environment"]["EnvironmentVariables"]
    assert {"Name": "CACHE_TABLE", "Value": {"Ref": "CacheTableName"}} in env


def test_nat_manager_gets_the_endpoint_sg_and_may_add_only_it():
    compute = _template("compute.yaml")["Resources"]
    env = compute["NatManagerFunction"]["Properties"]["Environment"]["Variables"]
    assert env["ENDPOINT_SG_ID"] == {"Ref": "VpcEndpointSGId"}
    stmts = compute["NatManagerRole"]["Properties"]["Policies"][0]["PolicyDocument"][
        "Statement"
    ]
    mods = [s for s in stmts if s.get("Action") == "ec2:ModifyVpcEndpoint"]
    resources = sorted(str(s["Resource"]) for s in mods)
    assert len(mods) == 2
    assert any("security-group/${VpcEndpointSGId}" in r for r in resources)
    own = next(s for s in mods if "vpc-endpoint/*" in str(s["Resource"]))
    assert "ec2:ResourceTag/ManagedBy" in own["Condition"]["StringEquals"]
    main = _template("main.yaml")["Resources"]
    assert main["ComputeStack"]["Properties"]["Parameters"]["VpcEndpointSGId"] == {
        "GetAtt": "NetworkStack.Outputs.VpcEndpointSGId"
    }

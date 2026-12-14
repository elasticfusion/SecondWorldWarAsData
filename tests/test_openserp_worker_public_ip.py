"""OpenSERP workers search from their own public IPs (owner 2026-12-14).

Behind the one NAT every worker shared one address, so the engines throttled the pool as one
client and a book's searching took days. Each worker now runs in a public subnet with Fargate's
auto-assigned address (released by AWS when the task stops; the pool scales to zero when the queue
is empty). Inbound stays closed: the workers' SG admits only the pipeline's own SGs, never an IP
range. S3/DynamoDB stay on the gateway endpoints from the public subnets too.
"""

from pathlib import Path
from unittest import mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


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


COMPUTE = _template("compute.yaml")
NETWORK = _template("network.yaml")


def test_each_worker_gets_its_own_public_ip_in_the_public_subnets():
    svc = COMPUTE["Resources"]["OpenSerpWorkerService"]["Properties"]
    net = svc["NetworkConfiguration"]["AwsvpcConfiguration"]
    assert (
        net["AssignPublicIp"] == "ENABLED"
    )  # Fargate's own address, not an Elastic IP
    cond, both, one = net["Subnets"]["If"]
    assert cond == "HasPublicSubnet2"
    assert both == [{"Ref": "PublicSubnet1Id"}, {"Ref": "PublicSubnet2Id"}]
    assert one == [{"Ref": "PublicSubnet1Id"}]
    assert net["SecurityGroups"] == [{"Ref": "OpenSerpSGId"}]


def test_no_elastic_ip_is_held_for_the_workers():
    """Released with the task: nothing to clean up when the job is done."""
    eips = [
        n for n, r in COMPUTE["Resources"].items() if r.get("Type") == "AWS::EC2::EIP"
    ]
    assert eips == []


def test_the_worker_pool_is_ten():
    assert COMPUTE["Parameters"]["WorkerMaxPool"]["Default"] == 10


def test_the_workers_sg_admits_no_ip_range_inbound():
    """A public IP is safe only while inbound names SGs, never a CIDR (IPv4 or IPv6)."""
    sg = NETWORK["Resources"]["OpenSerpSG"]["Properties"]
    rules = list(sg.get("SecurityGroupIngress") or [])
    rules += [
        r["Properties"]
        for r in NETWORK["Resources"].values()
        if r.get("Type") == "AWS::EC2::SecurityGroupIngress"
        and r["Properties"].get("GroupId") == {"Ref": "OpenSerpSG"}
    ]
    assert rules  # the scan found its rules
    for rule in rules:
        assert "CidrIp" not in rule and "CidrIpv6" not in rule, rule
        assert "SourceSecurityGroupId" in rule or "SourcePrefixListId" in rule, rule


@pytest.mark.parametrize("endpoint", ["S3Endpoint", "DynamoDBEndpoint"])
def test_s3_and_dynamodb_stay_on_the_gateway_endpoints_from_the_public_subnets(
    endpoint,
):
    tables = NETWORK["Resources"][endpoint]["Properties"]["RouteTableIds"]
    assert {"Ref": "PrivateRouteTable"} in tables and {
        "Ref": "PublicRouteTable"
    } in tables


def test_the_fill_is_on_in_the_example_config():
    cfg = yaml.safe_load((ROOT / "config.yaml.example").read_text())
    assert cfg["openserp"]["workers_enabled"] is True
    assert cfg["batch"]["phase3"] is True  # the fill only runs in a batch run


# --- the pool (and its IPs) goes away when the job is done --------------------------------------


def _autoscale(monkeypatch, backlog, current, update_error=None):
    from lambda_handlers import openserp_worker_autoscaler as a

    monkeypatch.setattr(a, "_queue_url", lambda sqs: "https://sqs/q")
    monkeypatch.setattr(a, "_queue_depth", lambda sqs, url: (backlog, backlog))
    monkeypatch.setattr(a, "_watch_fills", lambda *x: None)
    ecs = mock.Mock()
    ecs.describe_services.return_value = {"services": [{"desiredCount": current}]}
    if update_error:
        ecs.update_service.side_effect = update_error
    errors = []
    monkeypatch.setattr(a, "observe_error", lambda s, e, **k: errors.append((e, k)))
    monkeypatch.setattr(
        "boto3.client", lambda name, **k: ecs if name == "ecs" else mock.Mock()
    )
    return a.handler({}, None), ecs, errors


def test_an_empty_queue_stops_every_worker(monkeypatch):
    result, ecs, _errors = _autoscale(monkeypatch, backlog=0, current=10)
    assert result["to"] == 0
    assert ecs.update_service.call_args.kwargs["desiredCount"] == 0


def test_a_failed_scale_down_is_alerted_with_what_to_do(monkeypatch):
    result, _ecs, errors = _autoscale(
        monkeypatch, backlog=0, current=10, update_error=RuntimeError("AccessDenied")
    )
    assert result["action"] == "error"
    ((event, fields),) = errors
    assert (
        event == "scale_failed" and fields["desired"] == 0 and fields["current"] == 10
    )
    assert "public IP" in fields["note"] and "ecs:UpdateService" in fields["note"]


def test_the_worker_runs_its_own_script_not_the_phase_wrapper():
    """The image's ENTRYPOINT is the phase wrapper (ecs_entrypoint.py, which needs S3_BUCKET at
    import). The worker container must replace it, else it runs `ecs_entrypoint.py
    openserp_worker.py` and dies before taking a message (2026-12-14, the pool's first run).
    """
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert 'ENTRYPOINT ["python3", "ecs_entrypoint.py"]' in dockerfile
    assert "openserp_worker.py" in dockerfile  # copied into the image
    containers = COMPUTE["Resources"]["OpenSerpWorkerTaskDef"]["Properties"][
        "ContainerDefinitions"
    ]
    (worker,) = [c for c in containers if c["Name"] == "worker"]
    assert worker["EntryPoint"] == ["python3", "openserp_worker.py"]
    assert "Command" not in worker
    env = {e["Name"] for e in worker["Environment"]}
    assert "S3_BUCKET" not in env  # the worker has no S3: it must not need the wrapper


def test_the_worker_imports_with_only_its_task_environment():
    import os
    import subprocess
    import sys

    env = {
        "PATH": os.environ.get("PATH", ""),
        "AWS_DEFAULT_REGION": "us-east-1",
        "OPENSERP_WORK_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/1/q",
        "NOTIFICATION_TOPIC_ARN": "arn:aws:sns:us-east-1:1:t",
        "OPENSERP_URL": "http://localhost:7001",
        "CACHE_TABLE": "t",
    }
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import openserp_worker; print(callable(openserp_worker.main))",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip() == "True"

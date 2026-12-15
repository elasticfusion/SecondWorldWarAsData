"""TODO 260: the S3 lifecycle rule GrokRequestArchive matches what archive_request_file writes."""

import os
from pathlib import Path

import boto3
import yaml
from moto import mock_aws

from src.utils import batch_api

ROOT = Path(__file__).resolve().parent.parent


class _Tagged:
    def __init__(self, tag, value):
        self.tag, self.value = tag, value


class _Loader(yaml.SafeLoader):
    pass


def _construct(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return _Tagged(suffix, value)


_Loader.add_multi_constructor("!", _construct)


def _template():
    return yaml.load((ROOT / "cloudformation" / "storage.yaml").read_text(), _Loader)


def _rule():
    rules = [
        r
        for res in _template()["Resources"].values()
        if res.get("Type") == "AWS::S3::Bucket"
        for r in res["Properties"].get("LifecycleConfiguration", {}).get("Rules", [])
        if r.get("Id") == "GrokRequestArchive"
    ]
    assert len(rules) == 1
    return rules[0]


def test_rule_prefix_is_what_archive_request_file_writes(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "t5-bucket")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="t5-bucket")
        name = batch_api.request_file_name("places")
        key = batch_api.archive_request_file(name, b'{"custom_id": "a"}\n')
        assert key == _rule()["Prefix"] + name
        assert key.startswith("grok-requests/")
        assert s3.get_object(Bucket="t5-bucket", Key=key)["Body"].read()


def test_rule_enabled_glacier_ir_at_30_days():
    rule = _rule()
    assert rule["Status"] == "Enabled"
    assert rule["Transitions"] == [
        {"StorageClass": "GLACIER_IR", "TransitionInDays": 30}
    ]


def test_expiry_is_the_parameter_and_zero_keeps_forever():
    tpl = _template()
    exp = _rule()["ExpirationInDays"]
    assert exp.tag == "If"
    cond, then, otherwise = exp.value
    assert cond == "ExpireRequestArchive"
    assert then.tag == "Ref" and then.value == "RequestArchiveExpireDays"
    assert otherwise.tag == "Ref" and otherwise.value == "AWS::NoValue"
    # the condition is true only when the parameter is not 0
    c = tpl["Conditions"]["ExpireRequestArchive"]
    assert c.tag == "Not"
    eq = c.value[0]
    assert eq.tag == "Equals"
    assert eq.value[0].value == "RequestArchiveExpireDays" and eq.value[1] == 0
    param = tpl["Parameters"]["RequestArchiveExpireDays"]
    assert param["Default"] == 90 and param["MinValue"] == 0


def test_no_noncurrent_expiry_on_the_archive():
    # superseded versions of the provenance copy are not expired by this rule
    assert "NoncurrentVersionExpiration" not in _rule()
    assert os.path.exists(ROOT / "cloudformation" / "storage.yaml")

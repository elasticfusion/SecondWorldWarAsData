"""Every AWS API call a Lambda can make is allowed by its own IAM role.

Offline (no AWS call): ``scripts.lambda_api_audit`` reads the templates and the source. The first
group of tests runs it over the real repo; the second pins the analyzer itself on a small fixture
repo, so a regression in call detection cannot turn "no MISSING action" into a false all-clear.
The report is docs/current/LAMBDA_API_AUDIT.md (``python -m scripts.lambda_api_audit``).
"""

import textwrap
from pathlib import Path
from typing import Dict, List

import pytest

from scripts import lambda_api_audit as audit

# --- the real repo ------------------------------------------------------------------------


@pytest.fixture(scope="module")
def results() -> List[audit.FunctionAudit]:
    return audit.run_audit()


def test_every_lambda_function_was_audited_with_a_resolved_role(results):
    assert len(results) >= 22
    assert [r.fn.logical for r in results if r.fn.role is None] == []
    assert [r.fn.logical for r in results if not r.closure] == []


def test_no_lambda_makes_an_api_call_its_role_does_not_allow(results):
    """A MISSING action is a certain AccessDenied at runtime. Fix the role (cloudformation/*.yaml,
    docs/current/LAMBDA_IAM_MATRIX.md) or, only when the code path cannot run on that Lambda,
    add a verified entry to ``audit.ALLOWLIST``."""
    missing = audit.unallowlisted_missing(results)
    assert missing == [], "\n".join(f"{fn}: role lacks {key}" for fn, key in missing)


def test_the_allowlist_has_no_stale_entries(results):
    assert audit.stale_allowlist(results) == []


def test_every_allowlist_entry_names_its_file_and_a_reason():
    for (fn, key), (path, why) in audit.ALLOWLIST.items():
        assert fn.endswith("Function") and ":" in key, (fn, key)
        assert Path(audit.ROOT, path).is_file(), path
        assert len(why) > 80, f"{fn} {key}: say why the call cannot run"


def test_the_calls_the_matrix_documents_are_found(results):
    """Guards the detector against going blind: calls docs/current/LAMBDA_IAM_MATRIX.md names."""
    by_name = {r.fn.logical: set(r.calls) for r in results}
    assert {"states:StartExecution", "ecs:RunTask", "batch:SubmitJob"} <= by_name[
        "TriggerFunction"
    ]
    assert {"ec2:CreateNatGateway", "ec2:DescribeNatGateways"} <= by_name[
        "NatManagerFunction"
    ]
    assert by_name["MetricsFunction"] == {"dynamodb:Scan"}
    assert by_name["ClampPoolFunction"] >= {
        "servicequotas:GetServiceQuota",
        "sns:Publish",
    }
    assert by_name["S3NotificationFunction"] == {"s3:PutBucketNotification"}
    assert by_name["DedupAuthFunction"] == set()


def test_the_report_renders_every_function(results):
    text = audit.render_markdown(results)
    for r in results:
        assert f"### {r.fn.logical} " in text
    assert "## What the static analysis cannot see" in text


# --- the analyzer, on a fixture repo -------------------------------------------------------

HANDLER = """
import boto3
from helpers import get_client, make_table


def handler(event, context):
    s3 = get_client()
    s3.head_object(Bucket="b", Key="k")
    s3.copy_object(Bucket="b", Key="k", CopySource="x")
    s3.get_paginator("list_objects_v2")
    table = make_table()
    with table.batch_writer() as batch:
        batch.put_item(Item={})
    table.get_item(Key={})
    boto3.client("stepfunctions").start_execution(stateMachineArn="a")
    boto3.client("ec2").get_waiter("nat_gateway_available")
    boto3.client("lambda").invoke(FunctionName="f")
    helper(object())
    s3_client, bucket = get_pair()
    s3_client.delete_object(Bucket=bucket, Key="k")


def get_pair():
    return get_client(), "bucket"


def helper(thing):
    thing.run_task(cluster="c")  # receiver unknown: found by method name only
    thing.append(1)  # not an API method: ignored


def never_called():
    boto3.client("sqs").send_message(QueueUrl="q", MessageBody="m")
"""
HELPERS = """
import boto3


def get_client():
    return boto3.client("s3", region_name="us-east-1")


def make_table():
    ddb = boto3.resource("dynamodb")
    return ddb.Table("t")
"""
TEMPLATE = """
Resources:
  FixtureRole:
    Type: AWS::IAM::Role
    Properties:
      ManagedPolicyArns:
        - arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
      Policies:
        - PolicyName: p
          PolicyDocument:
            Statement:
              - {Effect: Allow, Action: ["s3:Get*", "s3:ListBucket"], Resource: "*"}
              - {Effect: Allow, Action: "dynamodb:*", Resource: "*"}
              - {Effect: Deny, Action: "dynamodb:GetItem", Resource: "*"}
              - {Effect: Allow, Action: "states:StartExecution", Resource: "*"}
  FixtureFunction:
    Type: AWS::Lambda::Function
    Properties:
      Handler: h.handler
      Role: !GetAtt FixtureRole.Arn
  InlineFunction:
    Type: AWS::Lambda::Function
    Properties:
      Handler: index.handler
      Role: !GetAtt FixtureRole.Arn
      Code:
        ZipFile: |
          import boto3
          def handler(event, context):
              boto3.client("s3").put_bucket_notification_configuration(Bucket="b")
  OrphanFunction:
    Type: AWS::Lambda::Function
    Properties:
      Handler: h.handler
      Role: !Ref SomeRoleArnParameter
"""


@pytest.fixture(scope="module")
def fixture_results(tmp_path_factory) -> Dict[str, audit.FunctionAudit]:
    root = tmp_path_factory.mktemp("repo")
    (root / "h.py").write_text(textwrap.dedent(HANDLER))
    (root / "helpers.py").write_text(textwrap.dedent(HELPERS))
    (root / "cfn").mkdir()
    (root / "cfn" / "t.yaml").write_text(TEMPLATE)
    out = audit.run_audit(root / "cfn", root)
    return {r.fn.logical: r for r in out}


def test_calls_are_found_through_helpers_tuples_paginators_and_waiters(fixture_results):
    calls = fixture_results["FixtureFunction"].calls
    assert set(calls) == {
        "s3:GetObject",  # head_object, copy_object source
        "s3:PutObject",  # copy_object destination
        "s3:ListBucket",  # get_paginator("list_objects_v2")
        "s3:DeleteObject",  # via get_pair() -> (get_client(), ...) tuple unpacking
        "dynamodb:BatchWriteItem",  # table.batch_writer()
        "dynamodb:GetItem",
        "states:StartExecution",  # service id "stepfunctions" -> IAM prefix "states"
        "ec2:DescribeNatGateways",  # waiter nat_gateway_available
        "lambda:InvokeFunction",  # client.invoke
        "ecs:RunTask",  # unknown receiver, method name unique to ecs
    }
    assert (
        "sqs:SendMessage" not in calls
    )  # never_called() is not reachable from the handler


def test_exact_and_heuristic_calls_are_told_apart(fixture_results):
    audit_ = fixture_results["FixtureFunction"]
    assert audit_.heuristic_only() == ["ecs:RunTask"]
    assert audit_.calls["s3:GetObject"][0].exact


def test_missing_and_denied_actions_are_reported(fixture_results):
    audit_ = fixture_results["FixtureFunction"]
    assert audit_.missing() == [
        "dynamodb:GetItem",  # Allow dynamodb:* but a Deny on * with no Condition
        "ec2:DescribeNatGateways",
        "ecs:RunTask",
        "lambda:InvokeFunction",
        "s3:DeleteObject",
        "s3:PutObject",
    ]
    assert audit_.status("dynamodb:GetItem") == "DENIED"
    assert audit_.status("s3:ListBucket") == "ok"  # s3:ListBucket listed explicitly


def test_inline_code_is_analyzed_and_an_unresolved_role_is_a_finding(fixture_results):
    assert set(fixture_results["InlineFunction"].calls) == {"s3:PutBucketNotification"}
    assert fixture_results["InlineFunction"].missing() == ["s3:PutBucketNotification"]
    orphan = fixture_results["OrphanFunction"]
    assert orphan.fn.role is None
    assert set(orphan.missing()) == set(orphan.calls) != set()


@pytest.mark.parametrize(
    "method,expected",
    [
        ("head_object", ("GetObject",)),
        ("copy_object", ("GetObject", "PutObject")),
        ("list_objects_v2", ("ListBucket",)),
        ("delete_objects", ("DeleteObject",)),
        ("put_object_tagging", ("PutObjectTagging",)),
        ("append", ()),
    ],
)
def test_s3_methods_map_to_the_actions_s3_authorizes(method, expected):
    assert audit.client_actions("s3", method) == expected


def test_role_model_wildcards_managed_policies_and_not_action():
    role = audit.RoleModel("R")
    role.add_managed(
        "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
    )
    role.add_statement({"Effect": "Allow", "Action": "dynamodb:Get*", "Resource": "*"})
    role.add_statement({"Effect": "Allow", "NotAction": ["iam:*"], "Resource": "x"})
    assert role.allowed("ec2:CreateNetworkInterface")
    assert role.allowed("logs:PutLogEvents")
    assert role.allowed("dynamodb:GetItem")
    assert role.allowed("sns:Publish")  # NotAction iam:* allows everything else
    assert not role.allowed("iam:PassRole")
    role.add_managed("arn:aws:iam::aws:policy/SomethingElse")
    assert role.unknown_managed == ["arn:aws:iam::aws:policy/SomethingElse"]

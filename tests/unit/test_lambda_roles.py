"""Per-function Lambda execution roles (owner decision 2026-12-02: "Each Lambda should have a
separate role, least privileged").

Reads the CloudFormation templates only (no AWS call). What each role is for, and the code that
needs each grant, is in docs/current/LAMBDA_IAM_MATRIX.md.
"""

import fnmatch
import re
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

CFN = Path(__file__).resolve().parents[2] / "cloudformation"
ENV = "dev"
REGION = "us-east-1"
ACCOUNT = "123456789012"
BUCKET = "dev-wwii-data-pipeline"
TABLE = "dev-wwii-api-cache"


class _Loader(yaml.SafeLoader):
    pass


def _intrinsic(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Dict[str, Any]:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {suffix: value}


_Loader.add_multi_constructor("!", _intrinsic)


def _load(name: str) -> Dict[str, Any]:
    return yaml.load((CFN / name).read_text(encoding="utf-8"), Loader=_Loader)


def _res(name: str) -> Dict[str, Any]:
    return _load(name)["Resources"]


def _text(value: Any) -> str:
    """A resource / principal as text: ``!Sub`` strings resolved for this test account, a ``!Ref``
    or ``!GetAtt`` as ``<Ref:Name>`` / ``<GetAtt:Name.Attr>``."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and "Sub" in value:
        return (
            str(value["Sub"])
            .replace("${EnvironmentName}", ENV)
            .replace("${AWS::Region}", REGION)
            .replace("${AWS::AccountId}", ACCOUNT)
            .replace("${DataBucketName}", BUCKET)
            .replace("${CacheTableName}", TABLE)
        )
    if isinstance(value, dict) and "Ref" in value:
        return f"<Ref:{value['Ref']}>"
    if isinstance(value, dict) and "GetAtt" in value:
        return f"<GetAtt:{value['GetAtt']}>"
    raise AssertionError(f"unexpected value {value!r}")


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else [value]


COMPUTE = _res("compute.yaml")
EVENTS = _res("events.yaml")
OCR = _res("ocr.yaml")
DISPATCHER = _res("dispatcher.yaml")


def _functions(res: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {k: v for k, v in res.items() if v["Type"] == "AWS::Lambda::Function"}


def _role_of(fn: Dict[str, Any]) -> str:
    """The logical id of the role a function runs under (it must be ``!GetAtt <Role>.Arn``)."""
    role = fn["Properties"]["Role"]
    assert (
        isinstance(role, dict) and "GetAtt" in role
    ), f"a Lambda must run under a role resource of its own stack, not {role!r}"
    logical, attr = role["GetAtt"].split(".")
    assert attr == "Arn"
    return logical


def _statements(role: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    for policy in role["Properties"].get("Policies", []):
        yield from policy["PolicyDocument"]["Statement"]


def _allows(
    role: Dict[str, Any],
) -> Iterator[Tuple[List[str], List[str], Dict[str, Any]]]:
    for st in _statements(role):
        if st["Effect"] == "Allow":
            yield (
                [str(a) for a in _as_list(st["Action"])],
                [_text(r) for r in _as_list(st["Resource"])],
                st,
            )


def _can(role: Dict[str, Any], action: str) -> bool:
    """True when an Allow statement's action patterns match ``action`` (``ecs:*`` included)."""
    return any(
        fnmatch.fnmatch(action.lower(), pattern.lower())
        for actions, _res_, _st in _allows(role)
        for pattern in actions
    )


# The Lambda roles of this stack, by function.
COMPUTE_FN_ROLES = {name: _role_of(fn) for name, fn in _functions(COMPUTE).items()}
ROLES = {role: COMPUTE[role] for role in set(COMPUTE_FN_ROLES.values())}

# --- 1. one role per function --------------------------------------------------------------

ALL_TEMPLATES = sorted(p.name for p in CFN.glob("*.yaml"))


def test_no_two_lambda_functions_share_a_role():
    """Across every template (dispatcher.yaml's three thin Lambdas included)."""
    seen: Dict[str, str] = {}
    for name in ALL_TEMPLATES:
        for logical, fn in _functions(_res(name)).items():
            role = _role_of(fn)
            key = f"{name}:{role}"
            assert key not in seen, f"{name}: {logical} and {seen[key]} share {role}"
            seen[key] = logical
    assert len(seen) >= 22  # the loader really saw the stack's functions


def test_the_dispatcher_functions_each_have_their_own_role_and_the_old_one_is_gone():
    fns = _functions(DISPATCHER)
    assert {n: _role_of(f) for n, f in fns.items()} == {
        "EnumeratePendingFunction": "EnumeratePendingRole",
        "ClampPoolFunction": "ClampPoolRole",
        "HumanGateFunction": "HumanGateRole",
    }
    assert "DispatcherLambdaRole" not in DISPATCHER


def test_the_shared_lambda_role_is_unused_everywhere():
    # two-release removal: the role and its output stay in iam.yaml for ONE release (so the
    # update that moves the functions to their own roles never leaves them on a deleted role),
    # but nothing may use it. TODO.md: remove it after the per-Lambda roles are deployed.
    iam = _load("iam.yaml")
    assert "LambdaExecutionRole" in iam["Resources"]
    assert "LambdaExecutionRoleArn" in iam["Outputs"]
    assert "LambdaExecutionRoleArn" not in _load("compute.yaml")["Parameters"]
    assert "LambdaExecutionRoleArn" not in _load("events.yaml")["Parameters"]
    for name in (
        "iam.yaml",
        "compute.yaml",
        "events.yaml",
        "ocr.yaml",
        "dispatcher.yaml",
    ):
        for logical, res in _res(name).items():
            if res["Type"] == "AWS::IAM::Role" and logical != "LambdaExecutionRole":
                assert (
                    _text(res["Properties"]["RoleName"]) != f"{ENV}-wwii-lambda-role"
                ), logical
    for res in _res("main.yaml").values():
        assert "LambdaExecutionRoleArn" not in res.get("Properties", {}).get(
            "Parameters", {}
        )


def test_every_function_role_is_a_lambda_role_of_its_own_stack():
    for name, role in ROLES.items():
        assert role["Type"] == "AWS::IAM::Role", name
        principal = role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
        assert principal["Principal"] == {"Service": "lambda.amazonaws.com"}, name


def test_role_names_are_unique_and_fit_iam_even_in_a_long_environment_name():
    names = [_text(r["Properties"]["RoleName"]) for r in ROLES.values()]
    assert len(names) == len(set(names))
    for raw in (r["Properties"]["RoleName"]["Sub"] for r in ROLES.values()):
        assert len(raw.replace("${EnvironmentName}", "production")) <= 64, raw


def test_each_role_stays_well_under_the_iam_inline_policy_size_limit():
    """IAM allows 10,240 characters of inline policy per role; a deploy that exceeds it fails."""
    import json

    def size(node: Any) -> int:
        if isinstance(node, dict) and "Sub" in node:
            # an ARN built with the longest plausible environment name
            return len(_text(node).replace("dev-", "production-")) + 2
        if isinstance(node, dict):
            return sum(len(str(k)) + 3 + size(v) for k, v in node.items())
        if isinstance(node, list):
            return sum(size(v) + 1 for v in node)
        return len(json.dumps(node))

    for name, role in ROLES.items():
        total = sum(
            size(p["PolicyDocument"]) for p in role["Properties"].get("Policies", [])
        )
        assert total < 8500, f"{name}: ~{total} characters of inline policy"


def test_only_the_vpc_function_gets_the_vpc_policy():
    vpc = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
    basic = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
    for fn_name, role_name in COMPUTE_FN_ROLES.items():
        managed = ROLES[role_name]["Properties"]["ManagedPolicyArns"]
        in_vpc = "VpcConfig" in _functions(COMPUTE)[fn_name]["Properties"]
        assert managed == [vpc if in_vpc else basic], fn_name
    assert [f for f, r in COMPUTE_FN_ROLES.items() if r == "NatTeardownRole"] == [
        "NatTeardownFunction"
    ]


# --- 2. no Resource '*' except where the API takes no resource ----------------------------

# action -> why it has to stay on '*' (every entry carries a Region condition)
STAR_ACTIONS = {
    "ecs:ListTasks": "ListTasks takes no resource",
    "batch:ListJobs": "ListJobs takes no resource (OCR demand check over every queue)",
    "ec2:DescribeNatGateways": "Describe* calls take no resource",
    "ce:GetCostAndUsage": "Cost Explorer has no resource-level permissions (price-refresh)",
    "pricing:GetProducts": "Price List has no resource-level permissions (price-refresh)",
}
# nat-manager creates the NAT gateway, address, route and endpoints at run time, so the
# ids do not exist when the policy is written (the grant the shared role had, minus DeleteRoute)
NAT_MANAGER_STAR_ACTIONS = {
    "ec2:CreateNatGateway",
    "ec2:DeleteNatGateway",
    "ec2:DescribeRouteTables",
    "ec2:DescribeAddresses",
    "ec2:AllocateAddress",
    "ec2:ReleaseAddress",
    "ec2:CreateRoute",
    "ec2:ReplaceRoute",
    "ec2:CreateVpcEndpoint",
    "ec2:DeleteVpcEndpoints",
    "ec2:DescribeVpcEndpoints",
    "ec2:CreateTags",  # TagSpecifications of the NAT / endpoints, ec2:CreateAction-limited
}


def test_no_lambda_role_has_a_wildcard_resource_except_where_the_api_needs_it():
    for role_name, role in ROLES.items():
        for actions, resources, st in _allows(role):
            if any(r in ("*", "arn:aws:*") for r in resources):
                allowed = set(STAR_ACTIONS)
                if role_name == "NatManagerRole":
                    allowed |= NAT_MANAGER_STAR_ACTIONS
                extra = set(actions) - allowed
                assert (
                    not extra
                ), f"{role_name}.{st.get('Sid')}: '*' for {sorted(extra)}"
                if (
                    role_name != "PriceRefreshRole"
                ):  # ce / pricing live in us-east-1 only
                    assert st["Condition"]["StringEquals"][
                        "aws:RequestedRegion"
                    ], f"{role_name}.{st.get('Sid')}: pin '*' grants to the region"
            # no whole-service wildcard actions
            for action in actions:
                assert not action.endswith(":*") and action != "*", (role_name, action)


def test_the_wide_ec2_grant_is_the_nat_manager_s_alone():
    holders = [n for n, r in ROLES.items() if _can(r, "ec2:CreateNatGateway")]
    assert holders == ["NatManagerRole"]
    for name in ("TriggerRole", "NatTeardownRole", "BatchPollerRole"):
        assert not _can(ROLES[name], "ec2:DeleteNatGateway"), name


# --- 3. the review UIs and the authorizer cannot reach the dangerous APIs -------------------

UI_ROLES = ("DedupUIRole", "MdReviewUIRole", "UrlReviewUIRole")
EDGE_ROLES = UI_ROLES + ("DedupAuthRole", "MetricsRole")
FORBIDDEN_FOR_EDGE = (
    "ecs:RunTask",
    "ecs:StopTask",
    "ecs:UpdateService",
    "ec2:CreateNatGateway",
    "ec2:DeleteNatGateway",
    "ec2:CreateRoute",
    "secretsmanager:GetSecretValue",
    "lambda:InvokeFunction",
    "iam:PassRole",
    "batch:SubmitJob",
    "states:StartExecution",
    "scheduler:CreateSchedule",
    "ssm:PutParameter",
    "s3:DeleteObjectVersion",
)


@pytest.mark.parametrize("role_name", EDGE_ROLES)
def test_edge_roles_cannot_run_tasks_touch_the_nat_or_read_secrets(role_name):
    role = COMPUTE[role_name]
    for action in FORBIDDEN_FOR_EDGE:
        assert not _can(role, action), f"{role_name} can {action}"


def test_secrets_are_readable_only_by_the_roles_that_use_them():
    grok = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{ENV}-wwii-pipeline/grok-api-key-AbCdEf"
    xai = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{ENV}-wwii-pipeline/xai-management-key-AbCdEf"
    can_read_grok, can_read_xai = set(), set()
    for name, role in ROLES.items():
        for actions, resources, _ in _allows(role):
            if "secretsmanager:GetSecretValue" in actions:
                assert all(r.endswith("-??????") for r in resources), (name, resources)
                if any(fnmatch.fnmatch(grok, r) for r in resources):
                    can_read_grok.add(name)
                if any(fnmatch.fnmatch(xai, r) for r in resources):
                    can_read_xai.add(name)
    # the credit-check role reads both (task 1.1e); the xAI management key has no other Lambda
    assert can_read_grok == {
        "TriggerRole",
        "BatchPollerRole",
        "OcrMergeRole",
        "CreditCheckRole",
    }
    assert can_read_xai == {"CreditCheckRole"}


def test_the_ui_roles_delete_only_inside_their_prefixes():
    def deletes(role_name: str) -> List[str]:
        return [
            r
            for actions, resources, _ in _allows(COMPUTE[role_name])
            if "s3:DeleteObject" in actions
            for r in resources
        ]

    assert deletes("MdReviewUIRole") == []
    assert deletes("UrlReviewUIRole") == []
    assert deletes("DedupAuthRole") == []
    assert deletes("MetricsRole") == []
    base = f"arn:aws:s3:::{BUCKET}"
    assert sorted(deletes("DedupUIRole")) == sorted(
        f"{base}/output/{p}/*"
        for p in ("people", "places", "people_groups", "equipment")
    )


def test_the_ui_roles_write_only_their_own_prefixes():
    def puts(role_name: str) -> List[str]:
        return [
            r
            for actions, resources, _ in _allows(COMPUTE[role_name])
            if "s3:PutObject" in actions
            for r in resources
        ]

    base = f"arn:aws:s3:::{BUCKET}"
    assert puts("MdReviewUIRole") == [f"{base}/ocr-output/*/reviewed/*"]
    assert sorted(puts("UrlReviewUIRole")) == [
        f"{base}/contentrepository/_system/*",
        f"{base}/contentrepository/org-exact-downloads/*",
    ]
    assert all(
        p.startswith((f"{base}/output/", f"{base}/dedup/")) for p in puts("DedupUIRole")
    )
    assert puts("DedupAuthRole") == [] and puts("MetricsRole") == []


def test_the_authorizer_role_is_logs_only():
    role = COMPUTE["DedupAuthRole"]
    assert role["Properties"]["ManagedPolicyArns"] == [
        "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
    ]
    assert "Policies" not in role["Properties"]


def test_the_edge_roles_cannot_write_the_operator_dynamodb_rows():
    """The UI roles list the DynamoDB keys they may use (LeadingKeys); none is an operator row."""
    operator = (
        "rounds#",
        "reclock#",
        "pull#",
        "pullscan#",
        "copynote#",
        "credit#",
        "price#",
    )
    for name in ("DedupUIRole", "UrlReviewUIRole"):
        for _actions, _resources, st in _allows(COMPUTE[name]):
            keys = (
                st.get("Condition", {})
                .get("ForAllValues:StringLike", {})
                .get("dynamodb:LeadingKeys", [])
            )
            assert not [k for k in keys if k.startswith(operator)], (name, keys)
    for name in ("MdReviewUIRole", "DedupAuthRole", "MetricsRole"):
        assert not _can(COMPUTE[name], "dynamodb:PutItem"), name
        assert not _can(COMPUTE[name], "dynamodb:DeleteItem"), name


# --- 4. RunTask carries PassRole for the two ECS roles only --------------------------------


def test_only_the_roles_that_run_tasks_may_pass_the_ecs_roles():
    runners = {n for n, r in ROLES.items() if _can(r, "ecs:RunTask")}
    assert runners == {"TriggerRole", "BatchPollerRole", "OcrMergeRole"}
    for name, role in ROLES.items():
        passes = [
            (resources, st)
            for actions, resources, st in _allows(role)
            if "iam:PassRole" in actions
        ]
        if name in runners:
            # the trigger also launches the ClamAV scan task: its own role, passed on its own
            extra = [p for p in passes if p[0] == ["<GetAtt:AvScanTaskRole.Arn>"]]
            assert len(extra) == (name == "TriggerRole"), name
            passes = [p for p in passes if p not in extra]
            assert len(passes) == 1, name
            resources, st = passes[0]
            assert sorted(resources) == [
                "<Ref:ECSTaskExecutionRoleArn>",
                "<Ref:ECSTaskRoleArn>",
            ]
            assert st["Condition"]["StringEquals"]["iam:PassedToService"] == (
                "ecs-tasks.amazonaws.com"
            )
            for _resources, st in extra:
                assert st["Condition"]["StringEquals"]["iam:PassedToService"] == (
                    "ecs-tasks.amazonaws.com"
                )
        elif name == "NatTeardownRole":
            ((resources, st),) = passes
            assert resources == [
                f"arn:aws:iam::{ACCOUNT}:role/{ENV}-wwii-scheduler-role"
            ]
            assert st["Condition"]["StringEquals"]["iam:PassedToService"] == (
                "scheduler.amazonaws.com"
            )
        else:
            assert not passes, name


def test_run_task_is_limited_to_the_pipeline_cluster_and_named_task_definitions():
    for name in ("TriggerRole", "BatchPollerRole", "OcrMergeRole"):
        for actions, resources, st in _allows(ROLES[name]):
            if "ecs:RunTask" in actions:
                assert all(
                    ":task-definition/dev-wwii-" in r and r.endswith(":*")
                    for r in resources
                )
                assert "<" not in "".join(resources) and "*" not in "".join(
                    r[:-2] for r in resources
                )
                assert _text(st["Condition"]["ArnEquals"]["ecs:cluster"]).endswith(
                    ":cluster/dev-wwii-pipeline"
                )


# --- 5. cross-references hold ---------------------------------------------------------------


def test_every_invoked_function_is_a_function_of_the_stack():
    names = {
        _text(fn["Properties"]["FunctionName"]) for fn in _functions(COMPUTE).values()
    }
    names |= {
        f"{ENV}-wwii-phase3-enrich"
    }  # dedup-gate's UNCERTAIN target (see the matrix)
    prefix = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:"
    for role_name, role in ROLES.items():
        for actions, resources, _ in _allows(role):
            if "lambda:InvokeFunction" in actions:
                for r in resources:
                    assert r.startswith(prefix) and r[len(prefix) :] in names, (
                        role_name,
                        r,
                    )


def test_a_role_never_names_its_own_function_with_getatt():
    """!GetAtt <Function>.Arn inside the function's own role is a circular dependency."""
    for role_name, role in ROLES.items():
        for _actions, resources, _ in _allows(role):
            assert not [
                r for r in resources if r.startswith("<GetAtt:") and "Function" in r
            ], role_name


def test_the_slack_topic_is_published_only_by_the_formatter_role():
    events = _res("events.yaml")
    stmt = events["SlackTopicPublishPolicy"]["Properties"]["PolicyDocument"][
        "Statement"
    ][0]
    principal = stmt["Principal"]["AWS"]["If"]
    assert principal[1] == {"Ref": "SlackFormatterRoleArn"}
    main = _res("main.yaml")
    params = main["EventsStack"]["Properties"]["Parameters"]
    assert params["SlackFormatterRoleArn"] == {
        "GetAtt": "ComputeStack.Outputs.SlackFormatterRoleArn"
    }
    assert "LambdaExecutionRoleArn" not in params
    assert (
        "LambdaExecutionRoleArn" not in main["ComputeStack"]["Properties"]["Parameters"]
    )
    assert _load("compute.yaml")["Outputs"]["SlackFormatterRoleArn"]["Value"] == {
        "GetAtt": "SlackFormatterRole.Arn"
    }
    formatter = COMPUTE["SlackFormatterRole"]
    assert [(a, r) for a, r, _ in _allows(formatter)] == [
        (["sns:Publish"], [f"arn:aws:sns:{REGION}:{ACCOUNT}:{ENV}-wwii-slack"])
    ]


# --- 6. the explicit Denies that existed on the shared role still apply ---------------------


def _denies(role: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {st["Sid"]: st for st in _statements(role) if st["Effect"] == "Deny"}


def test_roles_that_write_the_bucket_deny_writes_to_the_pinned_weather_copy():
    for _name, role in ROLES.items():
        if _can(role, "s3:PutObject") or _can(role, "s3:DeleteObject"):
            deny = _denies(role)["NoPinnedWeatherWrites"]
            assert (
                _text(deny["Resource"][0])
                == f"arn:aws:s3:::{BUCKET}/reference/noaa-ghcnd/*"
            )
            assert {"s3:PutObject", "s3:DeleteObject"} <= set(deny["Action"])


def test_roles_with_an_unrestricted_cache_table_write_deny_the_operator_rows():
    for _name, role in ROLES.items():
        unrestricted = [
            st
            for actions, res, st in _allows(role)
            if {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"}
            & set(actions)
            and "Condition" not in st
            and any(r.endswith(f"table/{TABLE}") for r in res)
        ]
        if unrestricted:
            keys = _denies(role)["NoRoundApprovalWrites"]["Condition"][
                "ForAnyValue:StringLike"
            ]["dynamodb:LeadingKeys"]
            assert {
                "rounds#*",
                "reclock#*",
                "pull#*",
                "pullscan#*",
                "copynote#*",
                "openserp_engines#*",
            } == set(keys)


def test_the_unrestricted_cache_writers_are_the_three_that_need_arbitrary_keys():
    names = sorted(
        name
        for name, role in ROLES.items()
        if any(
            "dynamodb:PutItem" in actions
            and "Condition" not in st
            and any(r.endswith(f"table/{TABLE}") for r in res)
            for actions, res, st in _allows(role)
        )
    )
    assert names == ["BatchPollerRole", "OcrMergeRole", "TriggerRole"]


# --- 7. the ECS task role reads only the secrets the task code reads ------------------------

TASK_SECRETS = {
    "grok-api-key",
    "xai-management-key",
    "nara-api-key",
    "safe-browsing-api-key",
    "noaa-api-key",
}


def test_the_ecs_task_role_reads_only_named_secrets():
    role = _res("iam.yaml")["ECSTaskRole"]
    grants = [
        resources
        for actions, resources, _ in _allows(role)
        if "secretsmanager:GetSecretValue" in actions
    ]
    assert len(grants) == 1
    prefix = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{ENV}-wwii-pipeline/"
    got = set()
    for r in grants[0]:
        assert r.startswith(prefix) and r.endswith("-??????"), r
        got.add(r[len(prefix) : -len("-??????")])
    assert got == TASK_SECRETS


def test_the_ecs_task_role_still_writes_the_bucket_and_keeps_its_denies():
    role = _res("iam.yaml")["ECSTaskRole"]
    assert _can(role, "s3:PutObject") and _can(role, "s3:DeleteObject")
    assert {
        "NoPinnedWeatherWrites",
        "NoCreditGateWrites",
        "NoRoundApprovalWrites",
    } <= set(_denies(role))


def _trigger_s3_resources(action: str) -> List[str]:
    return [
        r
        for actions, resources, _ in _allows(COMPUTE["TriggerRole"])
        if action in actions
        for r in resources
    ]


def test_the_staged_prefixes_match_what_the_code_stages():
    """``av_scan.STAGED_PREFIXES`` is every prefix a binary is staged for: the ones the modules
    that write through ``S3Storage.write_bytes`` name, the fetched ones, and ``output/`` +
    ``artifacts/`` (ecs_entrypoint.s3_sync_up)."""
    from src.enrichment.award_source_pages import PRESERVE_PREFIX
    from src.extraction import corpus_links
    from src.ingestion.av_scan import FETCHED_PREFIXES, STAGED_PREFIXES
    from src.utils import find_pages, open_blocklists

    derived = {
        f"{p}/"
        for p in (
            find_pages.S3_PREFIX,
            open_blocklists.PREFIX,
            corpus_links.S3_PREFIX,
            PRESERVE_PREFIX,
            "output",
            "artifacts",
            "person_photos",
        )
    }
    assert set(STAGED_PREFIXES) == derived
    assert {f.split("/")[0] + "/" for f in FETCHED_PREFIXES} <= set(STAGED_PREFIXES)


def test_the_trigger_role_can_promote_every_staged_prefix_and_no_other():
    from src.ingestion.av_scan import STAGED_PREFIXES, UNSCANNED_PREFIX

    puts = _trigger_s3_resources("s3:PutObject")
    base = f"arn:aws:s3:::{BUCKET}/"
    for prefix in STAGED_PREFIXES:
        assert any(
            fnmatch.fnmatch(f"{base}{prefix}x/y.png", r) for r in puts
        ), f"the AV drain cannot promote into {prefix}"
    # nothing broader than the prefixes the code stages (plus the trigger's own zones)
    own = {
        "contentrepository/",
        "ocr-output/",
        "manifests/",
        "needs-review/",
        UNSCANNED_PREFIX,
        "quarantine/",
    }
    from src.dedup import REVIEW_STATUS_KEY

    for r in puts:
        if r == f"{base}{REVIEW_STATUS_KEY}":
            continue  # the Phase 1 launch resets the dedup review (trigger._reset_dedup_review)
        if r.startswith(f"{base}av-scan/"):
            continue  # its AV state sub-prefixes: test_the_trigger_role_writes_only_the_av_state_it_owns
        assert r.startswith(base) and r.endswith("/*"), r
        assert r[len(base) : -1] in own | set(STAGED_PREFIXES), r
    for prefix in (UNSCANNED_PREFIX,):
        for action in ("s3:GetObject", "s3:DeleteObject"):
            assert f"{base}{prefix}*" in _trigger_s3_resources(action)


def test_the_ecs_task_role_cannot_release_phase3_and_calls_only_what_the_code_calls():
    role = _res("iam.yaml")["ECSTaskRole"]
    denies = _denies(role)
    from src.dedup import REVIEW_STATUS_KEY

    denied = {_text(r) for r in denies["NoDedupReleaseWrites"]["Resource"]}
    assert denied == {
        f"${{DataBucketArn}}/{REVIEW_STATUS_KEY}",
        "${DataBucketArn}/dedup/history/*",
    }
    assert _text(denies["NoDedupCompletePublish"]["Resource"][0]).endswith(
        f"{ENV}-wwii-dedup-complete"
    )
    by_action = {}
    for actions, resources, _ in _allows(role):
        for a in actions:
            by_action.setdefault(a, set()).update(resources)
    arn = f"arn:aws:%s:{REGION}:{ACCOUNT}:"
    assert by_action["sns:Publish"] == {f"{arn % 'sns'}{ENV}-wwii-phase2-complete"}
    assert by_action["lambda:InvokeFunction"] == {
        f"{arn % 'lambda'}function:{ENV}-wwii-{n}"
        for n in ("nat-manager", "trigger", "credit-check")
    }


def test_nat_manager_deletes_only_what_it_tagged():
    role = COMPUTE["NatManagerRole"]
    cond = {}
    for actions, _resources, st in _allows(role):
        for a in ("ec2:DeleteNatGateway", "ec2:DeleteVpcEndpoints"):
            if a in actions:
                assert actions == [a]
                cond[a] = st["Condition"]["StringEquals"]
    assert _text(cond["ec2:DeleteNatGateway"]["ec2:ResourceTag/Name"]) == f"{ENV}-nat"
    assert (
        _text(cond["ec2:DeleteVpcEndpoints"]["ec2:ResourceTag/ManagedBy"])
        == f"{ENV}-wwii-pipeline"
    )


# --- 7. every function can raise an operator alert (observe_error -> publish_alert) -----------

PHASE2_TOPIC = f"arn:aws:sns:{REGION}:{ACCOUNT}:{ENV}-wwii-phase2-complete"

# Functions that must NOT publish to the phase2-complete topic, and why.
ALERT_EXCEPTIONS = {
    "SlackFormatterFunction": "consumes phase2-complete (it is subscribed); publishing back to "
    "it would loop. It publishes to the slack topic only",
    "DedupAuthFunction": "API Gateway authorizer; inline code that only checks a token and "
    "returns an IAM policy, it never calls observe_*",
    "S3NotificationFunction": "inline CloudFormation custom-resource handler (cfnresponse); it "
    "runs at deploy time and reports through the CloudFormation response",
}


def _alert_functions() -> List[Tuple[str, str, Dict[str, Any], Dict[str, Any]]]:
    out = []
    for name in ALL_TEMPLATES:
        res = _res(name)
        for logical, fn in _functions(res).items():
            if logical not in ALERT_EXCEPTIONS:
                out.append((name, logical, fn, res[_role_of(fn)]))
    return out


def test_every_exception_names_a_real_function():
    real = {k for n in ALL_TEMPLATES for k in _functions(_res(n))}
    assert set(ALERT_EXCEPTIONS) <= real


@pytest.mark.parametrize(
    "template,logical,fn,role",
    _alert_functions(),
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_every_function_alerts_to_the_phase2_complete_topic(
    template, logical, fn, role
):
    env = fn["Properties"].get("Environment", {}).get("Variables", {})
    assert (
        _text(env.get("NOTIFICATION_TOPIC_ARN", "<missing>")) == PHASE2_TOPIC
    ), f"{template}:{logical} would log alerts only"
    grants = [
        (actions, res)
        for actions, res, st in _allows(role)
        if "Condition" not in st
        and any(fnmatch.fnmatch("sns:publish", a.lower()) for a in actions)
    ]
    assert any(
        PHASE2_TOPIC in res for _a, res in grants
    ), f"{template}:{logical} role cannot sns:Publish to {PHASE2_TOPIC}"
    for _a, res in grants:
        assert "*" not in res, f"{template}:{logical} publishes to a wildcard"


def test_exceptions_do_not_publish_to_the_phase2_complete_topic():
    for name in ALL_TEMPLATES:
        res = _res(name)
        for logical in set(ALERT_EXCEPTIONS) & set(_functions(res)):
            fn = res[logical]
            env = fn["Properties"].get("Environment", {}).get("Variables", {})
            assert "NOTIFICATION_TOPIC_ARN" not in env, logical
            assert not any(
                PHASE2_TOPIC in r for _a, r, _s in _allows(res[_role_of(fn)])
            ), logical


def test_the_trigger_role_can_read_back_every_promotion_destination():
    """The AV drain verifies a promoted copy by reading it (av_scan._copy_verified heads it):
    without s3:GetObject on find-pages/ (2026-12-11) the copy landed, its check got 403, and the
    original stayed in unscanned/, rescanned every 15 minutes."""
    from src.ingestion.av_scan import STAGED_PREFIXES

    gets = _trigger_s3_resources("s3:GetObject")
    base = f"arn:aws:s3:::{BUCKET}/"
    for prefix in STAGED_PREFIXES:
        assert any(
            fnmatch.fnmatch(f"{base}{prefix}x/y.png", r) for r in gets
        ), f"the AV drain cannot verify a copy promoted into {prefix}"


def test_no_role_tags_objects_for_the_av_block_any_more():
    """Review round 1 (M2/M8): the block is a marker object, not a tag (PutObjectTagging replaces
    the whole tag set and wiped the tags other writers set)."""
    role = COMPUTE["TriggerRole"]
    assert not _can(role, "s3:PutObjectTagging")
    assert not _can(role, "s3:GetObjectTagging")
    base = f"arn:aws:s3:::{BUCKET}/"
    # the trigger reads all of av-scan/ and writes/deletes only the sub-prefixes it owns (below)
    assert f"{base}av-scan/*" in _trigger_s3_resources("s3:GetObject")
    for action in ("s3:PutObject", "s3:DeleteObject"):
        assert f"{base}av-scan/*" not in _trigger_s3_resources(action)
    blocked = f"{base}av-scan/blocked/x.json"
    for action in ("s3:PutObject", "s3:DeleteObject"):
        assert any(fnmatch.fnmatch(blocked, r) for r in _trigger_s3_resources(action))


def test_the_conditional_delete_needs_get_and_delete_on_every_key_it_deletes():
    """``delete_object(IfMatch=...)`` needs BOTH s3:DeleteObject and s3:GetObject on the key (S3
    conditional deletes, 2025-09): every Delete grant of the roles that make one has a Get grant.
    """
    base = f"arn:aws:s3:::{BUCKET}/"
    gets = _trigger_s3_resources("s3:GetObject")
    deletes = _trigger_s3_resources("s3:DeleteObject")
    assert deletes
    for resource in deletes:
        assert any(
            fnmatch.fnmatch(resource.replace("*", "x"), g) for g in gets
        ), f"the trigger can delete {resource} but not read it: a conditional delete would 403"
    # the paths av_scan deletes conditionally: the staged original, a blocked/quarantined upload,
    # the drain lock
    for key in ("unscanned/a.png", "contentrepository/b/x.pdf", "unscanned/.scan-lock"):
        assert any(fnmatch.fnmatch(base + key, g) for g in gets), key
        assert any(fnmatch.fnmatch(base + key, d) for d in deletes), key
    ecs = _res("iam.yaml")["ECSTaskRole"]
    assert _can(ecs, "s3:GetObject") and _can(ecs, "s3:DeleteObject")


AV_SCAN_ROLE = f"{ENV}-wwii-av-scan-task-role"
AV_FRESHCLAM_ROLE = f"{ENV}-wwii-av-freshclam-task-role"


def _task_role(task_def: str) -> str:
    role = COMPUTE[task_def]["Properties"]["TaskRoleArn"]
    assert (
        "GetAtt" in role
    ), f"{task_def} must run under a role of its own, not {role!r}"
    return role["GetAtt"].split(".")[0]


def test_the_av_tasks_run_under_roles_of_their_own_not_the_shared_task_role():
    assert _task_role("AvScanTaskDef") == "AvScanTaskRole"
    assert _task_role("AvSignatureUpdateTaskDef") == "AvFreshclamTaskRole"
    assert COMPUTE["AvScanTaskRole"]["Properties"]["RoleName"] == {
        "Sub": "${EnvironmentName}-wwii-av-scan-task-role"
    }
    assert COMPUTE["AvFreshclamTaskRole"]["Properties"]["RoleName"] == {
        "Sub": "${EnvironmentName}-wwii-av-freshclam-task-role"
    }
    for name in ("AvScanTaskRole", "AvFreshclamTaskRole"):
        trust = COMPUTE[name]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        assert trust[0]["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}


def test_the_scan_task_role_reads_what_it_scans_and_writes_only_its_results():
    role = COMPUTE["AvScanTaskRole"]
    base = f"arn:aws:s3:::{BUCKET}/"
    grants = {a: r for actions, r, _ in _allows(role) for a in actions}
    assert set(grants["s3:GetObject"]) == {
        f"{base}contentrepository/*",
        f"{base}unscanned/*",
        f"{base}clamav-sigs/*",
    }
    assert grants["s3:PutObject"] == [f"{base}av-scan/results/*"]
    assert not _can(role, "s3:DeleteObject") and not _can(role, "s3:PutObjectTagging")
    assert not _can(role, "dynamodb:PutItem") and not _can(role, "ecs:RunTask")
    assert not any("*" == r for _a, rs, _ in _allows(role) for r in rs)


def test_the_freshclam_role_writes_only_the_signature_database():
    role = COMPUTE["AvFreshclamTaskRole"]
    base = f"arn:aws:s3:::{BUCKET}/"
    s3 = [(a, r) for a, r, _ in _allows(role) if any(x.startswith("s3:") for x in a)]
    assert len(s3) == 1
    actions, resources = s3[0]
    assert resources == [f"{base}clamav-sigs/*"]
    assert set(actions) == {"s3:PutObject", "s3:AbortMultipartUpload"}
    assert not _can(role, "s3:GetObject") and not _can(role, "s3:DeleteObject")


def test_the_freshclam_schedule_runs_under_its_own_events_role():
    """EventBridge cannot assume the ECS task role, which has no PassRole on the freshclam task
    role: the rule uses a role of its own (trust events.amazonaws.com), least privilege.
    """
    rule = COMPUTE["AvFreshclamSchedule"]["Properties"]
    (target,) = rule["Targets"]
    assert target["RoleArn"] == {"GetAtt": "AvFreshclamScheduleRole.Arn"}
    role = COMPUTE["AvFreshclamScheduleRole"]
    trust = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert [t["Principal"] for t in trust] == [{"Service": "events.amazonaws.com"}]
    grants = {a: (r, st) for actions, r, st in _allows(role) for a in actions}
    assert set(grants) == {"ecs:RunTask", "iam:PassRole"}
    run, run_st = grants["ecs:RunTask"]
    assert run == [
        f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{ENV}-wwii-av-freshclam:*"
    ]
    assert "ecs:cluster" in run_st["Condition"]["ArnEquals"]
    passed, pass_st = grants["iam:PassRole"]
    assert passed == [
        "<GetAtt:AvFreshclamTaskRole.Arn>",
        "<Ref:ECSTaskExecutionRoleArn>",
    ]
    assert pass_st["Condition"]["StringEquals"] == {
        "iam:PassedToService": "ecs-tasks.amazonaws.com"
    }
    assert "*" not in "".join(passed)


def test_the_trigger_role_cannot_write_the_scan_results_or_the_signatures():
    """It may write av-scan/ (markers) - the BUCKET POLICY is what denies it av-scan/results/ and
    clamav-sigs/ (see the next test); and the trigger role grants nothing on clamav-sigs/.
    """
    role = COMPUTE["TriggerRole"]
    assert not any("clamav-sigs" in r for _a, rs, _ in _allows(role) for r in rs)


def _bucket_policy_statements() -> Dict[str, Dict[str, Any]]:
    policy = _res("storage.yaml")["DataBucketPolicy"]["Properties"]["PolicyDocument"]
    return {
        st["Sid"]: st
        for st in policy["Statement"]
        if isinstance(st, dict) and "Sid" in st
    }


@pytest.mark.parametrize(
    "sid, prefix, role",
    [
        ("DenyAvSignatureWritesExceptFreshclam", "clamav-sigs/*", AV_FRESHCLAM_ROLE),
    ],
)
def test_the_bucket_policy_denies_every_other_principal_the_av_results_and_signatures(
    sid, prefix, role
):
    st = _bucket_policy_statements()[sid]
    assert st["Effect"] == "Deny" and st["Principal"] == "*"
    assert {"s3:PutObject", "s3:DeleteObject", "s3:DeleteObjectVersion"} <= set(
        st["Action"]
    )
    assert st["Resource"]["Sub"] == "${DataBucket.Arn}/" + prefix
    cond = st["Condition"]["ArnNotEquals"]["aws:PrincipalArn"]["Sub"]
    assert (
        cond
        == f"arn:aws:iam::${{AWS::AccountId}}:role/${{EnvironmentName}}-wwii-{role.split('-wwii-')[1]}"
    )
    # the named role is the one the stack creates (the policy names it by its fixed RoleName)
    created = {
        v["Properties"]["RoleName"]["Sub"].replace("${EnvironmentName}", ENV)
        for v in COMPUTE.values()
        if v["Type"] == "AWS::IAM::Role"
    }
    assert role in created


def test_the_unscanned_zone_expires_noncurrent_versions_within_days():
    rules = {
        r["Id"]: r
        for r in _res("storage.yaml")["DataBucket"]["Properties"][
            "LifecycleConfiguration"
        ]["Rules"]
    }
    rule = rules["ExpireUnscannedVersions"]
    assert rule["Prefix"] == "unscanned/" and rule["Status"] == "Enabled"
    assert 1 <= rule["NoncurrentVersionExpiration"]["NoncurrentDays"] <= 7
    assert rule["ExpiredObjectDeleteMarker"] is True
    # a few days, not forever, and nothing else of the zone's neighbours is touched
    assert not any(
        r.get("Prefix", "").startswith(("quarantine/", "contentrepository/"))
        for r in rules.values()
        if "NoncurrentVersionExpiration" in r
    )


def test_the_freshclam_task_alerts_to_the_phase2_complete_topic():
    """A failed signature refresh alerts through observe_error: the task needs the topic."""
    env = {
        e["Name"]: _text(e["Value"])
        for e in COMPUTE["AvSignatureUpdateTaskDef"]["Properties"][
            "ContainerDefinitions"
        ][0]["Environment"]
    }
    assert env["NOTIFICATION_TOPIC_ARN"].endswith("-wwii-phase2-complete")
    assert env[
        "AWS_DEFAULT_REGION"
    ]  # the container has no config.yaml to learn the region from


def test_s3_error_code_reads_a_client_error_and_nothing_else():
    from botocore.exceptions import ClientError

    from src.utils.aws_clients import s3_error_code

    assert s3_error_code(ClientError({"Error": {"Code": "AccessDenied"}}, "Get")) == (
        "AccessDenied"
    )
    assert s3_error_code(ValueError("x")) == ""


# --- review round 6 (S-H1): who may write the AV state under av-scan/ ---------------------------


def _covers(action: str, key: str) -> bool:
    base = f"arn:aws:s3:::{BUCKET}/"
    return any(fnmatch.fnmatch(base + key, r) for r in _trigger_s3_resources(action))


def test_the_trigger_role_writes_only_the_av_state_it_owns():
    """Every av-scan/ key av_scan.py writes (and deletes) is granted, and nothing else under
    av-scan/: not the scan results (the scan task's) and not the operator release records.
    """
    import src.ingestion.av_scan as av

    writes = [
        f"{prefix}x.json"
        for prefix in (
            av.BLOCKED_MARKERS,
            av.HELD_MARKERS,
            av.HELD_CLAIMS,
            av.OVERSIZE_MARKERS,
            av.INFECTED_MARKERS,
        )
    ] + [av.LAST_VERDICT_KEY]
    for key in writes:
        assert _covers("s3:PutObject", key), key
    for prefix in (av.BLOCKED_MARKERS, av.HELD_MARKERS, av.HELD_CLAIMS):
        assert _covers("s3:DeleteObject", f"{prefix}x.json"), prefix
    for key in ("av-scan/results/r.json", f"{av.RELEASED_MARKERS}x.json"):
        assert not _covers("s3:PutObject", key), key
        assert not _covers("s3:DeleteObject", key), key
    assert not _covers("s3:DeleteObject", av.LAST_VERDICT_KEY)


STORAGE = _load("storage.yaml")


def _principals(st: Dict[str, Any]) -> List[str]:
    """The ARNs a Deny statement exempts (``ArnNotEquals``), every branch of an ``!If`` flattened,
    with the operator parameter shown as ``<Ref:AvReleaseOperatorArns>``."""
    raw = json.dumps(st["Condition"])
    return sorted(set(re.findall(r"role/\$\{EnvironmentName\}-wwii-[a-z0-9-]+", raw)))


def test_the_release_records_are_writable_only_by_the_listed_operators():
    st = _bucket_policy_statements()["DenyAvReleasePutExceptOperators"]
    assert st["Effect"] == "Deny" and st["Principal"] == "*"
    assert st["Action"] == "s3:PutObject"  # (deletion: the next test)
    assert st["Resource"]["Sub"] == "${DataBucket.Arn}/av-scan/released/*"
    # with operators: everyone but them is denied; without: everyone (no Condition at all)
    cond = st["Condition"]["If"]
    assert cond[0] == "HasAvReleaseOperators"
    assert cond[1] == {
        "ArnNotEquals": {"aws:PrincipalArn": {"Ref": "AvReleaseOperatorArns"}}
    }
    assert cond[2] == {"Ref": "AWS::NoValue"}
    # no pipeline role is an exception: the only exempted principals are the parameter's
    assert _principals(st) == []
    param = STORAGE["Parameters"]["AvReleaseOperatorArns"]
    assert param["Type"] == "CommaDelimitedList" and param["Default"] == ""
    assert "HasAvReleaseOperators" in STORAGE["Conditions"]


def _cond_value(node: Any, params: Dict[str, str]) -> Any:
    """A template Conditions expression evaluated with ``params`` (Ref -> its value)."""
    if not isinstance(node, dict):
        return node
    ((fn, arg),) = node.items()
    if fn == "Ref":
        return params[arg]
    if fn == "Join":
        return arg[0].join(str(_cond_value(x, params)) for x in arg[1])
    if fn == "Equals":
        return _cond_value(arg[0], params) == _cond_value(arg[1], params)
    if fn == "Not":
        return not _cond_value(arg[0], params)
    raise AssertionError(f"unhandled condition function {fn}")


def _av_conditions(ops: bool, admins: bool) -> Dict[str, bool]:
    """The template's own Conditions resolved for an empty / non-empty AvReleaseOperatorArns and
    AvAdminArns (a list parameter is a list: its Join is the empty string when it is empty).
    """
    params = {
        "AvReleaseOperatorArns": ["arn-op-1", "arn-op-2"] if ops else [],
        "AvAdminArns": ["arn-admin"] if admins else [],
    }

    def lists(node):  # Join over a Ref to a list parameter
        if isinstance(node, dict) and set(node) == {"Join"}:
            sep, inner = node["Join"]
            if isinstance(inner, dict) and set(inner) == {"Ref"}:
                return sep.join(params.get(inner["Ref"], []))
        return None

    out = {}
    for name, expr in STORAGE["Conditions"].items():
        if not name.startswith("HasAv"):
            continue
        ((fn, (eq,)),) = expr.items()  # Not: [Equals: [Join, '']]
        assert fn == "Not" and set(eq) == {"Equals"}
        joined, empty = eq["Equals"]
        out[name] = not (lists(joined) == empty)
    return out


def _arns(node: Any, conds: Dict[str, bool]) -> "set[str]":
    """The principals a Condition ARN-list value names, with the conditions resolved (``!If``
    picks its branch; a parameter Ref is the operators / the admins)."""
    if isinstance(node, list):
        return set().union(*(_arns(x, conds) for x in node)) if node else set()
    if not isinstance(node, dict):
        return {node}
    ((fn, arg),) = node.items()
    if fn == "If":
        return _arns(arg[1] if conds[arg[0]] else arg[2], conds)
    if fn == "Ref":
        return {{"AvReleaseOperatorArns": "operator", "AvAdminArns": "admin"}[arg]}
    if fn == "Sub":
        return set(re.findall(r"wwii-([a-z-]+)-role", arg))
    if fn == "Join":
        return _arns(arg[1], conds)
    if fn == "Split":
        return _arns(arg[1], conds)
    raise AssertionError(f"unhandled function {fn}")


def _deny_applies(cond: Any, principal: str, conds: Dict[str, bool]) -> bool:
    """Whether one Deny's Condition holds for ``principal`` (``"anonymous"``: the request has no
    aws:PrincipalArn key at all: ArnNotEquals is then true, ArnEquals false)."""
    while isinstance(cond, dict) and set(cond) == {"If"}:
        _, yes, no = cond["If"]
        cond = yes if conds[cond["If"][0]] else no
    if cond is None or cond == {"Ref": "AWS::NoValue"}:
        return True  # no Condition: the Deny holds for everyone
    ((op, body),) = cond.items()
    named = _arns(body["aws:PrincipalArn"], conds)
    if op == "ArnNotEquals":
        return principal == "anonymous" or principal not in named
    assert op == "ArnEquals", op
    return principal != "anonymous" and principal in named


def _av_denied(
    principal: str,
    key: str,
    action: str = "s3:PutObject",
    ops: bool = True,
    admins: bool = True,
) -> bool:
    """True when the bucket policy denies ``principal`` (trigger, av-scan-task, ecs-task, operator,
    admin, other, anonymous) ``action`` on ``key``: every Deny evaluated against the template with
    its Conditions resolved for a non-empty / empty operator list and administrator list.
    """
    import fnmatch

    base = "${DataBucket.Arn}/"
    conds = _av_conditions(ops, admins)
    for st in _bucket_policy_statements().values():
        actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        if st["Effect"] != "Deny" or action not in actions:
            continue
        if "Resource" in st:
            res = st["Resource"]
            res = res if isinstance(res, list) else [res]
            hit = any(
                isinstance(r, dict)
                and "Sub" in r
                and r["Sub"].startswith(base)
                and fnmatch.fnmatch(key, r["Sub"][len(base) :])
                for r in res
            )
        else:
            nr = st["NotResource"]["Sub"][len(base) :]
            hit = not fnmatch.fnmatch(key, nr)
        if hit and _deny_applies(st.get("Condition"), principal, conds):
            return True
    return False


_AV_COMBOS = [(o, a) for o in (True, False) for a in (True, False)]


@pytest.mark.parametrize("ops, admins", _AV_COMBOS)
def test_the_av_conditions_resolve_from_the_template_for_each_combination(ops, admins):
    assert _av_conditions(ops, admins) == {
        "HasAvReleaseOperators": ops,
        "HasAvAdmins": admins,
    }


@pytest.mark.parametrize("ops, admins", _AV_COMBOS)
def test_released_put_is_denied_to_all_but_the_operators(ops, admins):
    key = "av-scan/released/k.json"
    for who in ("trigger", "av-scan-task", "ecs-task", "admin", "other", "anonymous"):
        assert _av_denied(who, key, "s3:PutObject", ops, admins), who
    assert _av_denied("operator", key, "s3:PutObject", ops, admins) is (not ops)


@pytest.mark.parametrize("ops, admins", _AV_COMBOS)
def test_released_delete_by_operator_and_admin_follows_the_lists(ops, admins):
    key = "av-scan/released/k.json"
    for action in ("s3:DeleteObject", "s3:DeleteObjectVersion"):
        for who in ("trigger", "av-scan-task", "ecs-task", "other", "anonymous"):
            assert _av_denied(who, key, action, ops, admins), (who, action)
        assert _av_denied("operator", key, action, ops, admins) is (not ops)
        assert _av_denied("admin", key, action, ops, admins) is (not admins)


@pytest.mark.parametrize("ops, admins", _AV_COMBOS)
def test_state_delete_is_the_trigger_operators_and_admins_only(ops, admins):
    key = "av-scan/held/k.json"
    for action in ("s3:DeleteObject", "s3:DeleteObjectVersion"):
        assert not _av_denied("trigger", key, action, ops, admins)
        assert _av_denied("operator", key, action, ops, admins) is (not ops)
        assert _av_denied("admin", key, action, ops, admins) is (not admins)
        # the scan task is kept out of everything but results/ (DenyAvScanTaskWritesOutsideResults)
        for who in ("av-scan-task", "ecs-task", "other", "anonymous"):
            assert _av_denied(who, key, action, ops, admins), who


@pytest.mark.parametrize("ops, admins", _AV_COMBOS)
def test_results_delete_is_the_scan_task_and_admins_only(ops, admins):
    key = "av-scan/results/r.json"
    for action in ("s3:DeleteObject", "s3:DeleteObjectVersion"):
        assert not _av_denied("av-scan-task", key, action, ops, admins)
        assert _av_denied("admin", key, action, ops, admins) is (not admins)
        for who in ("trigger", "operator", "ecs-task", "other", "anonymous"):
            assert _av_denied(who, key, action, ops, admins), who


@pytest.mark.parametrize("ops, admins", _AV_COMBOS)
def test_state_put_is_never_open_to_an_admin_and_follows_the_operators(ops, admins):
    key = "av-scan/held/k.json"
    assert not _av_denied("trigger", key, "s3:PutObject", ops, admins)
    assert _av_denied("operator", key, "s3:PutObject", ops, admins) is (not ops)
    for who in ("admin", "ecs-task", "other", "anonymous"):
        assert _av_denied(who, key, "s3:PutObject", ops, admins), who


def _av_prefixes_in_code() -> "set[str]":
    """Every ``av-scan/<sub-prefix>`` the code names (constants, messages, comments): a new one
    must be classified in ``_AV_WRITERS`` below."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    found: "set[str]" = set()
    for path in [
        *(root / "src").rglob("*.py"),
        *(root / "scripts").glob("*.py"),
        *(root / "lambda_handlers").glob("*.py"),
        *root.glob("*.py"),
        *(root / "ecs_modules").rglob("*.py"),
    ]:
        for m in re.finditer(r"av-scan/([a-z][a-z0-9_.-]*)", path.read_text()):
            found.add(m.group(1).rstrip(".-"))
    return found


#: who may write each sub-prefix of av-scan/ (R8 S-M2). Anything else is "everyone but these".
_AV_WRITERS = {
    "results": {"av-scan-task"},
    "released": {"operator"},
    "held": {"trigger", "operator"},
    "held-claim": {"trigger", "operator"},
    "oversize": {"trigger", "operator"},
    "blocked": {"trigger", "operator"},
    "infected": {"trigger", "operator"},
    "quarantine-reason": {"trigger", "operator"},
    "last_verdict.json": {"trigger", "operator"},
}
_AV_PRINCIPALS = ("trigger", "av-scan-task", "ecs-task", "operator", "admin", "other")


def test_every_av_scan_prefix_the_code_names_is_writable_by_exactly_its_writer():
    """R8 S-M2: grep of every ``av-scan/<sub>`` in the code; each is classified, and the bucket
    policy denies every principal but its intended writers (also for a prefix added tomorrow).
    """
    code = _av_prefixes_in_code()
    assert code <= set(
        _AV_WRITERS
    ), f"classify new av-scan/ prefixes: {code - set(_AV_WRITERS)}"
    # the writers that exist: av_scan.py (trigger), av_release.py (operator), av_entrypoint.py
    # (scan task, results/ only); ecs_entrypoint / phase1_handler / web_photos / av_totals only read
    for prefix, writers in {
        **_AV_WRITERS,
        "a-prefix-added-later": {"trigger", "operator"},
    }.items():
        key = f"av-scan/{prefix}/x.json" if "." not in prefix else f"av-scan/{prefix}"
        for who in _AV_PRINCIPALS:
            assert _av_denied(who, key, "s3:PutObject") is (who not in writers), (
                who,
                key,
            )
            # R8 owner rule: an administrator may DELETE anywhere under av-scan/, never PUT
            deleters = writers | {"admin"}
            for action in ("s3:DeleteObject", "s3:DeleteObjectVersion"):
                assert _av_denied(who, key, action) is (who not in deleters), (
                    who,
                    key,
                    action,
                )


def test_an_admin_can_delete_but_not_put_under_av_scan_and_only_there():
    for key in (
        "av-scan/results/r.json",
        "av-scan/released/k.json",
        "av-scan/held/k.json",
    ):
        assert not _av_denied("admin", key, "s3:DeleteObject")
        assert not _av_denied("admin", key, "s3:DeleteObjectVersion")
        assert _av_denied("admin", key, "s3:PutObject")
    # the exemption is the parameter's: nobody is an admin by default, and no pipeline role is
    param = STORAGE["Parameters"]["AvAdminArns"]
    assert param["Type"] == "CommaDelimitedList" and param["Default"] == ""
    assert "HasAvAdmins" in STORAGE["Conditions"]
    assert (
        param["AllowedPattern"]
        == STORAGE["Parameters"]["AvReleaseOperatorArns"]["AllowedPattern"]
    )
    for sid, st in _bucket_policy_statements().items():
        if "Put" in sid and sid.startswith("DenyAv"):
            assert "AvAdminArns" not in json.dumps(st), sid


def test_the_admin_pattern_accepts_an_identity_center_role_path_and_no_pipeline_role():
    pattern = STORAGE["Parameters"]["AvAdminArns"]["AllowedPattern"]
    acct = "arn:aws:iam::123456789012:role/"
    sso = acct + "aws-reserved/sso.amazonaws.com/AWSReservedSSO_Admin_0123456789abcdef"
    assert re.match(pattern, sso)
    assert re.match(
        pattern,
        acct + "aws-reserved/sso.amazonaws.com/eu-west-1/AWSReservedSSO_Admin_ab",
    )
    for bad in (
        acct + "*",
        acct + "dev-wwii-trigger-role",
        acct + "dev-wwii-lambda-role",
    ):
        assert not re.match(pattern, bad), bad
    main = _load("main.yaml")["Parameters"]["AvAdminArns"]
    assert main["AllowedPattern"] == pattern and main["Default"] == ""


def test_the_scan_task_writes_nothing_but_its_results_anywhere_in_the_bucket():
    for key in (
        "av-scan/held/x.json",
        "contentrepository/a.pdf",
        "clamav-sigs/main.cvd",
    ):
        assert _av_denied("av-scan-task", key)
    assert not _av_denied("av-scan-task", "av-scan/results/r.json")


def test_every_trigger_writable_av_prefix_is_granted_to_the_trigger_role():
    """The bucket policy leaves the trigger room; its IAM grant must hold every prefix it writes."""
    for prefix, writers in _AV_WRITERS.items():
        if "trigger" in writers:
            key = (
                f"av-scan/{prefix}/x.json" if "." not in prefix else f"av-scan/{prefix}"
            )
            assert _covers("s3:PutObject", key), key


def test_the_av_state_policy_exempts_the_trigger_the_scan_task_and_the_operators_only():
    st = _bucket_policy_statements()["DenyAvStatePutExceptTrigger"]
    assert st["Effect"] == "Deny" and st["Principal"] == "*"
    assert st["Action"] == "s3:PutObject"
    assert st["Resource"]["Sub"] == "${DataBucket.Arn}/av-scan/*"
    assert "AvAdminArns" not in json.dumps(st)  # an administrator cannot forge state
    assert _principals(st) == [
        "role/${EnvironmentName}-wwii-av-scan-task-role",
        "role/${EnvironmentName}-wwii-trigger-role",
    ]
    exempt = json.dumps(st["Condition"])
    assert "ecs-task-role" not in exempt and "AvReleaseOperatorArns" in exempt


def test_only_the_trigger_writes_the_blocked_and_infected_markers():
    """R7 S-H1: the denial of ``av-scan/blocked/*`` and ``av-scan/infected/*`` may only exempt the
    roles that really write them. Both are written by ``av_scan`` alone, which only the trigger
    Lambda runs; every other module that touches them (ecs_entrypoint, phase1_handler, web_photos)
    only READS them, so no ECS/OCR/Lambda write is denied."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    writers = []
    for path in [
        *(root / "src").rglob("*.py"),
        *(root / "scripts").glob("*.py"),
        *(root / "lambda_handlers").glob("*.py"),
        *root.glob("*.py"),
        *(root / "ecs_modules").rglob("*.py"),
    ]:
        text = path.read_text()
        if re.search(
            r"BLOCKED_MARKERS|INFECTED_MARKERS|av-scan/(blocked|infected)", text
        ):
            writers.append(path.relative_to(root).as_posix())
    # av_scan owns the prefixes; nothing else names them (the entrypoint / handler / web_photos
    # use av_scan's functions: refused_keys, list_blocked_markers, was_infected)
    assert sorted(writers) == [
        "lambda_handlers/phase1_handler.py",  # comments pointing the operator at the prefix
        "lambda_handlers/trigger_handler.py",  # (the trigger is the role that runs av_scan)
        "src/ingestion/av_scan.py",
    ]
    # the one role that runs av_scan's drain: trigger (compute.yaml S3Write lists both prefixes)
    compute = (root / "cloudformation" / "compute.yaml").read_text()
    assert "av-scan/blocked/*" in compute and "av-scan/infected/*" in compute


def test_the_operator_pattern_excludes_every_pipeline_role_the_templates_create():
    """R8 S-L1: the AllowedPattern lookahead names EVERY ``<env>-wwii-*`` role of the templates (a
    CFN Rule cannot pin the operators' account to AWS::AccountId: Rules build no strings), in both
    the parent and the storage stack."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "cloudformation"
    names = {
        m
        for f in root.glob("*.yaml")
        for m in re.findall(
            r"RoleName: !Sub \$\{EnvironmentName\}-wwii-(\S+)", f.read_text()
        )
    }
    assert len(names) > 30
    for template in ("main.yaml", "storage.yaml"):
        text = (root / template).read_text()
        pattern = re.search(r"AllowedPattern: '(\^\$\|[^']+)'", text).group(1)
        assert re.fullmatch(r"\^\$\|\^\(\?!\.\*-wwii-\(([^)]+)\)\$\)arn:.*", pattern)
        listed = set(re.search(r"-wwii-\(([^)]+)\)\$", pattern).group(1).split("|"))
        assert names <= listed, names - listed
        rx = re.compile(pattern)
        acct = "arn:aws:iam::123456789012:role/"
        for name in (
            "trigger-role",
            "ecs-task-role",
            "batch-job-role",
            "github-deploy",
        ):
            assert not rx.match(f"{acct}dev-wwii-{name}"), name
        assert rx.match(f"{acct}dev-ops") and rx.match("")


def test_no_pipeline_role_is_an_av_release_operator_by_default():
    """The default lists nobody, and the three pipeline roles are not named in any release rule."""
    stmts = _bucket_policy_statements()
    text = json.dumps(
        [
            stmts["DenyAvReleasePutExceptOperators"],
            stmts["DenyAvReleaseDeleteExceptOperatorsAndAdmins"],
        ]
    )
    for role in ("trigger-role", "ecs-task-role", "av-scan-task-role"):
        assert role not in text
    assert STORAGE["Parameters"]["AvReleaseOperatorArns"]["Default"] == ""


# --- review round 9 (M1b): quarantine/ is written by the trigger and the operators only ----------
# grep of every writer of "quarantine/" (src/, scripts/, lambda_handlers/, ecs_entrypoint.py):
# av_scan.py, run by the trigger role (_quarantine, the drain's _move_infected, the quarantine/.keep
# marker, quarantine/frozen/ submitter markers), and av_release.py (an operator, delete only).
_QUARANTINE_KEYS = (
    "quarantine/contentrepository/user-x/book.pdf",
    "quarantine/.keep",
    "quarantine/frozen/someone.json",
)


@pytest.mark.parametrize("ops, admins", _AV_COMBOS)
def test_quarantine_put_is_the_trigger_and_the_operators_only(ops, admins):
    for key in _QUARANTINE_KEYS:
        assert not _av_denied("trigger", key, "s3:PutObject", ops, admins), key
        assert _av_denied("operator", key, "s3:PutObject", ops, admins) is (not ops)
        # the scan task, the ECS task role (and with it the OCR/Batch task), every other Lambda,
        # an administrator (delete, never put) and an anonymous caller
        for who in ("av-scan-task", "ecs-task", "admin", "other", "anonymous"):
            assert _av_denied(who, key, "s3:PutObject", ops, admins), (who, key)


@pytest.mark.parametrize("ops, admins", _AV_COMBOS)
def test_quarantine_delete_is_the_operators_and_admins_only(ops, admins):
    for key in _QUARANTINE_KEYS:
        for action in ("s3:DeleteObject", "s3:DeleteObjectVersion"):
            assert _av_denied("operator", key, action, ops, admins) is (not ops)
            assert _av_denied("admin", key, action, ops, admins) is (not admins)
            # the trigger never deletes under quarantine/ (its IAM grants none)
            for who in ("trigger", "av-scan-task", "ecs-task", "other", "anonymous"):
                assert _av_denied(who, key, action, ops, admins), (who, key, action)


def test_the_quarantine_denies_cover_only_quarantine_and_no_prefix_a_task_writes():
    """Nothing a pipeline task legitimately writes is denied: the quarantine/ Deny names that
    prefix alone (the ECS task role, whose IAM covers the whole bucket, keeps every other key).
    """
    for key in (
        "contentrepository/x/book.pdf",
        "unscanned/contentrepository/x/book.pdf",
        "needs-review/av-infected/x.json",
        "ocr-output/x/page1.json",
        "output/content/x/chapter1.json",
    ):
        assert not _av_denied("ecs-task", key, "s3:PutObject")
        assert not _av_denied("trigger", key, "s3:PutObject")


def test_the_trigger_role_keeps_its_iam_put_on_quarantine():
    """The Deny exempts the trigger; its Allow must still be there (compute.yaml S3Write)."""
    assert f"arn:aws:s3:::{BUCKET}/quarantine/*" in _trigger_s3_resources(
        "s3:PutObject"
    )


def test_the_trigger_reads_exact_versions_only_where_the_av_gate_does():
    """Round-10 reviews: the AV gate copies the exact scanned version (CopySource VersionId, from
    unscanned/ and contentrepository/) and reads back the exact copy (head_object VersionId, on
    quarantine/ and every staged destination). IAM is not evaluated by moto, so pin it: exactly
    those prefixes get s3:GetObjectVersion (least privilege: no old versions elsewhere).
    """
    from src.ingestion.av_scan import STAGED_PREFIXES

    want = {"contentrepository/*", "unscanned/*", "quarantine/*"} | {
        f"{p}*" for p in STAGED_PREFIXES
    }
    got = {
        r.split(":::", 1)[1].split("/", 1)[1]
        for r in _trigger_s3_resources("s3:GetObjectVersion")
    }
    assert got == want
    assert {
        r.split(":::", 1)[1].split("/", 1)[1]
        for r in _trigger_s3_resources("s3:GetObject")
    } >= want

"""Per-function Lambda execution roles (owner decision 2026-12-02: "Each Lambda should have a
separate role, least privileged").

Reads the CloudFormation templates only (no AWS call). What each role is for, and the code that
needs each grant, is in docs/current/LAMBDA_IAM_MATRIX.md.
"""

import fnmatch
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
            assert len(passes) == 1, name
            resources, st = passes[0]
            assert sorted(resources) == [
                "<Ref:ECSTaskExecutionRoleArn>",
                "<Ref:ECSTaskRoleArn>",
            ]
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
    for name, role in ROLES.items():
        if _can(role, "s3:PutObject") or _can(role, "s3:DeleteObject"):
            deny = _denies(role)["NoPinnedWeatherWrites"]
            assert (
                _text(deny["Resource"][0])
                == f"arn:aws:s3:::{BUCKET}/reference/noaa-ghcnd/*"
            )
            assert {"s3:PutObject", "s3:DeleteObject"} <= set(deny["Action"])


# the NAT manager's own rows (compute.yaml NatManagerRole): no other role may write them
NAT_ROWS = {"lock#nat-manager", "nat#lease#gateway", "nat#azstate", "nat#eip#*"}
WRITES = {
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:BatchWriteItem",
}


def test_roles_with_an_unrestricted_cache_table_write_deny_the_operator_rows():
    for name, role in ROLES.items():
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
                "alert#daily#*",
            } | NAT_ROWS == set(keys)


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
        "av-scan/",
    }
    from src.dedup import REVIEW_STATUS_KEY

    for r in puts:
        if r == f"{base}{REVIEW_STATUS_KEY}":
            continue  # the Phase 1 launch resets the dedup review (trigger._reset_dedup_review)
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
    for actions, resources, st in _allows(role):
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


def test_s3_error_code_reads_a_client_error_and_nothing_else():
    from botocore.exceptions import ClientError

    from src.utils.aws_clients import s3_error_code

    assert s3_error_code(ClientError({"Error": {"Code": "AccessDenied"}}, "Get")) == (
        "AccessDenied"
    )
    assert s3_error_code(ValueError("x")) == ""


# --- H1 (fix/lambda-ecs round 1): only nat-manager writes the NAT manager's rows ---------------


def _every_role() -> Dict[str, Dict[str, Any]]:
    """{<template>:<logical id>: role} over every template of the stack."""
    out = {}
    for path in sorted(CFN.glob("*.yaml")):
        for name, res in _res(path.name).items():
            if res["Type"] == "AWS::IAM::Role":
                out[f"{path.name}:{name}"] = res
    return out


def _unrestricted_cache_writers() -> List[str]:
    """Roles with an Allow of a DynamoDB write that names no LeadingKeys condition."""
    return sorted(
        name
        for name, role in _every_role().items()
        if any(
            WRITES & set(actions)
            and "Condition" not in st
            and all(a.startswith("dynamodb:") for a in actions)
            and any(_is_cache_table(r) for r in resources)
            for actions, resources, st in _allows(role)
        )
    )


def _is_cache_table(resource: str) -> bool:
    """The api-cache table, by ARN, by Ref, or by the ``<env>-wwii-*`` pattern of the task role."""
    return (
        resource == "<Ref:CacheTableArn>"
        or resource.endswith(f"table/{TABLE}")
        or resource.endswith(f"table/{ENV}-wwii-*")
    )


def _deny_keys(role: Dict[str, Any]) -> set:
    keys: set = set()
    for st in _statements(role):
        if st["Effect"] == "Deny" and WRITES <= set(_as_list(st["Action"])):
            cond = st.get("Condition", {}).get("ForAnyValue:StringLike", {})
            keys |= set(cond.get("dynamodb:LeadingKeys", []))
    return keys


def test_the_unrestricted_cache_writers_are_known():
    """A new role with table-wide writes must be added here on purpose: it must also carry the
    NAT-row deny (the next test)."""
    assert _unrestricted_cache_writers() == [
        "compute.yaml:BatchPollerRole",
        "compute.yaml:OcrMergeRole",
        "compute.yaml:TriggerRole",
        "dispatcher.yaml:DispatcherStateMachineRole",
        "iam.yaml:ECSTaskRole",
        "iam.yaml:LambdaExecutionRole",
        "ocr.yaml:OcrSpotControllerRole",
    ]


@pytest.mark.parametrize("name", _unrestricted_cache_writers())
def test_every_non_nat_role_with_table_wide_writes_denies_the_nat_rows(name):
    roles = _every_role()
    keys = _deny_keys(roles[name])
    assert NAT_ROWS <= keys, (name, NAT_ROWS - keys)
    # a task still writes its OWN lease (nat#lease#<task_id>): only the gateway lease is denied
    assert "nat#lease#*" not in keys and "nat#lease#" not in keys


def test_the_nat_rows_are_in_no_other_roles_allow_list_and_nat_manager_has_them():
    for name, role in _every_role().items():
        for _actions, _res_, st in _allows(role):
            listed = set(
                st.get("Condition", {})
                .get("ForAllValues:StringLike", {})
                .get("dynamodb:LeadingKeys", [])
            ) | set(
                st.get("Condition", {})
                .get("ForAllValues:StringEquals", {})
                .get("dynamodb:LeadingKeys", [])
            )
            if name != "compute.yaml:NatManagerRole":
                assert not (listed & NAT_ROWS), (name, listed & NAT_ROWS)
    nat = {
        k
        for actions, _res_, st in _allows(COMPUTE["NatManagerRole"])
        if WRITES & set(actions)
        for k in st["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
    }
    for row in NAT_ROWS:  # nat#lease#gateway is covered by the nat#lease#* pattern
        assert any(fnmatch.fnmatch(row, pat) for pat in nat), row


# --- round 2 LOW: the once-a-day alert markers are written only by their own scope's role -------

ALERT_DAILY = "alert#daily#*"
ALERT_DAILY_WRITERS = {
    "compute.yaml:NatManagerRole": "alert#daily#nat.*",
    "compute.yaml:OpenSerpManagerRole": "alert#daily#openserp_manager.*",
    "compute.yaml:IdleBackstopReaperRole": "alert#daily#reaper.*",
}


@pytest.mark.parametrize("name", _unrestricted_cache_writers())
def test_every_table_wide_writer_denies_the_daily_alert_markers(name):
    assert ALERT_DAILY in _deny_keys(_every_role()[name]), name


def test_every_nat_row_deny_statement_also_denies_the_daily_alert_markers():
    """Not just the union: each of the Deny statements that guard the NAT rows carries it."""
    statements = [
        (name, st)
        for name, role in _every_role().items()
        for st in _statements(role)
        if st["Effect"] == "Deny"
        and "nat#eip#*"
        in st.get("Condition", {})
        .get("ForAnyValue:StringLike", {})
        .get("dynamodb:LeadingKeys", [])
    ]
    assert len(statements) == 8
    for name, st in statements:
        keys = st["Condition"]["ForAnyValue:StringLike"]["dynamodb:LeadingKeys"]
        assert ALERT_DAILY in keys, name


def test_only_the_scopes_own_role_may_write_its_daily_alert_marker():
    for name, role in _every_role().items():
        for actions, _, st in _allows(role):
            if not WRITES & set(actions):
                continue
            cond = st.get("Condition", {})
            listed = set()
            for op in ("ForAllValues:StringLike", "ForAllValues:StringEquals"):
                listed |= set(cond.get(op, {}).get("dynamodb:LeadingKeys", []))
            daily = {k for k in listed if k.startswith("alert#daily#")}
            assert daily <= {ALERT_DAILY_WRITERS.get(name, "")}, (name, daily)
            assert ALERT_DAILY not in listed, name  # never the wide pattern in an allow


# --- H1 / M1: nat-manager releases only the addresses it tagged --------------------------------


def test_nat_manager_releases_only_addresses_tagged_managed_by():
    role = COMPUTE["NatManagerRole"]
    grants = [
        (actions, resources, st)
        for actions, resources, st in _allows(role)
        if any(fnmatch.fnmatch("ec2:ReleaseAddress", a) for a in actions)
    ]
    assert len(grants) == 1, "ReleaseAddress must be granted by exactly one statement"
    actions, resources, st = grants[0]
    assert actions == ["ec2:ReleaseAddress"]
    assert resources == [f"arn:aws:ec2:{REGION}:{ACCOUNT}:elastic-ip/*"]
    cond = st["Condition"]["StringEquals"]
    assert _text(cond["ec2:ResourceTag/ManagedBy"]) == f"{ENV}-wwii-pipeline"


def test_nat_manager_may_tag_the_address_it_allocates():
    role = COMPUTE["NatManagerRole"]
    tagging = [
        st
        for actions, _r, st in _allows(role)
        if "ec2:CreateTags" in actions
        and "AllocateAddress"
        in _as_list(st["Condition"]["StringEquals"]["ec2:CreateAction"])
    ]
    assert tagging and _can(role, "ec2:AllocateAddress")


# --- M3 / once-a-day alert markers -------------------------------------------------------------


@pytest.mark.parametrize(
    "role,prefix",
    [
        ("NatManagerRole", "alert#daily#nat."),
        ("OpenSerpManagerRole", "alert#daily#openserp_manager."),
        ("IdleBackstopReaperRole", "alert#daily#reaper."),
    ],
)
def test_the_daily_alert_marker_is_writable_only_under_the_roles_own_scope(
    role, prefix
):
    keys = set()
    for actions, _res_, st in _allows(COMPUTE[role]):
        if {"dynamodb:PutItem"} & set(actions):
            cond = st["Condition"]
            keys |= {
                k
                for c in cond.values()
                for k in c["dynamodb:LeadingKeys"]
                if k.startswith("alert#")
            }
    assert keys == {prefix + "*"}


def test_the_teardown_role_writes_only_its_failed_attempt_marker():
    """nat_teardown records a failed attempt on ONE row (nat#teardown#failed); it has no other
    cache-table write."""
    keys = set()
    for actions, _res, st in _allows(COMPUTE["NatTeardownRole"]):
        if set(actions) & WRITES:
            assert set(actions) == {"dynamodb:PutItem", "dynamodb:DeleteItem"}
            keys |= set(
                st["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"]
            )
    assert keys == {"nat#teardown#failed"}

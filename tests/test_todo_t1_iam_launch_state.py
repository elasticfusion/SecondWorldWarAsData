"""TODO 3311: ECSTaskRole may not write ``price#fargate#`` or ``stopevt#`` rows
(``NoLaunchStateWrites``) and may only DELETE (reset) ``spot#`` rows (``NoSpotLadderClimb``).
Reads cloudformation/iam.yaml only (no AWS call), as tests/unit/test_lambda_roles.py does.
"""

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

IAM = Path(__file__).resolve().parents[1] / "cloudformation" / "iam.yaml"
WRITES = {
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:BatchWriteItem",
}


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


@pytest.fixture(scope="module")
def deny() -> Dict[str, Dict[str, Any]]:
    doc = yaml.load(IAM.read_text(encoding="utf-8"), Loader=_Loader)
    role = doc["Resources"]["ECSTaskRole"]
    out = {}
    for policy in role["Properties"]["Policies"]:
        for st in policy["PolicyDocument"]["Statement"]:
            if st.get("Effect") == "Deny" and "Sid" in st:
                out[st["Sid"]] = st
    return out


def _keys(st: Dict[str, Any]) -> list:
    return st["Condition"]["ForAnyValue:StringLike"]["dynamodb:LeadingKeys"]


def _on_cache_table(st: Dict[str, Any]) -> bool:
    res = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
    return res == [{"Ref": "CacheTableArn"}]


def test_no_launch_state_writes_denies_every_write_on_price_and_stopevt_rows(deny):
    st = deny["NoLaunchStateWrites"]
    assert (
        set(st["Action"]) == WRITES
    )  # incl. DeleteItem: a task may not clear them either
    assert _on_cache_table(st)
    assert sorted(_keys(st)) == ["price#fargate#*", "stopevt#*"]


def test_no_spot_ladder_climb_denies_writes_but_not_delete_on_spot_rows(deny):
    st = deny["NoSpotLadderClimb"]
    assert set(st["Action"]) == WRITES - {"dynamodb:DeleteItem"}  # reset = DeleteItem
    assert _on_cache_table(st)
    assert _keys(st) == ["spot#*"]


def test_the_deny_statements_are_unconditional_denies(deny):
    for sid in ("NoLaunchStateWrites", "NoSpotLadderClimb"):
        assert deny[sid]["Effect"] == "Deny"

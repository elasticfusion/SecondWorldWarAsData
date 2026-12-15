"""EC2 rejects a security-group rule description outside a fixed character set (no apostrophe, no
quotes) at CREATE time; cfn-lint does not check it. 2026-12-13: "the probe's" in the updater's
UpdaterSG rolled back the whole dev deploy. Every SG and SG-rule description in every template
must pass EC2's rule."""

import re
from pathlib import Path

import pytest
import yaml

CFN = Path(__file__).resolve().parent.parent / "cloudformation"

# EC2: "strings less than 256 characters from the set a-zA-Z0-9. _-:/()#,@[]+=&;{}!$*"
_EC2_DESC = re.compile(r"^[a-zA-Z0-9. _\-:/()#,@\[\]+=&;{}!$*]{0,255}$")

_SG_TYPES = {
    "AWS::EC2::SecurityGroup",
    "AWS::EC2::SecurityGroupIngress",
    "AWS::EC2::SecurityGroupEgress",
}


class _Loader(yaml.SafeLoader):
    pass


def _tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _tag)


def _descriptions(props: dict):
    """(where, value) of every description in one SG resource's properties. A non-literal value
    (!Sub, !Join) is yielded as is, so the test fails on it rather than skipping it."""
    for key in ("GroupDescription", "Description"):
        if key in props:
            yield key, props[key]
    for rules in ("SecurityGroupIngress", "SecurityGroupEgress"):
        for i, rule in enumerate(props.get(rules) or []):
            if isinstance(rule, dict) and "Description" in rule:
                yield f"{rules}[{i}]", rule["Description"]


def _cases():
    for path in sorted(CFN.rglob("*.y*ml")):
        doc = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader) or {}
        for name, res in (doc.get("Resources") or {}).items():
            if isinstance(res, dict) and res.get("Type") in _SG_TYPES:
                for where, text in _descriptions(res.get("Properties") or {}):
                    yield pytest.param(
                        text, id=f"{path.relative_to(CFN)}:{name}.{where}"
                    )


CASES = list(_cases())


def test_templates_have_security_groups_to_check():
    assert CASES  # the scan found the SGs (an empty scan would pass everything)


@pytest.mark.parametrize("text", CASES)
def test_sg_descriptions_use_only_ec2_characters(text):
    assert isinstance(text, str), (
        f"a non-literal SG description cannot be checked before EC2 sees it: {text!r}; use a "
        "literal string"
    )
    assert _EC2_DESC.fullmatch(text), f"EC2 rejects this description: {text!r}"


def test_the_rule_rejects_an_apostrophe():
    assert not _EC2_DESC.fullmatch("the probe's engines")
    assert _EC2_DESC.fullmatch("HTTPS (GitHub, registries)")


def test_a_dynamic_description_is_reported_not_skipped():
    props = {
        "GroupDescription": {"Sub": "x ${Env}"},
        "SecurityGroupEgress": [{"Description": "ok"}],
    }
    assert [v for _w, v in _descriptions(props)] == [{"Sub": "x ${Env}"}, "ok"]

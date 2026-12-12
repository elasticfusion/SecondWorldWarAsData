"""scripts/deploy_all.sh runs its QA tests as CI and gate.sh do: through ``gate.sh --tests-only``
(config.yaml.example swapped in) and WITHOUT the operator's AWS credentials. With the deployed config
and the credentials, credit-gate tests reach the real dev spend counter and abort the deploy.
"""

import re
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_VARS = (
    "AWS_PROFILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
)


def _joined(name: str) -> str:
    """The script with backslash line continuations joined."""
    return (SCRIPTS / name).read_text(encoding="utf-8").replace("\\\n", " ")


def test_qa_tests_run_through_the_gate_without_aws_credentials():
    text = _joined("deploy_all.sh")
    assert not re.search(
        r"^\s*python3? -m pytest", text, re.M
    ), "bare pytest: use the gate"
    runs = [
        line for line in text.splitlines() if "scripts/gate.sh --tests-only" in line
    ]
    assert runs, "deploy_all.sh no longer runs gate.sh --tests-only"
    for line in runs:
        for var in _VARS:
            assert f"-u {var}" in line, f"QA tests keep {var}: {line.strip()[:120]}"


def test_gate_tests_only_skips_the_linters_and_still_swaps_the_config():
    gate = (SCRIPTS / "gate.sh").read_text(encoding="utf-8")
    start = gate.index('if [ "${1:-}" != "--tests-only" ]')
    end = gate.index("fi  # --tests-only")
    assert start < gate.index('run "black"') < end
    assert end < gate.index("gate_swap_config\n")

"""O6b-4: no hand-built ``logger.*("OBSERV ...")`` line is left in the root scripts, lambda_handlers,
ecs_modules or scripts/ (the one deliberate exception is the ``pipeline.version sha=`` line that
scripts/deploy_all.sh greps), and the hand-converted lines render through src.utils.observe.
"""

import ast
import logging
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATHS = (
    list(ROOT.glob("*.py"))
    + list((ROOT / "lambda_handlers").rglob("*.py"))
    + list((ROOT / "ecs_modules").rglob("*.py"))
    + list((ROOT / "scripts").rglob("*.py"))
)


def _hand_built(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"info", "warning", "error", "critical"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.startswith("OBSERV ")
        ):
            yield node.args[0].value


def test_only_the_deploy_script_consumed_line_stays_hand_built():
    left = {
        f"{p.relative_to(ROOT)}: {text[:40]}"
        for p in PATHS
        if "archive" not in p.parts
        for text in _hand_built(p)
    }
    assert all("pipeline.version sha=" in s for s in left), left


def test_restore_report_line_goes_through_observe(caplog):
    from scripts import restore_s3_versions as R

    report = {
        "plan": {},
        "counts": {"restore": 1},
        "applied": False,
        "at": "t",
        "failed": [],
    }
    with caplog.at_level(logging.INFO, logger="src.utils.observe"):
        R._say(report, "r.json")
    assert "OBSERV restore_s3_versions.planned status=ok at=t restore=1" in caplog.text
    assert "dry run; --apply to write" in caplog.text

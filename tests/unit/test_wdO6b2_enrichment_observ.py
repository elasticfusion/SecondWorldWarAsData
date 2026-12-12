"""O6b-2: src/enrichment emits every OBSERV line through src.utils.observe."""

import ast
import logging
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "src" / "enrichment"
LEVELS = {"debug", "info", "warning", "error", "critical", "exception"}


def _hand_built(path):
    hits = []
    for node in ast.walk(ast.parse(path.read_text())):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in LEVELS
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.startswith("OBSERV ")
        ):
            hits.append(f"{path.name}:{node.lineno}")
    return hits


def test_no_hand_built_observ_logger_calls_in_enrichment():
    hits = [h for p in sorted(ROOT.glob("*.py")) for h in _hand_built(p)]
    assert hits == []


def test_a_non_wwii_wikipedia_page_is_said_through_observe(caplog, monkeypatch):
    from src.enrichment import groups_wikipedia as gw

    monkeypatch.setattr(gw, "_in_wwii", lambda extract: False)
    caplog.set_level(logging.INFO, logger="src.utils.observe")
    page = {"extract": "A regiment of the army, formed in 1990."}
    assert gw._extract_group_page(page, "Some Unit") is None
    assert "OBSERV groups_wikipedia.not_wwii status=ok" in caplog.text

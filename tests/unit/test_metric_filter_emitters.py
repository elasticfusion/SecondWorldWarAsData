"""Every CloudWatch log-metric filter must match text that the code really emits.

A filter whose quoted text no code writes is a dead alarm: the failure it was meant to page on
reaches nobody (the removed MergeRetryExhausted filter matched "mentions NOT merged", which no
code wrote).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_FILTER = re.compile(r"FilterPattern:\s*'\"([^\"]+)\"'")


def _filters() -> list:
    found = []
    for tpl in sorted((ROOT / "cloudformation").glob("*.yaml")):
        found += [(tpl.name, m) for m in _FILTER.findall(tpl.read_text())]
    return found


def _code_text() -> str:
    parts = []
    for top in ("src", "lambda_handlers"):
        parts += [p.read_text(errors="replace") for p in (ROOT / top).rglob("*.py")]
    parts += [p.read_text(errors="replace") for p in ROOT.glob("*.py")]
    return "\n".join(parts)


def test_filters_found():
    assert (
        _filters()
    ), "no quoted FilterPattern found: the parser no longer matches the templates"


@pytest.mark.parametrize("template,text", _filters())
def test_every_metric_filter_has_an_emitter(template, text):
    assert text in _code_text(), (
        f"{template}: metric filter {text!r} matches no text in the code, so its alarm can never "
        "fire. Point it at a real log line or delete it"
    )

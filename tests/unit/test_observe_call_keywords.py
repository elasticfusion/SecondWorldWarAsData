"""No observe* call passes a field whose name is one of the sink's own parameters: such a call
raises TypeError (multiple values for 'status') inside the very handler that reports a failure,
so the alert is lost (job_queue.update_job_status passed status= to observe_warn)."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_RESERVED = {
    "observe": {"scope", "event"},
    "observe_error": {"scope", "event", "status"},
    "observe_warn": {"scope", "event", "status", "escalate"},
    "observe_alert": {"scope", "event", "status", "escalate"},
    "observe_warn_counted": {"scope", "event", "status", "escalate", "count"},
}


def _files():
    for top in ("src", "lambda_handlers", "scripts"):
        yield from (ROOT / top).rglob("*.py")
    yield from ROOT.glob("*.py")


def test_no_observe_call_reuses_a_sink_parameter_name():
    bad = []
    for path in _files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            reserved = _RESERVED.get(name)
            if not reserved:
                continue
            for kw in node.keywords:
                if kw.arg in reserved:
                    bad.append(
                        f"{path.relative_to(ROOT)}:{node.lineno} {name}({kw.arg}=)"
                    )
    assert not bad, "observe calls that would raise TypeError: " + ", ".join(bad)


def test_update_job_status_row_missing_does_not_raise(monkeypatch):
    from botocore.exceptions import ClientError

    from src.utils import job_queue

    class _Table:
        def update_item(self, **_k):
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"
            )

    monkeypatch.setattr(job_queue, "_get_table", lambda: _Table())
    job_queue.update_job_status("b1", "completed")  # must not raise TypeError

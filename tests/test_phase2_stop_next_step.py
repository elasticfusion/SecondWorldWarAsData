"""A Phase 2 run that stops before its work (credit under the floor, Grok unreachable) leaves the
book on its queue, and the trigger's scheduled reconcile launches it again. Its alert said
"re-trigger the phase" anyway, so the operator re-triggered by hand (2026-12-09)."""

import os
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ee  # noqa: E402


class _Table:
    def __init__(self, item=None, error=None):
        self.item, self.error = item, error

    def get_item(self, Key):
        if self.error:
            raise self.error
        return {"Item": self.item} if self.item else {}


@pytest.fixture
def phase2(monkeypatch):
    monkeypatch.setattr(ee, "_current_phase_script", "phase2_extract.py")
    monkeypatch.delenv("CONVERT_KEY", raising=False)
    monkeypatch.delenv("VIDEO_KEY", raising=False)


def _step(table):
    with mock.patch.object(ee, "_cache_table", return_value=table):
        return ee._next_step_without_queue("USA-E-XChannel")


def test_a_queued_phase2_book_is_said_to_resume_by_itself(phase2):
    step = _step(_Table({"cache_key": "pending#parsed#USA-E-XChannel", "keys": ["a"]}))
    assert "launches it again" in step and "No re-trigger is needed" in step


def test_a_phase2_book_without_a_queue_row_is_still_told_to_re_trigger(phase2):
    assert _step(_Table(None)) == "Then re-trigger the phase for this book"


def test_an_unreadable_queue_says_re_trigger_never_a_false_promise(phase2):
    assert _step(_Table(error=RuntimeError("no access"))) == (
        "Then re-trigger the phase for this book"
    )


def test_other_phases_are_unchanged(monkeypatch):
    monkeypatch.setattr(ee, "_current_phase_script", "phase1_parse.py")
    monkeypatch.delenv("CONVERT_KEY", raising=False)
    monkeypatch.delenv("VIDEO_KEY", raising=False)
    assert _step(_Table({"keys": ["a"]})) == "Then re-trigger the phase for this book"

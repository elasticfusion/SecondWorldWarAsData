"""A batch xAI cancelled or never ingested is FAILED, never "still waiting" (2026-12-08: a
210 MB file refused by xAI was reported "still waiting, 0 of 1592" every hour for 9 h).
"""

import time
from unittest import mock

import pytest


def _batch(**state):
    return {"state": {"num_requests": 0, "num_success": 0, "num_error": 0, **state}}


def _status(monkeypatch, batch, submitted_at):
    # imported here, not at collection: the module fixes its table name when imported, and
    # tests/unit/test_batch_poller.py sets its own test environment first
    from lambda_handlers import batch_poller as BP
    from src.utils import batch_api

    monkeypatch.setattr(batch_api, "get_batch", lambda *a, **k: batch)
    return BP._check_batch_status("k", "batch_x", submitted_at=submitted_at)


def test_a_batch_cancelled_by_xai_is_failed(monkeypatch):
    b = _batch()
    b["cancel_by_xai_message"] = (
        "JSONL file validation failed: File exceeds maximum size"
    )
    assert _status(monkeypatch, b, int(time.time()) - 60) == "failed"


def test_a_batch_with_no_requests_an_hour_after_submission_is_failed(monkeypatch):
    assert _status(monkeypatch, _batch(), int(time.time()) - 7200) == "failed"


def test_a_fresh_batch_with_no_requests_yet_still_waits(monkeypatch):
    assert _status(monkeypatch, _batch(), int(time.time()) - 60) == "pending"


def test_the_in_task_job_is_marked_failed_on_a_submission_error():
    import inspect

    from src.grok_client import GrokClient

    src = inspect.getsource(GrokClient)
    assert "(grok_models.GrokModelUnavailable, BatchSubmissionError)" in src
    assert 'mark_in_task(submitted_id, "failed")' in src


@pytest.fixture(autouse=True)
def _no_stats(monkeypatch):
    monkeypatch.setattr("src.utils.batch_stats.record_progress", mock.MagicMock())

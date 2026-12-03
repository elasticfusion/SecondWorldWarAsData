"""Owner 2026-12-03: a post-sync Phase 3 validation that fails (or cannot run) quarantines the book
for review: its queue row is held for the operator, a review record with the FAIL lines is written
to needs-review/phase3-validation/<book>.json, one alert says how to release it, and the book is
NOT marked finished."""

from __future__ import annotations

import json
import os
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import pending_queue  # noqa: E402


def _validate_with(failures):
    def run(root, strict_coverage, report=None):
        for f in failures:
            report.fail("P3-A5", f)
        return 1 if failures else 0

    return run


@pytest.fixture
def post_sync(monkeypatch):
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", lambda *_: None)
    monkeypatch.setattr(ee, "_refresh_validation_corpus", lambda **_: None)
    monkeypatch.setattr(
        "src.utils.provenance_integrity.run_for_phase", lambda *a, **k: None
    )
    monkeypatch.setenv("BOOK_NAME", "BookA")


def test_a_failed_validation_returns_the_fail_lines(post_sync, monkeypatch):
    monkeypatch.setattr(
        "scripts.validate_phase3.run", _validate_with(["people/x.json: bad"])
    )
    check = ee._phase3_durable_referential_fix()
    assert check.quarantine and check.failures == ("[P3-A5] people/x.json: bad",)


def test_a_passing_validation_quarantines_nothing(post_sync, monkeypatch):
    monkeypatch.setattr("scripts.validate_phase3.run", _validate_with([]))
    assert ee._phase3_durable_referential_fix().quarantine == ""


def test_a_validation_that_cannot_run_quarantines_too(post_sync, monkeypatch):
    monkeypatch.setattr(
        ee, "_refresh_validation_corpus", mock.MagicMock(side_effect=OSError("x"))
    )
    check = ee._phase3_durable_referential_fix()
    assert "could not run" in check.quarantine


def test_the_quarantine_holds_the_row_writes_the_record_and_alerts(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    table, s3 = mock.MagicMock(), mock.MagicMock()
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "")
    with mock.patch("src.ingestion.review_reject.boto3") as boto:
        ee._quarantine_phase3(
            ee._PostSyncCheck(True, "2 hard failure(s)", ("[A1] a", "[A3] b"))
        )
    update = table.update_item.call_args.kwargs
    assert update["ExpressionAttributeValues"][":c"] == pending_queue.VALIDATION_HOLD
    put = s3.put_object.call_args.kwargs
    assert put["Key"] == "needs-review/phase3-validation/BookA.json"
    body = json.loads(put["Body"])
    assert body["failure_count"] == 2 and body["failures"] == ["[A1] a", "[A3] b"]
    assert "`python3 scripts/resume_book.py BookA`" in body["release"]
    boto.client.assert_not_called()  # no topic: no publish attempted


def test_a_quarantined_book_is_not_finished(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    check = ee._PostSyncCheck(True, "1 hard failure(s)", ("x",))
    calls = []
    monkeypatch.setattr(ee, "_phase3_durable_referential_fix", lambda: check)
    monkeypatch.setattr(ee, "_notify_url_review_pending", lambda: None)
    monkeypatch.setattr(ee, "_provenance_gate", lambda *a, **k: (True, ""))
    monkeypatch.setattr(ee, "_quarantine_phase3", lambda c: calls.append("quarantine"))
    monkeypatch.setattr(
        ee, "_offramp_doc_needs_review", lambda r: calls.append("offramp")
    )
    monkeypatch.setattr(ee, "_advance_doc_lifecycle", lambda p: calls.append("advance"))
    monkeypatch.setattr(
        ee, "_finish_own_enrich_row", lambda **k: calls.append("finish")
    )
    monkeypatch.setattr(ee, "_remove_lock", lambda p: calls.append("unlock"))
    monkeypatch.setattr(ee, "_get_next_pending_enrich", lambda: "")
    ee._post_process_phase3("phase3_enrich_data.py")
    assert calls == ["quarantine", "offramp", "unlock"]


def test_the_quarantine_comes_before_a_provenance_gate_that_raises(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    calls = []
    monkeypatch.setattr(
        ee,
        "_phase3_durable_referential_fix",
        lambda: ee._PostSyncCheck(True, "1 hard failure(s)", ("x",)),
    )
    monkeypatch.setattr(ee, "_notify_url_review_pending", lambda: None)

    def gate(*a, **k):
        raise RuntimeError("gate down")

    monkeypatch.setattr(ee, "_provenance_gate", gate)
    monkeypatch.setattr(ee, "_quarantine_phase3", lambda c: calls.append("quarantine"))
    monkeypatch.setattr(
        ee, "_offramp_doc_needs_review", lambda r: calls.append("offramp")
    )
    monkeypatch.setattr(
        ee, "_finish_own_enrich_row", lambda **k: calls.append("finish")
    )
    monkeypatch.setattr(ee, "_remove_lock", lambda p: calls.append("unlock"))
    with pytest.raises(RuntimeError):
        ee._post_process_phase3("phase3_enrich_data.py")
    assert calls == ["quarantine", "offramp", "unlock"]


def test_a_quarantine_never_raises_and_says_everything_when_the_record_fails(
    monkeypatch,
):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_cache_table", lambda: mock.MagicMock())
    monkeypatch.setattr(
        ee, "_s3_client", mock.MagicMock(side_effect=RuntimeError("no s3"))
    )
    with mock.patch.object(ee, "observe_error") as err:
        ee._quarantine_phase3(ee._PostSyncCheck(True, "1 hard failure(s)", ("x",)))
    assert err.call_args.args[:2] == ("phase3", "quarantine_record_failed")
    assert "resume_book.py BookA" in err.call_args.kwargs["note"]


def test_an_unscoped_run_is_quarantined_without_a_row(monkeypatch):
    monkeypatch.delenv("BOOK_NAME", raising=False)
    monkeypatch.setenv("ECS_TASK_ID", "t1")
    table, s3 = mock.MagicMock(), mock.MagicMock()
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "")
    ee._quarantine_phase3(ee._PostSyncCheck(True, "1 hard failure(s)", ("x",)))
    table.update_item.assert_not_called()
    assert (
        s3.put_object.call_args.kwargs["Key"]
        == "needs-review/phase3-validation/task-t1.json"
    )


def test_the_reconcile_does_not_run_a_quarantined_book():
    prefix = "pending#enrich#"
    table = mock.MagicMock()
    rows = [
        {"cache_key": f"{prefix}Held", "book": "Held", "defer_cause": "validation"},
        {"cache_key": f"{prefix}Free", "book": "Free"},
    ]
    with (
        mock.patch.object(pending_queue, "_rows", return_value=rows),
        mock.patch.object(pending_queue, "remind_held"),
    ):
        assert pending_queue.runnable_books(table, "enrich", now=0) == ["Free"]


def test_a_validation_hold_is_skipped_by_the_reconcile_and_released_by_resume():
    assert pending_queue.VALIDATION_HOLD in pending_queue.HELD
    assert pending_queue.VALIDATION_HOLD in pending_queue.MANUAL_RESUME
    with pytest.raises(ValueError):
        pending_queue.hold_for_operator(mock.MagicMock(), "B", "funding", "x")

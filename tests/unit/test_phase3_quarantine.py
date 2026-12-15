"""Owner 2026-12-03: the post-sync Phase 3 validation quarantines what fails.

- A failing RECORD is quarantined in place (S3 tag quarantine=true, never moved), listed in
  needs-review/phase3-records/<book>.json with one alert; the book goes on.
- A BOOK-level problem (the validation could not run, or a failure names no record) retries the
  book (its row stays); a repeat ("A second retry failure of the book") quarantines the book: the
  row is held for the operator, needs-review/phase3-validation/<book>.json, one alert.
"""

from __future__ import annotations

import json
import os
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ee  # noqa: E402
from scripts._validate_common import Report  # noqa: E402
from src.utils import pending_queue  # noqa: E402


def _validate_with(lines):
    """A validate_phase3.run double: ``(check, detail, record path under output/ or None)``."""

    def run(root, strict_coverage, report=None):
        from pathlib import Path

        report.root = Path(root)
        for check, detail, rel in lines:
            report.fail(check, detail, record=Path(root) / rel if rel else None)
        return 1 if lines else 0

    return run


@pytest.fixture
def post_sync(monkeypatch):
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", lambda *_: None)
    monkeypatch.setattr(ee, "_refresh_validation_corpus", lambda **_: None)
    monkeypatch.setattr(
        "src.utils.provenance_integrity.run_for_phase", lambda *a, **k: None
    )
    monkeypatch.setenv("BOOK_NAME", "BookA")


def test_the_report_attributes_each_failure_to_its_record_file(tmp_path):
    rep = Report()
    rep.root = tmp_path
    event = tmp_path / "content" / "Book A" / "ch 1-event.json"
    rep.fail("P3-A5", "people/x.json: bad", record=tmp_path / "people" / "x.json")
    rep.fail("A2", "events/ch 1-event.json: bad", record=event)  # a name with spaces
    rep.fail("A3/B1", "3 dangling cross-reference(s): ...")
    rep.fail("A2", "outside", record=tmp_path.parent / "x.json")  # not under the root
    assert set(rep.record_failures) == {
        "people/x.json",
        "content/Book A/ch 1-event.json",
    }
    assert rep.unattributed == [
        "[A3/B1] 3 dangling cross-reference(s): ...",
        "[A2] outside",
    ]


def test_a_record_failure_is_not_a_book_problem(post_sync, monkeypatch):
    monkeypatch.setattr(
        "scripts.validate_phase3.run",
        _validate_with([("P3-A5", "people/x.json: bad", "people/x.json")]),
    )
    check = ee._phase3_durable_referential_fix()
    assert check.problem == "" and list(check.record_failures) == ["people/x.json"]


def test_an_unattributed_failure_is_a_book_problem(post_sync, monkeypatch):
    monkeypatch.setattr(
        "scripts.validate_phase3.run", _validate_with([("A3/B1", "2 dangling", None)])
    )
    assert "name no single record" in ee._phase3_durable_referential_fix().problem


def test_a_validation_that_cannot_run_is_a_book_problem(post_sync, monkeypatch):
    monkeypatch.setattr(
        ee, "_refresh_validation_corpus", mock.MagicMock(side_effect=OSError("x"))
    )
    assert "could not run" in ee._phase3_durable_referential_fix().problem


def _s3_with_markers(*known):
    s3 = mock.MagicMock()
    s3.get_paginator.return_value.paginate.return_value = [
        {
            "Contents": [
                {"Key": f"needs-review/quarantined-records/output/{k}"} for k in known
            ]
        }
    ]
    return s3


def test_new_failing_records_are_tagged_marked_and_alerted_once(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "")
    s3 = _s3_with_markers()
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    line = "[A2] people/x.json @ name: 'x' is not of type ['string']"
    ee._quarantine_records(
        ee._PostSyncCheck(True, "", {"people/x.json": [line]}, validated=True)
    )
    tag = s3.put_object_tagging.call_args.kwargs
    assert tag["Key"] == "output/people/x.json"
    tags = {t["Key"]: t["Value"] for t in tag["Tagging"]["TagSet"]}
    assert tags["quarantine"] == "true"
    assert not set(tags["quarantine_reason"]) & set("[]'(),")  # a valid S3 tag value
    keys = [c.kwargs["Key"] for c in s3.put_object.call_args_list]
    assert "needs-review/quarantined-records/output/people/x.json" in keys
    assert "needs-review/phase3-records/BookA.json" in keys
    s3.copy_object.assert_not_called()


def test_a_known_record_is_retagged_but_not_alerted_again(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    s3 = _s3_with_markers("people/x.json")
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    ee._quarantine_records(
        ee._PostSyncCheck(True, "", {"people/x.json": ["l"]}, validated=True)
    )
    s3.put_object_tagging.assert_called_once()  # a sync re-upload dropped the tag
    s3.put_object.assert_not_called()  # no new marker, no review record / alert


def test_a_record_validated_and_passing_loses_its_marker(monkeypatch, tmp_path):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    (tmp_path / "output" / "people").mkdir(parents=True)
    (tmp_path / "output" / "people" / "x.json").write_text("{}")
    s3 = _s3_with_markers("people/x.json", "casualties/other_book.json")
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    ee._quarantine_records(ee._PostSyncCheck(True, validated=True))
    # only the record this run validated; another book's record (not downloaded) keeps its marker
    assert [c.kwargs["Key"] for c in s3.delete_object.call_args_list] == [
        "needs-review/quarantined-records/output/people/x.json"
    ]


def test_an_event_record_is_tagged_at_its_real_key(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    s3 = _s3_with_markers()
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "")
    path = "content/Book A/ch 1-event.json"
    ee._quarantine_records(ee._PostSyncCheck(True, "", {path: ["l"]}, validated=True))
    assert s3.put_object_tagging.call_args.kwargs["Key"] == f"output/{path}"


def test_a_book_without_a_row_is_quarantined_at_once(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_cache_table", lambda: mock.MagicMock())
    monkeypatch.setattr(pending_queue, "count_validation_failure", lambda t, b: 0)
    with mock.patch.object(ee, "_quarantine_phase3") as quarantine:
        assert ee._retry_or_quarantine_book(ee._PostSyncCheck(True, "x")) is True
    assert quarantine.call_args.kwargs["repeated"] is False


def test_the_attempt_cap_leaves_room_for_the_validation_retry():
    assert pending_queue.max_attempts({"queue": {"phase3_max_attempts": 1}}) == 2
    assert (
        pending_queue.max_attempts(
            {"queue": {"phase3_max_attempts": 2, "phase3_validation_retries": 3}}
        )
        == 4
    )


def test_the_first_book_problem_retries_the_book(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_cache_table", lambda: mock.MagicMock())
    monkeypatch.setattr(pending_queue, "count_validation_failure", lambda t, b: 1)
    with mock.patch.object(ee, "_quarantine_phase3") as quarantine:
        assert ee._retry_or_quarantine_book(ee._PostSyncCheck(True, "x")) is False
    quarantine.assert_not_called()


def test_a_repeat_quarantines_the_book(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_cache_table", lambda: mock.MagicMock())
    monkeypatch.setattr(pending_queue, "count_validation_failure", lambda t, b: 2)
    with mock.patch.object(ee, "_quarantine_phase3") as quarantine:
        assert ee._retry_or_quarantine_book(ee._PostSyncCheck(True, "x")) is True
    quarantine.assert_called_once()


def test_a_count_that_cannot_be_kept_quarantines_rather_than_loops(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_cache_table", lambda: mock.MagicMock())
    monkeypatch.setattr(
        pending_queue,
        "count_validation_failure",
        mock.MagicMock(side_effect=RuntimeError("ddb")),
    )
    with mock.patch.object(ee, "_quarantine_phase3") as quarantine:
        assert ee._retry_or_quarantine_book(ee._PostSyncCheck(True, "x")) is True
    quarantine.assert_called_once()


def test_the_book_quarantine_holds_the_row_writes_the_record_and_alerts(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    table, s3 = mock.MagicMock(), mock.MagicMock()
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "")
    ee._quarantine_phase3(ee._PostSyncCheck(True, "could not run", {}, ("[A1] a",)))
    update = table.update_item.call_args.kwargs
    assert update["ExpressionAttributeValues"][":c"] == pending_queue.VALIDATION_HOLD
    put = s3.put_object.call_args.kwargs
    assert put["Key"] == "needs-review/phase3-validation/BookA.json"
    body = json.loads(put["Body"])
    assert body["failure_count"] == 1
    assert "`python3 scripts/resume_book.py BookA`" in body["release"]


def _stub_post_process(monkeypatch, check, calls, gate=None):
    monkeypatch.setattr(ee, "_clear_validation_failures", lambda: calls.append("clear"))
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_phase3_durable_referential_fix", lambda: check)
    monkeypatch.setattr(ee, "_notify_url_review_pending", lambda *a: None)
    monkeypatch.setattr(ee, "_provenance_gate", gate or (lambda *a, **k: (True, "")))
    monkeypatch.setattr(ee, "_quarantine_records", lambda c: calls.append("records"))
    monkeypatch.setattr(
        ee, "_retry_or_quarantine_book", lambda c: calls.append("book") or True
    )
    monkeypatch.setattr(
        ee, "_offramp_doc_needs_review", lambda r: calls.append("offramp")
    )
    monkeypatch.setattr(ee, "_advance_doc_lifecycle", lambda p: calls.append("advance"))
    monkeypatch.setattr(
        ee, "_finish_own_enrich_row", lambda **k: calls.append("finish")
    )
    monkeypatch.setattr(ee, "_remove_lock", lambda p: calls.append("unlock"))
    monkeypatch.setattr(ee, "_get_next_pending_enrich", lambda: "")


def test_record_failures_quarantine_the_records_and_the_book_finishes(monkeypatch):
    calls = []
    _stub_post_process(
        monkeypatch,
        ee._PostSyncCheck(True, "", {"people/x.json": ["l"]}, validated=True),
        calls,
    )
    ee._post_process_phase3("phase3_enrich_data.py")
    assert calls == ["records", "clear", "advance", "finish", "unlock"]


def test_a_book_problem_never_finishes_the_book(monkeypatch):
    calls = []
    _stub_post_process(monkeypatch, ee._PostSyncCheck(True, "could not run"), calls)
    ee._post_process_phase3("phase3_enrich_data.py")
    assert calls == ["book", "offramp", "unlock"]


def test_the_quarantine_comes_before_a_provenance_gate_that_raises(monkeypatch):
    calls = []

    def gate(*a, **k):
        raise RuntimeError("gate down")

    _stub_post_process(
        monkeypatch,
        ee._PostSyncCheck(True, "x", {"people/x.json": ["l"]}, validated=True),
        calls,
        gate=gate,
    )
    with pytest.raises(RuntimeError):
        ee._post_process_phase3("phase3_enrich_data.py")
    assert calls == ["records", "book", "offramp", "unlock"]


def test_a_book_quarantine_never_raises_when_the_record_fails(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_cache_table", lambda: mock.MagicMock())
    monkeypatch.setattr(
        ee, "_s3_client", mock.MagicMock(side_effect=RuntimeError("no s3"))
    )
    with mock.patch.object(ee, "observe_error") as err:
        ee._quarantine_phase3(ee._PostSyncCheck(True, "x", {}, ("y",)))
    assert err.call_args.args[:2] == ("phase3", "quarantine_record_failed")
    assert "resume_book.py BookA" in err.call_args.kwargs["note"]


def test_the_retry_count_is_kept_on_the_row_and_cleared_by_resume():
    table = mock.MagicMock()
    table.update_item.return_value = {"Attributes": {"validation_failures": 2}}
    assert pending_queue.count_validation_failure(table, "B") == 2
    pending_queue.resume(table, "B")
    assert (
        "validation_failures" in table.update_item.call_args.kwargs["UpdateExpression"]
    )
    assert pending_queue.validation_retries({}) == 1
    assert (
        pending_queue.validation_retries({"queue": {"phase3_validation_retries": 0}})
        == 0
    )


def test_the_reconcile_does_not_run_a_quarantined_book():
    prefix = "pending#enrich#"
    rows = [
        {"cache_key": f"{prefix}Held", "book": "Held", "defer_cause": "validation"},
        {"cache_key": f"{prefix}Free", "book": "Free"},
    ]
    with (
        mock.patch.object(pending_queue, "_rows", return_value=rows),
        mock.patch.object(pending_queue, "remind_held"),
    ):
        assert pending_queue.runnable_books(mock.MagicMock(), "enrich", now=0) == [
            "Free"
        ]

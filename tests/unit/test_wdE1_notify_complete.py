"""E1: the completion notice reflects the book's real outcome and warns when it cannot be sent."""

from unittest import mock

import os

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ee  # noqa: E402

P3 = "src/phases/phase3_enrich.py"


def test_held_book_gets_no_complete_notice(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:topic")
    pub = mock.Mock()
    monkeypatch.setattr(ee, "publish_alert", pub)
    ee._notify_complete(P3, ee._OUTCOME_HELD)
    pub.assert_not_called()


def test_completed_book_notice_claims_nothing_the_counts_do_not_prove(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:topic")
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)  # no results file: nothing is proven
    monkeypatch.setattr(ee, "_pending_url_finds", lambda: 0)
    monkeypatch.setattr(ee, "_grok_spend", lambda: None)
    pub = mock.Mock(return_value=True)
    monkeypatch.setattr(ee, "publish_alert", pub)
    ee._notify_complete(P3, ee._OUTCOME_COMPLETE)
    body = pub.call_args.args[1]
    assert "All entities enriched" not in body and "nothing is proven" in body
    assert pub.call_args.args[0].startswith("WWII Pipeline: Phase 3 complete — ")


def test_no_topic_warns_with_action(monkeypatch):
    monkeypatch.delenv("NOTIFICATION_TOPIC_ARN", raising=False)
    warn = mock.Mock()
    monkeypatch.setattr(ee, "observe_warn_counted", warn)
    pub = mock.Mock()
    monkeypatch.setattr(ee, "publish_alert", pub)
    ee._notify_complete(P3)
    pub.assert_not_called()
    assert "NOTIFICATION_TOPIC_ARN" in warn.call_args.kwargs["note"]


def _patch_phase3(monkeypatch, check, held):
    monkeypatch.setattr(ee, "_phase3_durable_referential_fix", lambda: check)
    monkeypatch.setattr(ee, "_quarantine_records", mock.Mock())
    monkeypatch.setattr(ee, "_clear_validation_failures", mock.Mock())
    monkeypatch.setattr(ee, "_notify_url_review_pending", mock.Mock())
    monkeypatch.setattr(ee, "_provenance_gate", lambda *a, **k: (not held, "r"))
    monkeypatch.setattr(ee, "_phase_end_held", lambda p, label: held)
    for n in (
        "_offramp_doc_needs_review",
        "_advance_doc_lifecycle",
        "_finish_own_enrich_row",
        "_remove_lock",
        "_invoke_trigger",
    ):
        monkeypatch.setattr(ee, n, mock.Mock())
    monkeypatch.setattr(ee, "_get_next_pending_enrich", lambda: "")


def test_outcome_complete_held_and_quarantined(monkeypatch):
    ok = ee._PostSyncCheck(refreshed=True)
    _patch_phase3(monkeypatch, ok, held=False)
    assert ee._post_process_phase3(P3) == ee._OUTCOME_COMPLETE
    _patch_phase3(monkeypatch, ok, held=True)
    assert ee._post_process_phase3(P3) == ee._OUTCOME_HELD
    bad = ee._PostSyncCheck(refreshed=True, problem="boom")
    _patch_phase3(monkeypatch, bad, held=False)
    monkeypatch.setattr(ee, "_retry_or_quarantine_book", lambda c: True)
    assert ee._post_process_phase3(P3) == ee._OUTCOME_HELD

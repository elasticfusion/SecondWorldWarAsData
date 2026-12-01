"""D26-1/2 (owner 2026-11-25): a book the dedup gate stops is queued for Phase 3 held as
``dedup_review``; "Mark complete" in the Dedup Review releases each held book as its own named
Phase 3 run. Nothing runs over the whole corpus. Run against moto."""

import json
import os
from unittest import mock

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("ECS_CLUSTER", "test-wwii-pipeline")
os.environ.setdefault("CACHE_TABLE", "test-wwii-api-cache")
os.environ.setdefault("ENV_NAME", "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import pending_queue as pq  # noqa: E402


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        t = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="dev-wwii-api-cache",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield t


def _row(table, book):
    return table.get_item(Key={"cache_key": f"pending#enrich#{book}"}).get("Item")


def test_held_book_is_queued_but_not_runnable_and_not_reminded(table, monkeypatch):
    reminders = []
    monkeypatch.setattr(pq, "remind_held", lambda *a, **k: reminders.append(a))
    pq.hold_for_review(table, "Utah", "duplicate groups pending review")
    pq.queue_enrich(table, "Omaha")
    row = _row(table, "Utah")
    assert row["defer_cause"] == "dedup_review"
    assert "duplicate groups" in row["defer_reason"]
    assert pq.pending_books(table, "enrich") == ["Omaha", "Utah"]
    assert pq.runnable_books(table, "enrich") == ["Omaha"]
    assert (
        reminders == []
    )  # the dedup alert already told the operator; the UI releases it


def test_hold_is_idempotent_and_keeps_first_queued_time(table):
    pq.hold_for_review(table, "Utah", "a")
    first = _row(table, "Utah")["queued_at"]
    pq.hold_for_review(table, "Utah", "b")
    assert _row(table, "Utah")["queued_at"] == first
    assert _row(table, "Utah")["defer_reason"] == "b"


def test_hold_leaves_another_hold_and_a_running_claim_alone(table):
    pq.queue_enrich(table, "Utah")
    assert pq.claim_attempt(table, "Utah", 3, task_id="t1")[1] is True
    assert pq.hold_for_review(table, "Utah", "x") is True
    assert _row(table, "Utah")["claimed_by"] == "t1"  # a running task keeps its claim
    pq.queue_enrich(table, "Omaha")
    assert pq.defer(table, "Omaha", "config", "bad key") == "config"
    assert pq.hold_for_review(table, "Omaha", "x") is False
    assert _row(table, "Omaha")["defer_cause"] == "config"  # the operator hold stays


def test_resume_cause_skips_a_row_that_changed_cause(table):
    pq.hold_for_review(table, "Utah", "x")
    assert pq.resume(table, "Utah", "dedup_review") is True
    pq.hold_for_review(table, "Omaha", "x")
    pq.defer(table, "Omaha", "failure", "now an operator hold")
    assert pq.resume(table, "Omaha", "dedup_review") is False
    assert _row(table, "Omaha")["defer_cause"] == "failure"


def test_resume_cause_releases_only_review_holds(table):
    pq.hold_for_review(table, "Utah", "x")
    pq.hold_for_review(table, "Omaha", "x")
    pq.queue_enrich(table, "Gold")
    pq.queue_enrich(table, "Juno")
    assert pq.defer(table, "Juno", "config", "bad key") == "config"
    assert pq.resume_cause(table, "dedup_review") == ["Omaha", "Utah"]
    assert pq.runnable_books(table, "enrich") == ["Gold", "Omaha", "Utah"]
    assert _row(table, "Juno")["defer_cause"] == "config"  # another hold is untouched


# --- ecs_entrypoint: the dedup gate holds the book -----------------------------------------


def test_gate_block_holds_the_book(table, monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "Utah")
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    ee._hold_book_for_dedup_review("duplicate groups pending review")
    assert _row(table, "Utah")["defer_cause"] == "dedup_review"


def test_a_book_already_held_for_another_cause_is_said_not_overwritten(
    table, monkeypatch, caplog
):
    monkeypatch.setenv("BOOK_NAME", "Utah")
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    pq.queue_enrich(table, "Utah")
    pq.defer(table, "Utah", "config", "bad key")
    ee._hold_book_for_dedup_review("x")
    assert "queue.dedup_hold_kept" in caplog.text
    assert _row(table, "Utah")["defer_cause"] == "config"


def _run_post_process(monkeypatch, held_by, multi_doc=False):
    held = []
    monkeypatch.setattr(ee, "_run_dedup_detection", lambda env: None)
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", lambda *a: None)
    monkeypatch.setattr(ee, "_provenance_gate", lambda *a, **k: (True, ""))
    monkeypatch.setattr(
        ee, "_phase3_gate_decision", lambda ok, prov: ("block", "why", held_by)
    )
    monkeypatch.setattr(ee, "_notify_dedup_gate", lambda *a, **k: held.append("notify"))
    monkeypatch.setattr(ee, "_multi_doc_enabled", lambda: multi_doc)
    monkeypatch.setattr(ee, "_offramp_doc_needs_review", lambda *a: None)
    monkeypatch.setattr(ee, "_get_next_pending_book", lambda: "")
    monkeypatch.setattr(ee, "_get_next_pending_enrich", lambda: "")
    monkeypatch.setattr(ee, "_invoke_trigger_phase_complete", lambda *a: None)
    monkeypatch.setattr(ee, "_remove_lock", lambda *a: None)
    monkeypatch.setattr(ee, "_stop_openserp_if_running", lambda *a: None)
    monkeypatch.setattr(ee, "_notify_complete", lambda *a: None)
    monkeypatch.setattr(
        ee, "_hold_book_for_dedup_review", lambda r: held.append("hold")
    )
    ee._post_process("phase2_extract.py", {})
    return held


def test_only_a_dedup_block_holds_the_book_and_before_the_alert(monkeypatch):
    assert _run_post_process(monkeypatch, ["dedup"]) == ["hold", "notify"]
    # also failing provenance: "Mark complete" must not release it
    assert _run_post_process(monkeypatch, ["dedup", "provenance"]) == ["notify"]
    assert _run_post_process(monkeypatch, ["provenance"]) == ["notify"]
    assert _run_post_process(monkeypatch, ["dedup"], multi_doc=True) == ["notify"]


def test_gate_block_without_a_book_warns_and_queues_nothing(table, monkeypatch, caplog):
    monkeypatch.delenv("BOOK_NAME", raising=False)
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    ee._hold_book_for_dedup_review("x")
    assert "queue.dedup_hold_no_book status=warn" in caplog.text
    assert pq.pending_books(table, "enrich") == []


def test_gate_block_queue_failure_is_an_error_with_the_way_out(monkeypatch, caplog):
    monkeypatch.setenv("BOOK_NAME", "Utah")

    def boom():
        raise RuntimeError("ddb down")

    monkeypatch.setattr(ee, "_cache_table", boom)
    ee._hold_book_for_dedup_review("x")
    assert "queue.dedup_hold_failed status=error" in caplog.text
    assert "trigger Phase 3 for Utah by hand" in caplog.text


# --- trigger: "Mark complete" releases each book -------------------------------------------


@pytest.fixture
def th(table, monkeypatch):
    from lambda_handlers import trigger_handler as mod

    monkeypatch.setattr(mod, "dynamo", table)
    return mod


def test_dedup_complete_resumes_held_books_and_launches_per_book(table, th):
    pq.hold_for_review(table, "Utah", "x")
    pq.hold_for_review(table, "Omaha", "x")
    launched = []
    with (
        mock.patch.object(
            th,
            "_run_task",
            side_effect=lambda td, why, book_name="": launched.append(book_name)
            or True,
        ),
        mock.patch.object(th, "_dedup_review_marked_complete", return_value=True),
    ):
        th._route_topics([th.DEDUP_COMPLETE_TOPIC], [])
    assert launched == [
        "Omaha"
    ]  # each launch is one named book; the rest follow via enrich-next
    assert not hasattr(
        th, "_stop_phase2_tasks"
    )  # a release no longer stops Phase 2 work
    assert _row(table, "Utah").get("defer_cause") is None
    assert _row(table, "Omaha").get("defer_cause") is None


def test_a_message_without_a_completed_review_releases_nothing(table, th, caplog):
    pq.hold_for_review(table, "Utah", "x")
    with (
        mock.patch.object(th, "_run_task") as run,
        mock.patch.object(th, "_dedup_review_marked_complete", return_value=False),
    ):
        th._route_topics([th.DEDUP_COMPLETE_TOPIC], [])
    run.assert_not_called()
    assert _row(table, "Utah")["defer_cause"] == "dedup_review"
    assert "dedup.release_ignored status=warn" in caplog.text


def test_review_status_file_is_the_release_condition(th):
    def body(obj):
        return {"Body": mock.MagicMock(read=lambda: json.dumps(obj).encode())}

    class Missing(Exception):
        response = {"Error": {"Code": "NoSuchKey"}}

    s3 = mock.MagicMock()
    with mock.patch("boto3.client", return_value=s3):
        s3.get_object.return_value = body({"complete": True})
        assert th._dedup_review_marked_complete() is True
        s3.get_object.return_value = body({"complete": False, "reviewed": {}})
        assert th._dedup_review_marked_complete() is False
        s3.get_object.side_effect = Missing()
        assert th._dedup_review_marked_complete() is False
        s3.get_object.side_effect = RuntimeError("s3 down")
        with pytest.raises(RuntimeError):  # unreadable: redelivered, not ignored
            th._dedup_review_marked_complete()


def test_dedup_complete_with_nothing_held_launches_nothing(table, th):
    with (
        mock.patch.object(th, "_run_task") as run,
        mock.patch.object(th, "_dedup_review_marked_complete", return_value=True),
    ):
        th._route_topics([th.DEDUP_COMPLETE_TOPIC], [])
    run.assert_not_called()


def test_release_failure_alerts_and_raises_for_redelivery(th, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("ddb")

    monkeypatch.setattr(pq, "resume_cause", boom)
    with (
        mock.patch.object(th, "_run_task") as run,
        mock.patch.object(th, "_dedup_review_marked_complete", return_value=True),
        pytest.raises(RuntimeError),
    ):
        th._release_dedup_review_books()
    run.assert_not_called()
    assert "dedup.release_failed status=error" in caplog.text


# --- the old whole-corpus relay is gone -----------------------------------------------------


def test_gate_handler_no_longer_fans_out_the_release():
    import lambda_handlers.dedup_gate_handler as g

    assert not hasattr(g, "_trigger_phase3_for_all")
    assert not hasattr(g, "_is_trusted_dedup_topic")


def test_gate_handler_ignores_a_dedup_complete_message(monkeypatch):
    import lambda_handlers.dedup_gate_handler as g

    storage = mock.MagicMock()
    storage.read_json.return_value = {"complete": False}
    monkeypatch.setenv("S3_BUCKET", "b")
    event = {"Records": [{"Sns": {"Message": json.dumps({"dedup_complete": True})}}]}
    with (
        mock.patch("src.utils.config.load_config", return_value={}),
        mock.patch("src.utils.storage.S3Storage", return_value=storage),
    ):
        assert g.handler(event, None)["action"] == "blocked"

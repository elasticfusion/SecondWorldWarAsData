"""Several Phase 3 batches in flight (owner 2026-12-14: "as they accumulate, we should be
submitting more"): the poller retrieves each, the LAST one answered resumes the run (one resume,
not one per batch), the round count continues from the book's highest round, and every fired
batch is the poller's at the hand-off (ecs_entrypoint, src/utils/job_queue)."""

import os
import time

os.environ.setdefault("S3_BUCKET", "test-bucket")  # ecs_entrypoint reads it at import

import boto3  # noqa: E402
import pytest  # noqa: E402
from moto import mock_aws  # noqa: E402

import ecs_entrypoint as ee  # noqa: E402
from src.utils import job_queue  # noqa: E402


@pytest.fixture
def table(monkeypatch):
    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="t-cache",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        t = boto3.resource("dynamodb", region_name="us-east-1").Table("t-cache")
        monkeypatch.setattr(job_queue, "_get_table", lambda: t)
        yield t


def _job(t, batch_id, status, name="", book="BookA", phase="phase3", age=0):
    t.put_item(
        Item={
            "cache_key": f"batch_job#{batch_id}",
            "batch_id": batch_id,
            "status": status,
            "batch_name": name,
            "book": book,
            "phase": phase,
            "submitted_at": int(time.time()) - age,
        }
    )


def test_job_statuses_reads_each_row(table):
    _job(table, "b1", "pending")
    _job(table, "b2", "retrieved")
    assert job_queue.job_statuses(["b1", "b2", "b3"]) == {
        "b1": "pending",
        "b2": "retrieved",
        "b3": "",
    }


def test_the_latest_round_is_the_books_highest_recent_one(table):
    _job(table, "b1", "retrieved", "phase3-BookA-openserp_people-r3-60reqs")
    _job(table, "b2", "pending", "phase3-BookA-openserp_places-r7-900reqs")
    _job(table, "b3", "pending", "phase3-BookB-places-r40-9reqs", book="BookB")
    _job(table, "b4", "pending", "phase2-BookA-1files-r30-9reqs", phase="phase2")
    _job(table, "b5", "retrieved", "phase3-BookA-x-r50-9reqs", age=40 * 3600)  # old
    assert job_queue.latest_round(table, "phase3", "BookA") == 7


def test_a_resumed_phase3_run_continues_from_the_books_highest_round(monkeypatch):
    monkeypatch.setattr(ee, "_book_latest_round", lambda: 7)
    env = ee._retrieve_rerun_env(
        "phase3_enrich_data.py", "phase3-BookA-people-r3-60reqs"
    )
    assert env["BATCH_ROUND_START"] == "8"  # not 4: batch r7 was answered before r3
    monkeypatch.setattr(ee, "_book_latest_round", lambda: 0)
    env = ee._retrieve_rerun_env(
        "phase3_enrich_data.py", "phase3-BookA-people-r3-60reqs"
    )
    assert env["BATCH_ROUND_START"] == "4"


def test_only_the_last_batch_answered_resumes_the_run(monkeypatch, table):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    _job(table, "b1", "retrieved", "phase3-BookA-a-r1-60reqs")  # this retrieve's own
    _job(table, "b2", "pending", "phase3-BookA-b-r2-60reqs")
    assert (
        ee._book_batches_still_out("b1") is True
    )  # b2 still out: b2's retrieve resumes
    _job(table, "b2", "retrieved", "phase3-BookA-b-r2-60reqs")
    assert ee._book_batches_still_out("b2") is False  # the last one: resumes


def test_an_unreadable_table_resumes(monkeypatch):
    monkeypatch.setattr(
        job_queue, "_get_table", lambda: (_ for _ in ()).throw(OSError("x"))
    )
    assert ee._book_batches_still_out("b1") is False  # the lock keeps a second run off


def test_a_retrieve_with_siblings_out_caches_its_answers_and_ends(monkeypatch):
    marked, began = [], []
    monkeypatch.setattr(ee, "_download_s3_prefix", lambda *a: None)
    monkeypatch.setattr(ee, "_s3_client", lambda: None)
    monkeypatch.setattr(ee, "_answers_cached", lambda b: True)
    monkeypatch.setattr(
        job_queue, "update_job_status", lambda b, s: marked.append((b, s))
    )
    monkeypatch.setattr(ee, "_book_batches_still_out", lambda b: True)
    monkeypatch.setattr(ee, "_begin_phase3_resume", lambda p: began.append(p) or True)
    assert ee._load_retrieved_answers("phase3_enrich_data.py", "b1") is False
    assert marked == [("b1", "retrieved")] and began == []  # no resume, no lock taken
    assert ee._current_resume_batch == ""  # a SIGTERM re-queues nothing


def test_every_fired_batch_is_the_pollers_at_the_hand_off(monkeypatch):
    enqueued = []
    monkeypatch.setattr(
        job_queue,
        "job_statuses",
        lambda ids: {"b1": "pending", "b2": "in_task", "b3": "retrieved", "b4": ""},
    )
    monkeypatch.setattr(
        ee,
        "_enqueue_from_metrics",
        lambda p, batch_id="": enqueued.append(batch_id) or batch_id != "b4",
    )
    said = []
    monkeypatch.setattr(ee, "observe_error", lambda *a, **k: said.append((a, k)))
    assert ee._fired_enqueued("phase3_enrich_data.py", ["b1", "b2", "b3"]) is True
    assert enqueued == [
        "b2"
    ]  # a row the run could not mark is enqueued from its metrics
    assert ee._fired_enqueued("phase3_enrich_data.py", ["b4"]) is False
    assert said[0][0][1] == "fired_not_enqueued" and said[0][1]["batch"] == "b4"


def test_the_hand_off_settles_on_the_fired_batches(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ee,
        "_phase_results",
        lambda: {
            "pending_batch": "b2",
            "pending_batch_name": "phase3-BookA-x-r2-9reqs",
            "fired_batches": ["b1", "b2"],
        },
    )
    monkeypatch.setattr(ee, "_fired_enqueued", lambda p, f: calls.append(f) or True)
    monkeypatch.setattr(
        ee, "_enqueue_from_metrics", lambda *a, **k: pytest.fail("single-batch path")
    )
    for name in ("_final_sync", "_stop_openserp_if_running", "_log_handed_off"):
        monkeypatch.setattr(ee, name, lambda *a, **k: None)
    left = []
    monkeypatch.setattr(
        ee, "_leave_phase3_for_poller", lambda handed_off: left.append(handed_off)
    )
    ee._settle_handed_off("phase3_enrich_data.py")
    assert calls == [["b1", "b2"]] and left == [True]

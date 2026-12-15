"""Unit tests for lambda_handlers/trigger_handler.py."""

import json
import os
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("ECS_CLUSTER", "test-wwii-pipeline")
os.environ.setdefault("PRIVATE_SUBNET_IDS", "subnet-abc123")
os.environ.setdefault("SECURITY_GROUP_ID", "sg-abc123")
os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("CACHE_TABLE", "test-wwii-api-cache")
os.environ.setdefault("NOTIFICATION_TOPIC_ARN", "")
os.environ.setdefault("ENV_NAME", "test")
os.environ.setdefault("NAT_MANAGER_FN", "test-wwii-nat-manager")
os.environ.setdefault("NETWORKING_STACK", "test-wwii-networking")
os.environ.setdefault("PHASE1_TASK_DEF", "test-wwii-phase1-parse")
os.environ.setdefault("PHASE2_TASK_DEF", "test-wwii-phase2-extract")
os.environ.setdefault("PHASE3_TASK_DEF", "test-wwii-phase3-enrich")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")


@pytest.fixture
def dynamodb_table():
    from lambda_handlers import trigger_handler as th

    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            # the table the handler's module-level ``dynamo`` was bound to when it was first
            # imported (any earlier test may have imported it first, with or without CACHE_TABLE)
            TableName=th.CACHE_TABLE,
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        # _submit_ocr records the OCR submission's chunk manifest in the data bucket.
        boto3.client("s3", region_name="us-east-1").create_bucket(
            Bucket=os.environ["S3_BUCKET"]
        )
        yield


# --- G1: per-book lock key + PROVISIONING-aware stale check (idle-race fix) ---


def test_lock_key_serial_is_singleton(dynamodb_table):
    from lambda_handlers import trigger_handler as th

    with patch.object(th, "MULTI_DOC_ENABLED", False):
        assert th._lock_key("test-wwii-phase2-extract", "B460") == (
            "lock#test-wwii-phase2-extract"
        )


def test_lock_key_multi_doc_is_per_book(dynamodb_table):
    from lambda_handlers import trigger_handler as th

    with patch.object(th, "MULTI_DOC_ENABLED", True):
        assert th._lock_key("test-wwii-phase2-extract", "B460") == (
            "lock#test-wwii-phase2-extract#B460"
        )


def test_lock_key_multi_doc_no_book_falls_back_singleton(dynamodb_table):
    from lambda_handlers import trigger_handler as th

    with patch.object(th, "MULTI_DOC_ENABLED", True):
        assert th._lock_key("test-wwii-phase1-parse", "") == (
            "lock#test-wwii-phase1-parse"
        )


def test_run_task_does_not_clear_lock_when_task_provisioning(dynamodb_table):
    """G1 race: a held lock with a PROVISIONING (not-yet-RUNNING) task must NOT be
    treated as stale — the 2nd invocation must defer, not clear+relaunch."""
    from lambda_handlers import trigger_handler as th
    import boto3 as _b

    # Reference the module's ACTUAL resolved family (ENV_NAME may be 'dev' not
    # 'test' depending on suite import order) so the seeded lock key matches the
    # key _run_task derives — otherwise the lock silently won't be found and the
    # launch-guard under test never engages.
    lock_key = f"lock#{th.TASK_FAMILIES[th.PHASE1_TASK_DEF]}"
    table = _b.resource("dynamodb", region_name="us-east-1").Table(th.CACHE_TABLE)
    # Pre-existing lock (first doc holds it)
    table.put_item(
        Item={
            "cache_key": lock_key,
            "book": "all",
            "response": "1",
        }
    )

    def fake_list_tasks(cluster, family, desiredStatus):
        # A task whose lastStatus is PROVISIONING (NAT cold-start window) still
        # has desiredStatus=RUNNING — ECS list_tasks(desiredStatus=RUNNING) returns
        # it. desiredStatus only accepts RUNNING/PENDING/STOPPED (PROVISIONING is a
        # lastStatus, not a valid desiredStatus filter).
        return (
            {"taskArns": ["arn:task/x"]}
            if desiredStatus == "RUNNING"
            else {"taskArns": []}
        )

    with (
        patch.object(th, "dynamo", table),
        patch.object(th.ecs, "list_tasks", side_effect=fake_list_tasks),
        patch.object(th.ecs, "run_task") as run_task,
    ):
        th._run_task(th.PHASE1_TASK_DEF, "test")
    # Must NOT have launched a second task (lock respected, task is starting)
    run_task.assert_not_called()
    # Lock still present (not cleared)
    assert table.get_item(Key={"cache_key": lock_key}).get("Item")


def test_scheduled_lock_check_clears_stale(dynamodb_table):
    import lambda_handlers.trigger_handler as th
    from lambda_handlers.trigger_handler import handler

    # The module resolves TASK_FAMILIES / PHASE1_TASK_DEF / CACHE_TABLE from env
    # at IMPORT time; depending on suite import order ENV_NAME may be 'dev' not
    # 'test', so reference the module's ACTUAL resolved values rather than
    # hard-coded 'test-wwii-*' (which would silently never match the family the
    # handler iterates).
    lock_key = f"lock#{th.TASK_FAMILIES[th.PHASE1_TASK_DEF]}"
    # Seed a stale lock
    table = boto3.resource("dynamodb", region_name="us-east-1").Table(th.CACHE_TABLE)
    table.put_item(Item={"cache_key": lock_key, "response": "123"})

    with patch("lambda_handlers.trigger_handler.ecs") as mock_ecs:
        mock_ecs.list_tasks.return_value = {"taskArns": []}
        with patch("lambda_handlers.trigger_handler.s3") as mock_s3:
            mock_s3.get_object.side_effect = Exception("no file")
            # The module-level `dynamo` Table resource is bound at IMPORT time to
            # whatever moto backend was active then; pin it to THIS test's backend
            # so the handler clears the same lock row this test seeded.
            with patch.object(th, "dynamo", table):
                result = handler({"source": "scheduled"}, None)

    assert result == {"action": "lock_check_complete"}
    # Lock should be cleared (no RUNNING task -> stale -> reclaimed)
    resp = table.get_item(Key={"cache_key": lock_key})
    assert "Item" not in resp


def test_extract_records_from_sqs():
    from lambda_handlers.trigger_handler import _extract_records

    event = {
        "Records": [
            {
                "body": json.dumps(
                    {
                        "TopicArn": "arn:aws:sns:us-east-1:123:test-wwii-content-uploaded",
                        "Message": json.dumps(
                            {
                                "Records": [
                                    {
                                        "s3": {
                                            "object": {
                                                "key": "content/Book/ch1/file.md"
                                            }
                                        }
                                    }
                                ]
                            }
                        ),
                    }
                )
            }
        ]
    }
    topics, keys = _extract_records(event)
    assert "test-wwii-content-uploaded" in topics
    assert "content/Book/ch1/file.md" in keys


def test_queue_pending(dynamodb_table):
    from lambda_handlers.trigger_handler import _queue_pending

    _queue_pending(["content/Book/ch1.md", "content/Book/ch2.md"])

    from lambda_handlers import trigger_handler as th

    table = boto3.resource("dynamodb", region_name="us-east-1").Table(th.CACHE_TABLE)
    item = table.get_item(Key={"cache_key": "pending#content"})["Item"]
    assert len(item["keys"]) == 2


def test_phase_complete_event_dispatches_to_drive_next(dynamodb_table):
    """A phase-complete invoke must route to _drive_next_phase (event-driven chain)."""
    from lambda_handlers import trigger_handler as th

    with patch.object(th, "_reconcile_pending", return_value=["2"]) as rec:
        out = th.handler({"source": "phase-complete", "phase": "1"}, None)
    assert out["action"] == "drive_next_phase"
    assert out["completed"] == "1"
    rec.assert_called_once()


def test_reconcile_launches_phase1_when_content_parked_and_idle(dynamodb_table):
    """Parked content + idle cluster => launch Phase 1 (the B460-strand fix)."""
    from lambda_handlers import trigger_handler as th

    table = boto3.resource("dynamodb", region_name="us-east-1").Table(th.CACHE_TABLE)
    table.put_item(
        Item={
            "cache_key": "pending#content",
            "keys": ["contentrepository/B460/B460.md"],
        }
    )
    with (
        patch.object(th.ecs, "list_tasks", return_value={"taskArns": []}),
        patch.object(th, "_run_task") as run,
    ):
        launched = th._reconcile_pending(reason="test")
    assert launched == ["1"]
    run.assert_called_once()
    # book parsed from contentrepository/{book}/... => B460
    assert run.call_args.kwargs.get("book_name") == "B460" or "B460" in str(
        run.call_args
    )


def test_reconcile_defers_when_busy(dynamodb_table):
    """Cluster busy => do NOT launch, leave parked content for later."""
    from lambda_handlers import trigger_handler as th

    table = boto3.resource("dynamodb", region_name="us-east-1").Table(th.CACHE_TABLE)
    table.put_item(
        Item={"cache_key": "pending#content", "keys": ["contentrepository/X/X.md"]}
    )
    with (
        patch.object(
            th.ecs, "list_tasks", return_value={"taskArns": ["arn:task/running"]}
        ),
        patch.object(th, "_run_task") as run,
    ):
        launched = th._reconcile_pending(reason="test")
    assert launched == []
    run.assert_not_called()


def test_reconcile_noop_when_nothing_parked(dynamodb_table):
    from lambda_handlers import trigger_handler as th

    with (
        patch.object(th.ecs, "list_tasks", return_value={"taskArns": []}),
        patch.object(th, "_get_pending_books", return_value=[]),
        patch.object(th, "_get_pending_books_for_enrich", return_value=[]),
        patch.object(th, "_run_task") as run,
    ):
        launched = th._reconcile_pending(reason="test")
    assert launched == []
    run.assert_not_called()


# --- G4: OCR intake idempotency (§8) — deny duplicate submissions at the front door ---


def test_submit_ocr_first_claims_and_submits(dynamodb_table, no_rename_check):
    from lambda_handlers import trigger_handler as th
    from unittest.mock import MagicMock
    import boto3 as _b

    batch = MagicMock()
    with (
        patch.object(th, "_batch_client", return_value=batch),
        patch.object(th, "_ocr_chunks", return_value=[""]),
    ):
        ok = th._submit_ocr("contentrepository/NARA/B-Series/B 400-499/B460.pdf")
    assert ok is True
    batch.submit_job.assert_called_once()
    table = _b.resource("dynamodb", region_name="us-east-1").Table(
        __import__("lambda_handlers.trigger_handler", fromlist=["x"]).CACHE_TABLE
    )
    assert table.get_item(Key={"cache_key": "ocr#B460"}).get("Item")
    manifest = json.loads(
        _b.client("s3", region_name="us-east-1")
        .get_object(Bucket=th.BUCKET, Key="ocr-output/B460/.chunks.json")["Body"]
        .read()
    )
    assert manifest["chunks"] == [""] and manifest["validation_url"] == ""


def test_submit_ocr_duplicate_is_denied(dynamodb_table, no_rename_check):
    from lambda_handlers import trigger_handler as th
    from unittest.mock import MagicMock

    batch = MagicMock()
    with (
        patch.object(th, "_batch_client", return_value=batch),
        patch.object(th, "_ocr_chunks", return_value=[""]),
        # The duplicate arrives while the first job is genuinely in flight, so the
        # second submission is correctly denied (no double-launch).
        patch.object(th, "_ocr_job_in_flight", return_value=True),
    ):
        first = th._submit_ocr("contentrepository/B460/B460.pdf")
        second = th._submit_ocr("contentrepository/B460/B460.pdf")  # duplicate event
    assert first is True
    assert second is False  # denied at intake (job in flight)
    assert batch.submit_job.call_count == 1  # only ONE GPU job submitted


def test_submit_ocr_releases_claim_on_submit_failure(dynamodb_table):
    """A failed submit must release the claim so a genuine retry isn't blocked."""
    from lambda_handlers import trigger_handler as th
    from unittest.mock import MagicMock
    import boto3 as _b

    batch = MagicMock()
    batch.submit_job.side_effect = RuntimeError("Batch down")
    with (
        patch.object(th, "_batch_client", return_value=batch),
        patch.object(th, "_ocr_chunks", return_value=[""]),
    ):
        ok = th._submit_ocr("contentrepository/B460/B460.pdf")
    assert ok is False
    table = _b.resource("dynamodb", region_name="us-east-1").Table(
        __import__("lambda_handlers.trigger_handler", fromlist=["x"]).CACHE_TABLE
    )
    assert table.get_item(Key={"cache_key": "ocr#B460"}).get("Item") is None


def test_launch_phase1_uses_valid_desired_status_and_launches_when_idle():
    """Regression: _launch_phase1_if_idle must NOT pass desiredStatus=PROVISIONING
    (invalid -> InvalidParameterException crashed the launch, stalling the pipeline).
    When no tasks are active it must launch Phase 1."""
    from lambda_handlers import trigger_handler as th

    seen_statuses = []

    def fake_list_tasks(cluster, family, desiredStatus):
        seen_statuses.append(desiredStatus)
        return {"taskArns": []}  # idle

    fake_ecs = MagicMock()
    fake_ecs.list_tasks.side_effect = fake_list_tasks
    fake_dynamo = MagicMock()
    fake_dynamo.get_item.return_value = {"Item": {"keys": []}}

    with (
        patch.object(th, "ecs", fake_ecs),
        patch.object(th, "dynamo", fake_dynamo),
        patch.object(th, "_run_task") as run_task,
    ):
        th._launch_phase1_if_idle()

    assert run_task.called  # idle -> Phase 1 launched
    assert set(seen_statuses) <= {"RUNNING", "PENDING", "STOPPED"}, seen_statuses
    assert "PROVISIONING" not in seen_statuses


def test_launch_phase1_skips_when_task_active():
    """A RUNNING task -> busy -> do NOT launch (queued for later)."""
    from lambda_handlers import trigger_handler as th

    fake_ecs = MagicMock()
    fake_ecs.list_tasks.return_value = {"taskArns": ["arn:task/running-1"]}

    with (
        patch.object(th, "ecs", fake_ecs),
        patch.object(th, "boto3"),
        patch.object(th, "_run_task") as run_task,
    ):
        th._launch_phase1_if_idle()

    run_task.assert_not_called()


def test_run_task_fresh_lock_no_task_is_not_reclaimed(dynamodb_table):
    """Double-launch race: a FRESH lock (holder still in NAT-wait, no RUNNING task yet)
    must NOT be reclaimed as stale. The old code cleared it -> two Phase-1 tasks launched.
    """
    from lambda_handlers import trigger_handler as th
    import boto3 as _b
    import time as _t

    # Reference the module's ACTUAL resolved family/table (ENV_NAME may be 'dev'
    # not 'test' depending on suite import order) so the seeded lock matches the
    # key _run_task checks.
    lock_key = f"lock#{th.TASK_FAMILIES[th.PHASE1_TASK_DEF]}"
    table = _b.resource("dynamodb", region_name="us-east-1").Table(th.CACHE_TABLE)
    # First invocation just took the lock (age ~0) and is in NAT-wait; NO task RUNNING yet.
    table.put_item(
        Item={
            "cache_key": lock_key,
            "book": "all",
            "response": str(int(_t.time())),  # fresh
        }
    )

    with (
        patch.object(th, "dynamo", table),
        patch.object(
            th.ecs, "list_tasks", return_value={"taskArns": []}
        ),  # no live task
        patch.object(th.ecs, "run_task") as run_task,
    ):
        th._run_task(th.PHASE1_TASK_DEF, "second-invocation")

    run_task.assert_not_called()  # second invocation defers -> NO double launch
    assert table.get_item(Key={"cache_key": lock_key}).get("Item")


def test_run_task_genuinely_stale_lock_is_reclaimed(dynamodb_table):
    """A lock OLDER than the launch grace window with no live task IS reclaimed + relaunched
    (genuine crash recovery — the holder died without releasing)."""
    from lambda_handlers import trigger_handler as th
    import boto3 as _b
    import time as _t

    table = _b.resource("dynamodb", region_name="us-east-1").Table(
        __import__("lambda_handlers.trigger_handler", fromlist=["x"]).CACHE_TABLE
    )
    old_ts = int(_t.time()) - (th.NAT_WAIT_SECONDS + 600)  # well past the grace window
    table.put_item(
        Item={
            "cache_key": "lock#test-wwii-phase1-parse",
            "book": "all",
            "response": str(old_ts),
        }
    )

    with (
        patch.object(th.ecs, "list_tasks", return_value={"taskArns": []}),
        patch.object(
            th.ecs,
            "run_task",
            return_value={
                "tasks": [{"taskArn": "arn:aws:ecs:...:task/x"}],
                "failures": [],
            },
        ) as run_task,
        patch.object(th, "_notify_launch"),
    ):
        th._run_task(th.PHASE1_TASK_DEF, "recovery")

    run_task.assert_called_once()  # stale lock reclaimed, task relaunched


def test_run_task_placement_failure_releases_lock(dynamodb_table):
    """§1.0d H1: ECS run_task does NOT raise on a placement failure (FARGATE_SPOT capacity) — it
    returns {tasks:[], failures:[...]}. _run_task must treat that as a launch failure: release the
    lock (so content isn't stuck behind a held lock to TTL) and raise (not silently 'succeed').
    """
    from lambda_handlers import trigger_handler as th
    import boto3 as _b
    import pytest as _pytest

    table = _b.resource("dynamodb", region_name="us-east-1").Table(
        __import__("lambda_handlers.trigger_handler", fromlist=["x"]).CACHE_TABLE
    )
    placement_fail = {
        "tasks": [],
        "failures": [{"reason": "Capacity is unavailable", "arn": ""}],
    }
    with (
        patch.object(th.ecs, "list_tasks", return_value={"taskArns": []}),
        patch.object(th.ecs, "run_task", return_value=placement_fail),
        patch.object(th, "_notify_launch"),
    ):
        with _pytest.raises(Exception):
            th._run_task(th.PHASE1_TASK_DEF, "placement-fail")

    # The lock must have been released (not left held to the 2h TTL with no task running).
    item = table.get_item(Key={"cache_key": "lock#test-wwii-phase1-parse"}).get("Item")
    assert item is None, "lock leaked after a placement failure"


def test_launch_phase2_skips_when_no_book_resolvable(monkeypatch):
    """BUG FIX: never launch Phase 2 unscoped. If no pending book resolves, SKIP
    (reconcile re-drives later) instead of running book=all over the whole corpus
    and tripping the scope guard."""
    import lambda_handlers.trigger_handler as th

    monkeypatch.setattr(th.ecs, "list_tasks", lambda **_k: {"taskArns": []})
    monkeypatch.setattr(th, "_get_pending_books", lambda: [])  # nothing resolvable
    ran = {"n": 0, "book": None}
    monkeypatch.setattr(
        th,
        "_run_task",
        lambda td, src, book_name="", **_k: ran.update(n=ran["n"] + 1, book=book_name),
    )
    th._launch_phase2_if_idle()  # no book_name
    assert ran["n"] == 0  # did NOT launch unscoped


def test_launch_phase2_runs_scoped_when_book_resolvable(monkeypatch):
    """When a pending book resolves, Phase 2 launches scoped to that book."""
    import lambda_handlers.trigger_handler as th

    monkeypatch.setattr(th.ecs, "list_tasks", lambda **_k: {"taskArns": []})
    monkeypatch.setattr(th, "_get_pending_books", lambda: ["RoerDams"])
    ran = {"n": 0, "book": None}
    monkeypatch.setattr(
        th,
        "_run_task",
        lambda td, src, book_name="", **_k: ran.update(n=ran["n"] + 1, book=book_name),
    )
    th._launch_phase2_if_idle()
    assert ran["n"] == 1 and ran["book"] == "RoerDams"


def test_run_task_rejects_unsafe_book_name(monkeypatch):
    """_run_task must reject a book_name outside the safe charset (e.g. '..') before
    it reaches the BOOK_NAME env / S3 prefix / DynamoDB key / cache rmtree."""
    import lambda_handlers.trigger_handler as th

    ran = {"n": 0}
    monkeypatch.setattr(
        th, "_cancel_delayed_teardown", lambda: ran.__setitem__("n", -999)
    )
    th._run_task(th.PHASE1_TASK_DEF, "manual", book_name="..")
    # Rejected before even cancelling teardown (returned immediately)
    assert ran["n"] == 0

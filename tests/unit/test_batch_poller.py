"""Unit tests for lambda_handlers/batch_poller.py."""

import json
import os
import time
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("CACHE_TABLE", "test-wwii-api-cache")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("ENV_NAME", "test")
os.environ.setdefault("ECS_CLUSTER", "test-wwii-pipeline")
os.environ.setdefault("PRIVATE_SUBNET_IDS", "subnet-abc123")
os.environ.setdefault("SECURITY_GROUP_ID", "sg-abc123")
os.environ.setdefault("SECRETS_ID", "")
os.environ.setdefault("GROK_API_KEY", "test-key")


@pytest.fixture
def dynamodb_table():
    """Create mock DynamoDB table and seed a pending job."""
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        client.create_table(
            TableName="test-wwii-api-cache",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


def _seed_job(batch_id="batch-abc", phase="phase3", book="TestBook"):
    table = boto3.resource("dynamodb", region_name="us-east-1").Table(
        "test-wwii-api-cache"
    )
    table.put_item(
        Item={
            "cache_key": f"batch_job#{batch_id}",
            "batch_id": batch_id,
            "phase": phase,
            "book": book,
            "batch_name": f"{phase}-{book}",
            "submitted_at": int(time.time()),
            "status": "pending",
            "request_count": 500,
        }
    )


def test_poll_no_pending_jobs(dynamodb_table):
    from lambda_handlers.batch_poller import handler

    result = handler({}, None)
    assert result == {"checked": 0}


@patch("src.utils.batch_api.requests.request")
@patch("lambda_handlers.batch_poller._trigger_retrieve")
def test_poll_batch_complete(mock_trigger, mock_get, dynamodb_table):
    from lambda_handlers.batch_poller import handler

    _seed_job()
    mock_get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "state": {"num_requests": 500, "num_success": 500, "num_error": 0}
        },
        raise_for_status=lambda: None,
    )

    result = handler({}, None)
    assert result["complete"] == 1
    assert result["pending"] == 0
    mock_trigger.assert_called_once()

    # Verify job marked complete in DynamoDB
    table = boto3.resource("dynamodb", region_name="us-east-1").Table(
        "test-wwii-api-cache"
    )
    item = table.get_item(Key={"cache_key": "batch_job#batch-abc"})["Item"]
    assert item["status"] == "ready"


@patch("src.utils.batch_api.requests.request")
def test_poll_batch_still_pending(mock_get, dynamodb_table):
    from lambda_handlers.batch_poller import handler

    _seed_job()
    mock_get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "state": {"num_requests": 500, "num_success": 200, "num_error": 0}
        },
        raise_for_status=lambda: None,
    )

    result = handler({}, None)
    assert result["pending"] == 1
    assert result["complete"] == 0


@patch("src.utils.batch_api.requests.request")
@patch("lambda_handlers.batch_poller._notify")
def test_poll_batch_failed(mock_notify, mock_get, dynamodb_table):
    from lambda_handlers.batch_poller import handler

    _seed_job()
    mock_get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "state": {"num_requests": 500, "num_success": 0, "num_error": 500}
        },
        raise_for_status=lambda: None,
    )

    result = handler({}, None)
    assert result["failed"] == 1
    mock_notify.assert_called_once()

    table = boto3.resource("dynamodb", region_name="us-east-1").Table(
        "test-wwii-api-cache"
    )
    item = table.get_item(Key={"cache_key": "batch_job#batch-abc"})["Item"]
    assert item["status"] == "failed"


@patch("src.utils.batch_api.requests.request")
def test_poll_api_error_stays_pending(mock_get, dynamodb_table):
    from lambda_handlers.batch_poller import handler

    _seed_job()
    mock_get.side_effect = Exception("connection timeout")

    result = handler({}, None)
    assert result["pending"] == 1

    table = boto3.resource("dynamodb", region_name="us-east-1").Table(
        "test-wwii-api-cache"
    )
    item = table.get_item(Key={"cache_key": "batch_job#batch-abc"})["Item"]
    assert item["status"] == "pending"


@patch("lambda_handlers.batch_poller.boto3.client")
def test_submit_action_creates_networking_and_launches_task(
    mock_boto_client, dynamodb_table, monkeypatch
):
    from lambda_handlers import batch_poller
    from lambda_handlers.batch_poller import handler

    # the credit gate (task 1.1e, tests/test_credit_hold.py) is not under test here
    monkeypatch.setattr(batch_poller, "_credit_hold_reply", lambda phase, book: {})
    import io

    mock_lambda = MagicMock()
    mock_lambda.invoke.return_value = {"Payload": io.BytesIO(b'{"status": "ready"}')}
    mock_ecs = MagicMock()
    mock_ecs.run_task.return_value = {
        "tasks": [{"taskArn": "arn:aws:ecs:us-east-1:123:task/abc"}]
    }

    def client_factory(service, **kwargs):
        if service == "lambda":
            return mock_lambda
        if service == "ecs":
            return mock_ecs
        return MagicMock()

    mock_boto_client.side_effect = client_factory

    result = handler(
        {"action": "submit", "phase": "phase3", "book": "CrossChannelAttack"}, None
    )

    # Verify nat_manager invoked
    mock_lambda.invoke.assert_called_once()
    invoke_args = mock_lambda.invoke.call_args
    assert "nat-manager" in invoke_args[1]["FunctionName"]
    assert json.loads(invoke_args[1]["Payload"])["action"] == "create"

    # Verify ECS task launched with --submit-only
    mock_ecs.run_task.assert_called_once()
    overrides = mock_ecs.run_task.call_args[1]["overrides"]
    cmd = overrides["containerOverrides"][0]["command"]
    assert "--submit-only" in cmd
    assert "phase3_enrich_data.py" in cmd

    assert "task_arn" in result


@patch("src.utils.batch_api.requests.request")
@patch("lambda_handlers.batch_poller._trigger_retrieve")
def test_poll_multiple_jobs(mock_trigger, mock_get, dynamodb_table):
    from lambda_handlers.batch_poller import handler

    _seed_job("batch-1")
    _seed_job("batch-2")

    call_count = [0]

    def mock_response(*args, **kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            # First job complete
            return MagicMock(
                status_code=200,
                json=lambda: {
                    "state": {"num_requests": 500, "num_success": 500, "num_error": 0}
                },
                raise_for_status=lambda: None,
            )
        else:
            # Second job pending
            return MagicMock(
                status_code=200,
                json=lambda: {
                    "state": {"num_requests": 500, "num_success": 100, "num_error": 0}
                },
                raise_for_status=lambda: None,
            )

    mock_get.side_effect = mock_response

    result = handler({}, None)
    assert result["checked"] == 2
    assert result["complete"] == 1
    assert result["pending"] == 1


# --- G5: per-batch retrieve orchestration (not per-phase singleton) ---


def test_claim_retrieve_first_wins_duplicate_denied(dynamodb_table):
    from lambda_handlers import batch_poller as bp

    assert bp._claim_retrieve("batch-1") is True  # first wins
    assert bp._claim_retrieve("batch-1") is False  # duplicate denied
    # a DIFFERENT batch can be claimed concurrently
    assert bp._claim_retrieve("batch-2") is True


def test_release_retrieve_allows_reclaim(dynamodb_table):
    from lambda_handlers import batch_poller as bp

    assert bp._claim_retrieve("batch-x") is True
    bp._release_retrieve("batch-x")
    assert bp._claim_retrieve("batch-x") is True  # reclaimable after release


@patch("lambda_handlers.batch_poller._wait_for_nat")
@patch("lambda_handlers.batch_poller._notify")
@patch("lambda_handlers.batch_poller.boto3.client")
def test_trigger_retrieve_denies_duplicate_batch_returns_false(
    mock_client, _n, _w, dynamodb_table
):
    """A batch already claimed must return False (NOT True) so it isn't miscounted
    complete and will retry — the §3.4 success-masking fix."""
    from lambda_handlers import batch_poller as bp

    bp._claim_retrieve("batch-dup")  # someone already owns it
    ecs = MagicMock()
    mock_client.return_value = ecs
    out = bp._trigger_retrieve(
        {"batch_id": "batch-dup", "phase": "phase2", "book": "B"}
    )
    assert out is False
    ecs.run_task.assert_not_called()  # did NOT launch a duplicate retrieve


@patch("lambda_handlers.batch_poller._wait_for_nat")
@patch("lambda_handlers.batch_poller._notify")
@patch("lambda_handlers.batch_poller.boto3.client")
def test_trigger_retrieve_launches_and_claims(mock_client, _n, _w, dynamodb_table):
    from lambda_handlers import batch_poller as bp

    ecs = MagicMock()
    ecs.run_task.return_value = {"tasks": [{"taskArn": "arn:task/r"}]}
    lam = MagicMock()
    lam.invoke.return_value = {}

    def _client(svc, **kw):
        return ecs if svc == "ecs" else lam

    mock_client.side_effect = _client
    out = bp._trigger_retrieve(
        {"batch_id": "batch-new", "phase": "phase2", "book": "B460"}
    )
    assert out is True
    ecs.run_task.assert_called_once()
    # claim now held -> a second attempt is denied
    assert bp._claim_retrieve("batch-new") is False


@patch("lambda_handlers.batch_poller._notify")
@patch("lambda_handlers.batch_poller._wait_for_nat", lambda: None)
@patch("lambda_handlers.batch_poller.boto3.client")
def test_trigger_retrieve_placement_failure_releases_claim(
    mock_boto_client, _mock_notify, dynamodb_table
):
    """§1.0d H2: a retrieve run_task that places NO task (FARGATE_SPOT capacity -> {tasks:[],
    failures:[...]}, no exception) must NOT be counted complete: _trigger_retrieve releases the
    per-batch claim (so a later poll re-claims) and returns False. Otherwise the batch stalls
    ~6h with the claim held and nothing running."""
    from lambda_handlers import batch_poller as bp

    mock_ecs = MagicMock()
    mock_ecs.run_task.return_value = {
        "tasks": [],
        "failures": [{"reason": "Capacity is unavailable"}],
    }
    mock_lambda = MagicMock()
    mock_lambda.invoke.return_value = {"Payload": MagicMock(read=lambda: b"{}")}

    def client_factory(service, **_kw):
        return mock_ecs if service == "ecs" else mock_lambda

    mock_boto_client.side_effect = client_factory

    job = {"batch_id": "batch-xyz", "phase": "phase3", "book": "TestBook"}
    result = bp._trigger_retrieve(job)

    assert result is False  # NOT counted retrieved/complete
    # The per-batch claim must be released so a later poll re-claims + retries.
    table = boto3.resource("dynamodb", region_name="us-east-1").Table(
        "test-wwii-api-cache"
    )
    claim = table.get_item(Key={"cache_key": "retrieve#batch-xyz"}).get("Item")
    assert claim is None, "retrieve claim leaked after a placement failure"

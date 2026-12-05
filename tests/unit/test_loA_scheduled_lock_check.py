"""The hourly lock check deletes only a stale lock it read, never a fresh or newly taken one."""

import os
from unittest import mock

import pytest

for _k, _v in {
    "ECS_CLUSTER": "test-wwii-pipeline",
    "S3_BUCKET": "test-bucket",
    "CACHE_TABLE": "test-wwii-api-cache",
    "NOTIFICATION_TOPIC_ARN": "",
    "ENV_NAME": "test",
    "AWS_DEFAULT_REGION": "us-east-1",
}.items():
    os.environ.setdefault(_k, _v)

NOW = 1_000_000


@pytest.fixture
def th():
    """Imported lazily (as test_trigger_handler does): its module-level clients are built under
    the test's environment, not at collection."""
    from lambda_handlers import trigger_handler

    return trigger_handler


@pytest.fixture
def aws(monkeypatch, th):
    dynamo, ecs = mock.Mock(), mock.Mock()
    monkeypatch.setattr(th, "dynamo", dynamo)
    monkeypatch.setattr(th, "ecs", ecs)
    ecs.list_tasks.return_value = {"taskArns": []}
    return dynamo, ecs


def _lock(dynamo, age):
    dynamo.get_item.return_value = {
        "Item": {"response": f"{NOW - age}:abcdef0123456789"}
    }


def test_a_stale_lock_with_no_task_is_deleted_conditionally(aws, th):
    dynamo, _ = aws
    _lock(dynamo, th.NAT_WAIT_SECONDS + 1000)
    assert th._clear_lock_if_stale("fam", now=NOW) is True
    kw = dynamo.delete_item.call_args.kwargs
    assert kw["ConditionExpression"] == "#r = :observed"
    assert kw["ExpressionAttributeValues"][":observed"].endswith(":abcdef0123456789")


def test_a_fresh_lock_is_kept_even_with_no_task(aws, th):
    dynamo, _ = aws
    _lock(dynamo, 10)  # taken, run_task not called yet
    assert th._clear_lock_if_stale("fam", now=NOW) is False
    dynamo.delete_item.assert_not_called()


def test_a_lock_with_a_running_task_is_kept(aws, th):
    dynamo, ecs = aws
    _lock(dynamo, th.NAT_WAIT_SECONDS + 1000)
    ecs.list_tasks.return_value = {"taskArns": ["arn:task"]}
    assert th._clear_lock_if_stale("fam", now=NOW) is False
    dynamo.delete_item.assert_not_called()


def test_a_lock_retaken_in_between_is_left_alone(aws, th, monkeypatch):
    dynamo, _ = aws
    _lock(dynamo, th.NAT_WAIT_SECONDS + 1000)
    dynamo.delete_item.side_effect = RuntimeError("cond")
    monkeypatch.setattr(th, "condition_failed", lambda e: True)
    warn = mock.Mock()
    monkeypatch.setattr(th, "observe_warn", warn)
    assert th._clear_lock_if_stale("fam", now=NOW) is False
    warn.assert_not_called()


def test_a_failed_check_is_alerted(aws, th, monkeypatch):
    dynamo, ecs = aws
    _lock(dynamo, th.NAT_WAIT_SECONDS + 1000)
    ecs.list_tasks.side_effect = RuntimeError("denied")
    warn = mock.Mock()
    monkeypatch.setattr(th, "observe_warn", warn)
    assert th._clear_lock_if_stale("fam", now=NOW) is False
    assert warn.call_args.kwargs["note"]

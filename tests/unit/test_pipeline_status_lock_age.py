"""pipeline_status reads the lock age from both lock-row formats (``<epoch>:<nonce>`` written by the
trigger since the lock-token handoff, and the older bare epoch)."""

import time
from unittest import mock

import pytest

from scripts.utils import pipeline_status as ps


@pytest.mark.parametrize("fmt", ["{ts}:abcdef0123456789", "{ts}"])
def test_lock_age_from_either_row_format(fmt):
    ts = int(time.time()) - 600
    dynamo = mock.Mock()
    dynamo.get_item.return_value = {"Item": {"response": fmt.format(ts=ts)}}
    ecs = mock.Mock()
    ecs.list_tasks.return_value = {"taskArns": []}
    status = {"phases": {}}
    ps._collect_phase_status(status, ecs, dynamo, "c", {"phase3": "fam"})
    assert status["phases"]["phase3"]["lock_age_minutes"] in (9, 10)


def test_unreadable_lock_row_has_no_age():
    dynamo = mock.Mock()
    dynamo.get_item.return_value = {"Item": {"response": "garbage"}}
    ecs = mock.Mock()
    ecs.list_tasks.return_value = {"taskArns": []}
    status = {"phases": {}}
    ps._collect_phase_status(status, ecs, dynamo, "c", {"phase3": "fam"})
    assert status["phases"]["phase3"]["lock_age_minutes"] is None

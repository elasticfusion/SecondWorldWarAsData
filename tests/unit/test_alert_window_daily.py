"""fix/lambda-ecs round 1: ``observe_error_daily`` alerts at most once a day across invocations
while a fault lasts (nat-manager endpoint_delete_failed, openserp-manager scale_down_failed, the
idle reaper's teardown_incomplete); a day whose alert was not delivered is given back.
"""

import os
import time
from unittest import mock

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from src.utils import alert_window  # noqa: E402


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield boto3.resource("dynamodb", region_name="us-east-1").Table("t")


@pytest.fixture
def alerts(monkeypatch):
    class Sent(list):
        pass

    sent = Sent()
    sent.result = result = {"delivered": True}  # a fresh dict per test

    def fake(scope, event, *, note="", dedup_key="", **fields):
        sent.append((scope, event, dedup_key, fields, note))
        return result["delivered"]

    monkeypatch.setattr("src.utils.observe.observe_alert", fake)
    return sent


def test_the_fault_is_alerted_once_and_then_only_logged(table, alerts):
    for _ in range(4):  # four invocations (cold starts) in the same day
        alert_window.observe_error_daily(
            table, "nat", "endpoint_delete_failed", note="n", endpoints="e1"
        )
    assert len(alerts) == 1
    scope, event, dedup, fields, note = alerts[0]
    assert (scope, event, fields["endpoints"], note) == (
        "nat",
        "endpoint_delete_failed",
        "e1",
        "n",
    )
    assert dedup.startswith(
        "nat.endpoint_delete_failed."
    )  # the date is in the dedup key
    assert table.get_item(Key={"cache_key": "alert#daily#nat.endpoint_delete_failed"})[
        "Item"
    ]


def test_a_fault_that_outlives_a_day_is_alerted_again(table, alerts):
    alert_window.observe_error_daily(table, "reaper", "teardown_incomplete", note="n")
    table.put_item(  # the marker is 25 h old
        Item={
            "cache_key": "alert#daily#reaper.teardown_incomplete",
            "at": int(time.time()) - 25 * 3600,
            "ttl": int(time.time()) + 3600,
        }
    )
    alert_window.observe_error_daily(table, "reaper", "teardown_incomplete", note="n")
    assert len(alerts) == 2


def test_different_faults_have_their_own_day(table, alerts):
    alert_window.observe_error_daily(table, "nat", "endpoint_delete_failed", note="n")
    alert_window.observe_error_daily(
        table, "openserp_manager", "scale_down_failed", note="n"
    )
    assert [a[1] for a in alerts] == ["endpoint_delete_failed", "scale_down_failed"]


def test_an_undelivered_alert_gives_the_day_back(table, alerts):
    alerts.result["delivered"] = False
    assert alert_window.observe_error_daily(table, "nat", "x", note="n") is False
    assert table.get_item(Key={"cache_key": "alert#daily#nat.x"}).get("Item") is None
    alerts.result["delivered"] = True
    assert alert_window.observe_error_daily(table, "nat", "x", note="n") is True
    assert len(alerts) == 2


def test_it_never_raises(alerts):
    broken = mock.Mock()
    broken.put_item.side_effect = RuntimeError("denied")
    alert_window.observe_error_daily(
        broken, "nat", "x", note="n"
    )  # claim says alert anyway
    assert len(alerts) == 1


def test_the_marker_key_is_the_one_the_iam_roles_allow():
    assert alert_window.daily_key("nat", "e") == "alert#daily#nat.e"
    assert alert_window.DAILY_PREFIX == "alert#daily#"

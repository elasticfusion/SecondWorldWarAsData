"""The credit gate's reservation against a real DynamoDB model (moto), not a MagicMock.

A DynamoDB ConditionExpression cannot use if_not_exists() or arithmetic; the old condition
"if_not_exists(spend_usd, :z) + :c <= :b" was rejected, so every reservation failed and, with
gating on, every Grok call was held. These tests run the real update/condition expressions.
"""

from __future__ import annotations

from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

from src.utils import credit_gate

CONFIG = {"cost": {"credit_gating": True, "budget_usd": 10}}


@pytest.fixture
def table(monkeypatch):
    monkeypatch.delenv("GROK_BUDGET_USD", raising=False)
    monkeypatch.delenv("GROK_SPEND_ALERT_USD", raising=False)
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()  # counted warnings are process-global: start each test fresh
    with mock_aws():
        t = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setattr(credit_gate, "_table", lambda: t)
        yield t


def _spend(t) -> Decimal:
    item = t.get_item(Key={"cache_key": credit_gate.SPEND_KEY}).get("Item") or {}
    return item.get("spend_usd", Decimal(0))


def test_the_first_reservation_creates_the_counter(table):
    assert credit_gate.reserve(2.5, CONFIG) is True
    assert _spend(table) == Decimal("2.5")


def test_reservations_add_up_and_stop_at_the_budget(table):
    assert credit_gate.reserve(4, CONFIG) is True
    assert credit_gate.reserve(6, CONFIG) is True  # exactly the budget: admitted
    assert _spend(table) == Decimal("10")
    assert credit_gate.reserve(0.01, CONFIG) is False  # over: held, counter unchanged
    assert _spend(table) == Decimal("10")


def test_one_request_over_the_whole_budget_is_held_without_touching_the_counter(table):
    assert credit_gate.reserve(11, CONFIG) is False
    assert _spend(table) == Decimal(0)


def test_a_release_returns_the_room(table):
    assert credit_gate.reserve(10, CONFIG) is True
    assert credit_gate.reserve(1, CONFIG) is False
    credit_gate.release(1, CONFIG)
    assert credit_gate.reserve(1, CONFIG) is True


def test_a_held_reservation_says_holding_work_for_the_alarm(table, caplog):
    credit_gate.reserve(10, CONFIG)
    with caplog.at_level("ERROR"):
        assert credit_gate.reserve(1, CONFIG) is False
    assert "HOLDING work" in caplog.text and "cost.budget_usd" in caplog.text


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0])
def test_a_bad_estimate_is_held_and_never_touches_the_counter(table, bad):
    assert credit_gate.reserve(bad, CONFIG) is False
    assert _spend(table) == Decimal(0)


def test_a_release_larger_than_the_counter_leaves_it_alone(table, caplog):
    assert credit_gate.reserve(2, CONFIG) is True
    with caplog.at_level("WARNING"):
        credit_gate.release(5, CONFIG)
    assert _spend(table) == Decimal("2")
    assert "release_below_zero" in caplog.text


def test_a_release_with_no_counter_does_not_create_a_negative_one(table):
    credit_gate.release(3, CONFIG)
    assert "Item" not in table.get_item(Key={"cache_key": credit_gate.SPEND_KEY})


def test_fractional_reservations_fill_the_budget_exactly(table):
    config = {"cost": {"credit_gating": True, "budget_usd": 1.0}}
    assert all(credit_gate.reserve(0.1, config) for _ in range(10))
    assert _spend(table) == Decimal("1.0")
    assert credit_gate.reserve(0.1, config) is False


def test_concurrent_reservations_never_exceed_the_budget(table, monkeypatch):
    """DynamoDB applies a conditional update atomically; moto does not across threads (CI saw 14
    of 20 admitted). The lock stands in for DynamoDB's atomicity, so this checks OUR condition
    under concurrent callers, not moto's locking."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    lock = threading.Lock()
    real = table.update_item

    class _Atomic:
        def update_item(self, **kwargs):
            with lock:
                return real(**kwargs)

    monkeypatch.setattr(credit_gate, "_table", lambda: _Atomic())
    config = {"cost": {"credit_gating": True, "budget_usd": 5}}
    with ThreadPoolExecutor(max_workers=8) as pool:
        admitted = list(pool.map(lambda _: credit_gate.reserve(1, config), range(20)))
    assert admitted.count(True) == 5  # 20 asks for $1 against $5: exactly five fit
    assert _spend(table) == Decimal("5")


def test_a_reservation_of_exactly_the_whole_budget_is_admitted(table):
    assert credit_gate.reserve(10, CONFIG) is True  # room == 0
    assert _spend(table) == Decimal("10")


def test_a_zero_estimate_is_admitted_without_spending(table):
    assert credit_gate.reserve(0, CONFIG) is True
    assert _spend(table) == Decimal(0)


@pytest.mark.parametrize("bad", [None, "lots", object(), 10**400])
def test_a_non_number_estimate_is_held_not_raised(table, bad):
    assert credit_gate.reserve(bad, CONFIG) is False
    credit_gate.release(bad, CONFIG)  # nothing to roll back, never raises
    assert _spend(table) == Decimal(0)


def test_one_request_over_the_whole_budget_says_check_the_estimator(table, caplog):
    with caplog.at_level("ERROR"):
        assert credit_gate.reserve(11, CONFIG) is False
    assert (
        "HOLDING work" in caplog.text and "larger than the whole budget" in caplog.text
    )
    assert "estimate_cost_usd" in caplog.text


def test_reserve_holds_and_alerts_when_dynamodb_fails(monkeypatch, caplog):
    monkeypatch.delenv("GROK_BUDGET_USD", raising=False)
    broken = type(
        "T", (), {"update_item": lambda self, **k: (_ for _ in ()).throw(OSError())}
    )
    monkeypatch.setattr(credit_gate, "_table", lambda: broken())
    with caplog.at_level("ERROR"):
        assert credit_gate.reserve(1, CONFIG) is False
    assert "reserve_failed" in caplog.text


def test_release_alerts_when_dynamodb_fails(monkeypatch, caplog):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    monkeypatch.delenv("GROK_BUDGET_USD", raising=False)
    broken = type(
        "T", (), {"update_item": lambda self, **k: (_ for _ in ()).throw(OSError())}
    )
    monkeypatch.setattr(credit_gate, "_table", lambda: broken())
    with caplog.at_level("WARNING"):
        credit_gate.release(1, CONFIG)
    assert "release_failed" in caplog.text

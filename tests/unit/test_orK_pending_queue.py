"""Group K: pending_queue.defer never overwrites an operator hold; counted warns (moto)."""

import boto3
import pytest
from moto import mock_aws

from src.utils import pending_queue as pq

TRANSIENT = ("funding", "connectivity", "source_outage")


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        t = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield t


@pytest.fixture
def warns(monkeypatch):
    seen = []
    monkeypatch.setattr(
        pq, "observe_warn_counted", lambda *a, **k: seen.append((a, k)) or 1
    )
    return seen


def _row(table, book="b"):
    return table.get_item(Key={"cache_key": f"pending#enrich#{book}"}).get("Item")


@pytest.mark.parametrize("held", pq.HELD)
@pytest.mark.parametrize("cause", TRANSIENT)
def test_a_late_automatic_deferral_keeps_an_operator_hold(table, warns, held, cause):
    pq.queue_enrich(table, "b")
    table.update_item(
        Key={"cache_key": "pending#enrich#b"},
        UpdateExpression="SET defer_cause = :c, defer_reason = :r, deferred_at = :t, "
        "attempts = :a",
        ExpressionAttributeValues={":c": held, ":r": "orig", ":t": 5, ":a": 4},
    )
    assert pq.defer(table, "b", cause, "late") == held
    row = _row(table)
    assert (row["defer_cause"], row["defer_reason"], row["deferred_at"]) == (
        held,
        "orig",
        5,
    )
    assert row["attempts"] == 4  # not reset
    assert f"{cause}_stops" not in row
    ((args, kw),) = warns
    assert args[:2] == ("queue", "defer_kept_hold") and kw["note"]


def test_an_operator_hold_replaces_a_transient_deferral(table, warns):
    pq.queue_enrich(table, "b")
    assert pq.defer(table, "b", "funding", "x") == "funding"
    assert pq.defer(table, "b", "failure", "cap") == "failure"
    assert _row(table)["defer_cause"] == "failure"
    assert not warns


def test_a_transient_deferral_still_replaces_a_transient_one(table, warns):
    pq.queue_enrich(table, "b")
    assert pq.defer(table, "b", "connectivity") == "connectivity"
    assert pq.defer(table, "b", "source_outage", "n") == "source_outage"
    assert _row(table)["defer_cause"] == "source_outage"
    assert not warns


def test_a_missing_row_is_still_empty_not_a_kept_hold(table, warns):
    assert pq.defer(table, "ghost", "funding") == ""
    assert _row(table, "ghost") is None
    assert not warns


def test_a_resume_racing_the_refusal_retries_the_write(table, warns, monkeypatch):
    pq.queue_enrich(table, "b")
    pq.hold_for_operator(table, "b", "config", "key")
    real = pq._kept_hold
    calls = []

    def racing(*a):
        calls.append(1)
        pq.resume(table, "b")  # the operator resumed between refusal and re-read
        return real(*a)

    monkeypatch.setattr(pq, "_kept_hold", racing)
    assert pq.defer(table, "b", "funding", "x") == "funding"
    assert len(calls) == 1 and _row(table)["defer_cause"] == "funding"


def test_non_guard_errors_still_propagate(warns):
    class T:
        def update_item(self, **k):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        pq.defer(T(), "b", "funding")


def test_bad_source_outage_hours_is_a_counted_warn_naming_the_value(warns):
    for bad in ("soon", -3, 0, "nan", "inf", None):
        warns.clear()
        cfg = {"queue": {"source_outage_retry_hours": bad}}
        assert pq.source_outage_retry_hours(cfg) == 24.0
        ((args, kw),) = warns
        assert args[:2] == ("queue", "bad_source_outage_retry_hours")
        assert repr(bad) in kw["note"] and kw["key"] == (str(bad),)


def test_good_source_outage_hours_is_silent(warns):
    assert (
        pq.source_outage_retry_hours({"queue": {"source_outage_retry_hours": 6}}) == 6
    )
    assert pq.source_outage_retry_hours({}) == 24.0
    assert not warns


def test_unreadable_config_is_a_counted_warn(warns, monkeypatch):
    import src.utils.config as cfgmod

    def boom():
        raise OSError("no config")

    monkeypatch.setattr(cfgmod, "load_config", boom)
    assert pq.source_outage_retry_hours() == 24.0
    assert warns[0][0][:2] == ("queue", "source_outage_retry_hours_config_unreadable")


def test_remind_held_failure_is_a_counted_actionable_warn(warns, monkeypatch):
    from src.utils import alert_window

    def boom(*a, **k):
        raise OSError("ddb down")

    monkeypatch.setattr(alert_window, "claim", boom)
    assert pq.remind_held(object(), "enrich", ["a", "b"], 1.0) is False
    ((args, kw),) = warns
    assert args[:2] == ("queue", "held_reminder_failed")
    assert kw["key"] == ("enrich", "OSError") and "ddb down" in kw["note"]
    assert pq.RESUME_COMMAND in kw["note"]


# ---- review-fix ----


def test_condition_has_explicit_parentheses_around_the_in_list():
    cond, vals = pq._defer_condition("funding")
    assert "NOT (defer_cause IN (" in cond and cond.count("(") == cond.count(")")
    assert set(vals.values()) == set(pq.HELD)


def test_moto_evaluates_condition_for_a_held_and_a_non_held_row(table, warns):
    pq.queue_enrich(table, "held")
    pq.hold_for_operator(table, "held", "config", "key")
    pq.queue_enrich(table, "free")
    pq.queue_enrich(table, "soft")
    assert pq.defer(table, "soft", "connectivity") == "connectivity"
    assert pq.defer(table, "held", "funding", "late") == "config"  # refused: kept
    assert pq.defer(table, "free", "funding", "x") == "funding"  # no defer_cause yet
    assert pq.defer(table, "soft", "source_outage", "y") == "source_outage"
    assert _row(table, "held")["defer_cause"] == "config"
    assert _row(table, "free")["defer_cause"] == "funding"
    assert _row(table, "soft")["defer_cause"] == "source_outage"


def test_refused_twice_raises_runtime_error(table, warns, monkeypatch):
    pq.queue_enrich(table, "b")
    pq.hold_for_operator(table, "b", "config", "key")
    monkeypatch.setattr(pq, "_kept_hold", lambda *a: None)
    with pytest.raises(RuntimeError, match="refused twice"):
        pq.defer(table, "b", "funding", "x")


def test_exception_text_in_notes_is_masked_and_scrubbed(warns, monkeypatch):
    from src.utils import alert_window

    def boom(*a, **k):
        raise OSError("fail https://h/x?token=SECRET123\nforged line")

    monkeypatch.setattr(alert_window, "claim", boom)
    pq.remind_held(object(), "enrich", ["a"], 1.0)
    note = warns[0][1]["note"]
    assert "SECRET123" not in note and "\n" not in note


def test_source_outage_config_error_is_masked(warns, monkeypatch):
    import src.utils.config as cfg

    def boom():
        raise OSError("bad ?api_key=SECRET123\nx")

    monkeypatch.setattr(cfg, "load_config", boom)
    pq.source_outage_retry_hours()
    note = warns[0][1]["note"]
    assert "SECRET123" not in note and "\n" not in note

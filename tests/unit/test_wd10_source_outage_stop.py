"""WD10: OpenSERP 30-day stop and 401/403 as an outage."""

from unittest.mock import MagicMock, patch

import pytest

from src.utils import source_outages as so

DAY = 86400


class _Table:
    """Minimal in-memory DynamoDB table for source_outage rows."""

    def __init__(self):
        self.rows = {}
        self.updates = []

    def get_item(self, Key):
        r = self.rows.get(Key["cache_key"])
        return {"Item": dict(r)} if r else {}

    def put_item(self, Item):
        self.rows[Item["cache_key"]] = dict(Item)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None, **kw):
        row = self.rows.get(Key["cache_key"])
        if "ConditionExpression" in kw:
            if row is None or "stop_alerted" in row:
                from botocore.exceptions import ClientError

                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException"}}, "u"
                )
        if "last_seen" in UpdateExpression:  # _note_down
            self.updates.append(UpdateExpression)
            row = self.rows.setdefault(Key["cache_key"], dict(Key))
            v = ExpressionAttributeValues
            if "if_not_exists(since" in UpdateExpression:
                row.setdefault("since", v[":s"])
            else:
                row["since"] = v[":s"]
            row["last_seen"], row["ttl"] = v[":l"], v[":ttl"]
            if "REMOVE stop_alerted" in UpdateExpression:
                row.pop("stop_alerted", None)
        elif UpdateExpression.startswith("REMOVE"):
            row.pop("stop_alerted", None)
        else:
            row["stop_alerted"] = ExpressionAttributeValues[":t"]


def test_default_and_config_limit():
    assert so.stop_after_days("openserp", {}) == 30
    assert so.stop_after_days("nara", {}) == 0
    cfg = {"queue": {"source_outage_stop_days": {"openserp": 10, "nara": 5}}}
    assert so.stop_after_days("openserp", cfg) == 10
    assert so.stop_after_days("nara", cfg) == 5
    cfg0 = {"queue": {"source_outage_stop_days": {"openserp": 0}}}
    assert so.stop_after_days("openserp", cfg0) == 0


def test_before_limit_holds_and_no_stop_alert():
    t, now = _Table(), 100 * DAY
    since = {"openserp": now - 29 * DAY}
    with patch("src.utils.observe.publish_alert") as pa:
        assert so.hold_sources(t, since, "b", now, {}) == ["openserp"]
    pa.assert_not_called()


def test_after_30_days_stops_holding_and_alerts_once():
    t, now = _Table(), 100 * DAY
    t.rows["source_outage#openserp"] = {"cache_key": "source_outage#openserp"}
    since = {"openserp": now - 30 * DAY, "nara": now - 40 * DAY}
    with patch("src.utils.observe.publish_alert", return_value=True) as pa:
        assert so.hold_sources(t, since, "b", now, {}) == ["nara"]
        assert so.hold_sources(t, since, "b2", now + 3600, {}) == ["nara"]
    assert pa.call_count == 1
    assert "30 days" in pa.call_args[0][0]
    assert "no longer" in pa.call_args[0][1] and "fix OpenSERP" in pa.call_args[0][1]


def test_failed_publish_alerts_again_next_run():
    t, now = _Table(), 100 * DAY
    t.rows["source_outage#openserp"] = {"cache_key": "source_outage#openserp"}
    since = {"openserp": now - 31 * DAY}
    with patch("src.utils.observe.publish_alert", return_value=False) as pa:
        so.hold_sources(t, since, "b", now, {})
        so.hold_sources(t, since, "b", now, {})
    assert pa.call_count == 2


def test_note_down_keeps_flag_and_recovery_resets():
    t, now = _Table(), 100 * DAY
    key = {"cache_key": "source_outage#openserp"}
    t.rows[key["cache_key"]] = {
        **key,
        "since": now - 31 * DAY,
        "last_seen": now - 3600,
        "stop_alerted": 5,
    }
    with patch("src.utils.pending_queue.source_outage_retry_hours", return_value=24):
        assert so._note_down(t, key, now) == now - 31 * DAY
    assert t.rows[key["cache_key"]]["stop_alerted"] == 5
    # an old outage (not seen for > 2 intervals) starts afresh, flag included
    t.rows[key["cache_key"]]["last_seen"] = now - 10 * DAY
    with patch("src.utils.pending_queue.source_outage_retry_hours", return_value=24):
        assert so._note_down(t, key, now) == now
    assert "stop_alerted" not in t.rows[key["cache_key"]]


def test_daily_long_outage_alert_skips_stopped_source():
    t, now = _Table(), 100 * DAY
    with (
        patch("src.utils.observe.publish_alert", return_value=True) as pa,
        patch("src.utils.pending_queue.source_outage_retry_hours", return_value=24),
        patch("src.utils.alert_window.claim", return_value=True),
    ):
        so.alert_long_outages(t, {"openserp": now - 31 * DAY}, "b", now)
        pa.assert_not_called()
        so.alert_long_outages(t, {"nara": now - 31 * DAY}, "b", now)
        assert pa.call_count == 1


@pytest.mark.parametrize("code", [401, 403])
def test_openserp_auth_refusal_is_outage(code):
    from src.enrichment import bibliography_resolver as br

    resp = MagicMock(status_code=code)
    with patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp):
        assert br._openserp_fetch_results(MagicMock(), "http://x", "q") is None


@pytest.mark.parametrize("code", [400, 404, 422])
def test_other_4xx_stays_a_miss(code):
    from src.enrichment import bibliography_resolver as br

    resp = MagicMock(status_code=code)
    with patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp):
        assert br._openserp_fetch_results(MagicMock(), "http://x", "q") == []


def test_wait_for_sources_does_not_defer_a_stopped_source(monkeypatch):
    monkeypatch.setenv(
        "S3_BUCKET", "test-bucket"
    )  # read when ecs_entrypoint is imported
    import ecs_entrypoint as ee

    now = 100 * DAY
    t = _Table()
    t.rows["source_outage#openserp"] = {
        "cache_key": "source_outage#openserp",
        "since": int(now - 31 * DAY),
        "last_seen": int(now - 3600),
    }
    monkeypatch.setattr(
        ee,
        "_phase_results",
        lambda: {"service_outages": {"down": ["openserp"], "answered": []}},
    )
    monkeypatch.setattr(ee, "_cache_table", lambda: t)
    monkeypatch.setattr(ee.time, "time", lambda: now)
    with (
        patch("src.utils.observe.publish_alert", return_value=True),
        patch("src.utils.pending_queue.defer") as defer,
        patch("src.utils.pending_queue.source_outage_retry_hours", return_value=24),
    ):
        assert ee._wait_for_sources("book") is False
    defer.assert_not_called()


def test_note_down_never_overwrites_a_concurrent_stop_alert():
    t, now = _Table(), 100 * DAY
    key = {"cache_key": "source_outage#openserp"}
    t.rows[key["cache_key"]] = {**key, "since": now - 40 * DAY, "last_seen": now - 3600}
    real_get = t.get_item

    def get_then_other_run_alerts(Key):
        out = real_get(Key)  # this run reads the row WITHOUT stop_alerted ...
        t.rows[Key["cache_key"]][
            "stop_alerted"
        ] = 123  # ... another run alerts meanwhile
        return out

    t.get_item = get_then_other_run_alerts
    assert so._note_down(t, key, now) == now - 40 * DAY
    row = t.rows[key["cache_key"]]
    assert row["stop_alerted"] == 123 and row["last_seen"] == now
    assert "stop_alerted" not in t.updates[0].replace("REMOVE", "")


def test_note_down_starts_a_new_outage_afresh():
    t, now = _Table(), 100 * DAY
    key = {"cache_key": "source_outage#openserp"}
    t.rows[key["cache_key"]] = {
        **key,
        "since": now - 90 * DAY,
        "last_seen": now - 30 * DAY,
        "stop_alerted": 1,
    }
    assert so._note_down(t, key, now) == now
    row = t.rows[key["cache_key"]]
    assert row["since"] == now and "stop_alerted" not in row


def test_note_down_first_sight_creates_the_row():
    t, now = _Table(), 100 * DAY
    key = {"cache_key": "source_outage#nara"}
    assert so._note_down(t, key, now) == now
    assert t.rows[key["cache_key"]]["since"] == now

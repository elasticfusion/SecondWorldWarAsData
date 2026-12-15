"""D37-5: a book whose sources (NARA, archive.org, Gutenberg) were down runs again after 24 h,
with no limit; a source down for 3 days alerts once a day."""

import json
import os
from unittest import mock

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("CACHE_TABLE", "test-wwii-api-cache")

from src.utils import pending_queue as pq  # noqa: E402
from src.utils import service_outage, source_outages  # noqa: E402

NOW = 1_800_000_000.0
DAY = 86400


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        yield boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="test-wwii-api-cache",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )


@pytest.fixture(autouse=True)
def _fresh_run():
    service_outage.reset()
    yield
    service_outage.reset()


def test_a_run_remembers_which_services_failed_and_answered():
    service_outage.failed("gutendex", "candidates", "http 503")
    service_outage.ok("archive_org")
    service_outage.failed("archive_org", "metadata", "Timeout")
    service_outage.ok("nara")
    service_outage.failed(
        "archive_org", "metadata", "Timeout"
    )  # two in a row at the end
    service_outage.failed("nara", "search", "http 403")
    service_outage.ok("nara")  # one bad query, then answers: not down
    assert service_outage.this_run() == {
        "failed": ["archive_org", "gutendex", "nara"],
        "answered": ["archive_org", "nara"],
        "down": ["archive_org", "gutendex"],  # gutendex never answered
        "unconfigured": [],
    }
    assert source_outages.down_sources(service_outage.this_run()) == [
        "archive_org",
        "gutendex",
    ]


def test_one_late_failure_or_a_missing_key_is_not_an_outage():
    service_outage.ok("archive_org")
    service_outage.failed(
        "archive_org", "candidates", "http 429"
    )  # the run's last call
    service_outage.failed("nara", "no_api_key", "NARA_API_KEY not set")
    service_outage.failed("nara", "no_api_key", "NARA_API_KEY not set")
    run = service_outage.this_run()
    assert run["down"] == [] and run["unconfigured"] == ["nara"]
    assert source_outages.down_sources(run) == []
    assert source_outages.down_sources({"down": ["dynamodb", "grok"]}) == []
    service_outage.reset()
    assert service_outage.this_run() == {
        "failed": [],
        "answered": [],
        "down": [],
        "unconfigured": [],
    }


# ---------------- the queue ----------------


def _queued(table, book, at=None):
    pq.queue_enrich(table, book)
    if at is not None:
        assert pq.defer(table, book, "source_outage", "Gutenberg did not answer")
        item = table.get_item(Key={"cache_key": pq.row_key("enrich", book)})["Item"]
        item["deferred_at"] = int(at)
        table.put_item(Item=item)


def test_a_waiting_book_runs_again_after_24_h_and_alone(table):
    _queued(table, "A", at=NOW - 3600)
    _queued(table, "B")
    assert pq.runnable_books(table, "enrich", now=NOW) == ["B"]  # only A waits
    assert pq.runnable_books(table, "enrich", now=NOW - 3600 + DAY) == ["A", "B"]


def test_daily_retries_never_reach_the_attempt_cap(table):
    pq.queue_enrich(table, "A")
    for _ in range(10):  # ten days of retries, each counting its attempt
        attempts, allowed = pq.claim_attempt(table, "A", max_attempts=3, task_id="t")
        assert allowed and attempts == 1
        assert pq.defer(table, "A", "source_outage", "x") == "source_outage"
    item = table.get_item(Key={"cache_key": pq.row_key("enrich", "A")})["Item"]
    assert item["attempts"] == 0 and "claimed_by" not in item


def test_a_source_outage_is_never_held_whatever_the_count(table):
    pq.queue_enrich(table, "A")
    for _ in range(pq.DEFAULT_MAX_CONNECTIVITY_DEFERRALS + 5):
        assert pq.defer(table, "A", "source_outage", "x") == "source_outage"
    item = table.get_item(Key={"cache_key": pq.row_key("enrich", "A")})["Item"]
    assert item["defer_cause"] == "source_outage" and "source_outage_stops" not in item


def test_the_retry_wait_is_configurable():
    assert pq.source_outage_retry_hours({}) == 24
    assert (
        pq.source_outage_retry_hours({"queue": {"source_outage_retry_hours": 6}}) == 6
    )
    assert (
        pq.source_outage_retry_hours({"queue": {"source_outage_retry_hours": "x"}})
        == 24
    )
    assert (
        pq.source_outage_retry_hours({"queue": {"source_outage_retry_hours": 0}}) == 24
    )


# ---------------- each source's outage ----------------


def test_an_outage_is_remembered_from_its_first_day_and_cleared_when_back(table):
    run = {"down": ["gutendex"], "answered": ["archive_org", "nara"]}
    assert source_outages.record(table, run, NOW) == {"gutendex": NOW}
    assert source_outages.record(table, run, NOW + DAY) == {"gutendex": NOW}
    flaky = {
        "down": ["gutendex"],
        "answered": ["gutendex"],
    }  # answered early, down at the end
    assert source_outages.record(table, flaky, NOW + 2 * DAY) == {"gutendex": NOW}
    source_outages.record(table, {"down": [], "answered": ["gutendex"]}, NOW + 3 * DAY)
    assert "Item" not in table.get_item(Key={"cache_key": "source_outage#gutendex"})
    # an outage last seen long ago (the source came back while nothing asked it) starts again
    source_outages.record(table, {"down": ["gutendex"]}, NOW)
    later = NOW + 3 * DAY
    assert source_outages.record(table, {"down": ["gutendex"]}, later) == {
        "gutendex": later
    }
    # a run that never asked it leaves the row alone
    source_outages.record(table, {"down": ["nara"]}, NOW)
    source_outages.record(table, {"down": [], "answered": []}, NOW + DAY)
    assert "Item" in table.get_item(Key={"cache_key": "source_outage#nara"})


def test_a_source_down_for_three_days_alerts_once_a_day(table):
    sent = []
    with mock.patch(
        "src.utils.observe.publish_alert", lambda s, m, **k: sent.append((s, m)) or True
    ):
        since = {"gutendex": NOW - 2 * DAY}
        assert source_outages.alert_long_outages(table, since, "B", NOW) == 0
        since = {"gutendex": NOW - 7 * DAY}
        assert source_outages.alert_long_outages(table, since, "B", NOW) == 1
        assert source_outages.alert_long_outages(table, since, "B", NOW + 3600) == 0
        assert source_outages.alert_long_outages(table, since, "B", NOW + DAY + 1) == 1
        nara = source_outages.alert_long_outages(
            table, {"nara": NOW - 4 * DAY}, "B", NOW
        )
    assert nara == 1
    subject, message = sent[0]
    assert subject == "WWII Pipeline: Gutenberg down for 7 days"
    assert "run again every 24 h" in message and "gutendex.com" in message
    assert "search_gutenberg: false" in message
    assert "nara-api-key" in sent[-1][1] and "false in config" not in sent[-1][1]


# ---------------- the finished run ----------------


def _finished(tmp_path, monkeypatch, table, run):
    import ecs_entrypoint as ee

    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / ".phase_results.json").write_text(
        json.dumps({"service_outages": run})
    )
    monkeypatch.setenv("BOOK_NAME", "B")
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    given = mock.Mock(return_value=True)
    monkeypatch.setattr(ee, "_give_back_own_attempt", given)
    pq.queue_enrich(table, "B")
    ee._finish_own_enrich_row()
    return (
        table.get_item(Key={"cache_key": pq.row_key("enrich", "B")}).get("Item"),
        given,
    )


def test_a_book_whose_sources_were_down_stays_queued_to_run_again(
    tmp_path, monkeypatch, table, caplog
):
    row, given = _finished(
        tmp_path, monkeypatch, table, {"down": ["gutendex"], "answered": ["nara"]}
    )
    assert row["defer_cause"] == "source_outage"
    assert "Gutenberg did not answer" in row["defer_reason"]
    assert row["attempts"] == 0  # not the book's fault: its attempts start again
    assert (
        "OBSERV queue.waits_for_sources status=ok book=B sources=gutendex"
        in caplog.text
    )


def test_a_book_whose_sources_answered_leaves_the_queue(tmp_path, monkeypatch, table):
    row, given = _finished(
        tmp_path, monkeypatch, table, {"down": ["grok"], "answered": ["gutendex"]}
    )
    assert row is None and not given.called


def test_a_failed_wait_finishes_the_row_as_before(tmp_path, monkeypatch, table, caplog):
    monkeypatch.setattr(
        source_outages, "record", mock.Mock(side_effect=RuntimeError("throttled"))
    )
    row, _ = _finished(tmp_path, monkeypatch, table, {"down": ["gutendex"]})
    assert row is None
    assert "OBSERV queue.source_wait_failed" in caplog.text


def test_a_book_held_for_review_is_not_rerun_for_its_sources(
    tmp_path, monkeypatch, table
):
    import ecs_entrypoint as ee

    monkeypatch.setattr(ee, "_wait_for_sources", mock.Mock(side_effect=AssertionError))
    monkeypatch.setenv("BOOK_NAME", "B")
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    pq.queue_enrich(table, "B")
    ee._finish_own_enrich_row(wait_for_sources=False)
    assert "Item" not in table.get_item(Key={"cache_key": pq.row_key("enrich", "B")})

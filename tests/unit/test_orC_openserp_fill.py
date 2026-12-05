"""Round OR group C: the OpenSERP fill hand-off keeps its single search and the claim stands."""

from unittest import mock

import boto3
import pytest
from moto import mock_aws

import phase3_enqueue_openserp as p
from src.utils import openserp_drain as drain
from tests.test_openserp_sqs_worker import ON, PLAN, _tree  # noqa: F401

NOW = 1_800_000_000.0


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        sqs = boto3.client("sqs", region_name="us-east-1")
        url = sqs.create_queue(QueueName="work")["QueueUrl"]
        monkeypatch.setenv("OPENSERP_WORK_QUEUE_URL", url)
        yield table, sqs


def _decide(tmp_path, aws, monkeypatch):
    import src.enrichment.openserp_plan as plan_mod

    monkeypatch.setattr(plan_mod, "plan", lambda kind, data, limit=None: list(PLAN))
    table, sqs = aws
    return p.decide(_tree(tmp_path, 2), "B", "r1", ON, clients=(table, sqs), now=NOW)


def test_mark_draining_raising_runs_the_steps_and_closes_the_row(
    tmp_path, aws, monkeypatch, caplog
):
    mark = mock.Mock(side_effect=RuntimeError("ddb"))
    with (
        mock.patch.object(drain, "mark_draining", mark),
        mock.patch.object(p.time, "sleep") as sleep,
    ):
        assert _decide(tmp_path, aws, monkeypatch) == p.RUN
    assert mark.call_count == 3  # three tries, short backoff between them
    assert sleep.call_count == 2
    assert "openserp_mark_draining_failed" in caplog.text
    assert "Phase 3 now runs the searches itself" in caplog.text
    assert "openserp_fill_failed" not in caplog.text
    assert (
        drain.read(aws[0], "B")["status"] == drain.DONE
    )  # the next run is not blocked


def test_mark_draining_recovers_on_a_retry(tmp_path, aws, monkeypatch, caplog):
    real = drain.mark_draining
    mark = mock.Mock(side_effect=[RuntimeError("ddb"), None])
    mark.side_effect = lambda *a, **k: (
        (_ for _ in ()).throw(RuntimeError("ddb"))
        if mark.call_count == 1
        else real(*a, **k)
    )
    with (
        mock.patch.object(drain, "mark_draining", mark),
        mock.patch.object(p.time, "sleep"),
    ):
        assert _decide(tmp_path, aws, monkeypatch) == p.WAIT
    assert drain.read(aws[0], "B")["status"] == drain.DRAINING
    assert "openserp_mark_draining_failed" not in caplog.text


def test_mark_draining_lost_to_another_run_waits_without_an_error(
    tmp_path, aws, monkeypatch, caplog
):
    mark = mock.Mock(return_value=False)
    with mock.patch.object(drain, "mark_draining", mark):
        assert _decide(tmp_path, aws, monkeypatch) == p.WAIT
    assert mark.call_count == 1  # a clean False is not retried
    assert "openserp_mark_draining_failed" not in caplog.text
    assert "openserp_fill_superseded" in caplog.text


def test_nothing_sent_still_runs_the_steps(tmp_path, aws, monkeypatch, caplog):
    with mock.patch.object(p, "enqueue", return_value=0):
        assert _decide(tmp_path, aws, monkeypatch) == p.RUN
    assert "openserp_fill_failed" in caplog.text
    assert drain.read(aws[0], "B")["status"] == drain.DONE


def test_note_backlog_returns_the_claim_when_forget_raises(aws, caplog):
    table, _ = aws
    assert drain.begin_fill(table, "B", "r1", None, NOW)
    assert drain.mark_draining(table, "B", "r1", 1, NOW)
    row = drain.read(table, "B")
    assert not drain.note_backlog(table, row, 0, NOW)  # starts the empty wait
    row = drain.read(table, "B")
    with mock.patch.object(drain, "forget", side_effect=RuntimeError("ddb")):
        later = NOW + drain.CONFIRM_SECONDS + 1
        assert drain.note_backlog(table, row, 0, later) is True
    assert drain.read(table, "B")["status"] == drain.DRAINED
    assert "openserp_drain.forget_failed" in caplog.text

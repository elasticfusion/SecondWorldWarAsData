"""D22: a book's fill from Phase 3 to the drained queue and back (src/utils/openserp_drain), the
autoscaler that watches it, the trigger that holds the book meanwhile, and the Phase 3 hand-off.
"""

import json
import os
import time
from types import SimpleNamespace
from unittest import mock

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("ECS_CLUSTER", "test-wwii-pipeline")
os.environ.setdefault("PRIVATE_SUBNET_IDS", "subnet-abc123")
os.environ.setdefault("SECURITY_GROUP_ID", "sg-abc123")
os.environ.setdefault("CACHE_TABLE", "test-wwii-api-cache")
os.environ.setdefault("PHASE1_TASK_DEF", "test-wwii-phase1-parse")

from src.utils import openserp_drain as drain  # noqa: E402

NOW = 1_800_000_000.0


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


def _draining(table, book="B", at=NOW, **extra):
    assert drain.begin_fill(table, book, "r1", None, at)
    assert drain.mark_draining(table, book, "r1", 7, at)
    if extra:
        row = drain.read(table, book)
        row.update(extra)
        table.put_item(Item=row)
    return drain.read(table, book)


# ---------------- the row ----------------


def test_a_fill_goes_filling_draining_drained_done(table):
    assert drain.begin_fill(table, "B", "r1", None, NOW)
    row = drain.read(table, "B")
    assert row["status"] == drain.FILLING and drain.waiting(row, NOW)
    assert not drain.mark_draining(table, "B", "other-run", 7, NOW)  # not its fill
    assert drain.mark_draining(table, "B", "r1", 7, NOW)
    row = drain.read(table, "B")
    assert (row["status"], row["msg_count"]) == (drain.DRAINING, 7)
    assert not drain.note_backlog(table, row, 0, NOW)  # first empty look: noted
    row = drain.read(table, "B")
    assert row["empty_since"] == int(NOW)
    assert not drain.note_backlog(table, row, 0, NOW + drain.CONFIRM_SECONDS - 1)
    assert drain.note_backlog(table, row, 0, NOW + drain.CONFIRM_SECONDS)
    assert not drain.note_backlog(table, row, 0, NOW + drain.CONFIRM_SECONDS)  # once
    row = drain.read(table, "B")
    assert row["status"] == drain.DRAINED and not drain.waiting(row, NOW)
    assert drain.usable_drained(row, NOW + drain.CONFIRM_SECONDS)
    assert drain.finish(table, "B", NOW)
    assert drain.read(table, "B")["status"] == drain.DONE
    assert not drain.finish(table, "B", NOW)  # already closed


def test_a_message_seen_again_restarts_the_empty_wait(table):
    row = _draining(table)
    drain.note_backlog(table, row, 0, NOW)
    row = drain.read(table, "B")
    drain.note_backlog(table, row, 3, NOW + 60)  # a deferred search came back
    row = drain.read(table, "B")
    assert "empty_since" not in row
    assert not drain.note_backlog(table, row, 0, NOW + drain.CONFIRM_SECONDS + 60)


def test_a_second_fill_of_the_same_row_loses_the_race(table):
    seen = drain.read(table, "B")
    assert drain.begin_fill(table, "B", "r1", seen, NOW)
    assert not drain.begin_fill(table, "B", "r2", seen, NOW)  # seen was "no row"
    current = drain.read(table, "B")
    assert drain.begin_fill(table, "B", "r2", current, NOW + 1)


def test_a_long_fill_that_keeps_draining_is_not_stale(table):
    row = _draining(table, at=NOW - 3 * drain.STALE_SECONDS)
    drain.note_backlog(table, row, 50, NOW - 2 * drain.STALE_SECONDS)  # first look
    row = drain.read(table, "B")
    assert "progress_at" not in row and row["last_backlog"] == 50
    drain.note_backlog(table, row, 40, NOW - 60)  # shorter: progress
    row = drain.read(table, "B")
    assert drain.waiting(row, NOW) and not drain.stale_drain(row, NOW)
    drain.note_backlog(table, row, 45, NOW)  # longer (another book's fill): no progress
    row = drain.read(table, "B")
    assert (row["last_backlog"], row["progress_at"]) == (45, int(NOW - 60))
    assert drain.stale_drain(row, NOW + drain.STALE_SECONDS)


def test_the_active_list_holds_only_fills_in_progress(table):
    _draining(table, "A")
    drain.begin_fill(table, "C", "r1", None, time.time())  # still being sent
    assert drain.active_books(table) == ["A", "C"]
    drain.finish(table, "A")
    assert drain.active_books(table) == ["C"]
    table.put_item(
        Item={
            "cache_key": drain.key("C"),
            "status": drain.FILLING,
            "updated_at": int(time.time() - drain.FILL_STALE_SECONDS - 1),
        }
    )
    assert list(drain.draining_rows(table)) == []  # a send that died is dropped
    assert drain.active_books(table) == []


def test_a_claimed_drain_leaves_the_active_list(table):
    row = _draining(table, at=NOW)
    drain.note_backlog(table, row, 0, NOW)
    assert drain.note_backlog(table, drain.read(table, "B"), 0, NOW + 601)
    assert drain.active_books(table) == []


def test_a_tick_between_the_two_writes_of_a_fill_does_not_lose_it(table):
    drain.finish(table, "B")
    real_put = table.put_item

    def put_after_a_tick(**kw):
        list(
            drain.draining_rows(table)
        )  # the tick reads the OLD row and drops the book
        return real_put(**kw)

    t = mock.Mock(wraps=table)
    t.put_item.side_effect = put_after_a_tick
    assert drain.begin_fill(t, "B", "r1", None, time.time())
    assert drain.active_books(table) == []
    assert drain.mark_draining(table, "B", "r1", 3, time.time())
    assert drain.active_books(table) == ["B"]  # put back


def test_finish_with_a_run_closes_only_that_runs_fill(table):
    _draining(table)
    assert not drain.finish(table, "B", run="other")
    assert drain.read(table, "B")["status"] == drain.DRAINING
    assert drain.finish(table, "B", run="r1")


def test_a_row_is_written_under_its_own_key_whatever_its_book_says(table):
    row = _draining(table, "A", at=NOW)
    row["book"] = "B"  # forged attribute
    drain.note_backlog(table, row, 0, NOW)
    assert "empty_since" in drain.read(table, "A") and drain.read(table, "B") is None


def test_waiting_ends_after_a_day_draining_and_an_hour_filling():
    draining = {"status": drain.DRAINING, "updated_at": NOW}
    filling = {"status": drain.FILLING, "updated_at": NOW}
    assert drain.waiting(draining, NOW + drain.STALE_SECONDS - 1)
    assert not drain.waiting(draining, NOW + drain.STALE_SECONDS)
    assert drain.stale_drain(draining, NOW + drain.STALE_SECONDS)
    assert not drain.stale_drain(filling, NOW + drain.STALE_SECONDS)
    assert not drain.waiting(filling, NOW + drain.FILL_STALE_SECONDS)
    for row in (None, {}, {"status": drain.DONE, "updated_at": NOW}, {"status": "x"}):
        assert not drain.waiting(row, NOW)
    assert not drain.waiting({"status": drain.DRAINING, "updated_at": "junk"}, NOW)
    assert not drain.waiting({"status": drain.DRAINING, "updated_at": NOW + 3600}, NOW)


def test_only_draining_rows_are_watched(table):
    _draining(table, "A")
    drain.begin_fill(table, "C", "r1", None, NOW)  # still filling
    assert [r["book"] for r in drain.draining_rows(table)] == ["A"]


# ---------------- the autoscaler ----------------


@pytest.fixture
def scaler(table, monkeypatch):
    from lambda_handlers import openserp_worker_autoscaler as a

    monkeypatch.setattr("src.utils.aws_clients.get_dynamo_table", lambda *a, **k: table)
    launched, alerts = [], []
    monkeypatch.setattr(a, "_launch_phase3", launched.append)
    monkeypatch.setattr(
        "src.utils.observe.publish_alert",
        lambda s, m, **k: alerts.append((s, m)) or True,
    )
    return a, launched, alerts


def test_the_autoscaler_launches_phase3_once_the_queue_stayed_empty(
    scaler, table, monkeypatch
):
    a, launched, _ = scaler
    clock = [time.time()]
    _draining(table, at=clock[0])
    monkeypatch.setattr(time, "time", lambda: clock[0])
    a._watch_fills(0, 0)
    assert launched == []
    clock[0] += drain.CONFIRM_SECONDS
    a._watch_fills(0, 0)
    a._watch_fills(0, 0)
    assert launched == ["B"]  # once


def test_a_busy_queue_launches_nothing(scaler, table):
    a, launched, _ = scaler
    _draining(table, at=time.time() - drain.CONFIRM_SECONDS * 3, empty_since=1)
    a._watch_fills(5, 2)
    assert launched == [] and "empty_since" not in drain.read(table, "B")


def test_a_fill_draining_for_a_day_alerts_once_a_day(scaler, table):
    a, launched, alerts = scaler
    _draining(table, at=time.time() - drain.STALE_SECONDS - 3600)
    a._watch_fills(40, 4)
    a._watch_fills(40, 4)
    assert launched == [] and len(alerts) == 1
    subject, message = alerts[0]
    assert "OpenSERP workers stuck on B" in subject and "made no progress" in message
    assert "7 entities sent; 40 messages still queued, 4 workers wanted" in message
    assert "-wwii-openserp-worker" in message and "-dlq" in message  # where to look


def test_a_forged_book_name_is_never_launched_or_alerted(scaler, table):
    a, launched, alerts = scaler
    old = time.time() - drain.STALE_SECONDS - 3600
    _draining(table, "bad/../name", at=old, empty_since=1)
    a._watch_fills(0, 0)
    assert launched == [] and alerts == [] and drain.active_books(table) == []


def test_at_most_three_stale_alerts_a_tick(scaler, table):
    a, _, alerts = scaler
    for book in "ABCDE":
        _draining(table, book, at=time.time() - drain.STALE_SECONDS - 3600)
    a._watch_fills(9, 1)
    assert len(alerts) == a.MAX_ALERTS_PER_TICK


def test_one_books_failure_does_not_stop_the_others(scaler, table, monkeypatch):
    a, launched, _ = scaler
    _draining(table, "A")
    _draining(table, "B")
    real = drain.note_backlog

    def flaky(t, row, backlog, now):
        if drain.book_of(row) == "A":
            raise RuntimeError("throttled")
        return real(t, row, backlog, now)

    monkeypatch.setattr(drain, "note_backlog", flaky)
    with mock.patch("src.utils.observe.observe_error") as err:
        a._watch_fills(3, 1)
    assert err.call_args.args[1] == "watch_book_failed"
    assert drain.read(table, "B")["last_backlog"] == 3


def test_a_watch_that_fails_says_what_to_check(scaler, monkeypatch):
    a, _, _ = scaler
    monkeypatch.setattr(
        "src.utils.aws_clients.get_dynamo_table",
        mock.Mock(side_effect=RuntimeError("AccessDenied")),
    )
    with mock.patch("src.utils.observe.observe_error") as err:
        a._watch_fills(0, 0)
    assert err.call_args.args[:2] == ("openserp_drain", "watch_failed")
    assert "DynamoDB access" in err.call_args.kwargs["note"]


def test_the_launch_asks_the_trigger_for_the_drained_book(monkeypatch):
    from lambda_handlers import openserp_worker_autoscaler as a

    lam = mock.Mock()
    with mock.patch("boto3.client", return_value=lam):
        a._launch_phase3("B")
    kw = lam.invoke.call_args.kwargs
    assert (
        kw["FunctionName"].endswith("-wwii-trigger") and kw["InvocationType"] == "Event"
    )
    assert json.loads(kw["Payload"]) == {"source": "openserp-drained", "book": "B"}


def test_the_drain_counts_delayed_messages_the_scaling_does_not():
    from lambda_handlers import openserp_worker_autoscaler as a

    sqs = mock.Mock()
    sqs.get_queue_attributes.return_value = {
        "Attributes": {
            "ApproximateNumberOfMessages": "2",
            "ApproximateNumberOfMessagesNotVisible": "1",
            "ApproximateNumberOfMessagesDelayed": "4",
        }
    }
    assert a._queue_depth(sqs, "q") == (3, 7)


# ---------------- the trigger ----------------


def test_the_trigger_holds_a_book_while_its_fill_is_searched(table):
    from lambda_handlers import trigger_handler as th

    _draining(table, at=time.time())
    with (
        mock.patch.object(th, "dynamo", table),
        mock.patch.object(th, "_acquire_task_lock") as lock,
    ):
        assert th._run_task(th.PHASE3_TASK_DEF, "reconcile", book_name="B") is False
        assert th._phase3_waits_for_workers("Other") is False
    lock.assert_not_called()
    drain.finish(table, "B")
    with mock.patch.object(th, "dynamo", table):
        assert th._phase3_waits_for_workers("B") is False


def test_the_trigger_launches_the_drained_book_or_tries_the_queue():
    from lambda_handlers import trigger_handler as th

    with mock.patch.object(th, "_run_task", return_value=True) as run:
        assert th.handler({"source": "openserp-drained", "book": "B"}, None) == {
            "launched": True
        }
    assert run.call_args.args[1] == "openserp-drained"
    assert run.call_args.kwargs["book_name"] == "B"
    with (
        mock.patch.object(th, "_run_task", return_value=False) as run,
        mock.patch.object(th, "_reconcile_phase3") as reconcile,
    ):
        assert th._launch_drained_book("all") is False
    assert run.call_args.kwargs["book_name"] == ""  # an unscoped run
    reconcile.assert_called_once()


def test_the_trigger_launches_when_the_fill_cannot_be_read():
    from lambda_handlers import trigger_handler as th

    broken = mock.Mock()
    broken.get_item.side_effect = RuntimeError("throttled")
    with mock.patch.object(th, "dynamo", broken):
        assert th._phase3_waits_for_workers("B") is False


# ---------------- Phase 3 ----------------


@pytest.fixture
def p3(monkeypatch, tmp_path):
    import phase3_enrich_data as P

    monkeypatch.setattr(P, "_OPENSERP_FILL", {})
    monkeypatch.setenv("BOOK_NAME", "B")
    monkeypatch.setattr(P, "_update_lock_status", lambda *a: None)
    args = SimpleNamespace(output_dir=tmp_path, max_items=None, batch=True)
    steps = []

    def run_step(name, fn):
        steps.append(name)
        return 0

    return P, args, steps, run_step


CFG = {"external_maps": {"enabled": True}}


def test_phase3_skips_the_entity_steps_while_the_workers_search(p3, monkeypatch):
    P, args, steps, run_step = p3
    monkeypatch.setattr("phase3_enqueue_openserp.decide", lambda *a, **k: "wait")
    P._run_openserp_enrichment(args, CFG, object(), run_step)
    P._run_openserp_enrichment(args, CFG, object(), run_step)  # a later round
    assert steps == []  # the whole group (maps too) runs in the resumed run
    with mock.patch.object(P, "_write_phase_results") as results:
        assert P._hand_off_to_workers(args, CFG, 3, {}) == 75
    assert results.call_args.args[1]["pending_drain"] == "B"


def test_phase3_runs_the_steps_when_the_fill_is_drained(p3, monkeypatch):
    P, args, steps, run_step = p3
    decide = mock.Mock(return_value="used")
    monkeypatch.setattr("phase3_enqueue_openserp.decide", decide)
    P._run_openserp_enrichment(args, {}, object(), run_step)
    P._run_openserp_enrichment(args, {}, object(), run_step)
    assert decide.call_count == 1  # decided once per run
    assert steps[:5] == [
        "openserp_people",
        "openserp_equipment",
        "openserp_groups",
        "openserp_places",
        "openserp_source_sections",
    ]
    with mock.patch("phase3_enqueue_openserp.close") as close:
        assert P._hand_off_to_workers(args, {}, 3, {}) is None
    close.assert_called_once_with("B", {})


def test_a_run_that_is_not_batched_never_waits(p3, monkeypatch):
    P, args, steps, run_step = p3
    args.batch = False
    monkeypatch.setattr(
        "phase3_enqueue_openserp.decide", mock.Mock(side_effect=AssertionError)
    )
    P._run_openserp_enrichment(args, {}, object(), run_step)
    assert "openserp_people" in steps
    with mock.patch("phase3_enqueue_openserp.close") as close:
        assert P._hand_off_to_workers(args, {}, 0, {}) is None
    close.assert_not_called()  # a run that did not use a fill never closes one


def test_a_fill_that_fails_lets_phase3_search_itself(p3, monkeypatch, caplog):
    P, args, steps, run_step = p3
    monkeypatch.setattr(
        "phase3_enqueue_openserp.decide", mock.Mock(side_effect=RuntimeError("x"))
    )
    P._run_openserp_enrichment(args, {}, object(), run_step)
    assert "openserp_people" in steps
    assert "OBSERV phase3.openserp_fill_unavailable" in caplog.text


# ---------------- the entrypoint ----------------


def test_a_run_handed_to_the_workers_leaves_like_a_batch_hand_off(
    tmp_path, monkeypatch
):
    import ecs_entrypoint as ee

    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / ".phase_results.json").write_text(
        json.dumps({"pending_drain": "B"})
    )
    calls = []
    for name in (
        "_final_sync",
        "_stop_openserp_if_running",
        "_leave_phase3_for_poller",
        "_enqueue_from_metrics",
        "_post_process",
    ):
        monkeypatch.setattr(
            ee, name, mock.Mock(side_effect=lambda *a, _n=name, **k: calls.append(_n))
        )
    ee._settle_phase2_task("phase3_enrich_data.py", 75)  # no SystemExit
    assert calls == [
        "_final_sync",
        "_stop_openserp_if_running",
        "_leave_phase3_for_poller",
    ]

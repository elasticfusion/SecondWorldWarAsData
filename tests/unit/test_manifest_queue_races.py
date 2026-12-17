"""code-lambda-ecs M3 (+ deep-ecs-1 M1, deep-ecs-2 M4): the Phase 2 manifest read and the Phase 1
``pending#content`` prune are not read-then-delete: a key the trigger appends in between survives,
a run that dies after reading leaves its book queued, and a book never reads another book's keys.
"""

import os
from unittest import mock

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from src.utils import pending_queue  # noqa: E402

BOOK = "BookA"
ROW = f"pending#parsed#{BOOK}"


def _key(book, n):
    return f"output/content/{book}/chapter{n}-parsed.json"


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


def _append(table, row, keys):
    """The trigger's atomic append (trigger_handler._queue_parsed)."""
    table.update_item(
        Key={"cache_key": row},
        UpdateExpression="SET #k = list_append(if_not_exists(#k, :empty), :new)",
        ExpressionAttributeNames={"#k": "keys"},
        ExpressionAttributeValues={":new": keys, ":empty": []},
    )


def _keys(table, row):
    return (table.get_item(Key={"cache_key": row}).get("Item") or {}).get("keys")


class Racy:
    """A table that runs ``hook`` right after its first read (the trigger appending in between)."""

    def __init__(self, table, hook):
        self._t, self._hook, self.reads = table, hook, 0

    def get_item(self, **kw):
        out = self._t.get_item(**kw)
        self.reads += 1
        if self.reads == 1:
            self._hook()
        return out

    def __getattr__(self, name):
        return getattr(self._t, name)


# --- pending_queue.prune_keys -----------------------------------------------------------------


def test_prune_removes_consumed_keys_and_deletes_an_emptied_row(table):
    _append(table, ROW, [_key(BOOK, 1), _key(BOOK, 2)])
    assert (
        pending_queue.prune_keys(table, ROW, consumed=[_key(BOOK, 1), _key(BOOK, 2)])
        == 2
    )
    assert _keys(table, ROW) is None  # the row is gone


def test_a_key_appended_between_the_read_and_the_write_survives(table):
    _append(table, ROW, [_key(BOOK, 1)])
    racy = Racy(table, lambda: _append(table, ROW, [_key(BOOK, 2)]))
    assert pending_queue.prune_keys(racy, ROW, consumed=[_key(BOOK, 1)]) == 1
    assert _keys(table, ROW) == [_key(BOOK, 2)]  # not deleted, not overwritten
    assert racy.reads == 2  # the conflict re-read the list


def test_an_append_racing_the_delete_of_the_last_key_is_kept(table):
    _append(table, ROW, [_key(BOOK, 1)])
    racy = Racy(table, lambda: _append(table, ROW, [_key(BOOK, 9)]))
    pending_queue.prune_keys(racy, ROW, consumed=[_key(BOOK, 1)])
    assert _keys(table, ROW) == [_key(BOOK, 9)]


def test_a_key_re_appended_after_it_was_read_stays_queued(table):
    k = _key(BOOK, 1)
    _append(table, ROW, [k])
    racy = Racy(table, lambda: _append(table, ROW, [k]))  # the chapter was re-uploaded
    assert pending_queue.prune_keys(racy, ROW, consumed=[k]) == 1
    assert _keys(table, ROW) == [k]  # one occurrence consumed, the new one queued


def test_other_attributes_of_a_row_with_remaining_keys_are_kept(table):
    _append(table, ROW, [_key(BOOK, 1), _key(BOOK, 2)])
    table.update_item(
        Key={"cache_key": ROW},
        UpdateExpression="SET book = :b",
        ExpressionAttributeValues={":b": BOOK},
    )
    pending_queue.prune_keys(table, ROW, consumed=[_key(BOOK, 1)])
    item = table.get_item(Key={"cache_key": ROW})["Item"]
    assert item["keys"] == [_key(BOOK, 2)] and item["book"] == BOOK


def test_nothing_to_remove_is_zero_and_writes_nothing(table):
    assert pending_queue.prune_keys(table, ROW, consumed=[_key(BOOK, 1)]) == 0
    _append(table, ROW, [_key(BOOK, 2)])
    assert pending_queue.prune_keys(table, ROW, consumed=[_key(BOOK, 1)]) == 0
    assert _keys(table, ROW) == [_key(BOOK, 2)]


def test_a_row_that_keeps_changing_raises_and_removes_nothing(table):
    _append(table, ROW, [_key(BOOK, 1)])

    class Always(Racy):
        def get_item(self, **kw):
            out = self._t.get_item(**kw)
            _append(self._t, ROW, [_key(BOOK, 7)])  # changes after EVERY read
            return out

    with pytest.raises(pending_queue.PruneConflict):
        pending_queue.prune_keys(
            Always(table, None), ROW, consumed=[_key(BOOK, 1)], attempts=3
        )
    assert _key(BOOK, 1) in _keys(table, ROW)


def test_a_dynamodb_error_is_raised_not_swallowed():
    bad = mock.Mock()
    bad.get_item.return_value = {"Item": {"keys": ["a"]}}
    bad.delete_item.side_effect = RuntimeError("denied")
    with pytest.raises(RuntimeError):
        pending_queue.prune_keys(bad, ROW, consumed=["a"])


def test_match_removes_every_matching_key(table):
    _append(
        table,
        "pending#content",
        ["contentrepository/A/x.epub", "contentrepository/B/y.epub"],
    )
    n = pending_queue.prune_keys(table, "pending#content", match=lambda k: "/A/" in k)
    assert n == 1 and _keys(table, "pending#content") == ["contentrepository/B/y.epub"]


# --- ecs_entrypoint: the manifest read / settle ------------------------------------------------


@pytest.fixture
def ee(table, monkeypatch):
    import ecs_entrypoint as ee

    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setenv("BOOK_NAME", BOOK)
    ee._manifest_claim.clear()
    yield ee
    ee._manifest_claim.clear()


def test_read_manifest_leaves_the_row_so_a_crash_does_not_lose_the_book(ee, table):
    _append(table, ROW, [_key(BOOK, 1)])
    assert ee._read_manifest() == [_key(BOOK, 1)]
    # the task dies here (Spot reclaim during the parsed download): the book is still queued
    assert _keys(table, ROW) == [_key(BOOK, 1)]
    assert pending_queue.pending_books(table, "parsed") == [BOOK]


def test_settle_removes_exactly_what_was_read_and_keeps_later_appends(ee, table):
    _append(table, ROW, [_key(BOOK, 1)])
    ee._read_manifest()
    _append(table, ROW, [_key(BOOK, 2)])  # the trigger, while Phase 2 ran
    ee._settle_manifest_claim()
    assert _keys(table, ROW) == [_key(BOOK, 2)]
    assert ee._manifest_claim == {}


def test_settle_deletes_the_row_when_nothing_was_appended(ee, table):
    _append(table, ROW, [_key(BOOK, 1)])
    ee._read_manifest()
    ee._settle_manifest_claim()
    assert _keys(table, ROW) is None


def test_settle_failure_keeps_the_keys_and_says_what_to_do(ee, table, monkeypatch):
    _append(table, ROW, [_key(BOOK, 1)])
    ee._read_manifest()
    monkeypatch.setattr(
        pending_queue, "prune_keys", mock.Mock(side_effect=RuntimeError("denied"))
    )
    seen = []
    monkeypatch.setattr(ee, "observe_warn", lambda s, e, **kw: seen.append((s, e, kw)))
    ee._settle_manifest_claim()
    assert _keys(table, ROW) == [_key(BOOK, 1)]
    assert seen[0][:2] == ("manifest", "not_consumed") and "Check" in seen[0][2]["note"]
    assert ee._manifest_claim  # a later settle retries


def test_settle_without_a_claim_does_nothing(ee, table):
    _append(table, ROW, [_key(BOOK, 1)])
    ee._settle_manifest_claim()
    assert _keys(table, ROW) == [_key(BOOK, 1)]


def test_a_book_never_reads_another_books_keys(ee, table):
    """deep-ecs-2 M4: no fallback to the shared manifest#phase2 or the unscoped row."""
    table.put_item(Item={"cache_key": "manifest#phase2", "keys": [_key("Other", 1)]})
    table.put_item(Item={"cache_key": "pending#parsed", "keys": [_key("Other", 2)]})
    _append(table, "pending#parsed#Other", [_key("Other", 3)])
    assert (
        ee._read_manifest() == []
    )  # a marker-less, key-less row for BOOK: scan S3 instead
    assert ee._manifest_claim == {}
    assert _keys(table, "pending#parsed#Other") == [_key("Other", 3)]  # untouched


def test_a_marker_only_row_reads_as_no_keys_and_is_not_deleted_by_the_read(ee, table):
    table.put_item(Item={"cache_key": ROW, "book": BOOK})
    assert ee._read_manifest() == []
    assert table.get_item(Key={"cache_key": ROW}).get(
        "Item"
    )  # only the settle removes it
    assert ee._manifest_claim["row"] == ROW and ee._manifest_claim["keys"] == []
    assert ee._manifest_claim["read_at"] > 0


def _marker(table, book=BOOK, age_ms=10_000):
    """The trigger's keys-less request (trigger_handler._queue_pending_parsed_book), queued
    ``age_ms`` ago (by default well before any read, beyond the clock-skew allowance).
    """
    values = pending_queue.marker_values(book)
    values[":now"] -= age_ms
    table.update_item(
        Key={"cache_key": f"pending#parsed#{book}"},
        UpdateExpression=pending_queue.MARKER_UPDATE,
        ExpressionAttributeValues=values,
    )


def test_a_served_marker_is_gone_after_the_settle_so_reconcile_stops_relaunching(
    ee, table
):
    _marker(table)
    assert pending_queue.pending_books(table, "parsed") == [BOOK]
    assert ee._read_manifest() == []  # the run
    ee._settle_manifest_claim()
    assert table.get_item(Key={"cache_key": ROW}).get("Item") is None
    assert pending_queue.pending_books(table, "parsed") == []
    assert pending_queue.next_book(table, "parsed") == ""
    assert ee._manifest_claim == {}


def test_a_marker_queued_after_the_read_survives_the_settle(ee, table):
    _marker(table)
    ee._read_manifest()
    table.update_item(  # the trigger finds the lock held again while the run works
        Key={"cache_key": ROW},
        UpdateExpression="SET queued_at = :t",
        ExpressionAttributeValues={":t": ee._manifest_claim["read_at"] + 5},
    )
    ee._settle_manifest_claim()
    assert pending_queue.pending_books(table, "parsed") == [BOOK]


def test_a_marker_queued_within_the_clock_skew_before_the_read_survives(ee, table):
    """queued_at is the Lambda's clock, read_at the ECS task's: a marker stamped (by the Lambda's
    clock) just BEFORE the read may really have come after it, so it is kept, not dropped.
    """
    skew = pending_queue.CLOCK_SKEW_ALLOWANCE_MS
    assert skew == 2000
    now = pending_queue.now_ms()
    for age, survives in ((0, True), (skew - 100, True), (skew + 100, False)):
        table.put_item(Item={"cache_key": ROW, "book": BOOK, "queued_at": now - age})
        assert pending_queue.drop_served_marker(table, ROW, now) is (not survives)
        assert bool(table.get_item(Key={"cache_key": ROW}).get("Item")) is survives


def test_a_key_appended_during_the_run_keeps_the_marker_row(ee, table):
    _marker(table)
    ee._read_manifest()
    _append(table, ROW, [_key(BOOK, 9)])
    ee._settle_manifest_claim()
    assert _keys(table, ROW) == [_key(BOOK, 9)]


def test_a_legacy_marker_without_queued_at_is_removed(ee, table):
    table.put_item(Item={"cache_key": ROW, "book": BOOK})
    ee._read_manifest()
    ee._settle_manifest_claim()
    assert table.get_item(Key={"cache_key": ROW}).get("Item") is None


def test_a_marker_with_keys_is_pruned_then_removed_when_nothing_came_in(ee, table):
    _marker(table)
    _append(table, ROW, [_key(BOOK, 1)])
    ee._read_manifest()
    ee._settle_manifest_claim()
    assert table.get_item(Key={"cache_key": ROW}).get("Item") is None


def test_a_failed_marker_delete_is_said_and_the_claim_kept(ee, table, monkeypatch):
    _marker(table)
    ee._read_manifest()
    monkeypatch.setattr(
        pending_queue, "drop_served_marker", mock.Mock(side_effect=RuntimeError("no"))
    )
    seen = []
    monkeypatch.setattr(ee, "observe_warn", lambda s, e, **kw: seen.append((e, kw)))
    ee._settle_manifest_claim()
    assert seen[0][0] == "not_consumed" and "DeleteItem" in seen[0][1]["note"]
    assert ee._manifest_claim


def test_the_trigger_marker_write_stamps_queued_at_and_keeps_the_first_book(table):
    _marker(table)
    first = table.get_item(Key={"cache_key": ROW})["Item"]
    assert first["book"] == BOOK and first["queued_at"] > 0
    _marker(table)
    assert (
        table.get_item(Key={"cache_key": ROW})["Item"]["queued_at"]
        >= first["queued_at"]
    )


def test_openserp_stops_once_nothing_is_pending_after_the_marker_is_served(
    ee, table, monkeypatch
):
    _marker(table)
    ee._read_manifest()
    ee._settle_manifest_claim()
    assert (
        ee._get_next_pending_book() == ""
    )  # nothing pending: no relaunch, no "keep up"
    monkeypatch.setattr(ee, "_openserp_demand_present", lambda: False)
    client = mock.Mock()
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: client)
    ee._stop_openserp_if_running("phase3_enrich.py")
    assert client.update_service.call_args.kwargs["desiredCount"] == 0


def test_phase2_still_queued_counts_a_keys_less_marker(ee, table):
    assert ee._phase2_still_queued(BOOK) is False
    _marker(table)
    assert ee._phase2_still_queued(BOOK) is True


def test_a_whole_corpus_run_still_uses_the_legacy_rows(ee, table, monkeypatch):
    monkeypatch.delenv("BOOK_NAME")
    table.put_item(Item={"cache_key": "manifest#phase2", "keys": ["k-parsed.json"]})
    assert ee._read_manifest() == ["k-parsed.json"]
    assert ee._manifest_claim == {}  # the shared manifest is never consumed
    table.put_item(Item={"cache_key": "pending#parsed", "keys": ["u-parsed.json"]})
    assert ee._read_manifest() == ["u-parsed.json"]
    assert ee._manifest_claim["row"] == "pending#parsed"


def test_a_read_failure_is_counted_and_scans_s3_for_the_book(ee, monkeypatch):
    broken = mock.Mock()
    broken.get_item.side_effect = RuntimeError("throttled")
    monkeypatch.setattr(ee, "_cache_table", lambda: broken)
    seen = []
    monkeypatch.setattr(
        ee, "observe_warn_counted", lambda s, e, **kw: seen.append((s, e, kw))
    )
    assert ee._read_manifest() == []
    assert seen[0][:2] == ("manifest", "read_failed")
    assert seen[0][2]["book"] == BOOK and "S3" in seen[0][2]["note"]


def test_a_manifest_write_over_400kb_is_an_actionable_error(ee, monkeypatch):
    big = mock.Mock()
    big.put_item.side_effect = RuntimeError(
        "ValidationException: Item size has exceeded"
    )
    monkeypatch.setattr(ee, "_cache_table", lambda: big)
    seen = []
    monkeypatch.setattr(ee, "observe_error", lambda s, e, **kw: seen.append((s, e, kw)))
    ee._write_manifest(["k"] * 3)
    scope, event, kw = seen[0]
    assert (scope, event, kw["keys"]) == ("manifest", "write_failed", 3)
    assert "400 KB" in kw["note"] and "dynamodb:PutItem" in kw["note"]


# --- the settle points ------------------------------------------------------------------------


def test_post_process_phase2_settles_before_anything_else(ee, monkeypatch):
    order = []
    monkeypatch.setattr(ee, "_settle_manifest_claim", lambda: order.append("settle"))

    def stop(*a, **k):
        order.append("audit")
        raise RuntimeError("stop here")

    monkeypatch.setattr(ee, "_post_sync_referential_enforce", stop)
    with pytest.raises(RuntimeError):
        ee._post_process_phase2()
    assert order == ["settle", "audit"]


@pytest.mark.parametrize("enqueued,expected", [(True, 1), (False, 0)])
def test_a_phase2_hand_off_settles_only_when_the_batch_is_enqueued(
    ee, monkeypatch, enqueued, expected
):
    monkeypatch.setattr(
        ee, "_phase_results", lambda: {"pending_batch": "b1", "fired_batches": []}
    )
    monkeypatch.setattr(ee, "_enqueue_from_metrics", lambda *a, **k: enqueued)
    monkeypatch.setattr(ee, "_final_sync", lambda *a: None)
    monkeypatch.setattr(ee, "_stop_openserp_if_running", lambda *a: None)
    monkeypatch.setattr(ee, "_handoff_not_enqueued", lambda *a: None)
    monkeypatch.setattr(ee, "_log_handed_off", lambda *a: None)
    settle = mock.Mock()
    monkeypatch.setattr(ee, "_settle_manifest_claim", settle)
    ee._settle_handed_off("phase2_extract.py")
    assert settle.call_count == expected


# --- deep-ecs-1 M1 + round 1 MAJOR 2: pending#content ------------------------------------------

CONTENT = "pending#content"
A1, A2, B1, C1 = (
    "contentrepository/BookA/ch1.md",
    "contentrepository/BookA/ch2.md",
    "contentrepository/BookB/x.md",
    "contentrepository/BookC/z.md",
)


@pytest.fixture
def content_claim(ee):
    ee._content_claim.clear()
    yield ee._content_claim
    ee._content_claim.clear()


def test_a_book_run_consumes_only_its_snapshot_and_keeps_a_same_book_key_queued_later(
    ee, table, content_claim
):
    _append(table, CONTENT, [A1, B1])
    ee._snapshot_content_keys()  # Phase 1 start (BOOK_NAME=BookA)
    assert content_claim["keys"] == [A1]
    _append(table, CONTENT, [A2])  # the same book, queued while Phase 1 ran
    ee._clear_processed_content_keys(table, BOOK)
    assert _keys(table, CONTENT) == [B1, A2]  # A2 was never processed: it stays
    assert content_claim == {}


def test_a_whole_queue_run_keeps_a_key_queued_while_it_ran(
    ee, table, monkeypatch, content_claim
):
    monkeypatch.delenv("BOOK_NAME")
    _append(table, CONTENT, [A1, B1])
    ee._snapshot_content_keys()
    assert content_claim["keys"] == [A1, B1]
    _append(table, CONTENT, [C1])
    ee._clear_processed_content_keys(table, "")
    assert _keys(table, CONTENT) == [C1]  # the old unconditional delete_item lost it


def test_a_whole_queue_run_that_consumed_everything_deletes_the_row(
    ee, table, monkeypatch, content_claim
):
    monkeypatch.delenv("BOOK_NAME")
    _append(table, CONTENT, [A1, B1])
    ee._snapshot_content_keys()
    ee._clear_processed_content_keys(table, "")
    assert _keys(table, CONTENT) is None


def test_a_conflict_while_pruning_keeps_the_snapshot_semantics(
    ee, table, content_claim
):
    _append(table, CONTENT, [A1, B1])
    ee._snapshot_content_keys()
    racy = Racy(table, lambda: _append(table, CONTENT, [A2, C1]))
    ee._clear_processed_content_keys(racy, BOOK)
    assert _keys(table, CONTENT) == [B1, A2, C1]  # no match= re-applied to the new list


def test_a_whole_queue_run_without_a_snapshot_deletes_nothing_and_says_so(
    ee, table, monkeypatch, content_claim
):
    monkeypatch.delenv("BOOK_NAME")
    _append(table, CONTENT, [A1])
    seen = []
    monkeypatch.setattr(
        ee, "observe_warn_counted", lambda s, e, **kw: seen.append((s, e, kw))
    )
    ee._clear_processed_content_keys(table, "")
    assert _keys(table, CONTENT) == [A1]
    assert (
        seen[0][:2] == ("phase1", "content_not_pruned")
        and "no loss" in seen[0][2]["note"]
    )


def test_a_book_run_without_a_snapshot_falls_back_to_its_name(ee, table, content_claim):
    _append(table, CONTENT, [A1, B1])
    ee._clear_processed_content_keys(table, BOOK)
    assert _keys(table, CONTENT) == [B1]


def test_an_unreadable_queue_at_the_start_is_counted_and_leaves_no_snapshot(
    ee, monkeypatch, content_claim
):
    broken = mock.Mock()
    broken.get_item.side_effect = RuntimeError("throttled")
    monkeypatch.setattr(ee, "_cache_table", lambda: broken)
    seen = []
    monkeypatch.setattr(
        ee, "observe_warn_counted", lambda s, e, **kw: seen.append((s, e, kw))
    )
    ee._snapshot_content_keys()
    assert "keys" not in content_claim
    assert (
        seen[0][:2] == ("phase1", "content_snapshot_failed")
        and "GetItem" in seen[0][2]["note"]
    )


def test_the_download_takes_the_snapshot_before_it_lists_s3(
    ee, table, monkeypatch, content_claim
):
    _append(table, CONTENT, [A1])
    order = []
    real = ee._snapshot_content_keys
    monkeypatch.setattr(
        ee, "_snapshot_content_keys", lambda: (order.append("snap"), real())
    )
    monkeypatch.setattr(ee, "s3_sync_down", lambda *a, **k: order.append("sync") or 1)
    ee._download_phase1_inputs()
    assert order == ["snap", "sync"]


def test_a_prune_conflict_in_phase_1_says_the_keys_are_processed_again(
    ee, table, monkeypatch
):
    seen = []
    monkeypatch.setattr(ee, "observe_warn", lambda s, e, **kw: seen.append((e, kw)))
    monkeypatch.setattr(
        ee,
        "_clear_processed_content_keys",
        mock.Mock(side_effect=pending_queue.PruneConflict("changed")),
    )

    class Stop(Exception):
        pass

    monkeypatch.setattr(ee, "_multi_doc_enabled", mock.Mock(side_effect=Stop))
    with pytest.raises(Stop):  # the prune warning came first; stop before the hand-off
        ee._post_process_phase1()
    assert seen[0][0] == "pending_content_not_pruned"
    assert "processed AGAIN" in seen[0][1]["note"]


# --- round 1 MINOR: an emptied row with a marker keeps the marker ------------------------------


def test_an_emptied_row_with_a_marker_keeps_the_marker_and_loses_only_the_keys(table):
    _append(table, ROW, [_key(BOOK, 1)])
    table.update_item(
        Key={"cache_key": ROW},
        UpdateExpression="SET book = :b",
        ExpressionAttributeValues={":b": BOOK},
    )
    assert pending_queue.prune_keys(table, ROW, consumed=[_key(BOOK, 1)]) == 1
    item = table.get_item(Key={"cache_key": ROW})["Item"]
    assert item == {"cache_key": ROW, "book": BOOK}  # REMOVE keys, not a delete
    assert pending_queue.pending_books(table, "parsed") == [BOOK]  # still queued


def test_a_marker_row_prune_is_still_conditional_on_the_keys_read(table):
    _append(table, ROW, [_key(BOOK, 1)])
    table.update_item(
        Key={"cache_key": ROW},
        UpdateExpression="SET book = :b",
        ExpressionAttributeValues={":b": BOOK},
    )
    racy = Racy(table, lambda: _append(table, ROW, [_key(BOOK, 2)]))
    pending_queue.prune_keys(racy, ROW, consumed=[_key(BOOK, 1)])
    item = table.get_item(Key={"cache_key": ROW})["Item"]
    assert item["keys"] == [_key(BOOK, 2)] and item["book"] == BOOK


def test_a_row_with_only_bookkeeping_attributes_is_still_deleted(table):
    _append(table, ROW, [_key(BOOK, 1)])
    table.update_item(
        Key={"cache_key": ROW},
        UpdateExpression="ADD launches :one SET relaunch_alerted = :t",
        ExpressionAttributeValues={":one": 1, ":t": 5},
    )
    pending_queue.prune_keys(table, ROW, consumed=[_key(BOOK, 1)])
    assert table.get_item(Key={"cache_key": ROW}).get("Item") is None


# --- round 1 MINOR: Phase 2 relaunch without a cap -----------------------------------------


def test_the_relaunch_count_alerts_once_at_the_threshold(table, monkeypatch):
    _append(table, ROW, [_key(BOOK, 1)])
    seen = []
    monkeypatch.setattr(
        pending_queue, "observe_error", lambda s, e, **kw: seen.append((e, kw))
    )
    counts = [
        pending_queue.count_relaunch(table, "parsed", BOOK, alert_after=3)
        for _ in range(5)
    ]
    assert counts == [1, 2, 3, 4, 5]
    assert len(seen) == 1 and seen[0][0] == "relaunching"
    assert seen[0][1]["book"] == BOOK and seen[0][1]["launches"] == 3
    assert f"pending#parsed#{BOOK}" in seen[0][1]["note"]


def test_the_relaunch_count_never_creates_a_row(table):
    assert pending_queue.count_relaunch(table, "parsed", BOOK) == 0
    assert table.get_item(Key={"cache_key": ROW}).get("Item") is None


def test_a_relaunch_count_failure_is_counted_and_the_launch_goes_on(monkeypatch):
    broken = mock.Mock()
    broken.update_item.side_effect = RuntimeError("denied")
    seen = []
    monkeypatch.setattr(
        pending_queue, "observe_warn_counted", lambda s, e, **kw: seen.append(e)
    )
    assert pending_queue.count_relaunch(broken, "parsed", BOOK) == 0
    assert seen == ["relaunch_count_failed"]


def test_the_reconcile_counts_only_a_launch_that_happened(monkeypatch):
    from lambda_handlers import trigger_handler as th

    counted = []
    monkeypatch.setattr(th, "_get_pending_books", lambda: [BOOK, "Other"])
    monkeypatch.setattr(
        pending_queue,
        "count_relaunch",
        lambda t, kind, book: counted.append((kind, book)),
    )
    monkeypatch.setattr(th, "_launch_phase2_if_idle", lambda book_name="": False)
    assert th._reconcile_phase2("hourly") is True
    assert counted == []  # busy: no launch, no count
    monkeypatch.setattr(th, "_launch_phase2_if_idle", lambda book_name="": True)
    th._reconcile_phase2("hourly")
    assert counted == [("parsed", BOOK)]


# --- round 2 MINOR: a queued content key's book comes from the slug rules only -----------------


@pytest.mark.parametrize(
    "key,book,belongs",
    [
        (
            "contentrepository/BookA/chapter1/ch1.md",
            "BookA",
            True,
        ),  # chapter content: folder
        ("contentrepository/_system/BookA/chapter1/ch1.md", "BookA", True),
        ("contentrepository/BookA/ch1.md", "BookB", False),
        (
            "contentrepository/BookAB/chapter1/ch1.md",
            "BookA",
            False,
        ),  # look-alike folder
        (
            "contentrepository/x/BookA/chapter1/ch1.md",
            "BookA",
            False,
        ),  # not a source segment
        (
            "contentrepository/books/Book A.epub",
            "Book_A",
            True,
        ),  # source document: its stem
        (
            "contentrepository/BookA/Other.pdf",
            "BookA",
            False,
        ),  # the folder does not name it
        ("contentrepository/books/Book A.epub", "books", False),
        # not a source-document suffix (the trigger rejects such uploads): chapter content, so its
        # folder names it, not its stem
        ("contentrepository/books/BookA", "books", True),
        ("contentrepository/books/BookA", "BookA", False),
        # .txt chapter content is named by its folder, never by its filename stem
        ("contentrepository/BookA/chapter1/notes.txt", "BookA", True),
        ("contentrepository/BookA/chapter1/notes.txt", "notes", False),
        ("contentrepository/_system/BookA/chapter1/notes.txt", "BookA", True),
        ("contentrepository/user-x/BookA/chapter1/notes.txt", "BookA", True),
    ],
)
def test_a_content_key_belongs_to_the_book_its_slug_rule_names(ee, key, book, belongs):
    assert ee._content_key_of_book(key, book) is belongs


def test_every_book_when_no_book_is_named(ee):
    assert ee._content_key_of_book("contentrepository/x/y.pdf", "") is True

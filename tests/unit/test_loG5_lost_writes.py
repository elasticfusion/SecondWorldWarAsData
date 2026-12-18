"""LOW "Lost writes / concurrency": doc_lifecycle conditional writes, book_manifest locked local
register / pop-if-unchanged / safe segment, spot_ladder conditional climb (moto DynamoDB).
"""

import os
import threading
import time
from unittest import mock

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from src.ingestion import doc_lifecycle as dl  # noqa: E402
from src.utils import book_manifest as bm  # noqa: E402
from src.utils import fargate_prices as fp  # noqa: E402
from src.utils import spot_ladder as sl  # noqa: E402

RATES = fp.Rates(0.014542, 0.001597, 0.04048, 0.004445, int(time.time()))


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        t = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        with mock.patch.object(dl, "_table", return_value=t):
            yield t


# --- doc_lifecycle -------------------------------------------------------------------------------


def test_set_status_on_unknown_doc_creates_nothing_and_alerts(table):
    with mock.patch.object(dl, "observe_error") as err:
        assert dl.set_status("ghost", "parsed") is False
    assert "Item" not in table.get_item(Key={"cache_key": "doc#ghost"})
    assert err.call_args.args[:2] == ("doc_lifecycle", "set_status_refused")
    assert err.call_args.kwargs["note"]


def test_set_status_advances_an_existing_doc_and_keeps_next_phase(table):
    dl.upsert("d", book="b")
    assert dl.set_status("d", "parsed", next_phase="phase2") is True
    row = dl.get("d")
    assert (row["status"], row["next_phase"], row["book"]) == ("parsed", "phase2", "b")


def test_a_done_doc_is_never_overwritten_by_set_status_or_upsert(table):
    dl.upsert("d", status="done", book="b")
    with mock.patch.object(dl, "observe_error") as err:
        assert dl.set_status("d", "parsed") is False
    assert not err.called  # a re-run of a done doc is an info no-op (test_loR3)
    assert dl.upsert("d", status="held_unprocessed", book="other") is False
    row = dl.get("d")
    assert (row["status"], row["book"]) == ("done", "b")
    assert dl.set_status("d", "done") is True  # idempotent re-mark


def test_failed_doc_can_be_retried_and_unknown_status_is_rejected(table):
    dl.upsert("d", status="failed")
    assert dl.set_status("d", "held_unprocessed") is True
    assert dl.upsert("d", status="parsed") is True
    with pytest.raises(ValueError):
        dl.set_status("d", "bogus")
    with pytest.raises(ValueError):
        dl.upsert("d", status="bogus")


def test_dispatcher_claim_status_is_in_the_vocabulary(table):
    dl.upsert("d", status="parsed")
    assert dl.set_status("d", "running") is True


def test_other_errors_propagate():
    t = mock.MagicMock()
    t.update_item.side_effect = RuntimeError("throttled")
    with mock.patch.object(dl, "_table", return_value=t):
        with pytest.raises(RuntimeError):
            dl.set_status("d", "parsed")


def test_list_dispatchable_was_removed_with_no_callers():
    assert not hasattr(dl, "list_dispatchable")


# --- book_manifest -------------------------------------------------------------------------------


def test_local_register_loses_no_entry_across_threads(tmp_path):
    m = bm.BookManifest(local_dir=tmp_path)
    names = [f"f{i}.json" for i in range(40)]
    threads = [
        threading.Thread(target=m.register, args=("Book", "people", n)) for n in names
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(m.get_files("Book", "people")) == sorted(names)


def test_unsafe_book_cannot_leave_the_manifest_dir(tmp_path):
    m = bm.BookManifest(local_dir=tmp_path / "out")
    m.register("../../evil", "people", "a.json")
    m.register("..", "people", "b.json")
    assert not (tmp_path / "evil").exists()
    written = {
        p.relative_to(tmp_path / "out") for p in (tmp_path / "out").rglob("*.json")
    }
    assert all(p.parts[0] == ".manifests" and ".." not in p.parts for p in written)
    assert m.get_files("../../evil", "people") == ["a.json"]


def test_a_safe_slug_is_not_changed(tmp_path):
    m = bm.BookManifest(local_dir=tmp_path)
    m.register("Patton_at_the_Bulge", "people", "a.json")
    assert (tmp_path / ".manifests" / "Patton_at_the_Bulge" / "people.json").exists()


def test_repoint_local_replaces_under_lock(tmp_path):
    m = bm.BookManifest(local_dir=tmp_path)
    m.register("B", "people", "old.json")
    assert m.repoint("people", {"old.json": "new.json"}) == 1
    assert m.get_files("B", "people") == ["new.json"]


def test_dynamo_manifest_reads_are_consistent():
    t = mock.MagicMock()
    t.get_item.return_value = {"Item": {"filenames": {"a"}}}
    assert bm.BookManifest(dynamo_table=t).get_files("B", "people") == ["a"]
    assert t.get_item.call_args.kwargs["ConsistentRead"] is True


def test_drop_applied_keeps_a_move_re_noted_to_a_new_survivor():
    bm.discard_moves()
    bm.note_move("people", "a", "b")
    pending = {"people": {"a": "b"}}
    bm.discard_moves()
    bm.note_move("people", "a", "c")  # re-noted while the flush ran
    bm._drop_applied(pending)
    assert bm._moves == {"people": {"a": "c"}}
    bm._drop_applied({"people": {"a": "c"}})
    assert bm._moves["people"] == {}
    bm.discard_moves()


def test_no_assert_narrowing_in_manifest():
    import inspect

    assert "assert " not in inspect.getsource(bm)


# --- spot_ladder ---------------------------------------------------------------------------------


def test_simultaneous_stops_both_climb(table):
    """Two stops read the same row; the loser of the conditional write re-reads and climbs again."""
    sl.record_reclaim(table, "f", "B", 256, 512, RATES, task_id="t0")
    real = sl.get_state
    calls = {"n": 0}

    def racing(tbl, fam, book):
        state = real(tbl, fam, book)
        calls["n"] += 1
        if calls["n"] == 1:  # another stop wins between our read and our write
            sl.record_reclaim(table, "f", "B", 256, 512, RATES, task_id="other")
        return state

    with mock.patch.object(sl, "get_state", side_effect=racing):
        state = sl.record_reclaim(table, "f", "B", 256, 512, RATES, task_id="mine")
    final = real(table, "f", "B")
    assert final["reclaims"] == 3
    assert final["recent_tasks"] == ["t0", "other", "mine"]
    assert state["reclaims"] == 3


def test_a_lost_race_for_a_new_row_retries(table):
    real = sl.get_state
    calls = {"n": 0}

    def racing(tbl, fam, book):
        state = real(tbl, fam, book)
        calls["n"] += 1
        if calls["n"] == 1:
            sl.record_reclaim(table, "f", "N", 256, 512, RATES, task_id="other")
        return state

    with mock.patch.object(sl, "get_state", side_effect=racing):
        sl.record_reclaim(table, "f", "N", 256, 512, RATES, task_id="mine")
    assert real(table, "f", "N")["reclaims"] == 2


def test_gives_up_loudly_after_bounded_tries(table):
    sl.record_reclaim(table, "f", "B", 256, 512, RATES, task_id="t0")
    with mock.patch.object(sl, "_put_if_unchanged", return_value=False) as put:
        with (
            mock.patch.object(sl, "observe_error") as err,
            mock.patch.object(sl, "_sleep") as slept,
        ):
            with pytest.raises(RuntimeError):
                sl.record_reclaim(table, "f", "B", 256, 512, RATES, task_id="x")
    assert put.call_count == sl.CLIMB_TRIES
    # it backs off between tries (never before the first), each wait within the cap
    assert slept.call_count == sl.CLIMB_TRIES - 1
    assert all(0 <= c.args[0] <= sl.CLIMB_BACKOFF_CAP_S for c in slept.call_args_list)
    assert err.call_args.args[:2] == ("spot_ladder", "reclaim_not_recorded")


def _atomic_puts(table):
    """moto 5.x checks a ConditionExpression and writes the item without a lock, so two threads can
    both pass the same condition and one update is lost (CI 2026-12-18: 6 == 8 with no error).
    Real DynamoDB evaluates the condition and writes atomically per item: serialise put_item to
    model that, so this test checks OUR retry logic, not moto's thread safety. (spot_ladder writes
    only through put_item; a future update_item write would need the same wrapper.)"""
    lock = threading.Lock()
    real_put = table.put_item

    def put_item(**kw):
        with lock:
            return real_put(**kw)

    return mock.patch.object(table, "put_item", side_effect=put_item)


def test_threads_recording_different_stops_all_count(table):
    # 2026-12-18 CI flakes (3 == 4, then 6 == 8 with no thread error): moto's conditional put is
    # not atomic across threads (see _atomic_puts). A thread's error now fails the test too.
    errors = []

    def record(task_id):
        try:
            sl.record_reclaim(table, "f", "B", 256, 512, RATES, task_id=task_id)
        except Exception as e:  # noqa: BLE001 - surfaced by the assert below
            errors.append(e)

    ids = [f"t{i}" for i in range(8)]
    # a put fails only when another thread's put succeeded, so with N threads a thread loses at most
    # N-1 times: tries >= threads makes this deterministic, whatever the jitter
    assert len(ids) <= sl.CLIMB_TRIES
    ts = [threading.Thread(target=record, args=(i,)) for i in ids]
    with _atomic_puts(table):
        [t.start() for t in ts]
        [t.join() for t in ts]
    assert errors == []
    assert sl.get_state(table, "f", "B")["reclaims"] == 8


def test_backoff_grows_and_is_capped():
    with (
        mock.patch.object(sl, "_sleep") as slept,
        mock.patch.object(sl.random, "uniform", side_effect=lambda lo, hi: hi),
    ):
        for attempt in range(1, 10):
            sl._backoff(attempt)
    waits = [c.args[0] for c in slept.call_args_list]
    assert waits[0] == sl.CLIMB_BACKOFF_BASE_S * 2
    assert waits == sorted(waits)
    assert max(waits) == sl.CLIMB_BACKOFF_CAP_S


def test_a_row_without_reclaims_is_updated_not_retried_forever():
    from unittest import mock

    from src.utils import spot_ladder as sl

    table = mock.Mock()
    assert sl._put_if_unchanged(
        table,
        "fam",
        "bk",
        {
            "rung": 1,
            "base_cpu": 1024,
            "base_mem": 2048,
            "reclaims": 1,
            "recent_tasks": [],
        },
        {"reclaims": 0},
    )
    kw = table.put_item.call_args.kwargs
    assert "attribute_not_exists(reclaims)" in kw["ConditionExpression"]
    assert kw["ExpressionAttributeValues"][":zero"] == 0


def test_a_contended_reclaim_is_reported_as_info_not_an_alert(table):
    real = sl._put_if_unchanged
    lost = []

    def put(*a, **k):
        if not lost:
            lost.append(1)
            return False
        return real(*a, **k)

    with (
        mock.patch.object(sl, "_put_if_unchanged", side_effect=put),
        mock.patch.object(sl, "_sleep"),
        mock.patch.object(sl, "observe") as obs,
        mock.patch.object(sl, "observe_error") as err,
    ):
        sl.record_reclaim(table, "f", "C", 256, 512, RATES, task_id="c1")
    assert obs.call_args.args[:2] == ("spot_ladder", "reclaim_contended")
    assert obs.call_args.kwargs["tries"] == 2
    err.assert_not_called()

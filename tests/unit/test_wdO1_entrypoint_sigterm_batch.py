"""Group O1: SIGTERM emergency stop deadline, lock release without the guard, fail-closed batch
config, and the empty scoped Phase 1 download."""

import os
import threading
import time
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import ecs_entrypoint as ee  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_state():
    yield
    ee._sigterm_running.clear()
    ee._released_locks.clear()
    ee._lock_token.clear()
    ee._lock_lost_alerted.clear()


# --- 1. the first emergency sync is bounded too ----------------------------------------------


def test_a_hung_first_sync_is_abandoned_at_the_deadline(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(ee, "_final_sync", lambda _s: release.wait(5))
    monkeypatch.setattr(ee, "EMERGENCY_SYNC_BUDGET_S", 0.2)
    seen = []
    monkeypatch.setattr(ee, "observe_error", lambda *a, **k: seen.append(k))
    t0 = time.monotonic()
    try:
        assert ee._emergency_sync() is False
    finally:
        release.set()
    assert time.monotonic() - t0 < 2
    assert seen and seen[0]["err"] == "deadline" and seen[0]["attempt"] == 1


def test_cleanup_and_alert_run_after_a_hung_sync(monkeypatch):
    """Lock removal, NAT release and the alert happen whatever the sync did."""
    order = []
    monkeypatch.setattr(ee, "_stop_child", lambda: None)
    monkeypatch.setattr(ee, "_emergency_sync", lambda *a: order.append("sync") or False)
    monkeypatch.setattr(
        ee, "_remove_lock", lambda s, bounded_s=None: order.append("lock")
    )
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: order.append("nat"))
    monkeypatch.setattr(ee, "_requeue_interrupted_resume", lambda: None)
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", False))
    monkeypatch.setattr(
        ee,
        "_alert_stop_in_task",
        lambda synced, n, lock_kept=False: order.append(("alert", synced)),
    )
    with pytest.raises(SystemExit) as stop:
        ee._handle_sigterm(15, None)
    assert stop.value.code == 143
    assert order == ["sync", "lock", "nat", ("alert", False)]


def test_the_flag_stays_set_through_exit_even_if_the_stop_raises(monkeypatch):
    monkeypatch.setattr(ee, "_emergency_stop", mock.Mock(side_effect=RuntimeError("x")))
    seen = []
    monkeypatch.setattr(ee, "observe_error", lambda *a, **k: seen.append(a))
    with pytest.raises(SystemExit) as stop:
        ee._handle_sigterm(15, None)
    assert stop.value.code == 143
    assert ee._sigterm_running.is_set()
    assert seen[0][1] == "emergency_stop_failed"


# --- 2. the SIGTERM lock release does not wait on a refresh in flight -------------------------


def test_remove_lock_does_not_block_while_a_refresh_holds_the_guard(monkeypatch):
    monkeypatch.setattr(ee, "_lock_owned", True)
    monkeypatch.setattr(ee, "LOCK_GUARD_WAIT_S", 0.1)
    key = ee._lock_key("phase3_enrich_data.py")
    assert key
    ee._lock_token[key] = "tok"
    in_flight = threading.Event()
    let_go = threading.Event()
    table = mock.MagicMock()

    def slow_update(**_k):
        in_flight.set()
        let_go.wait(5)

    table.update_item.side_effect = slow_update
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    refresher = threading.Thread(
        target=ee._refresh_lock, args=("phase3_enrich_data.py",), daemon=True
    )
    refresher.start()
    assert in_flight.wait(2)
    warned = []
    monkeypatch.setattr(ee, "observe_warn_counted", lambda *a, **k: warned.append(k))
    t0 = time.monotonic()
    try:
        ee._remove_lock("phase3_enrich_data.py")
    finally:
        let_go.set()
        refresher.join(2)
    assert time.monotonic() - t0 < 2
    table.delete_item.assert_called_once()
    assert table.delete_item.call_args.kwargs["ExpressionAttributeValues"] == {
        ":tok": "tok"
    }
    assert warned and warned[0]["lock"] == key


def test_the_delete_runs_outside_the_guard(monkeypatch):
    monkeypatch.setattr(ee, "_lock_owned", True)
    key = ee._lock_key("phase3_enrich_data.py")
    ee._lock_token[key] = "tok"  # a delete is always conditional on a token
    held = []
    table = mock.MagicMock()

    def delete(**_k):
        # another thread can take the guard while the delete is in flight
        got = []
        t = threading.Thread(
            target=lambda: got.append(ee._lock_guard.acquire(timeout=1))
            or ee._lock_guard.release()
        )
        t.start()
        t.join(2)
        held.extend(got)

    table.delete_item.side_effect = delete
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    ee._remove_lock("phase3_enrich_data.py")
    assert key in ee._released_locks and held == [True]


def test_a_refresh_that_races_a_release_is_not_reported_lost(monkeypatch):
    key = ee._lock_key("phase3_enrich_data.py")
    ee._lock_token[key] = "tok"
    table = mock.MagicMock()

    def update(**_k):
        ee._released_locks.add(key)  # released while the refresh was in flight
        raise RuntimeError("ConditionalCheckFailedException")

    table.update_item.side_effect = update
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setattr("src.utils.record_lock.condition_failed", lambda e: True)
    seen = []
    monkeypatch.setattr(ee, "observe_error", lambda *a, **k: seen.append(a))
    ee._refresh_lock("phase3_enrich_data.py")
    assert seen == [] and key not in ee._lock_lost_alerted


# --- 3. fail closed on an unreadable batch config ---------------------------------------------


def test_unreadable_config_holds_the_book_instead_of_running_in_process(monkeypatch):
    seen, failed = [], []
    monkeypatch.setattr(ee, "observe_error", lambda *a, **k: seen.append((a, k)))
    monkeypatch.setattr(
        ee,
        "_should_use_batch_mode",
        mock.Mock(side_effect=ee.BatchConfigUnreadable(OSError("x"))),
    )
    monkeypatch.setattr(
        ee,
        "_fail_run",
        lambda *a: failed.append(a) or (_ for _ in ()).throw(SystemExit(a[2])),
    )
    with pytest.raises(SystemExit) as stop:
        ee._use_batch_or_hold("phase2_extract.py", "phase2_extract")
    from src.utils import stop_cause

    assert stop.value.code == stop_cause.EXIT_CONFIG
    assert seen[0][0] == ("batch", "config_unreadable") and seen[0][1]["note"]
    assert failed[0][2] == stop_cause.EXIT_CONFIG


def test_unreadable_config_in_the_guard_stops_the_sync_and_holds(monkeypatch):
    monkeypatch.setattr(
        ee,
        "_resolve_ecs_batch_args",
        mock.Mock(side_effect=ee.BatchConfigUnreadable(OSError())),
    )
    monkeypatch.setattr(ee, "observe_error", lambda *a, **k: None)
    monkeypatch.setattr(ee, "_fail_run", mock.Mock(side_effect=SystemExit(84)))
    sync = mock.Mock()
    with pytest.raises(SystemExit):
        ee._resolve_batch_args_or_hold("phase2_extract.py", ["--batch"], "p", sync)
    sync.stop.assert_called_once()


def test_the_config_stop_is_a_held_cause():
    from src.utils import pending_queue, stop_cause

    assert (
        stop_cause.cause_for_exit(stop_cause.EXIT_CONFIG) in pending_queue.MANUAL_RESUME
    )


def test_routing_override_is_alerted(monkeypatch):
    monkeypatch.setenv("ECS_TASK_ID", "t")
    monkeypatch.setattr(ee, "_batch_explicitly_disabled", lambda s: False)
    monkeypatch.setattr(ee, "run_submit_only", lambda *a, **k: None)
    seen = []
    monkeypatch.setattr(ee, "observe_warn", lambda *a, **k: seen.append((a, k)))
    ee._resolve_ecs_batch_args(
        "phase2_extract.py", ["--batch"], "phase2_extract", mock.Mock()
    )
    assert seen[0][0] == ("batch", "routing_overridden") and seen[0][1]["note"]


# --- empty scoped Phase 1 download --------------------------------------------------------


def test_an_empty_scoped_phase1_download_alerts_and_frees_the_lock(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "Utah")
    monkeypatch.setattr(ee, "s3_sync_down", lambda *a, **k: 0)
    monkeypatch.setattr(ee, "_find_book_prefix_case_insensitive", lambda b: None)
    seen, freed = [], []
    monkeypatch.setattr(ee, "observe_error", lambda *a, **k: seen.append((a, k)))
    monkeypatch.setattr(
        ee, "_remove_lock", lambda s, bounded_s=None: freed.append("lock")
    )
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: freed.append("nat"))
    monkeypatch.setattr(ee, "_current_phase_script", "phase1_parse_book.py")
    with pytest.raises(SystemExit) as stop:
        ee._download_inputs("phase1_parse_book.py")
    assert stop.value.code == 1
    assert seen[0][0] == ("phase1", "scoped_download_empty")
    assert freed == ["lock", "nat"]

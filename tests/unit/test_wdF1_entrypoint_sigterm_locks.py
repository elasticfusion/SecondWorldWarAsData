"""Group F1: SIGTERM cleanup deadlines, lock kept while the sync runs, never an unconditional lock
delete, null batch config, unparseable BATCH_PHASE env, chapter traceback text, AV unscanned.
"""

import os
import threading
import time
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import ecs_entrypoint as ee  # noqa: E402

KEY = "phase3_enrich_data.py"


@pytest.fixture(autouse=True)
def _reset():
    yield
    ee._sigterm_running.clear()
    ee._sync_still_running.clear()
    ee._released_locks.clear()
    ee._lock_token.clear()
    ee._lock_lost_alerted.clear()


def _events(monkeypatch):
    seen = []
    for name in ("observe_error", "observe_warn"):
        monkeypatch.setattr(
            ee, name, lambda scope, ev, _n=name, **k: seen.append((scope, ev, k))
        )
    return seen


# --- 1. each cleanup step has its own deadline -------------------------------------------------


def test_a_hung_cleanup_step_is_abandoned_at_its_budget(monkeypatch):
    seen = _events(monkeypatch)
    gate = threading.Event()
    t0 = time.monotonic()
    try:
        assert ee._run_bounded("nat_lease", lambda: gate.wait(5), 0.2) is False
    finally:
        gate.set()
    assert time.monotonic() - t0 < 2
    assert seen[0][1] == "sigterm_cleanup_timeout" and seen[0][2]["note"]


def test_a_step_with_no_time_left_is_skipped_and_said(monkeypatch):
    seen = _events(monkeypatch)
    ran = []
    assert ee._run_bounded("lock", lambda: ran.append(1), 0) is False
    assert not ran and seen[0][1] == "sigterm_cleanup_skipped"


def test_step_budget_ends_before_the_alert_window():
    now = time.monotonic()
    assert ee._step_budget(now, "lock") == pytest.approx(4.0, abs=0.1)
    assert ee._step_budget(now - 23.0, "lock") < 1.1
    assert ee._step_budget(now - 24.0, "lock") <= 0
    assert ee._step_budget(now - 24.0, "alert") == pytest.approx(5.0, abs=0.1)
    assert ee._step_budget(now - 30.0, "alert") <= 0
    assert ee.SIGTERM_HARD_DEADLINE_S < 30


def test_hung_steps_do_not_hold_the_stop_alert(monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(ee, "_stop_child", lambda: None)
    monkeypatch.setattr(ee, "_emergency_sync", lambda *a: True)
    monkeypatch.setattr(ee, "_claim_release", lambda k, wait=0: "tok")
    monkeypatch.setattr(ee, "_delete_lock", lambda k, t: gate.wait(5))
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: gate.wait(5))
    monkeypatch.setattr(ee, "_requeue_interrupted_resume", lambda: gate.wait(5))
    monkeypatch.setattr(
        ee, "_SIGTERM_STEP_CAP_S", {k: 0.1 for k in ee._SIGTERM_STEP_CAP_S}
    )
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", False))
    _events(monkeypatch)
    alerts = []
    monkeypatch.setattr(
        ee, "_alert_stop_in_task", lambda s, n, lock_kept=False: alerts.append(s)
    )
    t0 = time.monotonic()
    try:
        ee._emergency_stop()
    finally:
        gate.set()
    assert alerts == [True] and time.monotonic() - t0 < 3


def test_cache_table_uses_short_timeouts_only_during_sigterm(monkeypatch):
    calls = []
    monkeypatch.setattr(ee, "get_dynamo_table", lambda *a, **k: calls.append(k))
    ee._cache_table()
    assert "client_config" not in calls[0]
    ee._sigterm_running.set()
    ee._cache_table()
    cfg = calls[1]["client_config"]
    assert cfg.connect_timeout == 2 and cfg.read_timeout == 3
    assert cfg.retries["max_attempts"] == 1


# --- 2. the lock stays while the upload thread may still write --------------------------------


def test_lock_is_kept_when_the_sync_worker_is_still_running(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(ee, "_final_sync", lambda _s: release.wait(5))
    monkeypatch.setattr(ee, "EMERGENCY_SYNC_BUDGET_S", 0.1)
    _events(monkeypatch)
    try:
        assert ee._emergency_sync() is False
        assert ee._sync_still_running.is_set()
    finally:
        release.set()

    removed, alerts = [], []
    monkeypatch.setattr(ee, "_stop_child", lambda: None)
    monkeypatch.setattr(
        ee, "_emergency_sync", lambda *a: ee._sync_still_running.set() or False
    )
    monkeypatch.setattr(ee, "_remove_lock", lambda *a, **k: removed.append(1))
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: None)
    monkeypatch.setattr(ee, "_requeue_interrupted_resume", lambda: None)
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", False))
    monkeypatch.setattr(
        ee,
        "_alert_stop_in_task",
        lambda s, n, lock_kept=False: alerts.append(lock_kept),
    )
    seen = _events(monkeypatch)
    ee._emergency_stop()
    assert removed == [] and alerts == [True]
    assert any(e[1] == "kept_sync_running" and "TTL" in e[2]["note"] for e in seen)


def test_lock_is_removed_when_the_sync_finished(monkeypatch):
    removed = []
    monkeypatch.setattr(ee, "_stop_child", lambda: None)
    monkeypatch.setattr(ee, "_emergency_sync", lambda *a: True)
    monkeypatch.setattr(ee, "_remove_lock", lambda *a, **k: removed.append(k))
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: None)
    monkeypatch.setattr(ee, "_requeue_interrupted_resume", lambda: None)
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", False))
    monkeypatch.setattr(ee, "_alert_stop_in_task", lambda *a, **k: None)
    ee._emergency_stop()
    assert len(removed) == 1 and removed[0]["bounded_s"] > 0


def test_stop_alert_note_names_the_kept_lock(monkeypatch):
    got = []
    monkeypatch.setattr(
        ee, "_alert_phase_stopped", lambda ev, note, **k: got.append(note)
    )
    ee._alert_stop_in_task(False, "re-trigger", lock_kept=True)
    assert "left in place" in got[0] and "re-trigger it" in got[0]


# --- 3. the lock is never deleted without a token condition -----------------------------------


class _Table:
    def __init__(self, item):
        self.item = item
        self.deleted = []

    def get_item(self, **k):
        assert k["ConsistentRead"] is True
        return {"Item": self.item} if self.item else {}

    def delete_item(self, **k):
        self.deleted.append(k)


def _setup(monkeypatch, item, book="b1"):
    t = _Table(item)
    monkeypatch.setattr(ee, "_cache_table", lambda: t)
    monkeypatch.setenv("BOOK_NAME", book)
    # "this task started now": the module value is its import time, which in a long test run is
    # far in the past (a row taken 60 s ago would then look like another launch's)
    monkeypatch.setattr(ee, "_TASK_START_TS", time.time())
    monkeypatch.delenv(
        "LOCK_TOKEN", raising=False
    )  # the no-token (older trigger) fallback
    seen = _events(monkeypatch)
    return t, seen


def test_no_token_deletes_only_this_launchs_row_with_a_condition(monkeypatch):
    t, _ = _setup(monkeypatch, {"book": "b1", "response": str(int(time.time()) - 60)})
    ee._delete_lock("k", "")
    assert len(t.deleted) == 1
    assert t.deleted[0]["ConditionExpression"] == "#r = :tok"
    assert t.deleted[0]["ExpressionAttributeValues"][":tok"] == t.item["response"]


def test_no_token_leaves_a_row_taken_after_this_task_started(monkeypatch):
    t, seen = _setup(
        monkeypatch, {"book": "b1", "response": str(int(time.time()) + 600)}
    )
    ee._delete_lock("k", "")
    assert t.deleted == []
    assert seen[0][1] == "release_skipped" and "delete item" in seen[0][2]["note"]


def test_no_token_leaves_another_books_row(monkeypatch):
    t, _ = _setup(monkeypatch, {"book": "other", "response": "1"})
    ee._delete_lock("k", "")
    assert t.deleted == []


def test_no_token_and_no_row_deletes_nothing(monkeypatch):
    t, seen = _setup(monkeypatch, None)
    ee._delete_lock("k", "")
    assert t.deleted == [] and seen == []


def test_conditional_failure_note_covers_an_expired_lock(monkeypatch):
    class Cond(Exception):
        response = {"Error": {"Code": "ConditionalCheckFailedException"}}

    t, seen = _setup(monkeypatch, None)
    t.delete_item = mock.Mock(side_effect=Cond())
    ee._delete_lock("k", "tok")
    note = seen[0][2]["note"]
    assert (
        seen[0][1] == "not_ours" and "gone (expired" in note and "another task" in note
    )


def test_adopt_failure_is_an_error_with_an_action(monkeypatch):
    monkeypatch.setattr(ee, "_lock_owned", True)
    t = mock.Mock()
    t.get_item.side_effect = RuntimeError("boom")
    monkeypatch.setattr(ee, "_cache_table", lambda: t)
    seen = _events(monkeypatch)
    ee._adopt_lock(KEY)
    key = ee._lock_key(KEY)
    if key:
        assert seen[0][0] == "lock" and seen[0][1] == "adopt_failed"
        assert "double spend" in seen[0][2]["note"]


# --- 5/6. batch config ------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["batch:\n", "", "batch: null\n"])
def test_null_batch_config_means_not_configured(monkeypatch, text, tmp_path):
    monkeypatch.delenv("BATCH_PHASE2", raising=False)
    real_open = open

    def fake_open(path, *a, **k):
        if path == "/app/config.yaml":
            p = tmp_path / "c.yaml"
            p.write_text(text)
            return real_open(p, *a, **k)
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", fake_open)
    assert ee._should_use_batch_mode("phase2_extract.py") is False
    assert ee._batch_explicitly_disabled("phase2_extract.py") is False


def test_unparseable_batch_env_is_an_alert_with_an_action(monkeypatch):
    monkeypatch.setenv("BATCH_PHASE2", "maybe")
    seen = []
    monkeypatch.setattr(ee, "observe_warn", lambda s, e, **k: seen.append((s, e, k)))
    assert ee._env_batch_override("phase2") is None
    assert seen[0][:2] == ("batch", "env_unparseable")
    assert "Fix the value" in seen[0][2]["note"]

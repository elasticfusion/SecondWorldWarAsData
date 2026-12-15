"""Group G1: the SIGTERM unwind never deletes a lock the handler kept or released, one hard
deadline for the SIGTERM steps, lock ownership by a token the trigger passes (LOCK_TOKEN), cleanup
failures that reach the stop alert, one DynamoDB table per SIGTERM step."""

import os
import threading
import time
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("ECS_CLUSTER", "test-wwii-pipeline")
os.environ.setdefault("CACHE_TABLE", "test-wwii-api-cache")
os.environ.setdefault("NOTIFICATION_TOPIC_ARN", "")
os.environ.setdefault("ENV_NAME", "test")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import lock_token  # noqa: E402

KEY = "phase3_enrich_data.py"


class _Cond(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class _Table:
    def __init__(self, item=None):
        self.item = item
        self.deleted = []

    def get_item(self, **_k):
        return {"Item": self.item} if self.item else {}

    def delete_item(self, **k):
        self.deleted.append(k)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv(lock_token.LOCK_TOKEN_ENV, raising=False)
    monkeypatch.setenv("BOOK_NAME", "b1")
    monkeypatch.setattr(ee, "_lock_owned", True)
    monkeypatch.setattr(ee, "_current_phase_script", KEY)
    ee._cleanup_problems.clear()
    ee._cleanup_notes.clear()
    yield
    ee._sigterm_running.clear()
    ee._sync_still_running.clear()
    ee._released_locks.clear()
    ee._lock_token.clear()
    ee._lock_lost_alerted.clear()
    ee._cleanup_problems.clear()
    ee._cleanup_notes.clear()


def _capture(monkeypatch):
    seen = []
    for name in ("observe_error", "observe_warn", "observe_warn_counted"):
        monkeypatch.setattr(
            ee, name, lambda scope, ev, _n=name, **k: seen.append((_n, scope, ev, k))
        )
    return seen


def _stub_stop(monkeypatch, *, sync_result):
    monkeypatch.setattr(ee, "_stop_child", lambda: None)
    monkeypatch.setattr(ee, "_emergency_sync", sync_result)
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: None)
    monkeypatch.setattr(ee, "_requeue_interrupted_resume", lambda: None)
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", False))
    monkeypatch.setattr(ee, "_alert_stop_in_task", lambda *a, **k: None)


# --- 1. the unwinding finally blocks must not delete what the handler decided -----------------


def test_unwind_after_a_kept_lock_deletes_nothing(monkeypatch):
    """_emergency_stop keeps the lock while the sync worker runs; the sys.exit(143) unwind then
    reaches run_phase's ``finally: _remove_lock`` - it must not delete the lock."""
    table = _Table({"response": "tok"})
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    ee._lock_token[ee._lock_key(KEY)] = "tok"
    _stub_stop(
        monkeypatch,
        sync_result=lambda *a: ee._sync_still_running.set() or False,
    )
    _capture(monkeypatch)
    with pytest.raises(SystemExit) as stop:
        ee._handle_sigterm(15, None)
    assert stop.value.code == 143
    ee._remove_lock(KEY)  # run_phase's finally
    ee._remove_lock(KEY)  # the Phase 3 finally
    assert table.deleted == []


def test_unwind_after_the_handlers_release_does_not_delete_again(monkeypatch):
    table = _Table({"response": "tok"})
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    ee._lock_token[ee._lock_key(KEY)] = "tok"
    _stub_stop(monkeypatch, sync_result=lambda *a: True)
    with pytest.raises(SystemExit):
        ee._handle_sigterm(15, None)
    assert len(table.deleted) == 1  # the handler's bounded release
    ee._released_locks.clear()  # even if the once-only mark were lost ...
    ee._remove_lock(KEY)  # ... the unbounded unwind call does nothing in SIGTERM
    assert len(table.deleted) == 1


def test_unbounded_release_still_works_outside_sigterm(monkeypatch):
    table = _Table({"response": "tok"})
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    ee._lock_token[ee._lock_key(KEY)] = "tok"
    ee._remove_lock(KEY)
    assert len(table.deleted) == 1


# --- 2. one hard deadline ----------------------------------------------------------------------


def test_the_guard_wait_counts_in_the_lock_budget(monkeypatch):
    """A refresh holding the guard must not let the lock step take guard wait + delete budget."""
    seen = _capture(monkeypatch)
    table = _Table({"response": "tok"})
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    ee._lock_token[ee._lock_key(KEY)] = "tok"
    held, release = threading.Event(), threading.Event()

    def hold():
        with ee._lock_guard:
            held.set()
            release.wait(5)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    held.wait(2)
    t0 = time.monotonic()
    try:
        ee._remove_lock(KEY, bounded_s=0.4)
    finally:
        release.set()
    assert time.monotonic() - t0 < 1.5
    events = [e[2] for e in seen]
    assert "guard_timeout" in events and "sigterm_cleanup_skipped" in events
    assert table.deleted == []  # no time was left for the delete
    assert "lock" in ee._cleanup_problems


def test_steps_with_no_time_left_are_skipped_and_named_in_the_alert(monkeypatch):
    seen = _capture(monkeypatch)
    ran = []
    monkeypatch.setattr(ee, "_mark_task", lambda **k: ran.append("marker") or True)
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", True))
    monkeypatch.setattr(
        ee, "_give_back_own_attempt", lambda **k: ran.append("give_back")
    )
    alerts = []
    monkeypatch.setattr(ee, "_alert_stop_in_task", lambda *a, **k: ran.append("alert"))
    ee._report_stop(time.monotonic() - 29.5, True, False)  # past the hard deadline
    assert ran == []
    skipped = {e[3]["step"] for e in seen if e[2] == "sigterm_cleanup_skipped"}
    assert skipped == {"marker", "alert", "give_back"}
    assert alerts == [] and ee._cleanup_problems == ["marker", "alert", "give_back"]


def test_a_hung_marker_does_not_hold_the_alert_or_give_back(monkeypatch):
    _capture(monkeypatch)
    gate = threading.Event()
    ran = []
    monkeypatch.setattr(ee, "_mark_task", lambda **k: gate.wait(5))
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", True))
    monkeypatch.setattr(
        ee, "_SIGTERM_STEP_CAP_S", {k: 0.2 for k in ee._SIGTERM_STEP_CAP_S}
    )
    monkeypatch.setattr(ee, "_alert_stop_in_task", lambda *a, **k: ran.append("alert"))
    monkeypatch.setattr(
        ee, "_give_back_own_attempt", lambda **k: ran.append("give_back")
    )
    t0 = time.monotonic()
    try:
        ee._report_stop(time.monotonic(), True, False)
    finally:
        gate.set()
    assert ran == ["alert", "give_back"] and time.monotonic() - t0 < 2


def test_a_marked_outside_stop_with_clean_cleanup_leaves_the_alert_to_the_trigger(
    monkeypatch,
):
    _capture(monkeypatch)
    ran = []
    monkeypatch.setattr(ee, "_mark_task", lambda **k: True)
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", True))
    monkeypatch.setattr(ee, "_alert_stop_in_task", lambda *a, **k: ran.append("alert"))
    monkeypatch.setattr(ee, "_give_back_own_attempt", lambda **k: None)
    ee._report_stop(time.monotonic(), True, False)
    assert ran == []


def test_a_failed_cleanup_step_forces_the_task_to_alert_itself(monkeypatch):
    _capture(monkeypatch)
    ran = []
    ee._cleanup_problems.append("nat_lease")
    monkeypatch.setattr(ee, "_mark_task", lambda **k: True)
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", True))
    monkeypatch.setattr(ee, "_alert_stop_in_task", lambda *a, **k: ran.append("alert"))
    monkeypatch.setattr(ee, "_give_back_own_attempt", lambda **k: None)
    ee._report_stop(time.monotonic(), True, False)
    assert ran == ["alert"]


def test_stop_alert_lists_unfinished_cleanup_and_stays_short(monkeypatch):
    got = []
    monkeypatch.setattr(
        ee, "_alert_phase_stopped", lambda ev, note, **k: got.append(note)
    )
    ee._cleanup_problems.extend(["nat_lease", "batch_requeue"])
    ee._alert_stop_in_task(False, "Re-trigger the phase for this book")
    assert "Not done: nat_lease, batch_requeue" in got[0]
    assert len(got[0]) <= 300


def test_budget_comment_numbers_fit_the_window():
    assert ee.SIGTERM_HARD_DEADLINE_S < 30
    assert (
        ee.EMERGENCY_SYNC_BUDGET_S < ee.SIGTERM_STEPS_END_S < ee.SIGTERM_HARD_DEADLINE_S
    )
    assert (
        set(ee._SIGTERM_STEP_CAP_S)
        == set(ee._SIGTERM_STEP_END_S)
        <= set(ee._STEP_ACTION)
    )


# --- 3. lock identity ------------------------------------------------------------------------


def test_token_has_time_and_a_random_nonce():
    a, b = lock_token.new_token(1000), lock_token.new_token(1000)
    assert a != b and a.startswith("1000:") and len(a.split(":")[1]) == 16
    assert lock_token.acquired_at(a) == 1000
    assert lock_token.acquired_at("1234") == 1234  # an older row: the bare time
    assert lock_token.acquired_at("") is None and lock_token.acquired_at("x:y") is None


def test_adopt_takes_only_the_row_with_the_launch_token(monkeypatch):
    monkeypatch.setenv("LOCK_TOKEN", "100:aa")
    table = _Table({"response": "100:aa", "book": "b1"})
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    seen = _capture(monkeypatch)
    ee._adopt_lock(KEY)
    assert ee._lock_token[ee._lock_key(KEY)] == "100:aa"
    assert not [e for e in seen if e[2] == "ownership_inferred"]


def test_adopt_refuses_a_foreign_row_when_the_launch_has_a_token(monkeypatch):
    monkeypatch.setenv("LOCK_TOKEN", "100:aa")
    table = _Table({"response": "50:zz", "book": "b1"})
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    seen = _capture(monkeypatch)
    ee._adopt_lock(KEY)
    assert ee._lock_key(KEY) not in ee._lock_token
    err = [e for e in seen if e[2] == "adopt_foreign"]
    assert err and err[0][0] == "observe_error" and err[0][3]["note"]


def test_adopt_without_a_launch_token_infers_and_says_so_once(monkeypatch):
    table = _Table({"response": "100", "book": "b1"})
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    seen = _capture(monkeypatch)
    ee._adopt_lock(KEY)
    assert ee._lock_token[ee._lock_key(KEY)] == "100"
    inferred = [e for e in seen if e[2] == "ownership_inferred"]
    assert len(inferred) == 1 and "LOCK_TOKEN" in inferred[0][3]["note"]


def test_release_with_a_launch_token_rejects_an_older_foreign_row(monkeypatch):
    """The time rule accepted ANY row taken before this task started: with a token only the row
    carrying it is this launch's."""
    monkeypatch.setenv("LOCK_TOKEN", "100:aa")
    monkeypatch.setattr(ee, "_TASK_START_TS", time.time())
    table = _Table({"response": "5:old", "book": "b1"})
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    seen = _capture(monkeypatch)
    ee._delete_lock("k", "")
    assert table.deleted == []
    assert [e for e in seen if e[2] == "release_skipped"]


def test_release_with_a_launch_token_deletes_its_row_conditionally(monkeypatch):
    monkeypatch.setenv("LOCK_TOKEN", "100:aa")
    table = _Table({"response": "100:aa", "book": "b1"})
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    _capture(monkeypatch)
    ee._delete_lock("k", "")
    assert table.deleted[0]["ExpressionAttributeValues"][":tok"] == "100:aa"
    assert table.deleted[0]["ConditionExpression"] == "#r = :tok"


def test_acquire_lock_writes_a_token_the_trigger_can_read(monkeypatch):
    table = mock.Mock()
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    assert ee._acquire_lock(KEY) is True
    tok = table.put_item.call_args.kwargs["Item"]["response"]
    assert lock_token.acquired_at(tok) is not None and ":" in tok


# --- 3b. the trigger -------------------------------------------------------------------------


@pytest.fixture()
def th():
    import lambda_handlers.trigger_handler as mod

    return mod


def test_trigger_writes_the_token_and_passes_it_to_the_task(th):
    dynamo = mock.Mock()
    ecs = mock.Mock()
    ecs.run_task.return_value = {"tasks": [{"taskArn": "t"}], "failures": []}
    with (
        mock.patch.object(th, "dynamo", dynamo),
        mock.patch.object(th, "ecs", ecs),
        mock.patch.object(th, "_notify_launch"),
        mock.patch.object(th, "_fire_nat_warmup"),
        mock.patch.object(th, "_launch_held", return_value=False),
        mock.patch.object(th, "_cancel_delayed_teardown"),
        mock.patch.object(th, "_launch_plan", return_value=None),
        mock.patch.object(th, "reset_review_status"),
    ):
        assert th._run_task(th.PHASE3_TASK_DEF, "manual", book_name="b1") is True
    row = dynamo.put_item.call_args.kwargs["Item"]
    env = {
        kv["name"]: kv["value"]
        for c in ecs.run_task.call_args.kwargs["overrides"]["containerOverrides"]
        for kv in c["environment"]
    }
    assert env["LOCK_TOKEN"] == row["response"]
    stamp, nonce = row["response"].split(":")
    assert stamp.isdigit() and len(nonce) == 16


def test_each_launch_gets_its_own_nonce(th):
    rows = []
    for _ in range(2):
        d = mock.Mock()
        with mock.patch.object(th, "dynamo", d):
            th._acquire_task_lock("td", "fam", "k", "b1", 1000)
        rows.append(d.put_item.call_args.kwargs["Item"]["response"])
    assert rows[0] != rows[1]


def test_lock_age_reads_new_and_old_rows_and_returns_the_raw_token(th):
    for raw in ("1000:abc", "1000"):
        d = mock.Mock()
        d.get_item.return_value = {"Item": {"response": raw}}
        with mock.patch.object(th, "dynamo", d):
            assert th._lock_age_seconds("k", 1500) == (500, raw)


def test_stale_reclaim_deletes_on_the_whole_token(th):
    d = mock.Mock()
    d.get_item.return_value = {"Item": {"response": "1000:abc"}}
    with mock.patch.object(th, "dynamo", d):
        age, observed = th._lock_age_seconds("k", 9000)
        assert th._reclaim_stale_lock("k", {"cache_key": "k"}, observed, age, 300)
    cond = d.delete_item.call_args.kwargs
    assert cond["ExpressionAttributeValues"] == {":observed": "1000:abc"}


def test_failed_launch_deletes_only_its_own_lock_row(th):
    d = mock.Mock()
    ecs = mock.Mock()
    ecs.run_task.side_effect = RuntimeError("no capacity")
    with (
        mock.patch.object(th, "dynamo", d),
        mock.patch.object(th, "ecs", ecs),
        mock.patch.object(th, "_launch_plan", return_value=None),
        pytest.raises(RuntimeError, match="no capacity"),
    ):
        th._launch_ecs_task(th.PHASE3_TASK_DEF, "t", "b1", None, "k", "f", "7:aa")
    kw = d.delete_item.call_args.kwargs
    assert kw["ExpressionAttributeValues"] == {":tok": "7:aa"}


def test_failed_launch_whose_lock_changed_still_raises_the_launch_error(th):
    d = mock.Mock()
    d.delete_item.side_effect = _Cond()
    ecs = mock.Mock()
    ecs.run_task.side_effect = RuntimeError("no capacity")
    with (
        mock.patch.object(th, "dynamo", d),
        mock.patch.object(th, "ecs", ecs),
        mock.patch.object(th, "_launch_plan", return_value=None),
        pytest.raises(RuntimeError, match="no capacity"),
    ):
        th._launch_ecs_task(th.PHASE3_TASK_DEF, "t", "b1", None, "k", "f", "7:aa")


def test_the_scan_task_gets_no_lock_token(th):
    ecs = mock.Mock()
    ecs.run_task.return_value = {"tasks": [{"taskArn": "t"}], "failures": []}
    with (
        mock.patch.object(th, "dynamo", mock.Mock()),
        mock.patch.object(th, "ecs", ecs),
        mock.patch.object(th, "_notify_launch"),
        mock.patch.object(th, "_launch_plan", return_value=None),
    ):
        th._launch_ecs_task(th.AV_SCAN_TASK_DEF, "t", "", None, "k", "f", "7:aa")
    over = ecs.run_task.call_args.kwargs["overrides"]
    assert "LOCK_TOKEN" not in str(over)


# --- 4. cleanup failures are observed, not swallowed -------------------------------------------


def test_nat_release_failure_in_sigterm_is_named_and_does_not_publish(monkeypatch):
    seen = []
    monkeypatch.setattr(
        ee, "observe_error", lambda scope, ev, **k: seen.append((scope, ev, k))
    )
    monkeypatch.setenv("ECS_TASK_ID", "t1")
    ee._sigterm_running.set()
    with mock.patch("src.utils.nat_lease.release_lease", side_effect=OSError("x")):
        ee._release_nat_lease()
    assert seen[0][1] == "lease_release_failed" and seen[0][2]["escalate"] is False
    assert seen[0][2]["note"] and ee._cleanup_problems == ["nat_lease"]


def test_nat_release_failure_outside_sigterm_escalates(monkeypatch):
    seen = []
    monkeypatch.setattr(
        ee, "observe_error", lambda scope, ev, **k: seen.append((scope, ev, k))
    )
    monkeypatch.setenv("ECS_TASK_ID", "t1")
    with mock.patch("src.utils.nat_lease.release_lease", side_effect=OSError("x")):
        ee._release_nat_lease()
    assert seen[0][2]["escalate"] is True and ee._cleanup_problems == []


def test_requeue_failure_in_sigterm_is_named(monkeypatch):
    seen = []
    monkeypatch.setattr(
        ee, "observe_error", lambda scope, ev, **k: seen.append((scope, ev, k))
    )
    monkeypatch.setattr(ee, "_current_resume_batch", "batch1")
    ee._sigterm_running.set()
    with (
        mock.patch("src.utils.job_queue.live_batch_for", side_effect=OSError("x")),
        mock.patch("src.utils.job_queue.update_job_status", side_effect=OSError("x")),
    ):
        ee._requeue_interrupted_resume()
    assert [e[1] for e in seen] == ["requeue_failed"]
    assert seen[0][2]["escalate"] is False and ee._cleanup_problems == ["batch_requeue"]


def test_requeue_success_in_sigterm_goes_into_the_stop_alert(monkeypatch):
    seen = []
    monkeypatch.setattr(
        ee, "observe_error", lambda scope, ev, **k: seen.append((scope, ev, k))
    )
    monkeypatch.setattr(ee, "observe_warn", lambda *a, **k: None)
    monkeypatch.setattr(ee, "_current_resume_batch", "batch1")
    ee._sigterm_running.set()
    with (
        mock.patch("src.utils.job_queue.live_batch_for", return_value=None),
        mock.patch("src.utils.job_queue._get_table"),
        mock.patch("src.utils.job_queue.update_job_status") as upd,
    ):
        ee._requeue_interrupted_resume()
    upd.assert_called_once_with("batch1", "ready")
    assert seen[0][1] == "resume_interrupted" and seen[0][2]["escalate"] is False
    assert ee._cleanup_notes and "handed back" in ee._cleanup_notes[0]
    got = []
    monkeypatch.setattr(
        ee, "_alert_phase_stopped", lambda ev, note, **k: got.append(note)
    )
    ee._alert_stop_in_task(True, "next")
    assert "handed back" in got[0]


# --- 5. one table per step ---------------------------------------------------------------------


def test_a_sigterm_step_builds_one_table_and_reuses_it(monkeypatch):
    built = []
    monkeypatch.setattr(
        ee, "get_dynamo_table", lambda *a, **k: built.append(k) or object()
    )
    ee._sigterm_running.set()
    got = []
    _capture(monkeypatch)
    assert ee._run_bounded(
        "give_back", lambda: got.extend([ee._cache_table(), ee._cache_table()]), 2
    )
    assert len(built) == 1 and got[0] is got[1]
    # a later step starts from its own table
    ee._run_bounded("marker", lambda: ee._cache_table(), 2)
    assert len(built) == 2


def test_outside_a_step_every_call_builds_its_own_table(monkeypatch):
    built = []
    monkeypatch.setattr(
        ee, "get_dynamo_table", lambda *a, **k: built.append(k) or object()
    )
    ee._cache_table()
    ee._cache_table()
    assert len(built) == 2


def test_one_start_time_constant():
    assert not hasattr(ee, "_TASK_STARTED_WALL") and ee._TASK_START_TS > 0

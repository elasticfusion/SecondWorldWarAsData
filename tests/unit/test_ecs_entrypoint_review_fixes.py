"""ecs_entrypoint.py review fixes (2026-12-02): the lock lifecycle, the SIGTERM child stop, the
wrapper crash path, BOOK_NAME validation, the shared walk/helpers that replaced C-complexity
blocks, and the failures that used to be silent. Each test pins one behaviour."""

import json
import os
import sys
from unittest import mock

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("S3_BUCKET", "test-bucket")  # read at import
import ecs_entrypoint as ee  # noqa: E402


@pytest.fixture(autouse=True)
def _sigterm_flag_reset():
    """The SIGTERM handler leaves its running flag set (the process exits); a test must not."""
    yield
    ee._sigterm_running.clear()


P3 = "phase3_enrich_data.py"


def _cond_fail(op="UpdateItem"):
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, op)


@pytest.fixture
def lock(monkeypatch):
    table = mock.MagicMock()
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    monkeypatch.setattr(ee, "_lock_key", lambda s: "lock#dev-wwii-phase3-enrich")
    monkeypatch.setattr(ee, "_lock_token", {})
    monkeypatch.setattr(ee, "_released_locks", set())
    monkeypatch.setattr(ee, "_lock_lost_alerted", set())
    monkeypatch.setattr(ee, "_lock_owned", True)
    return table


# --- the phase lock ---------------------------------------------------------------------------


def test_an_acquired_lock_is_refreshed_and_freed_by_its_token(lock):
    assert ee._acquire_lock(P3) is True
    token = lock.put_item.call_args.kwargs["Item"]["response"]
    ee._refresh_lock(P3)
    kw = lock.update_item.call_args.kwargs
    assert kw["ConditionExpression"] == "#r = :tok"
    assert kw["ExpressionAttributeValues"][":tok"] == token
    ee._remove_lock(P3)
    kw = lock.delete_item.call_args.kwargs
    assert kw["ExpressionAttributeValues"] == {":tok": token}


def test_a_dynamodb_error_is_not_an_acquired_lock(lock):
    lock.put_item.side_effect = RuntimeError("throttled")
    with mock.patch.object(ee, "observe_warn_counted") as warn:  # a waiter polls it
        assert ee._acquire_lock(P3) is False  # it used to "proceed anyway"
    assert warn.call_args.args[:2] == ("lock", "acquire_failed")


def test_a_held_lock_is_not_acquired_and_says_nothing_alarming(lock):
    lock.put_item.side_effect = _cond_fail("PutItem")
    with mock.patch.object(ee, "observe_warn") as warn:
        assert ee._acquire_lock(P3) is False
    warn.assert_not_called()


def test_a_lost_lock_is_alerted_once_never_extended_and_never_deleted(lock):
    ee._lock_token["lock#dev-wwii-phase3-enrich"] = "123"
    lock.update_item.side_effect = _cond_fail()
    with mock.patch.object(ee, "observe_error") as alert:
        ee._refresh_lock(P3)
        ee._refresh_lock(P3)
    assert alert.call_count == 1 and alert.call_args.args[:2] == ("lock", "lost")
    assert lock.update_item.call_count == 1
    ee._remove_lock(P3)  # another task may hold it now: it is never deleted
    lock.delete_item.assert_not_called()


def test_a_lock_another_task_holds_now_is_left_in_place(lock):
    ee._lock_token["lock#dev-wwii-phase3-enrich"] = "123"
    lock.delete_item.side_effect = _cond_fail("DeleteItem")
    ee._remove_lock(P3)  # no raise, no retry loop
    assert "lock#dev-wwii-phase3-enrich" in ee._released_locks


def test_the_trigger_lock_is_adopted_by_its_token(lock):
    lock.get_item.return_value = {"Item": {"response": "1700000000"}}
    ee._adopt_lock(P3)
    assert ee._lock_token == {"lock#dev-wwii-phase3-enrich": "1700000000"}


def test_one_lock_key_rule_for_trigger_task_and_phase3(monkeypatch):
    from src.utils import phase_lock

    monkeypatch.setenv("ENV_NAME", "dev")
    assert phase_lock.lock_key("phase3-enrich", "BookA", False) == (
        "lock#dev-wwii-phase3-enrich"
    )
    assert phase_lock.lock_key("phase3-enrich", "BookA", True) == (
        "lock#dev-wwii-phase3-enrich#BookA"
    )
    assert phase_lock.lock_key_for_family("dev-wwii-phase3-enrich", "", True) == (
        "lock#dev-wwii-phase3-enrich"
    )
    assert phase_lock.lock_key("", "BookA") == ""


def test_the_phase3_status_never_creates_a_lock_row(monkeypatch):
    import phase3_enrich_data as p3

    monkeypatch.setenv("ECS_CONTAINER_METADATA_URI", "x")
    table = mock.MagicMock()
    table.update_item.side_effect = _cond_fail()
    with mock.patch("src.utils.aws_clients.get_dynamo_table", return_value=table):
        p3._update_lock_status("step 1/6")  # not held: no raise, no row
    assert (
        table.update_item.call_args.kwargs["ConditionExpression"]
        == "attribute_exists(cache_key)"
    )


# --- SIGTERM, the child process, the crash path -------------------------------------------


def test_the_phase_process_is_stopped_before_the_emergency_sync(monkeypatch):
    order = []
    import threading

    proc = mock.MagicMock()
    exited = threading.Event()
    proc.terminate.side_effect = lambda: order.append("child_stopped") or exited.set()
    monkeypatch.setitem(ee._child, "p", proc)
    monkeypatch.setitem(ee._child, "exited", exited)
    monkeypatch.setattr(ee, "_emergency_sync", lambda *a: order.append("sync") or True)
    monkeypatch.setattr(
        ee, "_remove_lock", lambda s, bounded_s=None: order.append("lock")
    )
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: None)
    monkeypatch.setattr(ee, "_requeue_interrupted_resume", lambda: None)
    monkeypatch.setattr(ee, "_sigterm_next_step", lambda: ("x", True))
    monkeypatch.setattr(ee, "_mark_task", lambda **k: True)
    monkeypatch.setattr(ee, "_give_back_own_attempt", lambda **k: None)
    with pytest.raises(SystemExit) as stop:
        ee._handle_sigterm(15, None)
    assert stop.value.code == 143
    assert order == ["child_stopped", "sync", "lock"]
    assert ee._sigterm_running.is_set()  # stays set until the process exits


def test_a_second_sigterm_does_not_start_a_second_stop(monkeypatch):
    monkeypatch.setattr(ee, "_emergency_stop", mock.Mock(side_effect=AssertionError))
    ee._sigterm_running.set()
    try:
        ee._handle_sigterm(15, None)  # returns: no second sync, no exit
    finally:
        ee._sigterm_running.clear()


def test_a_child_that_ignores_sigterm_is_killed(monkeypatch):
    import threading

    proc = mock.MagicMock()
    monkeypatch.setitem(ee._child, "p", proc)
    monkeypatch.setitem(ee._child, "exited", threading.Event())  # never exits by itself
    monkeypatch.setattr(ee, "CHILD_STOP_WAIT_S", 0.05)
    ee._stop_child()
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()


def test_a_real_child_is_stopped_by_sigterm_without_a_kill(tmp_path, monkeypatch):
    """The handler runs ON the main thread while it waits for the child: the child must still be
    seen to exit on SIGTERM (it used to be always SIGKILLed after the full wait)."""
    import signal
    import threading
    import time

    monkeypatch.setattr(ee, "_APP_DIR", str(tmp_path))
    stopped = {}

    def handler(_s, _f):
        started = time.monotonic()
        with mock.patch.object(ee.logger, "error") as err:
            ee._stop_child()
        stopped.update(took=time.monotonic() - started, killed=err.called)

    old = signal.signal(signal.SIGUSR1, handler)
    try:
        threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGUSR1)).start()
        result = ee._run_child(
            [sys.executable, "-c", "import time; time.sleep(30)"], env=dict(os.environ)
        )
    finally:
        signal.signal(signal.SIGUSR1, old)
    assert result.returncode == -signal.SIGTERM
    assert stopped["took"] < 3 and stopped["killed"] is False
    assert "p" not in ee._child


def test_a_wrapper_crash_frees_the_lock_and_names_a_held_record(monkeypatch):
    freed, alerts = [], []
    monkeypatch.setattr(ee, "_remove_lock", lambda s: freed.append(s))
    monkeypatch.setattr(ee, "_alert_phase_stopped", lambda e, n, **k: alerts.append(n))
    monkeypatch.setattr(
        ee, "run_phase", mock.Mock(side_effect=ee.RecordLockTimeout("held"))
    )
    with pytest.raises(ee.RecordLockTimeout):
        ee._dispatch(["x", P3])
    assert freed and "record lock" in alerts[0]


def test_an_unsafe_book_name_stops_the_task(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "../etc")
    with (
        mock.patch.object(ee, "observe_error") as alert,
        pytest.raises(SystemExit) as stop,
    ):
        ee._refuse_unsafe_book_name()
    assert stop.value.code == 2 and alert.call_args.args[1] == "unsafe_book_name"
    monkeypatch.setenv("BOOK_NAME", "USA-E-XChannel")
    ee._refuse_unsafe_book_name()  # a safe slug goes on


def test_submit_only_refuses_a_phase_without_batch_rounds(monkeypatch):
    monkeypatch.setattr(ee, "_remove_lock", lambda s: None)
    with (
        mock.patch.object(ee, "observe_error") as alert,
        pytest.raises(SystemExit) as stop,
    ):
        ee.run_submit_only("phase1_parse.py", [])
    assert stop.value.code == 2
    assert alert.call_args.args[1] == "submit_only_unsupported"


# --- shared walks and helpers ----------------------------------------------------------------


def test_the_sync_walk_skips_symlinks_sidecars_temps_and_excludes(tmp_path):
    (tmp_path / "a.json").write_text("{}")
    (tmp_path / "a.json.lock").write_text("")
    (tmp_path / "x.tmp").write_text("")
    (tmp_path / "b-parsed.json").write_text("{}")
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / "img.jpg").write_text("")
    (tmp_path / "link.json").symlink_to(tmp_path / "a.json")
    got = sorted(
        k
        for _f, k in ee._sync_candidates(
            tmp_path, "output/x", ["-parsed.json", "files"]
        )
    )
    assert got == ["output/x/a.json"]


def test_parsed_files_are_listed_once():
    s3 = mock.MagicMock()
    s3.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "c/B/ch1-parsed.json"}, {"Key": "c/B/ch2-parsed.json"}]}
    ]
    with mock.patch.object(ee, "_download_s3_file") as dl:
        assert ee._download_new_parsed(s3, {"c/B/ch2-event.json"}, "c/") == 1
    assert s3.get_paginator.call_count == 1
    dl.assert_called_once_with(s3, "c/B/ch1-parsed.json")


@pytest.mark.parametrize(
    "data,expected",
    [
        ({"latitude": "50.1", "longitude": 6}, (50.1, 6.0)),
        ({"lat": 1, "lng": 2}, (1.0, 2.0)),
        ({"coordinates": {"lat": 3, "lon": 4}}, (3.0, 4.0)),
        ({"lat": 1}, (None, None)),
        ({"lat": "x", "lon": 2}, (None, None)),
        ({}, (None, None)),
    ],
)
def test_place_coordinates_in_every_spelling(data, expected):
    assert ee._extract_coords_from_place(data) == expected


def test_the_rerun_keeps_batch_only_when_it_resumes_rounds():
    assert ee._rerun_args(["--batch", "--x"], resume=False) == ["--x"]
    assert ee._rerun_args(["--x"], resume=True) == ["--batch", "--x"]
    assert ee._rerun_args(["--batch"], resume=True) == ["--batch"]


def test_submitted_request_ids_in_every_recorded_shape():
    pairs = ee._submitted_pairs(
        {"submitted_request_ids": [["k1", "places"], ["k2"], [], "k3", ["", "x"]]}
    )
    assert pairs == [("k1", "places"), ("k2", "default"), ("k3", "default")]
    old = ee._submitted_pairs({"request_details": [{"request_id": "r1"}]})
    assert old == [("r1", "default")]


def test_the_corruption_alert_names_steps_and_caps_the_records():
    steps, detail = ee._corruption_summary(
        {
            "source_stats": {"places": {"corrupt": True, "error": "bad json"}},
            "corrupt_records": [f"r{i}.json" for i in range(12)],
        }
    )
    assert steps == "places" and "places: bad json" in detail
    assert "2 more in .phase_results.json" in detail


def test_the_completion_notice_lists_each_source():
    lines = "".join(
        ee._source_lines(
            {
                "source_stats": {
                    "a": {"status": "error", "error": "boom"},
                    "b": {"status": "pending", "enriched": 2},
                    "c": {"enriched": 5, "attempted": 6},
                }
            }
        )
    )
    assert "✗ a: ERROR — boom" in lines and "⚠ b: INCOMPLETE" in lines
    assert "✓ c: 5 (attempted 6" in lines


# --- failures that used to be silent ---------------------------------------------------------


def test_an_unreadable_phase_results_file_is_said(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / ".phase_results.json").write_text("{bad")
    with mock.patch.object(ee, "observe_warn") as warn:
        assert ee._phase_results() == {}
    assert warn.call_args.args[:2] == ("phase", "results_unreadable")


def test_a_missing_phase_results_file_is_not_a_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    with mock.patch.object(ee, "observe_warn") as warn:
        assert ee._phase_results() == {}
    warn.assert_not_called()


def test_an_unreadable_barrier_is_counted_but_a_missing_one_is_not():
    s3 = mock.MagicMock()
    s3.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "Get")
    with mock.patch.object(ee, "observe_warn_counted") as warn:
        assert ee._get_barrier(s3, "dedup/b.json") is None
    warn.assert_not_called()
    s3.get_object.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "Get")
    with mock.patch.object(ee, "observe_warn_counted") as warn:
        assert ee._get_barrier(s3, "dedup/b.json") is None
    assert warn.call_args.args[:2] == ("reconcile", "barrier_read_failed")


def test_unreadable_batch_metrics_are_an_alert_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    d = tmp_path / "output" / "metrics"
    d.mkdir(parents=True)
    (d / "batch_b1_x.json").write_text("{bad")
    with mock.patch.object(ee, "observe_error") as alert:
        assert ee._batch_metrics("b1") is None
    assert alert.call_args.args[:2] == ("batch", "metrics_unreadable")


def test_a_record_is_stamped_under_its_lock_and_a_failure_is_counted(tmp_path):
    rec = tmp_path / "places" / "p.json"
    rec.parent.mkdir()
    rec.write_text(json.dumps({"PlaceID": "X", "_schema_version": "2.0"}))
    with mock.patch.object(ee, "observe_warn_counted") as warn:
        n = ee._stamp_file(
            rec,
            lambda d, e: True,
            lambda d, e: d.update(_schema_version="2.34"),
            "places",
        )
    assert n == 1 and json.loads(rec.read_text())["_schema_version"] == "2.34"
    warn.assert_not_called()
    rec.write_text("{bad")
    with mock.patch.object(ee, "observe_warn_counted") as warn:
        assert ee._stamp_file(rec, lambda d, e: True, lambda d, e: None, "places") == 0
    assert warn.call_args.args[:2] == ("schema", "stamp_failed")


def test_a_missing_manifest_is_quiet_but_an_unreadable_one_is_said(monkeypatch):
    s3 = mock.MagicMock()
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    s3.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "Get")
    with mock.patch.object(ee, "observe_warn") as warn:
        assert ee._read_s3_manifest() == []
    warn.assert_not_called()
    s3.get_object.side_effect = RuntimeError("throttled")
    with mock.patch.object(ee, "observe_error") as err:
        with pytest.raises(RuntimeError):
            ee._read_s3_manifest()
    assert err.call_args.args[:2] == ("s3_sync", "manifest_unreadable")


def test_every_internet_phase_brings_nat_up():
    for script in (
        "phase2_extract.py",
        P3,
        "phase0_ocr_crosscheck.py",
        "phase0_convert.py",
        "phase0_video.py",
    ):
        assert ee._needs_internet(script), script
    assert not ee._needs_internet("phase1_parse.py")


def test_a_hand_off_nothing_can_resume_counts_its_attempt(monkeypatch):
    counted = []
    monkeypatch.setattr(ee, "_attempt_counts", lambda: counted.append(1))
    with mock.patch.object(ee, "observe_error"), pytest.raises(SystemExit):
        ee._handoff_not_enqueued("b9")
    assert counted == [1]


def test_a_launch_without_a_lock_row_is_said(lock, monkeypatch, caplog):
    monkeypatch.setenv("ECS_TASK_ID", "t1")
    lock.get_item.return_value = {}
    ee._adopt_lock(P3)
    assert lock.get_item.call_args.kwargs["ConsistentRead"] is True
    assert "OBSERV lock.adopt_none" in caplog.text and ee._lock_token == {}


def test_a_book_name_that_reads_as_an_option_is_refused(monkeypatch):
    monkeypatch.setenv("BOOK_NAME", "-x")
    with mock.patch.object(ee, "observe_error"), pytest.raises(SystemExit):
        ee._refuse_unsafe_book_name()


def test_a_notice_with_time_to_spare_is_retried():
    from src.utils import observe

    with (
        mock.patch.dict(os.environ, {"NOTIFICATION_TOPIC_ARN": "arn:t"}),
        mock.patch("boto3.client") as client,
    ):
        assert observe.publish_alert("s", "m", attempts=3) is True
    assert client.call_args.kwargs["config"].retries["max_attempts"] == 3

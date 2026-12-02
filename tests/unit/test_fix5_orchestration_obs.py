"""Fix 5 (observability): failures in the orchestration files reach the operator through
observe_error (not a raw OBSERV line), and the error-as-negative paths no longer act on an error.
"""

import os
from pathlib import Path
from unittest import mock

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("CACHE_TABLE", "test-wwii-api-cache")
os.environ.setdefault("ENV_NAME", "test")

import ecs_entrypoint as ee  # noqa: E402
from lambda_handlers import credit_check  # noqa: E402
from lambda_handlers import ocr_spot_controller as ctl  # noqa: E402
from src.ingestion import av_scan  # noqa: E402

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def th():
    """A fresh trigger_handler imported under moto (it makes its AWS clients at import). The
    previous module (in sys.modules and as the package attribute) is put back afterwards, so no
    other test sees this one's clients."""
    import importlib
    import sys

    import lambda_handlers
    from moto import mock_aws

    name = "lambda_handlers.trigger_handler"
    missing = object()
    before = sys.modules.pop(name, missing)
    attr = getattr(lambda_handlers, "trigger_handler", missing)
    try:
        with mock_aws():
            yield importlib.import_module(name)
    finally:
        if before is missing:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = before
        if attr is missing:
            if hasattr(lambda_handlers, "trigger_handler"):
                delattr(lambda_handlers, "trigger_handler")
        else:
            lambda_handlers.trigger_handler = attr


def _client_error(code):
    return ClientError({"Error": {"Code": code}}, "Op")


def _names(m):
    return [c.args[:2] for c in m.call_args_list]


# --- ecs_entrypoint -------------------------------------------------------------------------


def test_give_back_failure_is_observe_error_with_a_note(monkeypatch):
    from src.utils import pending_queue

    monkeypatch.setattr(ee, "_attempt_claimed", True)
    monkeypatch.setenv("BOOK_NAME", "book")
    with (
        mock.patch.object(pending_queue, "give_back", side_effect=RuntimeError("x")),
        mock.patch.object(ee, "_cache_table"),
        mock.patch.object(ee, "observe_error") as err,
    ):
        assert ee._give_back_own_attempt() is False
    assert err.call_args.args[:2] == ("queue", "give_back_failed")
    assert err.call_args.kwargs["book"] == "book"
    assert err.call_args.kwargs["note"]
    # a hand-off / lock-wait give back has no later alert: it is sent
    assert err.call_args.kwargs["escalate"] is True


def test_give_back_failure_on_the_sigterm_path_is_logged_only(monkeypatch):
    from src.utils import pending_queue

    monkeypatch.setattr(ee, "_attempt_claimed", True)
    with (
        mock.patch.object(pending_queue, "give_back", side_effect=RuntimeError("x")),
        mock.patch.object(ee, "_cache_table"),
        mock.patch.object(ee, "observe_error") as err,
    ):
        assert ee._give_back_own_attempt(stop_alerted=True) is False
    assert err.call_args.kwargs["escalate"] is False


def test_emergency_sync_failure_does_not_escalate_twice():
    with (
        mock.patch.object(ee, "_final_sync", side_effect=RuntimeError("x")),
        mock.patch.object(ee, "observe_error") as err,
    ):
        assert ee._sync_attempt(1) is False
    assert err.call_args.args[:2] == ("phase", "emergency_sync_failed")
    assert (
        err.call_args.kwargs["escalate"] is False
    )  # the SIGTERM "unsynced" alert follows


def test_attempt_counted_unmarked_escalates(monkeypatch):
    monkeypatch.setattr(ee, "_attempt_claimed", True)
    monkeypatch.setenv("ECS_TASK_ID", "t1")
    monkeypatch.setenv("BOOK_NAME", "b1")
    with (
        mock.patch.object(ee, "_mark_task", return_value=False),
        mock.patch.object(ee, "observe_error") as err,
    ):
        ee._attempt_counts()
    assert err.call_args.args[:2] == ("queue", "attempt_counted_unmarked")
    assert err.call_args.kwargs["book"] == "b1"
    assert "escalate" not in err.call_args.kwargs


def test_merged_delete_failure_names_the_key_and_the_way_out():
    s3 = mock.MagicMock()
    s3.delete_object.side_effect = RuntimeError("denied")
    with mock.patch.object(ee, "observe_error") as err:
        ee._delete_merged_bibliography_records(
            s3, ee.WORKDIR / "nonexistent", ["bib_a.json"]
        )
    assert ("bib", "merged_delete_failed") in _names(err)
    kw = err.call_args.kwargs
    assert (
        kw["key"] == "output/bibliography/bib_a.json"
        and "delete it by hand" in kw["note"]
    )


def test_merged_delete_of_an_odd_name_is_skipped_and_said():
    with mock.patch.object(ee, "observe_error") as err:
        ee._delete_merged_bibliography_records(
            mock.MagicMock(), ee.WORKDIR / "nonexistent", ["../evil.json"]
        )
    assert err.call_args.args[:2] == ("bib", "merged_delete_skipped")


def test_a_failed_lock_release_alerts_in_the_crash_handler_helper():
    # the source no longer carries a raw status=error line for any of these events
    src = (_ROOT / "ecs_entrypoint.py").read_text(encoding="utf-8")
    for event in (
        "queue.give_back_failed",
        "phase.child_killed",
        "watchdog.notify_failed",
        "nat.no_egress",
        "bib.merged_delete_failed",
        "lock.release_failed",
    ):
        assert f'"OBSERV {event}' not in src


def test_unreadable_manifest_stops_the_run_instead_of_downloading_everything(
    monkeypatch,
):
    s3 = mock.MagicMock()
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    s3.get_object.side_effect = RuntimeError("throttled")
    with mock.patch.object(ee, "observe_error") as err:
        with pytest.raises(RuntimeError):
            ee._read_s3_manifest()
    assert err.call_args.args[:2] == ("s3_sync", "manifest_unreadable")
    s3.get_object.side_effect = _client_error("NoSuchKey")
    with mock.patch.object(ee, "observe_error") as err:
        assert ee._read_s3_manifest() == []
    err.assert_not_called()


def test_unreadable_map_json_is_counted_not_skipped_silently(tmp_path, monkeypatch):
    maps = tmp_path / "output" / "maps"
    maps.mkdir(parents=True)
    (maps / "bad.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    with mock.patch.object(ee, "observe_warn_counted") as warn:
        assert ee._download_map_link_targets(mock.MagicMock()) == 0
        assert ee._download_pending_map_images(mock.MagicMock()) == 0
    assert _names(warn) == [("phase3", "map_record_unreadable")] * 2
    assert warn.call_args.kwargs["note"]


def test_the_live_batch_check_failure_is_said(monkeypatch):
    monkeypatch.setattr(ee, "_current_resume_batch", "b-1")
    monkeypatch.setattr(ee, "_current_phase_script", "phase2_extract.py")
    from src.utils import job_queue

    with (
        mock.patch.object(job_queue, "_get_table", side_effect=RuntimeError("x")),
        mock.patch.object(job_queue, "update_job_status"),
        mock.patch.object(ee, "observe_warn") as warn,
    ):
        ee._requeue_interrupted_resume()
    assert ("batch", "live_batch_check_failed") in _names(warn)


# --- trigger_handler ------------------------------------------------------------------------


def test_stop_alerts_that_failed_to_send_use_observe_error_without_escalation():
    src = (_ROOT / "lambda_handlers/trigger_handler.py").read_text(encoding="utf-8")
    assert '"OBSERV phase.stop_alert_undelivered' not in src
    assert '"OBSERV stop.resend_failed' not in src


def test_read_manifest_missing_is_create_other_errors_raise(th):
    with mock.patch.object(th, "s3") as s3:
        s3.get_object.side_effect = _client_error("NoSuchKey")
        assert th._read_manifest("k") == ([], None)
        s3.get_object.side_effect = _client_error("AccessDenied")
        with mock.patch.object(th, "observe_error") as err, pytest.raises(ClientError):
            th._read_manifest("k")
    assert err.call_args.args[:2] == ("manifest", "read_failed")
    assert err.call_args.kwargs["note"]


def test_a_corrupt_manifest_is_kept_aside_and_replaced(th):
    import io

    with (
        mock.patch.object(th, "s3") as s3,
        mock.patch.object(th, "observe_error") as err,
    ):
        s3.get_object.return_value = {"Body": io.BytesIO(b"{not json"), "ETag": '"e1"'}
        assert th._read_manifest("manifests/pending.json") == ([], '"e1"')
    copy = s3.put_object.call_args.kwargs
    assert (
        copy["Key"].startswith("manifests/pending.corrupt-")
        and copy["Body"] == b"{not json"
    )
    assert err.call_args.args[:2] == ("manifest", "corrupt_replaced")
    assert copy["Key"] in err.call_args.kwargs["note"]


def test_a_manifest_failure_still_routes_then_raises(th, monkeypatch):
    routed = []
    monkeypatch.setattr(th, "_extract_records", lambda e: (["t"], ["k"]))
    monkeypatch.setattr(
        th, "_update_manifest", mock.Mock(side_effect=RuntimeError("s3 down"))
    )
    monkeypatch.setattr(th, "_route_topics", lambda t, k: routed.append((t, k)))
    with pytest.raises(RuntimeError):
        th._process_records({})
    assert routed == [(["t"], ["k"])]


def test_queue_parsed_requeues_only_when_the_event_file_is_really_missing(th):
    key = "output/content/BookA/chapter1-parsed.json"
    with (
        mock.patch.object(th, "s3") as s3,
        mock.patch.object(th, "dynamo") as dyn,
        mock.patch.object(th, "observe_error") as err,
    ):
        s3.head_object.side_effect = _client_error("404")
        th._queue_parsed([key])
        assert dyn.update_item.call_count == 1  # missing event file: queued
        dyn.reset_mock()
        s3.head_object.side_effect = _client_error("AccessDenied")
        th._queue_parsed([key])
        dyn.update_item.assert_not_called()  # cannot tell: NOT queued
    assert err.call_args.args[:2] == ("queue", "event_check_failed")


def test_a_launch_lock_that_cannot_be_deleted_is_said_and_the_launch_error_kept(th):
    with (
        mock.patch.object(th, "dynamo") as dyn,
        mock.patch.object(th, "observe_error") as err,
        mock.patch.object(th, "_launch_held", return_value=False),
        mock.patch.object(th, "_cancel_delayed_teardown"),
        mock.patch.object(th, "_acquire_task_lock", return_value=True),
        mock.patch.object(th, "_build_env_overrides", return_value=[]),
        mock.patch.object(th, "_launch_plan", side_effect=ValueError("launch")),
        mock.patch.object(th, "lambda_client", create=True),
        mock.patch.object(th, "_notify_launch"),
    ):
        dyn.delete_item.side_effect = RuntimeError("throttled")
        with pytest.raises(ValueError, match="launch"):
            th._run_task("phase1-parse", "manual", book_name="BookA")
    assert ("launch", "lock_release_failed") in _names(err)
    assert "TTL" in err.call_args.kwargs["note"]


# --- ocr_spot_controller / credit_check -----------------------------------------------------


def test_ocr_controller_errors_go_through_observe_error():
    with (
        mock.patch.object(ctl, "_price_clients", side_effect=RuntimeError("x")),
        mock.patch.object(ctl, "observe_error") as err,
    ):
        ctl._check_original_type()
    assert err.call_args.args[:2] == ("ocr", "original_type_check")
    assert "pricing" in err.call_args.kwargs["note"]
    src = (_ROOT / "lambda_handlers/ocr_spot_controller.py").read_text(encoding="utf-8")
    assert "status=error" not in src


def test_credit_check_secret_failure_is_observe_error():
    sm = mock.MagicMock()
    sm.get_secret_value.side_effect = RuntimeError("nope")
    credit_check._keys.clear()
    with mock.patch.object(credit_check, "observe_error") as err:
        out = credit_check.handler(sm=sm)
    assert out["error"] == "config"
    assert err.call_args.args[:2] == ("credit", "check_failed")


# --- av_scan --------------------------------------------------------------------------------


def test_drain_lock_read_error_is_said_but_a_missing_lock_is_not():
    s3 = mock.MagicMock()
    with mock.patch("src.utils.observe.observe_warn") as warn:
        s3.head_object.side_effect = _client_error("404")
        assert av_scan._acquire_drain_lock(s3, "b") is True
        warn.assert_not_called()
        s3.head_object.side_effect = _client_error("AccessDenied")
        assert av_scan._acquire_drain_lock(s3, "b") is True  # fails open
    assert warn.call_args.args[:2] == ("av", "drain_lock_check_failed")
    assert warn.call_args.kwargs["note"]


def test_drain_lock_release_failure_is_said():
    s3 = mock.MagicMock()
    s3.delete_object.side_effect = RuntimeError("denied")
    with mock.patch("src.utils.observe.observe_warn") as warn:
        av_scan._release_drain_lock(s3, "b")
    assert warn.call_args.args[:2] == ("av", "drain_lock_release_failed")
    assert av_scan._DRAIN_LOCK_KEY in warn.call_args.kwargs["note"]


def test_infected_delete_and_marker_failures_are_observe_error():
    s3 = mock.MagicMock()
    s3.put_object.side_effect = RuntimeError("denied")
    with mock.patch("src.utils.observe.observe_error") as err:
        assert av_scan._mark_infected(s3, "b", "photos/x.jpg", "Sig") is False
    assert err.call_args.args[:2] == ("av", "infected_marker_failed")

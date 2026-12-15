"""D1: _enqueue_or_alert uses the observe path (no bespoke alert mechanism)."""

from unittest.mock import patch

import pytest


@pytest.fixture
def ep(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    import ecs_entrypoint

    return ecs_entrypoint


def test_alert_anomaly_removed(ep):
    assert not hasattr(ep, "_alert_anomaly")


def test_enqueue_failure_observe_error_and_reraises(ep):
    with (
        patch("src.utils.job_queue.enqueue_job", side_effect=RuntimeError("boom")),
        patch.object(ep, "observe_alert") as err,
    ):
        with pytest.raises(RuntimeError):
            ep._enqueue_or_alert("b1", "phase2", "Book", "nm", 5)
    args, kw = err.call_args
    assert args == ("batch", "enqueue_failed")
    assert kw["dedup_key"] == "b1"
    assert kw["batch"] == "b1" and kw["book"] == "Book"
    assert kw["error"].startswith("RuntimeError") and "batch_job#b1" in kw["note"]


def test_readback_missing_alerts(ep):
    with (
        patch("src.utils.job_queue.enqueue_job", return_value=True),
        patch("src.utils.job_queue.get_job", return_value=None),
        patch.object(ep, "observe_alert") as err,
    ):
        assert ep._enqueue_or_alert("b2", "phase2", "Book", "nm", 5) is True
    assert err.call_args.args == ("batch", "enqueue_readback_missing")
    assert err.call_args.kwargs["dedup_key"] == "b2"


def test_verification_failure_warns_counted(ep):
    with (
        patch("src.utils.job_queue.enqueue_job", return_value=True),
        patch("src.utils.job_queue.get_job", side_effect=OSError("down")),
        patch.object(ep, "observe_warn_counted") as warn,
        patch.object(ep, "observe_error") as err,
    ):
        assert ep._enqueue_or_alert("b3", "phase2", "Book", "nm", 5) is True
    err.assert_not_called()
    assert warn.call_args.args == ("batch", "enqueue_verify_skipped")
    assert warn.call_args.kwargs["key"] == ("OSError",)
    assert warn.call_args.kwargs["note"]

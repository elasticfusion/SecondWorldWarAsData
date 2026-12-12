"""Round OR / group B: openserp_worker SQS guards, heartbeat loss flag, interruptible pause."""

import json
from unittest.mock import MagicMock

import pytest

import openserp_worker as w
import src.enrichment.openserp_enrichment as oe
from src.utils import grok_models


def _msg():
    return {"ReceiptHandle": "r1", "Body": json.dumps({"x": 1})}


@pytest.fixture(autouse=True)
def _clean():
    w._shutdown.clear()
    yield
    w._shutdown.clear()


def test_sqs_call_retries_once_then_succeeds():
    fn = MagicMock(side_effect=[RuntimeError("x"), {"ok": 1}])
    assert w._sqs_call(fn, "ev", "note", A=1) == (True, {"ok": 1})
    assert fn.call_count == 2


def test_sqs_call_observes_after_two_failures(caplog):
    fn = MagicMock(side_effect=RuntimeError("boom"))
    assert w._sqs_call(fn, "delete_failed", "do x") == (False, None)
    assert fn.call_count == 2
    assert "OBSERV openserp_worker.delete_failed status=error" in caplog.text


def test_receive_failure_is_observed_and_stops_the_loop(caplog):
    sqs = MagicMock()
    sqs.receive_message.side_effect = RuntimeError("throttled")
    assert w.run_worker(sqs, "q", "http://s", idle_exit_polls=1) == 0
    assert "OBSERV openserp_worker.receive_failed" in caplog.text
    assert "exits on purpose" in caplog.text and "ECS restarts it" in caplog.text


def test_failed_delete_is_observed_and_not_counted(monkeypatch, caplog):
    monkeypatch.setattr(w, "process_message", lambda *a: "done")
    sqs = MagicMock()
    sqs.receive_message.side_effect = [{"Messages": [_msg()]}, {"Messages": []}]
    sqs.delete_message.side_effect = RuntimeError("x")
    assert w.run_worker(sqs, "q", "http://s", idle_exit_polls=1) == 0
    assert "OBSERV openserp_worker.delete_failed" in caplog.text


def test_requeue_delete_failure_is_observed(monkeypatch, caplog):
    monkeypatch.setattr(w, "process_message", lambda *a: "defer")
    sqs = MagicMock()
    sqs.receive_message.side_effect = [{"Messages": [_msg()]}, {"Messages": []}]
    sqs.delete_message.side_effect = RuntimeError("x")
    w.run_worker(sqs, "q", "http://s", idle_exit_polls=1)
    sqs.send_message.assert_called_once()
    assert "OBSERV openserp_worker.requeue_delete_failed" in caplog.text
    assert "OBSERV openserp_worker.deferred" not in caplog.text


def test_heartbeat_failure_sets_lost_and_warns(monkeypatch, caplog):
    sqs = MagicMock()
    sqs.change_message_visibility.side_effect = RuntimeError("expired")
    hb = w._Heartbeat(sqs, "q", "r", 10)
    monkeypatch.setattr(hb._stop, "wait", lambda *_: False)
    hb._run()
    assert hb.lost.is_set()
    assert "OBSERV openserp_worker.heartbeat_failed" in caplog.text


def test_heartbeat_cap_sets_lost(monkeypatch, caplog):
    hb = w._Heartbeat(MagicMock(), "q", "r", 10)
    monkeypatch.setattr(hb._stop, "wait", lambda *_: False)
    monkeypatch.setattr(w, "_MAX_ENTITY_SECONDS", -1)
    hb._run()
    assert hb.lost.is_set()
    assert "OBSERV openserp_worker.entity_time_cap" in caplog.text


@pytest.mark.parametrize("verdict", ["done", "skip", "defer"])
def test_a_lost_visibility_message_is_not_deleted_or_requeued(
    monkeypatch, caplog, verdict
):
    def process(*_a):
        return verdict

    class Lost(w._Heartbeat):
        def __enter__(self):
            self.lost.set()
            return self

    monkeypatch.setattr(w, "process_message", process)
    monkeypatch.setattr(w, "_Heartbeat", Lost)
    sqs = MagicMock()
    sqs.receive_message.side_effect = [{"Messages": [_msg()]}, {"Messages": []}]
    w.run_worker(sqs, "q", "http://s", idle_exit_polls=1)
    sqs.delete_message.assert_not_called()
    sqs.send_message.assert_not_called()
    assert "OBSERV openserp_worker.visibility_lost" in caplog.text


def test_outage_pause_waits_on_the_shutdown_event(monkeypatch):
    waits = []
    monkeypatch.setattr(w._shutdown, "wait", lambda t: waits.append(t) or False)
    monkeypatch.setattr(oe, "_paging_limits", lambda: (5, 3))
    monkeypatch.setattr(oe, "reset_circuit", lambda: None)
    monkeypatch.setattr(
        oe,
        "prefetch_search",
        MagicMock(side_effect=grok_models.ServiceUnreachable("d")),
    )
    body = {
        "schema": 2,
        "entity_type": "people",
        "searches": [["q", False, 0, 5]],
    }
    assert w.process_message(body, "http://s") == "defer"
    assert waits == [w.OUTAGE_PAUSE_S]


def test_heartbeat_retries_once_and_stays_alive(monkeypatch, caplog):
    sqs = MagicMock()
    sqs.change_message_visibility.side_effect = [RuntimeError("blip"), {}]
    hb = w._Heartbeat(sqs, "q", "r", 10)
    waits = iter([False, True])
    monkeypatch.setattr(hb._stop, "wait", lambda *_: next(waits))
    hb._run()
    assert sqs.change_message_visibility.call_count == 2
    assert not hb.lost.is_set()
    assert "heartbeat_failed" not in caplog.text


def test_heartbeat_two_failures_set_lost(monkeypatch):
    sqs = MagicMock()
    sqs.change_message_visibility.side_effect = RuntimeError("down")
    hb = w._Heartbeat(sqs, "q", "r", 10)
    monkeypatch.setattr(hb._stop, "wait", lambda *_: False)
    hb._run()
    assert sqs.change_message_visibility.call_count == 2
    assert hb.lost.is_set()


def test_heartbeat_invalid_receipt_handle_is_lost_at_once(monkeypatch):
    from botocore.exceptions import ClientError

    sqs = MagicMock()
    sqs.change_message_visibility.side_effect = ClientError(
        {"Error": {"Code": "ReceiptHandleIsInvalid", "Message": "x"}}, "Change"
    )
    hb = w._Heartbeat(sqs, "q", "r", 10)
    monkeypatch.setattr(hb._stop, "wait", lambda *_: False)
    hb._run()
    assert sqs.change_message_visibility.call_count == 1
    assert hb.lost.is_set()

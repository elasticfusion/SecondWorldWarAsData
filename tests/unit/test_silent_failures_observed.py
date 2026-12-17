"""code-lambda-ecs M5: failure paths that only logged are observed with an actionable note, and the
idle reaper says what it actually tore down."""

import os
import sys
import types
from unittest import mock

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")


class Seen(list):
    def hook(self, monkeypatch, module, *names):
        for name in names:
            monkeypatch.setattr(
                module,
                name,
                lambda scope, event, _n=name, **kw: self.append((_n, scope, event, kw)),
            )
        return self

    def hook_daily(self, monkeypatch, module):
        """``observe_error_daily(table, scope, event, **kw)`` recorded like observe_error."""
        monkeypatch.setattr(
            module,
            "observe_error_daily",
            lambda _table, scope, event, **kw: self.append(
                ("observe_error", scope, event, kw)
            ),
        )
        return self


def _actionable(rec):
    return bool(rec[3].get("note")) and len(rec[3]["note"]) > 30


# --- ecs_entrypoint ----------------------------------------------------------------------------


@pytest.fixture
def ee(monkeypatch):
    import ecs_entrypoint as ee

    return ee


def test_a_skipped_post_sync_provenance_enforcement_holds_the_book(ee, monkeypatch):
    seen = Seen().hook(monkeypatch, ee, "observe_error")

    def boom(*a, **k):
        raise RuntimeError("bad record")

    monkeypatch.setattr("src.utils.provenance_integrity.run_for_phase", boom)
    problem = ee._post_sync_provenance_enforce()
    assert "could not run" in problem and "RuntimeError" in problem
    rec = seen[0]
    assert rec[1:3] == ("provenance", "post_sync_enforcement_not_run")
    assert _actionable(rec)


def test_a_clean_enforcement_has_no_problem(ee, monkeypatch):
    monkeypatch.setattr(
        "src.utils.provenance_integrity.run_for_phase", lambda *a, **k: {}
    )
    assert ee._post_sync_provenance_enforce() == ""


def test_the_skipped_enforcement_becomes_the_checks_problem(ee, monkeypatch):
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", lambda *_: None)
    monkeypatch.setattr(
        ee, "_post_sync_provenance_enforce", lambda: "provenance skipped"
    )
    clean = ee._PostSyncCheck(True, validated=True)
    monkeypatch.setattr(ee, "_phase3_post_sync_validation", lambda: clean)
    out = ee._phase3_durable_referential_fix()
    assert out.problem == "provenance skipped" and out.validated  # held / retried
    both = ee._PostSyncCheck(True, "validation could not run")
    monkeypatch.setattr(ee, "_phase3_post_sync_validation", lambda: both)
    assert ee._phase3_durable_referential_fix().problem == (
        "provenance skipped; validation could not run"
    )
    monkeypatch.setattr(ee, "_post_sync_provenance_enforce", lambda: "")
    assert ee._phase3_durable_referential_fix() is both


def test_a_failed_next_book_lookup_is_unknown_not_none_and_said(ee, monkeypatch):
    seen = Seen().hook(monkeypatch, ee, "observe_warn_counted")
    monkeypatch.setattr(ee, "_cache_table", mock.Mock(side_effect=RuntimeError("x")))
    assert ee._get_next_pending_book() is None
    assert ee._get_next_pending_enrich() is None
    assert [r[2] for r in seen] == ["next_book_lookup_failed"] * 2
    assert all(_actionable(r) and "reconcile" in r[3]["note"] for r in seen)


def test_openserp_is_not_stopped_when_the_queue_is_unreadable(ee, monkeypatch):
    stopped = []
    monkeypatch.setattr(ee, "_stop_openserp_if_running", lambda ps: stopped.append(ps))
    monkeypatch.setattr(ee, "_post_process_phase2", lambda: None)
    monkeypatch.setattr(ee, "_remove_lock", lambda ps: None)
    monkeypatch.setattr(ee, "_notify_complete", lambda *a: None)
    monkeypatch.setattr(ee, "_get_next_pending_enrich", lambda: "")
    for nxt, expect in (("", 1), (None, 0), ("BookB", 0)):
        stopped.clear()
        monkeypatch.setattr(ee, "_get_next_pending_book", lambda n=nxt: n)
        ee._post_process("phase2_extract.py")
        assert len(stopped) == expect, nxt


def test_a_failed_openserp_scale_down_is_said(ee, monkeypatch):
    seen = Seen().hook(monkeypatch, ee, "observe_warn_counted")
    monkeypatch.setattr(ee, "_openserp_demand_present", lambda: False)
    client = mock.Mock()
    client.update_service.side_effect = RuntimeError("denied")
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: client)
    ee._stop_openserp_if_running("phase2_extract.py")
    assert seen[0][2] == "scale_down_failed" and "keeps billing" in seen[0][3]["note"]


def test_a_failed_openserp_demand_check_is_said_and_keeps_it_up(ee, monkeypatch):
    seen = Seen().hook(monkeypatch, ee, "observe_warn_counted")
    monkeypatch.setattr(ee, "_held_lock_keys", mock.Mock(side_effect=RuntimeError("x")))
    assert ee._openserp_demand_present() is True
    assert seen[0][2] == "demand_check_failed" and _actionable(seen[0])


def test_nat_lease_failures_are_said(monkeypatch):
    from src.utils import nat_lease

    seen = Seen().hook(
        monkeypatch, sys.modules["src.utils.observe"], "observe_warn_counted"
    )
    monkeypatch.setattr(nat_lease, "_table", mock.Mock(side_effect=RuntimeError("x")))
    assert nat_lease.acquire_lease(task_id="t1") is False
    nat_lease.heartbeat_lease(task_id="t1")
    nat_lease.release_lease(task_id="t1")
    assert [r[2] for r in seen] == [
        "lease_acquire_failed",
        "lease_heartbeat_failed",
        "lease_release_failed",
    ]
    assert all(_actionable(r) for r in seen)
    assert "torn down under" in seen[0][3]["note"]


# --- trigger handler ----------------------------------------------------------------------------


@pytest.fixture
def th(monkeypatch):
    from lambda_handlers import trigger_handler as th

    return th


def _bad_dynamo():
    d = mock.Mock()
    d.update_item.side_effect = RuntimeError("denied")
    return d


def test_trigger_content_queue_failure_is_an_error(th, monkeypatch):
    seen = Seen().hook(monkeypatch, th, "observe_error")
    monkeypatch.setattr(th, "dynamo", _bad_dynamo())
    th._queue_pending(["contentrepository/A/x.epub"])
    assert seen[0][2] == "pending_content_not_queued" and _actionable(seen[0])
    assert seen[0][3]["keys"] == 1


def test_trigger_parsed_queue_failure_is_an_error_per_book(th, monkeypatch):
    seen = Seen().hook(monkeypatch, th, "observe_error")
    monkeypatch.setattr(th, "dynamo", _bad_dynamo())
    monkeypatch.setattr(th, "s3", mock.Mock(head_object=mock.Mock(side_effect=_nf())))
    monkeypatch.setattr(th, "is_s3_not_found", lambda e: True)
    th._queue_parsed(["output/content/BookA/chapter1-parsed.json"])
    rec = seen[0]
    assert rec[2] == "pending_parsed_not_queued" and rec[3]["book"] == "BookA"
    assert _actionable(rec)


def _nf():
    return RuntimeError("404")


def test_trigger_book_queue_failure_is_an_error_and_strict_still_raises(
    th, monkeypatch
):
    seen = Seen().hook(monkeypatch, th, "observe_error")
    monkeypatch.setattr(th, "dynamo", _bad_dynamo())
    th._queue_pending_parsed_book("BookA")
    assert seen[0][2] == "pending_book_not_queued" and _actionable(seen[0])
    with pytest.raises(RuntimeError):
        th._queue_pending_parsed_book("BookA", strict=True)


def test_trigger_queue_scan_failures_are_counted(th, monkeypatch):
    seen = Seen().hook(monkeypatch, th, "observe_warn_counted")
    monkeypatch.setattr(
        th, "dynamo", mock.Mock(scan=mock.Mock(side_effect=RuntimeError("x")))
    )
    assert th._get_pending_books() == []
    assert th._get_pending_books_for_enrich() == []
    assert [r[2] for r in seen] == [
        "pending_parsed_scan_failed",
        "pending_enrich_scan_failed",
    ]
    assert all(_actionable(r) for r in seen)


# --- openserp_manager -----------------------------------------------------------------------------


@pytest.fixture
def om(monkeypatch):
    from lambda_handlers import openserp_manager as om

    return om


def test_a_failed_scale_down_is_an_error_and_not_reported_as_a_teardown(
    om, monkeypatch
):
    errors = Seen().hook_daily(monkeypatch, om)
    monkeypatch.setattr(om, "get_dynamo_table", lambda *a, **k: mock.Mock())
    ecs = mock.Mock()
    ecs.update_service.side_effect = RuntimeError("denied")
    assert om._teardown(ecs, "c", "svc", "us-east-1") is False
    assert errors[0][2] == "scale_down_failed"
    assert (
        "aws ecs update-service --cluster c --service svc --desired-count 0"
        in errors[0][3]["note"]
    )
    monkeypatch.setattr(om, "_nat_recently_created", lambda: False)
    monkeypatch.setattr(om, "_networking_already_down", lambda: False)
    out = om._handle_service_at_zero(ecs, "c", "svc", "us-east-1")
    assert out["action"] == "teardown_failed"


def test_a_successful_scale_down_is_reported(om):
    ecs = mock.Mock()
    assert om._teardown(ecs, "c", "svc", "us-east-1") is True


def test_openserp_manager_swallowed_errors_are_counted(om, monkeypatch):
    seen = Seen().hook(monkeypatch, om, "observe_warn_counted")
    boom = mock.Mock()
    boom.describe_nat_gateways.side_effect = RuntimeError("denied")
    monkeypatch.setitem(
        sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: boom)
    )
    assert om._nat_recently_created() is False
    assert om._nat_too_old() is False
    assert om._networking_already_down() is True
    monkeypatch.setattr(
        om, "get_dynamo_table", mock.Mock(side_effect=RuntimeError("x"))
    )
    assert om._any_lock_held() is True
    assert {r[2] for r in seen} == {
        "nat_age_check_failed",
        "nat_too_old_check_failed",
        "nat_state_unreadable",
        "lock_check_failed",
    }
    assert all(_actionable(r) for r in seen)


# --- idle reaper ----------------------------------------------------------------------------------


@pytest.fixture
def rp(monkeypatch):
    import lambda_handlers.idle_backstop_reaper as rp

    return rp


def test_force_teardown_reports_what_actually_went_through(rp, monkeypatch):
    ecs = mock.Mock()
    ecs.update_service.side_effect = RuntimeError("denied")
    lam = mock.Mock()
    lam.invoke.return_value = {"StatusCode": 202}
    monkeypatch.setitem(
        sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: lam)
    )
    assert rp._force_teardown(ecs, "c", "s") == {
        "openserp_scaled": False,
        "nat_delete_requested": True,
    }
    lam.invoke.side_effect = RuntimeError("denied")
    assert rp._force_teardown(mock.Mock(), "c", "s") == {
        "openserp_scaled": True,
        "nat_delete_requested": False,
    }


def _reap(rp, monkeypatch, done):
    saved = []
    alerts = []
    errors = Seen().hook_daily(monkeypatch, rp)
    monkeypatch.setattr(rp, "_force_teardown", lambda *a: done)
    monkeypatch.setattr(rp, "_save_state", lambda t, s, c: saved.append((s, c)))
    monkeypatch.setattr(rp, "_alert", alerts.append)
    out = rp._reap(object(), object(), 2, 77)
    return out, saved, alerts, errors


def test_a_complete_reap_alerts_and_resets_the_strikes(rp, monkeypatch):
    out, saved, alerts, errors = _reap(
        rp, monkeypatch, {"openserp_scaled": True, "nat_delete_requested": True}
    )
    assert out["action"] == "force_teardown" and saved == [(0, 77)]
    assert "OpenSERP scaled to 0" in alerts[0] and errors == []


def test_a_failed_teardown_does_not_claim_success_or_reset_the_strikes(rp, monkeypatch):
    out, saved, alerts, errors = _reap(
        rp, monkeypatch, {"openserp_scaled": False, "nat_delete_requested": True}
    )
    assert out["action"] == "teardown_failed" and out["failed"] == "openserp_scaled"
    assert saved == [(rp._STRIKES_TO_REAP - 1, 77)]  # retried by the next hourly run
    assert alerts == []  # no "force-tore-down" alert for what did not happen
    assert errors[0][2] == "teardown_incomplete" and _actionable(errors[0])


def test_a_broken_reaper_is_not_invisible(rp, monkeypatch):
    errors = Seen().hook(monkeypatch, rp, "observe_error")
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        types.SimpleNamespace(client=mock.Mock(side_effect=RuntimeError("no creds"))),
    )
    out = rp.handler({})
    assert out["action"] == "none"
    assert errors[0][2] == "skipped_on_error" and "NOT guarding" in errors[0][3]["note"]


def test_the_reaper_alert_goes_through_the_one_publisher(rp, monkeypatch):
    sent = []
    monkeypatch.setattr(
        rp,
        "publish_alert",
        lambda subject, msg, **kw: sent.append((subject, kw)) or True,
    )
    rp._alert("m")
    assert "COST" in sent[0][0] and sent[0][1]["attempts"] == 3


# --- batch poller ----------------------------------------------------------------------------------


def test_a_submit_task_that_cannot_start_is_an_error(monkeypatch):
    from lambda_handlers import batch_poller as bp
    from src.utils import nat_lease

    errors = Seen().hook(monkeypatch, bp, "observe_error")
    monkeypatch.setattr(bp, "_credit_hold_reply", lambda p, b: {})
    monkeypatch.setattr(
        nat_lease, "invoke_nat_manager", lambda *a, **k: {"status": "ready"}
    )
    ecs = mock.Mock()
    ecs.run_task.side_effect = RuntimeError("denied")
    monkeypatch.setattr(bp.boto3, "client", lambda *a, **k: ecs)
    monkeypatch.setattr(bp, "_get_network_config", lambda: {})
    assert "error" in bp._handle_submit({"phase": "phase3", "book": "B"})
    assert errors[0][2] == "submit_task_start_failed" and _actionable(errors[0])
    ecs.run_task.side_effect = None
    ecs.run_task.return_value = {"tasks": [], "failures": [{"reason": "CAPACITY"}]}
    bp._handle_submit({"phase": "phase3", "book": "B"})
    assert errors[1][2] == "submit_task_not_placed"

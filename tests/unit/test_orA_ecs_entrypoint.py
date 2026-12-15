"""Round OR, group A: OpenSERP start, _indexed_keys, run_submit_only attempt claim."""

from unittest import mock

import pytest


@pytest.fixture
def ee(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    import ecs_entrypoint

    monkeypatch.setattr(
        ecs_entrypoint,
        "_config_or_empty",
        lambda: {"supplemental_material": {"use_openserp": True}},
    )
    monkeypatch.setattr("time.sleep", lambda *_: None)
    return ecs_entrypoint


@pytest.fixture
def events(ee, monkeypatch):
    sent = []
    monkeypatch.setattr(
        ee, "observe_error", lambda scope, event, **kw: sent.append((scope, event, kw))
    )
    monkeypatch.setattr(
        ee, "observe", lambda scope, event, **kw: sent.append((scope, event, kw))
    )
    return sent


def _ecs(monkeypatch, ee, service):
    ecs = mock.MagicMock()
    ecs.describe_services.return_value = {"services": [service]}
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: ecs)
    return ecs


class _Down(BaseException):
    pass


def _down(monkeypatch, ee):
    def boom(reason):
        raise _Down(reason)

    monkeypatch.setattr(ee, "_alert_openserp_down", boom)


def test_running_service_with_empty_ip_fails_loudly(ee, events, monkeypatch):
    _ecs(monkeypatch, ee, {"runningCount": 1, "desiredCount": 1})
    monkeypatch.setattr(ee, "_get_openserp_alb_dns", lambda: "")
    _down(monkeypatch, ee)
    with pytest.raises(_Down, match="no task IP"):
        ee._start_openserp_if_needed("phase3_enrich_data.py")
    # ONE alert per event: the hold/defer path's, not an extra observe_error
    assert not any(e[1] == "running_not_ready" for e in events)


def test_running_service_not_answering_on_7001_fails(ee, events, monkeypatch):
    _ecs(monkeypatch, ee, {"runningCount": 1, "desiredCount": 1})
    monkeypatch.setattr(ee, "_get_openserp_alb_dns", lambda: "10.0.0.5")
    monkeypatch.setattr(ee, "_probe_answers", lambda mod, url: False)
    patched = mock.MagicMock()
    monkeypatch.setattr(ee, "_patch_openserp_url", patched)
    _down(monkeypatch, ee)
    with pytest.raises(_Down, match="port 7001"):
        ee._start_openserp_if_needed("phase3_enrich_data.py")
    patched.assert_not_called()


def test_running_service_answering_patches_url_and_probes_7001(ee, events, monkeypatch):
    ecs = _ecs(monkeypatch, ee, {"runningCount": 1, "desiredCount": 1})
    monkeypatch.setattr(ee, "_get_openserp_alb_dns", lambda: "10.0.0.5")
    urls = []
    monkeypatch.setattr(ee, "_probe_answers", lambda mod, url: urls.append(url) or True)
    patched = mock.MagicMock()
    monkeypatch.setattr(ee, "_patch_openserp_url", patched)
    ee._start_openserp_if_needed("phase3_enrich_data.py")
    assert urls == ["http://10.0.0.5:7001/"]
    patched.assert_called_once_with("10.0.0.5")
    ecs.update_service.assert_not_called()


def test_pending_task_is_not_redeployed(ee, events, monkeypatch):
    ecs = _ecs(
        monkeypatch, ee, {"runningCount": 0, "desiredCount": 1, "pendingCount": 1}
    )
    monkeypatch.setattr(ee, "_get_openserp_alb_dns", lambda: "10.0.0.5")
    monkeypatch.setattr(ee, "_probe_answers", lambda mod, url: True)
    monkeypatch.setattr(ee, "_patch_openserp_url", mock.MagicMock())
    ee._start_openserp_if_needed("phase3_enrich_data.py")
    ecs.update_service.assert_not_called()


def test_stuck_service_without_pending_is_forced(ee, events, monkeypatch):
    ecs = _ecs(
        monkeypatch, ee, {"runningCount": 0, "desiredCount": 1, "pendingCount": 0}
    )
    monkeypatch.setattr(ee, "_get_openserp_alb_dns", lambda: "10.0.0.5")
    monkeypatch.setattr(ee, "_probe_answers", lambda mod, url: True)
    monkeypatch.setattr(ee, "_patch_openserp_url", mock.MagicMock())
    ee._start_openserp_if_needed("phase3_enrich_data.py")
    assert ecs.update_service.call_args.kwargs["forceNewDeployment"] is True
    assert any(e[1] == "forced_deployment" for e in events)


def test_start_timeout_is_observed(ee, events, monkeypatch):
    _ecs(monkeypatch, ee, {"runningCount": 0, "desiredCount": 0})
    monkeypatch.setattr(ee, "_get_openserp_alb_dns", lambda: "")
    _down(monkeypatch, ee)
    with pytest.raises(_Down, match="12 minutes"):
        ee._start_openserp_if_needed("phase3_enrich_data.py")
    assert not any(e[1] == "start_timeout" for e in events)


@pytest.mark.parametrize("which", ["none", "no_ip", "error"])
def test_ip_discovery_failures_are_counted_warnings(ee, monkeypatch, which):
    ecs = mock.MagicMock()
    if which == "none":
        ecs.list_tasks.return_value = {"taskArns": []}
    elif which == "no_ip":
        ecs.list_tasks.return_value = {"taskArns": ["a"]}
        ecs.describe_tasks.return_value = {"tasks": [{"attachments": []}]}
    else:
        ecs.list_tasks.side_effect = RuntimeError("x")
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: ecs)
    warns = []
    monkeypatch.setattr(ee, "observe_warn_counted", lambda *a, **k: warns.append(k))
    assert ee._get_openserp_alb_dns() == ""
    assert len(warns) == 1 and warns[0]["note"]


def test_unreadable_index_stops_the_run(ee, monkeypatch, tmp_path):
    from src.utils.stop_cause import RecordCorrupt

    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    monkeypatch.setattr(ee, "_download_s3_file", lambda *a, **k: None)
    (tmp_path / "output" / "events").mkdir(parents=True)
    from src.utils.book_manifest import MANIFESTED_ENTITY_TYPES

    for sub in MANIFESTED_ENTITY_TYPES:
        (tmp_path / "output" / sub).mkdir(parents=True, exist_ok=True)
        (tmp_path / "output" / sub / "index.json").write_text("{not json")
    errors = []
    monkeypatch.setattr(ee, "observe_error", lambda *a, **k: errors.append((a, k)))
    with pytest.raises(RecordCorrupt):
        ee._indexed_keys(mock.MagicMock())
    assert errors and errors[0][0][1] == "index_unreadable" and errors[0][1]["note"]


def test_missing_index_is_still_skipped(ee, monkeypatch, tmp_path):
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    monkeypatch.setattr(ee, "_download_s3_file", lambda *a, **k: None)
    assert ee._indexed_keys(mock.MagicMock()) == set()


def _submit_setup(ee, monkeypatch, claim_result, claimed=False):
    monkeypatch.setattr(ee, "_attempt_claimed", claimed)
    claim = mock.MagicMock(return_value=claim_result)
    monkeypatch.setattr(ee, "_claim_enrich_attempt", claim)
    monkeypatch.setattr(ee, "_remove_lock", mock.MagicMock())
    monkeypatch.setattr(ee, "_acquire_nat_lease", mock.MagicMock())
    monkeypatch.setattr(ee, "_prepare_task", mock.MagicMock())
    monkeypatch.setattr(ee, "BackgroundSync", mock.MagicMock())
    monkeypatch.setattr(ee, "_run_child", lambda *a, **k: mock.MagicMock(returncode=0))
    monkeypatch.setattr(ee, "_settle_phase2_task", mock.MagicMock())
    return claim


def test_submit_only_claims_attempt_when_not_prepared(ee, monkeypatch):
    claim = _submit_setup(ee, monkeypatch, True)
    ee.run_submit_only("phase3_enrich_data.py", [])
    claim.assert_called_once()


def test_submit_only_over_cap_does_not_run(ee, monkeypatch):
    _submit_setup(ee, monkeypatch, False)
    with pytest.raises(SystemExit) as exc:
        ee.run_submit_only("phase3_enrich_data.py", [])
    assert exc.value.code == 0
    ee._prepare_task.assert_not_called()
    ee._remove_lock.assert_called_once()


def test_submit_only_no_double_claim(ee, monkeypatch):
    claim = _submit_setup(ee, monkeypatch, True)
    ee.run_submit_only("phase3_enrich_data.py", [], prepared=True)
    claim.assert_not_called()
    claim = _submit_setup(ee, monkeypatch, True, claimed=True)
    ee.run_submit_only("phase3_enrich_data.py", [])
    claim.assert_not_called()


def test_running_service_waits_the_start_limit(ee, events, monkeypatch):
    """A task another run is still booting gets the same 12 minutes, not one minute."""
    _ecs(monkeypatch, ee, {"runningCount": 1, "desiredCount": 1})
    calls = []
    monkeypatch.setattr(ee, "_get_openserp_alb_dns", lambda: calls.append(1) or "")
    _down(monkeypatch, ee)
    with pytest.raises(_Down, match="running task but it is not usable"):
        ee._start_openserp_if_needed("phase3_enrich_data.py")
    assert len(calls) == ee.OPENSERP_START_TRIES == 72


def test_public_or_garbage_ip_is_never_probed_or_patched(ee, monkeypatch):
    probed = mock.MagicMock()
    monkeypatch.setattr(ee, "_probe_answers", probed)
    patched = mock.MagicMock()
    monkeypatch.setattr(ee, "_patch_openserp_url", patched)
    for ip in ("8.8.8.8", "evil.example.com", "10.0.0.1/../x"):
        monkeypatch.setattr(ee, "_get_openserp_alb_dns", lambda ip=ip: ip)
        assert "not a private IP" in ee._wait_openserp_ready(tries=2)
    probed.assert_not_called()
    patched.assert_not_called()
    monkeypatch.undo()  # restore the real _patch_openserp_url
    with pytest.raises(ValueError, match="not a private IP"):
        ee._patch_openserp_url("8.8.8.8")


def test_probe_does_not_follow_redirects(ee):
    req = mock.MagicMock()
    req.get.return_value.status_code = 200
    assert ee._probe_answers(req, "http://10.0.0.5:7001/") is True
    assert req.get.call_args.kwargs == {"timeout": 5, "allow_redirects": False}


def _held_env(ee, monkeypatch):
    from src.utils import stop_cause

    seen = {}
    monkeypatch.setattr(
        ee,
        "_queue_followup",
        lambda c, r, **k: seen.update(cause=c, reason=r) or "HELD",
    )
    monkeypatch.setattr(ee, "_attempt_counts", lambda: seen.update(counted=True))
    monkeypatch.setattr(ee, "_notify_failure", lambda *a: seen.update(notify=a))
    monkeypatch.setattr(ee, "_remove_lock", lambda ps: seen.update(lock=ps))
    monkeypatch.setattr(ee, "_release_nat_lease", lambda: seen.update(nat=True))
    return seen, stop_cause


def test_corrupt_inputs_in_prepare_task_hold_the_book(ee, monkeypatch):
    seen, stop_cause = _held_env(ee, monkeypatch)

    def corrupt(_):
        raise stop_cause.RecordCorrupt("output/events/x.json", "bad json")

    monkeypatch.setattr(ee, "_download_inputs", corrupt)
    with pytest.raises(SystemExit) as ex:
        ee._download_inputs_or_hold("phase3_enrich_data.py")
    assert ex.value.code == stop_cause.EXIT_DATA_CORRUPT
    assert seen["cause"] == "failure" and "x.json" in seen["reason"]
    assert seen["lock"] == "phase3_enrich_data.py" and seen["nat"] is True
    assert seen["notify"][1] == stop_cause.EXIT_DATA_CORRUPT
    assert "HELD" in seen["notify"][2]


def test_prepare_task_reaches_the_hold(ee, monkeypatch):
    seen, stop_cause = _held_env(ee, monkeypatch)
    for name in (
        "_adopt_lock", "_start_item_attempts_run", "_ensure_nat_if_needed",
        "_clear_title_cache_if_reprocess", "_load_secrets", "_preflight_schema_upgrade",
        "_preflight_balance_check", "_preflight_credit_check",
        "_preflight_notification_subscriptions", "_preflight_runtime_tables",
        "_patch_config", "_start_openserp_if_needed", "_setup_symlinks",
    ):  # fmt: skip
        monkeypatch.setattr(ee, name, lambda *a, **k: None)
    monkeypatch.setattr(ee.WORKDIR.__class__, "mkdir", lambda *a, **k: None)

    def corrupt(_):
        raise stop_cause.RecordCorrupt("output/events/index.json", "ValueError")

    monkeypatch.setattr(ee, "_download_inputs", corrupt)
    monkeypatch.setattr(ee, "_stamp_schema_versions", mock.MagicMock())
    with pytest.raises(SystemExit) as ex:
        ee._prepare_task("phase3_enrich_data.py")
    assert ex.value.code == stop_cause.EXIT_DATA_CORRUPT
    ee._stamp_schema_versions.assert_not_called()


def test_corrupt_inputs_in_retrieve_resume_hold_the_book(ee, monkeypatch):
    seen, stop_cause = _held_env(ee, monkeypatch)
    import src.utils.job_queue as jq

    monkeypatch.setattr(jq, "update_job_status", lambda *a: None)
    monkeypatch.setattr(ee, "_download_s3_prefix", lambda *a: None)
    monkeypatch.setattr(ee, "_s3_client", lambda: None)
    monkeypatch.setattr(ee, "_cache_batch_answers", lambda b: None)
    monkeypatch.setattr(ee, "_begin_phase3_resume", lambda ps: True)

    def corrupt(_):
        raise stop_cause.RecordCorrupt("output/events/x.json", "bad")

    monkeypatch.setattr(ee, "_download_inputs", corrupt)
    with pytest.raises(SystemExit) as ex:
        ee._load_retrieved_answers("phase3_enrich_data.py", "b1")
    assert ex.value.code == stop_cause.EXIT_DATA_CORRUPT
    assert seen["lock"] == "phase3_enrich_data.py"
    assert ee._current_resume_batch == ""


def test_corrupt_hold_still_notifies_and_unlocks_when_queue_fails(ee, monkeypatch):
    seen, stop_cause = _held_env(ee, monkeypatch)
    monkeypatch.setattr(
        ee,
        "_queue_followup",
        lambda c, r, **k: (_ for _ in ()).throw(RuntimeError("q")),
    )
    with pytest.raises(RuntimeError):
        ee._hold_corrupt_inputs("phase3_enrich_data.py", ValueError("x"))
    assert seen["lock"] and seen["nat"]

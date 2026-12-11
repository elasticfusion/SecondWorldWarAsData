"""A replaced OpenSERP task is followed, not taken for an outage (owner 2026-12-11).

The ECS service replaced its OpenSERP task at 05:27 during a Phase 3 run; the new task had a new
private IP and the phase kept sending to the old one: 567 citations counted "backend down" and the
phase stopped at 12:05. ``openserp_client.rediscover`` asks ECS for the running task's address and
``current_url`` gives every later request the new one; the phase stops only when no healthy task
is found.
"""

from unittest import mock

import pytest

from src.utils import grok_models, openserp_client as oc

OLD, NEW = "http://10.0.21.230:7001", "http://10.0.22.214:7001"


@pytest.fixture
def on_ecs(monkeypatch):
    """An ECS task whose OpenSERP service now runs at NEW (healthy)."""
    monkeypatch.setenv("ECS_CONTAINER_METADATA_URI_V4", "http://169.254.170.2/v4/x")
    monkeypatch.setenv("ENV_NAME", "dev")
    monkeypatch.setattr(oc, "_get_ecs_client", lambda region: mock.Mock())
    monkeypatch.setattr(oc, "_get_task_url", lambda cluster, service, ecs: NEW)
    healthy = {NEW}
    monkeypatch.setattr(oc, "_health_check", lambda url: url in healthy)
    return healthy


def test_the_new_address_is_found_and_used_by_later_requests(on_ecs, caplog):
    assert oc.current_url(OLD) == OLD
    assert oc.rediscover(OLD) == NEW
    assert oc.current_url(OLD) == NEW
    assert "openserp.address_changed status=ok" in caplog.text


def test_nothing_changes_off_ecs(monkeypatch):
    monkeypatch.delenv("ECS_CONTAINER_METADATA_URI_V4", raising=False)
    assert oc.rediscover(OLD) == "" and oc.current_url(OLD) == OLD


def test_the_same_or_an_unhealthy_task_is_not_a_new_address(on_ecs, monkeypatch):
    assert oc.rediscover(NEW) == ""  # the task did not change
    on_ecs.clear()  # the new task does not answer /health
    assert oc.rediscover(OLD) == "" and oc.current_url(OLD) == OLD


def test_a_failed_ecs_lookup_is_said_and_never_raises(on_ecs, monkeypatch, caplog):
    def boom(cluster, service, ecs):
        raise RuntimeError("AccessDenied")

    monkeypatch.setattr(oc, "_get_task_url", boom)
    assert oc.rediscover(OLD) == ""
    assert "openserp.rediscover_failed status=warn" in caplog.text


# --- the phase follows the new task instead of stopping ------------------------------------


def test_the_enrichment_breaker_follows_a_replaced_task(on_ecs, monkeypatch):
    from src.enrichment import openserp_enrichment as oe

    oe.reset_circuit()
    monkeypatch.setattr(oe, "_last_url", OLD)
    monkeypatch.setattr(oe, "_openserp_reachable", lambda url: url == NEW)
    for _ in range(oe._CIRCUIT_BREAKER_THRESHOLD):
        assert oe._breaker_record_failure() is False  # no stop
    assert oc.current_url(OLD) == NEW


def test_the_enrichment_breaker_still_stops_when_no_task_answers(on_ecs, monkeypatch):
    from src.enrichment import openserp_enrichment as oe

    on_ecs.clear()
    oe.reset_circuit()
    monkeypatch.setattr(oe, "_last_url", OLD)
    monkeypatch.setattr(oe, "_openserp_reachable", lambda url: False)
    with pytest.raises(grok_models.ServiceUnreachable):
        for _ in range(oe._CIRCUIT_BREAKER_THRESHOLD):
            oe._breaker_record_failure()
    grok_models.clear_transient_stop()


def test_a_step_that_starts_after_the_replacement_uses_the_new_task(
    on_ecs, monkeypatch
):
    from src.enrichment import openserp_enrichment as oe

    monkeypatch.setattr(oe, "_openserp_reachable", lambda url: url == NEW)
    assert oe._reset_and_check_reachable(OLD) is True


def test_a_search_is_sent_to_the_current_address(on_ecs, monkeypatch):
    from src.enrichment import openserp_enrichment as oe

    oc.rediscover(OLD)
    sent = []

    def fetch(service, url, **k):
        sent.append(url)
        raise RuntimeError("stop here")

    monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", fetch)
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(Exception):
        oe._live_search("Omaha Beach", OLD, 5, 0, {"rate_limit_seconds": 0})
    assert sent and sent[0].startswith(NEW)


def test_the_bibliography_breaker_closes_when_the_task_moved(
    on_ecs, monkeypatch, caplog
):
    from src.enrichment import bibliography_resolver as br

    br._openserp_answered()
    monkeypatch.setitem(br._openserp_sent_to, "url", OLD)
    for _ in range(br._OPENSERP_BREAKER_THRESHOLD):
        br._openserp_transport_failed("ConnectionError", None)
    assert not br._openserp_breaker_open()
    assert "bib.openserp_breaker_open" not in caplog.text
    assert oc.current_url(OLD) == NEW


def test_another_address_is_never_redirected(on_ecs):
    """The override is for the address that failed only (review 2026-12-11)."""
    oc.rediscover(OLD)
    assert oc.current_url(OLD) == NEW
    assert oc.current_url("http://localhost:7001") == "http://localhost:7001"


def test_starting_or_stopping_openserp_forgets_the_found_address(on_ecs):
    oc.rediscover(OLD)
    oc.stop_openserp({"aws": {"enabled": False}})
    assert oc.current_url(OLD) == OLD


@pytest.mark.parametrize(
    "address", ["http://169.254.169.254:7001", "http://8.8.8.8:7001"]
)
def test_an_address_that_is_not_private_is_refused(
    on_ecs, monkeypatch, caplog, address
):
    monkeypatch.setattr(oc, "_get_task_url", lambda cluster, service, ecs: address)
    on_ecs.add(address)
    assert oc.rediscover(OLD) == "" and oc.current_url(OLD) == OLD
    assert "openserp.rediscover_refused status=warn" in caplog.text


def test_the_map_search_tool_is_given_the_current_address(
    on_ecs, monkeypatch, tmp_path
):
    from src.extraction import openserp_maps as om

    oc.rediscover(OLD)
    seen = []

    def run(cmd, **k):
        seen.append(cmd)
        raise RuntimeError("stop here")

    monkeypatch.setattr(om.subprocess, "run", run)
    try:
        om.search_with_openserp("Omaha Beach", "1944-06-06", openserp_url=OLD)
    except Exception:  # noqa: BLE001 - only the command matters here
        pass
    assert seen and seen[0][seen[0].index("-openserp") + 1] == NEW

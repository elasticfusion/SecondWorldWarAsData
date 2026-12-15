"""When OpenSERP's search engines block the NAT's IP, Phase 3 backs off (owner 2026-12-13, 1-3).

Seen 2026-12-13: after ~80 min of searching Google CAPTCHAs and Ecosia answers "blocked"; every
engine's breaker opens, OpenSERP's /health turns unhealthy, ECS replaced the task 3 times (same
NAT IP: no help), the run stopped (exit 81, connectivity) and the hourly reconcile relaunched it
straight back into the block, paying the map step's Grok calls again each time. Now:
1. searches are spaced 20 s and OpenSERP's own /goto resolving is off (config / compute.yaml);
2. ECS checks OpenSERP's liveness (/ready), not its engines (/health);
3. a connectivity stop caused by OpenSERP waits ``queue.search_block_retry_hours`` (6 h), and its
   alert names OpenSERP, not Grok.
"""

import json
import time

import pytest

from src.utils import pending_queue as pq
from src.utils import stop_cause
from tests.test_queue_deferral import TABLE, _deferred, table  # noqa: F401 - fixture
from tests.test_spot_ladder import _compute

OPENSERP_STOP = "openserp: 5 consecutive failed searches and the health check failed"


# --- 3. the stop says which service stopped it ------------------------------------------------


def test_a_stop_records_its_cause_and_detail_for_the_wrapper(tmp_path, monkeypatch):
    path = tmp_path / ".stop_detail.json"
    monkeypatch.setenv(stop_cause.STOP_DETAIL_ENV, str(path))
    stop_cause.record_stop("connectivity", OPENSERP_STOP)
    assert stop_cause.read_stop(path) == {
        "cause": "connectivity",
        "detail": OPENSERP_STOP,
    }


def test_without_the_path_nothing_is_written_and_a_missing_file_reads_empty(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(stop_cause.STOP_DETAIL_ENV, raising=False)
    stop_cause.record_stop("connectivity", "x")  # no error
    assert stop_cause.read_stop(tmp_path / "none.json") == {}
    (tmp_path / "bad.json").write_text("not json")
    assert stop_cause.read_stop(tmp_path / "bad.json") == {}


def test_run_main_records_an_openserp_stop_and_names_openserp_not_grok(
    tmp_path, monkeypatch, caplog
):
    from src.utils import grok_models

    path = tmp_path / ".stop_detail.json"
    monkeypatch.setenv(stop_cause.STOP_DETAIL_ENV, str(path))

    def main():
        raise grok_models.ServiceUnreachable(OPENSERP_STOP)

    assert stop_cause.run_main(main) == stop_cause.EXIT_CONNECTIVITY
    assert stop_cause.read_stop(path)["detail"] == OPENSERP_STOP
    assert "OpenSERP stopped answering" in caplog.text
    assert "Grok (api.x.ai) was unreachable" not in caplog.text


@pytest.mark.parametrize(
    "detail, blocked",
    [
        (OPENSERP_STOP, True),
        ("OpenSERP: health check failed", True),
        ("grok: timed out", False),
        ("", False),
    ],
)
def test_only_an_openserp_stop_is_a_search_block(detail, blocked):
    assert stop_cause.is_search_block(detail) is blocked
    assert pq.is_search_block("connectivity", detail) is blocked
    assert pq.is_search_block("funding", detail) is False


# --- 3. the queue waits longer for a search block ---------------------------------------------


def test_a_search_block_holds_every_book_for_six_hours(table):  # noqa: F811
    now = time.time()
    _deferred(table, "Utah", "connectivity", OPENSERP_STOP)
    pq.queue_enrich(table, "Omaha")
    assert (
        pq.runnable_books(table, "enrich", 50, now=now + 2 * 3600) == []
    )  # not hourly
    assert pq.runnable_books(table, "enrich", 50, now=now + 6 * 3600 + 60) == [
        "Omaha",
        "Utah",
    ]


def test_a_grok_outage_still_retries_after_the_usual_minutes(table):  # noqa: F811
    now = time.time()
    _deferred(table, "Utah", "connectivity", "the phase exited 81 (connectivity)")
    assert pq.runnable_books(table, "enrich", 50, now=now + 51 * 60) == ["Utah"]


def test_the_wait_is_configurable_and_a_bad_value_falls_back_loudly(caplog):
    assert pq.search_block_retry_hours({"queue": {"search_block_retry_hours": 2}}) == 2
    assert (
        pq.search_block_retry_hours({"queue": {"search_block_retry_hours": "x"}}) == 6
    )
    assert "bad_search_block_retry_hours" in caplog.text
    assert (
        pq.source_outage_retry_hours({"queue": {}}) == 24
    )  # the shared helper, unchanged


# --- 3. the wrapper defers with the detail and says what happens next ----------------------------


def test_the_wrapper_defers_an_openserp_stop_with_its_detail(monkeypatch, tmp_path):
    import ecs_entrypoint as ee

    detail = tmp_path / ".stop_detail.json"
    detail.write_text(json.dumps({"cause": "connectivity", "detail": OPENSERP_STOP}))
    monkeypatch.setattr(ee, "_STOP_DETAIL", detail)
    seen = {}
    monkeypatch.setattr(
        ee,
        "_queue_followup",
        lambda cause, reason, **k: seen.update(cause=cause, reason=reason) or "",
    )
    ee._defer_on_stop_cause(stop_cause.EXIT_CONNECTIVITY)
    assert seen == {"cause": "connectivity", "reason": OPENSERP_STOP}


def test_the_alert_names_openserp_and_the_retry_time():
    from src.utils import pending_queue

    text = pending_queue.deferred_next_step(
        "Utah", "connectivity", "connectivity", OPENSERP_STOP
    )
    assert "OpenSERP's search engines stopped answering" in text and "6 h" in text
    plain = pending_queue.deferred_next_step(
        "Utah", "connectivity", "connectivity", "grok: down"
    )
    assert "hourly reconcile retries" in plain


def test_each_phase_run_clears_the_previous_stop_detail(monkeypatch, tmp_path):
    import ecs_entrypoint as ee

    stale = tmp_path / ".stop_detail.json"
    stale.write_text("{}")
    monkeypatch.setattr(ee, "_STOP_DETAIL", stale)
    started = {}

    class _Proc:
        returncode = 0

        def wait(self):
            return 0

    def popen(cmd, cwd, env):
        started["env"] = env
        assert not stale.exists()  # cleared before the phase starts
        return _Proc()

    monkeypatch.setattr(ee.subprocess, "Popen", popen)
    ee._run_child(["true"], {"A": "1"})
    assert started["env"][stop_cause.STOP_DETAIL_ENV] == str(stale)


# --- 1 + 2. OpenSERP: liveness health check, its own /goto resolving off -----------------------


@pytest.mark.parametrize("task_def", ["OpenSerpTaskDef", "OpenSerpWorkerTaskDef"])
def test_ecs_checks_openserps_liveness_and_its_resolving_is_off(task_def):
    containers = _compute()[task_def]["Properties"]["ContainerDefinitions"]
    (box,) = [c for c in containers if c["Name"] == "openserp"]
    check = " ".join(box["HealthCheck"]["Command"])
    assert "/ready" in check and "/health" not in check
    env = {e["Name"]: e["Value"] for e in box["Environment"]}
    assert env["OPENSERP_GOOGLE_RESOLVE_URLS"] == "false"


def test_a_later_grok_stop_does_not_cut_the_search_blocks_wait_short(
    table,
):  # noqa: F811
    now = time.time()
    _deferred(table, "Utah", "connectivity", OPENSERP_STOP)
    _deferred(table, "Omaha", "connectivity", "the phase exited 81 (connectivity)")
    assert pq.runnable_books(table, "enrich", 50, now=now + 2 * 3600) == []


def test_a_stop_detail_of_another_cause_is_not_used(monkeypatch, tmp_path):
    import ecs_entrypoint as ee

    detail = tmp_path / ".stop_detail.json"
    detail.write_text(json.dumps({"cause": "funding", "detail": OPENSERP_STOP}))
    monkeypatch.setattr(ee, "_STOP_DETAIL", detail)
    seen = {}
    monkeypatch.setattr(
        ee,
        "_queue_followup",
        lambda cause, reason, **k: seen.update(reason=reason) or "",
    )
    ee._defer_on_stop_cause(stop_cause.EXIT_CONNECTIVITY)
    assert seen["reason"] == "the phase exited 81 (connectivity)"

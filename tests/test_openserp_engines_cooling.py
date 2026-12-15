"""A step start that finds OpenSERP up but every engine's breaker open waits for the engines'
recovery and searches on, instead of stopping the run (2026-12-13: a 2 h 49 m Phase 3 run stopped
on one /health 503 three minutes after OpenSERP's breakers were due to retry; OpenSERP re-arms an
open breaker only on a request, so /health alone never recovers). A really-down OpenSERP still
stops the run."""

from unittest import mock

import pytest

import src.enrichment.openserp_enrichment as oe
from src.utils import grok_models


def _health(status=503, engines=None, json_error=False):
    resp = mock.Mock(status_code=status)
    if json_error:
        resp.json.side_effect = ValueError("not json")
    else:
        resp.json.return_value = {"status": "unhealthy", "engines": engines or []}
    return resp


OPEN = [
    {"name": "google", "initialized": True, "status": "circuit_open"},
    {"name": "duckduckgo", "initialized": True, "status": "circuit_open"},
    {"name": "ecosia", "initialized": True, "status": "circuit_open"},
]


@pytest.mark.parametrize(
    "resp, cooling",
    [
        (_health(503, OPEN), True),
        # an engine that never initialized cannot recover by waiting; the others still cool
        (
            _health(
                503,
                OPEN[:1]
                + [{"name": "x", "initialized": False, "status": "not_initialized"}],
            ),
            True,
        ),
        (
            _health(
                503, [{"name": "x", "initialized": False, "status": "not_initialized"}]
            ),
            False,
        ),
        (
            _health(
                503, OPEN[:1] + [{"name": "d", "initialized": True, "status": "ready"}]
            ),
            False,
        ),
        (_health(503, []), False),  # no engines listed: not provably cooling
        (_health(503, json_error=True), False),  # a proxy's 503 page, not OpenSERP
        (_health(200, OPEN), False),  # healthy is not "cooling"
        (_health(502, OPEN), False),
    ],
)
def test_only_an_answering_openserp_with_every_breaker_open_is_cooling(
    monkeypatch, resp, cooling
):
    monkeypatch.setattr(oe.requests, "get", lambda *a, **k: resp)
    assert oe._engines_cooling("http://o:7001") is cooling


def test_no_answer_is_not_cooling(monkeypatch):
    def refused(*a, **k):
        raise oe.requests.ConnectionError("refused")

    monkeypatch.setattr(oe.requests, "get", refused)
    assert oe._engines_cooling("http://o:7001") is False


@pytest.fixture
def prelude(monkeypatch):
    monkeypatch.setattr(oe, "_engine_cooldown_waits_taken", [0])
    monkeypatch.setattr(oe, "reset_circuit", lambda: None)
    monkeypatch.setattr(oe, "_openserp_reachable", lambda url: False)
    monkeypatch.setattr(oe.openserp_client, "rediscover", lambda url: "")
    monkeypatch.setattr(oe.openserp_client, "current_url", lambda url: url)
    slept = []
    monkeypatch.setattr("time.sleep", slept.append)
    warn = mock.Mock()
    monkeypatch.setattr(oe, "observe_warn_counted", warn)
    return slept, warn


def test_cooling_engines_are_waited_on_and_the_step_goes_on(monkeypatch, prelude):
    slept, warn = prelude
    monkeypatch.setattr(oe, "_openserp_health", lambda url: "cooling")
    before = oe.get_metrics().get("engine_cooldown_waits", 0)
    assert oe._reset_and_check_reachable("http://o:7001") is True
    assert slept == [120.0]  # > OpenSERP's 60 s RecoveryTimeout
    assert warn.call_args.args[:2] == ("openserp", "engines_cooling")
    assert "NAT" in warn.call_args.kwargs["note"]  # says what to check when it repeats
    assert oe.get_metrics()["engine_cooldown_waits"] == before + 1


def test_a_down_openserp_still_stops_the_run(monkeypatch, prelude):
    slept, _warn = prelude
    monkeypatch.setattr(oe, "_openserp_health", lambda url: "down")
    with pytest.raises(grok_models.ServiceUnreachable):
        oe._reset_and_check_reachable("http://o:7001")
    assert slept == []  # no wait for a service that does not answer


def test_the_wait_is_soft_coded_and_bounded(monkeypatch):
    monkeypatch.setattr(
        oe, "_openserp_cfg", lambda: {"engine_cooldown_wait_seconds": 300}
    )
    assert oe._engine_cooldown_wait_seconds() == 300.0
    monkeypatch.setattr(
        oe, "_openserp_cfg", lambda: {"engine_cooldown_wait_seconds": 99999}
    )
    assert oe._engine_cooldown_wait_seconds() <= 900
    monkeypatch.setattr(oe, "_openserp_cfg", lambda: {})
    assert oe._engine_cooldown_wait_seconds() == 120.0


def test_the_completion_summary_names_the_waits():
    from src.utils import phase3_summary as ps

    line = ps.search_line({"queries_issued": 10, "engine_cooldown_waits": 2})
    assert "2 waits for blocked engines to recover" in line


def test_a_recovery_between_the_two_probes_goes_on_without_a_wait(monkeypatch, prelude):
    slept, _warn = prelude
    monkeypatch.setattr(oe, "_openserp_health", lambda url: "healthy")
    assert oe._reset_and_check_reachable("http://o:7001") is True
    assert slept == []


def test_at_most_three_waits_per_run_then_a_lasting_block_stops_it(
    monkeypatch, prelude
):
    slept, _warn = prelude
    monkeypatch.setattr(oe, "_openserp_health", lambda url: "cooling")
    stops = []
    monkeypatch.setattr(oe, "_stop_openserp_down", stops.append)
    for _ in range(oe._ENGINE_COOLDOWN_WAITS_MAX + 1):
        oe._reset_and_check_reachable("http://o:7001")
    assert len(slept) == oe._ENGINE_COOLDOWN_WAITS_MAX
    assert stops == [
        "health check failed at http://o:7001 (engines still blocked after the cool-down waits)"
    ]


def test_a_new_run_gets_its_waits_back(monkeypatch):
    monkeypatch.setattr(oe, "_engine_cooldown_waits_taken", [3])
    oe.reset_metrics()
    assert oe._engine_cooldown_waits_taken[0] == 0


def test_the_probe_refuses_redirects_and_maps_states(monkeypatch):
    seen = {}

    def get(url, **kw):
        seen.update(kw)
        return _health(200)

    monkeypatch.setattr(oe.requests, "get", get)
    assert oe._openserp_health("http://o:7001") == "healthy"
    assert seen["allow_redirects"] is False and seen["timeout"] == 3
    assert oe._openserp_reachable("http://o:7001") is True
    monkeypatch.setattr(oe.requests, "get", lambda *a, **k: _health(503, OPEN))
    assert oe._openserp_health("http://o:7001") == "cooling"
    assert (
        oe._openserp_reachable("http://o:7001") is False
    )  # cooling is not healthy mid-run
    monkeypatch.setattr(oe.requests, "get", lambda *a, **k: _health(302))
    assert oe._openserp_health("http://o:7001") == "down"

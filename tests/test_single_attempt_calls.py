"""NOAA and Open-Meteo calls are ONE HTTP request each: a 429 reaches the caller's own policy and
every attempt counts against the run's cap and the limiter (no retries hidden in urllib3).
"""

import http.server
import threading
from types import SimpleNamespace

import pytest

import src.enrichment.noaa_weather as nw
from src.enrichment import weather_observations as wo
from src.utils import http_pool
from src.utils.min_interval import MinIntervalLimiter
from src.utils.search_cache import TRANSIENT
from tests.test_weather_observations import _isolated, _record  # noqa: F401


class _Resp:
    def __init__(self, status, headers=None, body=None):
        self.status_code = status
        self.headers = headers or {}
        self._body = body if body is not None else {"results": []}
        self.closed = 0
        self.url = "https://example.test/x"

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(str(self.status_code))

    def close(self):
        self.closed += 1


class _Session:
    def __init__(self, *statuses, headers=None):
        self.statuses, self.headers, self.calls, self.responses = (
            list(statuses),
            headers or {},
            0,
            [],
        )

    def request(self, method, url, **kw):
        status = self.statuses[min(self.calls, len(self.statuses) - 1)]
        self.calls += 1
        resp = _Resp(status, dict(self.headers))
        self.responses.append(resp)
        return resp


@pytest.fixture
def seam(monkeypatch):
    """Route recorded_fetch's session to a stub and keep fetch events off disk."""
    monkeypatch.setattr(fp_mod(), "record_fetch_event", lambda **k: None)

    def use(session):
        monkeypatch.setattr(
            http_pool, "get_session", lambda *a, **k: session
        )  # whichever flags are asked for
        return session

    return use


def fp_mod():
    import src.utils.fetch_provenance as fp

    return fp


# ---- the session --------------------------------------------------------------------------


def test_the_single_attempt_session_never_retries_anything():
    http_pool.close_session()
    retry = http_pool.single_attempt_session().get_adapter("https://x").max_retries
    assert retry.total == 0 and not retry.status_forcelist
    default = http_pool.get_session().get_adapter("https://x").max_retries
    assert default.total == 3 and 429 in default.status_forcelist
    assert http_pool.single_attempt_session() is http_pool.single_attempt_session()
    http_pool.close_session()


def test_a_real_429_and_503_each_cost_one_request_and_come_back_as_responses():
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(429 if self.path == "/rate" else 503)
            self.send_header("Retry-After", "30")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        s = http_pool.single_attempt_session()
        base = f"http://127.0.0.1:{srv.server_port}"
        assert s.get(base + "/rate", timeout=5).status_code == 429
        assert s.get(base + "/down", timeout=5).status_code == 503
    finally:
        srv.shutdown()
        srv.server_close()
        http_pool.close_session()
    assert hits == ["/rate", "/down"]  # not retried, not slept


# ---- NOAA -----------------------------------------------------------------------------------


def test_noaa_429_reaches_its_branch_and_every_attempt_counts_against_the_cap(
    seam, monkeypatch
):
    nw.reset_run_state()
    session = seam(_Session(429))
    slept = []
    monkeypatch.setattr(nw.time, "sleep", slept.append)
    monkeypatch.setattr(nw, "_rate_limit", lambda: None)
    assert nw._get("stations", "tok", {}) is TRANSIENT
    assert slept == [60] and session.calls == 1 and nw._calls == 1


def test_noaa_5xx_is_one_attempt_each_counted_and_the_cap_stops_the_run(
    seam, monkeypatch
):
    monkeypatch.setattr(nw, "_rate_limit", lambda: None)
    nw.reset_run_state()
    monkeypatch.setattr(nw, "_cap", 2)
    session = seam(_Session(503))
    for _ in range(5):
        assert nw._get("stations", "tok", {}) is TRANSIENT
    assert session.calls == 2 and nw._calls == 2 and nw.quota_left() == 0


@pytest.mark.parametrize("status", [200, 302, 400, 401, 404, 429, 500, 503])
def test_noaa_closes_the_response_whatever_the_status(seam, monkeypatch, status):
    nw.reset_run_state()
    monkeypatch.setattr(nw, "_rate_limit", lambda: None)
    monkeypatch.setattr(nw.time, "sleep", lambda s: None)
    monkeypatch.setattr(nw, "observe_error", lambda *a, **k: None)
    session = seam(_Session(status))
    nw._get("stations", "tok", {})
    assert session.responses[0].closed >= 1


# ---- Open-Meteo -----------------------------------------------------------------------------


def _want_run(tmp_path):
    _record(tmp_path)
    return tmp_path / "weather"


def test_open_meteo_429_with_retry_after_defers_through_the_limiter(
    tmp_path, seam, monkeypatch
):
    deferred, waits = [], []
    monkeypatch.setattr(
        wo,
        "_limiter",
        SimpleNamespace(wait=lambda: waits.append(1), defer=deferred.append),
    )
    session = seam(_Session(429, headers={"Retry-After": "30"}))
    wo.enrich_weather_observations(_want_run(tmp_path), "", 0, True)
    assert deferred == [30] and session.calls == 1 and waits == [1]


def test_open_meteo_retry_after_over_the_cap_halts_it_for_the_run(
    tmp_path, seam, monkeypatch
):
    for n in range(3):
        _record(tmp_path, f"{n}.json", date=f"1944-12-{10 + n}")
    errors = []
    monkeypatch.setattr(
        wo, "observe_error", lambda s, e, **k: errors.append((e, k["note"]))
    )
    session = seam(
        _Session(429, headers={"Retry-After": str(wo.OPEN_METEO_MAX_WAIT + 1)})
    )
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    assert session.calls == 1 and [e[0] for e in errors] == ["open_meteo_halted"]


def test_open_meteo_every_attempt_waits_for_the_limiter(tmp_path, seam, monkeypatch):
    for n in range(3):
        _record(tmp_path, f"{n}.json", date=f"1944-12-{10 + n}")
    waits = []
    monkeypatch.setattr(
        wo,
        "_limiter",
        SimpleNamespace(wait=lambda: waits.append(1), defer=lambda s: None),
    )
    session = seam(_Session(503))
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    assert session.calls == len(waits) >= 1


@pytest.mark.parametrize("status", [200, 400, 404, 429, 503])
def test_open_meteo_closes_the_response_whatever_the_status(
    tmp_path, seam, monkeypatch, status
):
    monkeypatch.setattr(wo, "_limiter", MinIntervalLimiter(0))
    session = seam(_Session(status))
    _record(tmp_path)
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    assert session.responses and all(r.closed >= 1 for r in session.responses)


def test_fetch_open_meteo_data_defaults_to_off():
    import inspect

    sig = inspect.signature(wo.enrich_weather_observations)
    assert sig.parameters["fetch_open_meteo_data"].default is False

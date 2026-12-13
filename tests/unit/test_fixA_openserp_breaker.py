"""OpenSERP circuit breaker (bibliography resolver), OpenSERP in source_outages, and a Grok
summarize error never cached as a URL-wide REJECT."""

import threading
from pathlib import Path
from unittest import mock

import pytest
import requests
import yaml

from src.enrichment import bibliography_resolver as br
from src.enrichment import openserp_enrichment as oe
from src.utils import service_outage, source_outages


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    service_outage.reset()
    monkeypatch.setattr(br, "_openserp_failures", 0)
    monkeypatch.setattr(br, "_openserp_open_until", 0.0)
    yield
    service_outage.reset()


def _search(entry, side_effect):
    with (
        mock.patch("src.utils.search_cache.get_cached", return_value=None),
        mock.patch("src.utils.search_cache.cache_result"),
        mock.patch.object(br, "get_session"),
        mock.patch(
            "src.utils.search_query_loader.render_search_queries", return_value=["q"]
        ),
        mock.patch.object(br, "_run_openserp_queries", side_effect=side_effect),
    ):
        return br._search_openserp_archive("ref", "http://x", None, entry)


def test_transport_failures_open_breaker_then_cooldown_closes_it():
    entry: dict = {}
    boom = br._OpenSerpTransportError("ConnectionError")
    with mock.patch("src.utils.outage_alert.observe_error") as err:
        for _ in range(br._OPENSERP_BREAKER_THRESHOLD):
            assert _search(entry, boom) is None
    assert err.call_count == 1  # one alert, when the breaker opens
    assert err.call_args.args[:2] == ("bib", "openserp_breaker_open")
    assert err.call_args.kwargs["note"]
    assert br._openserp_breaker_open()
    assert entry["_backend_down"] is True
    # while open: skipped (the search function is not called), still tagged
    skipped: dict = {}
    run = mock.Mock()
    assert _search(skipped, run) is None
    run.assert_not_called()
    assert skipped["_backend_down"] is True
    # after the cool-down it tries again, and an answer resets everything
    br._openserp_open_until = 0.0
    assert _search({}, lambda *a, **k: (None, True)) is None
    assert br._openserp_failures == 0
    assert not br._openserp_breaker_open()


def test_outage_reported_to_service_outage_scope():
    with service_outage.watch() as seen:
        _search({}, br._OpenSerpTransportError("OSError"))
    assert "openserp" in seen


def test_code_bug_does_not_disable_openserp():
    with pytest.raises(ValueError):
        _search({}, ValueError("our bug"))
    assert br._openserp_failures == 0
    assert not br._openserp_breaker_open()


def test_answer_resets_failure_streak():
    _search({}, br._OpenSerpTransportError("Timeout"))
    assert br._openserp_failures == 1
    _search({}, lambda *a, **k: (None, True))
    assert br._openserp_failures == 0


def test_openserp_in_source_outages():
    assert source_outages.SOURCES["openserp"] == "OpenSERP"
    assert "use_openserp" in source_outages._SWITCH["openserp"]
    assert source_outages.down_sources({"down": ["openserp", "bogus"]}) == ["openserp"]
    table = mock.Mock()
    table.get_item.return_value = {}
    since = source_outages.record(table, {"down": ["openserp"], "answered": []}, 100.0)
    assert since == {"openserp": 100.0}
    assert table.update_item.call_args.kwargs["Key"]["cache_key"] == (
        "source_outage#openserp"
    )
    table.reset_mock()
    source_outages.record(table, {"down": [], "answered": ["openserp"]}, 100.0)
    assert table.delete_item.call_args.kwargs["Key"] == {
        "cache_key": "source_outage#openserp"
    }


def test_summarize_error_is_retry_not_reject_and_claim_released():
    fetched = mock.Mock(
        source="live", content="<p>x</p>", url="http://p/", final_url=""
    )
    with (
        mock.patch("src.utils.url_fetch.fetch", return_value=fetched),
        mock.patch.object(oe, "_grok_summarize_html", side_effect=RuntimeError("503")),
        mock.patch("src.utils.url_registry.release") as release,
        mock.patch.object(oe, "_finalize_url") as fin,
        mock.patch.object(oe, "observe_warn_counted") as warn,
    ):
        out = oe._summarize_url_page("http://p/", "ctx", object())
    assert out == oe._RETRY_SENTINEL
    release.assert_called_once_with("http://p/")
    fin.assert_not_called()
    assert warn.call_args.kwargs["err"] == "RuntimeError"
    assert warn.call_args.kwargs["note"]


def test_process_positive_url_caches_no_reject_on_summarize_error():
    with (
        mock.patch.object(oe, "_url_verdict_cached", return_value=None),
        mock.patch.object(oe, "_verify_result", return_value=True),
        mock.patch.object(oe, "_summarize_url_page", return_value=oe._RETRY_SENTINEL),
        mock.patch.object(oe, "_cache_url_verdict") as cache,
    ):
        assert oe.process_positive_url("http://p/", "t", "s", "c", object()) is None
    assert all(c.args[1] != "REJECT" for c in cache.call_args_list)


def test_real_irrelevant_answer_still_finalizes():
    fetched = mock.Mock(
        source="live", content="<p>x</p>", url="http://p/", final_url=""
    )
    with (
        mock.patch("src.utils.url_fetch.fetch", return_value=fetched),
        mock.patch.object(oe, "_grok_summarize_html", return_value=None),
        mock.patch.object(oe, "_finalize_url") as fin,
    ):
        assert oe._summarize_url_page("http://p/", "ctx", object()) is None
    fin.assert_called_once()


# ---- review fixes 1-7 ----


def test_breaker_opens_exactly_once_under_threads():
    start = threading.Barrier(12)

    def one():
        start.wait()
        br._openserp_transport_failed("Timeout", {})

    with mock.patch("src.utils.outage_alert.observe_error") as err:
        ts = [threading.Thread(target=one) for _ in range(12)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    assert err.call_count == 1
    assert br._openserp_breaker_open()


def test_skip_while_open_reports_into_watch_scope():
    br._openserp_open_until = br.time.monotonic() + 100
    entry: dict = {}
    run = mock.Mock()
    with service_outage.watch() as seen:
        assert _search(entry, run) is None
    run.assert_not_called()
    assert "openserp" in seen
    assert entry["_backend_down"] is True


def test_all_non_200_is_a_failure_not_an_answer():
    br._openserp_failures = 2
    with mock.patch("src.utils.outage_alert.observe_error") as err:
        with service_outage.watch() as seen:
            assert _search({}, lambda *a, **k: (None, False)) is None
    assert "openserp" in seen
    assert err.call_count == 1  # the streak was not reset: the third failure opened it
    assert br._openserp_breaker_open()


def test_non_200_responses_in_fetch_return_none():
    resp = mock.Mock(status_code=503)
    with mock.patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp):
        assert br._openserp_fetch_results(object(), "http://x", "q") is None


@pytest.mark.parametrize("code", [429, 500, 502, 503])
def test_429_and_5xx_are_failures(code):
    resp = mock.Mock(status_code=code)
    with mock.patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp):
        assert br._openserp_fetch_results(object(), "http://x", "q") is None


@pytest.mark.parametrize("code", [400, 404, 422])
def test_permanent_4xx_is_a_genuine_miss_for_that_query(code):
    resp = mock.Mock(status_code=code)
    with mock.patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp):
        assert br._openserp_fetch_results(object(), "http://x", "q") == []


def test_permanent_4xx_run_is_no_outage_no_breaker_count_and_negative_cached():
    """One citation whose query OpenSERP rejects with 400: not an outage, a cached miss."""
    resp = mock.Mock(status_code=400)
    with (
        mock.patch("src.utils.search_cache.get_cached", return_value=None),
        mock.patch("src.utils.search_cache.cache_result") as cache,
        mock.patch.object(br, "get_session"),
        mock.patch(
            "src.utils.search_query_loader.render_search_queries", return_value=["q"]
        ),
        mock.patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp),
        mock.patch("time.sleep"),
        mock.patch("src.utils.outage_alert.observe_error") as err,
    ):
        entry: dict = {}
        with service_outage.watch() as seen:
            assert br._search_openserp_archive("ref", "http://x", None, entry) is None
    assert "openserp" not in seen
    assert br._openserp_failures == 0 and not br._openserp_breaker_open()
    assert "_backend_down" not in entry
    err.assert_not_called()
    cache.assert_called_once()  # the genuine miss is negative-cached
    assert cache.call_args.args[:3] == ("openserp_archive", "ref", None)


def test_5xx_run_is_still_an_outage():
    resp = mock.Mock(status_code=503)
    with (
        mock.patch("src.utils.search_cache.get_cached", return_value=None),
        mock.patch("src.utils.search_cache.cache_result") as cache,
        mock.patch.object(br, "get_session"),
        mock.patch(
            "src.utils.search_query_loader.render_search_queries", return_value=["q"]
        ),
        mock.patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp),
        mock.patch("time.sleep"),
    ):
        with service_outage.watch() as seen:
            assert br._search_openserp_archive("ref", "http://x", None, {}) is None
    assert "openserp" in seen and br._openserp_failures == 1
    cache.assert_not_called()


def test_fetch_transport_error_becomes_openserp_error():
    with mock.patch(
        "src.utils.fetch_provenance.recorded_fetch",
        side_effect=requests.ConnectionError("x"),
    ):
        with pytest.raises(br._OpenSerpTransportError, match="ConnectionError"):
            br._openserp_fetch_results(object(), "http://x", "q")


def test_grok_requests_error_does_not_count_against_openserp():
    resp = mock.Mock(status_code=200)
    resp.json.return_value = {"results": [{"url": "http://u", "title": "t"}]}
    with (
        mock.patch("src.utils.fetch_provenance.recorded_fetch", return_value=resp),
        mock.patch("time.sleep"),
        mock.patch.object(
            br, "_verify_openserp_results", side_effect=requests.ConnectionError("grok")
        ),
        mock.patch("src.utils.search_cache.get_cached", return_value=None),
        mock.patch.object(br, "get_session"),
        mock.patch(
            "src.utils.search_query_loader.render_search_queries", return_value=["q"]
        ),
    ):
        with pytest.raises(requests.ConnectionError):
            br._search_openserp_archive("ref", "http://x", object(), {})
    assert br._openserp_failures == 0
    assert not br._openserp_breaker_open()


def test_cache_hit_served_while_breaker_open():
    br._openserp_open_until = br.time.monotonic() + 100
    with mock.patch("src.utils.search_cache.get_cached", return_value="http://c/"):
        assert br._search_openserp_archive("ref", "http://x", None, {}) == "http://c/"


@pytest.mark.parametrize(
    "raw,expected",
    [("", 300.0), ("45", 45.0), ("inf", 3600.0), ("1e9", 3600.0), ("0", 1.0)],
)
def test_cooldown_clamped(monkeypatch, raw, expected):
    monkeypatch.setenv("OPENSERP_BREAKER_COOLDOWN_S", raw)
    assert br._openserp_cooldown_s() == expected


@pytest.mark.parametrize("raw", ["abc", "nan"])
def test_cooldown_invalid_uses_default_and_warns(monkeypatch, raw):
    monkeypatch.setenv("OPENSERP_BREAKER_COOLDOWN_S", raw)
    with mock.patch.object(br, "observe_warn_counted") as warn:
        assert br._openserp_cooldown_s() == 300.0
    assert warn.call_args.args[:2] == ("bib", "openserp_cooldown_invalid")
    assert warn.call_args.kwargs["note"]


def test_switch_keys_exist_in_config_example():
    cfg = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "config.yaml.example").read_text()
    )
    for source, text in source_outages._SWITCH.items():
        dotted = text.split("set ")[1].split(":")[0].strip()
        node = cfg
        for part in dotted.split("."):
            assert part in node, f"{source}: {dotted} missing from config.yaml.example"
            node = node[part]

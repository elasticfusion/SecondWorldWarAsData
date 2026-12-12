"""E4: errors are never recorded as answers (NOAA, Wikimedia, unit nicknames)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.dedup import unit_key
from src.enrichment import noaa_weather as nw
from src.utils import service_outage, wikimedia_client as WC
from src.utils.search_cache import TRANSIENT


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    nw.reset_run_state()
    service_outage.reset()
    monkeypatch.setattr(nw, "_rate_limit", lambda: None)
    monkeypatch.setattr(nw.time, "sleep", lambda s: None)
    yield
    nw.reset_run_state()
    service_outage.reset()


def _patch_fetch(monkeypatch, status):
    calls = []

    def fake(*a, **k):
        calls.append(1)
        return SimpleNamespace(status_code=status, json=lambda: {"results": []})

    monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", fake)
    return calls


@pytest.mark.parametrize("status", [401, 403])
def test_noaa_auth_halts_with_one_alert(monkeypatch, status):
    calls = _patch_fetch(monkeypatch, status)
    err = MagicMock()
    monkeypatch.setattr(nw, "observe_error", err)
    assert nw._get("stations", "bad", {}) is TRANSIENT
    assert nw._get("data", "bad", {}) is TRANSIENT
    assert len(calls) == 1  # no more calls after the auth failure
    assert err.call_count == 1
    assert "noaa_api_token" in err.call_args.kwargs["note"]
    assert nw.halted() == "auth"
    assert "noaa" in service_outage.this_run()["failed"]


def test_noaa_breaker_after_consecutive_5xx(monkeypatch):
    calls = _patch_fetch(monkeypatch, 503)
    err = MagicMock()
    monkeypatch.setattr(nw, "observe_error", err)
    for _ in range(nw.BREAKER_AFTER + 3):
        assert nw._get("data", "t", {}) is TRANSIENT
    assert len(calls) == nw.BREAKER_AFTER
    assert err.call_count == 1
    assert nw.halted() == "consecutive_failures"


def test_noaa_success_resets_streak(monkeypatch):
    seq = [503] * (nw.BREAKER_AFTER - 1) + [200] + [503] * (nw.BREAKER_AFTER - 1)
    it = iter(seq)
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch",
        lambda *a, **k: SimpleNamespace(status_code=next(it), json=lambda: {"ok": 1}),
    )
    for _ in seq:
        nw._get("data", "t", {})
    assert nw.halted() is None


def test_noaa_enrich_loop_stops_when_halted(tmp_path, monkeypatch):
    import json

    for i in range(4):
        (tmp_path / f"w{i}.json").write_text(
            json.dumps(
                {
                    "date": "1944-12-15",
                    "location": {"latitude": 50.0, "longitude": 5.0},
                }
            )
        )
    calls = _patch_fetch(monkeypatch, 401)
    monkeypatch.setattr(nw, "observe_error", MagicMock())
    monkeypatch.setattr("src.utils.search_cache.get_cached", lambda *a, **k: None)
    monkeypatch.setattr("src.utils.search_cache.cache_result", lambda *a, **k: None)
    monkeypatch.setattr(
        "src.utils.entity_records.load_record", lambda f, k: json.loads(f.read_text())
    )
    assert nw.enrich_weather_with_noaa(tmp_path, "tok") == 0
    assert len(calls) == 1


def _wiki(monkeypatch, status):
    monkeypatch.setattr(
        WC,
        "wikimedia_get",
        lambda *a, **k: SimpleNamespace(status_code=status, json=lambda: {}),
    )
    warn = MagicMock()
    monkeypatch.setattr("src.utils.observe.observe_warn_counted", warn)
    return warn


def test_wikimedia_404_is_genuine_miss(monkeypatch):
    warn = _wiki(monkeypatch, 404)
    assert WC.wikimedia_json_or_transient("p", "https://x", {}, "s") is None
    warn.assert_not_called()


@pytest.mark.parametrize("status", [400, 414])
def test_wikimedia_bad_subject_is_a_definite_miss(monkeypatch, status):
    warn = _wiki(monkeypatch, status)
    assert WC.wikimedia_json_or_transient("p", "https://x", {}, "subj") is None
    assert warn.call_args.args[1] == "bad_subject"
    assert warn.call_args.kwargs["http_status"] == status
    assert warn.call_args.kwargs["subject"] == "subj"


def test_wikimedia_401_is_auth_outage(monkeypatch):
    _wiki(monkeypatch, 401)
    assert WC.wikimedia_json_or_transient("p", "https://x", {}, "s") is TRANSIENT
    assert "wikimedia" in service_outage.this_run()["failed"]


def test_nicknames_missing_raises_and_is_not_cached(tmp_path, monkeypatch):
    err = MagicMock()
    monkeypatch.setattr("src.utils.observe.observe_error", err)
    unit_key._load_nicknames.cache_clear()
    p = tmp_path / "n.yaml"
    with pytest.raises(unit_key.NicknameTableError):
        unit_key._load_nicknames(str(p))
    assert err.call_count == 1
    p.write_text("nicknames:\n  Foo Bar: 1st Infantry Division\n")
    assert unit_key._load_nicknames(str(p)) == {"foo bar": "1st Infantry Division"}
    unit_key._load_nicknames.cache_clear()


def test_nicknames_corrupt_raises(tmp_path, monkeypatch):
    monkeypatch.setattr("src.utils.observe.observe_error", MagicMock())
    p = tmp_path / "n.yaml"
    p.write_text("nicknames: [unclosed\n")
    unit_key._load_nicknames.cache_clear()
    with pytest.raises(unit_key.NicknameTableError):
        unit_key._load_nicknames(str(p))


def test_nickname_path_is_repo_anchored(monkeypatch, tmp_path):
    monkeypatch.delenv("UNIT_NICKNAMES_PATH", raising=False)
    monkeypatch.chdir(tmp_path)  # CWD is irrelevant
    assert unit_key.NICKNAMES_PATH.is_file()
    assert unit_key.resolve_nickname("Screaming Eagles") == "101st Airborne Division"

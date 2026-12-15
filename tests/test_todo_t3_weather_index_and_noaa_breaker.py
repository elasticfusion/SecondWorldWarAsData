"""TODO review group t3: weather index saved per new key (B), NOAA circuit breaker (E)."""

import json
import os

os.environ.setdefault("S3_BUCKET", "test-bucket")

import pytest  # noqa: E402

import src.enrichment.noaa_weather as nw  # noqa: E402
import src.extraction.weather_central as wc  # noqa: E402


# --- B: index.json is written per new key, merged not overwritten ---------------------------
def _mention(place):
    return {"place_name": place, "date": "1944-06-06"}


def _disk_index(weather_dir):
    return json.loads((weather_dir / "index.json").read_text(encoding="utf-8"))


def _create(weather_dir, index, place):
    return wc._find_or_create_weather(
        _mention(place), weather_dir, index, weather_dir / "no_places", False, {}
    )


def test_each_new_key_is_on_disk_when_a_later_creation_crashes(tmp_path, monkeypatch):
    real = wc._create_new_weather_file
    calls = {"n": 0}

    def crash_on_third(*a, **k):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("boom after key 2")
        return real(*a, **k)

    monkeypatch.setattr(wc, "_create_new_weather_file", crash_on_third)
    index: dict = {}
    f1 = _create(tmp_path, index, "Omaha")
    f2 = _create(tmp_path, index, "Utah")
    with pytest.raises(RuntimeError):
        _create(tmp_path, index, "Gold")

    on_disk = _disk_index(tmp_path)
    assert len(on_disk) == 2
    assert set(on_disk.values()) == {f1.name, f2.name}
    assert f1.exists() and f2.exists()


def test_two_writers_do_not_lose_each_others_keys(tmp_path):
    # two chapters each loaded the (empty) index before either wrote
    index_a: dict = {}
    index_b: dict = {}
    fa = _create(tmp_path, index_a, "Omaha")
    fb = _create(tmp_path, index_b, "Utah")  # index_b is stale: knows nothing of Omaha

    on_disk = _disk_index(tmp_path)
    assert set(on_disk.values()) == {fa.name, fb.name}
    assert len(on_disk) == 2


def test_alias_key_pointing_at_an_existing_record_is_persisted(tmp_path, monkeypatch):
    """A second key for an existing record (canonical key after a legacy name key) is saved too."""
    index: dict = {}
    f1 = _create(tmp_path, index, "Omaha")
    (legacy_key,) = index  # the only key
    monkeypatch.setattr(
        wc,
        "_weather_keys",
        lambda *a, **k: ("other_name_key", legacy_key + "_canon"),
    )
    # the name key is in the index, the canonical key is not: the canonical key must be added
    index["other_name_key"] = f1.name
    again = wc._find_or_create_weather(
        _mention("Omaha"), tmp_path, index, tmp_path / "p", False, {}
    )
    assert again == f1
    assert _disk_index(tmp_path)[legacy_key + "_canon"] == f1.name


# --- E: NOAA circuit breaker ----------------------------------------------------------------
class _Resp:
    def __init__(self, status):
        self.status_code = status

    def json(self):
        return {}


@pytest.fixture
def noaa(monkeypatch, tmp_path):
    import src.utils.search_cache as sc
    import src.utils.fetch_provenance as fp
    from src.utils import service_outage

    monkeypatch.setitem(sc._backend, "b", sc._LocalBackend(tmp_path / "cache"))
    monkeypatch.setattr(nw, "_rate_limit", lambda: None)
    service_outage.reset()
    nw.reset_run_state()
    state = {"calls": 0, "errors": []}

    def fake_fetch(service, url, **kw):
        state["calls"] += 1
        return _Resp(503)

    monkeypatch.setattr(fp, "recorded_fetch", fake_fetch)
    monkeypatch.setattr(
        nw, "observe_error", lambda *a, **k: state["errors"].append((a, k))
    )
    yield state
    nw.reset_run_state()
    service_outage.reset()


def test_breaker_opens_after_breaker_after_failures_and_says_so(noaa):
    from src.utils.search_cache import TRANSIENT

    for _ in range(nw.BREAKER_AFTER - 1):
        assert nw._get("stations", "tok", {}) is TRANSIENT
    assert nw.halted() is None and noaa["errors"] == []

    assert nw._get("stations", "tok", {}) is TRANSIENT  # the BREAKER_AFTER-th failure
    assert nw.halted() == "consecutive_failures"
    assert noaa["calls"] == nw.BREAKER_AFTER
    assert len(noaa["errors"]) == 1
    (scope, event), fields = noaa["errors"][0]
    assert (scope, event) == ("noaa", "halted")
    assert fields["reason"] == "consecutive_failures"
    assert fields["streak"] == nw.BREAKER_AFTER
    assert "stopped for this run" in fields["note"]

    # after the breaker: no more NOAA calls, and no second alert
    for _ in range(10):
        assert nw._get("data", "tok", {}) is TRANSIENT
    assert noaa["calls"] == nw.BREAKER_AFTER
    assert len(noaa["errors"]) == 1


def test_a_success_resets_the_failure_streak(noaa, monkeypatch):
    import src.utils.fetch_provenance as fp

    for _ in range(nw.BREAKER_AFTER - 1):
        nw._get("stations", "tok", {})
    monkeypatch.setattr(fp, "recorded_fetch", lambda *a, **k: _Resp(200))
    assert nw._get("stations", "tok", {}) == {}
    monkeypatch.setattr(fp, "recorded_fetch", lambda *a, **k: _Resp(503))
    for _ in range(nw.BREAKER_AFTER - 1):
        nw._get("stations", "tok", {})
    assert nw.halted() is None  # failures were not consecutive


def test_answers_400_404_never_count_toward_the_breaker(noaa, monkeypatch):
    import src.utils.fetch_provenance as fp

    monkeypatch.setattr(fp, "recorded_fetch", lambda *a, **k: _Resp(404))
    for _ in range(nw.BREAKER_AFTER * 2):
        assert nw._get("stations", "tok", {}) is None
    assert nw.halted() is None and noaa["errors"] == []


def test_enrich_run_makes_no_noaa_calls_after_the_breaker_opens(
    noaa, tmp_path, monkeypatch
):
    wdir = tmp_path / "weather"
    wdir.mkdir()
    for i in range(8):
        rec = {
            "WeatherID": f"01W{i:023d}",
            "date": "1944-12-15",
            "location": {"place_name": f"P{i}", "latitude": 50.0 + i, "longitude": 6.1},
            "source_type": "api_only",
        }
        (wdir / f"{rec['WeatherID']}.json").write_text(json.dumps(rec))

    assert nw.enrich_weather_with_noaa(wdir, token="tok") == 0
    assert nw.halted() == "consecutive_failures"
    assert noaa["calls"] == nw.BREAKER_AFTER  # not 8 files x 3 calls
    assert len(noaa["errors"]) == 1
    assert noaa["errors"][0][0] == ("noaa", "halted")

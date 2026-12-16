"""Regression: NOAA data calls are not duplicated per (station, date).

- "15 Dec 1944 St. Vith" triggers exactly ONE NOAA data fetch, even if multiple weather records
  exist for that place+date; "15 Dec 1944 Paris" is a separate, legitimate call (another station).
- a record that already holds the NOAA answer triggers no new call.

Exercised through the real ``enrich_weather_observations`` path (the NOAA HTTP layer is faked, the
disk cache is isolated, no S3, no Open-Meteo).
"""

import json
from collections import Counter

import pytest

import src.enrichment.noaa_weather as nw
from src.enrichment import weather_observations as wo
from tests.weather_fixtures import weather_record

_STATION_BY_LATLON = {
    (50.3, 6.1): "GHCND:STVITH",
    (48.9, 2.4): "GHCND:PARIS",
}
CALLS: Counter = Counter()


def _fake_get(endpoint, token, params):
    if endpoint == "stations":
        parts = [float(x) for x in params["extent"].split(",")]
        key = (round((parts[0] + parts[2]) / 2, 1), round((parts[1] + parts[3]) / 2, 1))
        sid = _STATION_BY_LATLON.get(key)
        return {"results": [{"id": sid}]} if sid else {"results": []}
    if endpoint == "data":
        CALLS[params["stationid"]] += 1
        return {
            "results": [
                {"datatype": "TMAX", "value": -1.0},
                {"datatype": "SNOW", "value": 80.0},
            ]
        }
    return None


@pytest.fixture
def wdir(tmp_path, monkeypatch):
    import src.utils.search_cache as sc

    monkeypatch.setitem(sc._backend, "b", sc._LocalBackend(tmp_path / "cache"))
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (None, ""))
    monkeypatch.setattr(nw, "_get", _fake_get)
    monkeypatch.setattr(nw, "_rate_limit", lambda: None)
    CALLS.clear()
    d = tmp_path / "weather"
    d.mkdir()
    return d


def _write(dirpath, wid, place, lat, lon, **over):
    rec = weather_record(
        WeatherID=wid,
        date="1944-12-15",
        location={
            "place_name": place,
            "PlaceID": None,
            "latitude": lat,
            "longitude": lon,
        },
        **over,
    )
    (dirpath / f"{wid}.json").write_text(json.dumps(rec), encoding="utf-8")


def test_noaa_called_once_per_station_date(wdir):
    _write(wdir, "01M6W8ZCHP9A3NYBQSXBHDN9GA", "St. Vith", 50.3, 6.1)
    _write(wdir, "01M6W8ZCHP9A3NYBQSXBHDN9GB", "Sankt Vith", 50.3, 6.1)
    _write(wdir, "01M6W8ZCHP9A3NYBQSXBHDN9GC", "Paris", 48.9, 2.4)

    assert wo.enrich_weather_observations(wdir, "tok", 0, False) == 3

    assert CALLS["GHCND:STVITH"] == 1  # the second record is served from the cache
    assert CALLS["GHCND:PARIS"] == 1
    for f in wdir.glob("*.json"):
        (item,) = json.loads(f.read_text())["observations"]
        assert item["provider"] == "noaa_cdo" and item["station"]["id"].startswith(
            "GHCND:"
        )


def test_noaa_skips_a_record_that_already_has_its_answer(wdir):
    done = {"provider": "noaa_cdo", "version": None}
    _write(wdir, "01M6W8ZCHP9A3NYBQSXBHDN9GA", "St. Vith", 50.3, 6.1)
    f = wdir / "01M6W8ZCHP9A3NYBQSXBHDN9GA.json"
    rec = json.loads(f.read_text())
    rec["observations"] = [
        {
            **done,
            "status": "ok",
            "date": "1944-12-15",
            "fetched_at": "2026-12-16T00:00:00+00:00",
            "query": {},
        }
    ]
    f.write_text(json.dumps(rec))
    assert wo.enrich_weather_observations(wdir, "tok", 0, False) == 0
    assert sum(CALLS.values()) == 0

"""NOAA CDO API integration for weather enrichment.

Fetches observed weather data from NOAA's Climate Data Online (CDO) API
to supplement/validate Open-Meteo modeled data.

API limits: 5 requests/second, 10,000 requests/day.
"""

import json
import logging
import time
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from src.utils.observe import (
    observe,
    observe_anomaly,
    observe_error,
    observe_warn_counted,
)
from src.utils.record_delta import persist_delta, snapshot

logger = logging.getLogger(__name__)

BASE_URL = "https://www.ncei.noaa.gov/cdo-web/api/v2"
DATASET = "GHCND"
# Map NOAA GHCND daily element codes -> our schema fields (the standard daily set:
# AWND/PRCP/SNOW/SNWD/TMAX/TMIN/TAVG/WDF2/WDF5/WSF2/WSF5). Only real GHCND codes.
DATATYPE_MAP = {
    "TMAX": "temperature_high_c",
    "TMIN": "temperature_low_c",
    "TAVG": "temperature_avg_c",
    "PRCP": "precipitation_mm",
    "SNOW": "snowfall_mm",
    "SNWD": "snow_depth_mm",
    "AWND": "wind_speed_ms",
    "WSF2": "wind_gust_fastest2min_ms",
    "WSF5": "wind_gust_fastest5sec_ms",
    "WDF2": "wind_dir_fastest2min_deg",
    "WDF5": "wind_dir_fastest5sec_deg",
}

_last_request_time = 0.0
_request_count = 0
# H3: guard the rate-limiter state so it is correct if NOAA enrichment ever runs
# under the enrichment thread pool / multi-doc (check-then-sleep-then-update must
# be atomic or concurrent callers under-throttle).
_rate_lock = threading.Lock()


def _rate_limit():
    """Enforce 5 requests/second limit."""
    global _last_request_time, _request_count
    with _rate_lock:
        now = time.time()
        elapsed = now - _last_request_time
        if elapsed < 0.2:  # 5 req/sec = 200ms between requests
            time.sleep(0.2 - elapsed)
        _last_request_time = time.time()
        _request_count += 1


# Consecutive transient failures (429/5xx/network) after which the step stops calling NOAA for
# the run: a lasting outage would otherwise cost 3 calls per weather file.
BREAKER_AFTER = 5
_AUTH_STATUSES = (401, 403)
_ANSWER_STATUSES = (
    400,
    404,
)  # our request was bad / the station has nothing: not an outage
_breaker_lock = threading.Lock()
_fail_streak = 0
_halted: Optional[str] = None  # why NOAA calls stopped for this run (None: running)


def reset_run_state() -> None:
    """Start of a run: NOAA calls allowed again, failure streak cleared."""
    global _fail_streak, _halted
    with _breaker_lock:
        _fail_streak = 0
        _halted = None


def halted() -> Optional[str]:
    """The reason NOAA calls stopped this run, or None."""
    return _halted


def _halt(reason: str, note: str, **fields: Any) -> None:
    """Stop the step for this run and alert once (first caller wins)."""
    global _halted
    with _breaker_lock:
        if _halted is not None:
            return
        _halted = reason
    observe_error("noaa", "halted", reason=reason, note=note, **fields)


def _note_success() -> None:
    global _fail_streak
    with _breaker_lock:
        _fail_streak = 0


def _note_transient(reason: str, **fields: Any) -> None:
    """Count one transient failure; open the breaker at BREAKER_AFTER in a row."""
    from src.utils import service_outage

    global _fail_streak
    service_outage.failed("noaa", "request", reason)
    with _breaker_lock:
        _fail_streak += 1
        streak = _fail_streak
    if streak >= BREAKER_AFTER:
        _halt(
            "consecutive_failures",
            f"NOAA failed {streak} calls in a row ({reason}); weather enrichment stopped for this "
            "run and is retried next run. Check https://www.ncei.noaa.gov/cdo-web status and "
            "this task's network path",
            streak=streak,
            **fields,
        )


def _get(
    endpoint: str, token: str, params: Dict
):  # -> dict | None | TRANSIENT sentinel
    """Make rate-limited GET request to NOAA CDO API.

    401/403 is an auth outage (bad token): alert once and make no further calls this run.
    429/5xx/network errors are transient, counted by a circuit breaker (BREAKER_AFTER in a row).
    400/404 are ANSWERS about our request / the station (None: a miss; the request is named in a
    counted warning for 400), never counted toward the breaker.

    Module state (``_halted``, ``_fail_streak``) lives for the process: ``enrich_weather_with_noaa``
    resets it at run start; any other caller of ``find_nearest_station`` / ``fetch_noaa_weather``
    must call :func:`reset_run_state` first, or a breaker opened earlier stays open.
    """
    from src.utils.search_cache import TRANSIENT

    if _halted is not None:
        return TRANSIENT
    _rate_limit()
    try:
        from src.utils.fetch_provenance import STRUCTURED, recorded_fetch

        resp = recorded_fetch(
            "noaa",
            f"{BASE_URL}/{endpoint}",
            kind=STRUCTURED,
            method="GET",
            params=params,
            headers={"token": token},
            timeout=30,
            result_summary_fn=lambda r: f"status={r.status_code} endpoint={endpoint}",
        )
    except Exception as e:
        _note_transient("fetch_error", endpoint=endpoint, err=str(e)[:80])
        return TRANSIENT
    status = resp.status_code
    if status == 200:
        from src.utils import service_outage

        try:
            body = resp.json()
        except ValueError:  # a 200 maintenance / proxy page: an outage, never an answer
            _note_transient("bad_body", endpoint=endpoint)
            return TRANSIENT
        _note_success()
        service_outage.ok("noaa")
        return body
    if status in _AUTH_STATUSES:
        from src.utils import service_outage

        service_outage.failed("noaa", "auth", f"http {status}")
        _halt(
            "auth",
            f"NOAA rejected the token (HTTP {status}); weather enrichment stopped for this run. "
            "Set a valid NOAA CDO token: config api.noaa_api_token (secret NOAA_API_KEY in "
            "Secrets Manager), request one at https://www.ncdc.noaa.gov/cdo-web/token",
            http_status=status,
        )
        return TRANSIENT
    if status in _ANSWER_STATUSES:
        if status == 400:
            observe_warn_counted(
                "noaa",
                "bad_request",
                key=(endpoint, "400"),
                endpoint=endpoint,
                http_status=status,
                note="NOAA rejected our request as malformed (bad extent/date/station id); "
                "it is a miss for that item, not an outage. Fix the parameters built for the "
                "endpoint named",
            )
        return None
    if status == 429:
        logger.warning("NOAA rate limit hit, pausing 60s")
        time.sleep(60)
    _note_transient(f"http_{status}", endpoint=endpoint, http_status=status)
    return TRANSIENT


def _station_from_results(data: Optional[Dict]) -> Optional[Dict[str, Any]]:
    """Pick the first usable station from a CDO stations response, keeping its
    resolved provenance (code + human-readable name + coordinates)."""
    if not data or not data.get("results"):
        return None
    r = data["results"][0]
    if not r.get("id"):
        return None
    return {
        "id": r["id"],
        "name": r.get("name"),
        "latitude": r.get("latitude"),
        "longitude": r.get("longitude"),
    }


def _search_stations_box(lat: float, lon: float, half: float, date: str, token: str):
    """Query the CDO stations endpoint within a +/- `half` degree box."""
    extent = f"{lat-half},{lon-half},{lat+half},{lon+half}"
    return _get(
        "stations",
        token,
        {
            "datasetid": DATASET,
            "extent": extent,
            "startdate": date,
            "enddate": date,
            "limit": 5,
        },
    )


def find_nearest_station(
    lat: float, lon: float, date: str, token: str
) -> Optional[Dict[str, Any]]:
    """Find the nearest GHCND station with data for the date.

    Returns the resolved station dict {id, name, latitude, longitude} (NOT just the
    code) so St.-Vith-sourced-from-Antwerp records can preserve BOTH the GHCND code
    and the human-readable station place. Cached as JSON.
    """
    from src.utils.search_cache import cache_result, get_cached, TRANSIENT

    cache_key = f"{lat:.1f},{lon:.1f},{date[:7]}"
    cached = get_cached("noaa_station", cache_key)
    if cached == "NOT_FOUND":
        return None
    if cached:
        return json.loads(cached)

    # ~50km box, then broaden to ~100km. A TRANSIENT box result (NOAA outage/429) must NOT be
    # negative-cached as a genuine "no station" for 7d.
    transient = False
    station = None
    for half in (0.5, 1.0):
        data = _search_stations_box(lat, lon, half, date, token)
        if data is TRANSIENT:
            transient = True
            continue
        station = _station_from_results(data)
        if station:
            break

    if station:
        cache_result("noaa_station", cache_key, json.dumps(station))
        return station
    if not transient:
        cache_result("noaa_station", cache_key, None)  # genuine miss -> negative-cache
    return None


def fetch_noaa_weather(
    station: Any,
    date: str,
    token: str,
    place_lat: Optional[float] = None,
    place_lon: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch daily weather observations from NOAA for a station and date.

    `station` may be the resolved station dict ({id, name, latitude, longitude}) or a
    bare id string (back-compat). When the requested place coordinates are provided, the
    straight-line distance from the place to the observing station is recorded — so a
    St.-Vith record sourced from an Antwerp station carries BOTH the GHCND code and the
    resolved station place + how far away it is.
    """
    from src.utils.search_cache import cache_result, get_cached

    if isinstance(station, dict):
        station_id = station.get("id", "")
        station_name = station.get("name")
        station_lat = station.get("latitude")
        station_lon = station.get("longitude")
    else:
        station_id = station or ""
        station_name = None
        station_lat = None
        station_lon = None

    cache_key = f"{station_id}:{date}"
    cached = get_cached("noaa_data", cache_key)
    if cached == "NOT_FOUND":
        return None
    if cached:
        return json.loads(cached)

    data = _get(
        "data",
        token,
        {
            "datasetid": DATASET,
            "stationid": station_id,
            "startdate": date,
            "enddate": date,
            "units": "metric",
            # Do NOT restrict datatypeid: absorb EVERY element the station reported
            # that day (named ones get canonical fields, all are kept in raw_elements).
            "limit": 1000,
        },
    )
    from src.utils.search_cache import TRANSIENT

    if data is TRANSIENT:
        return None  # NOAA outage/429 — don't negative-cache the station-date
    if not data or not data.get("results"):
        cache_result(
            "noaa_data", cache_key, None
        )  # genuine no-observations -> negative-cache
        return None

    obs = _parse_noaa_observations(data["results"])
    obs["station_id"] = station_id  # GHCND code, preserved
    obs["station_name"] = station_name  # resolved human-readable place
    obs["station_latitude"] = station_lat
    obs["station_longitude"] = station_lon
    # Distance from the REQUESTED place to the observing station (shared geo util).
    from src.utils.geo import haversine_km_opt

    dist = haversine_km_opt(place_lat, place_lon, station_lat, station_lon)
    obs["station_distance_km"] = round(dist, 1) if dist is not None else None
    obs["source"] = "noaa_cdo"
    obs["source_url"] = (
        f"https://www.ncei.noaa.gov/cdo-web/api/v2/data?datasetid=GHCND&stationid={station_id}&startdate={date}&enddate={date}"
    )
    obs["data_type"] = "observed"

    cache_result("noaa_data", cache_key, json.dumps(obs))
    return obs


def _parse_noaa_observations(results) -> Dict[str, Any]:
    """Turn a NOAA CDO data 'results' list into the obs dict: named canonical fields for mapped
    datatypes, plus ALL raw elements preserved under raw_elements. Extracted to keep
    fetch_noaa_weather below the C gate."""
    obs: Dict[str, Any] = {}
    raw_elements: Dict[str, Any] = {}
    for r in results:
        dtype = r.get("datatype", "")
        value = r.get("value")
        if dtype in DATATYPE_MAP:
            obs[DATATYPE_MAP[dtype]] = value  # named canonical field
        if dtype:
            raw_elements[dtype] = value  # absorb EVERY element (nothing dropped)
    obs["raw_elements"] = raw_elements
    return obs


def _warn_zero_enriched(scanned: int, enriched: int) -> None:
    """Anomaly: files scanned, none enriched despite API calls (unless the run was halted, which
    has already alerted its own cause)."""
    if not (scanned > 0 and enriched == 0 and _request_count > 0) or _halted:
        return
    observe_anomaly(
        "weather",
        "zero_enriched",
        scanned=scanned,
        enriched=0,
        api_calls=_request_count,
        note="no record was enriched despite NOAA API calls; the station lookup or "
        "observation fetch is likely failing. Check the NOAA API and re-run weather",
    )


def enrich_weather_with_noaa(
    weather_dir: Path,
    token: str,
    max_items: int = 0,
    skip_years: frozenset = frozenset(),
) -> int:
    """Enrich weather files with NOAA observed data. Returns count enriched. Years in
    ``skip_years`` (answered by the pinned GHCN-Daily copy) are left alone."""
    if not token:
        return 0

    reset_run_state()
    enriched = 0
    scanned = 0
    for f in sorted(weather_dir.glob("*.json")):
        if f.name == "index.json":
            continue
        if max_items and enriched >= max_items:
            break
        if _halted is not None:
            break  # auth failure / outage breaker: no more calls this run (alerted once)
        scanned += 1
        if _enrich_weather_file(f, token, skip_years):
            enriched += 1

    logger.info(
        "NOAA weather enrichment: %d files enriched (API calls: %d)",
        enriched,
        _request_count,
    )
    # Q2 coverage observability: machine-parseable rollup + anomaly. Weather is heavily gated
    # (skips already-noaa / zero-coords / pre-1940), so enriched < scanned is NORMAL; the anomaly
    # fires only when files were scanned but zero enriched AND the API was exercised (a sign the
    # NOAA endpoint/station lookup is failing rather than every file being legitimately skipped).
    observe(
        "weather",
        "summary",
        status="ok",
        scanned=scanned,
        enriched=enriched,
        api_calls=_request_count,
    )
    _warn_zero_enriched(scanned, enriched)
    return enriched


def _place_and_date(data):
    """(lat, lon, date) when the record has a real location and a usable date, else None."""
    loc = data.get("location", {})
    lat = loc.get("latitude", 0.0)
    lon = loc.get("longitude", 0.0)
    # A missing OR 0.0 coordinate on EITHER axis is an un-geocoded placeholder, not a real
    # location. ETO places are never at the equator/prime-meridian, so treat a lone 0.0 (e.g. a
    # missing `latitude` key defaulting to 0.0 paired with a real longitude) as un-geocoded —
    # otherwise NOAA is queried at a bogus (0.0, lon) point and returns a spurious station.
    if not lat or not lon:
        return None
    # Weather files store the date under "date" (not "date_start"); tolerate legacy.
    date = data.get("date") or data.get("date_start") or ""
    if not date or date < "1940-01-01":
        return None
    return lat, lon, date


def _load_enrichable_weather(f, redo=None):
    """Load + gate a weather file. Returns (data, lat, lon, date) or None when it must be skipped.

    Mirrors the original skip conditions exactly: parse-fail, already-noaa, zero-coords,
    pre-1940/missing date -> skip (None)."""
    from src.utils.entity_records import load_record

    data = load_record(
        f, "noaa_weather"
    )  # corrupt: alerted, the book is held at the end
    if data is None:
        return None
    have = data.get("noaa_observed")
    # Already has NOAA data. ``redo(have)`` lets the pinned copy (D25-N) replace an earlier one.
    if have and not (redo and redo(have)):
        return None
    placed = _place_and_date(data)
    if placed is None:
        return None
    lat, lon, date = placed
    return data, lat, lon, date


def _enrich_weather_file(f, token, skip_years: frozenset = frozenset()) -> bool:
    """Enrich one weather file with NOAA observed data. Returns True iff it was enriched; all skip
    conditions (parse-fail, already-noaa, zero-coords, pre-1940/missing date, no station, no obs)
    return False."""
    loaded = _load_enrichable_weather(f)
    if loaded is None:
        return False
    data, lat, lon, date = loaded
    before = snapshot(data)
    if date[:4] in skip_years:
        return False  # the pinned copy owns this year
    station = find_nearest_station(lat, lon, date, token)
    if not station:
        return False
    obs = fetch_noaa_weather(station, date, token, place_lat=lat, place_lon=lon)
    if not obs:
        return False
    data["noaa_observed"] = obs
    # Only noaa_observed goes onto the record as it is now, under the file lock (the station and
    # observation lookups took seconds; a whole-record write would undo a concurrent writer's
    # update). The guard validates against the schema resolved from the file PATH
    # (output/weather/); a refusal is alerted by the writer and the file counts as not enriched.
    if not persist_delta(f, before, data, "noaa_weather"):
        return False
    logger.info("  NOAA enriched: %s (%s)", f.name, station.get("id"))
    return True

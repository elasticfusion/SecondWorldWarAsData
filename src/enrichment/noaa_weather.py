"""NOAA CDO API integration for weather enrichment.

Fetches observed weather data from NOAA's Climate Data Online (CDO) API. It is one of the providers
whose answer ``src/enrichment/weather_observations`` records on a weather record, next to the
pinned GHCN-Daily copy and the Open-Meteo archive (never merged with them).

API limits: 5 requests/second, 10,000 requests/day. The step counts its calls per run
(``calls_this_run``) and stops before ``max_calls_per_run()`` (config ``weather.noaa_max_calls_per_run``,
default ``DEFAULT_MAX_CALLS_PER_RUN``), so one run never uses the whole day's quota.
"""

import json
import logging
import math
import time
import threading
from typing import Any, Dict, Optional
from urllib.parse import urlencode

from src.utils.observe import observe_error, observe_warn_counted

# longest pause a NOAA 429 Retry-After may impose on the step (longer: wait this, then the breaker)
MAX_429_WAIT = 120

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
_transient_total = (
    0  # transient failures this process (a caller tells a miss from an outage)
)
_bad_requests = (
    0  # HTTP 400 answers this process (a permanent "no", not a station miss)
)
_cap = 5_000  # the run's cap, set by reset_run_state
_calls = (
    0  # requests made since reset_run_state (the daily quota is per day, ours per run)
)
DAILY_QUOTA = 10_000  # NOAA CDO: requests per day per token
DEFAULT_MAX_CALLS_PER_RUN = (
    5_000  # half the day's quota: another run the same day still works
)
CALLS_PER_RECORD = 3  # two station searches and one data call


def reset_run_state() -> None:
    """Start of a run: NOAA calls allowed again, failure streak cleared."""
    global _fail_streak, _halted, _calls, _cap
    cap = max_calls_per_run()  # config read once per run, outside the lock
    with _breaker_lock:
        _fail_streak = 0
        _halted = None
        _calls = 0
        _cap = cap


def transient_failures() -> int:
    """How many transient failures (429 / 5xx / network) this process has seen: a lookup that
    returned nothing while this grew was an outage, not an answer."""
    return _transient_total


def bad_requests() -> int:
    """How many HTTP 400 answers this process has seen (the request itself was refused)."""
    return _bad_requests


def calls_this_run() -> int:
    """NOAA requests made since :func:`reset_run_state`."""
    return _calls


def max_calls_per_run() -> int:
    """The per-run call cap: config ``weather.noaa_max_calls_per_run`` (1..``DAILY_QUOTA``), else
    ``DEFAULT_MAX_CALLS_PER_RUN``. A bad value alerts and the default applies."""
    try:
        from src.utils.config import load_config

        raw = (load_config().get("weather") or {}).get("noaa_max_calls_per_run")
    except Exception:  # noqa: BLE001 - the default cap still applies
        raw = None
    if raw is None:
        return DEFAULT_MAX_CALLS_PER_RUN
    if isinstance(raw, int) and not isinstance(raw, bool) and 1 <= raw <= DAILY_QUOTA:
        return raw
    observe_warn_counted(
        "noaa",
        "bad_max_calls",
        key=(str(raw),),
        note=f"weather.noaa_max_calls_per_run must be a whole number from 1 to {DAILY_QUOTA}; "
        f"using {DEFAULT_MAX_CALLS_PER_RUN}. Fix config.yaml",
        value=str(raw)[:20],
    )
    return DEFAULT_MAX_CALLS_PER_RUN


def quota_left(cap: Optional[int] = None) -> int:
    """Calls still allowed this run under ``cap`` (default: the cap read at run start)."""
    return (cap if cap is not None else _cap) - _calls


def halted() -> Optional[str]:
    """The reason NOAA calls stopped this run, or None."""
    return _halted


def _halt(reason: str, note: str, **fields: Any) -> None:
    """Stop the step for this run and alert once (first caller wins)."""
    global _halted, _transient_total
    with _breaker_lock:
        _transient_total += 1  # an outage (a caller tells it from a miss)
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

    global _fail_streak, _transient_total
    service_outage.failed("noaa", "request", reason)
    with _breaker_lock:
        _fail_streak += 1
        _transient_total += 1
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


def _reserve_call() -> bool:
    """Take one call from the run's quota; False (counted as transient) when the cap is spent."""
    global _calls, _transient_total
    with _breaker_lock:
        if quota_left() <= 0:
            _transient_total += 1  # not an answer: the caller records nothing
            return False
        _calls += 1
        return True


def _answer_body(resp: Any, endpoint: str):  # -> dict | TRANSIENT sentinel
    """The JSON object of a 200 answer; anything else (maintenance page, too large, a list) is an
    outage."""
    from src.utils import service_outage
    from src.utils.fetch_provenance import capped_json
    from src.utils.search_cache import TRANSIENT

    import requests

    try:
        body = capped_json(resp)
    except (ValueError, requests.RequestException):
        # a 200 maintenance / proxy page, too large, or the connection dropped while the streamed
        # body was read (the body is read after recorded_fetch returns): an outage, re-asked later
        _note_transient("bad_body", endpoint=endpoint)
        return TRANSIENT
    if not isinstance(body, dict):  # a list / string is not a CDO answer
        _note_transient("bad_body", endpoint=endpoint)
        return TRANSIENT
    _note_success()
    service_outage.ok("noaa")
    return body


def _note_bad_request(endpoint: str, status: int) -> None:
    global _bad_requests
    with _breaker_lock:
        _bad_requests += 1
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


def _get(
    endpoint: str, token: str, params: Dict
):  # -> dict | None | TRANSIENT sentinel
    """Make rate-limited GET request to NOAA CDO API.

    401/403 is an auth outage (bad token): alert once and make no further calls this run.
    429/5xx/network errors are transient, counted by a circuit breaker (BREAKER_AFTER in a row).
    400/404 are ANSWERS about our request / the station (None: a miss; the request is named in a
    counted warning for 400), never counted toward the breaker.

    Module state (``_halted``, ``_fail_streak``) lives for the process: ``weather_observations.run_noaa``
    resets it at run start; any other caller of ``find_nearest_station`` / ``fetch_noaa_weather``
    must call :func:`reset_run_state` first, or a breaker opened earlier stays open.
    """
    from src.utils.fetch_provenance import close_response
    from src.utils.search_cache import TRANSIENT

    if _halted is not None or not _reserve_call():
        return TRANSIENT  # halted, or the cap stopped the step (run_noaa says so once)
    _rate_limit()
    try:
        from src.utils.fetch_provenance import STRUCTURED, recorded_fetch
        from src.utils.http_pool import single_attempt_session

        # never follow a redirect: the token header would go with it to another host
        resp = recorded_fetch(
            "noaa",
            f"{BASE_URL}/{endpoint}",
            kind=STRUCTURED,
            method="GET",
            params=params,
            headers={"token": token},
            timeout=30,
            allow_redirects=False,
            stream=True,
            # one HTTP request per call: each is counted against the run's cap, a 429 reaches the
            # branch below, and a 5xx is the breaker's to count (no hidden transport retries)
            session=single_attempt_session(),
            result_summary_fn=lambda r: f"status={r.status_code} endpoint={endpoint}",
        )
    except Exception as e:
        _note_transient("fetch_error", endpoint=endpoint, err=str(e)[:80])
        return TRANSIENT
    try:
        return _answer_for_status(resp, endpoint)
    finally:
        close_response(
            resp
        )  # every status: a streamed body is never left holding its socket


def _answer_for_status(resp: Any, endpoint: str):  # -> dict | None | TRANSIENT sentinel
    """What a NOAA response means (see :func:`_get`)."""
    from src.utils.search_cache import TRANSIENT

    status = resp.status_code
    if status == 200:
        return _answer_body(resp, endpoint)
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
    if 300 <= status < 400:  # never followed (the token must not leave NOAA): an outage
        _note_transient(f"redirect_{status}", endpoint=endpoint, http_status=status)
        return TRANSIENT
    if status in _ANSWER_STATUSES:
        if status == 400:
            _note_bad_request(endpoint, status)
        return None
    if status == 429:
        from src.utils.retry_after import retry_after_seconds

        wait = min(
            retry_after_seconds(getattr(resp, "headers", None), 60) or 60, MAX_429_WAIT
        )
        logger.warning("NOAA rate limit hit, pausing %ss", wait)
        time.sleep(wait)
    _note_transient(f"http_{status}", endpoint=endpoint, http_status=status)
    return TRANSIENT


def _station_from_results(data: Optional[Dict]) -> Optional[Dict[str, Any]]:
    """Pick the first usable station from a CDO stations response, keeping its
    resolved provenance (code + human-readable name + coordinates)."""
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return None
    r = results[0]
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
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list) or not results:
        cache_result(
            "noaa_data", cache_key, None
        )  # genuine no-observations -> negative-cache
        return None

    obs = _parse_noaa_observations(results)
    obs["station_id"] = station_id  # GHCND code, preserved
    obs["station_name"] = station_name  # resolved human-readable place
    obs["station_latitude"] = station_lat
    obs["station_longitude"] = station_lon
    # Distance from the REQUESTED place to the observing station (shared geo util).
    from src.utils.geo import haversine_km_opt

    dist = haversine_km_opt(place_lat, place_lon, station_lat, station_lon)
    obs["station_distance_km"] = round(dist, 1) if dist is not None else None
    obs["source"] = "noaa_cdo"
    obs["source_url"] = f"{BASE_URL}/data?" + urlencode(
        {
            "datasetid": DATASET,
            "stationid": station_id,
            "startdate": date,
            "enddate": date,
        }
    )
    obs["data_type"] = "observed"

    cache_result("noaa_data", cache_key, json.dumps(obs))
    return obs


def number_or_none(value: Any) -> Optional[float]:
    """A finite float, else None (a string, a bool, NaN or infinity is not a measurement)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _parse_noaa_observations(results) -> Dict[str, Any]:
    """Turn a NOAA CDO data 'results' list into the obs dict: named canonical fields for mapped
    datatypes, plus ALL raw elements preserved under raw_elements. Each value is a number or None;
    an item that is not an object is skipped. Extracted to keep fetch_noaa_weather below the C
    gate."""
    obs: Dict[str, Any] = {}
    raw_elements: Dict[str, Any] = {}
    for r in results:
        if not isinstance(r, dict):
            continue
        dtype = r.get("datatype", "")
        value = number_or_none(r.get("value"))
        if dtype in DATATYPE_MAP:
            obs[DATATYPE_MAP[dtype]] = value  # named canonical field
        if dtype and isinstance(dtype, str):
            raw_elements[dtype] = value  # absorb EVERY element (nothing dropped)
    obs["raw_elements"] = raw_elements
    return obs

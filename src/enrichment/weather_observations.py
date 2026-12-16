"""Phase 3: every weather provider's answer, recorded on each OBSERVED weather record (owner
2026-12-16: "record every source's data; never resolve conflicts").

For a weather record with a single day and coordinates (``weather_repairs`` resolves them from the
record's PlaceID, once places are geocoded), each provider is asked and its answer stored as ONE
item of ``observations`` (never merged, never chosen between):

* ``ghcnd_pinned``      - GHCN-Daily from our pinned copy in S3 (PRIMARY: cheapest; no API call);
* ``noaa_cdo``          - the NOAA Climate Data Online API (needs ``api.noaa_api_token``);
* ``open_meteo_archive`` - the Open-Meteo historical archive, ERA5 reanalysis (1940+, free, no key;
                          ``weather.fetch_api_data``).

Each item names the dataset and version, the date, when and where it was fetched (``url``), what
was asked (``query``: PlaceID, coordinates, day) and, for station data, the station (id, name,
distance, bearing) with ``far_station`` true beyond ``weather.ghcnd_max_station_km`` (recorded, never
presented as the place's local weather); for the reanalysis the model grid point. A provider that
answered "nothing" is recorded too (``status: no_data`` with the reason), so it is not asked again;
a provider that failed (outage) records nothing and is asked again next run.

Forecasts and planning requirements are not observations: no provider data is attached to them
(decision 2026-12-16; "actual weather for comparison" is a TODO). Not implemented: the NOAA 20th
Century Reanalysis and the UK Met Office Daily Weather Reports (scans, not an API): docs/current/TODO.md.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import date as _date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.utils.min_interval import MinIntervalLimiter
from src.utils.observe import (
    observe,
    observe_error,
    observe_info,
    observe_warn,
    observe_warn_counted,
)

logger = logging.getLogger(__name__)

GHCND = "ghcnd_pinned"
NOAA_CDO = "noaa_cdo"
OPEN_METEO = "open_meteo_archive"
OPEN_METEO_URL = "https://archive-api.open-meteo.com/v1/archive"
ERA5_FIRST_DATE = "1940-01-01"
NOAA_FIRST_DATE = "1940-01-01"  # the pinned copy and the old NOAA step start here
# Open-Meteo asks (https://open-meteo.com/en/terms) for modest use: at most one request a second
# from this client, a User-Agent that names us, and a pause when it answers 429 + Retry-After.
OPEN_METEO_MIN_INTERVAL = 1.0
OPEN_METEO_MAX_WAIT = (
    120  # a Retry-After longer than this leaves Open-Meteo for the run
)
OPEN_METEO_MODELS = "era5"
OPEN_METEO_TIMEZONE = "GMT"
# a statement's date is only as precise as how it was found: the providers answer for ONE day
ASKED_DATE_BASES = frozenset(
    {"stated", "same_sentence", "same_paragraph", "nearby_text"}
)
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_DAILY = "temperature_2m_max,temperature_2m_min,precipitation_sum,wind_speed_10m_max,cloud_cover_mean"
_DAILY_FIELDS = {
    "temperature_2m_max": "temperature_max_c",
    "temperature_2m_min": "temperature_min_c",
    "precipitation_sum": "precipitation_mm",
    "wind_speed_10m_max": "windspeed_max_kmh",
    "cloud_cover_mean": "cloud_cover_percent",
}
_SAMPLE = 5
OPEN_METEO_BREAKER_AFTER = (
    5  # failed calls in a row before Open-Meteo is left for the run
)
_limiter = MinIntervalLimiter(OPEN_METEO_MIN_INTERVAL)
_om_lock = threading.Lock()
_om_state: Dict[str, Any] = {"streak": 0, "halted": False}


@dataclass
class Want:
    """One weather record to ask the providers about (the body is re-read when written)."""

    file: Path
    lat: float
    lon: float
    date: str
    place_id: Optional[str]
    have: frozenset  # {(provider, version)} already recorded
    date_basis: Optional[str] = None
    pinned_near: bool = (
        False  # a stored pinned GHCN-Daily answer from a station within the cap
    )


def _key(item: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    return item.get("provider", ""), item.get("version")


def _query(w: Want, **extra: Any) -> Dict[str, Any]:
    """What was asked: the place, coordinates, day and how the day was found (``date_basis``),
    plus what the provider was told beyond that (``extra``)."""
    return {
        "PlaceID": w.place_id,
        "latitude": w.lat,
        "longitude": w.lon,
        "date": w.date,
        "date_basis": w.date_basis,
        **extra,
    }


def _base_item(provider: str, w: Want, status: str, **fields: Any) -> Dict[str, Any]:
    from src.utils.clock import utc_now_iso

    query = fields.pop("query_extra", {})
    return {
        "provider": provider,
        "status": status,
        "date": w.date,
        "fetched_at": utc_now_iso(),
        "query": _query(w, **query),
        "data_type": fields.pop("data_type", None),
        "dataset": fields.pop("dataset", None),
        "version": fields.pop("version", None),
        "url": fields.pop("url", None),
        **fields,
    }


# ---- selection ------------------------------------------------------------------------------------


def _single_day(rec: Dict[str, Any]) -> Optional[str]:
    date = str(rec.get("date") or "")
    return date if len(date) == 10 and not rec.get("date_end") else None


class BadRecord(ValueError):
    """A weather record whose date or coordinates are not usable values."""


def _calendar_day(day: str) -> str:
    """``day`` when it is ``YYYY-MM-DD`` and a real calendar date, else ``BadRecord``."""
    try:
        if _ISO_DAY.fullmatch(day):
            _date.fromisoformat(day)
            return day
    except ValueError:
        pass
    raise BadRecord(f"date {day[:20]!r}")


def _axis(value: Any, limit: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise BadRecord("coordinate is not a number")
    try:
        number = float(value)
    except ValueError as exc:
        raise BadRecord("coordinate is not a number") from exc
    if not math.isfinite(number) or abs(number) > limit:
        raise BadRecord(f"coordinate {number} out of range")
    return number


def _coords(rec: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    """(latitude, longitude), None when absent (null on either axis, or the (0, 0) placeholder of
    an un-geocoded place); ``BadRecord`` for a value that is not a finite, in-range number.
    """
    loc = rec.get("location")
    loc = loc if isinstance(loc, dict) else {}
    lat, lon = loc.get("latitude"), loc.get("longitude")
    if lat is None or lon is None:
        return None
    xy = (_axis(lat, 90.0), _axis(lon, 180.0))
    return None if xy == (0.0, 0.0) else xy


def _is_observed(rec: Dict[str, Any]) -> bool:
    data = rec.get("extracted_data")
    kind = (
        data.get("observation_type") if isinstance(data, dict) else None
    ) or "observed"
    return kind == "observed"


def _pinned_near(items: Any) -> bool:
    """True when the stored answers hold an ok pinned GHCN-Daily item from a station within the
    distance cap (``far_station`` false): the NOAA API would only repeat it."""
    return any(
        isinstance(i, dict)
        and i.get("provider") == GHCND
        and i.get("status") == "ok"
        and i.get("far_station") is False
        for i in items
    )


def _classify(rec: Dict[str, Any], f: Path) -> Tuple[Optional[Want], str]:
    """(the record to ask, "") or (None, why not): not_observed, not_single_day, date_basis,
    no_coordinates, bad_record (a date or coordinate that is not a usable value)."""
    try:
        if not _is_observed(rec):
            return None, "not_observed"
        day = _single_day(rec)
        if day is None:
            return None, "not_single_day"
        _calendar_day(day)
        basis = rec.get("date_basis")
        if basis not in ASKED_DATE_BASES:
            return None, "date_basis"
        xy = _coords(rec)
        if xy is None:
            return None, "no_coordinates"
        items = rec.get("observations")
        items = items if isinstance(items, list) else []
        have = frozenset(_key(i) for i in items if isinstance(i, dict))
        loc = rec.get("location")
        place_id = loc.get("PlaceID") if isinstance(loc, dict) else None
        return (
            Want(f, xy[0], xy[1], day, place_id, have, basis, _pinned_near(items)),
            "",
        )
    except (BadRecord, AttributeError, TypeError, ValueError):
        return None, "bad_record"


def _warn_bad_records(skips: Counter, bad: List[str]) -> None:
    """ONE warning per run naming the WeatherIDs whose date / coordinate is not a value."""
    if skips["bad_record"]:
        observe_warn_counted(
            "weather",
            "observation_bad_record",
            key=("run",),
            every=10**9,
            note=f"{skips['bad_record']} weather record(s) have a date that is not a real "
            "YYYY-MM-DD day or a latitude / longitude that is not a finite number in range, so no "
            "provider was asked about them; correct those fields (the WeatherIDs are in the "
            "sample), then re-run Phase 3",
            records=skips["bad_record"],
            weather_ids=",".join(bad),
        )


def _sample_skip(
    why: str,
    rec: Optional[Dict[str, Any]],
    f: Path,
    no_xy: List[str],
    bad: List[str],
) -> None:
    """Name the first few records skipped for no coordinates / a bad value."""
    if why == "no_coordinates" and len(no_xy) < _SAMPLE:
        no_xy.append(f.name)
    if why == "bad_record" and len(bad) < _SAMPLE:
        bad.append(str(rec.get("WeatherID") or f.name) if rec else f.name)


def select_wanted(
    weather_dir: Path, max_items: int = 0
) -> Tuple[List[Want], Counter, List[str]]:
    """The records to ask, and why the others are not (counts): forecasts / planning requirements
    (expected), ranges, undated and imprecisely dated (``date_basis`` not a statement's own or its
    sentence / paragraph / nearby text: expected), no coordinates (place missing or not geocoded:
    actionable; the first few are named), bad records (a date or coordinate that is not a value:
    warned once, naming WeatherIDs)."""
    from src.utils.entity_records import is_record_file, load_record

    wanted: List[Want] = []
    skips: Counter = Counter()
    no_xy: List[str] = []
    bad: List[str] = []
    for f in sorted(weather_dir.glob("*.json")):
        if not is_record_file(f):
            continue
        if max_items and len(wanted) >= max_items:
            break
        rec = load_record(f, "weather_observations")
        want, why = _classify(rec, f) if rec is not None else (None, "unreadable")
        if want:
            wanted.append(want)
            continue
        skips[why] += 1
        _sample_skip(why, rec, f, no_xy, bad)
    _warn_bad_records(skips, bad)
    return wanted, skips, no_xy


# ---- GHCN-Daily (pinned copy) ---------------------------------------------------------------------


def _ghcnd_item(obs: Dict[str, Any], w: Want, version: str) -> Dict[str, Any]:
    from src.enrichment.noaa_weather import DATATYPE_MAP

    station = {
        "id": obs["station_id"],
        "name": obs["station_name"],
        "latitude": obs["station_latitude"],
        "longitude": obs["station_longitude"],
        "distance_km": obs["station_distance_km"],
        "bearing_deg": obs["station_bearing_deg"],
        "direction": obs["station_direction"],
    }
    return _base_item(
        GHCND,
        w,
        "ok",
        data_type="observed",
        dataset="GHCN-Daily",
        version=version,
        url=obs["source_url"],
        station=station,
        far_station=bool(obs["far_station"]),
        element_stations=obs["element_stations"],
        values={v: obs[v] for v in DATATYPE_MAP.values() if v in obs},
        raw=obs["raw_elements"],
    )


def _ghcnd_no_data(w: Want, version: str, url: str) -> Dict[str, Any]:
    from src.enrichment.ghcnd import MAX_SEARCH_KM

    return _base_item(
        GHCND,
        w,
        "no_data",
        data_type="observed",
        dataset="GHCN-Daily",
        version=version,
        url=url,
        reason=f"no pinned station within {MAX_SEARCH_KM:g} km recorded a mapped element that day",
    )


def _note_no_pin(has_bucket: bool) -> None:
    """The pinned copy cannot be used: ONE warning per run with the action; the other providers
    still run."""
    action = (
        "run scripts/pin_ghcnd.py --apply once (an S3 write: the owner approves it)"
        if has_bucket
        else "set S3_BUCKET so the pinned GHCN-Daily copy can be read"
    )
    observe_warn_counted(
        "ghcnd",
        "not_pinned",
        key=("run",),
        every=10**9,
        note=f"no pinned GHCN-Daily copy: the primary weather provider is missing for this run "
        f"(the NOAA API and Open-Meteo still run); {action}",
        has_bucket=has_bucket,
    )


def _group_by_year(
    wanted: List[Want], pin: Any, counts: Dict[str, int]
) -> Dict[int, List[Want]]:
    """The records still to ask the pinned copy, by year (done / unpinned years are counted)."""
    by_year: Dict[int, List[Want]] = {}
    for w in wanted:
        if (GHCND, pin.version) in w.have:
            counts["skipped_done"] += 1
        elif int(w.date[:4]) not in pin.years:
            counts["year_not_pinned"] += 1
        else:
            by_year.setdefault(int(w.date[:4]), []).append(w)
    return by_year


def _ask_year(
    pin: Any,
    year: int,
    items: List[Want],
    stations: Any,
    out: Dict[Path, List[Dict[str, Any]]],
    counts: Dict[str, int],
) -> None:
    """One year file, streamed once for every day wanted in it. An unreadable year is one warning
    with the action; the other years go on."""
    from src.enrichment.ghcnd import PIN_PREFIX, build_observed, max_station_km

    stats: Dict[str, int] = {}
    try:
        rows = pin.year_rows(year, {w.date.replace("-", "") for w in items}, stats)
    except (
        Exception
    ) as exc:  # noqa: BLE001 - one year unreadable must not stop the others
        observe_warn(
            "ghcnd",
            "year_unreadable",
            note=f"the pinned {year} file could not be read; rerun "
            "scripts/pin_ghcnd.py --apply, then Phase 3",
            year=year,
            error=type(exc).__name__,
        )
        return
    max_km = max_station_km()
    url = f"s3://{pin.bucket}/{PIN_PREFIX}/{pin.version}/csv.gz/by_year/{year}.csv.gz"
    for w in items:
        day = rows.get(w.date.replace("-", ""), {})
        obs = build_observed(day, stations, w.lat, w.lon, w.date, pin.version, max_km)
        item = (
            _ghcnd_item(obs, w, pin.version)
            if obs
            else _ghcnd_no_data(w, pin.version, url)
        )
        out.setdefault(w.file, []).append(item)
        counts["ok" if obs else "no_data"] += 1
    observe(
        "ghcnd",
        "year_done",
        year=year,
        files=len(items),
        rows_kept=stats.get("kept", 0),
        rows_flagged=stats.get("flagged", 0),
        rows_bad=stats.get("bad", 0),
        version=pin.version,
    )


def run_ghcnd(
    wanted: List[Want], pin: Any, out: Dict[Path, List[Dict[str, Any]]]
) -> Dict[str, int]:
    """Ask the pinned copy: each year file is streamed once for all the days wanted in it."""
    counts = {"ok": 0, "no_data": 0, "year_not_pinned": 0, "skipped_done": 0}
    by_year = _group_by_year(wanted, pin, counts)
    if not by_year:
        return counts
    try:
        stations = pin.stations
    except Exception as exc:  # noqa: BLE001 - without the table nothing can be placed
        observe_warn(
            "ghcnd",
            "stations_unreadable",
            note="the pinned ghcnd-stations.txt could not be read; rerun "
            "scripts/pin_ghcnd.py --apply, then Phase 3",
            error=type(exc).__name__,
        )
        return counts
    for year, items in sorted(by_year.items()):
        _ask_year(pin, year, items, stations, out, counts)
    return counts


# ---- NOAA CDO API ---------------------------------------------------------------------------------


def _noaa_item(obs: Dict[str, Any], w: Want, max_km: float) -> Dict[str, Any]:
    from src.enrichment.noaa_weather import DATASET, DATATYPE_MAP

    dist = obs.get("station_distance_km")
    station = {
        "id": obs["station_id"],
        "name": obs["station_name"],
        "latitude": obs["station_latitude"],
        "longitude": obs["station_longitude"],
        "distance_km": dist,
    }
    return _base_item(
        NOAA_CDO,
        w,
        "ok",
        data_type="observed",
        dataset=DATASET,
        url=obs["source_url"],
        station=station,
        far_station=(dist > max_km) if dist is not None else None,
        values={v: obs[v] for v in DATATYPE_MAP.values() if v in obs},
        raw=obs["raw_elements"],
    )


def _noaa_no_data(w: Want, reason: str) -> Dict[str, Any]:
    from src.enrichment import noaa_weather as noaa

    return _base_item(
        NOAA_CDO,
        w,
        "no_data",
        data_type="observed",
        dataset=noaa.DATASET,
        reason=reason,
    )


def _pinned_answers(w: Want, out: Dict[Path, List[Dict[str, Any]]]) -> bool:
    """True when the pinned copy already answered for ``w`` from a near station (stored, or asked
    earlier in this run): NOAA CDO is the same data, so it is not called."""
    return w.pinned_near or _pinned_near(out.get(w.file, []))


def _noaa_skip(w: Want, counts: Dict[str, int], out: Dict[Path, list]) -> bool:
    """Count and say True when NOAA is not asked about ``w``: done, before 1940, or the pinned
    copy answered from a near station."""
    if (NOAA_CDO, None) in w.have:
        counts["skipped_done"] += 1
    elif w.date < NOAA_FIRST_DATE:
        counts["before_1940"] += 1
    elif _pinned_answers(w, out):
        counts["skipped_pinned"] += 1
    else:
        return False
    return True


def _noaa_quota_stop(noaa: Any, counts: Dict[str, int]) -> bool:
    """True (and said once, info) when the run has too few calls left under its cap for another
    record; the records left are asked next run."""
    if noaa.quota_left() >= noaa.CALLS_PER_RECORD:
        return False
    counts["quota_stop"] = 1
    observe_info(
        "noaa",
        "call_cap_reached",
        note=f"NOAA CDO calls stopped at this run's cap ({noaa.calls_this_run()} of the "
        f"{noaa.DAILY_QUOTA}/day quota; config weather.noaa_max_calls_per_run); the records "
        "left are asked on the next run",
        calls=noaa.calls_this_run(),
    )
    return True


def run_noaa(
    wanted: List[Want], token: str, out: Dict[Path, List[Dict[str, Any]]]
) -> Dict[str, int]:
    """Ask the NOAA CDO API for the records it has not answered yet (needs a key). Not asked: a
    record done, before 1940, or already answered by the pinned copy from a near station (the same
    data; saves the 10,000 calls/day quota); the step stops before its per-run call cap.
    """
    from src.enrichment import noaa_weather as noaa
    from src.enrichment.ghcnd import max_station_km

    counts = {
        "ok": 0,
        "no_data": 0,
        "skipped_done": 0,
        "skipped_pinned": 0,
        "before_1940": 0,
        "quota_stop": 0,
    }
    noaa.reset_run_state()
    max_km = max_station_km()
    for w in wanted:
        if noaa.halted() is not None or _noaa_quota_stop(noaa, counts):
            break  # auth failure / outage breaker / call cap: no more calls this run
        if _noaa_skip(w, counts, out):
            continue
        failures_before, rejected_before = (
            noaa.transient_failures(),
            noaa.bad_requests(),
        )
        station = noaa.find_nearest_station(w.lat, w.lon, w.date, token)
        obs = (
            noaa.fetch_noaa_weather(
                station, w.date, token, place_lat=w.lat, place_lon=w.lon
            )
            if station
            else None
        )
        if obs:
            out.setdefault(w.file, []).append(_noaa_item(obs, w, max_km))
            counts["ok"] += 1
        elif noaa.transient_failures() == failures_before and noaa.halted() is None:
            reason = (
                "NOAA CDO rejected the request as malformed (HTTP 400); it is not asked again"
                if noaa.bad_requests() > rejected_before
                else "no NOAA CDO station with data for that day was found near the place"
            )
            out.setdefault(w.file, []).append(_noaa_no_data(w, reason))
            counts["no_data"] += 1
    return counts


# ---- Open-Meteo historical archive (ERA5) ---------------------------------------------------------


def reset_open_meteo() -> None:
    """Start of a run: Open-Meteo calls allowed again."""
    with _om_lock:
        _om_state.update(streak=0, halted=False)


def _om_failed(reason: str) -> None:
    with _om_lock:
        _om_state["streak"] += 1
        streak = _om_state["streak"]
        trip = streak >= OPEN_METEO_BREAKER_AFTER and not _om_state["halted"]
        if trip:
            _om_state["halted"] = True
    from src.utils import service_outage

    service_outage.failed("open_meteo", "request", reason)
    if trip:
        observe_error(
            "weather",
            "open_meteo_halted",
            note=f"Open-Meteo failed {streak} calls in a row ({reason}); its answers are skipped "
            "for the rest of this run and asked again next run. Check "
            "https://open-meteo.com status and this task's network path",
            streak=streak,
        )


def _halt_open_meteo(reason: str, note: str, **fields: Any) -> None:
    """Leave Open-Meteo for the rest of this run (alerted once)."""
    with _om_lock:
        first = not _om_state["halted"]
        _om_state["halted"] = True
    if first:
        observe_error(
            "weather", "open_meteo_halted", note=note, reason=reason, **fields
        )


def _rate_limited(resp: Any) -> None:
    """HTTP 429: honour ``Retry-After`` (no request before it); one longer than we will wait
    leaves Open-Meteo for the run."""
    from src.utils.retry_after import retry_after_seconds

    wait = retry_after_seconds(getattr(resp, "headers", None))
    wait = 60 if wait is None else wait
    if wait > OPEN_METEO_MAX_WAIT:
        _halt_open_meteo(
            "retry_after",
            f"Open-Meteo asked this client to wait {wait}s (HTTP 429 Retry-After), longer than "
            f"the {OPEN_METEO_MAX_WAIT}s this run waits; its answers are skipped for the rest of "
            "this run and asked again next run. If it repeats, lower the call volume or check "
            "the free tier's daily limit at https://open-meteo.com/en/pricing",
            retry_after=wait,
        )
    else:
        _limiter.defer(wait)
    _om_failed("rate_limited")


def _open_meteo_headers() -> Dict[str, str]:
    """The project's descriptive User-Agent (it names a contact), as Open-Meteo's terms ask."""
    from src.utils.wikimedia_client import USER_AGENT

    return {"User-Agent": USER_AGENT, "Accept": "application/json"}


def fetch_open_meteo(w: Want, timeout: int = 30) -> Optional[Dict[str, Any]]:
    """The archive's daily answer for the place and day: ``{"url", "body"}``; ``{"url",
    "rejected": status}`` when it refused the request for good (400 / 404: recorded as no_data so
    it is not asked again); None on an outage (not recorded). At most one request a second.
    """
    from src.utils.fetch_provenance import (
        STRUCTURED,
        close_response,
        recorded_fetch,
    )
    from src.utils.http_pool import single_attempt_session

    params = {
        "latitude": str(w.lat),
        "longitude": str(w.lon),
        "start_date": w.date,
        "end_date": w.date,
        "daily": _DAILY,
        "models": OPEN_METEO_MODELS,
        "timezone": OPEN_METEO_TIMEZONE,
    }
    _limiter.wait()
    resp = None
    try:
        resp = recorded_fetch(
            "open-meteo",
            OPEN_METEO_URL,
            kind=STRUCTURED,
            method="GET",
            params=params,
            headers=_open_meteo_headers(),
            timeout=timeout,
            stream=True,
            # one HTTP request per call: a 429 reaches _rate_limited (and the limiter) instead of
            # being retried inside the transport, and every request passes _limiter.wait()
            session=single_attempt_session(),
            result_summary_fn=lambda r: f"status={r.status_code}",
        )
        answer = _open_meteo_answer(resp)
    except (requests.RequestException, ValueError) as exc:
        _om_failed(type(exc).__name__)
        return None
    finally:
        close_response(resp)
    if answer is None:
        return None
    if "body" in answer:
        from src.utils import service_outage

        with _om_lock:
            _om_state["streak"] = 0
        service_outage.ok("open_meteo")
    return answer


def _open_meteo_answer(resp: Any) -> Optional[Dict[str, Any]]:
    """What a response means: ``{"url", "body"}``, ``{"url", "rejected"}`` (400/404), or None
    (429, handled by ``_rate_limited``). Raises ``requests.RequestException`` / ``ValueError`` on an
    outage."""
    from src.utils.fetch_provenance import capped_json

    url = getattr(resp, "url", OPEN_METEO_URL)
    if resp.status_code == 429:
        _rate_limited(resp)
        return None
    if resp.status_code in (400, 404):
        observe_warn_counted(
            "weather",
            "open_meteo_bad_request",
            key=(str(resp.status_code),),
            note="Open-Meteo rejected a request as malformed (coordinates / date); that record "
            "is recorded as no_data (not asked again). Fix the parameters built in "
            "weather_observations.fetch_open_meteo, then clear those observations to re-ask",
            http_status=resp.status_code,
        )
        return {"url": url, "rejected": resp.status_code}
    resp.raise_for_status()
    body = capped_json(resp)
    if not isinstance(
        body, dict
    ):  # a list / string is not an archive answer: an outage
        raise ValueError("body_not_an_object")
    return {"url": url, "body": body}


def _first_number(daily: Dict[str, Any], key: str) -> Optional[float]:
    """The day's value for ``key``: a finite number or None (a missing key, an empty or odd list,
    a string / bool / NaN all read as no value)."""
    from src.enrichment.noaa_weather import number_or_none

    column = daily.get(key)
    return number_or_none(column[0]) if isinstance(column, list) and column else None


def _open_meteo_item(answer: Dict[str, Any], w: Want) -> Dict[str, Any]:
    from src.enrichment.noaa_weather import number_or_none

    common = dict(
        data_type="reanalysis",
        dataset="ERA5 via Open-Meteo historical archive",
        url=answer["url"],
        query_extra={"models": OPEN_METEO_MODELS, "timezone": OPEN_METEO_TIMEZONE},
    )
    if answer.get("rejected"):
        return _base_item(
            OPEN_METEO,
            w,
            "no_data",
            reason=f"Open-Meteo rejected the request (HTTP {answer['rejected']}); not asked again",
            **common,
        )
    body = answer["body"]
    daily = body.get("daily")
    daily = daily if isinstance(daily, dict) else {}
    values = {name: _first_number(daily, src) for src, name in _DAILY_FIELDS.items()}
    if all(v is None for v in values.values()):
        return _base_item(
            OPEN_METEO, w, "no_data", reason="the archive returned no values", **common
        )
    units = body.get("daily_units")
    return _base_item(
        OPEN_METEO,
        w,
        "ok",
        grid_point={
            k: number_or_none(body.get(k))
            for k in ("latitude", "longitude", "elevation")
        },
        values=values,
        raw={"daily_units": units if isinstance(units, dict) else None},
        **common,
    )


def run_open_meteo(
    wanted: List[Want], out: Dict[Path, List[Dict[str, Any]]]
) -> Dict[str, int]:
    """Ask the archive for the records (1940+) it has not answered yet."""
    counts = {"ok": 0, "no_data": 0, "skipped_done": 0, "before_1940": 0}
    reset_open_meteo()
    for w in wanted:
        if (OPEN_METEO, None) in w.have:
            counts["skipped_done"] += 1
            continue
        if w.date < ERA5_FIRST_DATE:
            counts["before_1940"] += 1
            continue
        if _om_state["halted"]:
            break
        answer = fetch_open_meteo(w)
        if answer is None:
            continue
        try:
            item = _open_meteo_item(answer, w)
        except (AttributeError, TypeError, KeyError, ValueError) as exc:
            _om_failed(
                f"bad_shape_{type(exc).__name__}"
            )  # an outage: asked again next run
            continue
        out.setdefault(w.file, []).append(item)
        counts["ok" if item["status"] == "ok" else "no_data"] += 1
    return counts


# ---- writing --------------------------------------------------------------------------------------


def _gone(path: Path) -> bool:
    observe_warn_counted(
        "weather",
        "observation_record_gone",
        key=("gone",),
        note="a weather record was deleted or unreadable between selection and writing; its "
        "provider answers were NOT stored. Re-run Phase 3 (a corrupt file is alerted separately)",
        file=path.name,
    )
    return False


def _with_observations(
    fresh: Dict[str, Any], new: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """``fresh`` with the answers it does not hold yet (None: nothing to add). A record that has
    provider data and a narrative is hybrid."""
    seen = {_key(i) for i in fresh.get("observations") or []}
    items = [i for i in new if _key(i) not in seen]
    if not items:
        return None
    after = {**fresh, "observations": (fresh.get("observations") or []) + items}
    if fresh.get("extracted_data") and any(i["status"] == "ok" for i in items):
        after["source_type"] = "hybrid"
    return after


def _write(path: Path, new: List[Dict[str, Any]]) -> bool:
    """Append the new items to the record (re-read NOW, delta under the file lock: a concurrent
    writer's update is never undone)."""
    from src.utils.entity_records import load_record
    from src.utils.record_delta import persist_delta

    fresh = load_record(path, "weather_observations")
    if fresh is None:
        return _gone(path)
    after = _with_observations(fresh, new)
    return (
        True
        if after is None
        else persist_delta(path, fresh, after, "weather_observations")
    )


def _summarize(skips: Counter, wanted: List[Want], sample: List[str]) -> None:
    no_xy = skips.get("no_coordinates", 0)
    if no_xy:
        observe_warn_counted(
            "weather",
            "observations_no_coordinates",
            key=("run",),
            every=10**9,
            note=f"{no_xy} observed weather record(s) have no coordinates (no PlaceID, or a place "
            "that is not geocoded), so no provider was asked about them; geocode the place or fix "
            "the record's place (Phase 3 geocoding / weather_repairs), then re-run Phase 3",
            records=no_xy,
            sample=",".join(sample),
        )
    observe_info(
        "weather",
        "observations_skipped",
        note="expected skips: forecasts and planning requirements are not observations; a range "
        "or undated record has no single day to ask; a date found only as an interval, a range "
        "or the event's span (date_basis) is not precise enough to ask for",
        not_observed=skips.get("not_observed", 0),
        not_single_day=skips.get("not_single_day", 0),
        date_basis=skips.get("date_basis", 0),
        bad_record=skips.get("bad_record", 0),
        asked=len(wanted),
    )


def _noaa_skipped(token: str) -> None:
    if not token:
        observe_info(
            "phase3",
            "noaa_api_skipped",
            reason="no_token",
            note="no NOAA API token (api.noaa_api_token): the NOAA CDO answer is not recorded "
            "this run; expected unless a token is wanted (the pinned GHCN-Daily copy has the "
            "same data)",
        )


def enrich_weather_observations(
    weather_dir: Path,
    token: str,
    max_items: int = 0,
    fetch_open_meteo_data: bool = False,
) -> int:
    """The Phase 3 weather step: ask every provider, record each answer. Returns the number of
    weather records that got at least one new item."""
    from src.utils.aws_clients import s3_and_bucket

    wanted, skips, sample = select_wanted(weather_dir, max_items)
    new: Dict[Path, List[Dict[str, Any]]] = {}
    s3, bucket = s3_and_bucket()
    from src.enrichment.ghcnd import PinnedCopy

    pin = PinnedCopy.load(s3, bucket) if s3 else None
    stats: Dict[str, Dict[str, int]] = {}
    if wanted:
        if pin:
            stats[GHCND] = run_ghcnd(wanted, pin, new)
        else:
            _note_no_pin(bool(s3))
        if token:
            stats[NOAA_CDO] = run_noaa(wanted, token, new)
        else:
            _noaa_skipped(token)
        if fetch_open_meteo_data:
            stats[OPEN_METEO] = run_open_meteo(wanted, new)
    written = sum(1 for path, items in sorted(new.items()) if _write(path, items))
    _summarize(skips, wanted, sample)
    provider_counts: Dict[str, Any] = {
        f"{p}_{k}": v for p, c in stats.items() for k, v in c.items()
    }
    observe(
        "weather",
        "observations",
        status="ok",
        asked=len(wanted),
        written=written,
        **provider_counts,
    )
    return written

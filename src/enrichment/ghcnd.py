"""Observed weather from OUR pinned copy of NOAA GHCN-Daily (D25-N).

``scripts/pin_ghcnd.py`` copies NOAA Open Data (``s3://noaa-ghcn-pds``) into
``s3://<bucket>/reference/noaa-ghcnd/<version>/`` (the by-year csv.gz files, the station and
inventory tables, and the version string). This module reads that copy instead of calling the NOAA
API once per weather file; ``src/enrichment/weather_observations`` is the Phase 3 step that asks it
(with every other provider) and records each answer in the weather record's ``observations``:

* each year file is streamed ONCE, keeping only the rows for the dates the weather files need;
* every element comes from the CLOSEST station that recorded it that day (searched up to
  ``MAX_SEARCH_KM``); a station farther than ``weather.ghcnd_max_station_km`` (default 150 km) is
  recorded with ``far_station`` true and is never presented as the place's local weather;
* the station's name, distance and compass heading from the place are published, and the GHCND
  version is part of the record, so the reader can judge validity.

The pinned NOAA copy is ``s3://<bucket>/reference/noaa-ghcnd/<version>/``.
"""

import csv
import gzip
import io
import json
import logging
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.enrichment.noaa_weather import DATATYPE_MAP
from src.utils.aws_clients import is_s3_not_found
from src.utils.geo import bearing_deg, compass16, haversine_km
from src.utils.observe import (
    observe_error,
    observe_warn,
    observe_warn_counted,
)

logger = logging.getLogger(__name__)

PIN_PREFIX = "reference/noaa-ghcnd"
SOURCE = "noaa_ghcnd_pinned"
PUBLIC_URL = "https://noaa-ghcn-pds.s3.amazonaws.com/csv.gz/by_year"
# GHCN-Daily stores these in tenths of a unit (deg C, mm of rain, m/s). The rest are used as is
# (SNOW/SNWD in mm, WDF2/WDF5 in degrees).
_TENTHS = frozenset({"TMAX", "TMIN", "TAVG", "PRCP", "AWND", "WSF2", "WSF5"})
_BLANK_QUALITY = ""
_MISSING = -9999.0  # GHCN-Daily "no value"

_VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def valid_version(version: str) -> bool:
    """A GHCND version string is part of an S3 key and of every value's provenance."""
    return bool(_VERSION_RE.match(version)) and ".." not in version


_VERSION_TOKEN = re.compile(r"\b\d+\.\d+-(?:upd|por)-\d{10}\b")


def parse_version_text(text: str) -> str:
    """The GHCND version named by NOAA's ``ghcnd-version.txt``: the whole text when it is a bare
    version (the old form), else the FIRST ``<n>.<n>-upd|por-<yyyymmddhh>`` token of the prose
    ("The current version of GHCN Daily is 3.35-upd-2026121518 (...) ... 3.35-por-2026120423.").
    ValueError when there is none (``valid_version`` is the validator of both)."""
    bare = text.strip()
    if valid_version(bare):
        return bare
    m = _VERSION_TOKEN.search(bare)
    if m and valid_version(m.group(0)):
        return m.group(0)
    raise ValueError(f"unusable GHCND version string: {bare[:120]!r}")


Station = Tuple[float, float, str]  # lat, lon, name
# date (YYYYMMDD) -> element -> [(station id, tenths-or-raw value)]
YearRows = Dict[str, Dict[str, List[Tuple[str, float]]]]


def year_key(version: str, year: int) -> str:
    return f"{PIN_PREFIX}/{version}/csv.gz/by_year/{year}.csv.gz"


def parse_stations(text: str) -> Dict[str, Station]:
    """``ghcnd-stations.txt`` (fixed width: ID 1-11, LAT 13-20, LON 22-30, NAME 42-71)."""
    out: Dict[str, Station] = {}
    for line in text.splitlines():
        if len(line) < 31:
            continue
        try:
            out[line[0:11].strip()] = (
                float(line[12:20]),
                float(line[21:30]),
                line[41:71].strip(),
            )
        except ValueError:
            continue  # a malformed line is one station lost, not the table
    return out


def read_year_rows(
    fileobj: Any, dates: Set[str], stats: Optional[Dict[str, int]] = None
) -> YearRows:
    """Stream one year's csv.gz keeping only the wanted dates, mapped elements and rows with no
    quality flag (a flagged value failed a NOAA quality check). ``stats`` counts kept / flagged /
    bad rows."""
    st = stats if stats is not None else {}
    rows: YearRows = defaultdict(lambda: defaultdict(list))
    with gzip.open(fileobj, "rt", encoding="utf-8", newline="") as fh:
        for rec in csv.reader(fh):
            if len(rec) < 6 or rec[1] not in dates or rec[2] not in DATATYPE_MAP:
                continue
            if rec[5] != _BLANK_QUALITY:
                st["flagged"] = st.get("flagged", 0) + 1
                continue
            try:
                value = float(rec[3])
            except ValueError:
                value = _MISSING
            if value == _MISSING:
                st["bad"] = st.get("bad", 0) + 1
                continue
            st["kept"] = st.get("kept", 0) + 1
            rows[rec[1]][rec[2]].append((rec[0], value))
    return rows


def _station_info(
    sid: str, st: Station, lat: float, lon: float
) -> Tuple[Dict[str, Any], float]:
    dist = haversine_km(lat, lon, st[0], st[1])
    bearing = bearing_deg(lat, lon, st[0], st[1])
    return (
        {
            "station_id": sid,
            "station_name": st[2] or None,
            "station_latitude": st[0],
            "station_longitude": st[1],
            "station_distance_km": round(dist, 1),
            "station_bearing_deg": round(bearing, 1),
            "station_direction": compass16(bearing),
        },
        dist,
    )


# A station farther than this from the place is recorded with far_station true (config
# weather.ghcnd_max_station_km overrides).
DEFAULT_MAX_STATION_KM = 150.0
# the farthest station searched at all: beyond it nothing is recorded (a station on another
# continent is not a record of this place's weather, near or far)
MAX_SEARCH_KM = 1000.0


def _weather_setting(name: str) -> Any:
    """``weather.<name>`` from config (None: unset). Unreadable config alerts and reads as unset."""
    try:
        from src.utils.config import load_config

        return (load_config().get("weather") or {}).get(name)
    except Exception as exc:  # noqa: BLE001 - the defaults still apply
        observe_warn_counted(
            "ghcnd",
            "config_unreadable",
            key=(type(exc).__name__,),
            note="config could not be read; the default station cap applies and an unverified "
            "pin is refused. Fix config.yaml",
            error=type(exc).__name__,
        )
        return None


def max_station_km() -> float:
    """The station distance cap in km: config ``weather.ghcnd_max_station_km`` (> 0), else the
    default. A bad value alerts and falls back to the default."""
    raw = _weather_setting("ghcnd_max_station_km")
    if raw is None:
        return DEFAULT_MAX_STATION_KM
    try:
        km = float(raw)
        if km > 0:
            return km
    except (TypeError, ValueError):
        pass
    observe_warn_counted(
        "ghcnd",
        "bad_max_station_km",
        key=(str(raw),),
        note="weather.ghcnd_max_station_km must be a positive number of km; using "
        f"{DEFAULT_MAX_STATION_KM}. Fix config.yaml",
        value=str(raw)[:20],
    )
    return DEFAULT_MAX_STATION_KM


#: A pin made before the checksums existed (no MANIFEST entry with ``checksum_sha256``) can only
#: carry a version published on or before the day verification shipped; a newer version without a
#: checksum is never accepted, whatever the config says.
LEGACY_PIN_CUTOFF = "2026-12-16"


def allow_unverified_pin() -> bool:
    """Config ``weather.ghcnd_accept_unverified_pin`` (default false): the explicit opt-in to use a
    pin that has no SHA-256 in its MANIFEST (a pin made before checksums existed)."""
    return _weather_setting("ghcnd_accept_unverified_pin") is True


def version_date(version: str) -> Optional[str]:
    """The ``YYYY-MM-DD`` inside a GHCND version (``3.35-upd-2026121518``), None when it has none."""
    m = re.search(r"-(\d{4})(\d{2})(\d{2})\d{2}$", version)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def _closest(
    candidates: Iterable[Tuple[str, float]],
    stations: Dict[str, Station],
    lat: float,
    lon: float,
    search_km: float = MAX_SEARCH_KM,
) -> Optional[Tuple[float, Dict[str, Any], float]]:
    """The nearest station WITHIN ``search_km`` that has a value, else None."""
    best: Optional[Tuple[float, Dict[str, Any], float]] = None
    for sid, value in candidates:
        st = stations.get(sid)
        if st is None:
            continue  # no coordinates: cannot place it
        info, dist = _station_info(sid, st, lat, lon)
        if dist > search_km:
            continue  # on another continent: no record of this place's weather
        if best is None or dist < best[0]:
            best = (dist, info, value)
    return best


def build_observed(
    day: Dict[str, List[Tuple[str, float]]],
    stations: Dict[str, Station],
    lat: float,
    lon: float,
    date: str,
    version: str,
    max_km: float = DEFAULT_MAX_STATION_KM,
) -> Optional[Dict[str, Any]]:
    """One place's and day's GHCN-Daily answer, or None when no station within ``MAX_SEARCH_KM``
    recorded anything. A station farther than ``max_km`` is recorded with ``far_station`` true
    (per element and for the block), never shown as the place's local weather; the distance is
    recorded (``station_distance_km`` and per element).
    """
    obs: Dict[str, Any] = {}
    per_element: Dict[str, Dict[str, Any]] = {}
    raw: Dict[str, float] = {}
    for element, candidates in day.items():
        best = _closest(candidates, stations, lat, lon)
        if best is None:
            continue
        _dist, info, value = best
        raw[element] = (
            value  # as GHCN-Daily states it (tenths for the _TENTHS elements)
        )
        obs[DATATYPE_MAP[element]] = (
            round(value / 10.0, 1) if element in _TENTHS else value
        )
        per_element[element] = {
            "station_id": info["station_id"],
            "station_name": info["station_name"],
            "station_latitude": info["station_latitude"],
            "station_longitude": info["station_longitude"],
            "distance_km": info["station_distance_km"],
            "bearing_deg": info["station_bearing_deg"],
            "direction": info["station_direction"],
            "far_station": info["station_distance_km"] > max_km,
        }
    if not per_element:
        return None
    nearest = min(per_element.values(), key=lambda e: e["distance_km"])
    year = date[:4]
    obs.update(
        {
            "raw_elements": raw,
            "station_id": nearest["station_id"],
            "station_name": nearest["station_name"],
            "station_latitude": nearest["station_latitude"],
            "station_longitude": nearest["station_longitude"],
            "station_distance_km": nearest["distance_km"],
            "station_bearing_deg": nearest["bearing_deg"],
            "station_direction": nearest["direction"],
            "ghcnd_version": version,
            "element_stations": per_element,
            "far_station": any(e["far_station"] for e in per_element.values()),
            "source": SOURCE,
            "source_url": f"{PUBLIC_URL}/{year}.csv.gz",
            "pinned_key": year_key(version, int(year)),
            "data_type": "observed",
        }
    )
    return obs


class PinVerifyError(Exception):
    """A pinned object does not match MANIFEST.json."""


class PinnedCopy:
    """The pinned copy in our bucket: version, pinned years, the station table."""

    def __init__(self, s3: Any, bucket: str, version: str, years: Set[int]):
        self.s3, self.bucket, self.version, self.years = s3, bucket, version, years
        self._stations: Optional[Dict[str, Station]] = None
        self._manifest: Optional[Dict[str, Dict[str, Any]]] = None
        self._verified: Set[str] = set()
        self._warned_legacy = False
        self._manifest_bad = False
        self._etags: Dict[str, Optional[str]] = {}  # key -> manifest ETag verified

    def _manifest_objects(self) -> Dict[str, Dict[str, Any]]:
        """key -> manifest entry for this version ({} for a manifest that predates verification
        or is absent). A read error other than not-found raises so the caller defers the file.
        """
        if self._manifest is None:
            try:
                raw = self.s3.get_object(
                    Bucket=self.bucket, Key=f"{PIN_PREFIX}/{self.version}/MANIFEST.json"
                )["Body"].read()
            except (
                Exception
            ) as exc:  # noqa: BLE001 - not-found = legacy pin; else defer
                if not is_s3_not_found(exc):
                    raise
                self._manifest = {}
                return self._manifest
            try:
                objs = json.loads(raw)["objects"]
                self._manifest = {o["key"]: o for o in objs if "key" in o}
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                self._manifest_bad = True
                observe_error(
                    "ghcnd",
                    "pin_manifest_malformed",
                    note=f"{PIN_PREFIX}/{self.version}/MANIFEST.json exists but cannot be "
                    "parsed, so the pinned copy is NOT used; rerun scripts/pin_ghcnd.py --apply",
                    error=type(exc).__name__,
                )
                self._manifest = {}
        if self._manifest_bad:
            raise PinVerifyError(f"{self.version}: MANIFEST.json is malformed")
        return self._manifest

    def _refuse_unverified(self, key: str) -> None:
        """A pin with no SHA-256 for ``key`` is refused (fail closed), unless the operator opted in
        (``allow_unverified_pin``) AND the version is old enough to predate checksums.
        """
        vdate = version_date(self.version)
        too_new = vdate is None or vdate > LEGACY_PIN_CUTOFF
        if allow_unverified_pin() and not too_new:
            if not self._warned_legacy:
                self._warned_legacy = True
                observe_warn_counted(
                    "ghcnd",
                    "pin_unverifiable",
                    key=(self.version,),
                    note=f"the pinned {self.version} copy has no checksums in MANIFEST.json and "
                    "is used only because weather.ghcnd_accept_unverified_pin is true; rerun "
                    "scripts/pin_ghcnd.py --apply to re-pin and remove the flag",
                )
            return
        observe_error(
            "ghcnd",
            "pin_unverified_refused",
            note=f"{key} has no SHA-256 in {PIN_PREFIX}/{self.version}/MANIFEST.json, so the "
            "pinned copy is NOT used (an object nobody can verify). Rerun "
            "scripts/pin_ghcnd.py --apply to pin a verified copy"
            + (
                ""
                if too_new
                else "; or, for a pin made before checksums existed, set "
                "weather.ghcnd_accept_unverified_pin: true"
            ),
            key=key,
            version=self.version,
        )
        raise PinVerifyError(f"{key}: no checksum_sha256 in the manifest")

    def verify(self, key: str) -> None:
        """Check a pinned object against MANIFEST.json (size, SHA-256 and ETag) once per run.
        Raises PinVerifyError on a mismatch or when the manifest has no SHA-256 for it (the file
        must not be used); a pin from before checksums existed needs the explicit opt-in. The read
        that follows is pinned to the ETag seen here (``IfMatch``), also when the manifest
        carries only the checksum."""
        if key in self._verified:
            return
        entry = self._manifest_objects().get(key)
        if not entry or not entry.get("checksum_sha256"):
            self._refuse_unverified(key)
            self._verified.add(key)
            return
        head = self.s3.head_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        self._etags[key] = entry.get("etag") or head.get("ETag")
        got = {
            "bytes": head.get("ContentLength"),
            "checksum_sha256": head.get("ChecksumSHA256"),
            "etag": head.get("ETag"),
        }
        bad = [k for k in got if entry.get(k) is not None and entry[k] != got[k]]
        if bad:
            observe_error(
                "ghcnd",
                "pin_mismatch",
                note=f"{key} differs from MANIFEST.json ({', '.join(bad)}); it was NOT used. "
                "Investigate the bucket, then rerun scripts/pin_ghcnd.py --apply",
                key=key,
                fields=",".join(bad),
            )
            raise PinVerifyError(key)
        self._verified.add(key)

    def _get(self, key: str) -> Any:
        """get_object pinned to the verified manifest ETag (IfMatch), so an object swapped
        between verify() and the read is refused (412) instead of used."""
        args: Dict[str, Any] = {"Bucket": self.bucket, "Key": key}
        if self._etags.get(key):
            args["IfMatch"] = self._etags[key]
        try:
            return self.s3.get_object(**args)
        except Exception as exc:  # noqa: BLE001 - only a 412 is translated
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in ("PreconditionFailed", "412"):
                observe_error(
                    "ghcnd",
                    "pin_mismatch",
                    note=f"{key} changed after verification; it was NOT used. "
                    "Investigate the bucket, then rerun scripts/pin_ghcnd.py --apply",
                    key=key,
                    fields="etag",
                )
                raise PinVerifyError(key) from exc
            raise

    @classmethod
    def load(cls, s3: Any, bucket: str) -> Optional["PinnedCopy"]:
        """None when no copy is pinned (or CURRENT.json is unreadable: that alerts)."""
        try:
            body = s3.get_object(Bucket=bucket, Key=f"{PIN_PREFIX}/CURRENT.json")[
                "Body"
            ].read()
        except Exception as exc:  # noqa: BLE001 - NoSuchKey is the normal "not pinned"
            if not is_s3_not_found(exc):
                observe_warn(
                    "ghcnd",
                    "pin_unreadable",
                    note="CURRENT.json could not be read; check the bucket permissions "
                    "and rerun",
                    error=type(exc).__name__,
                )
            return None
        try:
            cur = json.loads(body)
            version = str(cur["version"])
            years = {int(y) for y in cur["years"]}
            if not valid_version(version) or not all(1750 <= y <= 2100 for y in years):
                raise ValueError("unusable version or years")
            return cls(s3, bucket, version, years)
        except (ValueError, KeyError, TypeError):
            observe_warn(
                "ghcnd",
                "pin_corrupt",
                note="CURRENT.json is not {version, years}; rerun scripts/pin_ghcnd.py --apply",
            )
            return None

    @property
    def stations(self) -> Dict[str, Station]:
        if self._stations is None:
            key = f"{PIN_PREFIX}/{self.version}/ghcnd-stations.txt"
            self.verify(key)
            raw = self._get(key)["Body"].read()
            self._stations = parse_stations(raw.decode("utf-8", "replace"))
        return self._stations

    def year_rows(
        self, year: int, dates: Set[str], stats: Optional[Dict[str, int]] = None
    ) -> YearRows:
        key = year_key(self.version, year)
        self.verify(key)
        body = self._get(key)["Body"]
        try:
            return read_year_rows(io.BufferedReader(_Raw(body)), dates, stats)
        finally:
            body.close()


class _Raw(io.RawIOBase):
    """Adapt a boto3 StreamingBody to a file object gzip can read."""

    def __init__(self, body: Any):
        self._body = body

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        chunk = self._body.read(len(b))
        b[: len(chunk)] = chunk
        return len(chunk)

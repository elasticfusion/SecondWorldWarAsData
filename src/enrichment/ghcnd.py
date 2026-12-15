"""Observed weather from OUR pinned copy of NOAA GHCN-Daily (D25-N).

``scripts/pin_ghcnd.py`` copies NOAA Open Data (``s3://noaa-ghcn-pds``) into
``s3://<bucket>/reference/noaa-ghcnd/<version>/`` (the by-year csv.gz files, the station and
inventory tables, and the version string). This module reads that copy instead of calling the NOAA
API once per weather file:

* each year file is streamed ONCE, keeping only the rows for the dates the weather files need;
* every element comes from the CLOSEST station that recorded it that day, within
  ``weather.ghcnd_max_station_km`` (default 50 km); a farther station is never shown as local weather;
* the station's name, distance and compass heading from the place are published, and the GHCND
  version is part of the record, so the reader can judge validity.

Where the data lives: the pinned NOAA copy is ``s3://<bucket>/reference/noaa-ghcnd/<version>/``;
the result is each weather record's ``noaa_observed`` block (``output/weather/*.json``, synced to
S3). Only (file, lat, lon, date) is held per wanted file; each record is re-read right before its
one field is stamped.

Years that are not pinned fall back to the NOAA API (``noaa_weather``) when a key exists.
"""

import csv
import gzip
import io
import json
import logging
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.enrichment.noaa_weather import DATATYPE_MAP
from src.utils.aws_clients import is_s3_not_found, s3_and_bucket
from src.utils.geo import bearing_deg, compass16, haversine_km
from src.utils.observe import (
    observe,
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


# A station farther than this from the place is not the place's weather (config
# weather.ghcnd_max_station_km overrides).
DEFAULT_MAX_STATION_KM = 50.0
_NO_DATA_SAMPLE = 10  # files named in the no-data alert


def max_station_km() -> float:
    """The station distance cap in km: config ``weather.ghcnd_max_station_km`` (> 0), else the
    default. A bad value alerts and falls back to the default."""
    try:
        from src.utils.config import load_config

        raw = (load_config().get("weather") or {}).get("ghcnd_max_station_km")
    except Exception as exc:  # noqa: BLE001 - the default cap still applies
        observe_warn_counted(
            "ghcnd",
            "config_unreadable",
            key=(type(exc).__name__,),
            note="config could not be read; the default station cap applies. Fix config.yaml",
            error=type(exc).__name__,
        )
        return DEFAULT_MAX_STATION_KM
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


def _closest(
    candidates: Iterable[Tuple[str, float]],
    stations: Dict[str, Station],
    lat: float,
    lon: float,
    max_km: float = DEFAULT_MAX_STATION_KM,
) -> Optional[Tuple[float, Dict[str, Any], float]]:
    """The nearest station WITHIN ``max_km`` that has a value, else None."""
    best: Optional[Tuple[float, Dict[str, Any], float]] = None
    for sid, value in candidates:
        st = stations.get(sid)
        if st is None:
            continue  # no coordinates: cannot place it
        info, dist = _station_info(sid, st, lat, lon)
        if dist > max_km:
            continue  # too far to stand for this place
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
    """The ``noaa_observed`` block for one place and day, or None when no station within
    ``max_km`` recorded anything (never a stamp with no data, never a far station shown as local
    weather). The station distance is recorded (``station_distance_km`` and per element).
    """
    obs: Dict[str, Any] = {}
    per_element: Dict[str, Dict[str, Any]] = {}
    raw: Dict[str, float] = {}
    for element, candidates in day.items():
        best = _closest(candidates, stations, lat, lon, max_km)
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

    def verify(self, key: str) -> None:
        """Check a pinned object against MANIFEST.json (size, SHA-256 and ETag) once per run.
        Raises PinVerifyError on a mismatch (the file must not be used). A manifest written
        before verification existed is accepted with one counted warning."""
        if key in self._verified:
            return
        entry = self._manifest_objects().get(key)
        if not entry or not (entry.get("checksum_sha256") or entry.get("etag")):
            self._verified.add(key)
            if self._warned_legacy:
                return
            self._warned_legacy = True
            observe_warn_counted(
                "ghcnd",
                "pin_unverifiable",
                key=(self.version,),
                note=f"the pinned {self.version} copy has no checksums in MANIFEST.json, so it "
                "cannot be verified; rerun scripts/pin_ghcnd.py --apply to re-pin",
            )
            return
        head = self.s3.head_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        self._etags[key] = entry.get("etag")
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

    def redoes(self, have: Dict[str, Any]) -> bool:
        """An earlier observation this pin should replace: a per-file API answer, or a pinned one
        from another GHCND version."""
        src = have.get("source")
        return src == "noaa_cdo" or (
            src == SOURCE and have.get("ghcnd_version") != self.version
        )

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


_bucket_client = (
    s3_and_bucket  # (client, bucket) or (None, ""): the one owner is aws_clients
)


def _wanted(weather_dir: Path, pin: PinnedCopy, max_items: int) -> Dict[int, list]:
    """year -> [(file, lat, lon, date)] for the weather files this copy can answer. The record body
    is NOT kept (a run over many books would hold every weather record); ``_stamp`` re-reads it.
    """
    from src.enrichment.noaa_weather import _load_enrichable_weather

    by_year: Dict[int, list] = defaultdict(list)
    count = 0
    for f in sorted(weather_dir.glob("*.json")):
        if f.name == "index.json":
            continue
        if max_items and count >= max_items:
            break
        loaded = _load_enrichable_weather(f, redo=pin.redoes)
        if loaded is None:
            continue
        _data, lat, lon, date = loaded
        if len(date) != 10 or not date[:4].isdigit() or int(date[:4]) not in pin.years:
            continue
        by_year[int(date[:4])].append((f, lat, lon, date))
        count += 1
    return by_year


STAMPED = "stamped"


def _stamp(f: Path, obs: dict, pin: PinnedCopy) -> str:
    """Stamp ``noaa_observed`` onto the weather record. The record is re-read NOW (``_wanted`` saw
    it minutes ago) and only the one field goes on, as a delta against that fresh copy under the
    file lock, so a concurrent writer's update is never undone. Returns ``STAMPED`` or the reason
    it was not: ``gone`` (deleted / unreadable since), ``taken`` (another writer stamped it and
    the pin has nothing to redo), ``refused`` (schema guard; alerted by the writer)."""
    from src.utils.entity_records import load_record
    from src.utils.record_delta import persist_delta

    fresh = load_record(f, "ghcnd")
    if fresh is None:
        observe_warn_counted(
            "ghcnd",
            "record_gone",
            key=("gone",),
            note="a weather record was deleted or unreadable between selection and stamping; "
            "its observed weather was NOT stamped. Rerun Phase 3 (a corrupt file is alerted "
            "separately)",
            file=f.name,
        )
        return "gone"
    have = fresh.get("noaa_observed")
    if have and not pin.redoes(have):
        return "taken"
    ok = persist_delta(f, fresh, {**fresh, "noaa_observed": obs}, "ghcnd")
    return STAMPED if ok else "refused"


def _alert_no_data(no_data: int, sample: List[str], max_km: float) -> None:
    """One alert naming (a bounded sample of) the files that got no observed weather."""
    if not no_data:
        return
    observe_warn(
        "ghcnd",
        "no_station_data",
        files=no_data,
        sample=",".join(sample),
        max_station_km=max_km,
        note=f"{no_data} weather file(s) got no observed weather: no station within "
        f"{max_km} km recorded that day (sample listed). Raise weather.ghcnd_max_station_km "
        "only if a farther station is acceptable; otherwise the model weather stays",
    )


def enrich_weather_pinned(
    weather_dir: Path, pin: PinnedCopy, max_items: int = 0
) -> Tuple[int, int]:
    """Stamp weather files from the pinned copy. Returns (enriched, files_without_station_data)."""
    enriched = no_data = 0
    skipped: Dict[str, int] = defaultdict(int)
    no_data_files: List[str] = []
    max_km = max_station_km()
    wanted = _wanted(weather_dir, pin, max_items)
    if not wanted:
        return 0, 0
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
        return 0, 0
    for year, items in sorted(wanted.items()):
        dates = {it[3].replace("-", "") for it in items}
        stats: Dict[str, int] = {}
        try:
            rows = pin.year_rows(year, dates, stats)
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
            continue
        for f, lat, lon, date in items:
            obs = build_observed(
                rows.get(date.replace("-", ""), {}),
                stations,
                lat,
                lon,
                date,
                pin.version,
                max_km,
            )
            if obs is None:
                no_data += 1
                if len(no_data_files) < _NO_DATA_SAMPLE:
                    no_data_files.append(f.name)
            else:
                outcome = _stamp(f, obs, pin)
                if outcome == STAMPED:
                    enriched += 1
                else:
                    skipped[outcome] += 1
        observe(
            "ghcnd",
            "year_done",
            year=year,
            files=len(items),
            dates=len(dates),
            rows_kept=stats.get("kept", 0),
            rows_flagged=stats.get("flagged", 0),
            rows_bad=stats.get("bad", 0),
            version=pin.version,
        )
    _alert_no_data(no_data, no_data_files, max_km)
    observe(
        "ghcnd",
        "summary",
        enriched=enriched,
        no_station_data=no_data,
        skipped_gone=skipped["gone"],
        skipped_taken=skipped["taken"],
        skipped_refused=skipped["refused"],
        version=pin.version,
    )
    return enriched, no_data


def _note_no_pin(has_bucket: bool, token: str) -> None:
    """Say why the pinned copy was not used (one line, with what to do)."""
    if not has_bucket:
        note = "S3_BUCKET is not set, so the pinned GHCN-Daily copy cannot be read" + (
            "" if token else " and there is no NOAA key"
        )
        observe("phase3", "noaa_skipped", reason="no_bucket", note=note)
    elif not token:
        observe(
            "phase3",
            "noaa_skipped",
            reason="no_pin_no_key",
            note="no pinned GHCN-Daily copy and no NOAA key: observed weather is not added "
            "this run (run scripts/pin_ghcnd.py --apply, or set the key)",
        )
    else:
        observe_warn(
            "ghcnd",
            "not_pinned",
            note="no pinned GHCN-Daily copy; using the per-file NOAA API. Run "
            "scripts/pin_ghcnd.py --apply once",
        )


def enrich_weather_observed(weather_dir: Path, token: str, max_items: int = 0) -> int:
    """The Phase 3 weather step: the pinned copy first, then the NOAA API for the years that are
    not pinned (only with a key)."""
    from src.enrichment.noaa_weather import enrich_weather_with_noaa

    s3, bucket = _bucket_client()
    pin = PinnedCopy.load(s3, bucket) if s3 else None
    enriched = 0
    if pin:
        enriched, _ = enrich_weather_pinned(weather_dir, pin, max_items)
    else:
        _note_no_pin(bool(s3), token)
    left = max(0, max_items - enriched) if max_items else 0
    if token and (not max_items or left):
        enriched += enrich_weather_with_noaa(
            weather_dir,
            token,
            left,
            skip_years=frozenset(str(y) for y in (pin.years if pin else ())),
        )
    return enriched

"""Offline geo-enrichment and QA for extracted place records.

The place extractor emits coordinates the LLM produced (nested under
``coordinates``) and derives a ``bounding_box`` and ``map_urls`` from them. Over
a large corpus two gaps accumulate that can be closed *offline*, without any
network geocoding call:

* **Missing derived fields** — a geocoded place that lacks ``bounding_box`` or
  ``map_urls`` (e.g. an older extraction). These are pure functions of the
  coordinates, so they are recomputed deterministically.

The corpus spans **all WWII theaters** with no privileged "primary theater":
European, Mediterranean, North African, China-Burma-India, Pacific (incl.
Central Pacific), and the naval theaters (North Atlantic, Pacific). Entities move
between theaters over time (a person Pacific → ETO; the 1st Division Africa →
Sicily/Italy → Northern Europe), so there is **no geographic "theater window"**:
a valid coordinate anywhere on Earth — including open-ocean/no-country naval
positions — is legitimate. Coordinate correctness is judged at geocode time
(confidence/verification), never by where it falls on the globe.

Places that have *no* coordinates but *do* have a name need a real geocoding
pass (LLM or gazetteer, which requires network/cost); this module does not do
that, but it produces a work-queue of exactly those names so the later pass is
targeted rather than blind.

This module is import-safe and side-effect-free until a caller invokes
:func:`enrich_places_dir`; callers decide when to persist.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path

from typing import Any, Dict, List, Optional, Tuple

from src.utils.record_delta import snapshot
from src.utils.geo import bounding_box, map_urls

logger = logging.getLogger(__name__)

# Files in a places dir that are not individual place records.
_SKIP_FILES = frozenset(
    {
        "index.json",
        "duplicate_report.json",
        "not_duplicates.json",
        "not_related.json",
        "review_queue.json",
        "related_groups_report.json",
        ".processed_events.json",
    }
)


@dataclass
class PlaceGeoReport:
    """Summary of an offline place geo-enrichment pass."""

    scanned: int = 0
    derived_fields_added: int = 0
    outliers_flagged: int = 0
    write_failed: int = (
        0  # changed records whose write was refused (alerted by the writer)
    )
    needs_geocoding: List[str] = field(default_factory=list)
    non_settlement: List[str] = field(default_factory=list)
    outliers: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable dict."""
        return {
            "scanned": self.scanned,
            "derived_fields_added": self.derived_fields_added,
            "outliers_flagged": self.outliers_flagged,
            "write_failed": self.write_failed,
            "needs_geocoding_count": len(self.needs_geocoding),
            "needs_geocoding": sorted(self.needs_geocoding),
            "non_settlement_count": len(self.non_settlement),
            "non_settlement": sorted(self.non_settlement),
            "outliers": self.outliers,
        }


def _coords(place: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    """Return (lat, lon) from the nested ``coordinates`` block, or (None, None)."""
    coords = place.get("coordinates") or {}
    lat = coords.get("latitude")
    lon = coords.get("longitude")
    if lat in (None, 0, 0.0) and lon in (None, 0, 0.0):
        return None, None
    return lat, lon


def _place_name(place: Dict[str, Any]) -> Optional[str]:
    """Return the best available display name for a place, or None."""
    return (
        place.get("current_name")
        or place.get("place_name")
        or place.get("identified_as")
    )


def _is_out_of_theater(lat: float, lon: float) -> bool:  # pragma: no cover
    """Deprecated no-op. There is no privileged "theater window" — all theaters are
    first-class (ETO/N.Africa/Med/Pacific/Naval). Retained only so any external
    caller doesn't break; always returns False. Remove once no callers remain."""
    return False


def enrich_place(place: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Return (possibly-updated place, list of change tags).

    Recomputes missing ``bounding_box``/``map_urls`` from coordinates. Never moves
    coordinates. Change tags: ``"derived"`` (added derived fields).

    NOTE: there is deliberately NO geographic "theater window" check. The corpus
    spans ALL theaters (ETO, North Africa, Mediterranean, Pacific, Naval) with no
    privileged "primary theater" — entities move between theaters (a person Pacific
    → ETO; the 1st Division Africa → Sicily/Italy → Northern Europe), so a valid
    coordinate anywhere on Earth is legitimate. Correctness of a coordinate is
    judged at geocode time (confidence/verification), not by where it falls.
    """
    lat, lon = _coords(place)
    changes: List[str] = []
    if lat is None or lon is None:
        return place, changes

    if not place.get("bounding_box"):
        place["bounding_box"] = bounding_box(lat, lon)
        changes.append("derived")
    if not place.get("map_urls"):
        place["map_urls"] = map_urls(lat, lon)
        if "derived" not in changes:
            changes.append("derived")

    return place, changes


# Tokens marking a name that is a military/relative area rather than a
# geocodable settlement (e.g. "26th Infantry Division sector"). These are
# reported separately so the real geocoding work-queue is not diluted.
_NON_SETTLEMENT_TOKENS = (
    "sector",
    "area",
    "division",
    "corps",
    "regiment",
    "battalion",
    "front",
    "flank",
    "line",
    "boundary",
)


def is_geocodable_name(name: str) -> bool:
    """True if a place name looks like a settlement/feature, not a unit area.

    Names like "5th Division area" or "XII Corps sector" are relative military
    areas without a fixed civilian coordinate, so they are not real geocoding
    targets; this lets the work-queue separate them from actual places.
    """
    low = name.lower()
    return not any(tok in low for tok in _NON_SETTLEMENT_TOKENS)


def enrich_places_dir(places_dir: Path, write: bool = False) -> PlaceGeoReport:
    """Run offline geo-enrichment over every place file in ``places_dir``.

    Args:
        places_dir: The places output directory (e.g. ``output/places/``).
        write: When True, persist changed place files in place (durable write);
            when False (default) compute the report without modifying files.

    Returns:
        A :class:`PlaceGeoReport` summarizing derived fields added, outliers
        flagged, and the names still needing a real geocoding pass.
    """
    report = PlaceGeoReport()
    if not places_dir.is_dir():
        return report

    for path in sorted(places_dir.glob("*.json")):
        if path.name in _SKIP_FILES:
            continue
        place = _load_place(path)
        if place is None:
            continue
        report.scanned += 1
        _process_place(path, place, report, write)

    logger.info(
        "Place geo-enrichment: scanned %d, derived-fields added %d, outliers "
        "flagged %d, needs-geocoding %d",
        report.scanned,
        report.derived_fields_added,
        report.outliers_flagged,
        len(report.needs_geocoding),
    )
    return report


def _load_place(path: Path) -> Optional[Dict[str, Any]]:
    """Load a place record, or None (a corrupt one is alerted and holds the book:
    entity_records.load_record)."""
    from src.utils.entity_records import load_record

    return load_record(path, "places_geo")


def _process_place(
    path: Path, place: Dict[str, Any], report: PlaceGeoReport, write: bool
) -> None:
    """Enrich one place and fold its outcome into ``report`` (persist if write)."""
    lat, lon = _coords(place)
    if lat is None or lon is None:
        name = _place_name(place)
        if name:
            queue = (
                report.needs_geocoding
                if is_geocodable_name(name)
                else report.non_settlement
            )
            queue.append(name)
        return

    before = snapshot(place)
    updated, changes = enrich_place(place)
    if changes and write and not _write_place(path, before, updated):
        report.write_failed += (
            1  # not counted as added: the record on disk is unchanged
        )
        return
    if "derived" in changes:
        report.derived_fields_added += 1


def _write_place(path: Path, before: Dict[str, Any], place: Dict[str, Any]) -> bool:
    """Persist the derived fields onto the place's CURRENT record (only this step's changes, under
    the file lock: a whole-record write from the loaded copy would undo a concurrent writer's
    update). False when the record is gone or the schema guard refused it (alerted by the writer).
    """
    from src.utils.record_delta import persist_delta

    return persist_delta(path, before, place, "places_geo")


def write_geo_report(output_root: Path, report: PlaceGeoReport) -> Optional[Path]:
    """Persist the geo-enrichment report under output/places/reports/ and return its path, or None
    when the write was refused (alerted by the writer; the report is then missing).

    Written to a ``reports`` subdirectory (not the ``places`` entity dir) so the
    entity-field validator does not treat the report as a malformed place.
    """
    from src.utils.file_lock import write_json_with_lock

    out_path = output_root / "places" / "reports" / "geo_report.json"
    if not write_json_with_lock(out_path, report.to_dict()):
        return None
    logger.info("Wrote place geo report to %s", out_path)
    return out_path


def _asdict_report(report: PlaceGeoReport) -> Dict[str, Any]:
    """Expose dataclass conversion for callers/tests."""
    return asdict(report)


def coords_verified(data: dict) -> bool:
    """True if a place's coordinates come from a real geocode (Phase 3) or are stated exact.

    Phase-2 coordinates are the extraction LLM's GUESS (``precision: approximate`` and no
    ``geocode_source``). Two guesses landing within 5 km says nothing about identity, so they must
    not power the weak "nearby + partial name" rule (XChannel ch8: Merderet River vs
    Ste. Mère-Eglise at 42% name similarity), and Phase 3 geocodes them (a guess is not a geocode).
    Shared by the place dedup and the Phase-3 geocoder.
    """
    coords = data.get("coordinates")
    if not isinstance(coords, dict) or coords.get("latitude") in (None, 0, 0.0):
        return False  # no coordinates: nothing verified (a not-found geocode still sets a source)
    if data.get("geocode_source") or data.get("enrichment_status") == "geocoded":
        return True
    return coords.get("precision") == "exact"

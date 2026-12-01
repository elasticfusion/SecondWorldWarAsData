"""Link a map's features to our entity records and give them geometry (D23).

``map_features`` reads a map with Grok vision and assembles a FeatureCollection of printed labels.
Here each label becomes a link, through the same writers every other extractor uses
(``entity_writers``): a place name finds or creates a place, a numbered unit label a people group,
a legend date a date record. Each linked record gets a ``map_mentions`` entry saying which feature
of which map shows it (the provenance of a record a map created), and each feature carries the ids.

Geometry is never measured from the image. A place feature is a point at the place's coordinates; a
unit sits at its anchor place; a front line, boundary, route or movement arrow is a line through its
anchor places in order; an area is a polygon through three or more. A place not geocoded yet leaves
the geometry null; ``fill_coordinates`` (after the geocoder has run) fills it in.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils.observe import observe, observe_error, observe_warn

logger = logging.getLogger(__name__)

_MONTHS = {
    m: i
    for i, m in enumerate(
        [
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ],
        1,
    )
}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_MONTH_ABBR = {m[:3]: i for m, i in _MONTHS.items()}
_DAY_FIRST = re.compile(
    rf"\b(\d{{1,2}})(?:\s*(?:-|\u2013|to)\s*(\d{{1,2}}))?\s+({_MONTH_RE}|[a-z]{{3}})\b\.?"
    rf"(?:\s*,?\s*(\d{{4}}|\d{{2}})\b)?"
)
# a day after the month is 1-2 digits NOT followed by another digit (so "Nov 1944" is no day 19)
_MONTH_FIRST = re.compile(
    rf"\b({_MONTH_RE}|[a-z]{{3}})\b\.?\s+(\d{{1,2}})(?!\d)"
    rf"(?:\s*(?:-|\u2013|to)\s*(\d{{1,2}})(?!\d))?(?:\s*,?\s*(\d{{4}}|\d{{2}})\b)?"
)
_YEAR = re.compile(r"\b(19[3-4]\d)\b")
_LINE_KINDS = ("front_line", "unit_boundary", "route", "movement")
_DATED_KINDS = (
    "unit_position",
    *_LINE_KINDS,
    "area",
)  # a place or a river is not dated by the map
MAX_NEW_PER_MAP = (
    60  # new records of one kind one map may create (more is a runaway answer)
)


# --- dates -----------------------------------------------------------------------------------


def _month(word: str) -> Optional[int]:
    w = word.lower()
    return _MONTHS.get(w) or _MONTH_ABBR.get(w[:3]) if len(w) >= 3 else None


def _year(token: Optional[str], hint: Optional[int]) -> Optional[int]:
    """A 4-digit year as written, a 2-digit year as 19xx, else the hint."""
    if token and len(token) == 4:
        return int(token) if 1930 <= int(token) <= 1949 else None
    if token and len(token) == 2 and 39 <= int(token) <= 45:
        return 1900 + int(token)
    return hint


def parse_dates(text: Optional[str], hint_year: Optional[int] = None) -> List[str]:
    """The ISO dates a legend or caption text names ("16-19 DEC" -> the 16th and the 19th), with
    the year written in it or ``hint_year``; none when there is no year (null over a guess).
    """
    low = (text or "").lower()
    found: List[str] = []
    year_in_text = _YEAR.search(low)
    hint = int(year_in_text.group(1)) if year_in_text else hint_year
    for m in _DAY_FIRST.finditer(low):
        found += _iso(m.group(3), (m.group(1), m.group(2)), _year(m.group(4), hint))
    for m in _MONTH_FIRST.finditer(low):
        found += _iso(m.group(1), (m.group(2), m.group(3)), _year(m.group(4), hint))
    return sorted(set(found))


MAX_SPAN_DAYS = (
    31  # a longer printed span is not expanded day by day (its ends are kept)
)


def _iso(
    month_word: str, days: Tuple[Optional[str], Optional[str]], year: Optional[int]
):
    """Every day of a printed day or span ("19-23" -> the 19th to the 23rd): date records are one
    per day, so a unit shown somewhere "19-23 Dec" is found on the 21st too."""
    month = _month(month_word)
    first, last = days
    if not (month and year and first):
        return []
    try:
        start = _dt.date(year, month, int(first))
        end = _dt.date(year, month, int(last)) if last else start
    except ValueError:
        return []  # a day the month does not have
    if end < start:
        return [start.isoformat()]
    span = (end - start).days
    if span > MAX_SPAN_DAYS:
        return [start.isoformat(), end.isoformat()]
    return [(start + _dt.timedelta(days=i)).isoformat() for i in range(span + 1)]


# --- geometry --------------------------------------------------------------------------------


def _number(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _coords_of(record: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    c = record.get("coordinates")
    if not isinstance(c, dict):
        return None
    lat, lon = _number(c.get("latitude")), _number(c.get("longitude"))
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def place_coordinates(places_dir: Path) -> Dict[str, Tuple[float, float]]:
    """PlaceID -> (lat, lon) over every geocoded place record."""
    out: Dict[str, Tuple[float, float]] = {}
    for f in places_dir.glob("*.json"):
        if f.name in ("index.json", "not_duplicates.json"):
            continue
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        c = _coords_of(rec) if isinstance(rec, dict) else None
        if c and rec.get("PlaceID"):
            out[rec["PlaceID"]] = c
    return out


def _anchor_points(props: Dict[str, Any], coords: Dict[str, Tuple[float, float]]):
    """[lon, lat] of each anchor that has coordinates, in order."""
    pts = []
    for a in props.get("anchors") or []:
        c = coords.get(a.get("PlaceID") or "")
        if c:
            pts.append([c[1], c[0]])
    return pts


def geometry_for(
    props: Dict[str, Any], coords: Dict[str, Tuple[float, float]]
) -> Tuple[Optional[Dict[str, Any]], str]:
    """(GeoJSON geometry or None, coordinate_source) of one feature, from its places' coordinates."""
    kind = props.get("feature_kind")
    if kind == "place":
        c = coords.get(props.get("PlaceID") or "")
        return (
            ({"type": "Point", "coordinates": [c[1], c[0]]}, "placeid_gazetteer")
            if c
            else (None, "none")
        )
    pts = _anchor_points(props, coords)
    if kind == "unit_position" and pts:
        return {"type": "Point", "coordinates": pts[0]}, "anchor_place"
    if kind in _LINE_KINDS and len(pts) >= 2:
        return {"type": "LineString", "coordinates": pts}, "anchor_place"
    if kind == "area" and len(pts) >= 3:
        return {"type": "Polygon", "coordinates": [[*pts, pts[0]]]}, "anchor_place"
    return None, "none"


def build_geometry(fc: Dict[str, Any], coords: Dict[str, Tuple[float, float]]) -> bool:
    """Set every feature's geometry from the places' coordinates; True when anything changed."""
    changed = False
    for f in fc.get("features") or []:
        geom, source = geometry_for(f["properties"], coords)
        if (
            f.get("geometry") != geom
            or f["properties"].get("coordinate_source") != source
        ):
            f["geometry"], f["properties"]["coordinate_source"] = geom, source
            changed = True
    if changed:
        fc["coordinates_filled_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
    return changed


# --- linking ---------------------------------------------------------------------------------


class Linker:
    """Finds or creates the records a map's labels name. One per Phase 3 run (the indexes are read
    once and kept up to date as records are made); ``start_map`` resets the per-map counts.
    """

    def __init__(self, out: Path, book: str = "") -> None:
        self.out, self.book = out, book
        self.places_dir = out / "places"
        self.groups_dir = out / "people_groups"
        self.dates_dir = out / "dates"
        self.files: Dict[Tuple[str, str], Path] = {}  # (kind, id) -> record file
        self.created = {"places": 0, "people_groups": 0, "dates": 0}
        self.refused = (
            0  # creations the writers refused (cap, guard): the map is read again
        )
        self.limited = 0  # creations past MAX_NEW_PER_MAP: left unlinked, alerted
        self._place_names: Optional[Dict[str, str]] = None
        self._group_index: Optional[list] = None
        self._coords: Optional[Dict[str, Tuple[float, float]]] = None
        self._cache: Dict[Tuple[Any, ...], Optional[str]] = {}
        self._by_id: Dict[str, Dict[str, Path]] = {}
        self._date_keys: Optional[set] = None

    def start_map(self, book: str) -> None:
        self.book = book
        self.created = {"places": 0, "people_groups": 0, "dates": 0}
        self.refused = self.limited = 0

    def _cached(self, key: Tuple[Any, ...], resolve) -> Optional[str]:
        """A label's id, resolved once per run. A label that could not be linked because a
        creation was refused or capped is NOT remembered: the next map that names it tries again
        (and counts it), instead of silently getting nothing."""
        if key in self._cache:
            return self._cache[key]
        before = (self.refused, self.limited)
        rid = resolve()
        if rid or (self.refused, self.limited) == before:
            self._cache[key] = rid
        return rid

    def coordinates(self) -> Dict[str, Tuple[float, float]]:
        """PlaceID -> (lat, lon), read once per run (a place made by a map has none yet)."""
        if self._coords is None:
            self._coords = place_coordinates(self.places_dir)
        return self._coords

    def _register(self, entity: str, f: Path) -> None:
        """A record the map made belongs to the map's book: that book's scoped runs see it."""
        if not self.book:
            return
        try:
            from src.utils.book_manifest import get_book_manifest

            get_book_manifest(self.out).register(self.book, entity, f.name)
        except (
            Exception
        ) as e:  # noqa: BLE001 - the record is made; only its listing is missing
            observe_warn(
                "map_features",
                "manifest_register_failed",
                note="a record made from a map is not in its book's manifest, so that book's "
                "next scoped run does not download it (a full run does)",
                record=f.name,
                error=type(e).__name__,
            )

    def _room(self, entity: str) -> bool:
        """Whether this map may still create a record of ``entity`` (else counted and False)."""
        if self.created[entity] < MAX_NEW_PER_MAP:
            return True
        self.limited += 1
        return False

    def _refused(self, event: str, reason: Exception, **fields: Any) -> None:
        self.refused += 1
        observe_warn(
            "map_features",
            event,
            note="a record a map names could not be made, so the map is read again next run "
            "(from the cached answers, at no cost); see the reason",
            reason=str(reason)[:100],
            **fields,
        )

    # --- places -------------------------------------------------------------------------------

    def _names(self) -> Dict[str, str]:
        if self._place_names is None:
            from src.extraction.places import _build_place_name_index

            self._place_names = _build_place_name_index(self.places_dir)[0]
        return self._place_names

    def place(
        self, label: Optional[str], name_en: Optional[str] = None
    ) -> Optional[str]:
        """The PlaceID of a printed name: an existing place (exact, whole-word or near match on
        the name or its English form), else a new place under the English form when given.
        """
        if not label:
            return None
        return self._cached(
            ("place", label.casefold()), lambda: self._resolve_place(label, name_en)
        )

    def _resolve_place(self, label: str, name_en: Optional[str]) -> Optional[str]:
        from src.extraction.weather_central import _match_place_id

        names = self._names()
        pid = _match_place_id(label, names) or (
            _match_place_id(name_en, names) if name_en else None
        )
        if pid or not self._room("places"):
            return pid
        return self._create_place(name_en or label, names)

    def _create_place(self, name: str, names: Dict[str, str]) -> Optional[str]:
        from src.extraction.entity_writers import find_or_create_place

        try:
            f = find_or_create_place(name, self.places_dir, {})
        except (ValueError, RuntimeError) as e:
            self._refused("place_not_created", e)
            return None
        pid = _record_id(f, "PlaceID")
        if pid:
            names[name.lower()] = pid
            self.files[("place", pid)] = f
            self.created["places"] += 1
            self._register("places", f)
        return pid

    # --- units --------------------------------------------------------------------------------

    def group(
        self, label: Optional[str], affiliation, echelon, branch
    ) -> Optional[str]:
        """The GroupID of a unit label: an existing group (the shared unit key, narrowed by the
        symbol's affiliation, echelon and branch), else a new group (owner 2026-12-01: a unit new
        to us is created, as every extractor does; dedup review catches a near-duplicate).
        """
        if not label:
            return None
        key = ("group", label.casefold(), affiliation, echelon, branch)
        return self._cached(
            key, lambda: self._resolve_group(label, affiliation, echelon, branch)
        )

    def _resolve_group(self, label: str, affiliation, echelon, branch) -> Optional[str]:
        from src.extraction.map_unit_match import load_group_index, resolve_unit

        if self._group_index is None:
            self._group_index = load_group_index(self.groups_dir)
        gid, _before = resolve_unit(
            label, affiliation, echelon, self._group_index, branch
        )
        if gid or not usable_unit_label(label) or not self._room("people_groups"):
            return gid
        return self._create_group(label)

    def _create_group(self, label: str) -> Optional[str]:
        from src.extraction.entity_writers import find_or_create_group
        from src.extraction.map_unit_match import index_entry

        # Only the name: a symbol's "friend" / "hostile" is relative to the map's maker (a German
        # Feindlage map plots the Allies as the enemy), so no side is written onto the record.
        try:
            f = find_or_create_group({"group_name": label}, self.groups_dir, self.book)
        except (ValueError, RuntimeError) as e:
            self._refused("group_not_created", e)
            return None
        gid = _record_id(f, "GroupID") if f else None
        if not (gid and f):
            self._refused(
                "group_not_created", RuntimeError("the schema guard refused it")
            )
            return None
        self.files[("group", gid)] = f
        self.created["people_groups"] += 1
        self._register("people_groups", f)
        entry = index_entry(f)
        if entry and self._group_index is not None:
            self._group_index.append(entry)  # the next label matches the new record too
        return gid

    # --- dates --------------------------------------------------------------------------------

    def date(self, iso: str) -> Optional[str]:
        return self._cached(("date", iso), lambda: self._resolve_date(iso))

    def _resolve_date(self, iso: str) -> Optional[str]:
        from src.extraction.entity_writers import find_or_create_date

        known = self._date_known(iso)
        if not known and not self._room("dates"):
            return None
        try:
            f = find_or_create_date({"date_start": iso}, self.dates_dir)
        except (ValueError, RuntimeError) as e:
            self._refused("date_not_created", e, date=iso)
            return None
        did = _record_id(f, "DateID")
        if did:
            self.files[("date", did)] = f
            if not known:
                self.created["dates"] += 1
                self._register("dates", f)
        return did

    def _date_known(self, iso: str) -> bool:
        from src.extraction.dates import _normalize_date_key
        from src.utils.entity_records import load_json_index_keys

        if self._date_keys is None:
            self._date_keys = set(load_json_index_keys(self.dates_dir / "index.json"))
        known = _normalize_date_key(iso) in self._date_keys
        self._date_keys.add(_normalize_date_key(iso))
        return known

    # --- record files -------------------------------------------------------------------------

    def _files_by_id(self, kind: str) -> Dict[str, Path]:
        """id -> record file of every existing record of ``kind`` (read once per run)."""
        if kind not in self._by_id:
            d = {
                "place": self.places_dir,
                "group": self.groups_dir,
                "date": self.dates_dir,
            }[kind]
            field_ = {"place": "PlaceID", "group": "GroupID", "date": "DateID"}[kind]
            found: Dict[str, Path] = {}
            for f in sorted(d.glob("*.json")) if d.is_dir() else []:
                skip = f.name in ("index.json", "not_duplicates.json")
                rid = None if skip else _record_id(f, field_)
                if rid:
                    found[rid] = f
            self._by_id[kind] = found
        return self._by_id[kind]

    def note_existing(self, kind: str, rid: Optional[str]) -> None:
        """Remember the record file of an id resolved to an existing record (for its mention)."""
        if rid and (kind, rid) not in self.files:
            f = self._files_by_id(kind).get(rid)
            if f:
                self.files[(kind, rid)] = f


_ROMAN = re.compile(r"^[IVXLC]+$")


def usable_unit_label(label: str) -> bool:
    """A label that can name a unit: it has a number ("18 VG", "9 SS", "502 PIR") or a word of three
    or more letters that is not a Roman numeral ("VII Corps", "Kampfgruppe Peiper"). An echelon
    tick or a bare numeral ("XX", "III", "VII") names a size or a number, not a unit."""
    words = re.findall(r"[^\W\d_]+", label)
    has_word = any(len(w) >= 3 and not _ROMAN.match(w.upper()) for w in words)
    return has_word or (any(c.isdigit() for c in label) and bool(words))


def _record_id(f: Optional[Path], field_: str) -> Optional[str]:
    if f is None:
        return None
    try:
        rec = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = rec.get(field_) if isinstance(rec, dict) else None
    return value if isinstance(value, str) and value else None


def _link_legend(
    fc: Dict[str, Any], linker: Linker, hint_year: Optional[int]
) -> Dict[str, List[str]]:
    """DateIDs on the legend items; {normalised legend symbol: its days} for the features."""
    by_symbol: Dict[str, List[str]] = {}
    for item in fc.get("legend") or []:
        iso = parse_dates(item.get("date_text") or item.get("meaning"), hint_year)
        item["_dates"] = iso
        item["DateID"] = linker.date(iso[0]) if iso else None
        sym = re.sub(r"[^a-z0-9]", "", (item.get("symbol_description") or "").lower())
        if iso and sym:
            by_symbol.setdefault(sym, iso)
    return by_symbol


def _feature_dates(
    props: Dict[str, Any],
    dates: Dict[str, List[str]],
    map_dates: List[str],
    hint_year: Optional[int],
) -> List[str]:
    """The days a feature is dated to: its own printed date, else its legend symbol's, else the
    map's own date (the depicted window, or the legend's only date)."""
    own = parse_dates(props.get("dtg"), hint_year)
    if own:
        return own
    if props.get("feature_kind") not in _DATED_KINDS:
        return (
            []
        )  # a place, river or road is not dated by the map's own date or a legend symbol
    sym = re.sub(r"[^a-z0-9]", "", (props.get("legend_key") or "").lower())
    return dates.get(sym) or map_dates


def _link_own(props: Dict[str, Any], linker: "Linker") -> None:
    """The feature's own place or unit (and the unit making a movement or holding a line)."""
    kind = props["feature_kind"]
    if kind == "place":
        props["PlaceID"] = linker.place(
            props.get("original_label"), props.get("additionalInformation")
        )
    elif kind == "unit_position":
        props["GroupID"] = linker.group(
            props.get("original_label"),
            props.get("affiliation"),
            props.get("echelon"),
            props.get("branch"),
        )
    elif props.get("uniqueDesignation"):
        props["GroupID"] = linker.group(props["uniqueDesignation"], None, None, None)


def _link_feature(
    props: Dict[str, Any],
    linker: "Linker",
    dates: Dict[str, List[str]],
    map_dates: List[str],
    hint_year: Optional[int],
) -> None:
    _link_own(props, linker)
    for a in props.get("anchors") or []:
        a["PlaceID"] = linker.place(a.get("label"))
    days = _feature_dates(props, dates, map_dates, hint_year)
    ids = [d for d in (linker.date(x) for x in days) if d]
    props["DateIDs"] = ids or None
    props["DateID"] = ids[0] if ids else None


def resolve(
    fc: Dict[str, Any],
    linker: Linker,
    hint_year: Optional[int],
    map_date_text: Optional[str] = None,
) -> Dict[str, int]:
    """Set every id on ``fc`` (features, anchors, legend) through ``linker``. Returns the count of
    features whose own place or unit stayed unlinked (``unresolved``)."""
    dates = _link_legend(fc, linker, hint_year)
    legend_days = sorted({d for v in dates.values() for d in v})
    map_dates = parse_dates(map_date_text, hint_year) or (
        legend_days if len(dates) == 1 else []
    )
    unresolved = 0
    for f in fc["features"]:
        p = f["properties"]
        _link_feature(p, linker, dates, map_dates, hint_year)
        wants = {"place": "PlaceID", "unit_position": "GroupID"}.get(p["feature_kind"])
        unresolved += bool(wants and not p.get(wants))
    return {"unresolved": unresolved}


# --- mentions --------------------------------------------------------------------------------


def _mention(
    map_id: str, feature_id: str, kind, label, date_text=None, **links_
) -> Dict[str, Any]:
    m: Dict[str, Any] = {
        "MapID": map_id,
        "MapFeatureID": feature_id,
        "feature_kind": kind,
        "original_label": label,
        "confidence": None,
        "date_text": date_text,
        "GroupID": None,
        "PlaceIDs": None,
        "DateIDs": None,
        "sequence": None,
    }
    m.update({k: v for k, v in links_.items() if v is not None and v != []})
    return m


def _feature_places(p: Dict[str, Any]) -> List[str]:
    """The feature's places in order: its own, then its anchors (a movement's path)."""
    seen: List[str] = []
    for x in [p.get("PlaceID")] + [a.get("PlaceID") for a in p.get("anchors") or []]:
        if x and x not in seen:
            seen.append(x)
    return seen


def collect_mentions(
    fc: Dict[str, Any], linker: Linker
) -> Dict[Path, List[Dict[str, Any]]]:
    """record file -> the map mentions to add to it. Each mention ties the feature's unit, places
    and days together, so every record says it in full ("502 PIR at Bastogne, 19-23 Dec").
    """
    out: Dict[Path, List[Dict[str, Any]]] = {}

    def add(kind: str, rid: Optional[str], mention: Dict[str, Any]) -> None:
        if not rid:
            return
        linker.note_existing(kind, rid)
        f = linker.files.get((kind, rid))
        if f:
            out.setdefault(f, []).append(mention)

    for feat in fc["features"]:
        _feature_mentions(fc["MapID"], feat["properties"], add)
    _legend_mentions(fc, linker, add)
    return out


def _feature_mentions(map_id: str, p: Dict[str, Any], add) -> None:
    places, gid, days = _feature_places(p), p.get("GroupID"), p.get("DateIDs") or []
    base = (
        map_id,
        p["FeatureID"],
        p["feature_kind"],
        p.get("original_label"),
        p.get("dtg"),
    )
    # on the unit: where (a movement's path in order) and when
    add("group", gid, _mention(*base, PlaceIDs=places, DateIDs=days))
    # on each place: which unit and when, and its position along a line or movement
    for i, pid in enumerate(places):
        seq = i if len(places) > 1 else None
        add("place", pid, _mention(*base, GroupID=gid, DateIDs=days, sequence=seq))
    # on each day: which unit and where
    for did in days:
        add("date", did, _mention(*base, GroupID=gid, PlaceIDs=places))


def _legend_mentions(fc: Dict[str, Any], linker: Linker, add) -> None:
    """A legend date names the map even when no feature is dated by it."""
    from src.utils.deterministic_ids import map_feature_id

    for item in fc.get("legend") or []:
        for iso in item.get("_dates") or []:
            fid = map_feature_id(fc["MapID"], "legend", iso)
            label = item.get("symbol_description")
            add(
                "date",
                linker.date(iso),
                _mention(fc["MapID"], fid, None, label, item.get("date_text")),
            )


def append_map_mentions(record_file: Path, mentions: List[Dict[str, Any]]) -> bool:
    """Add ``mentions`` to the record's ``map_mentions`` (a locked read-modify-write through the
    central guard). True when the record names the map afterwards: added now, or already there
    (a re-run of a map adds nothing and must count as done). False when it could not be.
    """
    from src.utils.entity_records import merge_map_mentions
    from src.utils.file_lock import locked_json

    try:
        with locked_json(record_file) as (rec, save):
            if not isinstance(rec, dict) or not rec:
                observe_warn(
                    "map_features",
                    "mention_record_missing",
                    note="the record a map names is not on this task's disk, so it does not name "
                    "the map yet; the map is read again next run",
                    record=record_file.name,
                )
                return False
            if not merge_map_mentions(rec, {"map_mentions": mentions}):
                return True  # every mention is already on the record
            if not save(rec):
                observe_error(
                    "map_features",
                    "mention_write_blocked",
                    note="the schema guard refused a record while a map mention was added, so "
                    "that record does not name the map; see the guard's log line",
                    record=record_file.name,
                )
                return False
        return True
    except Exception as e:  # noqa: BLE001 - one record must not stop the others
        observe_warn(
            "map_features",
            "mention_error",
            record=record_file.name,
            error=type(e).__name__,
        )
        return False


# --- persist ---------------------------------------------------------------------------------


def derive_extent(fc: Dict[str, Any]) -> None:
    """Stamp the map's coverage on ``fc``: the PlaceIDs its features and anchors name, and the
    earliest and latest legend date (what ``map_registration`` joins narrative entities on).
    """
    places = {pid for f in fc["features"] for pid in _feature_places(f["properties"])}
    fc["covered_places"] = sorted(places)
    dates = sorted({d for i in fc.get("legend") or [] for d in i.get("_dates") or []})
    fc["date_range"] = {"earliest": dates[0], "latest": dates[-1]} if dates else None


def _year_hint(map_rec: Dict[str, Any]) -> Optional[int]:
    """A year the map record itself states (its depicted window or its date), else None."""
    depicted = map_rec.get("depicted")
    window = depicted.get("date_or_window") if isinstance(depicted, dict) else None
    for text in (window, map_rec.get("date"), map_rec.get("map_title")):
        m = _YEAR.search(str(text or ""))
        if m:
            return int(m.group(1))
    return None


def _mark_read(map_file: Path, map_rec: Dict[str, Any], fc: Dict[str, Any]) -> bool:
    from src.utils.file_lock import write_json_with_lock

    prov = fc.get("provenance") or {}
    map_rec["features_provenance"] = {
        "read_at": prov.get("read_at")
        or _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "features": len(fc["features"]),
        "tiles": prov.get("tiles"),
        "model": prov.get("model"),
        "request_ids": prov.get("request_ids"),
        "image_url": prov.get("image_url"),
        "found_in": prov.get("found_in"),
    }
    if write_json_with_lock(map_file, map_rec, entity="maps"):
        return True
    observe_error(
        "map_features",
        "mark_blocked",
        note="the schema guard refused the Map record, so it is not marked read and its "
        "interior is read again next run (from the cached answers); see the guard's log line",
        map_id=fc["MapID"],
    )
    return False


def persist(
    linker: Linker, map_file: Path, map_rec: Dict[str, Any], fc: Dict[str, Any]
) -> Dict[str, int]:
    """Link, give geometry to, store and mark a map's FeatureCollection. The map is marked read
    LAST and only when every record it names was made and named the map: otherwise it is read
    again next run from the cached vision answers (no new spend), with the same ids, and the
    records it already made get their mentions then (a mention is never written twice).
    """
    from src.utils.file_lock import write_json_with_lock

    depicted = map_rec.get("depicted")
    window = depicted.get("date_or_window") if isinstance(depicted, dict) else None
    stats = resolve(fc, linker, _year_hint(map_rec), window)
    build_geometry(fc, linker.coordinates())
    mentions = collect_mentions(fc, linker)
    derive_extent(fc)
    for item in fc.get("legend") or []:
        item.pop("_dates", None)  # working field, not in the schema
    target = linker.out / "map_features" / f"{fc['MapID']}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    stored = bool(write_json_with_lock(target, fc, entity="map_features"))
    linked = sum(append_map_mentions(f, ms) for f, ms in mentions.items())
    complete = stored and linker.refused == 0 and linked == len(mentions)
    marked = complete and _mark_read(map_file, map_rec, fc)
    _report(fc, linker, stats, linked, len(mentions), stored, marked)
    return {
        "features": len(fc["features"]) if stored else 0,
        "unresolved": stats["unresolved"],
        "complete": bool(marked),
    }


def _report(
    fc, linker: Linker, stats, linked: int, wanted: int, stored: bool, marked: bool
) -> None:
    """One line per map; an error when it is not complete, saying what is left and why."""
    fields: Dict[str, Any] = dict(
        map_id=fc["MapID"],
        features=len(fc["features"]),
        unresolved=stats["unresolved"],
        records_linked=linked,
        records_to_link=wanted,
        created_places=linker.created["places"],
        created_groups=linker.created["people_groups"],
        created_dates=linker.created["dates"],
        refused=linker.refused,
        geometry=sum(1 for f in fc["features"] if f["geometry"]),
    )
    if linker.limited:
        observe_error(
            "map_features",
            "too_many_new_records",
            note=f"this map named more than {MAX_NEW_PER_MAP} new records of one kind, so the "
            "rest were not made (a runaway or misread answer). Look at the map and its features "
            "file before trusting them",
            limited=linker.limited,
            **fields,
        )
    if marked:
        observe("map_features", "read", **fields)
        return
    observe_error(
        "map_features",
        "incomplete",
        note="the map's features were not all stored or linked (see the lines above), so it is "
        "not marked read: the next run redoes it from the cached answers, at no cost",
        stored=stored,
        **fields,
    )


def fill_coordinates(out: Path) -> int:
    """Phase 3 step (after the geocoder): rebuild every map's geometry from the places' coordinates
    as they are now. Returns the number of map feature files changed."""
    from src.utils.file_lock import write_json_with_lock

    features_dir = out / "map_features"
    if not features_dir.is_dir():
        return 0
    coords = place_coordinates(out / "places")  # after the geocoder: read again
    changed = 0
    for f in sorted(features_dir.glob("*.json")):
        if f.name == "index.json":
            continue
        try:
            fc = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            observe_warn(
                "map_features",
                "unreadable",
                file=f.name,
                note="a map features file could not be read",
            )
            continue
        if isinstance(fc, dict) and build_geometry(fc, coords):
            changed += bool(write_json_with_lock(f, fc, entity="map_features"))
    observe("map_features", "coordinates", files_changed=changed)
    return changed

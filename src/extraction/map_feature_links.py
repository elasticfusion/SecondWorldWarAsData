"""Link a map's features to our entity records and give them geometry (D23).

``map_features`` reads a map with Grok vision and assembles a FeatureCollection of printed labels.
Here each label becomes a link, through the same writers every other extractor uses
(``entity_writers``): a place name finds or creates a place, a numbered unit label a people group,
a legend date a date record. A unit label is military map notation ("XX 4", "G/327", "Elms 507th
Col Millett"): ``map_unit_label`` takes it apart, so the unit is found (or made) by its NAME, the part
shown and the commander are kept on the feature (``sub_unit``, ``commander``), and the commander is
linked to the person record when one fits (``map_person_match``). Each linked record gets a ``map_mentions`` entry saying which feature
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
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from src.utils.month_names import MONTHS
from src.utils.observe import observe, observe_error, observe_warn, observe_warn_counted

logger = logging.getLogger(__name__)

_MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))
_MONTH_ABBR = {m[:3]: i for m, i in MONTHS.items()}
_YEAR = re.compile(r"\b(19[3-4]\d)\b")
_LINE_KINDS = ("front_line", "unit_boundary", "route", "movement")
_DATED_KINDS = (
    "unit_position",
    *_LINE_KINDS,
    "area",
)  # a place or a river is not dated by the map
MAX_NEW_PER_MAP = 60  # new places / units one map may create (more is a runaway answer)
# new day records one map may create: a campaign map's legend may span months, more is a runaway
# (alerted as too_many_new_records; the days past it are not linked, never silently)
MAX_NEW_DATES_PER_MAP = 400


# --- dates -----------------------------------------------------------------------------------


def _month(word: str) -> Optional[int]:
    w = word.lower()
    return MONTHS.get(w) or _MONTH_ABBR.get(w[:3]) if len(w) >= 3 else None


def _year(token: Optional[str], hint: Optional[int]) -> Optional[int]:
    """A written year (1930-1949, or '39-'45), else the hint."""
    if token and len(token) == 4:
        return int(token)
    if token and len(token) == 2:
        return 1900 + int(token)
    return hint


_MON_ABBR = "jan|feb|mar|apr|may|jun|jul|aug|sept|sep|oct|nov|dec"
_MON = rf"(?:{_MONTH_RE}|{_MON_ABBR})(?![a-z])\.?"
# a written year: 1930-1949, or '39-'45 as two digits; a time like "1200 hrs" is no year
_YR = r"(?:,?\s*'?(19[34]\d|39|4[0-5])(?![\d:]))?"
_SEP = r"\s*(?:-|\u2013|\u2014|to|through|thru|until)\s*"
_D = r"(\d{1,2})(?!\d)"
# most specific first; each match is blanked out so a later, shorter pattern cannot re-read it
_LIST = re.compile(
    rf"\b((?:\d{{1,2}}\s*(?:,|and|&)\s*)+\d{{1,2}})(?!\d)\s+({_MON}){_YR}"
)  # 5 and 6 Dec / 3, 4 and 5 Dec 44
_SPANS = [
    # 30 Nov - 2 Dec [44] / 28 Dec 44 - 2 Jan 45
    ("dmy-dmy", re.compile(rf"\b{_D}\s+({_MON}){_YR}{_SEP}{_D}\s+({_MON}){_YR}")),
    # Nov 30 - Dec 2[, 1944]
    ("mdy-mdy", re.compile(rf"\b({_MON})\s+{_D}{_YR}{_SEP}({_MON})\s+{_D}{_YR}")),
    # 16-19 Dec [1944]
    ("dd-m", re.compile(rf"\b{_D}{_SEP}{_D}\s+({_MON}){_YR}")),
    # Dec 16-19[, 1944]
    ("m-dd", re.compile(rf"\b({_MON})\s+{_D}{_SEP}{_D}{_YR}")),
    # 17 Dec [44]
    ("dm", re.compile(rf"\b{_D}\s+({_MON}){_YR}")),
    # Dec 17[, 1944]
    ("md", re.compile(rf"\b({_MON})\s+{_D}{_YR}")),
]
MAX_SPAN_DAYS = (
    366  # a printed span longer than a year is not expanded (alerted, never cut short)
)


def _ends(kind: str, g: Tuple[Optional[str], ...]):
    """((day, month word, year token), (day, month word, year token)) of one match."""
    if kind == "dmy-dmy":
        return (g[0], g[1], g[2]), (g[3], g[4], g[5])
    if kind == "mdy-mdy":
        return (g[1], g[0], g[2]), (g[4], g[3], g[5])
    if kind == "dd-m":
        return (g[0], g[2], g[3]), (g[1], g[2], g[3])
    if kind == "m-dd":
        return (g[1], g[0], g[3]), (g[2], g[0], g[3])
    if kind == "dm":
        return (g[0], g[1], g[2]), (g[0], g[1], g[2])
    return (g[1], g[0], g[2]), (g[1], g[0], g[2])  # md


def _date(day: Optional[str], month_word: Optional[str], year: Optional[int]):
    month = _month((month_word or "").rstrip("."))
    if not (day and month and year):
        return None
    try:
        return _dt.date(year, month, int(day))
    except ValueError:
        return None  # a day the month does not have


def _start_year(
    y1, m1, end_month: int, end_year: Optional[int], from_hint: bool
) -> Optional[int]:
    """The start's year: as written; else the end's (one less when the start's month is later,
    "28 Dec - 2 Jan 45")."""
    year = _year(y1, None)
    if year is not None or end_year is None:
        return year
    rolls = (_month((m1 or "").rstrip(".")) or 0) > end_month
    return end_year if from_hint else end_year - int(rolls)


def _days(start: _dt.date, end: _dt.date) -> List[str]:
    days = (end - start).days
    if days > MAX_SPAN_DAYS:
        observe_warn(
            "map_features",
            "span_too_long",
            note="a printed date span is longer than a year, so its days are not linked; "
            "check the map's reading",
            start=start.isoformat(),
            end=end.isoformat(),
        )
        return []
    return [(start + _dt.timedelta(days=i)).isoformat() for i in range(days + 1)]


def _end_year(y1, y2, rolls: bool, hint: Optional[int]) -> Optional[int]:
    """The end's year: as written; else the start's written year (+1 when the span rolls into
    January); else the hint, taken as the START's year."""
    written_end, written_start = _year(y2, None), _year(y1, None)
    if written_end is not None:
        return written_end
    base = written_start if written_start is not None else hint
    return None if base is None else base + int(rolls)


def _span(
    kind: str, groups: Tuple[Optional[str], ...], hint: Optional[int]
) -> List[str]:
    """Every day of one printed date or span: "30 Nov-2 Dec" is 30 Nov, 1 Dec and 2 Dec. A span
    that crosses a year takes the year it states on either end; a year known only from elsewhere
    (``hint``) is the START's ("28 Dec - 2 Jan" on a map of 1944 runs into 1945)."""
    (d1, m1, y1), (d2, m2, y2) = _ends(kind, groups)
    end_month = _month((m2 or "").rstrip("."))
    start_month = _month((m1 or "").rstrip("."))
    if not end_month or not start_month:
        return []
    end_year = _end_year(y1, y2, start_month > end_month, hint)
    start_year = _start_year(y1, m1, end_month, end_year, from_hint=False)
    end, start = _date(d2, m2, end_year), _date(d1, m1, start_year)
    if end is None or start is None or start > end:
        return []  # an impossible or backwards span: no days, never just one end
    return _days(start, end)


def parse_dates(text: Optional[str], hint_year: Optional[int] = None) -> List[str]:
    """Every day a legend, caption or label text names: a day, a span within a month ("16-19
    DEC"), a span across months ("30 Nov-2 Dec") or years ("28 Dec 44 - 2 Jan 45"). The year is
    the one written, else one written elsewhere in the text, else ``hint_year``; with none there
    are no dates (null over a guess)."""
    low = (text or "").lower()
    year_in_text = _YEAR.search(low)
    hint = int(year_in_text.group(1)) if year_in_text else hint_year
    found: List[str] = []
    for m in _LIST.finditer(low):
        for day in re.findall(r"\d{1,2}", m.group(1)):
            found += _span("dm", (day, m.group(2), m.group(3)), hint)
    low = _LIST.sub(lambda m: " " * len(m.group(0)), low)
    for kind, pattern in _SPANS:
        for m in pattern.finditer(low):
            found += _span(kind, m.groups(), hint)
        low = pattern.sub(lambda m: " " * len(m.group(0)), low)
    return sorted(set(found))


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
        except (OSError, ValueError) as e:
            observe_warn_counted(
                "map_features",
                "place_unreadable",
                key=(type(e).__name__,),
                note=f"place file {f.name} could not be read, so its coordinates are missing "
                "from map geometry; fix or restore it, then re-run the coordinates step",
                error=type(e).__name__,
            )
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


class UnitLink(NamedTuple):
    """What a unit label gave: its group, the part shown, the commander as printed and his
    PersonID (each None when the label does not say or nothing fits)."""

    gid: Optional[str]
    sub_unit: Optional[str]
    commander: Optional[str]
    person_id: Optional[str]


class Linker:
    """Finds or creates the records a map's labels name. One per Phase 3 run (the indexes are read
    once and kept up to date as records are made); ``start_map`` resets the per-map counts.
    """

    def __init__(self, out: Path, book: str = "", grok_client: Any = None) -> None:
        self.out, self.book, self.grok_client = out, book, grok_client
        self.places_dir = out / "places"
        self.groups_dir = out / "people_groups"
        self.people_dir = out / "people"
        self.dates_dir = out / "dates"
        self.files: Dict[Tuple[str, str], Path] = {}  # (kind, id) -> record file
        self.created = {"places": 0, "people_groups": 0, "dates": 0}
        self.refused = (
            0  # creations the writers refused (cap, guard): the map is read again
        )
        self.limited = 0  # creations past MAX_NEW_PER_MAP: left unlinked, alerted
        self._place_names: Optional[Dict[str, str]] = None
        self._group_index: Optional[list] = None
        self._group_names: Optional[Dict[str, set]] = None
        self._person_index: Optional[Dict[str, list]] = None
        self._coords: Optional[Dict[str, Tuple[float, float]]] = None
        self._cache: Dict[Tuple[Any, ...], Optional[str]] = {}
        self._by_id: Dict[str, Dict[str, Path]] = {}
        self._date_keys: Optional[set] = None
        self._records: Dict[str, Dict[str, Any]] = {}
        self.area: Any = None  # geocode_context.Area of the map being linked
        self.map_rec: Optional[Dict[str, Any]] = None  # the Map record being linked
        self.area_from: Tuple[int, int] = (
            0,
            0,
        )  # (context, matched) places of the area
        self._by_sub_event: Optional[Dict[str, List[str]]] = None
        self.creating = (
            True  # False on the matching pass: a place not found is not made yet
        )
        self.far_matches = 0  # same-name places rejected as too far from the map's area

    def start_map(self, book: str) -> None:
        self.book = book
        self.created = {"places": 0, "people_groups": 0, "dates": 0}
        self.refused = self.limited = self.far_matches = 0
        self.area, self.creating = None, True
        # a place's answer depends on the map's area ("Champs" on an Ardennes map is not the one
        # on a map of Paris): place answers are per map; units and dates are not
        self._cache = {k: v for k, v in self._cache.items() if k[0] != "place"}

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

    def _room(self, entity: str, cap: int = 0) -> bool:
        """Whether this map may still create a record of ``entity`` (else counted and False)."""
        if self.created[entity] < (cap or MAX_NEW_PER_MAP):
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
        """The PlaceID of a printed name: a place the map's context names, else an existing place
        inside the map's area, else (on the linking pass) a new place carrying the area.
        """
        if not label:
            return None
        if not self.creating:
            return self._match_place(
                label, name_en
            )  # the matching pass is not remembered
        return self._cached(
            ("place", label.casefold()), lambda: self._resolve_place(label, name_en)
        )

    def _record_of(self, pid: str) -> Dict[str, Any]:
        """A place record, read once per run (a map adds only mentions to it, not context)."""
        if pid not in self._records:
            f = self._files_by_id("place").get(pid) or self.files.get(("place", pid))
            try:
                rec = json.loads(f.read_text(encoding="utf-8")) if f else {}
            except (OSError, ValueError) as e:
                rec = {}
                observe_warn_counted(
                    "map_features",
                    "place_record_unreadable",
                    key=(type(e).__name__,),
                    note="an existing place record could not be read, so a map may miss its "
                    "context and create a duplicate place; fix or restore the file "
                    f"{f.name if f else pid}, then re-run",
                    place_id=pid,
                    error=type(e).__name__,
                )
            self._records[pid] = rec if isinstance(rec, dict) else {}
        return self._records[pid]

    def places_by_sub_event(self) -> Dict[str, List[str]]:
        """Sub-eventID -> the places whose event mentions are in it (built once per run)."""
        if self._by_sub_event is None:
            index: Dict[str, List[str]] = {}
            for pid in self._files_by_id("place"):
                for m in self._record_of(pid).get("event_mentions") or []:
                    sub = (
                        m.get("Sub-eventID") or m.get("Sub_eventID")
                        if isinstance(m, dict)
                        else None
                    )
                    if isinstance(sub, str) and sub:
                        index.setdefault(sub, []).append(pid)
            self._by_sub_event = index
        return self._by_sub_event

    def _in_area(self, pid: str) -> bool:
        """Whether an existing place can be the one this map shows (no area, or no coordinates
        yet: it can; coordinates far outside the map's area: it cannot)."""
        if self.area is None:
            return True
        c = _coords_of(self._record_of(pid))
        return c is None or self.area.holds(*c)

    def _match_place(self, label: str, name_en: Optional[str]) -> Optional[str]:
        """A place the map's context names, else an existing place inside the map's area."""
        from src.extraction.weather_central import _match_place_id

        names = [n for n in (label, name_en) if n]
        area_names = self.area.names if self.area is not None else {}
        for name in names if area_names else []:
            pid = _match_place_id(name, area_names)
            if pid:
                return pid  # a place the passages citing this map name
        for name in names:
            pid = _match_place_id(name, self._names())
            if pid and self._in_area(pid):
                return pid
            self.far_matches += bool(
                pid
            )  # the same name, another place: not linked to it
        return None

    def _resolve_place(self, label: str, name_en: Optional[str]) -> Optional[str]:
        pid = self._match_place(label, name_en)
        if pid or not self._room("places"):
            return pid
        name = name_en or label
        if name.casefold() in self._names() and self.area is not None:
            # the name is another place's (far away): this one is named with its country
            if not self.area.country:
                observe_warn(
                    "map_features",
                    "place_name_taken",
                    note="a place on a map has the name of a place far from the map's area and "
                    "the map's country is not known, so it is left unlinked; give the existing "
                    "place a country, or add this one by hand",
                    label=label,
                )
                return None
            name = f"{name}, {self.area.country}"
        return self._create_place(name, self._names())

    def _create_place(self, name: str, names: Dict[str, str]) -> Optional[str]:
        from src.extraction.entity_writers import find_or_create_place

        mention = {"geocode_context": self.area.to_record()} if self.area else {}
        try:
            f = find_or_create_place(name, self.places_dir, mention)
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
        self, label: Optional[str], affiliation, echelon, branch, parsed=None
    ) -> Optional[str]:
        """The GroupID of a unit label: an existing group (the shared unit key, narrowed by the
        symbol's affiliation, echelon and branch), else a new group (owner 2026-12-01: a unit new
        to us is created, as every extractor does; dedup review catches a near-duplicate). The
        label is military map notation (owner 2026-12-16): the unit is found, and created, by its
        parsed DESIGNATION ("4th Division" for "XX 4"), never by the raw label, and a label that
        names only a commander has no unit.
        """
        from src.extraction.map_unit_label import parse_unit_label

        if not label:
            return None
        parsed = parsed or parse_unit_label(label, echelon, branch)
        key = ("group", label.casefold(), affiliation, echelon, branch)
        return self._cached(
            key, lambda: self._resolve_group(parsed, affiliation, echelon, branch)
        )

    def unit(
        self, label: Optional[str], affiliation, echelon, branch, extra: Any = None
    ) -> "UnitLink":
        """A unit label's group, the part of it shown and its commander (a person record when ONE
        fits). ``extra`` is the feature's additionalInformation ("commander: Col Millett").
        """
        from src.extraction.map_unit_label import commander_in, parse_unit_label

        parsed = parse_unit_label(label, echelon, branch)
        gid = self.group(label, affiliation, echelon, branch, parsed)
        commander = parsed.person or commander_in(extra)
        return UnitLink(
            gid, parsed.sub_unit, commander, self.person(commander, affiliation)
        )

    def person(
        self, text: Optional[str], affiliation: Optional[str] = None
    ) -> Optional[str]:
        """The PersonID of a commander printed as "Col Millett" (map_person_match: one person fits
        and is corroborated by rank or book and the symbol's ``affiliation``, else None).
        """
        from src.extraction.map_person_match import load_person_index, resolve_person

        if not text:
            return None
        if self._person_index is None:
            self._person_index = load_person_index(self.people_dir)
        pid = resolve_person(text, self._person_index, self.book, affiliation)
        if pid:
            self.note_existing("person", pid)
        return pid

    def _resolve_group(self, parsed, affiliation, echelon, branch) -> Optional[str]:
        from src.extraction.group_resolver import build_group_name_index
        from src.extraction.map_unit_label import creatable
        from src.extraction.map_unit_match import load_group_index, resolve_parsed

        if self._group_index is None:
            self._group_index = load_group_index(self.groups_dir)
        if self._group_names is None:
            self._group_names = build_group_name_index(self.groups_dir)
        gid = resolve_parsed(
            parsed, affiliation, echelon, self._group_index, branch, self._group_names
        )
        name = parsed.designation
        if gid or not (name and creatable(name) and usable_unit_label(name)):
            return gid
        return self._create_group(name) if self._room("people_groups") else None

    def _create_group(self, label: str) -> Optional[str]:
        from src.extraction.entity_writers import find_or_create_group
        from src.extraction.group_resolver import add_group_name
        from src.extraction.map_unit_match import index_entry

        # Only the name: a symbol's "friend" / "hostile" is relative to the map's maker (a German
        # Feindlage map plots the Allies as the enemy), so no side is written onto the record.
        try:
            f = find_or_create_group(
                {"group_name": label},
                self.groups_dir,
                self.book,
                grok_client=self.grok_client,
            )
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
        if self._group_names is not None:
            add_group_name(self._group_names, label, gid)
        return gid

    # --- dates --------------------------------------------------------------------------------

    def date(self, iso: str) -> Optional[str]:
        return self._cached(("date", iso), lambda: self._resolve_date(iso))

    def _resolve_date(self, iso: str) -> Optional[str]:
        from src.extraction.entity_writers import find_or_create_date

        known = self._date_known(
            iso
        )  # dates are bounded by the calendar: no per-map cap
        try:
            f = find_or_create_date({"date_start": iso}, self.dates_dir)
        except (ValueError, RuntimeError) as e:
            self._refused("date_not_created", e, date=iso)
            return None
        did = _record_id(f, "DateID")
        if did:
            self.files[("date", did)] = f
            self._date_keys_add(iso)  # remembered only once the record exists
            if not known:
                self.created["dates"] += 1
                self._register("dates", f)
        else:
            self._refused(
                "date_unreadable",
                ValueError("date record has no readable DateID"),
                date=iso,
            )
        return did

    def _date_known(self, iso: str) -> bool:
        from src.extraction.dates import _normalize_date_key
        from src.utils.entity_records import load_json_index_keys

        if self._date_keys is None:
            self._date_keys = set(load_json_index_keys(self.dates_dir / "index.json"))
        return _normalize_date_key(iso) in self._date_keys

    def _date_keys_add(self, iso: str) -> None:
        from src.extraction.dates import _normalize_date_key

        if self._date_keys is not None:
            self._date_keys.add(_normalize_date_key(iso))

    # --- record files -------------------------------------------------------------------------

    def _files_by_id(self, kind: str) -> Dict[str, Path]:
        """id -> record file of every existing record of ``kind`` (read once per run)."""
        if kind not in self._by_id:
            d = {
                "place": self.places_dir,
                "group": self.groups_dir,
                "date": self.dates_dir,
                "person": self.people_dir,
            }[kind]
            field_ = {
                "place": "PlaceID",
                "group": "GroupID",
                "date": "DateID",
                "person": "PersonID",
            }[kind]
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
    except (OSError, ValueError) as e:
        observe_warn_counted(
            "map_features",
            "record_unreadable",
            key=(field_, type(e).__name__),
            note=f"record file {f.name} could not be read, so it is treated as missing and a "
            "map may create a duplicate; fix or restore the file, then re-run",
            error=type(e).__name__,
        )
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
        link = linker.unit(
            props.get("original_label"),
            props.get("affiliation"),
            props.get("echelon"),
            props.get("branch"),
            props.get("additionalInformation"),
        )
        props["GroupID"] = link.gid
        for key, value in (
            ("sub_unit", link.sub_unit),
            ("commander", link.commander),
            ("PersonID", link.person_id),
        ):
            if value:
                props[key] = value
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


def _citing_sub_events(map_rec: Dict[str, Any]) -> set:
    refs = [r for r in map_rec.get("references") or [] if isinstance(r, dict)]
    subs = {str(r.get("Sub_eventID") or r.get("sub_event_id") or "") for r in refs}
    subs.add(str(map_rec.get("Sub_eventID") or ""))
    subs.discard("")
    return subs


def _context_places(linker: "Linker", map_rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The place records the map's context names: the places mentioned in the sub-events that
    cite it (a Green Book chapter's text about the map), and the place a web map was found for.
    """
    index = linker.places_by_sub_event()
    pids = {pid for sub in _citing_sub_events(map_rec) for pid in index.get(sub, ())}
    out = [linker._record_of(pid) for pid in sorted(pids)]
    searched = map_rec.get("place_name")
    if isinstance(searched, str) and searched:
        from src.extraction.weather_central import _match_place_id

        pid = _match_place_id(searched, linker._names())
        if pid:
            out.append(linker._record_of(pid))
    return out


def _area_text(map_rec: Dict[str, Any], fc: Dict[str, Any]) -> str:
    raw = map_rec.get("depicted")
    depicted: Dict[str, Any] = raw if isinstance(raw, dict) else {}
    parts = [
        fc.get("map_title") or map_rec.get("map_title"),
        depicted.get("front_line_or_sector"),
        depicted.get("operation"),
        map_rec.get("Event_Name"),
    ]
    return "; ".join(str(p) for p in parts if isinstance(p, str) and p)


def _set_area(fc: Dict[str, Any], linker: "Linker") -> None:
    """Match the map's places without creating any, then set the map's area (``linker.area``) so
    the linking pass can tell a same-name place elsewhere from this one and give a new place its
    expected area. The area is seeded by the map's context (the citing passages' places, the
    place a web map was found for); a matched place joins it only when it is inside that context
    area (a same-name place elsewhere must not pull the area towards itself). With no context, the
    matched places make the area and the strays outside it are dropped."""
    from src.utils.geocode_context import area_of

    map_rec = linker.map_rec or {}
    context = _context_places(linker, map_rec)
    linker.creating = False
    linker.area = area_of(context)
    matched = [linker._record_of(pid) for pid in _matched_places(fc, linker)]
    if linker.area is not None:
        matched = [r for r in matched if _inside(linker.area, r)]
    else:
        rough = area_of(matched)
        matched = [r for r in matched if rough is None or _inside(rough, r)]
    linker.area = area_of(
        [*context, *matched], text=_area_text(map_rec, fc), map_id=fc.get("MapID")
    )
    linker.area_from = len(context), len(matched)
    linker.creating = True


def _matched_places(fc: Dict[str, Any], linker: "Linker") -> List[str]:
    out = []
    for f in fc["features"]:
        p = f["properties"]
        own = [(p.get("original_label"), p.get("additionalInformation"))]
        labels = own if p["feature_kind"] == "place" else []
        labels += [(a.get("label"), None) for a in p.get("anchors") or []]
        out += [pid for pid in (linker.place(lb, en) for lb, en in labels) if pid]
    return out


def _inside(area: Any, rec: Dict[str, Any]) -> bool:
    c = _coords_of(rec)
    return c is None or area.holds(*c)


def _unresolved(p: Dict[str, Any]) -> bool:
    """A place or unit feature whose own record is not linked. A unit label that names only its
    commander ("Col. Millett") is linked by the person."""
    if p["feature_kind"] == "place":
        return not p.get("PlaceID")
    if p["feature_kind"] == "unit_position":
        return not (p.get("GroupID") or p.get("PersonID"))
    return False


def resolve(
    fc: Dict[str, Any],
    linker: Linker,
    hint_year: Optional[int],
    map_date_text: Optional[str] = None,
) -> Dict[str, int]:
    """Set every id on ``fc`` (features, anchors, legend) through ``linker``. Returns the count of
    features whose own place or unit stayed unlinked (``unresolved``)."""
    _set_area(fc, linker)
    dates = _link_legend(fc, linker, hint_year)
    legend_days = sorted({d for v in dates.values() for d in v})
    map_dates = parse_dates(map_date_text, hint_year) or (
        legend_days if len(dates) == 1 else []
    )
    unresolved = 0
    for f in fc["features"]:
        p = f["properties"]
        _link_feature(p, linker, dates, map_dates, hint_year)
        unresolved += _unresolved(p)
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
    # on the commander: the unit he commands there, where and when (owner 2026-12-16)
    add(
        "person",
        p.get("PersonID"),
        _mention(*base, GroupID=gid, PlaceIDs=places, DateIDs=days),
    )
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
    from src.utils.record_delta import persist_delta

    prov = fc.get("provenance") or {}
    before = {k: v for k, v in map_rec.items() if k != "features_provenance"}
    map_rec["features_provenance"] = {
        "read_at": prov.get("read_at")
        or _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "features": len(fc["features"]),
        "tiles": prov.get("tiles"),
        "model": prov.get("model"),
        "request_ids": prov.get("request_ids"),
        "image_url": prov.get("image_url"),
        "found_in": prov.get("found_in"),
        **{k: prov[k] for k in ("features_truncated", "features_dropped") if k in prov},
    }
    # only features_provenance, onto the CURRENT record (the reading took minutes: a vision answer
    # or a linked mention stored meanwhile must survive)
    # a refused write was alerted centrally (update_refused); the map stays unread
    return persist_delta(map_file, before, map_rec, map_file.parent.name)


def stamp_book(
    fc: Dict[str, Any], map_rec: Dict[str, Any], content_dir: Path, fallback: str = ""
) -> bool:
    """Stamp the book the map is printed in and its BookID on the features file (provenance back
    to the source: the Map record's figure and the paragraphs that cite it). True when changed.
    Only a book that is a safe slug with a ``content_dir/<book>`` folder is stamped.
    """
    from src.extraction.map_provenance import map_book
    from src.utils.deterministic_ids import book_id

    book = map_book(map_rec, content_dir, fallback)
    if not book:
        return False
    want = {"book": book, "BookID": book_id(book)}
    changed = any(fc.get(k) != v for k, v in want.items())
    fc.update(want)
    return changed


def _is_complete(stored: bool, linker: "Linker", linked: int, wanted: int) -> bool:
    """Everything stored and linked. A map cut by MAX_FEATURES is complete too: the cut is
    recorded (features_truncated) and alerted once; re-reading gives the same answer."""
    return bool(stored and linker.refused == 0 and linked == wanted)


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
    linker.map_rec = map_rec
    stats = resolve(fc, linker, _year_hint(map_rec), window)
    build_geometry(fc, linker.coordinates())
    mentions = collect_mentions(fc, linker)
    derive_extent(fc)
    stamp_book(fc, map_rec, linker.out / "content", linker.book)
    for item in fc.get("legend") or []:
        item.pop("_dates", None)  # working field, not in the schema
    target = linker.out / "map_features" / f"{fc['MapID']}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    stored = bool(write_json_with_lock(target, fc, entity="map_features"))
    linked = sum(append_map_mentions(f, ms) for f, ms in mentions.items())
    complete = _is_complete(stored, linker, linked, len(mentions))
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
        far_matches=linker.far_matches,
        area_country=getattr(linker.area, "country", None),
        area_center=(
            f"{linker.area.latitude:.3f},{linker.area.longitude:.3f}"
            if linker.area
            else "none"
        ),
        area_radius_km=round(linker.area.radius_km) if linker.area else None,
        area_context_places=linker.area_from[0],
        area_matched_places=linker.area_from[1],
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
    changed = refused = 0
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
                note="a map features file could not be read, so its geometry was not updated; fix or "
                "restore the file, then re-run the Phase 3 coordinates step",
            )
            continue
        if isinstance(fc, dict) and build_geometry(fc, coords):
            if write_json_with_lock(f, fc, entity="map_features"):
                changed += 1
            else:
                refused += 1
    if refused:
        observe_error(
            "map_features",
            "coordinates_refused",
            refused=refused,
            note=f"{refused} map features files were refused by the schema guard, so their "
            "geometry was not updated with the geocoded coordinates (the BLOCKED lines name "
            "the files). Fix the files, then re-run the Phase 3 coordinates step",
        )
    observe("map_features", "coordinates", files_changed=changed, refused=refused)
    return changed

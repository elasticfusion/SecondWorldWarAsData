"""Phase 3, deterministic (no Grok, no network): repair stored weather records and link them back.

Run after the places are geocoded and BEFORE the providers are asked (``weather_observations``).
Each record is re-derived from what it already holds, so a re-run changes nothing:

* coordinates: ``location.latitude/longitude`` from the record's PlaceID (the place is geocoded
  now; Phase 2 runs before geocoding, so they were null); a place named but not linked is matched
  to a PlaceID (``place_basis`` stated); a record that names no place takes the place its quote /
  its sub-event gives (``quote`` / ``sub_event_only``);
* the wind and temperature fields from the statement's own words (``weather_text``);
* ``time_source`` (+ basis, words) and ``altitude`` from the first statement's quote, the source
  document's side and the linked units (``weather_text.record_fields``);
* a date + DateID + ``date_basis`` for a record without one (``weather_context``); a forecast's
  stated date moves to ``forecast_for`` and its ``date`` becomes the day it was made;
* a record that cannot be dated even from its event's dates is NOT touched (the schema refuses an
  undated record): it is listed in ``.needs_date.json`` and said once, with the action.

``link_weather`` then writes ``weather_mentions`` on each place and date the weather records
name: the back-link every entity needs to its sub-events.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.extraction.weather_central import made_after_target
from src.extraction.weather_context import statement_key
from src.utils.observe import observe, observe_warn_counted

logger = logging.getLogger(__name__)

_COUNTS = (
    "scanned",
    "changed",
    "coordinates",
    "place_linked",
    "place_from_context",
    "text_fields",
    "time_source",
    "altitude",
    "date_from_context",
    "forecast_moved",
    "forecast_no_context",
    "date_id_linked",
    "time_source_cleared",
    "needs_date",
    "no_mentions",
    "refused",
)


def _unit_names(out: Path) -> Dict[str, List[str]]:
    """sub-event id -> the names and types of the people_groups mentioned in it (an air unit
    makes its weather an air observation)."""
    from src.utils.entity_records import is_record_file, load_record

    names: Dict[str, List[str]] = {}
    for f in sorted((out / "people_groups").glob("*.json")):
        if not is_record_file(f):
            continue
        rec = load_record(f, "weather_repairs")
        if not isinstance(rec, dict):
            continue
        label = [rec.get("group_name"), rec.get("common_name"), rec.get("group_type")]
        for m in rec.get("event_mentions") or []:
            sid = m.get("Sub_eventID") if isinstance(m, dict) else None
            if sid:
                names.setdefault(sid, []).extend(str(x) for x in label if x)
    return names


def _first_mention(rec: Dict[str, Any]) -> Dict[str, Any]:
    for m in rec.get("event_mentions") or []:
        if isinstance(m, dict) and m.get("Sub_eventID"):
            return m
    return {}


def _quote(rec: Dict[str, Any]) -> Optional[str]:
    q = (rec.get("extracted_data") or {}).get("original_text")
    return q or _first_mention(rec).get("original_text")


class _Repair:
    """What one pass knows (places, context, units) and counts."""

    def __init__(self, out: Path):
        from src.extraction.map_feature_links import place_coordinates
        from src.extraction.places import _build_place_name_index
        from src.extraction.weather_central import _lookup_of, date_records
        from src.extraction.weather_context import load_context

        self.out = out
        self.coords = place_coordinates(out / "places")
        self.name_to_id, _files = _build_place_name_index(out / "places")
        self.ctx = load_context(out)
        self.units = _unit_names(out)
        records = date_records(out / "dates")
        self.date_ids = _lookup_of(records)
        self.date_by_id = {d["DateID"]: d for d in records}
        self.counts: Dict[str, int] = dict.fromkeys(_COUNTS, 0)
        self.reason = "no_date_in_event"
        self.dated: Dict[str, Any] = {"ids": set(), "statements": set()}
        self.review: List[Dict[str, Any]] = []

    # -- places and coordinates --------------------------------------------------------------

    def _link_named(self, loc: Dict[str, Any], name: str) -> None:
        from src.extraction.weather_central import _match_place_id

        pid = _match_place_id(name, self.name_to_id)
        if pid:
            loc["PlaceID"] = pid
            loc["place_basis"] = loc.get("place_basis") or "stated"
            self.counts["place_linked"] += 1

    def _context_place(self, loc: Dict[str, Any], rec: Dict[str, Any]) -> None:
        from src.extraction.weather_context import choose_place

        sub = _first_mention(rec).get("Sub_eventID", "")
        chosen = choose_place(self.ctx, sub, _quote(rec))
        if chosen:
            loc["PlaceID"] = chosen["PlaceID"]
            loc["place_name"] = self.ctx.place_display.get(chosen["PlaceID"], "")
            loc["place_basis"] = chosen["basis"]
            self.counts["place_from_context"] += 1

    def place(self, rec: Dict[str, Any]) -> None:
        loc = rec.setdefault("location", {})
        name = str(loc.get("place_name") or "").strip()
        if not loc.get("PlaceID"):
            if name:
                self._link_named(loc, name)
            else:
                self._context_place(loc, rec)
        xy = self.coords.get(loc.get("PlaceID") or "")
        if xy and (loc.get("latitude"), loc.get("longitude")) != xy:
            loc["latitude"], loc["longitude"] = xy
            self.counts["coordinates"] += 1

    # -- the statement's words ---------------------------------------------------------------

    def words(self, rec: Dict[str, Any]) -> None:
        from src.extraction.weather_text import fill_text_fields

        filled = 0
        for stmt in [rec.get("extracted_data"), *(rec.get("event_mentions") or [])]:
            if isinstance(stmt, dict):
                filled += len(fill_text_fields(stmt))
        self.counts["text_fields"] += filled

    def _units_of(self, rec: Dict[str, Any]) -> Tuple[str, ...]:
        """The names / types of the units mentioned in the record's sub-events."""
        sids = [
            x.get("Sub_eventID")
            for x in rec.get("event_mentions") or []
            if isinstance(x, dict)
        ]
        return tuple(n for s in sids if s for n in self.units.get(s, []))

    def _mention_fields(self, rec: Dict[str, Any]) -> List[Dict[str, Any]]:
        """``record_fields`` of each mention's OWN quote and sub-event units (the record's first
        quote when it has no mention with one)."""
        from src.extraction.weather_text import record_fields

        first = _first_mention(rec)
        ed = rec.get("extracted_data") or {}
        identity = (
            first.get("series"),
            ed.get("book") or first.get("book"),
            ed.get("author"),
        )
        mentions = [
            m
            for m in rec.get("event_mentions") or []
            if isinstance(m, dict) and m.get("original_text")
        ]
        if not mentions:
            return [record_fields(_quote(rec), identity, self._units_of(rec))]
        return [
            record_fields(
                m["original_text"],
                identity,
                self._units_of_mention(m),
            )
            for m in mentions
        ]

    def _units_of_mention(self, m: Dict[str, Any]) -> tuple:
        sid = m.get("Sub_eventID")
        return tuple(self.units.get(sid, [])) if sid else ()

    def clock_and_height(self, rec: Dict[str, Any]) -> None:
        """``time_source*`` and ``altitude`` from every mention: where the mentions disagree the
        record-level value is null (one statement's clock / height is not another's)."""
        per_mention = self._mention_fields(rec)
        got = {
            k: (
                per_mention[0][k]
                if all(f[k] == per_mention[0][k] for f in per_mention)
                else None
            )
            for k in per_mention[0]
        }
        changed = {k for k, v in got.items() if rec.get(k) != v}
        if rec.get("time_source") and got["time_source"] is None:
            self.counts["time_source_cleared"] += 1
        rec.update({k: got[k] for k in changed})
        self.counts["altitude"] += "altitude" in changed
        self.counts["time_source"] += bool(changed - {"altitude"})

    # -- the date ----------------------------------------------------------------------------

    @staticmethod
    def _kind(rec: Dict[str, Any]) -> str:
        return (rec.get("extracted_data") or {}).get("observation_type") or "observed"

    def _is_old_forecast(self, rec: Dict[str, Any]) -> bool:
        """A stored forecast with no date_basis is an earlier record: its date was the day the
        forecast is FOR (the earlier prompt), now ``forecast_for``."""
        return (
            self._kind(rec) == "forecast"
            and bool(rec.get("date") and rec.get("DateID"))
            and not rec.get("date_basis")
            and not rec.get("forecast_for")
        )

    def _link_own_date(self, rec: Dict[str, Any]) -> Optional[str]:
        """DateID of the record's OWN date (a stored date with no DateID): the Date entity whose
        ``date_start`` is that day (basis ``stated``), else the narrowest interval covering it
        (``interval_match``). None: no Date entity has it."""
        from src.extraction.weather_central import resolve_date_match

        date_id, _clock, exact = resolve_date_match(rec["date"], self.date_ids)
        if date_id:
            rec["DateID"] = date_id
            self.counts["date_id_linked"] += 1
            return "stated" if exact else "interval_match"
        return None

    def _basis_of_own_date(self, rec: Dict[str, Any]) -> Optional[str]:
        """The basis of a stored date that has a DateID and none stated: ``stated`` when that Date
        entity starts on the day, ``interval_match`` when it only covers it; null when the DateID
        is not the Date entity found for that day (not verifiable), and for a legacy forecast (its
        date IS its target)."""
        if self._kind(rec) == "forecast" and rec.get("forecast_for") == rec["date"]:
            return None
        entity = self.date_by_id.get(rec["DateID"])
        if not entity:
            return None
        if entity["date_start"] == rec["date"]:
            return "stated"
        lo, hi = entity.get("resolved_earliest"), entity.get("resolved_latest")
        return (
            "interval_match"
            if lo and hi and lo[:10] <= rec["date"] <= hi[:10]
            else None
        )

    def _move_forecast(self, rec: Dict[str, Any]) -> None:
        """An old forecast: its date becomes ``forecast_for``; the made-date comes from the
        context (never the target's own day), or the record keeps ``date`` == ``forecast_for``
        with a null ``date_basis`` (counted ``forecast_no_context``)."""
        from src.extraction.weather_context import choose_forecast_dates

        target = rec["date"]
        m = _first_mention(rec)
        _t, made = choose_forecast_dates(
            self.ctx,
            m.get("EventID", ""),
            m.get("Sub_eventID", ""),
            _quote(rec),
            target,
        )
        rec["forecast_for"] = target
        if made is None or made_after_target(made.date, target):
            self.counts["forecast_no_context"] += 1
            return
        self.counts["forecast_moved"] += 1
        self._set_choice(rec, made)

    @staticmethod
    def _set_choice(rec: Dict[str, Any], choice: Any) -> None:
        rec.update(
            date=choice.date,
            date_end=choice.date_end,
            DateID=choice.date_id,
            date_basis=choice.basis,
            date_source_text=choice.source_text,
        )

    def _date_from_context(self, rec: Dict[str, Any]) -> bool:
        from src.extraction.weather_context import choose_date, choose_forecast_dates

        m = _first_mention(rec)
        ev, sub, quote = m.get("EventID", ""), m.get("Sub_eventID", ""), _quote(rec)
        if self._kind(rec) == "forecast":
            target, choice = choose_forecast_dates(
                self.ctx, ev, sub, quote, rec.get("forecast_for") or None
            )
            rec["forecast_for"] = rec.get("forecast_for") or target
            if choice and made_after_target(choice.date, rec["forecast_for"]):
                self.reason, choice = "forecast_before_made", None
        else:
            choice = choose_date(self.ctx, ev, sub, quote)
        if choice is None:
            return False
        self.counts["date_from_context"] += 1
        self._set_choice(rec, choice)
        return True

    def date(self, rec: Dict[str, Any]) -> bool:
        """Settle ``date`` / ``DateID`` / ``date_basis``. False: no date anywhere (to review;
        ``self.reason`` says why)."""
        self.reason = "no_date_in_event"
        linked = None
        if rec.get("date") and not rec.get("DateID"):
            linked = self._link_own_date(rec)
            if linked is None:
                self.reason = "no_date_entity"
                return False
        if not (rec.get("date") and rec.get("DateID")):
            return self._date_from_context(rec)
        if self._is_old_forecast(rec):
            self._move_forecast(rec)
        elif not rec.get("date_basis"):
            rec["date_basis"] = linked or self._basis_of_own_date(rec)
        return True

    def _note_dated(self, rec: Dict[str, Any]) -> None:
        """Remember a record that has its date: a review entry for it is stale."""
        self.dated["ids"].add(rec.get("WeatherID"))
        for m in rec.get("event_mentions") or []:
            if isinstance(m, dict):
                self.dated["statements"].add(
                    statement_key(
                        {
                            "Sub_eventID": m.get("Sub_eventID"),
                            "observation_type": m.get("observation_type"),
                            "place_name": (rec.get("location") or {}).get("place_name"),
                            "forecast_for": rec.get("forecast_for"),
                            "original_text": m.get("original_text"),
                        }
                    )
                )

    def one(self, f: Path) -> bool:
        """Repair one record file; True when it was written."""
        from src.utils.entity_records import load_record
        from src.utils.record_delta import persist_delta

        rec = load_record(f, "weather_repairs")
        if rec is None:
            return False
        self.counts["scanned"] += 1
        if not rec.get("event_mentions"):
            self.counts["no_mentions"] += 1
        before = copy.deepcopy(rec)
        after = copy.deepcopy(rec)
        if not self.date(after):
            self.counts["needs_date"] += 1
            self.review.append(
                {
                    "reason": self.reason,
                    "WeatherID": rec.get("WeatherID"),
                    "file": f.name,
                    "original_text": _quote(rec),
                    "observation_type": self._kind(rec),
                    "place_name": (rec.get("location") or {}).get("place_name"),
                    "forecast_for": rec.get("forecast_for"),
                    "Sub_eventID": _first_mention(rec).get("Sub_eventID"),
                    "EventID": _first_mention(rec).get("EventID"),
                    "book": (rec.get("extracted_data") or {}).get("book"),
                }
            )
            return False  # untouched: the schema would refuse an undated record
        self._note_dated(rec)
        self.place(after)
        self.words(after)
        self.clock_and_height(after)
        if after == before:
            return False
        if not persist_delta(f, before, after, "weather_repairs"):
            self.counts["refused"] += 1
            return False
        self.counts["changed"] += 1
        return True


def _scan(rep: "_Repair", weather_dir: Path, max_items: int) -> None:
    """Repair each record file under ``weather_dir`` (stops after ``max_items`` when set)."""
    from src.utils.entity_records import is_record_file

    for f in sorted(weather_dir.glob("*.json")):
        if is_record_file(f):
            rep.one(f)
            if max_items and rep.counts["scanned"] >= max_items:
                break


def _sync_review(rep: "_Repair", weather_dir: Path, max_items: int) -> None:
    """Write the parked statements, prune the dated ones (a whole pass only), alert once."""
    from src.extraction.weather_context import (
        alert_needs_date,
        prune_review,
        write_review,
    )

    if rep.review:
        write_review(weather_dir, rep.review)
    if not (max_items and rep.counts["scanned"] >= max_items):  # a whole pass only
        prune_review(weather_dir, rep.dated["ids"], rep.dated["statements"])
    alert_needs_date(weather_dir)


def _warn_no_mentions(counts: Dict[str, int]) -> None:
    if counts["no_mentions"]:
        observe_warn_counted(
            "weather",
            "records_without_mentions",
            key=("run",),
            every=10**9,
            note=f"{counts['no_mentions']} weather record(s) name no sub-event (no "
            "event_mentions), so they cannot be traced to their text; re-run Phase 2 weather for "
            "their book so the mention is added",
        )


def _summary_notes(counts: Dict[str, int]) -> str:
    notes = []
    if counts["time_source_cleared"]:
        notes.append(
            f"{counts['time_source_cleared']} record(s) had time_source cleared: their "
            "statements disagree on whose clock"
        )
    if counts["forecast_no_context"]:
        notes.append(
            f"{counts['forecast_no_context']} old forecast(s) have no made-date in the "
            "context: date == forecast_for, date_basis null"
        )
    return "; ".join(notes)


def repair_weather(out: Path, max_items: int = 0) -> Dict[str, int]:
    """Repair every weather record under ``out/weather``; returns the counts."""
    weather_dir = Path(out) / "weather"
    if not weather_dir.exists():
        return {}
    rep = _Repair(Path(out))
    _scan(rep, weather_dir, max_items)
    _sync_review(rep, weather_dir, max_items)
    _warn_no_mentions(rep.counts)
    fields: Dict[str, Any] = dict(rep.counts)
    observe(
        "weather", "repairs", status="ok", note=_summary_notes(rep.counts), **fields
    )
    return rep.counts


# ---- back-links -----------------------------------------------------------------------------------


def _one_item(rec: Dict[str, Any], m: Dict[str, Any]) -> Dict[str, Any]:
    kind = (rec.get("extracted_data") or {}).get("observation_type")
    return {
        "WeatherID": rec["WeatherID"],
        "observation_type": m.get("observation_type") or kind,
        "date": rec.get("date") or None,
        "EventID": m.get("EventID") or None,
        "Sub_eventID": m.get("Sub_eventID") or None,
    }


def _mention_items(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One back-link item per mention of the weather record (one with no sub-event when it
    has none: the record is still listed on its place and date)."""
    mentions = [m for m in rec.get("event_mentions") or [] if isinstance(m, dict)]
    return [_one_item(rec, m) for m in mentions or [{}]]


def _weather_by_target(weather_dir: Path) -> Tuple[Dict[str, list], Dict[str, list]]:
    """({PlaceID: [mention items]}, {DateID: [mention items]}) over the weather records."""
    from src.utils.entity_records import is_record_file, load_record

    by_place: Dict[str, list] = {}
    by_date: Dict[str, list] = {}
    for f in sorted(weather_dir.glob("*.json")):
        if not is_record_file(f):
            continue
        rec = load_record(f, "weather_links")
        if not isinstance(rec, dict) or not rec.get("WeatherID"):
            continue
        items = _mention_items(rec)
        pid = (rec.get("location") or {}).get("PlaceID")
        if pid:
            by_place.setdefault(pid, []).extend(items)
        if rec.get("DateID"):
            by_date.setdefault(rec["DateID"], []).extend(items)
    return by_place, by_date


def _sorted(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(
        items, key=lambda i: (i["WeatherID"], str(i["Sub_eventID"]), str(i["EventID"]))
    )


def _link_one(f: Path, rec: Dict[str, Any], want: list, counts: Dict[str, int]) -> None:
    from src.utils.record_delta import persist_delta

    if (rec.get("weather_mentions") or []) == want:
        counts["unchanged"] += 1
        return
    after = copy.deepcopy(rec)
    if want:
        after["weather_mentions"] = want
    else:
        after.pop("weather_mentions", None)
    counts[
        "linked" if persist_delta(f, rec, after, "weather_links") else "refused"
    ] += 1


def _link_directory(
    directory: Path, key: str, targets: Dict[str, list], counts: Dict[str, int]
) -> None:
    from src.utils.entity_records import is_record_file, load_record

    seen = set()
    for f in sorted(directory.glob("*.json")):
        rec = load_record(f, "weather_links") if is_record_file(f) else None
        if not isinstance(rec, dict) or not rec.get(key):
            continue
        seen.add(rec[key])
        _link_one(f, rec, _sorted(targets.get(rec[key], [])), counts)
    counts["dangling"] += sum(1 for t in targets if t not in seen)


def link_weather(out: Path) -> Dict[str, int]:
    """Write ``weather_mentions`` on the places and dates the weather records name (derived from
    the weather records, idempotent). A weather record naming a place / date that no record has
    (merged away, not downloaded) is counted ``dangling`` and alerted once."""
    out = Path(out)
    weather_dir = out / "weather"
    if not weather_dir.exists():
        return {}
    by_place, by_date = _weather_by_target(weather_dir)
    counts = {"linked": 0, "unchanged": 0, "refused": 0, "dangling": 0}
    for sub, key, targets in (
        ("places", "PlaceID", by_place),
        ("dates", "DateID", by_date),
    ):
        if (out / sub).exists():
            _link_directory(out / sub, key, targets, counts)
    fields: Dict[str, Any] = dict(counts)
    if counts["dangling"] or counts["refused"]:
        observe_warn_counted(
            "weather",
            "links_incomplete",
            key=("run",),
            every=10**9,
            note=f"{counts['dangling']} weather link target(s) have no place / date record and "
            f"{counts['refused']} write(s) were refused; a place or date merged away is "
            "followed by re-running Phase 2 weather for the book (re-links by name); a refusal "
            "names its field in the BLOCKED line above",
            **fields,
        )
    observe("weather", "links", status="ok", **fields)
    return counts

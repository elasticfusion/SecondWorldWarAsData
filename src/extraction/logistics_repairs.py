"""Deterministic repair of the stored logistics records (owner 2026-12-16, logistics review; no Grok).

Reading ``output/logistics`` against its requirements found, among 923 records:

* half the dates "unknown" (468): the date is taken from the CONTEXT, as for images
  (``date_context``): the dated mention in the same sentence of the record's own paragraph, else
  that paragraph, else the nearest dated paragraph, else its sub-event / event range. The basis,
  the verbatim text and the Date entity are recorded on ``temporal``;
* unit links without an id although the group exists (242: OB WEST, COSSAC, SHAEF, Organization
  Todt - the unit-key resolver resolves numbered units only) and ids of group records that no
  longer exist (130, merged away): re-resolved by the merge pointer, else by name; an id that
  resolves to nothing is kept as ``stale_PeopleGroupID`` (never thrown away). A record that names
  no unit at all gets the unit its quote names among its sub-event's units;
* no place on half the records: the place its quote names among its sub-event's places, else the
  only one its paragraph names, else the sub-event's only place (``place_basis``);
* plain MOVEMENTS and REINFORCEMENTS of a unit are the unit's (owner: "it seems more like
  people_group record"): each linked unit gets a ``movements`` entry (its LogisticsID, quote,
  sub-event, date, places) and a mention of the sub-event (so the link pass lists the unit
  there); the logistics record is KEPT, marked ``recorded_on_unit`` - its mentions, casualty
  references and provenance stay whole, and logistics views leave it out of the problems. One
  that names no unit stays as it is, alerted, for the Phase 2 re-run.

Idempotent; every write goes through the schema guard; one bad record is alerted and skipped.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from src.extraction import date_context as dc
from src.utils.observe import observe, observe_warn

logger = logging.getLogger(__name__)

_COUNTS = (
    "records",
    "dated",
    "group_linked",
    "group_repointed",
    "group_unlinked_stale",
    "group_alias_unreadable",
    "group_from_quote",
    "place_linked",
    "recorded_on_units",
    "movement_without_group",
    "group_record_missing",
    "record_failed",
    "write_failed",
)
# how a date was found, strongest first. "stated": the fact's own date, its words found in the
# quote; "model_context": a date the model gave from the context whose words are not in the quote
_RANK = {
    "stated": 60,
    "same_sentence": 50,
    "same_paragraph": 40,
    "model_context": 35,
    "nearby_text": 30,
    "sub_event_range": 20,
    "event_range": 10,
}
_UNKNOWN = (None, "", "unknown")
_ROUTED_TYPES = ("movement", "reinforcement")
_SAMPLE = 20
_OUTAGE = object()  # id_aliases could not be read: change nothing


@dataclass
class Context:
    """What every record is repaired against, loaded once."""

    by_se: Dict[str, dc.SubEvent]
    se_book: Dict[str, dc.Book]
    place_links: Any
    group_paths: Dict[str, Path]  # GroupID -> its file
    group_names: Any
    unit_keys: Any
    groups_by_se: Dict[
        str, Dict[str, Set[str]]
    ]  # Sub_eventID -> folded name -> GroupIDs
    alias_memo: Dict[str, Any] = field(default_factory=dict)
    alias_down: bool = False
    samples: Dict[str, List[str]] = field(default_factory=dict)

    def note(self, key: str, value: str) -> None:
        self.samples.setdefault(key, []).append(value)


# ---- loading --------------------------------------------------------------------------------------


def _load_records(directory: Path) -> List[Tuple[Path, Dict[str, Any]]]:
    from src.utils.entity_records import is_record_file, load_record

    out = []
    for f in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        if not is_record_file(f) or f.is_symlink():
            continue
        rec = load_record(f, "logistics_repairs")
        if isinstance(rec, dict) and isinstance(rec.get("LogisticsID"), str):
            out.append((f, rec))
    return out


def _names_of(d: Dict[str, Any]) -> List[str]:
    aliases = d.get("aliases")
    names = [d.get("group_name"), d.get("name"), d.get("common_name")]
    names += list(aliases) if isinstance(aliases, list) else []
    return [n for n in names if isinstance(n, str)]


def _groups(groups_dir: Path) -> Tuple[Dict[str, Path], Dict[str, Dict[str, Set[str]]]]:
    """Every GroupID with its file, and per sub-event the names (folded) of the units it
    mentions."""
    from src.utils.entity_records import is_record_file, load_record

    paths: Dict[str, Path] = {}
    by_se: Dict[str, Dict[str, Set[str]]] = {}
    for gf in sorted(groups_dir.glob("*.json")) if groups_dir.is_dir() else []:
        if not is_record_file(gf) or gf.is_symlink():
            continue
        d = load_record(gf, "logistics_repairs")
        if isinstance(d, dict) and isinstance(d.get("GroupID"), str):
            paths[d["GroupID"]] = gf
            _add_group_names(d, by_se)
    return paths, by_se


def _add_group_names(d: Dict[str, Any], by_se: Dict[str, Dict[str, Set[str]]]) -> None:
    from src.extraction.group_resolver import _fold

    folded = {_fold(n) for n in _names_of(d) if len(_fold(n)) >= 3}
    for m in d.get("event_mentions") or []:
        if not (isinstance(m, dict) and isinstance(m.get("Sub_eventID"), str)):
            continue
        names_here = by_se.setdefault(m["Sub_eventID"], {})
        for n in folded:
            names_here.setdefault(n, set()).add(d["GroupID"])


def _context(out: Path) -> Context:
    from src.extraction.group_resolver import (
        build_group_name_index,
        build_group_unitkey_index,
    )
    from src.extraction.images import _place_links

    books, _all = dc._load(out)
    groups_dir = out / "people_groups"
    paths, by_se_groups = _groups(groups_dir)
    return Context(
        by_se={s: se for b in books.values() for s, se in b.sub_events.items()},
        se_book={s: b for b in books.values() for s in b.sub_events},
        place_links=_place_links(out / "places"),
        group_paths=paths,
        group_names=build_group_name_index(groups_dir),
        unit_keys=build_group_unitkey_index(groups_dir),
        groups_by_se=by_se_groups,
    )


def _temporal(rec: Dict[str, Any]) -> Dict[str, Any]:
    t = rec.get("temporal")
    return t if isinstance(t, dict) else {}


def _mentions(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [m for m in rec.get("event_mentions") or [] if isinstance(m, dict)]


def _mention(rec: Dict[str, Any]) -> Dict[str, Any]:
    ms = _mentions(rec)
    return ms[0] if ms else {}


def _seid(rec: Dict[str, Any]) -> str:
    seid = _mention(rec).get("Sub_eventID")
    return seid if isinstance(seid, str) else ""


def _paragraph(rec: Dict[str, Any]) -> Optional[int]:
    ps = [p for p in _mention(rec).get("paragraph_numbers") or [] if isinstance(p, int)]
    return ps[0] if ps else None


# ---- 1. the date from the context -----------------------------------------------------------------


def _same_sentence(mentions: List[dc.DateMention], quote: str) -> List[dc.DateMention]:
    """The date mentions whose quote and the record's quote overlap (one sentence: a prefix of
    one inside the other; a date quote spanning several sentences can overclaim)."""
    q = dc._norm(quote)
    if len(q) < dc._MIN_NEEDLE_CHARS:
        return []
    return [
        d
        for d in mentions
        if len(d.norm_quote) >= dc._MIN_NEEDLE_CHARS
        and (d.norm_quote[:60] in q or q[:60] in d.norm_quote)
    ]


def choose_date(rec: Dict[str, Any], ctx: Context) -> Optional[dc.DateChoice]:
    """The date of the record from its context (module docstring)."""
    se = ctx.by_se.get(_seid(rec))
    if se is None:
        return None
    at = _paragraph(rec)
    found = _paragraph_date(rec, se, at) if at is not None else None
    if found:
        return found
    book = ctx.se_book.get(_seid(rec))
    event = dc._event_dates(book, se) if book else []
    return dc._span(se.dates, "sub_event_range") or dc._span(event, "event_range")


def _paragraph_date(
    rec: Dict[str, Any], se: dc.SubEvent, at: int
) -> Optional[dc.DateChoice]:
    """The same sentence, else the record's own paragraph, else the nearest dated paragraph."""
    here = [d for d in se.dates if d.paragraph == at]
    quote = str(rec.get("original_text") or "")
    return (
        dc._span(_same_sentence(here, quote), "same_sentence")
        or dc._span(here, "same_paragraph")
        or dc._span(dc.nearest(se.dates, at), "nearby_text")
    )


def _basis(temporal: Dict[str, Any]) -> str:
    if temporal.get("date_start") in _UNKNOWN:
        return ""
    return str(temporal.get("date_basis") or "stated")


def apply_date(rec: Dict[str, Any], ctx: Context) -> bool:
    temporal = _temporal(rec)
    choice = choose_date(rec, ctx)
    if choice is None or _RANK[choice.basis] <= _RANK.get(_basis(temporal), 0):
        return False
    rec["temporal"] = {
        **temporal,
        "date_start": choice.date,
        "date_end": choice.date_end,
        "date_type": "range" if choice.date_end else "specific",
        "DateID_start": choice.date_id,
        "date_basis": choice.basis,
        "date_source_text": choice.quote,
        "date_paragraph": choice.paragraph,
    }
    return True


# ---- 2. the units ---------------------------------------------------------------------------------


def _current_group(old: str, ctx: Context) -> Any:
    """The record an old GroupID now is: itself, or the survivor its merge pointer names; None
    when it is no record any more; ``_OUTAGE`` when the pointers could not be read (one failure
    stops the lookups for the run: each would fail and alert again)."""
    if old in ctx.group_paths:
        return old
    if old in ctx.alias_memo:
        return ctx.alias_memo[old]
    if ctx.alias_down:
        return _OUTAGE
    from src.utils import id_aliases

    survivor = id_aliases.resolve("people_groups", old)
    if survivor is None:  # unreadable or a cycle (said by id_aliases)
        ctx.alias_down = True
        return _OUTAGE
    found = survivor if survivor in ctx.group_paths else None
    ctx.alias_memo[old] = found
    return found


def _old_id(org: Dict[str, Any]) -> Optional[str]:
    """The link's id, or None (a non-id value is resolved again by the name)."""
    old = org.get("PeopleGroupID")
    return old if isinstance(old, str) and old else None


def _repair_org(org: Dict[str, Any], ctx: Context, counts: Dict[str, int]) -> bool:
    from src.extraction.group_resolver import resolve_group

    old = _old_id(org)
    if old in ctx.group_paths:
        return False
    current = _current_group(old, ctx) if old else None
    if current is _OUTAGE:
        counts["group_alias_unreadable"] += 1
        return False  # never drop a link because the pointers could not be read
    name = str(org.get("group_name") or "")
    gid = current or resolve_group(name, ctx.unit_keys, ctx.group_names)
    if gid:
        counts["group_repointed" if old else "group_linked"] += 1
        org["PeopleGroupID"] = gid  # the name stays: no provenance is lost
        return True
    return _keep_stale(org, old, ctx, counts) if old else False


def _keep_stale(
    org: Dict[str, Any], old: str, ctx: Context, counts: Dict[str, int]
) -> bool:
    """An id that resolves to nothing is kept beside the name, never thrown away."""
    org["stale_PeopleGroupID"] = old
    org["PeopleGroupID"] = None
    counts["group_unlinked_stale"] += 1
    ctx.note("group_unlinked_stale", old)
    return True


def _group_from_quote(rec: Dict[str, Any], ctx: Context) -> Optional[Tuple[str, str]]:
    """(GroupID, name) of the ONE unit of the sub-event the record's quote names."""
    from src.extraction.group_resolver import _fold

    names = ctx.groups_by_se.get(_seid(rec)) or {}
    quote = _fold(rec.get("original_text"))
    hits = {
        (gid, n)
        for n, gids in names.items()
        if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", quote)
        for gid in gids
    }
    gids = {g for g, _n in hits}
    if len(gids) != 1:
        return None
    gid = gids.pop()
    return gid, max((n for g, n in hits if g == gid), key=len)


def apply_groups(rec: Dict[str, Any], ctx: Context, counts: Dict[str, int]) -> bool:
    named = rec.get("impacted_organizations") or []
    if (
        named
    ):  # a record that names its unit keeps it (resolved or not, a name or an object)
        orgs = (
            [o for o in named if isinstance(o, dict)] if isinstance(named, list) else []
        )
        return any([_repair_org(o, ctx, counts) for o in orgs])
    found = _group_from_quote(rec, ctx)
    if found is None:
        return False
    rec["impacted_organizations"] = [
        {"PeopleGroupID": found[0], "group_name": found[1], "link_basis": "quote"}
    ]
    counts["group_from_quote"] += 1
    return True


# ---- 3. the place ---------------------------------------------------------------------------------


def _place_for(rec: Dict[str, Any], ctx: Context) -> Optional[Tuple[str, str, str]]:
    seid = _seid(rec)
    quote = str(rec.get("original_text") or "")
    pid, name, basis = ctx.place_links.link_with_basis(seid, quote)
    if pid:
        return pid, str(name), ("quote" if basis == "caption" else str(basis))
    se, at = ctx.by_se.get(seid), _paragraph(rec)
    if se is not None and at is not None and se.paragraphs.get(at):
        pid, name, basis = ctx.place_links.link_with_basis(seid, se.paragraphs[at])
        if pid and basis == "caption":
            return pid, str(name), "paragraph"
    return None


def apply_place(rec: Dict[str, Any], ctx: Context) -> bool:
    places = [p for p in rec.get("impacted_places") or [] if isinstance(p, dict)]
    if any(p.get("PlaceID") for p in places):
        return False
    found = _place_for(rec, ctx)
    if found is None:
        return False
    rec["impacted_places"] = list(rec.get("impacted_places") or [])
    rec["impacted_places"].append(
        {"PlaceID": found[0], "place_name": found[1], "place_basis": found[2]}
    )
    return True


# ---- 4. a unit's movement is the unit's -----------------------------------------------------------


def movement_entry(rec: Dict[str, Any]) -> Dict[str, Any]:
    """The ``movements`` entry of a people_groups record for this logistics record (the record
    itself is kept, so the entry is the unit's view of it, keyed by LogisticsID)."""
    m = _mention(rec)
    return {
        "LogisticsID": rec["LogisticsID"],
        "kind": rec.get("logistics_type"),
        "description": rec.get("description"),
        "original_text": str(rec.get("original_text") or ""),
        "EventID": m.get("EventID"),
        "Sub_eventID": m.get("Sub_eventID"),
        "paragraph_numbers": m.get("paragraph_numbers"),
        **_movement_date(_temporal(rec)),
        "places": _items(
            rec,
            "impacted_places",
            ("PlaceID", "place_name", "place_basis"),
            "place_name",
        ),
        "people": _items(rec, "impacted_people", ("PersonID", "name"), "name"),
        "quantity": rec.get("quantity"),
        "status": rec.get("status"),
        "extracted_date": rec.get("extracted_date"),
    }


def _movement_date(t: Dict[str, Any]) -> Dict[str, Any]:
    known = t.get("date_start") not in _UNKNOWN
    return {
        "date": t.get("date_start") if known else None,
        "date_end": t.get("date_end"),
        "DateID": t.get("DateID_start"),
        "date_basis": t.get("date_basis") or ("stated" if known else None),
        "date_source_text": t.get("date_source_text"),
    }


def _items(
    rec: Dict[str, Any], key: str, fields: Tuple[str, ...], name_field: str
) -> List[Dict[str, Any]]:
    """The record's linked items (a bare string is a name)."""
    out = []
    for item in rec.get(key) or []:
        if isinstance(item, str):
            out.append({name_field: item})
        elif isinstance(item, dict):
            out.append({k: item.get(k) for k in fields})
    return out


def _unit_mention(rec: Dict[str, Any], m: Dict[str, Any]) -> Dict[str, Any]:
    """A mention of the sub-event on the unit (so the link pass lists the unit in it)."""
    keys = ("EventID", "Event_Name", "Sub_eventID", "Sub_event_Name", "book", "context")
    out = {k: m[k] for k in keys if m.get(k)}
    out["original_text"] = str(rec.get("original_text") or "")
    return out


def _same_movement(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """One movement: the same record, or (after a re-extraction mints a new LogisticsID) the
    same sub-event, kind and quote."""
    if a.get("LogisticsID") == b.get("LogisticsID"):
        return True
    return (a.get("Sub_eventID"), a.get("kind"), dc._norm(a.get("original_text"))) == (
        b.get("Sub_eventID"),
        b.get("kind"),
        dc._norm(b.get("original_text")),
    )


def _with_movement(
    group: Dict[str, Any], rec: Dict[str, Any], entry: Dict[str, Any]
) -> Dict[str, Any]:
    """A copy of the unit with the movement (once) and a mention of its sub-event."""
    from src.utils.entity_records import merge_mentions

    after = copy.deepcopy(group)
    movements = after["movements"] = list(after.get("movements") or [])
    if not any(isinstance(mv, dict) and _same_movement(mv, entry) for mv in movements):
        movements.append(entry)
    after["event_mentions"] = list(after.get("event_mentions") or [])
    merge_mentions(
        after["event_mentions"],
        [_unit_mention(rec, m) for m in _mentions(rec) if m.get("Sub_eventID")],
    )
    return after


def _give_to_group(
    path: Path, rec: Dict[str, Any], entry: Dict[str, Any], counts: Dict[str, int]
) -> bool:
    """The movement and the sub-event mention onto the unit, under its lock (persist_delta)."""
    from src.utils.entity_records import load_record
    from src.utils.record_delta import persist_delta

    before = load_record(path, "logistics_repairs")
    if not isinstance(before, dict):
        counts["group_record_missing"] += 1
        return False
    after = _with_movement(before, rec, entry)
    if after == before or persist_delta(path, before, after, "people_groups"):
        return True
    counts["write_failed"] += 1
    return False


def _unit_ids(rec: Dict[str, Any]) -> List[str]:
    return sorted(
        {
            o["PeopleGroupID"]
            for o in rec.get("impacted_organizations") or []
            if isinstance(o, dict) and isinstance(o.get("PeopleGroupID"), str)
        }
    )


def record_on_units(rec: Dict[str, Any], ctx: Context, counts: Dict[str, int]) -> bool:
    """A plain movement / reinforcement goes onto each unit it names; the record is marked
    ``recorded_on_unit`` (True when it changed)."""
    gids = _unit_ids(rec)
    if not gids or not _seid(rec):
        return False  # counted once at the end of the run (_count_unrecorded)
    if rec.get("recorded_on_unit") == gids:
        return False  # done on an earlier run
    entry = movement_entry(rec)
    for gid in gids:
        path = ctx.group_paths.get(gid)
        if path is None:
            counts["group_record_missing"] += 1
            ctx.note("group_record_missing", gid)
            return False
        if not _give_to_group(path, rec, entry, counts):
            return (
                False  # not marked: retried next run (a given copy is not given twice)
            )
    rec["recorded_on_unit"] = gids
    counts["recorded_on_units"] += 1
    return True


# ---- the step -------------------------------------------------------------------------------------


def _repair_one(
    path: Path, rec: Dict[str, Any], ctx: Context, counts: Dict[str, int]
) -> None:
    from src.utils.file_lock import write_json_with_lock

    before = copy.deepcopy(rec)
    if apply_date(rec, ctx):
        counts["dated"] += 1
    apply_groups(rec, ctx, counts)
    if apply_place(rec, ctx):
        counts["place_linked"] += 1
    if rec.get("logistics_type") in _ROUTED_TYPES:
        record_on_units(rec, ctx, counts)
    if rec != before and not write_json_with_lock(path, rec, entity="logistics"):
        counts["write_failed"] += 1


def repair_logistics(out: Path, book: Optional[str] = None) -> Dict[str, int]:
    """Run the repairs on ``out/logistics`` (module docstring)."""
    counts = {k: 0 for k in _COUNTS}
    out = Path(out)
    records = _load_records(out / "logistics")
    counts["records"] = len(records)
    if not records:
        return counts
    ctx = _context(out)
    for path, rec in records:
        _guarded(_repair_one, path, rec, ctx, counts)
    if counts["recorded_on_units"]:
        # the units given a movement now mention its sub-event: a record of that sub-event that
        # names no unit may name one of them (one run settles what a second would find)
        ctx.groups_by_se = _groups(out / "people_groups")[1]
        for path, rec in records:
            if not rec.get("impacted_organizations"):
                _guarded(_units_from_quote, path, rec, ctx, counts)
    _count_unrecorded(records, ctx, counts)
    _report(counts, ctx, book)
    return counts


def _count_unrecorded(records, ctx: Context, counts: Dict[str, int]) -> None:
    """The movements / reinforcements still on no unit after the run."""
    for _path, rec in records:
        if rec.get("logistics_type") in _ROUTED_TYPES and not rec.get(
            "recorded_on_unit"
        ):
            counts["movement_without_group"] += 1
            ctx.note("movement_without_group", rec["LogisticsID"])


def _units_from_quote(
    path: Path, rec: Dict[str, Any], ctx: Context, counts: Dict[str, int]
) -> None:
    from src.utils.file_lock import write_json_with_lock

    if not apply_groups(rec, ctx, counts):
        return
    if rec.get("logistics_type") in _ROUTED_TYPES:
        record_on_units(rec, ctx, counts)
    if not write_json_with_lock(path, rec, entity="logistics"):
        counts["write_failed"] += 1


def _guarded(step, path: Path, rec: Dict[str, Any], ctx: Context, counts) -> None:
    try:
        step(path, rec, ctx, counts)
    except Exception as e:  # noqa: BLE001 - one bad record must not stop the others
        counts["record_failed"] += 1
        ctx.note("record_failed", f"{path.name}:{type(e).__name__}")


_ALERTS = {
    "movement_without_group": "unit movements / reinforcements that name no unit we have stay "
    "in logistics: re-run Phase 2 logistics for the book (the prompt asks for the unit from "
    "the context), or add the unit to people_groups",
    "group_unlinked_stale": "unit links whose group record no longer exists and whose name "
    "resolves to no group: the old id is kept as stale_PeopleGroupID; find the group the unit "
    "was merged into (Dedup Review UI) or re-run Phase 2 logistics for the book",
    "group_alias_unreadable": "the merge pointers (id_aliases) could not be read, so stale unit "
    "links were left as they are this run: check the id-aliases table / its access, then "
    "re-run Phase 3",
    "group_record_missing": "units named by a movement have no readable people_groups record, "
    "so the movement was not recorded on them: check those GroupIDs, then re-run Phase 3",
    "record_failed": "logistics records the repair could not handle (malformed fields): fix "
    "them (see the sample: file and error) and re-run Phase 3",
    "write_failed": "logistics or people_groups records were not written (see "
    "write_json.update_refused lines); fix the cause and re-run Phase 3",
}


def _report(counts: Dict[str, int], ctx: Context, book: Optional[str]) -> None:
    fields: Dict[str, Any] = dict(counts)
    observe("logistics_repairs", "repaired", status="ok", book=book or "", **fields)
    for key, note in _ALERTS.items():
        if counts[key]:
            sample = ",".join(ctx.samples.get(key, [])[:_SAMPLE])
            observe_warn(
                "logistics_repairs", key, count=counts[key], sample=sample, note=note
            )

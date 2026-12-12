"""Corpus referential-integrity: the single source of the cross-reference edge model + checker.

Core (not a throwaway utility): both the read-only CLI audit (`scripts/utils/referential_integrity_audit.py`)
and the end-of-phase ENFORCEMENT pass import from here, so the edge map + resolution logic can never
drift. The per-write guard validates each record in isolation and is structurally blind to dangling
cross-references (a `source_section.EventID` pointing at an event that was never persisted); this
module is the complement that resolves references across the whole corpus AFTER all writes (so a
same-run create-order between an event and its referrer is a non-issue).
"""

import logging
import os
import threading
from collections import defaultdict
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_MAX_LOGGED_IDS = 10  # old sub-event ids shown on the repair OBSERV line

# EventID/Sub-eventID both resolve to the event key-space (events have no `required_id` in the
# registry because they are keyed inside the nested Event object, not a flat PK field). The
# underscore ``Sub_eventID`` is a real referrer-side variant (e.g. maps) — alias it so those edges
# are enforced rather than silently dropped.
_EVENT_PK_FIELDS = ("EventID", "Sub-eventID", "Sub_eventID")

# Referrer-side field-name aliases that point at an entity whose PK field is spelled differently.
# ``PeopleGroupID`` is the widely-used alias for a group reference (casualties/equipment/supplemental
# all emit it; equipment.py treats GroupID and PeopleGroupID as interchangeable), but the groups PK
# field is ``GroupID`` — alias it so those edges resolve to the group key-space.
_REF_ALIASES = {"PeopleGroupID": "people_groups"}


def _pk_field_to_entity() -> Dict[str, str]:
    """Map each primary-key field name -> owning entity, derived from the registry (single source).

    e.g. ``PersonID -> people``. A reference field anywhere in any schema that uses one of these
    names resolves to that entity's PK set. Includes the event key-space fields explicitly.
    """
    from src.schemas.entity_registry import ENTITY_REGISTRY

    mapping: Dict[str, str] = {}
    for spec in ENTITY_REGISTRY:
        if spec.required_id:
            mapping[spec.required_id] = spec.name
    for f in _EVENT_PK_FIELDS:
        mapping[f] = "events"
    mapping.update(_REF_ALIASES)
    return mapping


def _walk_id_fields(node: Any, path: str = "") -> List[str]:
    """Yield every ``*ID`` field path in a JSON Schema, descending into object properties and
    array ``items`` (list segments marked with a trailing ``[]``)."""
    out: List[str] = []
    if not isinstance(node, dict):
        return out
    for key, val in (node.get("properties") or {}).items():
        p = f"{path}.{key}" if path else key
        if key.endswith("ID"):
            out.append(p)
        if isinstance(val, dict):
            # `type` may be a scalar ("array") or a union list (["array", "null"]).
            vtype = val.get("type")
            types = vtype if isinstance(vtype, list) else [vtype]
            if "array" in types and isinstance(val.get("items"), dict):
                out.extend(_walk_id_fields(val["items"], p + "[]"))
            else:
                out.extend(_walk_id_fields(val, p))
    return out


def _discover_edges() -> List[Tuple[str, str, str, bool]]:
    """Derive the reference edges from the registry schemas (single source — cannot drift).

    An edge is any schema field whose leaf name is a known PK (``PersonID``, ``EventID``, ...),
    EXCEPT the entity's own primary key. Legacy ``*MentionID`` and other non-PK ``*ID`` names (e.g.
    ``maps.Sub_eventID`` with an underscore) are not PKs, so they are naturally excluded (they
    resolve to no PK set). All reference nullable (null/absent reference is allowed)."""
    from src.schemas.entity_registry import ENTITY_REGISTRY, load_schema

    pk_to_entity = _pk_field_to_entity()
    edges: List[Tuple[str, str, str, bool]] = []
    for spec in ENTITY_REGISTRY:
        try:
            schema = load_schema(spec)
        except Exception as e:  # noqa: BLE001
            # A schema that won't load means EVERY cross-reference into/out of that entity goes
            # un-audited — the pass would report "clean" while structurally blind to a whole
            # entity. Surface it loudly (never a silent edge-map gap).
            observe(
                "referential",
                "edge_discovery_skipped",
                status="warn",
                entity=spec.name,
                reason=type(e).__name__,
                note="edges for this entity NOT audited: fix its schema file, then re-run "
                "the audit",
            )
            continue
        own_pk = spec.required_id
        for field_path in _walk_id_fields(schema):
            leaf = field_path.split(".")[-1].replace("[]", "")
            if leaf == own_pk:
                continue  # the record's own primary key is not a cross-reference
            target = pk_to_entity.get(leaf)
            if not target or target == spec.name:
                continue  # non-PK (*MentionID etc.) or a self-PK reference
            # Events live in nested files; the 'events' entity's own fields are the key-space.
            if spec.name == "events":
                continue
            edges.append((spec.name, field_path, target, True))
    return edges


def _pk_targets() -> Dict[str, str]:
    """entity name -> PK field, for every registry entity that has one (builds the resolvable
    PK sets). ``people_groups`` keeps its registry name as the entity key."""
    from src.schemas.entity_registry import ENTITY_REGISTRY

    return {s.name: s.required_id for s in ENTITY_REGISTRY if s.required_id}


# Derived once at import (single source of truth: the registry + schemas).
EDGES: List[Tuple[str, str, str, bool]] = _discover_edges()
PK_FIELD: Dict[str, str] = _pk_targets()
_DIR: Dict[str, str] = {}  # registry entity names already equal their output subdir
# Entities stored per book under content/<book>/<subdir>/ (beside the events), not output/<name>/.
_NESTED_UNDER_CONTENT = {"source_section": "source_section"}


def _record_files(storage: Any, entity_dir: str) -> List[str]:
    """The JSON files of ``entity_dir``: ``output/<dir>/`` or, for a per-book entity, every
    ``content/<book>/<dir>/``. (S3 listing is recursive and matches the file name; the local
    listing globs the pattern, so both forms are tried, as for the event files.)"""
    sub = _NESTED_UNDER_CONTENT.get(entity_dir)
    if not sub:
        return storage.list_files(entity_dir, "*.json")
    for pattern in (f"*/{sub}/*.json", "*.json"):
        found = [
            rel
            for rel in storage.list_files("content", pattern)
            if f"/{sub}/" in f"/{rel}"
        ]
        if found:
            return found
    return []


def _iter_records(storage: Any, entity_dir: str):
    """Yield (key, data) for each entity JSON dict (skip index/report/dot files, and skip any file
    whose top-level JSON is NOT a dict). An UNREADABLE record is NOT silently skipped: it shrinks
    the PK set / drops a referrer's edges, which would make real references look dangling OR hide a
    real dangling ref — so each read failure is counted and surfaced with a loud canonical OBSERV
    (anti-swallow: the audit must never silently run on an incomplete corpus)."""
    skipped = 0
    for rel in _record_files(storage, entity_dir):
        name = rel.rsplit("/", 1)[-1]
        if name == "index.json" or name.startswith(".") or "report" in name:
            continue
        try:
            data = storage.read_json(rel)
        except Exception as e:  # noqa: BLE001
            skipped += 1
            observe(
                "referential",
                "record_unreadable",
                status="warn",
                dir=entity_dir,
                file=name,
                reason=type(e).__name__,
                note="not audited; PK set / referrer edges incomplete: repair or restore "
                "the file, then re-run the audit",
            )
            continue
        if isinstance(data, dict):
            yield rel, data
    if skipped:
        observe(
            "referential",
            "records_skipped",
            status="warn",
            dir=entity_dir,
            dropped=skipped,
        )


def _event_files(storage: Any) -> List[str]:
    """Event files nested under ``content/<book>/*-event.json``. Local filesystem listing is not
    guaranteed recursive, so try a recursive-style pattern first and fall back to the flat one; a
    missing event key-space would make every event reference look dangling."""
    out: List[str] = []
    for pattern in ("*/*-event.json", "*-event.json", "*.json"):
        try:
            for rel in storage.list_files("content", pattern):
                if rel.endswith("-event.json"):
                    out.append(rel)
        except (
            Exception
        ) as e:  # noqa: BLE001 - tries the next glob; an empty result is surfaced
            observe_warn_counted(
                "referential",
                "event_listing_failed",
                key=(pattern, type(e).__name__),
                pattern=pattern,
                reason=type(e).__name__,
                note="listing event files failed for this pattern (the next pattern is tried); "
                "if every pattern fails the event key-space is empty and references look "
                "dangling - check storage access",
            )
            continue
        if out:
            return out
    return out


def build_pk_sets(storage: Any) -> Dict[str, Set[str]]:
    """Collect valid primary keys per target type (+ EventID/Sub-eventID from event files)."""
    sets: Dict[str, Set[str]] = defaultdict(set)
    for name, pk in PK_FIELD.items():
        for _k, data in _iter_records(storage, _DIR.get(name, name)):
            v = data.get(pk)
            if isinstance(v, str) and v:
                sets[name].add(v)
    _add_event_pks(storage, sets)
    return sets


def _event_file_book(rel: str) -> str:
    """Book slug of an event file key ``content/<book>/...`` ('' when it is not under content/)."""
    parts = rel.split("/")
    return parts[1] if len(parts) > 2 and parts[0] == "content" else ""


def _add_event_pks(
    storage: Any,
    sets: Dict[str, Set[str]],
    by_book: Optional[Dict[str, Set[str]]] = None,
) -> None:
    """Add EventID + Sub-eventID from the nested content/<book>/*-event.json files to
    the ``events`` PK set (shared by build_pk_sets and the single-read audit). When ``by_book`` is
    given, each file's ids are also added under its book (from the file path)."""
    skipped = 0
    for rel in _event_files(storage):
        try:
            data = storage.read_json(rel)
        except Exception as e:  # noqa: BLE001
            skipped += 1
            observe(
                "referential",
                "event_file_unreadable",
                status="warn",
                file=rel.rsplit("/", 1)[-1],
                reason=type(e).__name__,
                note="events PK set incomplete (event refs may read as false danglers): "
                "repair or restore the file, then re-run the audit",
            )
            continue
        _collect_event_pks(data, sets)
        if by_book is not None:
            _collect_event_pks(data, {"events": by_book[_event_file_book(rel)]})
    if skipped:
        observe(
            "referential",
            "event_files_skipped",
            status="warn",
            dropped=skipped,
        )


def _collect_event_pks(data: Any, sets: Dict[str, Set[str]]) -> None:
    """Add one event file's EventID + Sub-eventID(s) to the events PK set."""
    ev = data.get("Event") if isinstance(data, dict) else None
    if not isinstance(ev, dict):
        return
    if isinstance(ev.get("EventID"), str):
        sets["events"].add(ev["EventID"])
    for se in ev.get("Sub-events", []) or []:
        if isinstance(se, dict) and isinstance(se.get("Sub-eventID"), str):
            sets["events"].add(se["Sub-eventID"])


def resolve_path(data: Dict[str, Any], path: str) -> List[Any]:
    """Resolve a dotted field path with optional '[]' list segments to a flat value list."""
    nodes: List[Any] = [data]
    for seg in path.split("."):
        is_list = seg.endswith("[]")
        key = seg[:-2] if is_list else seg
        nxt: List[Any] = []
        for n in nodes:
            if not isinstance(n, dict):
                continue
            val = n.get(key)
            if is_list and isinstance(val, list):
                nxt.extend(val)
            elif not is_list and val is not None:
                nxt.append(val)
        nodes = nxt
    return nodes


def audit(storage: Any, include_samples: bool = False) -> Dict[str, Any]:
    """Resolve every edge; return per-edge dangling counts + totals. Read-only.

    SINGLE-READ: every entity record is fetched from storage EXACTLY ONCE. The old
    implementation read the whole corpus once to build PK sets and then AGAIN once
    per EDGE (O(edges x files) S3 GETs) — thousands of redundant round-trips that
    stalled the per-phase call. We now buffer each dir's records on the one read,
    build the PK sets, then resolve every reference from the in-memory buffer.

    ``include_samples`` (default False) controls whether up to 3 raw dangling ID VALUES are
    attached per edge. Raw IDs are record identifiers; keep them OFF on any alerting/sync path
    (aggregate counts only) and enable only for a local operator diagnosis."""
    # One read per source dir referenced by any edge (plus PK dirs). Buffer records.
    buffered = _buffer_edge_records(storage)

    # PK sets from the SAME buffered records (no second read) + event key-space.
    pk_sets = _build_pk_sets(storage, buffered)

    results: List[Dict[str, Any]] = []
    for src, field, target, _nullable in EDGES:
        results.append(
            _resolve_edge(
                buffered.get(src, []), field, src, target, pk_sets, include_samples
            )
        )
    results.sort(key=lambda r: r["dangling"], reverse=True)
    return {
        "pk_counts": {k: len(v) for k, v in pk_sets.items()},
        "edges": results,
        "total_dangling": sum(r["dangling"] for r in results),
    }


def _buffer_edge_records(storage: Any) -> "Dict[str, List[Dict[str, Any]]]":
    """Single-read buffer: one GET per source dir referenced by any edge (plus PK dirs)."""
    src_dirs = {src for src, _f, _t, _n in EDGES} | set(PK_FIELD)
    buffered: Dict[str, List[Dict[str, Any]]] = {}
    for name in src_dirs:
        buffered[name] = [
            data for _k, data in _iter_records(storage, _DIR.get(name, name))
        ]
    return buffered


def _build_pk_sets(
    storage: Any, buffered: "Dict[str, List[Dict[str, Any]]]"
) -> "Dict[str, Set[str]]":
    """PK sets from the already-buffered records (no second read) + the event key-space."""
    pk_sets: Dict[str, Set[str]] = defaultdict(set)
    for name, pk in PK_FIELD.items():
        for data in buffered.get(name, []):
            v = data.get(pk)
            if isinstance(v, str) and v:
                pk_sets[name].add(v)
    _add_event_pks(storage, pk_sets)
    return pk_sets


def _resolve_edge(
    src_records: "List[Dict[str, Any]]",
    field: str,
    src: str,
    target: str,
    pk_sets: "Dict[str, Set[str]]",
    include_samples: bool,
) -> "Dict[str, Any]":
    """Resolve one edge against the in-memory buffer: count total vs dangling references (a ref
    whose value is absent from the target PK set), with up to 3 sample dangling IDs when asked.
    """
    total = dangling = 0
    samples: List[str] = []
    valid = pk_sets.get(target, set())
    for data in src_records:
        for val in resolve_path(data, field):
            if not isinstance(val, str) or not val:
                continue  # null/absent reference is allowed
            total += 1
            if val not in valid:
                dangling += 1
                if include_samples and len(samples) < 3:
                    samples.append(val)
    return {
        "edge": f"{src}.{field} -> {target}",
        "total_refs": total,
        "dangling": dangling,
        "rate": round(dangling / total, 4) if total else 0.0,
        "sample_dangling": samples,
    }


from src.utils.entity_records import SUBEVENT_FIELDS as _SUBEVENT_FIELDS  # noqa: E402
from src.utils.observe import observe, observe_error, observe_warn_counted  # noqa: E402
from src.utils.text_utils import collapse_text  # noqa: E402

# Registry entities whose records carry event_mentions with a sub-event reference that can go stale
# when events are re-extracted (LLM segmentation can mint different deterministic Sub-eventIDs).
_MENTION_REPAIR_ENTITIES = ("places", "people_groups", "dates", "people", "equipment")


def _is_s3(storage: Any) -> bool:
    from src.utils.storage import S3Storage

    return isinstance(storage, S3Storage)


def _book_event_ids(storage: Any, book: str) -> Optional[Set[str]]:
    """EventID + Sub-eventID key-space of ONE book from a COMPLETE listing of its event files, or
    None when it is not complete (listing failed, no event file, or one unreadable) - the caller
    then repairs nothing: a partial key-space would blank valid sub-event ids."""
    base = f"content/{book}"
    try:
        # ONE recursive listing: a book may keep event files at its top level AND under chapterN/;
        # taking the first pattern that matched would yield a partial key-space. S3 listing is
        # already recursive and matches the file name only, so it takes the flat pattern.
        pattern = "*-event.json" if _is_s3(storage) else "**/*-event.json"
        files = [
            f for f in storage.list_files(base, pattern) if f.endswith("-event.json")
        ]
        sets: Dict[str, Set[str]] = defaultdict(set)
        for rel in files:
            _collect_event_pks(storage.read_json(rel), sets)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "referential",
            "subevent_repair_skipped",
            book=book,
            reason=type(e).__name__,
            note="The book's events could not be listed completely, so no sub-event ref was "
            "repaired. Check storage access and re-run the phase",
        )
        return None
    return sets["events"] or None


def _s3_event_ids(storage: Any) -> Optional[Dict[str, Set[str]]]:
    """Event key-space of the whole corpus per book (``{book: ids}``, report-only scan); None when
    empty/unreadable."""
    sets: Dict[str, Set[str]] = defaultdict(set)
    by_book: Dict[str, Set[str]] = defaultdict(set)
    try:
        _add_event_pks(storage, sets, by_book)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "referential",
            "subevent_scan_skipped",
            reason=type(e).__name__,
            note="The events could not be listed, so stale sub-event refs were not counted. "
            "Check S3 access and re-run the phase",
        )
        return None
    return dict(by_book) if sets["events"] else None


def _stale_subevent_refs(
    data: Dict[str, Any], valid: Set[str], book_events: Optional[Set[str]] = None
) -> List[Tuple[Dict[str, Any], str, str]]:
    """(mention, field, stale id) for each event_mention whose parent EventID resolves (in
    ``book_events`` when given, else ``valid``) but whose sub-event id is not in ``valid``.
    """
    mentions = data.get("event_mentions")
    if not isinstance(mentions, list):
        return []
    parents = valid if book_events is None else book_events
    out: List[Tuple[Dict[str, Any], str, str]] = []
    for m in mentions:
        if isinstance(m, dict) and m.get("EventID") in parents:
            # no resolvable parent -> a real orphan, left for the audit (not masked)
            out.extend(
                (m, fld, m[fld])
                for fld in _SUBEVENT_FIELDS
                if isinstance(m.get(fld), str) and m[fld] and m[fld] not in valid
            )
    return out


def _count_stale(
    counts: Dict[str, Dict[str, int]],
    entity: str,
    data: Dict[str, Any],
    valid: Set[str],
    owner: Dict[str, str],
) -> None:
    """Add one record's stale sub-event refs to ``counts`` under the book owning each EventID."""
    for m, _fld, _sid in _stale_subevent_refs(data, valid):
        ev = m.get("EventID")
        per = counts.setdefault(owner.get(ev, "") if isinstance(ev, str) else "", {})
        per[entity] = per.get(entity, 0) + 1


def scan_stale_subevents(
    storage: Any, cancel: Optional[threading.Event] = None
) -> Dict[str, Dict[str, int]]:
    """REPORT-ONLY: count stale sub-event refs as ``{book: {entity: n}}``, writing nothing. For S3,
    where the shared records of every book are not this pass's to rewrite. A stale ref is
    attributed to the book owning its parent EventID (from the event file's path; ids are
    book-specific, so the mapping is unambiguous)."""
    by_book = _s3_event_ids(storage)
    counts: Dict[str, Dict[str, int]] = {}
    if not by_book:
        return counts
    valid: Set[str] = set().union(*by_book.values())
    owner = {i: b for b, ids in by_book.items() for i in ids}
    for entity in _MENTION_REPAIR_ENTITIES:
        try:
            for _rel, data in _iter_records(storage, _DIR.get(entity, entity)):
                if cancel is not None and cancel.is_set():
                    return counts
                _count_stale(counts, entity, data, valid, owner)
        except Exception as e:  # noqa: BLE001
            observe_warn_counted(
                "referential",
                "subevent_scan_failed",
                key=(entity, type(e).__name__),
                entity=entity,
                reason=type(e).__name__,
                note="Stale sub-event refs of this entity were not counted; re-run the phase",
            )
    return counts


def repair_dangling_subevents(
    storage: Any, book: str = "", cancel: Optional[threading.Event] = None
) -> int:
    """DOWN-BIND repair of the CURRENT BOOK's own mentions: an event_mention whose parent EventID
    is one of the book's events but whose sub-event id (Sub_eventID / Sub-eventID) is not (events
    re-extracted with different deterministic Sub-eventIDs) gets the sub-event id blanked, keeping
    the valid event-level link.

    Scope (owner 2026-12-05): S3 storage -> NEVER writes (shared records of all books; use
    ``scan_stale_subevents``), returns 0. Local storage (the task's working copy) -> only mentions
    of ``book`` (default BOOK_NAME), judged against a COMPLETE listing of that book's events (none
    or incomplete -> nothing repaired), written through write_json_with_lock so the final sync
    uploads through the locked shared-record merge. ``cancel`` (set on the phase timeout) stops
    the pass before the next record/write. Never raises; returns the mentions repaired.
    """
    if _is_s3(storage):
        return 0
    book = book or os.environ.get("BOOK_NAME", "")
    if not book:
        observe_warn_counted(
            "referential",
            "subevent_repair_no_book",
            key=("no_book",),
            note="No book is known (BOOK_NAME unset), so no sub-event ref was repaired. Run the "
            "phase with BOOK_NAME set",
        )
        return 0
    book_events = _book_event_ids(storage, book)
    if not book_events:
        return 0  # complete key-space unknown (reported by _book_event_ids) -> repair nothing
    repaired = 0
    old_ids: List[str] = []
    for entity in _MENTION_REPAIR_ENTITIES:
        try:
            repaired += _repair_entity(storage, entity, book_events, cancel, old_ids)
        except Exception as e:  # noqa: BLE001
            observe_warn_counted(
                "referential",
                "subevent_repair_failed",
                key=(entity, type(e).__name__),
                entity=entity,
                reason=type(e).__name__,
                note="Sub-event repair stopped for this entity; re-run the phase",
            )
        if cancel is not None and cancel.is_set():
            break
    return _log_repaired(repaired, old_ids)


def _repair_entity(
    storage: Any,
    entity: str,
    book_events: Set[str],
    cancel: Optional[threading.Event],
    old_ids: List[str],
) -> int:
    """Repair one entity dir's records; appends each written record's blanked ids to ``old_ids``.
    Stops (no further write) once ``cancel`` is set. Returns the mentions repaired."""
    repaired = 0
    for rel, data in _iter_records(storage, _DIR.get(entity, entity)):
        if cancel is not None and cancel.is_set():
            break
        if not _stale_subevent_refs(data, book_events, book_events):
            continue  # the scan copy is only a filter; the write re-reads under the lock
        done = _repair_one_record(storage, rel, book_events, cancel)
        repaired += len(done)
        old_ids.extend(done)
    return repaired


def _repair_one_record(
    storage: Any,
    rel: str,
    book_events: Set[str],
    cancel: Optional[threading.Event],
) -> List[str]:
    """Blank the stale sub-event ids of ONE record, re-read under its lock so a concurrent
    writer's update survives (only the mention sub-event fields are touched). Returns the blanked
    ids; [] when nothing was written (already fixed, cancelled, refused - the central
    ``update_refused`` alert has fired - or failed)."""
    from src.utils.file_lock import locked_json

    try:
        # storage._resolve: LocalStorage has no public path accessor (reported to the owner)
        with locked_json(storage._resolve(rel)) as (fresh, save):
            refs = _stale_subevent_refs(fresh, book_events, book_events)
            if not refs or (cancel is not None and cancel.is_set()):
                return []
            for m, fld, _sid in refs:
                m[fld] = None  # down-bind to event level (keep the valid EventID)
            return [sid for _m, _f, sid in refs] if save(fresh) else []
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "referential",
            "subevent_repair_write_failed",
            key=(type(e).__name__,),
            reason=type(e).__name__,
            note="A repaired record was not written (it keeps its stale ref); check disk space "
            "and permissions, then re-run the phase",
        )
        return []


def _log_repaired(repaired: int, old_ids: List[str]) -> int:
    """OBSERV line with the blanked ids (provenance: the old value is otherwise lost), capped."""
    if repaired:
        shown = [collapse_text(i, 40) for i in old_ids[:_MAX_LOGGED_IDS]]
        observe(
            "referential",
            "subevent_repair",
            status="ok",
            repaired=repaired,
            old_ids=str(shown) + (" +more" if len(old_ids) > _MAX_LOGGED_IDS else ""),
            note="stale sub-event refs down-bound to their resolving parent EventID",
        )
    return repaired


def _repair_record_subevents(data: Dict[str, Any], valid: Set[str]) -> int:
    """Blank stale sub-event refs in one record's event_mentions when the parent EventID resolves.
    Returns the count blanked. Mutates ``data`` in place."""
    refs = _stale_subevent_refs(data, valid)
    for m, fld, _sid in refs:
        m[fld] = None
    return len(refs)


def _subevent_pass(
    storage: Any, book: str, cancel: Optional[threading.Event]
) -> Dict[str, Dict[str, int]]:
    """S3: count stale sub-event refs per book (report-only). Local: repair the book's own.
    Never raises."""
    try:
        if _is_s3(storage):
            return scan_stale_subevents(storage, cancel)
        repair_dangling_subevents(storage, book=book, cancel=cancel)
    except Exception as e:  # noqa: BLE001 - best-effort; never block enforcement
        observe_warn_counted(
            "referential",
            "subevent_pass_failed",
            key=(type(e).__name__,),
            reason=type(e).__name__,
            note="The stale sub-event pass failed; re-run the phase",
        )
    return {}


def _split_stale(
    stale: Dict[str, Dict[str, int]], book: str
) -> Tuple[Dict[str, int], Dict[str, int]]:
    """(current book's per-entity counts, {other book: total}) from the per-book scan."""
    others = {b: sum(c.values()) for b, c in stale.items() if b != book}
    return dict(stale.get(book, {})) if book else {}, others


def _log_stale(current: Dict[str, int], others: Dict[str, int], book: str) -> None:
    """Current book's stale refs are actionable (warn, alerted); other books' are INFO only."""
    if current:
        observe(
            "referential",
            "stale_subevents",
            status="warn",
            book=book,
            total=sum(current.values()),
            by_entity=current,
            note=f"re-run Phase 2/3 for the book, or BOOK_NAME={book} local repair",
        )
    if others:
        observe(
            "referential",
            "stale_subevents_other_books",
            status="ok",
            books=len(others),
            total=sum(others.values()),
            top=sorted(others.items(), key=lambda kv: -kv[1])[:_MAX_LOGGED_IDS],
            note="not this book's; the corpus audit / that book's own phase reports them",
        )


def _report_stale(
    report: Dict[str, Any], stale: Dict[str, Dict[str, int]], book: str
) -> Dict[str, int]:
    """Put the stale counts on the report and log them; returns the current book's counts."""
    current, others = _split_stale(stale, book)
    if current:
        report["stale_subevents"] = current
        report["stale_book"] = book
    if others:
        report["stale_subevents_other_books"] = others
    _log_stale(current, others, book)
    return current


def _log_audit(report: Dict[str, Any]) -> int:
    """Log the audit result; returns total_dangling."""
    total = report["total_dangling"]
    logger.info("Referential integrity: %d dangling cross-reference(s)", total)
    # Canonical, greppable audit result. The audit COMPLETED (the status='unknown' early-returns
    # above guard the not-measured case), so total==0 here is a genuine clean result, not a benign
    # false-zero; total>0 is a real integrity anomaly a human must resolve.
    if total:
        observe(
            "referential",
            "audit",
            status="warn",
            total_dangling=total,
            edges=len(report["edges"]),
        )
    else:
        observe(
            "referential",
            "audit",
            status="ok",
            total_dangling="0",
            edges=len(report["edges"]),
        )
    for edge in report["edges"]:
        if edge["dangling"]:
            logger.warning(
                "  dangling %s: %d/%d (%.1f%%)",
                edge["edge"],
                edge["dangling"],
                edge["total_refs"],
                edge["rate"] * 100,
            )
    return total


def enforce(
    storage: Any,
    alert_topic_arn: str = "",
    region: str = "us-east-1",
    book: str = "",
    cancel: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """End-of-phase ENFORCEMENT pass: run the audit after all writes, log a summary, and - if
    any dangling references exist - ALERT the operator (email/Slack via SNS). Returns the report.
    Order-independent + all-objects (the detective/enforcement complement to the write guard).
    Fail-safe: never raises into the pipeline.

    Stale sub-event refs: on S3 they are only COUNTED (``report['stale_subevents']``, per entity);
    on local storage the current book's own mentions are down-bound first (see
    ``repair_dangling_subevents``). ``cancel`` (set by run_for_phase on timeout) stops the pass.
    """
    stale = _subevent_pass(storage, book, cancel)
    if cancel is not None and cancel.is_set():
        return _unknown_report(skipped="timeout")
    try:
        report = audit(storage)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "referential",
            "enforce_skipped",
            reason=type(e).__name__,
            err=str(e)[:200],
            note="the referential-integrity audit failed, so NO dangling reference was checked "
            "or repaired (status unknown, not clean); fix the error and re-run the phase",
        )
        # status='unknown': audit did not complete -> this 0 is "not measured", not "clean".
        return {"edges": [], "total_dangling": 0, "error": str(e), "status": "unknown"}

    if cancel is not None and cancel.is_set():
        return _unknown_report(
            skipped="timeout"
        )  # timed out: no alert, no stale report
    current = _report_stale(report, stale, book)
    total = _log_audit(report)
    if (total or current) and alert_topic_arn:
        _alert(report, alert_topic_arn, region)
    # COMPLETED scan: 0 dangling here genuinely means clean.
    report.setdefault("status", "ok")
    return report


def run_for_phase(output_root: Any, phase: str = "", book: str = "") -> Dict[str, Any]:
    """Single centralized entry point for Phase 1/2/3 end-of-phase enforcement.

    Resolves the storage backend (S3 when ``S3_BUCKET`` is set, else local ``output_root``) and the
    operator SNS topic the same way everywhere, then delegates to ``enforce``. Fail-safe: never
    raises into the pipeline (data-quality enforcement must not crash a phase).

    BOUNDED: the audit enumerates the WHOLE output corpus, which on a large S3 bucket can take a
    long time. To guarantee it never STALLS a phase (observed: Phase-1 hung 8+ min on the full
    corpus, blocking the parsed-output sync + the next phase), this runs under a hard timeout and
    is skippable via SKIP_PHASE_REFERENTIAL_ENFORCE=1. On timeout/skip it returns a skipped report
    (the standalone corpus_audit job + the S3-validation backstop still cover whole-corpus
    auditing out-of-band)."""
    if os.environ.get("SKIP_PHASE_REFERENTIAL_ENFORCE") == "1":
        logger.info(
            "Referential-integrity enforcement SKIPPED (env) for %s", phase or "phase"
        )
        # status='unknown': the scan did not run, so 0 dangling here is NOT a clean result.
        return _unknown_report(skipped="env")

    timeout_s = int(os.environ.get("PHASE_REFERENTIAL_ENFORCE_TIMEOUT", "90"))
    # Pre-seed as 'unknown'/timeout: only a COMPLETED scan (via _run -> enforce) flips status to
    # 'ok'. If the thread is killed by the join timeout below, this unknown result stands — so a
    # consumer can never read a timed-out scan as "clean, 0 dangling".
    result: Dict[str, Any] = _unknown_report(skipped="timeout")

    cancel = threading.Event()

    def _run() -> None:
        nonlocal result
        result = _enforce_for_phase(output_root, phase, book=book, cancel=cancel)

    t = threading.Thread(target=_run, name="ref-integrity-enforce", daemon=True)
    t.start()
    t.join(timeout_s)
    if t.is_alive():
        cancel.set()  # the worker checks it per record: no write after this point
        t.join(1)
        result = _unknown_report(
            skipped="timeout"
        )  # whatever the worker returns is discarded
        logger.warning(
            "referential-integrity enforcement exceeded %ds for %s — skipping (the "
            "corpus audit runs out-of-band). Set PHASE_REFERENTIAL_ENFORCE_TIMEOUT to raise. "
            "status=unknown (NOT a clean 0-dangling result).",
            timeout_s,
            phase or "phase",
        )
    return result


def _unknown_report(skipped: str = "", error: str = "") -> Dict[str, Any]:
    """A NON-completed enforcement result. ``status='unknown'`` is the explicit signal that NO
    whole-corpus scan completed, so the accompanying ``total_dangling=0`` must NOT be read as
    "clean, zero dangling" — it means "not measured". A completed clean scan returns
    ``status='ok'`` instead (see ``_enforce_for_phase``)."""
    report: Dict[str, Any] = {"edges": [], "total_dangling": 0, "status": "unknown"}
    if skipped:
        report["skipped"] = skipped
    if error:
        report["error"] = error
    return report


def _enforce_for_phase(
    output_root: Any,
    phase: str,
    book: str = "",
    cancel: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Resolve storage + topic and run ``enforce``; return its report stamped ``status='ok'`` (a
    COMPLETED scan — 0 dangling here genuinely means clean). On any resolution/enforce error,
    return an ``status='unknown'`` report so a failure can't masquerade as clean. Fail-safe.
    """

    from src.utils.config import get_aws_region

    try:
        region = get_aws_region()
        topic = os.environ.get("NOTIFICATION_TOPIC_ARN", "")
        if os.environ.get("S3_BUCKET"):
            from src.utils.storage import S3Storage

            storage: Any = S3Storage(
                bucket=os.environ["S3_BUCKET"], prefix="output", region=region
            )
        else:
            from pathlib import Path

            from src.utils.storage import LocalStorage

            storage = LocalStorage(base_dir=Path(output_root))
        if phase:
            logger.info("Referential-integrity enforcement (%s)", phase)
        report = enforce(
            storage, alert_topic_arn=topic, region=region, book=book, cancel=cancel
        )
        # enforce() already returns {'edges','total_dangling',...}; an 'error' key means the audit
        # itself failed inside enforce -> keep status unknown, else mark the completed scan ok.
        report.setdefault("status", "unknown" if report.get("error") else "ok")
        return report
    except Exception as e:  # noqa: BLE001
        observe_error(
            "referential",
            "run_skipped",
            reason=type(e).__name__,
            err=str(e)[:200],
            note="referential-integrity enforcement did not run (status unknown, not clean); "
            "check storage access and re-run the phase",
        )
        return _unknown_report(error=str(e))


def _alert(report: Dict[str, Any], topic_arn: str, region: str) -> None:
    """Email/Slack a dangling-reference alert (aggregate counts only; no record values)."""
    lines = [
        f"DATA QUALITY: {report['total_dangling']} dangling cross-reference(s) detected "
        "(a referrer points at a target record that does not exist).",
        "",
        "Edges (dangling / total):",
    ]
    stale = report.get("stale_subevents") or {}
    if stale:
        book = report.get("stale_book", "")
        lines[1:1] = [
            f"Stale sub-event refs of book {book} (NOT repaired on S3): {sum(stale.values())} "
            + ", ".join(f"{k}={v}" for k, v in sorted(stale.items())),
            f"ACTION: the events of {book} changed after these mentions were written. Re-run "
            f"Phase 2/3 for {book}, or run the repair locally (BOOK_NAME={book}) and sync.",
        ]
    for edge in report["edges"]:
        if edge["dangling"]:
            lines.append(
                f"  - {edge['edge']}: {edge['dangling']}/{edge['total_refs']} ({edge['rate'] * 100:.1f}%)"
            )
    from src.utils.observe import publish_alert

    if publish_alert(
        "WWII Pipeline: DATA QUALITY — dangling cross-references",
        "\n".join(lines),
        topic_arn=topic_arn,
        region=region,
    ):
        logger.info("Sent dangling-reference alert")

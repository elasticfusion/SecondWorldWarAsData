"""Repoint every reference to a merged-away entity id across the corpus (one scan for a whole pass).

A merge deletes one record and keeps another, so every sub-event ref list and every cross-entity id
field that holds the merged-away id must now hold the survivor's. ``rebase_corpus`` does that for a
MAP of ids (``{ref_key: {old_id: new_id}}``) in ONE scan of the event files and the entity dirs, so a
pass of N merges reads the corpus once, not N times (code-dedup-schemas MAJOR 7).

Rules (code-dedup-schemas MAJOR 1/7, MINOR 9):

* a record's OWN primary key is never rewritten: the file of a record being merged away is skipped
  (it must keep its real id until it is deleted, else two files hold one id);
* entity files are rewritten under ``locked_json`` on a fresh read (a concurrent writer is not
  overwritten) and through the central write guard; a refusal is counted, not lost;
* a list that held both ids ends with the survivor once;
* the rebase is idempotent: running it again after a crash changes nothing that is already done.
  ``RebaseResult.incomplete`` counts the files that could not be read or saved, so the caller keeps
  the merged-away record (and retries) instead of deleting it with refs still pointing at it.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Mapping, Optional

from src.utils.observe import observe_error

logger = logging.getLogger(__name__)

# {ref_key: {old_id: new_id}}
RefMaps = Mapping[str, Mapping[str, str]]


# Map an entity's PRIMARY-KEY field (or a referrer-side alias of it) to the key that event
# sub-events actually store the ref list under. These are the keys the extractor
# (batch_parallel.py:952 key_map + the sub_event_key args) writes into each sub-event:
# dates / places / peoplegroups / people. NOTE the group ref array is "peoplegroups" (one
# word) ON DISK (``sub_event_links._KEY_OVERRIDE``); the events_output schema must declare that
# same key (a "groups" property there is schema/disk drift: REPORTED, schema not changed here).
# The rebase reads se.get(ref_key), so ref_key MUST match the on-disk key exactly: passing the PK
# field-name ("PlaceID"/"GroupID") or the wrong spelling ("groups") silently matched nothing and
# left every sub-event ref array dangling on a generic auto-merge (§1.0d CRITICAL). Both the PK
# and the referrer alias map to the same key.
# D38 (2026-12-06): every linked entity type has its sub-event list (src/extraction/
# sub_event_links), so the map is derived from that ONE list; GroupID's referrer alias
# PeopleGroupID maps to the same key.
def _id_field_to_ref_key() -> Dict[str, str]:
    from src.extraction.sub_event_links import linked_entities

    keys = {pk: key for _, pk, key in linked_entities()}
    keys["PeopleGroupID"] = keys["GroupID"]
    return keys


ID_FIELD_TO_REF_KEY = _id_field_to_ref_key()

# Every field a merged-away id can sit in on another record: the primary key of each linked entity
# type (Person/Place/Group/Equipment/Date/Weather/Logistics/Casualty/Map/Bibliography/Image/
# NarrativeNote ... derived from the registry, so a new entity type is rebased too), the
# PeopleGroupID alias, and the event / sub-event ids.
REBASED_ID_FIELDS = frozenset(ID_FIELD_TO_REF_KEY) | {
    "EventID",
    "Sub-eventID",
    "Sub_eventID",
}

# An entity record's own PRIMARY-KEY field, per entity-dir name. people_groups records are
# keyed on GroupID (PeopleGroupID is only the referrer-side alias OTHER entities point with),
# so reading secondary.get("PeopleGroupID") returned "" and skipped the rebase entirely.
ENTITY_DIR_PK = {
    "people": "PersonID",
    "places": "PlaceID",
    "people_groups": "GroupID",
    "equipment": "EquipmentID",
    "dates": "DateID",
}

# Entity dirs with no event sub-event ref array. Empty since D38 (2026-12-06): every linked
# entity type, equipment included, is listed on its sub-events (src/extraction/sub_event_links).
NO_SUBEVENT_REFS: frozenset = frozenset()

# Entity dirs that can hold cross-references. Scan ALL of them (not just logistics/casualties/
# weather): e.g. equipment mentions carry PlaceID/PeopleGroupID/PersonID/EquipmentID, so a
# place/person/group merge must rebase those too or they dangle.
ENTITY_SCAN_DIRS = (
    "logistics",
    "casualties",
    "weather",
    "equipment",
    "people",
    "people_groups",
    "dates",
    "maps",
    # D23: a map's features and the places' map_mentions name units, places and dates
    "places",
    "map_features",
    # an image's contentLocation.PlaceID: a merged-away place must not stay on the image
    "images",
)


def ref_key_for(id_field: str) -> Optional[str]:
    """Return the plural sub-event ref key for a PK field/alias (None if unknown)."""
    return ID_FIELD_TO_REF_KEY.get(id_field)


@dataclass
class RebaseResult:
    """What one ``rebase_corpus`` scan did."""

    event_refs: Counter = field(
        default_factory=Counter
    )  # old id -> sub-event refs repointed
    entity_files: int = 0  # entity files rewritten
    incomplete: int = 0  # files unreadable, lock-failed or refused by the write guard
    incomplete_files: list = field(default_factory=list)  # their names (first few)

    def note_incomplete(self, name: str) -> None:
        self.incomplete += 1
        if len(self.incomplete_files) < 5:
            self.incomplete_files.append(name)


def _first_kept(items: list, targets: AbstractSet[str]) -> List[bool]:
    """Per position of ``items``: False for a repeat of one of the ``targets`` ids (its first
    position is kept)."""
    flags: List[bool] = []
    seen: set = set()
    for val in items:
        if isinstance(val, str):
            if val in targets and val in seen:
                flags.append(False)
                continue
            seen.add(val)
        flags.append(True)
    return flags


def _drop_repeated(items: list, targets: AbstractSet[str]) -> list:
    """``items`` with each of the ``targets`` ids kept once (first position); the rest as is."""
    return [v for v, keep in zip(items, _first_kept(items, targets)) if keep]


def repoint_list_tracked(
    items: list, id_map: Mapping[str, str]
) -> List[Dict[str, Any]]:
    """Replace every string of ``items`` found in ``id_map`` by its survivor id, in place, and say
    what changed: ``{"pos": the position in the list as it was, "old": the value there, "new": the
    id now at that position, or None when the entry was dropped}``. A survivor id the list holds
    twice after the repoint is kept once (first position; the later entry is the dropped one, a
    replaced id or an original survivor id); only the survivor ids of the map are de-duplicated,
    other entries are left as they are. ``restore_list_tracked`` is the exact inverse.
    """
    new = [id_map.get(v, v) if isinstance(v, str) else v for v in items]
    if new == items:
        return []
    keep = _first_kept(new, set(id_map.values()))
    moves = [
        {"pos": i, "old": old, "new": now if kept else None}
        for i, (old, now, kept) in enumerate(zip(items, new, keep))
        if now != old or not kept
    ]
    items[:] = [v for v, kept in zip(new, keep) if kept]
    return moves


def restore_list_tracked(items: list, moves: List[Dict[str, Any]]) -> bool:
    """Undo ``repoint_list_tracked`` for ``moves`` on ``items``, in place: each replaced id goes
    back to its position and each dropped entry is put back where it was. False (``items``
    untouched) when the list no longer holds what the repoint left (it changed since).
    """
    by_pos = {m["pos"]: m for m in moves}
    total = len(items) + sum(1 for m in moves if m["new"] is None)
    if len(by_pos) != len(moves) or any(not 0 <= p < total for p in by_pos):
        return False
    restored = _interleave(items, by_pos, total)
    if restored is None:
        return False
    items[:] = restored
    return True


def _interleave(
    items: list, by_pos: Dict[int, Dict[str, Any]], total: int
) -> Optional[list]:
    """The list as it was: ``total`` positions, the moved ones from ``by_pos`` (a dropped entry
    back in, a replaced id back to its old value), the others the next of ``items``. None when a
    replaced id is no longer where the repoint left it."""
    out: list = []
    j = 0
    for i in range(total):
        move = by_pos.get(i)
        if move is not None and move["new"] is None:
            out.append(move["old"])
            continue
        if j >= len(items) or (move is not None and items[j] != move["new"]):
            return None
        out.append(items[j] if move is None else move["old"])
        j += 1
    return out if j == len(items) else None


def _repoint_list(
    items: list, id_map: Mapping[str, str], counted: Optional[Counter] = None
) -> int:
    """Replace every string of ``items`` found in ``id_map`` by its survivor id, in place; the
    count (``repoint_list_tracked`` holds the rule, shared with the review UI)."""
    replaced = [
        m["old"]
        for m in repoint_list_tracked(items, id_map)
        if id_map.get(m["old"], m["old"]) != m["old"]
    ]
    if replaced and counted is not None:
        counted.update(replaced)
    return len(replaced)


def _repoint_maps(d: Any, ref_maps: RefMaps, counted: Optional[Counter] = None) -> int:
    """Repoint every old->new of ``ref_maps`` in ``d``'s sub-event ref arrays, in place; the
    count."""
    event = d.get("Event", d) if isinstance(d, dict) else {}
    changed = 0
    sub_events = event.get("Sub-events", []) if isinstance(event, dict) else []
    for se in sub_events if isinstance(sub_events, list) else []:
        if not isinstance(se, dict):
            continue
        for ref_key, id_map in ref_maps.items():
            refs = se.get(ref_key, [])
            if isinstance(refs, list):
                changed += _repoint_list(refs, id_map, counted)
    return changed


def _repoint_refs(d: Any, old_id: str, new_id: str, ref_key: str) -> int:
    """Repoint every old_id->new_id in ``d``'s sub-event ``ref_key`` arrays, in place; the count."""
    return _repoint_maps(d, {ref_key: {old_id: new_id}})


def _holds_any_id(raw: bytes, ids: AbstractSet[str]) -> bool:
    """True when the file's bytes contain any of ``ids`` (a cheap test before parsing: most files
    of the corpus name none of the merged-away ids)."""
    return any(i.encode("utf-8") in raw for i in ids if i)


def _rebase_event_file_maps(f: Path, ref_maps: RefMaps, result: RebaseResult) -> None:
    """Repoint ``ref_maps`` in one event file; written back (under the file's lock, on a fresh
    read, through the schema guard) only if something changed."""
    try:
        raw = f.read_bytes()
        ids = {old for id_map in ref_maps.values() for old in id_map}
        if not _holds_any_id(raw, ids):
            return
        d = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as e:
        # #31: an event file that can't be read is never skipped silently: refs in it may dangle
        observe_error(
            "dedup",
            "ref_rebase_error",
            reason=type(e).__name__,
            file=f.name,
            ref_keys=",".join(sorted(ref_maps))[:80],
            note="event file unreadable — refs may dangle; the merged-away records are kept "
            "and the merge is retried next run: repair or restore the file",
        )
        result.note_incomplete(f.name)
        return
    if not _repoint_maps(d, ref_maps):
        return  # the common case: no lock, no lock sidecar, no write
    from src.utils.file_lock import locked_json
    from src.utils.stop_cause import RecordCorrupt

    try:
        with locked_json(f) as (fresh, save):
            counted: Counter = Counter()
            if _repoint_maps(fresh, ref_maps, counted) and not save(fresh):
                result.note_incomplete(f.name)  # the guard refused (it said why)
                return
            result.event_refs.update(counted)
    except (OSError, RecordCorrupt) as e:
        observe_error(
            "dedup",
            "ref_rebase_error",
            reason=type(e).__name__,
            file=f.name,
            ref_keys=",".join(sorted(ref_maps))[:80],
            note="event file unreadable under lock — refs may dangle; the merged-away records "
            "are kept and the merge is retried next run: repair or restore the file",
        )
        result.note_incomplete(f.name)


def _rebase_event_file(f: Path, old_id: str, new_id: str, ref_key: str) -> int:
    """Repoint every old_id->new_id in one event file's sub-event ref arrays (under ref_key).
    Returns the number of refs changed; writes the file back only if something changed.
    """
    result = RebaseResult()
    _rebase_event_file_maps(f, {ref_key: {old_id: new_id}}, result)
    return result.event_refs[old_id]


def _replace_id_in_list(
    obj: list, id_map: Mapping[str, str], id_fields: AbstractSet[str]
) -> bool:
    """List branch of _replace_ids. Returns True if changed."""
    changed = _repoint_list(obj, id_map) > 0
    for item in obj:
        if isinstance(item, (dict, list)) and _replace_ids(item, id_map, id_fields):
            changed = True
    return changed


def _replace_id_in_dict(
    obj: dict, id_map: Mapping[str, str], id_fields: AbstractSet[str]
) -> bool:
    """Dict branch of _replace_ids. Returns True if changed."""
    changed = False
    for key, val in obj.items():
        if key in id_fields and isinstance(val, str) and val in id_map:
            obj[key] = id_map[val]
            changed = True
        elif isinstance(val, (dict, list)):
            if _replace_ids(val, id_map, id_fields):
                changed = True
    return changed


def _replace_ids(
    obj: Any, id_map: Mapping[str, str], id_fields: AbstractSet[str]
) -> bool:
    """Recursively replace the ids of ``id_map`` only in known ID fields (and in id lists).
    Returns True if changed."""
    if isinstance(obj, dict):
        return _replace_id_in_dict(obj, id_map, id_fields)
    if isinstance(obj, list):
        return _replace_id_in_list(obj, id_map, id_fields)
    return False


def _is_loser_record(data: Any, subdir: str, old_ids: AbstractSet[str]) -> bool:
    """True when ``data`` IS one of the records being merged away (its own primary key is an old
    id): its key must never be rewritten (code-dedup-schemas MAJOR 1)."""
    pk = ENTITY_DIR_PK.get(subdir)
    return bool(pk) and isinstance(data, dict) and data.get(pk) in old_ids


def _holder_record(
    f: Path,
    subdir: str,
    flat: Mapping[str, str],
    result: RebaseResult,
) -> Optional[Any]:
    """The record of ``f`` when it holds a merged-away id and is not itself being merged away (the
    file is read as bytes first: most files name none of the ids). None: nothing to rewrite, or the
    record is unreadable (said by ``load_record``, counted incomplete)."""
    from src.utils.entity_records import load_record

    old_ids = frozenset(flat)
    try:
        if not _holds_any_id(f.read_bytes(), old_ids):
            return None
    except OSError:
        pass  # unreadable: load_record below says so
    data = load_record(
        f, "dedup"
    )  # an unreadable record is alerted there (record.corrupt)
    if data is None:
        if f.exists():
            result.note_incomplete(f.name)
        return None
    return None if _is_loser_record(data, subdir, old_ids) else data


def _write_rebased(
    f: Path, subdir: str, flat: Mapping[str, str], result: RebaseResult
) -> None:
    """Repoint the ids in ``f`` under its lock on a fresh read, through the write guard."""
    from src.utils.file_lock import locked_json
    from src.utils.stop_cause import RecordCorrupt

    old_ids = frozenset(flat)
    try:
        with locked_json(f) as (fresh, save):
            if _is_loser_record(fresh, subdir, old_ids):
                return
            if not _replace_ids(fresh, flat, REBASED_ID_FIELDS):
                return  # a concurrent writer already repointed it
            if save(fresh):
                result.entity_files += 1
            else:
                result.note_incomplete(f.name)  # the guard refused (it said why)
    except (OSError, RecordCorrupt) as e:
        observe_error(
            "dedup",
            "ref_rebase_error",
            reason=type(e).__name__,
            file=f.name,
            entity=subdir,
            note="entity file unreadable under lock — cross-refs may dangle; the merged-away "
            "records are kept and the merge is retried next run: repair or restore the file",
        )
        result.note_incomplete(f.name)


def _rebase_entity_file(
    f: Path,
    subdir: str,
    flat: Mapping[str, str],
    skip: AbstractSet[Path],
    result: RebaseResult,
) -> None:
    if f in skip:
        return
    data = _holder_record(f, subdir, flat, result)
    if data is not None and _replace_ids(data, flat, REBASED_ID_FIELDS):
        _write_rebased(f, subdir, flat, result)


def _say_missing_dirs(missing: list) -> None:
    observe_error(
        "dedup",
        "rebase_dir_missing",
        dirs=",".join(missing),
        count=len(missing),
        note="these entity directories are not in this task's copy of the corpus, so refs to the "
        "merged-away records in them could not be repointed: the merged-away records were "
        "KEPT and the merge is retried next run; check that the task downloads every scanned "
        "directory (ref_rebase.ENTITY_SCAN_DIRS) from S3, then re-run dedup",
    )


def rebase_corpus(
    output_root: Path,
    ref_maps: RefMaps,
    skip: AbstractSet[Path] = frozenset(),
    require_dirs: bool = False,
) -> RebaseResult:
    """Repoint ``ref_maps`` (``{ref_key: {old_id: new_id}}``) in ALL event files and entity files
    under ``output_root`` in ONE scan. ``skip``: files that are never touched (the records being
    merged away). Never raises for a bad file: it is counted in ``incomplete`` (and said).
    ``require_dirs``: a scanned entity directory that is absent counts as incomplete (the caller
    keeps the merged-away records): the ECS task, which downloads every one of them, sets it so a
    partial download can never pass for "nothing refers to it".
    """
    result = RebaseResult()
    flat: Dict[str, str] = {}
    for id_map in ref_maps.values():
        flat.update(id_map)
    if not flat:
        return result
    for f in sorted(Path(output_root).rglob("*-event.json")):
        _rebase_event_file_maps(f, ref_maps, result)
    missing = _scan_entity_dirs(Path(output_root), flat, skip, result)
    if missing and require_dirs:
        for subdir in missing:
            result.note_incomplete(f"{subdir}/")
        _say_missing_dirs(missing)
    return result


def _scan_entity_dirs(
    output_root: Path,
    flat: Mapping[str, str],
    skip: AbstractSet[Path],
    result: RebaseResult,
) -> list:
    """Rebase every entity file of the scanned directories; the names of the absent directories."""
    from src.utils.entity_records import is_record_file

    missing: list = []
    for subdir in ENTITY_SCAN_DIRS:
        entity_dir = output_root / subdir
        if not entity_dir.exists():
            missing.append(subdir)
            continue
        for f in sorted(entity_dir.glob("*.json")):
            if is_record_file(f):
                _rebase_entity_file(f, subdir, flat, skip, result)
    return missing


def repoint_ids(
    output_root: Path, ref_key: str, id_map: Mapping[str, str]
) -> RebaseResult:
    """Replace each old id of ``id_map`` by its survivor in all event and entity files in ONE scan
    (the API of the operator scripts: N merges, one pass over the corpus). ``ref_key`` MUST be the
    PLURAL sub-event key (places/people/groups/equipment/dates), NOT the PK field-name. Pairs with
    no old id or old == new are left out. An incomplete scan is alerted (``rebase_incomplete``) and
    shown in ``result.incomplete``: the caller must then keep the merged-away records.
    """
    clean = {o: n for o, n in id_map.items() if o and o != n}
    if not clean:
        return RebaseResult()
    result = rebase_corpus(output_root, {ref_key: clean})
    if result.incomplete:
        observe_error(
            "dedup",
            "rebase_incomplete",
            files=result.incomplete,
            examples=",".join(result.incomplete_files)[:200],
            ids=len(clean),
            note="refs to the merged-away ids could not be repointed in these files (unreadable, "
            "locked, or refused by the write guard: said above), so they may still dangle and "
            "the merged-away records must be kept; repair or restore the named files, then run "
            "the repoint again (it is idempotent)",
        )
    return result


def update_event_refs(output_root: Path, old_id: str, new_id: str, ref_key: str) -> int:
    """Replace ONE old entity ID with its new ID in all event and entity files (``repoint_ids`` for
    one pair; the merge itself batches a whole pass through ``rebase_corpus``). Returns the number
    of event sub-event refs repointed, so callers can OBSERV a rebase that matched nothing (a sign
    of a ref_key/PK mismatch)."""
    return repoint_ids(output_root, ref_key, {old_id: new_id}).event_refs[old_id]

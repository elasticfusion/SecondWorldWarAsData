"""Write only what a slow step changed onto a record's CURRENT content (lost-write guard).

A step reads a record, makes a slow Grok / network / download call (seconds to hours), then
writes. A whole-record write from the stale snapshot (``write_json_with_lock`` locks only the
write) undoes what another writer stored in between. ``persist_delta`` instead diffs the record
against the copy taken when it was read and applies ONLY that difference to the freshly re-read
record, inside ``locked_json`` (never held across the slow call).

Merge rules (``apply_delta``), per key the step changed:
1. fresh still equals ``before`` there (the common case): set ``after``'s value exactly, at every
   level (order and content preserved).
2. both changed a mention list (``event_mentions``: ``entity_records.mention_identity``;
   bibliography ``mentions``: ``citation_identity``; a mention has no id of its own) and every
   dict item of before, after and fresh has a unique identity: merge by identity from fresh's order (step removals dropped, additions appended, edits
   applied field by field; an edit of an item the writer deleted is not resurrected: conflict).
3. otherwise a content multiset merge (canonical JSON identity): the step's removals are dropped
   from fresh (first occurrences), its additions appended unless a writer already added the
   identical item. In an edit (the step removed and added), a removal that finds nothing is a
   conflict and the step's version is still appended, so the writer's edit and the step's both
   remain; a pure removal that finds nothing is not (the item is already gone).
Conflicts are counted (``apply_delta`` returns the count); ``persist_delta`` alerts once.

Usage: ``before = snapshot(record)``; slow work edits ``record``; ``persist_delta(path, before,
record, scope)``. This is the one implementation: do not hand-roll another.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from collections import Counter
from typing import Any, Callable, Dict, List, Optional

_MISSING = object()


def snapshot(record: Dict[str, Any]) -> Dict[str, Any]:
    """The copy to pass as ``before`` (taken right after the record is read)."""
    return copy.deepcopy(record)


def _canon(item: Any) -> str:
    """Canonical JSON of an item: the identity of a list item in the content merge. A dict with
    mixed-type keys cannot be sorted by json: fall back to its repr (still deterministic).
    """
    try:
        return json.dumps(item, sort_keys=True, default=str)
    except TypeError:
        return "repr:" + repr(item)


def _mention_identity_for(path: str) -> Optional[Callable[[Any], tuple]]:
    """The identity rule of the mention list at ``path`` (its last key), else None: no mention
    carries an id of its own (owner D38), so a mention is what ``entity_records`` says it is.
    """
    from src.utils.entity_records import citation_identity, mention_identity

    return {"event_mentions": mention_identity, "mentions": citation_identity}.get(
        path.rsplit(".", 1)[-1]
    )


def _by_identity(
    items: list, identity: Callable[[Any], tuple]
) -> Optional[Dict[tuple, Any]]:
    """{identity: item} when EVERY item is a dict and the identities are unique, else None."""
    out: Dict[tuple, Any] = {}
    for it in items:
        if not isinstance(it, dict):
            return None
        key = identity(it)
        if key in out:
            return None
        out[key] = it
    return out


def _merge_by_identity(
    fresh: Dict[tuple, Any],
    before: Dict[tuple, Any],
    after: Dict[tuple, Any],
    conflicts: List[str],
    path: str,
) -> list:
    """Fresh's order; the step's removals dropped, its additions appended, its edits applied
    field by field (a concurrent change to another field of the same item survives). A step edit
    of an item the writer deleted is not resurrected (a conflict)."""
    out = []
    for mid, item in fresh.items():
        if mid in before and mid not in after:
            continue
        if mid in before and before[mid] != after[mid]:
            _apply(item, before[mid], after[mid], conflicts, path)
        out.append(item)
    for mid, item in after.items():
        if mid in fresh:
            continue
        if mid not in before:
            out.append(copy.deepcopy(item))
        elif before[mid] != item:
            conflicts.append(path)  # the writer deleted what the step edited
    return out


def _merge_by_content(
    fresh: list, before: list, after: list, conflicts: List[str], path: str
) -> list:
    """Multiset merge, canonical JSON as identity. Fresh minus up to removed[k] occurrences of
    each item the step removed (first occurrences), plus the step's added items (not when a
    concurrent writer already added the identical item). When the step also added to the list (an
    edit), a removal that finds nothing (the writer edited or deleted the item) is a conflict and
    the step's version is still appended; a pure removal that finds nothing is not.
    """
    kb, ka, kf = _canon_all(before), _canon_all(after), _canon_all(fresh)
    cb, cf = Counter(kb), Counter(kf)
    removed = Counter(kb) - Counter(ka)
    added = Counter(ka) - cb
    out = []
    for item, k in zip(fresh, kf):
        if removed[k] > 0:
            removed[k] -= 1
        else:
            out.append(item)
    if sum(
        added.values()
    ):  # an edit (remove + add) whose old item is gone: both versions stay
        conflicts.extend([path] * sum(removed.values()))
    # a pure removal that finds nothing: the item is already gone (or the writer edited it and
    # its version is kept): the step's goal is met or yields to the writer - not a conflict
    skip = {k: max(0, cf[k] - cb[k]) for k in added}
    for item, k in zip(after, ka):
        if added[k] <= 0:
            continue
        added[k] -= 1
        if skip[k] > 0:
            skip[k] -= 1
        else:
            out.append(copy.deepcopy(item))
    return out


def _canon_all(items: list) -> List[str]:
    return [_canon(i) for i in items]


def _merge_list(
    fresh: list, before: list, after: list, conflicts: List[str], path: str
) -> list:
    """Both the step and a concurrent writer changed this list: a mention list merges by mention
    identity when every item of all three lists has a unique one, else by content."""
    identity = _mention_identity_for(path)
    if identity is not None:
        b_map, a_map, f_map = (
            _by_identity(x, identity) for x in (before, after, fresh)
        )
        if b_map is not None and a_map is not None and f_map is not None:
            return _merge_by_identity(f_map, b_map, a_map, conflicts, path)
    return _merge_by_content(fresh, before, after, conflicts, path)


def apply_delta(
    fresh: Dict[str, Any],
    before: Dict[str, Any],
    after: Dict[str, Any],
    conflicts: Optional[List[str]] = None,
) -> int:
    """Apply, onto ``fresh`` in place, what the step changed between ``before`` and ``after``.

    Per key the step changed: if ``fresh`` still equals ``before`` there (no concurrent change)
    the step's value is set exactly (order and content). Otherwise both changed it: nested dicts
    merge key by key; lists merge (mentions by identity, else by content, see the module docstring);
    anything else takes the step's value. Untouched keys keep their on-disk value.

    Returns the number of conflicts (see the module docstring); their key paths are also appended
    to ``conflicts`` when given.
    """
    found: List[str] = []
    _apply(fresh, before, after, found, "")
    if conflicts is not None:
        conflicts.extend(found)
    return len(found)


def _apply(
    fresh: Dict[str, Any],
    before: Dict[str, Any],
    after: Dict[str, Any],
    conflicts: List[str],
    prefix: str,
) -> None:
    for key in set(before) | set(after):
        old = before.get(key, _MISSING)
        new = after.get(key, _MISSING)
        if old != new:
            _apply_key(fresh, key, old, new, conflicts, f"{prefix}{key}")


def _apply_key(
    fresh: Dict[str, Any], key: str, old: Any, new: Any, conflicts: List[str], path: str
) -> None:
    cur = fresh.get(key, _MISSING)
    if cur == old:  # no concurrent change to this key: the step's value, exactly
        if new is _MISSING:
            fresh.pop(key, None)
        else:
            fresh[key] = copy.deepcopy(new)
    elif new is _MISSING:
        fresh.pop(key, None)
    elif isinstance(new, dict) and isinstance(cur, dict):
        _apply(cur, old if isinstance(old, dict) else {}, new, conflicts, path + ".")
    elif isinstance(new, list) and isinstance(cur, list):
        base = old if isinstance(old, list) else []
        fresh[key] = _merge_list(cur, base, new, conflicts, path)
    else:
        fresh[key] = copy.deepcopy(new)


def _target_missing(path: Path, scope: str) -> bool:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        scope,
        "delta_target_missing",
        key=(scope,),
        note=f"{path.name} is gone or empty: it was merged away or deleted while the step ran, "
        "so the step's update to it was not written. If it was not a merge, restore it from S3 "
        "versioning with scripts/restore_s3_versions.py and re-run the step",
        file=path.name,
    )
    return False


def _alert_conflicts(path: Path, scope: str, conflicts: List[str]) -> None:
    """ONE actionable alert per record when the step and a concurrent writer changed the same
    list items."""
    if not conflicts:
        return
    from src.utils.observe import observe_warn_counted

    keys = sorted(set(conflicts))
    observe_warn_counted(
        scope,
        "delta_conflict",
        key=(scope,),
        note="a concurrent writer changed the same list items as this step while it ran; both "
        "versions were kept (or the step's edit of a deleted item was dropped) in "
        f"{path.name}: review the record's {', '.join(keys)} for a duplicate and remove the "
        "wrong one",
        file=path.name,
        keys=keys,
        conflicts=len(conflicts),
    )


def persist_delta(
    path: Path,
    before: Dict[str, Any],
    after: Dict[str, Any],
    scope: str,
    entity: Optional[str] = None,
) -> bool:
    """Apply the difference between ``before`` and ``after`` to the record at ``path`` under the
    file lock. True when written or there was nothing to write. False when the record is gone or
    empty (alerted here; never created), or the schema guard refused it (``locked_json`` alerted
    ``update_refused``): the caller must then not index, count or mark the record as done.

    ``entity`` additionally reads the record under that entity's schema contract (a future-schema
    record is skipped: False) and stamps its schema version / ``_last_updated`` after the merge.
    """
    from src.utils.file_lock import locked_json

    if before == after:
        return True
    with locked_json(path) as (fresh, save):
        if not isinstance(fresh, dict) or not fresh:
            return _target_missing(path, scope)
        if entity:
            fresh = _read_under_contract(fresh, entity, path)
            if fresh is None:
                return False
        conflicts: List[str] = []
        apply_delta(fresh, before, after, conflicts)
        _alert_conflicts(path, scope, conflicts)
        if entity:
            from src.schemas import inject_metadata

            inject_metadata(fresh, entity=entity)
        return bool(save(fresh))


def _read_under_contract(
    fresh: Dict[str, Any], entity: str, path: Path
) -> Optional[Dict[str, Any]]:
    """``fresh`` read for update under ``entity``'s schema version, or None to skip (a record
    written by a newer schema than this code knows; ``read_for_update`` has logged why).
    """
    import logging

    from src.schemas import entity_version
    from src.schemas.schema_contract import read_for_update

    record, skip = read_for_update(
        fresh, entity_version(entity), logging.getLogger(__name__), path.name
    )
    return None if skip else record

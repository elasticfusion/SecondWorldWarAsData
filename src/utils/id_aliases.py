"""Pointers from a merged-away record id to the record that absorbed it (owner 2026-11-21).

When two records are combined (the bibliography reconcile folds records citing the same footnote;
the dedup step merges duplicate people, places, units, equipment), one id survives and the other
record is deleted. Anything that kept the old id (a review-queue find, a pull-list item, a saved
search, a link on the site) must still reach the record. This module holds ONE pointer per
merged-away id, in its own DynamoDB table ``{env}-wwii-id-aliases`` (pointers only, never record
JSON):

    alias_key = "<entity>#<old id>"   ->   survivor_id, entity, source, merged_at

``record`` writes a pointer before the old record is deleted (a caller that cannot store it keeps
the old record, so an id always resolves); ``resolve`` follows pointers to the current id (a
survivor can itself be merged later). Local and test runs keep the pointers in
``output/_id_aliases.jsonl``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from src.schemas import ULID_REGEX
from src.utils.observe import observe_error
from src.utils.record_lock import condition_failed

logger = logging.getLogger(__name__)

ENTITIES = frozenset(
    {
        "bibliography",
        "people",
        "people_groups",
        "places",
        "equipment",
        "dates",
        "events",
    }
)  # events: the v1 -> v2 EventID re-key (scripts/rekey_event_ids.py, owner Q2 2026-12-06)
MAX_HOPS = 25  # a chain longer than this is a cycle or corruption: said, not followed
_LOCAL_FILE = Path("output/_id_aliases.jsonl")
_local_lock = threading.Lock()
_local: Optional[Dict[str, str]] = None
_TABLE: Dict[str, Any] = {}  # one handle per table name (a merge stores thousands)


def _table_name() -> str:
    """The pointer table: ``ID_ALIAS_TABLE``, else the cache table's name with ``api-cache``
    replaced (``dev-wwii-api-cache`` -> ``dev-wwii-id-aliases``)."""
    explicit = os.environ.get("ID_ALIAS_TABLE", "").strip()
    if explicit:
        return explicit
    from src.utils.aws_clients import cache_table_name
    from src.utils.config import load_config

    cache = cache_table_name(load_config())
    return cache.rsplit("api-cache", 1)[0] + "id-aliases"


def _table() -> Any:
    """The DynamoDB pointer table, or None in a local/test run (then the JSONL file is used)."""
    from src.utils.aws_clients import aws_mode
    from src.utils.config import load_config

    explicit = bool(
        os.environ.get("ID_ALIAS_TABLE", "").strip()
    )  # an operator script names it
    if not (explicit or aws_mode(load_config())):
        return None
    name = _table_name()
    if name not in _TABLE:
        from src.utils.aws_clients import get_dynamo_table

        _TABLE[name] = get_dynamo_table(name)
    return _TABLE[name]


def _key(entity: str, record_id: str) -> str:
    return f"{entity}#{record_id}"


def _valid(entity: str, *ids: str) -> bool:
    return entity in ENTITIES and all(
        isinstance(i, str) and ULID_REGEX.fullmatch(i) for i in ids
    )


def _local_pointers() -> Dict[str, str]:
    global _local
    if _local is None:
        _local = {}
        if _LOCAL_FILE.exists():
            for line in _LOCAL_FILE.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                    _local[row["alias_key"]] = row["survivor_id"]
                except (ValueError, KeyError, TypeError):
                    continue
    return _local


def _valid_pointer(entity: str, old_id: str, survivor_id: str) -> bool:
    """True for a storable pointer; else the refusal is said (an error naming the caller's bug)."""
    if _valid(entity, old_id, survivor_id) and old_id != survivor_id:
        return True
    observe_error(
        "id_aliases",
        "refused",
        entity=str(entity)[:30],
        old=str(old_id)[:30],
        survivor=str(survivor_id)[:30],
        note="not a valid merge pointer (unknown entity, not a ULID, or an id pointing at "
        "itself): the merge's caller passed a bad id; find that caller and fix the id it "
        "passes",
    )
    return False


def record(entity: str, old_id: str, survivor_id: str, source: str) -> bool:
    """Store that ``old_id`` was merged into ``survivor_id``. Returns whether the old id now
    leads to the survivor (a caller deletes the old record only then). A pointer is written once:
    an existing pointer is kept, and is a success when its chain already leads to the survivor (a
    survivor that was itself merged later: A -> S1 -> N). One that leads elsewhere, one that would
    close a cycle, or one that cannot be checked (the survivor's pointers unreadable) is refused.
    Never raises; a failure is an error naming what to check. Merges are serial (one reconcile,
    one dedup at a time); two opposite merges at once are caught later by ``resolve``.
    """
    if not _valid_pointer(entity, old_id, survivor_id):
        return False
    try:
        return _record_checked(_table(), entity, old_id, survivor_id, source)
    except Exception as e:  # noqa: BLE001 - a merge must never crash on its pointer
        if condition_failed(e):
            return _after_concurrent_write(entity, old_id, survivor_id)
        observe_error(
            "id_aliases",
            "write_failed",
            entity=entity,
            old=old_id,
            err=type(e).__name__,
            note="the merged-away record is kept until its pointer is stored. Check the task "
            f"role's DynamoDB access to {_safe_name()} (it is created by "
            "cloudformation/storage.yaml)",
        )
        return False


def can_record(entity: str, old_id: str, survivor_id: str) -> bool:
    """Whether ``record`` would succeed now, WITHOUT storing anything: the same checks (a valid
    pair, no cycle, no pointer leading elsewhere). A caller that stores its pointers late (the
    review UI, after the S3 commit) learns of a refusal before it changes anything. Never raises;
    a refusal is said as ``record`` says it."""
    if not _valid_pointer(entity, old_id, survivor_id):
        return False
    try:
        return _record_checked(_table(), entity, old_id, survivor_id, "", store=False)
    except Exception as e:  # noqa: BLE001 - the caller keeps the record
        observe_error(
            "id_aliases",
            "read_failed",
            entity=entity,
            id=old_id,
            err=type(e).__name__,
            note=f"check read access to {_safe_name()}",
        )
        return False


def _record_checked(
    table: Any,
    entity: str,
    old_id: str,
    survivor_id: str,
    source: str,
    store: bool = True,
) -> bool:
    head = resolve(entity, survivor_id)
    if head is None:
        return _refuse(
            entity, old_id, survivor_id, "the survivor's pointers are unreadable"
        )
    if head == old_id:
        return _refuse(entity, old_id, survivor_id, "it would close a cycle")
    current = _lookup(table, entity, old_id, consistent=True)
    if current is None:
        if store:
            _store(table, entity, old_id, survivor_id, source)
        return True
    if _leads_to(entity, old_id, current, survivor_id):
        return (
            True  # stored before (a re-run), or its chain already reaches the survivor
        )
    return _refuse(entity, old_id, survivor_id, f"it already leads to {current!r}")


def _leads_to(entity: str, old_id: str, current: str, survivor_id: str) -> bool:
    """The stored pointer is the same one, or both ids end at the same record."""
    if current == survivor_id:
        return True
    end = resolve(entity, old_id)
    return end is not None and end == resolve(entity, survivor_id)


def _after_concurrent_write(entity: str, old_id: str, survivor_id: str) -> bool:
    """Another writer stored this pointer between the check and the write: a success only when
    it leads to the same survivor."""
    try:
        current = _lookup(_table(), entity, old_id, consistent=True)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "id_aliases",
            "read_failed",
            entity=entity,
            id=old_id,
            err=type(e).__name__,
            note=f"check read access to {_safe_name()}",
        )
        return False
    if current is not None and _leads_to(entity, old_id, current, survivor_id):
        return True
    return _refuse(
        entity, old_id, survivor_id, f"a concurrent merge stored {current!r}"
    )


def _refuse(entity: str, old_id: str, survivor_id: str, why: str) -> bool:
    observe_error(
        "id_aliases",
        "conflict",
        entity=entity,
        old=old_id,
        survivor=survivor_id,
        note=f"pointer not stored: {why[:120]}. The merged-away record is kept; inspect both "
        f"records and the {_safe_name()} item",
    )
    return False


def _store(table: Any, entity: str, old_id: str, survivor_id: str, source: str) -> None:
    """Write one new pointer (write-once in DynamoDB: never over another)."""
    row: Dict[str, Any] = {
        "alias_key": _key(entity, old_id),
        "entity": entity,
        "old_id": old_id,
        "survivor_id": survivor_id,
        "source": str(source)[:60],
        "merged_at": int(time.time()),
    }
    if table is not None:
        table.put_item(Item=row, ConditionExpression="attribute_not_exists(alias_key)")
        return
    with _local_lock:
        _LOCAL_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_LOCAL_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        _local_pointers()[_key(entity, old_id)] = survivor_id


def _safe_name() -> str:
    try:
        return _table_name()
    except Exception:  # noqa: BLE001
        return "the id-aliases table"


def _lookup(
    table: Any, entity: str, record_id: str, consistent: bool = False
) -> Optional[str]:
    if table is None:
        return _local_pointers().get(_key(entity, record_id))
    item = table.get_item(
        Key={"alias_key": _key(entity, record_id)}, ConsistentRead=consistent
    ).get("Item")
    return str(item["survivor_id"]) if item and item.get("survivor_id") else None


def resolve(entity: str, record_id: str, consistent: bool = False) -> Optional[str]:
    """The current id of a record (``consistent``: strongly consistent reads, for a decision that
    deletes something): ``record_id`` itself when it was never merged, else the record
    that (finally) absorbed it. None when the pointers could not be read or form a cycle (said):
    the caller must not guess."""
    if not _valid(entity, record_id):
        return None
    try:
        table = _table()
        current, seen = record_id, {record_id}
        for _ in range(MAX_HOPS):
            nxt = _lookup(table, entity, current, consistent)
            if not nxt:
                return current
            if nxt in seen:
                break
            seen.add(nxt)
            current = nxt
        observe_error(
            "id_aliases",
            "cycle",
            entity=entity,
            id=record_id,
            note=f"the merge pointers loop or run longer than {MAX_HOPS} hops; inspect the "
            f"{_safe_name()} items for this id",
        )
        return None
    except Exception as e:  # noqa: BLE001
        observe_error(
            "id_aliases",
            "read_failed",
            entity=entity,
            id=record_id,
            err=type(e).__name__,
            note=f"check read access to {_safe_name()}",
        )
        return None


def remove(entity: str, old_id: str, survivor_id: str) -> bool:
    """Delete the pointer ``old_id`` -> ``survivor_id`` (the undo of a merge: the restored record's
    id must lead to itself again). Only a pointer that names exactly this survivor is deleted; one
    that leads elsewhere is another merge's and is kept (said). True when no such pointer remains
    (deleted, or there was none). Never raises."""
    if not _valid(entity, old_id, survivor_id):
        return False
    try:
        table = _table()
        if table is None:
            return _remove_local(entity, old_id, survivor_id)
        try:
            table.delete_item(
                Key={"alias_key": _key(entity, old_id)},
                ConditionExpression="survivor_id = :s",
                ExpressionAttributeValues={":s": survivor_id},
            )
            return True
        except Exception as e:  # noqa: BLE001 - a failed condition is not an outage
            if not condition_failed(e):
                raise
            current = _lookup(table, entity, old_id, consistent=True)
            if current is None:
                return True  # gone already
            return _refuse_remove(entity, old_id, current)
    except Exception as e:  # noqa: BLE001 - the undo reports it; never raises
        observe_error(
            "id_aliases",
            "remove_failed",
            entity=entity,
            old=old_id,
            err=type(e).__name__,
            note=f"the merge pointer was NOT removed, so the restored record's id still leads to "
            f"the survivor: check delete access to {_safe_name()}, then undo again",
        )
        return False


def _refuse_remove(entity: str, old_id: str, current: str) -> bool:
    observe_error(
        "id_aliases",
        "remove_refused",
        entity=entity,
        old=old_id,
        current=current,
        note=f"the pointer for this id leads to {current!r}, not to the merge being undone, so "
        f"it was kept; inspect the {_safe_name()} item before undoing",
    )
    return False


def _remove_local(entity: str, old_id: str, survivor_id: str) -> bool:
    """``remove`` for the local pointer file: the row is dropped from the file and the cache."""
    key = _key(entity, old_id)
    with _local_lock:
        current = _local_pointers().get(key)
        if current is None:
            return True
        if current != survivor_id:
            return _refuse_remove(entity, old_id, current)
        _local_pointers().pop(key, None)
        if _LOCAL_FILE.exists():
            keep = [
                line
                for line in _LOCAL_FILE.read_text(encoding="utf-8").splitlines()
                if _row_key(line) != key
            ]
            from src.utils.file_lock import atomic_write_bytes

            atomic_write_bytes(
                _LOCAL_FILE, "".join(f"{x}\n" for x in keep).encode("utf-8")
            )
    return True


def _row_key(line: str) -> str:
    try:
        return str(json.loads(line)["alias_key"])
    except (ValueError, KeyError, TypeError):
        return ""


def reset_local() -> None:
    """Forget the in-process copy of the local pointer file and the table handles (tests)."""
    global _local
    _local = None
    _TABLE.clear()

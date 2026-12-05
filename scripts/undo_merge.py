#!/usr/bin/env python3
"""Undo ONE pipeline dedup merge on S3 (loser merged into winner).

Material used (written by ``src/dedup/merge.py`` and uploaded by the ECS final sync; the names are
in ONE function, ``backup_keys``):
    dedup/backups/<entity>/<loser_file>                          the loser as it was
    dedup/backups/<entity>/<winner_file>.pre-merge.<loser_file>  the winner just before the merge
    dedup/backups/<entity>/<loser_file>.merge.json               the merge record (ids, files,
                                                                 merged_at, book)
Without a merge record (a merge from before the record existed) pass ``--loser-file``: the loser
is read from its last S3 version before its delete marker, the winner id from the merge pointer
(``id_aliases``), the winner file from ``--winner-file`` (else found by scanning output/<entity>/).

Steps, in this order (each is idempotent; a run that stops midway is re-run as it is):
  a. loser: write its record back to output/<entity>/<loser_file> (refused when a different live
     record is there; one with the loser's id is a resumed run);
  b. winner: restore its pre-merge copy when the merge record exists, the winner took no other
     loser (no other ``<winner_file>.pre-merge.*``) and its current S3 version is the FIRST
     version written at or after ``merged_at`` (i.e. nothing changed it since the merge's upload).
     Otherwise (changed since, other losers, no pre-merge copy, or no merge record) only the
     loser's contribution is removed: its names from ``aliases``, its ``event_mentions`` and
     ``map_mentions`` (by ``mention_identity``), except those the pre-merge copy already held;
  c. event references: in the events the loser's ``event_mentions`` name (``output/content/**/
     *-event.json``), the sub-event refs naming the winner are repointed to the loser (the dedup
     merge's own ``_repoint_refs``). An event the winner still mentions is ambiguous: left, listed;
  d. the merge pointer loser -> winner is deleted (DynamoDB ``id-aliases``);
  e. a dedup exclusion for the pair is recorded (files and names) so it is not merged again;
  f. the name index (output/<entity>/index.json): the loser's own name, which the merge pointed at
     the winner's file, points at the loser's file again (only an entry that still names the
     winner's file is changed);
  g. after a fully successful --apply, ``undone_at`` is written into the merge record, so a later
     lookup refuses the stale record (a re-merge of the pair writes a fresh record).
Every write goes through the schema write guard and is read back (``put_verified``).

Dry run by default (reads only, prints the plan); ``--apply`` writes. Refused while a pipeline task
runs or when the bucket is not versioned. Not handled: other entities' records that carry the
winner's id (equipment/people cross-references), which the merge also repointed; run
``scripts/repair_*``/the referential-integrity report to find them.

Usage (S3 credentials, DynamoDB access to id-aliases and the exclusions table, ``S3_BUCKET``):
    python3 scripts/undo_merge.py --entity places --loser-file Foo_Town.json [--apply]
    python3 scripts/undo_merge.py --entity people --loser-id 01ARZ... [--apply]
    python3 scripts/undo_merge.py --entity places --loser-file Old.json --winner-file New.json
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._s3_repair import (  # noqa: E402
    add_common_args,
    aws_context,
    list_key_versions,
    put_verified,
    read_version_json,
    safe_text,
    write_report,
)
from src.dedup import merge as dedup_merge  # noqa: E402
from src.utils.entity_records import (  # noqa: E402
    map_mention_identity,
    mention_identity,
)
from src.utils.observe import (
    observe_error,
    observe_info,
    observe_warn_counted,
)  # noqa: E402

logger = logging.getLogger("undo_merge")

SCOPE = "undo_merge"
ENTITIES = dict(dedup_merge._ENTITY_DIR_PK)  # entity dir -> primary-key field
CONTENT = "output/content"
_NAME_FIELDS = ("name", "group_name", "current_name", "common_name", "canonical_name")


class UndoRefused(Exception):
    """The undo cannot proceed (said to the operator; nothing further is written)."""


# --- naming (ONE place; adjust here when the pipeline's backup names change) ----------------------


def backup_keys(
    entity: str, loser_file: str, winner_file: Optional[str] = None
) -> Dict[str, Optional[str]]:
    """The S3 keys of one merge's undo material."""
    base = f"dedup/backups/{entity}"
    return {
        "loser": f"{base}/{loser_file}",
        "winner_pre": (
            f"{base}/{winner_file}.pre-merge.{loser_file}" if winner_file else None
        ),
        "record": f"{base}/{loser_file}.merge.json",
    }


def winner_pre_prefix(entity: str, winner_file: str) -> str:
    """Prefix shared by every pre-merge copy of one winner (one per loser it took)."""
    return f"dedup/backups/{entity}/{winner_file}.pre-merge."


# --- S3 reads -------------------------------------------------------------------------------------


def get_json(s3: Any, bucket: str, key: str) -> Optional[Any]:
    """The current JSON of ``key``, or None when it does not exist. Other errors raise."""
    try:
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    except s3.exceptions.NoSuchKey:
        return None
    return json.loads(body.decode("utf-8"))


def keys_under(s3: Any, bucket: str, prefix: str) -> List[str]:
    out: List[str] = []
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=prefix
    ):
        out.extend(o["Key"] for o in page.get("Contents", []))
    return out


def _check_name(name: str, what: str) -> str:
    if not name or "/" in name or "\\" in name or ".." in name:
        raise UndoRefused(f"{what} {safe_text(name, 80)!r} is not a plain file name")
    return name


# --- finding the merge ----------------------------------------------------------------------------


def find_record_by_loser_id(
    s3: Any, bucket: str, entity: str, loser_id: str
) -> Tuple[str, Dict[str, Any]]:
    """(key, record) of the merge record whose ``loser_id`` is given (lists the entity's backups)."""
    for key in keys_under(s3, bucket, f"dedup/backups/{entity}/"):
        if not key.endswith(".merge.json"):
            continue
        rec = get_json(s3, bucket, key)
        if isinstance(rec, dict) and rec.get("loser_id") == loser_id:
            return key, rec
    raise UndoRefused(
        f"no merge record for loser id {safe_text(loser_id, 40)} under dedup/backups/{entity}/ "
        "(a merge from before the records): pass --loser-file"
    )


def _parse_time(text: Any) -> datetime:
    """``text`` (ISO-8601) as an aware UTC time; UndoRefused when it is not a time."""
    try:
        at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError as exc:
        raise UndoRefused(
            f"the merge record's merged_at {safe_text(text, 60)!r} is not an ISO-8601 time: "
            "repair the record, or undo it without the record (--loser-file and delete the "
            "record's key)"
        ) from exc
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def context_from_record(
    s3: Any, bucket: str, entity: str, record: Dict[str, Any]
) -> Dict[str, Any]:
    """The undo context of a merge with a record."""
    loser_file = _check_name(str(record.get("loser_file") or ""), "loser_file")
    winner_file = _check_name(str(record.get("winner_file") or ""), "winner_file")
    if record.get("undone_at"):
        raise UndoRefused(
            f"the merge of {safe_text(loser_file, 80)} was already undone at "
            f"{safe_text(record['undone_at'], 40)}: the record is stale. A merge made since "
            "writes a fresh record; to undo that one, re-run after it"
        )
    merged_at = _parse_time(record.get("merged_at"))
    keys = backup_keys(entity, loser_file, winner_file)
    loser_doc = get_json(s3, bucket, str(keys["loser"]))
    if not isinstance(loser_doc, dict):
        raise UndoRefused(
            f"the loser backup {keys['loser']} is missing: restore the loser from its last S3 "
            f"version of output/{entity}/{loser_file} with --loser-file and no record"
        )
    pre = get_json(s3, bucket, str(keys["winner_pre"]))
    return {
        "source": "record",
        "entity": entity,
        "loser_file": loser_file,
        "loser_id": str(record.get("loser_id") or ""),
        "winner_file": winner_file,
        "winner_id": str(record.get("winner_id") or ""),
        "merged_at": merged_at,
        "record": record,
        "loser_doc": loser_doc,
        "winner_pre": pre if isinstance(pre, dict) else None,
    }


def _last_version_before_delete(
    versions: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], datetime]:
    """(the newest real version, the time of the delete marker that hides it) of a deleted key."""
    if not versions or not versions[0]["delete_marker"]:
        raise UndoRefused("the loser key is not deleted (no current delete marker)")
    real = next((v for v in versions if not v["delete_marker"]), None)
    if real is None:
        raise UndoRefused("the loser key has no version before its delete marker")
    return real, versions[0]["last_modified"]


def find_winner_file(storage: Any, entity: str, winner_id: str) -> str:
    """The file of the record with ``winner_id`` (scans output/<entity>/)."""
    pk = ENTITIES[entity]
    unreadable = 0
    for key in storage.list_files(f"output/{entity}", "*.json"):
        if key.endswith("/index.json"):
            continue
        try:
            doc = storage.read_json(key)
        except (
            Exception
        ) as exc:  # noqa: BLE001 - counted: the scan goes on, the count is said
            unreadable += 1
            observe_warn_counted(
                SCOPE,
                "winner_scan_unreadable",
                key=(entity, type(exc).__name__),
                note="a record could not be read while looking for the winner; if the winner is "
                "not found, repair that record or pass --winner-file",
                entity=entity,
                record=safe_text(key),
                reason=type(exc).__name__,
            )
            continue
        if isinstance(doc, dict) and doc.get(pk) == winner_id:
            return key.rsplit("/", 1)[-1]
    raise UndoRefused(
        f"no record with {pk} {safe_text(winner_id, 40)} in output/{entity}/ "
        f"({unreadable} record(s) could not be read and may be the winner; the winner was "
        "merged further or deleted: undo that merge first); pass --winner-file if it is named"
    )


def context_without_record(
    storage: Any,
    entity: str,
    loser_file: str,
    winner_file: Optional[str],
    pointers: Any,
) -> Dict[str, Any]:
    """The undo context of an old merge, from S3 versions and the merge pointer."""
    s3, bucket = storage.s3, storage.bucket
    key = f"output/{entity}/{_check_name(loser_file, 'loser_file')}"
    versions = list_key_versions(s3, bucket, key, exact=True).get(key, [])
    last, deleted_at = _last_version_before_delete(versions)
    loser_doc = read_version_json(s3, bucket, key, last["version_id"])
    loser_id = str(loser_doc.get(ENTITIES[entity]) or "")
    winner_id = pointers.lookup(entity, loser_id) if loser_id else None
    if not winner_id:
        raise UndoRefused(
            f"no merge pointer for {safe_text(loser_id, 40)}: it was not merged, or the pointer "
            "was already removed"
        )
    winner_file = _check_name(
        winner_file or find_winner_file(storage, entity, winner_id), "winner_file"
    )
    pre = _pre_merge_version(s3, bucket, entity, winner_file, deleted_at)
    return {
        "source": "versions",
        "entity": entity,
        "loser_file": loser_file,
        "loser_id": loser_id,
        "winner_file": winner_file,
        "winner_id": winner_id,
        "merged_at": deleted_at,
        "record": None,
        "loser_doc": loser_doc,
        "winner_pre": pre,
    }


def _pre_merge_version(
    s3: Any, bucket: str, entity: str, winner_file: str, deleted_at: datetime
) -> Optional[Dict[str, Any]]:
    """The winner as it was before the version that held the merge: the version before the newest
    one written at or before the loser's delete (the sync uploads the winner, then deletes).
    """
    key = f"output/{entity}/{winner_file}"
    versions = [
        v
        for v in list_key_versions(s3, bucket, key, exact=True).get(key, [])
        if not v["delete_marker"]
    ]
    before = [v for v in versions if v["last_modified"] <= deleted_at]
    if len(before) < 2:
        return None
    return read_version_json(s3, bucket, key, before[1]["version_id"])


# --- the winner -----------------------------------------------------------------------------------


def _names(doc: Dict[str, Any]) -> Set[str]:
    out = {str(doc.get(f)).strip().lower() for f in _NAME_FIELDS if doc.get(f)}
    out |= {str(a).strip().lower() for a in doc.get("aliases") or [] if a}
    return out


def _lower(values: Any) -> Set[str]:
    return {str(v).strip().lower() for v in values or [] if v}


def _identities(items: Any, ident: Callable[[Dict[str, Any]], tuple]) -> Set[tuple]:
    return {ident(m) for m in items or [] if isinstance(m, dict)}


def _strip_mentions(
    cur: Any, loser_list: Any, pre_list: Any, ident: Callable[[Dict[str, Any]], tuple]
) -> Tuple[Any, int]:
    """(``cur`` without the loser's mentions the pre-merge copy did not hold, how many)."""
    if not isinstance(cur, list):
        return cur, 0
    drop = _identities(loser_list, ident) - _identities(pre_list, ident)
    kept = [m for m in cur if not (isinstance(m, dict) and ident(m) in drop)]
    return kept, len(cur) - len(kept)


def strip_contribution(
    winner: Dict[str, Any], loser: Dict[str, Any], pre: Optional[Dict[str, Any]]
) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """``winner`` without what the loser added: its names in ``aliases`` and its event/map
    mentions, except the winner's own names and what ``pre`` (the pre-merge copy) already held.
    """
    out = copy.deepcopy(winner)
    pre = pre or {}
    drop = _names(loser) - _lower(dedup_merge.own_names(winner))
    drop -= _lower(pre.get("aliases"))
    before = list(out.get("aliases") or [])
    out["aliases"] = [a for a in before if str(a).strip().lower() not in drop]
    counts = {"aliases": len(before) - len(out["aliases"])}
    for field, ident in (
        ("event_mentions", mention_identity),
        ("map_mentions", map_mention_identity),
    ):
        out[field], counts[field] = _strip_mentions(
            out.get(field), loser.get(field), pre.get(field), ident
        )
    return out, counts


def _live_versions(s3: Any, bucket: str, key: str) -> List[Dict[str, Any]]:
    """The non-delete-marker versions of ``key``, newest first."""
    found = list_key_versions(s3, bucket, key, exact=True).get(key, [])
    return [v for v in found if not v["delete_marker"]]


def _took_other_losers(s3: Any, bucket: str, ctx: Dict[str, Any]) -> bool:
    prefix = winner_pre_prefix(ctx["entity"], ctx["winner_file"])
    own = f"{prefix}{ctx['loser_file']}"
    return any(k != own for k in keys_under(s3, bucket, prefix))


def _current_is_first_after(
    versions: List[Dict[str, Any]], merged_at: datetime
) -> bool:
    """True when the current version is the oldest one written at or after ``merged_at``."""
    after = [v for v in versions if v["last_modified"] >= merged_at]
    current = next((v for v in versions if v["is_latest"]), None)
    return bool(after and current and after[-1]["version_id"] == current["version_id"])


def winner_is_unchanged(s3: Any, bucket: str, ctx: Dict[str, Any]) -> Tuple[bool, str]:
    """(True, why) when the winner's pre-merge copy may replace it: a merge record, a pre-merge
    copy, no other loser (no other pre-merge file) and the current S3 version is the first one
    written at or after ``merged_at``."""
    if ctx["source"] != "record" or ctx["winner_pre"] is None:
        return False, "no merge record or no pre-merge copy"
    if _took_other_losers(s3, bucket, ctx):
        return False, "the winner took other losers (a restore would drop them)"
    key = f"output/{ctx['entity']}/{ctx['winner_file']}"
    if not _current_is_first_after(_live_versions(s3, bucket, key), ctx["merged_at"]):
        return False, "the winner changed after the merge's upload"
    return True, "unchanged since the merge"


# --- event references -----------------------------------------------------------------------------


def _event_id(doc: Any) -> str:
    event = doc.get("Event", doc) if isinstance(doc, dict) else {}
    return str(event.get("EventID") or "") if isinstance(event, dict) else ""


def _read_or_none(storage: Any, key: str) -> Tuple[str, Any]:
    try:
        return key, storage.read_json(key)
    except Exception:  # noqa: BLE001 - counted and alerted by the caller
        return key, None


def plan_event_repoints(
    storage: Any, ctx: Dict[str, Any], keep_events: Set[str]
) -> Dict[str, Any]:
    """Event files to repoint winner -> loser: {"edits": {key: doc}, "ambiguous": [EventID],
    "refs": n, "unreadable": n}. Only events the loser's mentions name; an event the winner still
    mentions (``keep_events``) is ambiguous and left."""
    ref_key = dedup_merge._ref_key_for(ENTITIES[ctx["entity"]])
    wanted = _event_ids(ctx["loser_doc"])
    res: Dict[str, Any] = {
        "edits": {},
        "ambiguous": sorted(wanted & keep_events),
        "refs": 0,
        "unreadable": 0,
    }
    if not ref_key or not wanted:
        return res
    wanted -= keep_events
    keys = storage.list_files(CONTENT, "*-event.json")
    with ThreadPoolExecutor(max_workers=8) as pool:
        for key, doc in pool.map(lambda k: _read_or_none(storage, k), keys):
            if doc is None:
                res["unreadable"] += 1
            elif _event_id(doc) in wanted:
                n = dedup_merge._repoint_refs(
                    doc, ctx["winner_id"], ctx["loser_id"], ref_key
                )
                if n:
                    res["edits"][key] = doc
                    res["refs"] += n
    return res


# --- pointer + exclusion (replaceable in tests) ---------------------------------------------------


class Pointers:
    """The id-aliases pointer of a merge (``src.utils.id_aliases`` has no delete API; this uses its
    table handle and key so the rule stays in that module)."""

    @staticmethod
    def lookup(entity: str, old_id: str) -> Optional[str]:
        from src.utils import id_aliases

        return id_aliases._lookup(id_aliases._table(), entity, old_id, consistent=True)

    @staticmethod
    def delete(entity: str, old_id: str, survivor_id: str) -> None:
        from src.utils import id_aliases

        table = id_aliases._table()
        if table is None:
            raise RuntimeError(
                "local pointer file (output/_id_aliases.jsonl) is append-only; remove the line "
                f"for {id_aliases._key(entity, old_id)} by hand"
            )
        table.delete_item(
            Key={"alias_key": id_aliases._key(entity, old_id)},
            ConditionExpression="survivor_id = :s",
            ExpressionAttributeValues={":s": survivor_id},
        )


def record_exclusion(
    entity: str,
    loser_file: str,
    winner_file: str,
    loser_name: str,
    winner_name: str,
) -> bool:
    """Store the pair so dedup does not merge it again (files and names); True when the file pair
    reads back."""
    from src.dedup.exclusions import get_exclusion_store

    store = get_exclusion_store(entity)
    store.add(loser_file, winner_file)
    if loser_name and winner_name:
        store.add_by_name(loser_name, winner_name)
    return tuple(sorted((loser_file, winner_file))) in store.load()


# --- the undo -------------------------------------------------------------------------------------


def _step(report: Dict[str, Any], name: str, status: str, **detail: Any) -> None:
    report["steps"].append({"step": name, "status": status, **detail})
    if status == "failed":
        report["ok"] = False


def _fail(
    report: Dict[str, Any], name: str, reason: str, note: str, **detail: Any
) -> None:
    _step(report, name, "failed", reason=reason, **detail)
    observe_error(
        SCOPE,
        f"{name}_failed",
        reason=reason,
        entity=report["entity"],
        loser=safe_text(report["loser_file"]),
        note=note,
    )


def step_loser(
    storage: Any, ctx: Dict[str, Any], apply: bool, report: Dict[str, Any]
) -> bool:
    """Step a. False when the undo must stop."""
    key = f"output/{ctx['entity']}/{ctx['loser_file']}"
    live = get_json(storage.s3, storage.bucket, key)
    pk = ENTITIES[ctx["entity"]]
    if live is not None:
        if isinstance(live, dict) and live.get(pk) == ctx["loser_id"]:
            _step(report, "loser", "done", detail="already restored (resumed run)")
            return True
        _fail(
            report,
            "loser",
            "live_record_exists",
            f"{key} holds a different record: move it away or choose the right --loser-file",
        )
        return False
    if not apply:
        _step(report, "loser", "planned", key=key)
        return True
    if not put_verified(storage, key, copy.deepcopy(ctx["loser_doc"]), SCOPE):
        _fail(
            report,
            "loser",
            "write_refused",
            "the schema guard refused the loser record (see the log line above); nothing else "
            "was changed: fix the record or the schema, then re-run",
        )
        return False
    _step(report, "loser", "done", key=key)
    return True


def step_winner(
    storage: Any, ctx: Dict[str, Any], apply: bool, report: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Step b. The winner as it will be after the undo, or None when it failed."""
    key = f"output/{ctx['entity']}/{ctx['winner_file']}"
    current = get_json(storage.s3, storage.bucket, key)
    if (
        not isinstance(current, dict)
        or current.get(ENTITIES[ctx["entity"]]) != ctx["winner_id"]
    ):
        _fail(
            report,
            "winner",
            "winner_missing",
            f"{key} is absent or no longer has id {safe_text(ctx['winner_id'], 40)} (merged "
            "further?): undo that merge first",
        )
        return None
    restore, why = winner_is_unchanged(storage.s3, storage.bucket, ctx)
    if restore:
        new, counts = copy.deepcopy(ctx["winner_pre"]), {}
    else:
        new, counts = strip_contribution(current, ctx["loser_doc"], ctx["winner_pre"])
    mode = "restore_pre_merge" if restore else "strip_contribution"
    if new == current:
        _step(
            report,
            "winner",
            "done",
            mode=mode,
            detail="nothing to remove (resumed run)",
        )
        return new
    if apply and not put_verified(storage, key, new, SCOPE):
        _fail(
            report,
            "winner",
            "write_refused",
            "the winner could not be written (see the log line above); the loser is restored "
            "already: fix the cause and re-run",
        )
        return None
    _step(
        report,
        "winner",
        "done" if apply else "planned",
        mode=mode,
        why=why,
        removed=counts,
    )
    return new


def _event_ids(doc: Dict[str, Any]) -> Set[str]:
    return {
        str(m.get("EventID"))
        for m in doc.get("event_mentions") or []
        if isinstance(m, dict) and m.get("EventID")
    }


def step_events(
    storage: Any,
    ctx: Dict[str, Any],
    winner: Dict[str, Any],
    apply: bool,
    report: Dict[str, Any],
) -> None:
    """Step c."""
    plan = plan_event_repoints(storage, ctx, _event_ids(winner))
    failed = 0
    for key, doc in plan["edits"].items() if apply else []:
        failed += not put_verified(storage, key, doc, SCOPE)
    detail = {
        "files": len(plan["edits"]),
        "refs": plan["refs"],
        "ambiguous_events": plan["ambiguous"],
        "unreadable": plan["unreadable"],
    }
    if failed or plan["unreadable"]:
        _fail(
            report,
            "events",
            "incomplete",
            f"{failed} event file(s) not written and {plan['unreadable']} unreadable: refs may "
            "still name the winner; fix the cause and re-run (idempotent)",
            **detail,
        )
        return
    _step(report, "events", "done" if apply else "planned", **detail)


def step_pointer(
    ctx: Dict[str, Any], pointers: Any, apply: bool, report: Dict[str, Any]
) -> None:
    """Step d."""
    try:
        target = pointers.lookup(ctx["entity"], ctx["loser_id"])
        if target is None:
            _step(report, "pointer", "done", detail="no pointer (already removed)")
        elif target != ctx["winner_id"]:
            _fail(
                report,
                "pointer",
                "points_elsewhere",
                f"the pointer leads to {safe_text(target, 40)}, not the winner: inspect the "
                "id-aliases item by hand",
            )
        elif apply:
            pointers.delete(ctx["entity"], ctx["loser_id"], ctx["winner_id"])
            _step(report, "pointer", "done")
        else:
            _step(report, "pointer", "planned")
    except Exception as exc:  # noqa: BLE001 - reported; the other steps stand
        _fail(
            report,
            "pointer",
            type(exc).__name__,
            "the merge pointer could not be read/deleted: check DynamoDB access to the "
            "id-aliases table, then re-run",
        )


def step_exclusion(
    ctx: Dict[str, Any],
    winner: Dict[str, Any],
    exclude: Callable[..., bool],
    apply: bool,
    report: Dict[str, Any],
) -> None:
    """Step e."""
    if not apply:
        _step(report, "exclusion", "planned")
        return
    names = [
        next((str(d.get(f)) for f in _NAME_FIELDS if d.get(f)), "")
        for d in (ctx["loser_doc"], winner)
    ]
    try:
        ok = exclude(ctx["entity"], ctx["loser_file"], ctx["winner_file"], *names)
    except Exception as exc:  # noqa: BLE001
        _fail(
            report,
            "exclusion",
            type(exc).__name__,
            "the exclusion could not be stored: check access to the cache/exclusions table",
        )
        return
    if ok:
        _step(report, "exclusion", "done")
    else:
        _fail(
            report,
            "exclusion",
            "not_read_back",
            "the exclusion did not read back (aws.enabled off, or a write error): add the pair "
            "in the Dedup Review UI, or the next dedup run merges it again",
        )


def _index_key(doc: Dict[str, Any]) -> str:
    """The name-index key the merge set for the loser (``merge.update_index``: its ``name``)."""
    name = next((str(doc[f]) for f in _NAME_FIELDS if doc.get(f)), "")
    return name.lower().strip()


def step_index(
    storage: Any, ctx: Dict[str, Any], apply: bool, report: Dict[str, Any]
) -> None:
    """Step f: the loser's name in output/<entity>/index.json points at the loser's file again.
    Only an entry that still names the winner's file is changed (idempotent; anything else is a
    later writer's)."""
    name = _index_key(ctx["loser_doc"])
    key = f"output/{ctx['entity']}/index.json"
    try:
        index = get_json(storage.s3, storage.bucket, key) if name else None
    except (ValueError, OSError) as exc:
        _fail(
            report,
            "index",
            type(exc).__name__,
            f"{key} is unreadable: restore it from its last S3 version, then re-run",
        )
        return
    if not isinstance(index, dict) or index.get(name) != ctx["winner_file"]:
        _step(
            report,
            "index",
            "done" if apply else "planned",
            detail="no entry names the winner (nothing to reset)",
        )
        return
    if not apply:
        _step(report, "index", "planned", entry=name, to=ctx["loser_file"])
        return
    fresh = dict(index)
    fresh[name] = ctx["loser_file"]
    if not put_verified(storage, key, fresh, SCOPE):
        _fail(
            report,
            "index",
            "write_refused",
            f"{key} could not be written (see the log line above): the loser's name still "
            "resolves to the winner; fix the cause and re-run (idempotent)",
        )
        return
    _step(report, "index", "done", entry=name)


def step_mark_undone(
    storage: Any, ctx: Dict[str, Any], apply: bool, report: Dict[str, Any]
) -> None:
    """Step g: after a fully successful --apply, ``undone_at`` goes into the merge record so a
    later lookup does not use it. No record (an old merge): nothing to mark."""
    record = ctx.get("record")
    if not apply or not report["ok"] or not isinstance(record, dict):
        return
    key = str(backup_keys(ctx["entity"], ctx["loser_file"])["record"])
    marked = dict(record, undone_at=datetime.now(timezone.utc).isoformat())
    # raw put: the entity write guard resolves dedup/backups/<entity>/*.json as an entity record
    # and would refuse this metadata sidecar
    try:
        storage.s3.put_object(
            Bucket=storage.bucket,
            Key=key,
            Body=json.dumps(marked, indent=2, ensure_ascii=False).encode("utf-8"),
        )
        stored = get_json(storage.s3, storage.bucket, key) == marked
    except Exception as exc:  # noqa: BLE001 - reported by the failed step below
        logger.warning("mark_undone: %s", type(exc).__name__)
        stored = False
    if stored:
        _step(report, "mark_undone", "done", key=key)
    else:
        _fail(
            report,
            "mark_undone",
            "write_refused",
            f'the undo is complete but {key} could not be marked: add "undone_at" to it by '
            "hand, or a later undo lookup may use the stale record",
        )


def load_context(
    storage: Any,
    entity: str,
    loser_file: Optional[str],
    loser_id: Optional[str],
    winner_file: Optional[str],
    pointers: Any,
) -> Dict[str, Any]:
    """The undo context: from the merge record when there is one, else from S3 versions."""
    s3, bucket = storage.s3, storage.bucket
    if loser_file:
        key = str(backup_keys(entity, _check_name(loser_file, "loser_file"))["record"])
        rec = get_json(s3, bucket, key)
    else:
        _, rec = find_record_by_loser_id(s3, bucket, entity, str(loser_id))
    if isinstance(rec, dict):
        return context_from_record(s3, bucket, entity, rec)
    return context_without_record(
        storage, entity, str(loser_file), winner_file, pointers
    )


def new_report(ctx: Dict[str, Any], entity: str, apply: bool) -> Dict[str, Any]:
    return {
        "ok": True,
        "applied": apply,
        "entity": entity,
        "loser_file": ctx["loser_file"],
        "loser_id": ctx["loser_id"],
        "winner_file": ctx["winner_file"],
        "winner_id": ctx["winner_id"],
        "source": ctx["source"],
        "merged_at": ctx["merged_at"].isoformat(),
        "steps": [],
    }


def undo(
    storage: Any,
    entity: str,
    *,
    loser_file: Optional[str] = None,
    loser_id: Optional[str] = None,
    winner_file: Optional[str] = None,
    apply: bool = False,
    safety: Optional[Callable[[], None]] = None,
    pointers: Any = Pointers,
    exclude: Callable[..., bool] = record_exclusion,
) -> Dict[str, Any]:
    """Undo one merge; the report (``ok`` False when a step failed). UndoRefused / SystemExit when
    it cannot start."""
    if entity not in ENTITIES:
        raise UndoRefused(f"--entity must be one of {', '.join(sorted(ENTITIES))}")
    if not (loser_file or loser_id):
        raise UndoRefused("give --loser-file or --loser-id")
    if apply and safety:
        safety()
    ctx = load_context(storage, entity, loser_file, loser_id, winner_file, pointers)
    report = new_report(ctx, entity, apply)
    if not step_loser(storage, ctx, apply, report):
        return report
    winner = step_winner(storage, ctx, apply, report)
    if winner is not None:
        step_events(storage, ctx, winner, apply, report)
        step_pointer(ctx, pointers, apply, report)
        step_exclusion(ctx, winner, exclude, apply, report)
        step_index(storage, ctx, apply, report)
        step_mark_undone(storage, ctx, apply, report)
    if apply and safety:
        safety()  # a task that started meanwhile is said before the report claims success
    return report


def _say(report: Dict[str, Any], report_path: str) -> None:
    for s in report["steps"]:
        logger.info(
            "%s: %s %s",
            s["step"],
            s["status"],
            {k: v for k, v in s.items() if k not in ("step", "status")},
        )
    observe_info(
        "undo_merge",
        "applied" if report["applied"] else "planned",
        entity=report["entity"],
        loser=safe_text(report["loser_file"]),
        winner=safe_text(report["winner_file"]),
        source=report["source"],
        failed=sum(1 for s in report["steps"] if s["status"] == "failed"),
        report=report_path,
        note="" if report["applied"] else "dry run; --apply to write",
    )


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--entity", required=True, choices=sorted(ENTITIES))
    ap.add_argument("--loser-id", help="the merged-away record's id")
    ap.add_argument("--loser-file", help="the merged-away record's file name")
    ap.add_argument(
        "--winner-file", help="the winner's file (only for a merge without record)"
    )
    add_common_args(ap, "tmp/undo_merge_report.json")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not (args.loser_id or args.loser_file):
        ap.error("give --loser-file or --loser-id")
    if args.local:
        ap.error("--local is not supported: the undo reads S3 versions")
    storage, safety = aws_context(args.env, args.region)
    report: Dict[str, Any] = {
        "ok": False,
        "applied": args.apply,
        "error": "did not finish",
    }
    try:
        report = undo(
            storage,
            args.entity,
            loser_file=args.loser_file,
            loser_id=args.loser_id,
            winner_file=args.winner_file,
            apply=args.apply,
            safety=safety,
        )
    except UndoRefused as exc:
        report["error"] = str(exc)
        observe_error(
            SCOPE,
            "refused",
            entity=args.entity,
            reason=safe_text(exc),
            note="nothing was written; fix the arguments or the cause named above",
        )
        write_report(args.report, report)
        return 1
    except BaseException as exc:
        report["error"] = type(exc).__name__
        if not isinstance(exc, SystemExit):
            observe_error(
                SCOPE,
                "run_failed",
                reason=type(exc).__name__,
                note="the undo stopped midway; see the traceback and re-run (each step "
                "is idempotent)",
            )
        raise
    finally:
        write_report(args.report, report)
    _say(report, args.report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

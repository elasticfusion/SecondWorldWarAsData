#!/usr/bin/env python3
"""Repair duplicate date records left by the two old date-key schemes, on S3.

Phase 2 and the per-sub-event extractor keyed ``dates/index.json`` differently
("summer-1942" vs "1942-summer", autumn vs fall, range end in neither), so the same date got two
DateIDs. This finds DateIDs whose key under the ONE current key function
(``src.extraction.dates._normalize_date_key``) is equal and merges each group into one survivor.
The records that matter are the corpus-wide ones on S3 (owner 2026-12-05): ``output/dates/*.json``,
the events under ``output/content/<book>/**/*-event.json`` and the entity records that carry a
DateID / DateMentionID (``ENTITY_DIRS``).

DRY-RUN by default: reads only, reports the duplicate groups, the index keys that would change and
the references that would be repointed (events per book, entity files per directory).
``--apply`` writes. It is refused (exit message, nothing written) while any pipeline task runs in
the env's ECS cluster, or when the bucket is not versioned (``schema_upgrade._refuse_unsafe``: the
same rule): every overwritten or deleted record then stays recoverable as its previous S3 version.
Pipeline tasks are the only writers, so the record locks (``reclock#``) are not needed while none
runs. Every write goes through ``S3Storage.write_json`` (the central schema write guard) and is
read back; a record the guard refused counts as a failure.

Per group: survivor = the LOWEST DateID (ULIDs sort by creation time; deterministic). Mentions of
the duplicates are appended to the survivor (an identical mention - same Sub_eventID +
original_text - is dropped and its mention id redirected). The old DateID is stored as a merge
pointer (``dedup.merge.store_merge_pointer`` -> ``src.utils.id_aliases``, source ``repair_dates``)
BEFORE any duplicate is deleted. Every reference to an old DateID / DateMentionID is
then repointed in ONE pass over the events and the entity records, and the duplicate files are
deleted (and the book manifests moved to the survivor) ONLY when that pass had no failure; with a
failure the duplicates stay and the run exits 1 (re-running is safe: it is idempotent).

``dates/index.json`` is ALWAYS rebuilt with the new keys on ``--apply``, even with no duplicate
groups: the old keys (no range end; "...-fall") would otherwise match the wrong record or never be
hit again.

DEPLOY ORDER: stop the pipeline, run this (dry run, then ``--apply``) BEFORE the first Phase 2/3
run with the new key code. Otherwise the new code looks up new keys in an old index, misses, and
creates NEW duplicates.

Usage (needs AWS credentials for the env: S3 read/write, ECS list/describe, DynamoDB on the
id-aliases and cache tables, and ``S3_BUCKET``; the bucket must be ``<env>-wwii-data-pipeline``):
    AWS_PROFILE=wwii S3_BUCKET=dev-wwii-data-pipeline \\
        python3 scripts/repair_date_duplicates.py [--env dev] [--apply] [--report PATH]
    python3 scripts/repair_date_duplicates.py --local DIR   # DIR holds output/ (no AWS; tests)
"""

from __future__ import annotations

import argparse
import importlib
import logging
import os
import re
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.dedup import merge as dedup_merge  # noqa: E402
from src.extraction.dates import (  # noqa: E402
    _build_normalized_datetime,
    _normalize_date_key,
    _stamp_resolved_interval,
)
from src.schemas.entity_registry import ENTITY_REGISTRY  # noqa: E402
from src.utils.entity_records import is_record_file  # noqa: E402
from src.utils.observe import observe, observe_error, observe_warn_counted  # noqa: E402

logger = logging.getLogger("repair_date_duplicates")

SCOPE = "repair_dates"
DATES = "output/dates"
INDEX_KEY = f"{DATES}/index.json"
CONTENT = "output/content"
DATES_SUB = "dates"
# Date references the schemas cannot show: casualties.date and logistics.temporal are opaque
# objects there (src/extraction/casualties.py, logistics.py write DateID / DateID_start / _end).
_OPAQUE_REFS = {"casualties": ("DateID",), "logistics": ("DateID_start", "DateID_end")}
# Directories outside the registry whose records carry a date reference (same schema as maps).
_EXTRA_DIRS = ("external_maps",)
# History / merge-trail fields: they legitimately NAME old ids, so they are never rewritten and
# the post-repoint sweep ignores them.
PROTECTED_KEYS = frozenset(
    {"merged_from", "aliases", "history", "merge_history", "quality_flags"}
)
POINTER_SOURCE = "repair_dates"

Entry = Dict[
    str, str
]  # one date file: {"name", "id", "key"} (no body: memory stays bounded)


# --- pure helpers (shared by dry run and apply) ----------------------------------------------------
def record_key(d: Dict[str, Any]) -> str:
    return _normalize_date_key(
        d["date_start"], d.get("time_start"), d.get("date_end"), d.get("time_end")
    )


def _mention_key(m: Dict[str, Any]) -> Tuple[str, str]:
    return (
        str(m.get("Sub_eventID", m.get("Sub-eventID", ""))),
        str(m.get("original_text", "")),
    )


def _mention_id(m: Dict[str, Any]) -> str:
    return str(m.get("DateMentionID") or m.get("MentionID") or "")


def merge_into_survivor(
    survivor: Dict[str, Any], dups: List[Dict[str, Any]]
) -> Dict[str, str]:
    """Fold the duplicates' mentions into ``survivor`` (in place). Returns {dropped mention id:
    surviving mention id} for identical mentions that were deduplicated. Also fills the resolved
    interval / normalized_datetime the survivor lacks (an old Phase 2 record)."""
    mentions = survivor.setdefault("event_mentions", [])
    kept = {_mention_key(m): _mention_id(m) for m in mentions}
    redirect: Dict[str, str] = {}
    from src.utils.entity_records import merge_map_mentions

    for dup in dups:
        for m in dup.get("event_mentions", []) or []:
            _fold_mention(m, mentions, kept, redirect)
        merge_map_mentions(survivor, dup)  # the map links of a duplicate are kept too
    if not survivor.get("resolved_earliest"):
        _stamp_resolved_interval(survivor)
    if not survivor.get("normalized_datetime"):
        survivor["normalized_datetime"] = _build_normalized_datetime(survivor)
    return redirect


def _fold_mention(
    m: Dict[str, Any],
    mentions: List[Dict[str, Any]],
    kept: Dict[Tuple[str, str], str],
    redirect: Dict[str, str],
) -> None:
    """Append ``m`` unless an identical mention is kept (then redirect its id to the kept one)."""
    k = _mention_key(m)
    if k not in kept:
        mentions.append(m)
        kept[k] = _mention_id(m)
    elif _mention_id(m) and kept[k] and _mention_id(m) != kept[k]:
        redirect[_mention_id(m)] = kept[k]


def _remap_sub_event_dates(doc: Any, ids: Dict[str, str]) -> int:
    """Repoint ``Sub-events[].dates`` entries through ``ids`` in place; the count."""
    event = doc.get("Event", doc) if isinstance(doc, dict) else {}
    subs = event.get("Sub-events", []) if isinstance(event, dict) else []
    n = 0
    for se in subs if isinstance(subs, list) else []:
        refs = se.get("dates") if isinstance(se, dict) else None
        for i, v in enumerate(refs if isinstance(refs, list) else []):
            if v in ids:
                refs[i] = ids[v]
                n += 1
    return n


def _schema_date_keys(node: Any) -> set:
    """Property names holding a date reference anywhere in a JSON schema (any name containing
    ``DateID`` or ``DateMentionID``: DateID, DateIDs, DateID_start, DateMentionID, ...).
    """
    found: set = set()
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            found |= {k for k in props if "DateID" in k or "DateMentionID" in k}
        for v in node.values():
            found |= _schema_date_keys(v)
    elif isinstance(node, list):
        for v in node:
            found |= _schema_date_keys(v)
    return found


@lru_cache(maxsize=1)
def date_ref_scan() -> Tuple[Tuple[str, ...], FrozenSet[str]]:
    """(entity directories under output/, date-reference key names), DERIVED from the entity
    registry schemas (each ``*_output.py``) plus the opaque-object entries above, so a new schema
    property named ``...DateID...`` is covered without editing this script."""
    dirs = set(_OPAQUE_REFS) | set(_EXTRA_DIRS)
    keys = {k for ks in _OPAQUE_REFS.values() for k in ks}
    for spec in ENTITY_REGISTRY:
        m = re.fullmatch(r"output/([^/*]+)/\*\.json", spec.output_glob)
        if not m:
            continue
        mod_name, attr = spec.schema_import.split(":")
        found = _schema_date_keys(getattr(importlib.import_module(mod_name), attr))
        if found:
            dirs.add(m.group(1))
            keys |= found
    dirs.add(DATES_SUB)
    return tuple(sorted(dirs)), frozenset(keys)


def _remap_ref(container: Dict[str, Any], key: str, ids: Dict[str, str]) -> int:
    """Repoint one known date-reference key (a scalar id or a list of ids) in place; the count."""
    v = container[key]
    if isinstance(v, str):
        if v in ids:
            container[key] = ids[v]
            return 1
        return 0
    n = 0
    for i, x in enumerate(v if isinstance(v, list) else []):
        if isinstance(x, str) and x in ids:
            v[i] = ids[x]
            n += 1
    return n


def _remap_id_fields(obj: Any, ids: Dict[str, str]) -> int:
    """Repoint the known date-reference keys (``date_ref_scan``, scalars and lists) anywhere in
    ``obj`` through ``ids`` in place; the number of references changed. Other lists
    (merged_from, aliases, quality_flags, ...) are never rewritten."""
    keys = date_ref_scan()[1]
    n = 0
    if isinstance(obj, dict):
        for k in list(obj):
            if k in PROTECTED_KEYS:
                continue
            if k in keys:
                n += _remap_ref(obj, k, ids)
            if isinstance(obj[k], (dict, list)):
                n += _remap_id_fields(obj[k], ids)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                n += _remap_id_fields(v, ids)
    return n


def _count_old_refs(obj: Any, old: Dict[str, str]) -> int:
    """Strings equal to an old id anywhere in ``obj`` outside the protected history fields."""
    if isinstance(obj, str):
        return int(obj in old)
    if isinstance(obj, dict):
        return sum(
            _count_old_refs(v, old) for k, v in obj.items() if k not in PROTECTED_KEYS
        )
    if isinstance(obj, list):
        return sum(_count_old_refs(v, old) for v in obj)
    return 0


def _remap_record(doc: Any, ids: Dict[str, str], sub: str) -> int:
    """Repoint one entity record. A date record is only scanned for ``map_mentions`` (its own
    DateID / mentions are its identity); a duplicate about to be deleted is skipped."""
    if not isinstance(doc, dict):
        return 0
    if sub == DATES_SUB:
        if doc.get("DateID") in ids:
            return 0
        return _remap_id_fields({"map_mentions": doc.get("map_mentions")}, ids)
    return _remap_id_fields(doc, ids)


def _old_refs_in_record(doc: Any, ids: Dict[str, str], sub: str) -> int:
    if sub == DATES_SUB and isinstance(doc, dict) and doc.get("DateID") in ids:
        return 0  # a duplicate, deleted next
    return _count_old_refs(doc, ids)


# --- S3 reads ------------------------------------------------------------------------------------
def scan_dates(storage: Any) -> Tuple[List[Entry], List[str]]:
    """(light entry per readable date file, names of unreadable ones). Reads one file at a time
    and keeps only name / DateID / current key, so memory does not grow with the record bodies.
    An unreadable file is alerted (it is in no group, so it could stay a duplicate)."""
    entries: List[Entry] = []
    bad: List[str] = []
    for key in storage.list_files(DATES, "*.json"):
        name = key.rsplit("/", 1)[-1]
        if not is_record_file(Path(name)):
            continue
        try:
            d = storage.read_json(key)
            if isinstance(d, dict) and d.get("DateID") and d.get("date_start"):
                entries.append(
                    {"name": name, "id": str(d["DateID"]), "key": record_key(d)}
                )
        except Exception as exc:  # noqa: BLE001 - alerted, listed, blocks --apply
            bad.append(name)
            observe_error(
                SCOPE,
                "unreadable_date_file",
                note="this date file is in no duplicate group and --apply is refused until it is "
                "restored (previous S3 version) or deleted; then re-run",
                file=name,
                reason=type(exc).__name__,
            )
    return entries, bad


def find_groups(entries: List[Entry]) -> List[List[Entry]]:
    """Groups (size >= 2) of entries with the same current key; each sorted lowest DateID first
    (index 0 is the survivor)."""
    groups: Dict[str, List[Entry]] = defaultdict(list)
    for e in entries:
        groups[e["key"]].append(e)
    return [
        sorted(g, key=lambda e: e["id"])
        for _, g in sorted(groups.items())
        if len(g) > 1
    ]


def build_index(entries: List[Entry]) -> Dict[str, str]:
    """Current key -> file name; the lowest DateID wins a key (the survivor rule of find_groups, so
    a group whose survivor write failed still indexes its survivor, never a duplicate).
    """
    index: Dict[str, str] = {}
    for e in sorted(entries, key=lambda e: e["id"]):
        index.setdefault(e["key"], e["name"])
    return index


def _read_index(storage: Any) -> Dict[str, str]:
    try:
        old = storage.read_json(INDEX_KEY)
    except (
        Exception
    ):  # noqa: BLE001 - no / unreadable index: every new key counts as changing
        return {}
    return old if isinstance(old, dict) else {}


def index_keys_changing(old: Dict[str, str], new: Dict[str, str]) -> int:
    """Keys added, removed or pointing at another file."""
    return len(set(old) ^ set(new)) + sum(
        1 for k in set(old) & set(new) if old[k] != new[k]
    )


def plan_group(
    storage: Any, group: List[Entry]
) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Merge one group in memory: (plan, merged survivor record), or None when a member of the
    group cannot be read (alerted; the group is retried next run). The plan holds ids only
    {key, survivor (entry), merged (dup entries), redirect (dropped -> kept mention ids)}: the
    record is handed to the caller, who writes it and lets it go (memory stays bounded).
    """
    try:
        docs = [storage.read_json(f"{DATES}/{e['name']}") for e in group]
    except Exception as exc:  # noqa: BLE001 - alerted, group skipped
        observe_error(
            SCOPE,
            "group_unreadable",
            note="a member of this duplicate group could not be read, so it is not merged; check "
            "S3 read access and re-run",
            key=group[0]["key"],
            reason=type(exc).__name__,
        )
        return None
    redirect = merge_into_survivor(docs[0], docs[1:])
    plan = {
        "key": group[0]["key"],
        "survivor": group[0],
        "merged": group[1:],
        "redirect": redirect,
    }
    return plan, docs[0]


# --- writes --------------------------------------------------------------------------------------
def put_verified(storage: Any, key: str, doc: Dict[str, Any]) -> bool:
    """A guarded write read back (``scripts._s3_repair.put_verified``); False keeps the duplicates."""
    from scripts._s3_repair import put_verified as _put

    return _put(storage, key, doc, SCOPE)


def stage_group(
    storage: Any, plan: Dict[str, Any], doc: Dict[str, Any], ids: Dict[str, str]
) -> int:
    """Write the merged survivor ``doc``, then store a merge pointer per duplicate and add its old->new
    ids (DateIDs + redirected mention ids) to ``ids``. Returns the number of duplicates that may
    be deleted after the repoint pass (0 when the survivor write failed)."""
    surv = plan["survivor"]
    if not put_verified(storage, f"{DATES}/{surv['name']}", doc):
        plan["ready"] = []
        return 0
    ready = []
    for dup in plan["merged"]:
        # pointer BEFORE any delete: a failed pointer keeps the duplicate (said by id_aliases)
        if dedup_merge.store_merge_pointer(
            "dates", dup["id"], surv["id"], POINTER_SOURCE
        ):
            ids[dup["id"]] = surv["id"]
            ready.append(dup)
    ids.update(plan["redirect"])
    plan["ready"] = ready
    return len(ready)


def _record_keys(storage: Any, subs: Tuple[str, ...]) -> Iterator[Tuple[str, str]]:
    """(directory, key) of every record file under ``output/<sub>`` for each ``sub``."""
    for sub in subs:
        for key in storage.list_files(f"output/{sub}", "*.json"):
            if is_record_file(Path(key)):
                yield sub, key


def repoint_all(storage: Any, ids: Dict[str, str], apply: bool) -> Dict[str, Any]:
    """ONE pass over the events and the entity records (the directories derived from the schemas,
    ``date_ref_scan``): every old->new id in ``ids`` repointed (``apply``) or counted (dry run).
    {"events": {book: {"files", "refs"}}, "entities": {dir: files}, "failed": n}. Each record is
    read once and rewritten only when it changed.
    """
    out: Dict[str, Any] = {"events": {}, "entities": {}, "failed": 0}
    if not ids:
        return out
    for key in storage.list_files(CONTENT, "*-event.json"):
        n = _repoint_one(
            storage, key, lambda d: _remap_sub_event_dates(d, ids), apply, out
        )
        if n:
            book = key.split("/")[2] if key.count("/") >= 3 else "?"
            b = out["events"].setdefault(book, {"files": 0, "refs": 0})
            b["files"] += 1
            b["refs"] += n
    for sub, key in _record_keys(storage, date_ref_scan()[0]):
        n = _repoint_one(
            storage, key, lambda d, sub=sub: _remap_record(d, ids, sub), apply, out
        )
        if n:
            out["entities"][sub] = out["entities"].get(sub, 0) + 1
    return out


def sweep_old_refs(storage: Any, ids: Dict[str, str]) -> Dict[str, Any]:
    """After the repoint: every record (events + the same directories) still naming an old id
    outside the history fields. {"files": n, "refs": n, "examples": [keys], "unreadable": n}.
    Anything left means a reference kind the repoint missed, so the duplicates must stay.
    """
    out: Dict[str, Any] = {"files": 0, "refs": 0, "examples": [], "unreadable": 0}
    ids = {
        old: new for old, new in ids.items() if old != new
    }  # same-id files: nothing to sweep
    targets = [("", k) for k in storage.list_files(CONTENT, "*-event.json")]
    targets += list(_record_keys(storage, date_ref_scan()[0]))
    for sub, key in targets:
        try:
            n = _old_refs_in_record(storage.read_json(key), ids, sub)
        except (
            Exception
        ) as exc:  # noqa: BLE001 - counted: refs in it cannot be ruled out
            out["unreadable"] += 1
            observe_warn_counted(
                SCOPE,
                "sweep_read_failed",
                key=(type(exc).__name__,),
                note="this record could not be checked for leftover references, so the "
                "duplicates are NOT deleted; fix the record and re-run",
                record=key[:200],
                reason=type(exc).__name__,
            )
            continue
        if n:
            out["files"] += 1
            out["refs"] += n
            if len(out["examples"]) < 20:
                out["examples"].append(key)
    return out


def _repoint_one(
    storage: Any,
    key: str,
    fn: Callable[[Any], int],
    apply: bool,
    out: Dict[str, Any],
) -> int:
    """``fn(doc)`` (a change count) on one record; written back when ``apply``. Returns the count
    (0 when unchanged or when the record could not be read / written: counted in ``out``).
    """
    try:
        doc = storage.read_json(key)
    except Exception as exc:  # noqa: BLE001 - counted: refs in it may dangle
        out["failed"] += 1
        observe_warn_counted(
            SCOPE,
            "repoint_read_failed",
            key=(type(exc).__name__,),
            note="refs in this record cannot be checked, so the duplicates are NOT deleted; "
            "fix the record (previous S3 version) and re-run",
            record=key[:200],
            reason=type(exc).__name__,
        )
        return 0
    n = fn(doc)
    if n and apply and not put_verified(storage, key, doc):
        out["failed"] += 1
        return 0
    return n


def delete_duplicates(
    storage: Any, plans: List[Dict[str, Any]], manifest: Any
) -> Dict[str, Any]:
    """Delete the duplicate files whose pointer is stored (each stays recoverable as its previous
    S3 version) and move the book manifests to the survivor. Each delete / the manifest move is
    guarded on its own: a failure is counted, alerted and listed, and the rest still run.
    {"removed": n, "failed": [names not deleted], "manifest_failed": bool, "deleted": [names]}.
    """
    moves: Dict[str, str] = {}
    failed: List[str] = []
    for p in plans:
        for dup in p.get("ready", []):
            try:
                storage.delete(f"{DATES}/{dup['name']}")
            except (
                Exception
            ) as exc:  # noqa: BLE001 - counted, listed; the rest continue
                failed.append(dup["name"])
                observe_warn_counted(
                    SCOPE,
                    "delete_failed",
                    key=(type(exc).__name__,),
                    note="a merged duplicate date file was not deleted (its references already "
                    "point at the survivor); check S3 delete access and re-run (idempotent)",
                    record=dup["name"],
                    reason=type(exc).__name__,
                )
                continue
            moves[dup["name"]] = p["survivor"]["name"]
    manifest_failed = False
    if moves and manifest is not None:
        try:
            manifest.repoint("dates", moves)
        except (
            Exception
        ) as exc:  # noqa: BLE001 - alerted: a book's scoped Phase 3 misses files
            manifest_failed = True
            observe_error(
                SCOPE,
                "manifest_repoint_failed",
                note="the book manifests still name the deleted duplicate date files, so a "
                "book-scoped Phase 3 would miss those dates: check DynamoDB access to the cache "
                "table, then run the Phase 2 dedup step for the books or re-run this repair",
                reason=type(exc).__name__,
                moves=len(moves),
            )
    return {
        "removed": len(moves),
        "failed": failed,
        "manifest_failed": manifest_failed,
        "deleted": sorted(moves),
    }


# --- orchestration -------------------------------------------------------------------------------
def repair(
    storage: Any,
    apply: bool = False,
    safety: Optional[Callable[[], None]] = None,
    manifest: Any = None,
) -> Dict[str, Any]:
    """Plan (and with ``apply`` perform) the repair. ``safety`` raises when it is unsafe to write
    (a running task, an unversioned bucket); it runs before reading and again before the first
    write. Returns the summary (``ok`` False: something is left, the exit code is 1)."""
    if apply and safety:
        safety()  # BEFORE reading: a task finishing mid-scan would make the plan stale
    entries, bad = scan_dates(storage)
    if apply and bad:
        observe_error(
            SCOPE,
            "apply_refused",
            note=f"{len(bad)} date file(s) are unreadable (see unreadable_date_file): restore "
            "or delete them, then re-run --apply",
        )
        summary = _summary(storage, entries, bad, [], True)
        summary["ok"] = False
        return summary
    if apply and safety:
        safety()  # a task may have started during the scan
    ids: Dict[str, str] = {}
    plans = _plan_all(storage, entries, ids, apply)
    summary = _summary(storage, entries, bad, plans, apply)
    if apply:
        _apply(storage, plans, entries, ids, summary, manifest)
    else:
        summary["repoint"] = repoint_all(storage, _planned_ids(plans), apply=False)
    observe(SCOPE, "applied" if apply else "planned", **_flat(summary))
    return summary


def _plan_all(
    storage: Any, entries: List[Entry], ids: Dict[str, str], apply: bool
) -> List[Dict[str, Any]]:
    """Plan every group; with ``apply`` each survivor is written as soon as it is merged (its
    record is then dropped: only ids stay in memory) and its old->new ids go into ``ids``.
    """
    plans: List[Dict[str, Any]] = []
    for g in find_groups(entries):
        planned = plan_group(storage, g)
        if planned is None:
            continue
        plan, doc = planned
        if apply:
            stage_group(storage, plan, doc, ids)
        plans.append(plan)
    return plans


def _planned_ids(plans: List[Dict[str, Any]]) -> Dict[str, str]:
    ids: Dict[str, str] = {}
    for p in plans:
        ids.update({d["id"]: p["survivor"]["id"] for d in p["merged"]})
        ids.update(p["redirect"])
    return ids


def _summary(
    storage: Any, entries: List[Entry], bad: List[str], plans: List[Dict], apply: bool
) -> Dict[str, Any]:
    new_index = build_index(entries)
    return {
        "applied": apply,
        "ok": True,
        "dates": len(entries),
        "unreadable": bad,
        "groups": len(plans),
        "duplicates": sum(len(p["merged"]) for p in plans),
        "plan": [
            {
                "key": p["key"],
                "survivor": p["survivor"]["id"],
                "merged": [d["id"] for d in p["merged"]],
            }
            for p in plans
        ],
        "index_keys_changing": index_keys_changing(_read_index(storage), new_index),
        "removed": 0,
        "failed": 0,
    }


def _sweep(storage: Any, ids: Dict[str, str], repoint_failed: int) -> Dict[str, Any]:
    """The post-repoint sweep (skipped when the repoint already failed: the failure blocks)."""
    residual: Dict[str, Any] = {"files": 0, "refs": 0, "examples": [], "unreadable": 0}
    if repoint_failed:
        observe_error(
            SCOPE,
            "repoint_incomplete",
            note=f"{repoint_failed} record(s) could not be repointed, so NO duplicate was "
            "deleted (references may still name them): see the write_failed / write_refused / "
            "repoint_read_failed lines, fix those records, then re-run (idempotent)",
            failed=repoint_failed,
        )
    elif ids:
        residual = sweep_old_refs(storage, ids)
        if residual["files"] or residual["unreadable"]:
            observe_error(
                SCOPE,
                "sweep_found_old_ids",
                note="records still name a merged DateID / DateMentionID (or could not be "
                "checked), so NO duplicate was deleted: see summary['sweep'] in the report for "
                "the files, fix them (a reference kind the repoint misses needs adding to "
                "date_ref_scan) and re-run",
                files=residual["files"],
                refs=residual["refs"],
                unreadable=residual["unreadable"],
            )
    return residual


def _write_index(storage: Any, entries: List[Entry], summary: Dict[str, Any]) -> None:
    index = build_index(entries)
    if put_verified(storage, INDEX_KEY, index):
        summary["index_entries"] = len(index)
        return
    summary["ok"] = False
    observe_error(
        SCOPE,
        "index_not_written",
        note="dates/index.json was not rebuilt; Phase 2/3 would miss or duplicate dates. "
        "Check S3 write access, then re-run --apply",
    )


def _apply(
    storage: Any,
    plans: List[Dict],
    entries: List[Entry],
    ids: Dict[str, str],
    summary: Dict[str, Any],
    manifest: Any,
) -> None:
    """Repoint, sweep, write the index (BEFORE any delete, pointing at the survivors: the lowest
    DateID of a key), then delete the duplicates only when the repoint had no failure and the
    sweep found no old id left."""
    repoint = repoint_all(storage, ids, apply=True)
    summary["repoint"] = repoint
    summary["failed"] = repoint["failed"]
    residual = _sweep(storage, ids, repoint["failed"])
    summary["sweep"] = residual
    blocked = bool(repoint["failed"] or residual["files"] or residual["unreadable"])
    _write_index(
        storage, entries, summary
    )  # ALWAYS: stale old keys; BEFORE the deletes
    if not blocked:
        deleted = delete_duplicates(storage, plans, manifest)
        summary["removed"] = deleted["removed"]
        summary["delete_failed"] = deleted["failed"]
        summary["manifest_failed"] = deleted["manifest_failed"]
        summary["failed"] += len(deleted["failed"]) + int(deleted["manifest_failed"])
    summary["ok"] = (
        summary["ok"]
        and not blocked
        and not summary["failed"]
        and all(len(p.get("ready", [])) == len(p["merged"]) for p in plans)
    )


def _flat(summary: Dict[str, Any]) -> Dict[str, Any]:
    r = summary.get("repoint", {})
    return {
        "dates": summary["dates"],
        "groups": summary["groups"],
        "duplicates": summary["duplicates"],
        "removed": summary["removed"],
        "failed": summary["failed"],
        "index_keys_changing": summary["index_keys_changing"],
        "event_refs": sum(b["refs"] for b in r.get("events", {}).values()),
        "event_books": len(r.get("events", {})),
        "entity_files": sum(r.get("entities", {}).values()),
        "residual_refs": summary.get("sweep", {}).get("refs", 0),
        "status": "ok" if summary["ok"] else "error",
    }


# --- CLI -----------------------------------------------------------------------------------------
def _manifest(env: str, region: str) -> Any:
    """The book manifests (merged ids are repointed there too); pointers go to the env's id-aliases
    table (aws_mode is off in an operator shell)."""
    from scripts.phase_snapshot import _names
    from src.utils.aws_clients import get_dynamo_table
    from src.utils.book_manifest import BookManifest

    os.environ.setdefault("ID_ALIAS_TABLE", f"{env}-wwii-id-aliases")
    return BookManifest(dynamo_table=get_dynamo_table(_names(env)[1], region=region))


def main(argv: Optional[List[str]] = None) -> int:
    from scripts._s3_repair import add_common_args, open_storage, write_report

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    add_common_args(ap, "tmp/repair_date_duplicates_report.json")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    storage, safety = open_storage(
        args
    )  # S3 (bucket/env checked, safety refusal) or --local
    manifest = None if args.local else _manifest(args.env, args.region)
    s: Dict[str, Any] = {"ok": False, "applied": args.apply, "error": "did not finish"}
    try:
        s = repair(storage, apply=args.apply, safety=safety, manifest=manifest)
    except BaseException as exc:
        s["error"] = type(exc).__name__
        raise
    finally:
        write_report(args.report, s)  # ALWAYS: also after a crash or a refusal
    _say(s, args.report)
    return 0 if s["ok"] else 1


def _say(s: Dict[str, Any], report: str) -> None:
    for p in s["plan"]:
        logger.info("%s: keep %s, merge %s", p["key"], p["survivor"], p["merged"])
    r = s.get("repoint", {})
    for book, b in sorted(r.get("events", {}).items()):
        logger.info(
            "  book %s: %d event file(s), %d ref(s)", book, b["files"], b["refs"]
        )
    for sub, n in sorted(r.get("entities", {}).items()):
        logger.info("  %s: %d record(s) reference a merged id", sub, n)
    sweep = s.get("sweep", {})
    if sweep.get("files") or sweep.get("unreadable"):
        logger.info(
            "SWEEP: %d record(s) still name a merged id (%d ref(s), %d unreadable): %s",
            sweep["files"],
            sweep["refs"],
            sweep["unreadable"],
            sweep["examples"],
        )
    logger.info(
        "%s: %d duplicate group(s), %d duplicate DateID(s); removed=%d failed=%d "
        "index_keys_changing=%d report=%s",
        "APPLIED" if s["applied"] else "DRY RUN (no changes; --apply to write)",
        s["groups"],
        s["duplicates"],
        s["removed"],
        s["failed"],
        s["index_keys_changing"],
        report,
    )


if __name__ == "__main__":
    sys.exit(main())

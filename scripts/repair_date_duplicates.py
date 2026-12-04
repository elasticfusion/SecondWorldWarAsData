#!/usr/bin/env python3
"""Repair duplicate date records left by the two old date-key schemes.

Phase 2 and the per-sub-event extractor keyed ``dates/index.json`` differently
("summer-1942" vs "1942-summer", autumn vs fall, range end in neither), so the same date got two
DateIDs. This finds DateIDs whose key under the ONE current key function
(``src.extraction.dates._normalize_date_key``) is equal and merges each group into one survivor.

DRY-RUN by default; ``--apply`` writes. Local output directory only (the repo has no shared S3
repair pattern; sync the directory with the usual tooling before and after).

Per group: survivor = the LOWEST DateID (ULIDs sort by creation time; deterministic, unlike the
file-mtime rule of scripts/merge_dates.py). Mentions of the duplicates are appended to the
survivor (an identical mention - same Sub_eventID + original_text - is dropped and its mention id
redirected). Every reference to the old DateID / DateMentionID in events and entity files is
repointed in ONE pass over the output (all old->new ids collected first; the repoint happens
before any duplicate file is deleted); the old id is stored as a merge pointer
(``src.utils.id_aliases`` via ``store_merge_pointer``) BEFORE the duplicate file is backed up
(``dedup/backups``) and deleted.

``dates/index.json`` is ALWAYS rebuilt with the new keys on ``--apply``, even for a book with no
duplicates: the old keys (no range end; "...-fall") would otherwise match the wrong record (a
range record found by a single-day mention) or never be hit again. Dry-run reports how many
index keys would change.

DEPLOY ORDER: run this repair per book BEFORE the first Phase 2/3 run with the new key code.
Otherwise the new code looks up new keys in an old index, misses, and creates NEW duplicates.

Usage:
    python3 scripts/repair_date_duplicates.py OUTPUT_DIR [--apply]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.dedup import merge as dedup_merge  # noqa: E402
from src.extraction.dates import (  # noqa: E402
    _build_normalized_datetime,
    _normalize_date_key,
    _stamp_resolved_interval,
)
from src.utils.entity_records import is_record_file  # noqa: E402
from src.utils.file_lock import locked_json, write_json_with_lock  # noqa: E402
from src.utils.observe import observe_error  # noqa: E402

logger = logging.getLogger("repair_date_duplicates")

Record = Tuple[Path, Dict[str, Any]]


def load_records(dates_dir: Path) -> List[Record]:
    """Every readable date record under ``dates_dir`` (unreadable ones are alerted, not skipped
    silently: a date left out of grouping stays a duplicate)."""
    out: List[Record] = []
    for f in sorted(dates_dir.glob("*.json")):
        if not is_record_file(f):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            observe_error(
                "repair_dates",
                "unreadable_date_file",
                note="this date file is not in any duplicate group; restore or delete it, then "
                "re-run the repair",
                file=f.name,
                reason=type(exc).__name__,
            )
            continue
        if isinstance(d, dict) and d.get("DateID") and d.get("date_start"):
            out.append((f, d))
    return out


def record_key(d: Dict[str, Any]) -> str:
    return _normalize_date_key(
        d["date_start"], d.get("time_start"), d.get("date_end"), d.get("time_end")
    )


def find_groups(records: List[Record]) -> List[List[Record]]:
    """Groups (size >= 2) of records with the same current key; each sorted lowest DateID first
    (index 0 is the survivor)."""
    groups: Dict[str, List[Record]] = defaultdict(list)
    for rec in records:
        groups[record_key(rec[1])].append(rec)
    return [
        sorted(g, key=lambda r: str(r[1]["DateID"]))
        for _, g in sorted(groups.items())
        if len(g) > 1
    ]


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
    for dup in dups:
        for m in dup.get("event_mentions", []) or []:
            _fold_mention(m, mentions, kept, redirect)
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


def _stage_group(group: List[Record], ids: Dict[str, str]) -> List[Path]:
    """Merge one group's records into the survivor on disk, store merge pointers and backups, and
    add every old->new id (DateIDs + redirected mention ids) to ``ids``. Returns the duplicate
    files that may now be deleted (after the single repoint pass)."""
    (surv_path, survivor), dups = group[0], group[1:]
    surv_id = str(survivor["DateID"])
    redirect = merge_into_survivor(survivor, [d for _, d in dups])
    if not dedup_merge._write_entity_guarded(surv_path, survivor):
        return []  # the guard said why; the group is retried next run
    deletable: List[Path] = []
    for path, dup in dups:
        old_id = str(dup["DateID"])
        if not dedup_merge.store_merge_pointer(
            "dates", old_id, surv_id, "repair_dates"
        ):
            continue  # kept; said by store_merge_pointer
        if not dedup_merge._backup_before_delete(path):
            continue
        ids[old_id] = surv_id
        deletable.append(path)
    ids.update(redirect)
    return deletable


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


def _remap_id_fields(obj: Any, ids: Dict[str, str]) -> bool:
    """Replace values of known id fields (and bare id strings in lists) through ``ids``."""
    if isinstance(obj, dict):
        items = list(obj.items())
        is_id = lambda k, v: k in _ID_FIELDS and v in ids  # noqa: E731
    elif isinstance(obj, list):
        items = list(enumerate(obj))
        is_id = lambda k, v: v in ids  # noqa: E731
    else:
        return False
    changed = False
    for k, v in items:
        if isinstance(v, str) and is_id(k, v):
            obj[k] = ids[v]
            changed = True
        elif isinstance(v, (dict, list)):
            changed |= _remap_id_fields(v, ids)
    return changed


_ID_FIELDS = {
    "DateID",
    "DateMentionID",
    "MentionID",
    "PlaceMentionID",
    "WeatherMentionID",
    "WeatherID",
}
_ENTITY_DIRS = (
    "logistics",
    "casualties",
    "weather",
    "equipment",
    "people",
    "people_groups",
    "dates",
    "maps",
    "places",
    "map_features",
)


def _rewrite(f: Path, fn: Any) -> int:
    """Apply ``fn(doc)`` (returns a change count) to ``f`` under its lock; return the count."""
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
        if not fn(doc):
            return 0  # common case: nothing to change, no lock, no write
        with locked_json(f) as (fresh, save):
            n = fn(fresh)
            return n if n and save(fresh) else 0
    except Exception as exc:  # noqa: BLE001 - reported, the run continues
        observe_error(
            "repair_dates",
            "repoint_failed",
            note="refs in this file may dangle; fix the file and re-run the repair",
            file=f.name,
            reason=type(exc).__name__,
        )
        return 0


def repoint_all(output_root: Path, ids: Dict[str, str]) -> int:
    """ONE pass over the output: every old->new id in ``ids`` repointed in events and entity
    files. Returns the number of event sub-event refs repointed."""
    if not ids:
        return 0
    refs = 0
    for f in sorted(output_root.rglob("*-event.json")):
        refs += _rewrite(f, lambda d: _remap_sub_event_dates(d, ids))
    for sub in _ENTITY_DIRS:
        d = output_root / sub
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.json")):
            if f.name.startswith(".") or f.name == "index.json":
                continue
            _rewrite(f, lambda doc: int(_remap_id_fields(doc, ids)))
    return refs


def _apply_groups(output_root: Path, groups: List[List[Record]]) -> Tuple[int, int]:
    """Merge all groups: stage, ONE repoint pass, then delete the duplicates."""
    ids: Dict[str, str] = {}
    deletable: List[Path] = []
    for g in groups:
        deletable += _stage_group(g, ids)
    refs = repoint_all(output_root, ids)
    for path in deletable:
        path.unlink()
        dedup_merge.notify_deletion(path)
    return len(deletable), refs


def _index_changes(dates_dir: Path, records: List[Record]) -> int:
    """How many keys of the existing index.json are not a current key (stale) or point at a
    different file than the current key's survivor."""
    try:
        old = json.loads((dates_dir / "index.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0 if not records else len({record_key(d) for _, d in records})
    new: Dict[str, str] = {}
    for f, d in sorted(records, key=lambda r: str(r[1]["DateID"])):
        new.setdefault(record_key(d), f.name)
    return len(set(old) ^ set(new)) + sum(
        1 for k in set(old) & set(new) if old[k] != new[k]
    )


def rebuild_index(dates_dir: Path) -> int:
    """Rewrite dates/index.json (current key -> filename) from the surviving files."""
    # the lowest DateID wins a key, the same rule find_groups uses for the survivor (so a group
    # whose guarded write failed still indexes its survivor, never a duplicate)
    index: Dict[str, str] = {}
    for f, d in sorted(
        load_records(dates_dir), key=lambda fd: str(fd[1].get("DateID"))
    ):
        index.setdefault(record_key(d), f.name)
    write_json_with_lock(dates_dir / "index.json", index)
    return len(index)


def repair(output_root: Path, apply: bool = False) -> Dict[str, Any]:
    """Plan (and with ``apply`` perform) the repair. Returns the summary."""
    dates_dir = output_root / "dates"
    records = load_records(dates_dir) if dates_dir.is_dir() else []
    groups = find_groups(records)
    summary: Dict[str, Any] = {
        "applied": apply,
        "groups": len(groups),
        "duplicates": sum(len(g) - 1 for g in groups),
        "plan": [
            {
                "key": record_key(g[0][1]),
                "survivor": g[0][1]["DateID"],
                "merged": [d["DateID"] for _, d in g[1:]],
            }
            for g in groups
        ],
        "removed": 0,
        "refs_repointed": 0,
        "index_keys_changing": _index_changes(dates_dir, records) if records else 0,
    }
    if apply and dates_dir.is_dir():
        summary["removed"], summary["refs_repointed"] = _apply_groups(
            output_root, groups
        )
        summary["index_entries"] = rebuild_index(dates_dir)  # ALWAYS: stale old keys
    return summary


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("output_dir", type=Path, help="book output dir containing dates/")
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    s = repair(args.output_dir, apply=args.apply)
    for p in s["plan"]:
        logger.info("%s: keep %s, merge %s", p["key"], p["survivor"], p["merged"])
    logger.info(
        "%s: %d duplicate group(s), %d duplicate DateID(s); removed=%d refs_repointed=%d "
        "index_keys_changing=%d",
        "APPLIED" if s["applied"] else "DRY RUN (no changes; --apply to write)",
        s["groups"],
        s["duplicates"],
        s["removed"],
        s["refs_repointed"],
        s["index_keys_changing"],
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Rebuild the merge pointers of Dedup Review UI merges made before the pointer table existed
(owner 2026-11-25, slice C3).

The id-aliases table (``{env}-wwii-id-aliases``, ``src/utils/id_aliases``) was created on
2026-11-23. Merges made in the Review UI before then deleted the merged-away records without a
pointer, so anything holding an old id (a review-queue find, a citation, a link) no longer reaches
the record (e.g. 2026-11-16: "bernard montgomery.json" and "montgomery.json" folded into
"bernard l montgomery.json").

The evidence is the snapshot the Review UI saves before every merge
(``dedup/history/<ms>/manifest.json`` + a copy of every record of the group). The ECS auto-merge's
backups were never copied to S3, so its merges cannot be rebuilt here (said in the report).

For each snapshot in the window:
* the survivor is the ONE file of the group still stored whose id is still the snapshot's id;
* every other file of the group must be gone; its id (from the snapshot copy) points to the survivor.
Anything else (no survivor, two survivors, a survivor with a different id now, a merged-away file
that is back, an unreadable copy) goes to the report's ``review`` list and gets no pointer.

The merged-away names are listed per survivor as ``alias_candidates``. ``--apply-aliases`` (owner
2026-11-26) adds them to each survivor's ``aliases`` (merge.add_aliases: the one alias union; never
the record's own names). These merges were approved by a person in the Review UI, so the names are
exact aliases (D3 R2). A survivor that cannot be read or used, or whose write is refused, is listed
in ``aliases_applied.failed`` and the run exits 1; a re-run adds nothing twice. The read-modify-write
is not conditional: run it while nobody edits these records in the Review UI.

Usage (read-only by default; writes the report):
    AWS_PROFILE=wwii S3_BUCKET=dev-wwii-data-pipeline \\
        python3 scripts/rebuild_merge_pointers.py [--apply] [--report tmp/merge_pointer_report.json]
``--apply`` stores the pointers (``merge.store_merge_pointer``, source ``rebuild-c3``): write-once,
so a re-run is a no-op, and a pointer leading elsewhere or closing a cycle is refused and logged.
``--apply-aliases`` writes the alias candidates (see above).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils.observe import observe, observe_error  # noqa: E402

logger = logging.getLogger("rebuild_merge_pointers")

SOURCE = "rebuild-c3"
HISTORY = "dedup/history"
# the pointer table went live on 2026-11-23: UI merges from then on store their own pointers
DEFAULT_SINCE = "2026-11-16"
DEFAULT_UNTIL = "2026-11-23"


def _ms(day: str) -> int:
    return int(
        datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
        * 1000
    )


def _entity_maps():
    from lambda_handlers.dedup_ui_handler import ENTITY_PK_AND_REFKEY, ENTITY_PREFIXES

    return ENTITY_PREFIXES, ENTITY_PK_AND_REFKEY


def _read(storage, key: str) -> Optional[Dict[str, Any]]:
    try:
        data = storage.read_json(key)
    except Exception as e:  # noqa: BLE001 - an unreadable copy goes to review
        observe(
            "merge_pointers",
            "unreadable",
            status="warn",
            key=key[:200],
            error=type(e).__name__,
        )
        return None
    return data if isinstance(data, dict) else None


def _name(record: Dict[str, Any]) -> str:
    from src.dedup.merge import own_names

    return next((n for n in own_names(record) if isinstance(n, str) and n), "")


def rebuild_one(storage, manifest_key: str) -> Dict[str, Any]:
    """The pointers one snapshot proves ({"pointers": [...]}), {"review": reason} when it proves
    none, or {"skipped": reason} when nothing was merged."""
    prefixes, pks = _entity_maps()
    manifest = _read(storage, manifest_key)
    if manifest is None:
        return {"review": "manifest unreadable"}
    kind = str(manifest.get("entity_type", ""))
    if kind not in prefixes or kind not in pks:
        return {"review": f"unknown entity type {kind[:30]!r}"}
    prefix, pk = prefixes[kind], pks[kind][0]
    snap = manifest_key.rsplit("/", 1)[0]
    files = [f for f in manifest.get("files", []) if isinstance(f, str)]
    members = []
    for fn in files:
        copy = _read(storage, f"{snap}/{kind}/{fn}")
        if copy is None or not copy.get(pk):
            return {
                "review": f"snapshot copy of {fn[:120]!r} unreadable or has no {pk}"
            }
        members.append((fn, copy, storage.exists(f"{prefix}/{fn}")))
    return _pointers_for(storage, prefix, pk, members, manifest)


def _pointers_for(storage, prefix, pk, members, manifest) -> Dict[str, Any]:
    alive = [m for m in members if m[2]]
    if len(members) < 2:
        return {"skipped": "one record in the snapshot: nothing was merged"}
    if len(alive) != 1:
        return {
            "review": f"{len(alive)} of the group's files are still stored (need one)"
        }
    s_file, s_copy, _ = alive[0]
    current = _read(storage, f"{prefix}/{s_file}")
    if current is None or current.get(pk) != s_copy.get(pk):
        return {"review": f"the survivor {s_file[:120]!r} now has a different {pk}"}
    entity = prefix.split("/")[-1]
    merged_at = datetime.fromtimestamp(
        int(manifest.get("timestamp", 0)) / 1000, timezone.utc
    ).isoformat()
    pointers = [
        {
            "entity": entity,
            "old_id": copy[pk],
            "old_file": fn,
            "old_name": _name(copy),
            "survivor_id": s_copy[pk],
            "survivor_file": s_file,
            "survivor_name": _name(current),
            "merged_at": merged_at,
        }
        for fn, copy, _ in members
        if fn != s_file
    ]
    return {"pointers": pointers}


def build_report(storage, since: str, until: str) -> Dict[str, Any]:
    lo, hi = _ms(since), _ms(until)
    pointers: List[Dict[str, Any]] = []
    review: List[Dict[str, str]] = []
    skipped: List[Dict[str, str]] = []
    for key in storage.list_files(HISTORY, "manifest.json"):
        stamp = key.split("/")[-2]
        if not stamp.isdigit() or not lo <= int(stamp) < hi:
            continue
        got = rebuild_one(storage, key)
        if "skipped" in got:
            skipped.append({"snapshot": stamp, "reason": got["skipped"]})
        elif "review" in got:
            review.append({"snapshot": stamp, "reason": got["review"]})
        else:
            pointers.extend(got["pointers"])
    return {
        "window": [since, until],
        "pointers": pointers,
        "review": review,
        "skipped": skipped,
        "alias_candidates": _alias_candidates(pointers),
        "not_covered": "ECS auto-merges before 2026-11-23: their backups were local to the task "
        "and never reached S3, so they cannot be rebuilt from evidence",
    }


def _alias_candidates(pointers: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for p in pointers:
        key = f"{p['entity']}/{p['survivor_file']}"
        names = out.setdefault(key, [])
        if p["old_name"] and p["old_name"] not in names:
            names.append(p["old_name"])
    return out


def apply(pointers: List[Dict[str, Any]]) -> Dict[str, int]:
    from src.dedup.merge import store_merge_pointer

    stored = failed = 0
    for p in pointers:
        if store_merge_pointer(p["entity"], p["old_id"], p["survivor_id"], SOURCE):
            stored += 1
        else:
            failed += 1  # said by id_aliases (refused / write failed)
    return {"stored": stored, "failed": failed}


def apply_aliases(storage, candidates: Dict[str, List[str]]) -> Dict[str, Any]:
    """Add each survivor's merged-away names to its ``aliases``; returns what was added / failed."""
    added: Dict[str, List[str]] = {}
    failed: List[Dict[str, str]] = []
    for path, names in candidates.items():
        got = _add_to_one(storage, f"output/{path}", names)
        if isinstance(got, str):
            failed.append({"record": path[:200], "why": got})
        elif got:
            added[path] = got
    return {"added": added, "failed": failed}


def _add_to_one(storage, key: str, names: List[str]) -> Any:
    """The names newly added to the record at ``key`` ([] when it had them all), or why not."""
    from src.dedup.merge import add_aliases
    from src.schemas.schema_contract import bring_forward, say_unusable

    parts = key.split("/")
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return "not an output/<entity>/<file> path"
    entity = parts[1]
    record = _read(storage, key)
    if record is None:
        return "unreadable"
    out = bring_forward(record, entity)
    if not out.usable:
        say_unusable(logger, entity, key, out)
        return f"not usable ({out.status})"
    before = list(out.record.get("aliases") or [])
    add_aliases(out.record, names)
    new = [a for a in out.record["aliases"] if a not in before]
    if not new:
        return []
    if storage.write_json(key, out.record) is False:
        return "the write guard refused the write (see its log line)"
    back = _read(storage, key) or {}
    if not all(a in (back.get("aliases") or []) for a in new):
        return "the write guard refused the write (see its log line)"
    return new


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="store the pointers")
    ap.add_argument(
        "--apply-aliases",
        action="store_true",
        help="add the merged-away names to each survivor's aliases",
    )
    ap.add_argument("--since", default=DEFAULT_SINCE)
    ap.add_argument("--until", default=DEFAULT_UNTIL)
    ap.add_argument("--report", default="tmp/merge_pointer_report.json")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    bucket = os.environ.get("S3_BUCKET", "").strip()
    if not bucket:
        # Operator CLI (run by a person at a terminal, never unattended): the console error IS seen,
        # so the status=error lines of this script are not routed through observe_error.
        observe_error(
            "merge_pointers",
            "no_bucket",
            escalate=False,
            note="set S3_BUCKET and re-run",
        )
        return 2
    from src.utils.storage import S3Storage

    storage = S3Storage(bucket)
    report = build_report(storage, args.since, args.until)
    if args.apply:
        report["applied"] = apply(report["pointers"])
    if args.apply_aliases:
        report["aliases_applied"] = apply_aliases(storage, report["alias_candidates"])
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    applied = report.get("applied", {})
    aliases = report.get("aliases_applied", {})
    if aliases:
        observe(
            "merge_pointers",
            "aliases",
            status="ok",
            records=len(aliases["added"]),
            failed=len(aliases["failed"]),
        )
    if aliases.get("failed"):
        observe_error(
            "merge_pointers",
            "aliases_failed",
            escalate=False,
            count=len(aliases["failed"]),
            note="these survivors did not get their merged-away names: see "
            f"'aliases_applied.failed' in {args.report}, fix the record (the schema.not_usable "
            "/ write guard line names the field), then re-run --apply-aliases",
        )
    observe(
        "merge_pointers",
        "done",
        status="ok",
        pointers=len(report["pointers"]),
        review=len(report["review"]),
        stored=applied.get("stored", "-"),
        failed=applied.get("failed", "-"),
        report=args.report,
    )
    if report["review"] or applied.get("failed"):
        observe(
            "merge_pointers",
            "needs_review",
            status="warn",
            review=len(report["review"]),
            failed=applied.get("failed", 0),
            note=(
                f"{len(report['review'])} snapshot(s) gave no pointer and "
                f"{applied.get('failed', 0)} pointer(s) failed: see 'review' in "
                f"{args.report} and the id_aliases error lines"
            ),
        )
    return 1 if applied.get("failed") or aliases.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())

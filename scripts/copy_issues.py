#!/usr/bin/env python3
"""Notes on a copy's problems (D7): missing pages, an illegible scan, the wrong edition ..., so the
copies of one document from different sites can be compared.

    # note a problem with one of a record's copies (dry run first)
    AWS_PROFILE=wwii python3 scripts/copy_issues.py add --env dev --bib 01HX... \\
        --copy https://archive.org/details/x --issue missing_pages --pages 40-52 \\
        --by "D. Christian" --noted-on 2026-12-03 [--note "..."] [--dry-run]

    # a record's notes, and every copy it knows
    AWS_PROFILE=wwii python3 scripts/copy_issues.py list --env dev --bib 01HX...

    # withdraw a note
    AWS_PROFILE=wwii python3 scripts/copy_issues.py remove --env dev --note-id 01HY...

A note is a ``copynote#<note_id>`` row (its provenance: who and when); the next Phase 3 puts the
record's notes on its ``copy_issues``. Run with operator credentials: the pipeline roles cannot
write ``copynote#`` rows. See src/enrichment/copy_issues.py.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# run directly (python3 scripts/<name>.py): the repo root must be importable for src.*
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.nara_pull_list import _aws, _load_records, _resolve_bib  # noqa: E402
from src.enrichment import copy_issues as ci  # noqa: E402
from src.schemas import ULID_REGEX  # noqa: E402
from src.utils.observe import observe  # noqa: E402

logger = logging.getLogger("copy_issues")


def _record(args, s3, bucket, bib: str) -> Dict[str, Any]:
    rec = next(
        (
            r
            for r in _load_records(s3, bucket, args.bib_dir)
            if str(r.get("BibliographyID")) == bib
        ),
        None,
    )
    if rec is None:
        raise SystemExit(f"no bibliography record {bib}")
    return rec


def cmd_add(args) -> int:
    table, s3, bucket = _aws(args.env, args.region)
    bib = _resolve_bib(args.env, args.bib)
    rec = _record(args, s3, bucket, bib)
    row = ci.note(
        bibliography_id=bib,
        copy=args.copy,
        issues=args.issue,
        by=args.by,
        noted_on=args.noted_on,
        pages=args.pages or "",
        text=args.note or "",
    )
    known = ci.known_copies(rec)
    if row["copy"] not in known:
        raise SystemExit(
            f"{row['copy']} is not a copy of {bib}; its copies: {', '.join(known) or 'none'}"
        )
    _refuse_past_cap(table, rec)
    print(json.dumps(row, indent=2))
    if args.dry_run:
        print("dry run: nothing written")
        return 0
    table.put_item(
        Item={"cache_key": ci.PREFIX + row["note_id"], "response": json.dumps(row)},
        ConditionExpression="attribute_not_exists(cache_key)",
    )
    observe(
        "copy_issues",
        "note_written",
        status="ok",
        note_=row["note_id"],
        bib=bib,
        issues=",".join(row["issues"]),
    )
    print(f"noted {row['note_id']}; the next Phase 3 puts it on {bib}")
    return 0


def _refuse_past_cap(table: Any, rec: Dict[str, Any]) -> None:
    notes = ci.notes_by_record(table)
    if notes is None:
        raise SystemExit("could not read the copy notes (see the error above)")
    if len(ci.notes_for(rec, notes)) >= ci.MAX_NOTES:
        raise SystemExit(f"the record has {ci.MAX_NOTES} notes: remove one first")


def cmd_list(args) -> int:
    table, s3, bucket = _aws(args.env, args.region)
    bib = _resolve_bib(args.env, args.bib)
    rec = _record(args, s3, bucket, bib)
    notes = ci.notes_by_record(table)
    if notes is None:
        raise SystemExit("could not read the copy notes (see the error above)")
    mine = ci.record_notes(rec, notes)  # all, those Phase 3 does not apply too
    copies = list(ci.known_copies(rec))
    print(f"copies of {bib}:")
    for copy in copies + sorted({n["copy"] for n in mine} - set(copies)):
        said = "; ".join(_said(n) for n in mine if n["copy"] == copy)
        gone = "" if copy in copies else " [no longer a copy of the record]"
        print(f"  {copy}{gone}: {said or 'no notes'}")
    return 0


def _said(n: Dict[str, Any]) -> str:
    pages = f" {n['pages']}" if n.get("pages") else ""
    return f"{','.join(n['issues'])}{pages} ({n['noted_by']} {n['noted_on']}, {n['note_id']})"


def cmd_remove(args) -> int:
    if not ULID_REGEX.fullmatch(args.note_id or ""):
        raise ValueError("--note-id must be a note's id (ULID)")
    table, _s3, _b = _aws(args.env, args.region)
    key = {"cache_key": ci.PREFIX + args.note_id}
    if "Item" not in table.get_item(Key=key):
        raise SystemExit(f"no note {args.note_id}")
    if args.dry_run:
        print(f"dry run: would remove {args.note_id}")
        return 0
    table.delete_item(Key=key)
    observe(
        "copy_issues",
        "note_removed",
        status="ok",
        note_=args.note_id,
    )
    print(f"removed {args.note_id}; the next Phase 3 takes it off its record")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--region", default="us-east-1")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--env", default="dev")
    a.add_argument("--bib", required=True)
    a.add_argument("--copy", required=True)
    a.add_argument("--issue", action="append", required=True, choices=ci.ISSUES)
    a.add_argument("--pages")
    a.add_argument("--note")
    a.add_argument("--by", required=True)
    a.add_argument("--noted-on", required=True)
    a.add_argument(
        "--bib-dir", type=Path, help="a local copy of output/bibliography (else S3)"
    )
    a.add_argument("--dry-run", action="store_true")
    ls = sub.add_parser("list")
    ls.add_argument("--env", default="dev")
    ls.add_argument("--bib", required=True)
    ls.add_argument("--bib-dir", type=Path)
    r = sub.add_parser("remove")
    r.add_argument("--env", default="dev")
    r.add_argument("--note-id", required=True)
    r.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    try:
        return {"add": cmd_add, "list": cmd_list, "remove": cmd_remove}[args.cmd](args)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

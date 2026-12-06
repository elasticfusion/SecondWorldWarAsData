"""Point every v1 EventID of a book at its v2 EventID (owner Q2, 2026-12-06: one deliberate re-key).

v2 EventIDs (``deterministic_ids.event_id``) derive from the book's exact slug and the chapter's
structural key (``chapter_key``) instead of the ASCII-normalised book and the chapter's free-text
title. The re-run of the book writes the new ids; this script stores one ``id_aliases`` pointer
``events#<v1 id> -> <v2 id>`` per chapter (main and notes event), so anything that kept an old
EventID (a review-queue item, a find, a cached link) still reaches the chapter. Sub-eventIDs are
NOT pointed: they come from the sub-event's paragraph range, which the re-run may draw differently
(purge and re-run the chapter, see ``entity_records.mention_identity``).

Reads the book's parsed chapters from S3 (never local data). Dry run by default; ``--apply`` writes
the pointers to ``<env>-wwii-id-aliases``.

ORDER (the re-key changes every EventID and Sub-eventID of the book):

1. deploy the v2 code;
2. ``rekey_event_ids.py --book <slug> --apply`` (the pointers);
3. ``purge_chapter_event.py --book <slug> --chapter chapterNfull --apply`` for EVERY chapter (it finds
   mentions by the STORED, v1 EventID - after the re-run it can no longer find them);
4. re-run the book (Phase 2, Phase 3). Every Grok request of the book is asked again (its cache
   keys embed the EventIDs).

Notes events get no pointer: their v1 ids were minted with no book, so one v1 id named that chapter
of EVERY book (ambiguous); the purge removes them and the re-run writes them under v2.

    python scripts/rekey_event_ids.py --book USA-E-XChannel [--apply]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils.deterministic_ids import (  # noqa: E402 - after the sys.path bootstrap
    chapter_key,
    event_id,
    event_id_v1,
)

SOURCE = "event_rekey_v2"


def plan(parsed_chapters: Iterable[Dict[str, Any]]) -> List[Tuple[str, str, str]]:
    """``(label, v1 EventID, v2 EventID)`` for each chapter's main event (a pair whose ids are
    equal needs no pointer and is left out; notes events get none, see the module doc).
    """
    out: List[Tuple[str, str, str]] = []
    for doc in parsed_chapters:
        book = str(doc.get("book") or "")
        section = doc.get("section_id") or doc.get("section") or "full"
        stem = str(doc.get("_file_stem") or "")
        pairs = [
            (
                f"{book}/{stem or chapter_key(doc)}",
                event_id_v1(book, doc.get("chapter_title"), section),
                event_id(book, chapter_key(doc), section),
            ),
        ]
        out.extend(p for p in pairs if p[1] != p[2])
    return out


def _parsed_from_s3(s3: Any, bucket: str, book: str) -> List[Dict[str, Any]]:
    prefix = f"output/content/{book}/"
    docs: List[Dict[str, Any]] = []
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=prefix
    ):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if not key.endswith("-parsed.json") or key.count("/") != prefix.count("/"):
                continue
            try:
                doc = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
            except (ValueError, OSError) as e:
                print(f"  UNREADABLE {key} ({type(e).__name__}): no pointer for it")
                continue
            if isinstance(doc, dict) and doc.get("book") != book:
                print(f"  SKIP {key}: its book {doc.get('book')!r} is not {book!r}")
                continue
            if isinstance(doc, dict):
                doc["_file_stem"] = key.rsplit("/", 1)[1][: -len("-parsed.json")]
                docs.append(doc)
    return docs


def main(argv: Optional[List[str]] = None) -> int:
    from src.ingestion.book_slug import is_safe_slug

    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--book", required=True)
    ap.add_argument("--env", default=os.environ.get("ENV_NAME", "dev"))
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument(
        "--apply", action="store_true", help="write the pointers (default: dry run)"
    )
    args = ap.parse_args(argv)
    if not is_safe_slug(args.book):
        print(f"refused: {args.book!r} is not a book slug")
        return 2

    from src.utils.aws_clients import get_s3

    bucket = f"{args.env}-wwii-data-pipeline"
    rows = plan(_parsed_from_s3(get_s3(region=args.region), bucket, args.book))
    for label, old, new in rows:
        print(f"  {label}: {old} -> {new}")
    table = f"{args.env}-wwii-id-aliases"
    print(f"{len(rows)} pointer(s) for {args.book}: bucket {bucket}, table {table}")
    print("next: purge every chapter, then re-run the book (see the ORDER in --help)")
    if not args.apply:
        print("dry run: nothing written (--apply to store the pointers)")
        return 0
    os.environ["ID_ALIAS_TABLE"] = table  # never an inherited table of another env
    from src.utils import id_aliases
    from src.utils.observe import observe

    failed = [r for r in rows if not id_aliases.record("events", r[1], r[2], SOURCE)]
    observe(
        "rekey_event_ids",
        "pointers",
        status="error" if failed else "ok",
        book=args.book,
        planned=len(rows),
        stored=len(rows) - len(failed),
        refused=len(failed),
        note="refused pointers are alerted by id_aliases; fix and re-run with --apply "
        "(stored pointers are kept: the script is idempotent)",
    )
    print(f"stored {len(rows) - len(failed)}, refused {len(failed)} (see the alerts)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

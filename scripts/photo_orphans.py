#!/usr/bin/env python3
"""Report the stored photo files no entity holds (owner finding C). READ-ONLY: it never deletes.

    python scripts/photo_orphans.py --output-root <dir with people/ people_groups/ places/ equipment/> \\
        --files photo_files_on_s3.txt [--records-dir <output/photos/records>] [--decisions] [--out report.json]

``--files`` is the list of file names in ``output/photos/files`` (one per line, ``-`` for stdin; an
``aws s3 ls`` listing's last column works). For each file no entity's ``images[].local_path`` names
(an orphan) the report gives every provenance found:

* its photo record (``output/photos/records/<sha256>.json``, ``--records-dir``): the source page,
  image URL, licence, vision verdict and who it depicts - and whether those entities still hold it
  (``depicts_not_holding``: the entity was regenerated, merged away before merges kept photos, or
  never saved the photo);
* with ``--decisions``: the recorded decisions on its URL (``web_photos.decision_for``: accepted,
  retracted, infected ...), which needs the api-cache table.

It also lists files an entity holds that have no record (``held_without_record``: stored before
photo records), and records whose file is missing. Deleting orphans needs the owner's approval: the
report is the input to that decision (TODO: "photo orphan clean-up").
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils import photo_records as pr  # noqa: E402
from src.utils.observe import observe, observe_warn  # noqa: E402


def read_names(source: str) -> List[str]:
    """The file names listed in ``source`` (a path, or ``-`` for stdin), last column of each line."""
    text = (
        sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    )
    return [ln.split()[-1].rsplit("/", 1)[-1] for ln in text.splitlines() if ln.strip()]


def _record(records_dir: Optional[Path], sha: str) -> Optional[Dict[str, Any]]:
    name = pr.record_name(sha)
    if records_dir is None or not name:
        return None
    try:
        return json.loads((records_dir / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _decisions(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The recorded decisions on the record's image URL (for everyone, and per depicted entity)."""
    from src.enrichment import web_photos

    url = record.get("url")
    if not url:
        return []
    keys = [""] + [
        f"{kind}#{item[field]}"
        for kind, field in pr.ID_FIELDS.items()
        for item in record.get("depicts") or []
        if item.get(field)
    ]
    found = []
    for key in keys:
        got = web_photos.decision_for(url, key)
        if got:
            found.append(got)
    return found


def _holds(
    refs: Dict[str, List[Dict[str, str]]], name: str, item: Dict[str, Any]
) -> bool:
    ids = {r["id"] for r in refs.get(name, [])}
    return any(item.get(f) in ids for f in pr.ID_FIELDS.values() if item.get(f))


def orphan_entry(
    name: str,
    refs: Dict[str, List[Dict[str, str]]],
    records_dir: Optional[Path],
    with_decisions: bool,
) -> Dict[str, Any]:
    """One orphan's provenance."""
    record = _record(records_dir, pr.file_sha(name))
    entry: Dict[str, Any] = {
        "file": name,
        "sha256": pr.file_sha(name),
        "has_record": bool(record),
    }
    if record is None:
        entry["why"] = (
            "no photo record: stored before photo records existed, so its source is not known "
            "from the file; its URL may be in the search cache (rerun with a records dir after "
            "the photo records are backfilled)"
        )
        return entry
    entry.update(
        {
            k: record.get(k)
            for k in ("url", "source_page_url", "caption", "source", "licence_evidence")
        }
    )
    depicts = record.get("depicts") or []
    entry["depicts"] = depicts
    entry["depicts_not_holding"] = [d for d in depicts if not _holds(refs, name, d)]
    entry["why"] = (
        "no depicted entity holds it (the record names none)"
        if not depicts
        else "the depicted entities do not hold it (regenerated, merged away, or the entity "
        "write never landed)"
    )
    if with_decisions:
        entry["decisions"] = _decisions(record)
    return entry


def _without_record(held: Iterable[str], records_dir: Optional[Path]) -> List[str]:
    """The held files that have no photo record (only when a records dir is given)."""
    if records_dir is None:
        return []
    return [n for n in held if _record(records_dir, pr.file_sha(n)) is None]


def build_report(
    names: Iterable[str],
    output_root: Path,
    records_dir: Optional[Path] = None,
    with_decisions: bool = False,
) -> Dict[str, Any]:
    """The orphan report for the files ``names`` against the entities under ``output_root``."""
    names = sorted(set(names))
    refs = pr.entity_references(output_root)
    orphans = [
        orphan_entry(n, refs, records_dir, with_decisions)
        for n in names
        if n not in refs
    ]
    held = [n for n in names if n in refs]
    return {
        "files": len(names),
        "held": len(held),
        "orphans": len(orphans),
        "held_without_record": _without_record(held, records_dir),
        "referenced_but_missing": sorted(k for k in refs if k and k not in set(names)),
        "unreadable_entity_records": refs.get("", []),
        "orphan_files": orphans,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument("--output-root", required=True, type=Path)
    ap.add_argument(
        "--files", required=True, help="file names in photos/files (path or -)"
    )
    ap.add_argument("--records-dir", type=Path, default=None)
    ap.add_argument(
        "--decisions",
        action="store_true",
        help="look up recorded decisions (api-cache)",
    )
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    report = build_report(
        read_names(args.files), args.output_root, args.records_dir, args.decisions
    )
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text)
    observe(
        "photo_orphans",
        "report",
        status="ok",
        files=report["files"],
        orphans=report["orphans"],
        held_without_record=len(report["held_without_record"]),
    )
    if report["unreadable_entity_records"]:
        observe_warn(
            "photo_orphans",
            "entity_unreadable",
            count=len(report["unreadable_entity_records"]),
            note="entity records that could not be read hold photos this report cannot see, so "
            "some orphans listed may not be; repair those records and run it again",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

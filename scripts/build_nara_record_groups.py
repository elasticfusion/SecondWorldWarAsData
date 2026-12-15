#!/usr/bin/env python3
"""Build config/nara_record_groups.yaml from NARA's own record-group index (owner 2026-11-25, D15).

Two parts, one file:
* ``record_groups`` - GENERATED here from NARA's "Guide to Federal Records" numeric index
  (https://www.archives.gov/research/guide-fed-records/index-numeric/, six pages, 001-600), the
  "Overview of Records Locations" each Record Group Explorer entry links to: every record group's
  title and holdings (NARA unit, city, volume, kind of records). Never edited by hand: re-run this.
* ``patterns`` - OURS, curated by hand: the citation signals that name a record group, in order
  (the first match wins, so service-specific signals come before the generic Army unit-record one).
  Kept as they are when the file is regenerated (the first build took them, unchanged, from the code
  they replaced: bibliography_resolver._RG_LOOKUP, removed 2026-11-27).

Usage: python3 scripts/build_nara_record_groups.py [--out config/nara_record_groups.yaml]
       (--html-dir DIR reads saved pages instead of fetching; for tests and offline runs)
"""

from __future__ import annotations

import argparse
import html
import logging
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils.clock import utc_today_iso  # noqa: E402  (after the sys.path insert)
from src.utils.observe import observe  # noqa: E402

logger = logging.getLogger("build_nara_record_groups")

BASE = "https://www.archives.gov/research/guide-fed-records/index-numeric/"
PAGES = [f"{a:03d}-to-{a + 99:03d}.html" for a in (1, 101, 201, 301, 401, 501)]
PAGES[0] = "001-to-100.html"
OUT = Path("config/nara_record_groups.yaml")
MIN_GROUPS = 550  # NARA lists 584 (2026-11-27): far fewer means the page layout changed

_TABLE = re.compile(r"<table\b.*?</table>", re.S | re.I)
_ROW = re.compile(r"<tr\b.*?</tr>", re.S | re.I)
_CELL = re.compile(r"<td\b[^>]*>(.*?)</td>", re.S | re.I)
_VOLUME = re.compile(r"([\d,]+(?:\.\d+)?)\s*cu\.\s*ft\.", re.I)


def _text(cell: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", cell)).split())


def parse_page(page: str) -> Dict[int, Dict[str, Any]]:
    """{record group number: {title, holdings}} from one index page."""
    groups: Dict[int, Dict[str, Any]] = {}
    for table in _TABLE.findall(page):
        rows = [[_text(c) for c in _CELL.findall(r)] for r in _ROW.findall(table)]
        if not rows or not rows[0] or not rows[0][0].isdigit() or len(rows[0]) < 2:
            continue
        number = int(rows[0][0])
        holdings = [h for h in (_holding(r) for r in rows[1:]) if h]
        groups[number] = {"title": rows[0][1], "holdings": holdings}
    return groups


def _holding(row: List[str]) -> Optional[Dict[str, Any]]:
    """One holdings row (unit, city, volume, kind; no kind = textual records), or None."""
    if len(row) < 4 or not row[1] or row[1].upper().startswith("TOTAL"):
        return None
    volume = _VOLUME.search(row[3])
    kind = re.sub(r"^[\d,]+\s*", "", row[4]).strip() if len(row) > 4 else ""
    return {
        "unit": row[1],
        "location": row[2],
        "cubic_feet": float(volume.group(1).replace(",", "")) if volume else 0.0,
        "kind": kind or "Textual",
    }


def _fetch(name: str, html_dir: Optional[Path]) -> str:
    if html_dir is not None:
        return (html_dir / name).read_text(encoding="utf-8", errors="ignore")
    import requests

    resp = requests.get(BASE + name, timeout=60, allow_redirects=False)
    resp.raise_for_status()
    if resp.status_code != 200:
        raise SystemExit(
            f"{BASE}{name}: HTTP {resp.status_code} (moved?); check the index URL"
        )
    return resp.text


def build(html_dir: Optional[Path] = None) -> Dict[int, Dict[str, Any]]:
    groups: Dict[int, Dict[str, Any]] = {}
    for name in PAGES:
        found = parse_page(_fetch(name, html_dir))
        if not found:
            raise SystemExit(
                f"{BASE}{name}: no record group parsed (the page layout changed?)"
            )
        groups.update(found)
    return groups


def main(argv: Optional[List[str]] = None) -> int:
    import yaml

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--html-dir", default=None)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    out = Path(args.out)
    old = yaml.safe_load(out.read_text(encoding="utf-8")) if out.exists() else {}
    patterns = (old or {}).get("patterns")
    if not patterns:
        raise SystemExit(
            f"{out} has no 'patterns': restore them from git before rebuilding"
        )
    for p in patterns:
        re.compile(p["pattern"], re.I)  # a bad pattern fails here, not in a run
    groups = build(Path(args.html_dir) if args.html_dir else None)
    if len(groups) < MIN_GROUPS:
        raise SystemExit(
            f"only {len(groups)} record groups parsed (NARA lists ~584): layout changed?"
        )
    missing = sorted({p["rg"] for p in patterns} - set(groups))
    if missing:
        raise SystemExit(f"patterns name record groups NARA does not list: {missing}")
    doc = {
        "source": {
            "url": BASE,
            "retrieved": utc_today_iso(),
            "generator": "scripts/build_nara_record_groups.py",
            "note": "record_groups is generated from NARA's index (do not edit by hand); "
            "patterns is ours (curated, case-insensitive, first match wins)",
        },
        "patterns": patterns,
        "record_groups": {n: groups[n] for n in sorted(groups)},
    }
    out.write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=100),
        encoding="utf-8",
    )
    observe(
        "nara_record_groups",
        "built",
        status="ok",
        groups=len(groups),
        patterns=len(patterns),
        out=out,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Reclassify military units from places/ to people_groups/.

Runs after Phase 2 extraction. Detects military unit patterns in place names
and moves them to people_groups/ with schema transformation.

Usage:
    python3 -m src.dedup.reclassify_military_units [--dry-run]   (or: python3 scripts/reclassify_military_units.py)
"""

import argparse
import json
import logging
import re
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

MILITARY_PATTERNS = re.compile(
    r"\b("
    r"division|corps|army|regiment|battalion|brigade|squadron|company|platoon|"
    r"infantry|armored|armoured|airborne|parachute|panzer|grenadier|cavalry|"
    r"artillery|engineer|reconnaissance|tank|headquarters|hq"
    r")\b",
    re.IGNORECASE,
)

# Names that contain military words but are actual places
FALSE_POSITIVES = {
    "infantry school",
    "historical division, wdss",
}

# Suffixes that indicate a geographic reference, not a unit
GEO_SUFFIXES = re.compile(
    r"\b(sector|zone|front|area|lodgment|beachhead|bridgehead)\s*$", re.IGNORECASE
)

SKIP_FILES = {
    "index.json",
    "duplicate_report.json",
    "not_duplicates.json",
    "not_related.json",
}


def is_military_unit(name: str) -> bool:
    """Check if a name is a military unit, not a place."""
    name_lower = name.lower().strip()
    if name_lower in FALSE_POSITIVES:
        return False
    if GEO_SUFFIXES.search(name):
        return False
    return bool(MILITARY_PATTERNS.search(name))


def transform_place_to_group(data: dict) -> dict:
    """Transform place schema to people_group schema."""
    name = data.get("current_name", data.get("name", ""))
    return {
        "GroupID": data.get("PlaceID", ""),
        "name": name,
        "group_name": name,
        "group_type": "military_unit",
        "source_language": data.get("source_language", "English"),
        "country_of_origin": data.get("country_of_origin", ""),
        "event_mentions": data.get("event_mentions", []),
        "aliases": data.get("aliases", data.get("historical_names", [])),
    }


def _is_prior_move(dest: Path, data: dict) -> bool:
    """True if ``dest`` is this place's own earlier output (a move interrupted after the write but
    before the unlink): transform_place_to_group carries PlaceID over as GroupID."""
    try:
        existing = json.loads(dest.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False
    place_id = data.get("PlaceID")
    return bool(place_id) and existing.get("GroupID") == place_id


def _finish_move(f: Path, name: str) -> None:
    """Remove the place file and report it so ECS also deletes it from S3 at final sync."""
    from src.dedup.merge import notify_deletion
    from src.utils.observe import observe_warn

    f.unlink()
    try:
        notify_deletion(f)
    except (
        Exception
    ) as e:  # noqa: BLE001 - one bad callback must not abort the whole pass
        observe_warn(
            "dedup",
            "reclassify_notify_failed",
            file=f.name,
            error=type(e).__name__,
            note="place deleted locally but may linger in S3",
        )
    logger.info("  %s → people_groups/", name)


def _move_to_groups(
    f: Path, data: dict, name: str, groups_dir: Path, dry_run: bool = False
) -> bool:
    """Move one place record to people_groups/. Returns True if it was (or, in a dry run, would
    be) moved.

    Never loses data: an existing group file is never overwritten (unless it is this place's own
    output from an interrupted earlier move, which is then completed), a record the write guard
    blocks is not written, and in both cases the place file is kept and the skip is loud.
    """
    from src.utils.file_lock import write_json_with_lock
    from src.utils.observe import observe_warn

    dest = groups_dir / f.name
    if dest.exists():
        if not _is_prior_move(dest, data):
            observe_warn(
                "dedup",
                "reclassify_dest_exists",
                file=f.name,
                note="people_groups record already exists; place kept for dedup review, not overwritten",
            )
            return False
        if not dry_run:
            _finish_move(f, name)  # group already written by an interrupted earlier run
        return True
    if dry_run:
        # The write guard cannot be consulted without writing, so a dry run may over-count blocks.
        logger.info("[DRY RUN] %s → people_groups/", name)
        return True
    if not write_json_with_lock(
        dest, transform_place_to_group(data), entity="people_groups"
    ):
        # the guard alerted (write_json.update_refused); the place file is kept untouched
        logger.info(
            "%s kept in places/: the write guard refused the transformed group", name
        )
        return False
    _finish_move(f, name)
    return True


def reclassify(output_root: Path, dry_run: bool = False) -> int:
    """Move military units from places/ to people_groups/. Returns count moved."""
    places_dir = output_root / "places"
    groups_dir = output_root / "people_groups"

    if not places_dir.exists():
        return 0

    moved = 0
    for f in sorted(places_dir.glob("*.json")):
        if f.name in SKIP_FILES:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            from src.utils.observe import observe_warn

            observe_warn(
                "dedup", "reclassify_unreadable", file=f.name, error=type(e).__name__
            )
            continue

        name = data.get("current_name", data.get("name", f.stem.replace("_", " ")))
        if not is_military_unit(name):
            continue

        if not _move_to_groups(f, data, name, groups_dir, dry_run=dry_run):
            continue
        moved += 1

    if moved:
        action = "[DRY RUN] " if dry_run else ""
        logger.info("%sReclassified %d military unit(s)", action, moved)
    return moved


def main():
    parser = argparse.ArgumentParser(
        description="Reclassify military units from places to groups"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output-root", type=Path, default=Path("output"))
    args = parser.parse_args()
    reclassify(args.output_root, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

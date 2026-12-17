#!/usr/bin/env python3
"""Merge duplicate equipment files with user confirmation."""

import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

# run directly (python3 scripts/<name>.py): the repo root must be importable for src.*
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SKIP_FILES = {
    "index.json",
    ".processed_events.json",
    "duplicate_report.json",
    "not_duplicates.json",
}


def load_duplicate_report(report_path: Path) -> List[Dict]:
    """Load the duplicate report."""
    with open(report_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data["duplicates"]


def load_equipment(equipment_dir: Path, filename: str) -> Dict:
    """Load an equipment file."""
    with open(equipment_dir / filename, "r", encoding="utf-8") as f:
        return json.load(f)


def _merge_list_by_key(primary: Dict, secondary: Dict, field: str, key: str):
    """Merge a list field from secondary into primary, deduplicating by key."""
    existing = {item[key] for item in primary.get(field, [])}
    for item in secondary.get(field, []):
        if item[key] not in existing:
            primary.setdefault(field, []).append(item)


def merge_equipment_data(primary: Dict, secondary: Dict) -> Dict:
    """Merge secondary equipment into primary, deduplicating all lists."""
    from src.utils.entity_records import merge_mentions

    primary_mentions = primary.setdefault("event_mentions", [])
    merge_mentions(primary_mentions, secondary.get("event_mentions"))
    _merge_list_by_key(primary, secondary, "media", "url")
    _merge_list_by_key(primary, secondary, "variants", "variant_name")

    # Alternate names — also add secondary's common_name if different
    existing_names = set(primary.get("alternate_names", []))
    names_lower = {n.lower() for n in existing_names}
    sec_name = secondary.get("common_name", "")
    if (
        sec_name
        and sec_name.lower() not in names_lower
        and sec_name != primary.get("common_name", "")
    ):
        primary.setdefault("alternate_names", []).append(sec_name)
        existing_names.add(sec_name)
        names_lower.add(sec_name.lower())
    for n in secondary.get("alternate_names", []):
        if n not in existing_names:
            primary.setdefault("alternate_names", []).append(n)

    return primary


def add_to_exclusion_list(equipment_dir: Path, items: List[Dict]):
    """Add pairs to the exclusion list."""
    exclusion_file = equipment_dir / "not_duplicates.json"
    exclusions = {"comment": "Confirmed non-duplicates", "exclusions": []}
    if exclusion_file.exists():
        with open(exclusion_file, "r", encoding="utf-8") as f:
            exclusions = json.load(f)
    for i, item1 in enumerate(items):
        for item2 in items[i + 1 :]:
            exclusions["exclusions"].append(
                {
                    "file1": item1["filename"],
                    "file2": item2["filename"],
                }
            )
    with open(exclusion_file, "w", encoding="utf-8") as f:
        json.dump(exclusions, f, indent=2, ensure_ascii=False)


def _mention_count(equipment_dir: Path, filename: str) -> int:
    """Count mentions for sorting (more mentions = more authoritative)."""
    try:
        data = load_equipment(equipment_dir, filename)
        return len(data.get("mentions", []))
    except Exception:
        return 0


def _get_user_action() -> str:
    """Get user action. Returns: 'merge', 'skip', 'exclude', 'quit'."""
    response = input("\nMerge this group? (y/n/exclude/quit): ").lower()
    if response == "quit":
        return "quit"
    if response in ("exclude", "e"):
        return "exclude"
    if response in ("y", "yes"):
        return "merge"
    return "skip"


def _get_primary_index(items: list) -> int:
    """Get index of primary equipment item."""
    choice = input(f"\nKeep which as primary? (1-{len(items)}, default=1): ").strip()
    if not choice:
        return 0
    if not choice.isdigit():
        return -1
    idx = int(choice) - 1
    return idx if 0 <= idx < len(items) else -1


def merge_duplicate_group(equipment_dir: Path, group: Dict):
    """Merge a duplicate group interactively."""
    items = [p for p in group["people"] if (equipment_dir / p["filename"]).exists()]

    if len(items) < 2:
        print(f"\nSkipping group - only {len(items)} file(s) still exist")
        return None

    # Sort by mention count (most mentions first)
    items.sort(key=lambda p: _mention_count(equipment_dir, p["filename"]), reverse=True)

    print("\n" + "=" * 80)
    print(f"Duplicate Group (Confidence: {group['confidence']:.2f})")
    print(f"Reasons: {', '.join(group['reasons'])}")
    print("=" * 80)

    for i, item in enumerate(items, 1):
        count = _mention_count(equipment_dir, item["filename"])
        print(f"{i}. {item['name']} ({item['filename']}) [{count} mentions]")

    action = _get_user_action()
    if action == "quit":
        return False
    if action == "skip":
        return None
    if action == "exclude":
        add_to_exclusion_list(equipment_dir, items)
        print("✓ Added to exclusion list")
        return None

    primary_idx = _get_primary_index(items)
    if primary_idx < 0:
        print("Invalid choice, skipping")
        return None

    primary = items[primary_idx]
    if not _do_merge(equipment_dir, items, primary_idx):
        print(
            "✗ Not merged: the group names a file twice or a member has no plain file name"
        )
        return None
    print(f"✓ Merged {len(items) - 1} duplicate(s) into {primary['name']}")
    return True


def _do_merge(equipment_dir: Path, items: List[Dict], primary_idx: int) -> bool:
    """Merge secondary items into primary. False (alerted, nothing touched) when a member has no
    plain file name or two members name one file (``merge._safe_members``: a repeated primary
    would be merged into itself and then deleted)."""
    from src.dedup.merge import _safe_members

    safe = _safe_members(items, primary_idx, "equipment")
    if safe is None:
        return False
    items = safe
    primary = items[primary_idx]
    primary_data = load_equipment(equipment_dir, primary["filename"])
    primary_id = primary_data.get("EquipmentID")
    print(f"\nMerging into: {primary['name']}")

    # References to a merged-away record must resolve to the survivor. Rewrite old
    # EquipmentID -> survivor across event + entity files (shared helper used by
    # people/groups), so no reference dangles after the loser file is deleted.
    output_root = equipment_dir.parent

    absorbed = []
    for i, item in enumerate(items):
        if i == primary_idx:
            continue
        print(f"  Merging: {item['name']}")
        secondary_data = load_equipment(equipment_dir, item["filename"])
        absorbed.append((item, secondary_data.get("EquipmentID")))
        primary_data = merge_equipment_data(primary_data, secondary_data)

    # the merged survivor is written FIRST: a crash before this deletes nothing
    with open(equipment_dir / primary["filename"], "w", encoding="utf-8") as f:
        json.dump(primary_data, f, indent=2, ensure_ascii=False)

    stored = _store_pointers(absorbed, primary_id)
    _retire_absorbed(equipment_dir, output_root, primary, primary_id, stored)
    return True


def _store_pointers(absorbed: List, primary_id: Any) -> List:
    """The absorbed records whose merge pointer was stored (the others are kept: a kept file keeps
    its own id, references to it are not repointed, so a re-run can still store its pointer).
    """
    from src.dedup.merge import store_merge_pointer

    stored = []
    for item, secondary_id in absorbed:
        if store_merge_pointer(
            "equipment", str(secondary_id or ""), str(primary_id or "")
        ):
            stored.append((item, secondary_id))
        else:
            print(
                f"    KEPT: {item['filename']} - its pointer was not stored (see id_aliases); re-run"
            )
    return stored


def _retire_absorbed(
    equipment_dir: Path, output_root: Path, primary: Dict, primary_id: Any, stored: List
) -> None:
    """Repoint every merged-away id in ONE scan, then index and delete each absorbed file."""
    from src.dedup.merge import index_updated
    from src.dedup.ref_rebase import repoint_ids

    moved = repoint_ids(
        output_root,
        "equipment",
        {str(s): str(primary_id or "") for _, s in stored if s and primary_id},
    )
    if moved.incomplete:
        print(
            f"    KEPT: {len(stored)} merged-away file(s) - refs could not all be repointed "
            "(see dedup.rebase_incomplete); re-run"
        )
        return
    for item, _secondary_id in stored:
        if not index_updated(
            equipment_dir / "index.json", item.get("name"), primary["filename"]
        ):  # alerted (dedup.index_update_failed): the merged-away file is kept
            print(
                f"    KEPT: {item['filename']} - the name index was not updated; re-run"
            )
            continue
        (equipment_dir / item["filename"]).unlink()
        print(f"    Deleted: {item['filename']} (refs redirected to {primary_id})")


def main():
    """Main entry point."""
    script_dir = Path(__file__).parent
    project_root = script_dir.parent if script_dir.name == "scripts" else script_dir

    equipment_dir = project_root / "output" / "equipment"
    report_path = equipment_dir / "duplicate_report.json"

    if not report_path.exists():
        logger.error(
            "No duplicate report found. Run find_duplicate_equipment.py first."
        )
        return 1

    duplicates = load_duplicate_report(report_path)
    if not duplicates:
        print("No duplicates found in report.")
        return 0

    print(f"\nFound {len(duplicates)} duplicate group(s)")
    print("\nOptions:")
    print("  y = merge this group")
    print("  n = skip this group, continue to next")
    print("  exclude = mark as NOT duplicates")
    print("  quit = exit")

    merged_count = 0
    skipped_count = 0

    for group in duplicates:
        result = merge_duplicate_group(equipment_dir, group)
        if result is True:
            merged_count += 1
        elif result is False:
            print("\nStopping merge process.")
            break
        else:
            skipped_count += 1

    print("\n" + "=" * 80)
    print(f"Merge complete: {merged_count} group(s) merged, {skipped_count} skipped")
    print("=" * 80)

    # Regenerate report
    print("\nRegenerating duplicate report...")
    find_script = project_root / "scripts" / "find_duplicate_equipment.py"
    subprocess.run([sys.executable, str(find_script)], check=False)

    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Clean stale index.json entries across entity directories.

An entry (``name -> file``) is removed ONLY when it is certainly dead:
  - its target file does not exist, or
  - its target record was read and does not list the entry's name among its own names or its
    ``aliases``.

Everything else stays. In particular the entries a merge created (``merged-away name ->
survivor file``: ``merge.update_index``; the survivor lists that name in its ``aliases``) are
never removed: find-or-create resolves a name through the index, so removing them re-creates the
duplicate the merge removed (code-dedup-schemas MAJOR 3). An entry whose target exists but cannot be
read is kept (a transient read error must not drop its names; the unreadable record is alerted by
``entity_records.load_record``). A record that no entry names gets one entry for its name.

The index is read once (an unreadable one is alerted and that entity skipped, the others go on)
and rewritten under its file lock on a fresh read (``locked_json``: crash-atomic, schema-guarded):
only the entries judged here are removed or added, so a concurrent writer's entries are kept.

Usage:
    python3 -m src.dedup.cleanup_indexes [--apply]   (or: python3 scripts/cleanup_indexes.py)
    Without --apply nothing is written (a report of what would be removed).
"""

import argparse
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from src.utils.index_keys import index_key, key_forms
from src.utils.observe import observe, observe_error

logger = logging.getLogger(__name__)

ENTITIES = [
    ("people", "name"),
    ("people_groups", "group_name"),
    ("places", "current_name"),
    ("equipment", "common_name"),
]


def _record_names(data: Dict[str, Any], name_field: str) -> Set[str]:
    """Every form of every name a record answers to: its own names, its technical identifier and
    its aliases (non-text entries ignored). An index key is live when ANY form of it is one of these
    (extractors key under ``index_keys.index_key``, an older index may hold the lower-cased name).
    """
    from src.dedup.merge import own_names

    raw = [
        data.get(name_field),
        data.get("technical_identifier"),
        *own_names(data),
        *(data.get("aliases") or []),
    ]
    out: Set[str] = set()
    for n in raw:
        if isinstance(n, str):
            out |= key_forms(n)
    return out


def _load_names(entity_dir: Path, filename: str, name_field: str) -> Optional[Set[str]]:
    """The names of the record in ``filename``; None when it cannot be read (alerted by
    ``load_record``: its entries are kept)."""
    from src.utils.entity_records import load_record

    data = load_record(entity_dir / filename, "cleanup_indexes")
    return None if data is None else _record_names(data, name_field)


def _judge(entity_dir: Path, index: Dict[str, Any], name_field: str) -> Dict[str, Any]:
    """Decide every entry: ``missing`` (target file gone) and ``stale`` (target read, name not
    listed), each {key: file}. Anything else (unreadable target, not a plain file name) is kept.
    """
    names: Dict[str, Optional[Set[str]]] = {}
    gone: Set[str] = set()
    missing: Dict[str, Any] = {}
    stale: Dict[str, Any] = {}
    for key, filename in index.items():
        if not isinstance(filename, str) or Path(filename).name != filename:
            continue  # not a plain file name (never followed as a path): left as it is
        if filename not in names and filename not in gone:
            if (entity_dir / filename).exists():
                names[filename] = _load_names(entity_dir, filename, name_field)
            else:
                gone.add(filename)
        if filename in gone:
            missing[key] = filename
            continue
        have = names[filename]
        if have is not None and not (key_forms(key) & have):
            stale[key] = filename
    return {"missing": missing, "stale": stale}


def _unindexed(
    entity_dir: Path,
    kept_files: Set[str],
    name_field: str,
) -> Dict[str, str]:
    """``key -> file`` for each record file no kept entry points at (its own name, under the key
    its extractor uses: ``index_keys.index_key``)."""
    from src.utils.entity_records import is_record_file, load_record

    added: Dict[str, str] = {}
    for f in sorted(entity_dir.glob("*.json")):
        if not is_record_file(f) or f.name in kept_files:
            continue
        data = load_record(f, "cleanup_indexes")
        name = (data.get(name_field) or data.get("name")) if data else None
        key = index_key(entity_dir.name, name) if isinstance(name, str) else ""
        if key:
            added[key] = f.name
    return added


def _apply(
    index_file: Path,
    remove: Dict[str, Any],
    add: Dict[str, str],
) -> bool:
    """Write the judged removals / additions under the index's lock on a fresh read. An entry is
    removed only if it still holds the value judged; an addition never replaces an entry. True when
    written (or nothing to write); False (alerted) when the write failed."""
    from src.utils.file_lock import locked_json
    from src.utils.stop_cause import RecordCorrupt

    try:
        with locked_json(index_file) as (fresh, save):
            if not isinstance(fresh, dict):
                raise RecordCorrupt(index_file, "not a JSON object")
            changed = False
            for key, filename in remove.items():
                if fresh.get(key) == filename:
                    del fresh[key]
                    changed = True
            for key, filename in add.items():
                if key not in fresh:
                    fresh[key] = filename
                    changed = True
            if not changed:
                return True
            if save(fresh):
                return True
            reason = "the write guard refused the save"
    except (OSError, RecordCorrupt) as e:
        reason = type(e).__name__
    observe_error(
        "dedup",
        "index_cleanup_write_failed",
        entity=index_file.parent.name,
        reason=reason,
        note="the index was NOT rewritten (nothing was lost: it is as it was); check the "
        "disk and the index file, then re-run the cleanup",
    )
    return False


def _read_index(index_file: Path) -> Optional[Dict[str, Any]]:
    """The index, or None (alerted) when it is unreadable: that entity is skipped."""
    from src.extraction._entity_common import load_json_index
    from src.utils.stop_cause import RecordCorrupt

    try:
        return load_json_index(index_file)
    except (
        RecordCorrupt
    ) as e:  # EntityFileCorrupt is one; already alerted by the loader
        observe_error(
            "dedup",
            "index_cleanup_skipped",
            entity=index_file.parent.name,
            reason=type(e).__name__,
            note="this entity's index is unreadable, so its cleanup was skipped (the other "
            "entities went on); restore the index from its last S3 version (the bucket is "
            "versioned), then re-run the cleanup",
        )
        return None


# A cleanup that would remove more than this share of a large index is refused: that is a partial
# download or a wrong directory, not stale entries (the shared index would lose names for good).
MAX_REMOVED_FRACTION = 0.2
# No setting may allow more than this share (a --max-removed-fraction of 1.0 would switch the guard
# off); an index losing EVERY entry is refused whatever its size.
MAX_REMOVED_FRACTION_CAP = 0.5
_GUARD_MIN_ENTRIES = 50  # a small index may legitimately lose most of its entries


def clamp_fraction(value: Any) -> float:
    """``value`` as a share between 0.0 and ``MAX_REMOVED_FRACTION_CAP`` (junk: the default)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return MAX_REMOVED_FRACTION
    if number != number:  # NaN
        return MAX_REMOVED_FRACTION
    return min(max(number, 0.0), MAX_REMOVED_FRACTION_CAP)


def _mass_removal(removed: int, total: int, max_fraction: float) -> bool:
    if total and removed >= total:
        return True  # every entry: a wrong directory or a failed download, whatever the size
    return total >= _GUARD_MIN_ENTRIES and removed > total * clamp_fraction(
        max_fraction
    )


def _refuse_mass_removal(
    entity_dir: Path, removed: int, entries: int, max_fraction: float
) -> None:
    observe_error(
        "dedup",
        "index_cleanup_refused",
        entity=entity_dir.name,
        removed=removed,
        entries=entries,
        note="the cleanup would remove more than "
        f"{int(clamp_fraction(max_fraction) * 100)}% (or all) of this index, which looks like missing record files "
        "(an incomplete download or the wrong directory), so NOTHING was written; check "
        "the entity directory against S3, then re-run (the CLI has --max-removed-fraction)",
    )


def _say_cleanup(entity_dir: Path, stats: Dict[str, Any], dry_run: bool) -> None:
    observe(
        "dedup",
        "index_cleanup",
        status="ok",
        entity=entity_dir.name,
        dry_run=dry_run,
        original=stats["original"],
        removed_stale=stats["removed_stale"],
        removed_missing=stats["removed_missing"],
        added=stats["added"],
        note="dry run: nothing was written" if dry_run else "index cleaned",
    )


def _plan(entity_dir: Path, index: Dict[str, Any], name_field: str) -> tuple:
    """(entries to remove, entries to add, stats) for an index."""
    judged = _judge(entity_dir, index, name_field)
    remove = {**judged["missing"], **judged["stale"]}
    kept_files = {v for k, v in index.items() if k not in remove and isinstance(v, str)}
    add = _unindexed(entity_dir, kept_files, name_field)
    stats: Dict[str, Any] = {
        "original": len(index),
        "cleaned": len(index) - len(remove) + len(add),
        "removed_stale": len(judged["stale"]),
        "removed_missing": len(judged["missing"]),
        "added": len(add),
    }
    return remove, add, stats


def _write_plan(
    index_file: Path, remove: dict, add: dict, total: int, max_fraction: float
) -> bool:
    """Write the plan; False (alerted) when it was refused as a mass removal or the write failed."""
    if _mass_removal(len(remove), total, max_fraction):
        _refuse_mass_removal(index_file.parent, len(remove), total, max_fraction)
        return False
    return _apply(index_file, remove, add) if (remove or add) else True


def cleanup_index(
    entity_dir: Path,
    name_field: str,
    dry_run: bool,
    max_fraction: float = MAX_REMOVED_FRACTION,
) -> dict:
    """Clean one entity's index.json. Returns stats (``skipped`` when there is no index or it is
    unreadable; ``error`` when the write failed or was refused as a mass removal)."""
    index_file = entity_dir / "index.json"
    if not index_file.exists():
        return {"skipped": True}
    index = _read_index(index_file)
    if index is None:
        return {"skipped": True, "error": True}
    remove, add, stats = _plan(entity_dir, index, name_field)
    if not dry_run and not _write_plan(
        index_file, remove, add, len(index), max_fraction
    ):
        stats["error"] = True
    _say_cleanup(entity_dir, stats, dry_run)
    return stats


def clean_entity_indexes(
    output_root: Path, dry_run: bool, max_fraction: float = MAX_REMOVED_FRACTION
) -> List[dict]:
    """``cleanup_index`` for every entity under ``output_root``; one entity's failure never stops
    the others. The stats of each entity that has an index."""
    out: List[dict] = []
    for entity, name_field in ENTITIES:
        entity_dir = Path(output_root) / entity
        if not entity_dir.exists():
            continue
        stats = cleanup_index(entity_dir, name_field, dry_run, max_fraction)
        if not stats.get("skipped") or stats.get("error"):
            out.append({"entity": entity, **stats})
    return out


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description="Clean stale index.json entries")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the cleaned indexes (default: report only)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report only (the default; kept so existing command lines work)",
    )
    parser.add_argument("--output-root", type=Path, default=Path("output"))
    parser.add_argument(
        "--max-removed-fraction",
        type=clamp_fraction,
        default=MAX_REMOVED_FRACTION,
        help="refuse to write an index that would lose more than this share of its entries "
        f"(clamped to 0.0-{MAX_REMOVED_FRACTION_CAP}; an index losing every entry is always refused)",
    )
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run exclude each other")

    failed = False
    for stats in clean_entity_indexes(
        args.output_root, dry_run=not args.apply, max_fraction=args.max_removed_fraction
    ):
        failed = failed or bool(stats.get("error"))
        if stats.get("skipped"):
            continue
        logger.info(
            "%s%s: %d → %d entries (removed %d stale, %d missing; added %d)",
            "" if args.apply else "[DRY RUN] ",
            stats["entity"],
            stats["original"],
            stats["cleaned"],
            stats["removed_stale"],
            stats["removed_missing"],
            stats["added"],
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

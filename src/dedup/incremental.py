"""Incremental dedup support — track last run time, identify new files."""

import logging
import time
from pathlib import Path
from typing import Optional, Set

logger = logging.getLogger(__name__)

# Non-record artifacts written into entity dirs (analysis + dedup passes). Kept in sync with
# phase2_extract._count_entity_dir — these must NOT be treated as records (they are rewritten every
# run, so an mtime filter would otherwise count them as "new" and silently zero all comparisons).
_NON_RECORD_STEMS = {
    "index",
    "duplicate_report",
    "related_groups_report",
    "not_duplicates",
    "not_related",
    "not_people",
    "review_queue",
    "coords",
    "surname_frequency_suggestions",
}


def _dedup_run_table():
    """The cache table that holds the ``dedup_run#`` rows in AWS mode, else None (a local run has
    no marker: every record counts as new)."""
    from src.utils.aws_clients import cache_table_or_none

    return cache_table_or_none()


def _observe_dedup_run_failure(event: str, entity_type: str, e: Exception) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "dedup",
        event,
        key=(entity_type, type(e).__name__),
        entity_type=entity_type,
        error=type(e).__name__,
        note="the last-dedup-run marker could not be read/written, so the incremental dedup "
        "treats the run as the first and compares every record again (costly but not wrong); "
        "check the cache table name and the task's DynamoDB permissions",
    )


def get_last_dedup_run(entity_type: str) -> Optional[float]:
    """Get the timestamp of the last dedup run for this entity type from DynamoDB."""
    try:
        table = _dedup_run_table()
        if table is None:
            return None
        resp = table.get_item(Key={"cache_key": f"dedup_run#{entity_type}"})
        item = resp.get("Item")
        if item:
            return float(item.get("timestamp", 0))
    except Exception as e:  # noqa: BLE001 - observed; None means "never ran"
        _observe_dedup_run_failure("last_run_read_failed", entity_type, e)
    return None


def set_last_dedup_run(entity_type: str) -> None:
    """Record the current timestamp as the last dedup run for this entity type."""
    try:
        table = _dedup_run_table()
        if table is None:
            return
        table.put_item(
            Item={
                "cache_key": f"dedup_run#{entity_type}",
                "timestamp": int(time.time()),
            }
        )
    except Exception as e:  # noqa: BLE001 - observed
        _observe_dedup_run_failure("last_run_write_failed", entity_type, e)


def get_new_files(entity_dir: Path, since: Optional[float]) -> Set[str]:
    """Return RECORD filenames modified after `since` timestamp. If since is None, all are 'new'.

    Excludes non-record artifacts (index/report/tracking files) that are rewritten every run — if
    they entered the set, new_files would be non-empty but hold ZERO real records, so should_compare
    would return False for every real pair and the pass would silently compare NOTHING. The skip
    set is kept in sync with phase2_extract._count_entity_dir (the single non-record definition).
    """
    if since is None:
        return set()  # No previous run — treat as full mode (empty = don't filter)
    new = set()
    for f in entity_dir.glob("*.json"):
        if f.stem in _NON_RECORD_STEMS or f.name.startswith("."):
            continue
        if f.stat().st_mtime > since:
            new.add(f.name)
    return new


def should_compare(file1: str, file2: str, new_files: Set[str]) -> bool:
    """Return True if this pair should be compared (at least one file is new)."""
    if not new_files:
        return True  # Full mode — compare all
    return file1 in new_files or file2 in new_files

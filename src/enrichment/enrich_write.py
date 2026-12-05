"""Single native write path for Phase-3 enrichment.

Enrichment previously wrote entity records via raw json.dump/write_text, bypassing the
schema contract + version stamping that extraction uses — a parallel write path that
produced un-versioned/un-contracted records (the drift this consolidates away).

`save_enriched(path, data, entity)` is the ONE path every enrichment write should use:
  1. (update case) the on-disk record was already read by the caller; stamp + lock-write it.
  2. inject_metadata(data, entity) — stamps the entity's _schema_version + _last_updated.
  3. write_json_with_lock — atomic, lock-guarded (also re-stamps defensively).

For the read-modify-save case, use `update_enriched(path, entity, mutate)` which reads the
existing record under the schema contract (read_for_update: future-schema records skipped,
older best-effort), applies the caller's mutate(record), stamps, and lock-writes.
"""

from __future__ import annotations

import enum
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)


def save_enriched(path: Path, data: Dict[str, Any], entity: str) -> bool:
    """Stamp the entity's schema version + atomically lock-write a (new or fully-built)
    enrichment record. Use for records the caller constructed in full. Returns False if the write
    guard refused it (alerted centrally)."""
    from src.schemas import inject_metadata
    from src.utils.file_lock import write_json_with_lock

    inject_metadata(data, entity=entity)
    return bool(write_json_with_lock(path, data, entity=entity))


class UpdateResult(enum.Enum):
    """Why `update_enriched` did or did not write. Truthy ONLY for WRITTEN, so callers that treat
    the result as the old bool keep working."""

    WRITTEN = "written"
    MISSING = "missing"  # no record on disk (nothing to update)
    FUTURE_SCHEMA = (
        "future_schema"  # stamped by a newer schema than this code: left untouched
    )
    REFUSED = "refused"  # the central write guard refused the record (alerted there)

    def __bool__(self) -> bool:
        return self is UpdateResult.WRITTEN


def _skipped(result: UpdateResult, path: Path, entity: str) -> UpdateResult:
    """A not-written outcome that the guard has not already alerted: say why and what to do."""
    from src.utils.observe import observe_warn_counted

    note = {
        UpdateResult.MISSING: "the record to enrich does not exist; check the entity index "
        "points at a real file (re-run the extraction step that creates it)",
        UpdateResult.FUTURE_SCHEMA: "the record carries a newer _schema_version than this "
        "code; deploy the newer code (or re-extract) before enriching it",
    }.get(result)
    if note:
        observe_warn_counted(
            "enrich_write",
            f"update_{result.value}",
            key=(entity, result.value),
            file=path.name,
            entity=entity,
            note=note,
        )
    return result


def update_enriched(
    path: Path,
    entity: str,
    mutate: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
) -> UpdateResult:
    """Read an existing entity record under the schema contract, apply `mutate`, stamp, and
    lock-write. Returns an `UpdateResult` (truthy only when WRITTEN): MISSING, FUTURE_SCHEMA
    (skipped) or REFUSED (the write guard said why) are told apart and the first two are alerted.

    `mutate(record)` edits the record in place (or returns a new one); the schema version is
    stamped automatically after — callers must NOT hand-roll inject_metadata.
    """
    from src.schemas import entity_version, inject_metadata
    from src.schemas.schema_contract import read_for_update
    from src.utils.file_lock import locked_json

    target = entity_version(entity)
    with locked_json(path) as (record, save):
        # existence is decided under the lock: a check before it raced a concurrent delete/create
        if not path.exists():
            return _skipped(UpdateResult.MISSING, path, entity)
        record, skip = read_for_update(record, target, logger, path.name)
        if skip:
            return _skipped(UpdateResult.FUTURE_SCHEMA, path, entity)
        result = mutate(record)
        out = result if isinstance(result, dict) else record
        inject_metadata(out, entity=entity)
        # False = the write guard refused it (said by the guard): not written
        return UpdateResult.WRITTEN if save(out) else UpdateResult.REFUSED

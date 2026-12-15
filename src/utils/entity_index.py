"""Build entity name→ID indexes from filenames without reading file contents.

Local mode: glob directory for *.json, parse name and ID from filename or index.json.
AWS mode: S3 list_objects, parse name and ID from S3 keys.

All extraction modules that need cross-referencing (casualties, supplemental,
equipment, logistics) should use these functions instead of scanning and parsing
every JSON file.
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.schemas import ULID_BODY
from src.utils.aws_clients import is_s3_not_found

logger = logging.getLogger(__name__)

# Files to skip when building indexes
_SKIP_FILES = frozenset(
    [
        "index.json",
        "duplicate_report.json",
        "not_duplicates.json",
        "not_related.json",
        ".processed_events.json",
        "related_groups_report.json",
        "review_queue.json",
    ]
)

# A full 26-char ULID at the end of the stem (a truncated id is NOT an entity id: the record is
# read instead). ``(?![\s\S])`` not ``$``: see src.schemas.ULID_PATTERN.
_ULID_SUFFIX = re.compile(rf"_({ULID_BODY})(?![\s\S])")


# the 8-character id tail new files carry (``entity_id_suffix``): part of the file name, never of
# the entity's name
_ID_TAIL8 = re.compile(r"_[0-9A-HJKMNP-TV-Z]{8}(?![\s\S])")


def strip_id_tail(stem: str) -> str:
    """A file stem without its entity-id tail (the full 26-character ULID or the 8-character
    ``entity_id_suffix``): ``Aachen_01HZABCD`` -> ``Aachen``."""
    stem = _ULID_SUFFIX.sub("", stem)
    return _ID_TAIL8.sub("", stem)


def _parse_filename(stem: str) -> tuple[str, Optional[str]]:
    """Extract (name, id_or_none) from a filename stem.

    Handles two patterns:
      'dwight d. eisenhower'          → ('dwight d. eisenhower', None)
      '105mm_Field_Gun_<26-char ULID>' → ('105mm Field Gun', '<ULID>')
    """
    match = _ULID_SUFFIX.search(stem)
    if match:
        name = stem[: match.start()].replace("_", " ").strip()
        return name, match.group(1)
    # an 8-character id tail is no id (the id is read from the file) and no part of the name
    return strip_id_tail(stem).replace("_", " ").strip(), None


def build_name_index(
    entity_dir: Path,
    id_field: str,
    name_field: str = "name",
) -> Dict[str, str]:
    """Build name→ID index from local files.

    Prefers ``index.json`` (fast, single read) but validates it: if a large
    share of its entries point to files that no longer exist (a stale index),
    it is abandoned in favor of a content scan that reads each entity file's
    authoritative ``name``/ID fields. This prevents the silent match-rate
    collapse seen when an index.json drifts from the files on disk.

    Args:
        entity_dir: Path to entity directory (e.g., output/people/)
        id_field: ID field name (e.g., 'PersonID')
        name_field: Name field to read from file contents (default 'name').

    Returns:
        Dict mapping lowercase name → entity ID
    """
    if not entity_dir.exists():
        return {}

    index_file = entity_dir / "index.json"
    if index_file.exists() and not _index_json_is_stale(entity_dir, index_file):
        return _build_from_index_json(entity_dir, index_file, id_field)

    # No index, or a stale one: read authoritative name/ID from file contents.
    return _build_from_contents(entity_dir, id_field, name_field)


# If more than this fraction of index.json entries point to missing files, the
# index is treated as stale and rebuilt from file contents.
_STALE_INDEX_THRESHOLD = 0.2


def _index_json_is_stale(entity_dir: Path, index_file: Path) -> bool:
    """True if too many index.json entries point to files that don't exist."""
    try:
        raw = json.loads(index_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return True
    if not raw:
        return True
    missing = sum(
        1 for filename in raw.values() if not (entity_dir / filename).exists()
    )
    return missing / len(raw) > _STALE_INDEX_THRESHOLD


def _build_from_contents(
    entity_dir: Path, id_field: str, name_field: str
) -> Dict[str, str]:
    """Build name→ID by reading each entity file's name/ID fields.

    Authoritative but slower: reads every file. Used when no index.json exists
    or the existing one is stale. The in-file ``name`` field is preferred over
    the filename stem (stems drop punctuation/casing and can be ambiguous).
    """
    index: Dict[str, str] = {}
    failed: List[str] = []
    for f in sorted(entity_dir.glob("*.json")):
        if f.name in _SKIP_FILES:
            continue
        name, entity_id = _name_and_id_from_file(f, id_field, name_field, failed)
        if entity_id and name:
            index.setdefault(name.lower(), entity_id)
    _say_failures(str(entity_dir), failed)
    logger.debug(
        "Built %s index from file contents: %d entries", entity_dir.name, len(index)
    )
    return index


def _id_of(data: Any, id_field: str) -> Optional[str]:
    """The entity id in a record (people groups also spell it ``GroupID``)."""
    if not isinstance(data, dict):
        return None
    return data.get(id_field) or data.get("GroupID")


def _read_json(filepath: Path, failed: List[str]) -> Any:
    """A record's JSON object, or None (its name noted in ``failed``) when it cannot be read. A
    corrupt stored record is also reported through the ONE corrupt-record path
    (``entity_records.report_corrupt``), so the book is held at the end of the run."""
    from src.utils.entity_records import is_record_file, read_record, report_corrupt
    from src.utils.stop_cause import RecordCorrupt

    try:
        data = read_record(filepath)
        if not isinstance(data, dict):
            raise RecordCorrupt(filepath, "not a dict")
        return data
    except RecordCorrupt as e:
        failed.append(f"{filepath.name}:corrupt")
        if is_record_file(filepath):
            report_corrupt(filepath, "entity_index", e)
        return None
    except OSError as e:
        failed.append(f"{filepath.name}:{type(e).__name__}")
        return None


class EntityIndexIncomplete(RuntimeError):
    """The name index has holes (records that could not be read): building on it would mint
    duplicate ULIDs, so the build stops instead of returning a partial index."""


def _say_failures(where: str, failed: List[str], fatal: bool = True) -> None:
    """ONE alert per index build that could not read some records: those names are missing from
    the index, so find-or-create would mint a DUPLICATE entity (a new ULID) for each of them.

    ``fatal``: raise ``EntityIndexIncomplete`` after the alert when a record failed for a reason
    other than corruption. A corrupt record is already reported through the corrupt-record path
    (the book is held at the end of the run), so it keeps the partial index; a transient read
    error (OSError, S3) has no such hold and would silently mint duplicates. ``fatal=False`` is
    for the index.json read, which falls back to a complete rebuild from the listing.
    """
    if not failed:
        return
    from src.utils.observe import observe_error

    observe_error(
        "entity_index",
        "read_failed",
        where=where,
        count=len(failed),
        first=failed[0][:120],
        note=(
            "Records could not be read while building the name index, so they are missing "
            "from it and a later find-or-create can create DUPLICATES of them. Repair or "
            "remove the unreadable files (first one named), then re-run the step; run the "
            "dedup step if duplicates were already created"
        ),
    )
    if fatal and any(not f.endswith(":corrupt") for f in failed):
        raise EntityIndexIncomplete(
            f"{len(failed)} record(s) unreadable under {where}; first: {failed[0][:120]}"
        )


def _missing(path: Path) -> bool:
    """The file does not exist (only ``FileNotFoundError``: ``is_file`` also says False for a
    file it may not stat, which would hide a real read failure)."""
    try:
        path.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False  # exists but cannot be checked: read it, and fail loudly there
    return False


def _say_stale(entity_dir: Path, stale: List[str]) -> None:
    """ONE counted warning per directory whose index.json names files that do not exist."""
    if not stale:
        return
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "entity_index",
        "stale_entries",
        key=(entity_dir.name,),
        dir=entity_dir.name,
        entries=len(stale),
        first=stale[0][:120],
        note="index.json lists files that do not exist (their records were deleted by a purge "
        "or merge); they were skipped (no record is missing). Remove those entries from the "
        "directory's index.json (first one named) so the warning stops",
    )


def _name_and_id_from_file(
    filepath: Path, id_field: str, name_field: str, failed: List[str]
) -> tuple[Optional[str], Optional[str]]:
    """Return (name, id) for an entity file, falling back to the filename stem (an unreadable
    file is noted in ``failed``)."""
    data = _read_json(filepath, failed)
    entity_id = _id_of(data, id_field)
    name = data.get(name_field) if isinstance(data, dict) else None
    if not entity_id or not name:
        stem_name, stem_id = _parse_filename(filepath.stem)
        name = name or stem_name
        entity_id = entity_id or stem_id
    return name, entity_id


def _build_from_index_json(
    entity_dir: Path, index_file: Path, id_field: str
) -> Dict[str, str]:
    """Build name→ID from index.json + filename parsing."""
    try:
        raw = json.loads(index_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        _say_failures(
            str(index_file), [f"{index_file.name}:{type(e).__name__}"], fatal=False
        )
        return _build_from_filenames(entity_dir, id_field)

    index: Dict[str, str] = {}
    failed: List[str] = []
    stale: List[str] = []
    for name, filename in raw.items():
        if not isinstance(filename, str) or _missing(entity_dir / filename):
            # the index names a file that is not there (deleted by a purge / merge): there is no
            # record to miss, so it is no hole in the index - skipped, said once below. Any
            # other read problem (permissions, I/O) stays a failure that stops the build.
            stale.append(str(filename))
            continue
        stem = Path(filename).stem
        _, file_id = _parse_filename(stem)
        if file_id:
            index.setdefault(name.lower(), file_id)
        else:
            # ID not in filename — must read the file
            entity_id = _id_of(_read_json(entity_dir / filename, failed), id_field)
            if entity_id:
                index.setdefault(name.lower(), entity_id)
    _say_failures(str(entity_dir), failed)
    _say_stale(entity_dir, stale)

    logger.debug(
        "Built %s index from index.json: %d entries", entity_dir.name, len(index)
    )
    return index


def _build_from_filenames(entity_dir: Path, id_field: str) -> Dict[str, str]:
    """Build name→ID by parsing filenames, reading files only when needed."""
    index: Dict[str, str] = {}
    needs_read = []

    for f in sorted(entity_dir.glob("*.json")):
        if f.name in _SKIP_FILES:
            continue
        name, file_id = _parse_filename(f.stem)
        if file_id:
            index.setdefault(name.lower(), file_id)
        else:
            needs_read.append((name, f))

    # Read files only for entries without IDs in filename
    failed: List[str] = []
    for name, f in needs_read:
        entity_id = _id_of(_read_json(f, failed), id_field)
        if entity_id:
            index.setdefault(name.lower(), entity_id)
    _say_failures(str(entity_dir), failed)

    logger.debug(
        "Built %s index from filenames: %d entries (%d needed file read)",
        entity_dir.name,
        len(index),
        len(needs_read),
    )
    return index


def build_name_index_s3(
    s3_client,
    bucket: str,
    prefix: str,
    id_field: str,
) -> Dict[str, str]:
    """Build name→ID index from S3 keys without downloading files.

    For entity types with IDs in filenames (equipment), this is pure listing.
    For others (people, places, groups), downloads only index.json.

    Args:
        s3_client: boto3 S3 client
        bucket: S3 bucket name
        prefix: S3 prefix (e.g., 'output/people/')
        id_field: ID field name (e.g., 'PersonID')

    Returns:
        Dict mapping lowercase name → entity ID
    """
    # Try index.json first (single S3 GET)
    index_key = f"{prefix}index.json"
    try:
        resp = s3_client.get_object(Bucket=bucket, Key=index_key)
        raw = json.loads(resp["Body"].read())
        return _build_from_s3_index_json(raw, s3_client, bucket, prefix, id_field)
    except Exception as e:  # noqa: BLE001 - fall back to the listing
        if not is_s3_not_found(e):  # no index yet is normal: the listing is the index
            _say_failures(
                f"s3://{bucket}/{index_key}",
                [f"index.json:{type(e).__name__}"],
                fatal=False,  # the listing below rebuilds the index
            )

    # Fall back to listing keys
    return _build_from_s3_listing(s3_client, bucket, prefix, id_field)


def _build_from_s3_index_json(
    raw: dict, s3_client, bucket: str, prefix: str, id_field: str
) -> Dict[str, str]:
    """Build name→ID from S3 index.json + filename parsing."""
    index: Dict[str, str] = {}
    needs_read = []

    for name, filename in raw.items():
        stem = Path(filename).stem
        _, file_id = _parse_filename(stem)
        if file_id:
            index.setdefault(name.lower(), file_id)
        else:
            needs_read.append((name, f"{prefix}{filename}"))

    _read_s3_ids(s3_client, bucket, prefix, needs_read, id_field, index)

    logger.debug(
        "Built S3 index from index.json: %d entries (%d needed file read)",
        len(index),
        len(needs_read),
    )
    return index


def _read_s3_ids(
    s3_client, bucket: str, prefix: str, needs_read: list, id_field: str, index: dict
) -> None:
    """Add the id of each (name, key) record that has none in its file name, reading it from
    S3; the records that cannot be read are said once (``_say_failures``)."""
    failed: List[str] = []
    for name, key in needs_read:
        try:
            resp = s3_client.get_object(Bucket=bucket, Key=key)
            entity_id = _id_of(json.loads(resp["Body"].read()), id_field)
        except Exception as e:  # noqa: BLE001 - one record: noted, the build goes on
            failed.append(f"{key.rsplit('/', 1)[-1]}:{type(e).__name__}")
            continue
        if entity_id:
            index.setdefault(name.lower(), entity_id)
    _say_failures(f"s3://{bucket}/{prefix}", failed)


def _build_from_s3_listing(
    s3_client, bucket: str, prefix: str, id_field: str
) -> Dict[str, str]:
    """Build name→ID from S3 key listing."""
    index: Dict[str, str] = {}
    needs_read = []

    for page in s3_client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=prefix
    ):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            filename = key.split("/")[-1]
            if filename in _SKIP_FILES or not filename.endswith(".json"):
                continue
            stem = Path(filename).stem
            name, file_id = _parse_filename(stem)
            if file_id:
                index.setdefault(name.lower(), file_id)
            else:
                needs_read.append((name, key))

    _read_s3_ids(s3_client, bucket, prefix, needs_read, id_field, index)

    logger.debug(
        "Built S3 index from listing: %d entries (%d needed file read)",
        len(index),
        len(needs_read),
    )
    return index

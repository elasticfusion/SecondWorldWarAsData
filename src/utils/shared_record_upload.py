"""Upload a shared entity record without overwriting another task's change to it (D27).

Phase tasks for different books may run at once. A record several books mention (a person, unit,
place, equipment or bibliography record, and each directory's ``index.json``) is edited on each
task's local copy and uploaded whole, so the later upload used to win. Now:

  1. the record's lock is taken (``record_lock``): one writer at a time;
  2. if the stored copy still has the ETag this task last downloaded or uploaded, the file is
     uploaded;
  3. otherwise another task changed it: the stored copy, the BASE (this task's copy as of its last
     download or upload) and this task's file are merged three ways (``record_merge``) and the
     result uploaded. The task's own file is not touched (the phase may be editing it); its ETag is
     dropped, so its next upload merges again.

Every upload is conditional on the ETag it read (``If-Match``; ``If-None-Match`` for a new record),
so a lock that expired mid-write, or a writer that does not take the lock, is caught and the merge
is redone (up to ``ATTEMPTS`` times). Every other key is a plain upload.
"""

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

from src.utils.aws_clients import is_s3_not_found
from src.utils.observe import observe, observe_error
from src.utils.record_lock import RecordLockTimeout, record_lock
from src.utils.record_merge import merge_records

logger = logging.getLogger(__name__)

SHARED_RECORD_DIRS = frozenset(
    {"people", "people_groups", "places", "equipment", "bibliography"}
)
ATTEMPTS = 3
MAX_MERGE_BYTES = (
    50_000_000  # both copies together: more is not merged (alerted), memory-bound
)
# the id field that says which entity a record is: two records with different ones are not one
PRIMARY_IDS = ("PersonID", "GroupID", "PlaceID", "EquipmentID", "BibliographyID")


class RecordConflict(RecordLockTimeout):
    """The stored record kept changing under the upload for ``ATTEMPTS`` attempts. Handled like a
    held lock: alerted where it happens, the record is retried, the other records still go.
    """


def is_shared_record(key: str) -> bool:
    """``output/<shared dir>/<name>.json``: one level, no hidden or sidecar files."""
    parts = key.split("/")
    return (
        len(parts) == 3
        and parts[0] == "output"
        and parts[1] in SHARED_RECORD_DIRS
        and parts[2].endswith(".json")
        and not parts[2].startswith(".")
    )


def base_path(base_root: Path, key: str) -> Path:
    return base_root / key


def snapshot_base(base_root: Path, key: str, data: bytes) -> None:
    """Keep ``data`` as the base copy of ``key``: the bytes this task downloaded, or last uploaded
    (never a re-read of a file the phase may have changed since). Written atomically."""
    try:
        dest = base_path(base_root, key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except OSError as e:
        observe(
            "record_lock",
            "base_not_kept",
            status="warn",
            note="the base copy of a shared record could not be kept, so its next upload merges "
            "without it: a field this task removed may come back. Check the task's disk space",
            error=type(e).__name__,
        )


def _load(raw: bytes) -> Optional[Dict[str, Any]]:
    """The JSON object in ``raw``, or None (not JSON, not an object, or nested too deep)."""
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


_CHANGED_CODES = ("PreconditionFailed", "412", "ConditionalRequestConflict")


def _head_etag(s3: Any, bucket: str, key: str) -> Optional[str]:
    """The stored object's ETag, or None when it does not exist."""
    try:
        return s3.head_object(Bucket=bucket, Key=key)["ETag"]
    except Exception as e:  # noqa: BLE001 - only "not there" is an answer
        if is_s3_not_found(e):
            return None
        raise


def _put(s3: Any, bucket: str, key: str, body: bytes, stored_etag: Optional[str]):
    """The conditional upload: its new ETag, or None when the stored record changed (412)."""
    cond = {"IfMatch": stored_etag} if stored_etag else {"IfNoneMatch": "*"}
    try:
        return s3.put_object(
            Bucket=bucket, Key=key, Body=body, ContentType="application/json", **cond
        )["ETag"]
    except Exception as e:  # noqa: BLE001 - only a failed condition is retried
        response = getattr(e, "response", None)
        error = response.get("Error") if isinstance(response, dict) else None
        code = error.get("Code", "") if isinstance(error, dict) else ""
        if code in _CHANGED_CODES or is_s3_not_found(e):
            return None  # changed or removed since we read it: read again
        raise


def _different_entities(stored: Dict[str, Any], ours: Dict[str, Any], key: str) -> bool:
    for f in PRIMARY_IDS:
        if stored.get(f) and ours.get(f) and stored[f] != ours[f]:
            observe_error(
                "record_lock",
                "key_collision",
                note=f"two different records share this file name ({f} differs), so this task's "
                "record replaced the stored one. Restore the stored version from the S3 version "
                "history of this key and give one of the records its own file name",
                record=key,
            )
            return True
    return False


def _merged_body(
    s3: Any, bucket: str, key: str, ours_raw: bytes, base_root: Path
) -> Optional[bytes]:
    """The three-way merge as JSON bytes: b"" when the stored copy already holds everything; None
    when it cannot be merged (said here: the caller then replaces the stored copy, as before).
    """
    stored_raw = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    if len(stored_raw) + len(ours_raw) > MAX_MERGE_BYTES:
        stored = ours = None
    else:
        stored, ours = _load(stored_raw), _load(ours_raw)
    if ours is None or stored is None:
        observe_error(
            "record_lock",
            "not_mergeable",
            note="the stored or the local copy of a shared record is not a JSON object, so they "
            "were not merged and the local copy replaced the stored one. Restore the stored "
            "version from the S3 version history of this key if it was the good one",
            record=key,
        )
        return None
    if _different_entities(stored, ours, key):
        return None
    base_file = base_path(base_root, key)
    base = _load(base_file.read_bytes()) if base_file.exists() else None
    try:
        merged, conflicts = merge_records(base, stored, ours)
    except RecursionError:
        observe_error(
            "record_lock",
            "not_mergeable",
            note="a shared record is nested too deeply to merge, so the local copy replaced the "
            "stored one. Restore the stored version from the S3 version history of this key",
            record=key,
        )
        return None
    if conflicts:
        observe(
            "record_lock",
            "conflict",
            record=key,
            fields=len(conflicts),
            first=";".join(conflicts[:5]),
            note="both tasks changed these fields differently; this task's value was kept",
        )
    if merged == stored:
        return b""
    return json.dumps(merged, indent=2, ensure_ascii=False).encode("utf-8")


def _unchanged_since_upload(
    local_bytes: bytes, key: str, etags: Dict[str, str], base_root: Path
) -> bool:
    """True when the file is byte for byte what this task last uploaded (no new version needed)."""
    base_file = base_path(base_root, key)
    return (
        bool(etags.get(key))
        and base_file.exists()
        and base_file.read_bytes() == local_bytes
    )


def _merge_upload(
    s3: Any, bucket: str, key: str, ours_raw: bytes, stored_etag: str, base_root: Path
) -> Optional[str]:
    """The stored copy changed since this task's: merge, upload. The outcome, or None (retry)."""
    body = _merged_body(s3, bucket, key, ours_raw, base_root)
    if body == b"":
        return "unchanged"
    new = _put(s3, bucket, key, body if body is not None else ours_raw, stored_etag)
    if new is None:
        return None
    return "merged" if body is not None else "replaced"


def _attempt(
    s3: Any, bucket: str, local: Path, key: str, etags: Dict[str, str], base_root: Path
) -> Optional[str]:
    """One read-merge-write. The outcome, or None when the stored record changed under the write."""
    ours_raw = local.read_bytes()
    if _unchanged_since_upload(ours_raw, key, etags, base_root):
        return "unchanged"
    stored_etag = _head_etag(s3, bucket, key)
    if stored_etag is None or etags.get(key) == stored_etag:
        new = _put(s3, bucket, key, ours_raw, stored_etag)
        if new is None:
            return None
        etags[key] = new
        snapshot_base(base_root, key, ours_raw)
        return "uploaded"
    outcome = _merge_upload(s3, bucket, key, ours_raw, stored_etag, base_root)
    if outcome:
        etags.pop(
            key, None
        )  # our file lacks the other task's changes: the next upload merges
        snapshot_base(base_root, key, ours_raw)
    return outcome


def upload_record(
    s3: Any,
    bucket: str,
    table: Any,
    local: Path,
    key: str,
    etags: Dict[str, str],
    base_root: Path,
    wait_s: Optional[float] = None,
) -> str:
    """Upload ``local`` to ``key`` under the record's lock. ``etags`` maps key -> the ETag this
    task last downloaded or uploaded (kept up to date here); ``base_root`` holds each record's
    base copy. Returns "uploaded", "merged" (another task's change was kept), "unchanged" (the
    stored copy already held everything) or "replaced" (it could not be merged: alerted). Raises
    ``RecordLockTimeout`` (alerted), ``RecordConflict`` (alerted) or the S3 / table error.
    """
    started = time.monotonic()
    with record_lock(table, key, wait_s):
        for _ in range(ATTEMPTS):
            outcome = _attempt(s3, bucket, local, key, etags, base_root)
            if outcome:
                break
        else:
            observe_error(
                "record_lock",
                "conflict_retries",
                note=f"the stored record changed {ATTEMPTS} times while this task uploaded it "
                "(a writer that does not take the lock?); the upload is retried at the next sync",
                record=key,
            )
            raise RecordConflict(key)
    if outcome != "uploaded":
        observe(
            "record_lock",
            outcome,
            record=key,
            seconds=round(time.monotonic() - started, 2),
        )
    return outcome

"""Upload a shared entity record without overwriting another task's change to it (D27).

Phase tasks for different books may run at once. A record several books mention (a person, unit,
place, equipment, bibliography, map or supplemental record, and each directory's ``index.json``) is
edited on each
task's local copy and uploaded whole, so the later upload used to win. Now:

  1. the record's lock is taken (``record_lock``): one writer at a time;
  2. if the stored copy still has the ETag this task last downloaded or uploaded, the file is
     uploaded;
  3. otherwise another task changed it: the stored copy, the BASE (this task's copy as of its last
     download or upload) and this task's file are merged three ways (``record_merge``) and the
     result uploaded. The task's own file is not touched (the phase may be editing it); its ETag is
     dropped, so its next upload merges again.

A copy that cannot be merged safely (two different entities on one file name, a copy that is not a
JSON object or too big, a ``_schema_version`` the merge refuses) never replaces the stored one: the
stored record is the data worth keeping, so the local copy is held under ``needs-review/`` (outcome
"quarantined", alerted) for the operator.

Every upload is conditional on the ETag it read (``If-Match``; ``If-None-Match`` for a new record),
so a lock that expired mid-write, or a writer that does not take the lock, is caught and the merge
is redone (up to ``ATTEMPTS`` times). Every other key is a plain upload.
"""

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from src.utils.aws_clients import is_s3_not_found
from src.utils.observe import observe, observe_error, observe_warn_counted
from src.utils.record_lock import LEASE_MAX_S, RecordLockTimeout, record_lock
from src.utils.record_merge import merge_records

logger = logging.getLogger(__name__)

# maps and supplemental too (TODO gap 28): a map's references and a book's supplemental
# materials are appended by several book tasks (a map image file, output/maps/files/..., is one
# level deeper and stays a plain upload)
SHARED_RECORD_DIRS = frozenset(
    {
        "people",
        "people_groups",
        "places",
        "equipment",
        "bibliography",
        "maps",
        "supplemental",
    }
)
ATTEMPTS = 3
QUARANTINE_PREFIX = "needs-review/conflicting-shared-records/"
MAX_MERGE_BYTES = (
    50_000_000  # both copies together: more is not merged (alerted), memory-bound
)
# the id field that says which entity a record is: two records with different ones are not one
PRIMARY_IDS = (
    "PersonID",
    "GroupID",
    "PlaceID",
    "EquipmentID",
    "BibliographyID",
    "MapID",
)  # a supplemental container has no id of its own (its materials carry MaterialID)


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


class NotMergeable(Exception):
    """The stored and the local copy must not be merged or one replace the other (``reason`` is the
    alert event, ``note`` says what to do). The local copy is held aside; the stored one stays.
    """

    def __init__(self, reason: str, note: str):
        super().__init__(reason)
        self.reason, self.note = reason, note


def _check_same_entity(stored: Dict[str, Any], ours: Dict[str, Any]) -> None:
    for f in PRIMARY_IDS:
        if stored.get(f) and ours.get(f) and stored[f] != ours[f]:
            raise NotMergeable(
                "key_collision",
                f"two different records share this file name ({f} differs), so this task's "
                "record was NOT uploaded over the stored one and is held under "
                f"{QUARANTINE_PREFIX}. Give one of the two records its own file name, then "
                "re-upload the held copy",
            )


def _load_pair(
    stored_raw: bytes, ours_raw: bytes
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    stored = ours = None
    if len(stored_raw) + len(ours_raw) <= MAX_MERGE_BYTES:
        stored, ours = _load(stored_raw), _load(ours_raw)
    if ours is None or stored is None:
        raise NotMergeable(
            "not_mergeable",
            "the stored or the local copy of a shared record is not a JSON object (and not both "
            "lists), or both are too big to merge, so they were not merged; the stored copy was kept and the local "
            f"one is held under {QUARANTINE_PREFIX}. Check the held copy and merge it by hand",
        )
    return stored, ours


def _merge_or_refuse(
    base: Optional[Dict[str, Any]], stored: Dict[str, Any], ours: Dict[str, Any]
):
    try:
        return merge_records(base, stored, ours)
    except RecursionError:
        raise NotMergeable(
            "not_mergeable",
            "a shared record is nested too deeply to merge; the stored copy was kept and the "
            f"local one is held under {QUARANTINE_PREFIX}. Check the held copy",
        ) from None
    except (
        ValueError
    ) as e:  # the merge refuses (e.g. a _schema_version rule): never guess
        raise NotMergeable(
            "merge_refused",
            f"the merge refused these two copies ({str(e)[:200]}); the stored copy was kept and "
            f"the local one is held under {QUARANTINE_PREFIX}. Bring the held copy to the stored "
            "record's schema version and re-upload it",
        ) from e


def _rows_of(raw: bytes) -> Optional[list]:
    """The JSON list in ``raw``, or None (not JSON, not a list, or nested too deep)."""
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, list) else None


def _row_key(row: Any) -> str:
    return json.dumps(row, sort_keys=True, ensure_ascii=False)


def merge_rows(base: Optional[list], stored: list, ours: list) -> list:
    """Three-way merge of a shared LIST record (an append-only sink such as
    ``bibliography/review_queue.json``, owner 2026-12-10), a row being its whole JSON value: the
    stored rows in their order, less those THIS task removed (in the base, not in ours), then the
    rows this task added (in ours, not in the base) that are not already stored. A row another task
    removed is not brought back. With no base, nothing counts as removed and every row of ours that
    is not stored is added. Rows are compared by value: removing a row removes every stored row
    equal to it (an identical row another task added since is removed too), and a row repeated
    only in the base is not a removal (the base is compared as a set)."""
    base_keys = {_row_key(r) for r in base} if base is not None else set()
    ours_keys = {_row_key(r) for r in ours}
    removed = base_keys - ours_keys
    merged = [r for r in stored if _row_key(r) not in removed]
    seen = {_row_key(r) for r in merged}
    for r in ours:
        k = _row_key(r)
        if k not in seen and k not in base_keys:
            merged.append(r)
            seen.add(k)
    return merged


def _merged_rows_body(
    stored_raw: bytes, ours_raw: bytes, base_file: Path
) -> Optional[bytes]:
    """``merge_rows`` as JSON bytes when BOTH copies are lists (b"" when the stored copy already
    holds everything), else None (not a list record: the object merge decides)."""
    base_size = base_file.stat().st_size if base_file.exists() else 0
    if len(stored_raw) + len(ours_raw) + base_size > MAX_MERGE_BYTES:
        return None  # the object path holds it (too big to merge), alerted
    stored, ours = _rows_of(stored_raw), _rows_of(ours_raw)
    if stored is None or ours is None:
        return None
    base = _rows_of(base_file.read_bytes()) if base_size else None
    if base is None:
        observe_warn_counted(
            "record_lock",
            "rows_no_base",
            key=(base_file.name,),
            note="a shared list record was merged with no base copy (the one this task "
            "downloaded), so rows this task removed are kept: if they pile up, check that the "
            "download snapshots a base for this key (ecs_entrypoint _note_download)",
            record=base_file.name,
        )
    try:
        merged = merge_rows(base, stored, ours)
        body = json.dumps(merged, indent=2, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        return (
            None  # a row that cannot be compared (too deep): the object path holds it
        )
    observe(
        "record_lock",
        "rows_merged",
        status="ok",
        stored=len(stored),
        ours=len(ours),
        merged=len(merged),
        base=("none" if base is None else len(base)),
    )
    return b"" if merged == stored else body


def _merged_body(
    s3: Any, bucket: str, key: str, ours_raw: bytes, base_root: Path
) -> bytes:
    """The three-way merge as JSON bytes: b"" when the stored copy already holds everything.
    A list record is merged row by row (``merge_rows``). Raises ``NotMergeable`` when the copies
    must not be merged."""
    stored_raw = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    rows = _merged_rows_body(stored_raw, ours_raw, base_path(base_root, key))
    if rows is not None:
        return rows
    stored, ours = _load_pair(stored_raw, ours_raw)
    _check_same_entity(stored, ours)
    base_file = base_path(base_root, key)
    base = _load(base_file.read_bytes()) if base_file.exists() else None
    merged, conflicts = _merge_or_refuse(base, stored, ours)
    if conflicts:
        observe_warn_counted(
            "record_lock",
            "conflict",
            key=(key.split("/")[1] if "/" in key else key,),
            note="both tasks changed the same fields of a shared record differently and this "
            "task's value was kept, so the other task's value was discarded: compare the S3 "
            "version history of this key and restore the wrong field if the other task's was "
            "right",
            record=key,
            fields=len(conflicts),
            first=";".join(conflicts[:5]),
        )
    if merged == stored:
        return b""
    return json.dumps(merged, indent=2, ensure_ascii=False).encode("utf-8")


def _quarantine_local(s3: Any, bucket: str, key: str, ours_raw: bytes) -> str:
    """Hold this task's copy under a distinct key (content-addressed: the same copy is one object)
    and return that key. Raises the S3 error (the upload is then retried; nothing is lost).
    """
    held = f"{QUARANTINE_PREFIX}{key}.{hashlib.sha256(ours_raw).hexdigest()[:16]}"
    s3.put_object(
        Bucket=bucket, Key=held, Body=ours_raw, ContentType="application/json"
    )
    return held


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


_ALERTED: set = set()  # (record key, reason) already alerted by this process
_ALERTED_LOCK = threading.Lock()


def _alert_quarantine(refusal: NotMergeable, key: str, held: str) -> None:
    """ONE error alert per record and reason per process (a task): the sync repeats (the base
    snapshot is unchanged, so every sync re-merges) and a changed local copy of the same record are
    only counted: the repeat line carries the running count (the 1st, then every 25th) and the
    latest held copy. 108 alerts in 7 days came from one file."""
    marker = (key, refusal.reason)
    with _ALERTED_LOCK:
        first = marker not in _ALERTED
        _ALERTED.add(marker)
    if first:
        observe_error(
            "record_lock", refusal.reason, note=refusal.note, record=key, held=held
        )
    else:
        observe_warn_counted(
            "record_lock",
            "quarantine_repeat",
            key=(key, refusal.reason),
            note=f"{key} is still quarantined (held copy {held}); resolve it as in the "
            "first alert. This repeat is only counted",
            record=key,
        )


def _merge_upload(
    s3: Any, bucket: str, key: str, ours_raw: bytes, stored_etag: str, base_root: Path
) -> Optional[str]:
    """The stored copy changed since this task's: merge, upload. The outcome, or None (retry)."""
    try:
        body = _merged_body(s3, bucket, key, ours_raw, base_root)
    except NotMergeable as refusal:
        held = _quarantine_local(s3, bucket, key, ours_raw)
        _alert_quarantine(refusal, key, held)
        return "quarantined"
    if body == b"":
        return "unchanged"
    return "merged" if _put(s3, bucket, key, body, stored_etag) else None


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
    if outcome == "quarantined":
        return outcome  # nothing was uploaded: the base copy stays what it was
    if outcome:
        etags.pop(
            key, None
        )  # our file lacks the other task's changes: the next upload merges
        snapshot_base(base_root, key, ours_raw)
    return outcome


LEASE_BASE_S = 60.0
LEASE_PER_MB_S = 6.0  # a 50 MB record (the merge cap) gets 360 s


def lease_for(local: Path) -> int:
    """The record lock's lease, scaled to the record's size: a slow merge of a large record must
    not outlive its lock (another task would then write over it)."""
    try:
        mb = local.stat().st_size / 1_000_000
    except OSError:
        mb = 0.0
    return int(min(LEASE_MAX_S, LEASE_BASE_S + LEASE_PER_MB_S * mb))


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
    stored copy already held everything) or "quarantined" (it could not be merged: the stored copy
    is kept, this task's copy is held under ``QUARANTINE_PREFIX``, alerted). Raises
    ``RecordLockTimeout`` (alerted), ``RecordConflict`` (alerted) or the S3 / table error.
    """
    started = time.monotonic()
    with record_lock(table, key, wait_s, lease_s=lease_for(local)):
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

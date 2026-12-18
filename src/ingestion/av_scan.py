"""Antivirus / malicious-document scanning at the ingestion front door.

Demand-launched, binary-only. See docs/current/dataquality/AV_SCANNING_DESIGN.md.

Design contract (all enforced here):
- **Deny-by-default, binary-only**: text/markdown/html carry no practical virus risk in this
  pipeline (parsed / sent to Grok as data, never browser-rendered or executed), so a key whose
  suffix is text AND whose bytes really are text is not scanned. Everything else - any other or
  missing suffix, and a binary renamed ``.txt`` - is scanned. ``needs_scan`` is the ONE rule
  (the staging writers and the upload gate share it); a batch needing no scan skips AV entirely
  (the scan container is never launched -> zero AV cost for text-only uploads).
- **Verdict bound to the scanned bytes**: the scanner reports the ETag (and version) of the object
  it actually scanned; a file is promoted/cleared only while it still has that ETag, and the copy
  and the delete of the original are conditional on it (``CopySourceIfMatch`` / ``IfMatch``). An
  object replaced after the scan is NOT cleared: it stays and is scanned again.
- **Fail-closed**: a binary that cannot be scanned (scanner outage / error /
  timeout) is NOT allowed to advance — it is quarantined-for-review. An unscanned
  binary never reaches a parser.
- **Quarantine, not delete**: infected (and unscannable) files are MOVED to a
  ``quarantine/`` prefix (outside contentrepository/, so they never re-trigger),
  reject-to-review + alert. Preserves evidence/provenance and survives false
  positives; a later retention policy can purge confirmed-malicious items.
- **Freeze-on-infection hook**: an infected upload freezes the submitting
  user/API-key owner pending review. No submitter identity exists today (S3-event
  uploads carry no principal), so ``freeze_submitter`` records intent (marker +
  alert) and is a no-op when identity is absent; it flips to real enforcement
  (disable API key / set account frozen) when the API/UI submission path stamps
  identity onto the upload. Fail-safe: never raises, never blocks ingestion.

The real engine (ClamAV on a demand-launched Fargate task) is injected via the
``Scanner`` protocol so unit tests mock it — no AV engine runs in tests.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time as _time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Protocol

from src.ingestion.review_reject import reject_to_review
from src.utils.aws_clients import (
    PRECONDITION_CODES,
    get_aws_region,
    is_s3_not_found,
    s3_error_code,
)
from src.utils.outage_alert import RepeatWindow
from src.utils.observe import (
    observe,
    observe_alert,
    observe_error,
    observe_info,
    observe_warn,
    observe_warn_counted,
    publish_alert,
)

logger = logging.getLogger(__name__)

# a move that keeps failing (the drain retries every 15 min) alerts once per file per hour, the
# count of repeats held back in the next alert; the log keeps every line (status=error)
_MOVE_ALERTS = RepeatWindow()


class Verdict(str, Enum):
    """Per-file scan outcome."""

    CLEAN = "clean"
    INFECTED = "infected"
    #: Could not scan (engine outage/error/timeout). Fail-closed -> quarantine.
    ERROR = "error"


#: ``ScanResult.detail`` of a file ClamAV could not scan completely (over its size / scan / recursion
#: limit): never "clean" (it was not fully scanned) and never "infected" (nothing was found).
LIMITS_EXCEEDED = "limits_exceeded"

# ``ScanResult.detail`` of an ERROR that is NOT a property of the file (its bytes were never judged):
# the gate HOLDS such an upload in place and retries it (never quarantines it). OBJECT_CHANGED (below)
# is the same kind; ``_HOLD_DETAILS`` lists them all.
#: the verdict's object is no longer the one that was scanned (replaced after the scan)
OBJECT_CHANGED = "object_changed"
#: the signature database is missing, undated, in the future or older than AV_DB_MAX_AGE_DAYS
DB_STALE = "db_stale"
#: the scan task's result is not the ``{db, results}`` JSON (a legacy / foreign / broken result)
RESULT_MALFORMED = "result_malformed"
#: the scan task ran out of its time budget before it reached this file
SCAN_BUDGET = "scan_budget"
#: the scan task did not answer within its FULL poll window (``_AV_POLL_WINDOW_S``): the only hold
#: that is about the file (held, never dropped; the drain retries it)
SCAN_DEADLINE = "scan_deadline"
#: there was no time to scan this file: its chunk was never launched, or its poll was cut short
#: by the CALLER's own end (a Lambda cap), not by the poll window. A property of the batch, never of
#: the file: held and retried like the others, and it never counts toward a quarantine
SCAN_NO_TIME = "scan_no_time"
#: the task's EICAR canary was not reported infected: its scanner is faulty, so none of its
#: "clean" verdicts is trusted (an infected one still is: a finding needs no working scanner to be real)
CANARY_FAILED = "canary_failed"
#: the object could not be read back to check it is the one that was scanned (a transient S3 error)
BIND_UNCHECKED = "binding_unchecked"
#: a password-protected archive/document: ClamAV cannot look inside it (a property of the file)
UNSCANNABLE_ENCRYPTED = "unscannable_encrypted"
#: a corrupt archive/document ClamAV cannot read to the end (a property of the file)
UNSCANNABLE_BROKEN = "unscannable_broken"
#: the details of a file ClamAV cannot scan completely: never clean, alerted ONCE per (key, ETag)
#: like an oversize file, and left unscanned until an operator acts
UNSCANNABLE_FILE_DETAILS = (LIMITS_EXCEEDED, UNSCANNABLE_ENCRYPTED, UNSCANNABLE_BROKEN)
#: ERRORs that hold an upload at the gate (kept in place and retried, never quarantined)
_HOLD_DETAILS = frozenset(
    {
        OBJECT_CHANGED,
        DB_STALE,
        RESULT_MALFORMED,
        SCAN_BUDGET,
        SCAN_DEADLINE,
        SCAN_NO_TIME,
        CANARY_FAILED,
        BIND_UNCHECKED,
    }
)


@dataclass
class ScanResult:
    key: str
    verdict: Verdict
    signature: str = ""  # malware name when INFECTED
    detail: str = ""
    # the object the scanner actually read (its GetObject response): a CLEAN/INFECTED verdict
    # holds only for this ETag, so the file is promoted/cleared only while it still has it
    etag: str = ""
    version_id: str = ""
    size: "int | None" = None
    # the SHA-256 S3 holds for the scanned object (GetObject ``ChecksumMode``): "" when the upload
    # carried no checksum (the binding then falls back to VersionId + ETag)
    checksum_sha256: str = ""


@dataclass
class AvOutcome:
    """Aggregate result the caller acts on."""

    scanned: bool = False  # was a scan actually attempted (binary present)?
    more: bool = False  # a drain stopped at its deadline with keys left (drain again)
    clean_keys: list[str] = field(default_factory=list)
    quarantined_keys: list[str] = field(default_factory=list)  # INFECTED only
    # the part of quarantined_keys still in unscanned/ (its move or delete failed): the next
    # drain finds it again, so the run's totals count it only once it is really handled
    infected_retry_keys: list[str] = field(default_factory=list)
    # No verdict (scanner error / promote failed): the file was NOT cleared. Staged keys stay in
    # unscanned/ and the next drain retries; never promoted (fail-closed).
    unscanned_keys: list[str] = field(default_factory=list)
    # the part of unscanned_keys the scanner CLEARED but whose promotion failed (a role or S3
    # problem, not a scanner one): said apart so the alert points at the right cause
    promote_failed_keys: list[str] = field(default_factory=list)
    results: list[ScanResult] = field(default_factory=list)
    # oversize files kept out of this drain's scan (already alerted for their current ETag): they
    # stay in unscanned/ and cost no scanner task; set by the drain, not summed by ``merge``
    held_oversize: int = 0
    # a drain sets this when THIS call held the drain lock (False: another drainer was active or
    # the lock failed): work that must not run twice at once (the held-upload retry) checks it
    lock_held: bool = False

    # S3 error code -> failed moves in this pass (the run's AV line names them)
    move_errors: Dict[str, int] = field(default_factory=dict)

    def merge(self, other: "AvOutcome") -> None:
        """Add one chunk's outcome to this aggregate (the drain)."""
        self.results.extend(other.results)
        self.clean_keys.extend(other.clean_keys)
        self.quarantined_keys.extend(other.quarantined_keys)
        self.infected_retry_keys.extend(other.infected_retry_keys)
        self.unscanned_keys.extend(other.unscanned_keys)
        self.promote_failed_keys.extend(other.promote_failed_keys)
        for code, n in other.move_errors.items():
            self.move_errors[code] = self.move_errors.get(code, 0) + n

    def totals(self) -> Dict[str, int]:
        """This pass's counts for the run's AV totals (src/utils/av_totals.FIELDS): only what
        happens ONCE per file - cleared and infected. A file that stays in unscanned/ is rescanned
        every drain, so it is read from unscanned/ when the run ends, never summed per pass; an
        infected file whose move or delete failed is counted on the pass that finally handles it.
        """
        return {
            "promoted": len(self.clean_keys),
            "infected": len(self.quarantined_keys) - len(self.infected_retry_keys),
        }

    @property
    def all_clear(self) -> bool:
        """True if nothing was quarantined or left unscanned (safe to proceed with every key)."""
        return not (self.quarantined_keys or self.unscanned_keys)


class Scanner(Protocol):
    """Pluggable AV engine. The real impl demand-launches a ClamAV Fargate task;
    tests supply a mock. Must never raise — return Verdict.ERROR on failure so the
    caller fails closed."""

    def scan(self, bucket: str, keys: list[str]) -> list[ScanResult]: ...


def _book_from_key(key: str) -> str:
    """The slug of a scanned SOURCE document (its filename stem) - the shared rule
    (src/ingestion/book_slug.book_slug), validated."""
    from src.ingestion.book_slug import book_slug

    return book_slug(key)


def _submitter_identity(s3_client, bucket: str, key: str) -> str:
    """Read submitter identity stamped on the upload, if any.

    Today uploads arrive via S3 events with no principal -> returns "". When the
    API/UI submission path lands it MUST stamp x-amz-meta-submitter /
    x-amz-meta-api-key-id (see design doc); this reads it with no redesign.
    """
    try:
        head = s3_client.head_object(Bucket=bucket, Key=key)
        meta = head.get("Metadata", {}) or {}
        return str(meta.get("api-key-id") or meta.get("submitter") or "")
    except Exception as e:  # noqa: BLE001 - identity is best-effort
        logger.debug("No submitter identity for %s: %s", key, e)
        return ""


def _already_frozen_for(s3_client, bucket: str, marker: str, key: str) -> bool:
    """True when ``marker`` already records ``key`` as its trigger (a repeated drain over the same
    infected file must not re-write the marker or re-alert). Any read failure -> False: a repeated
    freeze is better than a missed one."""
    try:
        body = s3_client.get_object(Bucket=bucket, Key=marker)["Body"].read()
        return json.loads(body).get("trigger_key") == key
    except Exception:  # noqa: BLE001 - no marker yet / unreadable: freeze (fail-safe)
        return False


def freeze_submitter(
    s3_client, bucket: str, identity: str, *, key: str, signature: str, region: str = ""
) -> None:
    """Freeze the submitting user/API-key owner pending review (hook).

    No submitter identity today -> records nothing enforceable but logs the gap.
    When identity exists, writes quarantine/frozen/{identity}.json (the audit
    trail an operator acts on) + alerts. Fail-safe: never raises, never blocks.
    Future: flip to disable the API Gateway usage-plan key / set account.frozen.
    """
    if not identity:
        logger.warning(
            "Infected upload %s has NO submitter identity (S3-event upload); "
            "freeze-submitter hook is a no-op until the API/UI stamps identity",
            key,
        )
        return
    region = region or get_aws_region()
    # the identity is uploader-chosen object metadata: keep it a single safe key segment
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", identity)[:128].strip(".") or "_"
    marker = f"quarantine/frozen/{safe}.json"
    if _already_frozen_for(s3_client, bucket, marker, key):
        return
    body = json.dumps(
        {
            "identity": identity,
            "reason": "av-infected-upload",
            "trigger_key": key,
            "signature": signature,
            "action": "freeze-pending-review",
            "enforced": False,  # becomes True when API-key disable is wired
        }
    )
    try:
        s3_client.put_object(Bucket=bucket, Key=marker, Body=body.encode("utf-8"))
        logger.warning(
            "FREEZE-SUBMITTER [%s] infected upload %s (%s) -> %s",
            identity,
            key,
            signature,
            marker,
        )
    except Exception as e:  # noqa: BLE001 - best-effort
        logger.warning("Could not write freeze marker for %s: %s", identity, e)
    publish_alert(  # the one publisher: masks secrets, short timeouts, says a failure
        "WWII Pipeline: submitter frozen (infected upload)",
        f"Submitter {identity} flagged for freeze pending review after "
        f"infected upload {key} ({signature}). Marker: "
        f"s3://{bucket}/{marker}. Enforcement is manual until API-key "
        f"disable is wired.",
        region=region,
    )


# copy_object cannot copy an object larger than 5 GiB; above it the managed (multipart) copy is used.
_COPY_OBJECT_MAX_BYTES = 5 * 1024**3
_MOVE_ATTEMPTS = 3
_MOVE_BACKOFF_SECONDS = 1.0


class ObjectChanged(OSError):
    """The object at the key is no longer the one that was scanned (replaced after the scan)."""


def _etag(value: str) -> str:
    """An S3 ETag without its quotes (a HEAD and a GET quote it, a list may not)."""
    return (value or "").strip('"')


def _retry(step, *, attempts: int, sleep):
    """Run ``step()`` up to ``attempts`` times with exponential backoff; re-raise the last error.
    An ``ObjectChanged`` is final at once (retrying cannot make the file the scanned one again).
    """
    for attempt in range(attempts):
        try:
            return step()
        except ObjectChanged:
            raise
        except Exception:  # noqa: BLE001 - bounded retry; the final error propagates
            if attempt == attempts - 1:
                raise
            sleep(_MOVE_BACKOFF_SECONDS * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def _copy_verified(
    s3_client,
    bucket: str,
    src: str,
    dest: str,
    *,
    expected_etag: str = "",
    version_id: str = "",
) -> "tuple[str, str]":
    """Copy ``src`` to ``dest`` (managed multipart copy above 5 GiB), only while ``src`` is still
    the object that was inspected: ``expected_etag`` (the ETag the scanner read) must equal the
    object's ETag, which is then the ``CopySourceIfMatch`` (an object replaced in between is not
    moved as the verified one: ``ObjectChanged``). Without ``expected_etag`` the ETag seen before
    the copy is used (a quarantine move: nothing was cleared by it). The copy's size (and, for a
    single-part object, its ETag) is verified. Returns ``(ETag of the source that was copied,
    VersionId of the copy at dest)``: the copy's own VersionId ("" in an unversioned bucket) is
    what ``copy_object`` answered, else what a read-back of ``dest`` shows.
    """
    head = s3_client.head_object(Bucket=bucket, Key=src)
    etag = head.get("ETag", "")
    if expected_etag and _etag(etag) != _etag(expected_etag):
        raise ObjectChanged(
            f"{src} changed after it was scanned: scanned ETag {expected_etag}, now {etag}"
        )
    source = {"Bucket": bucket, "Key": src}
    if version_id and version_id != "null":
        source["VersionId"] = version_id
    copied = _copy_if_match(
        s3_client, bucket, source, dest, etag, head["ContentLength"]
    )
    copy_version = _verify_copy(
        s3_client, bucket, dest, head["ContentLength"], etag, version_id=copied
    )
    return etag, copy_version


def _copy_if_match(
    s3_client,
    bucket: str,
    source: dict,
    dest: str,
    etag: str,
    size: int,
) -> str:
    """The copy itself, conditional on ``etag``; a failed condition is ``ObjectChanged``. Returns
    the new copy's VersionId when S3 answered it ("" otherwise: the managed copy of an object over
    5 GiB answers nothing). No ``MetadataDirective``: S3's default (COPY) keeps the object's
    ContentType, ContentDisposition, ContentEncoding, CacheControl and user metadata."""
    extra = {"CopySourceIfMatch": etag} if etag else {}
    try:
        if size > _COPY_OBJECT_MAX_BYTES:
            s3_client.copy(source, bucket, dest, ExtraArgs=extra or None)
            return ""
        resp = s3_client.copy_object(
            Bucket=bucket, CopySource=source, Key=dest, **extra
        )
        return str((resp or {}).get("VersionId") or "")
    except (
        Exception
    ) as e:  # noqa: BLE001 - re-raised below, a precondition failure classified
        if s3_error_code(e) in PRECONDITION_CODES:
            raise ObjectChanged(
                f"{source['Key']} changed during the copy ({etag})"
            ) from e
        raise


def _verify_copy(
    s3_client, bucket: str, dest: str, size: int, etag: str, *, version_id: str = ""
) -> str:
    """Read the copy back (the very ``version_id`` S3 answered for it, else the current object):
    its size, and for a single-part object its ETag, must be the source's. Returns the VersionId of
    what was read ("" in an unversioned bucket)."""
    extra = {"VersionId": version_id} if version_id else {}
    copied = s3_client.head_object(Bucket=bucket, Key=dest, **extra)
    if copied["ContentLength"] != size:
        raise OSError(
            f"copy size mismatch: source {size} bytes, copy {copied['ContentLength']} bytes"
        )
    copy_etag = copied.get("ETag", "")
    single_part = etag and copy_etag and "-" not in etag and "-" not in copy_etag
    if single_part and copy_etag != etag:
        raise OSError(f"copy ETag mismatch: source {etag}, copy {copy_etag}")
    return version_id or str(copied.get("VersionId") or "")


def _delete_source(s3_client, bucket: str, src: str, etag: str) -> None:
    """Delete ``src`` only while it still has ``etag`` (the object that was copied). An object
    REPLACED after the copy stays (it was never scanned; the next scan/event handles it) and the
    verified copy is the move's result."""
    try:
        if etag:
            s3_client.delete_object(Bucket=bucket, Key=src, IfMatch=etag)
        else:
            s3_client.delete_object(Bucket=bucket, Key=src)
    except (
        Exception
    ) as e:  # noqa: BLE001 - a precondition failure is classified, the rest re-raised
        if s3_error_code(e) not in PRECONDITION_CODES:
            raise
        observe(
            "av",
            "source_replaced",
            status="warn",
            key=src,
            etag=etag,
            note=f"{src} was replaced after its verified copy was made: the replacement was NOT "
            "deleted and is scanned again (the next drain, or its own upload event). If this "
            f"repeats for one key, find out who writes to {src.split('/', 1)[0]}/",
        )


def _alert_windowed(event: str, alert_key: tuple, wanted: bool, **fields) -> None:
    """One ``av.<event>`` error line; escalated (when ``wanted``) at most once per ``alert_key`` per
    hour, since the drain retries every cycle (audit #6). An escalation that was not delivered
    releases the key, so the next drain alerts again. Never raises."""
    from src.utils.observe import (
        observe_error,
    )  # looked up here: tests patch the source module

    send, held = _MOVE_ALERTS.allow(alert_key) if wanted else (False, 0)
    delivered: list = []
    observe_error(
        "av",
        event,
        escalate=send,
        repeats_held_back=held or None,
        _delivered=delivered,
        **fields,
    )
    if send and not (delivered and delivered[0]):
        _MOVE_ALERTS.forget(alert_key)


def _alert_move_failed(alert_key: tuple, wanted: bool, **fields) -> None:
    """``_alert_windowed`` for a move that failed (``av.quarantine_move_failed``)."""
    _alert_windowed("quarantine_move_failed", alert_key, wanted, **fields)


def _move_object(
    s3_client,
    bucket: str,
    src: str,
    dest: str,
    *,
    reason: str = "",
    sleep=None,
    retry_hint: str = "the next drain retries.",
    alert: bool = False,
    errors: "Dict[str, int] | None" = None,
    expected_etag: str = "",
    version_id: str = "",
) -> "str | None":
    """Move ``src`` to ``dest`` in the bucket: verified copy, THEN delete the original (a failed
    copy never loses the file). Each step is retried (3 attempts, backoff). ``expected_etag`` /
    ``version_id``: the object the scanner read; the copy and the delete are conditional on it
    (a replaced object is not moved as the scanned one, and a replacement uploaded after the copy is
    not deleted). Returns the VersionId of the verified copy at ``dest`` when the original is gone
    (a str, "" in an unversioned bucket: test ``is None``, not truthiness); on a final failure
    alerts once (observe_error) and returns None with the file still at ``src``. Never raises.
    """
    sleep = sleep or _time.sleep
    step = "copy"
    try:
        copied_etag, copy_version = _retry(
            lambda: _copy_verified(
                s3_client,
                bucket,
                src,
                dest,
                expected_etag=expected_etag,
                version_id=version_id,
            ),
            attempts=_MOVE_ATTEMPTS,
            sleep=sleep,
        )
        step = "delete"
        _retry(
            lambda: _delete_source(s3_client, bucket, src, copied_etag),
            attempts=_MOVE_ATTEMPTS,
            sleep=sleep,
        )
        # NOT done here (owner has not decided; irreversible): permanently deleting the original
        # key's old S3 version. If ever approved, it goes HERE and nowhere else.
        return copy_version
    except Exception as e:  # noqa: BLE001 - fail closed; the file stays where it is
        code = s3_error_code(e) or type(e).__name__
        if errors is not None:
            errors[code] = errors.get(code, 0) + 1
        quarantine = dest.startswith("quarantine/")
        changed = isinstance(e, ObjectChanged)
        _alert_move_failed(
            (src, step),
            # owner 2026-12-11: AV notices are a total at the end of a run. ``alert`` (the
            # caller's decision): an infected file's quarantine, or an upload the gate could not
            # quarantine (it stays at its key, outside unscanned/, where no backstop sees it).
            alert,
            note=(
                f"{src} is not the object that was scanned (it was replaced after the scan); it "
                f"was NOT moved to {dest} (reason: {reason or 'n/a'}). The replacement is a new upload: "
                "it goes through the scan on its own upload event (a staged file: the next "
                "drain), nothing is blocked and nothing needs doing"
                if changed
                else f"{step} of {src} to {dest} failed after {_MOVE_ATTEMPTS} attempts ({code}); the "
                f"file is still at {src} and was NOT moved (reason: {reason or 'n/a'}). Check the "
                f"drainer's role has s3:GetObject, s3:GetObjectVersion and s3:PutObject on {dest.split('/', 1)[0]}/ "
                f"(the copy is read back to verify it) and s3:DeleteObject on "
                f"{src.split('/', 1)[0]}/; " + retry_hint
            ),
            key=src,
            dest=dest,
            step=step,
            move=("quarantine" if quarantine else "promote"),
            error=code,
        )
        return None


_BLOCKED_RETRY_HINT = (
    "the upload is BLOCKED in place (the trigger and the phase tasks refuse it while its "
    "av-scan/blocked/ marker names its current ETag, so it is never processed) and the 15-minute "
    "drain retries the move; if the marker could not be written a separate "
    "av.upload_block_marker_failed alert says so. Fix the permission; or move the file to "
    "quarantine/ by hand (it is infected or unscannable) or delete it"
)


def _review_category(reason: str) -> str:
    """The needs-review category of a quarantine ``reason``: a file ClamAV could not scan
    (``av-unscannable ...``) is NOT reported as infected."""
    return "av-unscannable" if reason.startswith("av-unscannable") else "av-infected"


#: why ``quarantine/<key>`` was quarantined, written by the trigger (the only role that quarantines)
#: when its move succeeded: ``{reason, category, version_id, quarantine_version_id, etag, at}``
#: (``version_id`` the scanned source version, ``quarantine_version_id`` the VersionId of the
#: quarantine copy this move made: ``scripts/av_release.py`` requires it to be quarantine/<key>'s
#: CURRENT version). ``av_release`` trusts THIS for the category, not the needs-review marker (a
#: pipeline role can write those)
QUARANTINE_REASONS = "av-scan/quarantine-reason/"


def quarantine_reason_marker(key: str) -> str:
    """Where the reason ``key`` was quarantined is recorded."""
    return f"{QUARANTINE_REASONS}{key}.json"


#: the category a record gets when the reason of the CURRENT quarantine could not be written: the
#: release treats it as no usable record, so a stale record of an earlier quarantine cannot stand
_REASON_UNKNOWN = "unknown"


def _put_reason(s3_client, bucket: str, key: str, body: dict) -> None:
    s3_client.put_object(
        Bucket=bucket, Key=quarantine_reason_marker(key), Body=json.dumps(body).encode()
    )


def _write_quarantine_reason(
    s3_client,
    bucket: str,
    key: str,
    reason: str,
    *,
    etag: str,
    version_id: str,
    quarantine_version_id: str,
) -> None:
    """Record why ``key`` was quarantined (``quarantine_version_id``: the VersionId of the
    quarantine copy the move made, "" when S3 gave none: the record then binds nothing and a
    release is refused; overwritten by a later quarantine of the key; the bucket
    is versioned, nothing is lost). Never raises: a failure is ALERTED, and the old record (of an
    earlier quarantine of the key) is best-effort overwritten with category "unknown" (an update,
    not a delete) so it cannot be taken for this file's; a release is then refused until the
    operator overrides it."""
    now = _time.time()
    try:
        _put_reason(
            s3_client,
            bucket,
            key,
            {
                "key": key,
                "reason": reason,
                "category": _review_category(reason),
                "version_id": version_id,
                "quarantine_version_id": quarantine_version_id,
                "etag": _etag(etag),
                "at": now,
            },
        )
    except Exception as e:  # noqa: BLE001 - said
        try:
            _put_reason(
                s3_client,
                bucket,
                key,
                {"key": key, "category": _REASON_UNKNOWN, "etag": "", "at": now},
            )
            old = "any older record was overwritten with category unknown"
        except Exception:  # noqa: BLE001 - said in the note
            old = (
                "an older record, if there is one, could NOT be overwritten either and may be "
                "stale: it names another quarantine VersionId, so a release refuses it"
            )
        observe_error(
            "av",
            "quarantine_reason_write_failed",
            key=key,
            err=type(e).__name__,
            note=f"{key} was quarantined but its reason record "
            f"{quarantine_reason_marker(key)} could not be written ({old}), so "
            "scripts/av_release.py refuses it (it cannot tell an unscannable file from an "
            "infected one). Give the trigger role s3:PutObject on av-scan/quarantine-reason/",
        )


def _quarantine(
    s3_client,
    bucket: str,
    key: str,
    *,
    reason: str,
    region: str,
    sleep=None,
    errors: "Dict[str, int] | None" = None,
    expected_etag: str = "",
    version_id: str = "",
    alert: bool = True,
    block: bool = True,
) -> bool:
    """Move (copy + delete) an infected/unscannable file to quarantine/ and
    reject-to-review + alert. Returns False when the move failed: the file is still at ``key``,
    ``quarantine_move_failed`` alerted (once, with what to do; ``alert`` False on a retry that
    keeps failing: the first failure alerted), and NO review marker is written (it would say the
    file was handled). A failed move BLOCKS the upload in place (``block``: a marker under
    ``BLOCKED_MARKERS`` naming the blocked object's ETag, ``_block_in_place``), so it is never
    processed while it waits. A move that failed because the object CHANGED (it is not the scanned
    one any more: a replacement) blocks nothing: the replacement is a new upload that goes through
    the gate on its own event. Never raises.
    """
    dest = f"quarantine/{key}"
    own_errors: Dict[str, int] = {}
    copy_version = _move_object(
        s3_client,
        bucket,
        key,
        dest,
        reason=reason,
        sleep=sleep,
        retry_hint=_BLOCKED_RETRY_HINT,
        alert=alert,
        errors=own_errors,
        expected_etag=expected_etag,
        version_id=version_id,
    )
    for code, n in own_errors.items():
        if errors is not None:
            errors[code] = errors.get(code, 0) + n
    if copy_version is None:
        # a key that is already gone (another invocation moved it) has nothing to block
        if (
            block
            and _OBJECT_CHANGED_ERROR not in own_errors
            and _exists(s3_client, bucket, key)
        ):
            _block_in_place(s3_client, bucket, key, reason, etag=expected_etag)
        return False
    logger.warning("QUARANTINE %s -> s3://%s/%s (%s)", key, bucket, dest, reason)
    _write_quarantine_reason(
        s3_client,
        bucket,
        key,
        reason,
        etag=expected_etag,
        version_id=version_id,
        quarantine_version_id=copy_version,
    )
    reject_to_review(
        s3_client,
        bucket,
        key,
        _book_from_key(key),
        reason,
        category=_review_category(reason),
        region=region,
    )
    return True


# --- an upload whose quarantine move failed stays at its production key: it is BLOCKED there -----
# A marker under BLOCKED_MARKERS names the blocked key and the ETag of the blocked object. Every
# reader of contentrepository/ refuses a key while the marker's ETag is the key's CURRENT ETag
# (``refuse_blocked`` / ``blocked_keys``: ONE check for the trigger, the phase tasks and the
# handlers), so it is never parsed; a replacement upload (another ETag) is not refused and goes
# through the gate on its own event. The 15-minute drain retries the quarantine move
# (``retry_blocked_uploads``) until it succeeds. (No object tag: PutObjectTagging replaces the whole
# tag set and would wipe the tags other writers set, e.g. archive=cold.)
BLOCKED_MARKERS = "av-scan/blocked/"
# the class name ``_move_object`` counts an ObjectChanged under (``s3_error_code`` is "" for it)
_OBJECT_CHANGED_ERROR = "ObjectChanged"


def blocked_marker(key: str) -> str:
    """Where the blocked state of ``key`` (and the retry of its quarantine move) is recorded."""
    return f"{BLOCKED_MARKERS}{key}.json"


def _current_etag(s3_client, bucket: str, key: str) -> str:
    """The ETag the object has now ("" when it cannot be read: the marker then blocks the key
    whatever its ETag - the safe direction)."""
    try:
        return _etag(s3_client.head_object(Bucket=bucket, Key=key).get("ETag", ""))
    except Exception:  # noqa: BLE001 - "" blocks whatever the ETag is
        return ""


def _block_in_place(
    s3_client, bucket: str, key: str, reason: str, *, etag: str = ""
) -> None:
    """Record the blocked marker of ``key`` (its reason and the ETag of the blocked object: the one
    the scanner read, else the current one). The move's own alert (once) said the file is still at
    its key; a marker that could not be written is a SEPARATE alert (the file is then NOT blocked
    and the operator must remove it). Never raises."""
    etag = _etag(etag) or _current_etag(s3_client, bucket, key)
    try:
        body = json.dumps(
            {"key": key, "reason": reason, "etag": etag, "at": _time.time()}
        )
        s3_client.put_object(Bucket=bucket, Key=blocked_marker(key), Body=body.encode())
        marked = True
    except Exception as e:  # noqa: BLE001 - said, loudly: the file is NOT blocked
        marked = False
        observe_error(
            "av",
            "upload_block_marker_failed",
            key=key,
            err=type(e).__name__,
            note=f"{key} could not be quarantined AND its av-scan/blocked/ marker could not be "
            "written, so the trigger will still process it and the drain will not retry its "
            "quarantine. Move it to quarantine/ by hand or delete it now, then give the trigger "
            "role s3:PutObject on av-scan/",
        )
    observe(
        "av",
        "upload_blocked",
        status="warn" if marked else "error",
        key=key,
        blocked=marked,
        note="the quarantine move failed; the file is blocked in place and the drain retries the "
        "move (see the av.quarantine_move_failed alert)",
    )


class BlockedCheckFailed(RuntimeError):
    """The av-scan/blocked/ markers could not be read, so no key can be told from a blocked one."""


def list_blocked_markers(s3_client, bucket: str) -> "set[str]":
    """The keys of every blocked marker (ONE prefix listing: empty almost always, so the check costs
    one request per batch). Raises ``BlockedCheckFailed`` when it cannot be listed."""
    try:
        return {
            o["Key"]
            for page in s3_client.get_paginator("list_objects_v2").paginate(
                Bucket=bucket, Prefix=BLOCKED_MARKERS
            )
            for o in page.get("Contents", []) or []
            if o["Key"].endswith(".json")
        }
    except Exception as e:  # noqa: BLE001 - re-raised as the check's own failure
        raise BlockedCheckFailed(
            f"the blocked markers could not be listed ({type(e).__name__}): check the role's "
            f"s3:ListBucket on the bucket and s3:GetObject on {BLOCKED_MARKERS}"
        ) from e


def _read_marker(s3_client, bucket: str, marker: str) -> dict:
    body = s3_client.get_object(Bucket=bucket, Key=marker)["Body"].read()
    value = json.loads(body)
    return value if isinstance(value, dict) else {}


def _marked_keys(
    s3_client,
    bucket: str,
    candidates: "Dict[str, str]",
    markers: "set[str]",
    marker_of,
    prefix: str,
) -> "set[str]":
    """The keys of ``candidates`` (key -> current ETag; "" = unknown, read from the object) whose
    marker (``marker_of(key)``, in the ``markers`` listing of ``prefix``) exists AND names the key's
    current ETag (or no ETag: whatever it is). Raises ``BlockedCheckFailed`` when a marker or an
    ETag cannot be read: the caller must not guess (fail-closed)."""
    found: set = set()
    for key, current in candidates.items():
        marker = marker_of(key)
        if marker not in markers:
            continue
        try:
            marked = _etag(str(_read_marker(s3_client, bucket, marker).get("etag", "")))
            now = _etag(current)
            if marked and not now:
                now = _etag(s3_client.head_object(Bucket=bucket, Key=key)["ETag"])
        except (
            Exception
        ) as e:  # noqa: BLE001 - an unreadable marker/object is not an answer
            if is_s3_not_found(e):
                continue  # the object is gone: nothing to refuse
            raise BlockedCheckFailed(
                f"the marker of {key} could not be read ({type(e).__name__}): check the "
                f"role's s3:GetObject on {prefix}"
            ) from e
        if not marked or marked == now:
            found.add(key)
    return found


def blocked_keys(
    s3_client,
    bucket: str,
    candidates: "Dict[str, str]",
    markers: "set[str] | None" = None,
) -> "set[str]":
    """The keys of ``candidates`` (key -> current ETag; "" = unknown, read from the object) that are
    BLOCKED: a marker exists AND names the key's current ETag (or no ETag: block whatever it is).
    ``markers``: the listing, when the caller made it once for many calls. Raises
    ``BlockedCheckFailed`` when a marker or an ETag cannot be read (fail-closed)."""
    markers = list_blocked_markers(s3_client, bucket) if markers is None else markers
    return _marked_keys(
        s3_client, bucket, candidates, markers, blocked_marker, BLOCKED_MARKERS
    )


def list_held_markers(s3_client, bucket: str) -> "set[str]":
    """The keys of every held-upload marker (ONE prefix listing). Raises ``BlockedCheckFailed``
    when it cannot be listed (a held, unscanned object must not be read on a guess)."""
    try:
        return set(_list_held(s3_client, bucket))
    except Exception as e:  # noqa: BLE001 - re-raised as the check's own failure
        raise BlockedCheckFailed(
            f"the held-upload markers could not be listed ({type(e).__name__}): check the "
            f"role's s3:ListBucket on the bucket and s3:GetObject on {HELD_MARKERS}"
        ) from e


def refused_keys(
    s3_client,
    bucket: str,
    candidates: "Dict[str, str]",
    markers: "tuple[set[str], set[str]] | None" = None,
    *,
    refuse_held: bool = True,
) -> "tuple[set[str], set[str]]":
    """``(blocked, held)``: the keys of ``candidates`` (key -> current ETag, "" = unknown) that no
    reader may download or parse. BLOCKED: the quarantine move failed (``blocked_keys``). HELD: the
    scan could not judge the object (``hold_for_retry``), so it is not known clean; the marker names
    the object's ETag, so a replaced file is not refused (its own upload event scans it).
    ``markers``: the ``(blocked, held)`` listings, when the caller made them once for many calls.
    ``refuse_held=False`` is for the gate's own retry of held uploads (``take_held``). Raises
    ``BlockedCheckFailed`` when a listing or a marker cannot be read (fail-closed)."""
    if markers is None:
        blocked_markers = list_blocked_markers(s3_client, bucket)
        held_markers = list_held_markers(s3_client, bucket) if refuse_held else set()
    else:
        blocked_markers, held_markers = markers
    blocked = blocked_keys(s3_client, bucket, candidates, blocked_markers)
    held: set = set()
    if refuse_held and held_markers:
        held = _marked_keys(
            s3_client,
            bucket,
            {k: e for k, e in candidates.items() if k not in blocked},
            held_markers,
            held_marker,
            HELD_MARKERS,
        )
    return blocked, held


def alert_blocked_check_failed(e: "BlockedCheckFailed", count: int, then: str) -> None:
    """The ONE actionable alert for a blocked-marker check that could not be made (every reader of
    contentrepository/ says it the same way). ``then``: what happens to the work next (the
    caller's own retry path), so the operator knows what to do."""
    observe_error(
        "av",
        "blocked_check_failed",
        count=count,
        err=str(e)[:200],
        note=f"{e}. None of these {count} upload(s) is processed (fail-closed): {then}",
    )


def refuse_blocked(
    s3_client,
    bucket: str,
    keys: list,
    etags: "Dict[str, str] | None" = None,
    *,
    then: str = "the work stops and is retried; fix the permission",
    refuse_held: bool = True,
) -> list:
    """``keys`` without the uploads nobody may process: BLOCKED ones (their quarantine move failed)
    and HELD ones (the scan could not judge them, so they are not known clean; see
    ``refused_keys``). The ONE check every reader of contentrepository/ makes. A marker that cannot
    be read RAISES ``BlockedCheckFailed`` after the alert (``alert_blocked_check_failed``, ``then``
    says what retries): an empty list would read as "nothing to do" and the caller would ack its
    work. ``etags``: the keys' current ETags when the caller has them. ``refuse_held=False``: the
    gate's own retry of held uploads."""
    if not keys:
        return []
    try:
        blocked, held = refused_keys(
            s3_client,
            bucket,
            {k: (etags or {}).get(k, "") for k in keys},
            refuse_held=refuse_held,
        )
    except BlockedCheckFailed as e:
        alert_blocked_check_failed(e, len(keys), then)
        raise
    say_refused(blocked, held)
    return [k for k in keys if k not in blocked and k not in held]


def say_refused(blocked: "set[str]", held: "set[str]") -> None:
    """One ``av.upload_refused`` line per refused key (the ONE wording every reader uses)."""
    for k in sorted(blocked):
        observe(
            "av",
            "upload_refused",
            status="warn",
            key=k,
            note="blocked: its quarantine move failed, so it is not processed. The drain "
            "retries the move; or move it to quarantine/ by hand",
        )
    for k in sorted(held):
        observe(
            "av",
            "upload_refused",
            status="warn",
            key=k,
            note="held: the scan could not judge it, so it is not known clean and is not "
            "processed. The 15-minute drain scans it again",
        )


def _delete_blocked_marker(s3_client, bucket: str, marker: str) -> None:
    try:
        s3_client.delete_object(Bucket=bucket, Key=marker)
    except (
        Exception
    ) as e:  # noqa: BLE001 - said; the next drain finds the key gone/replaced
        observe_warn(
            "av",
            "blocked_marker_delete_failed",
            marker=marker,
            err=type(e).__name__,
            note="the retry marker stays; the next drain removes it. Check the role's "
            "s3:DeleteObject on av-scan/",
        )


def _retry_blocked_one(s3_client, bucket: str, marker: str, region: str) -> bool:
    """Retry ONE blocked upload's quarantine move; True when its marker was settled."""
    key = marker[len(BLOCKED_MARKERS) : -len(".json")]
    try:
        info = _read_marker(s3_client, bucket, marker)
    except (
        Exception
    ):  # noqa: BLE001 - an unreadable marker still blocks; the move is retried
        info = {}
    marked = _etag(str(info.get("etag", "")))
    now = _current_etag(s3_client, bucket, key)
    state = _blocked_state(s3_client, bucket, key, marked, now)
    if state:
        return _settle_blocked(s3_client, bucket, marker, key, state)
    changed: Dict[str, int] = {}
    moved = _quarantine(
        s3_client,
        bucket,
        key,
        reason=str(
            info.get("reason") or "av-unscannable (fail-closed): quarantine retry"
        ),
        region=region,
        alert=False,
        block=False,
        errors=changed,
        expected_etag=marked or now,
    )
    if moved:
        observe("av", "blocked_quarantined", status="ok", key=key)
        _delete_blocked_marker(s3_client, bucket, marker)
        return True
    if _OBJECT_CHANGED_ERROR in changed:  # replaced between the check and the copy
        return _settle_blocked(s3_client, bucket, marker, key, "replaced")
    return False


def _blocked_state(s3_client, bucket: str, key: str, marked: str, now: str) -> str:
    """``gone`` / ``replaced`` when the blocked object is no longer there (nothing left to retry:
    it was quarantined or deleted by hand, or a new upload took its key and went through the gate on
    its own event); "" while it is still the blocked one."""
    if not now and not _exists(s3_client, bucket, key):
        return "gone"
    return "replaced" if marked and now and now != marked else ""


def _settle_blocked(s3_client, bucket: str, marker: str, key: str, state: str) -> bool:
    observe("av", "blocked_cleared", status="ok", key=key, state=state)
    _delete_blocked_marker(s3_client, bucket, marker)
    return True


def _exists(s3_client, bucket: str, key: str) -> bool:
    """False only for a plain "not found" (any other HEAD error: the object is assumed to exist)."""
    try:
        s3_client.head_object(Bucket=bucket, Key=key)
        return True
    except Exception as e:  # noqa: BLE001 - only not-found is an answer
        return not is_s3_not_found(e)


def retry_blocked_uploads(s3_client, bucket: str, *, region: str = "") -> int:
    """The drain's retry of every upload whose quarantine move failed (marker under
    ``BLOCKED_MARKERS``): move it to quarantine/ now, or drop the marker when the file is gone or
    was replaced. Returns how many were settled. Never raises."""
    region = region or get_aws_region()
    settled = 0
    try:
        markers = sorted(list_blocked_markers(s3_client, bucket))
    except BlockedCheckFailed as e:
        observe_error(
            "av",
            "blocked_list_failed",
            err=str(e)[:200],
            note="the blocked-upload markers could not be listed, so their quarantine moves are "
            "not retried this drain (the files stay blocked while their markers exist). Check "
            f"the trigger role's s3:ListBucket and s3:GetObject on {BLOCKED_MARKERS}",
        )
        return 0
    for marker in markers:
        settled += _retry_blocked_one(s3_client, bucket, marker, region)
    if markers:
        observe(
            "av",
            "blocked_retry",
            status="ok" if settled == len(markers) else "warn",
            blocked=len(markers),
            settled=settled,
            note=(
                ""
                if settled == len(markers)
                else "some blocked uploads are still blocked "
                "(their quarantine move keeps failing: see av.quarantine_move_failed)"
            ),
        )
    return settled


# --- an upload the scan could not judge (DB stale, malformed result, budget, ...) is HELD --------
# It stays at its key and is NOT advanced, but it is not quarantined either (its bytes were never
# judged). The upload event that brought it here is spent, so a marker under HELD_MARKERS names it
# and its ETag; the drain (every 15 minutes) takes the live ones (``take_held``: still there, same
# ETag) and sends them through the upload gate again. A replaced upload has its own event.
HELD_MARKERS = "av-scan/held/"
#: the only keys a held marker may name (uploads)
CONTENT_PREFIX = "contentrepository/"


def held_marker(key: str) -> str:
    return f"{HELD_MARKERS}{key}.json"


#: a held key is alerted (once a day) from its third hold, or when it has been held this long
HELD_ALERT_ATTEMPTS = 3
HELD_ALERT_AGE_S = 24 * 3600
#: a key held for a full-window SCAN_DEADLINE twice is retried ALONE (one scan task per key), so one file the
#: scan task cannot finish does not hold the others
HELD_ALONE_ATTEMPTS = 2
#: a SINGLETON scan that still ran into the deadline of a FULL poll window at this ``deadline_attempts``
#: count is QUARANTINED (fail-closed: the file, not the batch, is the problem). Only SCAN_DEADLINE
#: counts: the other holds (stale database, budget, no time left...) are not about the file
HELD_QUARANTINE_ATTEMPTS = 4


def _held_record(s3_client, bucket: str, key: str) -> dict:
    """The existing retry marker of ``key`` ({} when there is none or it cannot be read)."""
    try:
        return _read_marker(s3_client, bucket, held_marker(key))
    except Exception:  # noqa: BLE001 - no usable marker: a first hold
        return {}


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _number(value: Any) -> float:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    return float(value) if ok else 0.0


@dataclass
class _HeldHistory:
    """What a new hold of an object carries on from its existing marker."""

    first_at: float = 0.0
    last_at: float = 0.0  # the previous hold (0: none)
    attempts: int = 0
    deadline_attempts: int = (
        0  # holds for a SCAN_DEADLINE of a FULL poll window (file-specific)
    )
    alerted: str = ""


def _held_history(record: dict, etag: str) -> _HeldHistory:
    """The history a new hold of the object ``etag`` carries on from its existing ``record``; a
    marker of other bytes (a replaced object) starts over. A marker written before
    ``deadline_attempts`` existed has none: its holds cannot be told apart, so none counts.
    """
    marked = _etag(str(record.get("etag", "")))
    if not record or (marked and etag and marked != etag):
        return _HeldHistory()
    return _HeldHistory(
        _number(record.get("first_at")) or _number(record.get("at")),
        _number(record.get("at")),
        _count(record.get("attempts")),
        _count(record.get("deadline_attempts")),
        str(record.get("alerted", "")),
    )


def held_attempts(s3_client, bucket: str, key: str, etag: str = "") -> int:
    """How many times ``key`` (this object) was held so far (0: never held)."""
    return _held_history(_held_record(s3_client, bucket, key), _etag(etag)).attempts


def held_deadline_attempts(s3_client, bucket: str, key: str, etag: str = "") -> int:
    """How many of ``key``'s holds were a SCAN_DEADLINE after a full poll window (the only count
    that quarantines a singleton)."""
    record = _held_record(s3_client, bucket, key)
    return _held_history(record, _etag(etag)).deadline_attempts


#: the last time a scan result with a REAL verdict (clean/infected) was read: the proof that the scanner
#: (the ClamAV task) is alive. Written by the role that reads the results (the trigger, ``_results``);
#: only that role may write it (storage.yaml DenyAvStatePutExceptTrigger)
LAST_VERDICT_KEY = "av-scan/last_verdict.json"


def record_verdict_seen(s3_client, bucket: str, now: float) -> None:
    """Record that a real verdict was read at ``now``: ``at`` is merged into the record
    (``_update_marker``), so the once-a-day alert marks and ``last_probe_at`` kept beside it
    survive. Never raises (said: without it no deadline counts against a file, so nothing is
    quarantined for a scanner outage)."""
    try:
        written = _update_marker(
            s3_client,
            bucket,
            LAST_VERDICT_KEY,
            lambda cur: dict(cur, at=max(_number(cur.get("at")), now)),
        )
        if not written:
            raise RuntimeError("lost the write race too often")
    except Exception as e:  # noqa: BLE001 - said
        observe_warn(
            "av",
            "last_verdict_write_failed",
            err=type(e).__name__,
            note=f"the scanner-alive time could not be written to {LAST_VERDICT_KEY}, so a scan "
            "deadline is never counted against a file (held files are not quarantined, a poison "
            "file stays held). Give the trigger role s3:PutObject and s3:GetObject on "
            "av-scan/last_verdict.json",
        )


def scanner_alive_at(s3_client, bucket: str) -> float:
    """When a real verdict was last read (epoch seconds); 0.0 when never or unreadable (said)."""
    try:
        obj = s3_client.get_object(Bucket=bucket, Key=LAST_VERDICT_KEY)
        value = json.loads(obj["Body"].read())
        return _number(value.get("at")) if isinstance(value, dict) else 0.0
    except Exception as e:  # noqa: BLE001 - not alive as far as known
        if not is_s3_not_found(e):
            observe_warn(
                "av",
                "last_verdict_read_failed",
                err=type(e).__name__,
                note=f"{LAST_VERDICT_KEY} could not be read, so a scan deadline is not counted "
                "against a file. Check the trigger role's s3:GetObject on av-scan/",
            )
        return 0.0


def _deadline_counts(history: "_HeldHistory", alive_at: float) -> bool:
    """True when a full-window SCAN_DEADLINE counts against the file: it was held before AND the
    scanner produced a real verdict since that previous hold (so the scanner was alive while this
    file timed out; an outage never counts)."""
    return history.last_at > 0 and alive_at > history.last_at


#: tries of a conditional marker write that lost a race (each re-reads the marker first)
_MARKER_WRITE_TRIES = 5


def _read_marker_etag(s3_client, bucket: str, marker: str) -> "tuple[dict, str]":
    """(record, ETag) of ``marker``; ({}, "") when it does not exist. A marker that exists but
    cannot be parsed is ({}, its ETag), so it is replaced (``IfMatch``), not created."""
    try:
        obj = s3_client.get_object(Bucket=bucket, Key=marker)
    except Exception as e:  # noqa: BLE001 - only not-found means "no marker"
        if is_s3_not_found(e):
            return {}, ""
        raise
    etag = str(obj.get("ETag", "")) or _current_etag(s3_client, bucket, marker)
    try:
        value = json.loads(obj["Body"].read())
    except Exception:  # noqa: BLE001 - unreadable: replaced
        return {}, etag
    return (value if isinstance(value, dict) else {}), etag


def _update_marker(s3_client, bucket: str, marker: str, update) -> bool:
    """``_update_marker_etag`` without the new ETag: True when written or nothing to write."""
    return _update_marker_etag(s3_client, bucket, marker, update)[0]


def _update_marker_etag(
    s3_client, bucket: str, marker: str, update
) -> "tuple[bool, str]":
    """Read-modify-write ``marker`` with a conditional put (``IfMatch`` its ETag, or
    ``IfNoneMatch="*"`` when it does not exist), re-reading and retrying when another writer won,
    so no concurrent update is lost. ``update(record) -> dict | None`` returns the new record (None:
    nothing to write). Returns (True, the written marker's new ETag) when written, (True, "") when
    there was nothing to write, (False, "") when every try lost the race. Other errors propagate.
    The new ETag lets a caller that holds the marker's ETag (``HeldKey.marker_etag``) keep it
    current: a write changes the ETag."""
    for _ in range(_MARKER_WRITE_TRIES):
        record, etag = _read_marker_etag(s3_client, bucket, marker)
        new = update(record)
        if new is None:
            return True, ""
        cond = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        try:
            resp = s3_client.put_object(
                Bucket=bucket, Key=marker, Body=json.dumps(new).encode(), **cond
            )
            # unquoted, as ``_current_etag`` / ``HeldKey.marker_etag`` hold it
            written = _etag(str((resp or {}).get("ETag", ""))) or _current_etag(
                s3_client, bucket, marker
            )
            return True, written
        except Exception as e:  # noqa: BLE001 - only a lost race is retried
            # a marker deleted between the read and an ``IfMatch`` put answers 404/NoSuchKey: that
            # is a lost race too (the re-read finds no ETag and creates it with ``IfNoneMatch``)
            gone = bool(etag) and is_s3_not_found(e)
            if s3_error_code(e) not in PRECONDITION_CODES and not gone:
                raise
    return False, ""


def hold_for_retry(
    s3_client,
    bucket: str,
    keys: list,
    reason: str,
    etags: "Dict[str, str] | None" = None,
) -> int:
    """Write the retry marker of every key in ``keys`` (see above). An existing marker of the same
    object is carried on: ``first_at`` stays, ``attempts`` goes up by one with every hold except a
    ``SCAN_NO_TIME`` one (no time left says nothing about the file), ``deadline_attempts`` only
    with a ``SCAN_DEADLINE`` hold while the scanner is shown alive (``_deadline_counts``). The
    write is conditional on the marker's ETag and re-reads on a lost race, so two invocations
    holding the same key never lose an increment. Returns how many were written; a failure is
    ALERTED (the key then waits for a re-upload) and never raises."""
    written = 0
    alive_at = scanner_alive_at(s3_client, bucket) if reason == SCAN_DEADLINE else 0.0
    for key in keys:
        etag = _etag((etags or {}).get(key, "")) or _current_etag(
            s3_client, bucket, key
        )

        def update(record: dict, key=key, etag=etag) -> dict:
            now = _time.time()
            h = _held_history(record, etag)
            counts = reason == SCAN_DEADLINE and _deadline_counts(h, alive_at)
            return {
                "key": key,
                "reason": reason,
                "etag": etag,
                "at": now,
                "first_at": h.first_at or now,
                "attempts": h.attempts + (reason != SCAN_NO_TIME),
                "deadline_attempts": h.deadline_attempts + counts,
                "alerted": h.alerted,
            }

        try:
            if _update_marker(s3_client, bucket, held_marker(key), update):
                written += 1
                continue
            err = "PreconditionFailed"
        except Exception as e:  # noqa: BLE001 - said: nothing retries this key
            err = type(e).__name__
        observe_error(
            "av",
            "hold_marker_failed",
            key=key,
            err=err,
            note=f"{key} was held back ({reason}) but its retry marker could not be written, "
            "so nothing retries it: re-upload it, and give the trigger role s3:PutObject on "
            "av-scan/",
        )
    return written


#: who is retrying a held key right now: one object per key, created with ``IfNoneMatch="*"`` so two
#: invocations never retry the same key (the retry costs a scan task). Not under ``HELD_MARKERS``
#: (it is no hold), and never a record
HELD_CLAIMS = "av-scan/held-claim/"
#: a claim older than this is a crashed invocation's (a Lambda ends in 15 min) and may be taken over
HELD_CLAIM_TTL_S = 20 * 60


def held_claim(key: str) -> str:
    return f"{HELD_CLAIMS}{key}.json"


def _take_stale_claim(s3_client, bucket: str, marker: str, now: float) -> bool:
    """True when the existing claim is older than ``HELD_CLAIM_TTL_S`` (or unreadable) and this
    caller replaced it (``IfMatch`` its ETag: of two takers only one wins)."""
    record, etag = _read_marker_etag(s3_client, bucket, marker)
    if not etag or now - _number(record.get("at")) < HELD_CLAIM_TTL_S:
        return False
    try:
        s3_client.put_object(
            Bucket=bucket, Key=marker, Body=_claim_body(now), IfMatch=etag
        )
        return True
    except (
        Exception
    ) as e:  # noqa: BLE001 - another taker won, or a real error (said by caller)
        if s3_error_code(e) in PRECONDITION_CODES or is_s3_not_found(e):
            return False  # lost the race (or the claim was released meanwhile)
        raise


def _claim_body(now: float) -> bytes:
    return json.dumps({"at": now, "pid": os.getpid()}).encode()


def claim_held_keys(
    s3_client, bucket: str, keys: list, markers: "Dict[str, str] | None" = None
) -> list:
    """The keys of ``keys`` this caller may retry now: it created (or took over a stale) claim for
    each; a key another invocation is retrying is left out. A claim that cannot be written leaves
    its key out too (said): a key is never retried twice, and its marker stays for the next drain.
    ``markers`` (key -> the held marker's ETag as ``take_held_detailed`` read it): once the claim is
    won the marker is read again, and a key whose marker is gone or changed (another invocation
    retried it between the listing and the claim) is dropped and its claim released. Never raises.
    """
    mine = []
    for key in keys:
        marker, now = held_claim(key), _time.time()
        try:
            try:
                s3_client.put_object(
                    Bucket=bucket, Key=marker, Body=_claim_body(now), IfNoneMatch="*"
                )
                won = True
            except Exception as e:  # noqa: BLE001 - a claim that exists is not an error
                if s3_error_code(e) not in PRECONDITION_CODES:
                    raise
                won = _take_stale_claim(s3_client, bucket, marker, now)
        except (
            Exception
        ) as e:  # noqa: BLE001 - said: the key is retried by the next drain
            observe_warn(
                "av",
                "held_claim_failed",
                key=key,
                err=type(e).__name__,
                note=f"{key} was not retried this drain: its claim under {HELD_CLAIMS} could not "
                "be taken. Its hold marker stays and the next drain retries it. Check the "
                "trigger role's s3:PutObject/GetObject on av-scan/",
            )
            continue
        if (
            won
            and markers is not None
            and not _marker_unchanged(s3_client, bucket, key, markers.get(key, ""))
        ):
            release_held_claims(s3_client, bucket, [key])
            continue
        if won:
            mine.append(key)
    return mine


def _marker_unchanged(s3_client, bucket: str, key: str, etag: str) -> bool:
    """True when the held marker of ``key`` still exists with ``etag`` (an unreadable marker is
    not: the key waits for the next drain)."""
    return bool(etag) and _current_etag(s3_client, bucket, held_marker(key)) == _etag(
        etag
    )


def release_held_claims(s3_client, bucket: str, keys: list) -> None:
    """Drop the claims ``claim_held_keys`` took (a claim left behind expires after
    ``HELD_CLAIM_TTL_S``). Never raises."""
    for key in keys:
        try:
            s3_client.delete_object(Bucket=bucket, Key=held_claim(key))
        except Exception:  # noqa: BLE001 - the claim expires by itself
            logger.warning("held claim of %s not released (it expires)", key)


def _list_held(s3_client, bucket: str) -> "list[str]":
    pages = s3_client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=HELD_MARKERS
    )
    return sorted(
        o["Key"]
        for page in pages
        for o in page.get("Contents", []) or []
        if o["Key"].endswith(".json")
    )


def settle_holds(s3_client, bucket: str, keys: list, still_held: "set[str]") -> None:
    """After a gate pass over ``keys``: drop the retry marker of each key that was NOT held again
    (it was cleared, quarantined or is gone). One listing; a failure is said and leaves the
    markers (the next pass drops them). Never raises."""
    try:
        existing = set(_list_held(s3_client, bucket))
    except Exception as e:  # noqa: BLE001 - said
        observe_warn(
            "av",
            "hold_settle_failed",
            err=type(e).__name__,
            note="the held-upload markers could not be listed, so settled ones stay and are "
            "re-sent through the gate once more. Check the role's s3:ListBucket",
        )
        return
    for key in keys:
        marker = held_marker(key)
        if key not in still_held and marker in existing:
            _delete_blocked_marker(s3_client, bucket, marker)


@dataclass
class HeldKey:
    """One live held upload: what the drain needs to retry it."""

    key: str
    reason: str = ""
    attempts: int = 0
    deadline_attempts: int = 0
    marker_etag: str = (
        ""  # the ETag of its held marker when it was read (``claim_held_keys``)
    )

    @property
    def alone(self) -> bool:
        """True when it is retried on its own (held for a full-window scan deadline, repeatedly)."""
        return self.deadline_attempts >= HELD_ALONE_ATTEMPTS


_HELD_ALERT_KEYS_MAX = 20  # keys named in the alert (the count says the rest)


def _held_due(record: dict, now: float) -> bool:
    """True when the held ``record`` is alert-worthy today: held ``HELD_ALERT_ATTEMPTS`` times or
    ``HELD_ALERT_AGE_S`` long, and not alerted yet today."""
    attempts = _count(record.get("attempts"))
    age = now - (_number(record.get("first_at")) or _number(record.get("at")) or now)
    if attempts < HELD_ALERT_ATTEMPTS and age < HELD_ALERT_AGE_S:
        return False
    return record.get("alerted") != _utc_day(now)


def _utc_day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _held_note(reasons: "set[str]") -> str:
    """What to do about the holds of ``reasons``: a deadline is the file's (retried alone, then
    quarantined), no-time is the invocation's, the rest is the scan infrastructure's."""
    parts = []
    if any(SCAN_DEADLINE in r for r in reasons):
        parts.append(
            "A file the scan task cannot finish is retried alone and, if it still times out "
            "while the scanner is alive, quarantined"
        )
    if any(SCAN_NO_TIME in r for r in reasons):
        parts.append(
            "Held for no time: no invocation had time left to launch a scan task (this does not "
            "count against the file). Check the Fargate vCPU quota, the drain backlog and "
            "av.max_parallel_scans / av.held_retry_max_tasks"
        )
    if any(SCAN_DEADLINE not in r and SCAN_NO_TIME not in r for r in reasons):
        parts.append(
            "This is not about the file: check the ClamAV task (AvScanTaskDef) logs, the "
            "signature database (freshclam task) and the Fargate quota"
        )
    return ". ".join(parts)


def _alert_held_too_long(
    s3_client, bucket: str, due: "list[tuple[str, dict, str]]", now: float
) -> "Dict[str, str]":
    """ONE alert per drain for every key in ``due`` ((marker, record, key): held
    ``HELD_ALERT_ATTEMPTS`` times or ``HELD_ALERT_AGE_S`` long), naming the keys. The day is kept
    in each marker (``alerted``) ONLY when the alert was delivered (a rate-limited one is retried
    on the next drain) and only while the marker still names the bytes that were alerted, so every
    drain and process stays quiet for the rest of the day. Returns the new ETag of each marker it
    wrote (marker -> ETag: a write changes it, see ``take_held_detailed``). Never raises.
    """
    if not due:
        return {}
    keys = [key for _m, _r, key in due]
    oldest = max(
        now - (_number(r.get("first_at")) or _number(r.get("at")) or now)
        for _m, r, _k in due
    )
    reasons = {str(r.get("reason", "")) for _m, r, _k in due}
    delivered = observe_alert(
        "av",
        "held_too_long",
        dedup_key="held_too_long",
        keys=",".join(keys[:_HELD_ALERT_KEYS_MAX]),
        count=len(keys),
        reasons=",".join(sorted(reasons)),
        oldest_h=round(oldest / 3600, 1),
        note=f"{len(keys)} upload(s) are held and still not scanned (the oldest for "
        f"{oldest / 3600:.1f} h; reasons: {', '.join(sorted(reasons))}), so they are not "
        f"processed: {', '.join(keys[:_HELD_ALERT_KEYS_MAX])}. {_held_note(reasons)}. "
        "This alert repeats once a day",
    )
    if not delivered:
        return {}  # not marked: the next drain alerts again
    return _mark_alerted(s3_client, bucket, due, _utc_day(now))


def _mark_alerted(
    s3_client, bucket: str, due: "list[tuple[str, dict, str]]", today: str
) -> "Dict[str, str]":
    """Keep ``today`` in each alerted marker (``alerted``): only on the CURRENT marker and only
    while it still names the bytes that were alerted (a hold written meanwhile keeps its attempts,
    a marker of a replacement object is not marked). Returns marker -> its NEW ETag for each one
    written (writing changes the ETag, and ``claim_held_keys`` drops a key whose marker's ETag is
    not the one it was listed with). Never raises."""
    written: "Dict[str, str]" = {}
    for marker, record, key in due:
        wanted = _etag(str(record.get("etag", "")))
        try:
            ok, new_etag = _update_marker_etag(
                s3_client,
                bucket,
                marker,
                lambda cur, wanted=wanted: (
                    dict(cur, alerted=today)
                    if cur and _etag(str(cur.get("etag", ""))) == wanted
                    else None
                ),
            )
            if ok and new_etag:
                written[marker] = new_etag
        except (
            Exception
        ) as e:  # noqa: BLE001 - said: the alert may repeat on the next drain
            observe_warn(
                "av",
                "held_alert_mark_failed",
                key=key,
                err=type(e).__name__,
                note="the once-a-day mark could not be written, so the held_too_long alert may "
                "repeat every drain. Check the role's s3:PutObject on av-scan/",
            )
    return written


#: the last-verdict record carries the day each liveness alert was last sent (``_alert_daily``)
_SILENT_FIELD = "silent_alerted"
_CANARY_FIELD = "canary_alerted"


def _alert_daily(s3_client, bucket: str, field: str, send) -> None:
    """Run ``send() -> bool (delivered)`` at most once a UTC day across drains and processes: the
    day is kept in ``field`` of ``LAST_VERDICT_KEY`` and only when ``send`` delivered (a
    rate-limited alert is retried by the next drain). A verdict seen (``record_verdict_seen``)
    only merges ``at`` into the record, so a day's mark stays (one alert a day, outage or not).
    Never raises."""
    today = _utc_day(_time.time())
    try:
        record, _etag_now = _read_marker_etag(s3_client, bucket, LAST_VERDICT_KEY)
    except Exception as e:  # noqa: BLE001 - said by the alert path below; alert anyway
        logger.warning(
            "%s could not be read for the daily alert mark: %s", LAST_VERDICT_KEY, e
        )
        record = {}
    if record.get(field) == today or not send():
        return
    try:
        _update_marker(
            s3_client,
            bucket,
            LAST_VERDICT_KEY,
            lambda cur: dict(cur, **{field: today}),
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - said: the alert may repeat on the next drain
        observe_warn(
            "av",
            "daily_alert_mark_failed",
            field=field,
            err=type(e).__name__,
            note=f"the once-a-day mark of the {field} alert could not be written to "
            f"{LAST_VERDICT_KEY}, so it may repeat every drain. Check the trigger role's "
            "s3:PutObject on av-scan/last_verdict.json",
        )


def _alert_scanner_silent(s3_client, bucket: str, alive_at: float, keys: list) -> None:
    """Alert (once a day) that files were held for a full-window scan deadline and no scan task has
    returned a trusted verdict since (``scanner_alive_at``: a correct canary, or a file verdict from a
    task whose canary did not fail). Such holds do not count against the files."""
    since = (
        datetime.fromtimestamp(alive_at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if alive_at
        else "the beginning (none recorded)"
    )

    def send() -> bool:
        return observe_alert(
            "av",
            "scanner_silent",
            dedup_key="scanner_silent",
            since=since,
            count=len(keys),
            keys=",".join(keys[:_HELD_ALERT_KEYS_MAX]),
            note=f"no scan task has returned a canary or file verdict since {since}, while "
            f"{len(keys)} held upload(s) ran into the scan deadline: check the ClamAV task "
            "(AvScanTaskDef) logs, the Fargate vCPU quota and the image pull, or freshclam / "
            "clamav-sigs/ (no signatures loaded). Their deadlines "
            "are NOT counted against the files (no file is quarantined for a scanner outage) "
            "and they stay held. This alert repeats once a day",
        )

    _alert_daily(s3_client, bucket, _SILENT_FIELD, send)


def _alert_canary_failed(s3_client, bucket: str, canary: Any) -> None:
    """Alert (once a day) that a scan task's EICAR canary was not reported infected: the scanner
    is faulty, so nothing it returned counts as proof it is alive."""
    got = canary if isinstance(canary, dict) else {}
    verdict, sig = str(got.get("verdict", "?")), str(got.get("signature", ""))

    def send() -> bool:
        return observe_alert(
            "av",
            "canary_failed",
            dedup_key="canary_failed",
            verdict=verdict,
            signature=sig,
            note=f"a ClamAV scan task scanned the EICAR test string and got verdict {verdict!r} "
            f"(signature {sig!r}) instead of infected/EICAR, so its scanner or signature database "
            "is faulty. That task's CLEAN verdicts were discarded and its files are HELD (kept in "
            "place or in unscanned/, retried every drain, never promoted, quarantined or counted "
            "against the file); an INFECTED verdict of it still quarantines. Held uploads' scan "
            "deadlines are NOT counted against the files either. Check the signature database "
            "(freshclam task, s3 clamav-sigs/) and the AvScanTaskDef log. This alert repeats "
            "once a day",
        )

    _alert_daily(s3_client, bucket, _CANARY_FIELD, send)


def _list_held_by_age(s3_client, bucket: str) -> "list[str]":
    """The held markers, the longest-held first (the marker is rewritten with every hold, so its
    LastModified is the last retry): a retry limit then rotates through the backlog."""
    pages = s3_client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=HELD_MARKERS
    )
    found = [
        o
        for page in pages
        for o in page.get("Contents", []) or []
        if o["Key"].endswith(".json")
    ]

    def age_key(o) -> "tuple[float, str]":
        stamp = o.get("LastModified")
        return (stamp.timestamp() if hasattr(stamp, "timestamp") else 0.0, o["Key"])

    return [o["Key"] for o in sorted(found, key=age_key)]


def _read_held(s3_client, bucket: str, marker: str) -> "tuple[dict, str]":
    """(record, marker ETag) of a held marker; ({}, "") when unreadable (the key is retried)."""
    try:
        return _read_marker_etag(s3_client, bucket, marker)
    except (
        Exception
    ):  # noqa: BLE001 - unreadable marker: the key is retried unless it is gone
        return {}, ""


def _drop_foreign_marker(s3_client, bucket: str, marker: str) -> None:
    # a control marker, not a record, and outside the contentrepository mapping: any other key
    # would send an unrelated object through the gate. Alerted, then deleted
    observe_error(
        "av",
        "held_marker_foreign",
        marker=marker,
        note=f"{marker} does not name a {CONTENT_PREFIX} key, so it was deleted (it is "
        "a control marker, not a record). Find what wrote it under av-scan/held/",
    )
    _delete_blocked_marker(s3_client, bucket, marker)


def take_held_detailed(
    s3_client, bucket: str, limit: int = 25, scanner: Any = None
) -> "list[HeldKey]":
    """The uploads the gate must run again: up to ``limit`` with a live retry marker (the object is
    there and still has the marker's ETag), the longest-held first, with their hold history. The
    markers are read in that order and only until ``limit`` live ones are found. A marker whose
    object is gone or was replaced is dropped (a replacement has its own upload event); a marker
    that is not an upload is alerted once and deleted. Keys held too often or too long are alerted
    in ONE alert (once a day each), and so is a scanner that returned no trusted verdict since a held
    key ran into the scan deadline (``_check_scanner_silent``; ``scanner`` probes it first). Never
    raises."""
    try:
        markers = _list_held_by_age(s3_client, bucket)
    except Exception as e:  # noqa: BLE001 - said
        observe_error(
            "av",
            "held_list_failed",
            err=type(e).__name__,
            note="the held-upload markers could not be listed, so held uploads are not retried "
            "this drain. Check the trigger role's s3:ListBucket and s3:GetObject on av-scan/",
        )
        return []
    live: "list[HeldKey]" = []
    due: "list[tuple[str, dict, str]]" = []
    deadline_held: "list[tuple[str, float]]" = []
    now_t = _time.time()
    for marker in markers:
        if len(live) >= max(0, limit):
            break
        held = _live_held(s3_client, bucket, marker)
        if held is None:
            continue
        record, entry = held
        if _held_due(record, now_t):
            due.append((marker, record, entry.key))
        if entry.reason == SCAN_DEADLINE:
            deadline_held.append((entry.key, _number(record.get("at"))))
        live.append(entry)
    fresh = _alert_held_too_long(s3_client, bucket, due, now_t)
    for (
        h
    ) in (
        live
    ):  # marking the alert rewrote the marker: keep the ETag the claim compares to
        h.marker_etag = fresh.get(held_marker(h.key), h.marker_etag)
    _check_scanner_silent(s3_client, bucket, deadline_held, scanner)
    return live


def _live_held(s3_client, bucket: str, marker: str) -> "tuple[dict, HeldKey] | None":
    """(record, HeldKey) of a held marker whose object is there with the marker's ETag; None when
    the marker was dropped here (a foreign one, or its object is gone or was replaced).
    """
    key = marker[len(HELD_MARKERS) : -len(".json")]
    if not key.startswith(CONTENT_PREFIX):
        _drop_foreign_marker(s3_client, bucket, marker)
        return None
    record, marker_etag = _read_held(s3_client, bucket, marker)
    marked = _etag(str(record.get("etag", "")))
    now = _current_etag(s3_client, bucket, key)
    if not now and not _exists(s3_client, bucket, key):
        _delete_blocked_marker(s3_client, bucket, marker)  # gone
        return None
    if marked and now and marked != now:
        _delete_blocked_marker(s3_client, bucket, marker)  # replaced
        return None
    return record, HeldKey(
        key,
        str(record.get("reason", "")),
        _count(record.get("attempts")),
        _count(record.get("deadline_attempts")),
        marker_etag,
    )


#: ``EcsClamavScanner.probe`` outcomes: the canary came back correct / came back wrong (the canary
#: alert was sent) / nothing came back / no time was left to try
PROBE_ALIVE, PROBE_FAULT, PROBE_SILENT, PROBE_SKIPPED = (
    "alive",
    "fault",
    "silent",
    "skipped",
)


def _check_scanner_silent(
    s3_client, bucket: str, deadline_held: list, scanner: Any = None
) -> None:
    """When a key was held for the scan deadline after the last trusted verdict, nothing proves the
    scanner alive: ``scanner.probe`` (a scan task with no files, only the canary) runs when given
    (an idle system has no other upload to prove it). Alert (once a day) only when the probe ran and
    got nothing back, or when there is no scanner to probe with."""
    if not deadline_held:
        return
    alive_at = scanner_alive_at(s3_client, bucket)
    silent = [k for k, at in deadline_held if alive_at <= at]
    if not silent:
        return
    if scanner is not None:
        outcome = scanner.probe(bucket)
        if outcome != PROBE_SILENT:
            return  # alive (recorded), a faulty canary (alerted) or no time (next drain)
        alive_at = scanner_alive_at(s3_client, bucket)
    _alert_scanner_silent(s3_client, bucket, alive_at, silent)


def take_held(s3_client, bucket: str, limit: int = 25) -> "list[str]":
    """The keys of ``take_held_detailed`` (see there)."""
    return [h.key for h in take_held_detailed(s3_client, bucket, limit)]


# --- a file ClamAV cannot scan completely (over its limits) is alerted ONCE ----------------------
OVERSIZE_MARKERS = "av-scan/oversize/"


def _oversize_marker_pairs(s3_client, bucket: str) -> "set[tuple[str, str]]":
    """The (key, ETag) pairs of every oversize marker: ONE prefix listing (a HEAD per file would
    cost more as files accumulate). A failed listing yields no pairs, so the drain scans as it did
    before this skip existed (costs a task, never skips a scan), said once per drain."""
    pairs: set = set()
    try:
        for page in s3_client.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=OVERSIZE_MARKERS
        ):
            for obj in page.get("Contents", []) or []:
                name = obj["Key"][len(OVERSIZE_MARKERS) :]
                if name.endswith(".json") and "." in name[:-5]:
                    key, etag = name[:-5].rsplit(
                        ".", 1
                    )  # an ETag has no dot, a key may
                    pairs.add((key, etag))
    except Exception as e:  # noqa: BLE001 - said; the drain then scans every key
        observe_warn(
            "av",
            "oversize_marker_list_failed",
            reason=type(e).__name__,
            note="the oversize markers could not be listed, so files too large to scan are sent "
            "to the scanner again this drain (one Fargate task). Check the role's s3:ListBucket "
            f"on {OVERSIZE_MARKERS}",
        )
    return pairs


def split_held_oversize(
    s3_client, bucket: str, objects: "dict[str, str]"
) -> "tuple[list[str], list[str]]":
    """(keys to scan, keys held) for ``objects`` (key -> current ETag, as listed). A key is HELD
    when an oversize marker exists for its key AND its CURRENT ETag: the operator was already
    alerted for exactly these bytes. A key without an ETag, or with another ETag (a replaced
    file), is scanned. One marker listing per call, none when nothing is listed."""
    if not objects:
        return [], []
    marked = _oversize_marker_pairs(s3_client, bucket)
    scan: list[str] = []
    held: list[str] = []
    for key, etag in objects.items():
        (held if etag and (key, _etag(etag)) in marked else scan).append(key)
    return scan, held


def _unscannable_note(r: "ScanResult", where: str, bucket: str, marker: str) -> str:
    """What the ONE alert for a file ClamAV cannot scan completely says. ``where``: ``upload
    gate`` (the file was quarantined) or the drain (it stays in unscanned/ and is held).
    """
    why = {
        LIMITS_EXCEEDED: f"({r.size} bytes: over its size/scan/recursion limit)",
        UNSCANNABLE_ENCRYPTED: "(it is a password-protected archive or document)",
        UNSCANNABLE_BROKEN: "(it is a corrupt archive or document)",
    }.get(r.detail, f"({r.detail})")
    head = f"ClamAV cannot scan {r.key} completely {why}, so it is NOT cleared (fail-closed)."
    if where == "upload gate":
        return (
            f"{head} It was moved to quarantine/ (never processed). This is the ONLY alert for "
            "these bytes. To release it: scan it offline, then upload it again as a new "
            "(unprotected / repaired / split) file. A replaced file (new ETag) is scanned again"
        )
    return (
        f"{head} It stays in unscanned/. This is the ONLY alert: from now on the 15-minute "
        "drain skips this exact file (no scanner task; the drain summary counts it as "
        "held_oversize and a weekly reminder lists it) until its bytes change. To release it: "
        "for a size limit raise AV_MAX_FILESIZE / AV_MAX_SCANSIZE (Dockerfile.clamav / "
        f"AvScanTaskDef, max 4000M), then delete the marker s3://{bucket}/{marker} so the next "
        "drain scans it again; or scan it offline and move it to its production key by hand. "
        "To remove it: delete the file (and the marker) from unscanned/. A replaced file (new "
        "ETag) is scanned again"
    )


def _alert_oversize_once(s3_client, bucket: str, r: "ScanResult", where: str) -> None:
    """ONE actionable alert (key, size, what to do) for a file ClamAV cannot scan completely
    (over its limits, encrypted, broken); the marker (key + ETag) keeps every later drain and every
    process quiet about the SAME bytes. The file stays unscanned (fail-closed) until an operator
    acts. Never raises."""
    marker = f"{OVERSIZE_MARKERS}{r.key}.{_etag(r.etag) or 'no-etag'}.json"
    try:
        s3_client.head_object(Bucket=bucket, Key=marker)
        return  # already alerted for these bytes
    except (
        Exception
    ) as e:  # noqa: BLE001 - not found is the normal case, the rest alerts again
        if not is_s3_not_found(e):
            logger.warning("oversize marker check failed for %s: %s", r.key, e)
    try:
        body = json.dumps(
            {
                "key": r.key,
                "size": r.size,
                "etag": r.etag,
                "detail": r.detail,
                "at": _time.time(),
            }
        )
        s3_client.put_object(Bucket=bucket, Key=marker, Body=body.encode())
        marked = ""
    except Exception as e:  # noqa: BLE001 - said in the alert
        marked = (
            f" (the once-only marker could not be written: {type(e).__name__}; this alert "
            "may repeat hourly)"
        )
    _alert_windowed(
        "file_too_large_to_scan" if r.detail == LIMITS_EXCEEDED else "file_unscannable",
        (r.key, "limits"),
        True,
        key=r.key,
        size=r.size,
        where=where,
        detail=r.detail,
        note=_unscannable_note(r, where, bucket, marker) + marked,
    )


# the upload gate reads a text-suffix object to tell real text from a renamed binary (``needs_scan``
# sniffs the WHOLE body - a binary may follow a long text lead-in, so a prefix is not enough); a
# larger "text" file is not read, it is scanned
_SNIFF_MAX_BYTES = 16 * 1024 * 1024
# the sniffs of one gate pass run in a bounded pool, inside a time budget: a key not sniffed in time
# is scanned (the safe direction), so a big batch of text uploads cannot outrun the Lambda
_SNIFF_WORKERS = 8
_SNIFF_BUDGET_S = float(os.environ.get("AV_SNIFF_BUDGET_S", "120"))


def _gate_needs_scan(
    s3_client, bucket: str, key: str, deadline: "float | None" = None
) -> bool:
    """``needs_scan`` for an upload that is already in the bucket: a key that needs a scan by its
    name does; a text-suffix key is read (up to ``_SNIFF_MAX_BYTES``) and scanned unless the bytes
    really are text. A key that cannot be read or sized, or reached after ``deadline`` (a
    ``time.monotonic()`` value), is scanned (the safe direction).
    """
    if needs_scan(key):
        return True
    if key.startswith(UNSCANNED_PREFIX) or key.startswith(_INTERNAL_PREFIXES):
        return False
    if deadline is not None and _time.monotonic() > deadline:
        observe_warn_counted(
            "av",
            "sniff_budget_exhausted",
            key=("budget",),
            every=50,
            note="the upload gate ran out of its time budget for reading text uploads, so the "
            "remaining ones are scanned instead of sniffed (safe, a little slower). If it "
            "repeats, raise AV_SNIFF_BUDGET_S or upload fewer files at once",
        )
        return True
    try:
        size = s3_client.head_object(Bucket=bucket, Key=key)["ContentLength"]
        if size > _SNIFF_MAX_BYTES:
            return True
        body = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
    except (
        Exception
    ) as e:  # noqa: BLE001 - scan it: a file we cannot read is not known to be text
        logger.warning("AV gate: cannot read %s to sniff it, scanning it: %s", key, e)
        return True
    return needs_scan(key, body) if isinstance(body, bytes) else True


def _gate_binaries(s3_client, bucket: str, keys: list) -> "set[str]":
    """The keys of ``keys`` that must be scanned (``_gate_needs_scan``). The text-suffix keys are
    each read to be sniffed: in a pool of ``_SNIFF_WORKERS`` threads and inside
    ``_SNIFF_BUDGET_S``, so a batch of many text uploads is neither serial nor unbounded.
    """
    unique = list(dict.fromkeys(keys))
    scan = {k for k in unique if needs_scan(k)}
    sniff = [
        k
        for k in unique
        if k not in scan
        and not k.startswith(UNSCANNED_PREFIX)
        and not k.startswith(_INTERNAL_PREFIXES)
    ]
    if not sniff:
        return scan
    deadline = _time.monotonic() + _SNIFF_BUDGET_S
    with ThreadPoolExecutor(max_workers=min(_SNIFF_WORKERS, len(sniff))) as pool:
        verdicts = pool.map(
            lambda k: _gate_needs_scan(s3_client, bucket, k, deadline), sniff
        )
        scan.update(k for k, needs in zip(sniff, verdicts) if needs)
    return scan


def _partition_gate(s3_client, bucket: str, keys: list) -> "tuple[list, list]":
    """(the binaries to scan, the keys that are clear without a scan): text, and the objects an
    operator released (``operator_released``; their held markers are settled here)."""
    scan_set = _gate_binaries(s3_client, bucket, keys)
    binaries = [k for k in dict.fromkeys(keys) if k in scan_set]
    released = operator_released(s3_client, bucket, binaries)
    if released:
        settle_holds(s3_client, bucket, sorted(released), set())
    clear = [k for k in keys if k not in scan_set or k in released]
    return [k for k in binaries if k not in released], clear


def scan_and_gate(
    s3_client,
    bucket: str,
    keys: list[str],
    scanner: Scanner,
    *,
    region: str = "",
) -> AvOutcome:
    """Scan the keys that need it and gate them. The caller passes the full content batch; the
    keys that need a scan (``needs_scan``: deny-by-default, a text-suffix key is sniffed) are
    scanned, infected AND unscannable (fail-closed) files are quarantined + the freeze hook fires,
    and the outcome says which keys are clear to proceed. A key that is really text is always clear
    (never scanned). A verdict holds only for the object that was scanned (``_bind_results``). A
    key the scan could not judge (stale signature database, malformed result, scan budget, an
    unreadable object: ``_HOLD_DETAILS``) is HELD, not quarantined: it stays in place, is not
    advanced, and is retried by the drain (``hold_for_retry`` / ``take_held``).

    Never raises — any internal failure fails closed (quarantine), so ingestion
    cannot be stalled by this gate but also cannot advance an unscanned binary.
    """
    region = region or get_aws_region()
    binaries, clean = _partition_gate(s3_client, bucket, keys)
    outcome = AvOutcome(scanned=bool(binaries), clean_keys=clean)
    if not binaries:
        return outcome  # text-only / released -> no scan, no container launch

    results = _bind_results(
        s3_client, bucket, _scan_binaries_failclosed(scanner, bucket, binaries)
    )

    outcome.results = results
    for r in results:
        _gate_result(r, outcome, s3_client, bucket, region)
    _hold_unjudged(outcome, s3_client, bucket, keys, region)
    _emit_av_summary(outcome)
    return outcome


# --- an upload an OPERATOR scanned offline and released (``scripts/av_release.py``) -----------------
#: one record per released key (``av-scan/released/<key>.json``): who, when, why, and the ETag(s) of
#: the bytes the operator scanned. The gate lets exactly those bytes through without a scan (a
#: replacement upload has another ETag and is scanned). History is kept in the record, never deleted
RELEASED_MARKERS = "av-scan/released/"


def released_marker(key: str) -> str:
    return f"{RELEASED_MARKERS}{key}.json"


def _list_released(s3_client, bucket: str) -> "set[str]":
    """The record keys under ``RELEASED_MARKERS`` (one listing per gate pass; empty almost always).
    A failed listing yields none: every binary is scanned as before (said)."""
    try:
        pages = s3_client.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=RELEASED_MARKERS
        )
        return {o["Key"] for p in pages for o in p.get("Contents", []) or []}
    except Exception as e:  # noqa: BLE001 - scanned as before
        observe_warn(
            "av",
            "released_list_failed",
            err=type(e).__name__,
            note="the operator release records could not be listed, so every binary is scanned "
            "(none is let through). Check the role's s3:ListBucket on the bucket",
        )
        return set()


def _current_identity(s3_client, bucket: str, key: str) -> "tuple[str, str]":
    """(ETag, VersionId) of the object now; ("", "") when it cannot be read (then nothing is
    released: the safe direction)."""
    try:
        head = s3_client.head_object(Bucket=bucket, Key=key)
        return _etag(head.get("ETag", "")), str(head.get("VersionId") or "")
    except Exception:  # noqa: BLE001 - unreadable: not released
        return "", ""


def _release_matches(record: dict, etag: str, version: str) -> bool:
    """True when the object (``etag``, ``version``) is one the record released. The VersionId is
    what binds a release to ONE stored object (a replacement upload has another, so a record needs
    no expiry); a record without a VersionId (or an unversioned object) releases nothing.
    """
    versions = {str(v) for v in record.get("version_ids") or [] if v}
    etags = {_etag(str(e)) for e in record.get("etags") or []} - {""}
    return bool(version and etag and version in versions and etag in etags)


def operator_released(s3_client, bucket: str, keys: list) -> "set[str]":
    """The keys of ``keys`` whose CURRENT object (VersionId and ETag) an operator released (offline
    scan, audit record under ``RELEASED_MARKERS``). A record that cannot be read or parsed releases
    nothing (said). Never raises."""
    if not keys:
        return set()
    listed = _list_released(s3_client, bucket)
    out: "set[str]" = set()
    for key in keys:
        if released_marker(key) not in listed:
            continue
        etag, version = _current_identity(s3_client, bucket, key)
        try:
            record = _read_marker(s3_client, bucket, released_marker(key))
            matches = _release_matches(record, etag, version)
        except Exception as e:  # noqa: BLE001 - unreadable record: not released (said)
            observe_warn(
                "av",
                "released_record_unreadable",
                key=key,
                err=type(e).__name__,
                note=f"the release record {released_marker(key)} cannot be read or is corrupt, so "
                f"{key} is scanned like any other upload (not released). Re-run "
                "scripts/av_release.py to write it again, or check the role's s3:GetObject on "
                "av-scan/released/",
            )
            continue
        if matches:
            out.add(key)
            observe_info(
                "av",
                "operator_released",
                key=key,
                who=str(record.get("who", "")),
                version_id=version,
                note="not scanned: an operator released this object after an offline scan",
            )
    return out


def _hold_unjudged(
    outcome: AvOutcome, s3_client, bucket: str, keys: list, region: str = ""
) -> None:
    """Record the retry marker of every result the scan could not judge (not an object that was
    replaced: its own upload event handles it) and drop the markers of the keys of this pass that
    were judged. A SINGLE file that ran into the scan deadline of a full poll window at its
    ``HELD_QUARANTINE_ATTEMPTS``-th such hold (``deadline_attempts``) is quarantined instead (fail-closed; moved, never deleted): the file is the poison, and the
    other holds (stale database, budget, unchecked binding) are not a property of the file, so they
    never quarantine. Never raises."""
    held = [
        r
        for r in outcome.results
        if r.verdict is Verdict.ERROR
        and r.detail in _HOLD_DETAILS
        and r.detail != OBJECT_CHANGED
    ]
    poison = _poison_singleton(outcome, s3_client, bucket, held)
    if poison is not None:
        held = [r for r in held if r is not poison]
        _quarantine_poison(poison, outcome, s3_client, bucket, region)
    _write_holds(s3_client, bucket, held)
    settle_holds(s3_client, bucket, list(keys), {r.key for r in held})


def _write_holds(s3_client, bucket: str, held: list) -> None:
    """The retry markers of the held results, one reason per marker (the result's detail)."""
    for detail in sorted({r.detail for r in held}):
        group = [r for r in held if r.detail == detail]
        hold_for_retry(
            s3_client,
            bucket,
            [r.key for r in group],
            detail,
            {r.key: r.etag for r in group},
        )


def _quarantine_poison(r, outcome, s3_client, bucket: str, region: str) -> None:
    """Quarantine the file whose single-file scan ran into the deadline too often (alerted)."""
    outcome.unscanned_keys.remove(r.key)  # _quarantine_and_freeze adds it again
    observe_error(
        "av",
        "held_quarantined",
        key=r.key,
        reason=SCAN_DEADLINE,
        deadline_attempts=HELD_QUARANTINE_ATTEMPTS,
        note=f"{r.key} ran into the scan deadline when scanned alone "
        f"{HELD_QUARANTINE_ATTEMPTS} times, so it was quarantined (moved to quarantine/ with a "
        "needs-review marker, never deleted; fail-closed). Review the file, and re-upload it "
        "if it is wanted",
    )
    _quarantine_and_freeze(r, outcome, s3_client, bucket, region)


def _poison_singleton(outcome: AvOutcome, s3_client, bucket: str, held: list):
    """The one result of a single-file scan that ran into the scan deadline for the
    ``HELD_QUARANTINE_ATTEMPTS``-th COUNTED time (``deadline_attempts``: only full-window deadlines
    while the scanner is shown alive count, never the other holds or a scanner outage), else None.
    """
    if len(outcome.results) != 1 or len(held) != 1 or held[0].detail != SCAN_DEADLINE:
        return None
    r = held[0]
    history = _held_history(_held_record(s3_client, bucket, r.key), _etag(r.etag))
    if not _deadline_counts(history, scanner_alive_at(s3_client, bucket)):
        return None
    return r if history.deadline_attempts + 1 >= HELD_QUARANTINE_ATTEMPTS else None


def _emit_av_summary(outcome: AvOutcome) -> None:
    """Rollup for the scan batch. A non-empty quarantine set is a LOUD warning (never a silent
    count=0-as-ok); an all-clear batch is info. (observe* never raise.)"""
    q = len(outcome.quarantined_keys)
    u = len(outcome.unscanned_keys)
    counts: Dict[str, Any] = {
        "scanned": len(outcome.results),
        "clean": len(outcome.clean_keys),
        "quarantined": q,
        "unscanned": u,
    }
    if q or u:
        observe_warn(
            "av",
            "summary",
            note="files were quarantined or left unscanned and none of them is promoted; "
            "see the av.* lines above for each file, then re-upload or review them",
            **counts,
        )
    else:
        observe_info("av", "summary", **counts)


def _scan_binaries_failclosed(
    scanner: Scanner, bucket: str, binaries: list, *, alert: bool = True
) -> list:
    """Scan the binaries; fail closed (Verdict.ERROR) if the scanner raises AND for any binary
    the scanner did not report on. Preserves the fail-closed security contract exactly.
    """
    from src.utils.observe import observe_error

    try:
        results = scanner.scan(bucket, binaries)
    except Exception as e:  # noqa: BLE001 - scanner must not, but fail closed
        logger.error("AV scanner raised (failing closed): %s", e)
        observe_error(
            "av",
            "scanner_error",
            # the upload gate alerts at once (its unscannable uploads are quarantined, outside
            # unscanned/: no backstop sees them); the drain's files wait in unscanned/ (the
            # stuck-files backstop and the run's AV line say it) - owner 2026-12-11
            escalate=alert,
            binaries=len(binaries),
            detail=str(e)[:120],
            action="fail_closed_all",
            note="the scanner raised, so every binary in this batch stays quarantined "
            "(fail-closed); check the ClamAV scanner and re-drain",
        )
        results = [
            ScanResult(k, Verdict.ERROR, detail="scanner raised") for k in binaries
        ]

    return _one_result_per_key(results, binaries)


_VERDICT_RANK = {Verdict.CLEAN: 0, Verdict.ERROR: 1, Verdict.INFECTED: 2}


def _one_result_per_key(results: list, requested: list) -> list:
    """Exactly one result for each REQUESTED key, in request order: a result for a key nobody asked
    about is dropped (counted: a clean extra must never be promoted), duplicates collapse to the
    worst verdict (infected > error > clean), and a key the scanner did not report on is ERROR
    (fail-closed)."""
    wanted = set(requested)
    worst: Dict[str, ScanResult] = {}
    for r in results:
        if r.key not in wanted:
            observe_warn_counted(
                "av",
                "unrequested_result",
                key=(r.key,),
                every=10,
                note="the scanner returned a result for a file that was not scanned in this "
                "batch; it is ignored (never promoted). Check the AvScanTaskDef image matches "
                "the trigger's code",
                result_for=r.key,
            )
            continue
        cur = worst.get(r.key)
        if cur is None or _VERDICT_RANK[r.verdict] > _VERDICT_RANK[cur.verdict]:
            worst[r.key] = r
    return [
        worst.get(k) or ScanResult(k, Verdict.ERROR, detail=RESULT_MALFORMED)
        for k in dict.fromkeys(requested)
    ]


def _binding_problem(s3_client, bucket: str, r: "ScanResult") -> str:
    """ "" when the object at ``r.key`` is still the one the scanner read; else why the verdict
    cannot be trusted (``OBJECT_CHANGED...``: the object is another one; ``BIND_UNCHECKED...``: it
    could not be read back to check, a transient error). The object is the same only when ALL that
    were recorded agree: its ETag, its VersionId (when the scanner saw one) and its SHA-256
    checksum (when S3 holds one: an upload without a checksum falls back to VersionId + ETag).
    """
    if not r.etag:
        return (
            f"{RESULT_MALFORMED}: the scan result carries no ETag (it does not say which bytes "
            "were scanned)"
        )
    try:
        head = s3_client.head_object(Bucket=bucket, Key=r.key, ChecksumMode="ENABLED")
    except Exception as e:  # noqa: BLE001 - classified in the returned reason
        if is_s3_not_found(e):
            return f"{OBJECT_CHANGED}: the object is gone"
        return (
            f"{BIND_UNCHECKED}: cannot read the object to check it "
            f"({s3_error_code(e) or type(e).__name__})"
        )
    return _binding_mismatch(r, head)


def _binding_mismatch(r: "ScanResult", head: dict) -> str:
    """ "" when the HEAD of the object now agrees with everything the scanner recorded (ETag, and
    the VersionId / SHA-256 when it recorded them); else the ``OBJECT_CHANGED`` reason.
    """
    if _etag(head.get("ETag", "")) != _etag(r.etag):
        return f"{OBJECT_CHANGED}: scanned ETag {r.etag}, now {head.get('ETag', '')}"
    version = str(head.get("VersionId") or "")
    if r.version_id and r.version_id != "null" and version != r.version_id:
        return (
            f"{OBJECT_CHANGED}: scanned version {r.version_id}, now {version or 'none'}"
        )
    if r.checksum_sha256 and str(head.get("ChecksumSHA256") or "") != r.checksum_sha256:
        return (
            f"{OBJECT_CHANGED}: the SHA-256 checksum differs from the scanned object's"
        )
    return ""


def _bind_results(s3_client, bucket: str, results: list) -> list:
    """Bind each CLEAN/INFECTED verdict to the bytes it was about: a result whose object changed
    since the scan (or that does not say which object it scanned) becomes ERROR, so nothing is
    promoted or cleared on a verdict about other bytes. Counted, naming the file. ERROR results
    pass through."""
    bound = []
    for r in results:
        problem = (
            "" if r.verdict is Verdict.ERROR else _binding_problem(s3_client, bucket, r)
        )
        if not problem:
            bound.append(r)
            continue
        observe_warn_counted(
            "av",
            "scan_not_bound",
            key=(r.key,),
            every=10,
            object=r.key,
            problem=problem,
            note="the scan verdict does not apply to the object now at this key, so it is NOT "
            "promoted or cleared; it is scanned again (next drain / its own upload event). If "
            "it repeats for one key, find out who rewrites it",
        )
        head = problem.split(":", 1)[0]
        detail = head if head in _HOLD_DETAILS else problem[:120]
        bound.append(ScanResult(r.key, Verdict.ERROR, detail=detail, etag=r.etag))
    return bound


def _gate_result(r, outcome, s3_client, bucket: str, region: str) -> None:
    """Gate one scan result: CLEAN -> clear; INFECTED or ERROR -> quarantine (fail-closed) and,
    for INFECTED, freeze the submitter. Mutates ``outcome`` in place."""
    if r.verdict is Verdict.ERROR and r.detail in _HOLD_DETAILS:
        # not a property of the file (replaced after the scan, stale signature database, malformed
        # result, scan budget, unreadable object): HELD in place, never advanced and NOT
        # quarantined. A replaced object is a new upload that goes through the gate on its own
        # event; the others are retried by the drain (``_hold_unjudged`` writes their marker)
        outcome.unscanned_keys.append(r.key)
        observe(
            "av",
            "verdict",
            status="warn",
            key=r.key,
            result="held",
            detail=r.detail,
            action="hold_in_place",
        )
        return
    if r.verdict is Verdict.CLEAN:
        outcome.clean_keys.append(r.key)
        observe(
            "av",
            "verdict",
            status="ok",
            key=r.key,
            result="clean",
        )
        return
    # INFECTED or ERROR -> quarantine (fail-closed), never advance. LOUD: a malware hit or a
    # scanner-unavailable fail-closed must NEVER be silent (session anti-swallow rule).
    if r.verdict is Verdict.INFECTED:
        observe_error(
            "av",
            "verdict",
            escalate=False,  # freeze_submitter below raises the operator alert
            key=r.key,
            result="infected",
            signature=r.signature or r.detail or "unknown",
            action="quarantine",
            note="malware found; the submitter is frozen and alerted separately",
        )
    else:
        observe(
            "av",
            "verdict",
            status="warn",
            key=r.key,
            result="scanner_unavailable",
            detail=(r.detail or "unknown"),
            action="quarantine_fail_closed",
        )
        if r.detail in UNSCANNABLE_FILE_DETAILS:
            _alert_oversize_once(s3_client, bucket, r, "upload gate")
    _quarantine_and_freeze(r, outcome, s3_client, bucket, region)


def _quarantine_and_freeze(r, outcome, s3_client, bucket: str, region: str) -> None:
    """Quarantine an INFECTED/ERROR result (fail-closed) and, for INFECTED, freeze the submitter.

    Submitter identity is read BEFORE _quarantine copy-DELETES the source key — a head_object on
    the deleted key would always return "" and permanently blind freeze_submitter."""
    (
        outcome.quarantined_keys
        if r.verdict is Verdict.INFECTED
        else outcome.unscanned_keys
    ).append(r.key)
    reason = (
        f"av-infected: {r.signature or r.detail}"
        if r.verdict is Verdict.INFECTED
        else f"av-unscannable (fail-closed): {r.detail}"
    )
    identity = (
        _submitter_identity(s3_client, bucket, r.key)
        if r.verdict is Verdict.INFECTED
        else ""
    )
    moved = _quarantine(
        s3_client,
        bucket,
        r.key,
        reason=reason,
        region=region,
        errors=outcome.move_errors,
        expected_etag=r.etag,
        version_id=r.version_id,
    )
    if r.verdict is Verdict.INFECTED and not moved:
        # still at its key: a retried batch finds it again, so the totals wait for the move
        outcome.infected_retry_keys.append(r.key)
    if r.verdict is Verdict.INFECTED:
        freeze_submitter(
            s3_client,
            bucket,
            identity,
            key=r.key,
            signature=r.signature or "unknown",
            region=region,
        )


# --- Three-zone staged-scan model (download-path AV, owner 2026-11-02) ----------------------------
# Downloaded binaries (maps/images, Phase 2/3) land in UNSCANNED_PREFIX/<prod-path> (mirrors the
# production structure). A scan cycle drains that prefix through the SAME scanner, then dispositions
# each by a PREFIX SWAP (easy operator movement):
#   CLEAN       -> <prod-path>                 (promote: strip UNSCANNED_PREFIX)
#   INFECTED    -> QUARANTINE_PREFIX/<prod-path> (virus zone)
#   UNSCANNABLE -> stays at UNSCANNED_PREFIX/<prod-path> (fail-closed; retried next cycle)
# Every zone mirrors the prod path, so a move is always a prefix swap. Positive findings alert via
# reject_to_review. Folder-exists is validated before placing/moving.
UNSCANNED_PREFIX = "unscanned/"
QUARANTINE_PREFIX = "quarantine/"
# every production prefix code stages binaries for (unscanned/<prefix>...): the drain promotes a
# clean one back there, so the drain's role needs s3:PutObject on exactly these (the IAM test
# tests/unit/test_lambda_roles.py checks the trigger role against this tuple, and this tuple
# against the modules' own prefix constants). output/ + artifacts/: ecs_entrypoint.s3_sync_up;
# the rest: S3Storage.write_bytes callers (find_pages, open_blocklists, corpus_links,
# award_source_pages, enrich_biographies)
STAGED_PREFIXES = (
    "output/",
    "artifacts/",
    "person_photos/",
    "award_sources/",
    "find-pages/",
    "link-lists/",
    "corpus-links/",
)


# what a task may upload straight to its key: text the pipeline writes itself. DENY BY DEFAULT -
# anything else (an image, a PDF, an unknown or missing suffix, a .svg, an .img) is staged
_TEXT_SUFFIXES = (
    ".json",
    ".jsonl",
    ".md",
    ".txt",
    ".csv",
    ".tsv",
    ".html",
    ".htm",
    ".xml",
    ".yaml",
    ".yml",
    ".log",
)
# the pipeline's own state, never served or ingested (the diagnostics copy of the Grok cache,
# written only by ecs_entrypoint from /app/cache/api)
_INTERNAL_PREFIXES = ("diagnostics/cache/",)


# C0 control bytes (and DEL) that text never holds - tab, newline, form feed and carriage return
# are text; a file signature like ZIP's "PK\x03\x04" is caught here
_CONTROL = re.compile(rb"[\x00-\x08\x0b\x0e-\x1f\x7f]")


# file signatures that are never text, whatever bytes follow
_BINARY_MAGIC = (
    b"%PDF-",
    b"PK\x03\x04",
    b"MZ",
    b"\x7fELF",
    b"GIF8",
    b"\x89PNG",
    b"\xff\xd8\xff",
    b"\xd0\xcf\x11\xe0",
    b"#!",
)


def _looks_like_text(body: bytes) -> bool:
    """The WHOLE body is UTF-8 text with no control bytes but tab/newline/form feed/carriage
    return, and does not open with a binary file signature."""
    data = bytes(body)
    if data.startswith(_BINARY_MAGIC) or _CONTROL.search(data):
        return False
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def needs_scan(key: str, body: "bytes | None" = None) -> bool:
    """Whether an object written to ``key`` must pass ClamAV first (owner 2026-11-23: ClamAV on
    for every binary). Everything does, except a text-suffix key (``_TEXT_SUFFIXES``) whose
    ``body`` - when the caller has it - really is text: a server's bytes saved under a
    Content-Type-derived ``.html`` are staged too. Already-staged and internal keys never.

    A text-suffix key WITHOUT a ``body`` is taken as text (the suffix is all the caller can say).
    Every in-repo writer passes its bytes (``S3Storage.write_bytes``); the upload gate, which has
    only keys, reads the object itself (``_gate_needs_scan``). A new caller that has the bytes
    must pass them.
    """
    if key.startswith(UNSCANNED_PREFIX) or key.startswith(_INTERNAL_PREFIXES):
        return False
    if not key.lower().endswith(_TEXT_SUFFIXES):
        return True
    return body is not None and not _looks_like_text(body)


def staged_key(key: str, body: "bytes | None" = None) -> str:
    """Where an upload to ``key`` must go: under ``unscanned/`` when it needs a scan
    (``needs_scan``) - the drain promotes it to ``key`` only after a clean scan and quarantines an
    infected one - else ``key`` itself."""
    return UNSCANNED_PREFIX + key if needs_scan(key, body) else key


def _prod_path(key: str) -> str:
    """Strip the unscanned/ staging prefix to recover the production path (the move target parity)."""
    return key[len(UNSCANNED_PREFIX) :] if key.startswith(UNSCANNED_PREFIX) else key


def _refuse_target(src: str, dest: str) -> bool:
    """True (and ONE alert an hour per file, with what to do) when ``dest`` is not a place a clean
    staged file may be promoted to: only a key under ``STAGED_PREFIXES`` is (those are exactly the
    prefixes the writers stage for and the trigger role may write). A key staged under any other
    prefix stays in unscanned/ (never promoted, never lost) and the stuck-files backstop reports
    it, so a staged key can never choose where a clean file lands."""
    if dest.startswith(STAGED_PREFIXES) and ".." not in dest.split("/"):
        return False
    _alert_windowed(
        "promotion_refused",
        (src, "target"),
        True,
        key=src,
        target=dest,
        note=f"{src} is clean but its production key {dest} is not under a prefix files are "
        f"staged for ({', '.join(STAGED_PREFIXES)}), so it was NOT promoted and stays in "
        "unscanned/. Find out what staged it; if the prefix is legitimate add it to "
        "av_scan.STAGED_PREFIXES (and the trigger role's grants), else delete the file",
    )
    return True


def _ensure_prefix(s3_client, bucket: str, dest_key: str) -> bool:
    """Validate the destination 'folder' is addressable before a place/move. S3 has no real dirs;
    we assert the bucket is reachable + (best-effort) write a zero-byte prefix marker so the mirrored
    structure exists for operator tooling. Returns False (fail-closed) if the bucket/prefix is
    unreachable so we never move into a non-existent/wrong location."""
    prefix = dest_key.rsplit("/", 1)[0] + "/" if "/" in dest_key else ""
    try:
        s3_client.head_bucket(Bucket=bucket)
        if prefix:
            s3_client.put_object(Bucket=bucket, Key=prefix + ".keep", Body=b"")
        return True
    except (
        Exception
    ) as e:  # noqa: BLE001 - unreachable dest -> fail closed (do not move)
        observe(
            "av",
            "prefix_unavailable",
            status="warn",
            bucket=bucket,
            prefix=prefix,
            reason=type(e).__name__,
        )
        return False


def _move_key(
    s3_client,
    bucket: str,
    src: str,
    dest: str,
    *,
    sleep=None,
    errors: "Dict[str, int] | None" = None,
    expected_etag: str = "",
    version_id: str = "",
) -> bool:
    """Copy-then-delete move (never loses the file on a failed copy). Validates dest prefix first.
    ``expected_etag``/``version_id``: the scanned object (see ``_move_object``). Returns True on
    success. Refuses (False, ``_refuse_target``) any destination outside ``STAGED_PREFIXES``.
    """
    if _refuse_target(src, dest) or not _ensure_prefix(s3_client, bucket, dest):
        return False
    return (
        _move_object(
            s3_client,
            bucket,
            src,
            dest,
            sleep=sleep,
            errors=errors,
            expected_etag=expected_etag,
            version_id=version_id,
        )
        is not None
    )


INFECTED_MARKERS = "av-scan/infected/"
# where the pipeline stores what it FETCHED from the web (photos, map and page images, portraits,
# award files, downloaded originals): an infected one is deleted. Anything else - an upload, or a
# binary derived from one - keeps the quarantine + review + submitter-freeze path (when unsure,
# quarantine: the safe direction)
FETCHED_PREFIXES = (
    "output/photos/",
    "output/maps/",
    "output/images/",
    "person_photos/",
    "award_sources/",
    "artifacts/",
)


def infected_marker(prod_key: str) -> str:
    """Where the drain notes that the binary at ``prod_key`` was infected and deleted."""
    return f"{INFECTED_MARKERS}{prod_key}.json"


def _delete_infected(r, outcome, s3_client, bucket: str, prod: str) -> None:
    """An infected binary the PIPELINE fetched is deleted outright, not kept in quarantine/
    (owner 2026-11-23). The marker is written FIRST (it names the file, so the record that points
    at it drops the entry on its next pass, ``web_photos.drop_infected``); a failed delete leaves
    the file in unscanned/ - never promoted - and is retried by the next drain."""
    from src.utils.observe import observe_error

    signature = r.signature or r.detail or "unknown"
    marked = _mark_infected(s3_client, bucket, prod, signature)
    try:
        _delete_source(s3_client, bucket, r.key, r.etag)
        deleted = True
    except (
        Exception
    ) as e:  # noqa: BLE001 - said; it stays in unscanned/, never promoted
        deleted = False

        observe_error(
            "av",
            "infected_delete_failed",
            key=r.key,
            err=type(e).__name__,
            note="it stays in unscanned/ (never promoted); the next drain tries again. Check "
            "the role's s3:DeleteObject on unscanned/",
        )
    outcome.quarantined_keys.append(r.key)
    if not deleted:
        outcome.infected_retry_keys.append(r.key)
    observe_error(
        "av",
        "verdict",
        escalate=False,  # _alert_infected below raises the operator alert
        key=prod,
        result="infected",
        signature=signature,
        action="delete",
        deleted=deleted,
        marked=marked,
        note="malware found; the infected-file alert follows",
    )
    _alert_infected(prod, signature, deleted, marked)


def _mark_infected(s3_client, bucket: str, prod: str, signature: str) -> bool:
    from src.utils.observe import observe_error

    try:
        body = json.dumps({"key": prod, "signature": signature, "at": _time.time()})
        s3_client.put_object(Bucket=bucket, Key=infected_marker(prod), Body=body)
        return True
    except Exception as e:  # noqa: BLE001 - said; the record keeps a dangling entry

        observe_error(
            "av",
            "infected_marker_failed",
            key=prod,
            err=type(e).__name__,
            note="the record that names this file is not cleaned up. Remove its entry by hand "
            "(scripts/retract_photo.py for a photo)",
        )
        return False


def _alert_infected(prod: str, signature: str, deleted: bool, marked: bool) -> None:
    from src.utils.observe import publish_alert

    if deleted:
        what = "It was deleted from the unscanned/ staging area; it never reached production."
    else:
        what = (
            "The DELETE FAILED: it stays in unscanned/ (never promoted) and the next drain "
            "tries again. Check the trigger role's s3:DeleteObject on unscanned/."
        )
    if not marked:
        cleanup = "The marker could not be written: remove the record's entry by hand."
    elif prod.startswith("output/photos/"):
        cleanup = (
            "The photo's record drops it on the next Phase 3 pass (URL ruled out)."
        )
    else:
        cleanup = (
            "Records naming this file are NOT cleaned up automatically (only web photos are): "
            "check them."
        )
    publish_alert(
        "ClamAV: an infected file the pipeline fetched was deleted",
        f"key: {prod}\nsignature: {signature}\n{what}\n{cleanup}\n"
        "Several from one site: exclude the domain in the URL review UI.",
    )


def was_infected(s3_client, bucket: str, prod_key: str) -> bool:
    """Whether the drain deleted the binary at ``prod_key`` as infected. A marker that cannot be
    read (not a plain "not found") is said: the check must not go dead silently."""
    try:
        s3_client.head_object(Bucket=bucket, Key=infected_marker(prod_key))
        return True
    except Exception as e:  # noqa: BLE001 - classified below
        if not is_s3_not_found(e):
            from src.utils.observe import observe_warn_counted

            observe_warn_counted(
                "av",
                "infected_check_failed",
                key=("check",),
                every=100,
                note="the infected-file marker could not be read: infected photos may stay on "
                "their records. Check the task role's s3:GetObject/ListBucket on av-scan/",
                err=type(e).__name__,
            )
        return False


def _disposition_staged(r, outcome, s3_client, bucket: str, region: str) -> None:
    """Three-zone disposition for ONE staged (unscanned/) scan result (prefix-swap moves)."""
    from src.utils.observe import observe_warn

    prod = _prod_path(r.key)
    if r.verdict is Verdict.CLEAN:
        if _refuse_target(r.key, prod):  # said; stays in unscanned/ (never promoted)
            outcome.unscanned_keys.append(r.key)
            return
        if _move_key(
            s3_client,
            bucket,
            r.key,
            prod,
            errors=outcome.move_errors,
            expected_etag=r.etag,
            version_id=r.version_id,
        ):
            outcome.clean_keys.append(prod)
            observe(
                "av",
                "verdict",
                status="ok",
                key=prod,
                result="clean",
                action="promote",
            )
        else:
            # Scanner cleared it but promotion FAILED -> it must NOT vanish silently: it stays in
            # unscanned/ and is a loud, actionable anomaly (a clean file stuck un-promoted).
            outcome.unscanned_keys.append(r.key)
            outcome.promote_failed_keys.append(r.key)
            observe_warn(
                "av",
                "promote_failed",
                key=prod,
                result="clean",
                action="stay_unscanned",
                note="scanner-clean but the move to prod failed; retried next cycle. If it "
                "repeats, check the drainer role's s3:GetObject and s3:PutObject on the "
                "destination prefix (the copy is read back to verify it) and s3:DeleteObject "
                "on unscanned/",
            )
        return
    if r.verdict is Verdict.INFECTED:
        _infected(r, outcome, s3_client, bucket, region, prod)
        return
    # UNSCANNABLE (ERROR) -> stays in unscanned/ (fail-closed, retried next cycle).
    outcome.unscanned_keys.append(r.key)
    if r.detail in UNSCANNABLE_FILE_DETAILS:
        _alert_oversize_once(s3_client, bucket, r, "unscanned/ drain")
    observe(
        "av",
        "verdict",
        status="warn",
        key=r.key,
        result="scanner_unavailable",
        detail=(r.detail or "unknown"),
        action="stay_unscanned",
    )


def _move_infected(
    s3_client,
    bucket: str,
    src: str,
    dest: str,
    signature: str,
    *,
    expected_etag: str = "",
    version_id: str = "",
) -> "str | None":
    """Move an infected upload to quarantine/. Returns the VersionId of the quarantine copy (see
    ``_move_object``: test ``is None``). On failure ONE observe_error (from ``_move_object``) says
    the file is INFECTED and still in unscanned/, and what to do, and None is returned.
    """
    if not _ensure_prefix(s3_client, bucket, dest):
        _alert_move_failed(
            (src, "prefix"),  # its own problem: its own window
            True,
            key=src,
            dest=dest,
            note=f"INFECTED file ({signature}) is still in unscanned/ (never processed, never "
            f"promoted): the quarantine/ folder is not writable. Check the AV task role's "
            f"s3:PutObject on {dest.rsplit('/', 1)[0]}/; the next drain retries.",
        )
        return None
    return _move_object(
        s3_client,
        bucket,
        src,
        dest,
        reason=f"INFECTED ({signature}): still in unscanned/, never processed or promoted",
        alert=True,  # a security event: alerted at once
        retry_hint="the next drain retries; until it succeeds the file stays blocked in "
        "unscanned/. Delete it by hand if the move keeps failing.",
        expected_etag=expected_etag,
        version_id=version_id,
    )


def _infected(r, outcome, s3_client, bucket: str, region: str, prod: str) -> None:
    """A binary the pipeline fetched from the web (``FETCHED_PREFIXES``) is deleted; anything
    else (an upload, or derived from one) is quarantined, rejected to review and its submitter
    frozen."""
    from src.utils.observe import observe_error

    if prod.startswith(FETCHED_PREFIXES):
        _delete_infected(r, outcome, s3_client, bucket, prod)
        return
    dest = QUARANTINE_PREFIX + prod
    # Capture submitter identity BEFORE _move_key copy-DELETES the source key (a head_object on
    # the deleted key would always return "" and permanently blind freeze_submitter).
    identity = _submitter_identity(s3_client, bucket, r.key)
    signature = r.signature or r.detail or "unknown"
    copy_version = _move_infected(
        s3_client,
        bucket,
        r.key,
        dest,
        signature,
        expected_etag=r.etag,
        version_id=r.version_id,
    )
    if copy_version is None:
        # The file is still in unscanned/ (never promoted, never processed): the one alert said
        # it is infected and what to do; the next drain retries the move. No quarantine claim
        # and no review marker. The submitter is frozen NOW (once per key: freeze_submitter
        # skips a key it already recorded) so a move that keeps failing cannot leave the sender
        # of an infected file unfrozen.
        outcome.quarantined_keys.append(r.key)
        outcome.infected_retry_keys.append(r.key)
        freeze_submitter(
            s3_client,
            bucket,
            identity,
            key=r.key,
            signature=signature,
            region=region,
        )
        return
    outcome.quarantined_keys.append(dest)
    # R9 M2: the reason record of THIS quarantine (category av-infected, bound to the copy's
    # VersionId) replaces any earlier av-unscannable record of the key, so av_release.py cannot
    # take an infected quarantine/<key> for an unscannable one. The key is the PRODUCTION key
    # (quarantine/<prod>), as _quarantine's; never raises (a failure is alerted there).
    _write_quarantine_reason(
        s3_client,
        bucket,
        prod,
        f"av-infected: {signature}",
        etag=r.etag,
        version_id=r.version_id,
        quarantine_version_id=copy_version,
    )
    observe_error(
        "av",
        "verdict",
        escalate=False,  # reject_to_review below raises the operator alert
        key=prod,
        result="infected",
        signature=r.signature or r.detail or "unknown",
        action="quarantine",
        dest=dest,
        note="malware found; the file is moved to the review area and alerted separately",
    )
    reject_to_review(
        s3_client,
        bucket,
        r.key,
        _book_from_key(r.key),
        f"av-infected: {r.signature or r.detail}",
        category="av-infected",
        region=region,
    )
    freeze_submitter(
        s3_client,
        bucket,
        identity,
        key=r.key,
        signature=r.signature or "unknown",
        region=region,
    )


def scan_staged_binaries(
    s3_client,
    bucket: str,
    unscanned_keys: list[str],
    scanner: Scanner,
    *,
    region: str = "",
) -> AvOutcome:
    """Drain-and-disposition a batch of staged (unscanned/) binaries through the SAME scanner, then
    three-zone disposition each (clean->prod / infected->quarantine/ / unscannable->stay). Never
    raises (fail-closed). Caller handles chunking + the single-drainer lock."""
    region = region or get_aws_region()
    # Defense-in-depth: only staged keys, and reject any traversal-ish segment. Keys come from our
    # own download stager today (trusted), but a crafted "unscanned/../x" could produce an odd prod
    # key on promotion — refuse it loudly rather than disposition it.
    keys = []
    for k in unscanned_keys:
        if not k.startswith(UNSCANNED_PREFIX):
            continue
        if "/../" in k or k.endswith("/..") or ".." in k.split("/"):
            observe(
                "av",
                "staged_key_rejected",
                status="warn",
                key=k,
                reason="traversal",
            )
            continue
        keys.append(k)
    outcome = AvOutcome(scanned=bool(keys))
    if not keys:
        return outcome
    results = _bind_results(
        s3_client, bucket, _scan_binaries_failclosed(scanner, bucket, keys, alert=False)
    )
    outcome.results = results
    for r in results:
        _disposition_staged(r, outcome, s3_client, bucket, region)
    _emit_av_summary(outcome)
    return outcome


# --- Model-A drainer: scan the unscanned/ queue in bounded SEQUENTIAL chunks, single-drainer -----
_DRAIN_LOCK_KEY = UNSCANNED_PREFIX + ".scan-lock"
_DRAIN_LOCK_TTL = 1800  # 30 min — a crashed drainer's lock is reclaimable after this


def is_staged_key(key: str) -> bool:
    """A key of the unscanned/ zone that is a staged file (not the drain lock, not a .keep marker):
    what the drain scans and what the run's AV line counts as waiting (src/utils/av_totals).
    """
    return key != _DRAIN_LOCK_KEY and not key.endswith("/.keep")


def _list_unscanned(s3_client, bucket: str) -> "dict[str, str]":
    """Paginated list of the unscanned/ staging zone as key -> ETag (excludes the lock marker +
    .keep prefixes; the ETag is "" when the listing carries none)."""
    found: dict = {}
    try:
        for page in s3_client.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=UNSCANNED_PREFIX
        ):
            for obj in page.get("Contents", []) or []:
                k = obj["Key"]
                if is_staged_key(k):
                    found[k] = _etag(obj.get("ETag", ""))
    except Exception as e:  # noqa: BLE001 - a list failure yields an empty drain, loud
        observe(
            "av",
            "drain_list_failed",
            status="warn",
            bucket=bucket,
            reason=type(e).__name__,
        )
    return found


@dataclass(frozen=True)
class _DrainLock:
    """A held drain lock: the token written in its body and the ETag S3 returned for that write
    (the ``IfMatch`` value that proves the lock is still ours)."""

    token: str
    etag: str


# S3 conditional-write refusals: 412 = the precondition (If-None-Match / If-Match) failed;
# 409 ConditionalRequestConflict = a concurrent conditional write on the key won. Both mean
# "another drainer holds the lock", never an error.
_LOCK_HELD_CODES = frozenset(
    {"PreconditionFailed", "412", "ConditionalRequestConflict", "409"}
)


def _lock_held_by_other(e: BaseException) -> bool:
    error = (getattr(e, "response", None) or {}).get("Error") or {}
    return str(error.get("Code", "")) in _LOCK_HELD_CODES


def _lock_body(token: str) -> bytes:
    return json.dumps({"token": token, "acquired_at": _time.time()}).encode()


def _lock_error(e: BaseException, step: str) -> None:
    """An unexpected lock failure (not a 412/409): loud, and the drain is SKIPPED, not run
    unlocked. Nothing is lost: the staged files stay in unscanned/ and the next drain retries.
    """
    observe_error(
        "av",
        "drain_lock_failed",
        escalate=False,  # the files wait in unscanned/: the stuck-files backstop alerts
        step=step,
        err=type(e).__name__,
        note="the drain lock could not be taken, so this drain was skipped (the staged files "
        "stay in unscanned/ and the next drain retries). Check the drainer role's "
        "s3:GetObject/PutObject on unscanned/* and that the bucket accepts conditional "
        f"writes (If-None-Match / If-Match); key {_DRAIN_LOCK_KEY}",
    )


def _skip_held(**fields: Any) -> None:
    observe_info(
        "av", "drain_locked", note="another drainer holds the lock; skipping", **fields
    )


def _take_over_stale(s3_client, bucket: str, token: str) -> "_DrainLock | None":
    """The lock exists: skip when it is fresh; when older than the TTL replace it ONLY if it is
    still the object we read (``IfMatch`` its ETag), so two takers cannot both win. The held lock's
    ETag comes from the takeover put's response.

    The lock lives under unscanned/, so any principal with PutObject on unscanned/* can hold it
    (fails closed and loud: the drain is skipped with an alert, never run unlocked)."""
    try:
        cur = s3_client.get_object(Bucket=bucket, Key=_DRAIN_LOCK_KEY)
        etag = cur["ETag"]
        age = _time.time() - cur["LastModified"].timestamp()
    except Exception as e:  # noqa: BLE001
        if is_s3_not_found(
            e
        ):  # released between our put and read: the next drain takes it
            _skip_held(reason="released_during_acquire")
        else:
            _lock_error(e, "read")
        return None
    if age < _DRAIN_LOCK_TTL:
        _skip_held(held_age_s=int(age))
        return None
    try:
        resp = s3_client.put_object(
            Bucket=bucket, Key=_DRAIN_LOCK_KEY, Body=_lock_body(token), IfMatch=etag
        )
        new_etag = resp[
            "ETag"
        ]  # the put's own ETag: a separate head could see a third taker's
    except Exception as e:  # noqa: BLE001
        if _lock_held_by_other(e) or is_s3_not_found(e):
            _skip_held(reason="lost_takeover_race")
        else:
            _lock_error(e, "takeover")
        return None
    observe_warn(
        "av",
        "drain_lock_stale",
        age_s=int(age),
        note="took over a drain lock older than its TTL; the previous drainer died or "
        "hung, so check its logs",
    )
    return _DrainLock(token, new_etag)


def _acquire_drain_lock(s3_client, bucket: str) -> "_DrainLock | None":
    """Single-drainer S3 lock. ``put_object(IfNoneMatch="*")`` creates the lock atomically; a
    412/409 means another drainer holds it. An existing lock older than the TTL is taken over
    with ``IfMatch=<etag read>``. Returns the held lock, or None (skip this drain): either someone
    else holds it (info, no alert) or the lock failed unexpectedly (observe_error; never runs
    unlocked, since a double drain costs Fargate money and the staged files simply wait).
    """
    token = uuid.uuid4().hex
    try:
        resp = s3_client.put_object(
            Bucket=bucket, Key=_DRAIN_LOCK_KEY, Body=_lock_body(token), IfNoneMatch="*"
        )
        return _DrainLock(token, resp["ETag"])
    except Exception as e:  # noqa: BLE001
        if not _lock_held_by_other(e):
            _lock_error(e, "create")
            return None
    return _take_over_stale(s3_client, bucket, token)


def _release_drain_lock(s3_client, bucket: str, lock: "_DrainLock") -> None:
    """Delete the lock only if it is still ours: ``DeleteObject(IfMatch=<our etag>)`` (S3
    supports a conditional delete on general-purpose buckets since Nov 2024). A 412 means
    another drainer took the lock over after our TTL: leave it alone."""
    try:
        s3_client.delete_object(Bucket=bucket, Key=_DRAIN_LOCK_KEY, IfMatch=lock.etag)
    except Exception as e:  # noqa: BLE001 - best effort; the TTL reclaims it, but said
        if _lock_held_by_other(e):
            observe_warn(
                "av",
                "drain_lock_lost",
                token=lock.token,
                note=f"this drain ran past the {_DRAIN_LOCK_TTL // 60} min lock TTL and another "
                "drainer took the lock over (it was left in place). Lower chunk_size or the "
                "drain deadline so a drain finishes inside the TTL",
            )
        elif not is_s3_not_found(e):
            observe_warn(
                "av",
                "drain_lock_release_failed",
                err=type(e).__name__,
                note=f"the drain lock was not released: the next drains skip until it is "
                f"{_DRAIN_LOCK_TTL // 60} min old. Delete {_DRAIN_LOCK_KEY} in the bucket, and "
                "check the role's s3:DeleteObject on unscanned/*",
            )


def _rotated(keys: list) -> list:
    """The keys from a random starting point (each drain begins somewhere new)."""
    import random

    if not keys:
        return keys
    start = random.randrange(len(keys))  # nosec B311 - load spreading, not security
    return keys[start:] + keys[:start]


def _chunk_decided(out: AvOutcome) -> bool:
    """True if ClamAV gave a real verdict (clean or infected) for at least one key of the chunk."""
    return bool(
        out.clean_keys
        or out.quarantined_keys
        or any(r.verdict is not Verdict.ERROR for r in out.results)
    )


def _alert_no_verdict(chunk_keys: int, left: int) -> None:
    """One actionable alert when a whole chunk got no verdict (the drain then stops)."""

    from src.utils.observe import observe_error

    observe_error(
        "av",
        "drain_no_verdict",
        escalate=False,  # counted (no verdict) in the run's AV totals; the stuck backstop alerts
        keys=chunk_keys,
        left=left,
        note="the ClamAV task returned no verdict (clean or infected) for a whole "
        "chunk; the drain stops so no further Fargate task is launched. The files "
        "stay in unscanned/ and the next 15-minute drain retries. Check the "
        "AvScanTaskDef task's logs and its signature DB (freshclam)",
    )


def drain_unscanned(
    s3_client,
    bucket: str,
    scanner: Scanner,
    *,
    chunk_size: int = 25,
    region: str = "",
    deadline: "float | None" = None,
) -> AvOutcome:
    """Model-A drain: list the unscanned/ queue and scan it in bounded SEQUENTIAL chunks (one ClamAV
    task per chunk so no single sequential scan outruns the poll window), dispositioning each chunk
    via the three-zone scan_staged_binaries. Single-drainer (S3 lock) so overlapping runs don't
    race. Keys arriving AFTER the snapshot wait for the next drain. Never raises.

    ``deadline`` (a ``time.monotonic()`` value): no chunk after the first is STARTED after it;
    the outcome's ``more`` says keys were left for the next drain (a Lambda must stop before its
    timeout). A chunk ClamAV decides nothing about ends the drain (``more`` False): the 15-minute
    schedule tries again, never a tight loop. Each drain starts at a random key.

    Returns an aggregate AvOutcome (clean/quarantined across all chunks)."""
    agg = AvOutcome()
    lock = _acquire_drain_lock(s3_client, bucket)
    if lock is None:
        return agg  # another drainer is active, or the lock failed (said)
    agg.lock_held = True
    try:
        # uploads whose quarantine move failed are blocked in place; this drain retries them
        retry_blocked_uploads(s3_client, bucket, region=region)
        keys, held = split_held_oversize(
            s3_client, bucket, _list_unscanned(s3_client, bucket)
        )
        agg.held_oversize = len(held)
        step = max(
            1, chunk_size
        )  # clamp once: a 0/negative chunk_size must NOT yield empty chunks
        observe(
            "av",
            "drain_start",
            status="ok",
            queued=len(keys),
            held_oversize=len(held),
            chunk_size=step,
        )
        keys = _rotated(
            keys
        )  # no fixed first chunk: undecidable keys cannot starve the rest
        for i in range(0, len(keys), step):
            if i and deadline is not None and _time.monotonic() > deadline:
                agg.more = (
                    True  # the first chunk always runs: an invocation always progresses
                )
                observe(
                    "av",
                    "drain_deadline",
                    status="ok",
                    left=(len(keys) - i),
                    note="the rest is drained next",
                )
                break
            chunk = keys[i : i + step]
            out = scan_staged_binaries(s3_client, bucket, chunk, scanner, region=region)
            agg.merge(out)
            if out.results and not _chunk_decided(out):
                # (a chunk with NO results had every key refused by the traversal check before
                # any scan ran: ClamAV was never asked, so it is not "no verdict": go on)
                agg.more = False  # ClamAV decided nothing: do not keep launching scans
                _alert_no_verdict(len(chunk), len(keys) - i - len(chunk))
                break
        agg.scanned = bool(agg.results)
        observe(
            "av",
            "drain_summary",
            status=("warn" if agg.quarantined_keys or agg.unscanned_keys else "ok"),
            chunks=((len(keys) + step - 1) // step),
            promoted=len(agg.clean_keys),
            quarantined=len(agg.quarantined_keys),
            unscanned=len(agg.unscanned_keys),
            held_oversize=agg.held_oversize,  # info: alerted once, never repeated here
        )
    finally:
        _release_drain_lock(s3_client, bucket, lock)
    return agg


# --- Shared ECS ClamAV scanner (same code all phases: Phase-0 trigger_handler + Phase-3 entrypoint)
# Demand-launches the ClamAV Fargate task over S3 keys and reads back the verdict JSON it writes.
# The ECS run-task fn + s3 client are INJECTED so each environment supplies its own (the module does
# not import lambda_handlers). Never raises — Verdict.ERROR per key on any failure (fail-closed).
#: how old the ClamAV signature database may be before a "clean" is not trusted (days)
AV_DB_MAX_AGE_DAYS = float(os.environ.get("AV_DB_MAX_AGE_DAYS", "3"))
#: a database dated further than this ahead of the trigger's clock is unreadable (a forged or
#: broken date would otherwise look fresh forever)
_DB_FUTURE_SLACK_S = 3600.0


def _int_or_none(value: Any) -> "int | None":
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _bound_fields(entry: dict) -> Dict[str, Any]:
    """What the scan task recorded about the object it read (its ETag, VersionId, size, SHA-256)."""
    etag, checksum = entry.get("etag"), entry.get("checksum_sha256")
    return {
        "etag": etag if isinstance(etag, str) else "",
        "version_id": str(entry.get("version_id") or ""),
        "size": _int_or_none(entry.get("size")),
        "checksum_sha256": checksum if isinstance(checksum, str) else "",
    }


def _result_from_entry(
    key: str, entry: Any, db_problem: str, canary_bad: bool = False
) -> ScanResult:
    """One ``ScanResult`` from one entry of the scan task's result JSON. A missing or malformed
    entry (``RESULT_MALFORMED``), a verdict of another kind, a "clean" with no ETag
    (``RESULT_MALFORMED``) and a "clean" from a signature database that is missing/stale/future
    (``DB_STALE``) or from a task whose canary failed (``CANARY_FAILED``) are all ERROR
    (fail-closed) - and, being no property of the file, HELD at the gate, never quarantined; an
    INFECTED stands whatever the database and the canary.
    """
    if not isinstance(entry, dict):
        return ScanResult(key, Verdict.ERROR, detail=RESULT_MALFORMED)
    bound = _bound_fields(entry)
    word = str(entry.get("verdict", ""))
    if word == "infected":
        signature = str(entry.get("signature", ""))
        return ScanResult(key, Verdict.INFECTED, signature=signature, **bound)
    detail = _not_clean_reason(word, bound["etag"], db_problem, canary_bad)
    if word == "clean" and not detail:
        return ScanResult(key, Verdict.CLEAN, **bound)
    detail = detail or str(entry.get("detail") or "") or "no verdict"
    return ScanResult(key, Verdict.ERROR, detail=detail[:120], **bound)


def _not_clean_reason(
    word: str, etag: str, db_problem: str, canary_bad: bool = False
) -> str:
    """Why a "clean" entry is not trusted ("" when it is, or when the entry is not a clean one):
    ``DB_STALE``, ``CANARY_FAILED`` (its task's EICAR canary failed) or ``RESULT_MALFORMED``.
    """
    if word != "clean":
        return ""
    if db_problem:
        return DB_STALE
    if canary_bad:
        return CANARY_FAILED
    return "" if etag else RESULT_MALFORMED


def _alert_result_malformed(result_key: str) -> None:
    """ONE alert an hour: the scan task's result is not ``{db, results}`` JSON."""
    _alert_windowed(
        RESULT_MALFORMED,
        ("result", "malformed"),
        True,
        result_key=result_key,
        note=f"the ClamAV task's result {result_key} is not {{db, results}} JSON, so every file "
        "of this batch is HELD (kept in place, not advanced, not quarantined: the drain retries "
        "uploads, staged files stay in unscanned/). The AvScanTaskDef image is probably older "
        "than the trigger (deploy order: image first, then the Lambda): rebuild/redeploy "
        "Dockerfile.clamav with scripts/av_entrypoint.py from the same commit",
    )


def _alert_db_stale(problem: str) -> None:
    """ONE alert an hour: the signature database is missing, undated, in the future or too old."""
    _alert_windowed(
        DB_STALE,
        ("db", "stale"),
        True,
        problem=problem,
        note=f"{problem}: no file is cleared on it (fail-closed; an infected verdict still "
        "stands) and uploads are HELD in place, not quarantined: the drain retries them once the "
        "database is fresh. Check the freshclam task (AvSignatureUpdateTaskDef) logs and that it "
        "uploads to clamav-sigs/; run it by hand once it is fixed",
    )


def _alert_scan_budget(result_key: str, files: int) -> None:
    """ONE alert an hour: the scan task ran out of its time budget before ``files`` files."""
    _alert_windowed(
        SCAN_BUDGET,
        ("scan", "budget"),
        True,
        result_key=result_key,
        files=files,
        note=f"the ClamAV task ran out of its time budget before it reached {files} file(s) of "
        "this batch (they are HELD, not quarantined: retried by the next drain). If it repeats, "
        "send smaller chunks or raise AV_SCAN_BUDGET_S (AvScanTaskDef)",
    )


def _alert_scan_deadline(late: int, no_time: int) -> None:
    """ONE alert an hour: ``late`` file(s) got no result in a full poll window and ``no_time`` had
    no time left (their chunk was never sent to a task, or the caller's own end cut the poll).
    """
    _alert_windowed(
        SCAN_DEADLINE,
        ("scan", "deadline"),
        True,
        late=late,
        no_time=no_time,
        note=f"{late} file(s) got no result within the scan poll window (the ClamAV task never "
        f"answered) and {no_time} had no time left in this invocation (av.max_parallel_scans "
        "limits the tasks per wave; the Fargate vCPU quota is the reason). They are HELD, not "
        "quarantined: the drain retries them. If it repeats, check the ClamAV task "
        "(AvScanTaskDef) logs and the Fargate vCPU quota",
    )


def _say_scan_deadline(results: list) -> None:
    """The ``av.scan_deadline`` alert, when any of ``results`` ran into the poll window
    (``SCAN_DEADLINE``) or had no time (``SCAN_NO_TIME``)."""
    late = sum(1 for r in results if r.detail == SCAN_DEADLINE)
    no_time = sum(1 for r in results if r.detail == SCAN_NO_TIME)
    if late or no_time:
        _alert_scan_deadline(late, no_time)


# ECS RunTask rejects container overrides over 8192 characters in all. ``AV_KEYS`` rides in them
# (JSON inside the override JSON, so each quote is escaped once more): a chunk's escaped size is
# kept under this, leaving room for the result key and the other overrides.
_AV_KEYS_MAX_CHARS = 6000


def chunk_keys(keys: list) -> "list[list]":
    """``keys`` (order kept) split into the fewest chunks whose ``AV_KEYS`` override fits one ECS
    launch (``_AV_KEYS_MAX_CHARS``). A key too long for a chunk on its own still gets one (the
    launch then fails closed). [] for no keys."""
    chunks: "list[list]" = []
    size = 0
    for key in keys:
        cost = len(json.dumps(json.dumps(key))) + 1
        if not chunks or size + cost > _AV_KEYS_MAX_CHARS:
            chunks.append([])
            size = 0
        chunks[-1].append(key)
        size += cost
    return chunks


#: ClamAV task chunks launched at once (config ``av.max_parallel_scans``): the Fargate vCPU quota
#: is shared with the phase tasks, and every scan task is 1 vCPU
AV_MAX_PARALLEL_SCANS = 4
#: one poll cycle: seconds between two reads of a result, and how long after a wave's last launch
#: its results are awaited (40 x 15 s, as ``_poll_av_result``)
_AV_POLL_DELAY_S = 15
_AV_POLL_WINDOW_S = 600
#: a scan stops this long before its caller's own end (the caller still gates the results)
_AV_CALLER_MARGIN_S = 90
#: a wave (the first as well as a later one) is launched only when at least this long is left for
#: it: a Fargate task start (image pull + ENI, ~60-90 s) plus one chunk's scan and a poll cycle
#: (~60-90 s). Below it the chunk is not launched (``SCAN_NO_TIME``): a launch that cannot finish
#: costs a task and says nothing about the file
_AV_MIN_WAVE_S = 180
#: the liveness probe (a scan task with no files, ``EcsClamavScanner.probe``) waits this long for
#: its canary, and is not launched with less than ``_AV_PROBE_MIN_S`` left (a Fargate start alone
#: takes ~60-90 s)
_AV_PROBE_WINDOW_S = 240
_AV_PROBE_MIN_S = 120
#: a canary probe (a Fargate task) is attempted at most this often: ``last_probe_at`` in
#: ``LAST_VERDICT_KEY``. Every drain used to launch one while the scanner stayed silent
_AV_PROBE_EVERY_S = 45 * 60
_PROBE_FIELD = "last_probe_at"
#: a result's liveness canary: correct / wrong (a scanner fault) / absent (older image, no signatures)
CANARY_OK, CANARY_BAD, CANARY_MISSING = "ok", "bad", "missing"


def _parallel_limit(value: Any) -> int:
    """``value`` (config ``av.max_parallel_scans``) as a whole number >= 1, else the default."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return AV_MAX_PARALLEL_SCANS
    return value


class EcsClamavScanner:
    """Launches the ClamAV Fargate task (AvScanTaskDef) over the binary keys and reads the verdict
    JSON ``{"db": {"built_at", "version"}, "results": {key: {verdict, signature, etag, version_id,
    size, detail}}}``. ``run_task(task_def, group, extra_env=[...])`` and ``s3_client`` are
    injected; ``task_def`` is the AV scan task definition name/arn. A result of another shape, or a
    signature database older than ``max_db_age_days`` (or without a date), clears nothing.
    """

    def __init__(
        self,
        run_task,
        s3_client,
        task_def: str,
        *,
        max_db_age_days: "float | None" = None,
        clock=None,
        max_parallel: "int | None" = None,
        deadline: "float | None" = None,
    ):
        """``max_parallel``: chunk tasks launched at once (config ``av.max_parallel_scans``, default
        ``AV_MAX_PARALLEL_SCANS``). ``deadline``: the caller's own end (a ``time.monotonic()``
        value, e.g. its Lambda's); the scan stops ``_AV_CALLER_MARGIN_S`` before it."""
        self._run_task = run_task
        self._s3 = s3_client
        self._task_def = task_def
        self._max_age = (
            AV_DB_MAX_AGE_DAYS if max_db_age_days is None else max_db_age_days
        )
        self._clock = clock or _time.time
        self._max_parallel = _parallel_limit(max_parallel)
        self._deadline = deadline

    def _launch(self, keys: list, result_key: str) -> None:
        """Launch ONE scan task over ``keys`` (raises on a failure)."""
        self._run_task(
            self._task_def,
            "av-scan",
            extra_env=[
                {"name": "AV_KEYS", "value": json.dumps(keys)},
                {"name": "AV_RESULT_KEY", "value": result_key},
            ],
        )

    def _cap(self) -> "float | None":
        """The latest monotonic time a result may still be polled for (the caller's end less its
        margin), or None when the caller gave no deadline."""
        return None if self._deadline is None else self._deadline - _AV_CALLER_MARGIN_S

    def scan(self, bucket: str, keys: list):
        """Scan ``keys``: one task per ``chunk_keys`` chunk (ECS caps a launch's overrides, so a
        long key list cannot go in one). At most ``max_parallel`` tasks run at once (waves); each
        wave is launched before any of its results is polled, and ALL polling shares ONE deadline
        (``_AV_POLL_WINDOW_S`` after the wave's last launch, never past the caller's own end), so
        dead tasks cannot add their waits up. A chunk whose full poll window passed without a result
        is ERROR (``SCAN_DEADLINE``); one never launched (no time for a wave: ``_AV_MIN_WAVE_S``) or
        whose poll the caller's own end cut short is ERROR (``SCAN_NO_TIME``). Both are HELD and
        retried by the drain, but only ``SCAN_DEADLINE`` is about the file. A chunk whose launch or
        poll fails is ERROR for its own keys only.
        """
        chunks = chunk_keys(keys)
        cap = self._cap()
        out: list = []
        done = 0
        while done < len(chunks) and self._wave_fits(cap):
            wave = chunks[done : done + self._max_parallel]
            done += len(wave)
            out.extend(self._run_wave(bucket, wave, cap))
        not_launched = [k for chunk in chunks[done:] for k in chunk]
        out.extend(
            ScanResult(k, Verdict.ERROR, detail=SCAN_NO_TIME) for k in not_launched
        )
        _say_scan_deadline(out)
        return out

    @staticmethod
    def _wave_fits(cap: "float | None") -> bool:
        """True when a wave can still start (always, without a caller deadline): at least
        ``_AV_MIN_WAVE_S`` is left, for the FIRST wave as for a later one."""
        return cap is None or cap - _time.monotonic() >= _AV_MIN_WAVE_S

    def _run_wave(self, bucket: str, wave: "list[list]", cap: "float | None") -> list:
        """Launch every chunk of ``wave``, then collect them against ONE deadline."""
        launched: "list[tuple[list, str, Exception | None]]" = []
        for chunk in wave:
            result_key = (
                f"av-scan/results/{int(_time.time())}-{uuid.uuid4().hex[:12]}.json"
            )
            try:
                self._launch(chunk, result_key)
                launched.append((chunk, result_key, None))
            except Exception as e:  # noqa: BLE001 - fail closed
                launched.append((chunk, result_key, e))
        deadline = _time.monotonic() + _AV_POLL_WINDOW_S
        cut = (
            cap is not None and cap < deadline
        )  # the caller's end, not the window, ends the poll
        if cap is not None:
            deadline = min(deadline, cap)
        out: list = []
        for chunk, result_key, error in launched:
            out.extend(
                self._collect(bucket, chunk, result_key, error, deadline, cut=cut)
            )
        return out

    def _collect(
        self,
        bucket: str,
        keys: list,
        result_key: str,
        error: "Exception | None",
        deadline: float,
        cut: bool = False,
    ) -> list:
        """The results of one launched chunk (poll its result JSON until ``deadline``, at least
        once), or ERROR for each of its keys: ``SCAN_DEADLINE`` when a full poll window passed,
        ``SCAN_NO_TIME`` when ``cut`` (the caller's end shortened the window)."""
        try:
            if error is not None:
                raise error
            attempts = max(1, int((deadline - _time.monotonic()) // _AV_POLL_DELAY_S))
            payload = _poll_av_result(
                self._s3,
                bucket,
                result_key,
                attempts=attempts,
                delay=_AV_POLL_DELAY_S,
                deadline=deadline,
            )
        except TimeoutError as e:
            logger.error("ClamAV scan result not ready by the deadline: %s", e)
            detail = SCAN_NO_TIME if cut else SCAN_DEADLINE
            return [ScanResult(k, Verdict.ERROR, detail=detail) for k in keys]
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.error("ClamAV scan launch/poll failed: %s", e)
            return [ScanResult(k, Verdict.ERROR, detail=str(e)[:120]) for k in keys]
        return self._results(keys, payload, result_key, bucket)

    def _results(
        self, keys: list, payload: Any, result_key: str, bucket: str = ""
    ) -> list:
        """The ``ScanResult`` of every key from the task's result JSON (see ``_result_from_entry``)."""
        if not isinstance(payload, dict) or not isinstance(
            payload.get("results"), dict
        ):
            _alert_result_malformed(result_key)
            return [ScanResult(k, Verdict.ERROR, detail=RESULT_MALFORMED) for k in keys]
        db_problem = self._db_problem(payload.get("db"))
        if db_problem:
            _alert_db_stale(db_problem)
        results = payload["results"]
        canary = self._canary_state(bucket, payload)
        bad = canary == CANARY_BAD
        out = [_result_from_entry(k, results.get(k), db_problem, bad) for k in keys]
        self._note_alive(bucket, results, keys, canary)
        late = sum(1 for r in out if r.detail == SCAN_BUDGET)
        if late:
            _alert_scan_budget(result_key, late)
        return out

    def _canary_state(self, bucket: str, payload: Any) -> str:
        """``CANARY_OK`` / ``CANARY_BAD`` / ``CANARY_MISSING`` of a result's liveness canary (the EICAR
        test string every scan task scans: scripts/av_entrypoint.py ``_canary``). A bad one is a
        scanner fault: alerted (once a day), nothing of that task proves the scanner alive. A
        missing one (an older image, a task with no signatures) is neither proof nor fault.
        """
        canary = payload.get("canary") if isinstance(payload, dict) else None
        if canary is None:
            return CANARY_MISSING
        if isinstance(canary, dict) and canary.get("ok") is True:
            return CANARY_OK
        if bucket:
            _alert_canary_failed(self._s3, bucket, canary)
        return CANARY_BAD

    def _note_alive(
        self, bucket: str, results: dict, keys: list, canary: str = CANARY_MISSING
    ) -> None:
        """Record the scanner-alive time when the task proved it: a correct canary, or (without a
        failed one) a real verdict for any of ``keys``."""
        if not bucket or canary == CANARY_BAD:
            return
        if canary == CANARY_OK or _real_verdict(results, keys):
            record_verdict_seen(self._s3, bucket, _time.time())

    def probe(self, bucket: str) -> str:
        """Prove the scanner alive without any upload: launch one scan task with NO files (it only
        scans the canary) and read its result, within ``_AV_PROBE_WINDOW_S`` and the caller's own
        end. Returns ``PROBE_ALIVE`` (a correct canary, recorded: ``record_verdict_seen``),
        ``PROBE_FAULT`` (a wrong canary, alerted), ``PROBE_SILENT`` (the task could not be
        launched or returned nothing usable) or ``PROBE_SKIPPED`` (too little time). Never raises.
        """
        cap = self._cap()
        window = float(_AV_PROBE_WINDOW_S)
        if cap is not None:
            left = cap - _time.monotonic()
            # a probe must not eat the time a wave of real files needs (the next drain probes)
            if left < _AV_PROBE_MIN_S + _AV_MIN_WAVE_S:
                return PROBE_SKIPPED
            window = min(window, left)
        if window < _AV_PROBE_MIN_S or not self._probe_due(bucket):
            return PROBE_SKIPPED
        result_key = (
            f"av-scan/results/{int(_time.time())}-probe-{uuid.uuid4().hex[:12]}.json"
        )
        try:
            self._launch([], result_key)
            payload = _poll_av_result(
                self._s3,
                bucket,
                result_key,
                attempts=max(1, int(window // _AV_POLL_DELAY_S)),
                delay=_AV_POLL_DELAY_S,
                deadline=_time.monotonic() + window,
            )
        except Exception as e:  # noqa: BLE001 - said by the caller's silent alert
            logger.error("ClamAV canary probe launch/poll failed: %s", e)
            return PROBE_SILENT
        state = self._canary_state(bucket, payload)
        if state == CANARY_OK:
            record_verdict_seen(self._s3, bucket, _time.time())
            return PROBE_ALIVE
        return PROBE_FAULT if state == CANARY_BAD else PROBE_SILENT

    def _probe_due(self, bucket: str) -> bool:
        """True (and the attempt recorded as ``last_probe_at``) when no probe was attempted in the
        last ``_AV_PROBE_EVERY_S``. An unreadable record or a mark that cannot be written probes
        anyway (said: it repeats every drain until fixed)."""
        now = _time.time()
        try:
            record, _ = _read_marker_etag(self._s3, bucket, LAST_VERDICT_KEY)
            if now - _number(record.get(_PROBE_FIELD)) < _AV_PROBE_EVERY_S:
                return False
            claimed: List[bool] = []

            def mark(cur):
                # re-checked on the record the write is conditional on: another drain that won
                # the race has probed, so this one must not (None: nothing written)
                claimed.clear()
                if now - _number(cur.get(_PROBE_FIELD)) < _AV_PROBE_EVERY_S:
                    return None
                claimed.append(True)
                return dict(cur, **{_PROBE_FIELD: now})

            if not _update_marker(self._s3, bucket, LAST_VERDICT_KEY, mark):
                raise RuntimeError("lost the write race too often")
            if not claimed:
                return False
        except Exception as e:  # noqa: BLE001 - said; probe anyway
            observe_warn(
                "av",
                "probe_mark_failed",
                err=type(e).__name__,
                note=f"the probe time could not be read or written ({LAST_VERDICT_KEY}), so a "
                "canary probe may launch every drain while the scanner is silent. Give the "
                "trigger role s3:GetObject and s3:PutObject on av-scan/last_verdict.json",
            )
        return True

    def _db_problem(self, db: Any) -> str:
        """ "" when the signature database is dated and fresh enough; else what is wrong."""
        built = db.get("built_at") if isinstance(db, dict) else None
        if not isinstance(built, (int, float)) or isinstance(built, bool) or built <= 0:
            return (
                "the scan result has no signature database date (missing or unreadable)"
            )
        age_days = (self._clock() - built) / 86400
        if age_days < -_DB_FUTURE_SLACK_S / 86400:
            return (
                "the scan result's signature database is dated in the future "
                f"({-age_days:.1f} days ahead): its date cannot be trusted"
            )
        if age_days > self._max_age:
            return (
                f"the ClamAV signature database is {age_days:.1f} days old "
                f"(limit {self._max_age:g})"
            )
        return ""


def _real_verdict(results: dict, keys: list) -> bool:
    """True when the task's ``results`` hold a clean/infected verdict for any of ``keys``, even one
    not trusted (stale database): the scanner is alive (``record_verdict_seen``)."""
    return any(
        isinstance(e, dict) and e.get("verdict") in ("clean", "infected")
        for e in (results.get(k) for k in keys)
    )


def _poll_av_result(
    s3_client,
    bucket: str,
    result_key: str,
    *,
    attempts: int = 40,
    delay: int = 15,
    deadline: "float | None" = None,
):
    """Poll S3 for the ClamAV task's verdict JSON. Raises on timeout -> fail closed. ``deadline`` (a
    ``time.monotonic()`` value) is checked on every loop, so a slow ``get_object`` cannot carry the
    poll past it: the first read always happens, no later one starts after it."""

    for attempt in range(attempts):
        if deadline is not None and attempt and _time.monotonic() >= deadline:
            break
        try:
            obj = s3_client.get_object(Bucket=bucket, Key=result_key)
            return json.loads(obj["Body"].read())
        except Exception:  # noqa: BLE001 - not ready yet
            if attempt + 1 < attempts:
                pause: float = delay
                if deadline is not None:
                    pause = max(0.0, min(delay, deadline - _time.monotonic()))
                _time.sleep(pause)
    raise TimeoutError(f"AV result {result_key} not ready after polling")

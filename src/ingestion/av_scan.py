"""Antivirus / malicious-document scanning at the ingestion front door.

Demand-launched, binary-only. See docs/current/dataquality/AV_SCANNING_DESIGN.md.

Design contract (all enforced here):
- **Binary-only**: text/markdown/html carry no practical virus risk in this
  pipeline (parsed / sent to Grok as data, never browser-rendered or executed), so
  only binary keys (pdf/image/video/office) are scanned. ``select_binary_keys``
  is the gate; a text-only batch returns ``[]`` and the caller skips AV entirely
  (the scan container is never launched -> zero AV cost for text-only uploads).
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
import re
import time as _time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Protocol

from src.ingestion.review_reject import reject_to_review
from src.utils.aws_clients import get_aws_region, is_s3_not_found
from src.utils.outage_alert import RepeatWindow
from src.utils.observe import (
    observe,
    observe_error,
    observe_info,
    observe_warn,
    publish_alert,
)

logger = logging.getLogger(__name__)

# a move that keeps failing (the drain retries every 15 min) alerts once per file per hour, the
# count of repeats held back in the next alert; the log keeps every line (status=error)
_MOVE_ALERTS = RepeatWindow()

# Binary extensions whose parsers (fitz / ffmpeg / torch / pandoc) are attack
# surface. Text (.txt/.md/.html) is intentionally excluded — see module docstring.
_BINARY_SUFFIXES = (
    # documents
    ".pdf",
    ".epub",
    ".docx",
    ".doc",
    ".xlsx",
    ".xlsm",
    ".xls",
    ".pptx",
    ".ppt",
    ".rtf",
    # images
    ".jpg",
    ".jpeg",
    ".png",
    ".tif",
    ".tiff",
    ".bmp",
    ".gif",
    ".webp",
    # video / audio
    ".mp4",
    ".mkv",
    ".mov",
    ".avi",
    ".webm",
    ".m4v",
    ".mp3",
    ".wav",
    ".m4a",
    # archives (unpacked by downstream tooling)
    ".zip",
)


class Verdict(str, Enum):
    """Per-file scan outcome."""

    CLEAN = "clean"
    INFECTED = "infected"
    #: Could not scan (engine outage/error/timeout). Fail-closed -> quarantine.
    ERROR = "error"


@dataclass
class ScanResult:
    key: str
    verdict: Verdict
    signature: str = ""  # malware name when INFECTED
    detail: str = ""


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


def select_binary_keys(keys: list[str]) -> list[str]:
    """The demand-launch gate: binary keys that must be scanned.

    Returns ``[]`` for a text-only batch so the caller skips AV (no container
    launch). Union of ocr/convert/video binary types; text/md/html excluded.
    """
    return [k for k in keys if k.lower().endswith(_BINARY_SUFFIXES)]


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
    marker = f"quarantine/frozen/{identity}.json"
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


def _retry(step, *, attempts: int, sleep):
    """Run ``step()`` up to ``attempts`` times with exponential backoff; re-raise the last error."""
    for attempt in range(attempts):
        try:
            return step()
        except Exception:  # noqa: BLE001 - bounded retry; the final error propagates
            if attempt == attempts - 1:
                raise
            sleep(_MOVE_BACKOFF_SECONDS * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def _copy_verified(s3_client, bucket: str, src: str, dest: str) -> None:
    """Copy ``src`` to ``dest`` (managed multipart copy above 5 GiB), only if ``src`` is still the
    object that was inspected (``CopySourceIfMatch`` on the ETag seen before the copy: an upload
    replaced in between is not moved as the verified one), then verify the copy's size (and, for a
    single-part object, its ETag)."""
    head = s3_client.head_object(Bucket=bucket, Key=src)
    size = head["ContentLength"]
    etag = head.get("ETag", "")
    source = {"Bucket": bucket, "Key": src}
    if size > _COPY_OBJECT_MAX_BYTES:
        extra = {"CopySourceIfMatch": etag} if etag else None
        s3_client.copy(source, bucket, dest, ExtraArgs=extra)
    else:
        extra = {"CopySourceIfMatch": etag} if etag else {}
        s3_client.copy_object(Bucket=bucket, CopySource=source, Key=dest, **extra)
    copied = s3_client.head_object(Bucket=bucket, Key=dest)
    if copied["ContentLength"] != size:
        raise OSError(
            f"copy size mismatch: source {size} bytes, copy {copied['ContentLength']} bytes"
        )
    copy_etag = copied.get("ETag", "")
    if (
        etag
        and copy_etag
        and "-" not in etag
        and "-" not in copy_etag
        and copy_etag != etag
    ):
        raise OSError(f"copy ETag mismatch: source {etag}, copy {copy_etag}")


def _alert_move_failed(alert_key: tuple, wanted: bool, **fields) -> None:
    """One ``av.quarantine_move_failed`` error line; escalated (when ``wanted``) at most once per
    ``alert_key`` per hour, since the drain retries every cycle (audit #6). An escalation that was
    not delivered releases the key, so the next drain alerts again. Never raises."""
    from src.utils.observe import observe_error

    send, held = _MOVE_ALERTS.allow(alert_key) if wanted else (False, 0)
    delivered: list = []
    observe_error(
        "av",
        "quarantine_move_failed",
        escalate=send,
        repeats_held_back=held or None,
        _delivered=delivered,
        **fields,
    )
    if send and not (delivered and delivered[0]):
        _MOVE_ALERTS.forget(alert_key)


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
) -> bool:
    """Move ``src`` to ``dest`` in the bucket: verified copy, THEN delete the original (a failed
    copy never loses the file). Each step is retried (3 attempts, backoff). Returns True when the
    original is gone and the verified copy exists; on a final failure alerts once (observe_error)
    and returns False with the file still at ``src``. Never raises."""
    sleep = sleep or _time.sleep
    step = "copy"
    try:
        _retry(
            lambda: _copy_verified(s3_client, bucket, src, dest),
            attempts=_MOVE_ATTEMPTS,
            sleep=sleep,
        )
        step = "delete"
        _retry(
            lambda: s3_client.delete_object(Bucket=bucket, Key=src),
            attempts=_MOVE_ATTEMPTS,
            sleep=sleep,
        )
        # NOT done here (owner has not decided; irreversible): permanently deleting the original
        # key's old S3 version. If ever approved, it goes HERE and nowhere else.
        return True
    except Exception as e:  # noqa: BLE001 - fail closed; the file stays where it is
        from src.utils.aws_clients import s3_error_code

        code = s3_error_code(e) or type(e).__name__
        if errors is not None:
            errors[code] = errors.get(code, 0) + 1
        quarantine = dest.startswith("quarantine/")
        _alert_move_failed(
            (src, step),
            # owner 2026-12-11: AV notices are a total at the end of a run. ``alert`` (the
            # caller's decision): an infected file's quarantine, or an upload the gate could not
            # quarantine (it stays at its key, outside unscanned/, where no backstop sees it).
            alert,
            note=(
                f"{step} of {src} to {dest} failed after {_MOVE_ATTEMPTS} attempts ({code}); the "
                f"file is still at {src} and was NOT moved (reason: {reason or 'n/a'}). Check the "
                f"drainer's role has s3:GetObject and s3:PutObject on {dest.split('/', 1)[0]}/ "
                f"(the copy is read back to verify it) and s3:DeleteObject on "
                f"{src.split('/', 1)[0]}/; " + retry_hint
            ),
            key=src,
            dest=dest,
            step=step,
            move=("quarantine" if quarantine else "promote"),
            error=code,
        )
        return False


_LEGACY_RETRY_HINT = (
    "nothing retries this move: the upload-time gate runs once per upload and no drain "
    "scans this key. Fix the permission, then move the file to quarantine/ by hand (it is "
    "infected or unscannable) or delete it"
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
) -> bool:
    """Move (copy + delete) an infected/unscannable file to quarantine/ and
    reject-to-review + alert. Returns False when the move failed: the file is still at ``key``,
    ``quarantine_move_failed`` alerted (once, with what to do), and NO review marker is written
    (it would say the file was handled). Never raises."""
    dest = f"quarantine/{key}"
    moved = _move_object(
        s3_client,
        bucket,
        key,
        dest,
        reason=reason,
        sleep=sleep,
        retry_hint=_LEGACY_RETRY_HINT,
        alert=True,  # the upload stays at its key: nothing retries it, no backstop sees it
        errors=errors,
    )
    if not moved:
        return False
    logger.warning("QUARANTINE %s -> s3://%s/%s (%s)", key, bucket, dest, reason)
    reject_to_review(
        s3_client,
        bucket,
        key,
        _book_from_key(key),
        reason,
        category="av-infected",
        region=region,
    )
    return True


def scan_and_gate(
    s3_client,
    bucket: str,
    keys: list[str],
    scanner: Scanner,
    *,
    region: str = "",
) -> AvOutcome:
    """Scan binary keys and gate them. The caller passes the full content batch;
    this selects the binaries, scans them, quarantines infected AND unscannable
    (fail-closed) files + fires the freeze hook, and returns which keys are clear
    to proceed. Text/non-binary keys are always clear (never scanned).

    Never raises — any internal failure fails closed (quarantine), so ingestion
    cannot be stalled by this gate but also cannot advance an unscanned binary.
    """
    region = region or get_aws_region()
    binaries = select_binary_keys(keys)
    non_binary = [k for k in keys if k not in set(binaries)]
    outcome = AvOutcome(scanned=bool(binaries), clean_keys=list(non_binary))
    if not binaries:
        return outcome  # text-only -> no scan, no container launch

    results = _scan_binaries_failclosed(scanner, bucket, binaries)

    outcome.results = results
    for r in results:
        _gate_result(r, outcome, s3_client, bucket, region)
    _emit_av_summary(outcome)
    return outcome


def _emit_av_summary(outcome: AvOutcome) -> None:
    """Rollup for the scan batch. A non-empty quarantine set is a LOUD warning (never a silent
    count=0-as-ok); an all-clear batch is info. Fail-safe."""
    try:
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
    except (
        Exception
    ):  # noqa: BLE001 - observability never breaks the gate  # nosec B110 - benign fail-safe (observability/cleanup; loud OBSERV elsewhere)
        pass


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

    # Any binary the scanner didn't report on -> fail closed (treat as ERROR).
    reported = {r.key for r in results}
    for k in binaries:
        if k not in reported:
            results.append(ScanResult(k, Verdict.ERROR, detail="no scan result"))
    return results


def _gate_result(r, outcome, s3_client, bucket: str, region: str) -> None:
    """Gate one scan result: CLEAN -> clear; INFECTED or ERROR -> quarantine (fail-closed) and,
    for INFECTED, freeze the submitter. Mutates ``outcome`` in place."""
    from src.utils.observe import observe_error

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
) -> bool:
    """Copy-then-delete move (never loses the file on a failed copy). Validates dest prefix first.
    Returns True on success."""
    if not _ensure_prefix(s3_client, bucket, dest):
        return False
    return _move_object(s3_client, bucket, src, dest, sleep=sleep, errors=errors)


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
        s3_client.delete_object(Bucket=bucket, Key=r.key)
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
        if _move_key(s3_client, bucket, r.key, prod, errors=outcome.move_errors):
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
    observe(
        "av",
        "verdict",
        status="warn",
        key=r.key,
        result="scanner_unavailable",
        detail=(r.detail or "unknown"),
        action="stay_unscanned",
    )


def _move_infected(s3_client, bucket: str, src: str, dest: str, signature: str) -> bool:
    """Move an infected upload to quarantine/. On failure ONE observe_error (from
    ``_move_object``) says the file is INFECTED and still in unscanned/, and what to do.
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
        return False
    return _move_object(
        s3_client,
        bucket,
        src,
        dest,
        reason=f"INFECTED ({signature}): still in unscanned/, never processed or promoted",
        alert=True,  # a security event: alerted at once
        retry_hint="the next drain retries; until it succeeds the file stays blocked in "
        "unscanned/. Delete it by hand if the move keeps failing.",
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
    if not _move_infected(s3_client, bucket, r.key, dest, signature):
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
    results = _scan_binaries_failclosed(scanner, bucket, keys, alert=False)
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


def _list_unscanned_keys(s3_client, bucket: str) -> list:
    """Paginated list of the unscanned/ staging zone (excludes the lock marker + .keep prefixes)."""
    keys = []
    try:
        for page in s3_client.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=UNSCANNED_PREFIX
        ):
            for obj in page.get("Contents", []) or []:
                k = obj["Key"]
                if is_staged_key(k):
                    keys.append(k)
    except Exception as e:  # noqa: BLE001 - a list failure yields an empty drain, loud
        observe(
            "av",
            "drain_list_failed",
            status="warn",
            bucket=bucket,
            reason=type(e).__name__,
        )
    return keys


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
    try:
        keys = _list_unscanned_keys(s3_client, bucket)
        step = max(
            1, chunk_size
        )  # clamp once: a 0/negative chunk_size must NOT yield empty chunks
        observe(
            "av",
            "drain_start",
            status="ok",
            queued=len(keys),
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
        )
    finally:
        _release_drain_lock(s3_client, bucket, lock)
    return agg


# --- Shared ECS ClamAV scanner (same code all phases: Phase-0 trigger_handler + Phase-3 entrypoint)
# Demand-launches the ClamAV Fargate task over S3 keys and reads back the verdict JSON it writes.
# The ECS run-task fn + s3 client are INJECTED so each environment supplies its own (the module does
# not import lambda_handlers). Never raises — Verdict.ERROR per key on any failure (fail-closed).
class EcsClamavScanner:
    """Launches the ClamAV Fargate task (AvScanTaskDef) over the binary keys and reads the verdict
    JSON. ``run_task(task_def, group, extra_env=[...])`` and ``s3_client`` are injected; ``task_def``
    is the AV scan task definition name/arn."""

    def __init__(self, run_task, s3_client, task_def: str):
        self._run_task = run_task
        self._s3 = s3_client
        self._task_def = task_def

    def scan(self, bucket: str, keys: list):
        run_id = f"{int(_time.time())}-{uuid.uuid4().hex[:12]}"
        result_key = f"av-scan/results/{run_id}.json"
        try:
            self._run_task(
                self._task_def,
                "av-scan",
                extra_env=[
                    {"name": "AV_KEYS", "value": json.dumps(keys)},
                    {"name": "AV_RESULT_KEY", "value": result_key},
                ],
            )
            verdicts = _poll_av_result(self._s3, bucket, result_key)
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.error("ClamAV scan launch/poll failed: %s", e)
            return [ScanResult(k, Verdict.ERROR, detail=str(e)[:120]) for k in keys]
        out = []
        for k in keys:
            v = verdicts.get(k, {})
            verdict = {"clean": Verdict.CLEAN, "infected": Verdict.INFECTED}.get(
                str(v.get("verdict", "")), Verdict.ERROR
            )
            out.append(ScanResult(k, verdict, signature=str(v.get("signature", ""))))
        return out


def _poll_av_result(
    s3_client, bucket: str, result_key: str, *, attempts: int = 40, delay: int = 15
):
    """Poll S3 for the ClamAV task's verdict JSON. Raises on timeout -> fail closed."""

    for _ in range(attempts):
        try:
            obj = s3_client.get_object(Bucket=bucket, Key=result_key)
            return json.loads(obj["Body"].read())
        except Exception:  # noqa: BLE001 - not ready yet
            _time.sleep(delay)
    raise TimeoutError(f"AV result {result_key} not ready after polling")

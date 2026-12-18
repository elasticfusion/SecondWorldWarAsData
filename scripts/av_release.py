#!/usr/bin/env python3
"""Operator release of an upload the AV gate would never let through (AV_SCANNING_DESIGN.md).

Two cases, both for a file the operator scanned OFFLINE and is satisfied is clean:

  quarantine KEY   a file quarantined as unscannable (``quarantine/<KEY>``, review category
                   ``av-unscannable``): copied back to its production key KEY.
  held KEY         a large clean file held forever by ``scan_budget`` (or any other hold): its held
                   marker is kept as the retry trigger and the release record lets the next drain's
                   gate pass it.

Dry run by default: it prints the object's ETag, VersionId and size. ``--apply`` writes, and needs
``--version-id`` (the VersionId the dry run printed and the operator scanned): if the object is
another version at apply time (replaced since), nothing is written. The release record is bound to
VersionIds, so a replacement upload is never released and no record needs an expiry. The caller's
identity (``sts:GetCallerIdentity`` ARN) is what the record and the alert carry as ``who``; the
``--who`` text is kept beside it as ``who_note``. What ``--apply`` does, in this order, and NEVER
deletes a record:

  0. quarantine only: the key's quarantine-reason record (``av-scan/quarantine-reason/<KEY>.json``,
     written by the trigger when it quarantines: only it and the operators may write there, unlike
     the needs-review markers, which a pipeline role can write) must say ``av-unscannable``. A file
     quarantined as ``av-infected`` (ClamAV found malware), or one with no usable record, is
     REFUSED unless ``--i-know-infected`` is given (the record must also name the VersionId of
     the CURRENT ``quarantine/<KEY>`` object, ``quarantine_version_id``: a copy put there by any
     other principal, or a record written before that field existed, has no usable record); that override is kept in the release record
     (``i_know_infected``) and named in the alert.
  1. an audit record under ``av-scan/released/<KEY>.json`` (who, when, why, the ETag(s) and
     VersionId(s) of the bytes released; every earlier release stays in its ``history``). The gate
     (``av_scan.operator_released``) lets exactly those versions through without a scan; a replaced
     upload has another VersionId and is scanned. Only an operator principal may write the record
     (bucket policy DenyAvReleasePutExceptOperators, parameter AvReleaseOperatorArns);
  2. quarantine only: ``quarantine/<KEY>`` is copied to KEY (``IfNoneMatch="*"``: an existing
     production object is never overwritten; ``CopySourceIfMatch``: only the object that was
     inspected), the copy is read back (size and, for a single-part object, ETag), its ETag and
     VersionId are added to the record, then production is read again and must still be that very
     copy (VersionId) with the record naming it, and ONLY THEN the quarantine copy is removed
     (``IfMatch`` its ETag); if that is not confirmed the quarantine copy stays and the command
     says so. If the removal fails the command says exactly what is left and a rerun with the same
     arguments finishes it. The needs-review marker stays (it is the record of the quarantine);
  3. one ``av.released`` alert (with the caller's ARN).

Usage:
    python scripts/av_release.py quarantine contentrepository/books/x.pdf --why "scanned offline, clean"
    python scripts/av_release.py held contentrepository/books/big.pdf --why "..." --version-id VID --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from botocore.exceptions import ClientError  # noqa: E402

from src.ingestion.av_scan import (  # noqa: E402
    CONTENT_PREFIX,
    QUARANTINE_PREFIX,
    _COPY_OBJECT_MAX_BYTES,
    _etag,
    _read_marker,
    _update_marker,
    held_marker,
    quarantine_reason_marker,
    released_marker,
)
from src.utils.aws_clients import is_s3_not_found  # noqa: E402
from src.utils.observe import observe, observe_alert, observe_error  # noqa: E402

#: ``phase`` of the release record written before the copy (see ``_record_update``)
PHASE_PENDING = "pending"
#: ``phase`` of the record of a copy S3 definitely refused (nothing was copied); not a release
PHASE_COPY_FAILED = "copy_failed"
#: tries of the record write that follows a copy (the copy is already in place when it fails)
_RECORD_TRIES = 3
#: a copy's LastModified may precede the stamp by this (clock skew) and follow it by at most
#: ``_STAMP_MAX_AFTER_S`` (a copy of <= 5 GiB finishes well within the hour)
_STAMP_SKEW_S, _STAMP_MAX_AFTER_S = 60, 3600


class ReleaseError(Exception):
    """A release that was refused or failed; nothing is left half-done that the message does not
    say."""


class CopyRefused(ReleaseError):
    """S3 answered the copy with an error (a ``ClientError``): the copy definitely did not happen.
    (A timeout or dropped connection is not this: the copy may have been made.)"""


def _head(s3, bucket: str, key: str) -> "Dict[str, Any] | None":
    try:
        return s3.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
    except Exception as e:  # noqa: BLE001 - only not-found is an answer
        if is_s3_not_found(e):
            return None
        raise


def _clean_key(key: str) -> str:
    """The production key from what the operator typed (``quarantine/`` accepted): a refusal for a
    key that is empty, absolute, climbs out with ``..``, holds a control character, or is not an
    upload (not under ``contentrepository/``)."""
    key = key.strip()
    if key.startswith(QUARANTINE_PREFIX):
        key = key[len(QUARANTINE_PREFIX) :]
    unsafe = (
        not key
        or key.startswith("/")
        or ".." in key.split("/")
        or any(ord(c) < 32 or ord(c) == 127 for c in key)
    )
    if unsafe:
        raise ReleaseError(f"refused: {key!r} is not a safe object key")
    if not key.startswith(CONTENT_PREFIX):
        raise ReleaseError(
            f"refused: only an upload under {CONTENT_PREFIX} is released, not {key!r}"
        )
    return key


def _identity(head: Dict[str, Any], what: str) -> "Dict[str, Any]":
    """The ETag, VersionId and size of ``head``; a refusal for an object without a VersionId (a
    release is bound to one)."""
    version = str(head.get("VersionId") or "")
    if not version:
        raise ReleaseError(
            f"refused: {what} has no VersionId (is the bucket versioned?): a release is bound to one"
        )
    ident = {
        "etag": head.get("ETag", ""),
        "version_id": version,
        "size": int(head["ContentLength"]),
    }
    if head.get(
        "ChecksumSHA256"
    ):  # only when S3 provides one (see ``_checksum_agrees``)
        ident["checksum_sha256"] = str(head["ChecksumSHA256"])
    return ident


def _require_version(ident: Dict[str, Any], version_id: str, what: str) -> None:
    """``--apply`` only releases the version the operator named (the one the dry run printed)."""
    if not version_id:
        raise ReleaseError(
            f"refused: --version-id is required with --apply (run without --apply first; {what} "
            f"is VersionId {ident['version_id']})"
        )
    if version_id != ident["version_id"]:
        raise ReleaseError(
            f"refused: {what} is VersionId {ident['version_id']} now, not {version_id} (it was "
            "replaced since the dry run): scan it again and run the dry run again"
        )


_NOT_A_RELEASE = (PHASE_PENDING, PHASE_COPY_FAILED)


def _record_update(new: dict):
    """The ``update`` of ``_update_marker``: the release record with ``new`` as latest and every
    earlier release kept in ``history``."""

    def update(record: dict) -> dict:
        history: List[dict] = list(record.get("history") or [])
        # the first record of a quarantine release is written BEFORE the copy (phase "pending", no
        # versions), and rewritten "copy_failed" when S3 refused the copy: the stamp of an attempt,
        # not a release, so it is not history
        if record.get("who") and record.get("phase") not in _NOT_A_RELEASE:
            history.append({k: v for k, v in record.items() if k != "history"})
        merged = {}
        for field in ("etags", "version_ids"):
            values = {
                _etag(str(e)) if field == "etags" else str(e)
                for e in record.get(field) or []
            }
            values |= {
                _etag(str(e)) if field == "etags" else str(e)
                for e in new.get(field, [])
            }
            merged[field] = sorted(values - {""})
        return dict(new, history=history, **merged)

    return update


def _write_record(s3, bucket: str, key: str, new: dict) -> None:
    if not _update_marker(s3, bucket, released_marker(key), _record_update(new)):
        raise ReleaseError(
            f"the release record of {key} was changed by another writer too often; run again"
        )


def _write_record_retry(s3, bucket: str, key: str, new: dict) -> None:
    """``_write_record`` tried ``_RECORD_TRIES`` times (the copy it records is already in place, so
    a transient failure must not strand it); the last failure propagates."""
    for attempt in range(_RECORD_TRIES):
        try:
            return _write_record(s3, bucket, key, new)
        except Exception:  # noqa: BLE001 - retried, the last one raised
            if attempt == _RECORD_TRIES - 1:
                raise


def _new_record(
    key: str,
    idents: "List[Dict[str, Any]]",
    who: str,
    who_note: str,
    why: str,
    case: str,
    scanned_version_id: str = "",
    *,
    phase: str = "",
    copy_started_at: float = 0.0,
    i_know_infected: bool = False,
) -> dict:
    now = time.time()
    extra: Dict[str, Any] = {}
    if phase:
        extra["phase"] = phase
    if copy_started_at:
        extra["copy_started_at"] = copy_started_at
    if i_know_infected:
        extra["i_know_infected"] = True
    return extra | {
        "key": key,
        "case": case,
        "etags": [_etag(i["etag"]) for i in idents if i],
        "version_ids": [i["version_id"] for i in idents if i],
        "scanned_version_id": scanned_version_id,
        "who": who,
        "who_note": who_note,
        "why": why,
        "at": now,
        "at_utc": datetime.fromtimestamp(now, timezone.utc).isoformat(),
    }


def _alert(
    key: str,
    case: str,
    who: str,
    why: str,
    *,
    i_know_infected: bool = False,
    **fields: Any,
) -> None:
    override = (
        " WITH --i-know-infected: the file was quarantined as infected or its category is unknown"
        if i_know_infected
        else ""
    )
    observe_alert(
        "av",
        "released",
        dedup_key=key,
        key=key,
        case=case,
        who=who,
        why=why,
        i_know_infected=i_know_infected or None,
        note=f"{who} released {key} ({case}) after an offline scan{override}: {why}. The audit "
        f"record is av-scan/released/{key}.json",
        **fields,
    )


def _need_who(apply: bool, who: str) -> None:
    if apply and not who:
        raise ReleaseError(
            "refused: the caller's identity (sts:GetCallerIdentity) is unknown"
        )


def _modified_at(head: Dict[str, Any]) -> float:
    stamp: Any = head.get("LastModified")
    return float(stamp.timestamp()) if hasattr(stamp, "timestamp") else 0.0


def _recorded_versions(record: dict) -> "set[str]":
    return {str(v) for v in record.get("version_ids") or []}


def _checksum_agrees(src: "Dict[str, Any] | None", prod: dict) -> bool:
    """False only when S3 gave a ChecksumSHA256 for BOTH objects and they differ (the bytes are
    not the source's); without one on either side there is nothing to compare (the window and
    ETag rules decide). S3 often gives no SHA-256 (new uploads default to CRC checksums), so this
    only strengthens the check when both objects have one; nothing relies on it alone.
    """
    have, other = (src or {}).get("checksum_sha256"), prod.get("ChecksumSHA256")
    return not (have and other) or str(have) == str(other)


def _stamp_fits(record: dict, prod: dict, src: "Dict[str, Any] | None" = None) -> bool:
    """``prod`` was written within ``[copy_started_at - 60 s, copy_started_at + 1 h]`` (a stale
    object of the same size, or a much later one, is not the copy), when the record names ETags
    has one of them, and its ChecksumSHA256 equals the source's when S3 gives both."""
    started = record.get("copy_started_at")
    if not isinstance(started, (int, float)) or isinstance(started, bool):
        return False
    named = {_etag(str(e)) for e in record.get("etags") or []}
    written = _modified_at(prod)
    in_window = started - _STAMP_SKEW_S <= written <= started + _STAMP_MAX_AFTER_S
    fits = in_window and (not named or _etag(prod.get("ETag", "")) in named)
    return fits and _checksum_agrees(src, prod)


def _is_multipart_copy(record: dict, prod: dict, src: "Dict[str, Any] | None") -> bool:
    """A multipart copy's ETag is its own: it is the recorded copy when its VersionId is in the
    record, or (the second record write failed) when the first record's stamp fits it.
    """
    recorded = str(prod.get("VersionId") or "") in _recorded_versions(record)
    return (recorded and _checksum_agrees(src, prod)) or _stamp_fits(record, prod, src)


def _prod_is_released_copy(s3, bucket: str, key: str, prod: dict, src: dict) -> bool:
    """True when ``key`` is the copy an EARLIER run of this release made (the release record names
    this very source version, and the object has its size and, when both are single-part, its
    ETag): only the record's last write and the removal of the quarantine copy are left to do.
    A multipart copy has an ETag of its own, so it must either have its VersionId in the record (the
    second record was written) or, when that write failed, have been written after the record's
    ``copy_started_at`` stamp (the first record: set BEFORE the copy) with the same size and, when
    the record already names ETags, one of them."""
    try:
        record = _read_marker(s3, bucket, released_marker(key))
    except Exception:  # noqa: BLE001 - no usable record: not a leftover of ours
        return False
    if record.get("scanned_version_id") != src["version_id"]:
        return False
    if int(prod["ContentLength"]) != src["size"]:
        return False
    if "-" in _etag(src["etag"]) + _etag(prod.get("ETag", "")):
        return _is_multipart_copy(record, prod, src)
    return _etag(prod.get("ETag", "")) == _etag(src["etag"]) and _checksum_agrees(
        src, prod
    )


#: the categories ``av_scan._review_category`` files a quarantine under; only the first is released
_REVIEW_UNSCANNABLE, _REVIEW_INFECTED = "av-unscannable", "av-infected"


#: a reason record is written right after the move into quarantine. The time check is SECONDARY
#: (R9: the exact VersionId binds the record): the record must not be older than the quarantine
#: copy by more than ``_REASON_SKEW_S`` (clock skew) nor newer than ``_REASON_MAX_AFTER_S`` (the
#: move's delete retries and the record write follow the copy by seconds, not minutes)
_REASON_SKEW_S, _REASON_MAX_AFTER_S = 60, 300


def _written_in_window(record: dict, modified_at: float) -> bool:
    """The record's ``at`` is within ``[modified_at - _REASON_SKEW_S, modified_at +
    _REASON_MAX_AFTER_S]`` (always true when S3 gave no ``modified_at``: 0)."""
    if not modified_at:
        return True
    written = record.get("at")
    if not isinstance(written, (int, float)) or isinstance(written, bool):
        return False
    return modified_at - _REASON_SKEW_S <= written <= modified_at + _REASON_MAX_AFTER_S


def _record_is_of(record: dict, ident: Dict[str, Any], modified_at: float) -> bool:
    """The reason ``record`` is of THIS ``quarantine/<key>`` object, all of: it names the
    quarantine copy's VersionId (``quarantine_version_id``, written by the trigger from what S3
    answered for its copy) and that is the object's CURRENT VersionId (``ident``, read from the
    HEAD just made: a pipeline role that put a forged copy there made another version, and a record
    without the field binds nothing); it names an ETag (an empty one binds nothing), equal to the
    object's when both are single-part; and, secondary, it was written inside the time window of
    ``_written_in_window`` around the object's ``modified_at``.
    """
    named_version = str(record.get("quarantine_version_id") or "")
    if not named_version or named_version != ident["version_id"]:
        return False
    named, have = _etag(str(record.get("etag") or "")), _etag(ident["etag"])
    if not named or ("-" not in named + have and named != have):
        return False
    return _written_in_window(record, modified_at)


def _quarantine_category(
    s3, bucket: str, key: str, ident: Dict[str, Any], modified_at: float = 0.0
) -> str:
    """The category the trigger recorded when it quarantined ``key`` (``av-scan/quarantine-reason/``);
    "" when there is no usable record: none, an empty recorded ETag, an ETag differing from
    ``quarantine/<key>``'s (compared when both are single-part; a multipart ETag is its own), a
    ``quarantine_version_id`` that is not ``quarantine/<key>``'s current VersionId (or is missing),
    or a record outside the secondary time window (see ``_record_is_of``).
    """
    try:
        record = _read_marker(s3, bucket, quarantine_reason_marker(key))
    except Exception as e:  # noqa: BLE001 - only not-found means "no record"
        if is_s3_not_found(e):
            return ""
        raise
    if not _record_is_of(record, ident, modified_at):
        return ""
    category = record.get("category")
    return category if category in (_REVIEW_UNSCANNABLE, _REVIEW_INFECTED) else ""


def _require_unscannable(
    s3,
    bucket: str,
    key: str,
    i_know_infected: bool,
    ident: Dict[str, Any],
    modified_at: float = 0.0,
) -> "tuple[str, bool]":
    """(category, override used). Only a file the trigger recorded as ``av-unscannable`` is
    released; one recorded as infected, or with no usable record to tell, needs
    ``--i-know-infected``."""
    category = _quarantine_category(s3, bucket, key, ident, modified_at)
    if category == _REVIEW_UNSCANNABLE:
        return category, False
    if i_know_infected:
        return category, True
    what = (
        "was quarantined as INFECTED (ClamAV found malware)"
        if category == _REVIEW_INFECTED
        else f"has no usable quarantine-reason record ({quarantine_reason_marker(key)}: it is "
        "written when the trigger quarantines a file; a file quarantined before it existed, or "
        "whose record could not be written, has none)"
    )
    raise ReleaseError(
        f"refused: {QUARANTINE_PREFIX}{key} {what}; only an {_REVIEW_UNSCANNABLE} file is "
        "released. If an offline scan with two engines proves it clean, run again with "
        "--i-know-infected (recorded in the release record and the alert)"
    )


def _confirm_in_place(s3, bucket: str, src: str, key: str, new: Dict[str, Any]) -> None:
    """Before the quarantine copy is removed: production must still be the very copy that was made
    (VersionId) and the release record must name it. Anything else leaves ``src`` where it is.
    """
    problem = ""
    try:
        prod = _head(s3, bucket, key)
        record = _read_marker(s3, bucket, released_marker(key))
    except Exception as e:  # noqa: BLE001 - unconfirmed: said below
        prod, record = None, {}
        problem = f"it could not be checked ({type(e).__name__})"
    else:
        if prod is None or str(prod.get("VersionId") or "") != new["version_id"]:
            problem = "production is not the copy that was made (VersionId differs or is gone)"
        elif new["version_id"] not in {str(v) for v in record.get("version_ids") or []}:
            problem = "the release record does not name the copy"
    if not problem:
        return
    observe_error(
        "av",
        "release_unconfirmed",
        key=key,
        note=f"release of {key}: {problem}, so {src} was NOT removed. Check {key} and "
        f"av-scan/released/{key}.json by hand, then run the same command again",
    )
    raise ReleaseError(
        f"{src} was left in place: {problem}. Check {key} and av-scan/released/{key}.json, then "
        "run the same command again"
    )


def release_quarantined(
    s3,
    bucket: str,
    key: str,
    *,
    who: str = "",
    why: str,
    who_note: str = "",
    version_id: str = "",
    apply: bool = False,
    i_know_infected: bool = False,
) -> Dict[str, Any]:
    """Move ``quarantine/<key>`` back to ``key`` (see the module docstring). Returns what was (or,
    in a dry run, would be) done."""
    key = _clean_key(key)
    src = QUARANTINE_PREFIX + key
    head = _head(s3, bucket, src)
    if head is None:
        raise ReleaseError(f"refused: {src} does not exist")
    ident = _identity(head, src)
    size = ident["size"]
    if size > _COPY_OBJECT_MAX_BYTES:
        raise ReleaseError(
            f"refused: {src} is {size} bytes, over the {_COPY_OBJECT_MAX_BYTES} a conditional "
            "copy can move; copy it by hand and use the 'held' command"
        )
    category, override = _require_unscannable(
        s3, bucket, key, i_know_infected, ident, _modified_at(head)
    )
    plan = {
        "action": "release-quarantined",
        "from": src,
        "to": key,
        "review_category": category or "none",
        **ident,
    }
    prod = _head(s3, bucket, key)
    if prod is not None:
        if not _prod_is_released_copy(s3, bucket, key, prod, ident):
            raise ReleaseError(f"refused: {key} already exists; nothing is overwritten")
        plan["action"] = "finish-release (the copy is in place and recorded)"
    if not apply:
        return dict(plan, applied=False)
    _need_who(apply, who)
    _require_version(ident, version_id, src)
    case = "quarantine-unscannable"
    flags: Dict[str, Any] = {"i_know_infected": override}
    if prod is None:
        started = time.time()
        _write_record(
            s3,
            bucket,
            key,
            _new_record(
                key,
                [],
                who,
                who_note,
                why,
                case,
                ident["version_id"],
                phase=PHASE_PENDING,
                copy_started_at=started,
                **flags,
            ),
        )
        try:
            new = _copy_back(s3, bucket, src, key, ident)
        except CopyRefused:
            _mark_copy_failed(s3, bucket, key, who, who_note, why, case, ident, flags)
            raise
    else:
        started = 0.0
        new = _identity(prod, key)
    _write_record_retry(
        s3,
        bucket,
        key,
        _new_record(
            key,
            [new],
            who,
            who_note,
            why,
            case,
            ident["version_id"],
            copy_started_at=started,
            **flags,
        ),
    )
    _confirm_in_place(s3, bucket, src, key, new)
    _remove_source(s3, bucket, src, key, ident, new)
    _alert(
        key,
        case,
        who,
        why,
        i_know_infected=override,
        size=size,
        version_id=new["version_id"],
        who_note=who_note,
    )
    observe("av", "release_applied", status="ok", key=key, who=who)
    return dict(plan, applied=True, released_version_id=new["version_id"])


def _mark_copy_failed(s3, bucket, key, who, who_note, why, case, ident, flags) -> None:
    """S3 refused the copy: rewrite the pending record ``phase="copy_failed"`` WITHOUT its
    ``copy_started_at`` stamp, so no later object at ``key`` can be mistaken for this attempt's
    copy (a record update; nothing is deleted). A failure to do so is alerted."""
    try:
        _write_record(
            s3,
            bucket,
            key,
            _new_record(
                key,
                [],
                who,
                who_note,
                why,
                case,
                ident["version_id"],
                phase=PHASE_COPY_FAILED,
                **flags,
            ),
        )
    except Exception as e:  # noqa: BLE001 - said
        observe_error(
            "av",
            "release_stamp_not_cleared",
            key=key,
            err=type(e).__name__,
            note=f"the copy of {key} was refused and its pending release record could not be "
            f"marked copy_failed ({type(e).__name__}): check av-scan/released/{key}.json by hand "
            "(an object later written to the key could be taken for this attempt's copy) and the "
            "operator's s3:PutObject there",
        )


def _remove_source(
    s3, bucket: str, src: str, key: str, ident: Dict[str, Any], new: Dict[str, Any]
) -> None:
    """Remove the quarantine copy (``IfMatch`` its ETag) once the verified copy is recorded; when
    that fails, say exactly what is left and how to finish."""
    try:
        s3.delete_object(Bucket=bucket, Key=src, IfMatch=ident["etag"])
    except Exception as e:  # noqa: BLE001 - said, and a rerun finishes
        err = type(e).__name__
        state = (
            f"{key} (VersionId {new['version_id']}) is in place and in the release record, "
            f"but {src} (VersionId {ident['version_id']}) was NOT removed ({err})"
        )
        observe_error(
            "av",
            "release_incomplete",
            key=key,
            err=err,
            note=f"release of {key} half done: {state}. Run the same command again with "
            f"--version-id {ident['version_id']} to finish (nothing is copied twice), or delete "
            f"{src} by hand; check the operator's s3:DeleteObject on quarantine/",
        )
        raise ReleaseError(
            f"{state}: run the same command again to finish, or delete {src} by hand"
        ) from e


def _copy_back(
    s3, bucket: str, src: str, key: str, ident: Dict[str, Any]
) -> Dict[str, Any]:
    """Copy ``src`` (exactly the inspected version) to ``key`` (never over an object) and read it
    back; returns the copy's ETag, VersionId and size. A failure leaves ``src`` untouched.
    """
    etag, size = ident["etag"], ident["size"]
    try:
        s3.copy_object(
            Bucket=bucket,
            CopySource={"Bucket": bucket, "Key": src, "VersionId": ident["version_id"]},
            Key=key,
            CopySourceIfMatch=etag,
            IfNoneMatch="*",
        )
    except ClientError as e:  # S3 refused: nothing was copied
        raise CopyRefused(
            f"copy of {src} to {key} was refused ({type(e).__name__}); {src} is untouched"
        ) from e
    except (
        Exception
    ) as e:  # noqa: BLE001 - may or may not have been made: the stamp stays
        raise ReleaseError(
            f"copy of {src} to {key} failed ({type(e).__name__}); {src} is untouched"
        ) from e
    try:
        copied = _head(s3, bucket, key)
    except Exception as e:  # noqa: BLE001 - the quarantine copy is untouched
        raise ReleaseError(
            f"copy of {src} to {key} failed ({type(e).__name__}); {src} is untouched"
        ) from e
    if copied is None or int(copied["ContentLength"]) != size:
        raise ReleaseError(f"the copy of {src} to {key} did not verify (size)")
    new_etag = copied.get("ETag", "")
    if "-" not in _etag(etag) + _etag(new_etag) and _etag(new_etag) != _etag(etag):
        raise ReleaseError(
            f"the copy of {src} to {key} did not verify (ETag {new_etag} != {etag}); "
            f"{src} is untouched and {key} must be checked"
        )
    return _identity(copied, key)


def release_held(
    s3,
    bucket: str,
    key: str,
    *,
    who: str = "",
    why: str,
    who_note: str = "",
    version_id: str = "",
    apply: bool = False,
) -> Dict[str, Any]:
    """Record the offline scan of a HELD upload so the next drain's gate lets it through (its held
    marker is the retry trigger and is settled by that pass)."""
    key = _clean_key(key)
    marker = held_marker(key)
    if _head(s3, bucket, marker) is None:
        raise ReleaseError(f"refused: {key} is not held ({marker} does not exist)")
    head = _head(s3, bucket, key)
    if head is None:
        raise ReleaseError(f"refused: {key} does not exist")
    ident = _identity(head, key)
    plan = {"action": "release-held", "key": key, "marker": marker, **ident}
    if not apply:
        return dict(plan, applied=False)
    _need_who(apply, who)
    _require_version(ident, version_id, key)
    _write_record(
        s3, bucket, key, _new_record(key, [ident], who, who_note, why, "held")
    )
    _alert(key, "held", who, why, version_id=ident["version_id"], who_note=who_note)
    observe("av", "release_applied", status="ok", key=key, who=who)
    return dict(plan, applied=True)


def _caller_arn(sts: Any) -> str:
    """The ARN of the caller (``sts:GetCallerIdentity``): the identity a release is recorded under."""
    return str(sts.get_caller_identity()["Arn"])


def _who_for(apply: bool, sts: Any) -> str:
    """The caller's ARN for ``--apply`` (a dry run records nobody)."""
    if not apply:
        return ""
    if sts is None:
        import boto3

        sts = boto3.client("sts")
    return _caller_arn(sts)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("case", choices=["quarantine", "held"])
    ap.add_argument("key")
    ap.add_argument("--why", required=True, help="why it is safe (the audit record)")
    ap.add_argument(
        "--who",
        default="",
        help="a note on who/why-them (kept beside the caller's ARN)",
    )
    ap.add_argument(
        "--version-id",
        default="",
        help="the VersionId the dry run printed (required with --apply)",
    )
    ap.add_argument(
        "--i-know-infected",
        action="store_true",
        help="quarantine case only: release a file that was quarantined as infected (or has no "
        "needs-review marker); recorded in the release record and the alert",
    )
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    return ap


def main(
    argv: "List[str] | None" = None, s3: Any = None, bucket: str = "", sts: Any = None
) -> int:
    args = _parser().parse_args(argv)
    if s3 is None:
        from src.utils.aws_clients import s3_and_bucket

        s3, bucket = s3_and_bucket()
    if not bucket:
        print("set S3_BUCKET", file=sys.stderr)
        return 2
    fn = release_quarantined if args.case == "quarantine" else release_held
    extra = {"i_know_infected": True} if args.i_know_infected else {}
    if extra and args.case != "quarantine":
        print("--i-know-infected applies to the quarantine case only", file=sys.stderr)
        return 2
    try:
        who = _who_for(args.apply, sts)
        result = fn(
            s3,
            bucket,
            args.key,
            who=who,
            who_note=args.who,
            why=args.why,
            version_id=args.version_id,
            apply=args.apply,
            **extra,
        )
    except ReleaseError as e:
        print(str(e), file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 - said, non-zero
        observe_error(
            "av",
            "release_failed",
            key=args.key,
            err=type(e).__name__,
            note=f"the release of {args.key} failed ({type(e).__name__}); nothing was deleted",
        )
        print(f"failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    if not args.apply:
        print("dry run: nothing written; add --version-id <VersionId above> --apply")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

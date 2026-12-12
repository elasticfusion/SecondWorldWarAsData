"""Preserve fetched award-citation source pages as primary-source records.

A scraped citation page is source material, no different from an original document:
it must be RETAINED so the citation can always be traced back to exactly what the
source served at retrieval time. This module saves the raw page bytes to the
configured storage backend (local filesystem or S3) and returns the stored path,
which goes into the award's provenance.

Layout:  award_sources/<source_id>/<sha256-16>.<ext>
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Optional

from src.utils.clock import utc_today_iso
from src.utils.observe import observe_warn_counted
from src.utils.text_utils import safe_path_segment

logger = logging.getLogger(__name__)

PRESERVE_PREFIX = "award_sources"


def _page_path(
    source_id: str,
    url: str,
    content_type: str = "text/html",
    prefix: str = PRESERVE_PREFIX,
) -> str:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    ext = "html"
    if "json" in content_type:
        ext = "json"
    elif "pdf" in content_type:
        ext = "pdf"
    elif "image/" in content_type:
        subtype = content_type.split("image/", 1)[1].split(";")[0].strip().lower()
        ext = {"jpeg": "jpg", "svg+xml": "svg"}.get(subtype, subtype or "img")
    safe_source = "".join(c if c.isalnum() or c in "-_" else "_" for c in source_id)
    return f"{prefix}/{safe_source}/{digest}.{ext}"


def preserve_page(
    storage,
    source_id: str,
    url: str,
    body: bytes,
    content_type: str = "text/html",
    prefix: str = PRESERVE_PREFIX,
) -> Optional[str]:
    """Save a fetched source page/binary to ``storage`` as a retained record.

    Idempotent: if it already exists it is not rewritten. ``prefix`` lets non-award
    records (e.g. person photos) land under their own top-level path. Returns the
    stored path (for provenance), or None on failure. Fail-safe: never raises —
    preservation must not break enrichment, but a failure is logged (no silent loss).
    """
    if storage is None or not body:
        return None
    path = _page_path(source_id, url, content_type, prefix=prefix)
    try:
        if hasattr(storage, "exists") and storage.exists(path):
            return path
        storage.write_bytes(path, body)
        logger.info("Preserved source record: %s (%d bytes)", path, len(body))
        return path
    except Exception as e:  # noqa: BLE001 - preservation is best-effort, never fatal
        logger.warning("Failed to preserve source record %s: %s", url, e)
        return None


def today_iso() -> str:
    return utc_today_iso()


ERRORS_PREFIX = "award_sourcing_errors"


def _stable_error_keys(errored: list) -> list:
    """Sorted unique (source, error type) pairs of the errored attempts, normalised (the error
    type is the text before the first ``:``, lower-cased, digits removed)."""
    keys = set()
    for a in errored:
        err = str(a.get("error_type") or a.get("error") or "").split(":", 1)[0]
        keys.add(
            (
                str(a.get("source") or "").strip().lower(),
                re.sub(r"\d+", "", err).strip().lower(),
            )
        )
    return sorted(keys)


def _build_sourcing_error_record(
    person_id: str,
    person_name: str,
    award_name: str,
    errored: list,
) -> tuple[str, dict]:
    """Build the (path, record) for a set of errored sourcing attempts."""
    slug = safe_path_segment(award_name, "award", 40)
    pid = safe_path_segment(person_id, "unknown")
    # the suffix tells two different failure KINDS of the same (person, award, day) apart. It
    # hashes only the stable (source, error type) pairs: the error text can carry a timestamp or
    # elapsed time, which would give one file per run.
    digest = hashlib.sha256(
        json.dumps(_stable_error_keys(errored), sort_keys=True).encode("utf-8")
    ).hexdigest()[:8]
    path = f"{ERRORS_PREFIX}/{pid}/{slug}-{today_iso()}-{digest}.json"
    record = {
        "person_id": person_id,
        "person_name": person_name,
        "award": award_name,
        "errors": errored,
        "logged_date": today_iso(),
        "status": "needs_retry",  # a retry job / UI can flip this
    }
    return path, record


def persist_sourcing_errors(
    storage,
    person_id: str,
    person_name: str,
    award_name: str,
    attempts: list,
) -> Optional[str]:
    """Persist failed sourcing attempts to storage (S3/local) as a durable record for
    later RETRY and/or UI intervention. Only writes when at least one attempt errored.

    One JSON file per (person, award, day, distinct error set):
        award_sourcing_errors/<person_id>/<award-slug>-<date>-<source/error-type-hash>.json
    containing the person/award identity + the error attempts (source, error-with-URL,
    attempted_date). Idempotent for the same errors. Fail-safe: never raises.
    """
    if storage is None or not attempts:
        return None
    errored = [a for a in attempts if a.get("outcome") == "error"]
    if not errored:
        return None
    path, record = _build_sourcing_error_record(
        person_id, person_name, award_name, errored
    )
    try:
        storage.write_bytes(
            path, json.dumps(record, indent=2, ensure_ascii=False).encode("utf-8")
        )
        logger.info("Persisted %d award-sourcing error(s) -> %s", len(errored), path)
        return path
    except Exception as e:  # noqa: BLE001 - durable log is best-effort, never fatal
        observe_warn_counted(
            "award_sources",
            "persist_errors_failed",
            key=(type(e).__name__,),
            note="the award-sourcing error record was not saved, so the retry list lacks this "
            "award; check storage permissions/space and re-run the award enrichment",
            path=path,
            error=str(e)[:200],
        )
        return None

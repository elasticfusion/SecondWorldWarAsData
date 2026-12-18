"""Shared reject-to-review off-ramp for the ingestion front door.

Extension-based routing is a fast *guess* (pdf/image -> OCR, epub/docx -> convert,
mp4 -> video, md -> parse). When a route's guess turns out wrong — the declared
extension contradicts the file's bytes, or a processor produces no usable output —
the file must NOT be silently dropped or fed downstream as garbage. Instead it is
off-ramped to ``needs-review/`` (deliberately NOT under ``contentrepository/`` so
it never re-triggers parse) with an operator alert, for more extensive evaluation
(disposition classification, a different converter, the vision branch, or human
triage).

Used by the trigger (OCR intake), ocr_merge_handler (empty/near-empty OCR), and
phase0_convert (media-type mismatch) so every off-ramp is identical and auditable.
"""

from __future__ import annotations

import hashlib
import json
import logging

from src.ingestion.book_slug import _SAFE_SLUG_RE
from src.utils.config import get_aws_region
from src.utils.observe import observe, observe_warn, observe_warn_counted, publish_alert

logger = logging.getLogger(__name__)


_CORE_MARKER_KEYS = frozenset(
    {
        "source_key",
        "book",
        "category",
        "safe_book",
        "safe_category",
        "reason",
        "disposition",
    }
)
# Categories whose marker is the book's CURRENT state (one per book, deleted when resolved, read
# by name: clear_metadata_gap, the Phase 3 quarantine alerts). Every other category records an
# EVENT: two rejects of one book (or of unnamed uploads, which all share "unknown") must not
# overwrite each other's evidence, so its marker name carries a hash of the rejected key.
METADATA_CATEGORY = "metadata"
QUARANTINE_CATEGORY = "phase3-validation"
RECORD_QUARANTINE_CATEGORY = "phase3-records"
_STATE_CATEGORIES = frozenset(
    {METADATA_CATEGORY, QUARANTINE_CATEGORY, RECORD_QUARANTINE_CATEGORY}
)
_MARKER_HASH_LEN = 10
_SNS_SUBJECT_MAX = (
    100  # SNS rejects a longer Subject, which would silently lose the alert
)


def _sns_subject(subject: str) -> str:
    """SNS Subject must be <=100 ASCII chars with no line breaks; anything else makes publish FAIL
    (and the failure is swallowed), so the alert would be lost."""
    clean = " ".join(subject.split()).encode("ascii", "replace").decode("ascii")
    return (
        clean
        if len(clean) <= _SNS_SUBJECT_MAX
        else clean[: _SNS_SUBJECT_MAX - 3] + "..."
    )


def _sanitize_segment(value: str, fallback: str) -> str:
    """SAFE-token sanitize a value that becomes an S3 KEY PATH SEGMENT
    (``needs-review/{category}/{book}.json``). ``book`` and ``category`` are both
    attacker-influenceable (book derives from an uploaded filename; category is a
    caller literal but validated for defense-in-depth), so reject anything outside
    ``[A-Za-z0-9._-]`` — a '/' or '..' here would write the marker OUTSIDE the
    needs-review prefix / traverse the key space. Fall back to a safe constant."""
    v = (value or "").strip().replace(" ", "_")
    if v in ("", ".", "..") or not _SAFE_SLUG_RE.fullmatch(v):
        observe_warn(
            "review",
            "segment_rejected",
            value=value,
            fallback=fallback,
            note="unsafe for an S3 key path: the fallback is used; rename the upload",
        )
        return fallback
    return v


def marker_name(category: str, safe_book: str, key: str) -> str:
    """The marker's file name (without ``.json``): ``<book>`` for a state category with a real
    book name, else ``<book>-<hash of key>`` so distinct rejects never share a marker.
    """
    if category in _STATE_CATEGORIES and safe_book != "unknown":
        return safe_book
    digest = hashlib.sha256((key or "").encode("utf-8")).hexdigest()[:_MARKER_HASH_LEN]
    return f"{safe_book}-{digest}"


def _marker_key(safe_category: str, safe_book: str, key: str) -> str:
    return f"needs-review/{safe_category}/{marker_name(safe_category, safe_book, key)}.json"


def review_marker_key(book: str, category: str, key: str) -> str:
    """The key of the needs-review marker ``reject_to_review`` writes for ``key`` (the ONE rule: a
    reader such as scripts/av_release.py finds a marker with it)."""
    return _marker_key(
        _sanitize_segment(category, "intake"), _sanitize_segment(book, "unknown"), key
    )


def reject_to_review(
    s3_client,
    bucket: str,
    key: str,
    book: str,
    reason: str,
    *,
    category: str = "intake",
    region: str = "",
    alert_subject: str = "",
    alert_message: str = "",
    extra: dict | None = None,
) -> str:
    """Off-ramp a file to needs-review + alert. Returns the marker S3 key.

    ``alert_subject`` / ``alert_message`` override the default "verify its true type and re-route"
    text, which is only right for a genuine reject (wrong media type, empty output). A caller whose
    situation needs different action (e.g. mark_metadata_gap) must say what to DO. ``extra`` adds
    fields to the marker body.

    Writes ``needs-review/{category}/{book}-{hash of key}.json`` (``{book}.json`` for the
    state categories, see ``marker_name``) (NOT under contentrepository/,
    so it never triggers parse) and publishes an operator alert to the
    phase2-complete SNS topic (email + Slack). Best-effort: marker/alert failures
    are logged, not raised — rejecting must never itself crash the handler.

    SECURITY (P1-S4/P1-C2): ``book`` and ``category`` become S3 KEY PATH SEGMENTS,
    so both are SAFE-token sanitized here (the same ``[A-Za-z0-9._-]`` rule as
    book_slug) — a crafted ``book`` like ``../../evil`` cannot escape the
    needs-review prefix. The ORIGINAL (unsanitized) book/category are preserved in
    the marker BODY for auditability.
    """
    region = region or get_aws_region()
    safe_book = _sanitize_segment(book, "unknown")
    safe_category = _sanitize_segment(category, "intake")
    marker_key = _marker_key(safe_category, safe_book, key)
    body = json.dumps(
        {
            "source_key": key,
            "book": book,
            "category": category,
            "safe_book": safe_book,
            "safe_category": safe_category,
            "reason": reason,
            "disposition": f"rejected-{safe_category}",
        }
        | {k: v for k, v in (extra or {}).items() if k not in _CORE_MARKER_KEYS}
    )
    logger.warning("REJECT-TO-REVIEW [%s] %s: %s", category, key, reason)
    observe(
        "review",
        "queued",
        status="warn",
        category=category,
        book=book,
        key=key,
        reason=str(reason)[:160],
    )
    try:
        s3_client.put_object(Bucket=bucket, Key=marker_key, Body=body.encode("utf-8"))
    except Exception as e:  # pragma: no cover - best-effort marker
        logger.warning("Could not write needs-review marker for %s: %s", key, e)
        observe_warn_counted(
            "review",
            "queue_failed",
            key=(category,),
            category=category,
            object_key=key,
            detail=str(e)[:120],
            note="reject NOT durably recorded: check the role's s3:PutObject on "
            "needs-review/ and re-reject the upload",
        )

    publish_alert(  # the one publisher: email + Slack; never raises
        _sns_subject(alert_subject or f"WWII Pipeline: {category} rejected to review"),
        alert_message
        or (
            f"Rejected {key} — {reason}. A needs-review marker was written "
            f"to s3://{bucket}/{marker_key}. The file needs more extensive "
            f"evaluation (verify its true type / disposition and re-route)."
        ),
        region=region,
        attempts=3,  # no deadline here: one SNS blip must not drop the reject alert
    )
    return marker_key


_METADATA_GAP_NOTE = (
    "metadata the document's title page did not establish (src/ingestion/book_metadata): "
    "fill it in the chapter meta"
)


_DEFAULT_GAP_FIELDS = ("author", "series", "chapter_title", "license", "copyright_date")

# What each missing field costs, as the alert tells it (only for the fields actually missing).
_GAP_EFFECT = {
    "author": "mentions of this book carry an empty author in their provenance (every entity, "
    "weather included, is still extracted)",
    "series": "the book is listed under no series",
    "chapter_title": "the chapter is shown untitled",
    "license": "its licence is not recorded",
    "copyright_date": "its copyright date is not recorded",
}


def _gap_effects(fields: tuple[str, ...]) -> str:
    effects = [_GAP_EFFECT[f] for f in fields if f in _GAP_EFFECT]
    return ("; ".join(effects) + ".") if effects else "nothing it uses is missing."


def _metadata_gap_alert(
    key: str, book: str, bucket: str, meta_key: str, fields: tuple[str, ...]
) -> tuple[str, str]:
    """(subject, message) for an empty-metadata alert: which fields, what it breaks, what to do.

    Every claim is checked against the code/E2E: the parse hashes author, so a Phase 1 re-run
    re-parses after the edit; an empty author no longer stops any extractor (weather lost every
    record to it before 2026-11-07) - records keep an empty author in their provenance.
    """
    import json as _json
    import shlex

    env = bucket.split("-wwii-")[0] if "-wwii-" in bucket else "<env>"
    subject = f"WWII Pipeline: metadata missing for {book[:45]}"
    common = (
        f"({key[:200]}) was ingested without this metadata (its title page did not establish "
        f"it): {', '.join(fields)}. Processing CONTINUES, but until it is filled: "
        f"{_gap_effects(fields)} "
        f"TO FIX: edit the chapter metadata and re-run Phase 1 for the book (it re-parses because "
        f"the metadata changed) and Phase 2 follows; an operator's value is kept by later "
        f"imports. "
    )
    # The message embeds a copy-paste shell command, so `book` must be the safe slug — defence in
    # depth even though every caller passes book_slug output. An unsafe/unknown book => no command.
    if _SAFE_SLUG_RE.fullmatch(book or "") and book != "unknown":
        payload = _json.dumps({"source": "manual", "book": book, "phase": "1"})
        cmd = (
            f"Edit s3://{bucket}/{meta_key} (set {', '.join(fields)} + a real source_url if it is "
            f"a placeholder), then: aws lambda invoke --function-name {env}-wwii-trigger "
            f"--payload {shlex.quote(payload)} --cli-binary-format raw-in-base64-out /tmp/out.json."
        )
    else:
        cmd = (
            f"The book name could not be identified safely, so no command is given: edit the "
            f"chapter metadata under s3://{bucket}/contentrepository/<book>/ and re-run Phase 1."
        )
    return subject, f"{book} {common}{cmd} Nothing needs re-routing."


def mark_metadata_gap(
    s3_client,
    bucket: str,
    key: str,
    book: str,
    region: str,
    *,
    note: str = _METADATA_GAP_NOTE,
    fields: tuple[str, ...] = _DEFAULT_GAP_FIELDS,
    meta_key: str = "",
) -> None:
    """Record the deferred-metadata gap (empty author/series/title/license) as a detectable
    needs-review/metadata marker (P2-C1) rather than masquerading empty fields as real data.

    Shared by ocr_merge_handler / phase0_convert / phase0_video (identical off-ramp). Fail-safe:
    best-effort, never raises into the caller's merge/convert/phase.
    """
    meta_key = meta_key or f"contentrepository/{book}/chapter1/chapter1-meta.yaml"
    subject, message = _metadata_gap_alert(key, book, bucket, meta_key, fields)
    try:
        reject_to_review(
            s3_client,
            bucket,
            key,
            book,
            note,
            category="metadata",
            region=region,
            alert_subject=subject,
            alert_message=message,
            extra={"missing_fields": list(fields), "meta_key": meta_key},
        )
    except Exception as e:  # noqa: BLE001 - marker must never crash the caller
        logger.warning("metadata needs-review marker failed for %s: %s", key, e)


def clear_metadata_gap(s3_client, bucket: str, book: str) -> None:
    """Remove the book's needs-review/metadata marker once an import left nothing missing (a
    re-drive after the metadata was filled, or a better OCR of the title page): an open marker
    for a resolved gap would send a person to fix what is already fixed. Bucket versioning keeps
    the old marker. Fail-safe: never raises into the caller's import."""
    safe_book = _sanitize_segment(book, "unknown")
    marker_key = (
        f"needs-review/{METADATA_CATEGORY}/"
        f"{marker_name(METADATA_CATEGORY, safe_book, '')}.json"
    )
    try:
        s3_client.head_object(Bucket=bucket, Key=marker_key)
    except (
        Exception
    ):  # noqa: BLE001 - no marker (the usual case) or unreadable: nothing to do
        return
    try:
        s3_client.delete_object(Bucket=bucket, Key=marker_key)
        observe(
            "metadata_gap",
            "cleared",
            status="ok",
            book=book,
            key=marker_key,
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - a stale marker is no reason to fail an import
        observe(
            "metadata_gap",
            "clear_failed",
            status="warn",
            book=book,
            err=type(e).__name__,
        )

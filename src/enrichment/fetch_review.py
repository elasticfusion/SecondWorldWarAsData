"""Human-review + promotion bridge for TEXTUAL fetch-provenance finds.

Principle (owner): a positive textual find (e.g. a Wayback snapshot) is enqueued for human
review; **on affirm** it flows through the SAME path as a deliberately-uploaded book: the affirmed
batch (``submit_affirmed_batch``) uploads the page kept when the find was judged to the
``contentrepository/`` front door (Phase 0), rather than being written directly as facts by an
enrichment side-channel.

This closes the gap identified in docs/archive/2026-11-16/FETCH_PROVENANCE_DESIGN.md: ``source_retrieval``
already quarantines internet content for review, but nothing promoted an AFFIRMED item into
ingestion. ``affirm_fetch_find`` records the decision and ``submit_affirmed_batch`` is the bridge.
Reuses: fetch_provenance (the review_status) and find_pages (the kept page).

All operations are fail-safe and never process content automatically — promotion only stages a
source for the normal pipeline; extraction remains the pipeline's job.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

from src.utils.aws_clients import s3_and_bucket  # noqa: E402
from src.utils.hashing import sha256_tagged
from src.utils.observe import (  # noqa: E402
    observe_anomaly,
    observe_error,
    observe_warn,
    observe_warn_counted,
    observe,
)
from src.utils.record_lock import condition_failed  # noqa: E402


class ReviewStoreUnavailable(RuntimeError):
    """AWS mode, but the cache table cannot be reached: the review queue is unreadable, which is
    not the same as empty (and a local JSONL must never stand in for it)."""


def _resolve_table(fp: Any) -> Any:
    """The cache-table handle for the current runtime, or None (a local/test run).
    ``fp._table`` is the one AWS-mode rule (``aws_clients.cache_table_or_none``: aws.enabled or a
    Lambda/ECS task), so the review Lambda and ECS resolve the same way. In AWS mode a missing
    table is never answered with the local JSONL (an empty queue that hides every real find):
    it raises ``ReviewStoreUnavailable`` after an actionable alert."""
    reason = ""
    try:
        table = fp._table()  # noqa: SLF001 - config-driven (ECS/CLI/test) resolution
        if table is not None:
            return table
    except Exception as e:  # noqa: BLE001
        reason = type(e).__name__
    from src.utils.aws_clients import aws_mode
    from src.utils.config import load_config

    if not aws_mode(load_config()):
        if reason:
            observe_warn_counted(
                "fetch_review",
                "table_lookup_failed",
                key=(reason,),
                reason=reason,
                note="the cache-table lookup raised in a local run, so the local JSONL is used; "
                "check config.yaml (aws section) and CACHE_TABLE",
            )
        return None
    observe_error(
        "fetch_review",
        "store_unavailable",
        reason=reason or "no table handle",
        note="the URL-review queue lives in the DynamoDB cache table and it could not be "
        "opened, so nothing was read or written (the local JSONL is NOT used in AWS mode). "
        "Check CACHE_TABLE and the task/Lambda role's DynamoDB access, then retry",
    )
    raise ReviewStoreUnavailable(reason or "no cache table in AWS mode")


def _load_events() -> List[Dict[str, Any]]:
    """Load TEXTUAL fetch-provenance events. In AWS mode (a DynamoDB cache table is configured —
    e.g. inside the review Lambda) SCAN the store for ``fetchevent#`` items; otherwise read the
    local JSONL reference surface. Returns [] on any error (fail-safe)."""
    events, _errors = _load_events_counted()
    return events


def load_events() -> tuple[List[Dict[str, Any]], int]:
    """Every stored find event (any review status) and the number of load failures. A caller that
    needs the whole picture must check the failure count: a scan that failed looks like no events.
    """
    return _load_events_counted()


def _load_events_counted() -> tuple[List[Dict[str, Any]], int]:
    """Load events AND the count of load/scan failures (corrupt records/files). Fail-safe.

    The error count lets callers distinguish a GENUINELY empty queue from one that is empty only
    because loads failed — a silent empty queue reads as 'nothing to review' and hides data loss.
    """
    from src.utils import fetch_provenance as fp

    try:
        table = _resolve_table(fp)
    except ReviewStoreUnavailable:
        return [], 1  # alerted in _resolve_table; the queue is unreadable, not empty
    if table is not None:
        return _load_events_dynamo(table, fp)
    return _load_events_local(fp)


def _load_events_dynamo(table: Any, fp: Any) -> tuple[List[Dict[str, Any]], int]:
    """Scan the DynamoDB cache table for fetch-provenance TEXTUAL events (paginated). Fail-safe.
    Returns (events, error_count) — error_count tracks per-item parse failures + a failed scan.
    """
    import json

    from boto3.dynamodb.conditions import Attr

    out: List[Dict[str, Any]] = []
    errors = 0
    try:
        kwargs: Dict[str, Any] = {
            "FilterExpression": Attr("cache_key").begins_with(
                fp._KEY_PREFIX
            ),  # noqa: SLF001
        }
        while True:
            resp = table.scan(**kwargs)
            for item in resp.get("Items", []):
                try:
                    rec = json.loads(item.get("response", "{}"))
                except Exception:  # noqa: BLE001
                    errors += 1
                    continue
                if isinstance(rec, dict) and rec.get("kind") == fp.TEXTUAL:
                    out.append(rec)
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
            kwargs["ExclusiveStartKey"] = lek
    except Exception as e:  # noqa: BLE001
        errors += 1
        observe_error(
            "fetch_review",
            "scan_failed",
            reason=type(e).__name__,
            note="the scan of the fetch-provenance items in the cache table failed, so the "
            "review queue read as incomplete or empty. Check the role's dynamodb:Scan access "
            "and table health, then reload the page",
        )
    return out, errors


def _load_events_local(fp: Any) -> tuple[List[Dict[str, Any]], int]:
    """Load local textual fetch-provenance events (JSONL reference surface). Fail-safe.
    Returns (events, error_count) — error_count tracks per-line parse failures + file read errors.
    """
    import json

    out: List[Dict[str, Any]] = []
    errors = 0
    try:
        d: Path = fp._LOCAL_DIR  # noqa: SLF001 - reuse the configured local dir
        if not d.exists():
            return out, errors
        for jf in d.glob("*.jsonl"):
            try:
                lines = jf.read_text(encoding="utf-8").splitlines()
            except OSError as e:
                errors += 1
                logger.debug("fetch_review read skipped %s: %s", jf.name, e)
                continue
            for line in lines:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    errors += 1
                    continue
                if rec.get("kind") == fp.TEXTUAL:
                    out.append(rec)
    except Exception as e:  # noqa: BLE001
        errors += 1
        logger.debug("fetch_review load skipped: %s", e)
    return out, errors


def list_pending() -> List[Dict[str, Any]]:
    """Textual finds awaiting human review (review_status == pending).

    Fail-closed is preserved (returns [] on total failure), but an EMPTY queue caused by load/scan
    errors no longer masquerades as 'nothing to review': when the result is empty AND errors>0 we
    emit a LOUD, greppable OBSERV fetch_review.load_errors so the data-loss is visible. Fail-safe.
    """
    from src.utils import fetch_provenance as fp

    events, errors = _load_events_counted()
    pending = [e for e in events if e.get("review_status") == fp.PENDING]
    if not pending and errors > 0:
        observe_warn("fetch_review", "load_errors", errors=errors)
    return pending


class AffirmedList(list):
    """The affirmed finds (a plain list for every caller) plus ``load_errors``: how many loads
    failed. A scan that failed looks like nothing affirmed; the count tells them apart.
    """

    load_errors: int = 0


def list_affirmed() -> List[Dict[str, Any]]:
    """Affirmed finds NOT yet submitted to Phase 1 (review_status == affirmed). These accumulate as
    the reviewer approves individual URLs; submit_affirmed_batch() hands them to Phase 1 together.
    The result is an ``AffirmedList``: ``.load_errors`` is the number of load failures, and an
    alert is raised when it is above 0 (the list may then be incomplete)."""
    from src.utils import fetch_provenance as fp

    events, errors = _load_events_counted()
    out = AffirmedList(e for e in events if e.get("review_status") == fp.AFFIRMED)
    out.load_errors = errors
    if errors > 0:
        observe_error(
            "fetch_review",
            "affirmed_load_errors",
            errors=errors,
            found=len(out),
            note="loading the approved finds failed, so the list may be missing approved "
            "items (nothing was dropped from the store). Fix the cache-table access named in "
            "the earlier fetch_review alert, then submit again",
        )
    return out


def _status_not_stored(e: BaseException, status: str) -> None:
    """A reviewer's decision was not stored: counted by error type, with what to do."""
    observe_warn_counted(
        "fetch_review",
        "set_status_failed",
        key=(type(e).__name__,),
        reason=type(e).__name__,
        new_status=status,
        note="a reviewer's decision was not stored, so the find keeps its old status. "
        "Retry it; if it repeats check the cache table access and the local review file",
    )


def _allowed_transitions(fp: Any) -> Dict[str, frozenset]:
    """The review_status moves a reviewer/bridge may make: pending is decided (affirmed or
    rejected), an affirmed find is submitted (or rejected after all), a rejected find may be
    reconsidered, and SUBMITTED is terminal (the page is already in ingestion)."""
    return {
        fp.PENDING: frozenset({fp.AFFIRMED, fp.REJECTED}),
        fp.AFFIRMED: frozenset({fp.SUBMITTED, fp.REJECTED}),
        fp.REJECTED: frozenset({fp.AFFIRMED}),
        fp.SUBMITTED: frozenset(),
    }


def _transition(fp: Any, rec: Dict[str, Any], fetch_event_id: str, status: str) -> str:
    """Check ``rec``'s move to ``status``: "same" (already there: nothing to write, a retry is
    idempotent), "ok", or "illegal" (alerted: the find keeps its status)."""
    old = rec.get("review_status")
    if old == status:
        return "same"
    if status in _allowed_transitions(fp).get(str(old), frozenset()):
        return "ok"
    observe_error(
        "fetch_review",
        "illegal_transition",
        fetch_event_id=str(fetch_event_id)[:40],
        old_status=str(old),
        new_status=status,
        note="the review decision was refused because the find's status cannot move that way "
        "(pending->affirmed/rejected, affirmed->submitted/rejected, rejected->affirmed). "
        "Reload the review page; if the status looks wrong, fix the find's review_status by hand",
    )
    return "illegal"


def _write_lines_atomic(path: Path, lines: List[str]) -> None:
    """Replace ``path`` with ``lines`` crash-atomically (``file_lock.atomic_write_bytes``). That
    helper makes a 0600 temp file, so the old file's mode is kept (0644 when there is none).
    """
    from src.utils.file_lock import atomic_write_bytes

    atomic_write_bytes(
        path, ("\n".join(lines) + "\n").encode("utf-8")
    )  # keeps the file mode


def _set_status_file(fp: Any, jf: Path, fetch_event_id: str, status: str) -> bool:
    """One JSONL file, under its exclusive lock: re-read, check the transition, rewrite
    atomically. True when the find is in this file and now has ``status``."""
    import json

    from src.utils.file_lock import _exclusive

    with _exclusive(jf):
        out: List[str] = []
        found = changed = False
        for line in jf.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("fetch_event_id") == fetch_event_id:
                verdict = _transition(fp, rec, fetch_event_id, status)
                if verdict == "illegal":
                    return False
                found = True
                if verdict == "ok":
                    rec["review_status"] = status
                    changed = True
            out.append(json.dumps(rec))
        if changed:
            _write_lines_atomic(jf, out)
        return found


def _set_status_local(fp: Any, fetch_event_id: str, status: str) -> bool:
    """Local JSONL: rewrite the matching line in place (locked, atomic)."""
    d: Path = fp._LOCAL_DIR  # noqa: SLF001
    if not d.exists():
        return False
    updated = False
    for jf in d.glob("*.jsonl"):
        updated = _set_status_file(fp, jf, fetch_event_id, status) or updated
    return updated


_STATUS_ATTEMPTS = (
    3  # re-reads after a lost race before the decision is reported as not stored
)


def _set_status_dynamo(table: Any, fp: Any, fetch_event_id: str, status: str) -> bool:
    """DynamoDB: ``update_item SET response`` guarded by the response read (a lost race re-reads
    and decides again, never overwrites). Only ``response`` is touched: the item's other
    attributes (ttl) are kept."""
    import json

    key = f"{fp._KEY_PREFIX}{fetch_event_id}"  # noqa: SLF001
    for _ in range(_STATUS_ATTEMPTS):
        item = table.get_item(Key={"cache_key": key}).get("Item")
        if not item:
            return False
        old_raw = item.get("response", "{}")
        rec = json.loads(old_raw)
        verdict = _transition(fp, rec, fetch_event_id, status)
        if verdict != "ok":
            return verdict == "same"
        rec["review_status"] = status
        try:
            table.update_item(
                Key={"cache_key": key},
                UpdateExpression="SET #r = :new",
                ConditionExpression="#r = :old",
                ExpressionAttributeNames={"#r": "response"},
                ExpressionAttributeValues={":new": json.dumps(rec), ":old": old_raw},
            )
            return True
        except Exception as e:  # noqa: BLE001
            if not condition_failed(e):
                raise
    observe_error(
        "fetch_review",
        "status_race_lost",
        fetch_event_id=str(fetch_event_id)[:40],
        new_status=status,
        note="another reviewer changed this find at the same time on every attempt, so the "
        "decision was not stored. Reload the review page and decide again",
    )
    return False


def set_review_status(fetch_event_id: str, status: str) -> bool:
    """Persist a reviewer's decision onto a stored fetch-provenance event, only along an allowed
    transition (see ``_allowed_transitions``; repeating the current status is a no-op True).
    DynamoDB in AWS mode (conditional ``update_item``), else the local JSONL (locked, atomic).
    Fail-safe: False when not stored."""
    from src.utils import fetch_provenance as fp

    try:
        table = _resolve_table(fp)  # env-aware (Lambda CACHE_TABLE) or config-driven
        if table is not None:
            return _set_status_dynamo(table, fp, fetch_event_id, status)
        return _set_status_local(fp, fetch_event_id, status)
    except ReviewStoreUnavailable:
        return False  # alerted in _resolve_table
    except Exception as e:  # noqa: BLE001 - a review action must never crash
        _status_not_stored(e, status)
        return False


def reject_fetch_find(fetch_event: Dict[str, Any]) -> bool:
    """Mark a textual find REJECTED (reviewer declined it as a source). Returns True if persisted."""
    from src.utils import fetch_provenance as fp

    ok = set_review_status(fetch_event.get("fetch_event_id", ""), fp.REJECTED)
    if ok:
        observe(
            "fetch_find",
            "rejected",
            status="ok",
            provider=fetch_event.get("provider"),
            fetch_event_id=fetch_event.get("fetch_event_id"),
        )
    return ok


# Exclusion scopes returned by decide_exclude_scope / exclude_fetch_find.
SCOPE_SITE = (
    "site"  # exclude the ENTIRE domain from search + re-search (registry denylist)
)
SCOPE_URL = (
    "url"  # exclude only THIS url (won't-do / REJECTED), the conservative default
)


def decide_exclude_scope(fetch_event: Dict[str, Any], grok_client: Any = None) -> str:
    """Ask Grok whether the ENTIRE site should be excluded, or only this URL.

    Returns SCOPE_SITE or SCOPE_URL. FAIL-CLOSED to SCOPE_URL (the narrow, reversible choice) when
    there is no grok_client or on any Grok error — we never widen to a whole-site ban without a
    positive, confident signal."""
    if grok_client is None:
        return SCOPE_URL
    url = fetch_event.get("endpoint", "")
    summary = fetch_event.get("result_summary", "")
    try:
        from src.utils.grok_choice import ask_choice, can_reask, evictor

        prompt = (
            "A human reviewer is excluding a search result as not useful for a WWII history "
            "corpus. Should the ENTIRE website (domain) be excluded from all future searches, "
            "or ONLY this single URL?\n"
            "Answer SITE only if the whole domain is categorically low-value or off-topic for "
            "WWII primary/secondary sources (e.g. spam, shopping, unrelated wiki mirrors). "
            "Answer URL if only this particular page is unsuitable but the domain may hold "
            "other useful material.\n"
            f"URL: {url[:300]}\n"
            f"Result summary: {summary[:300]}\n"
            'Return ONLY "SITE" or "URL".'
        )
        system = "You decide the scope of a search-source exclusion."
        choice = ask_choice(
            lambda: grok_client.chat_completion(
                prompt=prompt,
                system_prompt=system,
                temperature=0.0,
                use_cache=True,
                cache_type="exclude_scope",
            ),
            ("SITE", "URL"),
            evictor(grok_client, prompt, system, "exclude_scope", 0.0),
            what="exclude_scope",
            reask=can_reask(grok_client),
        )
        # unusable twice -> the narrow, reversible URL scope (fail closed)
        scope = SCOPE_SITE if choice == "SITE" else SCOPE_URL
        observe(
            "fetch_find",
            "exclude_scope",
            status="ok",
            decided=scope,
            source="grok",
            url=url[:120],
        )
        return scope
    except Exception as e:  # noqa: BLE001 - fail closed to the narrow URL-only scope
        observe(
            "fetch_find",
            "exclude_scope",
            status="warn",
            decided="url",
            source="failclosed",
            reason=str(e)[:80],
        )
        return SCOPE_URL


def exclude_fetch_find(
    fetch_event: Dict[str, Any], grok_client: Any = None
) -> Dict[str, Any]:
    """Reviewer EXCLUDE action. Ask Grok the scope, then persist at that scope:
      * SCOPE_SITE -> url_registry.exclude_domain (the whole domain is skipped on search/re-search,
        cross-run) AND mark this find REJECTED (won't-do).
      * SCOPE_URL  -> reject_fetch_find only (this URL is won't-do; the domain stays searchable).
    Returns {scope, ok, host}. Fail-safe: never raises."""
    scope = decide_exclude_scope(fetch_event, grok_client)
    host = ""
    ok = True
    if scope == SCOPE_SITE:
        try:
            from src.utils.url_registry import _host_of, exclude_domain

            url = fetch_event.get("endpoint", "")
            host = _host_of(url)
            ok = exclude_domain(
                url,
                reason="reviewer excluded whole site (Grok scope=SITE)",
                source=f"urlreview:{fetch_event.get('provider', '')}",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("exclude_fetch_find site persist failed: %s", e)
            ok = False
    # In BOTH scopes, this specific find is done (won't resurface for review).
    rejected = reject_fetch_find(fetch_event)
    observe(
        "fetch_find",
        "excluded",
        status="ok",
        scope_=scope,
        host=host,
        provider=fetch_event.get("provider"),
        fetch_event_id=fetch_event.get("fetch_event_id"),
        ok=(ok and rejected),
    )
    return {"scope": scope, "ok": bool(ok and rejected), "host": host}


def find_source_id(fetch_event_id: str) -> str:
    """The Phase 0 source id (and slug) an affirmed find is submitted under: ``fetchfind-<id>``."""
    return f"fetchfind-{fetch_event_id}"


def affirm_fetch_find(fetch_event: Dict[str, Any]) -> Optional[str]:
    """Record a reviewer's AFFIRM on a textual find. Returns the source id it will be submitted
    under (``find_source_id``), or None when the decision could not be stored (the find stays
    pending, so the reviewer is told and may retry).

    No content is read here: ``submit_affirmed_batch`` later submits the page kept when the find
    was judged (``find_pages``, checked against its checksum), so nothing on the queue item -
    no path, no URL - chooses what is ingested. Fail-safe.
    """
    from src.utils import fetch_provenance as _fp
    from src.utils.find_queue import clean_for_log

    fid = fetch_event.get("fetch_event_id") or ""
    if fid and set_review_status(fid, _fp.AFFIRMED):
        observe(
            "fetch_find",
            "affirmed",
            status="ok",
            provider=clean_for_log(fetch_event.get("provider"), 40),
            fetch_event_id=clean_for_log(fid, 40),
            source_id=find_source_id(fid),
            note="submitted to Phase 0 by the next affirmed batch",
        )
        return find_source_id(fid)
    observe_warn(
        "fetch_find",
        "affirm_not_stored",
        fetch_event_id=clean_for_log(fid, 40),
        note="the reviewer's affirm could not be stored, so the find is still pending and will "
        "not be submitted. Retry it in the URL-review UI; if it fails again check the cache "
        "table (DynamoDB) access of the URL-review Lambda and its logs",
    )
    return None


def _safe_token(value: str, fallback: str) -> str:
    """Reduce a string to a safe path/key token ([A-Za-z0-9._-]+); fallback if nothing survives."""
    import re

    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (value or "").strip()).strip("-.")
    return cleaned[:80] or fallback


def _find_title(fetch_event: Dict[str, Any]) -> str:
    """A safe TITLE segment for the content key, derived from the find's URL host + id."""
    from urllib.parse import urlparse

    host = (urlparse(fetch_event.get("endpoint", "")).hostname or "source").lower()
    fid = fetch_event.get("fetch_event_id", "") or "find"
    return _safe_token(f"{host}-{fid}", "fetchfind")


class NoKeptPage(Exception):
    """An approved find has no kept page, so there is nothing to ingest."""


def _find_content_bytes(fetch_event: Dict[str, Any]) -> bytes:
    """The bytes to submit for a find: the page it was judged on (kept by ``find_pages``, checked
    against its checksum). Raises ``find_pages.PageUnusable`` when the find names a kept page that
    is missing or altered, and ``NoKeptPage`` when it has none: a find with no page is NOT
    submitted (an HTML stub of its URL/summary would send Phase 0-3 through paid work on no
    content, with nothing to cite)."""
    from src.utils import find_pages

    page = find_pages.load(fetch_event.get("request_params") or {})
    if page is not None:
        return page

    # No local file is read here: no writer puts a quarantine path on a fetch event, and a path
    # taken from a queue item would let a tampered item publish any file the Lambda can read.
    raise NoKeptPage(str(fetch_event.get("fetch_event_id", "")))


def _s3_client_and_bucket():
    """(boto3 s3 client, bucket) from S3_BUCKET env, or (None, '') if unavailable. Fail-safe."""
    try:
        return s3_and_bucket()
    except Exception as e:  # noqa: BLE001
        logger.debug("submit_affirmed_batch s3 client unavailable: %s", e)
        return None, ""


_CONTENT_HASH_PREFIX = "contenthash#"


CLAIM_WON, CLAIM_DUPLICATE, CLAIM_ERROR = "won", "duplicate", "error"


def _register_content_hash_if_new(digest: str, source_id: str) -> bool:
    """True unless the content is a known duplicate (see ``_claim_content_hash``)."""
    return _claim_content_hash(digest, source_id) != CLAIM_DUPLICATE


def _claim_content_hash(digest: str, source_id: str) -> str:
    """GLOBAL exact-content dedup: atomically claim ``contenthash#<sha>`` across ALL sources,
    regardless of domain/title. Returns:

    * CLAIM_WON - new content, this attempt holds the claim (it releases it if the content is
      not stored: ``claimed_content`` / ``release_content_hash``);
    * CLAIM_DUPLICATE - the identical bytes were already claimed: skip the ingestion;
    * CLAIM_ERROR - no table (local/test) or a DynamoDB error: fail-OPEN, proceed, but nothing
      was claimed, so nothing may be released.

    A conditional put, so two concurrent batches cannot both win the same hash.
    """
    from src.utils import fetch_provenance as fp

    try:
        table = _resolve_table(fp)
    except ReviewStoreUnavailable:
        return CLAIM_ERROR  # alerted there: proceed unclaimed (nothing to release)
    if table is None:
        return CLAIM_ERROR  # no registry: proceed, nothing claimed (nothing to release)
    try:
        import json
        import time

        table.put_item(
            Item={
                "cache_key": f"{_CONTENT_HASH_PREFIX}{digest}",
                "response": json.dumps(
                    {"source_id": source_id, "registered_at": int(time.time())}
                ),
                # who holds the claim: only that writer may release it (release_content_hash)
                "source_id": source_id,
            },
            ConditionExpression="attribute_not_exists(cache_key)",
        )
        return CLAIM_WON
    except Exception as e:  # noqa: BLE001
        # Duplicate iff the conditional put failed because the item already exists (exact error
        # code or exception class; the message is never searched)
        if condition_failed(e):
            return CLAIM_DUPLICATE  # identical content already registered
        # Transient/other error: fail-open (proceed) so dedup never blocks a real submit - but
        # nothing was claimed, so a failed write must not release (it could be a valid claim
        # an earlier run holds)
        observe_warn_counted(
            "content_hash",
            "claim_failed",
            key=(type(e).__name__,),
            error=type(e).__name__,
            note="dedup skipped, the content may be ingested twice; check DynamoDB access to "
            "the cache table",
        )
        return CLAIM_ERROR


def release_content_hash(digest: str, source_id: str) -> None:
    """Give a content-hash claim back because the content was NOT stored (task 1.6): otherwise
    every later run skips the content as a duplicate of something that never landed. Only the
    claim's own writer releases it (conditional on ``source_id``). Never raises; a failure is
    alerted, since the content would be skipped for good."""
    from src.utils import fetch_provenance as fp

    try:
        table = _resolve_table(fp)
    except ReviewStoreUnavailable:
        return  # alerted there
    if table is None:
        return
    try:
        table.delete_item(
            Key={"cache_key": f"{_CONTENT_HASH_PREFIX}{digest}"},
            ConditionExpression="source_id = :s",
            ExpressionAttributeValues={":s": source_id},
        )
        observe(
            "content_hash",
            "released",
            status="ok",
            source=source_id,
            digest=digest[:20],
            note="not stored, so the next run may submit it again",
        )
    except Exception as e:  # noqa: BLE001
        if condition_failed(e):
            return  # someone else's claim (or already gone): nothing of ours to release
        from src.utils.observe import observe_error

        observe_error(
            "content_hash",
            "release_failed",
            note=(
                "Content that was NOT stored still holds its dedup claim, so later runs skip it "
                "as a duplicate. Delete the api-cache item named here, then re-run the step"
            ),
            cache_key=f"{_CONTENT_HASH_PREFIX}{digest}"[:120],
            source=source_id,
            error=type(e).__name__,
        )


@contextlib.contextmanager
def claimed_content(digest: str, source_id: str) -> Iterator[bool]:
    """Claim ``digest`` for the block (True = new content, go ahead and store it; False = a
    duplicate). If the block raises, the claim is released so the content is not lost to a
    failed write (task 1.6); a block that fails without raising calls release_content_hash.
    """
    state = _claim_content_hash(digest, source_id)
    try:
        yield state != CLAIM_DUPLICATE
    except BaseException:
        if state == CLAIM_WON:  # only a claim this attempt took is given back
            release_content_hash(digest, source_id)
        raise


def _read_status(fetch_event_id: str) -> Optional[str]:
    """The find's CURRENT review_status (one DynamoDB get / a local scan), or None when it cannot
    be read (alerted by the callers' paths; never treated as an answer)."""
    import json

    from src.utils import fetch_provenance as fp

    try:
        table = _resolve_table(fp)
        if table is None:
            events, _ = _load_events_local(fp)
            for e in events:
                if e.get("fetch_event_id") == fetch_event_id:
                    return e.get("review_status")
            return None
        item = table.get_item(
            Key={"cache_key": f"{fp._KEY_PREFIX}{fetch_event_id}"}  # noqa: SLF001
        ).get("Item")
        return json.loads(item["response"]).get("review_status") if item else None
    except Exception:  # noqa: BLE001 - unreadable = unknown, the find is deferred
        return None


def _still_affirmed(fid: str, fp: Any, result: Dict[str, Any]) -> bool:
    """Re-read the status right before the upload: a find a reviewer rejected since the batch was
    listed is skipped (counted ``withdrawn``), an unreadable one is deferred to the next batch.
    """
    from src.utils.url_hygiene import scrub

    cur = _read_status(fid)
    if cur == fp.AFFIRMED:
        return True
    if cur is None:
        observe_warn_counted(
            "fetch_review",
            "status_unreadable",
            key=("pre_upload",),
            fetch_event_id=scrub(str(fid))[:40],
            note="the find's status could not be re-read before upload, so it was not "
            "uploaded (it stays approved and is tried next batch); check cache-table access",
        )
        result["skipped"] += 1
    else:
        observe(
            "fetch_find",
            "batch_submit.withdrawn",
            status="ok",
            fetch_event_id=fid,
            review_status=str(cur),
            note="no longer approved since the batch was listed; not uploaded",
        )
        result["withdrawn"] = result.get("withdrawn", 0) + 1
    return False


def _alert_rejected_after_upload(
    fid: str, key: str, fp: Any, result: Dict[str, Any]
) -> bool:
    """The SUBMITTED move failed: if the find was rejected after the upload, alert ONCE with the
    uploaded key (the operator removes it). It is already REJECTED, so no later batch lists it.
    """
    from src.utils.url_hygiene import scrub

    if _read_status(fid) != fp.REJECTED:
        return False
    observe_error(
        "fetch_review",
        "rejected_after_upload",
        fetch_event_id=scrub(str(fid))[:40],
        key=key,
        note=f"a reviewer rejected this find while it was being uploaded; the page is already "
        f"at {key} in the data bucket. Delete that object (or let it ingest and reject the "
        "source) - the find will not be listed again",
    )
    result["withdrawn"] = result.get("withdrawn", 0) + 1
    return True


def _submit_one_find(
    find: Dict[str, Any], client: Any, bucket: str, result: Dict[str, Any]
) -> None:
    """Submit one affirmed find (mutates ``result``). GLOBAL content-hash dedup first: identical
    bytes already submitted under ANY domain/title are skipped (counted ``deduped``) and the find is
    marked SUBMITTED (terminal). New content is uploaded to the contentrepository/ front door and
    marked SUBMITTED. Fail-safe: one bad find never sinks the batch."""
    from src.utils import fetch_provenance as fp
    from src.utils import find_pages
    from src.utils.url_hygiene import scrub

    fid = find.get("fetch_event_id", "")
    source_id = find_source_id(fid)
    if find.get("provider") == "download-approval":
        _submit_download(find, client, bucket, result)
        return
    try:
        if not _still_affirmed(fid, fp, result):
            return
        body = _find_content_bytes(find)
        digest = sha256_tagged(body)
        # (a) GLOBAL exact-content dedup across all sources/domains/titles; a failed upload
        # gives the claim back (task 1.6), so the find is not skipped as a duplicate later
        with claimed_content(digest, source_id) as new:
            if not new:
                observe(
                    "fetch_find",
                    "batch_submit.deduped",
                    status="ok",
                    fetch_event_id=fid,
                    digest=digest[:20],
                    note="identical content already submitted; skipping re-ingestion",
                )
                set_review_status(
                    fid, fp.SUBMITTED
                )  # terminal: a known duplicate, done
                result["deduped"] += 1
                return
            key = f"contentrepository/_system/{_find_title(find)}/{_safe_token(source_id, 'fetchfind')}.html"
            client.put_object(
                Bucket=bucket,
                Key=key,
                Body=body,
                ContentType="text/html; charset=utf-8",
            )
        # Only count a submission once the SUBMITTED transition is CONFIRMED; otherwise the content
        # is uploaded but the find stays AFFIRMED (deterministic key -> safe re-click overwrite;
        # launch is idle-gated + title-deduped downstream, so a redundant attempt is harmless).
        if set_review_status(fid, fp.SUBMITTED):
            result["submitted"] += 1
            result["source_ids"].append(source_id)
        elif not _alert_rejected_after_upload(fid, key, fp, result):
            observe_warn_counted(
                "fetch_review",
                "submitted_unconfirmed",
                key=("status",),
                fetch_event_id=scrub(str(fid))[:40],
                note="uploaded but the SUBMITTED status was not confirmed (it stays approved "
                "for the next batch); check cache-table write access",
            )
            result["skipped"] += 1
    except NoKeptPage:
        observe_warn_counted(
            "fetch_review",
            "no_kept_page",
            key=(find.get("provider", ""),),
            fetch_event_id=scrub(str(fid))[:40],
            provider=scrub(str(find.get("provider", "")))[:40],
            note="an approved find has no kept page, so it is NOT submitted (it stays "
            "approved). Upload the page to contentrepository/ by hand, then reject the find",
        )
        result["skipped"] += 1
    except find_pages.PageUnusable as e:
        observe_error(  # per find; rate-limited per scope.event
            "fetch_review",
            "page_unusable",
            fetch_event_id=scrub(str(fid))[:40],
            reason=e,
            note="the page this find was approved on is missing or altered in find-pages/, so "
            "it is not submitted (it stays approved and is tried again next batch). Check the "
            "data bucket's find-pages/ objects; if the page is lost, reject the find",
        )
        result["skipped"] += 1
    except Exception as e:  # noqa: BLE001 - one bad find must not sink the batch
        observe_warn_counted(
            "fetch_review",
            "submit_failed",
            key=(type(e).__name__,),
            fetch_event_id=scrub(str(fid))[:40],
            error=type(e).__name__,
            note="an approved find failed to submit (it stays approved and is tried next "
            "batch); check S3 access to the data bucket and the cache table",
        )
        result["skipped"] += 1


def _submit_download(
    find: Dict[str, Any], client: Any, bucket: str, result: Dict[str, Any]
) -> None:
    """D37-4: an approved large download: its kept original goes to the intake (both keys checked
    against their only shapes: the item is data read back from the store)."""
    from src.enrichment import exact_download
    from src.utils import fetch_provenance as fp

    fid = find.get("fetch_event_id", "")
    p = find.get("request_params") or {}
    try:
        exact_download.submit(
            client,
            bucket,
            str(p.get("kept_path") or ""),
            str(p.get("intake_path") or ""),
            str(p.get("origin_entity_id") or "-"),  # "-": never matches a kept path
        )
    except Exception as e:  # noqa: BLE001 - one bad item must not sink the batch
        observe_error(  # per find; rate-limited per scope.event
            "fetch_review",
            "download_submit_failed",
            fetch_event_id=str(fid)[:40],
            err=type(e).__name__,
            note="the approved download was not submitted (it stays approved and is tried "
            "again next batch); check its kept_path under source/exact/ in the data bucket",
        )
        result["skipped"] += 1
        return
    if set_review_status(fid, fp.SUBMITTED):
        result["submitted"] += 1
        result["source_ids"].append(str(p.get("intake_path")))
    else:
        result["skipped"] += 1


def _alert_submit_not_attempted(load_errors: int) -> None:
    """Nothing is submitted because the approved finds could not be read (not an empty queue)."""
    observe_error(
        "fetch_review",
        "submit_not_attempted",
        errors=load_errors,
        note="nothing was submitted because the approved finds could not be read (this is "
        "not an empty queue). Fix the cache-table access in the earlier fetch_review "
        "alert and press submit again",
    )


def submit_affirmed_batch() -> Dict[str, Any]:
    """BATCH-submit all AFFIRMED-not-yet-submitted finds to Phase 1 in ONE shot.

    Uploads each find's content to ``contentrepository/_system/<title>/fetchfind-<id>.html`` in the
    data bucket. The S3 uploads fan out to the ONE ``content-uploaded`` front door
    (_handle_content_topic), which queues them together and launches Phase 1 ONCE — so the pipeline
    infrastructure spins up a single time for the whole approved batch, not per URL. Each submitted
    find is marked SUBMITTED so it is never re-submitted. Fail-safe: returns a summary, never raises.

    Returns ``{"submitted": N, "source_ids": [...], "skipped": M}``.
    """

    from src.utils import fetch_provenance as fp

    # a find that becomes a record (a map, D17) is not a document: map_finds imports it
    listed = list_affirmed()
    load_errors = int(getattr(listed, "load_errors", 0) or 0)
    affirmed = [f for f in listed if f.get("provider") not in fp.RECORD_FINDS]
    result: Dict[str, Any] = {
        "submitted": 0,
        "source_ids": [],
        "skipped": 0,
        "deduped": 0,
    }
    if load_errors:
        result["load_errors"] = (
            load_errors  # the caller must not read this as "all done"
        )
        if not affirmed:
            _alert_submit_not_attempted(load_errors)
            return result
    if not affirmed:
        observe(
            "fetch_find",
            "batch_submit",
            status="ok",
            affirmed="0",
            note="nothing to submit",
        )
        return result

    client, bucket = _s3_client_and_bucket()
    if client is None:
        observe_error(
            "fetch_review",
            "submit_no_bucket",
            affirmed=len(affirmed),
            note="no data bucket is configured, so nothing was submitted (finds stay approved). "
            "Set S3_BUCKET and press submit again",
        )
        result["skipped"] = len(affirmed)
        return result

    for find in affirmed:
        _submit_one_find(find, client, bucket, result)

    observe(
        "fetch_find",
        "batch_submit.summary",
        status="ok",
        affirmed=len(affirmed),
        submitted=result["submitted"],
        deduped=result["deduped"],
        skipped=result["skipped"],
        bucket=bucket,
        front_door="content-uploaded",
        launches="1",
    )
    if result["skipped"]:
        observe_anomaly(
            "fetch_find.batch_submit",
            "submit_failed",
            failed=result["skipped"],
            of=len(affirmed),
            note="affirmed find(s) failed to submit (see the prior warnings); they remain "
            "AFFIRMED and go in the next batch. Fix the cause named in those warnings",
        )
    return result

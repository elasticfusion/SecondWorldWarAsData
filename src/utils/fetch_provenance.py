"""Universal fetch-provenance primitive — every external fetch becomes a traceable event.

Principle (owner): "I queried source X at time T with params P and got result R (status S,
outcome O)." If an API misbehaves you can walk backwards from the stored record. A positive
*textual* find is additionally enqueued for human review and, on affirm, flows through the SAME
path into ingestion/extraction like an uploaded book (handled by callers; this module records).

Design: docs/archive/2026-11-16/FETCH_PROVENANCE_DESIGN.md. This is operational TELEMETRY, not a
schema-governed corpus entity (no _schema_version / fingerprint). Storage reuses the existing
``dev-wwii-api-cache`` DynamoDB table (key ``fetchevent#{id}``) in AWS mode, and an append-only
JSONL at ``output/_fetch_events/<provider>.jsonl`` locally. Recording is ALWAYS fail-safe: a
recording error never blocks or fails the underlying fetch.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests

from src.utils.clock import utc_now_iso
from src.utils.hashing import sha256_hex
from src.utils.ids import new_ulid
from src.utils.record_lock import condition_failed

logger = logging.getLogger(__name__)

# outcome enum
HIT = "hit"
MISS = "miss"
ERROR = "error"
BLOCKED = "blocked"

# kind enum
STRUCTURED = "structured"  # geocode / weather — provenance only
TEXTUAL = "textual"  # a find (review-eligible) or a lookup (provenance only)

# review_status enum (textual only)
PENDING = "pending"
AFFIRMED = "affirmed"
REJECTED = "rejected"
SUBMITTED = "submitted"  # affirmed AND handed to Phase-1 as part of a batch (terminal)

# ENQUEUE POLICY (owner 2026-11-17): a SEARCH CALL is never a review item. Only a FIND is: a URL a
# step found and Grok judged relevant, queued through ``src/utils/find_queue.enqueue_find`` (one
# helper for every finder), carrying its origin. ``recorded_fetch`` records search requests as
# provenance only (nara / archive.org / gutendex queries used to queue one item per successful query,
# with no BibliographyID and no verdict).
#
# FIND_PROVIDERS: the providers that ``enqueue_find`` may queue under (one per finder, so a reviewer
# sees where a find came from). "link-asset" is a link cited in a parsed document (M4).
FIND_PROVIDERS = frozenset(
    {
        "link-asset",  # a link cited in a parsed document
        "openserp-find",  # a page OpenSERP found for an entity
        "archive-org-find",  # an Archive.org item for a bibliography record
        "gutenberg-find",  # a Project Gutenberg text for a bibliography record
        "nara-find",  # a National Archives record for a bibliography record
        "llm-find",  # a URL Grok suggested, content-verified
        "map-find",  # a map URL
        # D37-4: an exact match's download too large to ingest unasked: approving submits the kept
        # original (src/enrichment/exact_download), never a page
        "download-approval",
    }
)
# an approved find of these providers becomes a RECORD (a map record, D17: map_finds), not a document:
# it is never submitted to Phase 0 as content (fetch_review.submit_affirmed_batch)
RECORD_FINDS = frozenset({"map-find"})
# finds that are not a page to re-check (find_recheck): a kept download to approve (D37-4)
NOT_PAGES = RECORD_FINDS | frozenset({"download-approval"})
# "wayback" is NOT here: the availability lookup is a fetch fallback for a URL some step already
# found (that find is what a human reviews); the snapshot it returns is recorded as provenance only.
_ENQUEUE_PROVIDERS = FIND_PROVIDERS


def _initial_review_status(provider: str, kind: str, outcome: str) -> Optional[str]:
    """A fetch is enqueued for human review only when it is a TEXTUAL hit from an enqueue-eligible
    primary-source provider; everything else records provenance with no review (review_status=None).
    """
    if kind == TEXTUAL and outcome == HIT and provider in _ENQUEUE_PROVIDERS:
        return PENDING
    return None


_KEY_PREFIX = "fetchevent#"
_LOCAL_DIR = Path("output/_fetch_events")


def _url_key(endpoint: str) -> Optional[str]:
    """sha256 link back to a url_registry entry (clean URL) when this is a URL fetch."""
    try:
        from src.utils.url_hygiene import clean_url

        clean = clean_url(endpoint)
        if not clean:
            return None
        return sha256_hex(clean)
    except Exception:  # noqa: BLE001 - best-effort linkage only
        return None


def _redact(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Shallow-redact obvious secrets from request params before recording."""
    if not isinstance(params, dict):
        return {}
    out = {}
    for k, v in params.items():
        if any(
            s in str(k).lower() for s in ("token", "key", "secret", "password", "auth")
        ):
            out[k] = "<redacted>"
        else:
            out[k] = v
    return out


def _table():
    """The cache table in AWS mode (``aws_clients.cache_table_or_none``), or None (local/test)."""
    try:
        from src.utils.aws_clients import cache_table_or_none

        return cache_table_or_none()
    except Exception as e:  # noqa: BLE001
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "fetch_provenance",
            "table_unavailable",
            key=(type(e).__name__,),
            reason=type(e).__name__,
            note="check CACHE_TABLE / IAM; fetched content has no provenance row",
        )
        return None


def _persist(record: Dict[str, Any], once: bool = False) -> bool:
    """Write the fetch-provenance record. Fail-safe: never raise. DynamoDB in AWS mode,
    append-only JSONL locally. ``once``: not written if a record with this id exists (a review
    item queued by an earlier run keeps its review status). Returns whether it was written.
    """
    try:
        table = _table()
        if table is not None:
            kwargs: Dict[str, Any] = (
                {"ConditionExpression": "attribute_not_exists(cache_key)"}
                if once
                else {}
            )
            table.put_item(
                Item={
                    "cache_key": f"{_KEY_PREFIX}{record['fetch_event_id']}",
                    "response": json.dumps(record),
                },
                **kwargs,
            )
            return True
        # Local/test: append to output/_fetch_events/<provider>.jsonl
        provider = str(record.get("provider") or "unknown").replace("/", "_")
        _LOCAL_DIR.mkdir(parents=True, exist_ok=True)
        path = _LOCAL_DIR / f"{provider}.jsonl"
        from src.utils.file_lock import _exclusive

        # the SAME lock fetch_review.set_review_status rewrites this file under: an append
        # between its read and os.replace would land on the old inode and be lost
        with _exclusive(path):
            if once and record["fetch_event_id"] in _local_ids(path):
                return False
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
            _local_ids(path).add(record["fetch_event_id"])
        return True
    except Exception as e:  # noqa: BLE001 - recording must never block a fetch
        if condition_failed(e):
            return False  # recorded by an earlier run
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "fetch_provenance",
            "write_failed",
            key=(str(record.get("provider"))[:40], bool(once)),
            provider=str(record.get("provider"))[:40],
            reason=type(e).__name__,
            note=(
                "the review item was not stored; the next run queues it again. "
                if once
                else "this fetch has no provenance row. "
            )
            + "check CACHE_TABLE / IAM (task role DynamoDB access to the api-cache table)",
        )
        return False


_LOCAL_SEEN: Dict[str, set] = {}


RECORDED, NOT_RECORDED, UNKNOWN = "recorded", "not_recorded", "unknown"


def event_state(provider: str, once_key: tuple) -> str:
    """``RECORDED`` / ``NOT_RECORDED`` / ``UNKNOWN`` for the event with this (provider, once_key)
    identity (any review status). ``UNKNOWN`` when the store could not be read: it is not an answer,
    so a caller that would otherwise spend (a Grok check) skips and retries later, and one that is
    about to write relies on the once-write guard."""
    try:
        from src.utils.deterministic_ids import fetch_event_id as _fixed_id

        event_id = _fixed_id(provider, *once_key)
        table = _table()
        if table is not None:
            got = table.get_item(Key={"cache_key": f"{_KEY_PREFIX}{event_id}"})
            return RECORDED if got.get("Item") else NOT_RECORDED
        path = _LOCAL_DIR / f"{provider.replace('/', '_')}.jsonl"
        return RECORDED if event_id in _local_ids(path) else NOT_RECORDED
    except Exception as e:  # noqa: BLE001
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "fetch_provenance",
            "event_state_unknown",
            key=(provider[:40], type(e).__name__),
            provider=provider[:40],
            reason=type(e).__name__,
            note="could not tell whether a find is already queued; its check is skipped and "
            "retried next run. Check CACHE_TABLE / IAM (DynamoDB GetItem on the api-cache table)",
        )
        return UNKNOWN


def event_recorded(provider: str, once_key: tuple) -> bool:
    """Whether the event is known to be stored. False for both ``NOT_RECORDED`` and ``UNKNOWN``:
    use ``event_state`` where the difference matters (a caller about to pay)."""
    return event_state(provider, once_key) == RECORDED


def _local_ids(path: Path) -> set:
    """The event ids already in a local JSONL file (read once per process, then kept)."""
    key = str(path)
    if key not in _LOCAL_SEEN:
        seen: set = set()
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    seen.add(json.loads(line).get("fetch_event_id"))
                except (ValueError, AttributeError):
                    continue
        _LOCAL_SEEN[key] = seen
    return _LOCAL_SEEN[key]


def record_fetch_event(
    *,
    provider: str,
    endpoint: str,
    kind: str,
    http_method: str = "GET",
    request_params: Optional[Dict[str, Any]] = None,
    http_status: Optional[int] = None,
    outcome: str = HIT,
    result_summary: Optional[str] = None,
    latency_ms: Optional[int] = None,
    error: Optional[str] = None,
    queried_at: Optional[str] = None,
    once_key: Optional[tuple] = None,
) -> str:
    """Record a single fetch-provenance event (for callers that already hold a response, e.g.
    wayback's courtesy wrapper). Returns the fetch_event_id. Fail-safe. ``once_key``: the
    event's identity - its id is derived from it and it is recorded once ever; a repeat
    returns '' (task 1.2f: a re-run must not queue a second review item)."""
    from src.utils.deterministic_ids import fetch_event_id as _fixed_id

    fetch_event_id = _fixed_id(provider, *once_key) if once_key else new_ulid()
    record: Dict[str, Any] = {
        "fetch_event_id": fetch_event_id,
        "provider": provider,
        "endpoint": endpoint,
        "request_params": _redact(request_params),
        "http_method": http_method,
        "queried_at": queried_at or utc_now_iso(),
        "http_status": http_status,
        "outcome": outcome,
        "result_summary": result_summary,
        "latency_ms": latency_ms,
        "error": error,
        "url_key": _url_key(endpoint),
        "kind": kind,
        "review_status": _initial_review_status(provider, kind, outcome),
    }
    written = _persist(record, once=bool(once_key))
    return fetch_event_id if written or not once_key else ""


_INTERNAL_NETS = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "127.0.0.0/8",
    "::1/128",
    "fc00::/7",
)
_NEVER_NETS = (
    "169.254.0.0/16",
    "fe80::/10",
    "fd00:ec2::/32",
)  # link-local, cloud metadata


def _endpoint_host(endpoint: str) -> str:
    """The http(s) endpoint's host, or "" (another scheme, or not a URL)."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(endpoint)
        host = (parts.hostname or "").lower()
    except ValueError:
        return ""
    return host if parts.scheme in ("http", "https") else ""


def _in(ip: Any, nets: Tuple[str, ...]) -> bool:
    import ipaddress

    return any(
        ip in ipaddress.ip_network(n) for n in nets if (":" in n) == (ip.version == 6)
    )


def internal_endpoint_ok(endpoint: str) -> bool:
    """An http(s) endpoint of our own service: ``localhost`` or a loopback / RFC 1918 / ULA IP
    literal (never link-local or the cloud metadata addresses, IPv4-mapped forms included), or a
    public host that passes ``clean_url``."""
    import ipaddress

    from src.utils.url_hygiene import clean_url

    host = _endpoint_host(endpoint)
    if host in ("", "localhost"):
        return bool(host)
    try:
        ip: Any = ipaddress.ip_address(host)
    except ValueError:
        return clean_url(endpoint) is not None  # a DNS name: the ordinary gate
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not _in(ip, _NEVER_NETS) and _in(ip, _INTERNAL_NETS)


def recorded_fetch(
    provider: str,
    endpoint: str,
    *,
    kind: str,
    method: str = "GET",
    params: Optional[Dict[str, Any]] = None,
    session: Optional[requests.Session] = None,
    result_summary_fn=None,
    internal: bool = False,
    allow_redirects: bool = True,
    **kwargs: Any,
) -> requests.Response:
    """Perform an external fetch through the single choke point, recording a fetch-provenance
    event (queried_at, status, outcome, latency, result summary). Reuses the pooled
    ``http_pool.get_session()`` unless a session is supplied.

    ``result_summary_fn(resp) -> str`` optionally derives a compact result summary (NOT the full
    payload). Fail-safe: a recording error is swallowed; the HTTP response (or the raised transport
    error) is the caller's to handle — on a transport exception we record outcome=error and
    re-raise so callers keep their existing error handling.

    Return contract: ALWAYS returns a ``requests.Response`` or RAISES (never None). An unsafe
    endpoint host raises ``ValueError``; a transport error is recorded then re-raised. Callers can
    therefore use the result without a None-check (the annotation was formerly ``Optional`` which
    produced spurious mypy union-attr noise across enrichers).

    ``internal``: the endpoint is our own service on a private or loopback address (OpenSERP: a
    sidecar at localhost:7001, or the OpenSERP task's private IP), taken from the task's config or
    environment, never from fetched content. Such a host passes the gate; the cloud metadata and
    every other link-local address never do (``internal_endpoint_ok``).

    ``allow_redirects=False``: a 3xx is returned, never followed. A call that carries a credential
    in a header (the NOAA token) must use it: ``requests`` strips only ``Authorization`` when a
    redirect leaves the host, so a custom token header would follow the redirect.
    """
    if session is None:
        from src.utils.http_pool import get_session

        session = get_session()

    # Defense-in-depth: recorded_fetch is for trusted FIXED first-party hosts, but validate the
    # endpoint host anyway (reject loopback/private/link-local/metadata/bad-scheme) so a future
    # caller passing a source/LLM-derived host can't turn this into an SSRF. clean_url is used only
    # as a GATE (its normalized form is discarded — the real request keeps its query params).
    from src.utils.url_hygiene import clean_url

    safe = (
        internal_endpoint_ok(endpoint) if internal else clean_url(endpoint) is not None
    )
    if not safe:
        record_fetch_event(
            provider=provider,
            endpoint=endpoint,
            kind=kind,
            http_method=method,
            request_params=params,
            http_status=None,
            outcome=ERROR,
            latency_ms=0,
            error="blocked_unsafe_host",
        )
        raise ValueError(f"recorded_fetch refused unsafe endpoint host: {endpoint}")

    if (
        internal or not allow_redirects
    ):  # our own service never redirects: a redirect must not leave the gate behind
        kwargs["allow_redirects"] = False
    start = time.monotonic()
    try:
        resp = session.request(method, endpoint, params=params, **kwargs)
    except (
        Exception
    ) as exc:  # noqa: BLE001 - record then re-raise (preserve caller handling)
        record_fetch_event(
            provider=provider,
            endpoint=endpoint,
            kind=kind,
            http_method=method,
            request_params=params,
            http_status=None,
            outcome=ERROR,
            latency_ms=int((time.monotonic() - start) * 1000),
            error=f"{type(exc).__name__}: {exc}",
        )
        raise

    status = getattr(resp, "status_code", None)
    record_fetch_event(
        provider=provider,
        endpoint=endpoint,
        kind=kind,
        http_method=method,
        request_params=params,
        http_status=status,
        outcome=HIT if (status is not None and 200 <= status < 300) else MISS,
        result_summary=_summary_of(result_summary_fn, resp),
        latency_ms=int((time.monotonic() - start) * 1000),
    )
    return resp


def _summary_of(fn: Any, resp: Any) -> Optional[str]:
    """The best-effort result summary (None when there is no ``fn`` or it fails)."""
    if fn is None:
        return None
    try:
        return fn(resp)
    except Exception:  # noqa: BLE001 - summary is best-effort
        return None


#: Largest provider JSON body read (a daily weather answer is a few KB).
MAX_JSON_BYTES = 2 * 1024 * 1024


def _declared_too_large(resp: Any, max_bytes: int) -> bool:
    """True when ``resp`` declares a Content-Length over ``max_bytes`` (an absent or unparsable
    header declares nothing: the read is capped anyway)."""
    declared = (getattr(resp, "headers", None) or {}).get("Content-Length")
    try:
        return declared is not None and int(declared) > max_bytes
    except (TypeError, ValueError):
        return False


def capped_json(resp: Any, max_bytes: int = MAX_JSON_BYTES) -> Any:
    """The JSON body of ``resp``, refusing one larger than ``max_bytes`` (declared by
    Content-Length, or counted while reading via ``url_hygiene.stream_capped``, which also bounds
    the read time: call ``recorded_fetch(..., stream=True)`` so an oversized body is never loaded).
    Raises ``ValueError`` (too large / too slow / not JSON): callers treat it as an outage, never
    as an answer. The response is always closed. A response object with no ``iter_content`` (a
    test double) is read with ``.json()``."""
    import json

    from src.utils.url_hygiene import stream_capped

    try:
        if _declared_too_large(resp, max_bytes):
            raise ValueError("response_too_large: Content-Length over the cap")
        if not callable(getattr(resp, "iter_content", None)):
            return resp.json()
        body, why = stream_capped(resp, max_bytes)
        if why != "ok":
            raise ValueError(f"response_unreadable: {why} (cap {max_bytes} bytes)")
        try:
            return json.loads(body)
        except (
            RecursionError
        ) as e:  # nesting deeper than the parser allows: not an answer
            raise ValueError("response_unreadable: JSON nested too deeply") from e
    finally:
        close_response(resp)


def close_response(resp: Any) -> None:
    """Release a streamed response's connection (safe on a double or an already-closed one)."""
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - nothing to act on: the connection is gone
            pass

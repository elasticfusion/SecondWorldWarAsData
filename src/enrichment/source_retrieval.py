"""Source retrieval for resolved bibliography items.

Design intent (owner, 2026-09-27):
  - GRAB + DOWNLOAD legitimately-online sources, but DO NOT auto-process them —
    downloaded content is quarantined for HUMAN review before any downstream
    OCR/extraction/embedding.
  - The gate is NOT strict: download unless the source domain is on the existing
    ``config/domain_blacklist.yaml`` (license-rejected domains). Human review
    decides whether a retrieved source should actually be imported.
  - Legitimacy rationale: the pipeline downloads sources to AI-SUMMARIZE (Grok)
    and ATTRIBUTE them, not to republish verbatim — a transformative use — so a
    blacklist (not a strict allow-list) is the appropriate gate.

This module is the retrieval MECHANISM only. It is intentionally not wired to
run automatically in a phase; the human-disposition UI (tracked TODO) drives it.
"""

import hashlib
import logging
import os
import random
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import yaml

from src.utils.http_pool import BROWSER_USER_AGENT
from src.utils.fetch_provenance import ERROR, HIT, TEXTUAL, record_fetch_event
from src.utils.observe import observe_error, observe_warn_counted
from src.utils.text_utils import safe_path_segment
from src.utils.url_hygiene import redact_url

logger = logging.getLogger(__name__)

# Resolved from the repo root (this file is src/enrichment/), never the working directory.
DEFAULT_BLACKLIST = (
    Path(__file__).resolve().parents[2] / "config" / "domain_blacklist.yaml"
)
# Quarantine holding area — deliberately NOT under content/ or contentrepository/
# so Phase 1 discovery can never auto-ingest a retrieved-but-unreviewed source.
QUARANTINE_PREFIX = "bibliography/retrieved/pending_review"

# Present as an ordinary browser client (blend in) — paired with courteous,
# human-paced rate limiting below. We identify as a normal browser, but we do
# NOT hammer: one request per domain every few seconds, honoring Retry-After.
BROWSER_HEADERS = {
    "User-Agent": BROWSER_USER_AGENT,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "application/pdf,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


class _DomainPacer:
    """Thread-safe per-domain rate limiter for courteous, human-paced downloads.

    Enforces a minimum interval between requests to the same host, with a small
    random jitter so the cadence isn't robotically uniform. This is politeness,
    not evasion — it keeps us from overloading archive servers.
    """

    def __init__(self, min_interval: float = 4.0, jitter: float = 1.5):
        self._min = min_interval
        self._jitter = jitter
        self._last: Dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> None:
        """Block until it is polite to hit ``host`` again."""
        with self._lock:
            now = time.monotonic()
            last = self._last.get(host, 0.0)
            gap = self._min + random.uniform(0, self._jitter)
            sleep_for = last + gap - now
            if sleep_for > 0:
                time.sleep(sleep_for)
            self._last[host] = time.monotonic()


# Module-level pacer shared across retrievals (per-domain state).
_PACER = _DomainPacer()


class BlacklistUnavailable(RuntimeError):
    """The licence blacklist could not be read; nothing may be downloaded without it."""


def load_blacklist(path: Path = DEFAULT_BLACKLIST) -> List[str]:
    """Load blacklisted domains (license-rejected) from the shared config.

    Fails CLOSED: an unreadable or malformed file raises ``BlacklistUnavailable`` (after an
    alert), because returning [] would switch the licence gate off and let rejected domains be
    downloaded."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError("top level is not a mapping")
    except (OSError, yaml.YAMLError, ValueError) as e:
        observe_error(
            "source_retrieval",
            "blacklist_unreadable",
            path=str(path)[:200],
            error=type(e).__name__,
            note="the licence blacklist could not be read, so NO download is made (the gate "
            "fails closed). Restore/fix config/domain_blacklist.yaml",
        )
        raise BlacklistUnavailable(f"{path}: {type(e).__name__}") from e
    return [str(d).strip().lower() for d in (data.get("blacklist") or []) if d]


def is_blacklisted(url: str, blacklist: List[str]) -> bool:
    """True if the URL's host matches (or is a subdomain of) a blacklisted domain."""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    for entry in blacklist:
        dom = entry.split("/")[0]  # entries may include a path fragment
        if host == dom or host.endswith("." + dom):
            return True
    return False


def retrieve_source(
    entry: Dict[str, Any],
    dest_dir: Path,
    blacklist: Optional[List[str]] = None,
    max_bytes: int = 200 * 1024 * 1024,
) -> Dict[str, Any]:
    """Download a resolved entry's content into a quarantine dir for human review.

    Returns a result dict: {status, path?, url?, reason}. Never processes the
    content — only stores it and marks the entry ``retrieved_pending_review``.
    Non-blocking: any failure returns a status, does not raise.
    """
    if blacklist is None:
        try:
            blacklist = load_blacklist()
        except (
            BlacklistUnavailable
        ) as e:  # alerted there; fail closed: download nothing
            return {"status": "error", "reason": f"blacklist unavailable: {e}"[:200]}

    urls = entry.get("resource_urls") or []
    if not urls:
        return {"status": "no_url", "reason": "entry has no resource_urls"}

    # Prefer a direct file (pdf) url if present.
    url = next((u for u in urls if u.lower().endswith(".pdf")), urls[0])

    if is_blacklisted(url, blacklist):
        entry["retrieval_status"] = "blacklisted"
        return {"status": "blacklisted", "url": url, "reason": "domain blacklisted"}

    try:
        return _download_to_quarantine(entry, url, dest_dir, max_bytes)
    except Exception as e:  # pylint: disable=broad-exception-caught
        # network/IO — never block the pipeline
        return {"status": "error", "url": url, "reason": str(e)[:200]}


def _download_to_quarantine(
    entry: Dict[str, Any],
    url: str,
    dest_dir: Path,
    max_bytes: int,
) -> Dict[str, Any]:
    """Stream a URL to the quarantine dir; mark entry retrieved_pending_review.

    Polite + human-like: identifies as a browser, paces per-domain, and honors a
    429 Retry-After before giving up (does not hammer).
    """
    # url originates from bibliography resource_urls (web/LLM-derived) -> UNTRUSTED. SSRF-VALIDATE
    # before streaming: clean_url (http(s) + reject loopback/private/link-local/metadata host) +
    # resolved_host_is_safe (resolve + reject non-public IPs, DNS-rebinding). We do NOT rewrite url
    # to the normalized form (clean_url strips query params for dedup; a resource URL's query can be
    # significant). Redirects refused on the GETs below (a redirect can bounce to an internal addr).
    from src.utils.url_hygiene import _pinned_get, vet_url_for_fetch

    vet = vet_url_for_fetch(url, scope="source.download")
    if vet is None:
        return {"status": "error", "url": url, "reason": "ssrf-blocked"}
    host, vetted = vet.host, vet.vetted
    _PACER.wait(host)  # courteous per-domain spacing
    # PIN the connection to a vetted IP (keeps Host + TLS SNI = host, redirects refused) so a
    # DNS rebind between the resolved_host_is_safe check and connect cannot reach an internal
    # address (§1.0d). Pass the ORIGINAL url (not clean_url's normalized form) so a significant
    # query string is preserved — _pinned_get only rewrites the netloc to the vetted IP.
    # a 429 / 5xx / network error is retried by _pinned_get's shared policy (Retry-After)
    started = time.monotonic()
    resp = _pinned_get(url, host, vetted, timeout=60, headers=BROWSER_HEADERS)
    with closing(resp):  # streamed body: always release the connection
        if resp.status_code != 200:
            _record_download(url, resp.status_code, ERROR, started, error="non-200")
            return {
                "status": "error",
                "url": url,
                "reason": f"HTTP {resp.status_code}",
            }
        dest_dir.mkdir(parents=True, exist_ok=True)
        part = dest_dir / f".{uuid.uuid4().hex}.part"
        digest, written = hashlib.sha256(), 0
        try:
            with open(part, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        _record_download(url, 200, ERROR, started, error="too_large")
                        return {
                            "status": "too_large",
                            "url": url,
                            "reason": f"exceeded {max_bytes} bytes",
                        }
                    digest.update(chunk)
                    fh.write(chunk)
            sha = digest.hexdigest()
            out = dest_dir / _quarantine_name(url, sha)
            part.replace(out)
        finally:
            part.unlink(missing_ok=True)

    _record_download(url, 200, HIT, started, summary=f"sha256={sha} bytes={written}")
    # Mark quarantined; explicitly NOT processed.
    entry["retrieval_status"] = "retrieved_pending_review"
    entry["retrieved_path"] = str(out)
    entry["retrieved_sha256"] = sha
    logger.info("Retrieved (pending review, not processed): %s -> %s", url, out)
    return {
        "status": "retrieved_pending_review",
        "url": url,
        "path": str(out),
        "sha256": sha,
    }


def _quarantine_name(url: str, sha: str) -> str:
    """Collision-free, traversal-safe file name: the URL's last path segment reduced to
    ``[A-Za-z0-9._-]`` (never ``..``/a separator) with the content sha256 prefix before the
    extension, so two URLs ending in the same name never overwrite each other."""
    raw = Path(urlparse(url).path).name
    stem, ext = os.path.splitext(safe_path_segment(raw, fallback="source", limit=100))
    return f"{stem or 'source'}-{sha[:16]}{ext}"


def _record_download(
    url: str,
    status: int,
    outcome: str,
    started: float,
    *,
    summary: Optional[str] = None,
    error: Optional[str] = None,
) -> None:
    """Fetch-provenance event for one quarantine download (URL, time, status, sha256/size).
    A telemetry failure is alerted, never allowed to fail the download."""
    try:
        record_fetch_event(
            provider="source_retrieval",
            endpoint=redact_url(url),
            kind=TEXTUAL,
            http_status=status,
            outcome=outcome,
            result_summary=summary,
            latency_ms=int((time.monotonic() - started) * 1000),
            error=error,
        )
    except Exception as exc:  # noqa: BLE001 - telemetry must not break the download
        observe_warn_counted(
            "source_retrieval",
            "provenance_record_failed",
            key=(type(exc).__name__,),
            error=type(exc).__name__,
            note="fetch-provenance recording failed; the file was still stored. Check the "
            "fetch-event table/credentials.",
        )

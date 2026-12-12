"""Wayback Machine (archive.org) fallback for WAF-blocked / unreachable pages.

When a live fetch is blocked by a bot-protection layer (Incapsula/Imperva,
Cloudflare, Akamai, PerimeterX, ...) — which commonly returns an HTTP-200 *block
page* rather than an error status — we try the Internet Archive's Wayback Machine
for an archived snapshot of the same URL, so citation-grade content can still be
recovered. Where a snapshot is used, provenance (the archived URL + capture
timestamp) is returned so the record truthfully reflects that the content came
from the archive, not the live site.

POLITENESS (archive.org etiquette, mirrors the Nominatim client in this repo):
* An identifying, non-spoofed ``User-Agent`` naming the project (not a fake
  browser UA) so archive.org can attribute / contact.
* Requests spaced ``_MIN_INTERVAL`` apart (thread-safe), with jitter, so a
  corpus-wide pass never hammers the service.
* ``Retry-After`` honored on 429/503, bounded retries with backoff; on
  persistent throttling we give up gracefully (None) rather than retrying hard.
"""

import logging
import random
import re
import threading
import time
from typing import Optional, Tuple

import requests

logger = logging.getLogger(__name__)

# Identify ourselves to archive.org (etiquette) — mirrors nominatim_geocode._USER_AGENT.
_USER_AGENT = (
    "SecondWorldWarAsData/1.0 (+WWII historical data pipeline; archive.org fallback)"
)
_HEADERS = {"User-Agent": _USER_AGENT}

_AVAILABILITY_API = "https://archive.org/wayback/available"

# Be a good citizen: space archive.org calls out. Archive.org has no hard public
# rate limit, but courtesy spacing avoids pressure during a corpus-wide pass.
_MIN_INTERVAL = 2.0

_rate_lock = threading.Lock()
_last_call: dict = (
    {}
)  # host -> monotonic timestamp of last request (per-host politeness)

# Markers that identify a bot-protection / WAF block page served as HTTP-200 HTML
# (status-code checks alone miss these). Lower-cased substring match.
_BLOCK_MARKERS: Tuple[str, ...] = (
    "_incapsula_resource",  # Incapsula / Imperva
    "incident id",  # Incapsula block page wording
    "incapsula",
    "attention required",  # Cloudflare interstitial
    "cf-chl",  # Cloudflare challenge
    "cloudflare",  # (only with another marker; see is_block_page)
    "access denied",
    "request unsuccessful",  # Incapsula "Request unsuccessful."
    "px-captcha",  # PerimeterX
    "akamai",  # Akamai bot manager (with another marker)
    "please enable javascript and cookies",
    "verifying you are human",
    "ddos protection by",
)

# Strong markers that alone indicate a block (unambiguous).
_STRONG_BLOCK_MARKERS: Tuple[str, ...] = (
    "_incapsula_resource",
    "incident id",
    "request unsuccessful",
    "px-captcha",
    "cf-chl",
    "verifying you are human",
    "ddos protection by",
    "please enable javascript and cookies",
)


_BLOCK_PAGE_MAX_LEN = 4000  # weak-marker bound
_STRONG_MAX_LEN = 64 * 1024  # strong markers anywhere in a body up to this size
_HEAD_LEN = 2048  # ...or in the head / <title> of a body of any size
_MAX_BODY_BYTES = 10 * 1024 * 1024


def _strong_block(low: str) -> bool:
    """A strong marker counts anywhere in a body up to 64 KB (challenge pages carry >4 KB of inline
    JS), or in the first 2 KB / <title> of a body of any size; never deep in a long real page.
    """
    strong = [m for m in _STRONG_BLOCK_MARKERS if m in low]
    if not strong:
        return False
    if len(low) <= _STRONG_MAX_LEN or any(m in low[:_HEAD_LEN] for m in strong):
        return True
    title = re.search(r"<title[^>]*>(.*?)</title>", low[:_STRONG_MAX_LEN], re.S)
    return bool(title and any(m in title.group(1) for m in strong))


def is_block_page(html: Optional[str], status_code: Optional[int] = None) -> bool:
    """Heuristically detect a WAF / bot-protection block page.

    Handles the tricky Incapsula case where the block is served as HTTP-200 HTML.
    A hard 403/429/503 is treated as a block. For HTML, a single *strong* marker,
    or two or more *weak* markers in a short page, signals a block (two-marker rule
    avoids false positives on real articles that merely mention "Cloudflare").
    """
    if status_code in (403, 429, 503):
        return True
    if not html:
        return False
    low = html.lower()
    if _strong_block(low):
        return True
    if len(html) >= _BLOCK_PAGE_MAX_LEN:
        return False  # weak markers only count in a short body
    # Weak markers: require >= 2 (two-marker rule).
    return sum(1 for m in _BLOCK_MARKERS if m in low) >= 2


def _throttle(host: str) -> None:
    """Block so calls TO A GIVEN HOST are spaced >= _MIN_INTERVAL apart.

    Politeness is a per-host concern — the load lands on each distinct server — so the
    interval is tracked per hostname. In practice this module only ever talks to
    archive.org / web.archive.org, but keying on host keeps it correct-by-construction
    (and avoids throttling the availability-API host against the snapshot-content host
    unnecessarily)."""
    with _rate_lock:
        last = _last_call.get(host, 0.0)
        wait = _MIN_INTERVAL - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait + random.uniform(0, 0.3))  # jitter
        _last_call[host] = time.monotonic()


def _vet_url(url: str, params: Optional[dict]):
    """Fold params into the URL + SSRF-gate it. Thin wrapper over the shared
    url_hygiene.vet_url_for_fetch chokepoint; returns (final_url, host, vetted_ips) or None.
    """
    from src.utils.url_hygiene import vet_url_for_fetch

    vet = vet_url_for_fetch(url, scope="wayback", params=params)
    if vet is None:
        return None
    return vet.url, vet.host, vet.vetted


def _get_with_courtesy(
    url: str, timeout: int, params: Optional[dict] = None
) -> Optional[requests.Response]:
    """GET with politeness: per-host throttle, identifying UA, Retry-After + bounded backoff.

    Routes through the SSRF chokepoint (_vet_url gate + _pinned_get) so the fetch PINS to a vetted
    IP — closing the DNS-rebinding TOCTOU. The archived URL here comes from the archive.org
    availability API response and is treated as untrusted.
    """
    from src.utils.url_hygiene import _pinned_get

    vetted_tuple = _vet_url(url, params)
    if vetted_tuple is None:
        return None
    url, host, vetted = vetted_tuple
    _throttle(host)
    try:
        # 429 / 5xx / network errors: the shared retry in _pinned_get (Retry-After honored)
        resp = _pinned_get(url, host, vetted, timeout=timeout, headers=_HEADERS)
    except requests.RequestException as exc:
        logger.debug("wayback GET failed (%s): %s", exc, url)
        return None
    if resp.status_code in (429, 503):
        logger.debug("wayback still throttled (%d): %s", resp.status_code, url)
        resp.close()  # streamed: free the connection
        return None
    # Byte-cap the archived body (stream=True) so a large snapshot can't OOM the task. A body over
    # the cap (or a bomb / too-slow read) is a FAILURE: cut HTML is never returned as the page.
    from src.utils.url_hygiene import stream_capped

    try:
        body, why = stream_capped(resp, _MAX_BODY_BYTES)
    except Exception as exc:  # noqa: BLE001 - read error -> treat as transient
        logger.debug("wayback body read failed (%s): %s", exc, url)
        return None
    if why != "ok":
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "wayback",
            "body_truncated",
            key=(why,),
            note=f"wayback body rejected ({why}, cap {_MAX_BODY_BYTES} bytes); snapshot skipped. "
            "Check the archived page size or raise the cap.",
            url=url,
        )
        return None
    resp._content = body  # noqa: SLF001 - materialize the capped body so .text works
    return resp


def find_snapshot(url: str, timeout: int = 15) -> Optional[Tuple[str, str]]:
    """Return (archived_url, capture_timestamp) for the closest Wayback snapshot of
    ``url``, or None if nothing is archived. Timestamp is the Wayback 14-digit form."""
    if not url:
        return None
    resp = _get_with_courtesy(_AVAILABILITY_API, timeout=timeout, params={"url": url})
    if resp is None or resp.status_code != 200:
        _record_wayback_fetch(
            url,
            None,
            None,
            error=f"availability API status={getattr(resp, 'status_code', None)}",
        )
        return None
    try:
        data = resp.json()
    except ValueError:
        _record_wayback_fetch(
            url, None, None, error="availability API non-JSON response"
        )
        return None
    closest = (data.get("archived_snapshots") or {}).get("closest") or {}
    if not closest.get("available") or not closest.get("url"):
        _record_wayback_fetch(url, None, None)
        return None
    archived_url, ts = str(closest["url"]), str(closest.get("timestamp", ""))
    _record_wayback_fetch(url, archived_url, ts)
    return archived_url, ts


def _record_wayback_fetch(url, archived_url, ts, error=None) -> None:
    """Record a textual fetch-provenance event for a Wayback lookup. Positive snapshot -> a
    hit (provenance only, never a review item); no snapshot -> a miss; an availability
    API transport/non-200/parse failure -> an error (API misbehavior stays walk-backable). Fail-safe.
    """
    try:
        from src.utils.fetch_provenance import (
            ERROR,
            HIT,
            MISS,
            TEXTUAL,
            record_fetch_event,
        )

        if error is not None:
            record_fetch_event(
                provider="wayback",
                endpoint=_AVAILABILITY_API,
                kind=TEXTUAL,
                request_params={"url": url},
                http_status=None,
                outcome=ERROR,
                result_summary="availability lookup failed",
                error=str(error),
            )
        elif archived_url:
            record_fetch_event(
                provider="wayback",
                endpoint=_AVAILABILITY_API,
                kind=TEXTUAL,
                request_params={"url": url},
                http_status=200,
                outcome=HIT,
                result_summary=f"snapshot {ts} -> {archived_url}",
            )
        else:
            record_fetch_event(
                provider="wayback",
                endpoint=_AVAILABILITY_API,
                kind=TEXTUAL,
                request_params={"url": url},
                http_status=200,
                outcome=MISS,
                result_summary="no snapshot",
            )
    except Exception as exc:  # noqa: BLE001 - telemetry must never block the lookup
        _warn_telemetry(exc)


def _warn_telemetry(exc: Exception) -> None:
    """A provenance-recording failure is alerted (counted by type), never swallowed."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "wayback",
        "provenance_record_failed",
        key=(type(exc).__name__,),
        error=type(exc).__name__,
        note="wayback fetch-provenance recording failed; the lookup itself continued. Check the "
        "fetch-event table/credentials.",
    )


def _record_snapshot_fetch(archived_url: str, resp, ts: str) -> None:
    """Fetch-provenance event for the snapshot CONTENT fetch (URL, capture ts, status, sha256)."""
    try:
        import hashlib

        from src.utils.fetch_provenance import ERROR, HIT, TEXTUAL, record_fetch_event

        status = getattr(resp, "status_code", None) if resp is not None else None
        body = getattr(resp, "content", b"") if resp is not None else b""
        ok = resp is not None and status == 200
        record_fetch_event(
            provider="wayback",
            endpoint=archived_url,
            kind=TEXTUAL,
            http_status=status,
            outcome=HIT if ok else ERROR,
            result_summary=(
                f"snapshot {ts} sha256={hashlib.sha256(body).hexdigest()} bytes={len(body)}"
                if ok
                else None
            ),
            error=None if ok else "snapshot content fetch failed",
        )
    except Exception as exc:  # noqa: BLE001
        _warn_telemetry(exc)


def fetch_archived(url: str, timeout: int = 20) -> Optional[Tuple[str, str, str]]:
    """Best-effort recovery of a WAF-blocked / dead page via the Wayback Machine.

    Returns (html, archived_url, capture_timestamp) when an archived snapshot exists
    and is itself not a block page; otherwise None. Provenance (archived_url +
    timestamp) lets the caller record that content came from the archive.
    """
    snap = find_snapshot(url, timeout=timeout)
    if not snap:
        logger.debug("no wayback snapshot for %s", url)
        return None
    archived_url, ts = snap
    # The archived_url comes from the availability-API response (normally web.archive.org, but
    # untrusted): _get_with_courtesy routes it through the SSRF chokepoint (clean_url +
    # resolved_host_is_safe + _pinned_get, which pins the vetted IP and always refuses redirects),
    # closing the DNS-rebind TOCTOU. Body byte-capped there.
    resp = _get_with_courtesy(archived_url, timeout=timeout)
    _record_snapshot_fetch(archived_url, resp, ts)
    if resp is None or resp.status_code != 200 or not resp.text:
        return None
    # The crawler may itself have archived a block page — reject that too.
    if is_block_page(resp.text, resp.status_code):
        logger.debug("wayback snapshot is itself a block page: %s", archived_url)
        return None
    logger.info("recovered via Wayback (%s): %s", ts, url)
    return resp.text, archived_url, ts

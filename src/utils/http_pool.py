"""HTTP connection pooling for improved performance."""

import threading
from typing import Dict, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# The shared sessions with connection pooling, keyed by ``retry_rate_limited``. The two variants
# share one configuration and differ only in whether the transport retries rate limits (429/503)
# itself (see get_session). Built once, under a lock (two threads must not build two pools).
_sessions: Dict[Tuple[bool, bool], requests.Session] = {}
_sessions_lock = threading.Lock()

# Idempotent methods only. POST is never retried by the transport: a POST can be a BILLED call
# (every Grok request), and urllib3 would repeat it up to 3 times inside each of the caller's own
# retries (5 x 4 = 20 paid requests for one ask). A POST's caller owns its retry policy.
_RETRY_METHODS = ["HEAD", "GET", "PUT", "DELETE", "OPTIONS", "TRACE"]


class _CallerHandlesRateLimitRetry(Retry):
    """Retry that never retries a rate limit (429/503); the caller applies its own policy.
    Removing them from status_forcelist is NOT enough: with respect_retry_after_header=True,
    urllib3 also retries every status in RETRY_AFTER_STATUS_CODES (413, 429, 503) that carries a
    Retry-After header, regardless of the forcelist (a 503 with Retry-After: 60 would still cost
    3 x 60 s)."""

    RETRY_AFTER_STATUS_CODES = frozenset({413})


MAX_RETRY_AFTER_S = 60.0  # a server's Retry-After is honoured up to this (TODO G2)


class _CappedRetry(Retry):
    """The rate-limit-aware Retry, with a server's Retry-After capped at ``MAX_RETRY_AFTER_S``:
    urllib3 sleeps it as given (``Retry-After: 3600`` x 3 held a thread for 3 hours)."""

    def get_retry_after(self, response):  # type: ignore[override]
        after = super().get_retry_after(response)
        return None if after is None else min(float(after), MAX_RETRY_AFTER_S)


def _build_session(
    retry_rate_limited: bool, retry_server_errors: bool = True
) -> requests.Session:
    session = requests.Session()
    # Retries are POLITE: exponential backoff AND honor the server's Retry-After header
    # (respect_retry_after_header).
    statuses = [429, 500, 502, 503, 504] if retry_rate_limited else [500, 502, 504]
    if (
        not retry_server_errors
    ):  # single attempt: no status is retried, so none raises RetryError
        statuses = []
    retry_cls = _CappedRetry if retry_rate_limited else _CallerHandlesRateLimitRetry
    # urllib3 2.x (pinned, requirements.txt): the old ``method_whitelist`` spelling is gone
    retry_strategy = retry_cls(
        total=3 if retry_server_errors else 0,
        backoff_factor=1,
        status_forcelist=statuses,
        allowed_methods=_RETRY_METHODS,
        # The rate-limit-aware variant must never sleep a server-supplied Retry-After itself
        # (urllib3 sleeps it uncapped for ANY retried status, e.g. a 502 with Retry-After: 120
        # would cost 360 s); its 5xx retries use the exponential backoff only.
        respect_retry_after_header=retry_rate_limited,
    )

    adapter = HTTPAdapter(
        pool_connections=10,  # Number of connection pools
        pool_maxsize=20,  # Max connections per pool
        max_retries=retry_strategy,
        pool_block=False,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def get_session(
    retry_rate_limited: bool = True, retry_server_errors: bool = True
) -> requests.Session:
    """
    Get or create a global requests session with connection pooling.

    ``retry_rate_limited=False`` returns a session that still retries 500/502/504 but hands a
    429 or 503 straight back to the caller as a response. Use it when the caller has its own
    rate-limit policy (src.utils.wikimedia_client): the default session retries a 429/503 three
    times, sleeping the FULL Retry-After each time (Wikipedia sends 60 s, so one rate-limited
    lookup costs 180 s), then raises RetryError, so the caller cannot tell "rate limited" from
    "failed".

    ``retry_server_errors=False`` (with ``retry_rate_limited=False``) makes every request a single
    attempt: use :func:`single_attempt_session` when the caller counts each HTTP request against a
    quota or a politeness limit.

    Returns:
        Configured requests.Session with connection pooling
    """
    key = (bool(retry_rate_limited), bool(retry_server_errors))
    with _sessions_lock:
        if key not in _sessions:
            _sessions[key] = _build_session(*key)
        return _sessions[key]


def single_attempt_session() -> requests.Session:
    """A pooled session that never retries: one call is one HTTP request, so a caller that meters
    requests (NOAA's per-run cap, Open-Meteo's interval) sees every attempt and owns every retry,
    429 included."""
    return get_session(retry_rate_limited=False, retry_server_errors=False)


def close_session() -> None:
    """Close the shared sessions and clean up their connections."""
    with _sessions_lock:
        for sess in _sessions.values():
            sess.close()
        _sessions.clear()


# Full browser header profile. Testing (2026-10-02) showed many WAF-fronted public
# sources (London Gazette, CMOHS, TracesOfWar, Hall of Valor) return 200 to a plain
# HTTP client ONLY when it sends a complete browser-like header set — bare UA+Accept
# gets 403/challenge. These are the headers a real Chrome sends; use them for polite
# direct fetches of such sources (NOT for defeating a JS-interstitial challenge).
# The ONE browser User-Agent, for non-Wikimedia hosts that refuse a non-browser client (Wikimedia
# requires a descriptive UA instead: src/utils/wikimedia_client.USER_AGENT).
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "User-Agent": BROWSER_USER_AGENT,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


def browser_headers(extra: Optional[dict] = None) -> dict:
    """Return the full browser header profile (optionally merged with ``extra``).

    Use for polite direct fetches of WAF-fronted public sources that reject bare
    clients. Pass a descriptive ``From``/contact or override UA via ``extra`` if a
    source's policy prefers an identifying agent.
    """
    headers = dict(BROWSER_HEADERS)
    if extra:
        headers.update(extra)
    return headers

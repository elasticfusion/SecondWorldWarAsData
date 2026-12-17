"""Single choke point for Wikipedia / Wikimedia Commons API calls (people, groups, equipment,
places, articles, media).

Why one client: found in the XChannel-8 dev E2E (2026-11-06), every Wikipedia call site used the
default pooled session, which retries an HTTP 429 three times, sleeping the full ``Retry-After``
each time (Wikipedia sends 60 s), so ONE rate-limited lookup cost 180 s, then raised ``RetryError``.
Callers could not tell a rate limit from a real miss, and people were stamped ``not_found`` for the
90-day re-search window. Eleven call sites in eight modules each carried their own (divergent)
non-200 handling.

Policy (polite AND fast):

* A rate limit (429, or a 503 that carries ``Retry-After``) is honored, never fought. Its back-off
  is recorded per host (capped at :data:`MAX_BACKOFF_SECONDS`); until it passes, no request is
  sent to that host. Wikimedia's API guidelines require following instructions to delay further
  requests.
* A short wait (<= :data:`MAX_INLINE_WAIT_SECONDS`) is waited out in-process, by every thread that
  meets it, then the request proceeds; a longer one returns TRANSIENT (the caller defers the lookup
  to the next run).
* 403 STOPS the run (owner decision Q18, 2026-12-07): Wikimedia answers 403 for a User-Agent
  that does not name a contact, an IP block or a bot-policy breach, and none of them fixes itself
  by waiting. :class:`WikimediaBlocked` (a ``grok_models.ServiceUnreachable``, so a BaseException no
  ``except Exception`` can turn into "not found"; ``stop_cause.run_main`` exits EXIT_CONFIG and the
  book is HELD for the operator, resumed with ``scripts/resume_book.py`` once the cause is fixed) is raised, one
  ``OBSERV wikimedia.blocked status=error`` alert names the host, the User-Agent in use and what to
  check, and every later call in the process raises before touching the network. 5xx and transport
  errors are TRANSIENT.
* Transient outcomes are counted. ``OBSERV wikimedia.transient status=warn`` names the CAUSE once per
  outage episode (and every 25th repeat) with the action to take; ``backoff_active`` is a symptom and
  only counted. :func:`summarize` emits one end-of-phase ``OBSERV wikimedia.summary``.

Return contract: the ``requests.Response`` for any other status (200, 404, ...), or the
``search_cache.TRANSIENT`` sentinel.

Deferred subjects: a caller whose lookup came back TRANSIENT calls :func:`mark_transient`; the code
that would stamp the record (``not_found`` / ``wikipedia_checked_at``) asks
:func:`lookup_was_transient` and, if so, leaves it unstamped. Keys are ``(namespace, subject)`` so a
person, unit and place that share a name cannot clear each other's flag.

``tests/test_wikimedia_client.py`` enforces that no module calls a Wikimedia host except through
this client.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any, Callable, Dict, Optional, Set, Tuple
from urllib.parse import urlparse

import requests

from src.utils.grok_models import ServiceUnreachable
from src.utils.search_cache import TRANSIENT

logger = logging.getLogger(__name__)

_REPO_URL = "https://github.com/elasticfusion/SecondWorldWarAsData"


def build_user_agent(contact: Optional[str] = None) -> str:
    """The one User-Agent for every Wikimedia request. Wikimedia's User-Agent policy requires a
    descriptive agent that names the tool and a way to contact its operator; a spoofed browser
    string risks the IP being blocked and gives Wikimedia no one to contact. The contact is
    ``WIKIMEDIA_CONTACT`` (an email or a public URL), else the repository URL."""
    raw = contact or os.environ.get("WIKIMEDIA_CONTACT", "")
    # an email or URL only: no whitespace, parentheses or control characters in a header value
    who = re.sub(r"[^\w@.:/+~%?=&#-]", "", raw) or _REPO_URL
    return f"SecondWorldWarAsData/1.0 ({who}; WWII historical data enrichment)"


USER_AGENT = build_user_agent()
#: Default headers for a Wikimedia API call.
HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}

#: The one MediaWiki API endpoint per Wikimedia project (never repeat these literals).
WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"

#: The root of the English Wikipedia (the default ``base`` of :func:`wiki_page_url`).
WIKIPEDIA_ROOT = "https://en.wikipedia.org/"


def wiki_page_url(
    title: str, revision: Optional[int] = None, base: str = WIKIPEDIA_ROOT
) -> Optional[str]:
    """The ONE builder of a MediaWiki page citation, for Phase 2 biographies, the Phase 3 equipment
    and unit articles and Wikidata items: ``<base>w/index.php?title=<title>&oldid=<revision>`` (a
    permalink to that exact revision, which is what CC BY-SA attribution cites) or, without a
    revision, ``<base>wiki/<title>``. ``base`` is the wiki's root (``https://de.wikipedia.org/``)
    and must be an https Wikimedia host (a citation never points elsewhere: None otherwise).
    A blank title has no page to cite: None.
    """
    from urllib.parse import quote, urlsplit

    if not str(title or "").strip():
        return None
    parts = urlsplit(str(base))
    if (
        parts.scheme != "https"
        or parts.username
        or not is_wikimedia_host(parts.hostname)
    ):
        return None
    if not base.endswith("/"):
        base += "/"
    slug = quote(str(title).replace(" ", "_"), safe="_-.,()'")
    if revision:
        return f"{base}w/index.php?title={slug}&oldid={revision}"
    return f"{base}wiki/{slug}"


#: Providers routed through this client (fetch-provenance provider names).
WIKIMEDIA_PROVIDERS = ("wikipedia", "wikimedia-commons")

#: Namespaces for deferred subjects (one per stamping entity type).
PEOPLE = "people"
GROUPS = "wikipedia_group"
EQUIPMENT = "wikipedia_equipment"
PLACES = "places"

#: Longest back-off waited out in-process; anything longer defers the lookup.
MAX_INLINE_WAIT_SECONDS = 15
#: Assumed back-off when a rate limit carries no usable ``Retry-After`` (absent / HTTP-date).
DEFAULT_BACKOFF_SECONDS = 60
#: Ceiling on any stored back-off, so one hostile/buggy header cannot silence a host all run.
MAX_BACKOFF_SECONDS = 900
#: Bound on remembered deferred subjects (a long ECS task must not grow without limit).
MAX_DEFERRED = 10_000
#: Least time between two requests to one Wikimedia host, across all threads of the process
#: (env ``WIKIMEDIA_MIN_INTERVAL_SECONDS``). Back-off only REACTED to 429s: the full-book run of
#: 2026-11-14 drew ~75 of them (60 s each), which stalled Phase 2 past its soft deadlines.
DEFAULT_MIN_INTERVAL_SECONDS = 1.0


def _min_interval() -> float:
    import os

    try:
        return max(
            0.0,
            float(
                os.environ.get(
                    "WIKIMEDIA_MIN_INTERVAL_SECONDS", DEFAULT_MIN_INTERVAL_SECONDS
                )
            ),
        )
    except ValueError:
        return DEFAULT_MIN_INTERVAL_SECONDS


#: What to do about each transient reason (alerts must be actionable).
_ACTIONS = {
    "rate_limited": "Wikimedia is rate limiting this pipeline's egress IP; lookups are deferred to "
    "the next run. If this repeats every run, reduce request rate or contact Wikimedia",
    "backoff_active": "lookups skipped while a Wikimedia back-off is active; deferred to next run",
    "http_error": "Wikimedia server errors; deferred to next run. Check status.wikimedia.org if persistent",
    "fetch_error": "network/timeout reaching Wikimedia from the task; check NAT/egress if persistent",
}


class WikimediaBlocked(ServiceUnreachable):
    """Wikimedia answered HTTP 403: the run STOPS and a human is alerted (owner decision Q18). Not an
    ``Exception`` (see ``grok_models.GrokModelUnavailable``): no fail-safe handler absorbs it as a
    miss, a thread pool or ``gather`` hands it on, and ``stop_cause.run_main`` maps it to
    EXIT_CONFIG: the book is HELD for the operator (``scripts/resume_book.py`` after the fix), not
    retried on its own into the same 403."""


_blocked: Dict[str, str] = {}  # {"reason": ...} once a 403 stopped this process
_backoff_until: Dict[str, float] = {}  # host -> time.monotonic() deadline
_transient_counts: Dict[Tuple[str, str], int] = (
    {}
)  # (provider, reason) -> total this process
_episode = (
    0  # bumped when a lookup succeeds after transients: a NEW outage warns afresh
)
_had_transient = False
_deferred: Set[Tuple[str, str]] = set()
_lock = threading.Lock()
_next_slot: Dict[str, float] = (
    {}
)  # host -> time.monotonic() of its next allowed request


def _pace(host: str) -> None:
    """Wait for ``host``'s next request slot: requests to one host go at most one per
    ``_min_interval()`` seconds, whatever the number of threads (each reserves its slot under the
    lock, then sleeps outside it)."""
    interval = _min_interval()
    if interval <= 0:
        return
    with _lock:
        now = time.monotonic()
        slot = max(now, _next_slot.get(host, 0.0))
        _next_slot[host] = slot + interval
    if slot > now:
        time.sleep(slot - now)


def _retry_after_seconds(response: requests.Response) -> Optional[int]:
    """``Retry-After`` in whole seconds, or None when absent/unparseable (HTTP-date form)."""
    raw = (getattr(response, "headers", None) or {}).get("retry-after")
    if raw is None:
        return None
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return None


def _transient(provider: str, subject: str, reason: str, **fields: Any) -> object:
    """Count a transient outcome and return TRANSIENT.

    Actionable alerts only: the CAUSE (rate_limited / http_error / fetch_error; a 403 is not
    transient, it stops the run: :func:`_stop_blocked`) warns on
    the first occurrence of each distinct (provider, reason, status-or-error) per outage episode and
    every 25th after, with the running count and what to do. ``backoff_active`` is only a symptom of
    an earlier cause, so it is counted (see :func:`summarize`) and never warns by itself.
    """
    from src.utils.observe import observe_warn_counted

    global _had_transient
    with _lock:
        _transient_counts[(provider, reason)] = (
            _transient_counts.get((provider, reason), 0) + 1
        )
        _had_transient = True
        episode = _episode
    if reason == "backoff_active":
        logger.debug(
            "wikimedia backoff_active provider=%s subject=%s", provider, subject[:80]
        )
        return TRANSIENT
    detail = fields.get("http_status") or fields.get("error") or ""
    observe_warn_counted(
        "wikimedia",
        "transient",
        key=(provider, reason, str(detail), episode),
        provider=provider,
        reason=reason,
        subject=subject[:80] or None,
        note=_ACTIONS.get(reason, "deferred to next run"),
        **fields,
    )
    return TRANSIENT


def _recovered() -> None:
    """A real response arrived: if transients preceded it, the next failure is a NEW episode."""
    global _episode, _had_transient
    with _lock:
        if _had_transient:
            _episode += 1
            _had_transient = False


def summarize(phase: str) -> Dict[str, int]:
    """One end-of-phase rollup (``OBSERV wikimedia.summary``): how many lookups were transient and
    how many records were left unstamped (deferred), so a deferral stays visible after the first
    warning has scrolled away. Warns (actionable) only when something was deferred."""
    from src.utils.observe import observe

    with _lock:
        counts = dict(_transient_counts)
        deferred = len(_deferred)
    total = sum(counts.values())
    by_reason = ",".join(f"{p}:{r}={n}" for (p, r), n in sorted(counts.items()))
    observe(
        "wikimedia",
        "summary",
        status="warn" if total else "ok",
        phase=phase,
        transient=total,
        records_deferred=deferred,
        by_reason=by_reason or None,
        note=(
            "lookups were rate limited or failed transiently; those records were left unstamped and are "
            "looked up again next run. See the wikimedia.transient warning for the cause"
            if total
            else ""
        ),
    )
    return {"transient": total, "deferred": deferred}


def _backoff_remaining(host: str) -> float:
    with _lock:
        return _backoff_until.get(host, 0.0) - time.monotonic()


def _back_off(host: str, seconds: Optional[int]) -> float:
    """Record a back-off for ``host`` (capped); return the wait actually recorded."""
    wait = min(
        seconds if seconds is not None else DEFAULT_BACKOFF_SECONDS,
        MAX_BACKOFF_SECONDS,
    )
    with _lock:
        _backoff_until[host] = max(
            _backoff_until.get(host, 0.0), time.monotonic() + wait
        )
    return wait


def _wait_if_short(host: str) -> bool:
    """If ``host`` is backing off for <= MAX_INLINE_WAIT_SECONDS, sleep it out and return True.
    Return False if a longer back-off is active (caller defers). Not backing off -> True.
    """
    remaining = _backoff_remaining(host)
    if remaining <= 0:
        return True
    if remaining > MAX_INLINE_WAIT_SECONDS:
        return False
    time.sleep(remaining)
    return True


def reset_state() -> None:
    """Forget all recorded back-offs and deferred subjects (tests / a new process run)."""
    global _episode, _had_transient
    with _lock:
        _blocked.clear()
        _backoff_until.clear()
        _deferred.clear()
        _transient_counts.clear()
        _episode = 0
        _had_transient = False


def mark_transient(namespace: str, subject: str, reason: str) -> None:
    """Record that the ``namespace`` lookup for ``subject`` failed transiently. Debug only: the
    actionable signal is the rate-limited / http_error warning from the client that caused it.
    """
    with _lock:
        if len(_deferred) >= MAX_DEFERRED:
            _deferred.clear()  # bounded; worst case a deferred record is stamped (prior behaviour)
        _deferred.add((namespace, subject[:200]))
    logger.debug(
        "wikimedia deferred namespace=%s subject=%s reason=%s",
        namespace,
        subject[:80],
        reason,
    )


def lookup_was_transient(namespace: str, subject: str, result: Any) -> bool:
    """True if the ``namespace`` lookup for ``subject`` found nothing (``result`` falsy) because of a
    transient failure. Always clears the flag, so a later lookup starts clean."""
    key = (namespace, subject[:200])
    with _lock:
        was = key in _deferred
        _deferred.discard(key)
    return was and not result


def _send(provider: str, endpoint: str, subject: str, request: Dict[str, Any]):
    """One GET through recorded_fetch (host-validated, provenance-recorded) on the session that
    leaves rate limits to us, unless the caller injected one. Transport errors (timeouts,
    connection errors, 5xx after retries) become TRANSIENT."""
    from src.utils.fetch_provenance import recorded_fetch
    from src.utils.http_pool import get_session

    # None, or the DEFAULT pooled session (callers like situational_geocode thread it through), would
    # put urllib3's own 429 retries back (3 x full Retry-After); use the rate-limit-aware session.
    # Any other injected session (a test double) is used as given.
    if request.get("session") in (None, get_session()):
        request = {**request, "session": get_session(retry_rate_limited=False)}
    try:
        return recorded_fetch(provider, endpoint, method="GET", **request)
    except requests.RequestException as e:
        return _transient(provider, subject, "fetch_error", error=type(e).__name__)


def _raise_if_blocked() -> None:
    """Raise :class:`WikimediaBlocked` (no network, no new alert) once a 403 stopped this process."""
    with _lock:
        reason = _blocked.get("reason")
    if reason:
        raise WikimediaBlocked(f"stopped earlier - {reason}")


def _stop_blocked(resp, provider: str, subject: str, host: str) -> None:
    """A 403: record the stop, alert once, raise :class:`WikimediaBlocked` (Q18). The alert names
    the host, the User-Agent in use (``USER_AGENT`` / ``WIKIMEDIA_CONTACT``) and Wikimedia's own
    reason (a short, whitespace-collapsed body excerpt) so the operator can tell which cause it is.
    """
    from src.utils.observe import observe_error

    from src.utils.url_hygiene import scrub

    # the body is Wikimedia's (or a proxy's) text: control/bidi characters out before it is alerted
    excerpt = " ".join(scrub(str(getattr(resp, "text", "") or "")).split())[:160]
    reason = f"HTTP 403 from {host} ({provider})"
    with _lock:
        first = "reason" not in _blocked
        _blocked.setdefault("reason", reason)
    if first:
        observe_error(
            "wikimedia",
            "blocked",
            provider=provider,
            host=host,
            http_status=403,
            user_agent=USER_AGENT,
            contact_set=bool(os.environ.get("WIKIMEDIA_CONTACT")),
            subject=subject[:80] or None,
            wikimedia_says=excerpt or None,
            note="Wikimedia refused with HTTP 403 and every Wikimedia call in this run is stopped. "
            "Check, in order: (1) the User-Agent above names a real contact: set WIKIMEDIA_CONTACT "
            "(email or URL) per https://foundation.wikimedia.org/wiki/Policy:User-Agent_policy; "
            "(2) the task's egress (NAT) IP is not blocked: look it up at "
            "https://en.wikipedia.org/wiki/Special:BlockList or by loading the API from that IP; "
            "(3) request rate / bot policy (https://www.mediawiki.org/wiki/API:Etiquette). "
            "Then resume the book",
        )
    raise WikimediaBlocked(reason)


def _classify(resp, provider: str, subject: str, host: str):
    """Map a response to the return contract (TRANSIENT for rate limit / 5xx; a 403 raises
    ``WikimediaBlocked``, the run stops)."""
    if resp is TRANSIENT:
        return resp
    status = resp.status_code
    retry_after = _retry_after_seconds(resp) if status in (429, 503) else None
    if status == 429 or (status == 503 and retry_after is not None):
        # A bare 503 is an overloaded server, not an instruction to wait: http_error below.
        wait = _back_off(host, retry_after)
        return _transient(
            provider, subject, "rate_limited", http_status=status, backoff_s=wait
        )
    if status == 403:
        _stop_blocked(resp, provider, subject, host)
    if status >= 500:
        return _transient(provider, subject, "http_error", http_status=status)
    _recovered()
    return resp


#: Hosts a redirect may lead to (the domain itself and any subdomain).
WIKIMEDIA_DOMAINS = ("wikipedia.org", "wikimedia.org", "wikidata.org", "mediawiki.org")
MAX_REDIRECTS = 3
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


def is_wikimedia_host(host: Optional[str]) -> bool:
    """True if ``host`` is a Wikimedia domain or a subdomain of one."""
    h = (host or "").lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in WIKIMEDIA_DOMAINS)


def _redirect_target(resp, provider: str, subject: str) -> Optional[str]:
    """The absolute https Wikimedia URL ``resp`` redirects to, or None (not a redirect, or a
    target outside Wikimedia: refused and alerted)."""
    from urllib.parse import urljoin

    from src.utils.observe import observe_warn_counted

    location = (getattr(resp, "headers", None) or {}).get("Location") or ""
    parts = urlparse(urljoin(getattr(resp, "url", "") or "", location))
    if location and parts.scheme == "https" and is_wikimedia_host(parts.hostname):
        return parts.geturl()
    observe_warn_counted(
        "wikimedia",
        "redirect_refused",
        key=(provider, parts.hostname or ""),
        provider=provider,
        target_host=parts.hostname or None,
        subject=subject[:80] or None,
        note="Wikimedia answered with a redirect to a non-Wikimedia (or non-https) host, "
        "which is not followed; the lookup is treated as a miss. If it repeats, check "
        "the endpoint in the caller and status.wikimedia.org",
    )
    return None


def _follow_redirects(resp, provider: str, subject: str, request: Dict[str, Any]):
    """Follow a redirect only when its target is an https Wikimedia host (a Wikimedia open
    redirect to anywhere else would otherwise pass the host gate, which sees only the first URL).
    Each hop goes through ``recorded_fetch`` again (host gate + provenance). A refused redirect
    returns the 3xx response itself, which callers treat as a miss."""
    for _ in range(MAX_REDIRECTS):
        if (
            resp is TRANSIENT
            or getattr(resp, "status_code", 0) not in _REDIRECT_STATUSES
        ):
            return resp
        target = _redirect_target(resp, provider, subject)
        if target is None:
            return resp
        thost = urlparse(target).hostname or ""
        _pace(thost)
        resp = _classify(
            _send(provider, target, subject, {**request, "params": None}),
            provider,
            subject,
            thost,
        )
    return resp


def wikimedia_get(
    provider: str,
    endpoint: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 15,
    subject: str = "",
    kind: Optional[str] = None,
    result_summary_fn: Optional[Callable[[requests.Response], str]] = None,
    session: Optional[requests.Session] = None,
    **kwargs: Any,
):  # -> requests.Response | TRANSIENT
    """GET a Wikipedia/Wikimedia API endpoint under the shared rate-limit policy (module doc).

    ``subject`` names what is being looked up (person/unit/place) for the OBSERV line only.
    ``session`` is for dependency injection (tests); production callers omit it.
    Raises ``WikimediaBlocked`` (a run stop, see the module doc) on an HTTP 403, and again on every
    later call; otherwise only what ``recorded_fetch`` raises for an unsafe host (``ValueError``).
    """
    from src.utils.fetch_provenance import TEXTUAL

    _raise_if_blocked()
    host = urlparse(endpoint).hostname or endpoint
    if not _wait_if_short(host):
        return _transient(
            provider,
            subject,
            "backoff_active",
            wait_s=int(_backoff_remaining(host)),
        )
    _pace(host)
    kwargs.pop(
        "allow_redirects", None
    )  # never delegated: redirects are followed here, checked
    request = dict(
        kind=kind or TEXTUAL,
        params=params,
        headers=headers,
        timeout=timeout,
        result_summary_fn=result_summary_fn,
        session=session,
        allow_redirects=False,
        **kwargs,
    )
    resp = _classify(
        _send(provider, endpoint, subject, request), provider, subject, host
    )
    remaining = _backoff_remaining(host) if resp is TRANSIENT else 0.0
    if 0 < remaining <= MAX_INLINE_WAIT_SECONDS:
        # A short rate-limit back-off was just recorded: wait it out, retry once (in turn).
        time.sleep(remaining)
        _pace(host)
        resp = _classify(
            _send(provider, endpoint, subject, request), provider, subject, host
        )
    return _follow_redirects(resp, provider, subject, request)


#: MediaWiki error codes that are an outage or a throttle (not an answer about the subject).
TRANSIENT_ERROR_CODES = frozenset({"maxlag", "ratelimited", "readonly"})


def _is_transient_code(code: Any) -> bool:
    """True for a MediaWiki error code that means "try later" (``internal_api_error_*`` too)."""
    return isinstance(code, str) and (
        code in TRANSIENT_ERROR_CODES or code.startswith("internal_api_error_")
    )


_NOT_FOUND_STATUSES = (404, 410)
# 400/414 for a request built from ONE subject is deterministic (the same subject builds the same
# bad request every run): a definite miss for that subject, not an outage to retry forever.
_BAD_SUBJECT_STATUSES = (400, 414)


def _non_200_outcome(provider: str, subject: str, status: int) -> Any:
    """The answer for a non-200 that ``_classify`` let through (429/5xx are already TRANSIENT, a 403 already raised ``WikimediaBlocked``).
    404/410 is a genuine miss (None). 400/414 is deterministic for the subject (malformed or too
    long): a definite miss (None, a counted warning naming the subject, so it is cached as not
    found and not retried every run). Anything else (401 auth, a refused redirect) is OUR
    credentials or setup failing, never an answer about the subject: TRANSIENT (the caller defers
    it), with an actionable alert."""
    from src.utils.observe import observe_warn_counted

    if status in _NOT_FOUND_STATUSES:
        return None
    if status in _BAD_SUBJECT_STATUSES:
        observe_warn_counted(
            "wikimedia",
            "bad_subject",
            key=(provider, str(status)),
            provider=provider,
            http_status=status,
            subject=subject[:80] or None,
            note="Wikimedia rejected a request built from this subject (400/414 malformed or "
            "too long); the same subject fails every run, so it is recorded as not found. If "
            "many subjects hit this, fix the request builder for the provider named",
        )
        return None
    if status == 401:
        from src.utils import service_outage

        service_outage.failed("wikimedia", "auth", f"http {status}")
    observe_warn_counted(
        "wikimedia",
        "bad_request",
        key=(provider, str(status)),
        provider=provider,
        http_status=status,
        subject=subject[:80] or None,
        note="Wikimedia refused our request (401 credentials, or an unexpected status/redirect): "
        "the lookup is deferred, not recorded as not found. Fix the Wikimedia credentials or "
        "setup named in the log line",
    )
    return TRANSIENT


def wikimedia_json_or_transient(
    provider: str,
    endpoint: str,
    params: Dict[str, Any],
    subject: str,
    *,
    timeout: float = 15,
    summary: str = "json",
) -> Any:
    """GET a MediaWiki API call (``format=json`` added) and return the JSON dict, ``TRANSIENT``
    (rate limit / 5xx / network: the client already warned; a 403 raises ``WikimediaBlocked``, the run
    stops; also a transient MediaWiki
    error body: ``maxlag``, ``ratelimited``, ``readonly``, ``internal_api_error_*``, which warns),
    or None (a real miss: 404/410, not JSON, or any other error body such as ``missingtitle``,
    a debug line only). ``summary`` labels the fetch-provenance record."""
    from src.utils.observe import observe_warn_counted

    resp = wikimedia_get(
        provider,
        endpoint,
        params={"format": "json", **params},
        headers=HEADERS,
        timeout=timeout,
        subject=subject,
        result_summary_fn=lambda r: f"{summary} status={r.status_code}",
    )
    if resp is TRANSIENT:
        return TRANSIENT
    status = getattr(resp, "status_code", 0)
    if status != 200:
        return _non_200_outcome(provider, subject, status)
    try:
        data = resp.json()  # type: ignore[union-attr]
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if "error" in data:
        err = data["error"]
        code = err.get("code") if isinstance(err, dict) else None
        if not _is_transient_code(code):
            # missingtitle / invalidtitle / nosuchpage ...: the normal answer for a page that
            # does not exist, a real miss (nothing for the operator to do)
            logger.debug(
                "wikimedia %s error body code=%s subject=%s",
                provider,
                code,
                subject[:80],
            )
            return None
        observe_warn_counted(
            "wikimedia",
            "error_body",
            key=(provider, str(code)),
            provider=provider,
            code=code,
            subject=subject[:80] or None,
            note="MediaWiki is overloaded or read-only (maxlag / ratelimited / readonly / "
            "internal error): the lookup is deferred and repeated next run. If it repeats every "
            "run, check status.wikimedia.org",
        )
        return TRANSIENT
    return data


def wikimedia_json(
    provider: str,
    endpoint: str,
    params: Dict[str, Any],
    subject: str,
    *,
    timeout: float = 15,
    summary: str = "json",
) -> Optional[Dict[str, Any]]:
    """:func:`wikimedia_json_or_transient` for callers that treat a transient like a miss: the JSON
    dict, or None (unreachable / transient error body: retried next run, never a cached miss; not JSON / other error body: a real miss).
    """
    data = wikimedia_json_or_transient(
        provider, endpoint, params, subject, timeout=timeout, summary=summary
    )
    return None if data is TRANSIENT else data


def wikipedia_json_or_transient(
    params: Dict[str, Any], subject: str, *, timeout: float = 15, summary: str = "json"
) -> Any:
    """:func:`wikimedia_json_or_transient` against English Wikipedia (JSON dict | TRANSIENT | None)."""
    return wikimedia_json_or_transient(
        "wikipedia", WIKIPEDIA_API, params, subject, timeout=timeout, summary=summary
    )

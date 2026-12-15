"""A search result's REAL address when the engine handed back its own redirect (2026-12-11).

OpenSERP's Google results come back as ``https://www.google.com/goto?gsessionid=...&url=CAES...``:
an opaque token, not the page. Our fetches never follow a redirect (SSRF, ``url_hygiene.safe_get``),
so such a result was fetched as an empty 302, summarized by Grok, queued for a person and its links
followed (none): in one Phase 3 run 65 of 66 followed pages and 65 of 89 queued finds were these.

``unwrap_results`` gives the targets instead:

* Google's ``/url?q=<url>`` form is read from its parameter (no request); ``/goto`` is asked ONCE
  through ``safe_get`` (SSRF-safe, pinned to a vetted IP, never followed) and its ``Location`` is
  the target. Only the exact Google hosts in ``_GOOGLE_HOSTS`` are wrappers (never
  ``google.<anything>``: a look-alike host is a page like any other, and is never asked). Only
  these two paths are handled (``/aclk``, ``/imgres`` were not seen in OpenSERP's answers).
* The target is the result's IDENTITY (``clean_url``: tracking and credential params dropped, as
  for every result). A target that is not a safe http(s) URL, is another wrapper, or is on Google
  itself (the ``/sorry`` rate-limit page, consent) is refused: the row is dropped.
* A wrapper Google did not answer for (no response, an error, 429 / 5xx) is an OUTAGE, not a miss:
  ``service_outage.failed`` keeps the query's answer out of the search cache, so it is asked again
  next run ("deferred yes, dropped never"). The row is dropped from this answer either way: an
  unresolved wrapper is never fetched, judged or queued.
* A FRESH ``/goto`` is not ready (seen 2026-12-12 from the ECS NAT): for its first 1-2 minutes
  Google answers it with a ~28 KB "please wait" page (HTTP 200, a JavaScript delay, no CAPTCHA),
  then with the 302. That page (known by its ``delayMillis`` timer; any other 200 - CAPTCHA,
  consent - stays an outage) is ``not_ready``. Only a caller that can come back later passes
  ``not_ready``: for it this is a deferral (``service_outage.deferred``: not cached, the item is
  retried, Google is not reported down) and it gets those wrappers - ``openserp_enrichment`` keeps
  the raw answer and asks again once it is old enough. For every other caller it is an outage, as
  before (counted, the item retried next run).
* The wrappers of one reply are resolved in parallel (``_WORKERS``), each within ``_TIMEOUT_S``.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urljoin, urlsplit

from src.utils.observe import observe, observe_warn_counted

logger = logging.getLogger(__name__)

SERVICE = "google_redirect"  # the service_outage name of a /goto Google did not answer
_GOOGLE_TLDS = ("com", "co.uk", "ca", "com.au", "de", "fr", "nl", "be", "ie", "co.nz")
_GOOGLE_HOSTS = frozenset(
    h for tld in _GOOGLE_TLDS for h in (f"google.{tld}", f"www.google.{tld}")
)
_PARAM_PATHS = ("/url",)  # the target is in a query parameter
_REDIRECT_PATHS = ("/goto",)  # the target is only in the 302's Location
_TARGET_PARAMS = ("q", "url")
_TIMEOUT_S = 5.0
_WORKERS = 4
# the body is never used, but it must fit for the status to be seen: Google's "please wait" page
# for a fresh /goto is ~28 KB (OpenSERP's own resolver reads up to 64 KB too)
_MAX_BODY = 64 * 1024

NOT_READY = "not_ready"  # a fresh /goto answered 200 ("please wait"): ask again in a minute or two
_WAIT_PAGE_MARK = b"delayMillis"  # the "please wait" page's timer (seen 2026-12-12)
# a /goto answered with Google's own page (CAPTCHA, consent, blocked): an outage, not a refusal
_BLOCKED_STATUSES = (200, 401, 403)
# why a wrapper has no target: a refusal (the answer is what it is) or an outage (ask again).
# "google_page": the wrapper led to Google itself - its /sorry rate-limit page (how Google
# throttles a bot: a 302, not a 429), a consent page, a relative Location - never a result.
_OUTAGE_REASONS = ("timeout", "error", "http_429", "http_5xx", "google_page", NOT_READY)


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _on_google(host: str) -> bool:
    """A Google-owned host of ``_GOOGLE_HOSTS`` or one of their subdomains (consent., ...)."""
    return any(host == h or host.endswith("." + h) for h in _GOOGLE_HOSTS)


def is_wrapper(url: str) -> bool:
    """Whether ``url`` is a Google redirect to a result, not a page."""
    if _host(url) not in _GOOGLE_HOSTS:
        return False
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    return path in _PARAM_PATHS or path in _REDIRECT_PATHS


def _from_param(url: str) -> Tuple[str, str]:
    """(target, "") or ("", reason)."""
    for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=False):
        if k in _TARGET_PARAMS and v.lower().startswith(("http://", "https://")):
            return v, ""
    return "", "no_target_param"


def _status_reason(code: int) -> str:
    """Why a /goto gave no redirect. Google not answering us - an outage like a 429 or a 5xx - is
    a 200 (its own page: CAPTCHA, consent; the "please wait" page is told apart by
    ``_from_location``) or a 401 / 403 (blocked): ``no_redirect_<code>``. Any other 4xx (404, 410:
    one dead or expired link) is a refusal for that result alone, never an outage (it must not
    defer a book)."""
    if code == 429:
        return "http_429"
    if code >= 500:
        return "http_5xx"
    if code in _BLOCKED_STATUSES:
        return f"no_redirect_{code}"
    return f"http_{code}"


def _not_a_redirect(resp: Any) -> str:
    """ "" for a 3xx; else why not: ``NOT_READY`` for Google's "please wait" page (a 200 with its
    timer), otherwise ``_status_reason``."""
    code = int(getattr(resp, "status_code", 0) or 0)
    if 300 <= code < 400:
        return ""
    if code == 200 and _WAIT_PAGE_MARK in (getattr(resp, "content", b"") or b""):
        return NOT_READY
    return _status_reason(code)


def _from_location(url: str) -> Tuple[str, str]:
    """(the 3xx Location of ONE not-followed SSRF-safe request, "") or ("", reason)."""
    from src.utils.url_hygiene import safe_get_with_reason

    try:
        resp, why = safe_get_with_reason(url, timeout=_TIMEOUT_S, max_bytes=_MAX_BODY)
    except (
        Exception
    ):  # noqa: BLE001 - said by the caller (reason "error"); never raised
        return "", "error"
    if (
        resp is None
    ):  # "blocked" (our guard: a refusal), "timeout" / "error" (an outage)
        return "", why if why in ("timeout", "blocked") else "error"
    not_redirect = _not_a_redirect(resp)
    if not_redirect:
        return "", not_redirect
    loc = (getattr(resp, "headers", None) or {}).get("Location") or ""
    if not loc:
        return "", "no_location"
    try:
        return urljoin(url, loc), ""
    except ValueError:  # a malformed Location (e.g. "http://[bad")
        return "", "bad_location"


def _resolve(url: str) -> Tuple[str, str]:
    """(the cleaned target, "") or ("", why there is none)."""
    from src.utils.url_hygiene import clean_url

    path = urlsplit(url).path
    raw, why = _from_param(url) if path in _PARAM_PATHS else _from_location(url)
    if why:
        return "", why
    target = clean_url(raw)
    if target and _on_google(_host(target)):
        return "", "google_page"  # a wrapper of a wrapper is on Google too
    if not target:
        return "", "target_refused"
    return target, ""


def _is_outage(reason: str) -> bool:
    return reason in _OUTAGE_REASONS or reason.startswith("no_redirect_")


def _say(reason: str, report_outage: bool = True, deferrable: bool = False) -> None:
    """A wrapper without a target: not ready yet for a ``deferrable`` caller (a deferral: the
    answer is not cached, the work item is retried, Google is not reported down), an outage
    (``service_outage``: the answer is not cached) or a refusal (counted). ``report_outage`` False
    (a wrapper read back from an answer cached before redirects were resolved: its token may have
    expired): never an outage or a deferral, only counted - else an old cache entry would mark
    Google down on every read and defer the book."""
    from src.utils import service_outage

    if report_outage and deferrable and reason == NOT_READY:
        service_outage.deferred(SERVICE, "goto")
        return
    if report_outage and _is_outage(reason):
        service_outage.failed(SERVICE, "goto", reason)
        return
    observe_warn_counted(
        "search_redirect",
        "unresolved",
        key=(reason if report_outage else f"cached:{reason}",),
        note="a search result was Google's redirect and it gave no usable target, so the result "
        "was dropped (never fetched, judged or queued as the redirect). Many of these mean "
        "Google changed its redirect form: compare the reason with a fresh OpenSERP Google "
        "result",
        reason=reason,
    )


def _unwrap(
    url: str, report_outage: bool = True, deferrable: bool = False
) -> Tuple[str, str]:
    """(``url`` itself when it is not a wrapper, else its cleaned target or "", why there is none
    or "") - said; see ``_say`` for ``report_outage`` and ``deferrable``."""
    if not url or not is_wrapper(url):
        return url, ""
    target, why = _resolve(url)
    if why:
        _say(why, report_outage, deferrable)
    else:
        from src.utils import service_outage

        service_outage.ok(SERVICE)
    return target, why


def unwrap(url: str, report_outage: bool = True) -> str:
    """``url`` itself when it is not a wrapper; else its cleaned target, or "" (said; see
    ``_say`` for ``report_outage``)."""
    return _unwrap(url, report_outage)[0]


def _targets(
    wrappers: Sequence[str], report_outage: bool = True, deferrable: bool = False
) -> Dict[str, Tuple[str, str]]:
    """Each wrapper's (target or "", why there is none or ""), resolved in parallel within the
    caller's outage scope."""
    import functools

    one = functools.partial(_unwrap, report_outage=report_outage, deferrable=deferrable)
    if len(wrappers) == 1:
        return {wrappers[0]: one(wrappers[0])}
    from src.utils.service_outage import OutagePool

    with OutagePool(max_workers=min(_WORKERS, len(wrappers))) as pool:
        return dict(zip(wrappers, pool.map(one, wrappers)))


def _all_targets(
    wrappers: Sequence[str], report_outage: bool, deferrable: bool
) -> Dict[str, Tuple[str, str]]:
    """``_targets``, or {} when the pool itself failed (every wrapper row is then dropped, said)."""
    try:
        return _targets(wrappers, report_outage, deferrable)
    except Exception as e:  # noqa: BLE001 - said; the rows are dropped
        _say("error", report_outage)
        logger.warning("search_redirect: resolving failed (%s)", type(e).__name__)
        return {}


def _wrappers_in(rows: List[Dict[str, Any]], keys: Sequence[str]) -> List[str]:
    """Each distinct wrapper in ``keys`` of ``rows`` (asked once even if repeated)."""
    seen = {row.get(k) for row in rows for k in keys}
    return sorted(v for v in seen if isinstance(v, str) and is_wrapper(v))


def _rewrite(row: Dict[str, Any], keys: Sequence[str], found: Dict[str, str]) -> bool:
    """Put each wrapper's target in ``row`` (in place: a copy); False when one has none."""
    kept = True
    for k in keys:
        v = row.get(k)
        if isinstance(v, str) and is_wrapper(v):
            row[k] = found.get(v, "")  # missing: the pool failed
            kept = kept and bool(row[k])
    return kept


def unwrap_results(
    results: List[Dict[str, Any]],
    keys: Sequence[str] = ("url",),
    report_outage: bool = True,
    not_ready: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """The results with every wrapper in ``keys`` replaced by its target. A row with a wrapper
    that has no target is dropped - an image row too: its ``page_url`` is the image's source, and
    an image without its source has no provenance. Rows are copied, never changed in place.
    ``not_ready`` (a list) makes "please wait" a deferral, not an outage, and gets each such
    wrapper, so the caller can ask again later (``NOT_READY``). Never raises."""
    rows = [dict(r) for r in results or [] if isinstance(r, dict)]
    wrappers = _wrappers_in(rows, keys)
    if not wrappers:
        return rows
    started = time.monotonic()
    answers = _all_targets(wrappers, report_outage, not_ready is not None)
    waiting = _not_ready_of(answers)
    if not_ready is not None:
        not_ready.extend(waiting)
    found = {w: t for w, (t, _why) in answers.items()}
    out = [row for row in rows if _rewrite(row, keys, found)]
    _said_resolved(len(wrappers), found, len(waiting), len(rows) - len(out), started)
    return out


def _said_resolved(
    wrappers: int, found: Dict[str, str], waiting: int, dropped: int, started: float
) -> None:
    observe(
        "search_redirect",
        "resolved",
        wrappers=wrappers,
        resolved=sum(1 for t in found.values() if t),
        not_ready=waiting,
        rows_dropped=dropped,
        ms=int((time.monotonic() - started) * 1000),
    )


def _not_ready_of(answers: Dict[str, Tuple[str, str]]) -> List[str]:
    """The wrappers whose answer was "please wait" (``NOT_READY``)."""
    return sorted(w for w, (_t, why) in answers.items() if why == NOT_READY)

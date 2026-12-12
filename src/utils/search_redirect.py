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
* The wrappers of one reply are resolved in parallel (``_WORKERS``), each within ``_TIMEOUT_S``.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Sequence, Tuple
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
_MAX_BODY = 4096  # a redirect's body is not read

# a /goto answered with Google's own page (CAPTCHA, consent, blocked): an outage, not a refusal
_BLOCKED_STATUSES = (200, 401, 403)
# why a wrapper has no target: a refusal (the answer is what it is) or an outage (ask again).
# "google_page": the wrapper led to Google itself - its /sorry rate-limit page (how Google
# throttles a bot: a 302, not a 429), a consent page, a relative Location - never a result.
_OUTAGE_REASONS = ("timeout", "error", "http_429", "http_5xx", "google_page")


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
    a 200 (seen 2026-12-12 from the ECS egress: ~1,200 CAPTCHA / consent pages) or a 401 / 403
    (blocked): ``no_redirect_<code>``. Any other 4xx (404, 410: one dead or expired link) is a
    refusal for that result alone, never an outage (it must not defer a book)."""
    if code == 429:
        return "http_429"
    if code >= 500:
        return "http_5xx"
    if code in _BLOCKED_STATUSES:
        return f"no_redirect_{code}"
    return f"http_{code}"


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
    code = int(getattr(resp, "status_code", 0) or 0)
    if not 300 <= code < 400:
        return "", _status_reason(code)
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


def _say(reason: str, report_outage: bool = True) -> None:
    """A wrapper without a target: an outage (``service_outage``: the answer is not cached) or a
    refusal (counted). ``report_outage`` False (a wrapper read back from an answer cached before
    redirects were resolved: its token may have expired): never an outage, only counted - else
    an old cache entry would mark Google down on every read and defer the book."""
    if report_outage and _is_outage(reason):
        from src.utils import service_outage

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


def unwrap(url: str, report_outage: bool = True) -> str:
    """``url`` itself when it is not a wrapper; else its cleaned target, or "" (said; see
    ``_say`` for ``report_outage``)."""
    if not url or not is_wrapper(url):
        return url
    target, why = _resolve(url)
    if why:
        _say(why, report_outage)
    else:
        from src.utils import service_outage

        service_outage.ok(SERVICE)
    return target


def _targets(wrappers: Sequence[str], report_outage: bool = True) -> Dict[str, str]:
    """Each wrapper's target ("" = none), resolved in parallel within the caller's outage scope."""
    import functools

    one = functools.partial(unwrap, report_outage=report_outage)
    if len(wrappers) == 1:
        return {wrappers[0]: one(wrappers[0])}
    from src.utils.service_outage import OutagePool

    with OutagePool(max_workers=min(_WORKERS, len(wrappers))) as pool:
        return dict(zip(wrappers, pool.map(one, wrappers)))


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
) -> List[Dict[str, Any]]:
    """The results with every wrapper in ``keys`` replaced by its target. A row with a wrapper
    that has no target is dropped - an image row too: its ``page_url`` is the image's source, and
    an image without its source has no provenance. Rows are copied, never changed in place.
    Never raises."""
    rows = [dict(r) for r in results or [] if isinstance(r, dict)]
    wrappers = _wrappers_in(rows, keys)
    if not wrappers:
        return rows
    started = time.monotonic()
    try:
        found = _targets(wrappers, report_outage)
    except (
        Exception
    ) as e:  # noqa: BLE001 - a pool failure: every wrapper row is dropped (said)
        _say("error", report_outage)
        logger.warning("search_redirect: resolving failed (%s)", type(e).__name__)
        found = {}
    out = [row for row in rows if _rewrite(row, keys, found)]
    observe(
        "search_redirect",
        "resolved",
        wrappers=len(wrappers),
        resolved=sum(1 for t in found.values() if t),
        rows_dropped=len(rows) - len(out),
        ms=int((time.monotonic() - started) * 1000),
    )
    return out

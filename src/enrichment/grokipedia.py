"""Shared Grokipedia helpers — used by every entity that enriches from Grokipedia (people,
places, source_section, equipment, people_groups).

- resolve_grokipedia_url(name): turn a name into a Grokipedia /page/ URL (cached, incl.
  negative). Slugs are read whole and encoded as one path segment (grokipedia_page_url);
  returns None otherwise (null-over-fake).
- fetch_grokipedia_article_text(url): the ARTICLE TEXT. Pages are served server-side, so a
  plain GET carries it; only a shell page falls back to fetch_grokipedia_rendered (headless
  Chromium via Playwright, degrading gracefully to None if the browser is absent).
"""

from __future__ import annotations

import logging
import re
import threading
import unicodedata
from typing import Any, Callable, Optional, Tuple
from urllib.parse import urlparse

import requests

from src.utils.http_pool import BROWSER_USER_AGENT
from src.utils.http_text import response_text  # Grokipedia serves undeclared UTF-8
from src.utils import (
    observe as _obs,
)  # late-bound: observe_warn_counted is looked up at call time
from src.utils.observe import observe

logger = logging.getLogger(__name__)

_UA = BROWSER_USER_AGENT
_HEADERS = {"User-Agent": _UA}

# The one home of the Grokipedia URL literals: every module builds/recognises its URLs from these.
GROKIPEDIA_PAGE_PREFIX = "https://grokipedia.com/page/"
GROKIPEDIA_SEARCH_URL = "https://grokipedia.com/search"


def grokipedia_page_url(slug: str) -> Optional[str]:
    """The ``/page/`` URL for a scraped slug, or None. Real slugs carry dots, commas and
    parentheses ("James_M._Gavin"), so instead of an allow-list the slug is percent-encoded as
    ONE path segment: '/', '?', '#', '%' and quotes cannot change the path or add a query.
    Empty, "."/".." and over-long values are rejected."""
    from urllib.parse import quote

    if (
        not slug
        or slug in (".", "..")
        or len(slug) > 300
        or any(ord(c) < 32 for c in slug)
    ):
        return None
    return f"{GROKIPEDIA_PAGE_PREFIX}{quote(slug, safe='_-.,()')}"


def slug_from_page_url(url: str) -> Optional[str]:
    """The (percent-decoded) slug of a Grokipedia ``/page/`` URL, or None for any other URL."""
    from urllib.parse import unquote

    if isinstance(url, str) and url.startswith(GROKIPEDIA_PAGE_PREFIX):
        return unquote(url[len(GROKIPEDIA_PAGE_PREFIX) :])
    return None


_GROKIPEDIA_HOSTS = frozenset({"grokipedia.com", "www.grokipedia.com"})
_PARSE_ERROR = (
    object()
)  # sentinel: the result picker raised (a parser bug, not an outage/miss)


def fetch_search_body(query: str, timeout: int = 20, subject: str = ""):
    """GET the Grokipedia SEARCH page for ``query`` (the one search call every entity uses).
    Returns the decoded body on HTTP 200, else ``search_cache.TRANSIENT`` (non-200, observed).
    Transport errors (requests.RequestException / ValueError, incl. requests.Timeout) are NOT
    caught: each caller decides its retry policy, but must treat them as an outage, not a miss.
    ``subject`` is the entity name, used only in the provenance summary and the alert.
    """
    from src.utils.fetch_provenance import TEXTUAL, recorded_fetch
    from src.utils.search_cache import TRANSIENT

    resp = recorded_fetch(
        "grokipedia",
        GROKIPEDIA_SEARCH_URL,
        kind=TEXTUAL,
        method="GET",
        params={"q": query},
        headers=_HEADERS,
        timeout=timeout,
        allow_redirects=True,
        result_summary_fn=lambda r: f"status={r.status_code} name={subject[:40]!r}",
    )
    final_url = getattr(resp, "url", None)
    final_host = urlparse(
        final_url if isinstance(final_url, str) and final_url else GROKIPEDIA_SEARCH_URL
    ).hostname
    if final_host not in _GROKIPEDIA_HOSTS:
        _obs.observe_warn_counted(
            "grokipedia",
            "redirect_off_host",
            key=(final_host,),
            note=(
                "the Grokipedia search redirected to another host, so its body was NOT used "
                "(retried next run); check whether grokipedia.com moved or is being intercepted"
            ),
            host=str(final_host)[:80],
            name=subject[:60],
        )
        return TRANSIENT
    if resp.status_code != 200:
        observe(
            "grokipedia",
            "transient",
            status="ok",
            http_status=resp.status_code,
            name=subject[:60],
        )
        return TRANSIENT
    return response_text(resp)  # UTF-8: "Dönitz" must match


def resolve_grokipedia_url(name: str, timeout: int = 20) -> Optional[str]:
    """Resolve a name to a Grokipedia /page/ URL (clean-slug only). Cached (incl. negative).
    Returns None on a miss — null-over-fake."""
    return resolve_grokipedia_url_status(name, timeout)[0]


def resolve_grokipedia_url_status(
    name: str,
    timeout: int = 20,
    *,
    namespace: str = "grokipedia_url",
    query: Optional[str] = None,
    pick: Optional[Callable[[str], Optional[str]]] = None,
    min_len: int = 3,
) -> Tuple[Optional[str], bool]:
    """(url, transient): like resolve_grokipedia_url, but tells a transient failure (not
    cached; retry later) apart from a genuine miss (negative-cached).

    Per-entity differences are parameters: ``namespace`` (the search_cache namespace, so each
    entity keeps its own cache keys), ``query`` (default: the name) and ``pick(search_body) ->
    /page/ URL | None`` (default ``first_page_url``; places pass a name-matching picker, the
    stricter behaviour). A cached value is trusted only if it is a /page/ URL this module built
    (a namespace once held page TEXT for some names: that falls through to a live lookup).
    ``min_len`` is the shortest name looked up (places pass 1: "Ry" is a real place).
    A picker that raises is a parser bug: alerted, nothing cached, (None, False).
    """
    if not name or len(name) < min_len:
        return None, False
    from src.utils.search_cache import TRANSIENT, cache_result, get_cached

    cached = get_cached(namespace, name)
    if cached == "NOT_FOUND":
        return None, False
    if isinstance(cached, str) and _is_own_page_url(cached):
        return cached, False

    url = _scrape_grokipedia_url(name, timeout, query=query, pick=pick)
    if url is TRANSIENT:
        # transient failure: don't negative-cache, don't return the sentinel
        return None, True
    if url is _PARSE_ERROR:
        return (
            None,
            False,
        )  # alerted in _scrape; not cached, so it is re-evaluated after a fix
    cache_result(namespace, name, url if url else None)
    return url, False


def _is_own_page_url(url: str) -> bool:
    """True only for a URL grokipedia_page_url would build (slug round-trip)."""
    slug = slug_from_page_url(url)
    return slug is not None and grokipedia_page_url(slug) == url


def _scrape_grokipedia_url(
    name: str,
    timeout: int,
    *,
    query: Optional[str] = None,
    pick: Optional[Callable[[str], Optional[str]]] = None,
):
    """Return a clean /page/ URL, None on a genuine no-match (200 with no match), or
    search_cache.TRANSIENT on a transient failure (non-200 / network error) so the caller does NOT
    negative-cache a one-off outage for 7 days (which would suppress this name corpus-wide).
    """
    from src.utils.search_cache import TRANSIENT

    try:
        body = fetch_search_body(query or name, timeout, subject=name)
    except (requests.RequestException, ValueError) as e:
        observe(
            "grokipedia",
            "transient",
            status="ok",
            err=str(e)[:80],
            name=name[:60],
        )
        return TRANSIENT
    if not isinstance(body, str):  # TRANSIENT (non-200, already observed)
        return TRANSIENT
    if "/page/" not in body:
        return None  # genuine no-match -> OK to negative-cache
    try:
        return (pick or (lambda b: first_page_url(b, name)))(body)
    except (
        Exception
    ) as e:  # noqa: BLE001 - a picker bug must be visible, not a silent outage
        _obs.observe_warn_counted(
            "grokipedia",
            "pick_failed",
            key=(type(e).__name__,),
            note=(
                "the Grokipedia result picker raised: a parser bug, not an outage. Fix the "
                "picker; this name is not cached and is looked up again next run"
            ),
            err=str(e)[:120],
            name=name[:60],
        )
        return _PARSE_ERROR


def _name_tokens(text: str) -> "set[str]":
    """Lower-case ASCII alphanumeric tokens of a name or slug ("James_M._Gavin" -> james, m,
    gavin); a parenthesised disambiguation "(general)" is dropped."""
    text = re.sub(r"\([^)]*\)", " ", text or "")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def slug_matches_name(slug: str, name: str) -> bool:
    """True when the slug is plausibly the page of ``name``: every token of the name is in the
    slug ("James Gavin" -> James_M._Gavin) or every token of the slug is in the name ("M4
    Sherman tank" -> M4_Sherman). "Bruce Clarke" never matches Bruce_Willis."""
    want, got = _name_tokens(name), _name_tokens(slug)
    return bool(want) and bool(got) and (want <= got or got <= want)


def _search_slugs(search_html: str) -> "list[str]":
    """The raw slugs of a Grokipedia SEARCH page: ``data-slug`` values (HTML-unescaped) then the
    percent-decoded ``href="/page/..."`` ones."""
    import html
    from urllib.parse import unquote

    slugs = [html.unescape(s) for s in re.findall(r'data-slug="([^"]+)"', search_html)]
    return slugs + [
        unquote(h) for h in re.findall(r'href="/page/([^"]+)"', search_html)
    ]


def first_page_url(
    search_html: str,
    name: Optional[str] = None,
    matches: Optional[Callable[[str], bool]] = None,
) -> Optional[str]:
    """The first real result's /page/ URL in a Grokipedia SEARCH page, or None. With ``name`` the
    first result whose slug matches the name (``slug_matches_name``): the search ranks other
    people's pages first often, and the first hit is not always the entity. ``data-slug``
    carries the raw slug (HTML-escaped: "A_&amp;_B"); an href is percent-encoded and must be read
    WHOLE (the old [A-Za-z0-9_-]+ cut "/page/James_M._Gavin" to the wrong page "James_M"). The
    page's JS template fragments (' + escHtml(s.slug) + ') are skipped. ``matches(slug)`` replaces the
    name test (a group's page must match ITS names, aliases and expansions: group_page_match).
    """
    for slug in _search_slugs(search_html):
        url = grokipedia_page_url(slug)
        # the page's JS template fragment (' + escHtml(s.slug) + ') has spaces and '+'; real
        # slugs never do (apostrophes are real: "O'Daniel")
        if not url or any(c in slug for c in '" +'):
            continue
        if matches is not None:
            if matches(slug):
                return url
        elif name is None or slug_matches_name(slug, name):
            return url
    return None


# --- Headless-rendered article text --------------------------------------------------------

_MAX_RENDERED_CHARS = 8000  # bound the captured article text
# Chrome/nav chrome that leaks into inner_text("body") on Grokipedia; trimmed from the lead.
_CHROME_PREFIXES = ("⌘K", "Suggest edit", "Sign in", "Contents")


_RENDERED_NS = (
    "grokipedia_rendered"  # search_cache namespace: url -> rendered article text
)


def _cached_rendered(url: str) -> Optional[str]:
    """The text a render of ``url`` gave earlier (any entity, any run), or None."""
    from src.utils.search_cache import get_cached

    try:
        cached = get_cached(_RENDERED_NS, url)
    except Exception as e:  # noqa: BLE001 - no cache: render for real
        _registry_failed("rendered_cache_read", e)
        return None
    return cached if cached and cached != "NOT_FOUND" else None


def _remember_rendered(url: str, text: str) -> None:
    """Keep the rendered text for the registry's own window: ``_grokipedia_dedup_skip`` skips a
    render for that long, so a second entity sharing the page must be answered from this text.
    """
    from src.utils.search_cache import cache_result
    from src.utils.url_registry import RETENTION_DAYS

    try:
        cache_result(_RENDERED_NS, url, text, positive_days=RETENTION_DAYS)
    except Exception as e:  # noqa: BLE001 - the text is still returned
        _registry_failed("rendered_cache_write", e)


def _registry_failed(step: str, e: Exception) -> None:
    _obs.observe_warn_counted(
        "grokipedia",
        "url_registry_failed",
        key=(step, type(e).__name__),
        step=step,
        error=type(e).__name__,
        reason=str(e)[:200],
        note="The url_registry / render cache failed for a Grokipedia page, so the 90-day "
        "cross-entity dedup of renders is not working (pages may be rendered again). Check the "
        "url registry table and the search cache backend",
    )


def _grokipedia_dedup_skip(url: str) -> bool:
    """Return True if this page was fetched within the 90-day window (skip the render)."""
    # Cross-entity / cross-phase dedup: if this exact Grokipedia page was already
    # fetched within the 90-day window (e.g. a different, unmerged person record for the
    # same name already rendered it), skip the expensive Playwright render.
    try:
        from src.utils import url_registry

        if not url_registry.should_fetch_content(url):
            logger.debug(
                "Grokipedia page already searched (<90d) — skip render: %s", url
            )
            return True
    except Exception as e:  # noqa: BLE001 - never block enrichment
        _registry_failed("should_fetch_content", e)
    return False


def _render_grokipedia_text(url: str, timeout_ms: int) -> Optional[str]:
    """Render the page with headless Chromium and return raw article text (or None)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        # Only reached for a SHELL page (articles are served server-side), so a missing browser
        # loses real text: say so once per process, with the action.
        _obs.observe_warn_counted(
            "grokipedia",
            "playwright_missing",
            key=(),
            every=10**9,
            note=(
                "a Grokipedia page needs the headless render but Playwright/Chromium is not "
                "installed in this image; install it (playwright install chromium) or the page's "
                "text stays unavailable (retried each run)"
            ),
            url=url,
        )
        return None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(user_agent=_UA)
                page.goto(url, wait_until="networkidle", timeout=timeout_ms)
                page.wait_for_timeout(1500)  # let late content settle
                # Prefer the article/main body; fall back to the whole page body.
                text = None
                for sel in ("article", "main", "body"):
                    try:
                        if page.query_selector(sel):
                            text = page.inner_text(sel)
                            break
                    except Exception:  # noqa: BLE001
                        continue
            finally:
                browser.close()
    except (
        Exception
    ) as e:  # noqa: BLE001 - render is best-effort; never block enrichment
        _obs.observe_warn_counted(
            "grokipedia",
            "render_failed",
            key=(type(e).__name__,),
            url=url,
            error=type(e).__name__,
            reason=str(e)[:200],
            note="The headless render of a Grokipedia shell page failed, so its text is "
            "unavailable this run (retried next run). If it repeats, check Chromium/Playwright "
            "in the image and grokipedia.com availability",
        )
        return None
    return text


def _finalize_grokipedia(url: str, result: Optional[str]) -> None:
    """Record the fetch so a duplicate (another entity / phase) is skipped for 90 days."""
    try:
        from src.utils import url_registry

        url_registry.finalize_searched(
            url, relevant=bool(result), context="grokipedia", source="grokipedia"
        )
    except Exception as e:  # noqa: BLE001
        _registry_failed("finalize_searched", e)


def fetch_grokipedia_rendered(url: str, timeout_ms: int = 30000) -> Optional[str]:
    """Render a Grokipedia page with headless Chromium (Playwright) and return the article
    text. Grokipedia is a client-side SPA, so a plain HTTP GET returns an empty shell — the
    article text only exists after JavaScript executes, which is what this does.

    GRACEFUL FALLBACK: returns None (never raises) if Playwright or the Chromium browser is
    not installed, or if the render fails/ times out — callers then keep their URL-only
    behavior. Bounded to _MAX_RENDERED_CHARS."""
    if not url:
        return None
    kept = _cached_rendered(url)
    if kept:
        return kept  # an earlier entity/run rendered this page: its text, not a 90-day miss
    if _grokipedia_dedup_skip(url):
        return None

    text = _render_grokipedia_text(url, timeout_ms)

    if not text:
        return None
    cleaned = re.sub(r"\s+", " ", text).strip()
    # Drop a leading run of UI chrome tokens if present.
    for prefix in _CHROME_PREFIXES:
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
    result = cleaned[:_MAX_RENDERED_CHARS] or None
    if result:
        _remember_rendered(url, result)  # before the registry says "done"
    _finalize_grokipedia(url, result)
    return result


# --- Article text (plain GET first) --------------------------------------------------------

_MAX_PAGE_BYTES = 5_000_000  # a Grokipedia article page is ~0.5 MB; bound the parse


def _article_text_from_html(html: str) -> Optional[str]:
    """The ``<article>`` (else ``<main>``) text of a Grokipedia page, whitespace-collapsed;
    None when the page has NO article region (an unrendered shell)."""
    from bs4 import BeautifulSoup  # pinned dependency (beautifulsoup4)

    soup = BeautifulSoup(html, "html.parser")
    region = soup.find("article") or soup.find("main")
    if region is None:
        return None
    # strip non-text INSIDE the region only (its own <header> carries the title/lead): scripts,
    # and interactive chrome - the text-to-speech voice picker ("Ara Eve Leo Sal") and speed
    # pill ("1x") are <button> menus inside the article header
    for tag in region(
        ["script", "style", "noscript", "svg", "button", "select", "form", "nav"]
    ):
        tag.decompose()
    for menu in region.select("[class~=menu]"):
        menu.decompose()
    return re.sub(r"\s+", " ", region.get_text(" ", strip=True)).strip()


def fetch_grokipedia_article_text(url: str, timeout: int = 30, session: Any = None):
    """The ARTICLE TEXT of a Grokipedia ``/page/`` URL, bounded to _MAX_RENDERED_CHARS.

    Grokipedia serves the article server-side, so a plain GET carries it (XChannel-8 E2E: the
    person path sent the SEARCH page's first 5000 chars - <head>, theme script, CSS - to Grok,
    so Grokipedia contributed no biography for any person). Only a page with no article region
    at all (an unrendered shell) falls back to the headless render. Returns None when there is
    no article text, or ``search_cache.TRANSIENT`` on a non-200 / network error (callers must
    not negative-cache that)."""
    from src.utils.search_cache import TRANSIENT

    try:
        from src.utils.fetch_provenance import TEXTUAL, recorded_fetch

        resp = recorded_fetch(
            "grokipedia",
            url,
            kind=TEXTUAL,
            method="GET",
            session=session,
            headers=_HEADERS,
            timeout=timeout,
            allow_redirects=True,
            result_summary_fn=lambda r: f"status={r.status_code}",
        )
    except (requests.RequestException, ValueError) as e:
        observe(
            "grokipedia",
            "transient",
            status="ok",
            err=str(e)[:80],
            url=url,
        )
        return TRANSIENT
    if resp.status_code != 200:
        observe(
            "grokipedia",
            "transient",
            status="ok",
            http_status=resp.status_code,
            url=url,
        )
        return TRANSIENT
    # response_text: Grokipedia's UTF-8 decoded correctly (resp.text mojibakes the en dash of
    # "(March 3, 1895 - July 26, 1993)"); the parse is bounded.
    text = _article_text_from_html(response_text(resp)[:_MAX_PAGE_BYTES])
    if text is None:
        # An unrendered shell. The headless render returns None for "no browser here", "render
        # failed" and "rendered <90d ago" alike - none of which proves there is no article, so
        # it is TRANSIENT (retry next run), never a 7-day negative. Remembered per process so
        # one shell page costs at most one render attempt per run.
        with _shell_lock:
            if url in _SHELL_UNRENDERABLE:
                return TRANSIENT
        text = fetch_grokipedia_rendered(url)
        if not text:
            with _shell_lock:
                if len(_SHELL_UNRENDERABLE) >= _SHELL_MAX:
                    _SHELL_UNRENDERABLE.clear()  # bounded: a retry per URL is the worst case
                _SHELL_UNRENDERABLE.add(url)
            observe(
                "grokipedia",
                "render_unavailable",
                status="ok",
                url=url,
                note="shell page; retried next run",
            )
            return TRANSIENT
    return text[:_MAX_RENDERED_CHARS] or None


_SHELL_UNRENDERABLE: set = (
    set()
)  # shell pages whose render yielded nothing, this process (guarded by _shell_lock, bounded)
_shell_lock = threading.Lock()
_SHELL_MAX = 5000

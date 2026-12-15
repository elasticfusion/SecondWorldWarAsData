"""The document behind a found page (D37-1, D21 section 5a, owner 2026-11-29).

A find is often a landing page: an archive.org item page, a Gutenberg ebook page, a catalogue or
repository record with a PDF link. A reviewer approving the page should see, and get, the document
it leads to. ``find(page_url, html)`` resolves the page to that document without asking Grok, in
order:

1. site-specific: an archive.org item's public PDF / EPUB (its metadata, ``archive_org_access``
   ``download`` only: a lending-library item has no public file); a Gutenberg ebook's EPUB;
2. the page's own metadata: ``<meta name="citation_pdf_url">``, ``<link rel="alternate"
   type="application/pdf|application/epub+zip">``;
3. ``.pdf`` / ``.epub`` links on the page.

From the page (2, 3) only URLs on the page's own host are checked: a hostile page must not choose
which hosts we send requests to.
4. the page URL itself, when it is the document.

An archive.org item page gives only its public files (its own links may be a lending-library
file). At most ``_MAX_CHECKS`` candidates a page and ``MAX_CHECKS_PER_RUN`` a run are checked.

Each candidate is checked reachable with ONE request that reads the headers only (``url_fetch``'s
per-hop SSRF checks and pinned connections, redirects followed hop by hop): an answer of 200 that
is a PDF or EPUB (its content type, or its file name when the type is generic) is the document.
The answer, a page with no document included, is kept 90 days per page URL. A check that could not
run (the host down, rate limited, unreachable) is not kept: the next find of the page looks again.

The result goes on the find as ``document`` (the URL checked and where it redirected, format and
size as the server CLAIMS them - the file is not opened -, whether it is on the page's own site,
how it was found, when it was checked, the page it was found on); the find stays a find of the page
either way. A server error, a block (403) or a rate limit is "not checked", never "no document".
"""

from __future__ import annotations

import logging
import re
import threading
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from src.utils.clock import utc_now_iso
from src.utils.observe import observe, observe_warn_counted

logger = logging.getLogger(__name__)

_CACHE_SOURCE = "document_link_v1"
_TTL_DAYS = 90
_MAX_HTML_CHARS = 2_000_000
_MAX_LINKS = 500  # links read from one page
_MAX_CHECKS = 3  # candidates checked per page (one request each)
MAX_CHECKS_PER_RUN = 1000  # a process: bounds the requests a run can send for documents
_MAX_HINTS = 20  # metadata pointers read from one page
_TIMEOUT_S = 20
FORMATS = {"pdf": "application/pdf", "epub": "application/epub+zip"}
_GENERIC_TYPES = (
    "application/octet-stream",
    "binary/octet-stream",
    "application/x-pdf",
    "application/download",
    "application/force-download",
    "",
)
_ARCHIVE_ITEM = re.compile(r"https://archive\.org/details/([A-Za-z0-9._-]{1,100})/?")
GUTENBERG_EBOOK_BASE = "https://www.gutenberg.org/ebooks"
#: One width for a Gutenberg ebook id, everywhere (page-URL regex, id check, URL parse).
_GUTENBERG_ID_DIGITS = r"[0-9]{1,8}"
_GUTENBERG_EBOOK = re.compile(
    re.escape(GUTENBERG_EBOOK_BASE) + rf"/({_GUTENBERG_ID_DIGITS})/?"
)
_GUTENBERG_ID = re.compile(_GUTENBERG_ID_DIGITS)


def gutenberg_ebook_url(gid: Any) -> str:
    """The canonical Gutenberg ebook page for a numeric id."""
    return f"{GUTENBERG_EBOOK_BASE}/{gid}"


def gutenberg_epub_url(gid: Any) -> str:
    """The EPUB (with images) download URL for a numeric Gutenberg id."""
    return f"{gutenberg_ebook_url(gid)}.epub3.images"


def is_gutenberg_id(gid: Any) -> bool:
    """True for a 1-8 digit numeric Gutenberg id (a bool is never one)."""
    return not isinstance(gid, bool) and bool(_GUTENBERG_ID.fullmatch(str(gid or "")))


def gutenberg_ebook_id(url: str) -> str:
    """The id of a canonical Gutenberg ebook page URL (no trailing slash), or ''."""
    m = re.fullmatch(
        re.escape(GUTENBERG_EBOOK_BASE) + rf"/({_GUTENBERG_ID_DIGITS})", url
    )
    return m.group(1) if m else ""


_FILENAME = re.compile(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", re.IGNORECASE)

Candidate = Tuple[str, str, Optional[int]]  # (url, found_by, pages)


class _Unchecked(Exception):
    """A candidate's host did not answer: the page is looked at again next time."""


class _Links(HTMLParser):
    """Document hints in a page: metadata, alternate links, and ``<a href>`` (linear parser)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: List[str] = []
        self.anchors: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        hint = _hint(tag, a)
        if hint and len(self.meta) < _MAX_HINTS:
            self.meta.append(hint)
        elif tag == "a" and a.get("href") and len(self.anchors) < _MAX_LINKS:
            self.anchors.append(a["href"])


def _hint(tag: str, a: Dict[str, str]) -> str:
    """A metadata pointer to the document: ``citation_pdf_url``, or an alternate PDF/EPUB link."""
    if tag == "meta" and a.get("name", "").lower() == "citation_pdf_url":
        return a.get("content", "")
    rel = a.get("rel", "").lower().split()
    if (
        tag == "link"
        and "alternate" in rel
        and a.get("type", "").lower() in FORMATS.values()
    ):
        return a.get("href", "")
    return ""


def _suffix_format(url: str) -> str:
    path = unquote(urlsplit(url).path).lower()
    return next((f for f in FORMATS if path.endswith("." + f)), "")


def _clean(url: str, base: str) -> str:
    from src.utils.url_hygiene import clean_url

    return clean_url(urldefrag(urljoin(base, (url or "").strip()))[0]) or ""


def _unchecked(why: str, note: str) -> _Unchecked:
    """The ``_Unchecked`` to raise for ``why`` (nothing is kept for the page), after a counted
    warning that says what to do. Counted per cause, not per page."""
    observe_warn_counted(
        "document_link", "unchecked", key=(why,), why=why[:60], note=note
    )
    return _Unchecked(why)


def _site_candidates(page_url: str) -> List[Candidate]:
    """archive.org and Gutenberg: the file the site itself offers for the item."""
    m = _ARCHIVE_ITEM.fullmatch(page_url)
    if (
        m
    ):  # its public files only: the item page's own links may be a lending-library file
        from src.extraction.supplemental_search import fetch_archive_org_metadata

        meta = fetch_archive_org_metadata(m.group(1))
        if meta is None:  # None is an outage ({} is a definite 404: "no document")
            raise _unchecked(
                "archive.org metadata not read",
                "archive.org metadata did not answer (outage or auth); the page is looked at "
                "again next time. Many of these: check archive.org reachability",
            )
        if meta.get("archive_org_access") != "download":
            return []  # borrow-only (lending library) or unknown: no public file
        pages = _int(meta.get("archive_org_pages"))
        return [
            (meta[k], "archive_org_metadata", pages)
            for k in ("pdf_url", "epub_url")
            if meta.get(k)
        ]
    m = _GUTENBERG_EBOOK.fullmatch(page_url)
    if m:
        return [(gutenberg_epub_url(m.group(1)), "gutenberg_ebook", None)]
    return []


def _int(value: Any, limit: int = 1_000_000) -> Optional[int]:
    """A positive whole number below ``limit`` (pages), or None."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if 0 < n < limit else None


_MAX_BYTES = 10**11  # a size claimed beyond this is not believed


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _parsed(html: str) -> _Links:
    parser = _Links()
    try:
        parser.feed((html or "")[:_MAX_HTML_CHARS])
        parser.close()
    except Exception as e:  # noqa: BLE001 - an unreadable page is not "no document"
        raise _unchecked(
            f"page not parsed: {type(e).__name__}",
            "the page's HTML could not be parsed, so it was not judged and is looked at again "
            "next time; if it repeats for many pages check document_link._Links",
        ) from e
    return parser


def _own_site(page_url: str, hrefs: List[str]) -> List[str]:
    """``hrefs`` cleaned, those on the page's own host only."""
    host = _host(page_url)
    return [u for u in (_clean(h, page_url) for h in hrefs) if u and _host(u) == host]


def _document_links(page_url: str, hrefs: List[str]) -> List[str]:
    """The ``.pdf`` / ``.epub`` links of a page to its own site."""
    return [u for u in _own_site(page_url, hrefs) if _suffix_format(u)]


def _page_candidates(page_url: str, html: str) -> List[Candidate]:
    """The page's metadata, then its document links (its own site first), then the URL itself."""
    parser = _parsed(html)
    out: List[Candidate] = [
        (u, "page_metadata", None) for u in _own_site(page_url, parser.meta)
    ]
    out += [(u, "page_link", None) for u in _document_links(page_url, parser.anchors)]
    if _suffix_format(page_url):
        out.append((page_url, "direct", None))
    return out


def candidates(page_url: str, html: str) -> List[Candidate]:
    """Every document candidate for the page, best first, each URL once (cleaned, SSRF-safe)."""
    seen: Dict[str, Candidate] = {}
    site = _site_candidates(page_url)
    page = [] if _ARCHIVE_ITEM.fullmatch(page_url) else _page_candidates(page_url, html)
    for url, how, pages in site + page:
        clean = _clean(url, page_url)
        if clean and clean not in seen:
            seen[clean] = (clean, how, pages)
    return list(seen.values())


def _format_of(url: str, content_type: str, disposition: str) -> str:
    ctype = content_type.split(";")[0].strip().lower()
    for fmt, mime in FORMATS.items():
        if ctype == mime:
            return fmt
    if ctype not in _GENERIC_TYPES:
        return ""  # an HTML page, an image: not a document
    m = _FILENAME.search((disposition or "")[:500])
    return _suffix_format("/" + m.group(1).strip()) if m else _suffix_format(url)


def _answer_code(outcome: str, resp: Any, code: Any) -> Optional[int]:
    """200 when the document answered, None when it is gone (404/410); anything else (unreachable,
    a server error, a block, a rate limit, any other status) raises ``_Unchecked``."""
    if outcome == "gone":
        return None
    if outcome != "ok" or resp is None or code != 200:
        raise _Unchecked(f"{outcome} {code}")
    return 200


def check(url: str) -> Optional[Dict[str, Any]]:
    """The document at ``url`` (headers only), or None when it is not one (gone, not a PDF/EPUB).
    Raises ``_Unchecked`` when the host did not answer."""
    from src.utils import url_fetch

    resp, final, outcome, code = url_fetch._follow_live(  # noqa: SLF001 - one SSRF path
        url_fetch._session(), url, _TIMEOUT_S, read_body=False  # noqa: SLF001
    )
    if _answer_code(outcome, resp, code) != 200 or resp is None:
        return None
    headers = resp.headers or {}
    ctype = str(headers.get("Content-Type", ""))
    fmt = _format_of(final or url, ctype, str(headers.get("Content-Disposition", "")))
    if not fmt:
        return None
    doc = {
        "url": url,
        "format": fmt,
        "bytes": _int(headers.get("Content-Length"), _MAX_BYTES),
        "content_type": ctype[:100],
    }
    if final and final != url:
        doc["resolved_url"] = final
    return doc


_spent: Dict[str, Any] = {"checks": 0, "said": False}
_spent_lock = threading.Lock()


def _spend() -> bool:
    """One more check this run, within ``MAX_CHECKS_PER_RUN`` (said once when spent)."""
    with _spent_lock:
        if _spent["checks"] < MAX_CHECKS_PER_RUN:
            _spent["checks"] += 1
            return True
        first = not _spent.get("said")
        _spent["said"] = True
    if first:
        observe(
            "document_link",
            "budget_spent",
            status="warn",
            checks=MAX_CHECKS_PER_RUN,
            note=(
                "no more finds get their document checked this run (they are checked"
                " on a later run). Many finds: raise "
                "document_link.MAX_CHECKS_PER_RUN"
            ),
        )
    return False


def reset_budget() -> None:
    """A new run's budget (tests; one process is one run)."""
    with _spent_lock:
        _spent.update(checks=0, said=False)


def _checked(url: str) -> Optional[Dict[str, Any]]:
    """``check(url)`` within the run's budget; raises ``_Unchecked`` beyond it."""
    from src.utils.find_queue import clean_for_log

    if not _spend():
        raise _Unchecked("run budget spent")
    try:
        return check(url)
    except _Unchecked as e:
        observe_warn_counted(
            "document_link",
            "unchecked",
            key=(clean_for_log(e, 40),),
            url=clean_for_log(url),
            why=clean_for_log(e, 40),
            note="the candidate's host did not answer; the page is looked at again next time. "
            "Many of these: check the host and the network path",
        )
        raise


def _resolve(page_url: str, html: str) -> Optional[Dict[str, Any]]:
    site_page = _ARCHIVE_ITEM.fullmatch(page_url) or _GUTENBERG_EBOOK.fullmatch(
        page_url
    )
    if not (html or site_page or _suffix_format(page_url)):
        raise _Unchecked(
            "no page to read"
        )  # not kept: a later find of it brings the page
    found = candidates(page_url, html)
    unchecked = False
    for url, how, pages in found[:_MAX_CHECKS]:
        try:
            doc = _checked(url)
        except _Unchecked:
            unchecked = True
            continue
        if doc:
            return {
                **doc,
                "same_site": _host(url) == _host(page_url),  # the link the page gives
                "found_by": how,
                "pages": pages,
                "found_on": page_url,
                "checked_at": utc_now_iso(),
            }
    if unchecked:
        raise _Unchecked("a candidate could not be checked")
    if len(found) > _MAX_CHECKS:
        observe(
            "document_link",
            "not_all_checked",
            status="ok",
            candidates=len(found),
            checked=_MAX_CHECKS,
            note="none of the first was a document",
        )
    return None


def urls_of(doc: Any) -> frozenset:
    """The URLs a document answers to (the one checked, and where it redirected)."""
    if not isinstance(doc, dict):
        return frozenset()
    return frozenset(str(doc[k]) for k in ("url", "resolved_url") if doc.get(k))


def find(page_url: str, html: Any = "") -> Optional[Dict[str, Any]]:
    """The document ``page_url`` leads to (see the module), or None. Never raises. ``html``: the
    page, or a callable giving it (read only when the answer is not kept already)."""
    from src.utils.find_queue import clean_for_log
    from src.utils.search_cache import cached_answer

    if not page_url:
        return None
    try:
        doc = cached_answer(
            _CACHE_SOURCE,
            page_url,
            lambda: _resolve(page_url, str(html() if callable(html) else html)),
            ttl_days=_TTL_DAYS,
        )
    except _Unchecked:
        return None  # not kept: the next find of this page checks again
    except Exception as e:  # noqa: BLE001 - a find never fails for its document
        observe(
            "document_link",
            "failed",
            status="warn",
            page=clean_for_log(page_url),
            err=type(e).__name__,
            note=(
                "the find is queued without its document; many of these: check "
                "document_link and the network path"
            ),
        )
        return None
    if doc:
        observe(
            "document_link",
            "found",
            status="ok",
            page=clean_for_log(page_url),
            format=doc.get("format"),
            by=doc.get("found_by"),
        )
    return doc if isinstance(doc, dict) else None

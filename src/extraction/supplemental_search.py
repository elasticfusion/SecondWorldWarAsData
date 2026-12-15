"""Search for supplemental material URLs using multiple sources."""

import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote


from src.utils import openserp_client
from src.utils.search_cache import cached_answer
from src.grok_client import BatchModeCollecting
from src.utils.observe import observe, observe_warn, observe_warn_counted

logger = logging.getLogger(__name__)


def _answered(service: str, op: str, response: Any) -> bool:
    """True when ``service`` answered (HTTP 200, or a definite non-outage status such as 404).
    403 (blocked) / 408 / 429 / 5xx - and any non-200 from OpenSERP, our own service - is an
    outage: reported through
    service_outage (task 1.2f), so the citation it was for is retried next run instead of being
    recorded as not found online."""
    from src.utils import service_outage

    code = getattr(response, "status_code", 0)
    if code == 200:
        service_outage.ok(service)
        return True
    if service == "openserp" or code in (403, 408, 429) or code >= 500 or not code:
        service_outage.failed(service, op, f"http {code}")
        return False
    return True  # e.g. 404: a definite answer


def _unreachable_status(service: str, op: str, code: Any) -> None:
    """``service`` gave a status that is neither an answer we know nor a listed outage (e.g. 400,
    401, 405): not an answer about the item, so it is an outage and asked again."""
    from src.utils import service_outage

    service_outage.failed(service, op, f"http {code}")


def _unreachable(service: str, op: str, e: Exception) -> None:
    """``service`` could not be reached at all (timeout, DNS, connection): an outage."""
    from src.utils import service_outage

    service_outage.failed(service, op, type(e).__name__)


_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9._-]{1,200}")  # an archive.org item identifier
_LLM_URL_MAX = 500


def _valid_llm_url(url: str) -> bool:
    """An http(s) URL with a host, no whitespace / control characters, bounded length: the LLM's
    reply is untrusted text, not yet a URL."""
    from urllib.parse import urlsplit

    if not url or len(url) > _LLM_URL_MAX or re.search(r"[\s\x00-\x1f\x7f]", url):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def search_archive_org(
    title: str, author: Optional[str] = None, periodical: Optional[str] = None
) -> Optional[str]:
    """
    Search archive.org using advanced search API.

    Returns:
        URL if found, None otherwise
    """
    # Guard: skip titles that are too short, numeric, or clearly primary source citations
    if not title or len(title) < 10 or title.strip().isdigit():
        return None
    if any(
        kw in title.lower()
        for kw in [
            "memo,",
            "ltr,",
            "msg,",
            "jnl,",
            "aar,",
            "tel conv",
            "file ",
            "telecon,",
            "sitrep",
            "rpt,",
            "instrs,",
        ]
    ):
        return None

    from src.utils.search_cache import get_cached

    query_key = f"{title}|{author or ''}|{periodical or ''}"
    cached = get_cached("archive_org", query_key)
    if cached == "NOT_FOUND":
        return None
    if cached:
        return cached

    return _search_and_cache(query_key, title, author, periodical)


def _search_and_cache(
    query_key: str, title: str, author: Optional[str], periodical: Optional[str]
) -> Optional[str]:
    """Ask archive.org and cache the answer; an outage (TRANSIENT) is not cached and reads as
    no result for now (task 1.2f)."""
    from src.utils.search_cache import TRANSIENT, answer_ttl_days, cache_result

    result = _search_archive_org_api(title, author, periodical)
    # TRANSIENT is never cached; a real "nothing found" is kept for the whole answer window
    cache_result("archive_org", query_key, result, negative_days=answer_ttl_days())
    return None if result is TRANSIENT else result


def _search_archive_org_api(
    title: str, author: Optional[str] = None, periodical: Optional[str] = None
) -> Any:
    """Execute archive.org API search: the item URL, None (a genuine miss), or
    ``search_cache.TRANSIENT`` when archive.org did not answer (error / non-200): an outage must
    not be cached as "not on archive.org" for 7 days (task 1.2f)."""
    from src.utils.search_cache import TRANSIENT

    try:
        query = _build_archive_query(title, author, periodical)
        # Search API
        url = f"https://archive.org/advancedsearch.php?q={quote(query)}&fl[]=identifier&fl[]=title&output=json&rows=5"

        from src.utils.fetch_provenance import TEXTUAL, recorded_fetch

        response = recorded_fetch(
            "archive-solr",
            url,
            kind=TEXTUAL,
            method="GET",
            timeout=30.0,
            allow_redirects=True,
            result_summary_fn=lambda r: f"status={r.status_code}",
        )

        if response.status_code == 200:
            _answered("archive_org", "search", response)
            data = response.json()
            docs = data.get("response", {}).get("docs", [])

            if docs:
                identifier = docs[0].get("identifier")
                if identifier and _IDENTIFIER_RE.fullmatch(str(identifier)):
                    result_url = f"https://archive.org/details/{identifier}"
                    logger.info("Found on Archive.org: %s", result_url)
                    return result_url

            return None  # answered, nothing found: a real miss
        _answered("archive_org", "search", response)  # not 200: reported, not cached
        return TRANSIENT
    except Exception as e:
        _unreachable("archive_org", "search", e)  # not cached, retried next run
        return TRANSIENT


_ARCHIVE_TITLE_REJECT_KW = [
    "memo,",
    "ltr,",
    "msg,",
    "jnl,",
    "aar,",
    "tel conv",
    "file ",
    "telecon,",
    "sitrep",
    "rpt,",
    "instrs,",
]


def _archive_title_rejected(title: str) -> bool:
    """True if the title matches a citation-shape keyword (not a real book/periodical title)
    and must be rejected before an archive.org search."""
    return any(kw in title.lower() for kw in _ARCHIVE_TITLE_REJECT_KW)


def _first(value: Any) -> str:
    """A field archive.org may give as a list: its first value, as text."""
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "")


def _append_archive_candidate(doc: dict, out: "list[Dict[str, str]]") -> None:
    """Append one archive.org result as a candidate record (url, title, creator, year), a
    list-valued field read as its values. Skips docs with no identifier. Mutates ``out``.
    """
    identifier = doc.get("identifier")
    if not identifier or not _IDENTIFIER_RE.fullmatch(str(identifier)):
        return  # not an archive.org identifier: never built into a URL
    creator = doc.get("creator") or ""
    out.append(
        {
            "url": f"https://archive.org/details/{identifier}",
            "title": _first(doc.get("title"))[:500],
            "creator": "; ".join(creator if isinstance(creator, list) else [creator])[
                :300
            ],
            "year": _first(doc.get("year") or doc.get("date"))[:40],
        }
    )


def search_archive_org_records(
    title: str,
    author: Optional[str] = None,
    periodical: Optional[str] = None,
    rows: int = 5,
) -> "list[Dict[str, str]]":
    """UP TO ``rows`` archive.org candidates as records (``url``, ``title``, ``creator``,
    ``year``) for the caller to iterate + verify (the NARA-style multi-finding pattern), or to
    match exactly (D37-2). Applies the same citation-shape guards as ``search_archive_org``.
    Never raises."""
    if not title or len(title) < 10 or title.strip().isdigit():
        return []
    if _archive_title_rejected(title):
        return []
    query = _build_archive_query(title, author, periodical)
    # asked once per window, empty answers included (owner 2026-11-20)
    return _as_records(
        cached_answer(
            "archive_org_candidates_v2",  # v2: creator + year (D37-2)
            f"{query}|rows={rows}",
            lambda: _archive_candidates(query, rows),
        )
    )


def search_archive_org_candidates(
    title: str,
    author: Optional[str] = None,
    periodical: Optional[str] = None,
    rows: int = 5,
) -> "list[Tuple[str, str]]":
    """``search_archive_org_records`` as ``(url, title)`` pairs."""
    return _pairs(search_archive_org_records(title, author, periodical, rows))


def _as_pairs(answer: Any) -> "list[Tuple[str, str]]":
    """A stored (url, title) pair list back as pairs (JSON keeps them as lists)."""
    try:
        return [(str(u), str(t)[:500]) for u, t in (answer or [])]
    except (TypeError, ValueError):
        return (
            []
        )  # not a candidate list (a stale or foreign entry): treated as no answer


def _pairs(records: "list[Dict[str, str]]") -> "list[Tuple[str, str]]":
    return [(r["url"], r["title"]) for r in records]


def _as_records(answer: Any) -> "list[Dict[str, str]]":
    """A stored candidate list back as records; anything else (a stale or foreign entry) is
    treated as no answer."""
    if not isinstance(answer, list):
        return []
    out: "list[Dict[str, str]]" = []
    for r in answer:
        if isinstance(r, dict) and r.get("url"):
            out.append(
                {
                    k: str(r.get(k) or "")[:500]
                    for k in ("url", "title", "creator", "year")
                }
            )
    return out


def _archive_candidates(query: str, rows: int) -> "list[Dict[str, str]]":
    """One archive.org advancedsearch call (an outage is reported, and gives [])."""
    out: "list[Dict[str, str]]" = []
    try:
        url = (
            f"https://archive.org/advancedsearch.php?q={quote(query)}"
            f"&fl[]=identifier&fl[]=title&fl[]=creator&fl[]=year&fl[]=date"
            f"&output=json&rows={rows}"
        )
        from src.utils.fetch_provenance import TEXTUAL, recorded_fetch

        response = recorded_fetch(
            "archive-solr",
            url,
            kind=TEXTUAL,
            method="GET",
            timeout=30.0,
            allow_redirects=True,
            result_summary_fn=lambda r: f"status={r.status_code}",
        )
        if _answered("archive_org", "candidates", response):
            docs = response.json().get("response", {}).get("docs", [])
            for doc in docs:
                _append_archive_candidate(doc, out)
    except Exception as e:
        _unreachable("archive_org", "candidates", e)
    return out


def _gutendex_authors(authors: Any) -> "list[str]":
    if not isinstance(authors, list):
        return []
    return [str(a.get("name") or "") for a in authors if isinstance(a, dict)]


def _append_gutenberg_candidate(book: dict, out: "list[Dict[str, str]]") -> None:
    """Append one Gutendex result as a candidate record: its canonical ebook page (built only
    from a numeric Gutenberg id - a Gutendex answer never chooses the host or path), title,
    creator (its authors) and no year (Gutendex gives none). Skips a book with no valid id.
    Mutates ``out`` in place."""
    gid = book.get("id")
    from src.enrichment.document_link import gutenberg_ebook_url, is_gutenberg_id

    if not is_gutenberg_id(gid):
        return
    out.append(
        {
            "url": gutenberg_ebook_url(gid),
            "title": str(book.get("title") or "")[:500],
            "creator": "; ".join(_gutendex_authors(book.get("authors")))[:300],
            "year": "",
        }
    )


def search_gutenberg_records(
    title: str, author: Optional[str] = None
) -> "list[Dict[str, str]]":
    """Gutendex candidates as records (``search_gutenberg_candidates``). Never raises."""
    if not title or len(title) < 4:
        return []
    search_term = title if not author else f"{title} {author}"
    # asked once per window, empty answers included (owner 2026-11-20)
    return _as_records(
        cached_answer(
            "gutendex_candidates_v2",  # v2: authors (D37-2)
            search_term,
            lambda: _gutendex_candidates(search_term),
        )
    )


def search_gutenberg_candidates(
    title: str,
    author: Optional[str] = None,
    openserp_url: str = "http://localhost:7001",  # kept for signature compat; unused
) -> "list[Tuple[str, str]]":
    """Return Project Gutenberg candidates as ``(url, title)`` pairs for iterate + verify, via
    the NATIVE Gutendex API (https://gutendex.com) — NOT OpenSERP. Gutenberg is an independent
    source and must not depend on the OpenSERP service being enabled/running. Mirrors
    ``search_archive_org_candidates`` so the resolver treats every source uniformly. Low hit
    expectation (out-of-copyright literary texts, not WWII operational records) but cheap and
    self-contained. Never raises."""
    return _pairs(search_gutenberg_records(title, author))


def _gutendex_candidates(search_term: str) -> "list[Dict[str, str]]":
    """One Gutendex search (an outage is reported, and gives [])."""
    out: "list[Dict[str, str]]" = []
    try:
        from src.utils.fetch_provenance import TEXTUAL, recorded_fetch

        response = recorded_fetch(
            "gutendex",
            "https://gutendex.com/books",
            kind=TEXTUAL,
            method="GET",
            params={"search": search_term},
            timeout=30.0,
            result_summary_fn=lambda r: f"status={r.status_code}",
        )
        if _answered("gutendex", "candidates", response):
            for book in response.json().get("results", [])[:5]:
                _append_gutenberg_candidate(book, out)
    except Exception as e:
        _unreachable("gutendex", "candidates", e)
    return out


_CORPORATE_AUTHOR_KW = (
    "department",
    "division",
    "admiralty",
    "office",
    "command",
    "staff",
)


def _author_search_term(author: str) -> str:
    """archive.org creator: term — full string for corporate authors, last name for
    personal names ('LastName, First' or 'First LastName')."""
    if any(kw in author.lower() for kw in _CORPORATE_AUTHOR_KW):
        return author
    if "," in author:
        return author.split(",")[0].strip()
    parts = author.split()
    return parts[-1] if len(parts[-1]) > 2 else parts[0]


def _build_archive_query(
    title: str, author: Optional[str], periodical: Optional[str]
) -> str:
    """Build the archive.org advancedsearch query. Parenthesized keywords (not exact
    quotes) because Archive.org metadata titles often differ from citation titles."""
    query_parts = []
    if title:
        words = " ".join(w for w in title.split() if len(w) > 2)
        query_parts.append(f"title:({words})")
    if author:
        query_parts.append(f"creator:({_author_search_term(author)})")
    if periodical:
        query_parts.append(f'"{periodical}"')
    query = " AND ".join(query_parts) if query_parts else title
    return query + " AND mediatype:texts"


def fetch_archive_org_metadata(identifier: str) -> Optional[Dict]:
    """Fetch metadata and PDF link from Archive.org for a given identifier - once per window,
    a missing item included. Three outcomes: the metadata dict; ``{}`` (falsy) for a definite
    404/410 (no such item: an answer, cached); None only for an outage (not cached, asked
    again next run)."""
    from src.utils.search_cache import METADATA_TTL_DAYS

    return cached_answer(
        "archive_org_metadata_v3",  # v3: a missing item is {} (an answer), None is an outage
        identifier,
        lambda: _fetch_archive_metadata(identifier),
        ttl_days=METADATA_TTL_DAYS,  # a fresh upload may still be gaining its files
    )


def _fetch_archive_metadata(identifier: str) -> Optional[Dict]:
    try:
        from src.utils.fetch_provenance import TEXTUAL, recorded_fetch

        resp = recorded_fetch(
            "archive-org",
            f"https://archive.org/metadata/{quote(str(identifier), safe='')}",
            kind=TEXTUAL,
            method="GET",
            timeout=30.0,
            result_summary_fn=lambda r: f"metadata status={r.status_code}",
        )
        if not _answered("archive_org", "metadata", resp):
            return None  # outage: never recorded as an answer
        if resp.status_code in (404, 410):
            return {}  # the item does not exist: a definite answer
        if resp.status_code != 200:
            _unreachable_status("archive_org", "metadata", resp.status_code)
            return None
        return _archive_metadata(identifier, resp.json())

    except Exception as e:
        _unreachable("archive_org", "metadata", e)
        return None


def _archive_metadata(identifier: str, data: Dict) -> Dict:
    """The fields kept from an archive.org metadata answer (None values dropped). Only files anyone
    may download are offered (a lending-library item's PDF is private / encrypted), and
    ``archive_org_access`` says whether the item is fully downloadable (``download``) or borrow-only
    (``borrow``: the Internet Archive lending library) - the owner's licence presumption
    (2026-11-27)."""
    data = data if isinstance(data, dict) else {}
    meta = data.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    files = [f for f in _sane_files(data.get("files")) if _public_file(f)]

    pdf_url = _select_archive_pdf(identifier, files)
    text_formats = _archive_text_formats(identifier, files)

    result = {
        "archive_org_identifier": identifier,
        "archive_org_title": meta.get("title"),
        "archive_org_creator": meta.get("creator"),
        "archive_org_date": meta.get("date"),
        "archive_org_language": meta.get("language"),
        "archive_org_ocr": meta.get("ocr"),
        "archive_org_pages": meta.get("pages") or meta.get("imagecount"),
        "archive_org_access": archive_access(meta, data.get("files")),
    }
    if pdf_url:
        result["pdf_url"] = pdf_url
    _add_text_formats(result, text_formats)
    # Remove None values
    return {k: v for k, v in result.items() if v is not None}


def _add_text_formats(result: Dict, text_formats: Dict) -> None:
    """Record ALL available processing formats (nothing discarded - the human/retrieval can pick
    EPUB even if large). ``text_url``/``text_format`` is only the size-aware DEFAULT
    recommendation, not an exclusive choice."""
    if text_formats.get("epub_url"):
        result["epub_url"] = text_formats["epub_url"]
        result["epub_size"] = text_formats.get("epub_size")
    if text_formats.get("djvu_txt_url"):
        result["djvu_txt_url"] = text_formats["djvu_txt_url"]
    if text_formats.get("text_url"):
        result["text_url"] = text_formats["text_url"]
        result["text_format"] = text_formats["text_format"]


DOWNLOAD, BORROW = "download", "borrow"
# what "fully downloadable" means (owner): a document, a film or a sound recording; an image only when
# it is an original (every item has public derivative images: an item image, an animated GIF)
_DOCUMENT_EXTENSIONS = frozenset(
    "pdf epub djvu mp4 ogv mpeg mpg avi mov mkv webm mp3 ogg flac wav m4a".split()
)
_IMAGE_EXTENSIONS = frozenset("tif tiff jp2 jpg jpeg png gif".split())
# the lending library's DRM copies (public files, but only a borrower can open them)
_DRM_MARKS = ("_encrypted.", "_lcp.")
_DRM_EXTENSIONS = frozenset({"lcpdf"})
_LENDING_COLLECTIONS = frozenset({"inlibrary", "printdisabled", "lendinglibrary"})
_MAX_FILES = 5000  # an item's file list; anything past it is not looked at
_FILE_FIELDS = ("name", "source", "format", "private", "size")


def _sane_files(raw: Any) -> List[Dict[str, str]]:
    """The answer's file entries as plain strings (the answer is third-party data: a file that is
    not an object, or has no string name, is dropped; any other odd value becomes "").
    """
    if not isinstance(raw, list):
        return []
    out = []
    for f in raw[:_MAX_FILES]:
        if isinstance(f, dict) and isinstance(f.get("name"), str):
            clean = {k: f[k] if isinstance(f.get(k), str) else "" for k in _FILE_FIELDS}
            if f.get("private") is not None and not isinstance(f.get("private"), str):
                clean["private"] = "true"  # an odd privacy value: private (fail closed)
            out.append(clean)
    return out


def _public_file(f: Dict[str, str]) -> bool:
    """A file anyone may download and open: not private (any privacy value but empty / false),
    not one of the lending library's DRM copies."""
    name = f["name"].strip().lower()
    return (
        f["private"].strip().lower() in ("", "false", "0")
        and not any(mark in name for mark in _DRM_MARKS)
        and _extension(f) not in _DRM_EXTENSIONS
    )


def archive_access(meta: Any, files: Any) -> Optional[str]:
    """Whether an item is fully downloadable (owner 2026-11-27). ``download`` only when it is
    positively shown: not a lending-library item, no private or encrypted content file, and a
    public document (PDF / EPUB / DjVu), image, film or sound file - a scanned book's public PDF is
    usually a derivative of its raw page images, so either counts. Any other answered item is
    ``borrow`` (not downloadable -> presumed in copyright); None when there is no answer to judge
    (``meta`` empty or not an object). ``files`` is the answer's own file list (third-party data).
    """
    if not isinstance(meta, dict) or not meta:
        return None
    if _too_many(files) or _lending_item(meta):
        return BORROW
    return DOWNLOAD if _fully_public(_sane_files(files)) else BORROW


def _fully_public(files: List[Dict[str, str]]) -> bool:
    """No file is private or a DRM copy (a public item has none: archive.org metadata checked
    2026-11-28), and one is a document / film / sound file or an original image."""
    return all(_public_file(f) for f in files) and any(_evidence(f) for f in files)


def _evidence(f: Dict[str, str]) -> bool:
    ext = _extension(f)
    if ext in _IMAGE_EXTENSIONS:
        return f["source"].strip().lower() == "original"
    return ext in _DOCUMENT_EXTENSIONS


def _too_many(raw: Any) -> bool:
    """More files than ``_sane_files`` keeps: some were not checked, so the item is not shown
    fully downloadable (counted on the answer's own list, before anything is dropped).
    """
    if not isinstance(raw, list) or len(raw) <= _MAX_FILES:
        return False
    observe_warn(
        "archive_org",
        "too_many_files",
        count=len(raw),
        note=(
            f"presumed borrow-only (files past {_MAX_FILES} were not checked); "
            "a reviewer can set the licence by hand"
        ),
    )
    return True


def _lending_item(meta: Dict) -> bool:
    """A lending-library item (borrow-only). An odd value counts as lending (fail closed)."""
    restricted = meta.get("access-restricted-item")
    if not (
        restricted is None
        or restricted is False
        or str(restricted).strip().lower() in ("", "false")
    ):
        return True  # any restriction value but an explicit false
    raw = meta.get("collection")
    if raw is None:
        return False
    names = [raw] if isinstance(raw, str) else raw
    if not isinstance(names, list):
        return True
    return any(not isinstance(c, str) or _lending_collection(c) for c in names)


def _lending_collection(name: str) -> bool:
    return name.strip().lower() in _LENDING_COLLECTIONS


def _extension(f: Dict[str, str]) -> str:
    name = f["name"].strip().lower()
    if name == "__ia_thumb.jpg" or "." not in name:  # every item's public thumbnail
        return ""
    return name.rsplit(".", 1)[-1]


def _dl_url(identifier: str, name: str) -> str:
    # file names are item data (spaces, '#', '?'): quoted, one path segment per part
    return f"https://archive.org/download/{quote(identifier, safe='')}/{quote(name, safe='/')}"


def _select_archive_pdf(identifier: str, files: list) -> Optional[str]:
    """Pick the best PDF: prefer source=original over derivatives (_bw/_text),
    then by size (largest = fullest scan). Deterministic, not file-list order."""
    pdfs = [f for f in files if f.get("name", "").lower().endswith(".pdf")]
    if not pdfs:
        return None

    def _rank(f: dict) -> tuple:
        original = 1 if f.get("source", "").lower() == "original" else 0
        try:
            size = int(f.get("size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        return (original, size)

    best = max(pdfs, key=_rank)
    return _dl_url(identifier, best["name"])


# Size above which an EPUB is *flagged* as large (usually because it carries
# embedded images — photos/maps we WANT). Not a rejection threshold: retrieval is
# human-gated, so a reviewer decides whether to pull a large image-rich EPUB.
_LARGE_EPUB_BYTES = 50 * 1024 * 1024


def _file_size(f: dict) -> int:
    try:
        return int(f.get("size", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _archive_text_formats(identifier: str, files: list) -> Dict:
    """Record ALL available processing formats (nothing discarded) + a default.

    EPUB is preferred as the default when present: pandoc converts it to markdown
    WITH its embedded images (photos/maps), which the raw DjVuTXT lacks entirely.
    DjVuTXT is recorded as the lightweight text-only alternative. A large EPUB is
    flagged (``epub_large``) — not rejected — since size usually means embedded
    images we want, and retrieval is human-gated anyway.
    """
    out: Dict = {}

    epubs = [f for f in files if f.get("name", "").lower().endswith(".epub")]
    epub = max(epubs, key=_file_size) if epubs else None  # richest (most images)
    if epub:
        out["epub_url"] = _dl_url(identifier, epub["name"])
        out["epub_size"] = _file_size(epub)

    txts = [
        f
        for f in files
        if f.get("name", "").lower().endswith("_djvu.txt")
        or f.get("format", "") == "DjVuTXT"
    ]
    if txts:
        out["djvu_txt_url"] = _dl_url(identifier, txts[0]["name"])

    _set_default_text(out, epub)
    return out


def _set_default_text(out: Dict, epub: Optional[dict]) -> None:
    """Set the default processing text: EPUB (with images) if present, else txt."""
    if epub:
        out["text_url"] = out["epub_url"]
        out["text_format"] = (
            "epub_large" if _file_size(epub) > _LARGE_EPUB_BYTES else "epub"
        )
    elif out.get("djvu_txt_url"):
        out["text_url"] = out["djvu_txt_url"]
        out["text_format"] = "djvu_txt"


_AMAZON_HOSTS = ("amazon.com", "www.amazon.com")
_AMAZON_PRODUCT = re.compile(
    r"^/(?:[^/?#\\]+/)?(?:dp|gp/product|exec/obidos/ASIN)/([A-Z0-9]{10})(?:[/?#]|$)"
)


def _clean_listing_text(url: Any) -> bool:
    """A plain, short URL string: no backslash / @ / % and no whitespace or control character."""
    if not isinstance(url, str) or len(url) > 300:
        return False
    if any(c in url for c in ("\\", "@", "%")):
        return False
    return not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)


def _amazon_path(url: str) -> Optional[str]:
    """The URL's path if it is https on exactly amazon.com / www.amazon.com with no userinfo or
    port, else None."""
    from urllib.parse import urlparse

    try:
        parts = urlparse(url)
        plain = (
            not parts.username
            and not parts.password
            and parts.port is None
            and parts.netloc.lower() == (parts.hostname or "")
        )
    except ValueError:
        return None
    ok = parts.scheme == "https" and plain and parts.hostname in _AMAZON_HOSTS
    return parts.path if ok else None


def amazon_listing_url(url: str) -> Optional[str]:
    """The canonical listing URL ``https://www.amazon.com/dp/<ASIN>`` for an Amazon product page,
    else None. Strict, because the result is published and used to build an affiliate link: an
    https URL on exactly amazon.com / www.amazon.com, no userinfo, port, backslash, whitespace or
    control character (a browser reads ``\\`` as ``/``, Python's urlparse does not: the two would
    disagree about the host), and a product path with an ASIN. Everything else - the query string
    (a third party's ``tag=``), fragment, search / review / seller pages - is dropped.
    """
    if not _clean_listing_text(url):
        return None
    path = _amazon_path(url)
    m = _AMAZON_PRODUCT.match(path) if path else None
    return f"https://www.amazon.com/dp/{m.group(1)}" if m else None


def _search_text(value: Optional[str], limit: int = 150) -> str:
    """A title / author for a search query: no quotes, parentheses, or operator characters (the
    text is untrusted book text and must not add ``site:`` / ``-`` terms), capped."""
    text = re.sub(r'["()<>\[\]{}\\|]', " ", str(value or ""))
    text = re.sub(r"(?i)\b(?:site|inurl|intitle|filetype|OR|AND)\b:?", " ", text)
    words = [w.lstrip("-+~") for w in text.split()]  # no exclude / require operators
    return " ".join(w for w in words if w)[:limit].strip()


def search_amazon_candidates(
    title: str,
    author: Optional[str] = None,
    openserp_url: str = "http://localhost:7001",
    limit: int = 5,
) -> "list[Tuple[str, str]]":
    """Amazon listings for a book, as ``(url, title)`` pairs for the caller to verify. A bookseller
    listing is a pointer (to buy, and the source of an affiliate link), NOT a copy: there is no
    expectation of a download. Found through OpenSERP (``site:amazon.com``): Amazon's own pages
    are never fetched, so its terms against scraping are not touched. Asked once per window, an
    empty answer included (``cached_answer``); never raises."""
    title, author = _search_text(title), _search_text(author, 80)
    if len(title) < 4:
        return []
    from src.utils.search_cache import scraped_ttl_days

    return _as_pairs(
        cached_answer(
            "amazon_candidates_v2",  # v2: strict canonical listing URLs
            json.dumps([title, author, limit]),
            lambda: _amazon_candidates(title, author, openserp_url, limit),
            ttl_days=scraped_ttl_days(),  # a scraped engine: empty may mean throttled
        )
    )


def _amazon_candidates(
    title: str, author: Optional[str], openserp_url: str, limit: int
) -> "list[Tuple[str, str]]":
    out: "list[Tuple[str, str]]" = []
    try:
        import time

        from src.utils.fetch_provenance import TEXTUAL, recorded_fetch
        from src.utils.search_query_loader import render_search_queries

        queries = render_search_queries(
            "bibliography", "amazon", title=title, author=author or ""
        )
        time.sleep(
            5
        )  # the OpenSERP politeness gap the other searches keep (a real call only)
        response = recorded_fetch(
            "openserp",
            f"{openserp_client.current_url(openserp_url)}/mega/search",
            kind=TEXTUAL,
            internal=True,  # our OpenSERP service (localhost sidecar or a private IP)
            method="GET",
            params={
                "text": queries[0] if queries else f"{title} site:amazon.com",
                "limit": str(limit * 2),
                "mode": "any",
                "engines": "google,bing,duckduckgo",
            },
            timeout=30.0,
            result_summary_fn=lambda r: f"status={r.status_code}",
        )
        if _answered("openserp", "amazon_search", response):
            from src.utils.search_redirect import unwrap_results

            for r in unwrap_results(response.json().get("results", [])):
                listing = amazon_listing_url(str(r.get("url", "")))
                if listing and listing not in {u for u, _ in out}:
                    out.append((listing, str(r.get("title", ""))[:500]))
                if len(out) >= limit:
                    break
    except Exception as e:
        _unreachable("openserp", "amazon_search", e)
    return out


def search_llm(
    title: str, author: Optional[str] = None, grok_client=None
) -> Optional[str]:
    """
    Search using LLM knowledge.

    Returns:
        URL if found, None otherwise
    """
    if not grok_client:
        return None

    try:
        from src.utils.prompt_loader import render_prompt

        prompt = render_prompt(
            "publication_search", title=title, author=author or "", doc_type="unknown"
        )

        response = grok_client.chat_completion(
            prompt=prompt,
            system_prompt="You are a research librarian. Only provide URLs you are certain about.",
            temperature=0.0,
            use_cache=True,
            cache_type="supplemental_search",
        )

        url = response.strip()
        if url and url != "NOT_FOUND":
            if _valid_llm_url(url):
                logger.info("Found via LLM (unverified, LLM-sourced): %s", url)
                return url  # the caller marks it source "llm" and content-verifies it
            observe_warn_counted(
                "bib",
                "llm_search_bad_url",
                key=("llm_search_bad_url",),
                note="the LLM answered with text that is not a usable http(s) URL; it was "
                "dropped (cached answer: no copy via the LLM for this citation); find the copy by hand if it matters",
                reply=url[:80],
            )

    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:  # noqa: BLE001 - one failed lookup must not stop resolution
        # Visible, not debug: a failing Grok call here silently turns into "no copy found".
        observe(
            "bib",
            "llm_search_failed",
            status="warn",
            err=type(e).__name__,
            note=(
                "this citation was not searched via Grok; check Grok errors in this "
                "task's log (it is retried next Phase 3 run)"
            ),
        )

    return None

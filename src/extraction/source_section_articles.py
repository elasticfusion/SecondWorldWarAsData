"""Grokipedia + Wikipedia ARTICLE fetch for the source_section entity (Phase 2, textual).

Given a derived operation/campaign (e.g. "Battle of the Bulge"), fetch reference articles as
ADDITIVE material:

  * Grokipedia  — best-effort HTML text extraction (no API). Graceful: falls back to
    URL+title only if the scrape yields no clean text. You trust Grokipedia for text.
  * Wikipedia   — bounded article text (lead + section extracts, NOT the whole article) plus
    the full reference list via the ``action=parse`` API.

Each article is captured with full provenance (url, retrieved_at, license) and its own raw
references, provenance-tagged ``wikipedia-reference`` / ``grokipedia-reference``. Promotion of
those references into the first-class ``bibliography`` entity is a BACKLOG item (docs/TODO.md),
NOT done here — they are captured inline, raw.

Media (images/maps) are NOT handled here — that is step 5 (Wikipedia only, first-class
images/map_features records). This module is textual only.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from src.utils.clock import utc_today_iso

logger = logging.getLogger(__name__)

_WIKI_LICENSE = "CC BY-SA 4.0"  # Wikipedia text license (stable, documented)
_MAX_WIKI_TEXT = 6000  # bounded additive text, not the whole article
_MAX_REFERENCES = 200


def _today() -> str:
    return utc_today_iso()


# --- Wikipedia ---------------------------------------------------------------------------


def _strip_html(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"&[a-zA-Z#0-9]+;", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _build_wiki_article_record(
    parse: Dict[str, Any], title: str
) -> Optional[Dict[str, Any]]:
    """Build the article record from a parsed API payload, or None on empty HTML."""
    resolved_title = parse.get("title") or title
    html = (parse.get("text") or {}).get("*", "")
    if not html:
        return None
    extract = _strip_html(html)[:_MAX_WIKI_TEXT] or None
    # externallinks is the article's cited external URLs — the reference list, raw.
    ext_links = parse.get("externallinks") or []
    references: List[Dict[str, Any]] = [
        {"source": "wikipedia-reference", "url": u}
        for u in ext_links[:_MAX_REFERENCES]
        if isinstance(u, str)
    ]
    return {
        "source": "wikipedia",
        "title": resolved_title,
        "url": "https://en.wikipedia.org/wiki/"
        + quote(resolved_title.replace(" ", "_"), safe="_()',:!-.~"),
        "extract": extract,
        "references": references or None,
        "license": _WIKI_LICENSE,
        "retrieved_at": _today(),
    }


def fetch_wikipedia_article(title: str, timeout: int = 20) -> Any:
    """Fetch a Wikipedia article's bounded text + reference list via action=parse.

    Returns {source, title, url, extract, references[], license, retrieved_at}, None on a genuine
    miss (no such page / empty article), or ``search_cache.TRANSIENT`` when Wikipedia could not
    answer (rate limit / block / 5xx / network): not a miss, so the caller must not record it as one.
    """
    if not title:
        return None
    from src.utils.search_cache import TRANSIENT
    from src.utils.wikimedia_client import WIKIPEDIA_API, wikimedia_json_or_transient

    data = wikimedia_json_or_transient(
        "wikipedia",
        WIKIPEDIA_API,
        {
            "action": "parse",
            "page": title,
            "prop": "text|externallinks",
            "redirects": "1",
        },
        title,
        timeout=timeout,
        summary="parse-text",
    )
    if data is TRANSIENT:
        return TRANSIENT
    if data is None:
        return None
    return _build_wiki_article_record(data.get("parse") or {}, title)


# --- Grokipedia (best-effort HTML scrape, no API) ----------------------------------------


def _resolve_grokipedia_page(name: str, timeout: int) -> Tuple[Optional[str], bool]:
    """Resolve an operation name to ``(Grokipedia /page/ URL or None, transient)`` via the shared
    resolver; transient means the resolver could not answer (not a miss)."""
    from src.enrichment.grokipedia import resolve_grokipedia_url_status

    return resolve_grokipedia_url_status(name, timeout=timeout)


def fetch_grokipedia_article(name: str, timeout: int = 20) -> Any:
    """Best-effort Grokipedia article fetch. Returns a record with extracted text when the
    scrape succeeds, else URL+title only (no article text: graceful). None when the name does not
    resolve; ``search_cache.TRANSIENT`` when the resolver or the page fetch could not answer (a
    URL-only record there would be stored as if Grokipedia had no text).
    """
    from src.utils.search_cache import TRANSIENT

    page_url, transient = _resolve_grokipedia_page(name, timeout)
    if transient:
        return TRANSIENT
    if not page_url:
        return None
    # The article is served server-side, so a plain GET carries its text; only a shell page
    # falls back to the headless render.
    from src.enrichment.grokipedia import fetch_grokipedia_article_text

    text = fetch_grokipedia_article_text(page_url, timeout=timeout)
    if text is TRANSIENT:
        return TRANSIENT
    extract = text if isinstance(text, str) and text else None
    return {
        "source": "grokipedia",
        "title": name,
        "url": page_url,
        "extract": extract,  # None -> graceful URL-only capture
        "references": None,  # grokipedia reference extraction not implemented (backlog)
        "license": None,  # null-over-fake: Grokipedia license not asserted
        "retrieved_at": _today(),
    }


def fetch_reference_articles_status(
    operation: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], bool]:
    """Fetch both Grokipedia + Wikipedia articles for a derived operation.

    Returns ``(articles, transient)``. ``transient`` is True when either source could not answer
    (outage / rate limit): the caller must then neither keep ``articles`` nor stamp the section as
    checked, so the next run fetches both again (no partial result is stored twice).
    """
    from src.utils.search_cache import TRANSIENT

    articles: List[Dict[str, Any]] = []
    name = str(operation.get("name") or "")
    wiki_title = str(operation.get("wikipedia_title") or name)
    if not name:
        return articles, False
    transient = False
    for fetch, arg in (
        (fetch_grokipedia_article, name),
        (fetch_wikipedia_article, wiki_title),
    ):
        art = fetch(arg)
        if art is TRANSIENT:
            transient = True
        elif art:
            articles.append(art)
    return articles, transient


def fetch_reference_articles(operation: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The article records of :func:`fetch_reference_articles_status` (possibly empty); a source
    that could not answer contributes nothing. Callers that stamp a gate must use the status form.
    """
    return fetch_reference_articles_status(operation)[0]

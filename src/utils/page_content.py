"""ONE definition of "the page's content" (owner 2026-12-12): the text Grok judges a page on and
the checksum a re-check compares, so a page that only changes its ads, menus, cookie banner or
"related" box is the same page.

The content is the page with its chrome removed (``text_converters.clean_html_soup``: scripts,
styles, nav, header, footer, aside, forms, iframes; the ``main`` / ``article`` region when marked)
and the elements whose class or id marks them as ads or promotions (ad, advert, sponsor, promo,
cookie, newsletter, related), then tags dropped, entities decoded and whitespace collapsed.

The checksum is taken of the page AS FETCHED (class and id still on it: the kept copy has lost
them to the sanitizer's allowlist, so it is never re-read for this checksum). ``CONTENT_SHA_ALGO``
names the definition; a stored checksum of another definition is re-baselined, never compared.
"""

from __future__ import annotations

import html as _html
import re
import unicodedata

from src.utils.hashing import sha256_tagged

CONTENT_SHA_ALGO = "content-v1"
_TAG_RE = re.compile(r"<[^>]*>")
_SPACE_RE = re.compile(r"\s+")
_FP_TAG = "text_fingerprint:v1"


def _text_of(cleaned_html: str) -> str:
    text = _html.unescape(_TAG_RE.sub(" ", cleaned_html))
    return _SPACE_RE.sub(" ", text).strip()


def content_text(html: str) -> str:
    """The page's content text (fail-safe: a page that cannot be parsed gives its whole text,
    said by ``_strip_html_boilerplate``). For the verdict, where some text beats none. At most
    ``html_safety.MAX_PAGE_BYTES`` bytes are parsed."""
    from src.ingestion.text_converters import _strip_html_boilerplate
    from src.utils.html_safety import MAX_PAGE_BYTES

    page = html or ""
    raw = page.encode("utf-8", errors="replace")
    if (
        len(raw) > MAX_PAGE_BYTES
    ):  # the sanitizer's limit: the start of a huge page is judged
        page = raw[:MAX_PAGE_BYTES].decode("utf-8", errors="ignore")
    return _text_of(_strip_html_boilerplate(page, drop_promotions=True))


def content_sha256(html: str) -> str:
    """``sha256:<hex>`` of the page's content text. Strict: a page over ``html_safety``'s size
    limit, or one that cannot be parsed, raises ``PageTooComplex`` (a fallback to the whole text
    would read as a change)."""
    from src.ingestion.text_converters import clean_html_soup
    from src.utils.html_safety import MAX_PAGE_BYTES, PageTooComplex

    size = len((html or "").encode("utf-8", errors="replace"))
    if size > MAX_PAGE_BYTES:
        raise PageTooComplex(f"{size} bytes (limit {MAX_PAGE_BYTES})")
    try:
        cleaned = str(clean_html_soup(html or "", drop_promotions=True))
    except (
        Exception
    ) as e:  # noqa: BLE001 - any parse failure: no checksum, the caller retries
        raise PageTooComplex(f"content not parsed: {type(e).__name__}") from e
    return sha256_tagged(_text_of(cleaned).encode("utf-8"))


def text_fingerprint(text: str) -> str:
    """``sha256:<hex>`` of plain/markdown article text (the text sent to Grok): NFKC-normalised
    and whitespace-collapsed, tagged ``text_fingerprint:v1``, so a spacing or line-break difference
    on a re-fetch is the same fingerprint and an edited article is not. Not HTML: no markup is
    stripped. For a cache key, where the text is already in hand (``content_sha256`` takes HTML).
    """
    flat = _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", text or "")).strip()
    return sha256_tagged(f"{_FP_TAG}\n{flat}")

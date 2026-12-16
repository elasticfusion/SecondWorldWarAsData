"""Licence evidence for a photo (owner 2026-11-23: photos are ASSUMED public domain; this adds what
supports or undermines that assumption, it does not change it).

``licence_evidence(page_url, image_url, licence_text)`` classifies where a photo came from:

* ``us_government`` - the page (or, failing that, the image) is on a ``.mil`` / ``.gov`` host or
  one of the known US-government photo archives (DVIDS, ...). US federal works are public domain.
* ``us_archive`` - the Library of Congress / National Archives (loc.gov, archives.gov): most of
  their photographs are US-government works, but not all, so the evidence says "likely public
  domain, check rights" and nothing stronger.
* ``wikimedia`` - Wikimedia Commons / Wikipedia; ``licence_text`` is the licence the file page
  states (``LicenseShortName``). ``wikimedia_unstated`` when no licence was looked up or the file
  page gave none ("unknown").
* ``book`` - a figure printed in an ingested book (the book's licence is ``licence_text``).
* ``unknown`` - any other site: the assumption stands, nothing supports it.

The result is ``{"basis", "source_domain", "licence_text"?}``, stored on the photo's ``images[]``
entry and on its photo record (``licence_evidence``).

All stored text (licence text, captions) is untrusted page text: ``plain_text`` stores it as plain
text (tags stripped, entities decoded), and every renderer must still escape it.
"""

from __future__ import annotations

import html
import re
import warnings
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

US_GOVERNMENT, US_ARCHIVE, WIKIMEDIA, WIKIMEDIA_UNSTATED, BOOK, UNKNOWN = (
    "us_government",
    "us_archive",
    "wikimedia",
    "wikimedia_unstated",
    "book",
    "unknown",
)
US_ARCHIVE_TEXT = "likely public domain, check rights"
WIKIMEDIA_UNSTATED_TEXT = "no licence stated on the file page, check the file page"
_TEXT_MAX = 200
# hosts (and their subdomains) that are US-government photo sources without a .mil/.gov name
_US_GOV_HOSTS = frozenset({"dvidshub.net", "defense.gov", "history.army.mil"})
# archives that hold US-government works among others (checked BEFORE the .gov suffix)
_US_ARCHIVE_HOSTS = frozenset({"archives.gov", "loc.gov"})
_US_GOV_SUFFIXES = (".mil", ".gov")
_WIKIMEDIA_HOSTS = frozenset(
    {"wikimedia.org", "wikipedia.org", "wikidata.org", "wikimedia.commons"}
)


def plain_text(value: Any, limit: int = _TEXT_MAX) -> Optional[str]:
    """``value`` as plain text for storage: entities decoded, tags stripped (repeated until stable,
    so a double-encoded tag does not survive), whitespace folded, cut to ``limit``; None when
    nothing is left. A licence name or caption comes from a web page and is untrusted.
    """
    from bs4 import BeautifulSoup

    text = str(value or "")
    for _ in range(4):
        with warnings.catch_warnings():
            warnings.simplefilter(
                "ignore"
            )  # bs4 warns for text that looks like a URL/file
            cleaned = BeautifulSoup(html.unescape(text), "html.parser").get_text()
        if cleaned == text:
            break
        text = cleaned
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] or None


def host_of(url: Optional[str]) -> str:
    """The lower-case host of ``url`` ("" when it has none)."""
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _under(host: str, domains: "frozenset[str]") -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _basis_of(host: str) -> str:
    if not host:
        return UNKNOWN
    if _under(host, _US_ARCHIVE_HOSTS):
        return US_ARCHIVE
    if host.endswith(_US_GOV_SUFFIXES) or _under(host, _US_GOV_HOSTS):
        return US_GOVERNMENT
    if _under(host, _WIKIMEDIA_HOSTS):
        return WIKIMEDIA
    return UNKNOWN


def licence_evidence(
    page_url: Optional[str],
    image_url: Optional[str],
    licence_text: Optional[str] = None,
) -> Dict[str, Any]:
    """The licence evidence for a photo found on ``page_url`` (image file ``image_url``). The page
    decides; the image's host is the fallback (a DVIDS image sits on a CDN, its page on
    dvidshub.net). ``licence_text`` is stated only by a Wikimedia file page."""
    page_host, image_host = host_of(page_url), host_of(image_url)
    basis = _basis_of(page_host)
    if basis == UNKNOWN:
        basis = _basis_of(image_host)
    domain = page_host or image_host or None
    out: Dict[str, Any] = {"basis": basis, "source_domain": domain}
    if basis == WIKIMEDIA:
        stated = plain_text(licence_text)
        if stated and stated.lower() != "unknown":
            out["licence_text"] = stated
        else:
            out["basis"] = WIKIMEDIA_UNSTATED
            out["licence_text"] = WIKIMEDIA_UNSTATED_TEXT
    elif basis == US_ARCHIVE:
        out["licence_text"] = US_ARCHIVE_TEXT
    return out


def book_evidence(book: Optional[str], licence: Optional[str]) -> Dict[str, Any]:
    """Licence evidence for a figure printed in a book: the book's own licence statement."""
    out: Dict[str, Any] = {"basis": BOOK, "source_domain": None}
    if book:
        out["source_domain"] = f"book:{book}"[:200]
    if licence:
        out["licence_text"] = plain_text(licence)
    return out


_WIKI_SEGMENT = re.compile(r"[a-z]{2,12}(-[a-z]{2,12})?|commons")


def _commons_name(segs: "list[str]") -> str:
    """The file name in the path of an upload.wikimedia.org image (a thumbnail's is its folder)."""
    index = 5 if len(segs) > 2 and segs[2] == "thumb" else 4
    return segs[index] if len(segs) > index else ""


def _upload_segments(image_url: Optional[str]) -> "list[str]":
    """The path pieces of an ``upload.wikimedia.org/wikipedia/...`` image URL, else ``[]``."""
    parts = urlsplit(str(image_url or ""))
    segs = [seg for seg in parts.path.split("/") if seg]
    ok = (parts.hostname or "").lower() == "upload.wikimedia.org" and len(segs) >= 5
    return segs if ok and segs[0] == "wikipedia" else []


def wikimedia_file_page(image_url: Optional[str]) -> Optional[str]:
    """The Commons file page of an ``upload.wikimedia.org`` image URL (the real page of a photo
    whose search result named only the image), else None. Thumbnails resolve to their original.
    ``/wikipedia/commons/a/ab/Name.jpg`` and ``/wikipedia/commons/thumb/a/ab/Name.jpg/320px-Name.jpg``
    give ``File:Name.jpg``; another wiki's upload (``/wikipedia/en/...``) its own wiki's page.
    """
    segs = _upload_segments(image_url)
    name = _commons_name(segs)
    # the host is built from a path piece, so it must be a wiki name and nothing else
    if not name or not _WIKI_SEGMENT.fullmatch(segs[1]):
        return None
    host = (
        "commons.wikimedia.org" if segs[1] == "commons" else f"{segs[1]}.wikipedia.org"
    )
    return f"https://{host}/wiki/File:{name}"

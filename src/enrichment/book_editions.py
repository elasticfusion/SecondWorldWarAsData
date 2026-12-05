"""Every edition of a cited book we come across, logged on its bibliography record (owner 2026-11-25,
D13-Q4 / D13-Q5).

``editions`` on the record: one entry per edition found, with WHERE it was found (``found_in``):
* ``held``         - the copy we hold (``held_in_corpus``: its format, edition, copyright date);
* ``online``       - an approved online copy (archive.org's item metadata: its title and year);
* ``open_library`` - Open Library's book data (free API): publisher, date, ISBNs, pages, format;
* ``amazon``       - a bookseller listing (a pointer only; Amazon runs when nothing else found anything).

Most cited works predate ISBNs (1970): an ISBN belongs to the edition entry it was found on (a reprint's
ISBN is the reprint's, never the cited edition's). ``cited`` marks the edition whose year is the
citation's publication year, when that is known; nothing is inferred beyond that.

Open Library is matched DETERMINISTICALLY (no Grok): the normalized title must equal the citation's
and the author's surname must be among the work's authors. A citation with no author is not looked up
(generic titles would match the wrong book). A work Open Library splits across several work records
is read from each (capped).
"""

from __future__ import annotations

import logging
import os
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional

from src.utils.text_utils import collapse_text
from src.utils.observe import observe

logger = logging.getLogger(__name__)

HELD, ONLINE, OPEN_LIBRARY, AMAZON = "held", "online", "open_library", "amazon"
OL_BASE = "https://openlibrary.org"
_MAX_WORKS = 3  # Open Library work records read for one citation
_MAX_EDITIONS = 25  # editions read per work
_MAX_ON_RECORD = 60
_YEAR = re.compile(r"\b(1[5-9][0-9][0-9]|20[0-9][0-9])\b", re.ASCII)
_ISBN = re.compile(r"(?:[0-9]{9}[0-9X]|[0-9]{13})", re.ASCII)
_WORK_KEY = re.compile(r"/works/OL[0-9]{1,12}W", re.ASCII)
_EDITION_KEY = re.compile(r"/books/OL[0-9]{1,12}M", re.ASCII)
_INT_FIELDS = frozenset({"year", "pages"})
_LIST_FIELDS = frozenset({"isbn_10", "isbn_13"})


def editions(entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The record's editions list (created when absent)."""
    found = entry.get("editions")
    if not isinstance(found, list):
        found = entry["editions"] = []
    return found


def add(entry: Dict[str, Any], edition: Dict[str, Any]) -> bool:
    """Add one edition (once: the same source URL, else the same ISBN, else the same found_in +
    publisher + year is the same edition). Returns whether it was added; a full list is said.
    """
    listed = editions(entry)
    key = _key(edition)
    if any(_key(e) == key for e in listed):
        return False
    if len(listed) >= _MAX_ON_RECORD:
        observe(
            "bib",
            "editions_full",
            status="ok",
            max=_MAX_ON_RECORD,
            found_in=edition.get("found_in"),
            note="an edition was not logged",
        )
        return False
    listed.append({**edition, "found_at": int(time.time())})
    return True


def _key(e: Dict[str, Any]) -> tuple:
    if e.get("source_url"):
        return ("url", e["source_url"])
    isbns = sorted((e.get("isbn_13") or []) + (e.get("isbn_10") or []))
    if isbns:
        return ("isbn", tuple(isbns))
    return (
        "pub",
        e.get("found_in"),
        e.get("publisher"),
        e.get("year"),
        e.get("edition_name"),
    )


def year_of(text: Any) -> Optional[int]:
    m = _YEAR.search(str(text or ""))
    return int(m.group(1)) if m else None


def mark_cited(entry: Dict[str, Any]) -> None:
    """``cited`` on the editions whose year is the citation's publication year; left unknown (None)
    when either year is unknown, never asserted false without knowing."""
    year = year_of((entry.get("citation") or {}).get("publication_date"))
    for e in editions(entry):
        if e.get("found_in") == AMAZON:
            e["cited"] = False  # a listing is a pointer, never the cited edition
        elif not year or not e.get("year"):
            e["cited"] = None
        else:
            e["cited"] = e["year"] == year


# --- the held copy and an approved online copy ---------------------------------------------------


def from_held(entry: Dict[str, Any]) -> None:
    held = entry.get("held_in_corpus")
    if not isinstance(held, dict):
        return
    add(
        entry,
        _edition(
            HELD,
            None,
            title=held.get("volume"),
            year=year_of(held.get("copyright_date")),
            publish_date=held.get("copyright_date"),
            edition_name=held.get("edition"),
            physical_format=held.get("format"),
        ),
    )


def from_online_copy(entry: Dict[str, Any], url: str, meta: Dict[str, Any]) -> None:
    """An approved online copy's edition, from the item metadata the find brought (archive.org: its
    title and year); nothing when there is none."""
    if not meta or not (meta.get("title") or meta.get("year")):
        return
    add(
        entry,
        _edition(
            ONLINE,
            url,
            title=meta.get("title"),
            year=year_of(meta.get("year")),
            publish_date=meta.get("year"),
        ),
    )


def from_listing(entry: Dict[str, Any], url: str) -> None:
    add(entry, _edition(AMAZON, url))


def _edition(found_in: str, url: Optional[str], **fields: Any) -> Dict[str, Any]:
    """One edition entry: only text for text fields, cleaned (control and direction-override
    characters dropped, whitespace collapsed, capped), ints only where an int belongs; a source URL
    longer than the schema allows is not kept. Third-party data: never trusted for type or shape.
    """
    out: Dict[str, Any] = {
        "found_in": found_in,
        "source_url": url if isinstance(url, str) and len(url) <= 500 else None,
    }
    for k, v in fields.items():
        if k in _INT_FIELDS:
            if type(v) is int:
                out[k] = v
        elif k in _LIST_FIELDS:
            if v:
                out[k] = v
        elif isinstance(v, str) and collapse_text(v, 300):
            out[k] = collapse_text(v, 300)
    return out


# --- Open Library --------------------------------------------------------------------------------


def from_open_library(entry: Dict[str, Any]) -> int:
    """Add the editions Open Library lists for the cited work; returns how many were added. Every
    request is cached (an empty answer too) and recorded; an outage is said (service_outage) and
    nothing is cached for it."""
    if os.environ.get("OPEN_LIBRARY_LOOKUPS", "1") == "0":
        return 0  # switched off (tests)
    citation = entry.get("citation") or {}
    title = _norm_title(citation.get("title") or citation.get("alt_title") or "")
    surname = _surname(citation.get("author"))
    if len(title) < 4 or not surname:
        return 0
    added = 0
    for work in _matching_works(title, surname)[:_MAX_WORKS]:
        for e in _work_editions(work)[:_MAX_EDITIONS]:
            added += add(entry, e)
    observe(
        "bib",
        "open_library",
        status="ok",
        editions_added=added,
    )
    return added


_AUTHOR_KEY = re.compile(r"/authors/OL[0-9]{1,12}A", re.ASCII)
_UNSURE_DATE = re.compile(
    r"[?]|\b(?:c|ca|circa|fl|about|approx|before|after|bc|b\.c)\b\.?", re.I
)


def author_death_date(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The death date of the cited work's author from Open Library's author record, or None:
    {"source": "open_library", "url": the author record, "death_date": "YYYY"}. Deterministic and
    free: the same title + surname match as ``from_open_library``, then the matched work's author
    keys; an author counts only when its name carries the citation's surname. Cached like every
    Open Library call; an outage is said and not cached (``_ol_get``). The date is a match by name:
    the caller must not let it alone decide public domain (copyright_calculator.status_for_sourced).
    """
    if os.environ.get("OPEN_LIBRARY_LOOKUPS", "1") == "0":
        return None  # switched off (tests)
    citation = entry.get("citation") or {}
    title = _norm_title(citation.get("title") or citation.get("alt_title") or "")
    surname = _surname(citation.get("author"))
    if len(title) < 4 or not surname:
        return None
    for work in _matching_works(title, surname)[:_MAX_WORKS]:
        for key in _work_author_keys(work):
            found = _author_death(key, surname)
            if found:
                return found
    return None


def _work_author_keys(work: str) -> List[str]:
    from src.utils.search_cache import cached_answer

    data = cached_answer(
        "open_library_work_v1", work, lambda: _ol_get(f"{work}.json", {}, "work")
    )
    authors = data.get("authors") if isinstance(data, dict) else None
    keys = []
    for a in authors if isinstance(authors, list) else []:
        ref = a.get("author") if isinstance(a, dict) else None
        key = str(ref.get("key") or "") if isinstance(ref, dict) else ""
        if _AUTHOR_KEY.fullmatch(key):
            keys.append(key)
    return keys[:5]


def _author_death(key: str, surname: str) -> Optional[Dict[str, Any]]:
    from src.utils.search_cache import cached_answer

    data = cached_answer(
        "open_library_author_v1", key, lambda: _ol_get(f"{key}.json", {}, "author")
    )
    if not isinstance(data, dict):
        return None
    names = " ".join(str(data.get(f) or "") for f in ("name", "personal_name"))
    if surname not in _norm_title(names).split():
        return None
    year = _death_year(data.get("death_date"))
    if not year:
        return None
    return {"source": "open_library", "url": f"{OL_BASE}{key}.json", "death_date": year}


def _death_year(value: Any) -> Optional[str]:
    """The year of an Open Library death date ("1 January 1960", "1960"), or None unless it holds
    exactly one plain year (not "ca. 1960", "1960?", a range)."""
    text = str(value or "")
    years = _YEAR.findall(text)
    if len(years) != 1 or _UNSURE_DATE.search(text):
        return None
    return years[0]


def _norm_title(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9 ]+", " ", text.lower())
    words = text.split()
    if words and words[0] in ("the", "a", "an"):
        words = words[1:]
    return " ".join(words)


def _surname(author: Any) -> str:
    """The first author's surname: before the comma in "Harrison, Gordon A.", else the last word."""
    first = str((author[0] if isinstance(author, list) and author else author) or "")
    name = first.split(",")[0] if "," in first else first
    words = [w for w in _norm_title(name).split() if len(w) > 1]
    if not words:
        return ""
    return words[0] if "," in first else words[-1]


def _matching_works(title: str, surname: str) -> List[str]:
    """The Open Library work keys whose title and author match the citation's."""
    from src.utils.search_cache import cached_answer

    params = {
        "title": title,
        "author": surname,
        "fields": "key,title,author_name",
        "limit": "10",
    }
    answer = cached_answer(
        "open_library_search_v1",
        f"{title}|{surname}",
        lambda: _ol_get("/search.json", params, "search"),
    )
    docs = answer.get("docs") if isinstance(answer, dict) else None
    if not isinstance(docs, list):
        return []
    found = [_work_key(d, title, surname) for d in docs]
    return [k for k in found if k]


def _work_key(doc: Any, title: str, surname: str) -> str:
    """The work key of a search hit when its title equals ``title`` and ``surname`` is one of its
    authors' names, else ""."""
    if not isinstance(doc, dict):
        return ""
    key = str(doc.get("key") or "")
    same = _norm_title(str(doc.get("title") or "")) == title
    if not (same and _WORK_KEY.fullmatch(key)):
        return ""
    return key if surname in _author_words(doc.get("author_name")) else ""


def _author_words(names: Any) -> List[str]:
    """Every word of a search hit's author names, normalized."""
    if not isinstance(names, list):
        return []
    return " ".join(_norm_title(a) for a in names if isinstance(a, str)).split()


def _publishers(values: Any) -> Optional[str]:
    if not isinstance(values, list):
        return None
    names = [
        collapse_text(p, 300)[:100]
        for p in values[:3]
        if isinstance(p, str) and collapse_text(p, 300)
    ]
    return "; ".join(names) or None


def _from_ol(e: Any) -> Optional[Dict[str, Any]]:
    """One Open Library edition record as an edition entry, or None when it is not one."""
    if not isinstance(e, dict):
        return None
    key = str(e.get("key") or "")
    if not _EDITION_KEY.fullmatch(key):
        return None
    date = e.get("publish_date")
    return _edition(
        OPEN_LIBRARY,
        OL_BASE + key,
        title=e.get("title"),
        publisher=_publishers(e.get("publishers")),
        year=year_of(date) if isinstance(date, str) else None,
        publish_date=date,
        isbn_10=_isbns(e.get("isbn_10")),
        isbn_13=_isbns(e.get("isbn_13")),
        edition_name=e.get("edition_name"),
        physical_format=e.get("physical_format"),
        pages=_pages(e.get("number_of_pages")),
    )


def _work_editions(work: str) -> List[Dict[str, Any]]:
    from src.utils.search_cache import cached_answer

    data = cached_answer(
        "open_library_editions_v1",
        work,
        lambda: _ol_get(
            f"{work}/editions.json", {"limit": str(_MAX_EDITIONS)}, "editions"
        ),
    )
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    return [e for e in (_from_ol(x) for x in entries) if e]


def _pages(value: Any) -> Optional[int]:
    return value if type(value) is int and 0 < value <= 100000 else None


def _isbns(values: Any) -> Optional[List[str]]:
    if not isinstance(values, list):
        return None
    ok = [str(v).replace("-", "").upper() for v in values if isinstance(v, str)]
    ok = [v for v in ok if _ISBN.fullmatch(v)][:5]
    return ok or None


def _ol_get(path: str, params: Dict[str, str], op: str) -> Optional[Dict[str, Any]]:
    """One Open Library request (polite: one per second; redirects not followed), recorded; None
    on an outage, a non-JSON answer included (said, so not cached)."""
    from src.extraction.supplemental_search import _answered, _unreachable
    from src.utils.fetch_provenance import TEXTUAL, recorded_fetch

    time.sleep(1.0)
    try:
        resp = recorded_fetch(
            "open-library",
            OL_BASE + path,
            kind=TEXTUAL,
            method="GET",
            params=params,
            timeout=30.0,
            allow_redirects=False,
            result_summary_fn=lambda r: f"status={r.status_code}",
        )
    except Exception as e:  # noqa: BLE001 - an outage: said, not cached
        _unreachable("open_library", op, e)
        return None
    if not _answered("open_library", op, resp) or resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError as e:  # a broken answer: an outage, asked again next run
        _unreachable("open_library", op, e)
        return None
    return data if isinstance(data, dict) else None

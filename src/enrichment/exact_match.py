"""D37-2 / D37-3 (owner 2026-11-29): an exact match needs no Grok check and no human review, and
once we have the book no other source is searched.

A candidate copy from NARA (with page scans), archive.org or Gutenberg is an EXACT match of a
citation when, with no Grok and no judgement:

* its title is the citation's title - case, punctuation, accents and a leading "The" / "A" / "An"
  ignored; a citation giving only the main title matches the candidate's title before its colon;
* the cited author's surname is among its creators, when the citation names an author;
* its year is the cited year, when the citation gives one (a candidate with no year is not exact);
* (NARA) its record group is the cited record group, which must be known.

and at least one of author, year or record group was cited and matched: a title alone (a short,
generic "Unit History", a series title matching any volume's main title) is never exact. The
title must hold at least ``MIN_LETTERS`` letters. Anything less is a close match: the Grok checks
and a person's review, as before. A candidate's fields come from the source's own catalogue
(archive.org items are uploaded by anyone: the corroborating author or year is what makes a
match exact).

The resolver opens one scope per citation (``watching``); a finder that reads a candidate's fields
``offer``\\ s it, and the first exact one is kept (``found``) with the fields that matched - the
provenance of a resolution no person made. The resolver then stops searching (D37-3).
"""

from __future__ import annotations

import contextlib
import contextvars
import re
import unicodedata
from typing import Any, Dict, Iterator, Optional

_ARTICLES = ("the ", "a ", "an ")
_YEAR = re.compile(r"\b(1[5-9][0-9]{2}|20[0-9]{2})\b")
_CORPORATE = re.compile(
    r"\b(department|division|office|command|staff|army|bureau|ministry|section)\b", re.I
)
_SUFFIX = re.compile(r"^(jr|sr|ii|iii|iv|v|esq|phd|md)$")
MIN_LETTERS = 4

_scope: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "exact_match_scope", default=None
)


def norm(text: Any) -> str:
    """Lower case, no accents, punctuation as spaces, single spaces, no leading article."""
    t = unicodedata.normalize("NFKD", str(text or ""))
    t = "".join(c for c in t if not unicodedata.combining(c)).casefold()
    t = " ".join(re.sub(r"[^0-9a-z]+", " ", t).split())
    for article in _ARTICLES:
        if t.startswith(article):
            return t[len(article) :]
    return t


def title_matches(cited: Any, candidate: Any) -> bool:
    """The citation's title is the candidate's, or its main title (before the colon)."""
    want = norm(cited)
    if want == "unknown" or sum(c.isalpha() for c in want) < MIN_LETTERS:
        return False
    have = str(candidate or "")
    return want in (norm(have), norm(have.split(":", 1)[0]))


def surname(author: Any) -> str:
    """The cited author's surname ("Last, First", "First Last", a "Jr." / "III" ignored); a
    corporate author whole."""
    a = str(author or "").strip()
    if not a:
        return ""
    if _CORPORATE.search(a):
        return norm(a)
    head, _, rest = a.partition(",")
    after = norm(rest).split()
    if rest and not (after and _SUFFIX.match(after[0])):
        return norm(head)  # "Last, First"
    named = [w for w in norm(head).split() if not _SUFFIX.match(w)]
    return named[-1] if named else ""


def year_of(value: Any) -> str:
    m = _YEAR.search(str(value or ""))
    return m.group(1) if m else ""


def cited_fields(entry: Dict[str, Any]) -> Dict[str, Any]:
    """What a candidate must match: the citation's own title (never Grok's expanded one), author,
    year, and the record group known for it."""
    raw = entry.get("citation")
    citation: Dict[str, Any] = raw if isinstance(raw, dict) else {}
    author = citation.get("author")
    if isinstance(author, list):
        author = author[0] if author else ""
    return {
        "title": citation.get("title") or entry.get("title") or "",
        "author": str(author or ""),
        "year": year_of(citation.get("publication_date")),
        "record_group": entry.get("record_group"),
    }


def match(cited: Dict[str, Any], candidate: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The fields that matched when ``candidate`` is an exact match of ``cited``, else None."""
    from src.utils.url_hygiene import scrub

    if not title_matches(cited.get("title"), candidate.get("title")):
        return None
    matched: Dict[str, Any] = {"title": scrub(candidate.get("title"))[:300]}
    who = surname(cited.get("author"))
    if len(who) >= 2:  # an initial alone corroborates nothing
        creators = norm(candidate.get("creator"))
        if not re.search(rf"(^| ){re.escape(who)}( |$)", creators):
            return None
        matched["author"] = who
    if cited.get("year"):
        if year_of(candidate.get("year")) != cited["year"]:
            return None
        matched["year"] = cited["year"]
    if (
        "record_group" in candidate
    ):  # a NARA record: the cited group must be known and its own
        rg = cited.get("record_group")
        if not rg or str(candidate.get("record_group")) != str(rg):
            return None
        matched["record_group"] = rg
    return matched if len(matched) > 1 else None  # a title alone is never exact


@contextlib.contextmanager
def watching(cited: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    """One citation's scope: ``slot["found"]`` gets the first exact candidate offered in it."""
    slot: Dict[str, Any] = {"cited": cited, "found": None}
    token = _scope.set(slot)
    try:
        yield slot
    finally:
        _scope.reset(token)


def matches(candidate: Dict[str, Any]) -> bool:
    """Whether ``candidate`` would be the open scope's exact match (nothing is kept)."""
    slot = _scope.get()
    return (
        bool(slot)
        and slot["found"] is None
        and match(slot["cited"], candidate) is not None
    )


def offer(url: str, source: str, candidate: Dict[str, Any]) -> bool:
    """A finder read ``candidate`` (its fields) at ``url``: True when it is the citation's exact
    match (kept as the scope's find; the first one wins)."""
    slot = _scope.get()
    if slot is None or slot["found"] is not None or not url:
        return False
    matched = match(slot["cited"], candidate)
    if matched is None:
        return False
    slot["found"] = {"url": url, "source": source, "matched": matched}
    return True

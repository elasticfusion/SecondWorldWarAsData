"""The copyright term rule: ONE implementation for every caller (owner 2026-11-25, D10).

Callers: ``determine_license`` (the bibliography resolver, Phase 2 supplemental material),
``supplemental_advanced.determine_copyright_status`` and ``book_metadata.license_for``.

* A term runs to the END of its last calendar year: a work enters the public domain on 1 January of
  the year after (US 17 U.S.C. 305; the life + 70 rule of the UK, EU and Canada works the same way).
  The old code called a term ended IN its last year - a year early, the harmful direction for a
  citation-ready dataset that may publish a text in full.
* United States, a work PUBLISHED before 1978: 95 years from publication (the longest term such a
  work can have: no notice or no renewal ends it earlier, which this rule does not assume). The
  cutoff therefore moves with the current year (in 2026, works published in 1930 or earlier are
  public domain); it was a fixed "before 1928".
* Otherwise (a US work published 1978 or later, or another country): the author's life + the
  country's term (``COPYRIGHT_DURATION``, 70 by default).
* Not known (no publication year for a US pre-1978 work and no death year, a country whose term is
  not in ``COPYRIGHT_DURATION``, or a date that does not read as a year - ``parse_year``): ``unknown``.

Not legal advice: a government work (17 U.S.C. 105), works made for hire, unpublished works and
other national rules are decided elsewhere or by a person (docs/current/core/copyright/).
"""

import logging
import re
from typing import Any, Optional, Tuple

from src.utils.clock import utc_now

logger = logging.getLogger(__name__)

PUBLIC_DOMAIN, COPYRIGHT, UNKNOWN = "public_domain", "copyright", "unknown"
RULE_BASIS = (
    "rule"  # license_origin: the licence is this rule's (a re-run may replace it)
)
# the citation document types that are published works (the bibliography resolver's own lists)
BOOK_TYPES = frozenset({"book", "monograph", "unit history"})
ARTICLE_TYPES = frozenset({"journal article", "periodical", "newspaper article"})
PUBLISHED_TYPES = BOOK_TYPES | ARTICLE_TYPES
# the citation document types that are records an archive holds (the bibliography resolver's
# ARCHIVE_TYPES: ONE list, defined here)
ARCHIVE_TYPES = frozenset(
    {
        "primary source",
        "primary source document",
        "after action report",
        "field order",
        "military message",
        "letter",
        "memo",
        "cable",
        "report",
        "journal",
        "war diary",
    }
)
# ... plus the extractor's "government_document" and "interview"
RECORD_TYPES = ARCHIVE_TYPES | {
    "government_document",
    "government document",
    "interview",
}
US_PUBLISHED_TERM = 95  # years from publication, US works published before 1978
US_LAST_PUBLICATION_TERM_YEAR = 1977
FIRST_YEAR = 1450  # printing: an earlier "year" is not a publication or death year here
_DATE = re.compile(r"([0-9]{4})(?:-[0-9]{2}(?:-[0-9]{2})?)?", re.ASCII)
# A U.S. Government imprint, as a title page or its back prints it (moved here from book_metadata:
# one pattern): the government's printer and its sales agent, a federal history office.
US_GOVERNMENT_IMPRINT = re.compile(
    r"\bsuperintendent of documents\b"
    r"|\b(?:u\.?\s?s\.?\s)?government (?:printing|publishing) office\b"
    r"|\bu\.?\s?s\.?\s?g\.?\s?p\.?\s?o\.?\b"
    r"|\b(?:center|office of the chief|office) of (?:military|air force|naval|army) history\b"
    r"|\bnaval history (?:and heritage command|division)\b|\bnaval historical center\b"
    r"|\bhistory and museums division, headquarters,? u\.?\s?s\.? marine corps\b"
    r"|\bhistorical (?:branch|division)\b[^\n]{0,40}\b(?:marine corps|war department)\b"
    r"|\bcmh pub\b",
    re.IGNORECASE,
)
# ... and, as a citation names a publisher, a U.S. department or service
US_GOVERNMENT_PUBLISHER = re.compile(
    US_GOVERNMENT_IMPRINT.pattern
    + r"|\b(?:dep(?:artmen)?t\.? of the (?:army|navy|air force)|war department|navy department)\b"
    r"|\b(?:u\.?\s?s\.?|united states) (?:army|navy|air force|government|coast guard)\b"
    r"|\b(?:u\.?\s?s\.?|united states) dep(?:artmen)?t\.? of (?:state|defense|war)\b"
    r"|\bnational archives and records administration\b|\bnational archives of the united states\b"
    r"|\b(?:u\.?\s?s\.?|united states) national archives\b|(?-i:\bNARA\b)"
    r"|\bstrategic bombing survey\b|\barmy air forces historical(?: office| division)?\b"
    r"|\boffice of naval records(?: and library)?\b|\bsupt\.? of docs\b\.?"
    r"|\boffice of naval intelligence\b|(?-i:\bONI\b)",
    re.IGNORECASE,
)
# A private reprint or co-publication of a federal work (it can carry a copyright of its own), and a
# copyright notice: beside a government name either means a person decides (shared with the
# title-page rule, book_metadata)
SHARED_IMPRINT = re.compile(
    r"\bin (?:cooperation|association|collaboration|conjunction) with\b"
    r"|\bco-?published\b|\breprint(?:ed)? (?:of|by|from|with)\b",
    re.IGNORECASE,
)
# what may stand beside the federal names in a U.S. Government publisher string
_FEDERAL_IMPRINT_WORDS = frozenset(
    "for sale by the and of printed published washington d c dc u s united states".split()
)
_PRIVATE_PUBLISHING = re.compile(
    r"\bpublished by\b|\bdistributed by\b|\bcopyright\b|©|\(c\)", re.IGNORECASE
)

# Copyright duration by country (years after the author's death)
COPYRIGHT_DURATION = {
    "USA": 70,
    "CAN": 70,
    "GBR": 70,
    "FRA": 70,  # Economic rights; moral rights are perpetual
    "DEU": 70,
}


def parse_death_year(death_date: Optional[str]) -> Optional[int]:
    """Extract year from death date string (YYYY or YYYY-MM-DD)."""
    return parse_year(death_date)


def _year(text: Optional[str]) -> Optional[int]:
    return parse_year(text)


def term_end_year(
    pub_year: Optional[int],
    death_year: Optional[int],
    country: Optional[str],
    published: bool = True,
) -> Tuple[Optional[int], str]:
    """(the LAST year of protection, the rule that gave it), or (None, why it is not known). Not
    decided: a country without a known term (some are longer than 70 years); a US work with no
    publication year (it may be a pre-1978 work on the longer 95-year term); a death year before
    the date (a posthumous work, or a wrong date: other rules apply). ``published`` False: the
    date is a document's own date (an archival record), not a publication - it never starts the
    95-year term, but a death before it still stops the life term."""
    country = country or "USA"
    if (
        published
        and country == "USA"
        and pub_year
        and pub_year <= US_LAST_PUBLICATION_TERM_YEAR
    ):
        return (
            pub_year + US_PUBLISHED_TERM,
            f"published {pub_year} + {US_PUBLISHED_TERM} years",
        )
    why = _life_term_undecided(pub_year, death_year, country, published)
    if why:
        return None, why
    duration = COPYRIGHT_DURATION[country]
    return death_year + duration, f"author death {death_year} + {duration} years"  # type: ignore[operator]


def parse_year(text: Any) -> Optional[int]:
    """The year of a date written YYYY, YYYY-MM or YYYY-MM-DD (ASCII digits), within
    ``FIRST_YEAR`` .. this year; None for anything else - "12-31-1930", "5", "1_9", a range
    "1930-1999", a future year - so an unreadable date is never decided as public domain.
    """
    m = _DATE.fullmatch(str(text or "").strip())
    if not m:
        return None
    year = int(m.group(1))
    return year if FIRST_YEAR <= year <= utc_now().year else None


def _nara_record(material: dict, citation: dict) -> str:
    """The basis when the material is an archival record (not a published work) in a NARA record
    group, else "". Owner 2026-11-27: every record held at NARA is public domain - a U.S. federal
    record (17 U.S.C. 105), a record of a joint command with U.S. participation (RG 331), the
    interviews and studies made by U.S. Army officers (RG 549), or a captured record of a defeated
    enemy (RG 242: outside U.S. copyright). The group is the record's own (``record_group``, or the
    "RG n" its reference names); one inferred from the citation's words by the record-group patterns
    counts only when extraction classified the citation as a record (``RECORD_TYPES``): a book title
    with "Corps" in it is not a NARA record. The basis says which (cited / pattern)."""
    if _published_work(citation):
        return ""
    from src.enrichment import nara_record_groups

    number = nara_record_groups.number_of(material)
    how = material.get("record_group_source") or "cited"
    how = (
        how if how in ("cited", "pattern") else "pattern"
    )  # an odd value: an inference
    if how == "pattern" and not _record_type(citation):
        number = None  # an inferred group counts only for a record (as below)
    if number is None and _record_type(citation):
        number = nara_record_groups.lookup(_citation_words(material, citation))
        how = "pattern"
    if number is None:
        return ""
    return (
        f"Record held at the National Archives (RG {number}, group {how}): public domain "
        "(owner rule 2026-11-27: U.S. federal, joint-command and captured records held by NARA)"
    )


def _record_type(citation: dict) -> bool:
    return str(citation.get("document_type") or "").strip().lower() in RECORD_TYPES


def _citation_words(material: dict, citation: dict) -> str:
    """The citation's own words (its verbatim note, else its title)."""
    try:
        from src.extraction.bibliography import _citation_text

        text = _citation_text(material)
    except Exception as e:  # noqa: BLE001 - the title still says something
        logger.warning(
            "OBSERV license.citation_text_failed err=%s - the record-group lookup used the title "
            "only; check src.extraction.bibliography._citation_text",
            type(e).__name__,
        )
        text = ""
    return str(text or citation.get("title") or "")


def _public_domain_fact(material: dict, citation: dict) -> str:
    """Why the material is public domain by a fact about it, or "": a U.S. Government publisher (a
    government word alone is not one), a copy whose host is Project Gutenberg's, a record held at
    the National Archives (owner 2026-11-27)."""
    if us_government_publisher(citation.get("publisher")):
        return "US Government publication"
    urls = material.get("resource_urls") or []
    if any(_on_gutenberg(url) for url in urls if isinstance(url, str)):
        return "Project Gutenberg"
    return _nara_record(material, citation)


# The licence the deterministic footnote pass used to copy from a HyperWar page onto EVERY work the
# page cited (removed 2026-12-03: "bibliography is not an inheritable license, each item has to be
# judged individually"). Exact texts, so only that pass's stamp is recognised and reset.
_INHERITED_NOTES = "US Government work (US Army CMH / ibiblio hyperwar); public domain."
_INHERITED_BASIS = "US Government work hosted on ibiblio hyperwar (CMH green books)."


def drop_inherited_licence(material: dict, record_id: str = "") -> bool:
    """Reset a licence / copyright status that was copied from the citing HyperWar page (not judged
    for the cited work), so the rule judges the work itself. Either stamp resets both (they were
    written together); a record whose licence has an origin (the rule's, a person's) is never
    touched. True when something was reset."""
    if material.get("license_origin") is not None:
        return False
    status = material.get("copyright_status")
    inherited = material.get("license_notes") == _INHERITED_NOTES or (
        isinstance(status, dict)
        and status.get("determination_basis") == _INHERITED_BASIS
    )
    if not inherited:
        return False
    if (
        material.get("license_notes") == _INHERITED_NOTES
        or material.get("license") == PUBLIC_DOMAIN
    ):
        material.update(license=UNKNOWN, license_notes=None, license_origin=None)
    if (
        isinstance(status, dict)
        and status.get("determination_basis") == _INHERITED_BASIS
    ):
        material["copyright_status"] = None
    from src.utils.url_hygiene import scrub

    logger.info(
        "OBSERV license.inherited_reset id=%s - a licence copied from the citing HyperWar page was "
        "reset; the cited work is judged on its own facts",
        scrub(str(record_id))[:40],
    )
    return True


def _first_edition(material: dict) -> Optional[dict]:
    """The earliest Open Library edition of the cited work with a year."""
    from src.enrichment.book_editions import OPEN_LIBRARY

    best = None
    for e in material.get("editions") or []:
        if not (isinstance(e, dict) and e.get("found_in") == OPEN_LIBRARY):
            continue
        year = e.get("year")
        if type(year) is int and (best is None or year < best["year"]):
            best = e
    return best


def _open_library_facts(material: dict, citation: dict) -> Optional[Tuple[str, str]]:
    """What Open Library's earliest edition says for a book the citation does not date. It decides
    only IN COPYRIGHT: Open Library is matched by title + surname and is user-edited, so a wrong
    work or a stray early year is possible; the true first edition is then the same or later, so
    "still in its term" stays true. It never decides PUBLIC DOMAIN (a US Government publisher or an
    ended term): that stays unknown, noted with the edition for a person to confirm. Amazon listings
    carry no dates and decide nothing. None when Open Library says nothing."""
    first = _first_edition(material) if _undated_book(citation) else None
    if not first:
        return None
    verdict = _edition_verdict(citation, first)
    if verdict:
        from src.utils.url_hygiene import scrub

        logger.info(
            "OBSERV license.open_library verdict=%s year=%s url=%s",
            verdict[0],
            first["year"],
            scrub(str(first.get("source_url") or ""))[:80],
        )
    return verdict


def _undated_book(citation: dict) -> bool:
    doc_type = str(citation.get("document_type") or "").strip().lower()
    return not citation.get("publication_date") and (
        not doc_type or doc_type in BOOK_TYPES
    )


def _edition_verdict(citation: dict, first: dict) -> Optional[Tuple[str, str]]:
    """In copyright by the edition's year, else a public-domain SUGGESTION (unknown), else None."""
    where = f"Open Library edition {first.get('source_url') or ''}".strip()
    status, notes = _by_term(
        {**citation, "publication_date": str(first["year"]), "document_type": "book"}
    )
    gov = us_government_publisher(first.get("publisher"))
    if status == COPYRIGHT and not gov:
        return (
            COPYRIGHT,
            f"{notes}; earliest edition known: {first['year']} ({where})",
        )
    if status != PUBLIC_DOMAIN and not gov:
        return None
    why = (
        "a US Government publisher"
        if gov
        else f"an earliest edition of {first['year']}"
    )
    return (
        UNKNOWN,
        f"Open Library suggests public domain ({why}, {where}); not decided, because the "
        "match is by title and author only. A person confirms the work and its first edition",
    )


def rule_owned(material: dict) -> bool:
    """The licence is this rule's to (re)write: none yet, ``unknown``, or written by this rule
    (``license_origin`` "rule"). A record from before the marker counts only when its notes are
    exactly what the term rule says for its citation today. A licence decided anywhere else (a
    person, the title pages, extraction) is never replaced."""
    current = material.get("license")
    if (
        not current
        or current == UNKNOWN
        or material.get("license_origin") == RULE_BASIS
    ):
        return True
    citation = material.get("citation")
    if "license_origin" in material or not isinstance(citation, dict):
        return False
    status, notes = _by_term(citation)
    legacy = current == status and material.get("license_notes") == notes
    if legacy:
        logger.info("OBSERV license.legacy_rule_licence license=%s", status)
    return legacy


def apply_license(material: dict, record_id: str = "") -> bool:
    """Write this rule's licence onto ``material`` when it is the rule's to write (``rule_owned``);
    a change of a decided licence is logged (a legal status). True when written."""
    if not rule_owned(material):
        return False
    before = material.get("license")
    status, notes = determine_license(material)
    if before and before not in (UNKNOWN, status):
        from src.utils.url_hygiene import scrub

        logger.info(
            "OBSERV license.changed id=%s from=%s to=%s basis=%s",
            scrub(str(record_id))[:40],
            scrub(str(before))[:20],
            status,
            scrub(notes)[:80],
        )
    material.update(license=status, license_notes=notes, license_origin=RULE_BASIS)
    return True


def _archive_org_presumption(material: dict) -> Optional[Tuple[str, str]]:
    """The owner's presumption from the record's APPROVED Internet Archive copies: any fully
    downloadable one -> public domain; else any borrow-only one -> copyright; else None.
    """
    meta = material.get("source_metadata")
    finds = meta.get("findings") if isinstance(meta, dict) else None
    access = {
        f.get("access")
        for f in finds or []
        if isinstance(f, dict)
        and f.get("source") == "archive_org"
        and f.get("verified_by") == "grok+human"
    }
    if "download" in access:
        return (
            PUBLIC_DOMAIN,
            "Fully downloadable from the Internet Archive: presumed public domain "
            "(owner rule 2026-11-27)",
        )
    if "borrow" in access:
        return (
            COPYRIGHT,
            "Not downloadable from the Internet Archive (borrow-only or no public original): "
            "presumed in copyright (owner rule 2026-11-27)",
        )
    return None


def _by_term(citation: dict) -> Tuple[str, str]:
    """The term rule. A date is a publication year only for a PUBLISHED work (a book or an article,
    or one with a publisher): an archival record's date is the document's own (a 1944 memo is not a
    1944 publication), so it never starts the 95-year term."""
    published = _published_work(citation)
    if not (
        citation.get("author_death_date")
        or (published and citation.get("publication_date"))
    ):
        return ("unknown", "Insufficient information for copyright determination")
    _, license_status, notes = calculate_copyright_expiration(
        citation.get("author_death_date"),
        citation.get("publication_country"),
        citation.get("publication_date"),
        published=published,
    )
    return (license_status, notes)


def _published_work(citation: dict) -> bool:
    doc_type = str(citation.get("document_type") or "").strip().lower()
    return doc_type in PUBLISHED_TYPES or bool(
        str(citation.get("publisher") or "").strip()
    )


def _on_gutenberg(url: str) -> bool:
    """The URL's host is Project Gutenberg's: an http(s) URL with no credentials or backslash in
    it (``https://evil.com\\@gutenberg.org`` is evil.com to a browser), host gutenberg.org or a
    subdomain."""
    from urllib.parse import urlparse

    try:
        parts = urlparse(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or "@" in parts.netloc or "\\" in url:
        return False
    return host == "gutenberg.org" or host.endswith(".gutenberg.org")


def us_government_publisher(text: Any) -> bool:
    """A U.S. Government publisher (17 U.S.C. 105): the publisher string is made of federal names
    and nothing else but a US place, a year, "United States" and joining words ("For sale by the
    Supt. of Docs., U.S. G.P.O."; "Washington: Government Printing Office, 1951"). Any other word
    means a private or foreign name is part of it ("Acme Press, distributed by ...", "Association
    of the U.S. Army", "War Department, London", "Navy Department (Royal Navy)"): not decided as a
    federal work - an allow-list by structure, not a list of exceptions."""
    if not isinstance(text, str) or not US_GOVERNMENT_PUBLISHER.search(text):
        return False
    if SHARED_IMPRINT.search(text) or _PRIVATE_PUBLISHING.search(text):
        return False
    rest = US_GOVERNMENT_PUBLISHER.sub(" ", text)
    rest = re.sub(r"\b(?:1[5-9]|20)[0-9]{2}\b", " ", rest)
    if re.search(r"[^A-Za-z0-9.,;:()'\s-]", rest):
        return False  # a symbol (©, &, /...) beside the federal names
    words = re.findall(r"[A-Za-z]+", rest.lower())
    return all(w in _FEDERAL_IMPRINT_WORDS for w in words)


def certainly_protected(
    pub_year: Optional[int], death_year: Optional[int], country: Optional[str] = "USA"
) -> bool:
    """In copyright under the rule AND not possibly public domain early: a US work published
    1931-1963 needed its copyright renewed, and many never were (they are public domain, often on
    Project Gutenberg), so the 95-year term is only a presumption for them."""
    status, _, _ = status_for(pub_year, death_year, country)
    renewal_era = (country or "USA") == "USA" and pub_year and pub_year <= 1963
    return status == COPYRIGHT and not renewal_era


def _life_term_undecided(
    pub_year: Optional[int], death_year: Optional[int], country: str, published: bool
) -> str:
    """Why the life term cannot be applied ("" when it can)."""
    if country not in COPYRIGHT_DURATION:
        return f"No copyright term known for {str(country)[:40]}"
    if country == "USA" and not (published and pub_year):
        return "Publication year unknown (a US work's term depends on it)"
    if not death_year:
        return "Author death date unknown"
    if pub_year and death_year < pub_year:
        return "Author died before the work's date (a posthumous work: not decided)"
    return ""


def status_for(
    pub_year: Optional[int],
    death_year: Optional[int],
    country: Optional[str] = "USA",
    now_year: Optional[int] = None,
    published: bool = True,
) -> Tuple[str, str, Optional[int]]:
    """(public_domain | copyright | unknown, notes, the first public-domain year or None)."""
    now_year = now_year or utc_now().year
    end, rule = term_end_year(pub_year, death_year, country, published)
    if end is None:
        return UNKNOWN, rule, None
    if now_year > end:
        return (
            PUBLIC_DOMAIN,
            f"Copyright ended with {end} ({rule}); public domain from {end + 1}",
            end + 1,
        )
    return COPYRIGHT, f"Copyright runs to the end of {end} ({rule})", end + 1


def us_publication_term_ended(pub_year: int, now_year: Optional[int] = None) -> bool:
    """A US work published in ``pub_year`` (before 1978) is past its 95-year term."""
    end, _ = term_end_year(pub_year, None, "USA")
    return end is not None and (now_year or utc_now().year) > end


def calculate_copyright_expiration(
    author_death_date: Optional[str],
    publication_country: Optional[str],
    publication_date: Optional[str] = None,
    now_year: Optional[int] = None,
    published: bool = True,
) -> Tuple[Optional[int], str, str]:
    """(the first public-domain year or None, license, license_notes)."""
    status, notes, first_pd = status_for(
        _year(publication_date),
        _year(author_death_date),
        publication_country or "USA",
        now_year,
        published,
    )
    return first_pd, status, notes


def determine_license(material: dict) -> Tuple[str, str]:
    """
    Determine license for supplemental material.

    Returns:
        tuple: (license, license_notes)

    Facts first (a U.S. Government publisher, a Project Gutenberg copy, a record held at NARA, a
    copyright term that has ended; for an undated book, Open Library's earliest edition can show it
    is still in copyright, never that it is public domain), then the owner's Internet Archive presumption (2026-11-27): an
    approved archive.org copy anyone can download in full is presumed public domain, one that can
    only be borrowed is presumed in copyright; then the term rule.
    """
    citation = material.get("citation") or {}
    if not isinstance(citation, dict):
        return ("unknown", "Insufficient information for copyright determination")
    fact = _public_domain_fact(material, citation)
    if fact:
        return (PUBLIC_DOMAIN, fact)
    by_term = _by_term(citation)
    if by_term[0] == UNKNOWN:
        by_term = _open_library_facts(material, citation) or by_term
    if by_term[0] == PUBLIC_DOMAIN:
        return by_term
    return _archive_org_presumption(material) or by_term

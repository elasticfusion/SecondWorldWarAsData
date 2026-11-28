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

import re
from datetime import datetime
from typing import Any, Optional, Tuple

PUBLIC_DOMAIN, COPYRIGHT, UNKNOWN = "public_domain", "copyright", "unknown"
# the citation document types that are published works (the bibliography resolver's own lists)
BOOK_TYPES = frozenset({"book", "monograph", "unit history"})
ARTICLE_TYPES = frozenset({"journal article", "periodical", "newspaper article"})
PUBLISHED_TYPES = BOOK_TYPES | ARTICLE_TYPES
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
    return year if FIRST_YEAR <= year <= datetime.now().year else None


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
    now_year = now_year or datetime.now().year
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
    return end is not None and (now_year or datetime.now().year) > end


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
    """
    citation = material.get("citation") or {}
    if not isinstance(citation, dict):
        return ("unknown", "Insufficient information for copyright determination")

    # a U.S. Government publisher (a government word alone is not one)
    if us_government_publisher(citation.get("publisher")):
        return ("public_domain", "US Government publication")

    # Gutenberg.org materials: the copy's host is Project Gutenberg's
    urls = material.get("resource_urls") or []
    if any(_on_gutenberg(url) for url in urls if isinstance(url, str)):
        return ("public_domain", "Project Gutenberg")
    return _by_term(citation)

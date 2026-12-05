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
* A work published on or after 1 Jan 1978 is in copyright, whatever its country (owner 2026-12-04).
* A FOREIGN work published before 1978 (US law applies to every work: the site is served from the US):
  protected in the US only when its country is a Berne (or WTO) member AND the work was still
  protected at home on 1 Jan 1996 (URAA, 17 U.S.C. 104A); then 95 years from publication, else public
  domain. The countries, their membership and their 1996 home term are DATA:
  ``config/copyright_jurisdictions.yaml`` (a new country is a new row, no code change). A missing or
  unlisted country, or a non-member, is ``unknown`` plus one counted alert naming it.
* An UNPUBLISHED archival record: author's life + 70; no death date: 120 years from creation.
* Exceptions (public domain): see ``citation_exception`` / ``_public_domain_fact``.
* Not known (see the notes of each case): ``unknown``, never public domain.

Not legal advice: a government work (17 U.S.C. 105), works made for hire, unpublished works and
other national rules are decided elsewhere or by a person (docs/current/core/copyright/).
"""

import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from src.utils.clock import utc_now
from src.utils.observe import observe, observe_error, observe_warn_counted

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

JURISDICTIONS_FILE = (
    Path(__file__).resolve().parents[2] / "config" / "copyright_jurisdictions.yaml"
)
JURISDICTIONS_TABLE = "config/copyright_jurisdictions.yaml"
US_PUBLICATION_RULE_YEAR = 1978  # published on or after 1 Jan 1978: in copyright
URAA_YEAR = (
    1996  # a foreign work must have been protected at home on 1 Jan of this year
)
UNPUBLISHED_LIFE_TERM = 70
UNPUBLISHED_CREATION_TERM = 120
RENEWAL_ERA = (
    1931,
    1963,
)  # US works needing renewal: presumed renewed (NYPL data not checked)


def _norm_country(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


@lru_cache(maxsize=1)
def _jurisdictions() -> Tuple[Dict[str, dict], Dict[str, str]]:
    """({ISO alpha-3: row}, {normalised code / name / alias: code}) from the jurisdictions file.
    Empty (and ONE error) when the file is missing or unusable: every country is then unknown.
    """
    import yaml

    try:
        doc = yaml.safe_load(JURISDICTIONS_FILE.read_text(encoding="utf-8")) or {}
        rows = {
            str(k).upper(): v
            for k, v in (doc.get("countries") or {}).items()
            if isinstance(v, dict)
        }
    except Exception as e:  # noqa: BLE001 - said once; no country is then decided
        observe_error(
            "copyright_calculator",
            "jurisdictions_unusable",
            note=f"restore {JURISDICTIONS_TABLE} (a YAML mapping 'countries'); no foreign work is "
            "judged until it loads",
            err=type(e).__name__,
        )
        return {}, {}
    index: Dict[str, str] = {}
    for code, row in rows.items():
        names = [code, row.get("name"), *(row.get("aliases") or [])]
        for name in names:
            if name:
                index.setdefault(_norm_country(name), code)
    return rows, index


def country_code(country: Any) -> Optional[str]:
    """The table's ISO alpha-3 key for a citation's country text (code, name or alias), or None.
    No alert: ``_resolve_country`` alerts."""
    return _jurisdictions()[1].get(_norm_country(country))


def _resolve_country(country: Any) -> Tuple[Optional[str], str]:
    """(code, "") for a listed country, else (None, why) after ONE counted alert per country."""
    if not str(country or "").strip():
        observe_warn_counted(
            "copyright_calculator",
            "country_missing",
            key=("missing",),
            note="a citation has no publication_country, so its copyright is unknown (the old "
            "default to USA is gone): fill the country on the citation (extraction/enrichment)",
        )
        return None, "Publication country unknown"
    code = country_code(country)
    if code is None:
        shown = str(country).strip()[:40]
        observe_warn_counted(
            "copyright_calculator",
            "country_not_in_table",
            key=("country", _norm_country(country)[:40]),
            note=f"country {shown!r} has no row in {JURISDICTIONS_TABLE}: add one (name, "
            "berne_member_since, wto, home_term_1996); its works stay unknown until then",
            country=shown,
        )
        return None, f"No copyright rule for country {shown}"
    return code, ""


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
    """(the LAST year of protection, the rule that gave it), or (None, why it is not known or why
    there is no end to speak of). Kept for callers that only need a term end."""
    status, notes, first_pd = status_for(
        pub_year, death_year, country, now_year=utc_now().year, published=published
    )
    if first_pd is None:
        return None, notes
    return first_pd - 1, notes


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
    if published_work(citation):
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
        observe(
            "license",
            "citation_text_failed",
            status="warn",
            err=type(e).__name__,
            note=(
                "the record-group lookup used the title only; check "
                "src.extraction.bibliography._citation_text"
            ),
        )
        text = ""
    return str(text or citation.get("title") or "")


# A government body or armed force as publisher or author, ANY country (owner policy 2026-12-04:
# "government documents from any government are public domain" - project policy, not law).
# The body name must BE the field or START it (a word inside a company name is not a body), from a
# closed list of government nouns.
_MINISTRY_OF = (
    r"(?:defen[cs]e|war|information|foreign affairs|external affairs|the interior|home security"
    r"|home affairs|air|aircraft production|supply|shipping|war transport|economic warfare|food"
    r"|labou?r|health|agriculture|finance|justice|education|national defen[cs]e|the navy|marine"
    r"|national security|colonies|propaganda|public information|the army|the air force)"
)
_GOVERNMENT_BODY_START = re.compile(
    r"(?:the\s+)?(?:"
    rf"ministry of {_MINISTRY_OF}\b|air ministry\b|war office\b|admiralty\b|foreign office\b"
    r"|cabinet office\b|war department\b|navy department\b"
    r"|minist[eè]re\b|\w*ministerium\b|ministerio\b|ministero\b|ministerie\b"
    r"|oberkommando\b|generalstab\b|general staff\b|wehrmacht\b"
    r"|headquarters,?\s+(?:[\w.\-]+\s+){0,4}(?:army|army group|air force|navy|corps|division|fleet)\b"
    r"|department of (?:state|defen[cs]e|war|the (?:army|navy|air force))\b"
    r"|government (?:printing|publishing) office\b|(?:queen|king)'s printer\b"
    r"|(?-i:(?:OKW|OKH|OKL|OKM)\b)"
    r")",
    re.IGNORECASE,
)
# Her / His Majesty's Stationery Office (HMSO) was the Crown's printer until its 1996 privatisation;
# "The Stationery Office" (TSO) since is a commercial publisher
_STATIONERY_OFFICE = re.compile(
    r"(?:the\s+|(?:her|his)\s+majesty'?s\s+)?stationery office\b|hmso\b", re.IGNORECASE
)
STATIONERY_OFFICE_PRIVATISED = 1996
# a commercial or private name: never a government body, whatever it starts with
_COMMERCIAL_BODY = re.compile(
    r"\b(?:ltd|limited|inc|incorporated|corp|corporation|llc|gmbh|records|network|press|"
    r"productions?|music|publishing|publishers|books|foundation|association|society|institute|"
    r"university|museum|council|league|club)\b",
    re.IGNORECASE,
)
GOVERNMENT_POLICY = (
    "Government document: public domain by project policy (owner: documents of any government "
    "or its armed forces are treated as public domain; a policy, not a statement of law)"
)
PHOTO_TYPES = frozenset({"photograph", "photo", "photographs", "image"})
PHOTO_YEARS = (1939, 1945)
US_PHOTOGRAPHER = re.compile(
    r"\bsignal corps\b|\barmy air forces?\b|(?-i:\bAAF\b)|\b(?:u\.?\s?s\.?|united states) "
    r"(?:army|navy|marine corps|coast guard)\b|\boffice of war information\b|(?-i:\bOWI\b)"
    r"|\bofficial (?:u\.?\s?s\.? )?(?:army|navy|marine|coast guard)\b",
    re.IGNORECASE,
)


def _names(citation: dict, *fields: str) -> str:
    """The text of the named citation fields (strings or lists of strings), joined."""
    parts = []
    for f in fields:
        v = citation.get(f)
        parts.extend(v if isinstance(v, list) else [v])
    return " ; ".join(p for p in parts if isinstance(p, str))


def _government_body(field: str, pub_year: Optional[int]) -> bool:
    """One publisher / author string IS (or starts with) a government body, and no commercial or
    private name is part of it. The Stationery Office counts only before its 1996 privatisation.
    """
    field = field.strip()
    if not field or _COMMERCIAL_BODY.search(field):
        return False
    if _STATIONERY_OFFICE.match(field):
        return bool(pub_year and pub_year < STATIONERY_OFFICE_PRIVATISED)
    return bool(_GOVERNMENT_BODY_START.match(field))


def _government_document(citation: dict) -> bool:
    """A government author or publisher (see ``_government_body``). The extractor's
    document_type "government_document" is a claim, not evidence: it adds nothing without a
    government author / publisher (or a NARA record, decided before this)."""
    publisher = str(citation.get("publisher") or "")
    if SHARED_IMPRINT.search(publisher) or _PRIVATE_PUBLISHING.search(publisher):
        publisher = ""  # a private reprint or co-publication: a person decides
    year = parse_year(citation.get("publication_date"))
    fields = [publisher, *_names(citation, "author").split(" ; ")]
    return any(_government_body(f, year) for f in fields)


def _us_wartime_photo(citation: dict) -> bool:
    """A 1939-1945 photograph whose record names a US military / government photographer (author,
    photographer, credit or publisher; never the title: "U.S. Army troops on Omaha" says what the
    picture shows, not who took it)."""
    doc_type = str(citation.get("document_type") or "").strip().lower()
    year = parse_year(citation.get("publication_date"))
    if (
        doc_type not in PHOTO_TYPES
        or not year
        or not PHOTO_YEARS[0] <= year <= PHOTO_YEARS[1]
    ):
        return False
    return bool(
        US_PHOTOGRAPHER.search(
            _names(citation, "author", "photographer", "credit", "publisher")
        )
    )


def citation_exception(citation: dict) -> str:
    """Why the citation is public domain whatever its dates (project policy), or "": a US
    Government publisher; a 1939-1945 photo by a US military/government photographer when the
    record shows it; a document of any government or its armed forces."""
    if us_government_publisher(citation.get("publisher")):
        return "US Government publication"
    if _us_wartime_photo(citation):
        return (
            "Wartime photograph (1939-1945) by a US military/government photographer: a US "
            "Government work (17 U.S.C. 105)"
        )
    return GOVERNMENT_POLICY if _government_document(citation) else ""


def _public_domain_fact(material: dict, citation: dict) -> str:
    """Why the material is public domain by a fact about it, or "": a U.S. Government publisher (a
    government word alone is not one), a copy whose host is Project Gutenberg's, a record held at
    the National Archives (owner 2026-11-27), then the project-policy exceptions
    (``citation_exception``)."""
    if us_government_publisher(citation.get("publisher")):
        return "US Government publication"
    urls = material.get("resource_urls") or []
    if any(_on_gutenberg(url) for url in urls if isinstance(url, str)):
        return "Project Gutenberg"
    return _nara_record(material, citation) or citation_exception(citation)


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

    observe(
        "license",
        "inherited_reset",
        status="ok",
        id=scrub(str(record_id))[:40],
        note=(
            "a licence copied from the citing HyperWar page was reset; the cited "
            "work is judged on its own facts"
        ),
    )
    return True


def drop_unsourced_unknown_death(material: dict, record_id: str = "") -> bool:
    """Clear a ``copyright_status`` written with author_death_date "UNKNOWN" and NO
    ``death_date_source``: before 2026-12-04 a Grok error was stored as that "answer", and it cannot
    be told from a real unknown, so the death date is asked again. A real unknown now carries its
    source, so it is not asked twice. True when cleared."""
    status = material.get("copyright_status")
    if not (
        isinstance(status, dict)
        and str(status.get("author_death_date") or "").upper() == "UNKNOWN"
        and not status.get("death_date_source")
    ):
        return False
    material["copyright_status"] = None
    from src.utils.url_hygiene import scrub

    observe(
        "license",
        "unknown_death_reasked",
        status="ok",
        id=scrub(str(record_id))[:40],
        note=(
            "a copyright_status with an unsourced UNKNOWN death date was cleared; "
            "the lookup runs again"
        ),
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

        observe(
            "license",
            "open_library",
            status="ok",
            verdict=verdict[0],
            year=first["year"],
            url=scrub(str(first.get("source_url") or ""))[:80],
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
        observe(
            "license",
            "legacy_rule_licence",
            status="ok",
            license=status,
        )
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

        observe(
            "license",
            "changed",
            status="ok",
            id=scrub(str(record_id))[:40],
            from_=scrub(str(before))[:20],
            to=status,
            basis=scrub(notes)[:80],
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
    or one with a publisher). An archival record's date is the document's own creation date (a 1944
    memo is not a 1944 publication): it never starts the 95-year term, the record is judged as
    unpublished (life + 70, else 120 years from creation). A citation that is neither a published
    work nor a known record type decides nothing."""
    published = published_work(citation)
    date, death = citation.get("publication_date"), citation.get("author_death_date")
    insufficient = ("unknown", "Insufficient information for copyright determination")
    if not (death or date) or not (published or _record_type(citation)):
        return insufficient
    _, license_status, notes = calculate_copyright_expiration(
        death, citation.get("publication_country"), date, published=published
    )
    return (license_status, notes)


def published_work(citation: dict) -> bool:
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
    renewal_era = (
        country_code(country) == "USA"
        and pub_year
        and RENEWAL_ERA[0] <= pub_year <= RENEWAL_ERA[1]
    )
    return status == COPYRIGHT and not renewal_era


def _ended(end: int, now_year: int, rule: str) -> Tuple[str, str, Optional[int]]:
    """(status, notes, first public-domain year) of a term whose last protected year is ``end``."""
    if now_year > end:
        return (
            PUBLIC_DOMAIN,
            f"Copyright ended with {end} ({rule}); public domain from {end + 1}",
            end + 1,
        )
    return COPYRIGHT, f"Copyright runs to the end of {end} ({rule})", end + 1


def _us_pre_1978(
    pub_year: Optional[int], now_year: int
) -> Tuple[str, str, Optional[int]]:
    if not pub_year:
        return (
            UNKNOWN,
            "Publication year unknown (a US work's term depends on it)",
            None,
        )
    rule = f"published {pub_year} + {US_PUBLISHED_TERM} years"
    status, notes, first = _ended(pub_year + US_PUBLISHED_TERM, now_year, rule)
    if status == COPYRIGHT and RENEWAL_ERA[0] <= pub_year <= RENEWAL_ERA[1]:
        notes += (
            "; 1931-1963 works are presumed renewed (the NYPL renewal records are not "
            "checked), so the work may be public domain"
        )
    return status, notes, first


def _protected_at_home_1996(
    row: dict, pub_year: Optional[int], death_year: Optional[int]
) -> Tuple[Optional[bool], str]:
    """(was the work still protected at home on 1 Jan 1996, why / how), None when not decidable."""
    term = row.get("home_term_1996") or {}
    years, basis = term.get("years"), term.get("basis")
    if basis == "life" and type(years) is int:
        if not death_year:
            return None, "Author death date unknown"
        if pub_year and death_year < pub_year:
            return (
                None,
                "Author died before the work's date (a posthumous work: not decided)",
            )
        return death_year + years >= URAA_YEAR, f"author death {death_year} + {years}"
    if basis == "publication" and type(years) is int:
        if not pub_year:
            return None, "Publication year unknown"
        return pub_year + years >= URAA_YEAR, f"published {pub_year} + {years}"
    return None, "No usable home term in the jurisdictions table"


def _member(row: dict) -> bool:
    """A Berne or WTO member on 1 Jan 1996: either year is before 1996 (WTO years start in 1995)."""
    return any(
        type(row.get(k)) is int and row[k] < URAA_YEAR
        for k in ("berne_member_since", "wto")
    )


def _foreign_pre_1978(
    code: str, pub_year: Optional[int], death_year: Optional[int], now_year: int
) -> Tuple[str, str, Optional[int]]:
    """A foreign work published before 1978: URAA restoration (see the module docstring)."""
    row = _jurisdictions()[0][code]
    name = row.get("name") or code
    if not pub_year:
        return (
            UNKNOWN,
            "Publication year unknown (a foreign published work is not judged from a death "
            "year alone)",
            None,
        )
    if not _member(row):
        observe_warn_counted(
            "copyright_calculator",
            "country_not_member",
            key=("country", code),
            note=f"{name} is listed in {JURISDICTIONS_TABLE} without a Berne/WTO membership: "
            "confirm its status and set berne_member_since or wto; its works stay unknown",
            country=code,
        )
        return UNKNOWN, f"{name} is not a known Berne or WTO member: not decided", None
    protected, how = _protected_at_home_1996(row, pub_year, death_year)
    if protected is None:
        return UNKNOWN, how, None
    if not protected:
        return (
            PUBLIC_DOMAIN,
            f"{name} work not protected at home on 1 Jan {URAA_YEAR} ({how}): not restored in "
            "the US (URAA)",
            None,
        )
    if not pub_year:
        return (
            UNKNOWN,
            "Publication year unknown (the restored US term depends on it)",
            None,
        )
    return _ended(
        pub_year + US_PUBLISHED_TERM,
        now_year,
        f"{name} work protected at home on 1 Jan {URAA_YEAR} ({how}), restored in the US: "
        f"published {pub_year} + {US_PUBLISHED_TERM} years",
    )


def _unpublished(
    date_year: Optional[int], death_year: Optional[int], now_year: int
) -> Tuple[str, str, Optional[int]]:
    """An unpublished archival record: life + 70, else 120 years from creation (the date)."""
    if death_year:
        if date_year and death_year < date_year:
            return (
                UNKNOWN,
                "Author died before the work's date (a posthumous work: not decided)",
                None,
            )
        return _ended(
            death_year + UNPUBLISHED_LIFE_TERM,
            now_year,
            f"unpublished: author death {death_year} + {UNPUBLISHED_LIFE_TERM} years",
        )
    if date_year:
        return _ended(
            date_year + UNPUBLISHED_CREATION_TERM,
            now_year,
            f"unpublished, author death unknown: created {date_year} + "
            f"{UNPUBLISHED_CREATION_TERM} years",
        )
    return UNKNOWN, "Author death date and creation year unknown", None


def status_for(
    pub_year: Optional[int],
    death_year: Optional[int],
    country: Optional[str] = "USA",
    now_year: Optional[int] = None,
    published: bool = True,
) -> Tuple[str, str, Optional[int]]:
    """(public_domain | copyright | unknown, notes, the first public-domain year or None).
    ``country`` None / empty / unlisted is unknown (+ a counted alert), never the USA.
    ``published`` False: ``pub_year`` is a document's own date (creation), see ``_unpublished``.
    """
    now_year = now_year or utc_now().year
    if not published:
        return _unpublished(pub_year, death_year, now_year)
    if pub_year and pub_year >= US_PUBLICATION_RULE_YEAR:
        return (
            COPYRIGHT,
            f"Published {pub_year}: on or after 1 Jan {US_PUBLICATION_RULE_YEAR}, in copyright "
            "(owner rule 2026-12-04)",
            None,
        )
    if pub_year and now_year > pub_year + US_PUBLISHED_TERM:
        # the longest term any work has in the US (URAA restoration included), whatever the country
        return _ended(
            pub_year + US_PUBLISHED_TERM,
            now_year,
            f"published {pub_year} + {US_PUBLISHED_TERM} years, the longest US term",
        )
    code, why = _resolve_country(country)
    if code is None:
        return UNKNOWN, why, None
    if code == "USA":
        return _us_pre_1978(pub_year, now_year)
    return _foreign_pre_1978(code, pub_year, death_year, now_year)


def status_for_sourced(
    pub_year: Optional[int],
    death_year: Optional[int],
    country: Optional[str],
    now_year: Optional[int] = None,
    published: bool = True,
    name_matched: bool = False,
) -> Tuple[str, str, Optional[int]]:
    """``status_for``, except that a public-domain verdict resting ONLY on a death date from a
    single name-matched source (Open Library, Grok: a wrong namesake is possible) stays unknown
    with a note for a person to confirm - the Open Library edition rule's caution
    (``_open_library_facts``): such a date may decide "in copyright", never "public domain".
    """
    got = status_for(pub_year, death_year, country, now_year, published)
    if got[0] != PUBLIC_DOMAIN or not (name_matched and death_year):
        return got
    if status_for(pub_year, None, country, now_year, published)[0] == PUBLIC_DOMAIN:
        return got  # public domain without the death date too
    return (
        UNKNOWN,
        f"{got[1]}; not decided, because the death date {death_year} comes from one source "
        "matched by name. A person confirms the author and the date",
        None,
    )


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
        publication_country,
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

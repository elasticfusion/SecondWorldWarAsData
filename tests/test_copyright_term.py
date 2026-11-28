"""The copyright term rule (owner 2026-11-25, D10): one implementation, pinned at its year boundaries.

A term runs to the END of its last year (public domain from 1 January after); a US work published
before 1978 has 95 years from publication, so the cutoff moves with the year (2026: 1930 and earlier
are public domain; it was a fixed "before 1928"); otherwise life + the country's term.
"""

import pytest

from src.extraction import copyright_calculator as cc
from src.extraction import supplemental_advanced as sa


@pytest.mark.parametrize(
    "pub, now, status",
    [
        (1930, 2026, cc.PUBLIC_DOMAIN),  # term ended with 2025
        (1931, 2026, cc.COPYRIGHT),  # runs to the end of 2026
        (1931, 2027, cc.PUBLIC_DOMAIN),
        (1927, 2026, cc.PUBLIC_DOMAIN),
        (1944, 2026, cc.COPYRIGHT),
        (1977, 2072, cc.COPYRIGHT),
        (1977, 2073, cc.PUBLIC_DOMAIN),
    ],
)
def test_a_us_work_published_before_1978_has_95_years_from_publication(
    pub, now, status
):
    got, notes, first = cc.status_for(pub, None, "USA", now)
    assert got == status and first == pub + 96


def test_the_cutoff_moves_with_the_current_year():
    # 1929 + 95 = 2024: protected to the end of 2024, public domain in 2025 (the old fixed
    # "before 1928" still called it unknown)
    assert cc.status_for(1929, None, "USA", 2024)[0] == cc.COPYRIGHT
    assert cc.status_for(1929, None, "USA", 2025)[0] == cc.PUBLIC_DOMAIN


def test_life_plus_70_ends_at_the_end_of_its_last_year():
    # 1955 + 70 = 2025: protected to the end of 2025 (the old rule said public domain in 2025)
    assert cc.status_for(None, 1955, "GBR", 2025)[0] == cc.COPYRIGHT
    assert cc.status_for(None, 1955, "GBR", 2026)[0] == cc.PUBLIC_DOMAIN
    # a US work published after 1977, its author dying later: life + 70 (1980, death 1990)
    assert cc.status_for(1980, 1990, "USA", 2060)[0] == cc.COPYRIGHT
    assert cc.status_for(1980, 1990, "USA", 2061)[0] == cc.PUBLIC_DOMAIN


def test_a_us_wartime_book_follows_its_publication_not_its_authors_death():
    """Published 1944, author died 1990: 1944 + 95 (to 2039), not 1990 + 70 (to 2060)."""
    status, notes, first = cc.status_for(1944, 1990, "USA", 2040)
    assert status == cc.PUBLIC_DOMAIN and first == 2040 and "published 1944" in notes


@pytest.mark.parametrize(
    "pub, death, country, why",
    [
        (
            None,
            None,
            "USA",
            "Publication year unknown (a US work's term depends on it)",
        ),
        (1990, None, "USA", "Author death date unknown"),
        (None, None, "GBR", "Author death date unknown"),
    ],
)
def test_what_cannot_be_decided_is_unknown(pub, death, country, why):
    assert cc.status_for(pub, death, country, 2026) == (cc.UNKNOWN, why, None)


def test_the_license_needs_only_a_publication_year_for_a_us_work():
    """It used to be decided only when an author death date was known - for a PUBLISHED work."""
    book = {"document_type": "book"}
    old = {"citation": {**book, "publication_date": "1925"}}
    assert cc.determine_license(old)[0] == cc.PUBLIC_DOMAIN
    assert (
        cc.determine_license({"citation": {**book, "publication_date": "1944"}})[0]
        == cc.COPYRIGHT
    )
    with_publisher = {"publisher": "Harper & Brothers", "publication_date": "1944"}
    assert cc.determine_license({"citation": with_publisher})[0] == cc.COPYRIGHT
    assert cc.determine_license({"citation": {}})[0] == cc.UNKNOWN


def test_an_archival_records_date_is_not_a_publication_date():
    """A 1944 memo is a document of 1944, not a 1944 publication (210 snapshot records were
    labelled 'copyright' this way before this was caught)."""
    for doc_type in (None, "memo", "after action report", "letter"):
        rec = {
            "citation": {"document_type": doc_type, "publication_date": "1944-06-06"}
        }
        assert cc.determine_license(rec)[0] == cc.UNKNOWN, doc_type
    # its date still stops the life term when the author died before it
    rec = {
        "citation": {
            "document_type": "memo",
            "publication_date": "1990",
            "author_death_date": "1850",
            "publication_country": "GBR",
        }
    }
    assert cc.determine_license(rec)[0] == cc.UNKNOWN


def test_a_government_publisher_is_public_domain_whatever_the_year():
    rec = {
        "citation": {"publisher": "Department of the Army", "publication_date": "1960"}
    }
    assert cc.determine_license(rec) == ("public_domain", "US Government publication")


def test_the_advanced_enricher_uses_the_same_rule():
    assert sa._determine_usa_copyright(1930, None, 2026)[0] == "public_domain"
    assert sa._determine_usa_copyright(1931, None, 2026)[0] == "copyright"
    assert sa._check_death_plus_70("1955-04-18", 2025)[0] == "copyright"
    assert sa._check_death_plus_70("1955-04-18", 2026)[0] == "public_domain"
    assert sa._check_death_plus_70(None, 2026) == (
        "copyright",
        "Author death date unknown",
    )
    assert sa._determine_usa_copyright(None, None, 2026) == ("unknown", "")


def test_title_page_metadata_uses_the_same_rule(monkeypatch):
    from src.ingestion import book_metadata as bm

    monkeypatch.setattr(
        cc, "datetime", type("D", (), {"now": staticmethod(lambda: _Y(2026))})
    )
    assert bm.license_for("", "1930")[0] == "public_domain"
    assert bm.license_for("", "1931")[0] == "in_copyright"
    assert (
        bm.license_for("", "1985")[0] == "in_copyright"
    )  # not a publication-term work


class _Y:
    def __init__(self, year):
        self.year = year


# --- review fixes: dates that do not read as a year are never decided ---------------------------


@pytest.mark.parametrize(
    "text",
    [
        "12-31-1930",
        "03-1930",
        "5",
        "1_9",
        "1930-1999",
        "1930/1931",
        "0",
        "-1930",
        "\u0661\u0669\u0662\u0665",
        "3000",
        "1400",
        None,
        "UNKNOWN",
    ],
)
def test_a_date_that_is_not_a_plain_year_is_not_a_year(text):
    assert cc.parse_year(text) is None


@pytest.mark.parametrize(
    "text, year",
    [("1930", 1930), (" 1930 ", 1930), ("1930-06", 1930), ("1930-06-01", 1930)],
)
def test_a_plain_date_gives_its_year(text, year):
    assert cc.parse_year(text) == year


@pytest.mark.parametrize("pub", ["12-31-1930", "5", "1_9", "1930-1999"])
def test_a_malformed_publication_date_is_never_public_domain(pub):
    assert (
        cc.determine_license({"citation": {"publication_date": pub}})[0] == cc.UNKNOWN
    )


def test_a_malformed_death_date_is_never_public_domain():
    rec = {
        "citation": {"author_death_date": "12-31-1990", "publication_country": "GBR"}
    }
    assert cc.determine_license(rec)[0] == cc.UNKNOWN


def test_a_country_without_a_known_term_is_not_decided():
    status, notes, _ = cc.status_for(None, 1900, "MEX", 2026)  # Mexico: life + 100
    assert status == cc.UNKNOWN and "MEX" in notes


def test_only_a_certainly_protected_work_skips_gutenberg():
    """1931-1963 US works needed renewal; many were never renewed and are on Gutenberg."""
    assert not cc.certainly_protected(1944, None, "USA")
    assert cc.certainly_protected(1970, None, "USA")
    assert cc.certainly_protected(None, 2001, "GBR")
    from src.enrichment import bibliography_resolver as br

    book = {"document_type": "book"}
    assert not br._in_copyright({"citation": {**book, "publication_date": "1944"}})
    assert br._in_copyright({"citation": {**book, "publication_date": "1970"}})


def test_title_pages_with_a_future_or_odd_year_decide_nothing(monkeypatch):
    from src.ingestion import book_metadata as bm

    assert bm.license_for("", "2999") == ("", "")
    assert bm.license_for("", "19x5") == ("", "")


# --- round 2 security fixes ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "citation",
    [
        {
            "publication_date": "1930/1931",
            "author_death_date": "1900",
        },  # pub unreadable
        {"author_death_date": "1940"},  # a US work with no publication year
        {
            "publication_date": "1990",
            "author_death_date": "1850",
        },  # died before publication
        {
            "publication_date": "1990",
            "author_death_date": "1850",
            "publication_country": "GBR",
        },
    ],
)
def test_no_public_domain_without_the_facts_the_term_depends_on(citation):
    assert cc.determine_license({"citation": citation})[0] == cc.UNKNOWN


@pytest.mark.parametrize(
    "publisher", ["Armyworm Books", "Post Officers Press", "Departmental Press"]
)
def test_a_publisher_merely_containing_a_government_word_is_not_the_government(
    publisher,
):
    rec = {"citation": {"publisher": publisher, "publication_date": "1990"}}
    assert cc.determine_license(rec)[1] != "US Government publication"


def test_a_government_word_in_the_publisher_still_counts():
    rec = {"citation": {"publisher": "U.S. Government Printing Office"}}
    assert cc.determine_license(rec) == ("public_domain", "US Government publication")


@pytest.mark.parametrize(
    "url, pd",
    [
        ("https://www.gutenberg.org/ebooks/1", True),
        ("https://gutenberg.org/ebooks/1", True),
        ("https://evil.com/gutenberg.org", False),
        ("https://gutenberg.org.evil.com/x", False),
    ],
)
def test_only_a_gutenberg_host_is_a_gutenberg_copy(url, pd):
    got = cc.determine_license({"citation": {}, "resource_urls": [url]})
    assert (got == ("public_domain", "Project Gutenberg")) is pd


@pytest.mark.parametrize(
    "publisher",
    [
        "Her Majesty's Stationery Office",
        "Salvation Army Press",
        "Government of India Press",
        "Armyworm Books",
        "Post Office Press",
        "The National Archives (UK)",
        "National Archives of Australia",
        "Reprinted from U.S. Army sources by Acme Press",
        "Acme Press, distributed by Superintendent of Documents",
        "U.S. Marine Corps Association",
        "Copyright 1985 by the U.S. Naval Institute; U.S. Navy photographs",
        # round 5
        "Nara University Press, Nara, Japan",
        "Nara Shobo",
        "Association of the United States Army",
        "Air Force Association, U.S. Air Force",
        "Naval Institute Press, U.S. Navy",
        "War Department, London",
        "Navy Department (Royal Navy)",
        "Government Printing Office, Ottawa",
        "Government Publishing Office of India",
        "Reprint, Zenith Press, U.S. Army",
        "Reprinted 1990 U.S. Army",
        "Acme Books under license from U.S. Army",
        "published for U.S. Army by Acme",
        "Copr. Acme, U.S. Army",
        "Presidio Press for the U.S. Army",
        "Acme Publishing; U.S. Army",
        "Department of the Army Historical Foundation",
        "Naval Historical Center Foundation",
    ],
)
def test_a_government_word_alone_is_not_the_us_government(publisher):
    assert not cc.us_government_publisher(publisher)
    rec = {"citation": {"publisher": publisher, "publication_date": "2020"}}
    assert cc.determine_license(rec)[0] != cc.PUBLIC_DOMAIN


@pytest.mark.parametrize(
    "publisher",
    [
        "U.S. Government Printing Office",
        "Office of the Chief of Military History, Department of the Army",
        "Center of Military History, United States Army",
        "Dept. of the Army",
        "War Department",
        "National Archives and Records Administration",
        "Naval History Division, Navy Department",
        "For sale by the Supt. of Docs., U.S. G.P.O.",
        "United States Strategic Bombing Survey",
        "Army Air Forces Historical Office",
        "U.S. Department of State",
        "History and Museums Division, Headquarters, U.S. Marine Corps",
        "Washington: Government Printing Office, 1951",
        "Historical Division, War Department",
        "Washington, D.C.: Center of Military History, United States Army, 1993",
        "National Archives and Records Administration",
        "NARA",
        "Office of Naval Intelligence",
        "ONI",
    ],
)
def test_a_us_government_publisher_counts(publisher):
    assert cc.us_government_publisher(publisher)


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.com\\\\@gutenberg.org/x",
        "https://u:p@gutenberg.org/x",
        "ftp://gutenberg.org/x",
        "http://[x",
    ],
)
def test_a_confusable_url_is_not_a_gutenberg_copy(url):
    assert not cc._on_gutenberg(url)


def test_a_citation_that_is_not_an_object_decides_nothing():
    assert cc.determine_license({"citation": "x"})[0] == cc.UNKNOWN
    assert cc.determine_license({"citation": {"publisher": 7}})[0] == cc.UNKNOWN

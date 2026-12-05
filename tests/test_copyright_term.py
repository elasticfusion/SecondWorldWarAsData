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
    # an UNPUBLISHED record: death 1955 + 70 = 2025, protected to the end of 2025
    assert cc.status_for(1940, 1955, "GBR", 2025, published=False)[0] == cc.COPYRIGHT
    assert (
        cc.status_for(1940, 1955, "GBR", 2026, published=False)[0] == cc.PUBLIC_DOMAIN
    )
    # CHANGED 2026-12-04: a work published on or after 1 Jan 1978 is in copyright whatever the
    # author's death (it was life + 70: 1980, death 1990 -> public domain from 2061)
    assert cc.status_for(1980, 1990, "USA", 2061)[0] == cc.COPYRIGHT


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
        (
            None,
            None,
            "GBR",
            "Publication year unknown (a foreign published work is not judged from a death "
            "year alone)",
        ),
        (1950, None, "GBR", "Author death date unknown"),
        (1950, 1960, None, "Publication country unknown"),
    ],
)
def test_what_cannot_be_decided_is_unknown(pub, death, country, why):
    assert cc.status_for(pub, death, country, 2026) == (cc.UNKNOWN, why, None)


def test_the_license_needs_only_a_publication_year_for_a_us_work():
    """It used to be decided only when an author death date was known - for a PUBLISHED work."""
    book = {"document_type": "book", "publication_country": "USA"}
    old = {"citation": {**book, "publication_date": "1925"}}
    assert cc.determine_license(old)[0] == cc.PUBLIC_DOMAIN
    assert (
        cc.determine_license({"citation": {**book, "publication_date": "1944"}})[0]
        == cc.COPYRIGHT
    )
    with_publisher = {
        "publisher": "Harper & Brothers",
        "publication_date": "1944",
        "publication_country": "USA",
    }
    assert cc.determine_license({"citation": with_publisher})[0] == cc.COPYRIGHT
    assert cc.determine_license({"citation": {}})[0] == cc.UNKNOWN


def test_an_archival_records_date_is_not_a_publication_date():
    """A 1944 memo is a document of 1944, not a 1944 publication: it never starts the 95-year term.
    CHANGED 2026-12-04 (owner rule 7): a record type is judged as UNPUBLISHED - 1944 + 120 years
    from creation when no death date is known (it was unknown); a citation of no known type still
    decides nothing."""
    assert (
        cc.determine_license(
            {"citation": {"document_type": None, "publication_date": "1944-06-06"}}
        )[0]
        == cc.UNKNOWN
    )
    for doc_type in ("memo", "after action report", "letter"):
        rec = {
            "citation": {"document_type": doc_type, "publication_date": "1944-06-06"}
        }
        status, notes = cc.determine_license(rec)
        assert status == cc.COPYRIGHT and "created 1944 + 120" in notes, doc_type
    # its date still stops the life term when the author died before it
    rec = {
        "citation": {
            "document_type": "memo",
            "publication_date": "1950",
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
    """CHANGED 2026-12-04: the enricher's own helpers (_determine_usa_copyright,
    _check_death_plus_70, "unknown death = presumed in copyright") are gone: one rule.
    """
    assert sa._determine_by_term(1930, None, "USA", 2026)[0] == "public_domain"
    assert sa._determine_by_term(1931, None, "USA", 2026)[0] == "copyright"
    assert sa._determine_by_term(None, None, "USA", 2026)[0] == "unknown"
    assert sa._determine_by_term(1990, None, "GBR", 2026)[0] == "copyright"
    assert sa._determine_by_term(1950, None, "GBR", 2026)[0] == "unknown"
    cit = {"publication_date": "1950", "document_type": "book"}
    got = sa.determine_copyright_status(cit, "1955-04-18", "GBR")
    assert got["status"] == "copyright" and got["jurisdiction"] == "GBR"
    assert sa.determine_copyright_status(cit, "1955", None)["status"] == "unknown"


def test_title_page_metadata_uses_the_same_rule(monkeypatch):
    from src.ingestion import book_metadata as bm

    monkeypatch.setattr(cc, "utc_now", lambda: _Y(2026))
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
    assert cc.certainly_protected(1985, 2001, "GBR")
    from src.enrichment import bibliography_resolver as br

    book = {"document_type": "book", "publication_country": "USA"}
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
            "publication_date": "1950",
            "author_death_date": "1850",
        },  # died before publication
        {
            "publication_date": "1950",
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
    if cc.citation_exception(rec["citation"]) == cc.GOVERNMENT_POLICY:
        return  # CHANGED 2026-12-04: a foreign government's imprint is public domain by policy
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


# --- records held at the National Archives (owner 2026-11-27) ----------------------------------


@pytest.mark.parametrize(
    "rg, title",
    [
        (407, "VII Corps G-3 Journal, 12 Jun 44"),  # a U.S. federal record
        (331, "Tenth Monthly Report to SHAEF from SFHQ"),  # a joint command
        (
            549,
            "Foreign Military Studies Manuscript C-069b",
        ),  # US Army interviews / studies
        (242, "Seventh Army, KTB Anlagen 1.I.-30.VI.44"),  # captured enemy records
    ],
)
def test_a_record_held_at_nara_is_public_domain(rg, title):
    rec = {"citation": {"document_type": "government_document", "title": title}}
    status, basis = cc.determine_license(rec)
    assert status == cc.PUBLIC_DOMAIN
    assert f"RG {rg}" in basis and "group pattern" in basis


def test_a_cited_record_group_counts_whatever_the_type():
    rec = {
        "citation": {"title": "Box 12"},
        "archive_reference_number": "RG 407, Entry 427, Box 12",
        "record_group_source": "cited",
    }
    status, basis = cc.determine_license(rec)
    assert status == cc.PUBLIC_DOMAIN and "RG 407, group cited" in basis


@pytest.mark.parametrize("doc_type", [None, "other", "book"])
def test_a_title_that_only_sounds_like_a_record_is_not_one(doc_type):
    """'The Marine Corps in World War II' matches a record-group pattern; it is a book title."""
    rec = {
        "citation": {
            "document_type": doc_type,
            "title": "The Marine Corps in World War II",
        }
    }
    assert "National Archives" not in cc.determine_license(rec)[1]


def test_a_published_work_is_never_treated_as_a_nara_record():
    rec = {
        "citation": {
            "document_type": "book",
            "publisher": "Acme Press",
            "title": "AAR",
        },
        "archive_reference_number": "RG 407",
    }
    assert "National Archives" not in cc.determine_license(rec)[1]


def test_the_resolver_refreshes_the_license_once_the_record_group_is_known():
    from src.enrichment import bibliography_resolver as br

    entry = {"citation": {"document_type": "memo", "title": "x"}, "license": "unknown"}
    br._apply_record_facts(
        entry, {"record_group": 218, "record_group_source": "pattern"}
    )
    assert entry["license"] == cc.PUBLIC_DOMAIN and "RG 218" in entry["license_notes"]


# --- D10-IA: the Internet Archive presumption (owner 2026-11-27) ------------------------------
# real-shaped metadata: crosschannelatta0000harr_n8z4 (lending library) and
# CMHPub761TheLorraineCampaign (a public original PDF)

from src.extraction import supplemental_search as ss  # noqa: E402

_THUMB = {"name": "__ia_thumb.jpg", "source": "original"}
_META_XML = {"name": "x_meta.xml", "source": "original"}
_ORIG_PDF = {"name": "x.pdf", "source": "original"}


def _access(meta, files):
    return ss.archive_access(meta, files)


def _lending(**over):
    meta = {
        "access-restricted-item": "true",
        "collection": ["inlibrary", "printdisabled"],
    }
    meta.update(over)
    return meta


@pytest.mark.parametrize(
    "meta,files",
    [
        (_lending(), [{**_ORIG_PDF, "private": "true"}, _THUMB]),
        (_lending(**{"access-restricted-item": None}), [_ORIG_PDF]),  # inlibrary
        ({"collection": "inlibrary"}, [_ORIG_PDF]),  # a single collection string
        ({"collection": [" InLibrary "]}, [_ORIG_PDF]),  # case and spacing
        ({"collection": ["printdisabled"]}, [_ORIG_PDF]),
        ({"collection": ["lendinglibrary"]}, [_ORIG_PDF]),
        # a lending scan: every content file private, the encrypted copy public
        (
            {"access-restricted-item": "true", "collection": ["internetarchivebooks"]},
            [
                {"name": "x.pdf", "source": "derivative", "private": "true"},
                {"name": "x_encrypted.pdf", "source": "derivative"},
                {"name": "x_orig_jp2.tar", "source": "original", "private": "true"},
            ],
        ),
        ({"access-restricted-item": "1"}, [_ORIG_PDF]),  # any restriction but false
        (
            {"title": "t"},
            [{"name": "x_encrypted.pdf"}, {**_ORIG_PDF, "private": "true"}],
        ),
        # a public derivative of a lending item proves nothing: its original is private
        (
            {"title": "t"},
            [
                {"name": "x_djvu.txt"},
                {"name": "x_itemimage.jpg"},
                {**_ORIG_PDF, "private": "true"},
            ],
        ),
        ({"title": "t"}, [_THUMB, _META_XML]),  # answered, nothing to download
        ({"title": "t"}, []),
        (
            {"title": "t"},
            [{"name": "x.txt", "source": "original"}],
        ),  # text alone is not it
    ],
)
def test_an_item_not_shown_fully_downloadable_is_borrow_only(meta, files):
    assert _access(meta, files) == ss.BORROW


@pytest.mark.parametrize(
    "name", ["x.pdf", "x.epub", "x.mp4", "x.mp3", "x.tif", "x.jpg"]
)
def test_a_public_original_document_image_film_or_sound_file_is_downloadable(name):
    meta = {"collection": ["us_army"], "access-restricted-item": "false"}
    files = [{"name": name, "source": "original"}, _META_XML, _THUMB]
    assert _access(meta, files) == ss.DOWNLOAD


@pytest.mark.parametrize("meta", [{}, None, "x", ["title"]])
def test_no_answer_to_judge_says_neither(meta):
    assert _access(meta, [_ORIG_PDF]) is None


@pytest.mark.parametrize(
    "meta",
    [
        {"collection": 7},
        {"collection": {"us_army": 1}},
        {"collection": ["us_army", None]},
        {"access-restricted-item": 0},
        {"access-restricted-item": True},
    ],
)
def test_odd_lending_values_close_access(meta):
    assert _access(meta, [_ORIG_PDF]) == ss.BORROW  # never raises, never opens


@pytest.mark.parametrize("private", [True, False, 0, 1, ["true"], {"x": 1}])
def test_an_odd_privacy_value_is_private(private):
    assert _access({"title": "t"}, [{**_ORIG_PDF, "private": private}]) == ss.BORROW


@pytest.mark.parametrize(
    "files",
    [
        # a private file of any type (a public item has none)
        [_ORIG_PDF, {"name": "x.mobi", "private": "true"}],
        [_ORIG_PDF, {"name": "x_chocr.html.gz", "private": "true"}],
        # privacy values other than the wire format's "true"
        [{**_ORIG_PDF, "private": "1"}],
        [{**_ORIG_PDF, "private": " true"}],
        [{**_ORIG_PDF, "private": "yes"}],
        # name tricks
        [_ORIG_PDF, {"name": "x.pdf ", "private": "true"}],
        [_ORIG_PDF, {"name": "__ia_thumb_x.pdf", "private": "true"}],
        # the lending library's DRM copies (public, but only a borrower can open them)
        [{"name": "x_lcp.epub", "source": "derivative"}],
        [{"name": "x.lcpdf", "source": "derivative"}],
        [_ORIG_PDF, {"name": "x_encrypted.pdf"}],
        # derivative images only: every item has them
        [{"name": "x_itemimage.jpg", "source": "derivative"}],
        [{"name": "x.gif", "source": "derivative", "format": "Animated GIF"}],
    ],
)
def test_without_a_lending_marker_any_doubt_is_still_borrow_only(files):
    assert _access({"title": "t", "collection": ["opensource"]}, files) == ss.BORROW


@pytest.mark.parametrize("private", ["", "false", "False", "0"])
def test_a_plainly_public_file_is_public(private):
    assert _access({"title": "t"}, [{**_ORIG_PDF, "private": private}]) == ss.DOWNLOAD


@pytest.mark.parametrize("restricted", [None, False, "", "false", " False "])
def test_an_explicit_or_absent_restriction_leaves_a_public_item_open(restricted):
    meta = {"title": "t", "access-restricted-item": restricted}
    assert _access(meta, [_ORIG_PDF]) == ss.DOWNLOAD


@pytest.mark.parametrize("junk", [0, 10])
def test_a_file_list_too_long_to_check_is_borrow_only(junk, caplog):
    """Counted on the answer's own list: junk entries that are dropped never hide the tail."""
    files = (
        [_ORIG_PDF]
        + ["junk"] * junk
        + [{"name": f"p{i}.jpg"} for i in range(ss._MAX_FILES)]
    )
    files.append({"name": "x_encrypted.pdf"})
    with caplog.at_level("WARNING"):
        assert _access({"title": "t"}, files) == ss.BORROW
    assert "archive_org.too_many_files" in caplog.text


def test_a_list_at_the_limit_is_checked_in_full():
    files = [_ORIG_PDF] + [{"name": f"p{i}.jpg"} for i in range(ss._MAX_FILES - 1)]
    assert _access({"title": "t"}, files) == ss.DOWNLOAD


# real file shapes of public scanned books (archive.org americana, 2026-11-28): the public PDF is a
# derivative; the original is the raw page-image archive
@pytest.mark.parametrize(
    "files",
    [
        [  # 51sthighlanddivi00farr
            {"name": "x.pdf", "source": "derivative"},
            {"name": "x_bw.pdf", "source": "derivative"},
            {"name": "x_djvu.txt", "source": "derivative"},
            {"name": "x_orig_jp2.tar", "source": "original"},
        ],
        [  # 55230680R.nlm.nih.gov
            {"name": "x.pdf", "source": "derivative"},
            {"name": "x_images.zip", "source": "original"},
        ],
        [  # williamenglishma00hamiiala
            {"name": "scandata.zip", "source": "original"},
            {"name": "x.djvu", "source": "derivative"},
            {"name": "x_raw_jp2.zip", "source": "original"},
        ],
    ],
)
def test_a_public_scanned_book_is_downloadable(files):
    assert _access({"collection": ["cdl", "americana"]}, files) == ss.DOWNLOAD


def test_odd_file_entries_are_dropped_not_fatal():
    files = [
        "x",
        None,
        {"name": 7},
        {"name": "x.pdf", "source": 3, "private": ["true"]},
    ]
    assert ss._sane_files(files) == [
        {"name": "x.pdf", "source": "", "format": "", "private": "true", "size": ""}
    ]
    out = ss._archive_metadata("x", {"metadata": ["odd"], "files": files})
    assert "pdf_url" not in out  # its privacy was odd: not offered
    assert "archive_org_access" not in out  # no metadata answer to judge
    assert ss._archive_metadata("x", ["odd"]) == {"archive_org_identifier": "x"}


def test_the_kept_metadata_offers_only_public_files():
    data = {
        "metadata": _lending(title="Cross-channel attack"),
        "files": [
            {**_ORIG_PDF, "private": "true", "size": "100"},
            {"name": "x_encrypted.pdf", "size": "100"},
            {"name": "x.epub", "private": "true", "size": "100"},
        ],
    }
    out = ss._archive_metadata("x", data)
    assert out["archive_org_access"] == ss.BORROW
    assert "pdf_url" not in out and "epub_url" not in out


def test_the_kept_metadata_of_a_public_item_offers_its_pdf():
    data = {
        "metadata": {"title": "The Lorraine Campaign"},
        "files": [{**_ORIG_PDF, "size": "1"}],
    }
    out = ss._archive_metadata("x", data)
    assert out["archive_org_access"] == ss.DOWNLOAD
    assert out["pdf_url"] == "https://archive.org/download/x/x.pdf"


def _ia_rec(*finds, **citation):
    citation = {
        "document_type": "book",
        "publisher": "Acme",
        "publication_country": "USA",
        "publication_date": "1950",  # in copyright to the end of 2045
        **citation,
    }
    return {"citation": citation, "source_metadata": {"findings": list(finds)}}


def _find(access, verified="grok+human", source="archive_org"):
    return {"url": "u", "source": source, "verified_by": verified, "access": access}


def test_a_downloadable_copy_is_presumed_public_domain():
    status, notes = cc.determine_license(_ia_rec(_find("borrow"), _find("download")))
    assert status == cc.PUBLIC_DOMAIN and notes.startswith("Fully downloadable")


def test_a_borrow_only_copy_is_presumed_in_copyright():
    status, notes = cc.determine_license(
        _ia_rec(_find("borrow"), publication_date=None)
    )
    assert status == cc.COPYRIGHT and notes.startswith("Not downloadable")


@pytest.mark.parametrize(
    "find",
    [
        _find("download", verified="grok"),
        _find("download", source="openserp"),
        _find(None),
        "x",
    ],
)
def test_only_an_approved_archive_org_copy_counts(find):
    status, notes = cc.determine_license(_ia_rec(find))
    assert (
        "Internet Archive" not in notes and status == cc.COPYRIGHT
    )  # the term rule (1950 + 95)


def test_an_ended_term_wins_over_a_borrow_only_copy():
    """A 1920 US book is public domain whatever the lending library does with its scan."""
    status, notes = cc.determine_license(
        _ia_rec(_find("borrow"), publication_date="1920")
    )
    assert status == cc.PUBLIC_DOMAIN and "Internet Archive" not in notes


def test_a_nara_record_wins_over_a_borrow_only_copy():
    rec = _ia_rec(_find("borrow"), document_type="memo", publisher=None)
    rec["record_group"] = 407
    status, notes = cc.determine_license(rec)
    assert status == cc.PUBLIC_DOMAIN and "RG 407" in notes


@pytest.mark.parametrize("doc_type", [None, "other"])
def test_a_stored_pattern_group_counts_only_for_a_record(doc_type):
    rec = {
        "citation": {
            "document_type": doc_type,
            "title": "The Marine Corps in World War II",
        },
        "record_group": 127,
        "record_group_source": "pattern",
    }
    assert "National Archives" not in cc.determine_license(rec)[1]


# --- whose licence it is: license_origin -----------------------------------------------------


def test_the_rule_replaces_its_own_licence_when_new_facts_arrive(caplog):
    from src.enrichment import bibliography_resolver as br

    rec = _ia_rec()
    assert cc.apply_license(rec) and rec["license"] == cc.COPYRIGHT
    assert rec["license_origin"] == cc.RULE_BASIS
    rec["source_metadata"]["findings"].append(_find("download"))
    rec["BibliographyID"] = "bib_1"
    with caplog.at_level("INFO"):
        br._refresh_license(rec)
    assert rec["license"] == cc.PUBLIC_DOMAIN
    assert (
        "license.changed status=ok id=bib_1 from_=copyright to=public_domain"
        in caplog.text
    )


@pytest.mark.parametrize(
    "notes",
    [
        "Checked the title page: (c) 1950 Acme",
        "Publication year 1950, renewed (c) Acme",  # starts like a rule note
        "Copyright runs to the end of time",  # extraction / Grok words
        None,
    ],
)
def test_a_licence_decided_elsewhere_is_never_replaced(notes):
    from src.enrichment import bibliography_resolver as br

    rec = _ia_rec(_find("download"))
    rec.update(license="copyright", license_notes=notes)
    br._refresh_license(rec)
    assert rec["license"] == "copyright" and rec["license_notes"] == notes


def test_a_licence_written_before_the_marker_is_the_rules_only_when_it_is_the_term_rules():
    legacy = _ia_rec(_find("download"))
    legacy.update(license="copyright", license_notes=cc._by_term(legacy["citation"])[1])
    assert cc.rule_owned(legacy)
    assert not cc.rule_owned(
        {**legacy, "license_origin": None}
    )  # marked as decided elsewhere
    # a person changed the licence but left the rule's notes: theirs, not the rule's
    assert not cc.rule_owned({**legacy, "license": "public_domain"})


@pytest.mark.parametrize("how", ["cited ", "Pattern", 7, "x"])
def test_an_odd_record_group_source_is_treated_as_an_inference(how):
    rec = {
        "citation": {"document_type": None, "title": "Marine Corps"},
        "record_group": 127,
        "record_group_source": how,
    }
    assert "National Archives" not in cc.determine_license(rec)[1]
    assert "RG 127" in cc.determine_license({**rec, "record_group_source": "cited"})[1]


def test_the_licence_change_log_is_scrubbed(caplog):
    rec = _ia_rec(_find("download"))
    rec.update(license="copyright\nOBSERV forged", license_origin="rule")
    with caplog.at_level("INFO"):
        cc.apply_license(rec, "bib\nOBSERV forged")
    line = next(
        r.getMessage() for r in caplog.records if "license.changed" in r.getMessage()
    )
    assert "\n" not in line


def test_extraction_cannot_supply_the_facts_that_decide_a_licence(caplog):
    from src.extraction import supplemental

    material = {
        "citation": {
            "document_type": "book",
            "publication_date": "1950",
            "publication_country": "USA",
        },
        "license_origin": "rule",
        "record_group": 331,
        "record_group_source": "cited",
        "source_metadata": {"findings": [_find("download")]},
    }
    with caplog.at_level("WARNING"):
        supplemental._drop_unowned_keys(material)
    for key in supplemental._NOT_FROM_EXTRACTION:
        assert key not in material
    assert "supplemental.unowned_keys_dropped" in caplog.text
    supplemental._apply_license(material)
    assert material["license"] == cc.COPYRIGHT  # the term rule, not the forged facts


def test_sanitizing_an_extracted_material_drops_them():
    from src.extraction import supplemental

    material = {
        "citation": {"title": "t"},
        "record_group": 331,
        "license_origin": "rule",
    }
    supplemental._sanitize_material(material)
    assert "record_group" not in material and "license_origin" not in material


@pytest.mark.parametrize(
    "origin,kept", [("rule", "rule"), ("person", None), (None, None)]
)
def test_a_new_record_keeps_only_the_rules_mark(origin, kept):
    from src.extraction import bibliography

    entry = bibliography._build_bib_entry(
        {"citation": {"title": "t"}, "license_origin": origin}
    )
    assert entry["license_origin"] == kept


def test_a_scanners_licence_is_never_replaced_by_the_rule():
    from src.enrichment import bibliography_resolver as br
    from src.enrichment import nara_pull_list

    rec = _ia_rec(document_type="memo", publisher=None, publication_date=None)
    cc.apply_license(rec)
    assert rec["license"] == cc.UNKNOWN and rec["license_origin"] == "rule"
    nara_pull_list._hold(rec, nara_pull_list._licence(True))
    rec["source_metadata"]["findings"].append(_find("borrow"))
    br._refresh_license(rec)
    assert rec["license"] == "public_domain" and rec["license_origin"] is None
    assert "stated by the scanner" in rec["license_notes"]  # not the rule's stale note


def test_phase2_marks_its_licence_as_the_rules():
    from src.extraction import supplemental

    material = {
        "citation": {
            "document_type": "book",
            "publication_date": "1950",
            "publication_country": "USA",
        }
    }
    supplemental._apply_license(material)
    assert material["license"] == cc.COPYRIGHT
    assert material["license_origin"] == cc.RULE_BASIS


# --- recording an approved find's access --------------------------------------------------


def _approved_event(meta, source="archive_org"):
    return {
        "endpoint": "https://archive.org/details/x",
        "fetch_event_id": "e1",
        "request_params": {"search_source": source, "source_metadata": meta},
    }


@pytest.mark.parametrize("access", ["download", "borrow"])
def test_an_approved_find_records_its_access(access, monkeypatch):
    from src.enrichment import bibliography_resolver as br

    monkeypatch.setattr(br, "_archive_meta", lambda url: pytest.fail("fetched"))
    entry: dict = {}
    br._record_finding(entry, _approved_event({"archive_org_access": access}))
    item = entry["source_metadata"]["findings"][0]
    assert item["access"] == access and item["fetch_event_id"] == "e1"


def test_a_find_queued_before_access_was_recorded_gets_it_from_the_item(monkeypatch):
    from src.enrichment import bibliography_resolver as br

    asked = []
    monkeypatch.setattr(
        br,
        "_archive_meta",
        lambda url: asked.append(url) or {"archive_org_access": "borrow"},
    )
    entry: dict = {}
    br._record_finding(entry, _approved_event({"archive_org_access": "odd"}))
    assert entry["source_metadata"]["findings"][0]["access"] == "borrow"
    assert asked == ["https://archive.org/details/x"]


def test_a_finding_already_recorded_without_access_gets_it(monkeypatch):
    from src.enrichment import bibliography_resolver as br

    monkeypatch.setattr(
        br, "_archive_meta", lambda url: {"archive_org_access": "download"}
    )
    old = {
        "url": "https://archive.org/details/x",
        "source": "archive_org",
        "verified_by": "grok+human",
    }
    entry = {"source_metadata": {"findings": [old]}}
    br._record_finding(entry, _approved_event({}))
    assert entry["source_metadata"]["findings"] == [{**old, "access": "download"}]


@pytest.mark.parametrize(
    "answer", [None, {"archive_org_access": "maybe"}, RuntimeError("down")]
)
def test_a_failed_access_lookup_never_breaks_the_approval(answer, monkeypatch, caplog):
    from src.enrichment import bibliography_resolver as br

    def meta(url):
        if isinstance(answer, Exception):
            raise answer
        return answer

    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    monkeypatch.setattr(br, "_archive_meta", meta)
    entry: dict = {}
    with caplog.at_level("WARNING"):
        br._record_finding(entry, _approved_event({}))
    assert "access" not in entry["source_metadata"]["findings"][0]
    assert "bib.find_access_unknown" in caplog.text and "re-run Phase 3" in caplog.text
    assert "maybe" not in caplog.text  # only validated values are logged


def test_only_an_archive_org_find_has_access(monkeypatch):
    from src.enrichment import bibliography_resolver as br

    monkeypatch.setattr(br, "_archive_meta", lambda url: pytest.fail("fetched"))
    entry: dict = {}
    br._record_finding(
        entry, _approved_event({"archive_org_access": "download"}, "openserp")
    )
    assert "access" not in entry["source_metadata"]["findings"][0]


def test_a_dead_item_warns_once_not_every_run(monkeypatch, caplog):
    from src.enrichment import bibliography_resolver as br
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    monkeypatch.setattr(
        br, "_archive_meta", lambda url: {}
    )  # archive.org: {} for a gone item
    with caplog.at_level("WARNING"):
        for _ in range(3):
            br._record_finding({}, _approved_event({}))
    assert caplog.text.count("find_access_unknown") == 1

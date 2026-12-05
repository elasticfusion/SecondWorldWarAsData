"""Owner copyright rules of 2026-12-04: US law for every work, data-driven countries, exceptions,
unpublished works, Open Library death dates with provenance, old UNKNOWN death dates re-asked.
"""

import pytest

from src.enrichment import book_editions as be
from src.extraction import copyright_calculator as cc
from src.extraction import supplemental_advanced as sa

NOW = 2026


@pytest.fixture
def alerts(monkeypatch):
    seen = []
    monkeypatch.setattr(
        cc, "observe_warn_counted", lambda *a, **k: seen.append((a, k)) or 1
    )
    return seen


# --- rule 2: the 1978 boundary ---------------------------------------------------------------


@pytest.mark.parametrize("country", ["USA", "DEU", None, "ZZZ"])
def test_published_1978_or_later_is_copyright_in_any_country(country, alerts):
    status, notes, _ = cc.status_for(1978, 1900, country, NOW)
    assert status == cc.COPYRIGHT and "1978" in notes
    assert not alerts  # the country does not change the verdict: nothing to add


def test_1977_is_the_last_year_of_the_95_year_rule():
    assert cc.status_for(1977, None, "USA", 2072)[0] == cc.COPYRIGHT
    assert cc.status_for(1977, None, "USA", 2073)[0] == cc.PUBLIC_DOMAIN


# --- rule 3: US pre-1978 ----------------------------------------------------------------------


def test_us_1930_is_public_domain_and_1931_is_copyright_with_a_renewal_note():
    assert cc.status_for(1930, None, "USA", NOW)[0] == cc.PUBLIC_DOMAIN
    status, notes, first = cc.status_for(1931, None, "USA", NOW)
    assert status == cc.COPYRIGHT and first == 2027
    assert "presumed renewed" in notes and "NYPL" in notes


def test_no_renewal_note_after_1963():
    assert "renewed" not in cc.status_for(1964, None, "USA", NOW)[1]


def test_country_text_is_matched_by_name_and_alias(alerts):
    assert cc.country_code("United States of America") == "USA"
    assert cc.country_code("germany") == "DEU"
    assert cc.country_code("UK") == "GBR"
    assert cc.status_for(1931, None, "United States", NOW)[0] == cc.COPYRIGHT
    assert not alerts


# --- rule 4: foreign works (URAA) ---------------------------------------------------------------


def test_a_german_work_protected_at_home_in_1996_is_copyright_in_the_us(alerts):
    # author died 1950: life + 70 (to 2020) covers 1 Jan 1996 -> restored, 1940 + 95 = 2035
    status, notes, first = cc.status_for(1940, 1950, "DEU", NOW)
    assert (status, first) == (cc.COPYRIGHT, 2036) and "1996" in notes
    assert not alerts


def test_a_german_work_not_protected_at_home_in_1996_is_public_domain():
    # died 1925: life + 70 ended 1995, before 1 Jan 1996; never restored
    status, notes, _ = cc.status_for(1920, 1925, "DEU", 2000)
    assert status == cc.PUBLIC_DOMAIN and "not protected at home" in notes
    # a death before the work's date is a posthumous case: not decided
    assert cc.status_for(1940, 1900, "DEU", NOW)[0] == cc.UNKNOWN


def test_the_1996_home_term_is_per_country():
    # death 1945: Germany life+70 -> 2015 (protected); Japan life+50 -> 1995 (not protected)
    assert cc.status_for(1940, 1945, "DEU", 2000)[0] == cc.COPYRIGHT
    assert cc.status_for(1940, 1945, "JPN", 2000)[0] == cc.PUBLIC_DOMAIN
    # death 1946: Japan life+50 -> 1996 (protected on 1 Jan 1996)
    assert cc.status_for(1940, 1946, "JPN", 2000)[0] == cc.COPYRIGHT


def test_a_foreign_work_with_no_death_date_is_unknown_not_public_domain():
    status, notes, _ = cc.status_for(1940, None, "FRA", NOW)
    assert status == cc.UNKNOWN and "death date unknown" in notes


def test_a_foreign_work_past_95_years_needs_no_death_date():
    assert cc.status_for(1925, None, "FRA", NOW)[0] == cc.PUBLIC_DOMAIN


def test_a_country_not_in_the_table_is_unknown_with_one_alert(alerts):
    assert cc.status_for(1950, 1960, "MEX", NOW)[0] == cc.UNKNOWN
    ((args, kw),) = alerts
    assert kw["key"][0] == "country" and kw["country"] == "MEX"
    assert "config/copyright_jurisdictions.yaml" in kw["note"]


def test_a_missing_country_is_unknown_not_usa(alerts):
    for missing in (None, "", "  "):
        status, notes, _ = cc.status_for(1944, None, missing, NOW)
        assert status == cc.UNKNOWN and "country unknown" in notes
    assert len(alerts) == 3 and alerts[0][1]["key"] == ("missing",)


def test_a_non_member_is_unknown_with_an_alert(alerts, monkeypatch):
    rows = {
        "XXX": {"name": "Nowhere", "home_term_1996": {"basis": "life", "years": 50}}
    }
    monkeypatch.setattr(cc, "_jurisdictions", lambda: (rows, {"xxx": "XXX"}))
    status, notes, _ = cc.status_for(1950, 1960, "XXX", NOW)
    assert status == cc.UNKNOWN and "not a known Berne" in notes
    assert alerts[0][1]["key"] == ("country", "XXX")


def test_a_new_country_is_a_row_not_code(tmp_path, monkeypatch):
    f = tmp_path / "j.yaml"
    f.write_text(
        "countries:\n  NLD:\n    name: Netherlands\n    berne_member_since: 1912\n"
        "    wto: 1995\n    home_term_1996: {basis: life, years: 70}\n"
    )
    monkeypatch.setattr(cc, "JURISDICTIONS_FILE", f)
    cc._jurisdictions.cache_clear()
    try:
        assert cc.status_for(1940, 1950, "Netherlands", NOW)[0] == cc.COPYRIGHT
    finally:
        cc._jurisdictions.cache_clear()


def test_a_missing_table_is_one_error_and_decides_nothing(tmp_path, monkeypatch):
    errors = []
    monkeypatch.setattr(cc, "observe_error", lambda *a, **k: errors.append(k))
    monkeypatch.setattr(cc, "JURISDICTIONS_FILE", tmp_path / "none.yaml")
    cc._jurisdictions.cache_clear()
    try:
        assert cc.status_for(1940, 1950, "DEU", NOW)[0] == cc.UNKNOWN
        assert len(errors) == 1 and errors[0]["note"]
    finally:
        cc._jurisdictions.cache_clear()


def test_seeded_countries_have_the_owner_figures():
    rows = cc._jurisdictions()[0]
    since = {c: r["berne_member_since"] for c, r in rows.items()}
    assert since["DEU"] == since["FRA"] == since["GBR"] == since["ITA"] == 1887
    assert since["JPN"] == 1899 and since["AUS"] == since["CAN"] == 1928
    assert since["RUS"] == 1995
    life = {c: r["home_term_1996"]["years"] for c, r in rows.items()}
    assert [life[c] for c in ("GBR", "DEU", "FRA", "ITA")] == [70] * 4
    assert [life[c] for c in ("JPN", "AUS", "RUS", "CAN")] == [50] * 4
    assert all(r.get("notes") or r.get("source") for r in rows.values())


# --- rule 6: exceptions --------------------------------------------------------------------------


def test_government_documents_of_any_government_are_public_domain_by_policy():
    for rec in (
        {
            "document_type": "government_document",
            "publisher": "Ministry of Defence",
            "publication_date": "1990",
        },
        {"publisher": "His Majesty's Stationery Office", "publication_date": "1990"},
        {"publisher": "Oberkommando der Wehrmacht", "publication_date": "1990"},
    ):
        status, why = cc.determine_license({"citation": rec})
        assert status == cc.PUBLIC_DOMAIN and "project policy" in why


def test_a_private_body_with_a_government_name_is_not_an_exception():
    rec = {"publisher": "Department of the Army Historical Foundation"}
    assert cc.citation_exception(rec) == ""
    assert cc.citation_exception({"publisher": "Acme Press for the War Office"}) == ""


def test_us_wartime_photo_by_a_military_photographer_is_public_domain():
    photo = {
        "document_type": "photograph",
        "publication_date": "1944-06-06",
        "author": "Signal Corps photographer",
    }
    assert cc.determine_license({"citation": photo})[0] == cc.PUBLIC_DOMAIN
    for change in (
        {"publication_date": "1950"},
        {"author": "Robert Capa"},
        {"document_type": "book"},
    ):
        assert cc.citation_exception({**photo, **change}) == ""


def test_the_nara_exception_still_wins(monkeypatch):
    rec = {"citation": {"title": "VII Corps G-3 Journal", "document_type": "journal"}}
    rec["record_group"] = 407
    status, why = cc.determine_license(rec)
    assert status == cc.PUBLIC_DOMAIN and "National Archives" in why


def test_the_enricher_applies_the_same_exceptions():
    got = sa.determine_copyright_status(
        {"publisher": "Government Printing Office", "publication_date": "1990"}, "1950"
    )
    assert got["status"] == cc.PUBLIC_DOMAIN


# --- rule 7: unpublished --------------------------------------------------------------------------


def test_unpublished_is_life_plus_70():
    assert cc.status_for(1944, 1955, "USA", 2025, published=False)[0] == cc.COPYRIGHT
    assert (
        cc.status_for(1944, 1955, "USA", 2026, published=False)[0] == cc.PUBLIC_DOMAIN
    )


def test_unpublished_without_death_is_120_years_from_creation_else_unknown():
    s, notes, _ = cc.status_for(1906, None, "USA", 2025, published=False)
    assert s == cc.COPYRIGHT and "1906 + 120" in notes
    assert (
        cc.status_for(1906, None, "USA", 2027, published=False)[0] == cc.PUBLIC_DOMAIN
    )
    assert cc.status_for(None, None, "USA", NOW, published=False)[0] == cc.UNKNOWN


def test_a_record_needs_a_record_type_to_be_judged_unpublished():
    rec = {"publication_date": "1944", "author_death_date": "1950"}
    assert cc.determine_license({"citation": rec})[0] == cc.UNKNOWN
    memo = {**rec, "document_type": "memo"}
    assert (
        cc.determine_license({"citation": memo})[0] == cc.PUBLIC_DOMAIN
    )  # 1950+70<2026


# --- death date: sourced caution ----------------------------------------------------------------


def test_a_name_matched_death_date_never_decides_public_domain_alone():
    args = (1920, 1925, "DEU", 2000)  # public domain only through the death date
    assert cc.status_for(*args)[0] == cc.PUBLIC_DOMAIN
    status, notes, _ = cc.status_for_sourced(*args, name_matched=True)
    assert status == cc.UNKNOWN and "confirms the author" in notes
    # in copyright by a name-matched date is fine, and PD without the date stays PD
    assert (
        cc.status_for_sourced(1940, 1950, "DEU", NOW, name_matched=True)[0]
        == cc.COPYRIGHT
    )
    assert (
        cc.status_for_sourced(1925, 1990, "FRA", NOW, name_matched=True)[0]
        == cc.PUBLIC_DOMAIN
    )


# --- Open Library author death date ----------------------------------------------------------------


@pytest.fixture
def ol_author(monkeypatch):
    monkeypatch.setenv("OPEN_LIBRARY_LOOKUPS", "1")
    monkeypatch.setattr(
        "src.utils.search_cache.cached_answer",
        lambda src, q, fetch, ttl_days=None: fetch(),
    )
    monkeypatch.setattr(be, "_matching_works", lambda t, s: ["/works/OL1W"])
    answers = {
        "/works/OL1W.json": {
            "authors": [{"author": {"key": "/authors/OL9A"}}, {"author": {"key": "x"}}]
        },
        "/authors/OL9A.json": {
            "name": "Gordon A. Harrison",
            "death_date": "1 May 1960",
        },
    }
    monkeypatch.setattr(be, "_ol_get", lambda path, p, op: answers.get(path))
    return answers


ENTRY = {
    "citation": {"title": "Cross-Channel Attack", "author": ["Harrison, Gordon A."]}
}


def test_open_library_gives_the_death_year_with_its_url(ol_author):
    assert be.author_death_date(ENTRY) == {
        "source": "open_library",
        "url": "https://openlibrary.org/authors/OL9A.json",
        "death_date": "1960",
    }


@pytest.mark.parametrize("date", ["ca. 1960", "1960?", "1950-1960", "", None, "n.d."])
def test_an_unsure_or_missing_open_library_date_is_none(ol_author, date):
    ol_author["/authors/OL9A.json"]["death_date"] = date
    assert be.author_death_date(ENTRY) is None


def test_an_author_whose_name_lacks_the_surname_is_not_used(ol_author):
    ol_author["/authors/OL9A.json"]["name"] = "Someone Else"
    assert be.author_death_date(ENTRY) is None


def test_open_library_off_switch_and_outage(ol_author, monkeypatch):
    monkeypatch.setattr(
        be, "_ol_get", lambda *a: None
    )  # an outage: nothing cached, None
    assert be.author_death_date(ENTRY) is None
    monkeypatch.setenv("OPEN_LIBRARY_LOOKUPS", "0")
    assert be.author_death_date(ENTRY) is None


class _NoGrok:
    def extract_json(self, **kw):
        raise AssertionError("Grok must not be asked when Open Library answered")


def test_open_library_answers_first_and_grok_is_not_asked(ol_author):
    cit = {**ENTRY["citation"], "publication_date": "1951", "document_type": "book"}
    mat = {}
    assert sa._write_copyright_status(mat, cit, "Gordon Harrison", _NoGrok())
    cs = mat["copyright_status"]
    assert cs["author_death_date"] == "1960"
    src = cs["death_date_source"]
    assert src["source"] == "open_library" and src["url"].endswith("/authors/OL9A.json")
    assert src["asked_at"] and cs["status"] == cc.UNKNOWN  # no country: not guessed


def test_grok_is_asked_only_when_open_library_has_none(ol_author):
    ol_author["/authors/OL9A.json"]["death_date"] = None

    class Grok:
        model = "m"

        def extract_json(self, **kw):
            return {"death_date": "1960"}

    cit = {**ENTRY["citation"], "publication_date": "1951", "document_type": "book"}
    mat = {}
    assert sa._write_copyright_status(mat, cit, "Gordon Harrison", Grok())
    assert mat["copyright_status"]["death_date_source"]["source"] == "grok"


def test_a_name_matched_date_does_not_make_a_foreign_work_public_domain(ol_author):
    ol_author["/authors/OL9A.json"]["death_date"] = "1924"
    cit = {
        **ENTRY["citation"],
        "publication_date": "1920",
        "publication_country": "DEU",
        "document_type": "memo",  # unpublished: only the death date can end its term
    }
    mat = {}
    sa._write_copyright_status(mat, cit, "Gordon Harrison", _NoGrok())
    assert mat["copyright_status"]["status"] == cc.UNKNOWN
    assert "confirms the author" in mat["copyright_status"]["determination_basis"]


# --- old UNKNOWN re-asked -----------------------------------------------------------------------


def test_an_old_unsourced_unknown_death_date_is_cleared_and_asked_again():
    mat = {"copyright_status": {"status": "copyright", "author_death_date": "UNKNOWN"}}
    assert cc.drop_unsourced_unknown_death(mat, "B1")
    assert mat["copyright_status"] is None


@pytest.mark.parametrize(
    "status",
    [
        {"author_death_date": "UNKNOWN", "death_date_source": {"source": "grok"}},
        {"author_death_date": "1960"},
        None,
    ],
)
def test_a_sourced_or_dated_status_is_kept(status):
    mat = {"copyright_status": status}
    assert not cc.drop_unsourced_unknown_death(mat)
    assert mat["copyright_status"] == status


def test_enrich_copyright_reasks_an_old_unknown(ol_author):
    class Grok:
        model = "m"

        def extract_json(self, **kw):
            return {"death_date": "1960"}

    cit = {"author": ["A. Writer"], "publication_date": "1951", "type": "book"}
    mat = {"copyright_status": {"status": "copyright", "author_death_date": "UNKNOWN"}}
    ol_author["/authors/OL9A.json"]["name"] = "none"
    assert sa._enrich_copyright(mat, cit, {"determine_copyright": True}, Grok())
    assert mat["copyright_status"]["author_death_date"] == "1960"
    assert mat["copyright_status"]["death_date_source"]["source"] == "grok"


def test_the_schema_accepts_death_date_source():
    from src.schemas import bibliography_output as bo

    text = repr(bo.__dict__)
    assert "death_date_source" in open(bo.__file__).read() and text


# --- review findings RA --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "publisher",
    [
        "Ministry of Sound Ltd",
        "Ministry of Sound",
        "Armed Forces Network",
        "Armed Forces Records Ltd",
        "The Stationery Office",
        "Acme Press for the War Office",
        "Department of Defense Employees Credit Union Inc",
    ],
)
def test_a_government_word_inside_a_commercial_name_is_not_government(publisher):
    rec = {"publisher": publisher, "publication_date": "2005"}
    assert cc.citation_exception(rec) == ""
    assert cc.determine_license({"citation": rec})[0] != cc.PUBLIC_DOMAIN


def test_stationery_office_is_government_only_before_1996():
    assert cc.citation_exception({"publisher": "HMSO", "publication_date": "1944"})
    for rec in (
        {"publisher": "The Stationery Office", "publication_date": "2005"},
        {"publisher": "TSO (The Stationery Office)", "publication_date": "1999"},
        {"publisher": "HMSO"},  # no year: not decided
    ):
        assert cc.citation_exception(rec) == ""
    assert (
        cc.determine_license(
            {"citation": {"publisher": "HMSO", "publication_date": "1944"}}
        )[0]
        == cc.PUBLIC_DOMAIN
    )


@pytest.mark.parametrize(
    "publisher",
    [
        "War Office",
        "Ministry of Defence, London",
        "Oberkommando der Wehrmacht",
        "Headquarters, Fifth Army",
    ],
)
def test_genuine_government_bodies_stay_public_domain_by_policy(publisher):
    rec = {"publisher": publisher, "publication_date": "1944"}
    assert cc.citation_exception(rec) == cc.GOVERNMENT_POLICY


def test_grok_government_document_type_alone_is_not_enough():
    rec = {
        "document_type": "government_document",
        "publisher": "Random House",
        "author": "A. Writer",
        "publication_date": "1990",
    }
    assert cc.citation_exception(rec) == ""
    assert cc.determine_license({"citation": rec})[0] != cc.PUBLIC_DOMAIN
    rec["author"] = "War Office"
    assert cc.citation_exception(rec) == cc.GOVERNMENT_POLICY


def test_a_private_photographer_with_an_army_title_is_not_public_domain():
    photo = {
        "document_type": "photograph",
        "publication_date": "1944",
        "title": "U.S. Army troops on Omaha Beach",
        "author": "Robert Capa",
    }
    assert cc.citation_exception(photo) == ""
    assert cc.citation_exception({**photo, "photographer": "Signal Corps"})
    assert cc.citation_exception({**photo, "credit": "U.S. Army Signal Corps"})


def test_a_foreign_work_without_a_publication_year_is_unknown():
    status, notes, _ = cc.status_for(None, 1900, "GBR", NOW)
    assert status == cc.UNKNOWN and "Publication year unknown" in notes
    # the unpublished rule still applies to an unpublished record
    assert cc.status_for(None, 1900, "GBR", NOW, published=False)[0] == cc.PUBLIC_DOMAIN


def test_membership_uses_either_berne_or_wto_before_1996():
    assert cc._member({"berne_member_since": 1920})
    assert cc._member({"wto": 1995})
    assert not cc._member({"wto": 2001})  # CHN-like: WTO joined after 1996
    assert not cc._member({"berne_member_since": 1996})
    assert not cc._member({"wto": True})  # a year, not a flag


def test_new_wwii_countries_have_rows_with_notes():
    rows = cc._jurisdictions()[0]
    since = {
        c: rows[c]["berne_member_since"]
        for c in ("POL", "NLD", "BEL", "CZE", "NOR", "CHN", "IND", "NZL", "AUT", "GRC")
    }
    assert since == {
        "POL": 1920,
        "NLD": 1912,
        "BEL": 1887,
        "CZE": 1921,
        "NOR": 1896,
        "CHN": 1992,
        "IND": 1928,
        "NZL": 1928,
        "AUT": 1920,
        "GRC": 1920,
    }
    assert rows["RUS"]["wto"] == 2012
    assert cc.country_code("Czechoslovakia") == "CZE"
    # life + 70 country: author d. 1935 is protected at home in 1996 -> restored, 95 years
    assert cc.status_for(1935, 1935, "Netherlands", NOW)[0] == cc.COPYRIGHT
    # life + 60 country: author d. 1935 free at home by 1990 -> not restored -> public domain
    assert cc.status_for(1935, 1935, "India", NOW)[0] == cc.PUBLIC_DOMAIN

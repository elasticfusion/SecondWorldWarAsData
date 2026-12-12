"""A bibliography licence is judged per cited work, never inherited (owner 2026-12-03).

The deterministic footnote pass used to stamp every work cited on a HyperWar page "public domain"
(the page's licence). Those stamps are reset and re-judged; Open Library's earliest edition supplies
facts for an undated book (owner: "Open Library and perhaps Amazon can help for non-NARA
resources"). Open Library is matched by title + surname, so it may only show a work is still IN
copyright (the safe direction); a public-domain suggestion is noted for a person, never decided.
Amazon listings carry no dates, so they decide nothing.
"""

from __future__ import annotations

from src.extraction import copyright_calculator as cc

_OLD_NOTES = "US Government work (US Army CMH / ibiblio hyperwar); public domain."
_OLD_BASIS = "US Government work hosted on ibiblio hyperwar (CMH green books)."


def _inherited(**over):
    rec = {
        "BibliographyID": "01ABC",
        "citation": {
            "title": "Dark December",
            "author": "Merriam, Robert E.",
            "publication_country": "USA",
        },
        "license": "public_domain",
        "license_notes": _OLD_NOTES,
        "license_origin": None,
        "copyright_status": {
            "status": "public_domain",
            "determination_basis": _OLD_BASIS,
            "jurisdiction": "US",
        },
    }
    rec.update(over)
    return rec


def _ol(year, publisher="Ziff-Davis", key="OL1M"):
    return {
        "found_in": "open_library",
        "source_url": f"https://openlibrary.org/books/{key}",
        "year": year,
        "publisher": publisher,
    }


def test_an_inherited_licence_is_reset_and_said(caplog):
    rec = _inherited()
    with caplog.at_level("INFO"):
        assert cc.drop_inherited_licence(rec, "01ABC") is True
    assert rec["license"] == cc.UNKNOWN and rec["license_notes"] is None
    assert rec["copyright_status"] is None and rec["license_origin"] is None
    assert cc.rule_owned(rec)  # the rule may now judge it
    assert "license.inherited_reset" in caplog.text


def test_the_status_stamp_alone_resets_the_licence_too():
    rec = _inherited(license_notes="something else")
    assert cc.drop_inherited_licence(rec) is True
    assert rec["license"] == cc.UNKNOWN and rec["copyright_status"] is None


def test_a_licence_with_an_origin_is_never_reset():
    rec = _inherited(license_origin="person")
    assert cc.drop_inherited_licence(rec) is False
    assert rec["license"] == "public_domain" and rec["copyright_status"]


def test_a_judged_licence_is_never_reset():
    rec = _inherited(
        license_notes="US Government publication",
        copyright_status={"status": "public_domain", "determination_basis": "person"},
    )
    assert cc.drop_inherited_licence(rec) is False
    assert rec["license"] == "public_domain"


def test_the_earliest_open_library_edition_shows_an_undated_book_in_copyright(caplog):
    rec = {
        "citation": {"title": "x", "author": "y", "publication_country": "USA"},
        "editions": [_ol(1960), _ol(1947, key="OL2M")],
    }
    with caplog.at_level("INFO"):
        status, notes = cc.determine_license(rec)
    assert status == cc.COPYRIGHT  # 1947 + 95 runs past today
    assert (
        "earliest edition known: 1947" in notes
        and "openlibrary.org/books/OL2M" in notes
    )
    assert "license.open_library status=ok verdict=copyright" in caplog.text


def test_an_old_open_library_edition_only_suggests_public_domain():
    rec = {"citation": {"title": "x", "author": "y"}, "editions": [_ol(1901)]}
    status, notes = cc.determine_license(rec)
    assert status == cc.UNKNOWN  # a wrong-work match must never publish a text in full
    assert "suggests public domain" in notes and "openlibrary.org/books/OL1M" in notes


def test_a_us_government_publisher_on_open_library_only_suggests_public_domain():
    rec = {
        "citation": {"title": "x", "author": "y"},
        "editions": [_ol(1950, publisher="U.S. Government Printing Office")],
    }
    status, notes = cc.determine_license(rec)
    assert status == cc.UNKNOWN and "US Government publisher" in notes


def test_a_non_book_citation_ignores_open_library():
    rec = {
        "citation": {"title": "x", "document_type": "thesis"},
        "editions": [_ol(1947)],
    }
    assert "Open Library" not in cc.determine_license(rec)[1]


def test_the_citations_own_year_wins_over_open_library():
    rec = {
        "citation": {
            "title": "x",
            "author": "y",
            "publication_date": "1950",
            "document_type": "book",
            "publication_country": "USA",
        },
        "editions": [_ol(1901)],  # a different, earlier edition: not what was cited
    }
    assert cc.determine_license(rec)[0] == cc.COPYRIGHT


def test_other_edition_sources_and_records_decide_nothing():
    amazon = {
        "found_in": "amazon",
        "source_url": "https://www.amazon.com/dp/X",
        "year": 1901,
    }
    assert (
        cc.determine_license({"citation": {"title": "x"}, "editions": [amazon]})[0]
        == cc.UNKNOWN
    )
    memo = {
        "citation": {"title": "x", "document_type": "memo"},
        "editions": [_ol(1901)],
    }
    assert "Open Library" not in cc.determine_license(memo)[1]
    odd = {
        "citation": {"title": "x"},
        "editions": [{"found_in": "open_library", "year": "1901"}, "x"],
    }
    assert cc.determine_license(odd)[0] == cc.UNKNOWN


def test_a_record_with_nothing_to_search_is_still_rejudged_and_saved(
    monkeypatch, tmp_path
):
    from src.enrichment import bibliography_resolver as br

    written = []
    monkeypatch.setattr(br, "_nothing_to_search", lambda f, d, c: "skipped")
    monkeypatch.setattr(br, "_write_bib", lambda f, d, s="": written.append(dict(d)))
    rec = _inherited(editions=[_ol(1947)], search_status="resolved")
    assert br._process_bib_record(tmp_path / "b.json", rec, None, {}, {}) == (
        "skipped",
        False,
        "",
    )
    assert rec["license"] == cc.COPYRIGHT and rec["license_origin"] == cc.RULE_BASIS
    assert (
        "Open Library" in rec["license_notes"]
        and written
        and written[0]["license"] == cc.COPYRIGHT
    )


def test_an_untouched_idle_record_is_not_rewritten(monkeypatch, tmp_path):
    from src.enrichment import bibliography_resolver as br

    written = []
    monkeypatch.setattr(br, "_nothing_to_search", lambda f, d, c: "skipped")
    monkeypatch.setattr(br, "_write_bib", lambda *a, **k: written.append(a))
    rec = {"citation": {"title": "x"}, "license": "unknown"}
    br._process_bib_record(tmp_path / "b.json", rec, None, {}, {})
    assert written == []


def test_the_resolver_judges_the_licence_after_the_editions_are_found(monkeypatch):
    from src.enrichment import bibliography_resolver as br

    rec = {
        "citation": {
            "title": "Dark December",
            "author": "Merriam",
            "publication_country": "USA",
        },
        "license": "unknown",
    }
    monkeypatch.setattr(br, "_held_here", lambda e, c: False)
    monkeypatch.setattr(br, "_looks_like_citation", lambda e: True)
    monkeypatch.setattr(br, "_enrich_from_biblio_note", lambda e, c: None)
    monkeypatch.setattr(br, "_is_nara_searchable", lambda e, v: False)
    monkeypatch.setattr(br, "_pick_resolver", lambda *a: (lambda *b: None))
    monkeypatch.setattr(br, "_apply_result", lambda *a: None)
    monkeypatch.setattr(
        br,
        "_bookseller_if_nothing_found",
        lambda entry, *a: entry.setdefault("editions", []).append(_ol(1947)),
    )
    br.resolve_bibliography_entry(rec, None, {})
    assert rec["license"] == cc.COPYRIGHT and "Open Library" in rec["license_notes"]


def test_the_advanced_enricher_rejudges_an_inherited_copyright_status(monkeypatch):
    from src.extraction import supplemental_advanced as sa

    monkeypatch.setattr(sa, "get_author_death_date", lambda author, client: None)
    rec = _inherited()
    assert sa._enrich_copyright(
        rec, rec["citation"], {"determine_copyright": True}, None
    )
    assert (rec["copyright_status"] or {}).get("determination_basis") != _OLD_BASIS

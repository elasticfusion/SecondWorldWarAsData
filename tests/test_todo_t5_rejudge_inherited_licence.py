"""TODO 1080: direct test of ``bibliography_resolver._rejudge_inherited_licence`` - a licence copied
from the citing HyperWar page is reset and the work judged on its own facts; nothing else is touched.
"""

from src.enrichment import bibliography_resolver as br
from src.extraction import copyright_calculator as cc

NOTES = "US Government work (US Army CMH / ibiblio hyperwar); public domain."
BASIS = "US Government work hosted on ibiblio hyperwar (CMH green books)."


def _rec(**over):
    rec = {
        "BibliographyID": "01ABC",
        "citation": {
            "title": "Dark December",
            "author": "Merriam, Robert E.",
            "publication_country": "USA",
        },
        "license": "public_domain",
        "license_notes": NOTES,
        "license_origin": None,
        "copyright_status": {
            "status": "public_domain",
            "determination_basis": BASIS,
            "jurisdiction": "US",
        },
    }
    rec.update(over)
    return rec


def _edition(year, publisher="Ziff-Davis"):
    return {
        "found_in": "open_library",
        "source_url": "https://openlibrary.org/books/OL1M",
        "year": year,
        "publisher": publisher,
    }


def test_an_inherited_licence_is_reset_and_the_work_judged_in_copyright():
    rec = _rec(editions=[_edition(1947)])
    assert br._rejudge_inherited_licence(rec) is True
    assert rec["license"] == cc.COPYRIGHT
    assert rec["license_origin"] == cc.RULE_BASIS
    assert "Open Library" in rec["license_notes"]
    assert rec["copyright_status"] is None  # the page's stamp is gone


def test_an_inherited_licence_with_no_facts_becomes_unknown_not_public_domain():
    rec = _rec()
    assert br._rejudge_inherited_licence(rec) is True
    assert rec["license"] != cc.PUBLIC_DOMAIN
    assert rec["license_notes"] != NOTES
    assert rec["copyright_status"] is None


def test_an_old_us_government_edition_only_suggests_public_domain():
    rec = _rec(editions=[_edition(1901, "U.S. Government Printing Office")])
    assert br._rejudge_inherited_licence(rec) is True
    assert rec["license"] == cc.UNKNOWN  # left for a person to confirm
    assert "Open Library" in (rec["license_notes"] or "")


def test_a_second_pass_changes_nothing():
    rec = _rec(editions=[_edition(1947)])
    assert br._rejudge_inherited_licence(rec) is True
    snapshot = dict(rec)
    assert br._rejudge_inherited_licence(rec) is False
    assert rec == snapshot


def test_a_licence_with_an_origin_is_left_alone():
    rec = _rec(license_origin="person")
    before = dict(rec)
    assert br._rejudge_inherited_licence(rec) is False
    assert rec == before


def test_a_licence_judged_on_its_own_facts_is_left_alone():
    rec = _rec(
        license_notes="US Government publication",
        copyright_status={"status": "public_domain", "determination_basis": "person"},
    )
    before = dict(rec)
    assert br._rejudge_inherited_licence(rec) is False
    assert rec == before


def test_a_record_with_no_licence_fields_is_not_changed():
    rec = {"citation": {"title": "x"}}
    assert br._rejudge_inherited_licence(rec) is False
    assert rec == {"citation": {"title": "x"}}


def test_the_record_id_is_passed_on_and_a_failed_refresh_does_not_break_the_reset(
    monkeypatch,
):
    seen = []
    real = cc.drop_inherited_licence

    def spy(material, record_id=""):
        seen.append(record_id)
        return real(material, record_id)

    monkeypatch.setattr(cc, "drop_inherited_licence", spy)

    def boom(*a, **k):
        raise RuntimeError("calculator down")

    monkeypatch.setattr(cc, "apply_license", boom)
    rec = _rec()
    assert br._rejudge_inherited_licence(rec) is True
    assert seen == ["01ABC"]
    assert rec["license"] == cc.UNKNOWN  # reset kept; the refresh failure is observed

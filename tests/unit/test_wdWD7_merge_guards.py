"""WD7: notes cut ends where the parser stopped; equipment designation guard; bibliography merge."""

from src.extraction.bibliography import _merge_bib_records
from src.extraction.equipment import _equipment_numeric_conflict, _fuzzy_match_equipment
from src.notes import separate_notes

U1 = "01ARZ3NDEKTSV4RRFFQ69G5FAA"
U2 = "01ARZ3NDEKTSV4RRFFQ69G5FAB"

NOTES = "### Footnotes\n\n[1](https://x.org/c.html#cn1). First note.\n\n[2](https://x.org/c.html#cn2). Second.\n"


def test_appendix_after_notes_stays_in_body(monkeypatch):
    alerts = []
    monkeypatch.setattr(
        "src.notes.observe_warn_counted", lambda *a, **k: alerts.append((a, k))
    )
    text = "Body text.\n\n" + NOTES + "\n## Appendix A\n\nAppendix prose.\n"
    body, notes = separate_notes(text, "https://x.org/c.html")
    assert [n.number for n in notes] == [1, 2]
    assert notes[1].text == "Second."
    assert "Appendix prose." in body and "## Appendix A" in body
    assert "First note." not in body
    assert len(alerts) == 1 and alerts[0][0][1] == "heading_ended_notes"


def test_hr_still_ends_notes_without_alert(monkeypatch):
    alerts = []
    monkeypatch.setattr(
        "src.notes.observe_warn_counted", lambda *a, **k: alerts.append(1)
    )
    text = "Body.\n\n" + NOTES + "\n---\nTrailer\n"
    body, notes = separate_notes(text, "https://x.org/c.html")
    assert len(notes) == 2 and "Second." not in body
    assert not alerts


def test_equipment_conflicts():
    for a, b in [
        ("Panzer IV", "Panzer VI"),
        ("Panzer V", "Panzer VI"),
        ("Tiger I", "Tiger II"),
        ("M4A1 Sherman", "M4A3 Sherman"),
        ("Panzer IV Ausf. D", "Panzer IV Ausf. G"),
    ]:
        assert _equipment_numeric_conflict(a, b), (a, b)


def test_equipment_true_duplicates_not_blocked():
    assert not _equipment_numeric_conflict("Panzer IV", "PzKpfw IV")
    assert not _equipment_numeric_conflict("Panzer IV", "Panzer 4")
    assert not _equipment_numeric_conflict("M4 Sherman", "M4A1 Sherman")
    assert _equipment_numeric_conflict("105-mm howitzer", "155-mm howitzer")


def test_fuzzy_blocks_tiger_ii_but_alias_merges(tmp_path, monkeypatch):
    idx = {"Tiger I": tmp_path / "a.json"}
    monkeypatch.setattr("src.extraction.equipment.load_record", lambda *a, **k: {})
    assert _fuzzy_match_equipment("Tiger II", idx) is None
    idx = {"Panzer IV": tmp_path / "a.json"}
    monkeypatch.setattr(
        "src.extraction.equipment.load_record",
        lambda *a, **k: {"alternate_names": ["PzKpfw IV"]},
    )
    assert _fuzzy_match_equipment("PzKpfw IV", idx) == "Panzer IV"


def _bib(bid, status, **kw):
    rec = {"BibliographyID": bid, "title": "Unknown", "search_status": status}
    rec["citation"] = {"title": "Unknown"}
    rec.update(kw)
    return rec


def test_bib_merge_keeps_every_field():
    old = _bib(U1, "unresolved")
    rich = _bib(
        U2,
        "resolved",
        title="The Real Book",
        citation={
            "title": "The Real Book",
            "author": ["A. Writer"],
            "publisher": "Pub",
            "publication_date": "1950",
            "document_type": "book",
        },
        license="public domain",
        license_notes="n",
        license_origin="rule",
        copyright_status={"status": "pd"},
        record_group=3,
        record_group_source="cited",
        editions=[{"title": "E1", "source_url": "u1"}],
        copy_issues=[{"note_id": "n1", "copy": "c", "issues": ["x"]}],
        source_qualification={"q": 1},
        held_in_corpus={"book": "B"},
    )
    m = _merge_bib_records([old, rich])
    assert m["BibliographyID"] == U1
    assert m["title"] == "The Real Book"
    c = m["citation"]
    assert c["title"] == "The Real Book" and c["author"] == ["A. Writer"]
    assert c["publisher"] == "Pub" and c["publication_date"] == "1950"
    assert c["document_type"] == "book"
    assert (m["license"], m["license_notes"], m["license_origin"]) == (
        "public domain",
        "n",
        "rule",
    )
    assert m["copyright_status"] == {"status": "pd"}
    assert (m["record_group"], m["record_group_source"]) == (3, "cited")
    assert m["editions"] == rich["editions"]
    assert m["copy_issues"] == rich["copy_issues"]
    assert m["source_qualification"] == {"q": 1}
    assert m["held_in_corpus"] == {"book": "B"}
    assert m["search_status"] == "resolved"


def test_bib_merge_unions_and_older_only_fields_survive():
    a = _bib(U1, "unresolved", editions=[{"title": "E1"}], license="L1")
    b = _bib(U2, "resolved", editions=[{"title": "E2"}, {"title": "E1"}])
    m = _merge_bib_records([a, b])
    assert m["editions"] == [{"title": "E2"}, {"title": "E1"}]
    assert m["license"] == "L1"  # only the older record had a licence: not dropped


def test_bib_merge_licence_block_travels_together():
    a = _bib(U1, "unresolved", license="old", copyright_status={"status": "old"})
    b = _bib(U2, "resolved", license="new", copyright_status={"status": "new"})
    m = _merge_bib_records([a, b])
    assert m["license"] == "new" and m["copyright_status"] == {"status": "new"}


def test_bib_merge_licence_keys_all_come_from_one_record():
    a = _bib(
        U1,
        "unresolved",
        license="old",
        license_notes="old notes",
        copyright_status={"s": "old"},
    )
    b = _bib(U2, "resolved", license="new")  # chosen: has no notes / status
    m = _merge_bib_records([a, b])
    assert m["license"] == "new"
    assert "license_notes" not in m and "copyright_status" not in m


NAV = "[Table of Contents](index.html) \\*\\* [Previous](a.html) \\* [Next](b.html)"


def test_nav_footer_after_notes_is_removed_with_them(monkeypatch):
    alerts = []
    monkeypatch.setattr(
        "src.notes.observe_warn_counted", lambda *a, **k: alerts.append(1)
    )
    text = (
        "Body.\n\n"
        + NOTES
        + f"\n{NAV}\n\nPage footer chrome.\n\n"
        + "-" * 72
        + "\nTrailer\n"
    )
    body, notes = separate_notes(text, "https://x.org/c.html")
    assert len(notes) == 2
    assert "Page footer chrome." not in body and "Table of Contents" not in body
    assert "Trailer" in body and not alerts


def test_quoted_heading_after_notes_warns(monkeypatch):
    alerts = []
    monkeypatch.setattr(
        "src.notes.observe_warn_counted", lambda *a, **k: alerts.append((a, k))
    )
    text = "Body.\n\n" + NOTES + "\n> ## Appendix A\n>\n> Appendix prose.\n"
    body, _notes = separate_notes(text, "https://x.org/c.html")
    assert "Appendix prose." in body
    assert len(alerts) == 1 and alerts[0][1]["heading"] == "## Appendix A"

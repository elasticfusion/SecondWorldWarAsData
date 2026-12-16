"""One notes sub-event + one pointer record per footnote; bibliography linked both ways.

Fixture book: chapter 4 with three narrative sub-events, a mix of prose, citation-only, hybrid
and "Ibid." footnotes (owner 2026-12-16: narrative AND bibliography of every footnote preserved).
"""

import asyncio
import json
from pathlib import Path

import pytest

from src.extraction import batch_parallel as bp
from src.extraction import bibliography as bib
from src.extraction import footnote_notes as fn
from src.extraction import supplemental as sup
from src.utils.deterministic_ids import chapter_key, event_id, footnote_id

BOOK = "Test-Book"
CHAPTER = "chapter4full"
EV = "01JABCDEFGHJKMNPQRSTVWXYZ0"
SE1 = "01JABCDEFGHJKMNPQRSTVWXYZ1"
SE2 = "01JABCDEFGHJKMNPQRSTVWXYZ2"
SE3 = "01JABCDEFGHJKMNPQRSTVWXYZ3"

P65 = "Of these, 3,257 would be supplied by the British; 1,247 by the United States."
P26 = (
    "The organizational structure of OKW and OKH has been described in detail. "
    "See MSS # T-101, The German Armed Forces High Command (Winter *et al.*) and "
    "# T-111, The German Army High Command (Halder *et al.*)."
)

PARAGRAPHS = [
    {"absolute_number": 1, "page_number": 147, "text": "## CHAPTER IV"},
    {
        "absolute_number": 2,
        "page_number": 148,
        "text": "Hitler ruled. The Army wanted a unified OKW.<sup>[1]</sup> Goering refused."
        "<sup>[2]</sup> Of the tanks needed, most came late.<sup>[3]</sup>",
    },
    {
        "absolute_number": 3,
        "page_number": 149,
        "text": "Gen. Smith met Rundstedt in Paris.<sup>[4]</sup> The ratio changed.<sup>[5]</sup>",
    },
    {
        "absolute_number": 4,
        "page_number": 150,
        "text": "Supply came from the British.<sup>[65]</sup>",
    },
    {
        "absolute_number": 5,
        "page_number": 151,
        "text": "The OKW structure was described later.<sup>[26]</sup>",
    },
]


def _notes():
    return [
        {
            "number": 1,
            "url": "",
            "kind": "footnote",
            "paragraph_number": 2,
            "text": "MS # B-810, Schmidt, *Kaempfe im Rheinland*.",
        },
        {
            "number": 2,
            "url": "",
            "kind": "footnote",
            "paragraph_number": 2,
            "text": "*Ibid.*.",
        },
        {
            "number": 3,
            "url": "",
            "kind": "footnote",
            "paragraph_number": 2,
            "text": "An American heavy tank did not reach the theater until 1945.",
        },
        {
            "number": 4,
            "url": "",
            "kind": "footnote",
            "paragraph_number": 3,
            "text": "Ltr, Hodges to Gerow, 11 Sep 44, FUSA G-3 file.",
        },
        {
            "number": 5,
            "url": "",
            "kind": "footnote",
            "paragraph_number": 3,
            "text": "*Ibid.*, p. 12.",
        },
        {
            "number": 26,
            "url": "",
            "kind": "footnote",
            "paragraph_number": 5,
            "text": P26,
        },
        {
            "number": 65,
            "url": "",
            "kind": "footnote",
            "paragraph_number": 4,
            "text": P65,
        },
    ]


def _event_subs():
    return [
        {
            "Sub-eventID": SE1,
            "Sub-event_fulltext": {"Paragraph_001": "x", "Paragraph_002": "y"},
        },
        {
            "Sub-eventID": SE2,
            "Sub-event_fulltext": {"Paragraph_003": "y", "Paragraph_004": "z"},
        },
        {"Sub-eventID": SE3, "Sub-event_fulltext": {"Paragraph_005": "z"}},
    ]


@pytest.fixture
def book(tmp_path):
    out = tmp_path / "output"
    cdir = out / "content" / BOOK
    cdir.mkdir(parents=True)
    parsed = {
        "book": BOOK,
        "chapter_number": 4,
        "chapter_title": "T",
        "author": "A",
        "series": "S",
        "paragraphs": PARAGRAPHS,
        "footnotes": _notes(),
    }
    (cdir / f"{CHAPTER}-parsed.json").write_text(json.dumps(parsed))
    (cdir / f"{CHAPTER}-event.json").write_text(
        json.dumps({"Event": {"EventID": EV, "Sub-events": _event_subs()}})
    )
    return out, cdir / f"{CHAPTER}-event.json", parsed


def _bib_pass(out, cdir):
    return bib.extract_bibliography_deterministic(
        cdir / f"{CHAPTER}-parsed.json", out, book=BOOK, chapter=CHAPTER
    )


def _notes_by_number(out):
    data = json.loads(
        (out / "content" / BOOK / f"{CHAPTER}-notes-event.json").read_text()
    )
    return {
        s["source_reference"]["reference_number"]: s
        for s in data["Event"]["Sub-events"]
    }, data


def _bib_records(out):
    return [
        json.loads(f.read_text())
        for f in sorted((out / "bibliography").glob("bib_*.json"))
    ]


# ---------------------------------------------------------------- ids and anchors


def test_footnote_id_is_deterministic_and_keyed_by_book_chapter_kind_number():
    a = footnote_id("B", "chapter4", 26)
    assert a == footnote_id("B", "chapter4", "26") and len(a) == 26
    assert (
        len(
            {
                a,
                footnote_id("B", "chapter4", 27),
                footnote_id("B", "chapter5", 26),
                footnote_id("C", "chapter4", 26),
                footnote_id("B", "chapter4", 26, "endnote"),
            }
        )
        == 5
    )


def test_anchor_sentence_is_the_sentence_carrying_the_marker():
    text = PARAGRAPHS[1]["text"]
    assert fn.anchor_sentence(text, 2) == "Goering refused."
    assert fn.anchor_sentence(text, 1) == "The Army wanted a unified OKW."
    assert fn.anchor_sentence(text, 99) == ""
    # an abbreviation ("Gen.") is not a sentence end
    assert (
        fn.anchor_sentence(PARAGRAPHS[2]["text"], 4)
        == "Gen. Smith met Rundstedt in Paris."
    )


# ------------------------------------------------- one sub-event and pointer per footnote


def test_every_footnote_gets_a_sub_event_and_a_pointer(book):
    out, event_file, parsed = book
    notes_file = fn.write_chapter_notes(event_file, out)
    by, data = _notes_by_number(out)
    assert notes_file.name == f"{CHAPTER}-notes-event.json"
    assert len(by) == len(parsed["footnotes"]) == 7
    assert data["Event"]["EventID"] == event_id(
        BOOK, "chapter4", fn.notes_section(CHAPTER)
    )
    for note in parsed["footnotes"]:
        se = by[str(note["number"])]
        assert se["Sub-eventID"] == footnote_id(BOOK, CHAPTER, note["number"])
        assert list(se["Sub-event_fulltext"].values()) == [note["text"]]  # FULL text
    ref = by["26"]["source_reference"]
    assert (ref["paragraph_number"], ref["page_number"]) == (5, 151)
    assert ref["source_EventID"] == EV and ref["source_Sub-eventID"] == SE3
    assert ref["anchor_text"] == "The OKW structure was described later."
    pointers = sorted((out / "narrative_notes").glob("note_*.json"))
    assert len(pointers) == 7
    p = json.loads(fn.pointer_path(out, by["26"]["Sub-eventID"]).read_text())
    assert p["NarrativeNoteID"] == p["NoteSubEventID"] == by["26"]["Sub-eventID"]
    assert (p["EventID"], p["Sub-eventID"]) == (EV, SE3)
    assert (p["paragraph_number"], p["page_number"]) == (5, 151)
    # the pointer links to the annotated narrative sub-event AND to the note's own sub-event
    assert {m["Sub-eventID"] for m in p["mentions"]} == {SE3, by["26"]["Sub-eventID"]}
    assert "text" not in p


def test_footnote_65_is_whole_in_its_sub_event_while_bibliography_is_split(book):
    out, event_file, _ = book
    _bib_pass(out, event_file.parent)
    fn.write_chapter_notes(event_file, out)
    by, _ = _notes_by_number(out)
    se = by["65"]
    assert list(se["Sub-event_fulltext"].values()) == [P65]
    mentions = [
        m
        for r in _bib_records(out)
        for m in r["mentions"]
        if m["reference_number"] == "65"
    ]
    # two citation pieces of ONE footnote: number 65 (never "65b"), the piece's own words
    assert sorted((m["piece"], m["verbatim_reference"]) for m in mentions) == [
        ("a", "Of these, 3,257 would be supplied by the British"),
        ("b", "1,247 by the United States."),
    ]
    assert {m["NoteSubEventID"] for m in mentions} == {se["Sub-eventID"]}
    assert len(se["source_reference"]["BibliographyIDs"]) == 2
    pointer = json.loads(fn.pointer_path(out, se["Sub-eventID"]).read_text())
    assert pointer["BibliographyIDs"] == se["source_reference"]["BibliographyIDs"]
    assert len(list((out / "narrative_notes").glob("note_*.json"))) == 7  # not 8


def test_ibid_links_to_the_previous_footnotes_records_and_is_not_merged(book):
    out, event_file, _ = book
    _bib_pass(out, event_file.parent)
    fn.write_chapter_notes(event_file, out)
    by, _ = _notes_by_number(out)
    ids = {n: s["source_reference"]["BibliographyIDs"] for n, s in by.items()}
    assert ids["1"] and ids["2"] == ids["1"]  # "*Ibid.*." -> note 1's record
    assert ids["4"] and ids["5"] == ids["4"]  # "*Ibid.*, p. 12." -> note 4's record
    assert ids["1"] != ids["4"]
    records = _bib_records(out)
    assert not [r for r in records if "ibid" in (r.get("title") or "").lower()]
    rec1 = next(r for r in records if r["BibliographyID"] == ids["1"][0])
    assert [
        (m["reference_number"], m["verbatim_reference"]) for m in rec1["mentions"]
    ] == [
        ("1", "MS # B-810, Schmidt, *Kaempfe im Rheinland*."),
        ("2", "*Ibid.*."),
    ]
    assert rec1["mentions"][1]["NoteSubEventID"] == by["2"]["Sub-eventID"]
    # the same "Ibid." text of two footnotes stays two mentions of two different records
    assert (
        rec1["mentions"][1]["reference_number"]
        != next(r for r in records if r["BibliographyID"] == ids["4"][0])["mentions"][
            1
        ]["reference_number"]
    )


def test_an_ibid_after_a_note_without_a_citation_is_left_and_warned(
    tmp_path, monkeypatch
):
    seen = []
    monkeypatch.setattr(bib, "observe_warn_counted", lambda *a, **k: seen.append(a[:2]))
    notes = [
        {"number": 1, "text": "See above."},  # a bare stub: no work
        {"number": 2, "text": "*Ibid.*."},
    ]
    assert bib._store_notes(notes, tmp_path, BOOK, CHAPTER) == (0, 1)
    assert ("bib", "ibid_unresolved") in seen
    assert not list(tmp_path.glob("bib_*.json"))


def test_an_ibid_as_the_first_note_is_counted_never_warned(tmp_path, monkeypatch):
    warned, info = [], []
    monkeypatch.setattr(bib, "observe_warn_counted", lambda *a, **k: warned.append(a))
    monkeypatch.setattr(bib, "observe_warn", lambda *a, **k: warned.append(a))
    monkeypatch.setattr(bib, "observe", lambda *a, **k: info.append((a, k)))
    notes = [{"number": 1, "text": "*Ibid.*."}, {"number": 2, "text": "*Ibid.*, p. 3."}]
    assert bib._store_notes(notes, tmp_path, BOOK, CHAPTER) == (0, 0)
    assert not warned and not list(tmp_path.glob("bib_*.json"))
    links = next(k for a, k in info if a[1] == "footnote_links")
    assert links["ibid_first_in_file"] == 2 and links["ibid_unresolved"] == 0


def _mentions_by_work(tmp_path):
    return {
        r["mentions"][0]["verbatim_reference"]: r["mentions"]
        for r in (
            json.loads(f.read_text()) for f in sorted(tmp_path.glob("bib_*.json"))
        )
    }


def test_ibid_after_a_one_work_note_attaches_and_chains_through_the_previous_ibid(
    tmp_path,
):
    notes = [
        {"number": 1, "text": "MS # B-810, Schmidt, *Kaempfe im Rheinland*."},
        {"number": 2, "text": "*Ibid.*."},
        {"number": 3, "text": "*Ibid.*, p. 9."},  # Ibid on an Ibid: still note 1's work
    ]
    assert bib._store_notes(notes, tmp_path, BOOK, CHAPTER)[0] == 1
    by = _mentions_by_work(tmp_path)
    assert len(by) == 1  # one record, three mentions
    mentions = next(iter(by.values()))
    assert [m["reference_number"] for m in mentions] == ["1", "2", "3"]
    assert not any(m.get("ibid_ambiguous") for m in mentions)


def test_ibid_after_a_note_of_several_works_attaches_to_the_first_and_says_so(
    tmp_path,
):
    notes = [
        {"number": 1, "text": "MS # B-810, Schmidt, First; MS # B-811, Meyer, Second."},
        {"number": 2, "text": "*Ibid.*."},
        {"number": 3, "text": "*Ibid.*."},  # chained: still ambiguous
    ]
    bib._store_notes(notes, tmp_path, BOOK, CHAPTER)
    recs = [json.loads(f.read_text()) for f in sorted(tmp_path.glob("bib_*.json"))]
    assert len(recs) == 2
    first = next(r for r in recs if r["mentions"][0]["piece"] == "a")
    second = next(r for r in recs if r["mentions"][0]["piece"] == "b")
    assert [m.get("ibid_ambiguous") for m in first["mentions"]] == [None, True, True]
    assert len(second["mentions"]) == 1  # never guessed onto every work


def test_a_citation_only_footnote_gets_a_sub_event_and_a_pointer(book):
    out, event_file, _ = book
    _bib_pass(out, event_file.parent)
    fn.write_chapter_notes(event_file, out)
    by, _ = _notes_by_number(out)
    ref = by["4"]["source_reference"]
    assert ref["kind"] == "citation" and ref["BibliographyIDs"]
    p = json.loads(fn.pointer_path(out, by["4"]["Sub-eventID"]).read_text())
    assert p["kind"] == "citation" and p["BibliographyIDs"] == ref["BibliographyIDs"]
    assert (
        by["3"]["source_reference"]["kind"] == "citation"
    )  # a candidate until Phase 3 decides


def test_kind_follows_the_model_classes_when_there_are_some(book):
    out, event_file, _ = book
    fn.write_chapter_notes(
        event_file,
        out,
        {"3": {"prose"}, "26": {"citation", "prose"}, "4": {"citation"}},
    )
    by, _ = _notes_by_number(out)
    assert by["3"]["source_reference"]["kind"] == "prose"
    assert by["26"]["source_reference"]["kind"] == "hybrid"
    assert by["4"]["source_reference"]["kind"] == "citation"


def test_ids_are_stable_across_runs_and_entity_links_survive_a_rewrite(book, tmp_path):
    out, event_file, _ = book
    fn.write_chapter_notes(event_file, out)
    first, data = _notes_by_number(out)
    # an entity pass links a person into note 26's sub-event ...
    notes_file = out / "content" / BOOK / f"{CHAPTER}-notes-event.json"
    sub = next(
        s
        for s in data["Event"]["Sub-events"]
        if s["Sub-eventID"] == first["26"]["Sub-eventID"]
    )
    sub["people"] = ["01JABCDEFGHJKMNPQRSTVWXYZ9"]
    notes_file.write_text(json.dumps(data))
    # ... and a later run rewrites the file with the same ids and keeps the link
    fn.write_chapter_notes(event_file, out)
    second, _ = _notes_by_number(out)
    assert {n: s["Sub-eventID"] for n, s in first.items()} == {
        n: s["Sub-eventID"] for n, s in second.items()
    }
    assert second["26"]["people"] == ["01JABCDEFGHJKMNPQRSTVWXYZ9"]


# ------------------------------------------------------ T-101 (a located LLM citation)


def test_t101_mention_carries_footnote_26_and_the_note_carries_the_bibliography_id(
    book,
):
    out, event_file, _ = book
    cdir = event_file.parent
    notes = sup.chapter_notes(cdir / f"{CHAPTER}-parsed.json")
    # Grok found "MS # T-101" in the window that asked about footnotes 4 and 26; it gave no number
    response = {
        "Supplemental_Material": [
            {
                "content_class": "hybrid",
                "reference_type": "bibliography",
                "reference_number": "",
                "verbatim_reference": "",
                "citation": {
                    "title": "MS # T-101",
                    "alt_title": "Foreign Military Studies MS T-101",
                },
            }
        ]
    }
    got = sup.locate_notes(response, f"{EV}|{SE3}|e:|f:4,26", notes)
    assert got == (1, 0)
    material = response["Supplemental_Material"][0]
    assert material["reference_number"] == "26"
    assert material["NoteSubEventID"] == footnote_id(BOOK, CHAPTER, 26)
    from src.extraction.bibliography import store_bibliography_entry

    bib_id = store_bibliography_entry(out / "bibliography", material, BOOK, CHAPTER)
    rec = next(r for r in _bib_records(out) if r["BibliographyID"] == bib_id)
    m = rec["mentions"][0]
    assert (m["reference_type"], m["reference_number"]) == ("footnote", "26")
    assert m["NoteSubEventID"] == footnote_id(BOOK, CHAPTER, 26)
    assert m["verbatim_reference"] == P26
    fn.write_chapter_notes(event_file, out, {"26": {"hybrid"}})
    by, _ = _notes_by_number(out)
    assert bib_id in by["26"]["source_reference"]["BibliographyIDs"]
    assert by["26"]["source_reference"]["kind"] == "hybrid"


# ----------------------------------------------- Phase 3 relocation confirms, no prose record


def test_relocation_confirms_the_note_and_makes_no_prose_record(book, monkeypatch):
    from src.enrichment import bibliography_resolver as br

    out, event_file, _ = book
    monkeypatch.setattr(br, "data_bucket", lambda: "")
    _bib_pass(out, event_file.parent)
    fn.write_chapter_notes(event_file, out)
    by, _ = _notes_by_number(out)
    bib_id = by["3"]["source_reference"]["BibliographyIDs"][0]
    f, data = next(
        (f, json.loads(f.read_text()))
        for f in (out / "bibliography").glob("bib_*.json")
        if json.loads(f.read_text())["BibliographyID"] == bib_id
    )
    before = sorted((out / "narrative_notes").glob("note_*.json"))
    br._relocate_narrative_note(f, data)
    assert not f.exists()  # the misfiled record is removed ...
    by, _ = _notes_by_number(out)
    assert list(by["3"]["Sub-event_fulltext"].values()) == [
        _notes()[2]["text"]
    ]  # ... text kept
    assert by["3"]["source_reference"]["BibliographyIDs"] == []
    assert by["3"]["source_reference"]["kind"] == "prose"
    assert (
        sorted((out / "narrative_notes").glob("note_*.json")) == before
    )  # no new record
    p = json.loads(fn.pointer_path(out, by["3"]["Sub-eventID"]).read_text())
    assert p["BibliographyIDs"] == [] and p["kind"] == "prose"


def _relocation_setup(tmp_path, monkeypatch, mentions):
    from src.enrichment import bibliography_resolver as br

    errors = []
    monkeypatch.setattr(br, "observe_error", lambda *a, **k: errors.append(a[:2]))
    monkeypatch.setattr(br, "data_bucket", lambda: "")
    bib_dir = tmp_path / "output" / "bibliography"
    bib_dir.mkdir(parents=True)
    f = bib_dir / "bib_00.json"
    data = {"BibliographyID": EV, "mentions": mentions}
    f.write_text(json.dumps(data))
    return br, f, data, errors


def test_relocation_keeps_prose_of_a_record_naming_no_footnote_and_does_not_alert(
    tmp_path, monkeypatch
):
    prose = {
        "book": BOOK,
        "chapter": CHAPTER,
        "reference_type": "bibliography",
        "reference_number": "",
        "verbatim_reference": "A chapter bibliography paragraph.",
    }
    br, f, data, errors = _relocation_setup(tmp_path, monkeypatch, [prose])
    br._relocate_narrative_note(f, data)
    assert not errors and not f.exists()
    kept = json.loads(
        (tmp_path / "output" / "narrative_notes" / "bib_00.json").read_text()
    )
    assert kept["origin"] == "bibliography_prose"
    assert kept["text"] == "A chapter bibliography paragraph."
    assert kept["NarrativeNoteID"] == EV and kept["mentions"] == [prose]
    assert "NoteSubEventID" not in kept  # pointer-less


def test_relocation_alerts_only_when_a_named_footnote_is_missing_from_its_notes_event(
    tmp_path, monkeypatch
):
    named = {
        "book": BOOK,
        "chapter": CHAPTER,
        "reference_type": "footnote",
        "reference_number": "26",
    }
    br, f, data, errors = _relocation_setup(tmp_path, monkeypatch, [named])
    br._relocate_narrative_note(f, data)
    assert f.exists() and errors == [("bibliography", "relocate_note_unconfirmed")]


def test_relocation_keeps_the_record_when_the_pointer_save_is_refused(
    book, monkeypatch
):
    from src.utils import file_lock

    out, event_file, _ = book
    fn.write_chapter_notes(event_file, out)
    by, _ = _notes_by_number(out)
    real = file_lock._guarded_save

    def refuse_pointers(path, data):
        return False if "narrative_notes" in str(path) else real(path, data)

    monkeypatch.setattr(file_lock, "_guarded_save", refuse_pointers)
    assert not fn.confirm_note(out, BOOK, CHAPTER, "3", EV)
    by, _ = _notes_by_number(out)  # the notes-event was not changed either
    assert "BibliographyIDs" in by["3"]["source_reference"]


@pytest.mark.parametrize(
    "book_name,chapter",
    [
        ("../x", CHAPTER),
        (BOOK, "../../etc/passwd"),
        (BOOK, "a/b"),
        ("a\\b", CHAPTER),
        (BOOK, "..\\x"),
        (BOOK, "ch\x00ap"),
        ("..", CHAPTER),
        (BOOK, ".."),
    ],
)
def test_confirm_note_refuses_a_book_or_chapter_that_is_not_a_plain_name(
    book, monkeypatch, book_name, chapter
):
    out, event_file, _ = book
    errors = []
    monkeypatch.setattr(fn, "observe_error", lambda *a, **k: errors.append(a[:2]))
    assert fn.confirm_note(out, book_name, chapter, "3", EV) is False
    assert errors == [("footnote_notes", "unsafe_chapter_reference")]


def test_confirm_note_matches_on_ref_type_and_number(tmp_path):
    out = tmp_path / "output"
    cdir = out / "content" / BOOK
    cdir.mkdir(parents=True)
    notes = [
        {"number": 1, "kind": "footnote", "paragraph_number": 2, "text": "Foot one."},
        {"number": 1, "kind": "endnote", "paragraph_number": 2, "text": "End one."},
    ]
    parsed = {
        "book": BOOK,
        "chapter_number": 4,
        "paragraphs": PARAGRAPHS,
        "footnotes": notes,
    }
    (cdir / f"{CHAPTER}-parsed.json").write_text(json.dumps(parsed))
    (cdir / f"{CHAPTER}-event.json").write_text(
        json.dumps({"Event": {"EventID": EV, "Sub-events": _event_subs()}})
    )
    fn.write_chapter_notes(cdir / f"{CHAPTER}-event.json", out, {"1": {"citation"}})
    assert fn.confirm_note(out, BOOK, CHAPTER, "1", EV, "endnote")
    data = json.loads((cdir / f"{CHAPTER}-notes-event.json").read_text())
    kinds = {
        s["source_reference"]["reference_type"]: s["source_reference"]["kind"]
        for s in data["Event"]["Sub-events"]
    }
    assert kinds["endnote"] == "prose"  # only the endnote was touched
    assert kinds["footnote"] == "citation"
    ids = {
        s["source_reference"]["reference_type"]: s["Sub-eventID"]
        for s in data["Event"]["Sub-events"]
    }
    assert ids["footnote"] != ids["endnote"]


# --------------------------------------------- entity extraction over the notes-event


def test_notes_events_are_selected_for_core_entity_extraction(book, monkeypatch):
    out, event_file, _ = book
    fn.write_chapter_notes(event_file, out)
    parsed_file = event_file.with_name(f"{CHAPTER}-parsed.json")
    assert fn.notes_events_of([parsed_file]) == [
        event_file.with_name(f"{CHAPTER}-notes-event.json")
    ]
    asked = []
    note26 = footnote_id(BOOK, CHAPTER, 26)

    async def quick(entity):
        async def run(
            event_data, parsed, grok, output_root, meta=None, windows_event=None, **kw
        ):
            asked.append((entity, windows_event))
            return {"count": 1, "links": {note26: ["01JABCDEFGHJKMNPQRSTVWXYZ8"]}}

        return run

    for name, fname in (
        ("dates", "extract_dates_batch_async"),
        ("places", "extract_places_batch_async"),
    ):
        monkeypatch.setattr(bp, fname, asyncio.run(quick(name)))

    async def groups_people(
        event_data, grok, root, meta=None, windows_event=None, **kw
    ):
        asked.append(("people", windows_event))
        return {"count": 1, "links": {note26: ["01JABCDEFGHJKMNPQRSTVWXYZ8"]}}

    monkeypatch.setattr(bp, "extract_people_groups_batch_async", groups_people)
    monkeypatch.setattr(bp, "extract_people_batch_async", groups_people)
    res = asyncio.run(
        bp.process_notes_events(fn.notes_events_of([parsed_file]), None, out, {}, 1)
    )
    assert res["processed"] == 1 and res["failed"] == 0
    # the window event the extractors are asked about IS the notes-event: its id, its footnote text
    _, wev = asked[0]
    assert wev["Event"]["EventID"] == event_id(
        BOOK, "chapter4", fn.notes_section(CHAPTER)
    )
    texts = [
        t for w in wev["Event"]["Sub-events"] for t in w["Sub-event_fulltext"].values()
    ]
    assert " ".join(texts).count(P65) == 1 and P26 in " ".join(texts)
    # every answer is attributed to the footnote's own sub-event: provenance leads to the note
    by, _ = _notes_by_number(out)
    assert by["26"]["people"] == ["01JABCDEFGHJKMNPQRSTVWXYZ8"]
    assert by["26"]["source_reference"]["source_Sub-eventID"] == SE3


def test_phase2_runs_the_notes_pass_without_the_supplemental_extractor(
    book, monkeypatch
):
    import phase2_extract as p2

    out, event_file, _ = book
    fn.write_chapter_notes(event_file, out)
    calls = {}

    async def fake(files, *a, **k):
        calls["files"] = files
        return {"processed": 1, "failed": 0, "chapters": []}

    monkeypatch.setattr(bp, "process_notes_events", fake)
    optional = []
    monkeypatch.setattr(
        p2,
        "_extract_optional_entities",
        lambda ef, pf, g, paths, cfg, log, supplemental=True: optional.append(
            (ef.name, supplemental)
        ),
    )
    import logging

    done = p2._extract_notes_entities(
        [event_file.with_name(f"{CHAPTER}-parsed.json")],
        None,
        out,
        {},
        {},
        1,
        None,
        logging.getLogger("t"),
        optional=True,
    )
    assert done == (1, 0)
    assert calls["files"][0].name == f"{CHAPTER}-notes-event.json"
    assert optional == [(f"{CHAPTER}-notes-event.json", False)]  # never re-supplemented


def test_chapter_loop_starts_from_parsed_files_only(book):
    """The cause of the missing extraction: the chapter loop pairs each ``-parsed.json`` with ONE
    ``-event.json``; a notes-event has no parsed file, so it was never listed."""
    out, event_file, _ = book
    fn.write_chapter_notes(event_file, out)
    parsed_files = sorted(event_file.parent.glob("*-parsed.json"))
    assert [p.name for p in parsed_files] == [f"{CHAPTER}-parsed.json"]
    assert chapter_key(json.loads(parsed_files[0].read_text())) == "chapter4"


# ----------------------------------------------- notes belong to ONE file (chunks, sections)


def _chapter_files(out, stem, paragraphs, footnotes, section_id=None):
    cdir = out / "content" / BOOK
    cdir.mkdir(parents=True, exist_ok=True)
    parsed = {
        "book": BOOK,
        "chapter_number": 4,
        "chapter_title": "T",
        "paragraphs": paragraphs,
        "footnotes": footnotes,
    }
    if section_id:
        parsed["section_id"] = section_id
    (cdir / f"{stem}-parsed.json").write_text(json.dumps(parsed))
    sub = {"Sub-eventID": SE1, "Sub-event_fulltext": {"Paragraph_001": "x"}}
    (cdir / f"{stem}-event.json").write_text(
        json.dumps({"Event": {"EventID": EV, "Sub-events": [sub]}})
    )
    return cdir / f"{stem}-event.json"


def _paras(first, last):
    return [
        {"absolute_number": n, "page_number": n, "text": f"Text {n}.<sup>[{n}]</sup>"}
        for n in range(first, last + 1)
    ]


def _note(number, para, text=None, **extra):
    return {
        "number": number,
        "kind": "footnote",
        "paragraph_number": para,
        "text": text or f"Note {number}.",
        **extra,
    }


def _written(event_file):
    data = json.loads(fn.notes_event_path(event_file).read_text())["Event"]
    return data["EventID"], {
        s["Sub-eventID"]: s["source_reference"]["reference_number"]
        for s in data["Sub-events"]
    }


def test_chunk_files_each_write_only_their_own_notes_with_distinct_ids(tmp_path):
    out = tmp_path / "output"
    # phase1_parse writes the chapter's WHOLE note list into every chunk; chunks share 3 paragraphs
    notes = [_note(1, 2), _note(2, 4), _note(3, 7), _note(4, 0), _note(5, 9)]
    c0 = _chapter_files(out, "chapter4c00", _paras(1, 5), notes, "full-c00")
    c1 = _chapter_files(out, "chapter4c01", _paras(3, 9), notes, "full-c01")
    assert fn.write_chapter_notes(c0, out) and fn.write_chapter_notes(c1, out)
    ev0, in0 = _written(c0)
    ev1, in1 = _written(c1)
    # paragraph 4 is shared: note 2 belongs to the FIRST chunk; unanchored note 4 too
    assert sorted(in0.values()) == ["1", "2", "4"]
    assert sorted(in1.values()) == ["3", "5"]
    assert not set(in0) & set(in1)  # no id in two files
    assert ev0 != ev1
    assert footnote_id(BOOK, "chapter4c00", 1) in in0
    assert footnote_id(BOOK, "chapter4c01", 3) in in1
    assert len(list((out / "narrative_notes").glob("note_*.json"))) == 5


def test_sections_with_restarted_numbering_do_not_collide(tmp_path):
    out = tmp_path / "output"
    a = _chapter_files(
        out, "chapter4a", _paras(1, 3), [_note(1, 1, "A one."), _note(2, 2)]
    )
    b = _chapter_files(
        out, "chapter4b", _paras(4, 6), [_note(1, 4, "B one."), _note(2, 5)]
    )
    fn.write_chapter_notes(a, out)
    fn.write_chapter_notes(b, out)
    (ev_a, in_a), (ev_b, in_b) = _written(a), _written(b)
    assert sorted(in_a.values()) == sorted(in_b.values()) == ["1", "2"]
    assert not set(in_a) & set(in_b) and ev_a != ev_b
    texts = {
        json.loads(p.read_text())["NoteSubEventID"]: p
        for p in (out / "narrative_notes").glob("note_*.json")
    }
    assert len(texts) == 4  # none overwrote another
    # the bibliography mentions of each section name that section's own notes
    sub = fn.notes_event_path(b)
    data = json.loads(sub.read_text())
    one = next(
        s
        for s in data["Event"]["Sub-events"]
        if s["source_reference"]["reference_number"] == "1"
    )
    assert list(one["Sub-event_fulltext"].values()) == ["B one."]


def test_a_repeated_number_keeps_both_texts_under_occurrence_ids_and_warns_once(
    tmp_path, monkeypatch
):
    out = tmp_path / "output"
    notes = [
        _note(5, 1, "First five."),
        _note(5, 2, "Second five."),
        _note(None, 3, "No number."),
    ]
    ev = _chapter_files(out, "chapter4full", _paras(1, 3), notes)
    warned = []
    monkeypatch.setattr(
        bib, "observe_warn_counted", lambda *a, **k: warned.append((a[:2], k))
    )
    fn.write_chapter_notes(ev, out)
    fn.write_chapter_notes(ev, out)  # a second pass: ids unchanged
    data = json.loads(fn.notes_event_path(ev).read_text())["Event"]["Sub-events"]
    assert [list(s["Sub-event_fulltext"].values())[0] for s in data] == [
        "First five.",
        "Second five.",
        "No number.",
    ]
    assert [s["Sub-eventID"] for s in data] == [
        footnote_id(BOOK, "chapter4full", "5"),
        footnote_id(BOOK, "chapter4full", "5#2"),
        footnote_id(BOOK, "chapter4full", "#1"),
    ]
    assert {w[0][1] for w in warned} == {"note_number_repeated", "note_without_number"}
    assert next(k for a, k in warned if a[1] == "note_number_repeated")["number"] == "5"


# ------------------------------------------------------------------------- hygiene


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "data:text/html,x", "file:///etc/passwd"]
)
def test_a_non_http_note_url_reaches_no_record(tmp_path, url):
    out = tmp_path / "output"
    ev = _chapter_files(
        out,
        "chapter4full",
        _paras(1, 2),
        [
            _note(1, 1, "Doc A.", url=url),
            _note(2, 2, "Doc B.", url="https://example.org/a"),
        ],
    )
    fn.write_chapter_notes(ev, out)
    data = json.loads(fn.notes_event_path(ev).read_text())["Event"]["Sub-events"]
    assert "source_url" not in data[0]["source_reference"]
    assert data[1]["source_reference"]["source_url"] == "https://example.org/a"
    pointers = {
        json.loads(p.read_text())["reference_number"]: json.loads(p.read_text())
        for p in (out / "narrative_notes").glob("note_*.json")
    }
    assert pointers["1"]["source_url"] is None
    assert pointers["2"]["source_url"] == "https://example.org/a"
    material = bib._note_to_material({"number": 1, "text": "Doc A.", "url": url})
    assert material is not None and material["source_url"] == ""


def test_http_url_or_none():
    from src.utils.url_hygiene import http_url_or_none

    assert http_url_or_none(" HTTPS://x.org/a ") == "HTTPS://x.org/a"
    assert http_url_or_none("javascript:alert(1)") is None
    assert http_url_or_none(None) is None and http_url_or_none(5) is None


def test_anchor_sentence_scans_a_bounded_stretch_before_the_marker():
    text = "x" * 50000 + " Real sentence here.<sup>[1]</sup>"
    assert fn.anchor_sentence(text, 1).endswith("Real sentence here.")
    assert len(fn.anchor_sentence(text, 1)) < 4100


def test_a_rewrite_without_classes_keeps_the_kind_a_pass_set(book):
    out, event_file, _ = book
    fn.write_chapter_notes(event_file, out, {"3": {"hybrid"}})
    fn.write_chapter_notes(event_file, out)  # no classes: keep, do not recompute
    by, _ = _notes_by_number(out)
    assert by["3"]["source_reference"]["kind"] == "hybrid"


def test_the_pointer_repeats_only_a_prefix_of_the_note(book):
    out, event_file, _ = book
    fn.write_chapter_notes(event_file, out)
    by, _ = _notes_by_number(out)
    p = json.loads(fn.pointer_path(out, by["26"]["Sub-eventID"]).read_text())
    assert all(len(m["verbatim_reference"]) <= 80 for m in p["mentions"])
    assert P26.startswith(p["mentions"][0]["verbatim_reference"])


def test_a_run_with_notes_but_no_notes_event_warns_once(book, monkeypatch):
    out, event_file, _ = book
    seen = []
    monkeypatch.setattr(fn, "observe_warn_counted", lambda *a, **k: seen.append((a, k)))
    parsed_file = event_file.with_name(f"{CHAPTER}-parsed.json")
    assert (
        fn.observe_unwritten_notes([parsed_file], "supplemental_material is disabled")
        == 1
    )
    assert seen and "enable supplemental_material" in seen[0][1]["note"]
    fn.write_chapter_notes(event_file, out)
    seen.clear()
    assert fn.observe_unwritten_notes([parsed_file], "x") == 0 and not seen

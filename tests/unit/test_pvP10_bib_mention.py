"""P10: bibliography mention provenance (SourceSectionID/EventID from the note) + schema."""

import json

from src.extraction import bibliography as B
from src.schemas import bibliography_output as S
from src.extraction.bibliography import new_ulid

import jsonschema


def _find_schema():
    for name in dir(S):
        v = getattr(S, name)
        if isinstance(v, dict) and "properties" in v and "mentions" in v["properties"]:
            return v
    raise AssertionError("no bibliography schema")


def test_note_ids_reach_mention():
    sid, eid, sub = new_ulid(), new_ulid(), new_ulid()
    note = {
        "number": 3,
        "text": "Smith, Book, p. 4.",
        "SourceSectionID": sid,
        "EventID": eid,
        "Sub-eventID": sub,
    }
    material = B._note_to_material(note)
    m = B._build_mention(material, "Bk", "ch1")
    assert (m["SourceSectionID"], m["EventID"], m["Sub-eventID"]) == (sid, eid, sub)


def test_note_without_ids_or_bad_ids_adds_none():
    m = B._build_mention(
        B._note_to_material({"number": 1, "text": "X, Y.", "EventID": "bad"}), "Bk", "c"
    )
    assert not {"SourceSectionID", "EventID", "Sub-eventID"} & set(m)


def test_deterministic_pass_stores_source_section(tmp_path):
    sid = new_ulid()
    pf = tmp_path / "ch1-parsed.json"
    pf.write_text(
        json.dumps(
            {
                "footnotes": [
                    {
                        "number": 1,
                        "text": "Smith, Book One, p. 4.",
                        "SourceSectionID": sid,
                    }
                ]
            }
        )
    )
    out = tmp_path / "out"
    B.extract_bibliography_deterministic(pf, out, book="Bk", chapter="ch1")
    recs = [
        json.loads(p.read_text()) for p in (out / "bibliography").glob("bib_*.json")
    ]
    assert recs and recs[0]["mentions"][0]["SourceSectionID"] == sid


def test_schema_mention_sub_event_nullable_and_nothing_required_yet():
    """2.40 is a FORWARD step: requiring any mention key is a breaking step left to the owner (no mention id since D38)."""
    items = _find_schema()["properties"]["mentions"]["items"]
    assert "required" not in items
    assert "null" in items["properties"]["Sub-eventID"]["type"]
    assert "SourceSectionID" in items["properties"]
    v = jsonschema.Draft7Validator(items)
    assert not list(v.iter_errors({"EventID": new_ulid(), "Sub-eventID": None}))
    assert not list(v.iter_errors({"book": "x"}))  # an old mention stays valid


def _real_chapter(tmp_path, with_record=True):
    """A chapter laid out as production writes it: parsed notes carry NO ids; the source_section
    record sits under content/<book>/source_section/ keyed by the chapter's EventID."""
    from src.utils.deterministic_ids import event_id

    book, title = "Bk", "Chapter One"
    eid = event_id(book, title, "full")
    sid = new_ulid()
    out = tmp_path / "out"
    cdir = out / "content" / book
    (cdir / "source_section").mkdir(parents=True)
    if with_record:
        (cdir / "source_section" / f"{sid}.json").write_text(
            json.dumps({"SourceSectionID": sid, "EventID": eid})
        )
    pf = cdir / "ch1-parsed.json"
    pf.write_text(
        json.dumps(
            {
                "book": book,
                "chapter_title": title,
                "footnotes": [{"number": 1, "text": "Smith, Book One, p. 4."}],
            }
        )
    )
    return pf, out, sid, eid


def _mentions(out):
    recs = [
        json.loads(p.read_text()) for p in (out / "bibliography").glob("bib_*.json")
    ]
    return recs[0]["mentions"]


def test_real_parsed_shape_gets_chapter_ids(tmp_path):
    pf, out, sid, eid = _real_chapter(tmp_path)
    assert B.collect_parsed_notes(pf)[0].get("SourceSectionID") is None
    B.extract_bibliography_deterministic(pf, out, book="Bk", chapter="ch1")
    m = _mentions(out)[0]
    assert (m["SourceSectionID"], m["EventID"]) == (sid, eid)


def test_missing_source_section_is_alerted_and_ids_absent(tmp_path, monkeypatch):
    pf, out, _sid, _eid = _real_chapter(tmp_path, with_record=False)
    seen = []
    monkeypatch.setattr(B, "observe_warn_counted", lambda *a, **k: seen.append(a[1]))
    B.extract_bibliography_deterministic(pf, out, book="Bk", chapter="ch1")
    m = _mentions(out)[0]
    assert "SourceSectionID" not in m and "EventID" not in m
    assert seen == ["chapter_source_section_missing"]

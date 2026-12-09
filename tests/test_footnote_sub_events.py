"""Bibliography mentions are placed in the sub-event that cites them (2026-12-09: all 1,226
USA-E-XChannel bibliography records linked to no sub-event)."""

import json

import pytest

from src.extraction import footnote_sub_events as fse
from src.schemas.bibliography_output import BIBLIOGRAPHY_OUTPUT_SCHEMA

BOOK = "BookA"
EV = "7VSJHRBMBC9B7XKW28R5XXFC8G"
OTHER_EV = "01HX7YZABCDEFGHJKMNPQRSTVA"
S1 = "3MPEQFY01TD68P20TEDTQ8P7GS"
S2 = "1DC0MB65QWERTYXZASDFGHJK8M"
BID = "3A6F5FPVX4PGX41ZQBZAK1BJ5G"


def _tree(tmp_path, *, parsed=True, listed=None):
    content = tmp_path / "content" / BOOK
    content.mkdir(parents=True)
    event = {
        "Event": {
            "EventID": EV,
            "Sub-events": [
                {
                    "Sub-eventID": S1,
                    "Sub-event_fulltext": {
                        "Paragraph_001": "a",
                        "Paragraph_004": "b<sup>[1]</sup>",
                    },
                    "Footnote_References": (listed or {}).get(S1, [1]),
                },
                {
                    "Sub-eventID": S2,
                    "Sub-event_fulltext": {
                        "Paragraph_005": "c<sup>[2]</sup> d<sup>[3]</sup>"
                    },
                    "Footnote_References": (listed or {}).get(
                        S2, [2]
                    ),  # note 3 not listed
                },
            ],
        }
    }
    (content / "chapter3full-event.json").write_text(json.dumps(event))
    if parsed:
        notes = [
            {"number": 1, "paragraph_number": 4},
            {"number": 2, "paragraph_number": 5},
            {"number": 3, "paragraph_number": 5},
        ]
        (content / "chapter3full-parsed.json").write_text(
            json.dumps({"footnotes": notes})
        )
    (tmp_path / "bibliography").mkdir()
    return tmp_path


def _bib(tmp_path, mentions, name="bib_0123456789abcdef.json"):
    rec = {"BibliographyID": BID, "title": "JCS 132d Mtg", "mentions": mentions}
    (tmp_path / "bibliography" / name).write_text(json.dumps(rec))
    return tmp_path / "bibliography" / name


def _m(number, **kw):
    return {"book": BOOK, "chapter": "chapter3full", "reference_type": "footnote",
            "reference_number": str(number), **kw}  # fmt: skip


def _mentions(path):
    return json.loads(path.read_text())["mentions"]


def test_a_note_is_placed_by_the_paragraph_its_marker_is_in(tmp_path):
    root = _tree(tmp_path)
    f = _bib(root, [_m(1), _m(3)])
    counts = fse.anchor_bibliography(root, BOOK)
    got = {m["reference_number"]: m for m in _mentions(f)}
    assert got["1"]["Sub-eventID"] == S1 and got["1"]["EventID"] == EV
    assert (
        got["3"]["Sub-eventID"] == S2
    )  # not in Footnote_References: found by its paragraph
    assert counts["by_paragraph"] == 2 and counts["records_changed"] == 1


def test_without_the_parsed_chapter_footnote_references_are_used(tmp_path):
    root = _tree(tmp_path, parsed=False)
    f = _bib(root, [_m(2), _m(3)])
    counts = fse.anchor_bibliography(root, BOOK)
    got = {m["reference_number"]: m for m in _mentions(f)}
    assert got["2"]["Sub-eventID"] == S2 and counts["by_footnote_references"] == 1
    assert (
        "Sub-eventID" not in got["3"]
    )  # listed nowhere and no paragraph: left, counted
    assert counts["note_not_in_any_sub_event"] == 1


def test_the_two_copies_of_one_note_become_one_mention(tmp_path):
    root = _tree(tmp_path)
    deterministic = _m(1, verbatim_reference="JCS 132d Mtg, 28 Nov 43.")
    grok = _m(1, EventID=EV, SourceSectionID="01M9CBZCH8H1N63K2SZNB0DP42")
    f = _bib(root, [deterministic, grok])
    counts = fse.anchor_bibliography(root, BOOK)
    (only,) = _mentions(f)
    assert only["Sub-eventID"] == S1 and only["EventID"] == EV
    assert only["verbatim_reference"].startswith("JCS")  # nothing lost from either copy
    assert only["SourceSectionID"] == "01M9CBZCH8H1N63K2SZNB0DP42"
    assert counts["mentions_folded"] == 1


def test_a_placed_mention_and_another_events_id_are_never_changed(tmp_path):
    root = _tree(tmp_path)
    placed = _m(1, EventID=EV, **{"Sub-eventID": S2})  # Grok placed it elsewhere: kept
    foreign = _m(2, EventID=OTHER_EV)
    f = _bib(root, [placed, foreign])
    counts = fse.anchor_bibliography(root, BOOK)
    ms = _mentions(f)
    assert ms[0]["Sub-eventID"] == S2 and "Sub-eventID" not in ms[1]
    assert counts["already_placed"] == 1 and counts["event_mismatch"] == 1
    assert counts["records_changed"] == 0


def test_a_bibliography_entry_without_a_note_number_is_counted_not_guessed(tmp_path):
    root = _tree(tmp_path)
    f = _bib(root, [_m("", reference_type="bibliography")])
    counts = fse.anchor_bibliography(root, BOOK)
    assert "Sub-eventID" not in _mentions(f)[0] and counts["no_note_number"] == 1


def test_another_books_mention_is_left_alone(tmp_path):
    root = _tree(tmp_path)
    f = _bib(root, [{**_m(1), "book": "OtherBook"}])
    fse.anchor_bibliography(root, BOOK)
    assert "Sub-eventID" not in _mentions(f)[0]


def test_it_is_idempotent_and_the_record_passes_the_schema(tmp_path):
    import jsonschema

    root = _tree(tmp_path)
    f = _bib(root, [_m(1), _m(2)])
    fse.anchor_bibliography(root, BOOK)
    first = f.read_text()
    again = fse.anchor_bibliography(root, BOOK)
    assert f.read_text() == first and again["records_changed"] == 0
    jsonschema.validate(json.loads(first), BIBLIOGRAPHY_OUTPUT_SCHEMA)


@pytest.mark.parametrize(
    "number,key",
    [(119, "119"), ("119", "119"), (" 0119 ", "119"), ("a", "a"), (None, "")],
)
def test_note_key(number, key):
    assert fse.note_key(number) == key


def test_the_link_step_places_bibliography_before_it_links(tmp_path):
    from src.extraction.sub_event_links import link_sub_events

    root = _tree(tmp_path)
    _bib(root, [_m(1)])
    link_sub_events(root, BOOK)
    event = json.loads(
        (root / "content" / BOOK / "chapter3full-event.json").read_text()
    )
    sub = {s["Sub-eventID"]: s for s in event["Event"]["Sub-events"]}
    assert sub[S1]["bibliography"] == [BID]  # the sub-event now lists the work it cites


def test_two_citations_under_one_note_number_are_both_kept(tmp_path):
    """'Ibid., 45; Ibid., 67' under note 1: two citations of the work - never folded."""
    root = _tree(tmp_path)
    f = _bib(
        root,
        [
            _m(1, verbatim_reference="Ibid., p. 45."),
            _m(1, verbatim_reference="Ibid., p. 67."),
        ],
    )
    counts = fse.anchor_bibliography(root, BOOK)
    quotes = sorted(m["verbatim_reference"] for m in _mentions(f))
    assert quotes == ["Ibid., p. 45.", "Ibid., p. 67."]
    assert counts["mentions_folded"] == 0 and counts["kept_apart_quotes_differ"] == 1


def test_a_chapter_without_its_parsed_file_is_counted(tmp_path):
    root = _tree(tmp_path, parsed=False)
    _bib(root, [_m(2)])
    assert fse.anchor_bibliography(root, BOOK)["chapters_without_parsed"] == 1


def test_a_failing_anchor_step_is_alerted_and_the_links_still_run(
    tmp_path, monkeypatch, caplog
):
    import logging

    from src.extraction import sub_event_links

    root = _tree(tmp_path)
    _bib(root, [_m(1)])
    monkeypatch.setattr(
        fse, "anchor_bibliography", lambda *a: (_ for _ in ()).throw(OSError("disk"))
    )
    with caplog.at_level(logging.ERROR):
        sub_event_links.link_sub_events(root, BOOK)
    assert "footnote_sub_events.anchor_failed" in caplog.text
    event = json.loads(
        (root / "content" / BOOK / "chapter3full-event.json").read_text()
    )
    assert all(
        "bibliography" in s for s in event["Event"]["Sub-events"]
    )  # links still ran


def test_a_symlinked_record_is_skipped_and_counted(tmp_path):
    import os

    root = _tree(tmp_path)
    outside = tmp_path / "elsewhere.json"
    outside.write_text(json.dumps({"BibliographyID": BID, "mentions": [_m(1)]}))
    os.symlink(outside, root / "bibliography" / "bib_fedcba9876543210.json")
    counts = fse.anchor_bibliography(root, BOOK)
    assert counts["symlink_skipped"] == 1
    assert "Sub-eventID" not in json.loads(outside.read_text())["mentions"][0]

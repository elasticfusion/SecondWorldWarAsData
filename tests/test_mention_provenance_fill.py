"""Every mention names its book; a casualty with no quote takes its description only when it is
verbatim (2026-12-10: validate_phase2 warned 2,678 "a mention has no book" and 92 casualties
with no quote on USA-E-XChannel)."""

import json
from pathlib import Path
from unittest import mock

from src.extraction import mention_repairs as mr

EV = "7VSJHRBMBC9B7XKW28R5XXFC8G"
S1 = "3MPEQFY01TD68P20TEDTQ8P7GS"
SENTENCE = (
    "Many of the men of Company E, hard hit and exhausted in their efforts to wade ashore, "
    "flopped on the sand and crawled in ahead of the tide"
)


# --- at the source: the extractors -----------------------------------------------------------


def test_an_equipment_mention_names_its_book_when_the_event_has_no_metadata():
    from src.extraction.equipment import EquipmentExtraction, _build_mention
    from src.grok_client import current_book

    eq = EquipmentExtraction.model_validate(
        {"common_name": "M4 Sherman", "technical_identifier": "M4", "category": "armor"}
    )
    event = {
        "Event": {"EventID": EV, "Sub-events": [{"Sub-eventID": S1}]}
    }  # no "metadata"
    token = current_book.set("USA-E-XChannel")
    try:
        m = _build_mention(eq, event, None, None, None, [], {}, Path("."), {})
    finally:
        current_book.reset(token)
    assert m["book"] == "USA-E-XChannel"


def test_a_casualty_event_context_names_its_book():
    from src.extraction import casualties as C

    with mock.patch(
        "src.extraction.equipment_disambiguation.resolve_designation", return_value=None
    ):
        casualty = C._build_casualty(
            {"type": "killed", "description": "x", "original_text": "Q."}, EV, S1, "B",
            "chapter8full", 3,
            {}, {}, {}, {}, {},
        )  # fmt: skip
    # the chapter is the event file's name, set by mention_repairs (not the title passed here)
    assert casualty["event_context"] == {"EventID": EV, "Sub-eventID": S1, "book": "B"}


# --- the repair of stored records ------------------------------------------------------------


def _tree(tmp_path):
    content = tmp_path / "content" / "B"
    content.mkdir(parents=True)
    (content / "chapter8full-event.json").write_text(
        json.dumps({"Event": {"EventID": EV, "Sub-events": [{"Sub-eventID": S1}]}})
    )
    (content / "chapter8full-parsed.json").write_text(
        json.dumps(
            {
                "paragraphs": [
                    {"absolute_number": 4, "text": SENTENCE + "; nearly half died."}
                ]
            }
        )
    )
    return tmp_path


def _write(tmp_path, entity, name, rec):
    d = tmp_path / entity
    d.mkdir(exist_ok=True)
    (d / name).write_text(json.dumps(rec))
    return d / name


def _equipment(mention):
    return {
        "EquipmentID": "01M9CC4Q1CKGT76KCSXAX50GA2",
        "common_name": "M4 Sherman",
        "category": "armor",
        "event_mentions": [mention],
    }


def _casualty(**kw):
    return {
        "CasualtyID": "01M9DYQFNND8GJX392SSSGZZZ2",
        "type": "casualties",
        "event_context": {"EventID": EV, "Sub-eventID": S1},
        **kw,
    }


def test_a_mention_with_no_book_gets_its_event_files_book(tmp_path):
    root = _tree(tmp_path)
    f = _write(
        root, "equipment", "m4.json", _equipment({"EventID": EV, "Sub_eventID": S1})
    )
    counts = mr.repair_mentions(root, "B")
    assert json.loads(f.read_text())["event_mentions"][0]["book"] == "B"
    assert counts["book_filled"] == 1


def test_a_book_already_there_is_never_changed(tmp_path):
    root = _tree(tmp_path)
    f = _write(
        root,
        "equipment",
        "m4.json",
        _equipment({"EventID": EV, "Sub_eventID": S1, "book": "Other"}),
    )
    mr.repair_mentions(root, "B")
    assert json.loads(f.read_text())["event_mentions"][0]["book"] == "Other"


def test_a_casualty_gets_book_chapter_and_a_verbatim_quote(tmp_path):
    root = _tree(tmp_path)
    f = _write(root, "casualties", "c.json", _casualty(description=SENTENCE))
    counts = mr.repair_mentions(root, "B")
    rec = json.loads(f.read_text())
    assert (
        rec["event_context"]["book"] == "B"
        and rec["event_context"]["chapter"] == "chapter8full"
    )
    assert rec["original_text"] == SENTENCE
    assert counts["casualty_quote_from_description"] == 1


def test_a_paraphrased_description_is_never_made_a_quote(tmp_path):
    root = _tree(tmp_path)
    f = _write(
        root,
        "casualties",
        "c.json",
        _casualty(description="Company E lost half its men"),
    )
    counts = mr.repair_mentions(root, "B")
    assert "original_text" not in json.loads(f.read_text())
    assert counts["casualty_quote_not_verbatim"] == 1


def test_an_existing_quote_is_kept(tmp_path):
    root = _tree(tmp_path)
    f = _write(
        root,
        "casualties",
        "c.json",
        _casualty(description=SENTENCE, original_text="kept"),
    )
    mr.repair_mentions(root, "B")
    assert json.loads(f.read_text())["original_text"] == "kept"


def test_it_is_idempotent(tmp_path):
    root = _tree(tmp_path)
    _write(root, "casualties", "c.json", _casualty(description=SENTENCE))
    mr.repair_mentions(root, "B")
    again = mr.repair_mentions(root, "B")
    assert again["records_changed"] == 0


def test_the_validator_reads_a_casualtys_quote_from_the_record(tmp_path):
    """The casualty schema gives event_context no quote field: A3 checks the record's."""
    import sys

    sys.path.insert(0, "scripts")
    import validate_phase2 as V

    class Rep:
        def __init__(self):
            self.warnings = []

        def warn(self, code, msg):
            self.warnings.append(msg)

        def fail(self, *a, **k):
            pass

    rep = Rep()
    rec = _casualty(original_text=SENTENCE)
    rec["event_context"]["book"] = "B"
    V._check_record_mentions("casualties", Path("c.json"), rec, rep)
    assert not rep.warnings


def test_a_casualty_without_a_parsed_chapter_gets_book_and_chapter_but_no_quote(
    tmp_path,
):
    root = _tree(tmp_path)
    (root / "content" / "B" / "chapter8full-parsed.json").unlink()
    f = _write(root, "casualties", "c.json", _casualty(description=SENTENCE))
    mr.repair_mentions(root, "B")
    rec = json.loads(f.read_text())
    assert (
        rec["event_context"]["chapter"] == "chapter8full" and "original_text" not in rec
    )


def test_another_books_mention_is_left_alone(tmp_path):
    root = _tree(tmp_path)
    other = {
        "EventID": "55T9P3JJ6QVDXBG8GABT9QJBCK",
        "Sub_eventID": S1,
    }  # no event file here
    f = _write(root, "equipment", "m4.json", _equipment(other))
    mr.repair_mentions(root, "B")
    assert "book" not in json.loads(f.read_text())["event_mentions"][0]


def test_only_a_bibliography_mentions_list_is_matched_by_note():
    """event_mentions keep their own identity; any other list is matched as before."""
    from src.utils.entity_records import mention_identity, note_identity
    from src.utils.record_merge import _identity_fn

    a = [{"EventID": EV, "Sub_eventID": S1, "original_text": "x"}]
    assert _identity_fn("/event_mentions", [a]) is mention_identity
    b = [{"book": "B", "chapter": "c", "reference_number": "1"}]
    assert _identity_fn("/mentions", [b]) is note_identity
    assert _identity_fn("/related", [b]) is not note_identity

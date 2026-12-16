"""TODO "Biography provenance, identity and languages" item 9 (owner 2026-12-15: "A german book could
easily mention any american general"): the language belongs to the text a mention quotes, not to
the person. A mention takes the language of the chapter paragraph its quote is in (English, or the
language Phase 0 translated it from); the person / group record keeps no constant "English".
"""

import json
import os

os.environ.setdefault("S3_BUCKET", "test-bucket")

from src.extraction import mention_repairs as mr  # noqa: E402
from src.schemas import version_steps as vs  # noqa: E402

EV = "7VSJHRBMBC9B7XKW28R5XXFC8G"
P1 = "01JD00000000000000000000P1"
ENGLISH_SENTENCE = (
    "General Eisenhower arrived at the headquarters in the morning and spoke briefly"
)
GERMAN_SENTENCE = (
    "Generaloberst Jodl reported that the Americans had crossed the river at dawn"
)


def _book(tmp_path, paragraphs):
    content = tmp_path / "content" / "B"
    content.mkdir(parents=True)
    (content / "chapter1-event.json").write_text(json.dumps({"Event": {"EventID": EV}}))
    (content / "chapter1-parsed.json").write_text(
        json.dumps({"paragraphs": paragraphs})
    )
    (tmp_path / "people").mkdir()
    return tmp_path


def _person(out, quote, **mention):
    f = out / "people" / "x.json"
    f.write_text(
        json.dumps(
            {
                "PersonID": P1,
                "name": "X",
                "event_mentions": [{"EventID": EV, "original_text": quote, **mention}],
            }
        )
    )
    return f


MIXED = [
    {"absolute_number": 1, "text": ENGLISH_SENTENCE + "."},
    {"absolute_number": 2, "text": GERMAN_SENTENCE + ".", "translated_from": "German"},
]


def test_a_quote_in_a_translated_paragraph_takes_its_language(tmp_path):
    out = _book(tmp_path, MIXED)
    f = _person(out, GERMAN_SENTENCE)
    counts = mr.repair_mentions(out)
    m = json.loads(f.read_text())["event_mentions"][0]
    assert (m["language"], m["translated"]) == ("German", True)
    assert counts["language_filled"] == 1


def test_a_quote_in_an_english_paragraph_of_a_mixed_chapter_is_english(tmp_path):
    out = _book(tmp_path, MIXED)
    f = _person(out, ENGLISH_SENTENCE)
    mr.repair_mentions(out)
    m = json.loads(f.read_text())["event_mentions"][0]
    assert (m["language"], m["translated"]) == ("English", False)


def test_an_unfound_quote_takes_a_one_language_chapters_language(tmp_path):
    out = _book(tmp_path, [{"absolute_number": 1, "text": ENGLISH_SENTENCE + "."}])
    f = _person(out, "words that are not in the chapter at all, anywhere")
    mr.repair_mentions(out)
    assert json.loads(f.read_text())["event_mentions"][0]["language"] == "English"


def test_an_unfound_quote_in_a_mixed_chapter_is_left_and_counted(tmp_path):
    out = _book(tmp_path, MIXED)
    f = _person(out, "words that are not in the chapter at all, anywhere")
    counts = mr.repair_mentions(out)
    assert "language" not in json.loads(f.read_text())["event_mentions"][0]
    assert counts["language_unplaced"] == 1


def test_a_language_already_there_is_kept(tmp_path):
    out = _book(tmp_path, MIXED)
    f = _person(out, GERMAN_SENTENCE, language="French")
    counts = mr.repair_mentions(out)
    assert json.loads(f.read_text())["event_mentions"][0]["language"] == "French"
    assert counts["language_filled"] == 0


def test_the_record_keeps_no_constant_language(tmp_path):
    from src.utils.file_lock import write_json_with_lock

    out = tmp_path / "output"
    (out / "people").mkdir(parents=True)
    (out / "people_groups").mkdir()
    (out / "places").mkdir()
    person = out / "people" / "p.json"
    assert write_json_with_lock(
        person,
        {"PersonID": P1, "name": "X", "source_language": "English"},
        entity="people",
    )
    assert "source_language" not in json.loads(person.read_text())
    group = out / "people_groups" / "g.json"
    write_json_with_lock(
        group,
        {"GroupID": P1, "group_name": "G", "source_language": "English"},
        entity="people_groups",
    )
    assert "source_language" not in json.loads(group.read_text())


def test_a_stored_record_is_brought_forward_without_it():
    assert vs.TRANSFORMS[("people", "2.36", "2.37")](
        {"name": "X", "source_language": "English"}
    ) == {"name": "X"}
    assert ("people_groups", "2.34", "2.35") in vs.TRANSFORMS
    assert "places" not in vs.NO_RECORD_LANGUAGE  # a place's is its toponym's


def test_a_reclassified_record_carries_no_language_unless_a_place():
    import lambda_handlers.dedup_ui_handler as h

    place = {"PlaceID": P1, "current_name": "Rhine", "source_language": "German"}
    as_group = h._transform_schema(dict(place), "places", "groups")
    assert "source_language" not in as_group
    group = {"GroupID": P1, "group_name": "G"}
    assert "source_language" not in h._transform_schema(dict(group), "groups", "places")


def _write(out, entity, name, record):
    d = out / entity
    d.mkdir(exist_ok=True)
    (d / name).write_text(json.dumps(record))
    return d / name


def test_places_and_groups_get_their_language_too(tmp_path):
    out = _book(tmp_path, MIXED)
    m = {"EventID": EV, "original_text": GERMAN_SENTENCE}
    place = _write(
        out,
        "places",
        "p.json",
        {"PlaceID": P1, "current_name": "R", "event_mentions": [dict(m)]},
    )
    group = _write(
        out,
        "people_groups",
        "g.json",
        {"GroupID": P1, "group_name": "G", "event_mentions": [dict(m)]},
    )
    mr.repair_mentions(out)
    for f in (place, group):
        assert json.loads(f.read_text())["event_mentions"][0]["language"] == "German"


def test_a_quote_across_two_languages_is_left(tmp_path):
    out = _book(tmp_path, MIXED)
    f = _person(out, ENGLISH_SENTENCE + ". " + GERMAN_SENTENCE)
    counts = mr.repair_mentions(out)
    assert "language" not in json.loads(f.read_text())["event_mentions"][0]
    assert counts["language_unplaced"] == 1


def test_a_paragraph_from_several_languages_is_not_one_language(tmp_path):
    out = _book(
        tmp_path,
        [
            {
                "absolute_number": 1,
                "text": GERMAN_SENTENCE + ".",
                "translated_from": "German, French",
            }
        ],
    )
    f = _person(out, GERMAN_SENTENCE)
    counts = mr.repair_mentions(out)
    assert "language" not in json.loads(f.read_text())["event_mentions"][0]
    assert counts["language_unplaced"] == 1


def test_no_event_and_no_parsed_chapter_are_counted_and_said(tmp_path, caplog):
    import logging

    out = _book(tmp_path, MIXED)
    (out / "content" / "B" / "chapter1-parsed.json").unlink()
    _person(out, GERMAN_SENTENCE)
    _write(
        out,
        "places",
        "p.json",
        {
            "PlaceID": P1,
            "current_name": "R",
            "event_mentions": [{"EventID": "", "original_text": "x"}],
        },
    )
    with caplog.at_level(logging.WARNING):
        counts = mr.repair_mentions(out)
    assert counts["language_no_parsed"] == 1 and counts["language_no_event"] == 1
    assert "language_left_unset" in caplog.text


def test_a_place_keeps_its_toponym_language_through_the_guard(tmp_path):
    from src.utils.file_lock import write_json_with_lock

    f = tmp_path / "output" / "places" / "k.json"
    f.parent.mkdir(parents=True)
    write_json_with_lock(
        f,
        {"PlaceID": P1, "current_name": "Köln", "source_language": "German"},
        entity="places",
    )
    assert json.loads(f.read_text())["source_language"] == "German"


def test_a_dropped_language_other_than_english_is_said(tmp_path, caplog):
    import logging

    from src.utils.file_lock import write_json_with_lock

    f = tmp_path / "output" / "people" / "p.json"
    f.parent.mkdir(parents=True)
    with caplog.at_level(logging.WARNING):
        write_json_with_lock(
            f,
            {"PersonID": P1, "name": "X", "source_language": "German"},
            entity="people",
        )
    assert (
        "record_language_dropped" in caplog.text
        and "source_language" not in json.loads(f.read_text())
    )


def test_biography_sources_use_language_names():
    from src.extraction import wikidata_person as wd

    assert wd.language_name("de") == "German" and wd.language_name("en") == "English"
    assert set(wd.COUNTRY_LANGUAGE.values()) <= set(
        wd.LANGUAGE_NAMES
    )  # every language is named


def test_a_mention_of_another_book_is_not_counted_or_said(tmp_path, caplog):
    import logging

    out = _book(tmp_path, MIXED)
    _person(
        out, GERMAN_SENTENCE, EventID="7VSJHRBMBC9B7XKW28R5XXFOTH"
    )  # another book's event
    with caplog.at_level(logging.WARNING):
        counts = mr.repair_mentions(out, "B")
    assert counts["language_no_event"] == 0 and "language_left_unset" not in caplog.text

"""The shared rank + surname person matcher (src/extraction/person_match)."""

from src.extraction.person_match import PersonIndex, person_rec
from src.utils.ids import new_ulid


def _rec(name, rank=None, se=(), position=None, side=None, book="B1"):
    return {
        "PersonID": new_ulid(),
        "name": name,
        "rank": rank,
        "side": side,
        "event_mentions": [
            {
                "Sub_eventID": s,
                "position_at_event": position,
                "original_text": "q",
                "book": book,
            }
            for s in se
        ],
    }


def _index(*recs):
    return PersonIndex([person_rec(r) for r in recs])


def test_one_surname_one_person():
    r = _rec("George V. Millett", "Colonel", se=["S1"])
    person, basis = _index(r).resolve("Millett", "Colonel", ["george", "v"], ["S1"])
    assert person.person_id == r["PersonID"] and basis == "surname+given_name+sub_event"


def test_a_rank_word_in_the_name_is_not_the_surname():
    assert person_rec(_rec("Col. George V. Millett")).surname == "millett"
    assert person_rec(_rec("Gen. Dwight D. Eisenhower Jr.")).surname == "eisenhower"


def test_two_people_with_the_surname_are_ambiguous_until_rank_or_sub_event_settles_it():
    a = _rec("John Smith", "Colonel", se=["S1"])
    b = _rec("Jack Smith", "General", se=["S2"])
    idx = _index(a, b)
    assert idx.resolve("Smith", sub_events=["S1", "S2"]) == (None, "ambiguous")
    assert (
        idx.resolve("Smith", "Colonel", sub_events=["S1", "S2"])[0].person_id
        == a["PersonID"]
    )
    assert idx.resolve("Smith", sub_events=["S2"])[0].person_id == b["PersonID"]


def test_a_given_name_that_conflicts_is_no_match():
    idx = _index(_rec("John Smith", se=["S1"]))
    assert idx.resolve("Smith", given=["robert"], sub_events=["S1"]) == (
        None,
        "given_name_conflict",
    )


def test_an_initial_agrees_with_a_given_name():
    idx = _index(_rec("George V. Millett", se=["S1"]))
    assert idx.resolve("Millett", given=["g"], sub_events=["S1"])[0] is not None


def test_no_person():
    assert _index(_rec("John Smith")).resolve("Jones") == (None, "no_person")


def test_a_record_without_an_id_or_a_name_is_skipped():
    assert person_rec({"name": "X"}) is None
    assert person_rec({"PersonID": new_ulid()}) is None


def test_load_reads_the_people_dir(tmp_path):
    import json

    d = tmp_path / "people"
    d.mkdir()
    r = _rec("Raymond O. Barton", "General", se=["S1"], position="Division commander")
    (d / "barton.json").write_text(json.dumps(r))
    (d / "index.json").write_text("{}")
    idx = PersonIndex.load(d)
    assert idx.by_sub_event["S1"][0].name == "Raymond O. Barton"
    assert PersonIndex.load(tmp_path / "none").by_surname == {}


# ---- review fix M4: a lone surname is not enough --------------------------------------------------


def test_a_lone_surname_without_a_sub_event_or_book_and_rank_is_no_match_and_is_counted():
    idx = _index(_rec("George V. Millett", "Colonel", se=["S1"]))
    assert idx.resolve("Millett") == (None, "no_context")
    assert idx.resolve("Millett", "Colonel", sub_events=["S9"]) == (None, "no_context")
    assert (
        idx.resolve("Millett", "Colonel", book="B1")[0] is not None
    )  # book + rank family
    assert idx.resolve("Millett", book="B1") == (None, "no_context")  # no rank: no
    assert idx.resolve("Millett", "Colonel", book="OTHER") == (None, "no_context")
    assert idx.why == {"no_context": 4}


def test_a_book_and_rank_match_names_its_basis():
    idx = _index(_rec("George V. Millett", "Colonel", se=["S1"]))
    person, basis = idx.resolve("Millett", "Colonel", book="B1")
    assert person is not None and basis == "surname+book_rank"


def test_a_rank_that_fits_no_candidate_does_not_fall_back_to_all_of_them():
    a = _rec("John Smith", "Colonel", se=["S1"])
    b = _rec("Jack Smith", "Colonel", se=["S1"])
    idx = _index(a, b)
    assert idx.resolve("Smith", "General", sub_events=["S1"]) == (None, "rank_conflict")
    assert idx.resolve("Smith", sub_events=["S1"]) == (None, "ambiguous")


def test_a_person_with_no_given_name_fits_a_given_name_only_through_the_sub_event():
    idx = _index(_rec("Barton", "General", se=["S1"]))
    assert idx.resolve("Barton", given=["raymond"], sub_events=["S1"])[0] is not None
    other = _index(_rec("Barton", "General", se=["S1"]))
    assert other.resolve("Barton", "General", given=["raymond"], book="B1") == (
        None,
        "given_name_conflict",
    )
    assert (
        other.resolve("Barton", "General", book="B1")[0] is not None
    )  # no given: fits


def test_people_of_another_book_are_not_matched_by_book_and_rank():
    idx = _index(_rec("George V. Millett", "Colonel", se=["S1"], book="B2"))
    assert idx.resolve("Millett", "Colonel", book="B1") == (None, "no_context")


def test_side_comes_from_nationality_when_the_record_has_none():
    from src.extraction.person_match import _side

    assert _side({"nationality": "USA"}) == "allied"
    assert _side({"nationality": "DEU"}) == "axis"
    assert _side({"side": "axis", "nationality": "USA"}) == "axis"
    assert _side({}) is None

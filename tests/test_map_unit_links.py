"""A map unit label is read as notation when the map is linked (owner 2026-12-16): the unit is found
or made by its designation, the commander is linked to his person record and names the map back.
"""

import json
import logging

import jsonschema
import pytest

from src.extraction import map_feature_links as links
from src.extraction import map_person_match as pm
from src.schemas.map_features_output import MAP_FEATURES_OUTPUT_SCHEMA
from tests.test_map_features import (  # noqa: F401 - the offline-lookups fixture is autouse
    LEGEND,
    MAP_ID,
    FakeGrok,
    _no_web_lookups,
    _records,
    _step,
    _tree,
)

BOOK = "USA-E-XChannel"
P_MILLETT = "01HZZZZZZZZZZZZZZZZZZZZPM1"


def _group(out, name):
    from src.extraction.entity_writers import find_or_create_group

    f = find_or_create_group({"group_name": name}, out / "people_groups", BOOK)
    assert f
    return json.loads(f.read_text())["GroupID"]


def _person(out, pid, name, rank, book=BOOK):
    mention = (
        [
            {
                "EventID": "01HZZZZZZZZZZZZZZZZZZZZEV1",
                "Sub_eventID": "01HZZZZZZZZZZZZZZZZZZZZSA1",
                "Event_Name": "e",
                "Sub_event_Name": "s",
                "book": book,
                "original_text": name,
            }
        ]
        if book
        else []
    )
    d = out / "people"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name.lower()}.json").write_text(
        json.dumps(
            {"PersonID": pid, "name": name, "rank": rank, "event_mentions": mention}
        )
    )


def _linker(tmp_path, groups=(), people=()):
    out = _tree(tmp_path, places=())
    for g in groups:
        _group(out, g)
    for args in people:
        _person(out, *args)
    linker = links.Linker(out, BOOK)
    return out, linker


def _group_names(out):
    return {r["group_name"] for r in _records(out / "people_groups")}


# --- the linker -----------------------------------------------------------------------------


def test_a_division_symbol_label_finds_the_division_by_its_name(tmp_path):
    out, linker = _linker(tmp_path, groups=["4th Infantry Division"])
    link = linker.unit("XX 4", "friend", "division", "infantry")
    assert link.gid and link.sub_unit is None
    assert _group_names(out) == {"4th Infantry Division"}  # nothing made


def test_a_new_unit_is_created_by_its_designation_never_by_the_raw_label(tmp_path):
    out, linker = _linker(tmp_path)
    link = linker.unit("XX 4", "friend", "division", "infantry")
    assert link.gid
    assert _group_names(out) == {
        "4th Division"
    }  # owner 2026-12-01: new units are created


def test_a_label_that_names_only_a_commander_makes_no_group(tmp_path):
    out, linker = _linker(
        tmp_path, people=[(P_MILLETT, "George V. Millett", "Colonel")]
    )
    link = linker.unit("Col. Millett", "friend", "battalion", "airborne")
    assert link.gid is None and link.person_id == P_MILLETT
    assert _group_names(out) == set()


def test_a_label_that_does_not_read_cleanly_makes_no_group(tmp_path):
    out, linker = _linker(tmp_path)
    for label in ("2 XX 1", "1st and 2d Bns 501st Prcht Inf", "A 2 Rn", "116"):
        assert linker.unit(label, "friend", "regiment", "infantry").gid is None
    assert _group_names(out) == set()


def test_a_bare_number_designation_is_never_a_group_name(tmp_path):
    # "Elms 507th" reads as the 507th, a number only: found when it exists, never created
    out, linker = _linker(tmp_path)
    assert linker.unit("Elms 507th", "friend", "battalion", "airborne").gid is None
    assert _group_names(out) == set()


def test_elements_of_a_regiment_are_the_regiment_with_the_part_kept(tmp_path):
    out, linker = _linker(
        tmp_path,
        groups=["507th Parachute Infantry"],
        people=[(P_MILLETT, "George V. Millett", "Colonel")],
    )
    link = linker.unit(
        "Elms 507th Col Millett",
        "friend",
        "battalion",
        "airborne",
        "commander: Col Millett",
    )
    assert link.gid and link.sub_unit == "elements"
    assert (link.commander, link.person_id) == ("Col Millett", P_MILLETT)
    assert _group_names(out) == {"507th Parachute Infantry"}


def test_a_battalion_fraction_is_the_regiment_with_its_battalion(tmp_path):
    out, linker = _linker(tmp_path, groups=["507th Parachute Infantry"])
    link = linker.unit("2/507", "friend", "battalion", "airborne")
    assert link.gid and link.sub_unit == "2d Battalion"


def test_the_commander_comes_from_additional_information_when_the_label_has_none(
    tmp_path,
):
    _out, linker = _linker(
        tmp_path, people=[(P_MILLETT, "George V. Millett", "Colonel")]
    )
    link = linker.unit(
        "2/507", "friend", "battalion", "airborne", "commander: Col Millett"
    )
    assert link.commander == "Col Millett" and link.person_id == P_MILLETT


def test_the_unit_by_exact_name_when_it_has_no_number(tmp_path):
    out, linker = _linker(tmp_path, groups=["Panzer Lehr"])
    gid = linker.unit("Lehr (-)", "hostile", "division", "armored").gid
    assert gid and _group_names(out) == {"Panzer Lehr"}


# --- a whole map, end to end ----------------------------------------------------------------

NOTATION_TILE = {
    "places": [{"label": "les Landes", "name_en": None}],
    "units": [
        {
            "label": "Elms 507th Col Millett",
            "affiliation": "friend",
            "echelon": "battalion",
            "branch": "airborne",
            "anchor": "les Landes",
            "commander": "Col Millett",
        },
        {
            "label": "K 116",
            "affiliation": "friend",
            "echelon": "company",
            "branch": "infantry",
            "anchor": "les Landes",
        },
        {
            "label": "Col. Millett",
            "affiliation": "friend",
            "echelon": "battalion",
            "branch": "airborne",
            "anchor": "les Landes",
        },
    ],
    "lines": [],
    "areas": [],
}


def _read_notation_map(tmp_path):
    out = _tree(tmp_path, places=("les Landes",))
    (out / "content" / "Book").mkdir(parents=True)  # the book the map is printed in
    _group(out, "507th Parachute Infantry")
    _person(out, P_MILLETT, "George V. Millett", "Colonel")
    client = FakeGrok(tile=NOTATION_TILE, legend=LEGEND)
    _step(out, client)
    return out


def _unit_props(out):
    fc = json.loads((out / "map_features" / f"{MAP_ID}.json").read_text())
    jsonschema.validate(fc, MAP_FEATURES_OUTPUT_SCHEMA)
    return fc, {
        f["properties"]["original_label"]: f["properties"]
        for f in fc["features"]
        if f["properties"]["feature_kind"] == "unit_position"
    }


def test_a_map_of_notation_links_the_unit_the_part_and_the_commander(tmp_path):
    out = _read_notation_map(tmp_path)
    _fc, by = _unit_props(out)
    regiment = next(
        r
        for r in _records(out / "people_groups")
        if r["group_name"].startswith("507th")
    )
    elms = by["Elms 507th Col Millett"]
    assert elms["GroupID"] == regiment["GroupID"] and elms["sub_unit"] == "elements"
    assert elms["commander"] == "Col Millett" and elms["PersonID"] == P_MILLETT


def test_a_company_label_and_a_commander_only_label(tmp_path):
    out = _read_notation_map(tmp_path)
    _fc, by = _unit_props(out)
    assert by["K 116"]["sub_unit"] == "Company K" and by["K 116"]["GroupID"]
    assert by["Col. Millett"]["GroupID"] is None
    assert by["Col. Millett"]["PersonID"] == P_MILLETT


def test_groups_are_made_from_designations_never_from_the_printed_label(tmp_path):
    from src.utils.deterministic_ids import book_id

    out = _read_notation_map(tmp_path)
    fc, _by = _unit_props(out)
    names = _group_names(out)
    assert "116th Infantry" in names  # made from the designation
    assert not {"K 116", "Elms 507th Col Millett", "Col. Millett"} & names
    # the fixture map names no reference: its book is the one the map was read for
    assert fc["book"] == "Book" and fc["BookID"] == book_id("Book")


def test_the_person_and_the_unit_name_each_other_back(tmp_path):
    out = _read_notation_map(tmp_path)
    millett = json.loads((out / "people" / "george v. millett.json").read_text())
    assert {m["original_label"] for m in millett["map_mentions"]} == {
        "Elms 507th Col Millett",
        "Col. Millett",
    }
    regiment = next(
        r
        for r in _records(out / "people_groups")
        if r["group_name"].startswith("507th")
    )
    assert [m["original_label"] for m in regiment["map_mentions"]] == [
        "Elms 507th Col Millett"
    ]
    # a second read adds nothing
    before = (out / "people" / "george v. millett.json").read_text()
    _step(out, FakeGrok(tile=NOTATION_TILE, legend=LEGEND))
    assert (out / "people" / "george v. millett.json").read_text() == before


# --- the person matcher ---------------------------------------------------------------------


def _index(tmp_path, people):
    out = tmp_path / "output"
    for pid, name, rank, book in people:
        _person(out, pid, name, rank, book)
    return pm.load_person_index(out / "people")


A, B, C = (f"01HZZZZZZZZZZZZZZZZZZZZP{x}1" for x in "ABC")


def test_one_person_with_the_surname_is_the_commander(tmp_path):
    idx = _index(tmp_path, [(A, "George V. Millett", "Colonel", BOOK)])
    assert pm.resolve_person("Col Millett", idx, BOOK) == A
    assert pm.resolve_person("Col Millett", idx, None) == A  # the rank agrees
    # a surname alone is not enough: another rank and a book that never mentions him
    idx = _index(tmp_path / "two", [(A, "George V. Millett", "Private", "Other")])
    assert pm.resolve_person("Col Millett", idx, BOOK) is None


def test_the_rank_then_the_book_break_a_tie(tmp_path):
    idx = _index(
        tmp_path,
        [(A, "John Millett", "Private", BOOK), (B, "George Millett", "Colonel", BOOK)],
    )
    assert pm.resolve_person("Col Millett", idx, BOOK) == B  # the rank agrees
    idx = _index(
        tmp_path / "two",
        [
            (A, "John Millett", "Colonel", "Other"),
            (B, "George Millett", "Colonel", BOOK),
        ],
    )
    assert pm.resolve_person("Col Millett", idx, BOOK) == B  # the book mentions him


def test_several_equal_candidates_or_none_is_none(tmp_path):
    idx = _index(
        tmp_path,
        [(A, "John Millett", "Colonel", BOOK), (B, "George Millett", "Colonel", BOOK)],
    )
    assert pm.resolve_person("Col Millett", idx, BOOK) is None
    assert pm.resolve_person("Col Smith", idx, BOOK) is None
    assert pm.resolve_person("Millett", idx, BOOK) is None  # no rank, no surname split
    assert pm.resolve_person(None, idx, BOOK) is None


def test_abbreviated_ranks_and_name_suffixes():
    assert pm.rank_of("Lt. Col.") == pm.rank_of("Lt Col") == "lieutenant colonel"
    assert pm.rank_of("Brig. Gen.") == "brigadier general"
    assert pm.surname_of("James M. Gavin Jr.") == "gavin"
    assert pm.surname_of("Hélène Dupré") == "dupre"


def test_a_general_matches_any_general_when_the_rank_is_only_gen(tmp_path):
    idx = _index(
        tmp_path,
        [
            (A, "James Gavin", "Brigadier General", BOOK),
            (B, "Pat Gavin", "Private", BOOK),
        ],
    )
    assert pm.resolve_person("Gen Gavin", idx, BOOK) == A


# --- schema ---------------------------------------------------------------------------------


def test_the_new_fields_are_in_the_schemas():
    from src.schemas.people_output import PEOPLE_OUTPUT_SCHEMA

    feature = MAP_FEATURES_OUTPUT_SCHEMA["properties"]["features"]["items"]
    props = feature["properties"]["properties"]["properties"]
    assert {"sub_unit", "commander", "PersonID"} <= set(props)
    assert {"book", "BookID"} <= set(MAP_FEATURES_OUTPUT_SCHEMA["properties"])
    assert "map_mentions" in PEOPLE_OUTPUT_SCHEMA["properties"]


def test_a_person_record_with_map_mentions_passes_the_write_guard(tmp_path):
    from src.utils.file_lock import write_json_with_lock

    rec = {
        "PersonID": P_MILLETT,
        "name": "George V. Millett",
        "map_mentions": [
            {"MapID": MAP_ID, "MapFeatureID": "01HZZZZZZZZZZZZZZZZZZZZFE1"}
        ],
    }
    assert write_json_with_lock(
        tmp_path / "people" / "george.json", rec, entity="people"
    )
    bad = dict(rec, map_mentions=[{"MapID": "not a ulid", "MapFeatureID": "x"}])
    assert not write_json_with_lock(
        tmp_path / "people" / "bad.json", bad, entity="people"
    )


# --- the shared pieces this changed ---------------------------------------------------------


def test_a_reference_that_got_its_sub_event_is_not_added_again():
    from src.extraction.map_common import _dedup_references

    stored = [
        {
            "book": BOOK,
            "paragraph_number": 45,
            "text": "Late on 8 June two men from Colonel Timmes' force",
            "Sub_eventID": "01HZZZZZZZZZZZZZZZZZZZZSA1",
            "chapter": 10,
        }
    ]
    incoming = [
        {
            "book": BOOK,
            "paragraph_number": 45,
            "text": "Late on 8 June two men from Colonel Timmes' force",
        },
        {
            "book": BOOK,
            "paragraph_number": 45,
            "text": "A different chapter's paragraph 45",
        },
    ]
    merged, added = _dedup_references(stored, incoming)
    assert added == 1 and len(merged) == 2


def test_a_merged_record_with_no_event_mention_has_no_sub_event_refs_to_report(
    tmp_path, caplog
):
    from src.dedup import merge

    a, b = "01HZZZZZZZZZZZZZZZZZZZZGA1", "01HZZZZZZZZZZZZZZZZZZZZGB1"
    folder = tmp_path / "people_groups"
    folder.mkdir()
    with caplog.at_level(logging.INFO):
        merge._rebase_refs_for_merge(folder, a, b, "GroupID", expect_refs=False)
        assert "rebase.zero" not in caplog.text
        merge._rebase_refs_for_merge(
            folder, a, b, "GroupID"
        )  # a unit with event mentions
    assert "rebase.zero" in caplog.text


def test_the_groups_index_can_leave_some_groups_out(tmp_path):
    from src.extraction.group_resolver import build_group_name_index
    from src.extraction.map_unit_match import load_group_index

    out = _tree(tmp_path, places=())
    keep, skip = _group(out, "Panzer Lehr"), _group(out, "Kampfgruppe Heintz")
    idx = load_group_index(out / "people_groups", frozenset({skip}))
    assert {e[0] for e in idx} == {keep}
    names = build_group_name_index(out / "people_groups", frozenset({skip}))
    assert set().union(*names.values()) == {keep}


@pytest.mark.parametrize("label", ["", None])
def test_no_label_no_unit(tmp_path, label):
    _out, linker = _linker(tmp_path)
    link = linker.unit(label, None, None, None)
    assert link == links.UnitLink(None, None, None, None)

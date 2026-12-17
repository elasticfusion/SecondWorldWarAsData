"""deep-people-dedup review, detector items M8-M10 and m15-m21 (src/dedup/find_duplicate_people)
and the people.py minors (m1, m22, rank / unit / award normalisation). Each test pins the probe
the review quoted."""

import json
import logging

import pytest

from src.dedup import find_duplicate_people as f
from src.dedup.config import default_dedup_config
from src.dedup.rank_grades import name_tokens

# ---- M8: rank and title words have ONE owner (rank_grades) ---------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "Capt. Rae",
        "Sgt. Rae",
        "Pvt. Ryan",
        "Dr. Smith",
        "Brigadier General Smith",
        "Cpl Jones",
        "Adm. King",
        "Cmdr Smith",
        "Marshall",
    ],
)
def test_a_rank_or_title_with_one_name_is_a_bare_surname(name):
    assert f._is_ambiguous_name(name)
    assert not f._is_full_name(name)


def test_full_names_are_not_ambiguous():
    assert not f._is_ambiguous_name("General George Marshall")
    assert not f._is_ambiguous_name("Sir Alan Brooke")


def test_core_tokens_drop_abbreviated_ranks_and_the_suffix():
    assert f._core_name_tokens("Lt. Col. Robert G. Cole, Jr.") == (
        "Robert",
        "G",
        "Cole",
    )
    assert name_tokens("General of the Army Dwight D. Eisenhower") == [
        "Dwight",
        "D",
        "Eisenhower",
    ]


def test_a_rank_prefix_is_not_counted_as_a_first_name():
    """Before: build_surname_stats took "Lt."/"Gen." as first names, so a surname looked common
    (three "distinct first names") and its proximity evidence was damped."""
    people = [
        {"name": n} for n in ("Lt. Rae", "Gen. Rae", "Capt. Rae", "Robert D. Rae")
    ]
    f.build_surname_stats(people)
    assert not f._is_common_surname("rae")
    assert f._surname_distinct_firsts["rae"] == {"robert"}


def test_the_middle_name_variant_ignores_a_rank():
    reasons, score = f._check_middle_name_variant(
        "Gen. Omar Bradley", "Omar N. Bradley", "bradley", "bradley"
    )
    assert reasons == ["Middle name/initial variant"] and score == 0.5


# ---- M9: a leading first-name initial is not a middle initial ------------------------------


def test_a_first_name_initial_is_not_a_conflicting_middle():
    assert not f._conflicting_middle_initial(
        "J. Lawton Collins", "Joseph Lawton Collins"
    )
    assert f._middle_tokens("J. Lawton Collins") == ["l"]
    reasons, _ = f._check_middle_name_variant(
        "J. Lawton Collins", "Joseph Lawton Collins", "collins", "collins"
    )
    assert reasons  # the same person: no veto, a match


def test_real_middle_conflicts_still_veto():
    assert f._conflicting_middle_initial("R. D. Rae", "Robert Q. Rae")
    assert f._conflicting_middle_initial("George S. Patton, Jr.", "George P. Patton")


# ---- M10: whole words; co-occurrence of two first names is two people ----------------------


def test_a_surname_inside_another_word_is_no_mention():
    assert (
        f._min_distance_in_text("Nicole met Paul there", "Cole", "Paul Hausser") is None
    )
    assert f._min_distance_in_text("Cole met Paul there", "Cole", "Paul") is not None
    assert f._word_positions("ward", "the forward ward") == [12]
    assert f._word_positions("jr.", "smith jr. said") == [6]


def _with_mentions(name, subs):
    return {"name": name, "event_mentions": [{"Sub_eventID": s} for s in subs]}


def test_two_first_names_named_together_count_against_the_merge():
    cfg = default_dedup_config()
    john = _with_mentions("John Smith", ["S1"])
    walter = _with_mentions("Walter Smith", ["S1"])
    text = {"S1": "John Smith and Walter Smith crossed the river"}
    f.build_surname_stats([john, walter])
    reasons, delta = f._proximity_and_rank_score(
        john, walter, text, cfg, "John Smith", "Walter Smith", "smith"
    )
    assert delta < 0 and "different first names" in reasons[0]
    # the same first name named nearby is still a match signal
    a = _with_mentions("George Patton", ["S1"])
    b = _with_mentions("George S. Patton", ["S1"])
    _, positive = f._proximity_and_rank_score(
        a,
        b,
        {"S1": "George Patton, i.e. George S. Patton"},
        cfg,
        a["name"],
        b["name"],
        "patton",
    )
    assert positive > 0


@pytest.mark.parametrize(
    "n1,n2,different",
    [
        ("John Smith", "Walter Smith", True),
        ("J. Smith", "John Smith", False),
        ("Sam Rayburn", "Samuel Rayburn", False),
        ("Dwight Eisenhower", "Dwlght Eisenhower", False),
        ("Smith", "John Smith", False),
    ],
)
def test_different_given_names(n1, n2, different):
    assert f._different_given(n1, n2) is different


def test_no_event_overlap_bonus_for_two_first_names():
    subs = ["S1", "S2", "S3"]
    john, walter = _with_mentions("John Smith", subs), _with_mentions(
        "Walter Smith", subs
    )
    assert f._check_event_overlap(john, walter, "John Smith", "Walter Smith") == (
        [],
        0.0,
    )
    reasons, score = f._check_event_overlap(john, walter, "John Smith", "J. Smith")
    assert score == 1.5 and reasons


def test_event_overlap_reads_both_mention_spellings():
    a = {"event_mentions": [{"Sub-eventID": s} for s in ("S1", "S2", "S3")]}
    b = {"event_mentions": [{"Sub_eventID": s} for s in ("S1", "S2", "S3")]}
    assert f._check_event_overlap(a, b)[1] == 1.5


# ---- m15-m18: nothing is dropped silently, malformed shapes never raise --------------------


def test_load_people_data_says_a_corrupt_file_and_strips_the_id_tail(tmp_path, caplog):
    from src.utils import entity_records

    entity_records.reset_corrupt_records()
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "list.json").write_text("[1, 2]", encoding="utf-8")
    (tmp_path / "George_Smith_AB12CD34.json").write_text("{}", encoding="utf-8")
    (tmp_path / "not_people.json").write_text("[]", encoding="utf-8")
    (tmp_path / "index.json").write_text(
        json.dumps(
            {"walter smith": "Walter_Smith_ZZ12CD34.json", "x": "review_queue.json"}
        ),
        encoding="utf-8",
    )
    with caplog.at_level(logging.ERROR, logger="observe"):
        people = f._load_people_data(tmp_path)
    names = sorted(p["name"] for p in people)
    assert names == ["George Smith", "walter smith"]
    assert "record.corrupt" in caplog.text and "bad.json" in caplog.text
    assert len(entity_records.corrupt_records()) == 2  # bad.json and list.json


def test_an_unreadable_event_file_is_said_and_non_text_values_are_skipped(
    tmp_path, caplog
):
    content = tmp_path / "content" / "b"
    content.mkdir(parents=True)
    (content / "ch1-event.json").write_text("{oops", encoding="utf-8")
    (content / "ch2-event.json").write_text(
        json.dumps(
            {
                "Event": {
                    "Sub-events": [
                        {
                            "Sub-eventID": "S1",
                            "Sub-event_fulltext": {"p1": "text", "p2": 3},
                        },
                        "not a sub-event",
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger="observe"):
        index = f._build_text_index(tmp_path)
    assert index == {"S1": "text"}
    assert "text_index_file_skipped" in caplog.text


def test_a_config_failure_is_said_not_silent(monkeypatch, caplog):
    def _boom(*a, **k):
        raise RuntimeError("bad yaml")

    monkeypatch.setattr("src.utils.config.load_config", _boom)
    with caplog.at_level(logging.WARNING, logger="observe"):
        f._build_pairwise_matches([], set(), {})
    assert "people_config_fallback" in caplog.text


@pytest.mark.parametrize(
    "field,value",
    [
        ("biographical_profile", None),
        ("source_metadata", None),
        ("grokipedia_urls", None),
        ("event_mentions", None),
        ("event_mentions", ["not a mention"]),
    ],
)
def test_null_shapes_never_raise(field, value):
    a = {"name": "George Smith", field: value, "PersonID": "A"}
    b = {"name": "George Smith", "PersonID": "B", "_filename": "b.json"}
    a["_filename"] = "a.json"
    f._score_pair(a, b, {"S1": "George Smith"})
    f._score_pair(b, a, {})


# ---- m19 / m20: nationality codes, aliases from data, real date comparison -----------------


def test_the_side_comes_from_the_profile_and_iso_codes():
    allied = {"biographical_profile": {"nationality": "USA"}}
    axis = {"nationality": "DEU"}
    assert f._nationality_mismatch(allied, axis)
    assert not f._nationality_mismatch(allied, {"nationality": "GBR"})


def test_title_aliases_come_from_the_data_file():
    aliases = f._title_aliases()
    assert aliases["supreme commander"][0] == "eisenhower"


def test_alias_dates_compare_as_dates_not_strings():
    entry = ("eisenhower", "1943-12", "1945-12")
    in_range = {"event_mentions": [{"date": "June 6, 1944"}]}
    before = {"event_mentions": [{"date": "6 June 1942"}]}
    year_only = {"event_mentions": [{"date_context": "1944"}]}
    assert f._date_in_range(entry, in_range)
    assert not f._date_in_range(entry, before)
    assert f._date_in_range(entry, year_only)


def test_an_empty_name_matches_no_alias():
    assert not f._alias_matches_name("eisenhower", "")
    assert not f._alias_matches_name("", "eisenhower")


# ---- m21: report count, atomic write, no prints, incremental keeps earlier groups ----------


def _person(tmp_path, fn, name, pid):
    (tmp_path / fn).write_text(
        json.dumps({"name": name, "PersonID": pid, "event_mentions": []}),
        encoding="utf-8",
    )


def test_an_incremental_report_keeps_the_earlier_unreviewed_groups(
    tmp_path, monkeypatch, capsys
):
    _person(tmp_path, "a.json", "Omar N. Bradley", "A")
    _person(tmp_path, "b.json", "Omar Bradley", "B")
    _person(tmp_path, "c.json", "Norman Cota", "C")
    _person(tmp_path, "d.json", "Norman D. Cota", "D")
    (tmp_path / "index.json").write_text("{}", encoding="utf-8")
    report = tmp_path / "duplicate_report.json"
    earlier = {"people": [{"filename": "c.json", "name": "Norman Cota"},
                          {"filename": "d.json", "name": "Norman D. Cota"}],
               "confidence": 1.0, "reasons": ["Middle name/initial variant"]}  # fmt: skip
    gone = {"people": [{"filename": "x.json"}, {"filename": "y.json"}]}
    report.write_text(json.dumps({"duplicates": [earlier, gone]}), encoding="utf-8")
    # only a.json / b.json changed since the last run
    monkeypatch.setattr(f, "_new_people_files", lambda d: {"a.json", "b.json"})
    monkeypatch.setattr(
        "src.dedup.exclusions.get_exclusion_store",
        lambda *a, **k: type(
            "S", (), {"load": lambda s: set(), "load_name_exclusions": lambda s: set()}
        )(),
    )
    f.generate_duplicate_report(tmp_path, report)
    out = json.loads(report.read_text(encoding="utf-8"))
    groups = sorted(
        sorted(m["filename"] for m in g["people"]) for g in out["duplicates"]
    )
    assert groups == [["a.json", "b.json"], ["c.json", "d.json"]]  # x/y: files gone
    assert out["total_people"] == 4  # records only (not the index or the report)
    assert capsys.readouterr().out == ""  # no print()


# ---- people.py minors ---------------------------------------------------------------------


def test_rank_normalisation_ignores_case_dots_and_spacing():
    from src.extraction.people import _normalize_rank

    assert _normalize_rank("lt. col.") == "Lieutenant Colonel"
    assert _normalize_rank("Lt.Col.") == "Lieutenant Colonel"
    assert _normalize_rank("CAPT") == "Captain"
    assert _normalize_rank("Commissar") == "Commissar"


def test_units_without_a_name_but_different_designations_stay_two():
    from src.extraction.people import _deduplicate_units

    out = _deduplicate_units(
        [{"unit": "", "designation": "1st Infantry Division"},
         {"unit": "", "designation": "2nd Armored Division"}]
    )  # fmt: skip
    assert len(out) == 2


def test_award_date_priority_takes_a_non_text_date():
    from src.extraction.people import _award_date_priority

    assert _award_date_priority({"date_awarded": 1944}) == (1, "1944")


def test_mention_ids_are_the_known_sub_events():
    from src.extraction.people import _pin_mention_ids

    people = [
        {"event_mentions": [{"EventID": "HALLUCINATED", "Sub_eventID": "S9"}, {}]}
    ]
    assert _pin_mention_ids(people, "E1", "S1") == 2
    assert people[0]["event_mentions"] == [
        {"EventID": "E1", "Sub_eventID": "S1"},
        {"EventID": "E1", "Sub_eventID": "S1"},
    ]


def test_backfill_takes_the_name_without_the_id_tail_and_skips_curated_lists(tmp_path):
    from src.extraction.people import backfill_people_identity

    (tmp_path / "George_Smith_AB12CD34.json").write_text(
        json.dumps({"event_mentions": []}), encoding="utf-8"
    )
    (tmp_path / "not_people.json").write_text("[]", encoding="utf-8")
    (tmp_path / "review_queue.json").write_text(json.dumps({"x": 1}), encoding="utf-8")
    backfill_people_identity(tmp_path)
    rec = json.loads(
        (tmp_path / "George_Smith_AB12CD34.json").read_text(encoding="utf-8")
    )
    assert rec["name"] == "George Smith"
    assert json.loads((tmp_path / "review_queue.json").read_text(encoding="utf-8")) == {
        "x": 1
    }


def test_an_indexed_file_merged_away_mid_update_creates_the_person(
    tmp_path, monkeypatch
):
    from src.extraction import people as pe

    def _gone(*a, **k):
        raise FileNotFoundError("merged away")

    (tmp_path / "x.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(pe, "_update_existing_person", _gone)
    assert pe._update_if_stored(tmp_path / "x.json", {}, "X", "P", None, False) is None
    assert (
        pe._update_if_stored(tmp_path / "missing.json", {}, "X", "P", None, False)
        is None
    )


# ---- round 1 C8: nicknames and transliterations are not different first names ---------------


@pytest.mark.parametrize(
    "n1,n2",
    [
        ("Bill Smith", "William Smith"),
        ("Jim Smith", "James Smith"),
        ("Bob Smith", "Robert Smith"),
        ("Dick Smith", "Richard Smith"),
        ("Jack Smith", "John Smith"),
        ("Ted Smith", "Edward Smith"),
        ("Ted Smith", "Theodore Smith"),
        ("Carl Schmidt", "Karl Schmidt"),
        ("Curt Schmidt", "Kurt Schmidt"),
        ("Jürgen Stroop", "Juergen Stroop"),
        ("Östen Berg", "Oesten Berg"),
        ("Étienne Smith", "Etienne Smith"),
        ("Gen. Bill Smith", "Lt. Col. William R. Smith"),
    ],
)
def test_a_listed_nickname_or_transliteration_is_not_a_different_first_name(n1, n2):
    assert f._different_given(n1, n2) is False
    assert f._namesake_risk(n1, n2) is False  # no rank-gap veto for the same first name


@pytest.mark.parametrize(
    "n1,n2",
    [
        ("Bill Smith", "Walter Smith"),
        ("John Smith", "Walter Smith"),
        (
            "Henry Smith",
            "Harold Smith",
        ),  # harry joins them in the table, they do not join
        ("Edward Smith", "Theodore Smith"),  # only Ted is both
        ("Carl Schmidt", "Hans Schmidt"),
    ],
)
def test_names_the_table_does_not_relate_stay_different(n1, n2):
    assert f._different_given(n1, n2) is True


def test_a_nickname_pair_named_together_is_not_penalised_as_two_people():
    cfg = default_dedup_config()
    bill = _with_mentions("Bill Smith", ["S1"])
    william = _with_mentions("William Smith", ["S1"])
    f.build_surname_stats([bill, william])
    reasons, delta = f._proximity_and_rank_score(
        bill,
        william,
        {"S1": "Bill Smith, that is William Smith, crossed"},
        cfg,
        "Bill Smith",
        "William Smith",
        "smith",
    )
    assert delta > 0 and not any("different first names" in r for r in reasons)
    # and the event-overlap bonus applies (it did not for two different first names)
    subs = ["S1", "S2", "S3"]
    a, b = _with_mentions("Bill Smith", subs), _with_mentions("William Smith", subs)
    assert f._check_event_overlap(a, b, "Bill Smith", "William Smith")[1] == 1.5


def test_the_variants_table_is_read_from_the_data_file_and_registered():
    groups = f._given_name_groups()
    assert groups["bill"] & groups["william"] and groups["karl"] & groups["carl"]
    assert len(groups["ted"]) == 2  # Edward and Theodore
    from src.utils.runtime_tables import REQUIRED_RUNTIME_TABLES

    assert REQUIRED_RUNTIME_TABLES["data/person_given_name_variants.yaml"] == "variants"


def test_an_unreadable_variants_table_is_said_and_reads_as_none(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(f, "GIVEN_VARIANTS_PATH", tmp_path / "missing.yaml")
    f._given_name_groups.cache_clear()
    try:
        with caplog.at_level(logging.WARNING, logger="observe"):
            assert f._given_name_groups() == {}
            assert f._different_given("Bill Smith", "William Smith") is True
        assert "given_name_variants_unreadable" in caplog.text
    finally:
        f._given_name_groups.cache_clear()


# ---- round 1 C18: name variants are searched in the same normal form as the text ------------


def test_a_name_with_a_line_break_or_double_space_is_found_in_the_text():
    text = "Omar Bradley and General Smith"
    clean = f._min_distance_in_text(text, "Omar Bradley", "General Smith")
    assert clean == 3
    # the double space made the full name unfindable, so the distance was 4 (via the surname)
    assert f._min_distance_in_text(text, "Omar Bradley", "General  Smith") == clean
    assert f._min_distance_in_text(text, "Omar\nBradley", "General\tSmith") == clean
    assert f._squash("  George \n S.\tPatton ") == " george s. patton "

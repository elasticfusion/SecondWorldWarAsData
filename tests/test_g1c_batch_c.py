"""Backlog batch C (G1): ULID strictness, dedup rebase fields, date precision, title memberships,
and regression pins for the items already fixed in the tree."""

import json
from pathlib import Path

import pytest

from src.utils.observe import counted_warning_totals, reset_counted_warnings

ULID_A = "01HZX3Y4Z5A6B7C8D9E0F1G2H3"
ULID_B = "01HZX3Y4Z5A6B7C8D9E0F1G2H4"


@pytest.fixture(autouse=True)
def _clean():
    reset_counted_warnings()
    yield
    reset_counted_warnings()


# --- 1762 / 1763: one strict ULID check -------------------------------------------------------
def test_filename_suffix_needs_a_full_ulid():
    from src.utils.entity_index import _parse_filename

    assert _parse_filename(f"105mm_Field_Gun_{ULID_A}") == ("105mm Field Gun", ULID_A)
    # a truncated id is not an entity id (the record is read instead) and no part of the name
    assert _parse_filename("105mm_Field_Gun_01KPST7X") == ("105mm Field Gun", None)
    assert _parse_filename(f"x_{ULID_A}\n")[1] is None


def test_index_json_and_contents_agree_first_wins(tmp_path: Path):
    from src.utils.entity_index import build_name_index

    d = tmp_path / "people"
    d.mkdir()
    (d / f"a_{ULID_A}.json").write_text(json.dumps({"name": "Ab", "PersonID": ULID_A}))
    (d / f"b_{ULID_B}.json").write_text(json.dumps({"name": "AB", "PersonID": ULID_B}))
    (d / "index.json").write_text(
        json.dumps({"Ab": f"a_{ULID_A}.json", "AB": f"b_{ULID_B}.json"})
    )
    from_index = build_name_index(d, "PersonID", "name")
    (d / "index.json").unlink()
    from_contents = build_name_index(d, "PersonID", "name")
    assert from_index == from_contents == {"ab": ULID_A}


def test_validate_ulid_uses_the_one_check():
    from src.utils.custom_validators import ValidationError, validate_ulid

    assert validate_ulid(ULID_A)
    with pytest.raises(ValidationError):
        validate_ulid("01HZX3Y4Z")


def test_no_ulid_aliases_left():
    import src.extraction.batch_parallel as bp
    import src.utils.custom_validators as cv
    import src.utils.json_validator as jv

    for mod in (bp, cv, jv):
        assert not hasattr(mod, "_ULID_PATTERN")


# --- 1760: dedup ------------------------------------------------------------------------------
def test_rebase_fields_cover_every_linked_entity_pk():
    from src.dedup.merge import _REBASED_ID_FIELDS
    from src.extraction.sub_event_links import linked_entities

    assert {pk for _, pk, _ in linked_entities()} <= _REBASED_ID_FIELDS
    assert {"MapID", "ImageID", "BibliographyID", "PeopleGroupID"} <= _REBASED_ID_FIELDS


def test_non_ulid_old_id_is_counted_not_silent():
    from src.dedup.merge import store_merge_pointer

    assert store_merge_pointer("people", "not-a-ulid", ULID_A) is True
    assert counted_warning_totals("dedup", "merge_pointer_skipped") == {("people",): 1}
    assert store_merge_pointer("people", "", ULID_A) is True  # reported by rebase.noid
    assert counted_warning_totals("dedup", "merge_pointer_skipped") == {("people",): 1}


# --- 864: title memberships -------------------------------------------------------------------
def test_state_and_party_need_a_title():
    from src.extraction.title_memberships import derive_title_memberships

    assert derive_title_memberships({"name": "John from Georgia (D-GA)"}) == []
    got = derive_title_memberships({"name": "Senator John Smith (D-GA)"})
    assert [g["group"] for g in got] == [
        "Senate",
        "Georgia",
        "Democratic Party",
    ]
    assert all(g["implied_from_title"] for g in got)


# --- 1756: date precision ---------------------------------------------------------------------
def test_date_precision_enum_is_validated():
    from src.extraction.dates import make_date_record

    ok = make_date_record(
        {"date_start": "1944-06", "date_precision": "Early", "time_precision": "null"}
    )
    assert ok["date_precision"] == "early" and ok["time_precision"] is None
    bad = make_date_record({"date_start": "1944-06", "date_precision": "sometime"})
    assert bad["date_precision"] is None
    assert counted_warning_totals("dates", "bad_precision") == {
        ("date_precision", "sometime"): 1
    }


def test_prompt_precision_list_comes_from_the_enum():
    from src.extraction.batch_parallel import _dates_spec
    from src.extraction.dates import DATE_PRECISIONS

    header = _dates_spec("x", None)["prompt_header"]
    assert '"date_precision": "' + "|".join(DATE_PRECISIONS) + '"' in header
    assert (
        "exact|early|mid|late|spring|summer|fall|winter" in header
    )  # prompt unchanged


# --- 769 / 781 / 785: dates (pins) ------------------------------------------------------------
def test_impossible_dates_are_unresolved_and_counted():
    from src.extraction.date_resolution import resolve_date_interval

    for bad in ("1944-13-01", "1944-00", "1944-02-30"):
        assert resolve_date_interval(bad) == (None, None, "unresolved")
    assert resolve_date_interval("1944-06-01", "1944-13-05")[2] == "unresolved"


def test_range_end_does_not_take_time_start():
    from src.extraction.date_resolution import resolve_date_interval

    e, latest, m = resolve_date_interval("1944-06-01", "1944-06-05", "08:00", None)
    assert m == "range" and e.endswith("T08:00:00") and latest.endswith("T23:59:59")


def test_phase2_date_record_has_resolved_interval_and_one_key():
    from src.extraction.batch_parallel import _make_date_key, _make_date_record

    rec = _make_date_record({"date_start": "1944-06-06", "original_text": "q"})
    assert rec["resolved_earliest"] and rec["resolution_method"] == "precision_rule"
    assert rec["normalized_datetime"] == "1944-06-06T00:00:00Z"
    assert _make_date_key({"date_start": "summer-1942"}) == _make_date_key(
        {"date_start": "1942-summer"}
    )
    assert _make_date_key({"date_start": "fall-1942"}) == _make_date_key(
        {"date_start": "autumn-1942"}
    )
    assert _make_date_key({"date_start": "1944-06-01", "date_end": "1944-06-05"}) != (
        _make_date_key({"date_start": "1944-06-01"})
    )


# --- 797: unit designations only when the WHOLE name is one -----------------------------------
def test_not_a_person_is_whole_name_only():
    from src.extraction.batch_parallel import _is_not_a_person

    assert not _is_not_a_person("James Van Fleet")
    assert not _is_not_a_person("Maj. Gen. Leonard F. Wing")
    assert _is_not_a_person("Headquarters")
    assert counted_warning_totals("people", "dropped_unit_designation")


# --- 1437: lookups-off notice -----------------------------------------------------------------
def test_reference_lookups_off_is_said_once(tmp_path: Path, monkeypatch):
    from src.extraction.batch_parallel import _enrich_in_place

    monkeypatch.setenv("PHASE2_REFERENCE_LOOKUPS", "0")
    called = []
    for _ in range(3):
        _enrich_in_place(tmp_path / "x.json", lambda d: called.append(d), "places")
    assert not called
    assert counted_warning_totals("places", "enrich_lookups_off") == {
        ("PHASE2_REFERENCE_LOOKUPS",): 3
    }


# --- 406: a failed entity task fails the chapter ----------------------------------------------
def test_entity_failure_is_alerted_and_named(tmp_path: Path):
    from src.extraction.batch_parallel import _entity_failures

    got = _entity_failures(
        [{"count": 1}, RuntimeError("boom")], {0: "dates", 1: "places"}, tmp_path / "e"
    )
    assert got == ["places"]


# --- 905: name keys (pins) --------------------------------------------------------------------
def test_name_keys_never_empty_for_non_latin():
    from src.utils.text_utils import normalize_name

    assert normalize_name("Жуков") == "жуков"
    assert normalize_name("ジューコフ")
    assert normalize_name("Döllmann") == "dollmann"
    assert normalize_name("Жуков") != normalize_name("Рокоссовский")
    assert normalize_name("...") == ""

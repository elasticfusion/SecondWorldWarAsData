"""WD2: date validation/interval, one date key + record builder, person filter."""

from pathlib import Path

import pytest

from src.extraction import batch_parallel as bp
from src.extraction.date_resolution import resolve_date_interval as R
from src.extraction.dates import _normalize_date_key as K
from src.utils import observe

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _reset():
    observe.reset_counted_warnings()
    K.cache_clear()
    yield


# ---- 1. impossible dates, range end -----------------------------------------------------------
@pytest.mark.parametrize(
    "ds",
    [
        "1944-02-30",
        "1944-13-01",
        "1944-00-10",
        "1943-02-29",
        "1944-13",
        "early-1944-13",
    ],
)
def test_impossible_date_unresolved(ds):
    assert R(ds) == (None, None, "unresolved")


def test_leap_day_ok():
    assert R("1944-02-29")[0] == "1944-02-29T00:00:00"


def test_impossible_date_alert_counted_by_reason(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.extraction.date_resolution.observe_warn_counted",
        lambda *a, **k: calls.append((a, k)),
    )
    R("1944-02-30")
    R("1944-13-01")
    assert [k["key"] for _, k in calls] == [
        ("day_out_of_range",),
        ("month_out_of_range",),
    ]
    assert all(k["note"] for _, k in calls)


def test_bad_range_end_unresolved_not_raising():
    assert R("1944-06-01", "1944-06-31") == (None, None, "unresolved")


def test_range_end_uses_time_end_not_time_start():
    lo, hi, m = R("1944-06-01", "1944-06-05", "08:00", None)
    assert (lo, hi, m) == ("1944-06-01T08:00:00", "1944-06-05T23:59:59", "range")
    assert R("1944-06-01", "1944-06-05", "08:00", "17:30")[1] == "1944-06-05T17:30:00"


def test_single_day_time_start_still_bounds_end():
    assert R("1944-06-06", None, "05:00")[1] == "1944-06-06T05:00:00"


# ---- 3. one key -------------------------------------------------------------------------------
def test_summer_key_one_order_and_fall_autumn():
    assert K("summer-1942") == K("1942-summer") == "1942-summer"
    assert K("fall-1944") == K("autumn-1944") == K("1944-autumn") == "1944-autumn"
    assert K("early-1942-02") == K("1942-02-early") == "1942-02-early"


def test_key_includes_range_end_and_times():
    assert K("1944-06-01", None, "1944-06-05") != K("1944-06-01")
    assert K("1944-06-01", "08:00", None, "09:00") != K("1944-06-01", "08:00")


def test_phase2_key_equals_extractor_key():
    obj = {"date_start": "summer-1942", "date_end": None, "time_start": "10:00"}
    assert bp._make_date_key(obj) == K("1942-summer", "10:00")


# ---- 2. Phase 2 record has the interval --------------------------------------------------------
def test_phase2_record_has_interval_and_normalized_datetime():
    rec = bp._make_date_record(
        {"date_start": "1944-06-06", "date_end": "1944-06-08", "original_text": "x"}
    )
    assert rec["resolved_earliest"] == "1944-06-06T00:00:00"
    assert rec["resolved_latest"] == "1944-06-08T23:59:59"
    assert rec["resolution_method"] == "range"
    assert rec["normalized_datetime"] == "1944-06-06T00:00:00Z"


def test_phase2_record_is_extractor_record_builder():
    from src.extraction.dates import make_date_record

    obj = {"date_start": "summer-1944", "original_text": "t"}
    assert bp._make_date_record(obj) == make_date_record(obj)


def test_date_filename_range_key_safe():
    name = bp._make_date_filename(
        K("1944-06-01", "08:00", "1944-06-05"), "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    )
    assert ".." not in name and name.endswith(".json")


# ---- 4. person filter --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "name",
    [
        "3rd Fleet",
        "Eighth Air Force Staff",
        "Company B",
        "9th Wing",
        "Task Force Baum",
        "V Corps",
        "VIII Corps G-3",
        "4th Infantry Division",
        "12th Army Group",
        "First U.S. Army",
        "Seventh U.S. Army",
        "1st U.S. Infantry Division",
        "SHAEF Headquarters",
        "Third U.S. Army HQ",
        "U.S. VII Corps",
        "British Second Army",
        "Canadian First Army",
        "Free French 2nd Armored Division",
        "SHAEF",
        "Command",
    ],
)
def test_unit_designations_dropped(name):
    assert bp._is_not_a_person(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "James Van Fleet",
        "Maj. Gen. Leonard F. Wing",
        "Eisenhower",
        "1st Lt. John Wing",
        "Staff Sergeant Smith",
        "Leonard F Wing",
        "Gen. Courtney Hodges",
        "1st Sgt. John Group",
        "U.S. Grant",
    ],
)
def test_personal_names_kept(name):
    assert bp._is_not_a_person(name) is False


def test_dropped_unit_name_is_alerted_actionably(monkeypatch):
    calls = []
    monkeypatch.setattr(
        bp, "observe_warn_counted", lambda *a, **k: calls.append((a, k))
    )
    assert bp._is_not_a_person("3rd Fleet")
    ((a, k),) = calls
    assert k["name"] == "3rd Fleet" and k["note"] and k["key"]


def test_auto_caught_write_only_list_removed():
    assert not hasattr(bp, "_add_people_exclusion")


# repair script tests: tests/unit/test_wdG4_repair_dates_s3.py (the repair now works on S3)


def test_named_formations_are_not_people():
    from src.extraction.batch_parallel import _NOT_A_PERSON

    for unit in (
        "Panzer Group West",
        "Panzer Army Africa",
        "Afrika Korps",
        "Deutsches Afrikakorps",
        "Supreme Headquarters, Allied Expeditionary Force",
        "Allied Expeditionary Air Force",
    ):
        assert _NOT_A_PERSON.match(unit), unit
    for person in ("Erwin Rommel", "James Van Fleet", "Maj. Gen. Leonard F. Wing"):
        assert not _NOT_A_PERSON.match(person), person

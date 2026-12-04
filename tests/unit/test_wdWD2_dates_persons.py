"""WD2: date validation/interval, one date key + record builder, repair script, person filter."""

import importlib.util
import json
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


# ---- repair script -----------------------------------------------------------------------------
def _load_script():
    spec = importlib.util.spec_from_file_location(
        "repair_date_duplicates", ROOT / "scripts" / "repair_date_duplicates.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


A, B = "01ARZ3NDEKTSV4RRFFQ69G5FAV", "01BRZ3NDEKTSV4RRFFQ69G5FAV"
MA, MB = "01CRZ3NDEKTSV4RRFFQ69G5FAV", "01DRZ3NDEKTSV4RRFFQ69G5FAV"


def _date(did, ds, mid):
    return {
        "DateID": did,
        "date_start": ds,
        "date_end": None,
        "time_start": None,
        "time_end": None,
        "original_text": "t",
        "normalized_datetime": None,
        "event_mentions": [
            {
                "DateMentionID": mid,
                "Sub_eventID": "01GRZ3NDEKTSV4RRFFQ69G5FAV",
                "original_text": "t",
            }
        ],
    }


def _fixture(tmp_path):
    d = tmp_path / "dates"
    d.mkdir()
    (d / "a.json").write_text(json.dumps(_date(B, "summer-1942", MB)))
    (d / "b.json").write_text(json.dumps(_date(A, "1942-summer", MA)))
    (d / "c.json").write_text(
        json.dumps(
            _date(
                "01ERZ3NDEKTSV4RRFFQ69G5FAV", "1942-07-01", "01FRZ3NDEKTSV4RRFFQ69G5FAV"
            )
        )
    )
    return d


def test_repair_dry_run_changes_nothing(tmp_path):
    mod = _load_script()
    d = _fixture(tmp_path)
    before = {p.name: p.read_text() for p in d.iterdir()}
    s = mod.repair(tmp_path)
    assert s["applied"] is False and s["groups"] == 1 and s["duplicates"] == 1
    assert s["plan"][0]["survivor"] == A and s["plan"][0]["merged"] == [B]
    assert {p.name: p.read_text() for p in d.iterdir()} == before


def _quiet(mod, monkeypatch):
    pointers, backed = [], []
    monkeypatch.setattr(
        mod.dedup_merge, "store_merge_pointer", lambda *a: pointers.append(a) or True
    )
    monkeypatch.setattr(mod.dedup_merge, "notify_deletion", lambda p: None)
    monkeypatch.setattr(
        mod.dedup_merge,
        "_backup_before_delete",
        lambda p: backed.append(p.name) or True,
    )
    import contextlib

    @contextlib.contextmanager
    def plain_lock(f):  # the real one schema-guards events; fixtures are minimal
        doc = json.loads(Path(f).read_text())

        def save(d):
            Path(f).write_text(json.dumps(d))
            return True

        yield doc, save

    monkeypatch.setattr(mod, "locked_json", plain_lock)
    return pointers, backed


def test_repair_apply_merges_to_lowest_id(tmp_path, monkeypatch):
    mod = _load_script()
    d = _fixture(tmp_path)
    pointers, backed = _quiet(mod, monkeypatch)
    ev = tmp_path / "x-event.json"
    ev.write_text(json.dumps({"Event": {"Sub-events": [{"dates": [B, "other"]}]}}))
    s = mod.repair(tmp_path, apply=True)
    assert s["removed"] == 1 and s["refs_repointed"] == 1
    assert pointers == [("dates", B, A, "repair_dates")]
    assert json.loads(ev.read_text())["Event"]["Sub-events"][0]["dates"] == [A, "other"]
    assert not (d / "a.json").exists() and (d / "b.json").exists()
    assert backed == ["a.json"]
    surv = json.loads((d / "b.json").read_text())
    assert surv["DateID"] == A and surv["resolved_earliest"] == "1942-06-01T00:00:00"
    assert {m["DateMentionID"] for m in surv["event_mentions"]} == {MA}
    idx = json.loads((d / "index.json").read_text())
    assert idx["1942-summer"] == "b.json"


def test_repair_no_duplicates_still_rebuilds_index_replacing_stale_keys(
    tmp_path, monkeypatch
):
    mod = _load_script()
    _quiet(mod, monkeypatch)
    d = tmp_path / "dates"
    d.mkdir()
    rng = _date(A, "1944-06-01", MA)
    rng["date_end"] = "1944-06-05"
    (d / "r.json").write_text(json.dumps(rng))
    # old index: range record under the end-less key, plus an old "-fall" key
    (d / "index.json").write_text(
        json.dumps({"1944-06-01": "r.json", "1944-fall": "r.json"})
    )
    dry = mod.repair(tmp_path)
    assert dry["groups"] == 0 and dry["index_keys_changing"] == 3
    assert (
        json.loads((d / "index.json").read_text())["1944-06-01"] == "r.json"
    )  # dry: untouched
    mod.repair(tmp_path, apply=True)
    assert json.loads((d / "index.json").read_text()) == {
        "1944-06-01..1944-06-05": "r.json"
    }


def test_repoint_is_one_pass_over_events(tmp_path, monkeypatch):
    mod = _load_script()
    _quiet(mod, monkeypatch)
    d = tmp_path / "dates"
    d.mkdir()
    ids = [("01A" + str(i) * 23, "01B" + str(i) * 23) for i in range(3)]
    for i, (hi, lo) in enumerate(ids):
        (d / f"a{i}.json").write_text(
            json.dumps(_date(hi, f"summer-194{i}", MB[:-1] + str(i)))
        )
        (d / f"b{i}.json").write_text(
            json.dumps(_date(lo, f"194{i}-summer", MA[:-1] + str(i)))
        )
    ev = tmp_path / "e-event.json"
    ev.write_text(
        json.dumps({"Event": {"Sub-events": [{"dates": [lo for lo, _ in ids]}]}})
    )
    reads = []
    real = Path.read_text

    def spy(self, *a, **k):
        reads.append(self.name)
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", spy)
    mod.repair(tmp_path, apply=True)
    assert reads.count("e-event.json") == 1  # not once per duplicate
    assert json.loads(real(ev))["Event"]["Sub-events"][0]["dates"] == [
        hi for hi, _ in ids
    ]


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

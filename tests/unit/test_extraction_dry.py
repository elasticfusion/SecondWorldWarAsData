"""Fix 8 (DRY) owners of the extraction layer: json_io, ids, geo.bounding_box, the index and
processed-registry writers, observe_extraction, add_event_mention, the people filename.
"""

import json
import logging
from pathlib import Path
from unittest import mock

import pytest

from src.schemas import is_ulid
from src.utils import observe


@pytest.fixture(autouse=True)
def _fresh_counts():
    observe.reset_counted_warnings()
    yield
    observe.reset_counted_warnings()


# --- json_io ----------------------------------------------------------------------------------


def test_read_json_missing_is_the_default_under_both_policies(tmp_path):
    from src.utils.json_io import read_json

    assert read_json(tmp_path / "no.json", default={}) == {}
    assert read_json(tmp_path / "no.json", default=None, on_corrupt="alert") is None


def test_read_json_corrupt_raises_by_default(tmp_path):
    from src.utils.json_io import read_json

    p = tmp_path / "bad.json"
    p.write_text("{nope", encoding="utf-8")
    with pytest.raises(ValueError):
        read_json(p, default={})
    p.write_bytes(b"\xff\xfe")
    with pytest.raises(ValueError):  # UnicodeDecodeError is a ValueError
        read_json(p, default={})


def test_read_json_corrupt_alert_says_the_file_and_returns_the_default(tmp_path):
    from src.utils.json_io import read_json

    p = tmp_path / "bad.json"
    p.write_text("{nope", encoding="utf-8")
    with mock.patch("src.utils.observe.observe_error") as err:
        assert read_json(p, default=set(), on_corrupt="alert", scope="x") == set()
    (call,) = err.call_args_list
    assert call.args[:2] == ("x", "unreadable")
    assert call.kwargs["file"] == "bad.json" and call.kwargs["note"]


def test_read_json_rejects_an_unknown_policy(tmp_path):
    from src.utils.json_io import read_json

    with pytest.raises(ValueError):
        read_json(tmp_path / "x.json", default=None, on_corrupt="ignore")


def test_load_json_alerts_a_corrupt_file(tmp_path):
    from src.utils.entity_records import load_json

    p = tmp_path / "r.json"
    p.write_text("[1,", encoding="utf-8")
    with mock.patch("src.utils.observe.observe_error") as err:
        assert load_json(p) is None
    assert err.call_args.args[:2] == ("entity_records", "unreadable")


def test_a_corrupt_index_is_never_started_empty(tmp_path):
    from src.extraction._entity_common import load_json_index
    from src.utils import entity_records
    from src.utils.entity_index import EntityIndexIncomplete
    from src.utils.stop_cause import RecordCorrupt

    entity_records.reset_corrupt_records()
    idx = tmp_path / "places" / "index.json"
    idx.parent.mkdir()
    idx.write_text('["not", "a", "dict"]', encoding="utf-8")
    with mock.patch("src.utils.observe.observe_error") as err:
        for _ in range(3):  # one alert per file, however many events meet it
            with pytest.raises(EntityIndexIncomplete) as exc:
                load_json_index(idx)
    assert isinstance(exc.value, RecordCorrupt)  # the book is held
    assert err.call_count == 1
    assert err.call_args.args[:2] == ("record", "corrupt")
    assert str(idx) in entity_records.corrupt_records()
    entity_records.reset_corrupt_records()


def test_a_corrupt_registry_holds_the_book_with_one_alert(tmp_path):
    from src.extraction._entity_common import load_processed_registry
    from src.utils import entity_records
    from src.utils.stop_cause import RecordCorrupt

    entity_records.reset_corrupt_records()
    (tmp_path / ".processed_events.json").write_text("{bad", encoding="utf-8")
    with mock.patch("src.utils.observe.observe_error") as err:
        for _ in range(2):
            with pytest.raises(RecordCorrupt):
                load_processed_registry(tmp_path, "people")
    assert err.call_count == 1
    entity_records.reset_corrupt_records()


def test_search_history_corrupt_is_alerted(tmp_path):
    from src.extraction.search_history import SearchHistory

    f = tmp_path / "h.json"
    f.write_text("{bad", encoding="utf-8")
    with mock.patch("src.utils.observe.observe_error") as err:
        h = SearchHistory(f)
    assert h.searched_places == set()
    assert err.call_args.args[:2] == ("openserp_history", "unreadable")


def test_a_corrupt_search_history_is_rebuilt_not_a_held_record(tmp_path):
    from src.extraction.search_history import SearchHistory
    from src.utils import entity_records

    entity_records.reset_corrupt_records()
    f = tmp_path / "openserp_search_history.json"
    f.write_text("{bad", encoding="utf-8")
    assert not entity_records.is_record_file(f)
    with mock.patch("src.utils.search_cache._get_backend"):
        h = SearchHistory(f)
        h.mark_searched("Houffalize")  # must not raise RecordCorrupt
    assert json.loads(f.read_text(encoding="utf-8"))["searched_places"] == [
        "houffalize"
    ]
    assert not entity_records.corrupt_records()
    assert list(
        tmp_path.glob(".openserp_search_history.json.corrupt-*")
    )  # kept for repair


def test_search_history_save_keeps_a_concurrent_tasks_entries(tmp_path):
    from src.extraction.search_history import SearchHistory

    f = tmp_path / "h.json"
    a = SearchHistory(f)
    f.write_text(json.dumps({"searched_places": ["bastogne"]}), encoding="utf-8")
    with mock.patch("src.utils.search_cache._get_backend"):
        a.mark_searched("Houffalize")
    saved = json.loads(f.read_text(encoding="utf-8"))
    assert saved["searched_places"] == ["bastogne", "houffalize"]
    assert saved["last_updated"].endswith("Z")


# --- index and registry writers go through the lock -------------------------------------------


def test_persist_index_unions_under_the_lock(tmp_path):
    from src.extraction import _entity_common
    from src.utils import file_lock

    idx = tmp_path / "places" / "index.json"
    idx.parent.mkdir()
    idx.write_text(json.dumps({"a": "a.json"}), encoding="utf-8")
    with mock.patch.object(
        file_lock, "locked_json", wraps=file_lock.locked_json
    ) as locked:
        _entity_common.persist_index(idx, {"b": "b.json"})
    locked.assert_called_once_with(idx)
    assert json.loads(idx.read_text(encoding="utf-8")) == {
        "a": "a.json",
        "b": "b.json",
    }


def test_persist_index_does_not_undo_a_dedup_delete_made_meanwhile(tmp_path):
    from src.extraction import _entity_common

    idx = tmp_path / "places" / "index.json"
    idx.parent.mkdir()
    idx.write_text(json.dumps({"k": "k.json", "keep": "keep.json"}), encoding="utf-8")
    index = _entity_common.load_json_index(idx)
    base = dict(index)
    index["new"] = "new.json"
    index["keep"] = "keep2.json"  # this call changed it
    # dedup deletes K and renames another key on disk while this call works
    idx.write_text(
        json.dumps({"keep": "keep.json", "other": "o.json"}), encoding="utf-8"
    )
    _entity_common.persist_index(idx, index, base=base)
    assert json.loads(idx.read_text(encoding="utf-8")) == {
        "keep": "keep2.json",
        "other": "o.json",
        "new": "new.json",
    }  # "k" stays deleted


def test_processed_registry_merges_under_the_lock_and_fails_loud(tmp_path):
    from src.extraction._entity_common import (
        load_processed_registry,
        save_processed_registry,
    )
    from src.utils import file_lock

    d = tmp_path / "people"
    d.mkdir()
    with mock.patch.object(
        file_lock, "locked_json", wraps=file_lock.locked_json
    ) as locked:
        assert save_processed_registry(d, "people", {"e1": {"n": 1}})
        assert save_processed_registry(d, "people", {"e2": {"n": 2}})
    assert locked.call_count == 2
    assert set(load_processed_registry(d, "people")) == {"e1", "e2"}
    (d / ".processed_events.json").write_text("{bad", encoding="utf-8")
    with mock.patch("src.utils.observe.observe_error") as err:
        with pytest.raises(RuntimeError):
            load_processed_registry(d, "people")
    assert err.call_args.args[:2] == ("record", "corrupt")
    from src.utils import entity_records

    entity_records.reset_corrupt_records()


def test_equipment_index_rebuild_goes_through_the_lock(tmp_path):
    from src.extraction import equipment

    d = tmp_path / "equipment"
    d.mkdir()
    (d / "m4.json").write_text(json.dumps({"common_name": "M4"}), encoding="utf-8")
    (d / "bad.json").write_text("{", encoding="utf-8")
    with mock.patch.object(
        equipment, "locked_json", wraps=equipment.locked_json
    ) as locked:
        equipment.generate_equipment_index(d)
    locked.assert_called_once_with(d / "index.json")
    assert json.loads((d / "index.json").read_text(encoding="utf-8")) == {
        "M4": "m4.json"
    }
    assert observe.counted_warning_totals("equipment", "index_record_skipped")


# --- bounding boxes ---------------------------------------------------------------------------


def test_bounding_box_is_unchanged_at_the_equator():
    from src.utils.geo import bounding_box

    assert bounding_box(0.0, 10.0) == {
        "north": 0.9,
        "south": -0.9,
        "east": 10.9,
        "west": 9.1,
    }


def test_bounding_box_is_09_degrees_in_longitude_at_every_latitude_and_clamped():
    from src.utils.geo import bounding_box

    mid = bounding_box(60.0, 0.0)
    assert mid["east"] == 0.9 and mid["west"] == -0.9  # no 1/cos(lat) widening
    pole = bounding_box(89.9, 179.5)
    assert pole["north"] == 90.0 and pole["east"] == 180.0
    south = bounding_box(-90.0, -180.0)
    assert south["south"] == -90.0 and south["west"] == -180.0


def test_bounding_box_returns_a_fresh_dict_each_call():
    from src.utils.geo import bounding_box

    a = bounding_box(49.0, 6.0)
    a["north"] = 0
    assert bounding_box(49.0, 6.0)["north"] == 49.9
    assert bounding_box(49.0, 6.0) is not bounding_box(49.0, 6.0)


def test_places_and_places_geo_use_the_one_owner():
    import src.enrichment.places_geo as PG
    import src.extraction.places as P
    from src.utils import geo

    assert P.bounding_box is geo.bounding_box and PG.bounding_box is geo.bounding_box
    assert not hasattr(P, "_calculate_bounding_box")
    assert not hasattr(PG, "_bounding_box")


# --- yield observer ---------------------------------------------------------------------------


def _starved_event():
    return {
        "Event": {
            "EventID": "E1",
            "Sub-events": [
                {"Sub-eventID": "S1", "Sub-event_fulltext": {}},
                {"Sub-eventID": "S2", "Sub-event_fulltext": {"summary": "x"}},
            ],
        }
    }


@pytest.mark.parametrize(
    "module, entity",
    [("equipment", "equipment"), ("people_groups", "people_groups")],
)
def test_equipment_and_groups_raise_the_all_empty_alarm(caplog, module, entity):
    import importlib

    mod = importlib.import_module(f"src.extraction.{module}")
    with caplog.at_level(logging.INFO):
        mod.observe_extraction(entity, _starved_event(), 0)
    assert f"OBSERV yield.{entity} status=" in caplog.text
    assert "event_id=E1" in caplog.text
    assert f"OBSERV {entity}.all_subevents_empty status=warn event_=E1" in caplog.text


def test_observe_extraction_uses_the_empty_counter_when_given(caplog):
    from src.utils.yield_observer import observe_extraction

    with caplog.at_level(logging.INFO):
        observe_extraction("dates", _starved_event(), 0, {"empty": 1})
    assert "all_subevents_empty" not in caplog.text  # 1 of 2 empty: not the whole event


def test_a_failing_yield_observer_is_said(caplog):
    from src.utils import yield_observer

    with (
        mock.patch.object(
            yield_observer, "_classify_yield", side_effect=RuntimeError("x")
        ),
        mock.patch.object(yield_observer, "observe_warn") as warn,
    ):
        assert yield_observer.observe_yield("places", "E", 1, 1, 1) == "ok"
    assert warn.call_args.args[:2] == ("yield", "observer_failed")


# --- add_event_mention ------------------------------------------------------------------------

_EV = "01M00000000000000000000001"
_SE = "01M00000000000000000000051"


def test_add_event_mention_mints_once_and_dedups(tmp_path):
    from src.utils.entity_records import add_event_mention

    f = tmp_path / "weather" / "w.json"
    f.parent.mkdir()
    fields = {
        "Event_Name": "Ch1",
        "EventID": _EV,
        "Sub_event_Name": "Landing",
        "Sub_eventID": _SE,
        "original_text": "It rained.",
    }
    with mock.patch("src.utils.file_lock._validate_entity", return_value=True):
        data, added = add_event_mention(f, dict(fields))
        assert added and is_ulid(data["event_mentions"][0]["MentionID"])
        _, again = add_event_mention(f, dict(fields))
        assert not again  # the same statement of the same sub-event is a repeat
        _, other = add_event_mention(f, {**fields, "original_text": "Wind."})
        assert other
    stored = json.loads(f.read_text(encoding="utf-8"))
    assert len(stored["event_mentions"]) == 2


def test_dates_keep_their_stored_mention_id_key(tmp_path):
    from src.utils.entity_records import add_event_mention

    f = tmp_path / "dates" / "d.json"
    f.parent.mkdir()
    with mock.patch("src.utils.file_lock._validate_entity", return_value=True):
        add_event_mention(
            f,
            {
                "Event_Name": "Ch1",
                "EventID": _EV,
                "Sub_event_Name": "Landing",
                "Sub_eventID": _SE,
                "book": "B",
                "author": "A",
                "series": "S",
                "original_text": "6 June",
            },
            id_key="DateMentionID",
        )
    (m,) = json.loads(f.read_text(encoding="utf-8"))["event_mentions"]
    assert is_ulid(m["DateMentionID"]) and "MentionID" not in m


# --- ids and filenames ------------------------------------------------------------------------


def test_new_ulid_is_a_ulid_and_unique():
    from src.utils.ids import new_ulid

    a, b = new_ulid(), new_ulid()
    assert isinstance(a, str) and is_ulid(a) and is_ulid(b) and a != b


def test_people_filename_uses_the_random_tail():
    from src.extraction.batch_parallel import entity_id_suffix
    from src.extraction.people import _name_to_filename

    pid = "01M6W8ZC" + "A" * 10 + "RANDOM12"
    name = _name_to_filename("George S. Patton", pid)
    assert name == f"George_S_Patton_{entity_id_suffix(pid)}.json"
    assert name.endswith("_RANDOM12.json") and pid[:12] not in name


def test_the_shared_entity_dir_list_lives_in_the_registry():
    from src.schemas.entity_registry import ENTITY_REGISTRY, PHASE23_ENTITY_DIRS

    names = {e.name for e in ENTITY_REGISTRY}
    assert {"people", "places", "dates", "images"} <= set(PHASE23_ENTITY_DIRS)
    # every dir is a registered entity except the two schema-less stores
    assert set(PHASE23_ENTITY_DIRS) - names == {"supplemental", "narrative_notes"}


def test_unreadable_section_file_is_said_as_a_provenance_gap(tmp_path):
    from src.utils.source_sections import section_index

    d = tmp_path / "content" / "bk" / "source_section"
    d.mkdir(parents=True)
    (d / "a.json").write_text(
        json.dumps({"EventID": "E", "SourceSectionID": "S"}), encoding="utf-8"
    )
    (d / "b.json").write_text("{", encoding="utf-8")
    with mock.patch("src.utils.observe.observe_warn") as warn:
        idx = section_index(
            Path(tmp_path), lambda r: (r["EventID"], r["SourceSectionID"]), "x"
        )
    assert idx == {"E": "S"}
    assert warn.call_args.args[:2] == ("x", "section_unreadable")


# --- fix 8 review follow-ups -------------------------------------------------------------------


def test_image_place_link_never_continues_with_an_unreadable_index(tmp_path):
    from src.extraction.image_place_link import _safe_load_index
    from src.utils.entity_index import EntityIndexIncomplete

    def loader(_d):
        raise EntityIndexIncomplete("unreadable")

    with pytest.raises(EntityIndexIncomplete):
        _safe_load_index(tmp_path, loader)
    # any other loader failure is still alerted and read as empty
    with mock.patch("src.extraction.image_place_link._link_failed") as failed:
        assert _safe_load_index(tmp_path, mock.Mock(side_effect=KeyError("x"))) == {}
    failed.assert_called_once()


def test_phase2_optional_extractor_lets_a_corrupt_index_through(tmp_path):
    import phase2_extract
    from src.extraction._entity_common import EntityFileCorrupt

    ev = tmp_path / "c-event.json"
    ev.write_text("{}", encoding="utf-8")
    err = EntityFileCorrupt(tmp_path / "index.json", "unreadable")
    with mock.patch(
        "src.extraction.weather_central.extract_weather_central", side_effect=err
    ):
        with pytest.raises(EntityFileCorrupt):
            phase2_extract._extract_weather(
                ev,
                None,
                None,
                tmp_path,
                {"weather": {"enabled": True}},
                logging.getLogger(),
            )
    with mock.patch(
        "src.extraction.weather_central.extract_weather_central",
        side_effect=ValueError("config"),
    ):  # an ordinary ValueError is still counted per event, not raised
        phase2_extract._extract_weather(
            ev,
            None,
            None,
            tmp_path,
            {"weather": {"enabled": True}},
            logging.getLogger(),
        )


def test_find_file_for_person_matches_the_new_and_the_old_suffix(tmp_path):
    from src.ingestion.oob_markdown.entity_emit import PeopleEmitter

    pid = "01JABCDEFGHJKMNPQRSTVWXYZ0"
    new = tmp_path / f"smith_{pid[-8:]}.json"
    new.write_text("{}", encoding="utf-8")
    em = PeopleEmitter(tmp_path)
    assert em._find_file_for_person(pid, None) == new.name
    new.unlink()
    old = tmp_path / f"smith_{pid[:12]}.json"
    old.write_text("{}", encoding="utf-8")
    assert em._find_file_for_person(pid, None) == old.name


def test_phase2_main_returns_the_data_corrupt_exit_for_a_held_book():
    import phase2_extract
    from src.utils.stop_cause import EXIT_DATA_CORRUPT, RecordCorrupt

    with mock.patch.object(
        phase2_extract, "_run_phase2", side_effect=RecordCorrupt("x/index.json", "bad")
    ):
        assert phase2_extract.main() == EXIT_DATA_CORRUPT
    with mock.patch.object(phase2_extract, "_run_phase2", return_value=None):
        assert phase2_extract.main() is None

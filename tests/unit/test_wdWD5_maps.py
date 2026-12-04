"""WD5: a map is linked to a place/date/group only when the match is unambiguous."""

import json
from pathlib import Path

import pytest
import ulid

import src.extraction.map_common as mc


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(mc, "_SIGNATURE_RECHECK_SECONDS", 0.0)  # every lookup re-checks
    mc.reset_subevent_index_cache()
    yield
    mc.reset_subevent_index_cache()


def _entities(d: Path, id_field, name_field, rows):
    """rows: [(id, name, [sub_event ids])]"""
    d.mkdir(parents=True, exist_ok=True)
    index = {}
    for i, (eid, name, subs) in enumerate(rows):
        (d / f"e{i}.json").write_text(
            json.dumps(
                {
                    id_field: eid,
                    name_field: name,
                    "event_mentions": [{"Sub_eventID": s} for s in subs],
                }
            )
        )
        index[f"k{i}"] = f"e{i}.json"
    (d / "index.json").write_text(json.dumps(index))


def _rec(**extra):
    return {"MapID": "m", "references": [{"Sub_eventID": "S1"}], **extra}


def test_two_places_share_a_subevent_no_link_and_counted(tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(mc, "observe_warn_counted", lambda *a, **k: alerts.append(k))
    _entities(
        tmp_path / "places",
        "PlaceID",
        "current_name",
        [(str(ulid.new()), "Caen", ["S1"]), (str(ulid.new()), "Bayeux", ["S1"])],
    )
    rec = _rec()
    mc.link_map_entities(rec, tmp_path)
    assert not rec.get("PlaceMentionID") and not rec.get("place_name")
    assert alerts and alerts[0]["candidates"] == 2


def test_exactly_one_place_links(tmp_path):
    pid = str(ulid.new())
    _entities(tmp_path / "places", "PlaceID", "current_name", [(pid, "Caen", ["S1"])])
    rec = _rec()
    mc.link_map_entities(rec, tmp_path)
    assert rec["PlaceMentionID"] == pid and rec["place_name"] == "Caen"


def test_same_place_in_two_subevents_is_one_candidate(tmp_path):
    pid = str(ulid.new())
    _entities(
        tmp_path / "places", "PlaceID", "current_name", [(pid, "Caen", ["S1", "S2"])]
    )
    rec = {"MapID": "m", "references": [{"Sub_eventID": "S1"}, {"Sub_eventID": "S2"}]}
    mc.link_map_entities(rec, tmp_path)
    assert rec["PlaceMentionID"] == pid


def test_depicted_place_is_preferred(tmp_path):
    caen, bayeux = str(ulid.new()), str(ulid.new())
    _entities(
        tmp_path / "places",
        "PlaceID",
        "current_name",
        [(caen, "Caen", ["S1"]), (bayeux, "Bayeux", ["S1"])],
    )
    rec = _rec(depicted={"places": ["bayeux"]})
    mc.link_map_entities(rec, tmp_path)
    assert rec["PlaceMentionID"] == bayeux


def test_depicted_naming_none_stays_ambiguous(tmp_path):
    _entities(
        tmp_path / "places",
        "PlaceID",
        "current_name",
        [(str(ulid.new()), "Caen", ["S1"]), (str(ulid.new()), "Bayeux", ["S1"])],
    )
    rec = _rec(depicted={"places": ["Paris"]})
    mc.link_map_entities(rec, tmp_path)
    assert not rec.get("PlaceMentionID")


def test_ambiguous_group_and_date_are_not_linked(tmp_path):
    _entities(
        tmp_path / "people_groups",
        "GroupID",
        "group_name",
        [(str(ulid.new()), "A", ["S1"]), (str(ulid.new()), "B", ["S1"])],
    )
    _entities(
        tmp_path / "dates",
        "DateID",
        "date_start",
        [
            (str(ulid.new()), "1944-06-06", ["S1"]),
            (str(ulid.new()), "1944-06-07", ["S1"]),
        ],
    )
    rec = _rec()
    mc.link_map_entities(rec, tmp_path)
    assert not rec.get("PeopleGroupID") and not rec.get("DateMentionID")


def test_directory_is_indexed_once_per_run_not_per_map(tmp_path, monkeypatch):
    pid = str(ulid.new())
    _entities(tmp_path / "places", "PlaceID", "current_name", [(pid, "Caen", ["S1"])])
    calls = []
    real = mc._build_subevent_index
    monkeypatch.setattr(
        mc, "_build_subevent_index", lambda *a: calls.append(a[0].name) or real(*a)
    )
    for _ in range(5):
        mc.link_map_entities(_rec(), tmp_path)
    assert calls.count("places") == 1


def test_index_rebuilds_when_the_directory_index_changes(tmp_path):
    p1 = str(ulid.new())
    _entities(tmp_path / "places", "PlaceID", "current_name", [(p1, "Caen", ["S1"])])
    mc.link_map_entities(_rec(), tmp_path)
    _entities(
        tmp_path / "places",
        "PlaceID",
        "current_name",
        [(p1, "Caen", ["S1"]), (str(ulid.new()), "Bayeux", ["S1"])],
    )
    rec = _rec()
    mc.link_map_entities(rec, tmp_path)
    assert not rec.get("PlaceMentionID")


def test_corrupt_index_is_alerted(tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(mc, "observe_warn_counted", lambda *a, **k: alerts.append(a))
    (tmp_path / "places").mkdir()
    (tmp_path / "places" / "index.json").write_text("{nope")
    assert mc._resolve_entity_for_subevents(
        tmp_path / "places", {"S1"}, "PlaceID", "current_name"
    ) == (None, None)
    assert alerts


def test_entity_rewritten_in_place_is_seen_after_recheck_window(tmp_path, monkeypatch):
    pid = str(ulid.new())
    places = tmp_path / "places"
    _entities(places, "PlaceID", "current_name", [(pid, "Caen", [])])
    monkeypatch.setattr(mc, "_SIGNATURE_RECHECK_SECONDS", 1e9)
    rec = _rec()
    mc.link_map_entities(rec, tmp_path)
    assert not rec.get("PlaceMentionID")
    # a later event_mention is written to the SAME entity file; index.json is untouched
    f = places / "e0.json"
    st = f.stat()
    f.write_text(
        json.dumps(
            {
                "PlaceID": pid,
                "current_name": "Caen",
                "event_mentions": [{"Sub_eventID": "S1"}],
            }
        )
    )
    import os

    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    # inside the recheck window the cached index is reused (one scan per window, not per map)
    stale = _rec()
    mc.link_map_entities(stale, tmp_path)
    assert not stale.get("PlaceMentionID")
    monkeypatch.setattr(mc, "_SIGNATURE_RECHECK_SECONDS", 0.0)
    fresh = _rec()
    mc.link_map_entities(fresh, tmp_path)
    assert fresh["PlaceMentionID"] == pid

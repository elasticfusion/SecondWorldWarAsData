"""Owner decision D38 (2026-12-06): no mention carries an id of its own, and links between records
are ENTITY ids (PlaceID, DateID, ...). A mention is identified by where it is (EventID +
Sub_eventID) and what it says (``entity_records.mention_identity``). Stored records that still
carry the old keys stay valid and are brought forward by ``version_steps.drop_mention_ids``.
"""

import copy
import json
import threading
from pathlib import Path

import pytest

from src.schemas import ENTITY_SCHEMA_VERSIONS
from src.schemas.schema_contract import bring_forward
from src.schemas.version_steps import (
    LEGACY_MENTION_ID_KEYS,
    TRANSFORMS,
    drop_mention_ids,
)

EV = "01HXEVNT000000000000000001"
SE = "01HXSBVT00000000000000000A"
PID = "01HXPWCE000000000000000001"
DID = "01HXDATE000000000000000001"
BOUND = (
    "dates places people people_groups equipment weather logistics bibliography images "
    "maps"
).split()


def _no_mention_id_property(node, found, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            if k in LEGACY_MENTION_ID_KEYS and isinstance(v, dict):
                found.append(f"{path}/{k}")
            _no_mention_id_property(v, found, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _no_mention_id_property(v, found, f"{path}[{i}]")


@pytest.mark.parametrize("entity", sorted(ENTITY_SCHEMA_VERSIONS))
def test_no_schema_declares_a_mention_id(entity):
    from src.schemas.entity_registry import ENTITY_REGISTRY, load_schema

    spec = next((s for s in ENTITY_REGISTRY if s.name == entity), None)
    if spec is None:
        pytest.skip("no enforced schema")
    found: list = []
    _no_mention_id_property(load_schema(spec), found)
    assert not found, f"{entity} still declares mention ids: {found}"


# --- the transform --------------------------------------------------------------------------------
def test_drop_mention_ids_pops_only_the_legacy_keys_and_invents_nothing():
    rec = {
        "PlaceMentionID": "x",
        "DateMentionID": "y",
        "PlaceID": PID,
        "event_mentions": [
            {"MentionID": "m", "DateMentionID": "d", "DateID": DID, "EventID": EV},
            "not-a-dict",
        ],
        "mentions": [{"MentionID": "m", "EventID": EV}],
        "map_mentions": [{"MapID": "a", "MapFeatureID": "b"}],
    }
    out = drop_mention_ids(copy.deepcopy(rec))
    assert out["PlaceID"] == PID and "PlaceMentionID" not in out
    assert out["event_mentions"][0] == {"DateID": DID, "EventID": EV}
    assert out["event_mentions"][1] == "not-a-dict"
    assert out["mentions"] == [{"EventID": EV}]
    assert out["map_mentions"] == rec["map_mentions"]
    assert "DateID" not in {k for k in out if k.endswith("MentionID")}


def test_drop_mention_ids_tolerates_missing_and_non_list_mentions():
    assert drop_mention_ids({"event_mentions": None, "mentions": "x"}) == {
        "event_mentions": None,
        "mentions": "x",
    }


def _d38_step(entity):
    """The (from, to) of the entity's D38 step (later steps may follow it)."""
    steps = [
        (a, b)
        for (e, a, b), fn in TRANSFORMS.items()
        if e == entity and fn is drop_mention_ids
    ]
    assert len(steps) == 1, steps
    return steps[0]


@pytest.mark.parametrize("entity", BOUND)
def test_every_bumped_entity_registers_the_transform(entity):
    frm, to = _d38_step(entity)
    assert TRANSFORMS[(entity, frm, to)] is drop_mention_ids


# --- an old record still validates / is brought forward ---------------------------------------------
def _old(entity, **fields):
    """A record stamped with the version BEFORE the D38 step."""
    return {"_schema_version": _d38_step(entity)[0], **fields}


def test_an_old_place_with_a_mention_id_is_brought_forward():
    rec = _old(
        "places",
        PlaceID=PID,
        current_name="Utah Beach",
        event_mentions=[
            {
                "MentionID": "01JMENT",
                "DateMentionID": None,
                "EventID": EV,
                "Sub_eventID": SE,
            }
        ],
    )
    result = bring_forward(rec, "places")
    assert result.status == "brought_forward", result.note
    assert "MentionID" not in result.record["event_mentions"][0]


def test_an_old_bibliography_mention_id_is_dropped_so_the_closed_item_validates():
    rec = _old(
        "bibliography",
        BibliographyID="01HXBBGP000000000000000001",
        title="T",
        mentions=[{"MentionID": "01HXMENT000000000000000001", "book": "b"}],
    )
    result = bring_forward(rec, "bibliography")
    assert result.status == "brought_forward", result.note
    assert result.record["mentions"] == [{"book": "b"}]


def test_an_old_image_with_mention_id_links_is_brought_forward():
    rec = _old(
        "images",
        ImageID="01HXMAGE000000000000000001",
        image_title="t",
        PlaceMentionID="01HXMENT000000000000000001",
        DateMentionID="01HXMENT000000000000000002",
    )
    result = bring_forward(rec, "images")
    assert result.status == "brought_forward", result.note
    assert "PlaceMentionID" not in result.record


def test_a_current_record_with_a_stray_old_key_in_an_open_mention_still_validates():
    from src.schemas.schema_contract import get_validator  # noqa: F401 - API present

    rec = {
        "_schema_version": ENTITY_SCHEMA_VERSIONS["people"],
        "PersonID": "01HXPRSN000000000000000001",
        "name": "Able",
        "event_mentions": [{"MentionID": "01JMENT", "EventID": EV}],
    }
    assert bring_forward(rec, "people").status in ("current", "brought_forward")


# --- writers mint no mention id ------------------------------------------------------------------------
def _entity_file(tmp_path, directory="places"):
    d = tmp_path / "output" / directory
    d.mkdir(parents=True)
    f = d / "e.json"
    f.write_text(
        json.dumps({"PlaceID": PID, "current_name": "X", "event_mentions": []})
    )
    return f


def test_add_event_mention_writes_the_fields_and_no_id(tmp_path):
    from src.utils.entity_records import add_event_mention

    f = _entity_file(tmp_path)
    fields = {"EventID": EV, "Sub_eventID": SE, "original_text": "Utah Beach"}
    _, added = add_event_mention(f, fields)
    assert added
    stored = json.loads(f.read_text())["event_mentions"]
    assert stored == [fields]
    assert not [k for k in stored[0] if k.endswith("MentionID")]


def test_the_same_statement_is_one_mention_and_there_is_no_id_parameter(tmp_path):
    import inspect

    from src.utils.entity_records import (
        MentionOutcome,
        add_event_mention,
        add_event_mention_outcome,
    )

    assert "id_key" not in inspect.signature(add_event_mention).parameters
    f = _entity_file(tmp_path)
    fields = {"EventID": EV, "Sub_eventID": SE, "original_text": "Utah Beach"}
    assert add_event_mention_outcome(f, fields)[1] is MentionOutcome.ADDED
    assert add_event_mention_outcome(f, dict(fields))[1] is MentionOutcome.REPEAT
    assert len(json.loads(f.read_text())["event_mentions"]) == 1


def test_batch_mention_links_a_date_by_date_id(tmp_path):
    from src.extraction.batch_parallel import _add_event_mention_batch

    f = _entity_file(tmp_path, "people")
    f.write_text(
        json.dumps(
            {
                "PersonID": "01HXPRSN000000000000000001",
                "name": "Able",
                "event_mentions": [],
            }
        )
    )
    record: dict = {}
    ok = _add_event_mention_batch(
        record,
        f,
        SE,
        "sub",
        EV,
        "ev",
        {"book": "b"},
        source_obj={"original_text": "q", "date_context": "6 June 1944"},
        date_id_lookup={"6 June 1944": DID},
    )
    assert ok
    m = json.loads(f.read_text())["event_mentions"][0]
    assert m["DateID"] == DID
    assert not [k for k in m if k.endswith("MentionID")]
    assert record["event_mentions"] == [m]


def test_the_batch_writer_no_longer_takes_an_id_field():
    import inspect

    import src.extraction.batch_parallel as bp

    assert "id_field" not in inspect.signature(bp._add_event_mention_batch).parameters
    assert not hasattr(bp, "mention_id_key")


def test_people_mint_person_ids_drops_llm_mention_ids_and_counts(monkeypatch):
    import src.extraction.people as people

    seen = []
    monkeypatch.setattr(
        people, "observe", lambda *a, **kw: seen.append((a, kw.get("field")))
    )
    person = {
        "PersonID": "bad",
        "event_mentions": [
            {
                "MentionID": "01JLLM",
                "DateMentionID": "x",
                "DateID": "llm",
                "EventID": EV,
            }
        ],
    }
    people._mint_person_ids(person, "01HXPRSN000000000000000001")
    assert person["PersonID"] == "01HXPRSN000000000000000001"
    assert person["event_mentions"] == [{"EventID": EV}]
    fields = {f for _, f in seen}
    assert {"MentionID", "DateMentionID", "DateID"} <= fields
    assert not people.PersonEventMention.model_fields.keys() & set(
        LEGACY_MENTION_ID_KEYS
    )


def test_people_mint_person_ids_with_no_mention_id_does_not_add_one():
    import src.extraction.people as people

    person = {"event_mentions": [{"EventID": EV}]}
    people._mint_person_ids(person, "01HXPRSN000000000000000001")
    assert person["event_mentions"] == [{"EventID": EV}]


def test_equipment_links_the_date_by_date_id_only(tmp_path):
    import src.extraction.equipment as eq

    (tmp_path / "dates").mkdir()
    (tmp_path / "dates" / f"{DID}.json").write_text(
        json.dumps({"DateID": DID, "date_start": "1944-06-06"})
    )
    mention = {"EventID": EV, "Sub_eventID": SE}
    eq._link_date_to_mention(mention, {f"{EV}:{SE}": {"DateID": DID}}, tmp_path)
    assert mention["DateID"] == DID and mention["date"] == "1944-06-06"
    assert not [k for k in mention if k.endswith("MentionID")]


def test_equipment_dates_index_holds_the_date_id_only(tmp_path):
    import src.extraction.equipment as eq

    (tmp_path / "dates").mkdir()
    (tmp_path / "dates" / f"{DID}.json").write_text(
        json.dumps(
            {
                "DateID": DID,
                "event_mentions": [
                    {"EventID": EV, "Sub_eventID": SE, "DateMentionID": "old"}
                ],
            }
        )
    )
    assert eq._build_dates_index(tmp_path) == {f"{EV}:{SE}": {"DateID": DID}}
    for model in (eq.EquipmentMention,):
        assert not model.model_fields.keys() & set(LEGACY_MENTION_ID_KEYS)


def test_equipment_stub_mention_has_no_id():
    import src.extraction.equipment as eq

    m = eq._stub_mention({"EventID": EV, "book": "b"}, "quote", "variant")
    assert m is not None and not [k for k in m if k.endswith("MentionID")]


def test_logistics_and_weather_models_carry_no_mention_id():
    import src.extraction.logistics as lg
    import src.extraction.weather_central as wc

    legacy = set(LEGACY_MENTION_ID_KEYS)
    for model in (lg.EventMention, lg.TemporalInfo, wc.WeatherMention):
        assert not model.model_fields.keys() & legacy, model


def test_weather_prompt_asks_for_no_mention_id():
    import src.extraction.weather_central as wc

    prompt = wc.create_weather_prompt(
        {
            "Sub-eventID": SE,
            "Sub-event_summary": "s",
            "Sub-event_fulltext": {"p1": "Rain fell."},
            "Dates": [{"date_start": "1944-06-06", "DateMentionID": "old"}],
        },
        EV,
        "ev",
    )
    assert "MentionID" not in prompt and "1944-06-06" in prompt


def test_prompts_ask_for_no_mention_id():
    root = Path(__file__).resolve().parent.parent / "prompts"
    for name in ("people", "places", "weather_batch"):
        assert "MentionID" not in (root / f"{name}.yaml").read_text(encoding="utf-8")


# --- images and maps store ENTITY ids -------------------------------------------------------------------
def _write_entity(d: Path, fname, rec):
    d.mkdir(exist_ok=True)
    (d / fname).write_text(json.dumps(rec))
    idx = d / "index.json"
    cur = json.loads(idx.read_text()) if idx.exists() else {}
    cur[fname] = fname
    idx.write_text(json.dumps(cur))


def test_image_links_hold_the_place_id_and_the_date_id(tmp_path):
    import src.extraction.images as im

    places, dates = tmp_path / "places", tmp_path / "dates"
    _write_entity(
        places,
        "p.json",
        {
            "PlaceID": PID,
            "current_name": "Utah",
            "event_mentions": [{"Sub_eventID": SE}],
        },
    )
    _write_entity(
        dates,
        "d.json",
        {
            "DateID": DID,
            "date_start": "1944-06-06",
            "event_mentions": [{"Sub_eventID": SE}],
        },
    )
    place_id, name, date_id, date = im._entity_links(
        {"alt_text": ""}, {"Sub-eventID": SE}, places, dates, None, None
    )
    assert (place_id, name, date_id, date) == (PID, "Utah", DID, "1944-06-06")
    rec = im._create_image_record(
        {"url": "https://x.org/a.jpg"},
        "01HXMAGE000000000000000001",
        {"Sub-eventID": SE},
        place_id,
        name,
        date_id,
        date,
        None,
        "book",
    )
    assert rec["PlaceID"] == PID and rec["DateID"] == DID
    assert not [k for k in rec if k.endswith("MentionID")]


def test_a_map_is_linked_by_place_id_and_date_id(tmp_path):
    from src.extraction.map_common import link_map_entities

    gid = "01HXGRP0000000000000000001"
    _write_entity(
        tmp_path / "places",
        "p.json",
        {
            "PlaceID": PID,
            "current_name": "Utah",
            "event_mentions": [{"Sub_eventID": SE}],
        },
    )
    _write_entity(
        tmp_path / "dates",
        "d.json",
        {
            "DateID": DID,
            "date_start": "1944-06-06",
            "event_mentions": [{"Sub_eventID": SE}],
        },
    )
    _write_entity(
        tmp_path / "people_groups",
        "g.json",
        {"GroupID": gid, "group_name": "4th", "event_mentions": [{"Sub_eventID": SE}]},
    )
    rec = {"MapID": "m", "references": [{"Sub_eventID": SE}]}
    link_map_entities(rec, tmp_path)
    assert rec["PlaceID"] == PID and rec["DateID"] == DID
    assert rec["PeopleGroupID"] == gid
    assert not [k for k in rec if k.endswith("MentionID")]


def test_a_map_with_a_place_id_keeps_it(tmp_path):
    from src.extraction.map_common import link_map_entities

    _write_entity(
        tmp_path / "places",
        "p.json",
        {
            "PlaceID": PID,
            "current_name": "New",
            "event_mentions": [{"Sub_eventID": SE}],
        },
    )
    rec = {"MapID": "m", "PlaceID": "EXISTING", "references": [{"Sub_eventID": SE}]}
    link_map_entities(rec, tmp_path)
    assert rec["PlaceID"] == "EXISTING"


def test_base_map_record_has_place_and_date_ids_and_no_mention_ids():
    from src.extraction.map_common import base_map_record

    rec = base_map_record(
        map_id="m",
        map_title=None,
        description=None,
        map_type=None,
        source_url=None,
        local_path=None,
        local_image_path=None,
        file_format=None,
        storage_backend="filesystem",
        place_id=PID,
        date_id=DID,
        people_group_id="g",
    )
    assert (
        rec["PlaceID"] == PID and rec["DateID"] == DID and rec["PeopleGroupID"] == "g"
    )
    assert not [k for k in rec if k.endswith("MentionID")]


# --- weather: the PlaceID comes from the places index, never an LLM id ----------------------------------
def test_weather_resolves_the_place_id_from_the_index_not_from_the_llm(tmp_path):
    import src.extraction.weather_central as wc

    _write_entity(
        tmp_path,
        "p.json",
        {
            "PlaceID": PID,
            "current_name": "Omaha Beach",
            "coordinates": {"latitude": 49.37, "longitude": -0.88},
            "event_mentions": [],
        },
    )
    lat, lon, pid, _ = wc._lookup_coordinates("Omaha Beach", tmp_path)
    assert (pid, lat, lon) == (PID, 49.37, -0.88)
    # an LLM-echoed PlaceID in the mention is not consulted
    keys = wc._weather_keys(
        {"PlaceID": "01JLLMECHO000000000000000X"},
        "1944-06-06",
        "Omaha Beach",
        tmp_path,
        EV,
    )
    assert PID in keys[1] and "01JLLMECHO" not in keys[1]


# --- record_delta: concurrent mention writers lose nothing and duplicate nothing, with no ids -----------
def _mention(n, **extra):
    return {
        "EventID": EV,
        "Sub_eventID": f"01HXSE{n:019d}A"[:26],
        "original_text": f"q{n}",
        **extra,
    }


def test_apply_delta_merges_event_mentions_by_identity_without_ids():
    from src.utils.record_delta import apply_delta

    base = [_mention(1)]
    mine = [_mention(1), _mention(2)]  # the step adds #2
    fresh = [_mention(1), _mention(3)]  # a concurrent writer added #3
    rec = {"event_mentions": fresh}
    conflicts: list = []
    apply_delta(rec, {"event_mentions": base}, {"event_mentions": mine}, conflicts)
    assert [m["original_text"] for m in rec["event_mentions"]] == ["q1", "q3", "q2"]
    assert not conflicts


def test_apply_delta_does_not_duplicate_a_mention_both_writers_added():
    from src.utils.record_delta import apply_delta

    shared = _mention(2)
    rec = {"event_mentions": [_mention(1), shared, _mention(3)]}
    apply_delta(
        rec,
        {"event_mentions": [_mention(1)]},
        {"event_mentions": [_mention(1), copy.deepcopy(shared)]},
    )
    assert [m["original_text"] for m in rec["event_mentions"]] == ["q1", "q2", "q3"]


def test_apply_delta_applies_a_step_edit_of_a_mention_to_its_identity_only():
    from src.utils.record_delta import apply_delta

    base = [_mention(1), _mention(2)]
    mine = [_mention(1, role_in_event="target"), _mention(2)]
    rec = {"event_mentions": [_mention(1, context="theirs"), _mention(2), _mention(3)]}
    apply_delta(rec, {"event_mentions": base}, {"event_mentions": mine})
    first = rec["event_mentions"][0]
    assert first["role_in_event"] == "target" and first["context"] == "theirs"
    assert len(rec["event_mentions"]) == 3


def test_apply_delta_merges_bibliography_mentions_by_citation_identity():
    from src.utils.record_delta import apply_delta

    def cite(n, **x):
        return {"EventID": EV, "Sub-eventID": SE, "reference_number": str(n), **x}

    rec = {"mentions": [cite(1), cite(3)]}
    apply_delta(rec, {"mentions": [cite(1)]}, {"mentions": [cite(1), cite(2)]})
    assert [m["reference_number"] for m in rec["mentions"]] == ["1", "3", "2"]


def test_apply_delta_falls_back_to_content_when_identities_repeat():
    from src.utils.record_delta import apply_delta

    twin = _mention(1)
    rec = {"event_mentions": [twin, dict(twin), _mention(3)]}
    apply_delta(
        rec,
        {"event_mentions": [twin, dict(twin)]},
        {"event_mentions": [twin, dict(twin), _mention(2)]},
    )
    assert [m["original_text"] for m in rec["event_mentions"]] == [
        "q1",
        "q1",
        "q3",
        "q2",
    ]


def test_concurrent_persist_delta_loses_and_duplicates_no_mention(tmp_path):
    from src.utils.file_lock import locked_json
    from src.utils.record_delta import persist_delta, snapshot

    f = tmp_path / "output" / "people" / "p.json"
    f.parent.mkdir(parents=True)
    f.write_text(
        json.dumps(
            {
                "PersonID": "01HXPRSN000000000000000001",
                "name": "Able",
                "event_mentions": [],
            }
        )
    )
    errors: list = []

    def writer(n):
        try:
            with locked_json(f) as (data, save):
                before = snapshot(data)
                data["event_mentions"].append(_mention(100 + n))
                save(data)
            del before
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    def stepper(n):
        try:
            rec = json.loads(f.read_text())
            before = snapshot(rec)
            rec["event_mentions"].append(_mention(n))
            persist_delta(f, before, rec, "test")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(5)] + [
        threading.Thread(target=stepper, args=(i,)) for i in range(5)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    texts = [m["original_text"] for m in json.loads(f.read_text())["event_mentions"]]
    assert sorted(texts) == sorted(
        [f"q{100 + i}" for i in range(5)] + [f"q{i}" for i in range(5)]
    )


# --- the guard and the merges ---------------------------------------------------------------------------
def test_the_write_guard_drops_an_empty_legacy_mention_id_instead_of_minting_one():
    from src.utils.file_lock import _repair_empty_ulids

    data = {"event_mentions": [{"MentionID": "", "EventID": EV, "PlaceID": ""}]}
    left = _repair_empty_ulids(data)
    assert data["event_mentions"][0] == {"EventID": EV, "PlaceID": ""}
    assert left == ["PlaceID"]


def test_fix_invalid_ulids_does_not_mint_a_mention_id():
    from src.utils.json_validator import fix_invalid_ulids

    out = fix_invalid_ulids({"event_mentions": [{"MentionID": "bad", "EventID": EV}]})
    assert out["event_mentions"][0]["MentionID"] == "bad"


def test_group_mentions_are_merged_by_what_they_say(tmp_path):
    from scripts.consolidate_people_groups import _merge_into

    a = {"event_mentions": [_mention(1)]}
    b = {"event_mentions": [_mention(1), _mention(2)]}
    _merge_into(a, b)
    assert [m["original_text"] for m in a["event_mentions"]] == ["q1", "q2"]


def test_equipment_merge_unions_event_mentions_without_ids():
    from scripts.merge_equipment import merge_equipment_data

    a = {"event_mentions": [_mention(1)]}
    b = {"event_mentions": [_mention(1), _mention(2)]}
    merge_equipment_data(a, b)
    assert len(a["event_mentions"]) == 2


def test_date_merge_unions_mentions_by_identity(tmp_path):
    from scripts.merge_dates import merge_group

    p1, p2 = tmp_path / "a.json", tmp_path / "b.json"
    p1.write_text("{}")
    p2.write_text("{}")
    a = {"DateID": "01JA", "event_mentions": [_mention(1)]}
    b = {"DateID": "01JB", "event_mentions": [_mention(1), _mention(2)]}
    merged, deprecated = merge_group([(p1, a), (p2, b)])
    assert deprecated == ["01JB"]
    assert len(merged["event_mentions"]) == 2


def test_the_write_guard_lets_a_closed_schema_record_with_legacy_ids_through(tmp_path):
    """A stored bibliography record (mentions items are CLOSED) that still carries MentionID is
    rewritten without it, not refused (no migration of dev data, D38-5)."""
    from src.utils.file_lock import write_json_with_lock

    d = tmp_path / "output" / "bibliography"
    d.mkdir(parents=True)
    f = d / "b.json"
    rec = {
        "BibliographyID": "01HXBBGP000000000000000001",
        "title": "T",
        "mentions": [{"MentionID": "01HXMENT000000000000000001", "book": "b"}],
    }
    assert write_json_with_lock(f, rec, entity="bibliography")
    assert json.loads(f.read_text())["mentions"] == [{"book": "b"}]


def test_prompt_schema_alignment_check_passes():
    from scripts.check_prompt_schema_alignment import check

    assert check() == []

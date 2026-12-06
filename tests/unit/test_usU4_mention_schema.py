"""U4: one shared ``event_mentions`` builder for every entity output schema, and a mention built by
each writer validates against its entity's output schema (no drift between writer and schema).
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from jsonschema import ValidationError

from src.schemas._common import (
    EVENT_MENTIONS_SCHEMA,
    event_mention_item,
    event_mentions_field,
    item_validator,
    mention_properties,
    validate_item,
)
from src.schemas.entity_registry import ENTITY_REGISTRY, load_schema
from src.schemas.schema_contract import _validator
from src.utils.ids import new_ulid

_MENTION_ENTITIES = (
    "people",
    "people_groups",
    "places",
    "equipment",
    "dates",
    "logistics",
    "weather",
)


def _items_schema(entity: str) -> dict:
    spec = next(s for s in ENTITY_REGISTRY if s.name == entity)
    return load_schema(spec)["properties"]["event_mentions"]["items"]


def _assert_valid(entity: str, mention: dict) -> None:
    errors = list(item_validator(_items_schema(entity)).iter_errors(mention))
    assert not errors, [e.message for e in errors]
    props = _items_schema(entity)["properties"]
    undeclared = set(mention) - set(props)
    assert not undeclared, f"{entity}: writer emits undeclared keys {undeclared}"


def _base(**extra) -> dict:
    return {
        "EventID": new_ulid(),
        "Sub_eventID": new_ulid(),
        "book": "B",
        "original_text": "text",
        **extra,
    }


def test_every_mention_entity_has_a_mention_schema_from_the_shared_builder():
    for entity in _MENTION_ENTITIES:
        item = _items_schema(entity)
        assert item["type"] == "object"
        assert "EventID" in item["properties"]
        assert "Sub_eventID" in item["properties"]
        assert "Sub-eventID" not in item["properties"]


def test_mention_properties_picks_named_fields_and_extra_overrides():
    props = mention_properties(
        "MentionID", "EventID", "book", nullable=("MentionID",), book={"type": "x"}
    )
    assert list(props) == ["MentionID", "EventID", "book"]
    assert props["MentionID"]["type"] == ["string", "null"]
    assert props["EventID"]["type"] == "string"
    assert props["book"] == {"type": "x"}
    with pytest.raises(KeyError):
        mention_properties("NoSuchField")


def test_item_and_field_builders_shape():
    item = event_mention_item("EventID")
    assert item["type"] == "object" and list(item["properties"]) == ["EventID"]
    assert event_mentions_field("EventID")["items"] == item
    assert event_mentions_field("EventID")["type"] == ["array", "null"]
    assert EVENT_MENTIONS_SCHEMA["items"]["properties"]["MentionID"]["type"] == [
        "string",
        "null",
    ]


def test_places_writer_mention_validates():
    from src.extraction import places

    captured = {}

    def fake(path, fields, **kw):
        captured.update(fields)
        return {}, True

    with patch.object(places, "add_event_mention", fake):
        places._add_event_mention(
            Path("p.json"),
            {"date_context": "1944", "role_in_event": "site", "original_text": "q"},
            "Op",
            new_ulid(),
            "Sub",
            new_ulid(),
            "B",
            "A",
            "S",
        )
    _assert_valid("places", {"MentionID": new_ulid(), **captured})


def test_weather_writer_mention_validates():
    from src.extraction import weather_central as wc

    captured = {}

    def fake(path, fields, **kw):
        captured.update(fields)
        return {}, True

    with patch.object(wc, "add_event_mention", fake):
        wc._add_event_mention(
            Path("w.json"),
            {"weather_description": "rain", "original_text": "q"},
            "Op",
            new_ulid(),
            "Sub",
            new_ulid(),
            "B",
            "A",
            "S",
        )
    _assert_valid("weather", {"MentionID": new_ulid(), **captured})


def test_equipment_writer_mention_validates():
    from src.extraction.equipment import EquipmentExtraction, _build_mention

    eid, sid = new_ulid(), new_ulid()
    event = {
        "Event": {
            "EventID": eid,
            "Event_Name": "Op",
            "Sub-events": [{"Sub-eventID": sid, "places": []}],
        }
    }
    eq = EquipmentExtraction.model_validate(
        {
            "common_name": "M4 Sherman",
            "technical_identifier": "M4",
            "category": "armor",
            "quantity": 3,
            "original_text": "three Shermans",
        }
    )
    mention = _build_mention(eq, event, None, None, None, [], {}, Path("."), None)
    _assert_valid("equipment", mention)


@pytest.mark.parametrize(
    ("entity", "mention"),
    [
        # people / groups / dates / logistics: the keys their writers emit
        # (entity_records.add_event_mention + batch_parallel fields; logistics._build_logistics).
        ("people", _base(MentionID=new_ulid(), chapter="1", life_event="born")),
        (
            "people_groups",
            _base(MentionID=new_ulid(), author="A", series="S", role_in_event="r"),
        ),
        ("dates", _base(DateMentionID=new_ulid(), chapter="1", time_start="0600")),
        (
            "logistics",
            {
                "EventMentionID": new_ulid(),
                "EventID": new_ulid(),
                "Sub_eventID": None,
                "paragraph_numbers": [1],
                "context": "c",
            },
        ),
    ],
)
def test_other_writer_mentions_validate(entity, mention):
    _assert_valid(entity, mention)


def test_mention_validates_through_the_write_guard_validator():
    """The cached write-guard validator accepts the same mention inside a full record path."""
    validator = _validator("places")
    sub = validator.schema["properties"]["event_mentions"]["items"]
    assert not list(item_validator(sub).iter_errors({"MentionID": new_ulid()}))


def test_validate_item_matches_jsonschema_and_caches():
    schema = {
        "type": "object",
        "required": ["a"],
        "properties": {"a": {"type": "integer"}},
    }
    validate_item({"a": 1}, schema)
    with pytest.raises(ValidationError) as exc:
        validate_item({"a": "x"}, schema)
    assert "is not of type 'integer'" in exc.value.message
    with pytest.raises(ValidationError):
        validate_item({}, schema)
    assert item_validator(schema) is item_validator(schema)


def test_extractors_use_the_cached_validator():
    import src.extraction.casualties as cas
    import src.extraction.events as ev

    with patch.object(ev, "validate_item") as v:
        ev.validate_event_json({"Event": {"Sub-events": []}})
    v.assert_called_once()
    with patch.object(cas, "CASUALTY_ITEM_SCHEMA", {"type": "object"}):
        assert cas._validate_items([{"x": 1}]) == [{"x": 1}]

"""U4: ONE spelling (``Sub_eventID``) in every entity's event_mentions items, the transform that
brings stored ``Sub-eventID`` mentions forward, and the reader/writer helper."""

import pytest

from src.schemas import schema_contract as SC
from src.schemas import version_steps
from src.schemas.entity_registry import ENTITY_REGISTRY, load_schema
from src.utils.entity_records import canonical_event_mention, mention_sub_event

ULID = "01HX7YZABCDEFGHJKMNPQRSTVW"
EID = "1HZMC6KKXZEVVB3Q0BEBKDTDNH"


def _mention_items():
    for spec in ENTITY_REGISTRY:
        props = load_schema(spec).get("properties", {})
        em = props.get("event_mentions")
        if em:
            yield spec.name, em["items"]["properties"]


def test_registry_finds_the_entities_with_event_mentions():
    names = {n for n, _ in _mention_items()}
    assert {"people", "weather", "dates", "places", "equipment", "logistics"} <= names


@pytest.mark.parametrize("name,props", list(_mention_items()))
def test_every_event_mentions_item_declares_the_shared_fields_one_spelling(name, props):
    assert "Sub_eventID" in props, name
    assert "EventID" in props, name
    assert "Sub-eventID" not in props, f"{name}: legacy spelling declared"
    assert props["Sub_eventID"] == props_of("people")["Sub_eventID"], name


def props_of(entity):
    return dict(_mention_items())[entity]


def test_written_weather_mention_is_validated():
    spec = next(s for s in ENTITY_REGISTRY if s.name == "weather")
    import jsonschema

    item = load_schema(spec)["properties"]["event_mentions"]["items"]
    v = jsonschema.Draft7Validator(item)
    assert not list(v.iter_errors({"EventID": EID, "Sub_eventID": ULID}))
    assert list(v.iter_errors({"EventID": EID, "Sub_eventID": "nope"}))


@pytest.mark.parametrize(
    "entity,frm,to", [("people", "2.30", "2.31"), ("weather", "2.28", "2.29")]
)
def test_transform_renames_only_the_key(entity, frm, to):
    fn = version_steps.TRANSFORMS[(entity, frm, to)]
    rec = {
        "event_mentions": [
            {"EventID": EID, "Sub-eventID": ULID, "original_text": "x"},
            {"EventID": EID, "Sub_eventID": ULID, "Sub-eventID": ULID},
            {"EventID": EID, "Sub_eventID": ULID, "Sub-eventID": EID},
            "junk",
            {"EventID": EID},
        ]
    }
    out = fn(rec)["event_mentions"]
    assert out[0] == {"EventID": EID, "Sub_eventID": ULID, "original_text": "x"}
    assert out[1] == {"EventID": EID, "Sub_eventID": ULID}
    assert out[2] == {"EventID": EID, "Sub_eventID": ULID, "Sub-eventID": EID}
    assert out[3] == "junk" and out[4] == {"EventID": EID}
    assert fn({"name": "x"}) == {"name": "x"}
    assert fn({"event_mentions": None}) == {"event_mentions": None}


def test_old_people_record_is_brought_forward_and_valid():
    rec = {
        "PersonID": ULID,
        "name": "Courtney Hodges",
        "_schema_version": "2.30",
        "event_mentions": [{"EventID": EID, "Sub-eventID": ULID}],
    }
    out = SC.bring_forward(rec, "people")
    assert out.status == SC.BROUGHT_FORWARD
    assert out.record["event_mentions"] == [{"EventID": EID, "Sub_eventID": ULID}]
    assert rec["event_mentions"][0].get("Sub-eventID") == ULID  # input untouched


def test_readers_accept_both_spellings():
    assert mention_sub_event({"Sub-eventID": ULID}) == ULID
    assert mention_sub_event({"Sub_eventID": ULID}) == ULID


def test_canonical_event_mention():
    old = {"EventID": EID, "Sub-eventID": ULID}
    assert canonical_event_mention(old) == {"EventID": EID, "Sub_eventID": ULID}
    assert "Sub-eventID" in old  # a copy
    new = {"Sub_eventID": ULID}
    assert canonical_event_mention(new) is new

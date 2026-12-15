"""Item schemas share enums with the output schemas and pattern-check echoed ids (U5)."""

from unittest.mock import patch

import pytest
from jsonschema import ValidationError, validate

from src import json_schemas as js
from src.schemas.bibliography_output import BIBLIOGRAPHY_OUTPUT_SCHEMA
from src.schemas.casualties_output import CASUALTIES_OUTPUT_SCHEMA
from src.schemas.groups_output import GROUPS_OUTPUT_SCHEMA

ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def test_availability_accepts_local_and_matches_output():
    out = BIBLIOGRAPHY_OUTPUT_SCHEMA["properties"]["availability"]["enum"]
    sup = js.SUPPLEMENTAL_SCHEMA["properties"]["Supplemental_Material"]["items"][
        "properties"
    ]["availability"]["enum"]
    assert "local" in sup
    assert [v for v in out if v is not None] == sup


def test_casualty_enums_equal_output_schema():
    props = js.CASUALTY_ITEM_SCHEMA["properties"]
    out = CASUALTIES_OUTPUT_SCHEMA["properties"]
    for k in ("cause", "side", "magnitude"):
        assert props[k] == out[k]


def test_military_hierarchy_equals_output():
    assert (
        js.PEOPLE_GROUP_ITEM_SCHEMA["properties"]["military_hierarchy"]
        == GROUPS_OUTPUT_SCHEMA["properties"]["military_hierarchy"]
    )
    validate(
        {"group_name": "x", "military_hierarchy": {"level": "division"}},
        js.PEOPLE_GROUP_ITEM_SCHEMA,
    )


@pytest.mark.parametrize("key", ["PersonID", "PlaceID", "DateID"])
def test_casualty_echoed_ids_pattern_checked(key):
    base = {"type": "killed", "description": "d"}
    validate({**base, key: ULID}, js.CASUALTY_ITEM_SCHEMA)
    validate({**base, key: None}, js.CASUALTY_ITEM_SCHEMA)
    with pytest.raises(ValidationError):
        validate({**base, key: "<COPY ...>"}, js.CASUALTY_ITEM_SCHEMA)


def test_group_id_pattern_checked():
    validate({"group_name": "g", "GroupID": ULID}, js.PEOPLE_GROUP_ITEM_SCHEMA)
    with pytest.raises(ValidationError):
        validate({"group_name": "g", "GroupID": "nope"}, js.PEOPLE_GROUP_ITEM_SCHEMA)


def test_null_invalid_echoed_ids_keeps_item_and_alerts():
    item = {
        "type": "killed",
        "description": "d",
        "PersonID": "<COPY ...>",
        "PlaceID": ULID,
        "DateID": "",
        "GroupID": "bad",
    }
    with patch("src.json_schemas.observe_warn_counted") as warn:
        n = js.null_invalid_echoed_ids(item, "casualties")
    assert n == 3
    assert item["PersonID"] is None and item["DateID"] is None
    assert item["PlaceID"] == ULID
    assert "GroupID" not in item
    assert warn.call_count == 3
    assert all(c.kwargs["note"] for c in warn.call_args_list)
    validate(item, js.CASUALTY_ITEM_SCHEMA)


def test_null_invalid_echoed_ids_noop_and_never_raises():
    assert js.null_invalid_echoed_ids({"PersonID": ULID}, "x") == 0
    assert js.null_invalid_echoed_ids("not a dict", "x") == 0  # type: ignore[arg-type]

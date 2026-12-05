"""U3: fix_invalid_ulids mints only an entity's OWN key; references become None (counted)."""

import json
from unittest import mock

import pytest

from src.utils import json_validator as jv
from src.utils.json_validator import (
    fix_invalid_ulids,
    parse_json_safe,
    sanitize_json_string,
)

GOOD = "01HX7YZABCDEFGHJKMNPQRSTVW"


@pytest.fixture(autouse=True)
def _reset():
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()


def test_own_key_is_repaired_and_mapped_consistently():
    data = {"PersonID": "bad", "mentions": [{"MentionID": "x"}, {"MentionID": "x"}]}
    out = fix_invalid_ulids(data, "PersonID")
    assert jv._ULID_PATTERN.match(out["PersonID"])
    assert out["mentions"][0]["MentionID"] == out["mentions"][1]["MentionID"]
    assert jv._ULID_PATTERN.match(out["mentions"][0]["MentionID"])
    assert data["PersonID"] == "bad"  # input not mutated


def test_reference_id_becomes_none_and_is_counted():
    data = {"PlaceID": "bad", "name": "x", "DateID": GOOD}
    with mock.patch("src.utils.observe.observe_warn_counted", return_value=1) as warn:
        out = fix_invalid_ulids(data, "PersonID")
    assert out["PlaceID"] is None
    assert out["DateID"] == GOOD
    assert warn.call_args.args[:2] == ("json_validator", "invalid_reference_dropped")
    assert warn.call_args.kwargs["key"] == ("PlaceID",)
    assert warn.call_args.kwargs["note"]


def test_no_own_key_never_mints_a_reference():
    out = fix_invalid_ulids({"PersonID": "bad"})
    assert out["PersonID"] is None


def test_non_ulid_ids_untouched():
    data = {
        "section_id": "ch1-s2",
        "request_id": "req_123",
        "station_id": "KPIT",
        "propertyID": "wd:Q42",
        "archive_reference_number": "NARA-RG-407",
        "source_id": "rg12-01HX7YZABCDEFGHJKMNPQRSTVW",
        "external_id": "ISBN:123",
    }
    assert fix_invalid_ulids(data, "PersonID") == data


def test_event_ids_preserved():
    data = {"EventID": "bad", "Sub-eventID": "bad2", "sub_event_id": "bad3"}
    assert fix_invalid_ulids(data, "PersonID") == data


def test_deprecated_alias_delegates():
    assert jv._fix_invalid_ulids({"PlaceID": "bad"})["PlaceID"] is None


def test_unbalanced_json_is_not_repaired():
    truncated = '{"people": [{"name": "Pat'
    assert sanitize_json_string(truncated) == truncated
    with mock.patch("src.utils.json_validator.observe_error") as err:
        assert parse_json_safe(truncated) is None
    assert err.call_args.args[:2] == ("json_validator", "unparseable_json")
    assert err.call_args.kwargs["note"]


def test_open_brackets_not_closed():
    assert parse_json_safe('{"a": [1, 2') is None


def test_valid_json_and_control_chars_still_parse():
    assert parse_json_safe('\x00{"a": 1}') == {"a": 1}
    assert parse_json_safe(json.dumps({"a": 1})) == {"a": 1}


def test_validate_and_write_json_removed():
    assert not hasattr(jv, "validate_and_write_json")

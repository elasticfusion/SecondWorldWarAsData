"""Unit tests for JSON validation utilities."""

import ulid

from src.json_schemas import EVENT_SCHEMA
from tests.legacy_json_schemas import (
    CASUALTIES_SCHEMA,
    EQUIPMENT_SCHEMA,
    MAP_SCHEMA,
    PEOPLE_GROUPS_SCHEMA,
    PEOPLE_SCHEMA,
)
from src.utils.json_validator import validate_json


class TestValidateJson:
    """Tests for validate_json function."""

    def test_valid_people_data(self):
        """Test validation with valid people data."""
        data = {
            "people": [
                {
                    "PersonID": str(ulid.new()),
                    "name": "Test Person",
                    "events": [],
                }
            ]
        }
        assert validate_json(data, PEOPLE_SCHEMA) is True

    def test_invalid_people_data_missing_required(self):
        """Test validation fails with missing required field."""
        data = {
            "people": [
                {
                    "PersonID": str(ulid.new()),
                    # Missing 'name' field
                    "events": [],
                }
            ]
        }
        assert validate_json(data, PEOPLE_SCHEMA) is False

    def test_invalid_people_data_bad_ulid(self):
        """An invalid ULID fails validation (the validator does not rewrite ids)."""
        data = {
            "people": [
                {
                    "PersonID": "invalid-ulid",
                    "name": "Test Person",
                    "events": [],
                }
            ]
        }
        assert validate_json(data, PEOPLE_SCHEMA) is False

    def test_valid_equipment_data(self):
        """Test validation with valid equipment data."""
        data = {
            "equipment": [
                {
                    "EquipmentID": str(ulid.new()),
                    "name": "M4 Sherman",
                    "equipment_type": "tank",
                    "events": [],
                }
            ]
        }
        assert validate_json(data, EQUIPMENT_SCHEMA) is True

    def test_valid_map_data(self):
        """Test validation with valid map data."""
        data = {
            "MapID": str(ulid.new()),
            "map_title": "Test Map",
            "source_book": "Test Book",
            "source_author": "Test Author",
            "EventID": str(ulid.new()),
            "Sub_eventID": str(ulid.new()),
            "local_path": "output/maps/test.json",
            "extracted_date": "2026-04-19T00:00:00Z",
        }
        assert validate_json(data, MAP_SCHEMA) is True

    def test_valid_casualty_data(self):
        """Test validation with valid casualty data."""
        data = {
            "casualties": [
                {
                    "CasualtyID": str(ulid.new()),
                    "type": "killed",
                    "description": "Test casualty",
                    "event_context": {"EventID": str(ulid.new())},
                    "source": {"book": "Test Book", "chapter": "1"},
                }
            ]
        }
        assert validate_json(data, CASUALTIES_SCHEMA) is True

    def test_invalid_casualty_type(self):
        """Test validation rejects invalid casualty type enum."""
        data = {
            "casualties": [
                {
                    "CasualtyID": str(ulid.new()),
                    "type": "invalid_type",
                    "description": "Test",
                    "event_context": {"EventID": str(ulid.new())},
                    "source": {"book": "Test", "chapter": "1"},
                }
            ]
        }
        # Schema now validates type enum
        assert validate_json(data, CASUALTIES_SCHEMA) is False


class TestSchemaIntegrity:
    """Tests for schema definitions."""

    def test_all_schemas_are_dicts(self):
        """Test that all schemas are dictionaries."""
        schemas = [
            EVENT_SCHEMA,
            PEOPLE_SCHEMA,
            PEOPLE_GROUPS_SCHEMA,
            EQUIPMENT_SCHEMA,
            MAP_SCHEMA,
            CASUALTIES_SCHEMA,
        ]
        for schema in schemas:
            assert isinstance(schema, dict)

    def test_all_schemas_have_type(self):
        """Test that all schemas have 'type' key."""
        schemas = [
            EVENT_SCHEMA,
            PEOPLE_SCHEMA,
            PEOPLE_GROUPS_SCHEMA,
            EQUIPMENT_SCHEMA,
            MAP_SCHEMA,
            CASUALTIES_SCHEMA,
        ]
        for schema in schemas:
            assert "type" in schema

    def test_all_schemas_have_properties(self):
        """Test that all schemas have 'properties' key."""
        schemas = [
            EVENT_SCHEMA,
            PEOPLE_SCHEMA,
            PEOPLE_GROUPS_SCHEMA,
            EQUIPMENT_SCHEMA,
            MAP_SCHEMA,
            CASUALTIES_SCHEMA,
        ]
        for schema in schemas:
            assert "properties" in schema


class TestComplexValidation:
    """Tests for complex validation scenarios."""

    def test_people_with_events(self):
        """Test validation with nested event data."""
        data = {
            "people": [
                {
                    "PersonID": str(ulid.new()),
                    "name": "Test Person",
                    "events": [
                        {
                            "EventID": str(ulid.new()),
                            "Sub-eventID": str(ulid.new()),
                            "Event_Name": "Test Event",
                            "Sub-event_Name": "Test Sub-event",
                        }
                    ],
                }
            ]
        }
        assert validate_json(data, PEOPLE_SCHEMA) is True

    def test_people_groups_with_events(self):
        """Test validation with people groups."""
        data = {
            "groups": [
                {
                    "GroupID": str(ulid.new()),
                    "name": "Test Unit",
                    "group_type": "military_unit",
                    "events": [],
                }
            ]
        }
        assert validate_json(data, PEOPLE_GROUPS_SCHEMA) is True

    def test_equipment_with_specifications(self):
        """Test validation with equipment specifications."""
        data = {
            "equipment": [
                {
                    "EquipmentID": str(ulid.new()),
                    "name": "M4 Sherman",
                    "equipment_type": "tank",
                    "specifications": {"weight": "30 tons", "crew": 5},
                    "events": [],
                }
            ]
        }
        assert validate_json(data, EQUIPMENT_SCHEMA) is True


def test_parse_json_safe_accepts_a_raw_newline_and_tab_inside_a_string():
    from src.utils.json_validator import parse_json_safe

    raw = '{"text": "line one\nline two\tend"}'
    assert parse_json_safe(raw) == {"text": "line one\nline two\tend"}


def test_strip_control_chars_is_owned_by_text_utils_and_reexported():
    from src.utils import batch_api, text_utils

    assert batch_api.strip_control_chars is text_utils.strip_control_chars
    assert text_utils.strip_control_chars("a\x00b\nc\td\re\x1f") == "ab\nc\td\re"


def test_safe_path_segment_caps_before_the_final_strip():
    from src.utils.text_utils import safe_path_segment

    name = "a" * 119 + "." + "b" * 10
    assert safe_path_segment(name, limit=120, strip="._") == "a" * 119
    assert safe_path_segment("..", fallback="x") == "x"

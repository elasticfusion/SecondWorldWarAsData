"""Unit tests for JSON validation utilities."""

import json
import tempfile
from pathlib import Path

import pytest
import ulid

from src.json_schemas import EVENT_SCHEMA
from tests.legacy_json_schemas import (
    CASUALTIES_SCHEMA,
    EQUIPMENT_SCHEMA,
    MAP_SCHEMA,
    PEOPLE_GROUPS_SCHEMA,
    PEOPLE_SCHEMA,
)
from src.utils.json_validator import validate_and_write_json, validate_json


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
        """Test validation auto-fixes invalid ULID."""
        data = {
            "people": [
                {
                    "PersonID": "invalid-ulid",
                    "name": "Test Person",
                    "events": [],
                }
            ]
        }
        # validate_json fixes ULIDs internally (non-mutating) and validates
        assert validate_json(data, PEOPLE_SCHEMA) is True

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


class TestValidateAndWriteJson:
    """Tests for validate_and_write_json function."""

    def test_write_valid_data_without_lock(self):
        """Test writing valid data without file locking."""
        data = {
            "people": [
                {
                    "PersonID": str(ulid.new()),
                    "name": "Test Person",
                    "events": [],
                }
            ]
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = Path(tmpdir) / "test.json"
            validate_and_write_json(filepath, data, PEOPLE_SCHEMA, use_lock=False)

            assert filepath.exists()
            with open(filepath, encoding="utf-8") as f:
                written_data = json.load(f)
            # Written data contains original fields plus metadata
            assert written_data["people"] == data["people"]

    def test_write_valid_data_with_lock(self):
        """Test writing valid data with file locking."""
        data = {
            "people": [
                {
                    "PersonID": str(ulid.new()),
                    "name": "Test Person",
                    "events": [],
                }
            ]
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = Path(tmpdir) / "test.json"
            validate_and_write_json(filepath, data, PEOPLE_SCHEMA, use_lock=True)

            assert filepath.exists()
            with open(filepath, encoding="utf-8") as f:
                written_data = json.load(f)
            assert written_data["people"] == data["people"]

    def test_write_invalid_data_raises_error(self):
        """Test writing invalid data raises ValidationError."""
        from jsonschema import ValidationError

        data = {
            "PersonID": "invalid-ulid",
            "name": "Test Person",
            "events": [],
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = Path(tmpdir) / "test.json"
            with pytest.raises(ValidationError):
                validate_and_write_json(filepath, data, PEOPLE_SCHEMA, use_lock=False)

            # File should not be created
            assert not filepath.exists()

    def test_write_without_schema(self):
        """Test writing without schema validation."""
        data = {"any": "data", "no": "validation"}

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = Path(tmpdir) / "test.json"
            validate_and_write_json(filepath, data, schema=None, use_lock=False)

            assert filepath.exists()
            with open(filepath) as f:
                written_data = json.load(f)
            # Written data may include metadata fields
            assert written_data["any"] == "data"
            assert written_data["no"] == "validation"

    def test_creates_parent_directories(self):
        """Test that parent directories are created if they don't exist."""
        data = {
            "people": [
                {
                    "PersonID": str(ulid.new()),
                    "name": "Test Person",
                    "events": [],
                }
            ]
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = Path(tmpdir) / "subdir" / "nested" / "test.json"
            validate_and_write_json(filepath, data, PEOPLE_SCHEMA, use_lock=False)

            assert filepath.exists()
            assert filepath.parent.exists()

    def test_json_formatting(self):
        """Test that JSON is formatted correctly."""
        data = {
            "people": [
                {
                    "PersonID": str(ulid.new()),
                    "name": "Test Person",
                    "events": [],
                }
            ]
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = Path(tmpdir) / "test.json"
            validate_and_write_json(filepath, data, PEOPLE_SCHEMA, use_lock=False)

            # Read raw content
            content = filepath.read_text()

            # Check formatting
            assert "  " in content  # indent=2
            assert '"PersonID"' in content  # ensure_ascii=False allows quotes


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

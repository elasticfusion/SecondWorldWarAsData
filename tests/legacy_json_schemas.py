"""Legacy JSON-schema fixtures for the generic validator tests ONLY.

These describe the pre-refactor shape (event-nested). They are NOT the corpus contract (that is
``src/schemas/*_output.py`` via ``src/schemas/entity_registry``) and are no longer in ``src/``. The
tests that use them exercise ``json_validator`` mechanics (validate_json, validate_directory,
validate_and_write_json), which need some schema with required fields and types.
"""

from src.schemas import SCHEMA_VERSION, ULID_PATTERN

# Date schema
DATE_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": [
        "Event_Name",
        "EventID",
        "Sub-event_Name",
        "Sub-eventID",
        "Date_Mentions",
    ],
    "properties": {
        "Event_Name": {"type": "string"},
        "EventID": {"type": "string", "pattern": ULID_PATTERN},
        "Sub-event_Name": {"type": "string"},
        "Sub-eventID": {"type": "string", "pattern": ULID_PATTERN},
        "Date_Mentions": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "DateMentionID",
                    "date_start",
                    "original_text",
                ],
                "properties": {
                    "DateMentionID": {
                        "type": "string",
                        "pattern": ULID_PATTERN,
                    },
                    "date_start": {"type": "string"},
                    "date_end": {"type": ["string", "null"]},
                    "time_start": {"type": ["string", "null"]},
                    "time_end": {"type": ["string", "null"]},
                    "time_precision": {
                        "type": ["string", "null"],
                        "enum": ["exact", "approximate", None],
                    },
                    "date_precision": {
                        "type": ["string", "null"],
                        "enum": [
                            "exact",
                            "early",
                            "mid",
                            "late",
                            "spring",
                            "summer",
                            "fall",
                            "winter",
                            None,
                        ],
                    },
                    "time_source": {
                        "type": ["string", "null"],
                        "enum": [
                            "German",
                            "Allied",
                            "Zulu",
                            "GMT",
                            "CET",
                            "Local",
                            None,
                        ],
                    },
                    "original_text": {"type": "string"},
                },
            },
        },
    },
}

# Place schema
PLACE_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": [
        "Event_Name",
        "EventID",
        "Sub-event_Name",
        "Sub-eventID",
        "Place_Mentions",
    ],
    "properties": {
        "Event_Name": {"type": "string"},
        "EventID": {"type": "string", "pattern": ULID_PATTERN},
        "Sub-event_Name": {"type": "string"},
        "Sub-eventID": {"type": "string", "pattern": ULID_PATTERN},
        "Place_Mentions": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "PlaceMentionID",
                    "current_name",
                    "source_language",
                    "geography_type",
                    "original_text",
                ],
                "properties": {
                    "PlaceMentionID": {
                        "type": "string",
                        "pattern": ULID_PATTERN,
                    },
                    "current_name": {"type": "string"},
                    "historical_name": {"type": ["string", "null"]},
                    "source_language": {"type": "string"},
                    "latitude": {"type": ["number", "null"]},
                    "longitude": {"type": ["number", "null"]},
                    "bounding_box": {
                        "type": ["object", "null"],
                        "properties": {
                            "north": {"type": "number"},
                            "south": {"type": "number"},
                            "east": {"type": "number"},
                            "west": {"type": "number"},
                        },
                    },
                    "geography_type": {
                        "type": "string",
                        "enum": [
                            "country",
                            "state",
                            "province",
                            "city",
                            "town",
                            "village",
                            "military_theater",
                            "military_base",
                            "fortification",
                            "region",
                            "peninsula",
                            "island",
                            "archipelago",
                            "mountain",
                            "mountain_range",
                            "valley",
                            "plain",
                            "sea",
                            "ocean",
                            "river",
                            "lake",
                            "channel",
                        ],
                    },
                    "precision": {
                        "type": ["string", "null"],
                        "enum": ["exact", "approximate", "region_center", None],
                    },
                    "confidence": {"type": ["number", "null"]},
                    "date_context": {"type": ["string", "null"]},
                    "original_text": {"type": "string"},
                    "route": {
                        "type": ["array", "null"],
                        "items": {
                            "type": "object",
                            "required": ["sequence", "current_name", "geography_type"],
                            "properties": {
                                "sequence": {"type": "integer"},
                                "current_name": {"type": "string"},
                                "historical_name": {"type": ["string", "null"]},
                                "latitude": {"type": ["number", "null"]},
                                "longitude": {"type": ["number", "null"]},
                                "bounding_box": {"type": ["object", "null"]},
                                "geography_type": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
    },
}

# People schema
PEOPLE_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": ["people"],
    "properties": {
        "people": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["PersonID", "name"],
                "properties": {
                    "PersonID": {
                        "type": "string",
                        "pattern": ULID_PATTERN,
                    },
                    "name": {"type": "string"},
                    "birth_date": {"type": ["string", "null"]},
                    "death_date": {"type": ["string", "null"]},
                },
            },
        },
    },
}

# People Groups schema
PEOPLE_GROUPS_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": ["groups"],
    "properties": {
        "groups": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["GroupID", "name"],
                "properties": {
                    "GroupID": {
                        "type": "string",
                        "pattern": ULID_PATTERN,
                    },
                    "name": {"type": "string"},
                },
            },
        },
    },
}

# Equipment schema
EQUIPMENT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": ["equipment"],
    "properties": {
        "equipment": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["EquipmentID", "name"],
                "properties": {
                    "EquipmentID": {
                        "type": "string",
                        "pattern": ULID_PATTERN,
                    },
                    "name": {"type": "string"},
                },
            },
        },
    },
}

# Map schema
MAP_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": [
        "MapID",
        "map_title",
        "source_book",
        "source_author",
        "EventID",
        "Sub_eventID",
        "local_path",
        "extracted_date",
    ],
    "properties": {
        "MapID": {"type": "string", "pattern": ULID_PATTERN},
        "map_title": {"type": "string", "minLength": 1},
        "source_book": {"type": "string", "minLength": 1},
        "source_author": {"type": "string", "minLength": 1},
        "source_series": {"type": ["string", "null"]},
        "page_number": {"type": ["integer", "null"]},
        "figure_number": {"type": ["string", "null"]},
        "EventID": {"type": "string", "pattern": ULID_PATTERN},
        "Event_Name": {"type": ["string", "null"]},
        "Sub_eventID": {"type": "string", "pattern": ULID_PATTERN},
        "Sub_event_Name": {"type": ["string", "null"]},
        "place_name": {"type": ["string", "null"]},
        "PlaceMentionID": {"type": ["string", "null"]},
        "date": {"type": ["string", "null"]},
        "DateMentionID": {"type": ["string", "null"]},
        "local_path": {"type": "string"},
        "local_image_path": {"type": ["string", "null"]},
        "source_url": {"type": ["string", "null"]},
        "file_format": {
            "type": ["string", "null"],
            "enum": ["jpg", "png", "tif", "pdf", None],
        },
        "map_type": {
            "type": ["string", "null"],
            "enum": ["tactical", "strategic", "political", "terrain", "other", None],
        },
        "description": {"type": ["string", "null"]},
        "extracted_date": {"type": "string"},
    },
}

# Casualties schema
CASUALTIES_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": ["casualties"],
    "properties": {
        "casualties": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "CasualtyID",
                    "type",
                    "description",
                    "event_context",
                    "source",
                ],
                "properties": {
                    "CasualtyID": {
                        "type": "string",
                        "pattern": ULID_PATTERN,
                    },
                    "type": {
                        "type": "string",
                        "enum": ["wounded", "killed", "casualties", "pow", "missing"],
                    },
                    "description": {"type": "string"},
                    "side": {
                        "type": ["string", "null"],
                        "enum": [
                            "allied",
                            "axis",
                            "civilian",
                            "unknown",
                            None,
                        ],
                    },
                    "count": {
                        "type": ["object", "null"],
                    },
                    "date": {
                        "type": ["object", "null"],
                        "properties": {
                            "DateID": {"type": ["string", "null"]},
                            "date_string": {"type": ["string", "null"]},
                            "precision": {"type": ["string", "null"]},
                        },
                    },
                    "event_context": {
                        "type": "object",
                        "required": ["EventID"],
                        "properties": {
                            "EventID": {"type": "string"},
                            "Sub-eventID": {"type": ["string", "null"]},
                        },
                    },
                    "source": {
                        "type": "object",
                        "required": ["book", "chapter"],
                        "properties": {
                            "book": {"type": "string"},
                            "chapter": {"type": "string"},
                            "paragraph_number": {"type": ["integer", "null"]},
                        },
                    },
                    "impacted_organizations": {"type": ["array", "null"]},
                    "impacted_people": {"type": ["array", "null"]},
                    "impacted_places": {"type": ["array", "null"]},
                },
            },
        },
    },
}

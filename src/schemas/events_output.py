"""Strict output schema for event files (output/content/{Book}/*-event.json)."""

from src.schemas import (
    METADATA_PROPERTIES,
    entity_version,
    make_nullable,
    ulid_field,
)

# The sub-event entity-link keys (D38). tests/test_sub_event_links.py pins this to
# sub_event_links.sub_event_keys() (the registry-derived list the writer uses).
SUB_EVENT_ENTITY_KEYS = (
    "dates",
    "places",
    "people",
    "peoplegroups",
    "equipment",
    "weather",
    "logistics",
    "casualties",
    "maps",
    "bibliography",
    "images",
    "narrative_notes",
)
_ID_LIST = {"type": ["array", "null"], "items": {"type": "string"}}

EVENTS_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("events"),
    "title": "Events Output File",
    "type": "object",
    "required": ["Event"],
    "additionalProperties": False,
    "properties": {
        **METADATA_PROPERTIES,
        "Chapter": {"type": ["object", "string", "null"]},
        "Event": {
            "type": "object",
            "required": ["EventID", "Sub-events"],
            "properties": {
                "EventID": ulid_field(),
                "SourceSectionID": make_nullable("string"),
                "Event_Name": make_nullable("string"),
                "Sub-events": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["Sub-eventID"],
                        "properties": {
                            "Sub-eventID": ulid_field(),
                            "SourceSectionID": make_nullable("string"),
                            "Sub-event_summary": make_nullable("string"),
                            "Sub-event_fulltext": {
                                "type": ["string", "object", "null"]
                            },
                            "Endnote_References": {"type": ["array", "null"]},
                            "Footnote_References": {"type": ["array", "null"]},
                            # D38 (2026-12-06): the ids of every entity the sub-event mentions,
                            # one list per entity type (src/extraction/sub_event_links); "groups"
                            # is the old, never-written spelling of "peoplegroups"
                            **{key: _ID_LIST for key in SUB_EVENT_ENTITY_KEYS},
                            "groups": _ID_LIST,
                        },
                    },
                },
            },
        },
    },
}

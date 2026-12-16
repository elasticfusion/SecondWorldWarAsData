"""Strict output schema for event files (output/content/{Book}/*-event.json)."""

from src.schemas._common import BOOK_LABEL_OBJECT, SOURCE_LABEL_VALUE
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
                # 2.28 (D8/D9): the book's sourcing label (src/extraction/source_label_step)
                "source_label": BOOK_LABEL_OBJECT,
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
                            # 2.29: a notes-event sub-event (one per footnote) says where its note
                            # is and what it cites (src/extraction/footnote_notes)
                            "source_reference": {
                                "type": ["object", "null"],
                                "properties": {
                                    "reference_type": {"type": ["string", "null"]},
                                    "reference_number": {
                                        "type": ["string", "integer", "null"]
                                    },
                                    "kind": {
                                        "type": ["string", "null"],
                                        "enum": ["citation", "prose", "hybrid", None],
                                    },
                                    "source_EventID": ulid_field(nullable=True),
                                    "source_Sub-eventID": ulid_field(nullable=True),
                                    "paragraph_number": {"type": ["integer", "null"]},
                                    "page_number": {"type": ["integer", "null"]},
                                    "anchor_text": {"type": ["string", "null"]},
                                    "BibliographyID": ulid_field(nullable=True),
                                    "BibliographyIDs": {
                                        "type": ["array", "null"],
                                        "items": ulid_field(),
                                    },
                                    "source_url": {"type": ["string", "null"]},
                                },
                            },
                            # D38 (2026-12-06): the ids of every entity the sub-event mentions,
                            # one list per entity type (src/extraction/sub_event_links); "groups"
                            # is the old, never-written spelling of "peoplegroups"
                            **{key: _ID_LIST for key in SUB_EVENT_ENTITY_KEYS},
                            "groups": _ID_LIST,
                            # 2.28 (D8/D9): where the sub-event's facts come from, and the
                            # sources it cites with their own labels
                            "source_label": SOURCE_LABEL_VALUE,
                            "cited_sources": {
                                "type": ["array", "null"],
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "properties": {
                                        "BibliographyID": ulid_field(),
                                        "source_label": SOURCE_LABEL_VALUE,
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
    },
}

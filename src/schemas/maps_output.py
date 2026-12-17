"""Strict output schema for maps files (output/maps/*.json)."""

from src.schemas import (
    METADATA_PROPERTIES,
    entity_version,
    make_nullable,
    ulid_field,
)

MAPS_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("maps"),
    "title": "Maps Output File",
    "type": "object",
    "required": ["MapID"],
    "additionalProperties": True,  # Maps have source file path keys for tracking
    "properties": {
        **METADATA_PROPERTIES,
        "MapID": ulid_field(),
        "map_title": make_nullable("string"),
        "map_type": make_nullable("string"),
        "description": make_nullable("string"),
        # the site's licence verdict (Grok reads its terms page; openserp_maps._apply_license)
        "license": make_nullable("string"),
        "license_url": make_nullable("string"),
        "license_reason": make_nullable("string"),
        "license_checked_at": make_nullable("string"),
        "source_book": make_nullable("string"),
        "source_author": make_nullable("string"),
        "source_series": make_nullable("string"),
        "source_url": make_nullable("string"),
        "local_path": make_nullable("string"),
        "local_image_path": make_nullable("string"),
        "file_format": make_nullable("string"),
        "storage_backend": make_nullable("string"),
        "page_number": {"type": ["string", "integer", "null"]},
        "figure_number": {"type": ["string", "integer", "null"]},
        "extracted_date": make_nullable("string"),
        "EventID": ulid_field(nullable=True),
        "Event_Name": make_nullable("string"),
        "Sub_eventID": ulid_field(nullable=True),
        "Sub_event_Name": make_nullable("string"),
        # The paragraphs that cite the map (2.34, owner 2026-12-16). paragraph_number restarts in
        # every chapter, so ``src/extraction/map_provenance`` adds where the paragraph is: its
        # chapter, EventID / Sub_eventID (and names) and printed page. Items stay open: other
        # finders keep their own keys (source_image_id).
        "references": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "additionalProperties": True,
                "properties": {
                    "book": make_nullable("string"),
                    "paragraph_number": {"type": ["integer", "string", "null"]},
                    "text": make_nullable("string"),
                    "chapter": {"type": ["integer", "string", "null"]},
                    "EventID": ulid_field(nullable=True),
                    "Event_Name": make_nullable("string"),
                    "Sub_eventID": ulid_field(nullable=True),
                    "Sub_event_Name": make_nullable("string"),
                    "page_number": {"type": ["integer", "string", "null"]},
                },
            },
        },
        "place_name": make_nullable("string"),
        "PlaceID": ulid_field(nullable=True),
        "date": make_nullable("string"),
        "DateID": ulid_field(nullable=True),
        # Organization (people_group) link — a map can depict/belong to a unit's operations.
        # Added 2.25 per the maps target architecture (link Event/Place/Date/ORGANIZATION).
        "PeopleGroupID": ulid_field(nullable=True),
        "PeopleGroup_Name": make_nullable("string"),
        # Tier-3 vision backstop idempotency (5c-ii): is_map = the deterministic/vision verdict;
        # map_vision_checked_at = when the Grok-vision classifier ran (so a re-run does NOT re-submit
        # an already-classified image to Grok — the don't-resubmit guarantee).
        "is_map": {"type": ["boolean", "null"]},
        "map_vision_checked_at": make_nullable("string"),
        # What the map shows (Grok map vision, src/extraction/map_depicted; added 2.27): the vision
        # block, or null when the image was judged not a relevant map, and where the answer came from.
        "depicted": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "units": {"type": "array", "items": {"type": "string"}},
                "places": {"type": "array", "items": {"type": "string"}},
                "movements": {"type": "array", "items": {"type": "string"}},
                "front_line_or_sector": {"type": "string"},
                "date_or_window": {"type": "string"},
                "operation": {"type": "string"},
                "description": {"type": "string"},
                "legibility_confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
        },
        # D17: why this map may be used - a person's curated list, a trusted host (Wikipedia /
        # Wikimedia) after Grok's check, or a person's review (review_event_id: the approving
        # review item, the record's provenance). src/extraction/map_finds
        "found_trust": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["basis"],
            "properties": {
                "basis": {
                    "enum": ["human_submitted", "trusted_host", "human_reviewed"]
                },
                "finder": {"type": ["string", "null"]},
                "review_event_id": {"type": ["string", "null"]},
            },
        },
        # D23 (2.29): the map's interior as GeoJSON (output/map_features/<MapID>.json) was read with
        # Grok vision and linked to places, units and dates. Absent until read; a read map is never
        # sent to vision again.
        "features_provenance": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["read_at", "features"],
            "properties": {
                "read_at": {"type": "string"},
                "features": {"type": "integer"},
                "tiles": {"type": ["integer", "null"]},
                "model": make_nullable("string"),
                "request_ids": {"type": ["array", "null"], "items": {"type": "string"}},
                "image_url": make_nullable("string"),
                "found_in": make_nullable("string"),
                "features_truncated": {"type": ["boolean", "null"]},
                "features_dropped": {"type": ["integer", "null"]},
            },
        },
        "depicted_provenance": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["verdict", "kind", "checked_at"],
            "properties": {
                "verdict": {"enum": ["depicted", "not_relevant"]},
                "kind": {"type": "string"},
                "model": make_nullable("string"),
                "request_id": make_nullable("string"),
                "checked_at": {"type": "string"},
                "image_url": make_nullable("string"),
                "found_in": make_nullable("string"),
            },
        },
    },
}

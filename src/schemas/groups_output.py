"""Strict output schema for groups files (output/people_groups/*.json)."""

from src.schemas._common import MENTION_LANGUAGE, event_mentions_field
from src.schemas import (
    MAP_MENTIONS_FIELD,
    METADATA_PROPERTIES,
    entity_version,
    enum_field,
    make_nullable,
    ulid_field,
)
from src.schemas.photo_fields import WEB_PHOTO_PROPERTIES

GROUPS_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("people_groups"),
    "title": "Groups Output File",
    "type": "object",
    "required": ["GroupID"],
    "additionalProperties": False,
    "properties": {
        # 2.33: per-field provenance of a value filled from the source text
        # (source_recheck: sourced_from, model, request_id, EventID), as on equipment
        "_provenance": {"type": ["object", "array", "string", "null"]},
        **METADATA_PROPERTIES,
        # Maps whose vision-read features show this record (D23; unioned by MapID + MapFeatureID).
        "map_mentions": MAP_MENTIONS_FIELD,
        "GroupID": ulid_field(),
        "group_name": make_nullable("string"),
        "common_name": make_nullable("string"),
        "name": make_nullable("string"),
        "group_type": make_nullable("string"),
        # DEPRECATED (2.35): no longer written (a constant "English"; see people 2.37); still
        # accepted so a stored record from before stays valid
        "source_language": make_nullable("string"),
        "nationality": make_nullable("string"),
        "country_of_origin": make_nullable("string"),
        "alliance_membership": {
            "type": ["array", "string", "null"],
            "items": {"type": "string"},
        },
        "description": make_nullable("string"),
        "aliases": {"type": ["array", "null"], "items": {"type": "string"}},
        "parent_organization": make_nullable("string"),
        "sub_organizations": {"type": ["array", "null"], "items": {"type": "string"}},
        "member_countries": {"type": ["array", "null"], "items": {"type": "string"}},
        # --- Ephemeral / mission-scoped organizations (naval task forces, assault forces,
        # provisional commands). A task force is DATE-BOUND: assembled for a mission, then
        # dissolves — unlike a STANDING formation. Per the governing principle, dates MAY be
        # approximate or unresolved (flagged for supplemental); an unknown date never drops the
        # force. See docs/archive/2026-11-16/design/organizations-equipment-data-quality.md. ---
        "organization_lifecycle": enum_field(["standing", "ephemeral"], nullable=True),
        "active_period": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "start": make_nullable(
                    "string"
                ),  # ISO date OR a fuzzy phrase ("D-Day")
                "end": make_nullable("string"),
                "precision": enum_field(
                    ["exact", "approximate", "unresolved"], nullable=True
                ),
                "original_text": make_nullable("string"),
            },
        },
        # Date-bound compositional membership: the standing units an ephemeral force
        # DELIVERED/CONTAINED for its mission (e.g. Force O -> ["1st Division"]). Distinct from
        # sub_organizations (permanent org chart); constituent_units is mission-scoped and must
        # NOT be flattened into the standing unit it carried (Force O != 1st Division).
        "constituent_units": {"type": ["array", "null"], "items": {"type": "string"}},
        "members": {
            "type": ["array", "null"],
            "items": {"type": ["string", "object"]},
        },
        "military_hierarchy": {"type": ["object", "array", "string", "null"]},
        "enrichment_data": {"type": ["object", "null"]},
        # an entry is a web photo (src/enrichment/web_photos, its fields named) or a legacy URL
        "images": {
            "type": ["array", "null"],
            "items": {"type": ["object", "string"], "properties": WEB_PHOTO_PROPERTIES},
        },
        # Single highest-resolution, Grok-vision-confirmed unit patch / insignia,
        # downloaded + durably stored (ARTIFACT_STORE_DESIGN.md M0). Null until one
        # is confirmed (null-over-fake). local_path is relative to the artifacts/ store.
        "unit_patch": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                # the same provenance fields as a web photo (url, local_path, source, caption,
                # vision_*, source_page_url, copyright_status, sha256 ...), plus what only a
                # unit patch records: its size, the vision model + RequestID, the download time
                # and the fetch_provenance event
                **WEB_PHOTO_PROPERTIES,
                "width": {"type": ["integer", "null"]},
                "height": {"type": ["integer", "null"]},
                "fetched_at": make_nullable("string"),
                "vision_model": make_nullable("string"),
                "vision_request_id": make_nullable("string"),
                "fetch_event_id": make_nullable("string"),
                # what vision looked at ("prepared_from_stored": the prepared derivative of the stored bytes)
                "vision_input": make_nullable("string"),
            },
        },
        "wikipedia_url": make_nullable("string"),
        "wikipedia_extract": make_nullable("string"),
        "wikipedia_checked_at": make_nullable("string"),
        "grokipedia_url": make_nullable("string"),
        # OpenSERP (Phase 3) web results + veterans-association sites for the unit, and gate.
        "web_results": {
            "type": ["array", "null"],
            "items": {"type": "object", "additionalProperties": True},
        },
        "veterans_associations": {
            "type": ["array", "null"],
            "items": {"type": "object", "additionalProperties": True},
        },
        "openserp_searched": {"type": ["boolean", "null"]},
        "openserp_searched_at": {"type": ["number", "null"]},
        "event_mentions": event_mentions_field(
            "EventID",
            "Event_Name",
            "Sub_eventID",
            "Sub_event_Name",
            "book",
            "author",
            "series",
            "context",
            "original_text",
            "role_in_event",
            **MENTION_LANGUAGE,  # 2.35
        ),
        # 2.36 (owner 2026-12-16): a unit's plain MOVEMENTS and REINFORCEMENTS ("the 8th Infantry
        # battalions moved inland") belong to the unit, not to logistics (logistics keeps the
        # problems: shortages, delays, disruptions). Recorded from the logistics record whose
        # LogisticsID it keeps (the record stays, marked recorded_on_unit), with its quote,
        # sub-event, date and places.
        "movements": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["LogisticsID", "original_text", "Sub_eventID"],
                "properties": {
                    "LogisticsID": ulid_field(),
                    "kind": enum_field(["movement", "reinforcement"], nullable=True),
                    "description": make_nullable("string"),
                    "original_text": {"type": "string"},
                    "EventID": ulid_field(nullable=True),
                    "Sub_eventID": ulid_field(),
                    "paragraph_numbers": {
                        "type": ["array", "null"],
                        "items": {"type": "integer"},
                    },
                    "date": make_nullable("string"),
                    "date_end": make_nullable("string"),
                    "DateID": ulid_field(nullable=True),
                    "date_basis": make_nullable("string"),
                    "date_source_text": make_nullable("string"),
                    "places": {
                        "type": ["array", "null"],
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "PlaceID": ulid_field(nullable=True),
                                "place_name": make_nullable("string"),
                                "place_basis": make_nullable("string"),
                            },
                        },
                    },
                    "people": {
                        "type": ["array", "null"],
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "PersonID": ulid_field(nullable=True),
                                "name": make_nullable("string"),
                            },
                        },
                    },
                    "quantity": {"type": ["object", "string", "number", "null"]},
                    "status": make_nullable("string"),
                    "extracted_date": make_nullable("string"),
                },
            },
        },
        "enrichment_status": enum_field(
            ["enriched", "not_found", "ambiguous"], nullable=True
        ),
        "enrichment_ambiguity_reason": {"type": ["string", "null"]},
        "last_enrichment_search": {"type": ["string", "null"]},
    },
}

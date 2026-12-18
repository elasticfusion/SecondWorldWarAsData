"""Strict output schema for logistics files (output/logistics/*.json)."""

from src.schemas._common import event_mentions_field
from src.schemas import (
    METADATA_PROPERTIES,
    entity_version,
    enum_field,
    make_nullable,
    ulid_field,
)

LOGISTICS_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("logistics"),
    "title": "Logistics Output File",
    "type": "object",
    "required": ["LogisticsID", "logistics_type"],
    "additionalProperties": False,
    "properties": {
        **METADATA_PROPERTIES,
        "LogisticsID": ulid_field(),
        "logistics_type": {"type": "string"},
        "category": make_nullable("string"),
        "description": make_nullable("string"),
        "original_text": make_nullable("string"),  # verbatim provenance anchor
        "severity": enum_field(["critical", "high", "medium", "low"], nullable=True),
        "status": make_nullable("string"),
        "temporal": {"type": ["object", "string", "null"]},
        # 2.28 (owner 2026-12-16): a unit's plain movement / reinforcement is the unit's: the
        # GroupIDs whose people_groups ``movements`` hold it (logistics_repairs). The record is
        # kept (its mentions and references stay whole); logistics views leave it out.
        "recorded_on_unit": {"type": ["array", "null"], "items": ulid_field()},
        "delivery_method": make_nullable("string"),
        "quantity": {"type": ["object", "string", "number", "null"]},
        "resolution": {"type": ["object", "string", "null"]},
        "extracted_date": make_nullable("string"),
        "impacted_organizations": {
            "type": ["array", "null"],
            "items": {"type": ["string", "object"]},
        },
        "impacted_people": {
            "type": ["array", "null"],
            "items": {"type": ["string", "object"]},
        },
        "impacted_equipment": {
            "type": ["array", "null"],
            "items": {"type": ["string", "object"]},
        },
        "impacted_places": {
            "type": ["array", "null"],
            "items": {"type": ["string", "object"]},
        },
        "weather_impact": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "WeatherID": ulid_field(nullable=True),
                "impact_description": make_nullable("string"),
                "severity": enum_field(
                    ["critical", "high", "medium", "low"], nullable=True
                ),
            },
        },
        "event_mentions": event_mentions_field(
            "EventID",
            "Sub_eventID",
            "context",
            nullable=("EventID",),
            paragraph_numbers={
                "type": ["array", "null"],
                "items": {"type": "integer"},
            },
        ),
    },
}

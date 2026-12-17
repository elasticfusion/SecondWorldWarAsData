"""JSON schemas for validation."""

import copy
from typing import Any, Dict, Iterable, cast

from src.schemas import SCHEMA_VERSION, ULID_PATTERN, is_ulid, ulid_field
from src.schemas.bibliography_output import BIBLIOGRAPHY_OUTPUT_SCHEMA
from src.schemas.casualties_output import CASUALTIES_OUTPUT_SCHEMA
from src.schemas.groups_output import GROUPS_OUTPUT_SCHEMA
from src.utils.observe import observe_warn_counted

# Enums shared with the output schemas (one source of truth, never a copy): the item schemas only
# ever re-use what the output schema accepts, so they cannot drift from it.
_CASUALTY_OUT: Dict[str, Any] = cast(Dict[str, Any], CASUALTIES_OUTPUT_SCHEMA)[
    "properties"
]
_BIB_OUT: Dict[str, Any] = cast(Dict[str, Any], BIBLIOGRAPHY_OUTPUT_SCHEMA)[
    "properties"
]
_GROUPS_OUT: Dict[str, Any] = cast(Dict[str, Any], GROUPS_OUTPUT_SCHEMA)["properties"]
AVAILABILITY_VALUES = [v for v in _BIB_OUT["availability"]["enum"] if v is not None]

# Event schema
EVENT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": ["Chapter", "Event"],
    "properties": {
        "Chapter": {"type": "string"},
        "Event": {
            "type": "object",
            "required": ["EventID", "Sub-events"],
            "properties": {
                "EventID": {"type": "string", "pattern": ULID_PATTERN},
                "Sub-events": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": [
                            "Sub-eventID",
                            "Sub-event_summary",
                            "Sub-event_fulltext",
                        ],
                        "properties": {
                            "Sub-eventID": {
                                "type": "string",
                                "pattern": ULID_PATTERN,
                            },
                            "Sub-event_summary": {"type": "string"},
                            "Sub-event_fulltext": {"type": "object"},
                            "Endnote_References": {"type": "array"},
                            "Footnote_References": {"type": "array"},
                        },
                    },
                },
            },
        },
    },
}


# Supplemental Material schema
SUPPLEMENTAL_SCHEMA = {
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
        "Supplemental_Material",
    ],
    "properties": {
        "Event_Name": {"type": "string"},
        "EventID": {"type": "string", "pattern": ULID_PATTERN},
        "Sub-event_Name": {"type": "string"},
        "Sub-eventID": {"type": "string", "pattern": ULID_PATTERN},
        "Supplemental_Material": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "MaterialID",
                    "EventID",
                    "Sub-eventID",
                    "reference_type",
                    "verbatim_reference",
                    "availability",
                ],
                "properties": {
                    "MaterialID": {
                        "type": "string",
                        "pattern": ULID_PATTERN,
                    },
                    "EventID": {
                        "type": "string",
                        "pattern": ULID_PATTERN,
                    },
                    "Sub-eventID": {
                        "type": "string",
                        "pattern": ULID_PATTERN,
                    },
                    "reference_type": {
                        "type": "string",
                        "enum": ["endnote", "footnote", "bibliography"],
                    },
                    "reference_number": {"type": ["string", "integer", "null"]},
                    "verbatim_reference": {"type": "string"},
                    "prose_content": {"type": ["string", "null"]},
                    "material_category": {
                        "type": "string",
                        "enum": ["referenced_material", "supplemental_information"],
                    },
                    "content_class": {
                        "type": "string",
                        "enum": [
                            # 3-class model (owner 2026-10-16): citation = strictly a
                            # document reference (-> bibliography/Phase-3); prose =
                            # strictly narrative (-> Phase-2 notes-event); hybrid =
                            # BOTH (prose_content + citation). Legacy names kept for
                            # back-compat (document_reference≈citation,
                            # factual_content≈prose, ambiguous→human review).
                            "citation",
                            "prose",
                            "hybrid",
                            "document_reference",
                            "factual_content",
                            "ambiguous",
                        ],
                    },
                    "citation": {
                        "type": ["object", "null"],
                        "required": ["title"],
                        "properties": {
                            "author": {"type": "array", "items": {"type": "string"}},
                            "title": {"type": "string"},
                            "alt_title": {"type": ["string", "null"]},
                            "publisher": {"type": ["string", "null"]},
                            "publication_date": {"type": ["string", "null"]},
                            "first_edition_date": {"type": ["string", "null"]},
                            "publication_location": {"type": ["string", "null"]},
                            "publication_country": {"type": ["string", "null"]},
                            "isbn": {"type": ["string", "null"]},
                            "isbn_edition": {"type": ["string", "null"]},
                            "pages": {"type": ["string", "null"]},
                            "volume": {"type": ["string", "null"]},
                            "edition": {"type": ["string", "null"]},
                            "translator": {"type": ["string", "null"]},
                            "periodical_name": {"type": ["string", "null"]},
                            "document_type": {"type": ["string", "null"]},
                            "author_death_date": {"type": ["string", "null"]},
                        },
                    },
                    "availability": {
                        "type": "string",
                        "enum": list(AVAILABILITY_VALUES),
                    },
                    "resource_urls": {"type": "array", "items": {"type": "string"}},
                    "archive_reference_number": {"type": ["string", "null"]},
                    "archive_physical_address": {"type": ["string", "null"]},
                    "url_validation_status": {"type": ["string", "null"]},
                    "url_validation_date": {"type": ["string", "null"]},
                    "license": {"type": ["string", "null"]},
                    "license_notes": {"type": ["string", "null"]},
                },
            },
        },
    },
}


# Weather schema (extraction-time format)

# Logistics schema (validated output format)

# Images schema (output file format)

# Bibliography schema (output file format)


# --- Item-level schemas for validating individual Grok response items ---

CASUALTY_ITEM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": ["type", "description"],
    "properties": {
        "CasualtyID": {"type": "string"},
        # type MUST include non_battle (the prompt emits it for weather/disease/accident
        # casualties); a stale narrow enum here silently dropped every non_battle item.
        "type": {
            "type": "string",
            "enum": [
                "wounded",
                "killed",
                "casualties",
                "pow",
                "missing",
                "non_battle",
            ],
        },
        # cause classifies HOW (combat vs weather_exposure/disease/accident). The model emits
        # it per prompts/casualties.yaml; omitting it from properties dropped the whole item.
        "cause": copy.deepcopy(_CASUALTY_OUT["cause"]),
        "description": {"type": "string"},
        # original_text is the provenance anchor (mandatory in the prompt) — it MUST be an
        # accepted property or every sourced casualty item is rejected (the 0-on-684 bug).
        # maxLength: quote matching costs more the longer the quote (a model answer is untrusted);
        # this schema validates the MODEL's answer only, never a stored record
        "original_text": {"type": ["string", "null"], "maxLength": 2000},
        "side": copy.deepcopy(_CASUALTY_OUT["side"]),
        "nationality": {"type": ["string", "null"]},
        "count": {"type": ["object", "integer", "number", "null"]},
        # qualitative magnitude / comparative flag (schema 2.27): a casualty fact is valid
        # without an absolute count ("heavy casualties").
        "magnitude": copy.deepcopy(_CASUALTY_OUT["magnitude"]),
        "is_comparative": {"type": ["boolean", "null"]},
        "date_string": {"type": ["string", "null"]},
        "date": {"type": ["object", "string", "null"]},
        "PersonID": ulid_field(nullable=True),
        "PlaceID": ulid_field(nullable=True),
        "DateID": ulid_field(nullable=True),
        "source": {"type": ["object", "string", "null"]},
        "event_context": {"type": ["object", "null"]},
        "impacted_organizations": {"type": "array"},
        "impacted_people": {"type": "array"},
        "impacted_places": {"type": "array"},
        "impacted_equipment": {"type": "array"},
        "impacted_logistics": {"type": "array"},
    },
}

PEOPLE_GROUP_ITEM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "patternProperties": {"^_": {}},
    "required": ["group_name"],
    "properties": {
        "GroupID": ulid_field(),
        "group_name": {"type": "string"},
        "group_type": {"type": ["string", "null"]},
        "nationality": {"type": ["string", "null"]},
        "country_of_origin": {"type": ["string", "null"]},
        "source_language": {"type": ["string", "null"]},
        "military_hierarchy": copy.deepcopy(_GROUPS_OUT["military_hierarchy"]),
        "alliance_membership": {"type": "array"},
        "description": {"type": ["string", "null"]},
        "parent_organization": {"type": ["string", "null"]},
        "member_countries": {"type": "array"},
        "sub_organizations": {"type": "array"},
        "common_name": {"type": ["string", "null"]},
        "members": {"type": "array"},
        "event_mentions": {"type": "array"},
    },
}


ECHOED_ID_KEYS = ("PersonID", "PlaceID", "DateID", "GroupID")


def null_invalid_echoed_ids(
    item: Dict[str, Any], scope: str, keys: Iterable[str] = ECHOED_ID_KEYS
) -> int:
    """Clear echoed ids that are not a ULID (e.g. the prompt's literal "<COPY ...>" placeholder,
    a name, "") BEFORE schema validation, so one bad echo neither drops the whole item (the item
    schema now pattern-checks these ids) nor is stored as an id. A nullable id becomes None, a
    non-nullable one (GroupID) is removed. Each clear is a counted, actionable warning. Returns
    the number cleared. Never raises."""
    cleared = 0
    try:
        for key in keys:
            if key not in item:
                continue
            value = item[key]
            if value is None or is_ulid(value):
                continue
            if isinstance(value, str) and value.isascii() and is_ulid(value.upper()):
                item[key] = (
                    value.upper()
                )  # a pure case slip of a real id: restore quietly
                continue
            observe_warn_counted(
                scope,
                "echoed_id_invalid",
                key=(key,),
                note=f"the model echoed a non-ULID {key}; it was cleared (the item is kept "
                "and the link left unresolved). If frequent, check the prompt's entity list "
                "for that entity type",
                field=key,
                value=str(value)[:40],
            )
            if key == "GroupID":
                del item[key]
            else:
                item[key] = None
            cleared += 1
    except Exception:  # noqa: BLE001 - sanitising must never break extraction
        return cleared
    return cleared

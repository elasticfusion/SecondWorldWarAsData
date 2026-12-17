"""Schema infrastructure for output validation.

Every output JSON file carries:
  _schema_version: "2.4"    — which schema version wrote this file
  _last_updated: "2026-05-09"  — when the file was last modified

When a schema evolves:
1. Bump SCHEMA_VERSION
2. Add a migration function in migrations.py
3. validate_all_output.py detects version mismatch and offers migration

Validation rules:
- Required fields must always be present (never null unless explicitly typed as nullable)
- Optional fields may be absent OR null
- When optional fields ARE present and non-null, they must match the defined type/format
- additionalProperties: false — no undocumented fields allowed
- This catches data corruption, malformed enrichment, and schema drift
"""

import re
from typing import Any, Dict, Optional

from src.utils.clock import utc_today_iso

# ---------------------------------------------------------------------------
# Per-entity schema versions, CENTRALLY MANAGED.
#
# Each entity type carries its OWN version so a change to one entity does not ripple to the
# others (no cross-entity coupling, nothing "left behind"). This single map is the source of
# truth: schema modules, extractor SCHEMA_TARGETs, and the schema guards all derive their
# version from here. Bump exactly the entity you changed.
#
# Compatibility rule (owner-directed):
#   • ADDITIVE change (new OPTIONAL field, widened type) -> bump that entity + re-pin its
#     fingerprint. NO reprocessing: existing records remain valid (the consistency test
#     confirms it).
#   • BREAKING change (new REQUIRED field, removed/renamed field, tightened type) -> bump
#     that entity AND either declare it breaking in version_steps (the upgrade release does it) or run
#     a TARGETED reprocess of that
#     one entity. Never a global reprocess; other entities are untouched.
#   • Either way, declare the step in src/schemas/version_steps.py (forward / breaking): merges and
#     updates bring older records forward through it (schema_contract.bring_forward).
# ---------------------------------------------------------------------------
# 2026-12-01 every entity +1 (review fix 4): the shared ULID_PATTERN is tightened (first character
# 0-7, no trailing newline). Every id ulid-py or deterministic_ids makes already matches it, so the
# step is FORWARD; a stored record with a malformed id now reads "invalid" (it was always wrong).
# 2026-12-06 (owner D38): places 2.36, people 2.33, people_groups 2.34, equipment 2.33, weather 2.30,
# dates 2.28, logistics 2.27, bibliography 2.41, images 2.32, maps 2.33 - the mention ids are removed
# (links are entity ids); version_steps.drop_mention_ids brings stored records forward.
ENTITY_SCHEMA_VERSIONS: Dict[str, str] = {
    "events": "2.28",  # 2.27 sub-event entity-link lists (D38); 2.28 source_label, cited_sources (D8/D9)
    "dates": "2.28",  # 2.28 D38: mention ids removed
    "places": "2.38",  # 2.38 images[] Commons credit (author, credit, license_url, file_page_url); 2.37 mention language/translated; 2.35 geocode provenance (geocoded_at/query/model/request_id/OSM id+ODbL)
    "people": "2.38",  # 2.38 images[] Commons credit (author, credit, license_url, file_page_url); 2.37 mention language/translated, no record source_language; 2.36 biography_sources language/translated/original_excerpt/identity_check (Wikidata, native-language Wikipedia); 2.35 military_awards listed_in/posthumous; 2.34 biography_sources values/fields_set/differs_from, biography_lookups, stated affiliations; 2.30 biography_sources page_title/retrieved_at/confidence_basis; 2.31 mention Sub_eventID; 2.32 award preserved_path, affiliation checked_at/ids
    "people_groups": "2.36",  # 2.36 wikipedia_revision_* + permalink, images[] Commons credit; 2.35 mention language/translated, no record source_language; 2.33 unit_patch provenance, _provenance
    "equipment": "2.34",  # 2.34 wikipedia_revision_* + permalink, images[] Commons credit
    "weather": "2.30",  # 2.28 quote_status/window on unquoted observations; 2.29 mention Sub_eventID
    "logistics": "2.27",
    "casualties": "2.28",
    "maps": "2.33",  # 2.28 found_trust (D17); 2.29 features_provenance (D23); 2.31 licence verdict; 2.32 features_truncated
    "map_features": "2.27",  # 2.27 provenance.features_truncated/features_dropped
    "bibliography": "2.42",  # 2.34 editions (D13-Q5); 2.35 findings access; 2.36 copy_issues (D7); 2.38 death_date_source; 2.39 mention BookID; 2.40 mention SourceSectionID/nullable Sub-eventID, download scans; 2.42 source_label (D8/D9)
    "images": "2.33",  # 2.31 copyright_date; 2.33 map_vision_needs_human
    "source_section": "2.27",
    "supplemental": "2.26",  # registered 2026-12-05 at the version the fallback stamped
    "narrative_notes": "2.26",  # registered 2026-12-05 at the version the fallback stamped
}


def _version_tuple(v: str) -> tuple:
    try:
        return tuple(int(p) for p in str(v).split("."))
    except (TypeError, ValueError):
        return (0,)


def entity_version(entity: Optional[str]) -> str:
    """Return the schema version for an entity. Unknown/None falls back to the MIN version
    across all entities — a conservative default that never stamps a record ABOVE its real
    entity's version (which would make the schema contract wrongly skip it as 'future').
    Callers that know their entity should always pass it."""
    if entity and entity in ENTITY_SCHEMA_VERSIONS:
        return ENTITY_SCHEMA_VERSIONS[entity]
    return min(ENTITY_SCHEMA_VERSIONS.values(), key=_version_tuple)


# Deprecated global alias (= highest per-entity version). Kept so un-migrated callers keep
# working; new code should use entity_version(<entity>).
SCHEMA_VERSION = max(ENTITY_SCHEMA_VERSIONS.values(), key=_version_tuple)

# Shared patterns
# A ULID: 26 Crockford base32 characters encoding 128 bits, so the FIRST character is 0-7 (a
# higher one overflows 128 bits and ``ulid.from_str`` rejects it). ``ULID_CHARS`` / ``ULID_BODY``
# are for composite patterns (an S3 key, a "rg<n>-<ULID>" id) - never re-type the class.
ULID_CHARS = "[0-9A-HJKMNP-TV-Z]"
ULID_BODY = f"[0-7]{ULID_CHARS}{{25}}"
# Anchored with ``(?![\s\S])`` (nothing follows), not ``$``: Python's ``$`` also matches before a
# trailing newline, and jsonschema applies ``pattern`` with ``re.search``, so "<ULID>\n" passed
# every check and could reach a file name. The lookahead means "end of string" in Python and in
# ECMA-262 (the JSON Schema regex dialect) alike.
ULID_PATTERN = rf"^{ULID_BODY}(?![\s\S])"
# The single compiled form of ULID_PATTERN — import this instead of re-compiling the literal
# (one source of truth for every runtime ULID check across the project).
ULID_REGEX = re.compile(ULID_PATTERN)


def is_ulid(value: Any) -> bool:
    """True for a well-formed ULID string (the ONE runtime ULID check)."""
    return isinstance(value, str) and ULID_REGEX.match(value) is not None


def strip_unmodeled_keys(
    record: Dict[str, Any], schema: Dict[str, Any], observe_cb
) -> int:
    """Strip top-level keys that ``schema`` does NOT permit (not in ``properties`` and not matching
    any ``patternProperties`` regex), IN PLACE, calling ``observe_cb(field_name)`` per stripped key.

    Single source for the additionalProperties:false silent-drop class (#671): an unmodeled LLM key
    would otherwise reject the WHOLE record, so we remove it (loud) and let the record persist. This
    NEVER loosens validation — the caller still runs the full strict validate afterward, so every
    modeled constraint (required/enum/type/nested) is still enforced. Returns the stripped count.
    """
    props = schema.get("properties", {})
    allowed = set(props.keys()) if isinstance(props, dict) else set()
    if not allowed:
        return 0
    pat = schema.get("patternProperties", {}) or {}
    pats = [re.compile(p) for p in pat] if isinstance(pat, dict) else []

    def _permitted(key: str) -> bool:
        return key in allowed or any(rx.search(key) for rx in pats)

    to_strip = [k for k in list(record.keys()) if not _permitted(k)]
    for k in to_strip:
        record.pop(k, None)
        observe_cb(str(k)[:40])
    return len(to_strip)


DATE_PATTERN = "^\\d{4}-\\d{2}-\\d{2}$"
DATE_MONTH_PATTERN = "^\\d{4}-\\d{2}(-\\d{2})?$"
URL_PATTERN = "^https?://"

# Metadata fields injected into every output file
METADATA_PROPERTIES = {
    "_schema_version": {"type": "string"},
    "_last_updated": {"type": "string", "pattern": DATE_PATTERN},
}

# Optional, additive advisory field written by src/utils/semantic_flags.py (HIGH-2). A list of
# non-blocking quality-flag codes (e.g. "geo_impossible_coords"); absent/empty = no concern. Spread
# into any schema whose entity has semantic flag validators so the write guard permits the field.
QUALITY_FLAGS_PROPERTY = {
    "quality_flags": {"type": ["array", "null"], "items": {"type": "string"}},
}


def inject_metadata(
    data: Dict[str, Any], entity: Optional[str] = None
) -> Dict[str, Any]:
    """Stamp the entity's schema version + update date before writing. `entity` selects the
    per-entity version; when omitted, falls back to the max version (safe default — write
    paths thread the entity in incrementally)."""
    data["_schema_version"] = entity_version(entity)
    data["_last_updated"] = utc_today_iso()
    return data


def needs_migration(data: Dict[str, Any], entity: Optional[str] = None) -> bool:
    """True if a record's stamped version differs from its entity's current version."""
    file_version = data.get("_schema_version", "0.0")
    return file_version != entity_version(entity)


def make_nullable(type_name: str):
    """Helper: make a type nullable."""
    return {"type": [type_name, "null"]}


def ulid_field(nullable: bool = False):
    """Helper: ULID string field."""
    if nullable:
        return {"type": ["string", "null"], "pattern": ULID_PATTERN}
    return {"type": "string", "pattern": ULID_PATTERN}


def date_field(nullable: bool = False, allow_month: bool = False):
    """Helper: date string field."""
    pattern = DATE_MONTH_PATTERN if allow_month else DATE_PATTERN
    if nullable:
        return {"type": ["string", "null"], "pattern": pattern}
    return {"type": "string", "pattern": pattern}


def enum_field(values: list, nullable: bool = False):
    """Helper: enum field."""
    if nullable:
        return {"type": ["string", "null"], "enum": values + [None]}
    return {"type": "string", "enum": values}


def url_field(nullable: bool = False):
    """Helper: URL string field."""
    if nullable:
        return {"type": ["string", "null"], "pattern": URL_PATTERN}
    return {"type": "string", "pattern": URL_PATTERN}


# What a map shows (Grok vision), linked to the entity records it names (D23, owner 2026-12-01).
MAP_FEATURE_KINDS = [
    "place",
    "unit_position",
    "unit_boundary",
    "route",
    "movement",
    "fortification",
    "river",
    "road",
    "railroad",
    "elevation",
    "front_line",
    "area",
]

# A place, unit (people_group) or date record's link BACK to a map feature that shows it. Added to
# places 2.32, people_groups 2.31 and dates 2.26. Unioned by (MapID, MapFeatureID) on a merge.
MAP_MENTION_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "required": ["MapID", "MapFeatureID"],
    "properties": {
        "MapID": {"type": "string", "pattern": ULID_PATTERN},
        "MapFeatureID": {"type": "string", "pattern": ULID_PATTERN},
        "feature_kind": {
            "type": ["string", "null"],
            "enum": MAP_FEATURE_KINDS + [None],
        },
        "original_label": {"type": ["string", "null"]},
        "confidence": {"type": ["number", "null"]},
        "date_text": {"type": ["string", "null"]},
        # what the feature ties together, so each record says it in full: on a place, the unit
        # shown there and when; on a unit, the places (a movement's in order) and when; on a date,
        # the unit and the places. ``sequence`` is the place's position along a movement or line.
        "GroupID": {"type": ["string", "null"], "pattern": ULID_PATTERN},
        "PlaceIDs": {
            "type": ["array", "null"],
            "items": {"type": "string", "pattern": ULID_PATTERN},
        },
        "DateIDs": {
            "type": ["array", "null"],
            "items": {"type": "string", "pattern": ULID_PATTERN},
        },
        "sequence": {"type": ["integer", "null"]},
    },
}
MAP_MENTIONS_FIELD = {"type": ["array", "null"], "items": MAP_MENTION_ITEM}

# The people ``event_mentions`` schema now lives with the other mention builders. Imported last: _common
# needs the field helpers above, and this name stays importable from ``src.schemas``.
from src.schemas._common import EVENT_MENTIONS_SCHEMA  # noqa: E402,F401

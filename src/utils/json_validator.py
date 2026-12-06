"""Centralized JSON validation and writing utilities."""

import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from jsonschema import ValidationError
from jsonschema.exceptions import best_match

from src.utils.text_utils import strip_control_chars
from src.utils.ids import (
    new_ulid as mint_ulid,  # (this module has a local named new_ulid)
)
from src.utils.observe import observe_error

logger = logging.getLogger(__name__)

# Validation hooks
_pre_validation_hooks: list[Callable] = []
_post_validation_hooks: list[Callable] = []

# Custom validators enabled by default
_custom_validators_enabled = True

# Compiled regex patterns for performance
# ULID pattern: single source of truth (src.schemas.ULID_REGEX) — do NOT re-compile the literal.
from src.schemas import ULID_REGEX as _ULID_PATTERN


def sanitize_json_string(json_str: str) -> str:
    """Strip null bytes / control characters (keeping tab, CR, LF) and surrounding whitespace.

    It does NOT close quotes, braces or brackets: a truncated or unbalanced answer closed here
    parses as valid-looking JSON that says something else (a cut-off list becomes a shorter list).
    Such an answer is unparseable, and ``parse_json_safe`` reports it as such. The one truncation
    case that is recoverable (a cut-off tail of a Grok response) is handled by the Grok client
    (``GrokClient._sanitize_json_response``), not here.
    """
    return strip_control_chars(json_str).strip()


def parse_json_safe(json_str: str) -> Optional[Dict[str, Any]]:
    """Parse a JSON string; None (after an actionable alert) when it is not valid JSON.

    One retry after stripping control characters. The caller must treat None as an ERROR, never as
    an empty answer.
    """
    try:
        # strict=False: a raw newline/tab inside a string value (kept by strip_control_chars)
        # still parses
        return json.loads(json_str, strict=False)
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(sanitize_json_string(json_str), strict=False)
    except json.JSONDecodeError as e:
        observe_error(
            "json_validator",
            "unparseable_json",
            note="a JSON answer is truncated or malformed and was NOT repaired (a repair would "
            "change its meaning); re-ask the source (cache bypass) or fix the writer",
            err=str(e)[:120],
            length=len(json_str),
        )
        return None


def _is_ulid_field(key: str, value: Any) -> bool:
    """Check if a key/value pair is a ULID field with an invalid value."""
    if not isinstance(value, str) or not value:
        return False
    if not (key.endswith("ID") or key.endswith("_id")):
        return False
    return not _ULID_PATTERN.match(value)


# Reference fields whose schema type is a ULID (``ulid_field`` / ULID_PATTERN). An invalid value in
# one of these points at no record: it is dropped (None), never replaced with a random id (that
# would be a valid-looking pointer to nothing). Ids NOT listed here are left untouched, because
# they are legitimately not ULIDs or are not references to a record: archive/NARA numbers,
# ``rg12-<ULID>`` style ids, external ids (section_id, note_id, tile_id, station_id, request_id,
# propertyID, review_event_id) and the identity ids in ``_ALWAYS_SKIP_ULID_KEYS``.
_ULID_REFERENCE_KEYS = frozenset(
    {
        "PersonID",
        "PlaceID",
        "DateID",
        "GroupID",
        "PeopleGroupID",
        "SourceSectionID",
        "MapID",
        "MapFeatureID",
        "FeatureID",
        "EquipmentID",
        "WeatherID",
        "LogisticsID",
        "BibliographyID",
        "ImageID",
        "CasualtyID",
        "BookID",
        "MaterialID",
        "primary_group_id",
        "superseded_by_map_id",
        # mention REFERENCES (a mention's own id is in _OWN_MENTION_KEYS)
        "PlaceMentionID",
        "DateMentionID",
        "WeatherMentionID",
        "PeopleGroupMentionID",
    }
)

# EventID / Sub-eventID in every spelling: identity ids that must come from deterministic_ids or be
# a reference - never touched by the ULID-fixer. (See the IDENTITY-ID INVARIANT below.)
_ALWAYS_SKIP_ULID_KEYS = frozenset(
    {"EventID", "Sub-eventID", "Sub_eventID", "sub_event_id", "sub-event_id"}
)


# A mention's OWN identity (the id of the mention record itself). Every other ``*MentionID``
# (PlaceMentionID, DateMentionID, WeatherMentionID, ...) is a REFERENCE to a mention in another
# entity: dropped, never minted. A caller whose records own another mention key passes it as
# ``extra_own_keys``.
_OWN_MENTION_KEYS = frozenset({"MentionID", "EventMentionID"})


def fix_invalid_ulids(
    data: Any,
    own_key: Optional[str] = None,
    skip_keys: Optional[Any] = None,
    extra_own_keys: Optional[Any] = None,
) -> Any:
    """Repair invalid ids in an LLM answer. Returns a new structure; does not mutate the input.

    * ``own_key`` (the entity's primary key, e.g. ``PersonID``): an invalid value is the record's
      OWN identity, so it is replaced by a fresh ULID (the same invalid value maps to the same
      replacement). It applies ONLY to the top-level record (``data`` itself, or the dicts directly
      in a top-level list): a same-named key deeper down (``related_places[].PlaceID``,
      ``containedInPlace[].PlaceID``, a nested GroupID) is a reference to another record.
      Aligned with ``file_lock._repair_primary_key``, which does the same at write time.
    * a mention's own id (``MentionID``, ``EventMentionID``, plus ``extra_own_keys``) is minted at
      any depth: it identifies the mention dict it sits in. Other ``*MentionID`` keys are references.
    * any other invalid value in a ULID reference field (``_ULID_REFERENCE_KEYS``) becomes None and
      is counted (``json_validator.invalid_reference_dropped``): a random ULID there would point at
      nothing. Never mint a reference. The caller must handle a None where its schema requires an id.
    * ids that are not ULID-typed (NARA / ``rg12-...`` / external ids) are left untouched.
    * IDENTITY-ID INVARIANT (HIGH#1/#448): ``EventID`` and ``Sub-eventID`` (every spelling) and
      ``skip_keys`` are never touched (content-derived via :mod:`src.utils.deterministic_ids`, or
      references the resolver recovers later).
    """
    import copy

    skip = _ALWAYS_SKIP_ULID_KEYS | frozenset(skip_keys or ())
    own_mention = _OWN_MENTION_KEYS | frozenset(extra_own_keys or ())
    return _fix_ulids_recursive(
        copy.deepcopy(data), {}, skip, own_key, own_mention, True
    )


def _fix_invalid_ulids(data: Any, skip_keys: Optional[Any] = None) -> Any:
    """Deprecated alias of :func:`fix_invalid_ulids` without an ``own_key`` (kept so
    ``weather_central`` and other callers keep importing it). Use the public name and pass the
    entity's own key."""
    return fix_invalid_ulids(data, None, skip_keys)


def _fix_one_id(
    data: dict,
    key: str,
    value: Any,
    replacement_map: dict,
    own: bool,
) -> None:
    """Apply the id policy to one invalid ``key``/``value`` pair, in place. ``own``: the key is
    this dict's own identity (mint a replacement); otherwise a reference (None + counted).
    """
    if own:
        if value not in replacement_map:
            replacement_map[value] = mint_ulid()
        data[key] = replacement_map[value]
        logger.debug("Replaced invalid own id %s=%.20r", key, value)
    elif key in _ULID_REFERENCE_KEYS:
        data[key] = None
        _report_dropped_reference(key, value)


def _report_dropped_reference(key: str, value: Any) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "json_validator",
        "invalid_reference_dropped",
        key=(key,),
        field=key,
        example=str(value)[:40],
        note="an invalid reference was dropped (set to null): check the Grok answer / source for "
        "this field; the link to the other record is lost until the record is re-extracted",
    )


def _fix_ulids_recursive(
    data: Any,
    replacement_map: dict,
    skip_keys=frozenset(),
    own_key=None,
    own_mention=_OWN_MENTION_KEYS,
    at_record: bool = False,
) -> Any:
    """Recursively apply the id policy in place on an already-copied structure. ``at_record``:
    ``data`` is a top-level record (own-key repair allowed); it is False for everything deeper.
    """
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                data[key] = _fix_ulids_recursive(
                    value, replacement_map, skip_keys, own_key, own_mention, False
                )
            elif key not in skip_keys and _is_ulid_field(key, value):
                own = (at_record and key == own_key) or key in own_mention
                _fix_one_id(data, key, value, replacement_map, own)
    elif isinstance(data, list):
        # dicts directly in a top-level list are top-level records
        return [
            _fix_ulids_recursive(
                item, replacement_map, skip_keys, own_key, own_mention, at_record
            )
            for item in data
        ]

    return data


def enable_custom_validators():
    """Enable custom validators."""
    global _custom_validators_enabled
    _custom_validators_enabled = True


def disable_custom_validators():
    """Disable custom validators."""
    global _custom_validators_enabled
    _custom_validators_enabled = False


def _parse_data_if_string(data: Any, context: str) -> Optional[Dict[str, Any]]:
    """Parse data if it's a string, return None on failure."""
    if isinstance(data, str):
        parsed = parse_json_safe(data)
        if parsed is None:
            logger.error(f"{context}: Failed to parse JSON string")
        return parsed
    return data


def _run_custom_validators(data: Dict[str, Any], context: str) -> bool:
    """Run custom validators if enabled. Returns True if valid."""
    if not _custom_validators_enabled:
        return True

    try:
        from src.utils.custom_validators import validate_data_with_custom_validators

        results = validate_data_with_custom_validators(data)

        # Log errors
        if results["errors"]:
            for error in results["errors"]:
                logger.error(
                    "%sCustom validation error: %s",
                    context + ": " if context else "",
                    error,
                )
            return False

        # Log warnings
        if results["warnings"]:
            for warning in results["warnings"]:
                logger.warning(
                    "%sCustom validation warning: %s",
                    context + ": " if context else "",
                    warning,
                )

        return True
    except ImportError:
        return True  # Custom validators not available


def _validate_instance(data: Any, schema: Dict[str, Any]) -> None:
    """``jsonschema.validate`` through the cached validator: raises the same (best-match) error."""
    from src.schemas.schema_contract import get_validator

    error = best_match(get_validator(schema).iter_errors(data))
    if error is not None:
        raise error


def _validate_against_schema(
    data: Dict[str, Any], schema: Dict[str, Any], context: str
) -> bool:
    """Validate data against JSON schema."""
    try:
        _validate_instance(data, schema)
        return True
    except ValidationError as e:
        path = (
            " -> ".join(str(p) for p in e.absolute_path) if e.absolute_path else "root"
        )
        prefix = f"{context}: " if context else ""
        logger.error("%sValidation failed at %s: %s", prefix, path, e.message)
        return False


def validate_json(data: Any, schema: Dict[str, Any], context: str = "") -> bool:
    """
    Validate JSON data against schema.

    Args:
        data: JSON data to validate (can be dict or string)
        schema: JSON schema for validation
        context: Optional context string for error messages (e.g., filename)

    Returns:
        True if valid, False otherwise
    """
    # Parse if string input
    data = _parse_data_if_string(data, context)
    if data is None:
        return False

    # Validate what was given: an invalid id is a validation FAILURE, not silently rewritten
    # Run custom validators
    if not _run_custom_validators(data, context):
        return False

    # Run pre-validation hooks
    _run_hooks(_pre_validation_hooks, data)

    # Validate against schema
    is_valid = _validate_against_schema(data, schema, context)

    # Run post-validation hooks
    _run_hooks(_post_validation_hooks, data, is_valid)

    return is_valid


def validate_directory(
    directory: Path, schema: Dict[str, Any], pattern: str = "*.json"
) -> Dict[str, Any]:
    """
    Validate all JSON files in a directory.

    Args:
        directory: Directory to scan
        schema: JSON schema for validation
        pattern: Glob pattern for files (default: *.json)

    Returns:
        Dictionary with validation results
    """
    results: Dict[str, Any] = {
        "total": 0,
        "valid": 0,
        "invalid": 0,
        "errors": [],
        "custom_validation": {
            "enabled": _custom_validators_enabled,
            "errors": 0,
            "warnings": 0,
        },
    }

    for filepath in directory.glob(pattern):
        if not filepath.is_file():
            continue

        results["total"] += 1
        try:
            data = json.loads(filepath.read_text(encoding="utf-8"))
            _validate_instance(data, schema)
            results["valid"] += 1
        except (json.JSONDecodeError, ValidationError) as e:
            results["invalid"] += 1
            results["errors"].append({"file": str(filepath.name), "error": str(e)})

    return results


def register_pre_validation_hook(hook: Callable[[Dict[str, Any]], None]) -> None:
    """Register a pre-validation hook."""
    _pre_validation_hooks.append(hook)


def register_post_validation_hook(hook: Callable[[Dict[str, Any], bool], None]) -> None:
    """Register a post-validation hook."""
    _post_validation_hooks.append(hook)


def _run_hooks(hooks: list[Callable], *args) -> None:
    """Run all registered hooks."""
    for hook in hooks:
        try:
            hook(*args)
        except Exception as e:  # pylint: disable=broad-except
            logger.warning("Hook failed: %s", e)

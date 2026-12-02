#!/usr/bin/env python3
"""
Extract people groups (military units, countries, alliances, organizations) from events.

Similar to people extraction, creates individual files per group in output/people_groups/
with central index for lookups.
"""

import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from ulid import new as new_ulid

from src.grok_client import for_chapter_book
from src.grok_client import GrokClient, current_book
from src.json_schemas import PEOPLE_GROUP_ITEM_SCHEMA
from src.utils.json_validator import _fix_invalid_ulids
from src.utils.observe import observe_error, observe_warn
from src.utils.yield_observer import count_nonempty_fulltext, observe_yield
from src.utils.text_utils import normalize_name

logger = logging.getLogger(__name__)

# This module is written for schema 2.24 (GroupID always present; member_countries/members
# fields; metadata stamped). Records read from disk at an older version are upgraded only via
# a registered case-by-case upgrader (src/schemas/schema_contract), else flagged — never
# silently assumed. See the schema-contract directive.
# Schema version this module targets — derived from the central per-entity map.
from src.schemas import entity_version as _entity_version

SCHEMA_TARGET = _entity_version("people_groups")


@lru_cache(maxsize=5000)
def _normalize_name(name: str) -> str:
    """Normalize group name for index lookup (deprecated - use text_utils.normalize_name)."""
    return normalize_name(name)


def _name_to_filename(name: str, group_id: str) -> str:
    """Convert group name to a safe filename ending in the ULID's random part (task 1.8: the
    timestamp head made two same-second groups share a file). The name part is capped in bytes
    (a long non-Latin name raised ENAMETOOLONG)."""
    from src.extraction.batch_parallel import entity_id_suffix

    safe_name = "".join(c if c.isalnum() or c in " -_" else "_" for c in name)
    safe_name = safe_name.replace(" ", "_")
    while len(safe_name.encode("utf-8")) > 150:
        safe_name = safe_name[:-1]
    return f"{safe_name or 'group'}_{entity_id_suffix(group_id)}.json"


def _update_index(index_file: Path, name: str, filename: str):
    """Update index.json with name -> filename mapping."""
    index = {}
    if index_file.exists():
        with open(index_file, "r", encoding="utf-8") as f:
            index = json.load(f)

    normalized = _normalize_name(name)
    index[normalized] = filename

    with open(index_file, "w", encoding="utf-8") as f:
        json.dump(index, f, indent=2, ensure_ascii=False)


def _merge_list_by_id(existing: list, new_items: list, id_key: str) -> list:
    """Merge lists, deduplicating by ID key."""
    existing_ids = {item.get(id_key) for item in existing if item.get(id_key)}
    for item in new_items:
        if item.get(id_key) and item[id_key] not in existing_ids:
            existing.append(item)
    return existing


def _merge_string_sets(existing: list, new_items: list) -> list:
    """Merge string lists as sorted sets."""
    return sorted(set(existing) | set(new_items))


def _merge_group(existing: Dict, new_group: Dict) -> Dict:
    """Merge new group data into existing group."""
    merged = existing.copy()

    # Merge event mentions
    merged["event_mentions"] = _merge_list_by_id(
        merged.get("event_mentions", []),
        new_group.get("event_mentions", []),
        "MentionID",
    )

    # Update description if new one is longer
    if len(new_group.get("description", "")) > len(existing.get("description", "")):
        merged["description"] = new_group["description"]

    # Merge member countries and sub-organizations
    if "member_countries" in new_group:
        merged["member_countries"] = _merge_string_sets(
            merged.get("member_countries", []), new_group["member_countries"]
        )

    if "sub_organizations" in new_group:
        merged["sub_organizations"] = _merge_string_sets(
            merged.get("sub_organizations", []), new_group["sub_organizations"]
        )

    # Merge members (people)
    if "members" in new_group:
        merged["members"] = _merge_list_by_id(
            merged.get("members", []), new_group["members"], "PersonID"
        )

    # PROMOTION: a provisional group (bootstrapped from a person's units_served) that is now
    # confirmed by a REAL narrative extraction is no longer ambiguous — clear the provisional
    # markers so it reads as a normally-extracted group. (The incoming extraction is "real" when
    # it does NOT carry the provisional ambiguity reason.)
    existing_reason = existing.get("enrichment_ambiguity_reason") or ""
    incoming_reason = new_group.get("enrichment_ambiguity_reason") or ""
    if "provisional" in existing_reason and "provisional" not in incoming_reason:
        merged["enrichment_status"] = new_group.get("enrichment_status")
        merged["enrichment_ambiguity_reason"] = new_group.get(
            "enrichment_ambiguity_reason"
        )

    return merged


def _is_already_processed(groups_dir: Path, event_file: Path) -> bool:
    """Check if event file was already processed."""
    processed_registry = groups_dir / ".processed_events.json"
    if not processed_registry.exists():
        return False
    with open(processed_registry, "r", encoding="utf-8") as f:
        processed = json.load(f)
    return str(event_file.resolve()) in processed


def _mark_as_processed(
    groups_dir: Path, event_file: Path, groups_count: int, extracted_date: str
):
    """Mark event file as processed."""
    processed_registry = groups_dir / ".processed_events.json"
    processed = {}
    if processed_registry.exists():
        with open(processed_registry, "r", encoding="utf-8") as f:
            processed = json.load(f)
    processed[str(event_file.resolve())] = {
        "processed_at": extracted_date,
        "groups_extracted": groups_count,
    }
    with open(processed_registry, "w", encoding="utf-8") as f:
        json.dump(processed, f, indent=2)


def _build_extraction_prompt(event_data: dict) -> str:
    """Build prompt for people groups extraction from YAML template."""
    from src.utils.prompt_loader import render_prompt

    # Canonical serialization (sort_keys=True) so the cached-prompt key is stable across
    # collect/retrieve passes regardless of dict ordering (see equipment.py / #399/#401).
    text = json.dumps(event_data, indent=2, sort_keys=True)
    return render_prompt("people_groups", text=text)


def _decode_groups_text(response: str) -> Any:
    """Raw response text -> JSON (a ```json fence stripped). Raises JSONDecodeError."""
    response_clean = response.strip()
    if response_clean.startswith("```"):
        match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", response_clean, re.DOTALL)
        if match:
            response_clean = match.group(1)
    return json.loads(response_clean)


def _parse_groups_response(response: Any) -> list:
    """The groups list, from the parsed answer (or raw response text)."""
    data = _decode_groups_text(response) if isinstance(response, str) else response
    # Accept BOTH shapes the LLM may return: a {wrapper: [...]} dict (key variants) OR a bare list.
    # Requiring the exact 'People_Groups' key silently returned [] for a whole chapter when the model
    # used a variant key or a bare list (PATTERN 4 silent-drop).
    if isinstance(data, list):
        groups = data
        shape = "bare_list"
    elif isinstance(data, dict):
        shape = "wrapper"
        for k in (
            "People_Groups",
            "people_groups",
            "groups",
            "Groups",
            "units",
            "Units",
        ):
            if isinstance(data.get(k), list):
                groups, shape = data[k], f"wrapper:{k}"
                break
        else:
            groups = []
    else:
        groups, shape = [], "unknown"
    if not groups:
        logger.info(
            "OBSERV people_groups.parse shape=%s groups=0 (keys=%s)",
            shape,
            list(data.keys()) if isinstance(data, dict) else type(data).__name__,
        )
    return groups


def _validate_group_items(items: list) -> list:
    """Validate group items against schema, dropping invalid ones."""
    from jsonschema import validate, ValidationError

    valid = []
    for item in items:
        try:
            validate(instance=item, schema=PEOPLE_GROUP_ITEM_SCHEMA)
            valid.append(item)
        except ValidationError as e:
            logger.warning("Dropping invalid group item: %s", e.message)
    return valid


def _coerce_group_schema_keys(group: dict) -> None:
    """Strip top-level keys the groups schema does NOT permit, so one stray LLM field no longer
    triggers additionalProperties:False and SILENTLY drops the WHOLE group (the Force U/O/B loss:
    the model emitted a compositional/extra field, the whole record was rejected, no OBSERV). We
    keep the valid record and emit a LOUD canonical OBSERV per stripped key (anti-swallow: a loss
    we can't avoid must be observable). In place. Fail-safe: never raises into extraction.
    """
    try:
        from src.schemas import strip_unmodeled_keys
        from src.schemas.groups_output import GROUPS_OUTPUT_SCHEMA

        def _obs(field: str) -> None:
            observe_warn(
                "people_groups",
                "extra_field_stripped",
                group=str(group.get("group_name", "?"))[:60],
                field=str(field)[:40],
                note="unmodeled top-level field removed so the record persists "
                "(additionalProperties) — widen the schema if this field is wanted",
            )

        strip_unmodeled_keys(group, GROUPS_OUTPUT_SCHEMA, _obs)
    except Exception as e:  # noqa: BLE001 - normalization must never break extraction
        logger.debug("group schema-key coercion skipped: %s", e)


def _merge_existing_group(group_file: Path, group: dict, group_name: str) -> None:
    """Merge `group` into an existing group file under its own lock (add-to-it)."""
    from src.utils.file_lock import locked_json
    from src.schemas import inject_metadata
    from src.schemas.schema_contract import read_for_update

    with locked_json(group_file) as (existing_group, save):
        # Older records merge best-effort (upgrade case-by-case if registered); a FUTURE-schema
        # record is skipped gracefully (code not built for it), never silently merged.
        existing_group, skip = read_for_update(
            existing_group, SCHEMA_TARGET, logger, group_name
        )
        if not skip:
            merged = _merge_group(existing_group, group)
            inject_metadata(merged)
            save(merged)
    logger.info("    Updated: %s", group_name)


def _create_new_group(
    groups_dir: Path, group: dict, group_id: str, group_name: str
) -> Optional[str]:
    """Create a new group file. Returns the filename on success, None if write-blocked."""
    from src.utils.file_lock import write_json_with_lock
    from src.schemas import inject_metadata

    filename = _name_to_filename(group_name, group_id)
    inject_metadata(group)
    if write_json_with_lock(groups_dir / filename, group):
        logger.info("    Created: %s", group_name)
        return filename
    # Write blocked (schema guard): do NOT index a file that was never written. LOUD canonical
    # OBSERV — a residual schema-guard block AFTER key-coercion is real group data loss.
    observe_warn(
        "people_groups",
        "create_blocked",
        group=str(group_name)[:60],
        reason="schema_guard_rejected_after_key_coercion",
    )
    logger.warning("    Create blocked (schema guard rejected): %s", group_name)
    return None


def _save_group(
    groups_dir: Path, index_file: Path, group: dict, book: str, author: str, series: str
) -> Optional[Path]:
    """Save or merge a group file — conflict-safe WITHOUT a queue.

    The find-vs-create decision is serialised on the shared group ``index_file`` under
    the cross-process ``locked_json`` lock: the authoritative index is re-read INSIDE
    the lock (so a concurrent/other-phase writer's just-created group is seen) and a
    new group is registered in the index under the same lock before release. Two
    overlapping writers therefore converge to ONE group file (merge-into) instead of
    each minting a duplicate. The nested per-group-file lock in the merge path is on a
    DIFFERENT file (the group record, not the index), so there is no deadlock."""
    group_name = group.get("group_name", "Unknown")
    # Strip unmodeled top-level keys BEFORE any write so additionalProperties:False cannot silently
    # drop the whole record (Force U/O/B loss); each strip is a loud OBSERV.
    _coerce_group_schema_keys(group)
    # HIGH#7a: GroupID is a NEW entity id — MINT it server-side, never trust the LLM's value.
    llm_group_id = group.get("GroupID")
    group_id = str(new_ulid())
    group["GroupID"] = group_id
    if llm_group_id and llm_group_id != group_id:
        logger.info(
            "OBSERV id.minted entity=people_group field=GroupID replaced_llm_value=1"
        )

    # Add book metadata to event mentions
    for mention in group.get("event_mentions", []):
        mention["book"] = book
        mention["author"] = author
        mention["series"] = series

    from src.utils.file_lock import locked_json

    normalized = _normalize_name(group_name)
    with locked_json(index_file) as (index, save_index):
        existing_filename = index.get(normalized)
        if existing_filename and (groups_dir / existing_filename).exists():
            _merge_existing_group(groups_dir / existing_filename, group, group_name)
            return groups_dir / existing_filename
        filename = _create_new_group(groups_dir, group, group_id, group_name)
        if not filename:
            return None
        index[normalized] = filename
        save_index(index)
        return groups_dir / filename


def _observe_groups_yield(event_data: dict, produced: int) -> None:
    """Emit the expected-yield baseline for groups (fail-safe): distinguishes a starved event
    (sub-events had no resolved fulltext) from a genuinely group-free section."""
    try:
        event_obj = event_data.get("Event", {}) if isinstance(event_data, dict) else {}
        sub_events = event_obj.get("Sub-events", []) or []
        event_id = event_obj.get("EventID", "") or "?"
        observe_yield(
            "groups",
            event_id,
            len(sub_events),
            count_nonempty_fulltext(event_data),
            produced,
        )
    except Exception as e:  # noqa: BLE001 - observability must never break extraction
        logger.debug("groups yield observe skipped: %s", e)


def _load_book_metadata_for_groups(event_file: Path) -> tuple[str, str, str]:
    """Load (book, author, series) from the ``-parsed.json`` sibling of ``event_file``.

    Delegates to the shared entity-common loader (same safe isinstance-dict guard as every other
    entity extractor). Returns empty strings when the sibling is absent/empty (caller fails loud).
    """
    from src.extraction._entity_common import load_book_metadata, parsed_sibling

    return load_book_metadata(parsed_sibling(event_file))


def _groups_ids(event_data: Any, event_file: Path) -> Dict[str, Any]:
    """The ``event_id`` / ``book`` / ``file`` fields a groups alert carries so it names what to
    re-run (never raises)."""
    event = event_data.get("Event") if isinstance(event_data, dict) else None
    event_id = event.get("EventID", "") if isinstance(event, dict) else ""
    return {
        "event_id": event_id,
        "book": current_book.get() or "",
        "file": getattr(event_file, "name", str(event_file)),
    }


def _call_groups_grok(prompt, event_file, event_data, grok_client):
    """Call Grok for group extraction; return the parsed answer, or None on a handled drop
    (truncation / empty) after emitting the canonical point-of-loss OBSERV + yield observer.
    extract_json, not chat_completion: the answer is verified as THIS request's
    (src/utils/request_identity). An unparsable answer raises GrokAPIError (the caller's
    parse-error path); another request's answer raises GrokIdentityError.
    """
    from src.grok_client import GrokTruncationError

    try:
        response = grok_client.extract_json(
            prompt, temperature=0.3, cache_type="people_groups"
        )
    except Exception as e:
        if isinstance(e, GrokTruncationError):
            logger.error(
                "  People groups response truncated for %s — event too large",
                event_file.name,
            )
            # #16 PATTERN-8: truncation bypassed the yield observer -> loud canonical OBSERV + run
            # the yield observer (produced=0) so the whole-event drop is visible, not silent.
            observe_error(
                "groups",
                "truncation_error",
                note="the event was too large for one answer and its groups were NOT extracted; "
                "re-run Phase 2 people_groups for the book after splitting the event (smaller "
                "windows)",
                produced=0,
                reason="GrokTruncationError",
                **_groups_ids(event_data, event_file),
            )
            _observe_groups_yield(event_data, 0)
            return None
        raise

    if response is None or response == "":
        logger.error("  Failed to get response from Grok API")
        # Empty response is also a point-of-loss drop that bypassed the yield observer.
        observe_error(
            "groups",
            "empty_response",
            note="Grok returned nothing for this event and its groups were NOT extracted; "
            "re-run Phase 2 people_groups for the book",
            produced=0,
            reason="empty_response",
            **_groups_ids(event_data, event_file),
        )
        _observe_groups_yield(event_data, 0)
        return None
    return response


@for_chapter_book
def extract_people_groups(
    event_file: Path, grok_client: GrokClient, output_dir: Path
) -> Optional[Path]:
    """Extract people groups from event file."""
    groups_dir = output_dir / "people_groups"
    groups_dir.mkdir(parents=True, exist_ok=True)

    if _is_already_processed(groups_dir, event_file):
        from src.utils.config import should_reprocess

        if not should_reprocess("people_groups"):
            logger.info(
                "Event already processed for people groups extraction: %s",
                event_file.name,
            )
            return groups_dir

    with open(event_file, "r", encoding="utf-8") as f:
        event_data = json.load(f)

    # Provenance metadata lives in the -parsed.json sibling, NOT the event file (whose schema is
    # {Chapter, Event}). Load it the same way people/places/dates do and FAIL LOUD on missing —
    # the previous event_data.get("book", "Unknown") silently stamped every group with "Unknown"
    # (mandatory-provenance corruption), diverging from the batch path which threads real metadata.
    book, author, series = _load_book_metadata_for_groups(event_file)
    from src.extraction._entity_common import require_book_provenance

    require_book_provenance(
        book, author, "people_groups", f"{event_file.name} (-parsed.json sibling)"
    )

    logger.info("  Extracting people groups from %s...", event_file.name)
    prompt = _build_extraction_prompt(event_data)
    from src.grok_client import GrokAPIError, GrokIdentityError

    try:
        response = _call_groups_grok(prompt, event_file, event_data, grok_client)
        if response is None:
            return None
        groups = _parse_groups_response(response)
    except (json.JSONDecodeError, GrokAPIError) as e:
        if isinstance(e, GrokIdentityError):
            raise  # an answer to another request: never a "no groups"
        logger.warning("  No valid JSON in response (likely no groups in this section)")
        # #8 PATTERN-8: the JSONDecodeError path returned groups_dir BEFORE the yield observer ran,
        # so a parse-failure was indistinguishable from a legitimate zero. Emit a canonical
        # point-of-loss OBSERV and run the yield observer (produced=0) AHEAD of the early return.
        observe_error(
            "groups",
            "parse_error",
            note="Grok's answer could not be parsed and this event's groups were NOT extracted; "
            "re-run Phase 2 people_groups for the book",
            produced=0,
            reason=type(e).__name__,
            **_groups_ids(event_data, event_file),
        )
        _observe_groups_yield(event_data, 0)
        return groups_dir

    if not groups:
        logger.info("  No people groups found")
        _observe_groups_yield(event_data, 0)
        return groups_dir

    groups = _fix_invalid_ulids(groups)
    groups = _validate_group_items(groups)

    index_file = groups_dir / "index.json"
    for group in groups:
        # Phase-2 Wikipedia enrichment (text + images). Phase 2 owns ALL
        # Grokipedia/Wikipedia enrichment; this augments in place before the native
        # save. Fail-safe: enrichment must never block extraction.
        try:
            from src.enrichment.groups_wikipedia import enrich_group_from_wikipedia

            enrich_group_from_wikipedia(group)
        except Exception as e:  # noqa: BLE001 - enrichment is best-effort
            logger.warning(
                "  Wikipedia enrichment failed for group %s: %s",
                group.get("group_name", "Unknown"),
                e,
            )
        _save_group(groups_dir, index_file, group, book, author, series)

    _mark_as_processed(
        groups_dir, event_file, len(groups), event_data.get("extracted_date", "")
    )
    _observe_groups_yield(event_data, len(groups))
    return groups_dir

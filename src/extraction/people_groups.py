#!/usr/bin/env python3
"""
Extract people groups (military units, countries, alliances, organizations) from events.

Similar to people extraction, creates individual files per group in output/people_groups/
with central index for lookups.

Production extracts groups through ``batch_parallel`` (``extract_people_groups_batch_async``), which
runs the review rules of ``group_triage`` (place / title / operation / chart fragment / commander
force / parent) before it writes; this one-event path only closes line-break hyphens in the names.
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Optional

from src.extraction._entity_common import (
    load_book_metadata,
    event_registry_key,
    is_event_processed,
    load_processed_registry,
    parsed_sibling,
    save_processed_registry,
)
from src.grok_client import GrokClient, current_book, for_chapter_book
from src.json_schemas import PEOPLE_GROUP_ITEM_SCHEMA
from src.utils.entity_records import merge_mentions
from src.utils.ids import new_ulid
from src.utils.json_validator import fix_invalid_ulids
from src.utils.observe import (
    observe,
    observe_error,
    observe_info,
    observe_warn,
    observe_warn_counted,
)
from src.utils.text_utils import require_name_key
from src.utils.yield_observer import observe_extraction

logger = logging.getLogger(__name__)

# This module is written for schema 2.24 (GroupID always present; member_countries/members
# fields; metadata stamped). Records read from disk at an older version are upgraded only via
# a registered case-by-case upgrader (src/schemas/schema_contract), else flagged — never
# silently assumed. See the schema-contract directive.
# Schema version this module targets — derived from the central per-entity map.
from src.schemas import entity_version as _entity_version

SCHEMA_TARGET = _entity_version("people_groups")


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


def _merge_list_by_id(existing: list, new_items: list, id_key: str) -> list:
    """Merge lists, deduplicating by ID key."""
    existing_ids = {item.get(id_key) for item in existing if item.get(id_key)}
    for item in new_items:
        if not item.get(id_key):
            observe_warn_counted(
                "groups",
                "merge_item_without_id",
                key=(id_key,),
                note=f"a merged item had no {id_key} and was dropped; the extraction minted no id "
                "for it, so check the answer's shape and re-run Phase 2 people_groups",
                id_key=id_key,
            )
            continue
        if item[id_key] not in existing_ids:
            existing.append(item)
            existing_ids.add(item[id_key])
    return existing


def _merge_string_sets(existing: list, new_items: list) -> list:
    """Merge string lists as sorted sets."""
    return sorted(set(existing) | set(new_items))


def _fill_scalars(merged: Dict, new_group: Dict) -> None:
    """Fill the single-value fields ``merged`` lacks from ``new_group``."""
    for field in ("nationality", "group_type", "parent_organization"):
        if new_group.get(field) and not merged.get(field):
            merged[field] = new_group[field]


def _merge_string_fields(merged: Dict, new_group: Dict) -> None:
    """Union the string-list fields of ``new_group`` into ``merged``."""
    for field in (
        "member_countries",
        "sub_organizations",
        "aliases",
        "constituent_units",
    ):
        if new_group.get(field):
            merged[field] = _merge_string_sets(
                merged.get(field) or [], new_group[field]
            )


def _merge_group(existing: Dict, new_group: Dict) -> Dict:
    """Merge new group data into existing group."""
    merged = existing.copy()

    # Merge event mentions by what they say (a mention has no id of its own).
    merged["event_mentions"] = list(merged.get("event_mentions") or [])
    merge_mentions(merged["event_mentions"], new_group.get("event_mentions"))

    # Update description if new one is longer
    if len(new_group.get("description", "")) > len(existing.get("description", "")):
        merged["description"] = new_group["description"]

    # Merge members (people)
    if new_group.get("members"):
        merged["members"] = _merge_list_by_id(
            merged.get("members", []), new_group["members"], "PersonID"
        )

    _merge_string_fields(merged, new_group)
    _fill_scalars(merged, new_group)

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
    processed = load_processed_registry(groups_dir, "people_groups")
    # Legacy: the absolute-path key of the old scheme names this exact file, so it is trusted.
    return (
        is_event_processed(processed, event_file, per_book=False)
        or str(event_file.resolve()) in processed
    )


def _mark_as_processed(
    groups_dir: Path, event_file: Path, groups_count: int, extracted_date: str
):
    """Mark event file as processed."""
    save_processed_registry(
        groups_dir,
        "people_groups",
        {
            event_registry_key(event_file): {
                "processed_at": extracted_date,
                "groups_extracted": groups_count,
            }
        },
    )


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
        observe_info(
            "people_groups",
            "parse",
            shape=shape,
            groups=0,
            keys=list(data.keys()) if isinstance(data, dict) else type(data).__name__,
        )
    return groups


def _validate_group_items(items: list) -> list:
    """Validate group items against schema, dropping invalid ones."""
    from jsonschema.exceptions import best_match

    from src.json_schemas import null_invalid_echoed_ids
    from src.schemas.schema_contract import get_validator

    validator = get_validator(PEOPLE_GROUP_ITEM_SCHEMA)
    valid = []
    for item in items:
        null_invalid_echoed_ids(
            item, "groups"
        )  # a bad echoed id is cleared, not the item
        e = best_match(validator.iter_errors(item))
        if e is None:
            valid.append(item)
        else:
            observe_warn_counted(
                "groups",
                "invalid_item_dropped",
                key=("/".join(str(p) for p in e.absolute_path) or e.validator,),
                note="a group item failed the schema and was NOT saved; check the answer for "
                "that field and re-run Phase 2 people_groups for the book if groups are missing",
                group=str(
                    item.get("group_name", "?") if isinstance(item, dict) else "?"
                )[:60],
                reason=str(e.message)[:120],
                book=current_book.get() or "",
            )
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
        observe_warn_counted(
            "groups",
            "key_coercion_failed",
            key=(type(e).__name__,),
            note="stray keys could not be stripped, so the schema guard may refuse this group; "
            "fix the cause and re-run Phase 2 people_groups for the book",
            group=str(group.get("group_name", "?"))[:60],
            err=type(e).__name__,
        )


def _merge_existing_group(group_file: Path, group: dict, group_name: str) -> bool:
    """Merge `group` into an existing group file under its own lock (add-to-it). True when saved;
    False when the record was skipped (future schema) or the guard refused the save (alerted by
    ``locked_json``): the caller must not count it as updated."""
    from src.schemas import inject_metadata
    from src.schemas.schema_contract import read_for_update
    from src.utils.file_lock import locked_json

    with locked_json(group_file) as (existing_group, save):
        # Older records merge best-effort (upgrade case-by-case if registered); a FUTURE-schema
        # record is skipped gracefully (code not built for it), never silently merged.
        existing_group, skip = read_for_update(
            existing_group, SCHEMA_TARGET, logger, group_name
        )
        if skip:
            return False
        merged = _merge_group(existing_group, group)
        inject_metadata(merged)
        saved = bool(save(merged))
    if saved:
        from src.utils.find_queue import clean_for_log

        logger.info("    Updated: %s", clean_for_log(group_name, 80))
    return saved


def _create_new_group(
    groups_dir: Path, group: dict, group_id: str, group_name: str
) -> Optional[str]:
    """Create a new group file. Returns the filename on success, None if write-blocked."""
    from src.schemas import inject_metadata
    from src.utils.file_lock import write_json_with_lock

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


def _close_name_hyphens(group: dict) -> None:
    """A line-break hyphen from a chart is closed up in the names, so the index key and the file
    name carry the real word (group_names; the batch path does it in group_triage.vet_group).
    """
    from src.extraction.group_names import rejoin_linebreak_hyphens

    for key in ("group_name", "name", "common_name"):
        if isinstance(group.get(key), str):
            group[key] = rejoin_linebreak_hyphens(group[key])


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
    _close_name_hyphens(group)
    group_name = group.get("group_name", "Unknown")
    # Strip unmodeled top-level keys BEFORE any write so additionalProperties:False cannot silently
    # drop the whole record (Force U/O/B loss); each strip is a loud OBSERV.
    _coerce_group_schema_keys(group)
    # HIGH#7a: GroupID is a NEW entity id — MINT it server-side, never trust the LLM's value.
    llm_group_id = group.get("GroupID")
    group_id = new_ulid()
    group["GroupID"] = group_id
    if llm_group_id and llm_group_id != group_id:
        observe(
            "id",
            "minted",
            status="ok",
            entity="people_group",
            field="GroupID",
            replaced_llm_value="1",
        )

    # Add book metadata to event mentions
    for mention in group.get("event_mentions", []):
        mention["book"] = book
        mention["author"] = author
        mention["series"] = series

    from src.utils.file_lock import locked_json

    normalized = require_name_key(str(group_name), "people_groups", "group")
    if (
        not normalized
    ):  # alerted; "" would collide every unkeyable group onto one record
        return None
    with locked_json(index_file) as (index, save_index):
        existing_filename = index.get(normalized)
        if existing_filename and (groups_dir / existing_filename).exists():
            if not _merge_existing_group(
                groups_dir / existing_filename, group, group_name
            ):
                return None
            return groups_dir / existing_filename
        filename = _create_new_group(groups_dir, group, group_id, group_name)
        if not filename:
            return None
        index[normalized] = filename
        if not save_index(
            index
        ):  # refused (alerted by locked_json): never report it indexed
            return None
        return groups_dir / filename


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


def _alert_groups_unsaved(
    unsaved: int, groups: list, event_data: Any, event_file: Path
) -> None:
    """Groups were not saved: the event is NOT marked processed (the Grok answer is cached, so the
    next run extracts it again without paying twice)."""
    observe_error(
        "groups",
        "save_failed",
        note=f"{unsaved} of {len(groups)} groups were NOT saved (schema guard refusal, see the "
        "update_refused/BLOCKED lines above), so this event is not marked processed; fix the "
        "cause and re-run Phase 2 people_groups for the book",
        unsaved=unsaved,
        **_groups_ids(event_data, event_file),
    )
    observe_extraction("people_groups", event_data, len(groups) - unsaved)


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
            observe_extraction("people_groups", event_data, 0)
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
        observe_extraction("people_groups", event_data, 0)
        return None
    return response


def _enrich_and_save_groups(
    groups: list,
    groups_dir: Path,
    book: str,
    author: str,
    series: str,
    grok_client: Any = None,
) -> int:
    """Enrich (Wikipedia, best-effort) and save each group; returns how many were NOT saved.
    ``grok_client`` (the pipeline's) checks each lead image by vision; None: kept, flagged.
    """
    index_file = groups_dir / "index.json"
    unsaved = 0
    for group in groups:
        # Phase-2 Wikipedia enrichment (text + images). Phase 2 owns ALL
        # Grokipedia/Wikipedia enrichment; this augments in place before the native
        # save. Fail-safe: enrichment must never block extraction.
        try:
            from src.enrichment.groups_wikipedia import enrich_group_from_wikipedia

            enrich_group_from_wikipedia(group, grok_client)
        except Exception as e:  # noqa: BLE001 - enrichment is best-effort
            observe_warn_counted(
                "groups",
                "enrich_failed",
                key=(type(e).__name__,),
                note="a group's Wikipedia enrichment failed, so it is saved without it; if err "
                "repeats, fix its cause and re-run enrichment",
                group=str(group.get("group_name", "Unknown"))[:60],
                err=type(e).__name__,
            )
        if _save_group(groups_dir, index_file, group, book, author, series) is None:
            unsaved += 1

    return unsaved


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
    book, author, series = load_book_metadata(parsed_sibling(event_file))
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
        observe_extraction("people_groups", event_data, 0)
        return groups_dir

    if not groups:
        logger.info("  No people groups found")
        observe_extraction("people_groups", event_data, 0)
        return groups_dir

    groups = fix_invalid_ulids(groups, "GroupID")
    groups = _validate_group_items(groups)

    unsaved = _enrich_and_save_groups(
        groups, groups_dir, book, author, series, grok_client
    )
    if unsaved:
        _alert_groups_unsaved(unsaved, groups, event_data, event_file)
        return groups_dir  # deferred, not dropped: not marked processed, so re-run next time
    _mark_as_processed(
        groups_dir, event_file, len(groups), event_data.get("extracted_date", "")
    )
    observe_extraction("people_groups", event_data, len(groups))
    return groups_dir

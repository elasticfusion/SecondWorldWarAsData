"""
Casualty extraction module.

Extracts casualty information from events including wounded, killed,
generic casualties, and prisoners of war.
"""

import json
import logging
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.ingestion.book_slug import chapter_file_book
from src.grok_client import (
    BatchModeCollecting,
    GrokClient,
    GrokIdentityError,
    GrokNoJsonError,
    GrokTruncationError,
    for_chapter_book,
)
from src.dedup.unit_key import NicknameTableError
from src.json_schemas import CASUALTY_ITEM_SCHEMA
from src.utils.entity_records import is_record_file
from src.extraction import casualty_provenance as prov
from src.utils.drop_report import CODE, MODEL_OUTPUT
from src.utils import request_identity
from src.utils.ids import new_ulid
from src.utils.text_controls import scrub
from src.utils.json_validator import fix_invalid_ulids
from src.utils.observe import (
    error_site,
    observe,
    observe_error,
    observe_info,
    observe_warn,
    observe_warn_counted,
)

logger = logging.getLogger(__name__)

# people_groups index is the shared unit_key index: [(GroupID, name, UnitKey)].
GroupUnitKeyIndex = List[Tuple[str, str, Any]]


@for_chapter_book
def extract_casualties(
    event_file: Path,
    output_root: Path,
    grok_client: GrokClient,
) -> List[Dict[str, Any]]:
    """
    Extract casualties from event file.

    Args:
        event_file: Path to event JSON file
        output_root: Output directory root
        grok_client: Grok API client

    Returns:
        List of casualty dictionaries
    """
    # Load event data
    try:
        with open(event_file, encoding="utf-8") as f:
            event_data = json.load(f)
    except Exception as e:
        logger.error("Failed to load event file: %s", e)
        return []
    with prov.drop_ledger(_event_id_of(event_data)) as ledger:
        ledger.book = chapter_file_book(event_file)
        collecting = False
        try:
            return _extract_event(
                event_file, output_root, grok_client, event_data, ledger
            )
        except BatchModeCollecting:
            # a batch COLLECT pass only queues requests: evicting here would make the next round
            # re-queue (and pay for) the same cached bad chunk
            collecting = True
            raise
        finally:
            # a cached answer that produced a dropped item must not be re-served by the retry
            if not collecting:
                prov.evict_dropped_answers(grok_client, ledger)


def _event_id_of(event_data: Dict[str, Any]) -> Optional[str]:
    """The EventID of an event file (new ``{"Event": {...}}`` or old flat shape)."""
    event = event_data.get("Event") or event_data
    return event.get("EventID") if isinstance(event, dict) else None


def _event_parts(
    event_data: Dict[str, Any], book: Any, chapter: Any
) -> Tuple[Dict[str, Any], List[Any], str]:
    """(event, sub-events, EventID) of an event file in either format. Every casualty is linked to
    its event: without an EventID none can be (owner rule: every entity links to a sub-event), so
    the event is refused loudly (``ChunksDropped``: counted, then held), never extracted unlinked.
    """
    event = event_data["Event"] if "Event" in event_data else event_data
    event_id = event.get("EventID")
    if not isinstance(event_id, str) or not event_id:
        from src.utils.chunked_extract import ChunksDropped

        observe_error(
            "casualties",
            "event_without_id",
            book=book,
            chapter=chapter,
            note="the event file has no EventID, so its casualties cannot be linked: re-run Phase 2 "
            "event extraction for this chapter, then casualties (the event is retried a limited "
            "number of runs, then held for review)",
        )
        # ChunksDropped: phase2_extract counts the failed runs and holds the event at the limit
        # (item_attempts), instead of re-raising on every run forever
        raise ChunksDropped("casualties: event file has no EventID")
    return event, event.get("Sub-events", []), event_id


def _extract_event(
    event_file: Path,
    output_root: Path,
    grok_client: GrokClient,
    event_data: Dict[str, Any],
    ledger: "prov.DropLedger",
) -> List[Dict[str, Any]]:
    """Extract, build and save one event's casualties; raises when any item was dropped or not
    saved (the event is then not marked processed)."""

    # Build entity indexes
    from src.extraction.weather_central import _build_date_id_lookup
    from src.utils.entity_index import build_name_index

    dates_index = _build_date_id_lookup(output_root / "dates")
    from src.extraction.places import _build_place_name_index

    places_index, _ = _build_place_name_index(output_root / "places")
    people_index = build_name_index(output_root / "people", "PersonID", "name")
    from src.extraction.group_resolver import build_group_unitkey_index

    people_groups_index = build_group_unitkey_index(output_root / "people_groups")
    equipment_index = build_name_index(
        output_root / "equipment", "EquipmentID", "common_name"
    )
    event_year_by_id = _event_year_lookup(output_root / "dates")
    from src.extraction.logistics_resolver import build_logistics_index

    logistics_index = build_logistics_index(output_root / "logistics")

    casualties_dir = output_root / "casualties"
    casualties_dir.mkdir(parents=True, exist_ok=True)

    # Get book and chapter from event data
    book = event_data.get("Book") or _book_name_from_path(event_file)
    chapter = event_data.get("Chapter", "Unknown")

    event, sub_events, event_id = _event_parts(event_data, book, chapter)

    casualties = []

    # Batch extract from all sub-events with casualty mentions - or the chapter's paragraph windows
    batch_results = _ask_casualties(
        event_file,
        {"Event": event},
        sub_events,
        grok_client,
        (dates_index, places_index, people_index, people_groups_index),
    )

    # Process results for each sub-event
    # HIGH#7b: batch_results is keyed by the LLM-ECHOED Sub-eventID; reconcile to the KNOWN ids so a
    # mangled echoed key does not silently drop a sub-event's casualties.
    from src.utils.chunked_extract import raise_if_dropped
    from src.utils.deterministic_ids import reconcile_echoed_keys

    asked = batch_results
    batch_results = reconcile_echoed_keys(
        [se.get("Sub-eventID") for se in sub_events], batch_results, "casualties"
    )
    for sub_event in sub_events:
        sub_event_id = sub_event.get("Sub-eventID")
        casualties_data = batch_results.get(sub_event_id, [])

        for casualty_data in casualties_data:
            try:
                location = _quote_location(casualty_data, sub_event, sub_event_id)
                casualty = _build_casualty(
                    casualty_data,
                    event_id,
                    sub_event_id,
                    book,
                    chapter,
                    (location["paragraph_numbers"] or [None])[0],
                    dates_index,
                    places_index,
                    people_index,
                    people_groups_index,
                    equipment_index,
                    fallback_year=event_year_by_id.get(event_id),
                    logistics_index=logistics_index,
                    location=location,
                )
                casualties.append(casualty)
            except (BatchModeCollecting, NicknameTableError):
                # batch collection / a missing nickname table hold the step (retried); they are
                # never a dropped casualty. GrokModelUnavailable is a BaseException: not caught here.
                raise
            except Exception as e:
                _observe_build_failed(chapter, sub_event_id, casualty_data, e)

    # Save casualties: each statement once
    unsaved = _save_new(casualties, casualties_dir)

    # #7 PATTERN-8: casualties had NO yield rollup, so a {}-batch -> [] (a dropped/empty extraction)
    # was invisible. Emit a canonical produced-count rollup so the per-event yield is always a loud,
    # greppable line (status=ok here; the point-of-loss drops above fire status=error separately).
    _observe_casualties_rollup(event_id, len(sub_events), len(casualties))

    # the answered chunks are saved above; a dropped chunk raises so the caller does not mark the
    # event processed for casualties (the next run retries it)
    raise_if_dropped(asked, "casualties", event_file.name)
    _raise_if_unsaved(unsaved, event_file)
    _raise_if_items_dropped(ledger, event_file)
    return casualties


def _raise_if_unsaved(unsaved: int, event_file: Path) -> None:
    """A casualty that was not saved must not leave its event marked processed: raise (alerted),
    so the next run extracts the event again."""
    if not unsaved:
        return
    from src.utils.chunked_extract import ChunksDropped

    observe_error(
        "casualties",
        "save_failed",
        note=f"{unsaved} casualty record(s) of {event_file.name} were NOT saved (the schema "
        "guard refused them, see the update_refused/BLOCKED lines, or the write failed), so the "
        "event is not marked processed for casualties; fix the cause and re-run Phase 2",
        unsaved=unsaved,
        event_file=event_file.name,
    )
    raise ChunksDropped(
        f"{unsaved} casualty record(s) of {event_file.name} were not saved; "
        "the event is not marked processed for it"
    )


def _raise_if_items_dropped(ledger: "prov.DropLedger", event_file: Path) -> None:
    """A casualty item that was dropped (each reported by ``report_drop``) must not leave its event
    marked processed: raise ``ChunksDropped`` (alerted), so the next run extracts the event again.
    ``phase2_extract._on_chunks_dropped`` counts the failed runs and, at the limit, holds the
    event for review with one alert - a drop the model repeats deterministically cannot loop.
    """
    if not ledger.dropped:
        return
    from src.utils.chunked_extract import ChunksDropped

    reasons = ", ".join(f"{k}={v}" for k, v in sorted(ledger.by_reason.items()))
    observe_error(
        "casualties",
        "items_dropped_event",
        event_id=ledger.event_id or "?",
        event_file=event_file.name,
        dropped=ledger.dropped,
        reasons=reasons,
        note=f"{ledger.dropped} casualty item(s) of {event_file.name} were dropped ({reasons}); "
        "see the OBSERV drop.item lines (sub-event, quote, field, message) for each, fix the "
        "cause (prompt_contract: prompt/validator, model_output: model/prompt, code: the "
        "parser) and re-run Phase 2; the event is not marked processed and is retried a "
        "limited number of runs, then held for review",
    )
    raise ChunksDropped(
        f"{ledger.dropped} casualty item(s) of {event_file.name} were dropped ({reasons}); "
        "the event is not marked processed for it"
    )


def _quote_location(
    casualty_data: Dict[str, Any], sub_event: Dict[str, Any], sub_event_id: Any
) -> Dict[str, Any]:
    """Where the casualty's quote is: ``{"paragraph_numbers": [...], "quote_status": ...}``.

    A window's item carries it (stamped by ``windows.attribute_found``); otherwise the quote is
    located in the sub-event's own paragraphs (``quote_match.locate``). A quote found in none is
    ``unlocated`` (counted warning: likely made up) and cites no paragraph."""
    stamped = prov.take_location(casualty_data)
    if stamped is not None:
        location = stamped
    else:
        nums, status = prov.locate_quote(
            casualty_data.get("original_text"), sub_event.get("Sub-event_fulltext")
        )
        location = {"paragraph_numbers": nums, "quote_status": status}
    if location["quote_status"] == prov.UNLOCATED:
        why = "not_verbatim_in_window" if stamped else "not_in_sub_event_paragraphs"
        prov.warn_unlocated(sub_event_id, casualty_data, why)
    return location


def _ask_casualties(
    event_file: Path,
    real: Dict[str, Any],
    sub_events: List[Dict[str, Any]],
    grok_client: GrokClient,
    indexes: tuple,
) -> Dict[str, List[Dict[str, Any]]]:
    """{real Sub-eventID: casualty items} ({} when nothing could be asked - said where).

    Discovery in the chapter's paragraph windows of the parsed text (src/extraction/windows): one
    window per request, the raw text only, each item attributed to the REAL sub-event holding its
    quote. Without a parsed file: the sub-events, as before."""
    from src.extraction import windows

    dates_index, places_index, people_index, groups_index = indexes
    wev = windows.window_event_for(event_file, windows.window_size())
    if wev is None:
        return _batch_extract_casualties(
            sub_events,
            grok_client,
            dates_index,
            places_index,
            people_index,
            groups_index,
        )
    if windows.unusable(wev, real, "casualties"):
        return {}
    found = _batch_extract_casualties(
        wev["Event"]["Sub-events"],
        grok_client,
        dates_index,
        places_index,
        people_index,
        groups_index,
        chunk_size=1,
    )
    from src.utils.chunked_extract import carry_dropped

    return carry_dropped(
        found,
        windows.attribute_found(
            _drop_overlong_quotes(found, wev),
            wev,
            real,
            "casualties",
            on_settled=_stamp_settled,
            on_dropped=_drop_unattributed,
        ),
    )


def _drop_overlong_quotes(
    found: Dict[str, List[Any]], wev: Dict[str, Any]
) -> Dict[str, List[Any]]:
    """``found`` without the items whose quote has a part over ``prov.MAX_QUOTE_WORDS`` words: the
    window matcher (``windows.settle_item_how``) has no word cap, so such a quote would cost a scan
    per word per paragraph. Each is dropped as ``model_output`` (as ``locate_quote`` leaves it
    unlocated) and its window's cached answer is marked bad."""
    from src.utils.deterministic_ids import reconcile_echoed_keys

    ids = [w["Sub-eventID"] for w in wev["Event"]["Sub-events"]]
    keyed = reconcile_echoed_keys(ids, found, "casualties")
    kept: Dict[str, List[Any]] = {}
    for window, items in keyed.items():
        for item in items or []:
            if prov.quote_too_long(
                item.get("original_text") if isinstance(item, dict) else None
            ):
                prov.mark_window_bad(window)
                prov.drop_casualty(
                    MODEL_OUTPUT,
                    "original_text",
                    f"the quote has a part over {prov.MAX_QUOTE_WORDS} words",
                    sub_event_id=window,
                    item=item,
                )
            else:
                kept.setdefault(window, []).append(item)
    return kept


def _stamp_settled(item: Any, nums: List[int], how: str) -> None:
    """A window item's quote location from how ``windows.settle`` settled it: a verbatim quote is
    ``exact``, the source's own passage in its place ``near``, a naming sentence or no quote
    ``unlocated`` (``prov.settled_location``)."""
    paragraphs, status = prov.settled_location(how, nums)
    prov.stamp_location(item, paragraphs, status)


def _drop_unattributed(item: Any, why: str, window: str) -> None:
    """A window's item the text does not support (a quote not in the source: ``model_output``) or
    no sub-event holds (the events answer left its paragraphs out: ``code``)."""
    if why == "unsupported":
        prov.mark_window_bad(window)  # the cached answer held it: evicted on the retry
        prov.drop_casualty(
            MODEL_OUTPUT,
            "original_text",
            "the quote is not in the window's paragraphs (not even nearly)",
            sub_event_id=window,
            item=item,
        )
    else:
        prov.drop_casualty(
            CODE,
            "sub_event_attribution",
            "no sub-event of the events answer holds the quote's paragraphs",
            sub_event_id=window,
            item=item,
        )


def _save_new(casualties: List[Dict[str, Any]], casualties_dir: Path) -> int:
    """Save each casualty statement once (entity_records.mention_identity - the ONE statement
    rule): a re-run of a chapter used to write every casualty again under a new id. Returns how
    many were NOT saved (a refused or failed write; a statement is only remembered once saved).
    """
    seen = _existing_statements(casualties_dir)
    unsaved = 0
    for casualty in casualties:
        key = _casualty_statement(casualty)
        if key in seen:
            continue
        try:
            if _save_casualty(casualty, casualties_dir):
                seen.add(key)
            else:
                unsaved += 1
        except Exception as e:
            unsaved += 1
            casualty_id = casualty.get("CasualtyID", "unknown")
            observe_warn_counted(
                "casualties",
                "save_exception",
                key=(type(e).__name__,),
                note="a casualty record could not be written (see err); the event is not "
                "marked processed, so fix the cause and re-run Phase 2",
                casualty_id=str(casualty_id)[:40],
                err=type(e).__name__,
            )
    return unsaved


def _casualty_statement(casualty: Dict[str, Any]) -> tuple:
    """A casualty record's identity: its statement (entity_records.mention_identity - the ONE
    statement rule) AND its claim. One quote holds several records ("100 killed and 200 wounded";
    one per side; one per unit of a multi-unit passage), so the same quote of the same sub-event
    is one record only for the same type, side, units and people. The same fields for a saved
    record and a new one."""
    from src.utils.entity_records import mention_identity

    source = casualty.get("source") or {}
    statement = mention_identity(
        {
            "Sub-eventID": source.get("Sub-eventID") or "",
            "EventID": source.get("EventID") or "",
            "original_text": casualty.get("original_text"),
            "type": casualty.get("type"),
            "side": casualty.get("side"),
            "description": casualty.get("description") or "",
        }
    )
    return statement + (
        _token(casualty.get("type")),
        _token(casualty.get("side")),
        _names(casualty.get("impacted_organizations")),
        _names(casualty.get("impacted_people")),
    )


def _token(value: Any) -> str:
    """A claim field as a hashable, case-free string (an LLM may send a list or dict)."""
    return str(value or "").strip().casefold()


def _names(items: Any) -> tuple:
    """The sorted names of a record's impacted_* list (strings or {"name": ...})."""
    out = []
    for item in items or []:
        name = item.get("name") if isinstance(item, dict) else item
        if name:
            out.append(str(name).strip().casefold())
    return tuple(sorted(out))


def _existing_statements(casualties_dir: Path) -> set:
    """The statement keys (``_casualty_statement``) of the casualties already saved."""
    keys = set()
    for f in casualties_dir.glob("*.json"):
        if not is_record_file(f):
            continue  # the index and the run's state files (.processed_events.json) hold no record
        try:
            keys.add(_casualty_statement(json.loads(f.read_text(encoding="utf-8"))))
        except (OSError, ValueError, AttributeError) as e:
            observe_warn(
                "casualties",
                "unreadable_record",
                file=f.name,
                err=type(e).__name__,
                note="not deduplicated against this record; repair or remove the file",
            )
    return keys


def _observe_casualties_rollup(
    event_id: Optional[str], sub_events: int, produced: int
) -> None:
    """Emit the canonical `OBSERV casualties.extract` produced-count rollup (fail-safe).

    #7 PATTERN-8: casualties has no observe_yield baseline, so without this a whole-batch {} -> []
    drop is a silent zero. A produced-count rollup makes the per-event yield always visible.
    """
    observe(
        "casualties",
        "extract",
        status="ok",
        produced=produced,
        event_id=event_id if event_id else "?",
        sub_events=sub_events,
    )


def _batch_extract_casualties(
    sub_events: List[Dict[str, Any]],
    grok_client: GrokClient,
    dates_index: Dict[str, Any],
    places_index: Dict[str, Any],
    people_index: Dict[str, Any],
    people_groups_index: GroupUnitKeyIndex,
    chunk_size: int = 10,
) -> Dict[str, List[Dict[str, Any]]]:
    """Extract casualties from sub-events, chunked for large chapters.

    Returns dict mapping sub_event_id → list of casualty items.
    """
    # Filter to sub-events that mention casualties
    relevant = []
    for se in sub_events:
        text = se.get("description", "")
        if not text and "Sub-event_fulltext" in se:
            fulltext = se.get("Sub-event_fulltext", {})
            text = " ".join(str(v) for v in fulltext.values())
        if _has_casualty_mention(text):
            relevant.append((se.get("Sub-eventID", ""), text))

    if not relevant:
        return {}

    # Build entity context with name:ID pairs for cross-referencing
    sections = (
        _format_index("Organizations", people_groups_index)
        + _format_index("People", people_index)
        + _format_index("Places", places_index)
    )
    entity_context = (
        f"Available entities (COPY these IDs exactly — do NOT generate new ones):\n{sections}"
        if sections
        else ""
    )

    # Chunk to avoid truncation on large chapters
    chunks = [relevant[i : i + chunk_size] for i in range(0, len(relevant), chunk_size)]

    from src.utils.chunked_extract import extract_with_chunk_halving

    def _extract_chunk(chunk):
        sub_event_block = "\n\n".join(
            f"--- Sub-event [{seid}] ---\n{text}" for seid, text in chunk
        )
        prompt = _build_casualties_prompt(entity_context, sub_event_block)
        # STABLE cache_key: the prompt embeds entity_context built from the people/places/groups
        # indexes, which GROW between the batch COLLECT and RETRIEVE passes -> the prompt (and thus
        # the default prompt-hash cache key) would differ -> retrieve cache-MISS -> 0 persisted
        # (the equipment=0 / optional-entity-zero class, #472). Key on the chunk's DETERMINISTIC
        # sub-event ids instead, so collect-key == retrieve-key regardless of index growth.
        import hashlib

        _get_model = getattr(grok_client, "_get_model", None)
        _model = _get_model("casualties") if callable(_get_model) else "default"
        _seids = ",".join(seid for seid, _ in chunk if seid)
        # Fold a short hash of the (stable) chunk text so chunks with missing/empty Sub-eventIDs
        # cannot collide across events (seids alone could repeat as ""). Chunk text is identical
        # across the COLLECT and RETRIEVE passes, so the key stays deterministic.
        _chunk_sig = hashlib.sha256(
            "\x1e".join(f"{seid}\x1f{text}" for seid, text in chunk).encode("utf-8")
        ).hexdigest()[:16]
        _cache_key = hashlib.sha256(
            f"casualties:v1:{_model}:0.1:{_seids}:{_chunk_sig}".encode("utf-8")
        ).hexdigest()
        with prov.chunk_asked(_cache_key, [seid for seid, _ in chunk]):
            found = _call_and_parse_casualties(
                grok_client, prompt, cache_key=_cache_key
            )
        # a one-block request's answer is all that block's, whatever key Grok echoes (a window,
        # or a lone sub-event block on the per-sub-event path)
        if len(chunk) == 1:
            from src.extraction.windows import own_answer

            return own_answer(chunk[0][0], found, "casualties")
        return found

    return extract_with_chunk_halving(chunks, _extract_chunk, "casualties")


def _index_pair(entry: Any) -> Optional[Tuple[str, Any]]:
    """(name, id) of one entry of a list-shaped entity index, or None."""
    if isinstance(entry, tuple) and len(entry) >= 2:
        return str(entry[1]), entry[0]
    if isinstance(entry, dict):
        name = entry.get("name") or entry.get("current_name") or entry.get("group_name")
        eid = entry.get("GroupID") or entry.get("PlaceID") or entry.get("PersonID")
        return (name or "", eid)
    return None


def _index_pairs(index: Any) -> List[Tuple[str, Any]]:
    """(name, id) pairs of an entity index in any of its real shapes: a ``{name: id}`` dict
    (people, places), the people_groups ``[(GroupID, name, UnitKey)]`` list
    (``group_resolver.build_group_unitkey_index``), or a list of record dicts."""
    if isinstance(index, dict):
        return list(index.items())
    pairs = [_index_pair(e) for e in index] if isinstance(index, list) else []
    return [p for p in pairs if p]


def _format_index(label: str, index: Any, limit: int = 50) -> str:
    """One "Available entities" section of the prompt (name: id lines); "" when it has none."""
    items = [
        f"{name}: {eid}" for name, eid in _index_pairs(index)[:limit] if name and eid
    ]
    if not items:
        return ""
    return f"  {label}:\n    " + "\n    ".join(items) + "\n"


def _build_casualties_prompt(entity_context: str, sub_event_block: str) -> str:
    """Render prompts/casualties.yaml (the ONE copy of the prompt). A render failure is raised
    (alerted): a hard-coded fallback prompt lacked original_text, so every casualty it produced
    was quote-less."""
    try:
        from src.utils.prompt_loader import render_prompt

        return render_prompt(
            "casualties", entity_context=entity_context, sub_event_block=sub_event_block
        )
    except Exception as e:
        observe_error(
            "casualties",
            "prompt_render_failed",
            err=type(e).__name__,
            error=str(e)[:160],
            note="prompts/casualties.yaml could not be rendered, so no casualties are asked "
            "(the event is not marked processed): fix the prompt file (or its S3 override) "
            "and re-run Phase 2",
        )
        raise


def _call_and_parse_casualties(
    grok_client: GrokClient, prompt: str, cache_key: Optional[str] = None
) -> Dict[str, List[Dict[str, Any]]]:
    """Call Grok API and parse batched casualty response."""
    max_retries = 3
    for attempt in range(max_retries):
        try:
            # extract_json, not chat_completion: the answer is verified as THIS request's
            # (src/utils/request_identity) and parsed/repaired in one place
            response = grok_client.extract_json(
                prompt,
                use_cache=(attempt == 0),
                cache_type="casualties",
                cache_key=cache_key,
            )
            return _parse_casualty_response(response)
        except BatchModeCollecting:
            # Batch COLLECT pass: the request was queued, not answered. MUST propagate so the
            # caller does NOT mark the event processed (else the RETRIEVE pass skips it and the
            # batch result is never persisted — the optional-entity-zero bug).
            raise
        except GrokTruncationError:
            # Do NOT retry a truncation in-place or swallow it to {} — propagate to
            # extract_with_chunk_halving, which recovers by recursively halving the chunk (#488).
            # Swallowing here dropped the WHOLE chunk silently.
            observe_warn(
                "casualties",
                "truncated",
                attempt=attempt + 1,
                note="propagating to the chunk halver",
            )
            raise
        except GrokIdentityError:
            raise  # another request's answer (alerted by the client): never a "no casualties"
        except GrokNoJsonError:
            # an answer with no JSON in it: re-asking pays again for the same prose (a malformed
            # JSON answer is retried below - a fresh one often parses)
            prov.drop_casualty(
                MODEL_OUTPUT, "no_json_object", "the answer held no JSON object"
            )
            return {}
        except Exception as e:
            if attempt < max_retries - 1:
                logger.warning(
                    "  ⚠ Batch casualties attempt %d failed: %s", attempt + 1, e
                )
            else:
                import os

                if os.environ.get("PIPELINE_PHASE"):
                    logger.info(
                        "  ⊘ Sync casualties fallback skipped (batch mode): %s", e
                    )
                else:
                    logger.error("  ✗ All %d batch attempts failed: %s", max_retries, e)
    # #6 PATTERN-8: retry-exhaustion falls through to a {} return — a casualty batch is being
    # DROPPED here. Emit a LOUD canonical OBSERV at the point of loss so the zero is greppable/
    # alertable instead of an ambiguous empty dict. Fail-safe (never raises into the caller).
    prov.drop_casualty(CODE, "retry_exhausted", f"{max_retries} attempts failed")
    return {}


def _parse_casualty_response(response: Any) -> Dict[str, List[Dict[str, Any]]]:
    """Validated casualty items by sub-event, from the parsed answer (or raw response text)."""
    if not isinstance(response, str):
        return _casualties_by_sub_event(response)
    start = response.find("{")
    end = response.rfind("}") + 1
    if start == -1 or end == 0:
        # #6 PATTERN-8: no JSON object in the response — the whole batch is dropped. Loud canonical
        # OBSERV at the point of loss so a parse-shaped zero is distinguishable from a real zero.
        prov.drop_casualty(
            MODEL_OUTPUT, "no_json_object", "the answer held no JSON object"
        )
        return {}
    return _casualties_by_sub_event(json.loads(response[start:end]))


def _casualties_by_sub_event(parsed: Any) -> Dict[str, List[Dict[str, Any]]]:
    if not isinstance(parsed, dict):
        # #6 PATTERN-8: parsed to a non-dict (e.g. a bare list/scalar) — unusable, batch dropped.
        prov.drop_casualty(MODEL_OUTPUT, "not_a_dict", type(parsed).__name__)
        return {}
    result = {}
    for seid, items in parsed.items():
        if (
            seid in request_identity.IDENTITY_FIELDS
        ):  # the identity echo, not a sub-event
            continue
        if isinstance(items, dict):  # one casualty returned bare, not in a list
            items = [items]
        if not isinstance(items, list):
            prov.drop_casualty(
                MODEL_OUTPUT,
                "items",
                f"the value of the sub-event is a {type(items).__name__}, not a list",
                sub_event_id=str(seid),
            )
            continue
        items = fix_invalid_ulids(items, "CasualtyID")
        result[seid] = _validate_items(items, sub_event_id=str(seid))
    return result


def _book_name_from_path(event_file: Path) -> str:
    """The book of a chapter event file: its folder's slug (``book_slug.chapter_file_book``, the
    one rule); ``unknown`` (alerted) when the folder is no safe slug."""
    from src.ingestion.book_slug import UNKNOWN

    slug = chapter_file_book(event_file)
    if slug:
        return slug
    observe_warn_counted(
        "casualties",
        "book_unknown",
        key=(Path(event_file).parent.name,),
        folder=Path(event_file).parent.name,
        note="the event file's folder is not a safe book slug, so its casualties name the book "
        f"'{UNKNOWN}'; rename the book folder to the book's slug and re-run casualties",
    )
    return UNKNOWN


# a number starts with a digit ("wounded, killed" holds none: a bare comma is no number)
_COUNT_RE = re.compile(r"\d[\d,]*")
_PLAIN_NUMBER_RE = re.compile(r"\d[\d,]*")
_QUALIFIER_PATTERNS = [
    (lambda t: t.startswith(">") or "more than" in t, "greater_than"),
    (lambda t: t.startswith("<") or "fewer than" in t or "less than" in t, "less_than"),
    (
        lambda t: any(
            w in t
            for w in (
                "nearly",
                "almost",
                "close to",
                "about",
                "approximately",
                "around",
            )
        ),
        "approximately",
    ),
]


_COUNT_QUALIFIERS = frozenset(
    {"exact", "approximately", "greater_than", "less_than", "unknown"}
)


def _normalize_count_dict(value: Dict[str, Any]) -> Dict[str, Any]:
    """A count in the shape the prompt asks for, ``{"value": 45, "qualifier": "exact"}``. Every
    casualty count was read as 0 / unknown before 2026-12-16 (the dict fell through to the
    "not a number" case), so the stored counts of every casualty were zero. A null or missing
    value stays null (``count_basis`` says why); a qualifier the schema does not know is read
    from the number.
    """
    number = _normalize_count_value(value.get("value"))
    qualifier = str(value.get("qualifier") or "").strip().lower()
    if qualifier in _COUNT_QUALIFIERS and number["qualifier"] != "unknown":
        number["qualifier"] = qualifier
    return number


def _unknown_count(basis: str, **extra: Any) -> Dict[str, Any]:
    """A count the text does not give: ``value`` null (never a fabricated 0 - an explicit
    ``{"value": 0, "qualifier": "exact"}`` is the model saying "none"), ``count_basis`` why.
    """
    return {"value": None, "qualifier": "unknown", "count_basis": basis, **extra}


# why a count is unknown
NOT_STATED, UNPARSEABLE, INVALID = "not_stated", "unparseable_text", "invalid_value"
# the largest count of men taken as stated: more is not a count (a number of 11+ digits is read as
# unknown, never cut down to its first digits as an "exact" count)
MAX_COUNT = 10**9


def _normalize_count_value(value):
    """Normalize a single count value to {value, qualifier}."""
    if isinstance(value, dict):
        return _normalize_count_dict(value)
    if value is None:
        return _unknown_count(NOT_STATED)
    if isinstance(value, bool):
        return _unknown_count(INVALID)
    if isinstance(value, (int, float)):
        # a count is a whole number of men: NaN / Infinity (json.loads accepts them), a negative
        # number and one past MAX_COUNT (10**400 overflows ``isfinite``) are not one - unknown,
        # never a crash that drops the casualty
        if isinstance(value, float) and not math.isfinite(value):
            return _unknown_count(INVALID)
        if value < 0 or value > MAX_COUNT:
            return _unknown_count(INVALID)
        return {"value": int(value), "qualifier": "exact"}
    if not isinstance(value, str):
        return _unknown_count(INVALID)
    return _normalize_count_text(value)


def _normalize_count_text(value: str) -> Dict[str, Any]:
    """A count written in words or digits ("about 120", "more than 10", "1,259", "45")."""
    text = value.strip().lower()
    nums = [n.rstrip(",") for n in _COUNT_RE.findall(text)]
    if not nums:
        return _unknown_count(UNPARSEABLE, original_text=value[:200])
    digits = nums[0].replace(",", "").lstrip("0") or "0"
    # a longer run is not a count of men, and int() refuses a huge digit string
    if len(digits) > len(str(MAX_COUNT)) or int(digits) > MAX_COUNT:
        return _unknown_count(INVALID, original_text=value[:200])
    number = int(digits)
    if _PLAIN_NUMBER_RE.fullmatch(text):
        return {"value": number, "qualifier": "exact"}  # a plain digit string is exact

    for check, qualifier in _QUALIFIER_PATTERNS:
        if check(text):
            return {"value": number, "qualifier": qualifier}
    return {"value": number, "qualifier": "approximately"}


def _normalize_counts(count):
    """Normalize all values in a count dict."""
    if not isinstance(count, dict):
        return count
    return {k: _normalize_count_value(v) for k, v in count.items()}


def _has_casualty_mention(text: str) -> bool:
    """Check if text mentions casualties."""
    keywords = [
        "casualt",
        "killed",
        "wounded",
        "dead",
        "injur",
        "prison",
        "captured",
        "pow",
        "kia",
        "wia",
        "missing in action",
        # Narrative casualty language the LLM recognizes but the old set missed → silent 0 on
        # casualty-bearing sub-events (PATTERN 4). Broadened per review.
        "loss",  # losses / loss of life (also 'heavy losses')
        "fell",  # "the battalion fell" / "fell in action"
        "wiped out",
        "annihilat",
        "decimat",
        "overrun",
        "overran",
        "slain",
        "perished",
        "fatalit",
        "died",
        "wounds",
        "surrender",
        "men lost",
        "lost men",
        # a 3-paragraph window must carry its own keyword (a whole sub-event used to pass on one
        # anywhere in it): plain loss wording a window may hold alone. A false positive costs one
        # small request; a miss loses the casualty.
        "lost",
        "knocked out",
        "evacuated",
    ]
    text_lower = text.lower()
    return any(keyword in text_lower for keyword in keywords)


def _coerce_casualty_schema_keys(item: Dict[str, Any]) -> None:
    """Strip top-level keys CASUALTY_ITEM_SCHEMA does NOT permit, IN PLACE, so one stray LLM field
    no longer trips additionalProperties:False and SILENTLY drops the WHOLE casualty item (#671
    class). Each strip is a LOUD canonical OBSERV (anti-swallow: an unavoidable loss must be
    observable). Fail-safe: never raises into extraction. Mirrors people_groups._coerce_group_schema_keys.
    """
    try:
        from src.schemas import strip_unmodeled_keys

        def _obs(field: str) -> None:
            observe_warn(
                "casualties",
                "extra_field_stripped",
                item=str(item.get("CasualtyID") or item.get("type") or "?")[:40],
                field=field,
                note="unmodeled top-level field removed so the item persists "
                "(additionalProperties) — widen the schema if this field is wanted",
            )

        strip_unmodeled_keys(item, CASUALTY_ITEM_SCHEMA, _obs)
    except Exception as e:  # noqa: BLE001 - normalization must never break extraction
        logger.debug("casualty schema-key coercion skipped: %s", e)


def _validate_items(
    items: List[Dict[str, Any]], sub_event_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Validate casualty items against schema, dropping invalid ones.

    Each item is first key-coerced (unmodeled top-level keys stripped + loud OBSERV) so an extra
    LLM field no longer rejects the whole item under additionalProperties:False (#671 class). An
    item without a quote (no words in original_text: a required field, owner 2026-12-16) or still
    invalid (a real modeled-field violation, a quote over its length cap) is dropped through
    ``casualty_provenance.drop_casualty`` (reason class, field, sub-event, quote) and counted on
    the event's ledger: the event is not marked processed, and its drops are one aggregate alert
    (``_raise_if_items_dropped``)."""
    return [i for i in items if _item_is_valid(i, sub_event_id)]


def _item_is_valid(item: Any, sub_event_id: Optional[str]) -> bool:
    """Normalise one answer item in place; True when it is kept, else dropped (reported)."""
    from jsonschema import ValidationError

    from src.json_schemas import null_invalid_echoed_ids
    from src.schemas._common import validate_item

    if not isinstance(item, dict):
        prov.drop_casualty(
            MODEL_OUTPUT,
            "item",
            f"an item is a {type(item).__name__}, not an object",
            sub_event_id=sub_event_id,
        )
        return False
    # the location is stamped by the code after validation: one the model wrote is a forgery
    item.pop(prov.LOCATION_KEY, None)
    _coerce_casualty_schema_keys(item)
    _drop_null_arrays(item)
    null_invalid_echoed_ids(
        item, "casualties"
    )  # a bad echoed id is cleared, not the item
    try:
        validate_item(item, CASUALTY_ITEM_SCHEMA)
    except ValidationError as e:
        reason, field_name = prov.classify_validation_error(e)
        prov.drop_casualty(
            reason, field_name, e.message[:160], sub_event_id=sub_event_id, item=item
        )
        return False
    if not prov.has_quote(item.get("original_text")):
        prov.drop_casualty(
            MODEL_OUTPUT,
            "original_text",
            "no quote: original_text is required (the prompt asks for the verbatim sentence)",
            sub_event_id=sub_event_id,
            item=item,
        )
        return False
    return True


def _drop_null_arrays(item: Dict[str, Any]) -> None:
    """A null for a list field the prompt says to omit or leave empty ("impacted_equipment":
    null) is "none": the key is removed (the schema wants a list), not the item dropped.
    """
    props: Dict[str, Any] = dict(CASUALTY_ITEM_SCHEMA.get("properties") or {})  # type: ignore[call-overload]
    for key in [
        k for k, v in item.items() if v is None and props.get(k) == {"type": "array"}
    ]:
        del item[key]


def _stated(count: Any, key: str) -> int:
    entry = count.get(key) if isinstance(count, dict) else None
    value = entry.get("value") if isinstance(entry, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _classify_pow(casualty: Dict[str, Any]) -> None:
    """Prisoners of war are their own kind of record, distinct from killed / wounded / missing
    (owner 2026-12-16): ``type: pow`` with ``count.captured`` the prisoners taken. A record Grok
    typed ``casualties`` whose only stated number is ``captured`` is a POW record (Grok copied the
    example's type): the type is derived from Grok's own count and logged. A POW record carries no
    ``total``: prisoners never add to a casualty total."""
    count = casualty.get("count")
    if not isinstance(count, dict):
        return
    if (
        casualty.get("type") == "casualties"
        and _stated(count, "captured") > 0
        and not any(_stated(count, k) for k in ("killed", "wounded", "missing"))
    ):
        casualty["type"] = "pow"
        observe_info(
            "casualties",
            "pow_type_derived",
            id=str(casualty.get("CasualtyID"))[:30],
            captured=_stated(count, "captured"),
        )
    if casualty.get("type") == "pow":
        count.pop("total", None)


def _resolve_casualty_date(
    casualty_data: Dict[str, Any],
    dates_index: Dict[str, Any],
    fallback_year: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve date from casualty data (structured or string)."""
    for key in ("date", "date_string"):
        if key in casualty_data:
            resolved = _resolve_date(casualty_data[key], dates_index, fallback_year)
            if resolved:
                return resolved
    return None


_KNOWN_IDS_CACHE: Dict[int, Tuple[Any, int, frozenset]] = {}


def _known_ids(index: Dict[str, Any]) -> frozenset:
    """The ids (values) of a name->id index, cached per index object so a chapter's casualties
    do not rebuild the set each time (the index is held by the cache entry, so its id is stable).
    """
    entry = _KNOWN_IDS_CACHE.get(id(index))
    if entry is None or entry[0] is not index or entry[1] != len(index):
        entry = (index, len(index), frozenset(v for v in index.values() if v))
        _KNOWN_IDS_CACHE.clear()  # one chapter's indexes at a time: bounded
        _KNOWN_IDS_CACHE[id(index)] = entry
    return entry[2]


def _resolve_direct_anchor(
    explicit_id: Optional[str],
    items: List[Dict[str, Any]],
    id_key: str,
    known_index: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Accept an explicit LLM id only when it is a known id (a value of ``known_index``, the
    people/places name->id index); an invented or foreign id (e.g. injected by source text) is
    rejected with a counted warning and falls back to hoisting the sole resolved item's id.
    """
    if explicit_id:
        if known_index is not None and explicit_id in _known_ids(known_index):
            return explicit_id
        observe_warn_counted(
            "casualties",
            "direct_anchor_unknown_id",
            key=(id_key,),
            field=id_key,
            value=str(explicit_id)[:40],
            note=f"the model echoed a {id_key} that is not in the loaded entity index; it was "
            "ignored (name resolution used instead). If frequent, check the prompt's entity "
            "list or the source text for injected ids",
        )
    if len(items) == 1 and items[0].get(id_key):
        return items[0][id_key]
    return None


def _set_direct_anchors(
    casualty: Dict[str, Any],
    casualty_data: Dict[str, Any],
    people_index: Optional[Dict[str, Any]] = None,
    places_index: Optional[Dict[str, Any]] = None,
) -> None:
    """Set direct PersonID / PlaceID anchors for the person+place+date join. Use an explicit
    LLM-provided ID only if it is in the loaded people/places index; else, for a single-person /
    single-place casualty, hoist the sole resolved impacted person/place.
    """
    person_id = _resolve_direct_anchor(
        casualty_data.get("PersonID"),
        casualty.get("impacted_people") or [],
        "PersonID",
        people_index if people_index is not None else {},
    )
    if person_id:
        casualty["PersonID"] = person_id

    place_id = _resolve_direct_anchor(
        casualty_data.get("PlaceID"),
        casualty.get("impacted_places") or [],
        "PlaceID",
        places_index if places_index is not None else {},
    )
    if place_id:
        casualty["PlaceID"] = place_id


def _observe_build_failed(
    chapter: str, sub_event_id: Any, casualty_data: Any, error: Exception
) -> None:
    """One casualty that could not be built: dropped (reported by ``drop_casualty``: a quote-less
    one is the model's, any other failure is our parser's) and the event is not marked processed.
    """
    logger.warning(
        "casualty build failed chapter=%s sub_event=%s at %s",
        scrub(chapter),
        scrub(sub_event_id),
        scrub(error_site(error)),
    )
    unquoted = isinstance(error, prov.UnquotedCasualty)
    prov.drop_casualty(
        MODEL_OUTPUT if unquoted else CODE,
        "original_text" if unquoted else f"build:{type(error).__name__}",
        error_site(error),
        sub_event_id=str(sub_event_id),
        item=casualty_data if isinstance(casualty_data, dict) else None,
    )


def _resolve_impacted_entities(
    casualty_data: Dict[str, Any],
    casualty: Dict[str, Any],
    places_index: Dict[str, Any],
    people_index: Dict[str, Any],
    people_groups_index: GroupUnitKeyIndex,
    equipment_index: Optional[Dict[str, Any]] = None,
) -> None:
    """Resolve and attach all impacted entity arrays to casualty."""
    resolvers = {
        "impacted_organizations": (
            lambda d: _resolve_organizations(d, people_groups_index)
        ),
        "impacted_people": lambda d: _resolve_people(d, people_index),
        "impacted_places": lambda d: _resolve_places(d, places_index),
        "impacted_equipment": lambda d: _resolve_equipment(d, equipment_index or {}),
    }
    for field, resolver in resolvers.items():
        value = casualty_data.get(field)
        if isinstance(value, list):
            casualty[field] = resolver(value)
        elif value is not None:  # a null answer is "none"; another shape is malformed
            observe_info(
                "casualties",
                "field_malformed",
                field=field,
                shape=type(value).__name__,
                note="ignored",
            )


def _resolve_equipment(
    items: List[Any], equipment_index: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Resolve equipment references to EquipmentID via the shared equipment disambiguator
    (resolve_designation: exact→alias→fuzzy→Grok canonical name) then the equipment index
    (common_name→EquipmentID). The casualty↔equipment link is a first-class DIMENSION via
    `relation` ∈ {causative, medical, other}: causative = the weapon/vehicle that inflicted
    the loss; medical = ambulance/surgical/evacuation equipment responding. Invalid/absent
    relation → 'other'. Unresolved name → null EquipmentID (preserved, never fabricated).
    """
    from src.extraction.equipment_disambiguation import resolve_designation

    resolved = []
    for item in items:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name = _name_of(item)
        if not name:
            continue
        res = resolve_designation(name)
        canonical = (res or {}).get("canonical_name") or name
        eq_id = equipment_index.get(canonical.lower()) or equipment_index.get(
            name.lower()
        )
        relation = _known(item.get("relation"), _VALID_EQUIPMENT_RELATIONS, "other")
        resolved.append({"EquipmentID": eq_id, "name": name, "relation": relation})
    return resolved


def _init_casualty_record(
    casualty_data: Dict[str, Any],
    event_id: str,
    sub_event_id: Optional[str],
    book: str,
    chapter: str,
    paragraph_number: Optional[int],
    location: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build the base casualty record (id, clamped side, source) before enrichment. ``location``
    (``_quote_location``) adds the paragraphs that hold the quote and its match quality.
    """
    record: Dict[str, Any] = {
        "CasualtyID": new_ulid(),
        "type": str(casualty_data.get("type") or "casualties").strip().lower(),
        "side": _known(casualty_data.get("side"), VALID_SIDES, "unknown"),
        "description": casualty_data.get("description") or "",
        "source": {
            "EventID": event_id,
            "Sub-eventID": sub_event_id,
            "book": book,
            "chapter": chapter,
            "paragraph_number": paragraph_number,
        },
    }
    if location:
        record["source"]["paragraph_numbers"] = list(location["paragraph_numbers"])
        record["source"]["quote_status"] = location["quote_status"]
    nationality = _nationality(casualty_data.get("nationality"))
    if (
        nationality
    ):  # who SUFFERED it (Grok gave it; the record kept none before 2026-12-16)
        record["nationality"] = nationality
    return record


_ISO3 = re.compile(r"^[A-Z]{3}$")


def _nationality(value: Any) -> Optional[str]:
    """An ISO 3166-1 alpha-3 code ("USA", "DEU"), else None (a country name is not guessed)."""
    code = value.strip().upper() if isinstance(value, str) else ""
    return code if _ISO3.match(code) else None


def _attach_logistics(
    casualty: Dict[str, Any],
    casualty_data: Dict[str, Any],
    logistics_index: Dict[str, Any],
) -> None:
    """Resolve + attach logistics cross-refs (explicit links + co-occurring candidates)."""
    from src.extraction.logistics_resolver import resolve_logistics

    group_ids = [
        o.get("PeopleGroupID")
        for o in casualty.get("impacted_organizations", []) or []
        if isinstance(o, dict) and o.get("PeopleGroupID")
    ]
    date_iso = None
    date_id = None
    if isinstance(casualty.get("date"), dict):
        date_iso = casualty["date"].get("iso_date")
        date_id = casualty["date"].get("DateID")
    links = resolve_logistics(
        casualty_data.get("impacted_logistics") or [],
        group_ids,
        date_iso,
        logistics_index,
        date_id=date_id,
    )
    if links:
        casualty["impacted_logistics"] = links


def _build_casualty(
    casualty_data: Dict[str, Any],
    event_id: str,
    sub_event_id: Optional[str],
    book: str,
    chapter: str,
    paragraph_number: Optional[int],
    dates_index: Dict[str, Any],
    places_index: Dict[str, Any],
    people_index: Dict[str, Any],
    people_groups_index: GroupUnitKeyIndex,
    equipment_index: Optional[Dict[str, Any]] = None,
    fallback_year: Optional[int] = None,
    logistics_index: Optional[Dict[str, Any]] = None,
    location: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build casualty JSON structure. A casualty without a non-blank original_text is never built
    (``UnquotedCasualty``): the quote is the provenance anchor and a required field."""
    if not prov.has_quote(casualty_data.get("original_text")):
        raise prov.UnquotedCasualty(
            "original_text has no words: a casualty needs its quote"
        )
    casualty = _init_casualty_record(
        casualty_data, event_id, sub_event_id, book, chapter, paragraph_number, location
    )

    # event_context.EventID is a NON-nullable ULID in the schema, so only attach event_context
    # when we actually have a real event ULID (it is an optional top-level field).
    if event_id:
        casualty["event_context"] = {
            "EventID": event_id,
            "Sub-eventID": sub_event_id or None,
            # the book, as the schema has it: a casualty's mention names its book like every
            # other record's (2026-12-10). Its ``chapter`` is the event file's name
            # ("chapter8full", as bibliography mentions have it), set by the link step's
            # mention_repairs - not ``chapter`` here, which is the chapter's title
            "book": book or None,
        }

    if "count" in casualty_data:
        casualty["count"] = _normalize_counts(casualty_data["count"])
    _classify_pow(casualty)

    date = _resolve_casualty_date(casualty_data, dates_index, fallback_year)
    if date:
        casualty["date"] = date

    # CAUSE (combat/weather_exposure/disease/accident/other) — e.g. frostbite/trench foot
    # -> weather_exposure. Validate against the enum; drop unknown values.
    cause = casualty_data.get("cause")
    if cause in _VALID_CAUSES:
        casualty["cause"] = cause

    # Source traceability (non-negotiable): the quote is non-blank (checked above).
    casualty["original_text"] = casualty_data["original_text"]

    _resolve_impacted_entities(
        casualty_data,
        casualty,
        places_index,
        people_index,
        people_groups_index,
        equipment_index,
    )

    # Direct individual anchors: prefer an explicit PersonID/PlaceID from the LLM; else, for
    # a single-person / single-place casualty, hoist from the resolved impacted_* lists so
    # the person+place+date join doesn't require parsing the loose arrays.
    _set_direct_anchors(casualty, casualty_data, people_index, places_index)

    # Logistics cross-ref (Phase B): explicit text-asserted links + inferred co-occurring
    # candidates (shared GroupID + overlapping date), honestly labeled by association.
    if logistics_index is not None:
        _attach_logistics(casualty, casualty_data, logistics_index)

    return casualty


def _resolve_date(
    date_ref: Any, dates_index: Dict[str, Any], fallback_year: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    """Resolve date reference to DateID via the shared interval-aware linker.

    Parses the reference to ISO, then uses weather_central._resolve_date_link, which
    matches an exact date_start OR a date record whose resolved interval
    [resolved_earliest, resolved_latest] contains the casualty date — so a casualty on a
    specific day links to an approximately-dated event record. dates_index is the
    dict-of-dicts from weather_central._build_date_id_lookup. Carries time_source.
    """
    from src.extraction.weather_central import _resolve_date_link

    if isinstance(date_ref, dict) and "DateID" in date_ref:
        return date_ref
    if not isinstance(date_ref, str) or not date_ref:
        return None

    iso = (
        date_ref
        if _looks_iso(date_ref)
        else _parse_date_string(date_ref, fallback_year)
    )
    if iso:
        date_id, time_source = _resolve_date_link(iso, dates_index)
        if date_id:
            return {
                "DateID": date_id,
                "date_string": date_ref,
                "iso_date": iso,
                "time_source": time_source,
                "precision": "day" if len(iso) == 10 else "month",
            }

    # No match — still record the date string without a DateID (never fabricated).
    return {"DateID": None, "date_string": date_ref, "precision": "unknown"}


def _looks_iso(s: str) -> bool:
    return bool(re.match(r"^\d{4}-\d{2}(-\d{2})?$", s))


def _event_year_lookup(dates_dir: Path) -> Dict[str, Optional[int]]:
    """Map EventID -> the single year its linked date records fall in, or None when the
    event spans multiple years (ambiguous -> don't infer). Used to fill a year-less
    casualty date from its event's context without fabricating."""

    years: Dict[str, set] = {}
    if not dates_dir.exists():
        return {}
    for f in dates_dir.glob("*.json"):
        if not is_record_file(f):
            continue
        _collect_event_years(f, years)
    # single-year events -> that year; multi-year -> None (ambiguous, don't guess)
    return {
        eid: (next(iter(ys)) if len(ys) == 1 else None) for eid, ys in years.items()
    }


def _collect_event_years(f: Path, years: Dict[str, set]) -> None:
    """Add the year of one date record to each EventID it is mentioned in."""
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    ds = d.get("date_start") or ""
    m = re.match(r"(\d{4})", ds)
    if not m:
        return
    yr = int(m.group(1))
    for em in d.get("event_mentions", []) or []:
        eid = em.get("EventID")
        if eid:
            years.setdefault(eid, set()).add(yr)


def _parse_date_string(
    date_str: str, fallback_year: Optional[int] = None
) -> Optional[str]:
    """Parse natural language date to ISO (best effort).

    When the string has NO year (e.g. '9 August', 'August') and `fallback_year` is given,
    the year is inferred from event/sub-event context and appended before parsing — so
    year-less casualty dates still resolve.
    """
    import re
    from datetime import datetime

    date_str = date_str.strip()
    # Try common patterns WITH a year first.
    for fmt in ("%d %B %Y", "%B %d, %Y", "%d %b %Y", "%B %Y", "%b %Y"):
        try:
            dt = datetime.strptime(date_str, fmt)
            if "%d" in fmt:
                return dt.strftime("%Y-%m-%d")
            return dt.strftime("%Y-%m-01")
        except ValueError:
            continue
    # Try extracting day-month-year with regex
    m = re.search(r"(\d{1,2})\s+(\w+)\s+(\d{4})", date_str)
    if m:
        try:
            dt = datetime.strptime(
                f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %B %Y"
            )
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass
    # Year-LESS forms ('9 August', 'August', '9 Aug') — infer the year from context.
    if fallback_year and not re.search(r"\b\d{4}\b", date_str):
        return _parse_year_less(date_str, fallback_year)
    return None


def _parse_year_less(date_str: str, fallback_year: int) -> Optional[str]:
    """Parse a year-less date form, substituting the inferred fallback year."""
    from datetime import datetime

    for fmt in ("%d %B", "%d %b", "%B", "%b"):
        try:
            dt = datetime.strptime(date_str, fmt).replace(year=fallback_year)
            return dt.strftime("%Y-%m-%d") if "%d" in fmt else dt.strftime("%Y-%m-01")
        except ValueError:
            continue
    return None


VALID_ROLES = {
    "attacking_force",
    "defending_force",
    "captured",
    "captor",
    "suffered_casualties",
}

VALID_SIDES = {"allied", "axis", "civilian", "unknown"}
_VALID_CAUSES = {"combat", "weather_exposure", "disease", "accident", "other"}
_VALID_EQUIPMENT_RELATIONS = {"causative", "medical", "other"}

# Map freeform LLM roles to controlled vocabulary
_ROLE_MAP = {
    "attacker": "attacking_force",
    "attackers": "attacking_force",
    "attacking": "attacking_force",
    "attacking force": "attacking_force",
    "assaulting": "attacking_force",
    "assaulting force": "attacking_force",
    "assault force": "attacking_force",
    "assault": "attacking_force",
    "defender": "defending_force",
    "defenders": "defending_force",
    "defending": "defending_force",
    "captured": "captured",
    "captor": "captor",
    "suffered casualties": "suffered_casualties",
    "suffered_casualties": "suffered_casualties",
    "sustained casualties": "suffered_casualties",
    "sustained-casualties": "suffered_casualties",
    "suffered-casualties": "suffered_casualties",
    "suffered": "suffered_casualties",
    "suffered heavy casualties": "suffered_casualties",
    "suffered losses": "suffered_casualties",
    "suffered heavy losses": "suffered_casualties",
    "suffered light casualties": "suffered_casualties",
    "suffered severe casualties": "suffered_casualties",
    "suffered wounded": "suffered_casualties",
    "suffered killed": "suffered_casualties",
    "victim": "suffered_casualties",
    "wounded": "suffered_casualties",
    "killed": "suffered_casualties",
    "overrun": "suffered_casualties",
}


def _normalize_role(role: Any) -> str:
    """Normalize freeform role to controlled vocabulary (a missing or null role - Grok answers
    ``"role": null`` - is the default, never a crash that drops the whole casualty)."""
    role_lower = str(role or "").lower().strip()
    if role_lower in VALID_ROLES:
        return role_lower
    return _ROLE_MAP.get(role_lower, "suffered_casualties")


def _resolve_organizations(
    orgs: List[Any], people_groups_index: GroupUnitKeyIndex
) -> List[Dict[str, Any]]:
    """Resolve organization references to PeopleGroupIDs via the shared unit_key resolver
    (structural number/service/arm/echelon match), not exact-string lookup — so
    '358th Infantry' resolves to the '358th Infantry Regiment' record. The index is the
    unit_key index from group_resolver.build_group_unitkey_index."""
    from src.extraction.group_resolver import resolve_group_id

    resolved = []
    for org in orgs:
        if isinstance(org, dict):
            org_name = _name_of(org)
            if not org_name:
                continue
            org_id = resolve_group_id(org_name, people_groups_index)
            resolved.append(
                {
                    "PeopleGroupID": org_id,
                    "name": org_name,
                    "nationality": org.get("nationality") or "",
                    "role": _normalize_role(org.get("role", "")),
                }
            )
    return resolved


def _resolve_people(
    people: List[Any], people_index: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Resolve people references to PersonIDs."""
    resolved = []
    for person in people:
        if isinstance(person, str):
            person = {"name": person, "casualty_type": ""}
        if isinstance(person, dict):
            person_name = _name_of(person)
            if not person_name:
                continue
            person_id = _find_person_id(person_name, people_index)
            resolved.append(
                {
                    "PersonID": person_id,
                    "name": person_name,
                    "casualty_type": person.get("casualty_type") or "",
                }
            )
    return resolved


def _resolve_places(
    places: List[Any], places_index: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Resolve place references to PlaceIDs via the shared alias-aware places matcher
    (_match_place_id: exact -> whole-word containment -> SequenceMatcher>=0.88), not exact
    lookup. places_index is places._build_place_name_index's name->PlaceID map."""
    from src.extraction.weather_central import _match_place_id

    resolved = []
    for place in places:
        if isinstance(place, str):
            place = {"name": place}
        if isinstance(place, dict):
            place_name = _name_of(place)
            if not place_name:
                continue
            place_id = _match_place_id(place_name, places_index)
            resolved.append({"PlaceID": place_id, "name": place_name})
    return resolved


def _known(value: Any, allowed: Any, default: str) -> str:
    """``value`` when it is one of ``allowed`` (text), else ``default`` - never a crash on a
    list or dict answer."""
    return value if isinstance(value, str) and value in allowed else default


def _name_of(item: Dict[str, Any]) -> str:
    """An answer item's name as text ("" when absent, null or not text: the item is skipped -
    a malformed one never drops the casualty holding it)."""
    name = item.get("name")
    return name.strip() if isinstance(name, str) else ""


def _find_person_id(name: str, index: Dict[str, str]) -> Optional[str]:
    """Find person ID by name."""
    return index.get(name.lower())


def _save_casualty(casualty: Dict[str, Any], output_dir: Path) -> bool:
    """Save casualty to JSON file. False when the write guard refused it (alerted)."""
    casualty_id = casualty["CasualtyID"]
    # 'type' is UNTRUSTED LLM output used in the filename ({type}_{id}.json) — clamp it to the schema
    # enum so neither a traversal payload nor a junk value reaches the path, then sanitize+contain.
    _CASUALTY_TYPES = {
        "wounded",
        "killed",
        "casualties",
        "pow",
        "missing",
        "non_battle",
    }
    raw_type = str(casualty.get("type", "") or "").strip().lower()
    casualty_type = raw_type if raw_type in _CASUALTY_TYPES else "casualties"
    if casualty_type != raw_type:
        observe_info(
            "casualties",
            "type_clamped",
            raw=raw_type[:40],
            clamped_to=casualty_type,
            id=casualty_id,
        )

    from src.extraction.batch_parallel import (
        _contained_entity_path,
        _safe_entity_filename,
    )

    proposed = f"{casualty_type}_{casualty_id}.json"
    filename = _safe_entity_filename(proposed, casualty_id)
    filepath = _contained_entity_path(output_dir, filename)
    if filepath is None:
        observe(
            "casualties",
            "filename_contained_fallback",
            status="warn",
            id=casualty_id,
        )
        filename = f"{casualty_id}.json"
        filepath = output_dir / filename

    from src.utils.file_lock import write_json_with_lock

    if write_json_with_lock(filepath, casualty):
        logger.info("Saved casualty: %s", filename)
        return True
    else:
        # The write guard (schema-invalid) rejected it. Previously this return was IGNORED, so a
        # rejected casualty vanished with NO signal (silent data loss — the anti-swallow violation;
        # same class as the #655 groups silent-drop). Make it a LOUD canonical OBSERV so the drop
        # is greppable/escalatable (casualties is the #1-goal provenance entity — losing one matters).
        observe(
            "casualties",
            "create_blocked",
            status="warn",
            casualty_id=str(casualty_id)[:40],
            ctype=casualty_type,
            reason="schema_guard_rejected",
        )
        return False

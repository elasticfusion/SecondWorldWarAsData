"""Logistics extraction from event data."""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from src.grok_client import (
    BatchModeCollecting,
    GrokClient,
    GrokTruncationError,
    for_chapter_book,
)
from src.dedup.unit_key import NicknameTableError
from src.utils.entity_records import is_record_file
from src.utils.ids import new_ulid
from src.utils.yield_observer import count_nonempty_fulltext, observe_yield

logger = logging.getLogger(__name__)

from src.utils.clock import utc_now_iso
from src.utils.observe import (  # noqa: E402
    observe_error,
    observe_warn,
    observe_warn_counted,
    observe,
)
from src.utils.observe import observe_info


# Pydantic models
class QuantityInfo(BaseModel):
    """Quantity information."""

    required: Optional[float] = None
    available: Optional[float] = None
    unit: Optional[str] = None
    shortage: Optional[float] = None
    excess: Optional[float] = None
    # owner 2026-12-16: the prompt asks for "amount" (the number the text states) and the model
    # had no such field, so every stated number was dropped and only the unit was kept
    amount: Optional[float] = None


class TemporalInfo(BaseModel):
    """Temporal information."""

    date_start: str = Field(description="ISO date")
    date_end: Optional[str] = Field(default=None, description="ISO date for ranges")
    date_type: str = Field(description="specific or range")
    DateID_start: Optional[str] = None
    DateID_end: Optional[str] = None
    # how the date was found (logistics_repairs: same_sentence ... event_range; "stated" = the
    # text of the fact itself) and the verbatim words it came from
    date_basis: Optional[str] = None
    date_source_text: Optional[str] = None


class ImpactedOrganization(BaseModel):
    """Impacted organization."""

    PeopleGroupID: Optional[str] = None
    group_name: str
    impact_description: str


class ImpactedPerson(BaseModel):
    """Impacted person."""

    PersonID: Optional[str] = None
    name: str
    role: Optional[str] = None
    impact_description: str


class ImpactedPlace(BaseModel):
    """Impacted place."""

    PlaceID: Optional[str] = None
    place_name: str
    country: Optional[str] = None
    impact_description: str


class ImpactedEquipment(BaseModel):
    """Impacted equipment."""

    EquipmentID: Optional[str] = None
    common_name: str
    impact_description: str


class WeatherImpact(BaseModel):
    """Weather impact."""

    WeatherID: str
    impact_description: str
    severity: str = Field(description="critical, high, medium, low")


class EventMention(BaseModel):
    """Event mention."""

    EventID: str
    Sub_eventID: Optional[str] = None
    paragraph_numbers: List[int]
    context: str


class Resolution(BaseModel):
    """Resolution information."""

    resolved: bool
    resolution_date: Optional[str] = None
    resolution_description: Optional[str] = None
    resolution_method: Optional[str] = None


class Logistics(BaseModel):
    """Complete logistics output structure for validation."""

    LogisticsID: str
    logistics_type: str
    category: str
    description: str
    # the verbatim provenance anchor (in the JSON schema; missing here, model_dump dropped it from
    # every saved record - and the statement rule needs it)
    original_text: Optional[str] = None
    severity: str
    temporal: TemporalInfo
    delivery_method: Optional[str] = None
    status: str
    event_mentions: List[EventMention]
    extracted_date: str
    quantity: Optional[QuantityInfo] = None
    impacted_organizations: Optional[List[ImpactedOrganization]] = None
    impacted_people: Optional[List[ImpactedPerson]] = None
    impacted_places: Optional[List[ImpactedPlace]] = None
    impacted_equipment: Optional[List[ImpactedEquipment]] = None
    weather_impact: Optional[WeatherImpact] = None
    resolution: Optional[Resolution] = None


_VALID_TYPES = {
    # problem types
    "supply_shortage",
    "supply_excess",
    "delivery_delay",
    "transport_disruption",
    "capacity_constraint",
    "production_delay",
    # positive / routine logistics activities (prompts/logistics.yaml) — WITHOUT these the clamp
    # silently rewrote every routine-activity extraction to "supply_shortage", nullifying the
    # positive-logistics capability (XChannel-8: marshaling/supply-issue/embarkation were lost).
    "supply_issue",
    "embarkation",
    "marshaling",
    "movement",
    "reinforcement",
    "resupply",
}
_VALID_CATEGORIES = {
    "ammunition",
    "fuel",
    "food",
    "medical",
    "equipment",
    "personnel",
    "general",
    # per-item shortage categories the prompt now emits (were clamped to "general")
    "vehicles",
    "supplies",
    "artillery",
    "armored_support",
    "heavy_weapons",
    "reinforcements",
    "maps",
    "transport",
}
_VALID_SEVERITIES = {"critical", "high", "medium", "low"}
# "planned": a plan or order not (yet) carried out (owner 2026-12-16: a COSSAC plan's "will be
# landed ... followed up on D Day" is not a reinforcement that happened)
_VALID_STATUSES = {"unresolved", "in_progress", "resolved", "worsened", "planned"}


def _clamp_enum(value: str, valid: set, default: str) -> str:
    """Return value if valid, else default."""
    return value if value in valid else default


class LogisticsExtraction(BaseModel):
    """LLM extraction output."""

    type: str = Field(
        description="supply_shortage, supply_excess, delivery_delay, transport_disruption, planning_requirement, capacity_constraint"
    )
    category: str = Field(
        description="ammunition, fuel, food, medical, equipment, personnel, general"
    )
    description: str
    severity: str = Field(description="critical, high, medium, low")
    quantity: Optional[QuantityInfo] = None
    date_start: Optional[str] = Field(
        default=None, description="ISO date or approximate date"
    )
    date_end: Optional[str] = Field(default=None, description="ISO date for ranges")
    date_source: Optional[str] = Field(
        default=None, description="the verbatim words the date comes from"
    )
    delivery_method: Optional[str] = Field(
        default=None,
        description="sea_transport, air_delivery, ground_transport, rail, pipeline, mixed",
    )
    status: Optional[str] = Field(
        default=None, description="unresolved, in_progress, resolved, worsened"
    )
    impacted_organizations: List[str] = Field(default_factory=list)
    impacted_people: List[str] = Field(default_factory=list)
    impacted_places: List[str] = Field(default_factory=list)
    impacted_equipment: List[str] = Field(default_factory=list)
    weather: Optional[str] = None
    resolution_resolved: Optional[bool] = None
    resolution_date: Optional[str] = None
    resolution_description: Optional[str] = None
    resolution_method: Optional[str] = None
    context: Optional[str] = None
    original_text: Optional[str] = Field(
        default=None,
        description="Verbatim source passage this logistics fact came from (provenance)",
    )
    paragraphs: List[int] = Field(default_factory=list)


class LogisticsExtractionList(BaseModel):
    """Wrapper for list of logistics extractions."""

    logistics: List[LogisticsExtraction] = Field(default_factory=list)


def _build_entity_index(
    output_root: Path,
    entity_type: str,
    id_field: str,
    name_field: str,
    nested_path: Optional[str] = None,
) -> Dict[str, str]:
    """Build entity name -> ID index.

    ``nested_path`` (dotted, e.g. "extracted_data.description") is read when the top-level
    ``name_field`` is absent — needed for weather, whose human description is stored under
    ``extracted_data.description`` (NOT a top-level ``description``). Without it the weather index
    was ALWAYS empty, so the logistics weather-impact link never fired.
    """
    entity_dir = output_root / entity_type
    if not entity_dir.exists():
        return {}

    index: Dict[str, str] = {}
    for json_file in entity_dir.glob("*.json"):
        if json_file.name in ["index.json", "duplicate_report.json"]:
            continue
        _index_one_file(json_file, id_field, name_field, nested_path, index)

    if not index:
        observe(
            "logistics",
            "entity_index_empty",
            status="ok",
            entity=entity_type,
            name_field=name_field,
            nested=(nested_path or "-"),
        )
    return index


def _index_one_file(json_file, id_field, name_field, nested_path, index) -> None:
    """Read one entity file and add its (name -> id) to ``index`` (fail-safe skip on error)."""
    try:
        with open(json_file, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:  # noqa: BLE001
        logger.debug("Skipping %s: %s", json_file.name, e)
        return
    if not isinstance(
        data, dict
    ):  # a non-dict top-level file -> skip (don't abort the build)
        return
    entity_id = data.get(id_field)
    name = data.get(name_field) or (
        _nested_get(data, nested_path) if nested_path else None
    )
    if entity_id and name:
        index[name] = entity_id


def _nested_get(d, dotted):
    """Read a dotted nested key from a dict (e.g. 'extracted_data.description'); None if absent."""
    cur = d
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _get_sub_event_text(sub_event: Dict[str, Any]) -> str:
    """Extract text from a sub-event."""
    text = sub_event.get("text", "")
    if not text and "Sub-event_fulltext" in sub_event:
        fulltext = sub_event["Sub-event_fulltext"]
        if isinstance(fulltext, dict):
            text = "\n\n".join(fulltext.values())
        else:
            text = str(fulltext)
    return text


def _batch_extract_logistics(
    sub_events: List[Dict[str, Any]],
    grok_client: GrokClient,
    chunk_size: int = 10,
) -> Dict[str, List[LogisticsExtraction]]:
    """Extract logistics from sub-events, chunked for large chapters.

    Returns dict mapping sub_event_id → list of LogisticsExtraction.
    """
    # Build sub-event texts
    relevant = []
    for se in sub_events:
        text = _get_sub_event_text(se)
        if text:
            relevant.append((se.get("Sub-eventID", ""), text))

    if not relevant:
        return {}

    # Chunk to avoid truncation on large chapters
    chunks = [relevant[i : i + chunk_size] for i in range(0, len(relevant), chunk_size)]

    from src.extraction.windows import own_answer
    from src.utils.chunked_extract import extract_with_chunk_halving

    def _ask(chunk):
        found = _extract_logistics_chunk(chunk, grok_client)
        # a one-block request's answer is all that block's, whatever key Grok echoes
        return own_answer(chunk[0][0], found, "logistics") if len(chunk) == 1 else found

    return extract_with_chunk_halving(chunks, _ask, "logistics")


def _extract_logistics_chunk(
    relevant: list, grok_client: GrokClient
) -> Dict[str, List[LogisticsExtraction]]:
    """Extract logistics for a chunk of sub-events."""
    sub_event_block = "\n\n".join(
        f"--- Sub-event [{seid}] ---\n{text}" for seid, text in relevant
    )

    prompt = f"""Extract logistics issues from these WWII historical sub-events.

{sub_event_block}

Look for:
1. Supply problems: shortages, delays, disruptions (fuel, ammunition, food, equipment)
2. Transportation issues: damaged roads/rails, vehicle losses, movement restrictions
3. Capacity constraints: port limits, beach capacity, force level restrictions

For each issue found, extract ALL of these fields:
- type: supply_shortage, supply_excess, delivery_delay, transport_disruption, capacity_constraint, production_delay
- category: ammunition, fuel, food, medical, equipment, personnel, general
- description: detailed description of the problem
- severity: critical, high, medium, low
- date_start, date_end: ISO dates (YYYY-MM-DD) if mentioned
- delivery_method: sea_transport, air_delivery, ground_transport, rail, pipeline, mixed (if applicable)
- status: unresolved, in_progress, resolved, worsened
- quantity: {{"required": number, "available": number, "unit": "string", "shortage": number}} (if numbers mentioned)
- impacted_organizations: list of military unit/organization names affected
- impacted_people: list of person names involved (commanders, officers)
- impacted_places: list of place names where the issue occurred or was felt (cities, ports, beaches, roads)
- impacted_equipment: list of equipment types affected
- weather: description of weather impact if relevant
- resolution_resolved: true/false if resolution mentioned
- resolution_date: ISO date of resolution
- resolution_description: how it was resolved
- resolution_method: air_delivery, sea_transport, ground_transport, reallocation, local_procurement, rationing, substitution
- context: one-sentence summary of the logistics issue in context
- paragraphs: list of paragraph numbers where this issue is mentioned

Return JSON object keyed by sub-event ID:
{{"<Sub-eventID>": {{"logistics": [<items>]}}, ...}}
Return empty logistics arrays for sub-events with no issues."""

    try:
        from src.utils.prompt_loader import render_prompt as _rp

        prompt = _rp("logistics", sub_event_block=sub_event_block)
    except (
        Exception
    ) as e:  # noqa: BLE001 - never call the API with an unrendered prompt
        # A prompt-build failure (template drift / missing var) must NOT fall through to the API
        # with the raw unrendered f-string (which yields garbage/empty that reads as "0 logistics").
        observe_error(
            "logistics",
            "prompt_build_failed",
            err=type(e).__name__,
            detail=str(e)[:120],
            note="returning {} with no API call; the logistics prompt template is broken "
            "(drift or a missing variable): fix it and re-run logistics",
        )
        return {}

    try:
        response = grok_client.extract_json(
            prompt=prompt,
            use_cache=True,
            cache_type="logistics",
        )
    except BatchModeCollecting:
        raise  # collect pass: propagate so the event is NOT marked processed
    except GrokTruncationError:
        # Propagate to extract_with_chunk_halving (recursive halving, #488) instead of swallowing
        # to {} (which dropped the whole chunk on truncation).
        observe_warn("logistics", "truncated", note="propagating to chunk halver")
        raise
    except Exception as e:
        logger.error("Batch logistics extraction failed: %s", e)
        return {}

    return _parse_logistics_response(response)


def _parse_logistics_response(
    response: Any,
) -> Dict[str, List[LogisticsExtraction]]:
    """Parse and validate batched logistics response."""
    if not isinstance(response, dict):
        return {}
    result: Dict[str, List[LogisticsExtraction]] = {}
    received = 0
    kept = 0
    for seid, data in response.items():
        # Accept BOTH shapes the LLM may return: a bare list of items, OR a
        # {"logistics": [...]} wrapper. Requiring the wrapper silently dropped bare-list
        # responses (a cause of logistics persisting 0 despite a successful batch).
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = data.get("logistics", [])
        else:
            items = []
        received += len(items)
        validated = []
        for item in items:
            parsed = _validate_logistics_item(item)
            if parsed is not None:
                validated.append(parsed)
        kept += len(validated)
        if validated:
            result[seid] = validated
    # De-swallow the per-item drops (empty/unusable item skips logged at DEBUG below): a systematic
    # schema drift that drops every item reads as a benign 0. Count the gap and surface it LOUD
    # when dropped>0. Control flow unchanged; fail-safe (never raises).
    dropped = received - kept
    if dropped > 0:
        observe(
            "logistics",
            "items_dropped",
            status="warn",
            dropped=dropped,
            received=received,
            kept=kept,
        )
    return result


def _normalize_logistics_shape(item: Dict[str, Any]) -> Dict[str, Any]:
    """Map the prompt's emitted SHAPE onto the LogisticsExtraction model (XChannel-8 2026-10-30:
    prompts/logistics.yaml emits impacted_* as lists of OBJECTS ([{"name":..}]) and uses field names
    date_string/weather_impact/paragraph_numbers, but the model wants impacted_* as List[str] and
    fields date_start/weather/paragraphs — so EVERY item failed validation (dropped=4 kept=0). This
    coerces the shape in place-safe (returns a new dict) so items validate. Resilient to either shape.
    """
    if not isinstance(item, dict):
        return item
    out = dict(item)

    def _names(v):
        # [{"name": "VII Corps", ...}] or ["VII Corps"] -> ["VII Corps"]
        if isinstance(v, list):
            names = []
            for x in v:
                if isinstance(x, dict):
                    nm = x.get("name") or x.get("unit") or x.get("place")
                    if nm:
                        names.append(str(nm))
                elif x:
                    names.append(str(x))
            return names
        return v

    for fld in (
        "impacted_organizations",
        "impacted_people",
        "impacted_places",
        "impacted_equipment",
    ):
        if fld in out:
            out[fld] = _names(out[fld])
    # field-name aliases the prompt uses vs the model's names (keep model's if already present)
    for src_k, dst_k in (
        ("date_string", "date_start"),
        ("weather_impact", "weather"),
        ("paragraph_numbers", "paragraphs"),
    ):
        if src_k in out and not out.get(dst_k):
            out[dst_k] = out.pop(src_k)
    quantity = out.get("quantity")
    if isinstance(quantity, dict) and "shortfall" in quantity:
        quantity = dict(quantity)
        quantity.setdefault("shortage", quantity.pop("shortfall"))
        out["quantity"] = quantity
    return out


def _coerce_logistics_item(
    item: Dict[str, Any], exc: Exception
) -> Optional[LogisticsExtraction]:
    """Best-effort: persist an item with real descriptive content by coercing enum defaults."""
    # Best-effort: an item with real descriptive content should persist even if it omits a
    # required enum field — coerce defaults (resolved specifics are enrichment, not gating).
    desc = str(item.get("description") or "").strip()
    if not desc:
        logger.debug("Skipping empty logistics item: %s", exc)
        return None
    try:
        return LogisticsExtraction.model_validate(
            {
                "type": item.get("type") or "capacity_constraint",
                "category": item.get("category") or "general",
                "description": desc,
                "severity": item.get("severity") or "medium",
                **{
                    k: v
                    for k, v in item.items()
                    if k not in ("type", "category", "description", "severity")
                },
            }
        )
    except Exception as e2:  # noqa: BLE001 - truly unusable
        logger.debug("Skipping unusable logistics item: %s", e2)
        return None


def _validate_logistics_item(item: Any) -> Optional[LogisticsExtraction]:
    """Validate one logistics item: require some descriptive content, try strict validation, then
    coerce required enum defaults rather than drop an item that has real content. Returns the
    LogisticsExtraction or None if unusable."""
    if not isinstance(item, dict):
        return None
    item = _normalize_logistics_shape(
        item
    )  # map prompt shape -> model shape (impacted_* names, field aliases)
    # Uniform floor: an empty description is not a usable logistics record.
    if not str(item.get("description") or "").strip():
        return None
    try:
        return LogisticsExtraction.model_validate(item)
    except Exception as e:
        return _coerce_logistics_item(item, e)


def _extract_logistics_with_llm(
    _event_data: Dict[str, Any],
    sub_event: Dict[str, Any],
    grok_client: GrokClient,
) -> Optional[List[LogisticsExtraction]]:
    """Extract logistics from sub-event using LLM."""
    # Get text from either 'text' field or 'Sub-event_fulltext' dictionary
    text = sub_event.get("text", "")
    if not text and "Sub-event_fulltext" in sub_event:
        # Combine all paragraphs into single text
        fulltext = sub_event["Sub-event_fulltext"]
        if isinstance(fulltext, dict):
            text = "\n\n".join(fulltext.values())
        else:
            text = str(fulltext)

    if not text:
        return None

    prompt = f"""Extract logistics issues from this WWII historical text.

Text:
{text}

Look for:
1. Supply problems: shortages, delays, disruptions (fuel, ammunition, food, equipment)
2. Transportation issues: damaged roads/rails, vehicle losses, movement restrictions
3. Capacity constraints: port limits, beach capacity, force level restrictions

For each issue found, extract:
- Type: supply_shortage, supply_excess, delivery_delay, transport_disruption, capacity_constraint, production_delay
- Category: fuel, ammunition, food, equipment, personnel, general
- Description: what the problem was
- Severity: critical, high, medium, low
- Organizations/units affected
- Dates if mentioned

Return JSON with "logistics" array. Extract ALL logistics issues mentioned, even if dates are unknown."""

    try:
        result = grok_client.extract_structured(
            prompt=prompt,
            schema=LogisticsExtractionList,  # Use wrapper model
            use_cache=True,
            cache_type="logistics",
        )
        # Extract the list from the wrapper
        if result and hasattr(result, "logistics") and result.logistics:
            logger.debug("LLM returned %d logistics issue(s)", len(result.logistics))
            return result.logistics if len(result.logistics) > 0 else None
        logger.debug("LLM returned empty logistics list")
        return None
    except Exception as e:
        logger.warning("LLM extraction failed: %s", e)
        return None


def _date_basis(extraction: LogisticsExtraction) -> Optional[str]:
    """ "stated" when the words the date comes from are in the fact's own quote; "model_context"
    when the model took them from elsewhere (unverified here: the deterministic context repair,
    logistics_repairs, may replace it with a date it can show the text for)."""
    source = " ".join(str(extraction.date_source or "").lower().split())
    if not source:
        return None
    quote = " ".join(str(extraction.original_text or "").lower().split())
    return "stated" if source in quote else "model_context"


def _build_temporal(
    extraction: LogisticsExtraction, dates_index: Dict[str, Any]
) -> TemporalInfo:
    """Build temporal object. DateID resolution is interval-aware (shared
    _resolve_date_link: exact date_start OR resolved-interval overlap), against the
    dict-of-dicts index from _build_date_id_lookup."""
    from src.extraction.weather_central import _resolve_date_link

    if not extraction.date_start:
        return TemporalInfo(
            date_start="unknown",
            date_end=None,
            date_type="unknown",
            DateID_start=None,
            DateID_end=None,
        )

    date_type = "range" if extraction.date_end else "specific"
    date_id_start, _ = _resolve_date_link(extraction.date_start, dates_index)
    date_id_end = None
    if extraction.date_end:
        date_id_end, _ = _resolve_date_link(extraction.date_end, dates_index)

    return TemporalInfo(
        date_start=extraction.date_start,
        date_end=extraction.date_end,
        date_type=date_type,
        DateID_start=date_id_start,
        DateID_end=date_id_end,
        date_basis=_date_basis(extraction),
        date_source_text=(extraction.date_source or None),
    )


def _link_people(
    names: List[str], people_index: Dict[str, str]
) -> List[Dict[str, Any]]:
    """People -> PersonID by exact name (people are exact-by-design across the codebase;
    fuzzy person-matching risks wrong-person links)."""
    out = []
    for name in names or []:
        pid = people_index.get(name) or people_index.get(name.lower())
        out.append({"PersonID": pid, "name": name, "impact_description": ""})
    return out


def _link_groups(names: List[str], groups_index: Any) -> List[Dict[str, Any]]:
    """Organizations -> PeopleGroupID via the shared resolver: the unit key for a numbered unit,
    the exact name or alias for an unnumbered group (no risky substring fallback).
    ``groups_index`` is ``(unit-key index, name index)``."""
    from src.extraction.group_resolver import resolve_group

    unit_keys, group_names = groups_index
    out = []
    for name in names or []:
        gid = resolve_group(name, unit_keys, group_names)
        out.append({"PeopleGroupID": gid, "group_name": name, "impact_description": ""})
    return out


def _link_places(
    names: List[str], places_index: Dict[str, str]
) -> List[Dict[str, Any]]:
    """Places -> PlaceID via the shared alias-aware matcher."""
    from src.extraction.weather_central import _match_place_id

    out = []
    for name in names or []:
        pid = _match_place_id(name, places_index)
        out.append({"PlaceID": pid, "place_name": name, "impact_description": ""})
    return out


def _link_equipment(
    names: List[str], equipment_index: Dict[str, str]
) -> List[Dict[str, Any]]:
    """Equipment -> EquipmentID via the shared disambiguator (canonical) + index."""
    from src.extraction.equipment_disambiguation import resolve_designation

    out = []
    for name in names or []:
        res = resolve_designation(name)
        canonical = (res or {}).get("canonical_name") or name
        eid = equipment_index.get(canonical.lower()) or equipment_index.get(
            name.lower()
        )
        out.append({"EquipmentID": eid, "common_name": name, "impact_description": ""})
    return out


def _build_weather_impact(
    weather_desc: Optional[str], severity: str, weather_index: Dict[str, str]
) -> Optional[Dict[str, Any]]:
    """Build weather impact if matching weather found.

    Matches the extraction's weather text to an indexed weather record by NORMALIZED EQUALITY (not a
    bare ``desc in weather_desc`` substring — a short index description like "rain" would falsely link
    to any text containing that word, attaching the wrong WeatherID). Normalization lowercases +
    collapses whitespace so trivial formatting differences still match.
    """
    if not weather_desc:
        return None

    def _norm(s: str) -> str:
        return " ".join((s or "").lower().split())

    target = _norm(weather_desc)
    if not target:
        return None
    for desc, weather_id in weather_index.items():
        nd = _norm(desc)
        if not nd:
            continue
        # Exact normalized match, or a WHOLE-phrase containment bounded by word edges (so "rain"
        # doesn't match "terrain" / "drainage"). Require the indexed desc to be reasonably specific
        # (>=4 chars) before allowing containment, so a 1-2 char key can't over-match.
        if nd == target or (
            len(nd) >= 4
            and re.search(rf"(?<![a-z0-9]){re.escape(nd)}(?![a-z0-9])", target)
        ):
            observe_info(
                "logistics", "weather_linked", weather_id=weather_id, desc=nd[:40]
            )
            return {
                "WeatherID": weather_id,
                "impact_description": weather_desc,
                "severity": severity,
            }
    observe_info(
        "logistics",
        "weather_unmatched",
        desc=target[:40],
        candidates=len(weather_index),
    )
    return None


def _build_resolution(extraction: LogisticsExtraction) -> Optional[Dict[str, Any]]:
    """Build resolution data if present."""
    if extraction.resolution_resolved is None:
        return None
    return {
        "resolved": extraction.resolution_resolved,
        "resolution_date": extraction.resolution_date,
        "resolution_description": extraction.resolution_description,
        "resolution_method": extraction.resolution_method,
    }


_POSITIVE_TYPES = {
    "supply_issue",
    "embarkation",
    "marshaling",
    "movement",
    "reinforcement",
    "resupply",
}


def _logistics_severity_default(extraction: "LogisticsExtraction") -> str:
    """Clamp severity; a ROUTINE/positive activity with no asserted problem defaults to 'low',
    not 'medium' (a successful supply/movement is not a medium-severity problem)."""
    default = (
        "low"
        if _clamp_enum(extraction.type, _VALID_TYPES, "supply_shortage")
        in _POSITIVE_TYPES
        else "medium"
    )
    return _clamp_enum(extraction.severity or default, _VALID_SEVERITIES, default)


def _build_logistics_data(
    extraction: LogisticsExtraction,
    event_data: Dict[str, Any],
    sub_event: Dict[str, Any],
    people_index: Dict[str, str],
    groups_index: Any,
    places_index: Dict[str, str],
    equipment_index: Dict[str, str],
    weather_index: Dict[str, str],
    dates_index: Dict[str, str],
) -> Dict[str, Any]:
    """Build complete logistics data structure."""
    data = {
        "LogisticsID": new_ulid(),
        "logistics_type": _clamp_enum(extraction.type, _VALID_TYPES, "supply_shortage"),
        "category": _clamp_enum(extraction.category, _VALID_CATEGORIES, "general"),
        "description": extraction.description,
        "severity": _logistics_severity_default(extraction),
        "original_text": extraction.original_text,
        "temporal": _build_temporal(extraction, dates_index).model_dump(
            exclude_none=True
        ),
        "delivery_method": extraction.delivery_method,
        "status": _clamp_enum(
            extraction.status or "unresolved", _VALID_STATUSES, "unresolved"
        ),
        "event_mentions": [
            {
                "EventID": event_data.get("EventID"),
                "Sub_eventID": sub_event.get("Sub-eventID"),
                "paragraph_numbers": extraction.paragraphs,
                "context": extraction.context or "",
            }
        ],
        "extracted_date": utc_now_iso(),
    }

    # Add optional fields
    if extraction.quantity:
        data["quantity"] = extraction.quantity.model_dump(exclude_none=True)
    if orgs := _link_groups(extraction.impacted_organizations, groups_index):
        data["impacted_organizations"] = orgs
    if people := _link_people(extraction.impacted_people, people_index):
        data["impacted_people"] = people
    if places := _link_places(extraction.impacted_places, places_index):
        data["impacted_places"] = places
    if equipment := _link_equipment(extraction.impacted_equipment, equipment_index):
        data["impacted_equipment"] = equipment
    if weather := _build_weather_impact(
        extraction.weather, extraction.severity, weather_index
    ):
        data["weather_impact"] = weather
    if resolution := _build_resolution(extraction):
        data["resolution"] = resolution

    return data


def _statement_key(
    sub_event_id: str,
    category: str,
    logistics_type: str,
    date_start: Optional[str],
    description: str,
    original_text: Optional[str],
) -> tuple:
    """A logistics record's identity: its statement (entity_records.mention_identity - the ONE
    statement rule) AND its claim. One quote holds several records ("lacking vehicles, supplies,
    ammunition" -> three shortages, each quoting the same sentence), so the same quote of the same
    sub-event is one record only for the same category, type and day. The same fields for a saved
    record and a new one."""
    from src.utils.entity_records import mention_identity

    statement = mention_identity(
        {
            "Sub_eventID": sub_event_id or "",
            "original_text": original_text,
            "category": category,
            "logistics_type": logistics_type,
            "date_start": date_start or "unknown",
            "description": description or "",
        }
    )
    return statement + (category, logistics_type, date_start or "unknown")


def _load_existing_keys(logistics_dir: Path) -> set:
    """Load dedup keys (``_statement_key``) from existing logistics files."""
    keys = set()
    for f in logistics_dir.glob("*.json"):
        if not is_record_file(f):
            continue
        try:
            d = json.loads(f.read_text())
            em = d.get("event_mentions", [{}])[0]
            keys.add(
                _statement_key(
                    em.get("Sub_eventID", ""),
                    d.get("category", ""),
                    d.get("logistics_type", ""),
                    d.get("temporal", {}).get("date_start"),
                    d.get("description", ""),
                    d.get("original_text"),
                )
            )
        except Exception:
            pass
    return keys


def _save_extraction(
    extraction, event, sub_event, indexes, logistics_dir, existing_keys
) -> bool:
    """Validate, dedup, and save a single logistics extraction. Returns True if saved."""
    sub_event_id = sub_event.get("Sub-eventID", "")
    dedup_key = _statement_key(
        sub_event_id,
        _clamp_enum(extraction.category, _VALID_CATEGORIES, "general"),
        _clamp_enum(extraction.type, _VALID_TYPES, "supply_shortage"),
        extraction.date_start,
        extraction.description,
        extraction.original_text,
    )
    if dedup_key in existing_keys:
        return False

    try:
        people_idx, groups_idx, places_idx, equip_idx, weather_idx, dates_idx = indexes
        data = _build_logistics_data(
            extraction,
            event,
            sub_event,
            people_idx,
            groups_idx,
            places_idx,
            equip_idx,
            weather_idx,
            dates_idx,
        )
        validated = Logistics.model_validate(data)

        date_str = (
            extraction.date_start.replace("-", "")
            if extraction.date_start
            else "UNKNOWN"
        )
        # date_start is UNTRUSTED LLM free-text (category/logistics_type are enum-clamped, but
        # date_str is not) and the cosmetic .replace('-','') does NOT strip '/' or '..' — route the
        # composed name through the shared path-traversal sanitizer + symlink-containment guard
        # (mirrors dates.py/weather_central.py/casualties.py; the one date-in-filename writer the
        # Pattern-3 campaign missed).
        from src.extraction.batch_parallel import (
            _contained_entity_path,
            _safe_entity_filename,
        )

        # the ULID's RANDOM tail, not its head: [:8] is the millisecond timestamp, so two records
        # of one answer got the same name and the second overwrote the first
        proposed = f"{data['category']}_{data['logistics_type']}_{date_str}_{data['LogisticsID'][-8:]}.json"
        filename = _safe_entity_filename(proposed, data["LogisticsID"])
        target = _contained_entity_path(logistics_dir, filename)
        if target is None:
            observe(
                "logistics",
                "filename_contained_fallback",
                status="warn",
                id=data["LogisticsID"],
            )
            filename = f"{data['LogisticsID']}.json"
            target = logistics_dir / filename
        from src.utils.file_lock import write_json_with_lock

        if not write_json_with_lock(target, validated.model_dump(exclude_none=True)):
            # refused by the schema guard (alerted centrally as update_refused): not written, so
            # not remembered as deduped (a later identical extraction may succeed once fixed)
            return False
        # Mark deduped ONLY after a confirmed write — adding before the write poisoned the key on a
        # validate/write failure, so a later identical extraction was silently dropped (data loss).
        existing_keys.add(dedup_key)
        logger.info("Extracted: %s", filename)
        return True
    except (BatchModeCollecting, NicknameTableError):
        raise  # hold the step (retried); never a dropped record. Grok run-stops are BaseException.
    except Exception as e:
        observe_warn_counted(
            "logistics",
            "save_failed",
            key=(type(e).__name__,),
            note="a logistics record failed validation or could not be written and was NOT "
            "saved; fix the error named and re-run Phase 2 logistics for the book",
            dedup_key=str(dedup_key)[:80],
            err=str(e)[:160],
        )
        return False


@for_chapter_book
def extract_logistics_from_event(
    event_file: Path,
    output_root: Path,
    grok_client: Optional[GrokClient] = None,
) -> Optional[Path]:
    """Extract logistics from event file."""
    if not grok_client:
        logger.warning("No Grok client provided, skipping logistics extraction")
        return None

    # Load event data
    try:
        with open(event_file, encoding="utf-8") as f:
            event_data = json.load(f)
    except Exception as e:
        logger.error("Failed to load event file: %s", e)
        return None

    # Build entity indexes via the SHARED libraries (not bespoke exact/substring matching).
    from src.extraction.group_resolver import (
        build_group_name_index,
        build_group_unitkey_index,
    )
    from src.extraction.places import _build_place_name_index
    from src.extraction.weather_central import _build_date_id_lookup
    from src.utils.entity_index import build_name_index

    people_index = build_name_index(output_root / "people", "PersonID", "name")
    # numbered units by unit key, unnumbered groups (SHAEF, OB WEST) by exact name
    groups_index = (
        build_group_unitkey_index(output_root / "people_groups"),
        build_group_name_index(output_root / "people_groups"),
    )
    places_index, _ = _build_place_name_index(output_root / "places")
    equipment_index = build_name_index(
        output_root / "equipment", "EquipmentID", "common_name"
    )
    weather_index = _build_entity_index(
        output_root,
        "weather",
        "WeatherID",
        "description",
        nested_path="extracted_data.description",
    )
    dates_index = _build_date_id_lookup(output_root / "dates")

    # Create output directory
    logistics_dir = output_root / "logistics"
    logistics_dir.mkdir(parents=True, exist_ok=True)

    # Get event data - handle both old and new formats
    if "Event" in event_data:
        # New format: {"Chapter": "...", "Event": {...}}
        event = event_data["Event"]
        sub_events = event.get("Sub-events", [])
    else:
        # Old format: {"EventID": "...", "Sub-events": [...]}
        event = event_data
        sub_events = event_data.get("Sub-events", [])

    extracted_count = 0

    logger.info("Processing %d sub-events for logistics extraction", len(sub_events))

    existing_keys = _load_existing_keys(logistics_dir)

    batch_results = _ask_logistics(event_file, event, sub_events, grok_client)

    indexes = (
        people_index,
        groups_index,
        places_index,
        equipment_index,
        weather_index,
        dates_index,
    )

    for sub_event in sub_events:
        sub_event_id = sub_event.get("Sub-eventID", "")
        extractions = batch_results.get(sub_event_id, [])
        if not extractions:
            continue

        logger.info(
            "Found %d logistics issue(s) in sub-event %s",
            len(extractions),
            sub_event_id[:8],
        )

        for extraction in extractions:
            if _save_extraction(
                extraction, event, sub_event, indexes, logistics_dir, existing_keys
            ):
                extracted_count += 1

    if extracted_count > 0:
        logger.info("Extracted %d logistics issue(s)", extracted_count)

    _observe_logistics_yield(event, event_data, sub_events, extracted_count)
    _rebuild_index(logistics_dir)
    # the answered chunks are saved above; a dropped chunk raises so the caller does not mark the
    # event processed for logistics (the next run retries it)
    from src.utils.chunked_extract import raise_if_dropped

    raise_if_dropped(batch_results, "logistics", event_file.name)
    return logistics_dir if extracted_count > 0 else None


def _ask_logistics(
    event_file: Path,
    event: Dict[str, Any],
    sub_events: List[Dict[str, Any]],
    grok_client: GrokClient,
) -> Dict[str, List[LogisticsExtraction]]:
    """{real Sub-eventID: logistics statements} ({} when nothing could be asked - said where).

    Discovery in the chapter's paragraph windows of the parsed text (src/extraction/windows): one
    window per request, the raw text only, each statement attributed to the REAL sub-event holding
    its quote. Without a parsed file: the sub-events, as before."""
    from src.extraction import windows

    wev = windows.window_event_for(event_file, windows.window_size())
    if wev is None:
        return _batch_extract_logistics(sub_events, grok_client)
    real = {"Event": event}
    if windows.unusable(wev, real, "logistics"):
        return {}
    found = _batch_extract_logistics(
        wev["Event"]["Sub-events"], grok_client, chunk_size=1
    )
    from src.utils.chunked_extract import carry_dropped

    return carry_dropped(found, windows.attribute_found(found, wev, real, "logistics"))


def _observe_logistics_yield(event, event_data, sub_events, extracted_count) -> None:
    """Emit the logistics expected-yield baseline (fail-safe)."""
    observe_yield(
        "logistics",
        (event.get("EventID") if isinstance(event, dict) else "") or "?",
        len(sub_events),
        count_nonempty_fulltext(event_data),
        extracted_count,
    )


def _rebuild_index(logistics_dir: Path) -> None:
    """Build index.json mapping key → filename."""
    index: Dict[str, str] = {}
    for f in sorted(logistics_dir.glob("*.json")):
        if not is_record_file(f):
            continue
        # Key on the FULL stem (includes the unique LogisticsID[-8:] suffix). Stripping the ULID
        # (rsplit('_',1)[0]) collapsed DISTINCT sub-events that share category_type_date into one
        # index entry, so only the last survived -> the rest were unreachable via the index.
        key = f.stem
        if key in index:
            observe(
                "logistics",
                "index_key_collision",
                status="warn",
                key=key,
                existing=index[key],
                new=f.name,
            )
        index[key] = f.name
    with open(logistics_dir / "index.json", "w", encoding="utf-8") as fh:
        json.dump(index, fh, indent=2)

"""Weather extraction with central repository and API integration."""

import logging
import math
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from src.extraction._entity_common import (
    load_book_metadata,
    load_json_index,
    event_registry_key,
    is_event_processed,
    load_processed_registry,
    persist_index,
    save_processed_registry,
)
from src.extraction.weather_context import (
    alert_needs_date,
    prune_review,
    context_for_event,
    write_review,
)
from src.extraction.weather_text import fill_text_fields, record_fields
from src.extraction.starvation_signal import note_empty_fulltext_skip
from src.grok_client import (
    BatchModeCollecting,
    GrokClient,
    GrokTruncationError,
    for_chapter_book,
)
from src.utils.entity_records import add_event_mention, is_record_file
from src.utils.file_lock import write_json_with_lock
from src.utils.ids import new_ulid
from src.utils.json_io import RAISE, read_json
from src.utils.json_validator import fix_invalid_ulids
from src.utils.observe import observe, observe_error, observe_warn, observe_warn_counted
from src.utils.prompt_loader import get_system_prompt
from src.utils.yield_observer import observe_extraction

logger = logging.getLogger(__name__)

# Schema version this module targets — derived from the central per-entity map.
from src.schemas import entity_version as _entity_version

SCHEMA_TARGET = _entity_version("weather")


class WeatherMention(BaseModel):
    """Weather mention from document."""

    place_name: str = Field(description="Place name")
    date: str = Field(description="ISO date YYYY-MM-DD")
    weather_description: str = Field(description="Weather description")
    temperature: Optional[float] = Field(default=None, description="Temperature value")
    temperature_unit: Optional[str] = Field(
        default=None, description="celsius or fahrenheit"
    )
    measurement_system: Optional[str] = Field(
        default=None, description="metric or imperial"
    )
    notable_impact: Optional[str] = Field(
        default=None, description="Impact on operations"
    )
    original_text: str = Field(description="Exact text from document")


class WeatherOutput(BaseModel):
    """Weather extraction output."""

    Event_Name: str = Field(description="Event name")
    EventID: str = Field(description="26-character ULID")
    Sub_event_Name: str = Field(description="Sub-event name", alias="Sub-event_Name")
    Sub_eventID: str = Field(description="26-character ULID", alias="Sub-eventID")
    Weather_Mentions: List[WeatherMention] = Field(description="Weather mentions")

    model_config = ConfigDict(populate_by_name=True)


def _is_valid_weather_mention(mention: dict) -> tuple[bool, str]:
    """Check if weather mention is valid. Returns (is_valid, reason)."""
    if not isinstance(mention, dict):
        return False, "not a dict"

    if not mention.get("date"):
        return False, f"null date: {mention.get('original_text', 'unknown')}"

    # Check for exact date (YYYY-MM-DD format)
    date_str = mention.get("date", "")
    if not date_str or len(date_str) != 10 or date_str.count("-") != 2:
        return False, f"approximate date: {date_str}"

    if not mention.get("weather_description"):
        return False, "null description"

    if not mention.get("original_text") and mention.get("quote_status") != "unquoted":
        return False, "null original_text"

    return True, ""


def _filter_invalid_weather(data: Dict[str, Any]) -> Dict[str, Any]:
    """Remove weather mentions with missing required fields or approximate dates."""
    if "Weather_Mentions" in data and isinstance(data["Weather_Mentions"], list):
        original_count = len(data["Weather_Mentions"])
        valid_weather = []

        for mention in data["Weather_Mentions"]:
            is_valid, reason = _is_valid_weather_mention(mention)
            if is_valid:
                valid_weather.append(mention)
            else:
                logger.warning("  Filtered weather mention with %s", reason)

        filtered_count = original_count - len(valid_weather)
        if filtered_count > 0:
            logger.info("  Filtered %d invalid weather mention(s)", filtered_count)

        data["Weather_Mentions"] = valid_weather
    return data


_EXACT_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _exact_date(value: Any) -> str:
    """A YYYY-MM-DD date, or "" (undated) for null / approximate / placeholder values."""
    text = str(value or "").strip()
    return text if _EXACT_DATE.fullmatch(text) else ""


@lru_cache(maxsize=5000)
def _normalize_weather_key(date: str, place_name: str) -> str:
    """Create normalized key for weather lookup."""
    return f"{date}_{place_name.replace(' ', '_')}"


def _normalize_temp_unit(unit: Optional[str]) -> Optional[str]:
    """Normalize a temperature unit to the schema enum C/F (null if unknown/absent).
    The LLM/prompt may emit 'celsius'/'fahrenheit'; the schema requires 'C'/'F'/null."""
    if not unit:
        return None
    u = str(unit).strip().lower()
    if u in ("c", "celsius", "centigrade", "°c"):
        return "C"
    if u in ("f", "fahrenheit", "°f"):
        return "F"
    return None


def _normalize_precip_unit(unit: Optional[str]) -> Optional[str]:
    """Narrative precipitation unit -> schema enum in/cm/mm (null if unknown)."""
    if not unit:
        return None
    u = str(unit).strip().lower()
    if u in ("in", "inch", "inches", '"'):
        return "in"
    if u in ("cm", "centimeter", "centimeters", "centimetre", "centimetres"):
        return "cm"
    if u in ("mm", "millimeter", "millimeters", "millimetre", "millimetres"):
        return "mm"
    return None


def _normalize_precip_type(ptype: Optional[str]) -> Optional[str]:
    """Narrative precipitation type -> schema enum (null if unknown)."""
    if not ptype:
        return None
    t = str(ptype).strip().lower()
    if t in ("snow", "snowfall", "snowing"):
        return "snow"
    if t in ("rain", "rainfall", "raining"):
        return "rain"
    if t in ("sleet",):
        return "sleet"
    if t in ("hail",):
        return "hail"
    if t in ("mixed", "wintry mix", "rain and snow"):
        return "mixed"
    return None


def date_records(dates_dir: Path) -> List[Dict[str, Any]]:
    """The Date entities of ``dates_dir`` that have a ``date_start`` and a DateID, in file order
    (sorted). An unreadable one is one counted warning with the action and is skipped.
    """
    out: List[Dict[str, Any]] = []
    if not dates_dir.exists():
        return out
    for f in sorted(dates_dir.glob("*.json")):
        if not is_record_file(f):
            continue
        try:
            data = read_json(f, default=None, on_corrupt=RAISE)
        except (OSError, ValueError, RecursionError) as e:
            observe_warn_counted(
                "weather",
                "date_record_unreadable",
                key=(type(e).__name__,),
                note="a date record cannot be read, so weather mentions on it carry no DateID; "
                "fix or restore that file in output/dates and re-run Phase 2 weather",
                file=f.name,
                err=type(e).__name__,
            )
            continue
        if isinstance(data, dict) and data.get("date_start") and data.get("DateID"):
            out.append(data)  # None: merged away since the listing
    return out


def _lookup_of(records: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """date_start -> {DateID, resolved_earliest, resolved_latest, time_source} of Date entities
    (for the same start, the last in file order)."""
    return {
        d["date_start"]: {
            "DateID": d["DateID"],
            "resolved_earliest": d.get("resolved_earliest"),
            "resolved_latest": d.get("resolved_latest"),
            "time_source": d.get("time_source"),
        }
        for d in records
    }


def _build_date_id_lookup(dates_dir: Path) -> Dict[str, Dict[str, Any]]:
    """Build date_start -> {DateID, resolved_earliest, resolved_latest, time_source} from
    the dates directory. Carries the resolved interval + time_source so weather can link to
    a date even when its own date isn't an exact string match (interval overlap)."""
    return _lookup_of(date_records(dates_dir))


def _narrowest_covering(
    date: str, date_lookup: Dict[str, Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    from datetime import datetime

    best: Optional[tuple] = None
    for rec in date_lookup.values():
        lo, hi = rec.get("resolved_earliest"), rec.get("resolved_latest")
        if not (lo and hi and lo[:10] <= date <= hi[:10]):
            continue
        try:
            width = (
                datetime.fromisoformat(hi[:19]) - datetime.fromisoformat(lo[:19])
            ).total_seconds()
        except ValueError:
            width = float("inf")
        key = (width, str(rec["DateID"]))
        if best is None or key < best[0]:
            best = (key, rec)
    return best[1] if best else None


def resolve_date_match(
    date: str, date_lookup: Dict[str, Dict[str, Any]]
) -> tuple[Optional[str], Optional[str], bool]:
    """``(DateID, time_source, exact)`` of a weather date: the Date entity whose ``date_start`` is
    that day (``exact``), else the NARROWEST one whose resolved interval contains it (ties: lowest
    DateID, so the answer never depends on file order). ``(None, None, False)`` when none.
    """
    hit = date_lookup.get(date)
    if hit:
        return hit["DateID"], hit.get("time_source"), True
    rec = _narrowest_covering(date, date_lookup)
    if rec:
        return rec["DateID"], rec.get("time_source"), False
    return None, None, False


def _resolve_date_link(
    date: str, date_lookup: Dict[str, Dict[str, Any]]
) -> tuple[Optional[str], Optional[str]]:
    """Resolve a weather date to (DateID, time_source): see ``resolve_date_match``."""
    date_id, clock, _exact = resolve_date_match(date, date_lookup)
    return date_id, clock


def _lookup_coordinates(
    place_name: str, places_dir: Path
) -> tuple[Optional[float], Optional[float], Optional[str], Optional[str]]:
    """Resolve a weather mention's place to (latitude, longitude, PlaceID, country) using
    the places subsystem's OWN alias-aware index (current_name + every alias), with
    conservative name matching (exact -> whole-word containment -> SequenceMatcher >= 0.88).

    Returns (None, None, None, None) when unresolved — NOT (0.0, 0.0) placeholders and NOT
    an LLM-echoed id taken as a PlaceID (the PlaceID always comes from the places index).
    Geo is owned by the places subsystem; weather only links to its PlaceID.
    """
    if not places_dir.exists() or not place_name:
        return None, None, None, None
    try:
        from src.extraction.places import _build_place_name_index

        name_to_id, file_data = _build_place_name_index(places_dir)
    except Exception as e:  # noqa: BLE001 - places unavailable
        observe_error(
            "weather",
            "place_index_failed",
            note="the places index could not be built, so weather is written WITHOUT PlaceIDs; "
            "fix output/places and re-run Phase 2 weather for the book",
            err=type(e).__name__,
        )
        return None, None, None, None

    pid = _match_place_id(place_name, name_to_id)
    if not pid:
        return None, None, None, None
    # pull coords/country from the matched place record
    for data in file_data.values():
        if data.get("PlaceID") == pid:
            coords = data.get("coordinates") or {}
            lat = coords.get("latitude")
            lon = coords.get("longitude")
            # treat 0.0/0.0 placeholder in a place record as "not yet geocoded"
            if lat in (None, 0.0) and lon in (None, 0.0):
                lat = lon = None
            return lat, lon, pid, data.get("country")
    return None, None, pid, None


def _match_place_id(place_name: str, name_to_id: Dict[str, str]) -> Optional[str]:
    """Conservative resolve of a place name to a PlaceID (exact -> whole-word containment
    (longest) -> SequenceMatcher >= 0.88). No naive substring; avoids 'Paris' in 'Parisot'.
    """
    import re as _re
    from difflib import SequenceMatcher

    key = place_name.lower().strip()
    if key in name_to_id:
        return name_to_id[key]
    best_contained, best_len = None, 0
    for name, pid in name_to_id.items():
        if (
            len(name) >= 4
            and len(name) > best_len
            and _re.search(rf"\b{_re.escape(name)}\b", key)
        ):
            best_len, best_contained = len(name), pid
    if best_contained:
        return best_contained
    best, best_ratio = None, 0.0
    for name, pid in name_to_id.items():
        r = SequenceMatcher(None, key, name).ratio()
        if r > best_ratio:
            best_ratio, best = r, pid
    return best if best_ratio >= 0.88 else None


def _update_existing_weather(
    weather_file: Path,
    weather_data: dict,
    mention: Dict[str, Any],
    place_name: str,
    places_dir: Path,
) -> bool:
    """Update existing weather file if needed. Returns True if updated (written)."""
    import copy

    from src.utils.record_delta import persist_delta

    snapshot = copy.deepcopy(weather_data)
    if _maybe_update_coordinates(
        weather_data, mention, place_name, places_dir, weather_file
    ):
        # only what this step changed, onto the CURRENT record: a mention another writer added
        # meanwhile must survive; False = refused (alerted)
        return persist_delta(
            weather_file, snapshot, weather_data, weather_file.parent.name
        )
    return False


def _maybe_update_coordinates(
    weather_data: dict,
    mention: Dict[str, Any],
    place_name: str,
    places_dir: Path,
    weather_file: Path,
) -> bool:
    """Update coordinates if missing. Returns True if updated."""
    loc = weather_data["location"]
    if _has_coords(loc.get("latitude"), loc.get("longitude")):
        return False
    latitude, longitude, place_id, _country = _lookup_coordinates(
        place_name, places_dir
    )
    if not _has_coords(latitude, longitude):
        # still record a resolved PlaceID even if coords aren't geocoded yet
        if place_id and not loc.get("PlaceID"):
            loc["PlaceID"] = place_id
            return True
        return False
    loc["latitude"] = latitude
    loc["longitude"] = longitude
    loc["PlaceID"] = place_id
    logger.info("    Updated coordinates for %s", weather_file.name)
    return True


def _has_coords(lat, lon) -> bool:
    """True only for real (non-null, non-0.0-sentinel) coordinates."""
    if (
        lat is None or lon is None
    ):  # a half-set pair is not a coordinate (never sent as "None")
        return False
    return not (lat == 0.0 and lon == 0.0)


def _weather_path(
    weather_dir: Path, weather_id: str, date: str, place_name: str, named_by_id: bool
) -> tuple[Path, str]:
    """(file, file name) of a new weather record. ``named_by_id`` (a deterministic WeatherID): the
    name is the id alone, so the same record is the same file however the place was spelled this
    time, and a file an interrupted run left is found. Otherwise date + place + the id's random
    tail (records are located only through index.json, never by recomputing the name).
    """
    from src.extraction.batch_parallel import (
        _contained_entity_path,
        _safe_entity_filename,
    )

    if named_by_id:
        return weather_dir / f"{weather_id}.json", f"{weather_id}.json"
    safe_date = (date or "undated").replace("-", "")
    safe_place = (place_name or "unknown").replace(" ", "_").replace(",", "")
    # place_name is UNTRUSTED (LLM-extracted) — a '/' or '..' survives the .replace() above and would
    # escape weather_dir. Route the composed name through the shared path-traversal sanitizer +
    # symlink-containment guard (same discipline as the other entity writers).
    # The ULID RANDOM tail, not its timestamp prefix: two records for the same place and date
    # created in the same millisecond (observed + forecast) got the same name and one overwrote the
    # other.
    proposed = f"{safe_date}_{safe_place}_{weather_id[-8:]}.json"
    filename = _safe_entity_filename(proposed, weather_id)
    weather_file = _contained_entity_path(weather_dir, filename)
    if weather_file is None:
        # Containment blocked (symlink escape) — fall back to a pure-ULID name under the dir.
        observe_warn(
            "weather",
            "filename_contained_fallback",
            place=str(place_name)[:60],
            weather_id=weather_id,
            note="matched by a contained file name, not an exact one; check the weather index",
        )
        filename = f"{weather_id}.json"
        weather_file = weather_dir / filename
    return weather_file, filename


def _create_new_weather_file(
    mention: Dict[str, Any],
    date: str,
    place_name: str,
    weather_dir: Path,
    places_dir: Path,
    weather_key: Optional[str] = None,
) -> Optional[tuple[Path, str]]:
    """Create new weather file. Returns (weather_file, filename), or None when the schema guard
    refused the record (nothing is written; the caller must not index it).

    The WeatherID is derived from ``weather_key`` (the dedup key) when given, so a re-run finds
    the file an earlier, interrupted run made: a file that already exists is adopted, never
    overwritten (it may hold mentions)."""
    from src.utils.deterministic_ids import weather_id as _weather_id

    weather_id = _weather_id(weather_key) if weather_key else new_ulid()
    weather_file, filename = _weather_path(
        weather_dir, weather_id, date, place_name, named_by_id=bool(weather_key)
    )

    if weather_key and weather_file.exists():
        logger.info("    Adopted weather file left by an earlier run: %s", filename)
        return weather_file, filename

    # Look up coordinates
    latitude, longitude, place_id, _country = _lookup_coordinates(
        place_name, places_dir
    )

    # The date and its Date entity were settled by ``_settle_date`` (a record without one is never
    # created). time_source / altitude are set with the first statement (``_add_event_mention``):
    # the date record's time_source is NOT copied (it labels another sentence).
    weather_data: Dict[str, Any] = {
        "WeatherID": weather_id,
        "date": date,
        "date_end": mention.get("date_end"),
        "DateID": mention["DateID"],
        "date_basis": mention.get("date_basis"),
        "date_source_text": mention.get("date_source_text"),
        "forecast_for": mention.get("forecast_for"),
        "time_source": None,
        "location": {
            "place_name": place_name,
            "PlaceID": place_id,
            "place_basis": mention.get("place_basis")
            or ("stated" if place_id else None),
            "latitude": latitude,
            "longitude": longitude,
        },
        "source_type": "extracted",
        "extracted_data": None,
        "observations": None,
        "event_mentions": [],
    }

    if not write_json_with_lock(weather_file, weather_data, entity="weather"):
        return (
            None  # refused (central update_refused alert): not created, so not indexed
        )
    logger.info("    Created weather file: %s", filename)

    return weather_file, filename


def _weather_keys(
    mention: Dict[str, Any],
    date: str,
    place_name: str,
    places_dir: Path,
    event_id: str,
) -> tuple:
    """(legacy name key, canonical key) of a weather statement."""
    # Dedup key: prefer the CANONICAL PlaceID (so 'Saint-Lô' / 'St Lo' / an alias collapse
    # to ONE weather file per place+date); fall back to the normalized name when the place
    # can't be resolved. Index entries created before this used the name key — tolerate
    # both on lookup.
    _lat, _lon, place_id, _c = _lookup_coordinates(place_name, places_dir)
    if mention.get("date_end"):
        date = (
            f"{date}_to_{mention['date_end']}"  # a context range is not its first day
        )
    name_key = _normalize_weather_key(date, place_name)
    weather_key = f"{date}_pid_{place_id}" if place_id else name_key
    if not place_id and not place_name and event_id:
        # statements of DIFFERENT events that name no place never share one record (its
        # extracted_data would describe an arbitrary one of them)
        name_key, weather_key = (
            f"{name_key}_ev_{event_id}",
            f"{weather_key}_ev_{event_id}",
        )
    kind = _observation_type(mention.get("observation_type"))
    if kind != "observed":
        # observed keys are unchanged (existing records); others get their own record
        name_key, weather_key = f"{name_key}_{kind}", f"{weather_key}_{kind}"
    return name_key, weather_key


def _update_weather_record(
    weather_file: Path,
    mention: Dict[str, Any],
    place_name: str,
    places_dir: Path,
) -> None:
    """Add a statement to an indexed weather record (an unreadable one raises; the per-event
    handler counts it; a missing one too)."""
    weather_data = read_json(weather_file, default=None, on_corrupt=RAISE)
    if weather_data is None:
        raise FileNotFoundError(
            f"weather record {weather_file.name} is in the index but missing"
        )
    # Read the historical record under this module's schema contract: a FUTURE-schema
    # record is skipped gracefully (code not built for it); older records update
    # best-effort (upgrade case-by-case if registered).
    from src.schemas.schema_contract import read_for_update

    weather_data, skip = read_for_update(
        weather_data, SCHEMA_TARGET, logger, weather_file.name
    )
    if not skip:
        _update_existing_weather(
            weather_file, weather_data, mention, place_name, places_dir
        )


def _find_or_create_weather(
    mention: Dict[str, Any],
    weather_dir: Path,
    index: Dict[str, str],
    places_dir: Path,
    event_id: str = "",
) -> Optional[Path]:
    """Find existing weather file or create new one, updating if needed. The index entry of a
    new record is saved at once (``persist_index``, read back), so a crash later in the run cannot
    leave the file without its index entry. None when the schema guard refused a new record.
    """
    # settled by ``_settle_date``: an exact day, or the start of a context range (YYYY-MM-DD / YYYY-MM)
    date = str(mention.get("date") or "")
    if not mention.get("DateID"):
        raise ValueError(
            "a weather record is never made without its date (_settle_date)"
        )
    place_name = _clean_text(mention.get("place_name")) or ""

    name_key, weather_key = _weather_keys(
        mention, date, place_name, places_dir, event_id
    )

    # Check if file exists (canonical key, then legacy name key)
    existing_key = (
        weather_key
        if weather_key in index
        else (name_key if name_key in index else None)
    )
    if existing_key:
        # keep both keys pointing at the survivor (so later aliases find it)
        if weather_key not in index:
            index[weather_key] = index[existing_key]
            persist_index(weather_dir / "index.json", {weather_key: index[weather_key]})
        weather_file = weather_dir / index[existing_key]
        _update_weather_record(weather_file, mention, place_name, places_dir)
        return weather_file

    # Create new weather file
    created = _create_new_weather_file(
        mention,
        date,
        place_name,
        weather_dir,
        places_dir,
        weather_key=weather_key,
    )
    if created is None:
        return None
    weather_file, filename = created
    index[weather_key] = filename
    persist_index(weather_dir / "index.json", {weather_key: filename})
    return weather_file


def _extracted_data(mention: Dict[str, Any], book: str, author: str) -> Dict[str, Any]:
    """The record's extracted_data from its first mention. Specifics (temperature,
    precipitation, wind numbers) are populated ONLY when the SOURCE TEXT states them - the prompt
    forbids inferring numbers; unstated values come from the weather APIs (api_data)."""
    return {
        "description": mention.get("weather_description", ""),
        "temperature": _stated_number(mention.get("temperature"), allow_negative=True),
        "temperature_unit": _normalize_temp_unit(mention.get("temperature_unit")),
        "temperature_text": _clean_text(mention.get("temperature_text")),
        "measurement_system": mention.get("measurement_system") or None,
        "precipitation_text": _clean_text(mention.get("precipitation_text")),
        "precipitation_amount": _stated_number(mention.get("precipitation_amount")),
        "precipitation_unit": _normalize_precip_unit(mention.get("precipitation_unit")),
        "precipitation_type": _normalize_precip_type(mention.get("precipitation_type")),
        "notable_impact": _clean_text(mention.get("notable_impact")),
        "original_text": mention.get("original_text") or None,
        "book": book,
        "author": author,
        "observation_type": _observation_type(mention.get("observation_type")),
        **_quote_provenance(mention),
        **_condition_fields(mention),
    }


def _quote_provenance(mention: Dict[str, Any]) -> Dict[str, Any]:
    """``quote_status`` / ``window`` of an unquoted mention (windows.settle_item): the record says
    its original_text is absent and the paragraph range it was found in. {} for a quoted one.
    """
    if mention.get("quote_status") != "unquoted":
        return {}
    return {"quote_status": "unquoted", "window": mention.get("window")}


def _mention_statement(mention: Dict[str, Any]) -> Dict[str, Any]:
    """This mention's OWN statement, kept on its event_mention (extracted_data holds only the
    record's first one)."""
    return {
        "weather_description": mention.get("weather_description") or None,
        "original_text": mention.get("original_text") or None,
        "observation_type": _observation_type(mention.get("observation_type")),
        "temperature_text": _clean_text(mention.get("temperature_text")),
        **_quote_provenance(mention),
        **_condition_fields(mention),
    }


def _add_event_mention(
    weather_file: Path,
    mention: Dict[str, Any],
    event_name: str,
    event_id: str,
    sub_event_name: str,
    sub_event_id: str,
    book: str,
    author: str,
    series: str,
) -> None:
    """Add event mention and extracted data to weather file."""

    def _add_extracted(weather_data: Dict[str, Any]) -> None:
        # Add extracted data if not present. Specifics (temperature, precipitation
        # amount/unit/type) are populated ONLY when the SOURCE TEXT states them - the
        # prompt forbids inferring/inventing numbers. Unstated quantitative values come
        # from the weather providers in `observations` (Phase 3, every provider's answer).
        if not weather_data.get("extracted_data"):
            weather_data["extracted_data"] = _extracted_data(mention, book, author)
            # whose clock / how high: from THIS statement's words and the source's side (Phase 3
            # re-derives it with the linked units: weather_repairs)
            weather_data.update(
                record_fields(mention.get("original_text"), (series, book, author))
            )

    _, added = add_event_mention(
        weather_file,
        {
            "Event_Name": event_name,
            "EventID": event_id,
            "Sub_event_Name": sub_event_name,
            "Sub_eventID": sub_event_id or None,
            "book": book,
            "author": author,
            "series": series,
            **_mention_statement(mention),
        },
        target=SCHEMA_TARGET,
        after=_add_extracted,
    )
    if not added:
        logger.info(
            "    Weather mention not added to %s (repeat or skipped)", weather_file.name
        )
    else:
        logger.info("    Added mention to %s", weather_file.name)


def _build_places_section(
    sub_event: Dict[str, Any], places_index: Optional[Dict[str, str]] = None
) -> str:
    """Build places section for prompt using the places index."""
    if not places_index:
        return ""

    # Match place names from the sub-event text against the index
    text = ""
    fulltext = sub_event.get("Sub-event_fulltext", {})
    if fulltext:
        text = " ".join(str(v) for v in fulltext.values()).lower()
    summary = sub_event.get("Sub-event_summary", "").lower()
    combined = text + " " + summary

    if not combined.strip():
        return ""

    # Find places mentioned in this sub-event's text
    matched = []
    for name, place_id in places_index.items():
        if name.lower() in combined:
            matched.append(f"  - {name}: {place_id}")

    if matched:
        return (
            "\n\nAvailable Places (COPY these IDs exactly — do NOT generate new ones):\n"
            + "\n".join(matched[:20])
        )
    return ""


def _build_dates_section(sub_event: Dict[str, Any]) -> str:
    """Build dates section for prompt."""
    if "Dates" not in sub_event or not sub_event["Dates"]:
        return ""

    dates_list = [
        f"  - {d.get('date_start', 'Unknown')}"
        for d in sub_event["Dates"]
        if isinstance(d, dict)
    ]

    if dates_list:
        return "\n\nDates in this sub-event:\n" + "\n".join(dates_list)

    return ""


def create_weather_prompt(
    sub_event: Dict[str, Any],
    event_id: str,
    event_name: str,
    places_index: Optional[Dict[str, str]] = None,
    empty_counter: Optional[dict] = None,
) -> str:
    """Create prompt for weather extraction."""
    sub_event_id = sub_event.get("Sub-eventID", "")
    sub_event_summary = sub_event.get("Sub-event_summary", "")
    fulltext = sub_event.get("Sub-event_fulltext", {})

    text = "\n".join(fulltext.values())
    if not text.strip() and not sub_event_summary.strip():
        note_empty_fulltext_skip("weather", sub_event_id, empty_counter)
        return ""

    # Extract available PlaceIDs and DateIDs
    places_section = _build_places_section(sub_event, places_index)
    dates_section = _build_dates_section(sub_event)

    prompt = f"""Extract weather mentions from this WWII event text.

Event: {event_name}
EventID: {event_id}
Sub-event: {sub_event_summary}
Sub-eventID: {sub_event_id}{places_section}{dates_section}

Text:
{text}

Return JSON matching this structure:
{{
  "Event_Name": "{event_name}",
  "EventID": "{event_id}",
  "Sub_event_Name": "{sub_event_summary}",
  "Sub_eventID": "{sub_event_id}",
  "Weather_Mentions": [
    {{
      "place_name": "Normandy",
      "date": "1944-06-06",
      "weather_description": "Clear skies with light fog",
      "temperature": 15,
      "temperature_unit": "C",
      "measurement_system": "metric",
      "precipitation_text": null,
      "notable_impact": "Fog delayed H-Hour",
      "original_text": "The morning fog lifted by 0600 hours"
    }}
  ]
}}

IMPORTANT:
- Only extract EXACT dates (YYYY-MM-DD). Skip "early June", "mid-summer", etc.
- EXTRACT a weather specific (temperature, precipitation amount, snow on the ground) ONLY
  when the TEXT explicitly states it; never infer, convert, or invent a value. Unstated
  quantitative specifics are supplied by the weather APIs, not you."""

    return prompt


def _batch_extract_weather(
    sub_events: list,
    event_id: str,
    event_name: str,
    grok_client: GrokClient,
    max_retries: int,
    places_index: Optional[Dict[str, str]] = None,
    chunk_size: int = 10,
    empty_counter: Optional[dict] = None,
    failures: Optional[dict] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Extract weather from sub-events, chunked for large chapters. A call that failed every
    attempt is skipped by the chunker and counted in ``failures["calls"]``.

    A long sub-event is split into paragraph WINDOWS (each labelled with its Sub-eventID) and
    calls are packed by character budget, not by block count: XChannel-8's 143K- and 83K-char
    sub-events went to Grok as single blocks and most of their stated weather (the tide rising
    four feet an hour, DUKWs swamped in heavy seas) was not returned. Windows of one sub-event
    accumulate (extend_lists), never replace each other.

    Returns dict mapping sub_event_id → list of weather mention dicts.
    """
    if not sub_events:
        return {}

    blocks = []
    for se in sub_events:
        seid = se.get("Sub-eventID", "")
        summary = se.get("Sub-event_summary", "")
        fulltext = se.get("Sub-event_fulltext", {})
        windows = _text_windows(fulltext) if fulltext else []
        if not windows:
            note_empty_fulltext_skip("weather", seid, empty_counter)
            continue
        places_section = _build_places_section(se, places_index)
        dates_section = _build_dates_section(se)
        title = f" {summary}" if summary else ""  # a paragraph window has none
        for i, text in enumerate(windows, start=1):
            part = f" (part {i} of {len(windows)})" if len(windows) > 1 else ""
            blocks.append(
                f"--- Sub-event [{seid}]{title}{part} ---{places_section}{dates_section}"
                f"\n\nText:\n{text}"
            )

    if not blocks:
        return {}

    chunks = _pack_blocks(blocks, max_blocks=chunk_size)

    from src.utils.chunked_extract import extend_lists, extract_with_chunk_halving

    def _extract_weather_chunk(chunk):
        from src.utils.prompt_loader import render_prompt as _rp

        prompt = _rp(
            "weather_batch",
            event_name=event_name,
            event_id=event_id,
            sub_event_blocks="".join(chr(10) + chr(10) + b for b in chunk),
        )
        try:
            return _own_block(
                chunk, _call_and_parse_weather(grok_client, prompt, max_retries)
            )
        except GrokTruncationError as e:
            if len(chunk) > 1:
                raise  # the chunker halves it
            _count_failure(
                failures
            )  # one window that still truncates is lost: count it
            raise WeatherCallFailed(f"weather window truncated even alone: {e}") from e
        except WeatherCallFailed:
            _count_failure(failures)
            raise

    found = extract_with_chunk_halving(
        chunks, _extract_weather_chunk, "weather", merge=extend_lists
    )
    _count_dropped(found, failures)
    return found


def _count_dropped(found: Any, failures: Optional[dict]) -> None:
    """A chunk lost to a failure the chunk function did not count (e.g. a prompt-render error)
    counts as a failed call, so the caller raises and does not mark the event processed.
    Never lowers a count the chunk function already made (max, not overwrite: those calls are
    usually the same chunks, so adding would double-count).
    """
    dropped = getattr(found, "dropped", 0)
    if dropped and failures is not None:
        failures["calls"] = max(failures.get("calls", 0), dropped)


def _count_failure(failures: Optional[dict]) -> None:
    if failures is not None:
        failures["calls"] = failures.get("calls", 0) + 1


_BLOCK_ID = re.compile(r"^--- Sub-event \[([^\]]*)\]")


def _own_block(
    chunk: List[str], found: Dict[str, List[Dict[str, Any]]]
) -> Dict[str, List[Dict[str, Any]]]:
    """A one-block request's answer is ALL that block's (``windows.own_answer``). Several blocks:
    as answered (keyed by the echoed ids)."""
    from src.extraction.windows import own_answer

    match = _BLOCK_ID.match(chunk[0].lstrip()) if len(chunk) == 1 else None
    return own_answer(match.group(1), found, "weather") if match else found


WINDOW_CHARS = 12_000  # sub-event text per block (paragraph-aligned)
CALL_CHARS = 30_000  # text per Grok call (several blocks)


def _text_windows(fulltext: Dict[str, str]) -> List[str]:
    """The sub-event's paragraphs joined into windows of at most WINDOW_CHARS (a single longer
    paragraph is its own window - never cut mid-sentence)."""
    windows: List[str] = []
    current: List[str] = []
    size = 0
    for para in (p for p in fulltext.values() if isinstance(p, str) and p.strip()):
        if current and size + len(para) > WINDOW_CHARS:
            windows.append("\n".join(current))
            current, size = [], 0
        current.append(para)
        size += len(para) + 1
    if current:
        windows.append("\n".join(current))
    return windows


def _pack_blocks(blocks: List[str], max_blocks: int) -> List[List[str]]:
    """Group blocks into calls of at most ``max_blocks`` blocks and about CALL_CHARS of text."""
    chunks: List[List[str]] = []
    current: List[str] = []
    size = 0
    for block in blocks:
        if current and (len(current) >= max_blocks or size + len(block) > CALL_CHARS):
            chunks.append(current)
            current, size = [], 0
        current.append(block)
        size += len(block)
    if current:
        chunks.append(current)
    return chunks


class WeatherCallFailed(RuntimeError):
    """Every attempt of one weather call failed (not a truncation, not batch-collect)."""


def _call_and_parse_weather(
    grok_client: GrokClient, prompt: str, max_retries: int
) -> Dict[str, List[Dict[str, Any]]]:
    """Call Grok API with retries and parse batched weather response. Raises WeatherCallFailed
    when every attempt failed."""
    last_error: Optional[Exception] = None
    for attempt in range(max_retries):
        try:
            response = grok_client.extract_json(
                prompt=prompt,
                system_prompt=get_system_prompt("weather_batch"),
                use_cache=(attempt == 0),
                cache_type="weather",
            )
            if isinstance(response, dict):
                return _parse_weather_response(response)
            return {}
        except BatchModeCollecting:
            raise  # collect pass: propagate so the event is NOT marked processed
        except GrokTruncationError:
            # Propagate to extract_with_chunk_halving (recursive halving, #488) instead of
            # swallowing to {} (which dropped the whole chunk on truncation).
            observe_warn(
                "weather",
                "truncated",
                attempt=attempt + 1,
                note="propagating to the chunk halver",
            )
            raise
        except Exception as e:  # noqa: BLE001 - retried; the last failure is raised
            last_error = e
            if attempt < max_retries - 1:
                logger.warning(
                    "  ⚠ Batch weather attempt %d failed: %s", attempt + 1, e
                )
    # All attempts failed: RAISE (the caller counts it and does not mark the event processed).
    # Returning {} here read as "no weather in this text" - the silent-zero shape.
    raise WeatherCallFailed(
        f"weather extraction failed after {max_retries} attempt(s): {last_error}"
    )


# Descriptive-content keys: a weather mention is kept if ANY is non-empty (resolved date/place
# are enrichment, not gating). Keep the canonical weather_description first.
_WEATHER_CONTENT_KEYS = (
    "weather_description",
    "description",
    "condition",
    "original_text",
    "notable_impact",
    "precipitation_text",
    "wind_text",
    "wind_direction",
    "sea_state_text",
    "visibility_text",
    "cloud_text",
    "tide_text",
    "light_text",
)

_OBSERVATION_TYPES = ("observed", "forecast", "planning_requirement")
_CONDITION_TEXT_KEYS = (
    "wind_text",
    "wind_direction",
    "sea_state_text",
    "visibility_text",
    "cloud_text",
    "tide_text",
    "light_text",
)
_WIND_UNITS = {
    "knots": "knots",
    "knot": "knots",
    "kt": "knots",
    "kts": "knots",
    "mph": "mph",
    "kmh": "kmh",
    "km/h": "kmh",
    "kph": "kmh",
    "ms": "ms",
    "m/s": "ms",
    "beaufort": "beaufort",
    "force": "beaufort",
}


def _stated_number(value: Any, allow_negative: bool = False) -> Optional[float]:
    """A number the text stated (int/float or a numeric string), else None - never a guess.
    NaN / infinity (and negatives, unless allowed: temperatures) are not stated numbers.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = (
            float(value)
            if isinstance(value, (int, float))
            else float(str(value).strip())
        )
    except ValueError:
        return None
    if not math.isfinite(number) or (number < 0 and not allow_negative):
        return None
    return number


_PLACEHOLDER = re.compile(r"^\s*(?:<.*>|null|none|n/?a|unknown|-)\s*$", re.I)


def _clean_text(value: Any) -> Optional[str]:
    """Text as written, or None for empty / "null" / a copied prompt placeholder ("<...>")."""
    text = str(value).strip() if value is not None else ""
    return None if not text or _PLACEHOLDER.match(text) else text


def _observation_type(value: Any) -> str:
    """observed | forecast | planning_requirement; unknown/absent -> observed (the prompt
    marks forecasts and requirements explicitly)."""
    v = str(value or "").strip().lower().replace(" ", "_")
    return v if v in _OBSERVATION_TYPES else "observed"


def _condition_fields(mention: Dict[str, Any]) -> Dict[str, Any]:
    """The 2.25 condition fields of one mention, normalized (texts as written; wind numbers
    only when stated, with a known unit)."""
    out: Dict[str, Any] = {k: _clean_text(mention.get(k)) for k in _CONDITION_TEXT_KEYS}
    low = _stated_number(mention.get("wind_speed_low"))
    high = _stated_number(mention.get("wind_speed_high"))
    unit = _WIND_UNITS.get(str(mention.get("wind_speed_unit") or "").strip().lower())
    if unit is None or (low is None and high is None):
        low = high = unit = (
            None  # a number without a unit (or a unit alone) is not a speed
        )
    elif low is not None and high is not None and low > high:
        low, high = high, low
    out.update(wind_speed_low=low, wind_speed_high=high, wind_speed_unit=unit)
    return out


def _complete_from_words(m: Dict[str, Any]) -> None:
    """Clean the mention's stated numbers and fill the wind / temperature fields the model left
    empty from the mention's OWN words (``weather_text.fill_text_fields``): "fifteen to twenty
    knots from the northeast" -> 15 / 20 / knots / "from the northeast"; "40 degrees Fahrenheit"
    -> 40 / F. A value the model gave is kept."""
    m["temperature_text"] = _clean_text(m.get("temperature_text"))
    m["temperature"] = _stated_number(m.get("temperature"), allow_negative=True)
    m["temperature_unit"] = _normalize_temp_unit(m.get("temperature_unit"))
    m.update(_condition_fields(m))
    fill_text_fields(m)


def _normalize_weather_mention(m: Any) -> Optional[Dict[str, Any]]:
    """Normalize one mention into canonical fields; return it, or None to drop."""
    if not isinstance(m, dict):
        return None
    # Normalize descriptive content into the canonical fields so the downstream
    # guard (_find_or_create rejects null weather_description/original_text) and the
    # persisted record carry the text that justified keeping this mention.
    desc = next(
        (
            text
            for text in (_clean_text(m.get(k)) for k in _WEATHER_CONTENT_KEYS)
            if text
        ),
        "",
    )
    if not desc:
        return None  # no descriptive signal at all -> drop
    if not str(m.get("weather_description") or "").strip():
        m["weather_description"] = desc
    m["observation_type"] = _observation_type(m.get("observation_type"))
    _complete_from_words(m)
    return m


def _normalize_weather_mentions(
    mentions: List[Any],
) -> List[Dict[str, Any]]:
    """Normalize descriptive content into canonical fields, dropping signal-less mentions."""
    kept = []
    for m in mentions:
        normalized = _normalize_weather_mention(m)
        if normalized is not None:
            kept.append(normalized)
    return kept


def _parse_weather_response(
    response: Dict[str, Any],
) -> Dict[str, List[Dict[str, Any]]]:
    """Validate and fix ULIDs in batched weather response."""
    result = {}
    for seid, mentions in response.items():
        if not isinstance(mentions, list):
            continue
        fixed = fix_invalid_ulids(mentions)
        if isinstance(fixed, list):
            mentions = fixed
        result[seid] = _normalize_weather_mentions(mentions)
    return result


@for_chapter_book
def extract_weather_central(
    event_file: Path,
    weather_dir: Path,
    grok_client: GrokClient,
    places_dir: Path,
    parsed_file: Optional[Path] = None,
    max_retries: int = 3,
) -> Optional[Path]:
    """
    Extract weather from event file and add to central repository.

    Args:
        event_file: Path to event JSON file
        weather_dir: Central weather directory
        grok_client: Grok API client
        places_dir: Central places directory (for coordinate lookup)
        parsed_file: Path to parsed JSON (for book metadata)
        max_retries: Maximum retry attempts per sub-event

    Returns:
        Path to weather directory, or None if failed
    """
    weather_dir.mkdir(parents=True, exist_ok=True)

    # Processed-gate: skip an event whose weather was already extracted, unless should_reprocess is
    # on. Without this, a --retrieve-only re-run re-extracted weather from scratch every pass (cost +
    # latency). Mirrors equipment. The mark (end of this fn) only runs on the ANSWERED pass — the
    # batch COLLECT pass re-raises BatchModeCollecting before reaching it, so the event stays unmarked
    # until its results are actually retrieved.
    _processed = load_processed_registry(weather_dir, "weather")
    # Legacy str(path) key (old scheme) names this exact file, so it is trusted. The registry is
    # shared across books, hence per_book=False.
    if (
        is_event_processed(_processed, event_file, per_book=False)
        or str(event_file) in _processed
    ):
        from src.utils.config import should_reprocess

        if not should_reprocess("weather"):
            observe(
                "weather",
                "extract",
                status="ok",
                skipped="already_processed",
                event_file=getattr(event_file, "name", event_file),
            )
            return None

    # Load index
    index = load_json_index(weather_dir / "index.json")
    index_base = dict(index)

    # unreadable: raises (as before); missing: None, rejected as invalid event data below
    event_data = read_json(event_file, default=None, on_corrupt=RAISE)

    # Validate event_data
    if not isinstance(event_data, dict):
        logger.error(
            "Invalid event data format in %s: expected dict, got %s",
            event_file,
            type(event_data).__name__,
        )
        return None

    # Get book metadata
    book, author, series = load_book_metadata(parsed_file)

    from src.extraction._entity_common import require_book_provenance

    require_book_provenance(book, author, "weather", getattr(event_file, "name", ""))

    event_name = event_data.get("Chapter", "")
    event_obj = event_data.get("Event", {})
    event_id = event_obj.get("EventID", "")
    sub_events = event_obj.get("Sub-events", [])

    # Build date string → DateID lookup for resolving LLM-generated refs
    dates_dir = places_dir.parent / "dates"
    date_id_lookup = _build_date_id_lookup(dates_dir)

    # Places name→PlaceID index (reuses the places library's alias-aware index)
    places_name_index = _build_places_name_index(places_dir)

    empty_counter: dict = {"empty": 0}
    failures: dict = {"calls": 0}
    batch_results = _ask_weather(
        (event_file, parsed_file, event_data),
        grok_client,
        max_retries,
        places_name_index,
        empty_counter,
        failures,
    )
    if batch_results is None:
        return None

    weather_updated = _process_weather_mentions(
        sub_events,
        batch_results,
        weather_dir,
        index,
        places_dir,
        date_id_lookup,
        context_for_event(event_data, places_dir.parent),
        (event_name, event_id, book, author, series),
    )

    # Save index: each new record was indexed when it was made; this merges (never overwrites) any
    # remaining entry added since the snapshot, under the lock, read back
    persist_index(weather_dir / "index.json", index, base=index_base)

    if failures["calls"]:
        # The answered windows are saved (a re-run de-duplicates them by statement); the event
        # is NOT marked processed, so the failed windows are retried on the next run.
        raise WeatherCallFailed(
            f"{failures['calls']} weather call(s) failed for {getattr(event_file, 'name', '')}"
        )

    # Mark processed (ANSWERED pass only — collect re-raises before here). Idempotent.
    save_processed_registry(
        weather_dir, "weather", {event_registry_key(event_file): True}
    )

    logger.info("Updated %d weather mentions in central repository", weather_updated)
    observe(
        "weather",
        "extract",
        status="ok",
        event_id=(event_id or "?"),
        sub_events=len(sub_events),
        weather_updated=weather_updated,
    )
    observe_extraction("weather", event_data, weather_updated, empty_counter)
    return weather_dir if weather_updated > 0 else None


def _ask_weather(
    chapter: tuple,
    grok_client: GrokClient,
    max_retries: int,
    places_index: Dict[str, str],
    empty_counter: dict,
    failures: dict,
) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """{real Sub-eventID: weather statements} for a chapter ``(event_file, parsed_file,
    event_data)``, or None when nothing could be asked.

    Discovery in the chapter's paragraph windows of the parsed text (src/extraction/windows): one
    window per request, the raw text only - no summary, no grouping, no places list (so the request
    depends on the parsed file alone) - each statement then attributed to the REAL sub-event
    holding its quote. Without a parsed file: the sub-events, as before."""
    from src.extraction import windows

    event_file, parsed_file, event_data = chapter
    event = event_data.get("Event", {})
    wev = (
        windows.chapter_windows(parsed_file)
        if parsed_file is not None
        else windows.window_event_for(event_file, windows.window_size())
    )
    if wev is None:
        return _describe_unquoted(
            _batch_extract_weather(
                event.get("Sub-events", []),
                event.get("EventID", ""),
                event_data.get("Chapter", ""),
                grok_client,
                max_retries,
                places_index,
                empty_counter=empty_counter,
                failures=failures,
            )
        )
    if windows.unusable(wev, event_data, "weather"):
        return None
    found = _batch_extract_weather(
        wev["Event"]["Sub-events"],
        wev["Event"][
            "EventID"
        ],  # the chapter's, from the parsed file (= the events' EventID)
        wev.get("Chapter") or event_data.get("Chapter", ""),
        grok_client,
        max_retries,
        None,
        chunk_size=1,
        empty_counter=empty_counter,
        failures=failures,
    )
    return _describe_unquoted(
        windows.attribute_found(found, wev, event_data, "weather")
    )


def _describe_unquoted(
    results: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, List[Dict[str, Any]]]:
    """A statement the model gave no quote for is kept as an UNQUOTED observation: original_text
    empty (never the model's paraphrase, which the source does not contain), ``quote_status``
    "unquoted", plus the ``window`` windows.settle_item recorded. Done AFTER attribution (there an
    empty quote is kept, a made-up one dropped). One without a window (the sub-event fallback
    path) is counted here; the windowed ones were counted by settle."""
    from src.utils.observe import observe_warn_counted

    for mentions in (results or {}).values():
        for m in mentions:
            if not isinstance(m, dict) or str(m.get("original_text") or "").strip():
                continue
            m["original_text"] = None
            if m.get("quote_status") != "unquoted":
                m["quote_status"] = "unquoted"
                m.setdefault("window", None)
                observe_warn_counted(
                    "windows",
                    "settled_unquoted",
                    key=("weather",),
                    entity="weather",
                    note="an observation was kept WITHOUT a verbatim quote (original_text empty, "
                    "quote_status unquoted); review those records against the source",
                )
    return results


def _build_places_name_index(places_dir: Path) -> Dict[str, str]:
    """name→PlaceID index for prompt cross-referencing, via the places library's
    alias-aware index (current_name + aliases) — not a bespoke reimplementation."""
    try:
        from src.extraction.places import _build_place_name_index

        name_to_id, _file_data = _build_place_name_index(places_dir)
        return name_to_id
    except Exception as e:  # noqa: BLE001 - places unavailable
        observe_error(
            "weather",
            "place_index_failed",
            note="the places index could not be built, so weather is written WITHOUT PlaceIDs; "
            "fix output/places and re-run Phase 2 weather for the book",
            err=type(e).__name__,
        )
        return {}


def made_after_target(date: str, forecast_for: Optional[str]) -> bool:
    """True for a forecast aimed at a day BEFORE the day it was made (impossible: never stored)."""
    return bool(forecast_for) and date[:10] > str(forecast_for)[:10]


def _settle_forecast(
    mention: Dict[str, Any], ctx: Any, ids: tuple, stated: str
) -> Optional[str]:
    """Settle the made-date (``date``) and the target (``forecast_for``) of a forecast. A date in
    its own sentence / paragraph is its TARGET, never the day it was made; the made-date is the
    statement's own, else the nearby / sub-event / event dates (``choose_forecast_dates``).
    """
    from src.extraction.weather_context import choose_forecast_dates

    event_id, sub_event_id = ids
    target, made = choose_forecast_dates(
        ctx,
        event_id,
        sub_event_id,
        mention.get("original_text"),
        mention.get("forecast_for"),
    )
    mention["forecast_for"] = mention.get("forecast_for") or target
    if stated:
        return (
            None
            if not made_after_target(stated, mention["forecast_for"])
            else "forecast_before_made"
        )
    if made is None:
        mention["date"] = ""
        return "no_date_in_event"
    mention.update(
        date=made.date,
        date_end=made.date_end,
        DateID=made.date_id,
        date_basis=made.basis,
        date_source_text=made.source_text,
    )
    return (
        "forecast_before_made"
        if made_after_target(made.date, mention["forecast_for"])
        else None
    )


def _settle_date(
    mention: Dict[str, Any],
    ctx: Any,
    date_id_lookup: Dict[str, Dict[str, Any]],
    ids: tuple,
) -> Optional[str]:
    """Give the mention a date and the DateID of its Date entity (owner 2026-12-16: both are
    required on a weather record). Its own exact date first (``stated``; ``interval_match`` when
    the Date entity only covers that day); else the context (``weather_context.choose_date``).
    Returns None when settled, else why it cannot be (the caller parks the statement for review: it
    is never dropped silently and never written undated).

    A forecast's date is when it was MADE; the day it is a forecast for stays in ``forecast_for``
    (``_settle_forecast``). A forecast aimed at a day before it was made is parked
    (``forecast_before_made``).
    """
    from src.extraction.weather_context import choose_date

    event_id, sub_event_id = ids
    stated = _exact_date(mention.get("date"))
    kind = _observation_type(mention.get("observation_type"))
    forecast = kind == "forecast"
    mention["forecast_for"] = (
        _exact_date(mention.get("forecast_for")) or None if forecast else None
    )
    mention["date_end"] = mention["date_source_text"] = None
    if stated:
        date_id, _clock, exact = resolve_date_match(stated, date_id_lookup)
        if not date_id:
            return "no_date_entity"  # a stated day with no Date entity: re-run the dates step
        mention.update(
            date=stated,
            DateID=date_id,
            date_basis="stated" if exact else "interval_match",
        )
        return _settle_forecast(mention, ctx, ids, stated) if forecast else None
    if forecast:
        return _settle_forecast(mention, ctx, ids, "")
    choice = choose_date(ctx, event_id, sub_event_id, mention.get("original_text"))
    if choice is None:
        mention["date"] = ""
        return "no_date_in_event"
    mention.update(
        date=choice.date,
        date_end=choice.date_end,
        DateID=choice.date_id,
        date_basis=choice.basis,
        date_source_text=choice.source_text,
    )
    return None


def _mention_key(sub_event_id: str, mention: Dict[str, Any]) -> str:
    """The review-list key of a statement as the model gave it (taken BEFORE the date and place
    are settled: settling fills ``forecast_for`` / ``place_name``, and a parked entry keeps the
    key of the statement it was parked as)."""
    from src.extraction.weather_context import statement_key

    return statement_key(
        {
            "Sub_eventID": sub_event_id,
            "observation_type": _observation_type(mention.get("observation_type")),
            "place_name": mention.get("place_name"),
            "forecast_for": mention.get("forecast_for"),
            "original_text": mention.get("original_text"),
        }
    )


def _settle_place(mention: Dict[str, Any], ctx: Any, sub_event_id: str) -> None:
    """A mention that names no place takes the one its quote / its sub-event gives (``place_basis``)."""
    from src.extraction.weather_context import choose_place

    if _clean_text(mention.get("place_name")):
        return
    chosen = choose_place(ctx, sub_event_id, mention.get("original_text"))
    if chosen:
        mention["place_name"] = ctx.place_display.get(chosen["PlaceID"], "")
        mention["place_basis"] = chosen["basis"]


def _process_weather_mentions(
    sub_events: list,
    batch_results: Dict[str, Any],
    weather_dir: Path,
    index: Dict[str, str],
    places_dir: Path,
    date_id_lookup: Dict[str, Dict[str, Any]],
    ctx: Any,
    meta: tuple,
) -> int:
    """Create/update weather files + mentions for a batch result. Returns count updated."""
    event_name, event_id, book, author, series = meta
    # HIGH#7b: the batch result is keyed by the LLM-ECHOED Sub-eventID. Reconcile those keys to the
    # KNOWN sub-event ids so a mangled echoed key no longer silently drops this sub-event's weather.
    from src.utils.deterministic_ids import reconcile_echoed_keys

    batch_results = reconcile_echoed_keys(
        [se.get("Sub-eventID", "") for se in sub_events], batch_results, "weather"
    )
    updated = 0
    parked: List[Dict[str, Any]] = []
    written: set = set()
    for sub_event in sub_events:
        sub_event_id = sub_event.get("Sub-eventID", "")
        sub_event_name = sub_event.get("Sub-event_summary", "")
        for mention in batch_results.get(sub_event_id, []):
            key = _mention_key(sub_event_id, mention)
            why = _settle_date(mention, ctx, date_id_lookup, (event_id, sub_event_id))
            if why:
                parked.append(
                    {
                        "key": key,
                        "reason": why,
                        "EventID": event_id,
                        "Sub_eventID": sub_event_id,
                        "book": book,
                        "original_text": mention.get("original_text"),
                        "place_name": mention.get("place_name"),
                        "observation_type": _observation_type(
                            mention.get("observation_type")
                        ),
                        "forecast_for": mention.get("forecast_for"),
                        "statement": mention,
                    }
                )
                continue
            _settle_place(mention, ctx, sub_event_id)
            weather_file = _find_or_create_weather(
                mention, weather_dir, index, places_dir, event_id
            )
            if weather_file is None:
                observe_warn_counted(
                    "weather",
                    "record_refused",
                    key=(event_id,),
                    event_id=event_id,
                    note="the schema guard refused a new weather record, so its statement is "
                    "not stored (the BLOCKED line names the field). Fix the weather writer or "
                    "the extracted value, then re-run the event",
                )
                continue
            _add_event_mention(
                weather_file,
                mention,
                event_name,
                event_id,
                sub_event_name,
                sub_event_id,
                book,
                author,
                series,
            )
            updated += 1
            written.add(key)
    if parked:
        write_review(weather_dir, parked)
        for reason, n in Counter(p["reason"] for p in parked).items():
            observe("weather", "parked", status="parked", reason=reason, count=n)
    prune_review(
        weather_dir, statements=written
    )  # a statement now written is not waiting
    alert_needs_date(weather_dir)
    return updated

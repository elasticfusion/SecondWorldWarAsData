"""Date extraction from event data with central repository."""

import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import BaseModel, ConfigDict, Field

from src.extraction._entity_common import (
    load_book_metadata,
    load_json_index,
    persist_index,
)
from src.extraction.starvation_signal import note_empty_fulltext_skip
from src.grok_client import GrokClient
from src.utils.entity_records import add_event_mention
from src.utils.file_lock import write_json_with_lock
from src.utils.ids import new_ulid
from src.utils.json_validator import fix_invalid_ulids
from src.utils.observe import observe, observe_error, observe_info
from src.utils.prompt_loader import get_system_prompt
from src.utils.yield_observer import observe_extraction

logger = logging.getLogger(__name__)

# Schema version this module targets — derived from the central per-entity map.
from src.schemas import entity_version as _entity_version

SCHEMA_TARGET = _entity_version("dates")


# Pydantic schemas for structured outputs
class DateMention(BaseModel):
    """Date mention extracted from event text."""

    DateMentionID: Optional[str] = Field(
        default=None,
        description="server-minted (required on the stored record); LLM must NOT supply it",
    )
    date_start: str = Field(
        description="ISO format (YYYY-MM-DD) or approximate (mid-1944-07, summer-1942)"
    )
    date_end: Optional[str] = Field(default=None, description="End date if range")
    time_start: Optional[str] = Field(default=None, description="Start time HH:MM")
    time_end: Optional[str] = Field(default=None, description="End time HH:MM")
    time_precision: Optional[str] = Field(
        default=None, description="exact or approximate"
    )
    date_precision: Optional[str] = Field(
        default=None,
        description="exact, early, mid, late, spring, summer, fall, winter",
    )
    time_source: Optional[str] = Field(
        default=None, description="German, Allied, Zulu, etc."
    )
    original_text: str = Field(description="Exact text from document")


class DateOutput(BaseModel):
    """LLM output structure for date extraction."""

    Event_Name: str = Field(description="Name of the event")
    EventID: str = Field(description="26-character ULID of event")
    Sub_event_Name: str = Field(
        description="Name of the sub-event", alias="Sub-event_Name"
    )
    Sub_eventID: str = Field(
        description="26-character ULID of sub-event", alias="Sub-eventID"
    )
    Date_Mentions: list[DateMention] = Field(description="List of date mentions")

    model_config = ConfigDict(populate_by_name=True)


def _is_valid_date_mention(mention: Any) -> bool:
    """Check if a date mention has required fields and is in WWII era."""
    if not isinstance(mention, dict):
        return False
    if not mention.get("date_start"):
        logger.warning(
            "  Filtered date mention with null date_start: %s",
            mention.get("original_text", "unknown"),
        )
        return False
    if not mention.get("original_text"):
        logger.warning("  Filtered date mention with null original_text")
        return False
    year_match = re.search(r"\d{4}", mention["date_start"])
    if year_match:
        year = int(year_match.group())
        # Only drop CLEARLY-GARBAGE years (OCR/LLM noise). The WWII window is ADVISORY, not a veto:
        # legitimate dates fall outside 1919-1955 (WWI background, publication/interview dates like
        # "12 Sep 56" pervasive in Green Book footnotes) and must NOT be silently discarded.
        if year < 1700 or year > 2100:
            observe(
                "dates",
                "filter",
                status="warn",
                dropped="garbage_year",
                year=year,
                date=mention["date_start"],
            )
            return False
        if year < 1919 or year > 1955:
            observe_info(
                "dates",
                "filter",
                kept="out_of_window",
                year=year,
                date=mention["date_start"],
                note="advisory, not dropped",
            )
    return True


def _filter_invalid_dates(data: Dict[str, Any]) -> Dict[str, Any]:
    """Remove date mentions with missing required fields or non-WWII dates."""
    if "Date_Mentions" in data and isinstance(data["Date_Mentions"], list):
        original_count = len(data["Date_Mentions"])
        data["Date_Mentions"] = [
            m for m in data["Date_Mentions"] if _is_valid_date_mention(m)
        ]
        filtered_count = original_count - len(data["Date_Mentions"])
        if filtered_count > 0:
            logger.info("  Filtered %d invalid date mention(s)", filtered_count)
    return data


def create_date_prompt(
    sub_event: Dict[str, Any],
    event_id: str,
    event_name: str,
    empty_counter: Optional[dict] = None,
) -> str:
    """Create prompt for date extraction from a sub-event."""
    sub_event_id = sub_event.get("Sub-eventID", "")
    sub_event_summary = sub_event.get("Sub-event_summary", "")
    fulltext = sub_event.get("Sub-event_fulltext", {})
    fulltext_joined = "\n".join(fulltext.values()) if fulltext else ""

    # Use summary for short sub-events; use fulltext when it's substantially
    # longer (likely contains temporal details not captured in summary).
    if (
        len(sub_event_summary) >= 50
        and len(fulltext_joined) <= len(sub_event_summary) * 3
    ):
        text = sub_event_summary
    else:
        text = fulltext_joined or sub_event_summary

    if not text.strip():
        note_empty_fulltext_skip("dates", sub_event_id, empty_counter)
        return ""

    from src.utils.prompt_loader import render_prompt

    prompt = render_prompt(
        "dates",
        event_name=event_name,
        event_id=event_id,
        sub_event_summary=sub_event_summary,
        sub_event_id=sub_event_id,
        text=text,
    )

    return prompt


_APPROX_WORDS = (
    "early",
    "mid",
    "late",
    "spring",
    "summer",
    "fall",
    "autumn",
    "winter",
)
_SEASON_SYNONYM = {"fall": "autumn"}  # fall == autumn -> one key


def _fold_date_part(text: Optional[str]) -> str:
    """One date string -> its sortable form: ``<date>-<precision>`` (``early-1942-02`` ->
    ``1942-02-early``, ``summer-1942`` / ``1942-summer`` -> ``1942-summer``; fall folded to
    autumn). Plain ISO is returned unchanged."""
    text = (text or "").strip().lower()
    for word in _APPROX_WORDS:
        if text.startswith(word + "-"):
            rest = text[len(word) + 1 :]
        elif text.endswith("-" + word):
            rest = text[: -(len(word) + 1)]
        else:
            continue
        return f"{rest}-{_SEASON_SYNONYM.get(word, word)}"
    return text


@lru_cache(maxsize=5000)
def _normalize_date_key(
    date_start: str,
    time_start: Optional[str] = None,
    date_end: Optional[str] = None,
    time_end: Optional[str] = None,
) -> str:
    """THE date index key, used by Phase 2 and the per-sub-event extractor alike: fixed order
    ``<start>[..<end>][T<time_start>[-<time_end>]]``, season synonyms folded (fall -> autumn),
    and the range end included (1944-06-01..1944-06-05 is not the 06-01 record)."""
    key = _fold_date_part(date_start)
    if date_end:
        key += ".." + _fold_date_part(date_end)
    if time_start or time_end:
        key += f"T{time_start or ''}"
        if time_end:
            key += f"-{time_end}"
    return key


_EXACT_ISO = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")


def _build_normalized_datetime(mention: Dict[str, Any]) -> Optional[str]:
    """ISO-8601 normalized datetime — ONLY for an exact-ISO ``date_start`` (YYYY,
    YYYY-MM, YYYY-MM-DD). For approximate forms (``summer-1944``) this returns None rather
    than emit a non-parseable pseudo-ISO like ``summer-1944T00:00:00Z``; use
    ``resolved_earliest``/``resolved_latest`` for approximate dates."""
    ds = mention.get("date_start")
    if not ds or not _EXACT_ISO.match(ds):
        return None
    ts = mention.get("time_start")
    if ts:
        return f"{ds}T{ts}:00Z" if ts.count(":") < 2 else f"{ds}T{ts}Z"
    return f"{ds}T00:00:00Z"


def _stamp_resolved_interval(date_data: Dict[str, Any]) -> None:
    """Fill resolved_earliest/resolved_latest/resolution_method on a date record from its
    SOURCE-stated date_start/date_end/date_precision. Deterministic; never guesses — a
    vague source yields a wide interval, an unparseable one yields nulls. Shared by
    extraction (write time) and the backfill script."""
    from src.extraction.date_resolution import resolve_date_interval

    earliest, latest, method = resolve_date_interval(
        date_data.get("date_start"),
        date_data.get("date_end"),
        date_data.get("time_start"),
        date_data.get("time_end"),
    )
    date_data["resolved_earliest"] = earliest
    date_data["resolved_latest"] = latest
    date_data["resolution_method"] = method


def make_date_record(
    obj: Dict[str, Any], date_id: Optional[str] = None
) -> Dict[str, Any]:
    """THE date-record builder (extraction and Phase 2): the source-stated fields verbatim, the
    exact-ISO normalized_datetime, and the deterministic resolved interval (weather/casualty links
    match on it). ``date_id`` adds DateID + an empty event_mentions."""
    record: Dict[str, Any] = {
        "date_start": obj.get("date_start") or obj.get("date", ""),
        "date_end": obj.get("date_end"),
        "time_start": obj.get("time_start"),
        "time_end": obj.get("time_end"),
        "time_precision": obj.get("time_precision"),
        "date_precision": obj.get("date_precision"),
        "time_source": obj.get("time_source"),
        "original_text": obj.get("original_text", ""),
        "normalized_datetime": _build_normalized_datetime(obj),
    }
    if date_id:
        record = {"DateID": date_id, **record, "event_mentions": []}
    # source-stated date -> sortable ISO interval; never guesses, vague -> wide
    _stamp_resolved_interval(record)
    return record


class DateRecordRefused(RuntimeError):
    """The write guard refused a new date record: nothing was written or indexed."""


def _find_or_create_date(
    mention: Dict[str, Any], dates_dir: Path, index: Dict[str, str]
) -> Path:
    """Find existing date file or create new one. Raises ``DateRecordRefused`` (a RuntimeError)
    when the schema guard refuses the new record."""
    date_start = mention.get("date_start", "")
    time_start = mention.get("time_start")

    # Create lookup key
    date_key = _normalize_date_key(
        date_start, time_start, mention.get("date_end"), mention.get("time_end")
    )

    # Check index
    if date_key in index:
        return dates_dir / index[date_key]

    # Create new date file
    date_id = new_ulid()

    # Create safe filename from date
    safe_date = (
        date_start.replace("-", "")
        .replace("early", "E")
        .replace("mid", "M")
        .replace("late", "L")
        .replace("spring", "SP")
        .replace("summer", "SU")
        .replace("fall", "FA")
        .replace("autumn", "AU")
        .replace("winter", "WI")
    )
    # Cap the human (LLM-derived) portion BEFORE appending the id so the id — which provides
    # uniqueness — is NEVER truncated away (a too-long name would otherwise collide distinct entities).
    safe_date = safe_date[:80]
    # the ULID's random tail, not its timestamp head (same-second dates shared a file, task 1.8)
    if time_start:
        safe_time = time_start.replace(":", "")[:20]
        filename = f"{safe_date}_{safe_time}_{date_id[-8:]}.json"
    else:
        filename = f"{safe_date}_{date_id[-8:]}.json"

    # Path-traversal guard: date_start/time_start are LLM-derived, so the cosmetic replaces above do
    # NOT block "/", "..", backslash, NUL, etc. Route through the hardened sanitizer + symlink-resolved
    # containment (write_json_with_lock does mkdir(parents=True), so an unsanitized name could escape
    # dates_dir). Fall back to the deterministic ULID name if nothing safe/contained remains.
    from src.extraction.batch_parallel import (
        _contained_entity_path,
        _safe_entity_filename,
    )

    filename = _safe_entity_filename(filename, f"date_{date_id[:12]}")
    date_file = _contained_entity_path(dates_dir, filename)
    if date_file is None:
        filename = f"date_{date_id[:12]}.json"
        date_file = dates_dir / filename

    # Initialize date file
    date_data = make_date_record(mention, date_id)

    if not write_json_with_lock(date_file, date_data):
        # the schema guard refused the record (alerted centrally as update_refused): it is NOT
        # indexed, and the caller must not link a mention to a file that does not exist
        raise DateRecordRefused(
            f"date record for {date_start!r} was refused by its schema"
        )

    # Update index
    index[date_key] = filename

    logger.info("    Created date file: %s", filename)
    return date_file


def _add_event_mention(
    date_file: Path,
    mention: Dict[str, Any],
    event_name: str,
    event_id: str,
    sub_event_name: str,
    sub_event_id: str,
    book: str,
    author: str,
    series: str,
) -> None:
    """Add event mention to existing date file."""
    _, added = add_event_mention(
        date_file,
        {
            "Event_Name": event_name,
            "EventID": event_id,
            "Sub_event_Name": sub_event_name,
            "Sub_eventID": sub_event_id,
            "book": book,
            "author": author,
            "series": series,
            "context": None,  # TODO: Extract from text
            "time_start": mention.get("time_start"),
            "original_text": mention.get("original_text", ""),
        },
        id_key="DateMentionID",  # the stored key of dates (required by dates_output): no rename
        target=SCHEMA_TARGET,
    )
    if not added:
        logger.info(
            "    Date mention not added to %s (repeat or skipped)", date_file.name
        )
    else:
        logger.info("    Added mention to %s", date_file.name)


def _extract_dates_for_sub_event(
    sub_event: dict,
    event_id: str,
    event_name: str,
    grok_client: GrokClient,
    dates_dir: Path,
    index: dict,
    book: str,
    author: str,
    series: str,
    max_retries: int,
    empty_counter: Optional[dict] = None,
) -> int:
    """Extract dates for a single sub-event. Returns count of dates processed."""
    sub_event_id = sub_event.get("Sub-eventID", "")
    sub_event_name = sub_event.get("Sub-event_summary", "")
    logger.info("  Processing sub-event %s", sub_event_id)

    prompt = create_date_prompt(sub_event, event_id, event_name, empty_counter)

    for attempt in range(max_retries):
        try:
            date_output = grok_client.extract_structured(
                prompt=prompt,
                schema=DateOutput,
                system_prompt=get_system_prompt("dates"),
                use_cache=(attempt == 0),
                cache_type="dates",
            )

            date_dict: Dict[str, Any] = date_output.model_dump(by_alias=True)
            if not isinstance(date_dict, dict):
                continue

            fixed_dict = fix_invalid_ulids(date_dict, "DateID")
            if not isinstance(fixed_dict, dict):
                continue

            date_dict = _filter_invalid_dates(fixed_dict)

            # HIGH#7b: the prompt EMBEDDED this sub-event's Sub-eventID; verify Grok honored the
            # echo (observability only — the write below uses the trusted local sub_event_id).
            from src.utils.deterministic_ids import observe_embedded_ulid

            observe_embedded_ulid(sub_event_id, date_dict.get("Sub-eventID"), "dates")

            # Process each date mention
            count = 0
            for mention in date_dict.get("Date_Mentions", []):
                try:
                    date_file = _find_or_create_date(mention, dates_dir, index)
                except DateRecordRefused:
                    continue  # alerted centrally (update_refused); not indexed, not counted
                _add_event_mention(
                    date_file,
                    mention,
                    event_name,
                    event_id,
                    sub_event_name,
                    sub_event_id,
                    book,
                    author,
                    series,
                )
                count += 1

            num_dates = len(date_dict.get("Date_Mentions", []))
            logger.info("  ✓ Extracted %d dates", num_dates)
            return count

        except Exception as e:
            if attempt < max_retries - 1:
                logger.warning("  ⚠ Attempt %d failed: %s", attempt + 1, e)
                logger.info("  Retrying (%d/%d)...", attempt + 2, max_retries)
            else:
                import os

                if os.environ.get("PIPELINE_PHASE"):
                    logger.info("  ⊘ Sync dates fallback skipped (batch mode): %s", e)
                else:
                    observe_error(
                        "dates",
                        "extract_failed",
                        note="every attempt to extract this sub-event's dates failed and none "
                        "were saved; re-run Phase 2 dates for the book",
                        event_id=event_id,
                        sub_event_id=sub_event_id,
                        attempts=max_retries,
                        reason=type(e).__name__,
                        book=book,
                    )
                return 0

    return 0


def extract_dates(
    event_file: Path,
    grok_client: GrokClient,
    dates_dir: Path,
    parsed_file: Optional[Path] = None,
    max_retries: int = 3,
) -> Optional[Path]:
    """
    Extract dates from event file and add to central repository.

    Args:
        event_file: Path to event JSON file
        grok_client: Grok API client
        dates_dir: Central dates directory (output/dates/)
        parsed_file: Path to parsed JSON file (for book metadata)
        max_retries: Maximum retry attempts per sub-event

    Returns:
        Path to dates directory, or None if failed
    """
    dates_dir.mkdir(parents=True, exist_ok=True)

    # Load index
    index = load_json_index(dates_dir / "index.json")
    index_base = dict(index)  # persist_index writes only what this run adds or changes

    with open(event_file, "r", encoding="utf-8") as f:
        event_data = json.load(f)

    # Get book metadata
    book, author, series = load_book_metadata(parsed_file)

    # Validate required metadata
    from src.extraction._entity_common import require_book_provenance

    require_book_provenance(book, author, "dates", str(parsed_file))

    event_name = event_data.get("Chapter", "")
    event_obj = event_data.get("Event", {})
    event_id = event_obj.get("EventID", "")
    sub_events = event_obj.get("Sub-events", [])

    dates_updated = 0
    empty_counter: dict = {"empty": 0}

    for sub_event in sub_events:
        count = _extract_dates_for_sub_event(
            sub_event,
            event_id,
            event_name,
            grok_client,
            dates_dir,
            index,
            book,
            author,
            series,
            max_retries,
            empty_counter,
        )
        dates_updated += count

    # Save index
    index_file = dates_dir / "index.json"
    persist_index(index_file, index, base=index_base)

    logger.info("Updated %d date mentions in central repository", dates_updated)
    observe(
        "dates",
        "extract",
        status="ok",
        event_id=(event_id or "?"),
        sub_events=len(sub_events),
        dates_updated=dates_updated,
    )
    observe_extraction("dates", event_data, dates_updated, empty_counter)
    return dates_dir if dates_updated > 0 else None

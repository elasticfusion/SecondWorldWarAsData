"""Date records: the index key, the record builder and the file writer shared by Phase 2
(``batch_parallel``) and ``entity_writers``. (The legacy per-sub-event Grok extractor was removed:
it had no production caller; Phase 2 batch extraction is the only dates path.)"""

import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from src.utils.file_lock import write_json_with_lock
from src.utils.ids import new_ulid

logger = logging.getLogger(__name__)

# Schema version this module targets — derived from the central per-entity map.
from src.schemas import entity_version as _entity_version

SCHEMA_TARGET = _entity_version("dates")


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


_ZULU_SOURCES = ("zulu", "gmt", "utc")

# The precision tags the Phase 2 dates prompt offers (``batch_parallel._dates_spec`` builds its
# text from these, so prompt and validation cannot drift).
DATE_PRECISIONS = (
    "exact",
    "early",
    "mid",
    "late",
    "spring",
    "summer",
    "fall",
    "winter",
)
TIME_PRECISIONS = ("exact", "approximate")


def _checked_precision(value: Any, allowed: tuple, field: str) -> Optional[str]:
    """``value`` when it is one of ``allowed`` (case-folded), else None with a counted warning: an
    LLM tag outside the offered set is not a stated precision and must not be stored as one.
    """
    if value is None or value == "":
        return None
    tag = str(value).strip().lower()
    if tag in ("null", "none"):  # the prompt spells "no value" as null
        return None
    if tag in allowed:
        return tag
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "dates",
        "bad_precision",
        key=(field, tag[:20]),
        note=f"the model returned {field}={str(value)[:30]!r}, not one of "
        f"{'|'.join(allowed)}; stored as null (date_start/original_text are unchanged). "
        "If it repeats, review the dates prompt",
        field=field,
    )
    return None


def _build_normalized_datetime(mention: Dict[str, Any]) -> Optional[str]:
    """ISO-8601 normalized datetime, ONLY for an exact-ISO ``date_start`` (YYYY, YYYY-MM,
    YYYY-MM-DD). For approximate forms (``summer-1944``) this returns None rather than emit a
    non-parseable pseudo-ISO; use ``resolved_earliest``/``resolved_latest`` for those. A ``Z`` is
    appended only when the source says the time is Zulu/GMT/UTC (``time_source``) or when there is no
    time at all (the midnight placeholder); a German/Allied local time is left without an offset
    rather than mislabelled as UTC."""
    ds = mention.get("date_start")
    if not ds or not _EXACT_ISO.match(ds):
        return None
    ts = mention.get("time_start")
    if not ts:
        return f"{ds}T00:00:00Z"
    stamp = f"{ds}T{ts}" if ts.count(":") >= 2 else f"{ds}T{ts}:00"
    source = str(mention.get("time_source") or "").lower()
    return stamp + "Z" if any(z in source for z in _ZULU_SOURCES) else stamp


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
        "time_precision": _checked_precision(
            obj.get("time_precision"), TIME_PRECISIONS, "time_precision"
        ),
        "date_precision": _checked_precision(
            obj.get("date_precision"), DATE_PRECISIONS, "date_precision"
        ),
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

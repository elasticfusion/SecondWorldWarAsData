"""Honest precision for a date (TODO: dates validation 2026-12-16, owner "fix them all").

Validating ``output/dates`` against its requirements found stored dates that claim more precision
than the source states: the Phase 2 dates prompt asks for ``date_start`` as ``YYYY-MM-DD``, so Grok
invents a day when the text gives less -

* a season written as a day (``1940-06-21`` + precision ``summer`` from "the summer of 1940"): the
  resolved interval was that ONE day;
* a month written as its first day (``1919-05-01`` + ``exact`` from "In May 1919") and a year as
  January 1st (``1933-01-01`` from "in 1933"): again a one-day interval;
* a year or month form labelled ``exact``.

The record's identity (``date_start``, its index key and file name) is NOT changed. The derived
layer is: the resolved interval is bounded from the precision the SOURCE states, and the
``date_precision`` label says it (``month`` / ``year`` join the tags). Deterministic, no Grok, never
a guess - when the period cannot be told, the interval is left unresolved:

* a season / early / mid / late label with an ISO day: the period is the season of that year, or the
  third of the MONTH the quote names (else of the YEAR, when the quote states that year, else
  unresolved);
* a first-of-the-month day (``-01``) the quote never states ("1 May", "May 1st", "the first of
  May"): the whole month when the quote names it, else the whole year for ``-01-01`` when the quote
  states the year;
* a month or year form labelled ``exact``: labelled ``month`` / ``year``.

Shared by the extractor (``dates._stamp_resolved_interval``) and the stored-record repair
(``repair_dates``, a deterministic step of the link pass; idempotent).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils.observe import observe

SEASONS = ("spring", "summer", "fall", "autumn", "winter")
_DERIVED_LABELS = ("month", "year", "quarter")
THIRDS = ("early", "mid", "late")
_ISO_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_ISO_MONTH = re.compile(r"^\d{4}-\d{2}$")
_ISO_YEAR = re.compile(r"^\d{4}$")
_QUARTER = re.compile(r"^\d{4}-q[1-4]$")
_MONTHS = (
    "January February March April May June July August September October November December"
).split()


def _month_pattern(month: int) -> str:
    """The capitalised month name or its abbreviation ("May", "Jun.", "Sept."): capitalised only,
    so "may" the verb and "march" the verb are not months."""
    name = _MONTHS[month - 1]
    abbr = name[:3] + ("t" if month == 9 else "")
    return rf"(?:{name}|{abbr}\.?|{name[:3]}\.?)"


def names_month(text: str, month: int) -> bool:
    return bool(re.search(rf"\b{_month_pattern(month)}(?![a-z])", text))


def names_any_month(text: str) -> bool:
    return any(names_month(text, m) for m in range(1, 13))


def states_year(text: str, year: int) -> bool:
    return bool(re.search(rf"(?<!\d){year}(?!\d)", text))


def states_first_of(text: str, month: int) -> bool:
    """The text states day 1 of the month ("1 May", "1st of May", "May 1", "May 1st", "the first
    of May"); "May 1944" and "1st Division" do not."""
    m = _month_pattern(month)
    return bool(
        re.search(rf"\b1(?:st)?\s+(?:of\s+)?{m}(?![a-z])", text)
        or re.search(
            rf"\b1(?:st)?\s*(?:-|\u2013|to|and)\s*\d+(?:st|nd|rd|th)?\s+(?:of\s+)?{m}(?![a-z])",
            text,
        )
        or re.search(rf"\b{m}\s+1(?:st)?(?![\d])", text)
        or re.search(rf"\b[Tt]he\s+first\s+(?:day\s+)?of\s+{m}(?![a-z])", text)
        or re.search(rf"\b[Ff]irst\s+of\s+{m}(?![a-z])", text)
    )


def label_of(ds: str, precision: Optional[str]) -> Optional[str]:
    """The precision label of a self-describing form: a month, year or quarter form stored as
    ``exact`` is ``month`` / ``year`` / ``quarter``."""
    if (
        precision == "exact"
    ):  # only a label the model gave is corrected; an empty one stays empty
        if _QUARTER.match(ds):
            return "quarter"
        if _ISO_MONTH.match(ds):
            return "month"
        if _ISO_YEAR.match(ds):
            return "year"
    return precision


def _third_form(
    prec: str, year: int, month: int, text: str
) -> Tuple[Optional[str], str]:
    if names_month(text, month):
        return f"{prec}-{year}-{month:02d}", prec
    if not names_any_month(text) and states_year(text, year):
        return (
            f"{prec}-{year}",
            prec,
        )  # no month named at all: a third of the stated year
    return (
        None,
        prec,
    )  # the period is not stated (or the quote names ANOTHER month): unresolved


def _first_day_form(
    ds: str, year: int, month: int, text: str
) -> Tuple[Optional[str], Optional[str]]:
    """A ``-01`` day the quote never states: the month (named) or the year (``-01-01``, stated).
    The label is None when the day stands (the stated label is kept)."""
    if states_first_of(text, month):
        return ds, None
    if names_month(text, month):
        return f"{year}-{month:02d}", "month"
    if month == 1 and not names_any_month(text) and states_year(text, year):
        return str(year), "year"
    return ds, None  # cannot tell (or the quote names another month): as stated


def honest_form(
    date_start: Optional[str],
    date_end: Optional[str],
    precision: Optional[str],
    texts: List[str],
    has_time: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    """``(form to bound, precision label)`` for a date. ``form`` is ``date_start`` unless the stated
    precision says less than its ISO day does; ``None`` = cannot be bounded (unresolved). A stated
    time implies a day, so a day with a time is not collapsed."""
    ds = (date_start or "").strip().lower()
    day = _ISO_DAY.match(ds)
    if not ds or date_end or not day:  # a range, nothing, or a self-describing form
        return ds or None, label_of(ds, precision)
    if precision in _DERIVED_LABELS:  # a label this module gave: re-judged below
        precision = "exact"
    year, month, d = int(day.group(1)), int(day.group(2)), int(day.group(3))
    return _day_form(ds, (year, month, d), precision, " ".join(texts), has_time)


def _day_form(
    ds: str,
    ymd: Tuple[int, int, int],
    precision: Optional[str],
    text: str,
    has_time: bool,
) -> Tuple[Optional[str], Optional[str]]:
    """The form of an ISO day whose stated ``precision`` may say less than the day does."""
    year, month, d = ymd
    if precision in SEASONS:
        return f"{precision}-{year}", precision
    if precision in THIRDS:
        return _third_form(precision, year, month, text)
    if d == 1 and 1 <= month <= 12 and not has_time:
        form, label = _first_day_form(ds, year, month, text)
        return form, label or precision  # None: the stated label stands
    return ds, precision


def mention_texts(record: Dict[str, Any]) -> List[str]:
    """The record's own quote and every mention's quote."""
    texts = [str(record.get("original_text") or "")]
    for m in record.get("event_mentions") or []:
        if isinstance(m, dict):
            texts.append(str(m.get("original_text") or ""))
    return [t for t in texts if t]


def refine(record: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """The record's honest (resolved_earliest, resolved_latest, resolution_method, label), as a
    dict, and the label - without touching ``date_start``."""
    from src.extraction.date_resolution import resolve_date_interval

    form, label = honest_form(
        record.get("date_start"),
        record.get("date_end"),
        record.get("date_precision"),
        mention_texts(record),
        has_time=bool(record.get("time_start") or record.get("time_end")),
    )
    lo, hi, method = resolve_date_interval(
        form, record.get("date_end"), record.get("time_start"), record.get("time_end")
    )
    return {
        "resolved_earliest": lo,
        "resolved_latest": hi,
        "resolution_method": method,
        "date_precision": label,
    }, label or ""


def apply_refined(record: Dict[str, Any]) -> bool:
    """Set the honest interval and label on ``record`` in place. True when anything changed."""
    new, _ = refine(record)
    changed = False
    for key, value in new.items():
        if record.get(key) != value:
            record[key] = value
            changed = True
    return changed


# ---- the stored records ----------------------------------------------------------------------------

_COUNTS = ("dates_checked", "dates_refined", "write_failed")


def repair_dates(out: Path, book: Optional[str] = None) -> Dict[str, int]:
    """Give every stored date record under ``out/dates`` its honest interval and label (idempotent:
    a record already honest is not written). ``book`` is accepted for the link pass; a date is
    shared by the books that cite it and the repair reads only its own data."""
    import copy

    from src.utils.entity_records import load_record
    from src.utils.record_delta import persist_delta

    counts = {k: 0 for k in _COUNTS}
    directory = Path(out) / "dates"
    for f in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        if f.name == "index.json":
            continue
        record = load_record(f, "date_precision")
        if not isinstance(record, dict) or not record.get("date_start"):
            continue
        counts["dates_checked"] += 1
        before = copy.deepcopy(record)
        if apply_refined(record):
            # only the derived fields are written, onto the record's CURRENT content: a mention
            # another writer appended meanwhile is kept (the lost-write guard)
            ok = persist_delta(f, before, record, "date_precision", entity="dates")
            counts["dates_refined" if ok else "write_failed"] += 1
    fields: Dict[str, Any] = dict(counts)
    observe("date_precision", "repaired", status="ok", book=book or "", **fields)
    return counts

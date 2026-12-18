"""The DATE CONTEXT of a passage of a book (owner 2026-12-16), shared by every entity that takes its
date from the text around it (images: ``image_date_place``; logistics: ``logistics_repairs``).

Per book: each sub-event's paragraphs (normalized once), its event, and every Date entity mention
of the sub-event with the paragraph its quote stands in and its ISO bounds. ``nearest`` gives the
dated paragraph closest to a paragraph (within ``MAX_NEARBY_PARAGRAPHS``), ``_span`` the
earliest..latest of a set of mentions with the Date entity and quote of the earliest: the
provenance of an inferred date. No Grok.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_QUOTE_CHARS = 500

_LOAD_QUOTE_CHARS = (
    2000  # a date mention's quote is capped at load: it is matched against text
)

MAX_NEARBY_PARAGRAPHS = (
    10  # a dated paragraph farther from the figure than this says nothing
)

_MIN_NEEDLE_CHARS = (
    20  # a shorter quote would match any paragraph that happens to contain it
)

_ISO_PREFIX = re.compile(r"\d{4}(?:-\d{2}){0,2}")

_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True)
class DateMention:
    """One date mention of a sub-event: its Date entity, bounds, quote and paragraph."""

    date_id: str
    date: str
    date_end: Optional[str]
    sort_start: str
    sort_end: str
    quote: str
    paragraph: Optional[int]
    norm_quote: str = ""  # _norm(quote), once (not per image)
    flat_quote: str = ""  # norm_quote with hyphens as spaces ("d-day" = "d day")


@dataclass
class SubEvent:
    """``paragraphs`` hold the NORMALIZED text (``_norm``, built once per sub-event: every date
    mention and image is matched against them)."""

    event_id: str
    paragraphs: Dict[int, str] = field(default_factory=dict)
    dates: List[DateMention] = field(default_factory=list)


@dataclass
class Book:
    sub_events: Dict[str, SubEvent] = field(default_factory=dict)
    figure_paragraph: Dict[str, int] = field(default_factory=dict)  # figure url -> no.


@dataclass(frozen=True)
class DateChoice:
    basis: str
    date: str
    date_end: Optional[str]
    date_id: Optional[str]
    quote: Optional[str]
    paragraph: Optional[int]


def _norm(text: Any) -> str:
    from src.extraction.images import fold_text

    return re.sub(r"\s+", " ", fold_text(text)).strip()


def _walk(obj: Any):
    """Every dict inside ``obj`` (explicit stack: a deeply nested file cannot exhaust the
    interpreter's recursion limit)."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(reversed(list(cur.values())))
        elif isinstance(cur, list):
            stack.extend(reversed(cur))


def _paragraphs(fulltext: Any) -> Dict[int, str]:
    out: Dict[int, str] = {}
    if isinstance(fulltext, dict):
        for key, text in fulltext.items():
            digits = re.sub(r"\D", "", str(key))
            if digits and isinstance(text, str):
                out[int(digits[:9])] = _norm(text)
    return out


def _load_book(content_dir: Path) -> Book:
    """Sub-events (paragraphs, event) and figure positions of one book's chapters."""
    book = Book()
    for f in sorted(content_dir.glob("*full-event.json")):
        _add_sub_events(book, _read(f))
    for f in sorted(content_dir.glob("*full-parsed.json")):
        _add_figures(book, _read(f))
    return book


def _read(f: Path) -> Any:
    from src.utils.json_io import ALERT, read_json

    return read_json(f, default=None, on_corrupt=ALERT, scope="image_date_place")


def _add_sub_events(book: Book, data: Any) -> None:
    if not isinstance(data, dict):
        return
    event = data.get("Event")
    event_id = str(event.get("EventID") or "") if isinstance(event, dict) else ""
    for node in _walk(data):
        seid = node.get("Sub-eventID")
        if seid and "Sub-event_fulltext" in node:
            book.sub_events[seid] = SubEvent(
                event_id, _paragraphs(node["Sub-event_fulltext"])
            )


def _add_figures(book: Book, data: Any) -> None:
    images = data.get("images") if isinstance(data, dict) else None
    for img in images if isinstance(images, list) else []:
        if not isinstance(img, dict):
            continue
        if img.get("url") and isinstance(img.get("paragraph_number"), int):
            book.figure_paragraph[img["url"]] = img["paragraph_number"]


def _paragraph_of(norm_quote: str, paragraphs: Dict[int, str]) -> Optional[int]:
    """The first paragraph holding the quote's first 60 characters (normalized). A quote under
    20 characters is not located: it would match any paragraph that happens to contain it.
    """
    needle = norm_quote[:60]
    if len(needle) < _MIN_NEEDLE_CHARS:
        return None
    for n in sorted(paragraphs):
        if needle in paragraphs[n]:
            return n
    return None


def _attach_dates(dates_dir: Path, books: Dict[str, Book]) -> None:
    """Every date mention onto its sub-event, with the paragraph its quote stands in."""
    from src.utils.entity_records import is_record_file, load_record

    by_se = {seid: se for b in books.values() for seid, se in b.sub_events.items()}
    for f in sorted(dates_dir.glob("*.json")) if dates_dir.is_dir() else []:
        rec = load_record(f, "image_date_place") if is_record_file(f) else None
        if isinstance(rec, dict) and rec.get("DateID") and rec.get("date_start"):
            _attach_record(rec, by_se)


def _iso_prefix(value: Any) -> Optional[str]:
    """``value`` when it is an ISO date or prefix of one (YYYY, YYYY-MM, YYYY-MM-DD)."""
    text = str(value or "")
    return text if _ISO_PREFIX.fullmatch(text) else None


def _iso_day(value: Any) -> Optional[str]:
    """The YYYY-MM-DD part of an ISO date/time (the resolved bounds are timestamps)."""
    text = str(value or "")[:10]
    return text if _ISO_DAY.fullmatch(text) else None


def _record_bounds(
    rec: Dict[str, Any],
) -> Optional[Tuple[str, Optional[str], str, str]]:
    """(date, date_end, sort_start, sort_end) of a Date record, or None when it has no ISO form.

    ``date``/``date_end`` are ISO only: the record's own when ISO-prefixed, else the day part of
    its resolved bounds ("early-1942-03" -> 1942-03-01..1942-03-10; the raw form stays in the
    mention's quote). Sorting uses the resolved bounds, else the ISO date_start/date_end.
    """
    start = _iso_prefix(rec.get("date_start")) or _iso_day(rec.get("resolved_earliest"))
    if not start:
        return None  # nothing ISO to give, nothing to sort on: skipped for spans and nearest
    end = _iso_prefix(rec.get("date_end")) or _iso_day(rec.get("resolved_latest"))
    low = (
        str(rec.get("resolved_earliest") or "")
        if _iso_day(rec.get("resolved_earliest"))
        else start
    )
    high = (
        str(rec.get("resolved_latest") or "")
        if _iso_day(rec.get("resolved_latest"))
        else (end or start)
    )
    return start, end, low, high


def _attach_record(rec: Dict[str, Any], by_se: Dict[str, SubEvent]) -> None:
    bounds = _record_bounds(rec)
    if bounds is None:
        return
    start, end, low, high = bounds
    for m in rec.get("event_mentions") or []:
        se = by_se.get(str(m.get("Sub_eventID") or "")) if isinstance(m, dict) else None
        if se is None:
            continue
        quote = str(m.get("original_text") or "")[:_LOAD_QUOTE_CHARS]
        norm = _norm(quote)
        se.dates.append(
            DateMention(
                rec["DateID"],
                start,
                end,
                low,
                high,
                quote,
                _paragraph_of(norm, se.paragraphs),
                norm,
                norm.replace("-", " "),
            )
        )


def _span(mentions: List[DateMention], basis: str) -> Optional[DateChoice]:
    """earliest..latest of these mentions; the Date entity and quote are the earliest's."""
    if not mentions:
        return None
    first = min(mentions, key=lambda d: (d.sort_start, d.date))
    last = max(mentions, key=lambda d: (d.sort_end, d.date_end or d.date))
    end = last.date_end or last.date
    return DateChoice(
        basis,
        first.date,
        None if end == first.date else end,
        first.date_id,
        first.quote[:_QUOTE_CHARS] or None,
        first.paragraph,
    )


def nearest(mentions: List[DateMention], at: int) -> List[DateMention]:
    """The date mentions of the dated paragraph closest to paragraph ``at`` (a tie: the one
    before, which the figure follows), at most ``MAX_NEARBY_PARAGRAPHS`` away: a dated paragraph
    farther off says nothing about the figure (the caller falls back to the sub-event range).
    """
    placed = [
        d
        for d in mentions
        if d.paragraph is not None and abs(d.paragraph - at) <= MAX_NEARBY_PARAGRAPHS
    ]
    if not placed:
        return []
    best = min(placed, key=lambda d: (abs(d.paragraph - at), d.paragraph > at))  # type: ignore[operator]
    return [d for d in placed if d.paragraph == best.paragraph]


def _event_dates(book: Book, se: SubEvent) -> List[DateMention]:
    if not se.event_id:
        return []
    return [
        d
        for other in book.sub_events.values()
        if other.event_id == se.event_id
        for d in other.dates
    ]


def _all_dates(books: Dict[str, Book]) -> Dict[str, str]:
    """ISO day -> a DateID of that day (any sub-event), for a date written in an image."""
    out: Dict[str, str] = {}
    for b in books.values():
        for se in b.sub_events.values():
            for d in se.dates:
                out.setdefault(d.date, d.date_id)
    return out


def _load(out: Path) -> Tuple[Dict[str, Book], Dict[str, str]]:
    content = out / "content"
    books = {
        d.name: _load_book(d)
        for d in sorted(content.iterdir())
        if content.is_dir() and d.is_dir()
    }
    _attach_dates(out / "dates", books)
    return books, _all_dates(books)

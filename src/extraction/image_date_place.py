"""Phase 3, deterministic (no Grok): the PLACE and the DATE of each document image (owner 2026-12-16).

The date is the date of the ACTION the image illustrates, never a claim about when the photo was
taken (that is ``dateCreated``, null unless a source states it). Found in this order, the first
that gives one wins, and ``date_basis`` says which:

1. ``caption``         - the caption / title names one of its sub-event's dates;
2. ``image_text``      - a date WRITTEN in the image (``date_in_image``, read verbatim by vision);
3. ``nearby_text``     - the dated paragraph of its sub-event closest to the figure (the
                         paragraph the caption stands in, else the figure's paragraph number);
4. ``sub_event_range`` - the earliest..latest date of its sub-event;
5. ``event_range``     - the earliest..latest date of its event (chapter).

Each keeps its provenance: the DateID of the (first) Date entity, the verbatim text it came from
(``date_source_text``) and its paragraph (``date_paragraph``). A stronger basis is never replaced
by a weaker one, and a date Phase 2 linked from the caption is kept as it is.

The place is the one the caption / title names among its sub-event's places (accents folded,
aliases, the most specific and the lead-sentence name: ``images._LinkIndex``), or the only place
its sub-event mentions (``place_basis``).

Idempotent; every write goes through the schema guard (persist_delta).
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils.observe import observe, observe_warn

_RANK = {
    "caption": 5,
    "image_text": 4,
    "nearby_text": 3,
    "sub_event_range": 2,
    "event_range": 1,
}
_MONTHS: Tuple[str, ...] = tuple(
    str(m)
    for m in "january february march april may june july august september october "
    "november december".split()
)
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
_ALERT_IDS = 20
# a date's own year: this war's years only (a written "6 June 1844" is not this book's date)
_WAR_YEAR = re.compile(r"19[34]\d")
_ISO_PREFIX = re.compile(r"\d{4}(?:-\d{2}){0,2}")
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
# a caption dated relative to the operation ("shortly after H Hour", "on D plus 1"): resolved by
# the book's OWN date mention that uses the same words (the dates step resolved it), never here
_RELATIVE = re.compile(r"\b(?:d[- ]day|d plus \d{1,3}|d\+\d{1,3}|h[- ]hour)\b")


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


# ---- loading --------------------------------------------------------------------------------------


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


# ---- the date -------------------------------------------------------------------------------------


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


def _figure_paragraph(rec: Dict[str, Any], book: Book, se: SubEvent) -> Optional[int]:
    """Where the figure stands: the paragraph its printed caption is, else its parsed number."""
    caption = _norm(rec.get("caption"))[:40]
    if len(caption) >= 8:
        for n in sorted(se.paragraphs):
            if caption in se.paragraphs[n]:
                return n
    return book.figure_paragraph.get(str(rec.get("url") or ""))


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


def parse_written_date(text: str, year_hint: Optional[str]) -> Optional[str]:
    """ISO day of a date written as "6 June 1944", "June 6, 1944", "1944-06-06" (a year-less
    "6 June" takes the sub-event's one year). None for anything else: never a guess."""
    low = _norm(text)
    iso = re.search(r"\b(19[34]\d)-(\d\d)-(\d\d)\b", low)
    if iso:
        return _valid(iso.group(1), int(iso.group(2)), int(iso.group(3)))
    # a month name or its standard abbreviation, never any word that starts like one
    # ("3 marine divisions" is not 3 March)
    months = "|".join(
        sorted({*_MONTHS, *(m[:3] for m in _MONTHS), "sept"}, key=len)[::-1]
    )
    dmy = re.search(rf"\b(\d{{1,2}}) ({months})\.?,? ?(\d{{4}})?\b", low)
    mdy = re.search(rf"\b({months})\.? (\d{{1,2}}),? ?(\d{{4}})?\b", low)
    if dmy:
        day, month, year = dmy.group(1), dmy.group(2), dmy.group(3)
    elif mdy:
        month, day, year = mdy.group(1), mdy.group(2), mdy.group(3)
    else:
        return None
    year = year or year_hint
    if not year or not _WAR_YEAR.fullmatch(year):
        return None  # no year, or one outside 1930-1949: never a guess
    return _valid(year, _MONTHS.index(_month(month)) + 1, int(day))


def _month(word: str) -> str:
    return next(m for m in _MONTHS if m.startswith(word[:3]))


def _valid(year: str, month: int, day: int) -> Optional[str]:
    from datetime import date

    try:
        return date(int(year), month, day).isoformat()
    except ValueError:
        return None


def _one_year(se: SubEvent) -> Optional[str]:
    """The sub-event's year when all its dates share one (for a year-less written date)."""
    years = {d.date[:4] for d in se.dates if d.date[:4].isdigit()}
    return years.pop() if len(years) == 1 else None


def _image_text_date(
    rec: Dict[str, Any], se: SubEvent, all_dates: Dict[str, str]
) -> Optional[DateChoice]:
    written = (rec.get("date_in_image") or {}).get("text")
    iso = parse_written_date(str(written), _one_year(se)) if written else None
    if not iso:
        return None
    own = next((d.date_id for d in se.dates if d.date == iso), None)
    date_id = own or all_dates.get(iso)
    return DateChoice(
        "image_text", iso, None, date_id, str(written)[:_QUOTE_CHARS], None
    )


def _relative_caption_date(text: str, se: SubEvent, book: Book) -> Optional[DateChoice]:
    """The date a caption states relative to the operation, from a date mention of its
    sub-event (else of its book) whose quote uses the same words."""
    phrases = {
        _norm(m.group(0)).replace("-", " ") for m in _RELATIVE.finditer(_norm(text))
    }
    if not phrases:
        return None
    pools = (se.dates, [d for s in book.sub_events.values() for d in s.dates])
    for pool in pools:
        hit = _one_day_using(pool, phrases)
        if hit:
            return DateChoice(
                "caption",
                hit.date,
                None,
                hit.date_id,
                text.strip()[:_QUOTE_CHARS],
                None,
            )
    return None


def _one_day_using(pool: List[DateMention], phrases: set) -> Optional[DateMention]:
    """The mention of the one day whose quotes use these words, as whole words ("d plus 1" is
    not "d plus 10"; None: none, or several days)."""
    words = [re.compile(rf"(?<!\w){re.escape(p)}(?!\w)") for p in phrases]
    hits = [d for d in pool if any(w.search(d.flat_quote) for w in words)]
    return hits[0] if len({d.date for d in hits}) == 1 else None


def _own_text(rec: Dict[str, Any]) -> str:
    """The image's own words: title, then caption, as separate sentences (a title without a full
    stop must not run into the caption's lead sentence)."""
    title = str(rec.get("image_title") or "").strip().rstrip(".")
    if title.lower() == "untitled":
        title = ""  # Phase 2's placeholder (images.py) names nothing
    caption = str(rec.get("caption") or "").strip()
    return ". ".join(t for t in (title, caption) if t)


def choose_date(
    rec: Dict[str, Any],
    book: Book,
    se: SubEvent,
    date_links: Any,
    all_dates: Dict[str, str],
) -> Optional[DateChoice]:
    """The strongest date this image has (module docstring)."""
    text = _own_text(rec)
    return (
        _caption_date(rec, text, date_links)
        or _relative_caption_date(text, se, book)
        or _image_text_date(rec, se, all_dates)
        or _nearby_date(rec, book, se)
        or _span(se.dates, "sub_event_range")
        or _span(_event_dates(book, se), "event_range")
    )


def _caption_date(
    rec: Dict[str, Any], text: str, date_links: Any
) -> Optional[DateChoice]:
    date_id, label, basis = date_links.link_with_basis(rec["Sub-eventID"], text)
    if date_id and basis == "caption":
        return DateChoice(
            "caption", str(label), None, date_id, text.strip()[:_QUOTE_CHARS], None
        )
    return None


def _nearby_date(rec: Dict[str, Any], book: Book, se: SubEvent) -> Optional[DateChoice]:
    at = _figure_paragraph(rec, book, se)
    return None if at is None else _span(nearest(se.dates, at), "nearby_text")


def _event_dates(book: Book, se: SubEvent) -> List[DateMention]:
    if not se.event_id:
        return []
    return [
        d
        for other in book.sub_events.values()
        if other.event_id == se.event_id
        for d in other.dates
    ]


def _tag_phase2_basis(rec: Dict[str, Any], choice: Optional[DateChoice]) -> None:
    """A date Phase 2 linked (``date`` set, no ``date_basis``): tagged ``caption`` on first sight
    ONLY when the caption / title names that very date (``choice`` is the caption's date and it
    is the record's). Otherwise it stays untagged and ranks 0, so a better basis replaces it.
    """
    if not rec.get("date") or rec.get("date_basis") or choice is None:
        return
    same = choice.date == rec["date"] or (
        choice.date_id is not None and choice.date_id == rec.get("DateID")
    )
    if choice.basis == "caption" and same:
        rec["date_basis"] = "caption"
        rec.setdefault("date_source_text", choice.quote)


def _stronger(rec: Dict[str, Any], choice: DateChoice) -> bool:
    if choice.date_id is None and rec.get("DateID"):
        return False  # a date written in the image, with no entity, never drops a linked one
    return _RANK[choice.basis] > _RANK.get(str(rec.get("date_basis") or ""), 0)


def _apply_date(rec: Dict[str, Any], choice: DateChoice) -> None:
    rec.update(
        date=choice.date,
        date_end=choice.date_end,
        DateID=choice.date_id,
        date_basis=choice.basis,
        date_source_text=choice.quote,
        date_paragraph=choice.paragraph,
    )


# ---- the place ------------------------------------------------------------------------------------


def _apply_place(rec: Dict[str, Any], place_links: Any) -> bool:
    if rec.get("PlaceID"):
        return False
    text = _own_text(rec)
    place_id, name, basis = place_links.link_with_basis(rec["Sub-eventID"], text)
    if not place_id:
        return False
    rec.update(PlaceID=place_id, place_name=name, place_basis=basis)
    return True


# ---- the step -------------------------------------------------------------------------------------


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


def _one(
    rec: Dict[str, Any],
    books: Dict[str, Book],
    links: Tuple[Any, Any],
    all_dates: Dict[str, str],
    counts: Dict[str, int],
    no_entity: List[str],
) -> None:
    from src.extraction.images import book_from_image_source

    book = books.get(book_from_image_source(rec))
    se = book.sub_events.get(str(rec.get("Sub-eventID") or "")) if book else None
    if book is None or se is None:
        counts["no_sub_event"] += 1
        return
    if _apply_place(rec, links[0]):
        counts["place_linked"] += 1
    _date_step(rec, book, se, (links[1], all_dates), counts, no_entity)


def _date_step(
    rec: Dict[str, Any],
    book: Book,
    se: SubEvent,
    dates: Tuple[Any, Dict[str, str]],
    counts: Dict[str, int],
    no_entity: List[str],
) -> None:
    choice = choose_date(rec, book, se, dates[0], dates[1])
    _tag_phase2_basis(rec, choice)
    if choice and choice.basis == "image_text" and choice.date_id is None:
        counts["image_date_without_entity"] += 1
        no_entity.append(str(rec.get("ImageID") or ""))
    if choice and _stronger(rec, choice):
        _apply_date(rec, choice)
        counts[f"date_{choice.basis}"] += 1
    if not rec.get("date"):
        counts["date_missing"] += 1


def link_image_dates_places(out: Path) -> Dict[str, int]:
    """Fill the place and date of every document image under ``out/images`` (module docstring)."""
    from src.extraction.images import _date_links, _place_links
    from src.utils.entity_records import is_record_file, load_record
    from src.utils.record_delta import persist_delta

    counts: Dict[str, int] = {
        k: 0
        for k in ("images", "changed", "write_refused", "no_sub_event", "place_linked")
    }
    counts.update({f"date_{b}": 0 for b in _RANK})
    counts["date_missing"] = 0
    counts["image_date_without_entity"] = 0
    no_entity: List[str] = []
    images = out / "images"
    if not images.is_dir():
        return counts
    books, all_dates = _load(out)
    links = (_place_links(out / "places"), _date_links(out / "dates"))
    for f in sorted(images.glob("*.json")):
        rec = load_record(f, "image_date_place") if is_record_file(f) else None
        if not isinstance(rec, dict) or not rec.get("ImageID"):
            continue
        counts["images"] += 1
        before = copy.deepcopy(rec)
        _one(rec, books, links, all_dates, counts, no_entity)
        if rec != before:
            ok = persist_delta(f, before, rec, "images")
            counts["changed" if ok else "write_refused"] += 1
    _report(counts, no_entity)
    return counts


def _report(counts: Dict[str, int], no_entity: List[str]) -> None:
    fields: Dict[str, Any] = dict(counts)
    observe("image_date_place", "summary", status="ok", **fields)
    if no_entity:
        observe_warn(
            "image_date_place",
            "image_date_without_entity",
            note="a date written in the image has no Date entity; check the date (Phase 2 dates "
            "for its chapter) - the image keeps the date without a DateID",
            count=len(no_entity),
            image_ids=no_entity[:_ALERT_IDS],
        )
    if counts["date_missing"]:
        observe_warn(
            "image_date_place",
            "date_missing",
            note="document images with a sub-event still have no date: neither their sub-event "
            "nor its event has a dated mention. Check the dates of those chapters (Phase 2)",
            count=counts["date_missing"],
        )
    if counts["write_refused"]:
        observe_warn(
            "image_date_place",
            "write_refused",
            note="image records were not updated (the schema guard refused them; see "
            "write_json.update_refused lines); fix the cause and re-run Phase 3",
            count=counts["write_refused"],
        )

"""The date and the place of a weather statement from its CONTEXT (no Grok, deterministic).

A weather record must carry a date (and the DateID of that Date entity: owner 2026-12-16) and,
when the text allows, a place. When the statement does not carry its own, they are found in the
sub-event it was quoted from, in this order (the first that answers wins; ``date_basis`` says which):

1. ``same_sentence``   - a Date entity of the sub-event was extracted from the same sentence;
2. ``same_paragraph``  - ... from the same paragraph;
3. ``nearby_text``     - ... from the nearest dated paragraph (at most ``MAX_NEARBY`` away);
4. ``sub_event_range`` - the earliest..latest date of the sub-event;
5. ``event_range``     - the earliest..latest date of the event (chapter).

(``stated`` is the statement's own date; it never comes through here.) The place is the one the
quote names among the places of its sub-event (``quote``), else the sub-event's only place
(``sub_event_only``).

TODO: switch to ``src/extraction/date_context`` (fix/logistics, fix/images-date-place) after those
branches merge: this is the minimal local form, over the same Date entities and paragraphs.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.utils.observe import observe_warn_counted

MAX_NEARBY = 10  # a dated paragraph farther than this says nothing about the statement
_MIN_NEEDLE = 20  # a shorter quote would match any paragraph that happens to contain it
_ISO = re.compile(r"\d{4}(?:-\d{2}(?:-\d{2})?)?")


def norm(text: Any) -> str:
    """Text folded for matching: accents removed, case and whitespace collapsed."""
    folded = unicodedata.normalize("NFKD", str(text or ""))
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", folded).strip().lower()


@dataclass(frozen=True)
class DateMention:
    """One Date entity extracted from a sub-event: its ids, bounds and quote."""

    date_id: str
    date: str
    date_end: Optional[str]
    quote: str
    norm_quote: str
    paragraph: Optional[int]


@dataclass(frozen=True)
class DateChoice:
    basis: str
    date: str
    date_end: Optional[str]
    date_id: str
    source_text: Optional[str]
    paragraph: Optional[int]


@dataclass
class Context:
    """What the link pass of this book knows: paragraphs, dates and places per sub-event."""

    paragraphs: Dict[str, Dict[int, str]] = field(default_factory=dict)
    event_of: Dict[str, str] = field(default_factory=dict)
    dates: Dict[str, List[DateMention]] = field(default_factory=dict)
    places: Dict[str, Set[str]] = field(default_factory=dict)
    place_names: Dict[str, List[str]] = field(default_factory=dict)
    place_display: Dict[str, str] = field(default_factory=dict)

    def sub_events_of(self, event_id: str) -> List[str]:
        return [s for s, e in self.event_of.items() if e == event_id]


def _read(f: Path, what: str) -> Any:
    import json

    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        observe_warn_counted(
            "weather",
            f"{what}_unreadable",
            key=(type(e).__name__,),
            note=f"a {what} file could not be read, so weather dates / places cannot use it as "
            "context; fix or restore the file, then re-run Phase 3",
            file=f.name,
            error=type(e).__name__,
        )
        return None


def _paragraphs(fulltext: Any) -> Dict[int, str]:
    out: Dict[int, str] = {}
    if isinstance(fulltext, dict):
        for key, text in fulltext.items():
            digits = re.sub(r"\D", "", str(key))
            if digits and isinstance(text, str):
                out[int(digits[:9])] = norm(text)
    return out


def _add_event(ctx: Context, event: Any) -> None:
    if not isinstance(event, dict):
        return
    for se in event.get("Sub-events") or []:
        sid = se.get("Sub-eventID") if isinstance(se, dict) else None
        if sid:
            ctx.event_of[sid] = str(event.get("EventID") or "")
            ctx.paragraphs[sid] = _paragraphs(se.get("Sub-event_fulltext"))


def _load_events(out: Path, ctx: Context) -> None:
    for f in sorted((out / "content").rglob("*-event.json")):
        data = _read(f, "event")
        _add_event(ctx, data.get("Event") if isinstance(data, dict) else None)


def paragraph_of(needle: str, paragraphs: Dict[int, str]) -> Optional[int]:
    """The number of the first paragraph holding ``needle`` (normalized), else None."""
    n = needle[:200]
    if len(n) < _MIN_NEEDLE:
        return None
    for number, text in sorted(paragraphs.items()):
        if n in text:
            return number
    return None


def _iso_or_none(value: Any) -> Optional[str]:
    text = str(value or "")
    return text if _ISO.fullmatch(text) else None


def _record_dates(rec: Any) -> Optional[Tuple[str, Optional[str]]]:
    """(date_start, date_end) of a Date entity that states a day (YYYY[-MM[-DD]]), else None: an
    approximate / unresolved date states none."""
    if not isinstance(rec, dict) or not rec.get("DateID"):
        return None
    start = _iso_or_none(rec.get("date_start"))
    return (start, _iso_or_none(rec.get("date_end"))) if start else None


def _add_date(
    ctx: Context, rec: Dict[str, Any], span: Tuple[str, Optional[str]]
) -> None:
    for m in rec.get("event_mentions") or []:
        sid = m.get("Sub_eventID") if isinstance(m, dict) else None
        if not sid or (ctx.event_of and sid not in ctx.event_of):
            continue  # not a sub-event of the events this context was built for
        quote = str(m.get("original_text") or "")
        ctx.dates.setdefault(sid, []).append(
            DateMention(
                rec["DateID"],
                span[0],
                span[1],
                quote,
                norm(quote),
                paragraph_of(norm(quote), ctx.paragraphs.get(sid, {})),
            )
        )


def _load_dates(out: Path, ctx: Context) -> None:
    from src.utils.entity_records import is_record_file

    for f in sorted((out / "dates").glob("*.json")):
        if is_record_file(f):
            rec = _read(f, "date")
            span = _record_dates(rec)
            if span:
                _add_date(ctx, rec, span)
    for mentions in ctx.dates.values():
        mentions.sort(key=lambda d: (d.date, d.date_id))


def _add_place(ctx: Context, rec: Dict[str, Any]) -> None:
    from src.extraction.places import _record_names

    pid = rec["PlaceID"]
    ctx.place_names[pid] = _record_names(rec)
    ctx.place_display[pid] = str(rec.get("current_name") or rec.get("name") or "")
    for m in rec.get("event_mentions") or []:
        sid = m.get("Sub_eventID") if isinstance(m, dict) else None
        if sid:
            ctx.places.setdefault(sid, set()).add(pid)


def _load_places(out: Path, ctx: Context) -> None:
    from src.utils.entity_records import is_record_file

    for f in sorted((out / "places").glob("*.json")):
        rec = _read(f, "place") if is_record_file(f) else None
        if isinstance(rec, dict) and rec.get("PlaceID"):
            _add_place(ctx, rec)


def load_context(out: Path) -> Context:
    """The context of every book under ``out`` (content events, dates, places)."""
    ctx = Context()
    _load_events(out, ctx)
    _load_dates(out, ctx)
    _load_places(out, ctx)
    return ctx


def context_for_event(event_data: Any, out: Path) -> Context:
    """The context of ONE chapter (its event file already loaded): Phase 2 asks per chapter, so
    only its sub-events' dates and places are read."""
    ctx = Context()
    _add_event(ctx, event_data.get("Event") if isinstance(event_data, dict) else None)
    _load_dates(out, ctx)
    _load_places(out, ctx)
    return ctx


def _choice(basis: str, d: DateMention) -> DateChoice:
    return DateChoice(
        basis, d.date, d.date_end, d.date_id, d.quote or None, d.paragraph
    )


def _span(basis: str, mentions: List[DateMention]) -> Optional[DateChoice]:
    """The earliest..latest date of ``mentions``; the DateID is the earliest one's."""
    if not mentions:
        return None
    first = min(mentions, key=lambda d: (d.date, d.date_id))
    last = max(mentions, key=lambda d: (d.date_end or d.date, d.date_id))
    end = last.date_end or last.date
    return DateChoice(
        basis, first.date, end if end != first.date else None, first.date_id, None, None
    )


def _near_text(dates: List[DateMention], para: int) -> Optional[DateMention]:
    dated = [d for d in dates if d.paragraph is not None]
    if not dated:
        return None
    best = min(dated, key=lambda d: (abs(d.paragraph - para), d.paragraph, d.date))  # type: ignore[operator]
    return best if abs(best.paragraph - para) <= MAX_NEARBY else None  # type: ignore[operator]


def _paragraph_choice(
    ctx: Context, sub_event_id: str, mine: List[DateMention], q: str
) -> Optional[DateChoice]:
    """The date of the statement's own paragraph, else of the nearest dated paragraph."""
    para = paragraph_of(q, ctx.paragraphs.get(sub_event_id, {}))
    if para is None:
        return None
    in_para = [d for d in mine if d.paragraph == para]
    if in_para:
        return _choice("same_paragraph", in_para[0])
    near = _near_text(mine, para)
    return _choice("nearby_text", near) if near else None


def _same_text(
    ctx: Context, sub_event_id: str, mine: List[DateMention], q: str
) -> Optional[DateChoice]:
    """The date extracted from the statement's own sentence, paragraph, or the nearest dated
    paragraph (in that order), or None."""
    same = [
        d for d in mine if d.norm_quote and (q in d.norm_quote or d.norm_quote in q)
    ]
    if same:
        return _choice("same_sentence", same[0])
    return _paragraph_choice(ctx, sub_event_id, mine, q)


def choose_date(
    ctx: Context, event_id: str, sub_event_id: str, quote: Optional[str]
) -> Optional[DateChoice]:
    """The date of a statement quoted from ``sub_event_id`` (None: no date anywhere in its event;
    the caller reviews it, it is never dropped silently)."""
    mine = ctx.dates.get(sub_event_id, [])
    q = norm(quote)
    found = _same_text(ctx, sub_event_id, mine, q) if q and mine else None
    if found:
        return found
    eid = event_id or ctx.event_of.get(sub_event_id, "")
    in_event = (
        [d for s in ctx.sub_events_of(eid) for d in ctx.dates.get(s, [])] if eid else []
    )
    return _span("sub_event_range", mine) or _span("event_range", in_event)


def _target_choice(
    ctx: Context, sub_event_id: str, mine: List[DateMention], q: str
) -> Optional[DateChoice]:
    """The date the statement's own sentence / paragraph carries (never a nearby paragraph: that
    one says nothing about the day a forecast is FOR)."""
    found = _same_text(ctx, sub_event_id, mine, q) if q and mine else None
    return found if found and found.basis != "nearby_text" else None


def _usable_dates(
    mine: List[Any], day: Optional[str], skip: Optional[Any]
) -> List[Any]:
    """The sub-event's Date entities that are not the target day nor in the skipped paragraph."""
    return [d for d in mine if d.date != day and (skip is None or d.paragraph != skip)]


def _day_in_paragraph(mine: List[Any], para: Optional[Any], day: Optional[str]) -> bool:
    return para is not None and any(d.paragraph == para and d.date == day for d in mine)


def _event_dates(
    ctx: Context,
    event_id: str,
    sub_event_id: str,
    day: Optional[str],
    skip: Optional[Any],
) -> List[Any]:
    """Every Date entity of the event that is not the target day (nor the target's paragraph)."""
    eid = event_id or ctx.event_of.get(sub_event_id, "")
    return [
        d
        for s in (ctx.sub_events_of(eid) if eid else [])
        for d in ctx.dates.get(s, [])
        if d.date != day and not (s == sub_event_id and skip and d.paragraph == skip)
    ]


def choose_forecast_dates(
    ctx: Context,
    event_id: str,
    sub_event_id: str,
    quote: Optional[str],
    target: Optional[str] = None,
) -> Tuple[Optional[str], Optional[DateChoice]]:
    """``(forecast_for, made)`` of a forecast quoted from ``sub_event_id``.

    A date in the forecast's own sentence / paragraph is the day it is FOR (the target), never the
    day it was made. The made-date comes only from ``nearby_text`` / ``sub_event_range`` /
    ``event_range``, over the Date entities that are neither on the target day nor in the paragraph
    the target came from, so ``made.date`` never equals the target. ``target`` (an old record's
    date, which WAS the target) replaces the one found in the text. Either part may be None.
    """
    mine = ctx.dates.get(sub_event_id, [])
    q = norm(quote)
    para = paragraph_of(q, ctx.paragraphs.get(sub_event_id, {})) if q else None
    found = None if target else _target_choice(ctx, sub_event_id, mine, q)
    day = target or (found.date if found else None)
    skip = para if (found or _day_in_paragraph(mine, para, day)) else None
    usable = _usable_dates(mine, day, skip)
    made = _near_text(usable, para) if para is not None else None
    if made:
        return day, _choice("nearby_text", made)
    return day, _span("sub_event_range", usable) or _span(
        "event_range", _event_dates(ctx, event_id, sub_event_id, day, skip)
    )


def choose_place(
    ctx: Context, sub_event_id: str, quote: Optional[str]
) -> Optional[Dict[str, str]]:
    """``{PlaceID, basis}``: the place the quote names among its sub-event's places (the longest
    name, whole words), else the sub-event's only place; None when it is ambiguous or unknown.
    """
    pids = ctx.places.get(sub_event_id, set())
    q = norm(quote)
    best: Optional[str] = None
    best_len = 0
    for pid in sorted(pids):
        for name in ctx.place_names.get(pid, []):
            n = norm(name)
            if (
                len(n) >= 4
                and len(n) > best_len
                and re.search(rf"\b{re.escape(n)}\b", q)
            ):
                best, best_len = pid, len(n)
    if best:
        return {"PlaceID": best, "basis": "quote"}
    if len(pids) == 1:
        return {"PlaceID": next(iter(pids)), "basis": "sub_event_only"}
    return None


# ---- statements that cannot be dated ----------------------------------------------------------------

NEEDS_DATE_FILE = (
    ".needs_date.json"  # control file: statements parked until they have a date
)
_SAMPLE = 5


def statement_key(entry: Dict[str, Any]) -> str:
    """A hash of the WHOLE statement (sub-event, type, place, forecast_for, quote): two distinct
    statements never share a key, one statement always has the same."""
    import hashlib
    import json

    parts = [
        str(entry.get(k) or "")
        for k in (
            "Sub_eventID",
            "observation_type",
            "place_name",
            "forecast_for",
            "original_text",
        )
    ]
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()[:20]


def write_review(weather_dir: Path, entries: List[Dict[str, Any]]) -> None:
    """Merge ``entries`` into the review list (no duplicate statement: keyed on ``statement_key``),
    under the file lock."""
    from src.utils.file_lock import locked_json

    with locked_json(weather_dir / NEEDS_DATE_FILE) as (data, save):
        if not isinstance(data, dict):  # valid JSON but not the review object: rebuilt
            data = {}
        listed = data.setdefault("review", [])
        have = {r.get("key") or statement_key(r) for r in listed}
        fresh = []
        for e in entries:
            key = e.get("key") or statement_key(e)
            if key not in have:
                have.add(key)
                fresh.append({**e, "key": key})
        if fresh:
            listed.extend(fresh)
            save(data)


def _is_resolved(entry: Dict[str, Any], ids: set, stmts: set) -> bool:
    """True when the review ``entry`` now has a record (by WeatherID, else by statement)."""
    wid = entry.get("WeatherID")
    if wid:
        return wid in ids
    return (entry.get("key") or statement_key(entry)) in stmts


def prune_review(
    weather_dir: Path,
    weather_ids: Iterable[str] = (),
    statements: Iterable[str] = (),
) -> int:
    """Drop the entries that now have a record: ``weather_ids`` (an entry parked by the repair
    pass, whose record file exists and is now dated) or ``statements`` (the ``statement_key`` of an
    entry parked by Phase 2, now written: the WHOLE statement, so two that differ only by place
    are told apart). Returns how many were dropped.
    """
    from src.utils.file_lock import locked_json

    ids, stmts = set(weather_ids), set(statements)
    if not (ids or stmts) or not (weather_dir / NEEDS_DATE_FILE).exists():
        return 0
    with locked_json(weather_dir / NEEDS_DATE_FILE) as (data, save):
        if not isinstance(data, dict):
            return 0
        listed = data.get("review") or []
        kept = [r for r in listed if not _is_resolved(r, ids, stmts)]
        if len(kept) != len(listed):
            data["review"] = kept
            save(data)
        return len(listed) - len(kept)


def alert_needs_date(weather_dir: Path) -> None:
    """ONE warning per run, on the LIVE count of the review list (nothing waiting: no alert)."""
    from src.utils.json_io import ALERT, read_json

    path = weather_dir / NEEDS_DATE_FILE
    data = read_json(
        path,
        default=None,
        on_corrupt=ALERT,
        scope="weather",
        note=f"{path} is unreadable, so the count of undated weather statements cannot be shown. "
        "The file is derived: delete it and re-run the weather repair (Phase 3) to rebuild it; "
        "this run continues",
    )
    listed = data.get("review") or [] if isinstance(data, dict) else []
    if not listed:
        return
    observe_warn_counted(
        "weather",
        "needs_date",
        key=("run",),
        every=10**9,
        note=f"{len(listed)} weather statement(s) have no date, even from their event's dates, "
        f"and are NOT weather records (listed in {NEEDS_DATE_FILE}, reason per item): fix the "
        "dates step for that chapter (or add the Date entity), then re-run Phase 2 weather for "
        "it (a record parked by the repair pass is dated by re-running Phase 3)",
        file=str(weather_dir / NEEDS_DATE_FILE),
        sample=",".join(str(e.get("Sub_eventID"))[:12] for e in listed[:_SAMPLE]),
    )

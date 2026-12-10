"""Point a mention at the sub-event its quote is in (provenance P2-Q1 repair, 2026-12-09).

The provenance validation (``scripts/validate_provenance`` P2-Q1) fails a mention whose
``original_text`` is not in the sub-event it names but IS, word for word, elsewhere in the
chapter: the extractor attached it to the wrong part of the text (USA-E-XChannel: a date and a
people-group mention quoting "The Combined Chiefs of Staff in September made him temporarily
responsible ...", which is in paragraph 77, of another sub-event). The right place is in the
data, so the mention is moved - deterministically, no Grok call - when, and only when:

* its quote is long enough to prove a location (``quote_match.too_short`` is False);
* the quote is NOT in any paragraph of the sub-event the mention names;
* it IS, as whole words, in the paragraphs of exactly ONE other sub-event of the same Event.

The mention then names that sub-event everywhere it names one: its id (the spelling the record
uses), its ``Sub_event_Name`` / ``Sub-event_Name``, and its paragraph locator (``paragraph_numbers``
/ ``paragraphs``) when it has one. Each move is logged with the old and the new sub-event (the
audit trail). Anything else (ambiguous, not found, too short) is left as it is and counted: the
validator still reports it. Bibliography mentions are placed by their notes
(``footnote_sub_events``), not here. Idempotent.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils.observe import observe

logger = logging.getLogger(__name__)

_PARAGRAPH_KEY = re.compile(r"Paragraph_(\d+)")
_NAME_FIELDS = ("Sub_event_Name", "Sub-event_Name")
_LOCATOR_FIELDS = ("paragraph_numbers", "paragraphs")
_COUNTS = (
    "records_changed",
    "mentions_moved",
    "in_place",
    "ambiguous",
    "not_in_any_sub_event",
    "too_short",
    "write_failed",
)


@dataclass
class SubEvent:
    name: str
    paragraphs: List[Tuple[int, str]] = field(
        default_factory=list
    )  # (number, normalised text)


# EventID -> {Sub-eventID: SubEvent}
EventText = Dict[str, Dict[str, SubEvent]]


def _paragraphs(text: Any) -> List[Tuple[int, str]]:
    """``(number, normalised text)`` of a sub-event's ``Sub-event_fulltext`` paragraphs."""
    from src.utils.quote_match import normalize

    out = []
    for key, value in (text or {}).items() if isinstance(text, dict) else ():
        m = _PARAGRAPH_KEY.fullmatch(str(key))
        if m and isinstance(value, str):
            out.append((int(m.group(1)), normalize(value)))
    return out


def _event_sub_events(event: Dict[str, Any]) -> Dict[str, SubEvent]:
    return {
        str(se["Sub-eventID"]): SubEvent(
            str(se.get("Sub-event_Name") or se.get("Sub_event_Name") or ""),
            _paragraphs(se.get("Sub-event_fulltext")),
        )
        for se in event.get("Sub-events") or []
        if isinstance(se, dict) and se.get("Sub-eventID")
    }


def sub_event_texts(out: Path, book: Optional[str]) -> EventText:
    """The name and normalised paragraph texts of every sub-event of the local event files."""
    from src.extraction.sub_event_links import _event_files
    from src.utils.entity_records import load_record

    texts: EventText = {}
    for ef in _event_files(Path(out), book):
        data = load_record(ef, "quote_relocation")
        event = data.get("Event") if isinstance(data, dict) else None
        if isinstance(event, dict) and event.get("EventID"):
            texts[str(event["EventID"])] = _event_sub_events(event)
    return texts


def _holding(quote: str, sub: Optional[SubEvent]) -> List[int]:
    from src.utils.quote_match import contains

    return [n for n, t in (sub.paragraphs if sub else []) if contains(t, quote)]


def _the_one_place(
    quote: str, subs: Dict[str, SubEvent], current: str, counts: Dict[str, int]
) -> Optional[Tuple[str, List[int]]]:
    """(the sub-event, its paragraphs) holding ``quote`` when it is in exactly one sub-event
    other than ``current`` and not in ``current``; else None, counted."""
    if _holding(quote, subs.get(current)):
        counts["in_place"] += 1
        return None
    hits = {sid: _holding(quote, sub) for sid, sub in subs.items() if sid != current}
    hits = {sid: nums for sid, nums in hits.items() if nums}
    if len(hits) != 1:
        counts["ambiguous" if hits else "not_in_any_sub_event"] += 1
        return None
    return next(iter(hits.items()))


def _point_at(m: Dict[str, Any], sub_id: str, sub: SubEvent, nums: List[int]) -> None:
    """Make every field of ``m`` that names a sub-event name ``sub_id`` (spellings kept)."""
    from src.utils.entity_records import SUBEVENT_FIELDS

    for keys, value in (
        (SUBEVENT_FIELDS, sub_id),
        (_NAME_FIELDS, sub.name),
        (_LOCATOR_FIELDS, nums),
    ):
        for k in keys:
            if k in m and (m.get(k) or keys is not SUBEVENT_FIELDS):
                m[k] = value


def relocate_mention(
    m: Dict[str, Any], texts: EventText, counts: Dict[str, int], where: str = ""
) -> bool:
    """Move one mention to the one sub-event its quote is in. True when changed."""
    from src.utils.entity_records import mention_sub_event
    from src.utils.quote_match import normalize, too_short

    subs = texts.get(str(m.get("EventID") or ""))
    current = mention_sub_event(m)
    quote = normalize(m.get("original_text"))
    if not (subs and current and quote):
        return False
    if too_short(quote):
        counts["too_short"] += 1
        return False
    place = _the_one_place(quote, subs, current, counts)
    if place is None:
        return False
    sub_id, nums = place
    _point_at(m, sub_id, subs[sub_id], nums)
    counts["mentions_moved"] += 1
    observe(  # the audit trail of one move
        "quote_relocation",
        "moved",
        status="ok",
        record=where,
        EventID=str(m.get("EventID")),
        from_sub_event=current,
        to_sub_event=sub_id,
        paragraphs=",".join(map(str, nums)),
    )
    return True


def _relocate_record(
    f: Path, name: str, texts: EventText, counts: Dict[str, int]
) -> None:
    from src.utils.entity_records import iter_mentions, load_record
    from src.utils.file_lock import write_json_with_lock

    rec = load_record(f, "quote_relocation")
    if not isinstance(rec, dict):
        return
    mentions = [m for m in iter_mentions(rec) if isinstance(m, dict)]
    where = f"{name}/{f.name}"
    if sum(relocate_mention(m, texts, counts, where) for m in mentions):
        written = write_json_with_lock(
            f, rec, entity=name
        )  # a refusal is alerted there
        counts["records_changed" if written else "write_failed"] += 1


def relocate_quotes(out: Path, book: Optional[str] = None) -> Dict[str, int]:
    """Repair every misplaced mention of ``book`` (or every book) under ``out``; a changed record
    is written through its schema guard. Returns the counts."""
    from src.extraction.sub_event_links import _record_files, linked_entities

    counts = {k: 0 for k in _COUNTS}
    texts = sub_event_texts(Path(out), book)
    for name, _pk, key in linked_entities() if texts else ():
        directory = Path(out) / name
        if key != "bibliography" and directory.is_dir():
            for f in _record_files(directory):
                _relocate_record(f, name, texts, counts)
    fields: Dict[str, Any] = dict(counts)
    observe("quote_relocation", "relocated", status="ok", book=book or "", **fields)
    return counts

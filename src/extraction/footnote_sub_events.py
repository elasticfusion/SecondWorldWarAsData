"""Place every bibliography mention in the sub-event that cites it (D38; 2026-12-09).

A bibliography mention names its book, chapter and note number, but the deterministic pass and
the Grok supplemental pass never recorded the sub-event: on USA-E-XChannel all 1,226 bibliography
records linked to no sub-event, and every sub-event's ``bibliography`` / ``cited_sources`` list
was empty (``sub_event_links.links_incomplete``). The event pass already records, per sub-event,
the text it covers by paragraph (``Sub-event_fulltext``: ``Paragraph_004`` ...), and Phase 1
records the paragraph each note marker sits in (``footnotes[].paragraph_number``), so the place is
DERIVED from where the note is in the text - no Grok call:

    the note numbered N in chapter C  ->  the paragraph P of its marker (C's parsed file)
                                       ->  the sub-event of C's event whose text holds P;
    without the parsed file (or P in no sub-event): the sub-event whose Footnote_References
    lists N. The event's EventID is set when the mention had none.

Measured on USA-E-XChannel (2026-12-09) against the sub-events Grok named: the paragraph rule
agreed on 858 of 861 notes and placed 2,420 of 2,424 numbered mentions; Footnote_References
alone agreed on 96% and left a fifth unplaced (the event pass does not list every note).

Each placed mention gets ``EventID`` + ``Sub-eventID`` on the record itself (provenance stays on
the record), and two mentions of the same note (the deterministic one and the Grok one) become one
(``entity_records.citation_identity``). A mention whose note no sub-event cites, or whose stored
EventID is another event's, is left as it is and counted (the link step's ``links_incomplete``
alert then names the records). Idempotent: an anchored record is not rewritten.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils.observe import observe

logger = logging.getLogger(__name__)


@dataclass
class Chapter:
    """Where a chapter's notes are: its EventID, each note's paragraph (parsed file), each
    paragraph's sub-event, and the Footnote_References lists (the fallback)."""

    event_id: str
    note_paragraph: Dict[str, int] = field(default_factory=dict)
    paragraph_sub_event: Dict[int, str] = field(default_factory=dict)
    listed: Dict[str, str] = field(default_factory=dict)
    note_text: Dict[str, str] = field(
        default_factory=dict
    )  # note number -> its parsed text
    parsed: bool = (
        True  # the parsed chapter was read (else only Footnote_References place notes)
    )

    def place(self, note: str) -> Tuple[str, str]:
        """(Sub-eventID, rule) of a note, or ("", "")."""
        paragraph = self.note_paragraph.get(note)
        sub_id = (
            self.paragraph_sub_event.get(paragraph) if paragraph is not None else None
        )
        if sub_id:
            return sub_id, "by_paragraph"
        if note in self.listed:
            return self.listed[note], "by_footnote_references"
        return "", ""


# (book, chapter) -> where its notes are
Anchors = Dict[Tuple[str, str], Chapter]
_PARAGRAPH_KEY = re.compile(r"Paragraph_(\d+)")

_COUNTS = (
    "records_changed",
    "mentions_anchored",
    "by_paragraph",
    "by_footnote_references",
    "mentions_folded",
    "already_placed",
    "note_not_in_any_sub_event",
    "no_event_file",
    "event_mismatch",
    "no_note_number",
    "kept_apart_quotes_differ",
    "by_lettered_note",
    "lettered_quote_not_in_note",
    "chapters_without_parsed",
    "symlink_skipped",
    "write_failed",
)


def note_key(number: Any) -> str:
    """A note number as one comparable key ("119", 119 and " 119 " are the same note)."""
    text = str(number if number is not None else "").strip()
    return str(int(text)) if text.isdigit() else text


def footnote_map(event: Dict[str, Any]) -> Dict[str, str]:
    """``{note number: Sub-eventID}`` of one Event, from its sub-events' Footnote_References.
    A note listed by two sub-events stays with the first (in the event's order)."""
    out: Dict[str, str] = {}
    for se in event.get("Sub-events") or []:
        if not isinstance(se, dict) or not se.get("Sub-eventID"):
            continue
        for n in se.get("Footnote_References") or []:
            key = note_key(n)
            if key:
                out.setdefault(key, str(se["Sub-eventID"]))
    return out


def paragraph_sub_events(event: Dict[str, Any]) -> Dict[int, str]:
    """``{paragraph number: Sub-eventID}`` of one Event, from the paragraph keys of each
    sub-event's text (the first sub-event holding a paragraph keeps it)."""
    out: Dict[int, str] = {}
    for se in event.get("Sub-events") or []:
        text = se.get("Sub-event_fulltext") if isinstance(se, dict) else None
        if not isinstance(text, dict) or not se.get("Sub-eventID"):
            continue
        for key in text:
            m = _PARAGRAPH_KEY.fullmatch(str(key))
            if m:
                out.setdefault(int(m.group(1)), str(se["Sub-eventID"]))
    return out


def note_texts(parsed: Any) -> Dict[str, str]:
    """``{note number: its text}`` of a Phase 1 parsed chapter (its ``footnotes``)."""
    out: Dict[str, str] = {}
    notes = parsed.get("footnotes") if isinstance(parsed, dict) else None
    for n in notes or []:
        if isinstance(n, dict) and isinstance(n.get("text"), str):
            key = note_key(n.get("number"))
            if key:
                out.setdefault(key, n["text"])
    return out


def note_paragraphs(parsed: Any) -> Dict[str, int]:
    """``{note number: paragraph}`` of a Phase 1 parsed chapter (its ``footnotes``)."""
    out: Dict[str, int] = {}
    notes = parsed.get("footnotes") if isinstance(parsed, dict) else None
    for n in notes or []:
        if not isinstance(n, dict) or not isinstance(n.get("paragraph_number"), int):
            continue
        key = note_key(n.get("number"))
        if key:
            out.setdefault(key, n["paragraph_number"])
    return out


def chapter_anchors(out: Path, book: Optional[str]) -> Anchors:
    """Every local event file's ``(book, chapter)`` -> where its notes are. The chapter is the
    event file's name before ``-event.json`` - the ``chapter`` a mention stores
    (``chapter3full``); its parsed file is ``<chapter>-parsed.json`` beside it (optional).
    """
    from src.extraction.sub_event_links import _book_of, _event_files
    from src.utils.entity_records import load_record
    from src.utils.json_io import ALERT, read_json

    anchors: Anchors = {}
    for ef in _event_files(Path(out), book):
        data = load_record(ef, "footnote_sub_events")
        event = data.get("Event") if isinstance(data, dict) else None
        if not (isinstance(event, dict) and event.get("EventID")):
            continue
        chapter = ef.name[: -len("-event.json")]
        parsed_file = ef.with_name(f"{chapter}-parsed.json")
        parsed = (
            read_json(
                parsed_file,
                default=None,
                on_corrupt=ALERT,
                scope="footnote_sub_events",
                note=f"{parsed_file.name} cannot be read, so its notes are placed by the "
                "event's Footnote_References only; re-run Phase 1 for the book",
            )
            if parsed_file.is_file()
            else None
        )
        anchors[(_book_of(Path(out), ef), chapter)] = Chapter(
            event_id=str(event["EventID"]),
            note_paragraph=note_paragraphs(parsed),
            paragraph_sub_event=paragraph_sub_events(event),
            listed=footnote_map(event),
            parsed=isinstance(parsed, dict),
            note_text=note_texts(parsed),
        )
    return anchors


def anchor_mention(m: Dict[str, Any], anchors: Anchors, counts: Dict[str, int]) -> bool:
    """Give one mention its EventID + Sub-eventID from its chapter's notes. True when changed."""
    from src.utils.entity_records import mention_sub_event

    if mention_sub_event(m):
        counts["already_placed"] += 1
        return False
    found = anchors.get((str(m.get("book") or ""), str(m.get("chapter") or "")))
    if found is None:
        counts["no_event_file"] += 1
        return False
    number, lettered = _note_to_place(m, found, counts)
    if not number:
        return False
    if m.get("EventID") and str(m["EventID"]) != found.event_id:
        counts["event_mismatch"] += 1  # another event's id: never overwritten
        return False
    sub_id, rule = found.place(number)
    if not sub_id:
        counts["note_not_in_any_sub_event"] += 1
        return False
    m["EventID"] = found.event_id
    m["Sub-eventID"] = sub_id
    counts["mentions_anchored"] += 1
    counts[rule] += 1
    counts["by_lettered_note"] += lettered
    return True


def _note_to_place(
    m: Dict[str, Any], chapter: Chapter, counts: Dict[str, int]
) -> Tuple[str, bool]:
    """(the note number to place the mention by, whether it was a lettered number's base). A note
    with its own marker in the text ("12a" printed as a note of its own) is placed by itself;
    only a lettered number the book does not print is one citation of its base note."""
    number = note_key(m.get("reference_number"))
    if number.isdigit() or number in chapter.note_paragraph:
        return number, False
    return _lettered_base(m, chapter, counts), True


def _lettered_base(m: Dict[str, Any], chapter: Chapter, counts: Dict[str, int]) -> str:
    """The base note of a lettered note ("20b": one of several citations in note 20) when the
    mention's quote IS in that note's text (``quote_match.quotes_note``, the P2-Q2 rule) and is
    long enough to prove it ("Ibid." proves nothing); else "" and counted - a chapter
    bibliography entry with no number, or a lettered note whose quote does not prove its base
    note (never placed by guess)."""
    from src.utils.quote_match import base_note, normalize, quotes_note, too_short

    base, letter = base_note(m.get("reference_number"))
    if not letter:
        counts[
            "no_note_number"
        ] += 1  # a chapter bibliography entry: no marker in the text
        return ""
    text = chapter.note_text.get(base)
    quote = normalize(m.get("verbatim_reference"))
    if text and quote and not too_short(quote) and quotes_note(quote, normalize(text)):
        return base
    counts["lettered_quote_not_in_note"] += 1
    return ""


def _quotes_agree(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Two copies of one note may be folded only when their quotes do not differ (one may lack
    it): "Ibid., 45" and "Ibid., 67" under one note number are two citations, both kept.
    """
    from src.utils.quote_match import normalize

    qa, qb = normalize(a.get("verbatim_reference")), normalize(
        b.get("verbatim_reference")
    )
    return not qa or not qb or qa == qb


def fold_same_note(mentions: List[Any]) -> Tuple[List[Any], int]:
    """One mention per note (``citation_identity``): a later copy only fills the keys the first
    lacks (its quote, its SourceSectionID), never replaces a value. Returns (mentions, folded).
    """
    from src.utils.entity_records import citation_identity

    kept: List[Any] = []
    by_id: Dict[tuple, Dict[str, Any]] = {}
    folded = 0
    for m in mentions:
        if not isinstance(m, dict):
            kept.append(m)
            continue
        ident = citation_identity(m)
        # only a placed mention (has a sub-event) is folded, and only when the quotes agree
        if ident[1] and ident in by_id and _quotes_agree(by_id[ident], m):
            first = by_id[ident]
            for k, v in m.items():
                if v not in (None, "", [], {}) and first.get(k) in (None, "", [], {}):
                    first[k] = v
            folded += 1
            continue
        by_id.setdefault(ident, m)
        kept.append(m)
    return kept, folded


def _kept_apart(mentions: List[Any]) -> int:
    """How many placed mentions share a note with another (kept: their quotes differ)."""
    from src.utils.entity_records import citation_identity

    seen: Dict[tuple, int] = {}
    for m in mentions:
        if isinstance(m, dict):
            ident = citation_identity(m)
            if ident[1]:
                seen[ident] = seen.get(ident, 0) + 1
    return sum(n - 1 for n in seen.values() if n > 1)


def _load_bib(f: Path, counts: Dict[str, int]) -> Optional[Dict[str, Any]]:
    """A bibliography record with a mentions list, or None (a symlink is skipped and counted; a
    corrupt record is alerted by ``load_record``)."""
    from src.utils.entity_records import load_record

    if f.is_symlink():
        counts["symlink_skipped"] += 1
        return None
    rec = load_record(f, "footnote_sub_events")
    ok = isinstance(rec, dict) and isinstance(rec.get("mentions"), list)
    return rec if ok else None


def _book_mentions(rec: Dict[str, Any], book: Optional[str]) -> List[Dict[str, Any]]:
    """The record's mentions of ``book`` (every book's when None)."""
    return [
        m
        for m in rec["mentions"]
        if isinstance(m, dict) and (not book or m.get("book") == book)
    ]


def _anchor_record(
    f: Path, book: Optional[str], anchors: Anchors, counts: Dict[str, int]
) -> None:
    """Place one bibliography record's mentions and fold its copies; write it when changed."""
    from src.utils.file_lock import write_json_with_lock

    rec = _load_bib(f, counts)
    if rec is None:
        return
    placed = [anchor_mention(m, anchors, counts) for m in _book_mentions(rec, book)]
    rec["mentions"], folded = fold_same_note(rec["mentions"])
    counts["mentions_folded"] += folded
    counts["kept_apart_quotes_differ"] += _kept_apart(rec["mentions"])
    if any(placed) or folded:
        written = write_json_with_lock(f, rec, entity="bibliography")
        counts["records_changed" if written else "write_failed"] += 1  # refusal alerted


def anchor_bibliography(out: Path, book: Optional[str] = None) -> Dict[str, int]:
    """Place the bibliography mentions of ``book`` (or every book) under ``out`` in their
    sub-events; a changed record is written through the schema guard. Returns the counts.
    """
    counts = {k: 0 for k in _COUNTS}
    anchors = chapter_anchors(Path(out), book)
    counts["chapters_without_parsed"] = sum(not c.parsed for c in anchors.values())
    bib_dir = Path(out) / "bibliography"
    if anchors and bib_dir.is_dir():
        for f in sorted(bib_dir.glob("bib_*.json")):
            _anchor_record(f, book, anchors, counts)
    fields: Dict[str, Any] = dict(counts)
    observe(
        "footnote_sub_events",
        "anchored",
        status="ok",
        book=book or "",
        chapters=len(anchors),
        **fields,
    )
    return counts

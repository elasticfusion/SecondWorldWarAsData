"""Where a map is cited in its book: chapter, event, sub-event and page (owner 2026-12-16).

A Map record (``output/maps/<MapID>.json``) says which paragraphs cite it: ``references``
[{paragraph_number, text, book}]. But paragraph numbers restart in every chapter, so "paragraph
45" alone names several paragraphs, and the Map's own EventID / Sub_eventID stayed null. Here each
reference is found in the book's parsed chapters (``output/content/<book>/chapterNfull-parsed.json``:
the paragraph whose ``absolute_number`` is the reference's and whose text STARTS like the reference
text, which must be unique), and then in the chapter's events (``chapterNfull-event.json``: the
sub-event whose ``Sub-event_fulltext`` holds that paragraph). The reference then carries
{chapter, EventID, Event_Name, Sub_eventID, Sub_event_Name, page_number}: a reader can go from the
map's figure to the exact sentence and the page it is printed on.

The Map record takes an EventID / Sub_eventID only when EVERY resolved reference agrees on it. A
reference that cannot be found uniquely (text changed, a paragraph in two chapters, the book's
chapters absent) is counted and left as it is, never guessed.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.ingestion.book_slug import is_safe_slug
from src.utils.observe import observe_warn_counted

PREFIX = 60  # characters of the paragraph the reference text must start like
_PARAGRAPH_KEY = re.compile(r"Paragraph_(\d+)$")
_CHAPTER_FILE = re.compile(r"chapter(\d+)full-parsed\.json$")


def text_key(text: Any) -> str:
    """The start of a paragraph / reference text, folded so quote marks, case and spacing do not
    matter: what two copies of the same paragraph share."""
    return " ".join(re.sub(r"\W+", " ", str(text or "").lower()).split())[:PREFIX]


@dataclass
class Chapter:
    """One parsed chapter: its paragraphs by number and the sub-events that hold each."""

    number: Any
    event_id: Optional[str] = None
    event_name: Optional[str] = None
    paragraphs: Dict[int, Tuple[str, Any]] = field(
        default_factory=dict
    )  # n -> (key, page)
    sub_events: Dict[int, List[Tuple[str, Optional[str]]]] = field(default_factory=dict)


def _read(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        observe_warn_counted(
            "map_provenance",
            "chapter_unreadable",
            key=(type(e).__name__,),
            note=f"{path.name} cannot be read, so the maps citing it keep their references "
            "without chapter and sub-event; restore the file from S3, then re-run Phase 3",
            file=path.name,
        )
        return None
    return data if isinstance(data, dict) else None


def _held_paragraphs(event: Dict[str, Any]) -> Dict[int, list]:
    """{paragraph n: [(Sub-eventID, summary)]} over an event's sub-events."""
    held: Dict[int, list] = {}
    for sub in event.get("Sub-events") or []:
        if not isinstance(sub, dict) or not sub.get("Sub-eventID"):
            continue
        for key in sub.get("Sub-event_fulltext") or {}:
            m = _PARAGRAPH_KEY.match(str(key))
            if m:
                entry = (sub["Sub-eventID"], sub.get("Sub-event_summary"))
                held.setdefault(int(m.group(1)), []).append(entry)
    return held


def _sub_event_index(
    event_file: Path,
) -> Tuple[Dict[int, list], Optional[str], Optional[str]]:
    """({paragraph n: [(Sub-eventID, name)]}, EventID, Event_Name) of a chapter's event file."""
    data = _read(event_file) if event_file.is_file() else None
    event = data.get("Event") if isinstance(data, dict) else None
    if not isinstance(event, dict):
        return {}, None, None
    return _held_paragraphs(event), event.get("EventID"), event.get("Event_Name")


def _load_chapter(parsed_file: Path) -> Optional[Chapter]:
    parsed = _read(parsed_file)
    if parsed is None:
        return None
    m = _CHAPTER_FILE.search(parsed_file.name)
    chapter = Chapter(parsed.get("chapter_number") or (int(m.group(1)) if m else None))
    for para in parsed.get("paragraphs") or []:
        if isinstance(para, dict) and isinstance(para.get("absolute_number"), int):
            chapter.paragraphs[para["absolute_number"]] = (
                text_key(para.get("text")),
                para.get("page_number"),
            )
    event_file = parsed_file.with_name(parsed_file.name.replace("-parsed", "-event"))
    chapter.sub_events, chapter.event_id, chapter.event_name = _sub_event_index(
        event_file
    )
    return chapter


class BookChapters:
    """The parsed chapters of the books a run looks at, each read once."""

    def __init__(self, content_dir: Path) -> None:
        self.content_dir = content_dir
        self._books: Dict[str, List[Chapter]] = {}

    def accepts(self, book: Any) -> bool:
        """A book is used only when it is a safe slug with a content folder of its own."""
        return (
            isinstance(book, str)
            and is_safe_slug(book)
            and (self.content_dir / book).is_dir()
        )

    def chapters(self, book: str) -> List[Chapter]:
        if not self.accepts(book):
            return []
        if book not in self._books:
            files = sorted((self.content_dir / book).glob("chapter*full-parsed.json"))
            loaded = (_load_chapter(f) for f in files)
            self._books[book] = [c for c in loaded if c is not None]
        return self._books[book]


def _located(
    ref: Dict[str, Any], chapters: List[Chapter]
) -> Optional[Tuple[Chapter, Any]]:
    """The one chapter whose paragraph (by number) starts like the reference text."""
    number, wanted = ref.get("paragraph_number"), text_key(ref.get("text"))
    if not isinstance(number, int) or not wanted:
        return None
    found = [
        (c, c.paragraphs[number][1])
        for c in chapters
        if number in c.paragraphs and c.paragraphs[number][0] == wanted
    ]
    return found[0] if len(found) == 1 else None


def resolve_reference(
    ref: Dict[str, Any], chapters: List[Chapter]
) -> Optional[Dict[str, Any]]:
    """{chapter, EventID, Event_Name, Sub_eventID, Sub_event_Name, page_number} of a reference,
    or None when its paragraph is not found exactly once. The sub-event is None when the
    paragraph is in several sub-events (the event and page are still known)."""
    hit = _located(ref, chapters)
    if hit is None:
        return None
    chapter, page = hit
    subs = chapter.sub_events.get(ref["paragraph_number"]) or []
    sub_id, sub_name = subs[0] if len(subs) == 1 else (None, None)
    return {
        "chapter": chapter.number,
        "EventID": chapter.event_id,
        "Event_Name": chapter.event_name,
        "Sub_eventID": sub_id,
        "Sub_event_Name": sub_name,
        "page_number": page,
    }


_RESOLVED_KEYS = (
    "chapter",
    "EventID",
    "Event_Name",
    "Sub_eventID",
    "Sub_event_Name",
    "page_number",
)


def _store_resolution(ref: Dict[str, Any], got: Dict[str, Any]) -> Tuple[bool, bool]:
    """Set the resolved keys on the reference, but never replace a stored value with None (the
    chapter files changed under it). Returns (changed, regressed)."""
    kept = [k for k, v in got.items() if v is None and ref.get(k) is not None]
    update = {k: v for k, v in got.items() if k not in kept}
    changed = any(ref.get(k) != v for k, v in update.items())
    ref.update(update)
    return changed, bool(kept)


def fill_references(
    refs: List[Any], books: BookChapters, default_book: str = "", only_book: str = ""
) -> Tuple[Counter, List[Dict[str, Any]]]:
    """Set the resolved keys on every reference (in place). Returns (counts, the resolution each
    FOUND reference ends with). Counts: references_resolved (newly), references_unresolved (the
    paragraph is not found exactly once), references_no_text (nothing to find it by),
    references_no_event / references_no_sub_event (found, but no event holds it, or no sub-event
    holds it or more than one does: none or ambiguous),
    references_regressed (a stored id the chapters no longer give; kept), references_out_of_scope
    (``only_book`` is set and the reference's book is another: not read, not changed).
    """
    stats: Counter = Counter()
    found: List[Dict[str, Any]] = []
    for ref in refs:
        hit = _fill_one(ref, books, default_book, only_book, stats)
        if hit:
            found.append(hit)
    return stats, found


def _fill_one(
    ref: Any, books: BookChapters, default_book: str, only_book: str, stats: Counter
) -> Optional[Dict[str, Any]]:
    """Resolve ONE reference (in place), counting what happened; its resolution when it was found."""
    if not isinstance(ref, dict) or not ref.get("text"):
        stats["references_no_text"] += 1
        return None
    book = ref.get("book") or default_book
    if only_book and book != only_book:
        stats["references_out_of_scope"] += 1
        return None
    got = resolve_reference(ref, books.chapters(book) if book else [])
    if got is None:
        stats["references_unresolved"] += 1
        return None
    changed, regressed = _store_resolution(ref, got)
    stats["references_resolved"] += changed
    if regressed:
        stats["references_regressed"] += 1
        _say_regressed(book, ref)
    stats["references_no_event"] += not ref.get("EventID")
    stats["references_no_sub_event"] += not ref.get("Sub_eventID")
    return {k: ref.get(k) for k in _RESOLVED_KEYS}


def _say_regressed(book: Any, ref: Dict[str, Any]) -> None:
    observe_warn_counted(
        "map_provenance",
        "reference_regressed",
        key=(book, ref.get("paragraph_number")),
        note="a map reference that resolved to an event / sub-event before no longer does, so "
        "its stored ids were kept: the book's parsed chapter or event files changed; compare "
        "them with the S3 copies, then re-run Phase 3",
        book=str(book),
        paragraph_number=ref.get("paragraph_number"),
    )


def agreed_location(found: List[Dict[str, Any]]) -> Dict[str, Optional[str]]:
    """The EventID / Sub_eventID (and names) the Map record takes: every resolved reference must
    agree. All agree on the sub-event -> both; only on the event -> the EventID alone; else none.
    """
    none: Dict[str, Optional[str]] = {
        "EventID": None,
        "Event_Name": None,
        "Sub_eventID": None,
        "Sub_event_Name": None,
    }
    if not found:
        return none
    events = {f.get("EventID") for f in found}
    if len(events) != 1 or None in events:
        return none
    subs = {f.get("Sub_eventID") for f in found}
    event = {k: found[0].get(k) for k in ("EventID", "Event_Name")}
    if len(subs) == 1 and None not in subs:
        return {
            **event,
            **{k: found[0].get(k) for k in ("Sub_eventID", "Sub_event_Name")},
        }
    return {**none, **event}


def _found_in(record: Dict[str, Any]) -> List[str]:
    """The book slugs a map's provenance says it was found in (a URL or a name that is no slug is
    not one)."""
    found = []
    for key in ("features_provenance", "depicted_provenance"):
        prov = record.get(key)
        book = prov.get("found_in") if isinstance(prov, dict) else None
        if isinstance(book, str) and is_safe_slug(book):
            found.append(book)
    return found


def _claimed_books(record: Dict[str, Any], fallback: str) -> List[str]:
    """Every book a map claims, strongest first: its references', where it was found, ``fallback``."""
    refs = [
        r.get("book") for r in record.get("references") or [] if isinstance(r, dict)
    ]
    return [
        b for b in (*refs, *_found_in(record), fallback) if isinstance(b, str) and b
    ]


def map_book(record: Dict[str, Any], content_dir: Path, fallback: str = "") -> str:
    """The book slug a Map record belongs to: the FIRST book it claims (its references', then where
    it was found, then ``fallback``) that is a safe slug with an ``output/content/<book>`` folder.
    "" when none is: the caller counts the map (never a BookID for a name that is not a book).
    """
    books = BookChapters(content_dir)
    return next((b for b in _claimed_books(record, fallback) if books.accepts(b)), "")


_LOCATION_KEYS = ("EventID", "Event_Name", "Sub_eventID", "Sub_event_Name")


def _disagrees(rec: Dict[str, Any], agreed: Dict[str, Any]) -> bool:
    """Whether the stored EventID, or Sub_eventID, names another one than the references agree on."""
    return any(
        agreed.get(k) and rec.get(k) and rec[k] != agreed[k]
        for k in ("EventID", "Sub_eventID")
    )


def _apply_location(rec: Dict[str, Any], agreed: Dict[str, Any]) -> Counter:
    """Set the Map record's location from what every reference agrees on (in place). An empty key
    is filled; a stored EventID (or Sub_eventID) that DISAGREES is corrected, the four keys
    together. Counts: events_set, sub_events_set, locations_corrected."""
    done: Counter = Counter()
    if not agreed.get("EventID"):
        return done
    if _disagrees(rec, agreed):
        rec.update({k: agreed.get(k) for k in _LOCATION_KEYS})
        done["locations_corrected"] += 1
        return done
    for key in _LOCATION_KEYS:
        if agreed.get(key) and not rec.get(key):
            rec[key] = agreed[key]
            done["events_set"] += key == "EventID"
            done["sub_events_set"] += key == "Sub_eventID"
    return done


def fill_map_record(
    rec: Dict[str, Any], books: BookChapters, only_book: str = ""
) -> Dict[str, int]:
    """Resolve the Map record's references and set its EventID / Sub_eventID (and names) from the
    ones EVERY reference agrees on (in place; a partial resolution sets nothing, so the record never
    claims a location only some of its references give). Counts: references_total plus those of
    ``fill_references``, events_set, sub_events_set, locations_corrected. ``only_book`` (a scoped
    run): only the references of that book are resolved."""
    refs = rec.get("references")
    refs = refs if isinstance(refs, list) else []
    stats, found = fill_references(
        refs, books, map_book(rec, books.content_dir), only_book
    )
    complete = bool(refs) and len(found) == len(refs)
    stats.update(_apply_location(rec, agreed_location(found) if complete else {}))
    stats["references_total"] = len(refs)
    return dict(stats)

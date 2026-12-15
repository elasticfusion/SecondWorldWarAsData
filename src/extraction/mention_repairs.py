"""Fill what a mention's provenance is missing, from the data itself (2026-12-10; no Grok).

On USA-E-XChannel ``validate_phase2`` warned 2,678 times that "a mention has no book" (every
equipment mention: the extractor read the book from event ``metadata``, which event files do not
carry; every casualty ``event_context``: built with its ids only), and 92 times that a casualty has
no quote. Both are derived here, only when the answer is proven:

* ``book`` (and, for a casualty's ``event_context``, ``chapter``): the mention's ``EventID`` is an
  event file's, and that file's folder IS the book's slug (``sub_event_links._book_of``, the
  architecture rule) and its name the chapter. Only a field the entity's mention schema has is set,
  and a value already there is never changed.
* a casualty's ``original_text``: when Grok gave none, its ``description`` becomes the quote only
  when that description is, word for word, in the casualty's chapter (``quote_match.locate``,
  the validator's matcher) - 19 of the 32 such records were; a paraphrase ("Batterie Hamburg
  surrendered 990 troops") is left and counted, and the validator still reports it.

Idempotent; every changed record goes through its schema guard.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.utils.observe import observe

logger = logging.getLogger(__name__)

_COUNTS = (
    "records_changed",
    "book_filled",
    "chapter_filled",
    "casualty_quote_from_description",
    "casualty_quote_not_verbatim",
    "write_failed",
)
# entity dir -> where its mentions are and which provenance fields their schema has
_MENTION_FIELDS = {
    "equipment": ("event_mentions", ("book",)),
    "casualties": ("event_context", ("book", "chapter")),
}


@dataclass
class EventFile:
    book: str
    chapter: str
    index: Any = (
        None  # the parsed chapter's paragraph index (quote_match), when present
    )


def event_files(out: Path, book: Optional[str]) -> Dict[str, EventFile]:
    """``{EventID: (book, chapter, paragraph index)}`` of the local event files."""
    from src.extraction.sub_event_links import _book_of, _event_files
    from src.utils.entity_records import load_record
    from src.utils.json_io import ALERT, read_json
    from src.utils.quote_match import build_index

    found: Dict[str, EventFile] = {}
    for ef in _event_files(Path(out), book):
        data = load_record(ef, "mention_repairs")
        event = data.get("Event") if isinstance(data, dict) else None
        if not (isinstance(event, dict) and event.get("EventID")):
            continue
        chapter = ef.name[: -len("-event.json")]
        parsed_file = ef.with_name(f"{chapter}-parsed.json")
        parsed = (
            read_json(
                parsed_file, default=None, on_corrupt=ALERT, scope="mention_repairs"
            )
            if parsed_file.is_file()
            else None
        )
        index = (
            build_index(parsed.get("paragraphs") or [])
            if isinstance(parsed, dict)
            else None
        )
        found[str(event["EventID"])] = EventFile(
            _book_of(Path(out), ef), chapter, index
        )
    return found


def _mentions(rec: Dict[str, Any], where: str) -> List[Dict[str, Any]]:
    value = rec.get(where)
    if isinstance(value, dict):
        return [value]
    return [m for m in value if isinstance(m, dict)] if isinstance(value, list) else []


def fill_provenance(
    m: Dict[str, Any],
    fields: tuple,
    events: Dict[str, EventFile],
    counts: Dict[str, int],
) -> bool:
    """Set the mention's missing ``book`` / ``chapter`` from its event file. True when changed."""
    ef = events.get(str(m.get("EventID") or ""))
    if ef is None:
        return False
    changed = False
    for name, value in (("book", ef.book), ("chapter", ef.chapter)):
        if name in fields and not str(m.get(name) or "").strip():
            m[name] = value
            counts[f"{name}_filled"] += 1
            changed = True
    return changed


def casualty_quote(
    rec: Dict[str, Any], events: Dict[str, EventFile], counts: Dict[str, int]
) -> bool:
    """A casualty with no quote takes its description as one only when the description is, word
    for word, in its chapter. True when changed."""
    from src.utils.quote_match import EXACT, locate

    if str(rec.get("original_text") or "").strip():
        return False
    desc = str(rec.get("description") or "").strip()
    ctx = rec.get("event_context")
    ef = events.get(str(ctx.get("EventID") or "")) if isinstance(ctx, dict) else None
    if not desc or ef is None or ef.index is None:
        return False
    if locate(desc, ef.index)[1] != EXACT:
        counts["casualty_quote_not_verbatim"] += 1
        return False
    rec["original_text"] = desc
    counts["casualty_quote_from_description"] += 1
    return True


def _repair_record(
    f: Path, name: str, events: Dict[str, EventFile], counts: Dict[str, int]
) -> None:
    from src.utils.entity_records import load_record
    from src.utils.file_lock import write_json_with_lock

    rec = load_record(f, "mention_repairs")
    if not isinstance(rec, dict):
        return
    where, fields = _MENTION_FIELDS[name]
    changed = [
        fill_provenance(m, fields, events, counts) for m in _mentions(rec, where)
    ]
    if name == "casualties":
        changed.append(casualty_quote(rec, events, counts))
    if any(changed):
        written = write_json_with_lock(
            f, rec, entity=name
        )  # a refusal is alerted there
        counts["records_changed" if written else "write_failed"] += 1


def repair_mentions(out: Path, book: Optional[str] = None) -> Dict[str, int]:
    """Fill the missing mention provenance of ``book`` (or every book) under ``out``."""
    from src.extraction.sub_event_links import _record_files

    counts = {k: 0 for k in _COUNTS}
    events = event_files(Path(out), book)
    for name in _MENTION_FIELDS if events else ():
        directory = Path(out) / name
        if directory.is_dir():
            for f in _record_files(directory):
                _repair_record(f, name, events, counts)
    fields: Dict[str, Any] = dict(counts)
    observe("mention_repairs", "repaired", status="ok", book=book or "", **fields)
    return counts

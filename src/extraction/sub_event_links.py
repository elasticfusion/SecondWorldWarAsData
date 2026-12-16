"""Write into every sub-event of an Event the ids of every entity the sub-event mentions (D38),
and the sub-event's sourcing label (D8/D9, src/extraction/source_label_step).

Owner decision D38 (2026-12-06): entities are linked when they are mentioned in the same sub-event,
and each sub-event lists the ids of every entity linked to it. "It was raining so hard in Paris that
Eisenhower had to drive to Belgium on October 5 1944" -> that sub-event lists Eisenhower, Paris,
Belgium, the weather record and the date; any two of them are linked through it.

The lists are DERIVED from the entity records (each record's mentions carry ``EventID`` +
``Sub_eventID``; images and maps carry them at the top level): one walk of the entity directories,
then each event file's sub-events get, per entity type, the sorted ids of the records that mention
them. Deterministic and idempotent: no Grok call, an unchanged event is not rewritten. An entity
directory that is not present (not downloaded for this run) leaves that list untouched, so a
partial download never erases links. Project rule (steering, 2026-12-06): every entity links to at
least one sub-event, and an entity named in several sub-events links back to each of them (its
mentions). A record that links to no sub-event is a defect: counted and alerted with a sample.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.utils.observe import observe

logger = logging.getLogger(__name__)

# Entity types whose records are never linked into sub-events (they are not mentions of an entity).
_NOT_LINKED = frozenset({"events", "source_section", "map_features", "supplemental"})

# The sub-event key of an entity type when it differs from the entity name: people_groups have
# always been stored as "peoplegroups" (dedup/merge and the Dedup UI read that key).
_KEY_OVERRIDE = {"people_groups": "peoplegroups"}

Links = Dict[Tuple[str, str], Dict[str, Set[str]]]
_SAMPLE = 10  # record names listed in the alert


def linked_entities() -> List[Tuple[str, str, str]]:
    """``(entity dir, primary-key field, sub-event key)`` of every entity type linked into
    sub-events, from the one entity registry."""
    from src.schemas.entity_registry import ENTITY_REGISTRY

    return [
        (s.name, s.required_id, _KEY_OVERRIDE.get(s.name, s.name))
        for s in ENTITY_REGISTRY
        if s.required_id and s.name not in _NOT_LINKED
    ]


def sub_event_keys() -> List[str]:
    """Every key this module writes into a sub-event."""
    return [key for _, _, key in linked_entities()]


def record_mentions(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Where a record says it appears: its mentions (``entity_records.iter_mentions``) or, for a
    record that carries its event link at the top level (images, maps), the record itself.
    """
    from src.utils.entity_records import iter_mentions

    mentions = iter_mentions(rec)
    if mentions:
        return [m for m in mentions if isinstance(m, dict)]
    return [rec] if rec.get("EventID") else []


def _record_files(directory: Path) -> Iterable[Path]:
    from src.utils.entity_records import is_record_file

    return (
        f
        for f in sorted(directory.glob("*.json"))
        if is_record_file(f) and not f.is_symlink()
    )


def known_sub_events(out: Path, book: Optional[str] = None) -> Dict[str, Set[str]]:
    """``{EventID: {Sub-eventID}}`` of the local event files (one book, or all): what a mention
    can really point at."""
    from src.utils.entity_records import load_record

    known: Dict[str, Set[str]] = {}
    for ef in _event_files(Path(out), book):
        data = load_record(ef, "sub_event_links")
        event = data.get("Event") if isinstance(data, dict) else None
        if isinstance(event, dict) and event.get("EventID"):
            known.setdefault(str(event["EventID"]), set()).update(
                str(se.get("Sub-eventID"))
                for se in event.get("Sub-events") or []
                if isinstance(se, dict) and se.get("Sub-eventID")
            )
    return known


_COUNTS = (
    "books_not_labelled",
    "scanned",
    "linked",
    "unchanged",
    "not_event",
    "write_failed",
    "failed",
    "unreadable_records",
    "records_without_id",
    "event_only_mentions",
    "records_without_sub_event",
    "dangling_mentions",
    "held_unreadable",
    "records_without_event",
    "no_event_files",
)
# counts that mean a sub-event link is missing or wrong (one alert names them all)
_PROBLEMS = (
    "books_not_labelled",
    "write_failed",
    "failed",
    "unreadable_records",
    "records_without_id",
    "records_without_sub_event",
    "dangling_mentions",
    "held_unreadable",
    "records_without_event",
    "event_only_mentions",
    "no_event_files",
)
_SUMMARY = ("scanned", "linked", "unchanged", "not_event", "event_only_mentions")


@dataclass
class _Walk:
    """The state of one link pass: what was found, and what was wrong (counted + sampled)."""

    known: Optional[Dict[str, Set[str]]] = None
    scoped: bool = False
    counts: Dict[str, int] = field(default_factory=lambda: dict.fromkeys(_COUNTS, 0))
    unlinked: List[str] = field(default_factory=list)
    links: Links = field(default_factory=dict)
    present: Set[str] = field(default_factory=set)
    # D8/D9: (EventID, Sub-eventID) -> {BibliographyID: its source label}; book -> its label
    cited: Dict[Tuple[str, str], Dict[str, Optional[str]]] = field(default_factory=dict)
    book_labels: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def flag(self, what: str, where: str) -> None:
        self.counts[what] += 1
        if len(self.unlinked) < _SAMPLE:
            self.unlinked.append(where)

    def in_scope(self, event_id: Any) -> bool:
        return not self.scoped or str(event_id) in (self.known or {})

    def is_dangling(self, event_id: str, sub_id: str) -> bool:
        """A mention of a LOCAL Event naming a sub-event that Event does not have."""
        subs = (self.known or {}).get(event_id)
        return subs is not None and sub_id not in subs


def _link_mentions(
    walk: _Walk,
    rec_id: str,
    key: str,
    mentions: List[Dict[str, Any]],
    rec_label: Optional[str] = None,
) -> bool:
    """Add the record's sub-event links to ``walk.links``; True when at least one was placed."""
    from src.utils.entity_records import mention_sub_event

    placed = False
    for m in mentions:
        event_id, sub_id = m.get("EventID"), mention_sub_event(m)
        if not event_id or not walk.in_scope(event_id):
            continue
        if not sub_id:
            walk.counts["event_only_mentions"] += 1
        elif walk.is_dangling(str(event_id), sub_id):
            walk.counts["dangling_mentions"] += 1
        else:
            placed = True
            walk.links.setdefault((str(event_id), sub_id), {}).setdefault(
                key, set()
            ).add(rec_id)
            if key == "bibliography":
                walk.cited.setdefault((str(event_id), sub_id), {})[rec_id] = rec_label
    return placed


def _judge_record(
    walk: _Walk, rec: Dict[str, Any], pk: str, key: str, where: str
) -> None:
    """Link one readable record, or count why it cannot be linked (project rule: every entity
    links to at least one sub-event)."""
    from src.schemas import ULID_REGEX

    rec_id = rec.get(pk)
    if not isinstance(rec_id, str) or not ULID_REGEX.match(rec_id):
        walk.counts["records_without_id"] += 1
        return
    mentions = record_mentions(rec)
    if not any(m.get("EventID") for m in mentions):
        walk.flag("records_without_event", where)
        return
    if not any(walk.in_scope(m.get("EventID")) for m in mentions):
        return  # another book's record
    stored = rec.get("source_label")
    rec_label = stored.get("label") if isinstance(stored, dict) else None
    if not _link_mentions(walk, rec_id, key, mentions, rec_label):
        walk.flag("records_without_sub_event", where)


def _collect(out: Path, walk: _Walk) -> None:
    """Fill ``walk`` from every entity record under ``out``: ``{(EventID, Sub-eventID): {sub-event
    key: {entity id}}}``, and the keys with at least one readable record (only those are written:
    an empty or partial download must not erase that type's links). With ``walk.known``, a mention
    of a local Event whose sub-event does not exist is not a link (``dangling_mentions``);
    ``walk.scoped`` (one book): only mentions of the known Events are read, and a record citing no
    Event at all belongs to no book and is counted (``records_without_event``)."""
    from src.utils.entity_records import load_record

    for name, pk, key in linked_entities():
        directory = Path(out) / name
        if not directory.is_dir():
            continue
        for f in _record_files(directory):
            rec = load_record(f, "sub_event_links")  # a corrupt record is alerted there
            if not isinstance(rec, dict):
                walk.counts["unreadable_records"] += 1
                continue
            walk.present.add(key)
            _judge_record(walk, rec, pk, key, f"{name}/{f.name}")


def apply_links(event: Dict[str, Any], links: Links, present: Set[str]) -> bool:
    """Set each sub-event's id lists from ``links`` (only the ``present`` keys). True when
    anything changed."""
    event_id = event.get("EventID")
    changed = False
    for se in event.get("Sub-events") or []:
        if not isinstance(se, dict):
            continue
        found = links.get((str(event_id), str(se.get("Sub-eventID") or "")), {})
        for key in present:
            ids = sorted(found.get(key, ()))
            if se.get(key) != ids:
                se[key] = ids
                changed = True
    return changed


def _event_files(out: Path, book: Optional[str]) -> Iterable[Path]:
    root = Path(out) / "content"
    if book:
        from src.ingestion.book_slug import is_safe_slug

        if not is_safe_slug(book):
            raise ValueError(f"not a book slug: {book!r}")
        root = root / book
    if not root.is_dir():
        return []
    return sorted(f for f in root.rglob("*-event.json") if not f.is_symlink())


def _link_one_event(event_file: Path, walk: _Walk, book: str) -> str:
    """Apply the links and the sourcing labels (D8/D9) to one event file under its lock."""
    from src.extraction.source_label_step import label_event
    from src.utils.file_lock import locked_json

    with locked_json(event_file) as (data, save):
        event = data.get("Event") if isinstance(data, dict) else None
        if not isinstance(event, dict):
            return "not_event"
        linked = apply_links(event, walk.links, walk.present)
        labelled = label_event(
            event,
            walk.book_labels.get(book) or {},
            walk.cited,
            "bibliography" in walk.present,
        )
        if not (linked or labelled):
            return "unchanged"
        return "linked" if save(data) else "write_failed"


def scope_book() -> Optional[str]:
    """The book this task runs for (``BOOK_NAME``, as the ECS tasks set it), else None (all)."""
    import os

    return os.environ.get("BOOK_NAME", "").strip() or None


def _book_of(out: Path, event_file: Path) -> str:
    """The book slug of an event file: its folder under ``out/content`` (the folder IS the slug,
    architecture rule; never derived from anything else)."""
    return event_file.relative_to(Path(out) / "content").parts[0]


def _label_books(out: Path, files: List[Path], walk: _Walk) -> None:
    """Each book's sourcing label (config/source_labels.yaml); an unconfigured book is flagged."""
    from src.extraction.source_label_step import book_labels

    walk.book_labels = book_labels(out, {f: _book_of(out, f) for f in files})
    for book, got in sorted(walk.book_labels.items()):
        if not got.get("label"):
            walk.flag("books_not_labelled", f"book:{book}")


def _write_links(out: Path, files: List[Path], walk: _Walk) -> None:
    """Apply the links to each event file; one bad file is counted, never stops the rest."""
    for ef in files:
        walk.counts["scanned"] += 1
        try:
            outcome = _link_one_event(ef, walk, _book_of(out, ef))
        except Exception as e:  # noqa: BLE001 - one bad event must not skip the rest
            logger.warning("linking %s failed: %s", ef.name, type(e).__name__)
            outcome = "failed"
        walk.counts[outcome] += 1


def _report(walk: _Walk, book: Optional[str]) -> None:
    """ONE alert naming every problem and what to do, then the run's summary line."""
    problems: Dict[str, Any] = {k: walk.counts[k] for k in _PROBLEMS if walk.counts[k]}
    if problems:
        from src.utils.observe import observe_error

        observe_error(
            "sub_event_links",
            "links_incomplete",
            note="some sub-events are missing entity links: write_failed = see the schema-guard "
            "alert for that event file; failed = see the warning naming the event file; "
            "unreadable_records / records_without_id = repair those entity records (alerted "
            "separately; while any record is unreadable NO event is rewritten: held_unreadable); "
            "dangling_mentions = mentions naming a sub-event its Event does not have (stale or "
            "invented Sub_eventID: re-run the extractor for that chapter); event_only_mentions = "
            "mentions with an EventID but no Sub_eventID (cannot be traced to their text); "
            "records_without_event = records that cite no Event at all (any book; sample); "
            "no_event_files = the book has no local event files (sync output/content/<book> "
            "first); books_not_labelled = add the book to config/source_labels.yaml "
            "(document_type, published) so its facts get a sourcing label; "
            "records_without_sub_event = entities that link to NO sub-event (project "
            "rule: every entity links to at least one): find the extractor that wrote them "
            "(sample) and make it record the Sub_eventID, then re-run it; then re-run this step",
            book=book or "",
            sample=",".join(walk.unlinked),
            **problems,
        )
    summary: Dict[str, Any] = {k: walk.counts[k] for k in _SUMMARY}
    observe(
        "sub_event_links",
        "linked",
        status="ok",
        book=book or "",
        sub_events_with_links=len(walk.links),
        entity_types=len(walk.present),
        **summary,
    )


def link_sub_events(out: Path, book: Optional[str] = None) -> int:
    """Write the entity ids into every sub-event of the event files under ``out/content`` (one
    book, or every book present). Returns the number of event files changed. One bad event file
    is counted, never stops the rest; ONE alert at the end names what to fix. While any entity
    record is unreadable nothing is written (its links would be erased)."""
    files = list(_event_files(Path(out), book))  # a bad book slug raises here
    # bibliography mentions name a note, not a sub-event: place them first (one rule, no Grok)
    from src.extraction import (
        footnote_sub_events,
        group_repairs,
        logistics_repairs,
        mention_repairs,
        quote_relocation,
    )

    # deterministic repairs before the links are read (no Grok); each guarded on its own, so one
    # failing never skips the other or the linking
    for step, repair in (
        ("mention_repairs", mention_repairs.repair_mentions),
        # logistics dates / units / places from the context; unit movements to the unit
        ("logistics_repairs", logistics_repairs.repair_logistics),
        # groups: hyphens, flags, commander forces, parents, wrong pages; people: full names
        ("group_repairs", group_repairs.repair_all),
        ("quote_relocation", quote_relocation.relocate_quotes),
        ("footnote_sub_events", footnote_sub_events.anchor_bibliography),
    ):
        try:
            repair(Path(out), book)
        except (
            Exception
        ) as e:  # noqa: BLE001 - the links of every entity still get written
            from src.utils.observe import observe_error

            observe_error(
                step,
                "repair_failed",
                book=book or "",
                err=f"{type(e).__name__}: {e}"[:200],
                note=f"the {step} repair did not run this run (the entities were still "
                "linked, as stored): fix the cause shown in err, then re-run Phase 2 for the book",
            )
    walk = _Walk(known=known_sub_events(Path(out), book), scoped=bool(book))
    _collect(Path(out), walk)
    _label_books(Path(out), files, walk)
    if book and not files:
        walk.counts["no_event_files"] = 1
    if walk.counts["unreadable_records"]:
        # an unreadable record's links would be erased from its sub-events: write nothing
        walk.counts["held_unreadable"] = len(files)
        files = []
    _write_links(Path(out), files, walk)
    _report(walk, book)
    return walk.counts["linked"]

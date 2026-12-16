#!/usr/bin/env python3
"""Provenance validation for ONE book: is every record's cited source content TRUE?

The completeness audits (``src/utils/provenance_integrity``: a record HAS a source edge;
``src/utils/referential_integrity``: every id resolves) cannot see a record whose links all
resolve but point at the wrong place, or whose "verbatim" quote is not in the book. This checks the
content behind the links, against the book's own parsed text.

Phase 2 (extraction - run at the end of Phase 2, and again at the end of Phase 3, which merges and
dedups records and can break a link):

* ``P2-L1`` sub-event link: a mention's Sub-eventID belongs to the Event it names (hard);
* ``P2-L2`` paragraph locator: a cited paragraph exists in the chapter and lies in the cited
  sub-event (hard);
* ``P2-Q1`` quote: ``original_text`` is in the cited paragraphs / sub-event (whole words, exact
  after normalising; an elided "A ... B" is its parts; a quote may run across two consecutive
  paragraphs). Found elsewhere in the chapter = the wrong location (hard); not in the book (hard);
  a near match only, or a quote under ``MIN_VERIFY_WORDS`` not found in place = warning. A
  record-level quote (dates, logistics, casualties) only warns;
* ``P2-Q2`` note quote: a bibliography mention's ``verbatim_reference`` is the text of the note it
  cites (hard when absent from the chapter's notes; warning when the note text itself is empty, or
  it sits under another note number).

Phase 3 (enrichment - run at the end of Phase 3, after every merge: the dedup auto-merge, the
bibliography reconcile and Dedup Review UI merges all run AFTER the Phase-2 gate): the Phase-2
checks again, plus

* ``P3-B1`` real source: a bibliography entry of the book has a real title - a stub (the
  extractor's own test: ``ibid``, ``op. cit.``, a bare short number, empty; or ``Unknown``) fails; one Phase 3 classed ``not_citation`` warns (awaits disposition);
* ``P3-R1`` rights: an empty ``license`` fails; ``unknown`` license, no ``copyright_status``, or a
  NARA-searchable source (the resolver's own predicate) with no ``archive_reference_number`` warn;
* ``P3-A1`` attribution: an enriched people / people_groups / equipment record of the book names
  its source (``entity_records.has_source_link``, the P3-A5 predicate) - hard;
* ``P3-C1`` citations resolve: every note a sub-event cites (``Footnote_References`` /
  ``Endnote_References``) that names a source (not a stub, which the extractor skips) has a
  bibliography mention - one warning per chapter, with counts;
* the per-entity source fields (``record_gaps``: each names the record and the missing field, with a
  ``fix``; one list shared with ``validate_phase3``):
  ``P3-G1`` a geocoded place has ``geocode_source`` (hard; coordinates with none = an unverified
  Phase-2 guess, warn); ``P3-W1`` an ``images`` / ``web_results`` / ``veterans_associations`` entry
  has a url (hard), and a capture date + licence (hard for an OpenSERP photo, which the writer
  always stamps; warn for older / Wikipedia entries); ``P3-N1`` ``noaa_observed`` names its
  ``station_id``, ``source``, ``source_url`` and, for the pinned copy, ``ghcnd_version`` +
  ``pinned_key`` (hard; the live CDO API has no dataset version: warn); ``P3-S1`` a resolved
  bibliography entry has ``search_source`` (hard when it also has no ``resource_urls`` /
  ``download_path`` to attribute; warn otherwise: a held or earlier-resolved copy);
  ``P3-M1`` a map's feature file has its ``MapID`` and ``provenance`` (model; hard) with
  ``request_ids`` and ``image_url`` (warn).

A mention is in this book when its EventID is one of the book's events
(``output/content/<book>/*-event.json``); records are shared across books, so the check is per
mention. An id that resolves nowhere is referential_integrity's finding, not repeated here.

Usage:
  python -m scripts.validate_provenance --book USA-E-XChannel [--output-root output] [--phase 2]
Exit: 0 = PASS (no hard failure); 1 = FAIL. The full findings go to
``<output-root>/reports/provenance/<book>-phase<N>.json``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from collections import Counter
from functools import lru_cache
from urllib.parse import urlparse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

# Repo root on sys.path so `src.*` imports work when run as `python3 scripts/<name>.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.schemas import entity_registry as _er  # noqa: E402
from src.schemas import is_ulid  # noqa: E402
from src.enrichment.ghcnd import SOURCE as GHCND_SOURCE  # noqa: E402
from src.enrichment.places_geo import coords_verified  # noqa: E402
from src.utils.entity_records import (  # noqa: E402
    ENRICHED_ENTITIES,
    entity_files,
    has_source_link,
    is_enriched,
    iter_mentions,
    load_json,
    mention_sub_event,
)
from src.utils.paragraph_numbers import coerce_paragraph_numbers  # noqa: E402
from src.utils.quote_match import (  # noqa: E402
    EXACT,
    NEAR,
    Index,
    base_note,
    build_index,
    contains,
    in_paragraphs,
    normalize,
    quotes_note,
    too_short,
)
from src.utils.observe import observe, observe_error  # noqa: E402
from src.utils.file_lock import atomic_write_bytes  # noqa: E402

logger = logging.getLogger(__name__)

HARD, WARN = "fail", "warn"
# Entities whose records cite the book's text (images/maps/source_section cite no book quote).
_NOT_TEXT_CITING = {"events", "images", "maps", "map_features", "source_section"}
_SAMPLES_PER_CHECK = 5


# --- the book's source ---------------------------------------------------------------------------
@dataclass
class Chapter:
    stem: str  # e.g. "chapter8" (the -parsed/-event/-endnotes files share it)
    index: Index
    numbers: FrozenSet[int]
    # note number -> its note texts as in the source (footnotes AND endnotes may share a number)
    notes: Dict[str, List[str]]
    owner: Dict[int, str] = field(default_factory=dict)  # paragraph -> its sub-event
    notes_event: bool = False  # a -notes-event: its "paragraphs" are note texts


@dataclass
class Book:
    slug: str
    chapters: Dict[str, Chapter] = field(default_factory=dict)  # EventID -> chapter
    sub_events: Dict[str, Tuple[str, FrozenSet[int]]] = field(default_factory=dict)
    degraded: set = field(default_factory=set)  # Sub-eventIDs with no source paragraphs
    # Sub-eventID -> the note numbers it cites (Footnote_References / Endnote_References)
    cited_notes: Dict[str, set] = field(default_factory=dict)
    # EventID -> the event file that registered it (to compare a duplicate against)
    event_files: Dict[str, Path] = field(default_factory=dict)
    # chapters NOT validated (their mentions are skipped): level, file, reason + how to fix it
    skipped: List[Dict[str, str]] = field(default_factory=list)


def _notes(
    parsed: Dict[str, Any], endnotes: Optional[Dict[str, Any]]
) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for n in list(parsed.get("footnotes") or []) + list(
        (endnotes or {}).get("endnotes") or []
    ):
        if isinstance(n, dict) and n.get("number") is not None:
            out.setdefault(str(n["number"]).strip(), []).append(
                str(n.get("text") or "")
            )
    return out


def _sub_event_paragraphs(se: Dict[str, Any]) -> FrozenSet[int]:
    """The paragraphs a sub-event holds: its ``Sub-event_fulltext`` ``Paragraph_<n>`` keys."""
    nums = coerce_paragraph_numbers(
        [k for k in (se.get("Sub-event_fulltext") or {}) if k.startswith("Paragraph_")],
        scope="provenance.sub_event",
        subject=str(se.get("Sub-eventID", "")),
    )
    return frozenset(nums)


def _cited_notes(ev: Dict[str, Any]) -> Dict[str, set]:
    """Sub-eventID -> the note numbers its ``Footnote_References`` / ``Endnote_References`` cite."""
    out: Dict[str, set] = {}
    for se in ev.get("Sub-events") or []:
        if not isinstance(se, dict) or not se.get("Sub-eventID"):
            continue
        refs = list(se.get("Footnote_References") or []) + list(
            se.get("Endnote_References") or []
        )
        nums = {str(r).strip() for r in refs if not isinstance(r, (dict, list))}
        if nums:
            out[str(se["Sub-eventID"])] = nums
    return out


def _note_sub_events(
    ev: Dict[str, Any], start: int
) -> Tuple[Index, Dict[str, FrozenSet[int]]]:
    """A NOTES event (``chapterN-notes-event.json``, built from the chapter's notes) holds each note
    as a sub-event whose fulltext is the note text: index those texts as pseudo-paragraphs
    (numbered below ``start``, never a real paragraph number) so its mentions are checked like any
    other."""
    index: Index = []
    owned: Dict[str, FrozenSet[int]] = {}
    n = start
    for se in ev.get("Sub-events") or []:
        if not isinstance(se, dict) or not se.get("Sub-eventID"):
            continue
        texts = (se.get("Sub-event_fulltext") or {}).values()
        nums = []
        for text in texts:
            n -= 1
            index.append((n, normalize(text)))
            nums.append(n)
        owned[str(se["Sub-eventID"])] = frozenset(nums)
    return index, owned


def _same_bytes(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _skip_unreadable(
    book: Book, ev_file: Path, parsed_stem: str, event_ok: bool
) -> None:
    """Record a chapter that cannot be validated (its mentions are skipped) as a HARD finding."""
    observe(
        "provenance",
        "chapter_unreadable",
        status="warn",
        book=book.slug,
        file=ev_file.name,
    )
    if event_ok:
        fix = f"repair or regenerate {parsed_stem}-parsed.json (a JSON object), then rerun"
    else:
        fix = f"repair or regenerate {ev_file.name} (a JSON object with an 'Event'), then rerun"
    book.skipped.append(
        {
            "level": HARD,
            "file": ev_file.name,
            "reason": "chapter unreadable: its mentions are not validated",
            "fix": fix,
        }
    )


def _skip_bad_event_id(book: Book, ev_file: Path, event_id: Any) -> None:
    """A chapter whose event has no valid ULID ``EventID`` cannot be keyed (no mention could
    match it, and ``str(None)`` would make a shared "None" key): HARD finding."""
    observe(
        "provenance",
        "event_id_invalid",
        status="error",
        escalate=False,  # the gate reports the matching P2-SRC finding (with its fix)
        book=book.slug,
        file=ev_file.name,
        note="the event has a missing or malformed EventID; its mentions are not validated",
    )
    book.skipped.append(
        {
            "level": HARD,
            "file": ev_file.name,
            "reason": f"missing or invalid EventID ({_snippet(event_id)!r}): not validated",
            "fix": f"regenerate {ev_file.name} (Phase 1 stamps a ULID EventID), then rerun",
        }
    )


def _skip_duplicate(book: Book, ev_file: Path, event_id: str) -> None:
    """A second event file with a known EventID is not validated: WARN if byte-identical, else HARD."""
    first = book.event_files[event_id]
    same = _same_bytes(first, ev_file)
    observe(
        "provenance",
        "duplicate_event_id",
        status="warn" if same else "error",
        escalate=False,  # the gate reports the matching P2-SRC finding (with its fix)
        book=book.slug,
        file=ev_file.name,
        EventID=event_id,
        note="two event files share an EventID; the later one is not validated",
    )
    book.skipped.append(
        {
            "level": WARN if same else HARD,
            "file": ev_file.name,
            "reason": f"duplicate EventID {event_id} of {first.name}"
            + (" (byte-identical)" if same else " (content differs): not validated"),
            "fix": (
                f"delete {ev_file.name}"
                if same
                else f"give {ev_file.name} or {first.name} its own EventID "
                "(or delete the stale one), then rerun"
            ),
        }
    )


def _chapter_index(
    book: Book, ev: Dict[str, Any], parsed: Dict[str, Any], notes_event: bool
) -> Tuple[Index, Dict[str, FrozenSet[int]]]:
    """The chapter's paragraph index and the paragraphs each sub-event owns (a notes event: its
    notes as pseudo-paragraphs); registers the notes the event cites on ``book``."""
    index = build_index(parsed.get("paragraphs") or [])
    if notes_event:
        extra, owned = _note_sub_events(ev, start=0)
        return index + extra, owned
    owned = {
        str(se["Sub-eventID"]): _sub_event_paragraphs(se)
        for se in ev.get("Sub-events") or []
        if isinstance(se, dict) and se.get("Sub-eventID")
    }
    book.cited_notes.update(_cited_notes(ev))
    return index, owned


def _add_chapter(book: Book, folder: Path, ev_file: Path) -> None:
    stem = ev_file.name[: -len("-event.json")]
    notes_event = stem.endswith("-notes")
    parsed_stem = stem[: -len("-notes")] if notes_event else stem
    event, parsed = load_json(ev_file), load_json(folder / f"{parsed_stem}-parsed.json")
    ev = event.get("Event") if isinstance(event, dict) else None
    if not isinstance(ev, dict) or not isinstance(parsed, dict):
        _skip_unreadable(book, ev_file, parsed_stem, isinstance(ev, dict))
        return
    event_id = ev.get("EventID")
    if not is_ulid(event_id):
        _skip_bad_event_id(book, ev_file, event_id)
        return
    if event_id in book.chapters:
        _skip_duplicate(book, ev_file, event_id)
        return
    book.event_files[event_id] = ev_file
    index, owned = _chapter_index(book, ev, parsed, notes_event)
    endnotes = load_json(folder / f"{parsed_stem}-endnotes.json")
    book.chapters[event_id] = Chapter(
        stem,
        index,
        frozenset(n for n, _ in index),
        _notes(parsed, endnotes if isinstance(endnotes, dict) else None),
        notes_event=notes_event,
    )
    chapter = book.chapters[event_id]
    for seid, paras in owned.items():
        book.sub_events[seid] = (event_id, paras)
        chapter.owner.update({n: seid for n in paras})
        if not paras:
            book.degraded.add(seid)


def load_book(root: Path, slug: str) -> Book:
    """The book's events, sub-events and chapter text from ``content/<slug>/``."""
    book = Book(slug)
    folder = root / "content" / slug
    for ev_file in sorted(folder.glob("*-event.json")):
        _add_chapter(book, folder, ev_file)
    return book


# --- findings ------------------------------------------------------------------------------------
@dataclass
class Findings:
    book: str
    phase: str
    checked: Counter = field(default_factory=Counter)
    failed: Counter = field(default_factory=Counter)
    warned: Counter = field(default_factory=Counter)
    items: List[Dict[str, Any]] = field(default_factory=list)

    def add(
        self, level: str, check: str, where: str, reason: str, **detail: Any
    ) -> None:
        (self.failed if level == HARD else self.warned)[check] += 1
        self.items.append(
            {"level": level, "check": check, "where": where, "reason": reason, **detail}
        )

    @property
    def ok(self) -> bool:
        return not self.failed

    def to_json(self) -> Dict[str, Any]:
        return {
            "book": self.book,
            "phase": self.phase,
            "result": "PASS" if self.ok else "FAIL",
            "checked": dict(self.checked),
            "failed": dict(self.failed),
            "warned": dict(self.warned),
            "findings": self.items,
        }


def _snippet(text: Any) -> str:
    return " ".join(str(text or "").split())[:120]


# --- Phase-2 checks ------------------------------------------------------------------------------
def _scope(
    book: Book, event_id: str, seid: str
) -> Tuple[Optional[FrozenSet[int]], bool]:
    """(the paragraphs a mention may cite - its sub-event's, else None = the whole chapter,
    whether its sub-event belongs to its event)."""
    if not seid or seid not in book.sub_events:
        return None, True  # unanchored, or dangling (referential_integrity's finding)
    owner, paras = book.sub_events[seid]
    return paras, owner == event_id


def check_link(
    f: Findings, where: str, book: Book, m: Dict[str, Any]
) -> Optional[FrozenSet[int]]:
    """P2-L1. Returns the mention's paragraph scope (None = the whole chapter)."""
    event_id, seid = str(m.get("EventID")), mention_sub_event(m)
    scope, belongs = _scope(book, event_id, seid)
    if seid and seid in book.sub_events:
        f.checked["P2-L1"] += 1
        if not belongs:
            f.add(
                HARD,
                "P2-L1",
                where,
                "sub-event belongs to another event",
                EventID=event_id,
                SubEventID=seid,
            )
            return None
    return scope


def check_locator(
    f: Findings,
    where: str,
    chapter: Chapter,
    scope: Optional[FrozenSet[int]],
    m: Dict[str, Any],
) -> List[int]:
    """P2-L2. Returns the mention's readable cited paragraph numbers."""
    nums = coerce_paragraph_numbers(
        m.get("paragraph_numbers"), scope="provenance.locator", subject=where
    )
    for n in nums:
        f.checked["P2-L2"] += 1
        if n not in chapter.numbers:
            f.add(
                HARD,
                "P2-L2",
                where,
                "cited paragraph is not in the chapter",
                paragraph=n,
            )
        elif scope is not None and not chapter.notes_event and n not in scope:
            f.add(
                HARD,
                "P2-L2",
                where,
                "cited paragraph is outside the cited sub-event",
                paragraph=n,
            )
    return nums


def check_quote(
    f: Findings,
    where: str,
    chapter: Chapter,
    cited: Optional[Iterable[int]],
    quote: Any,
    level: str = HARD,
) -> None:
    """P2-Q1: ``quote`` is in the ``cited`` paragraphs (None = anywhere in the chapter).

    Not there: in another part of the chapter = the wrong location; nowhere = not in the book
    (both at ``level``, hard by default); a near match only, or a quote too short to prove a
    location by = a warning."""
    if not str(quote or "").strip():
        return  # an empty quote: validate_phase2's A3 warning, not repeated here
    f.checked["P2-Q1"] += 1
    num, how = in_paragraphs(quote, chapter.index, cited)
    if how == EXACT:
        return
    elsewhere, how_else = (
        in_paragraphs(quote, chapter.index) if cited is not None else (None, "")
    )
    short = too_short(quote)
    if how == NEAR or (short and how_else != EXACT):
        reason = "near match only" if how == NEAR else "quote too short to verify"
        f.add(WARN, "P2-Q1", where, reason, found_in=num, quote=_snippet(quote))
    elif how_else == EXACT:
        f.add(
            WARN if short else level,
            "P2-Q1",
            where,
            "quote is in another part of the chapter",
            found_in=elsewhere,
            found_in_sub_event=chapter.owner.get(elsewhere or 0, ""),
            quote=_snippet(quote),
        )
    else:
        f.add(level, "P2-Q1", where, "quote is not in the book", quote=_snippet(quote))


def check_note(f: Findings, where: str, chapter: Chapter, m: Dict[str, Any]) -> None:
    """P2-Q2: a bibliography mention quotes the note it cites."""
    quote = normalize(m.get("verbatim_reference"))
    number = str(m.get("reference_number") or "").strip()
    f.checked["P2-Q2"] += 1
    if not quote:
        if not number:  # only its sub-event says where the source is cited
            f.add(
                WARN, "P2-Q2", where, "no note locator (no reference_number or quote)"
            )
        return
    texts = [normalize(t) for t in chapter.notes.get(number, [])]
    if not texts:  # "20b": one of several citations in note 20 (quote_match.base_note)
        texts = [normalize(t) for t in chapter.notes.get(base_note(number)[0], [])]
    if texts and not any(texts):
        f.add(
            WARN,
            "P2-Q2",
            where,
            "the cited note has no text in the source",
            note=number,
        )
        return
    if any(quotes_note(quote, t) for t in texts):
        return
    if any(
        quotes_note(quote, normalize(t)) for ts in chapter.notes.values() for t in ts
    ):
        f.add(WARN, "P2-Q2", where, "quote is under another note number", note=number)
        return
    f.add(
        HARD,
        "P2-Q2",
        where,
        "quote is not in the chapter's notes",
        note=number,
        quote=_snippet(m.get("verbatim_reference")),
    )


def _check_mention(f: Findings, book: Book, where: str, m: Dict[str, Any]) -> None:
    chapter = book.chapters[str(m.get("EventID"))]
    scope = check_link(f, where, book, m)
    cited = check_locator(f, where, chapter, scope, m)
    if "verbatim_reference" in m:
        check_note(f, where, chapter, m)
        return
    # a cited paragraph that is not in the chapter is P2-L2's finding: quote-check the rest
    real = [n for n in cited if n in chapter.numbers]
    if not real and mention_sub_event(m) in book.degraded:
        # the sub-event lost its paragraphs: the quote can still be proven in the chapter
        scope = None
    check_quote(f, where, chapter, real or scope, m.get("original_text"))


def _check_record(
    f: Findings, book: Book, entity: str, name: str, rec: Dict[str, Any]
) -> None:
    # casualties: their one event_context (no original_text: the record-level quote below)
    mentions = [m for m in iter_mentions(rec) if isinstance(m, dict)]
    ours = [m for m in mentions if str(m.get("EventID")) in book.chapters]
    for i, m in enumerate(ours):
        _check_mention(f, book, f"{entity}/{name}#{i}", m)
    # a record-level quote (dates, logistics, casualties) is checked only when every mention of
    # the record is in ONE chapter of this book (else it may quote another one), and only warns:
    # it is often the extractor's summary, not a quote
    chapters = {str(m.get("EventID")) for m in ours}
    if (
        ours
        and len(ours) == len(mentions)
        and len(chapters) == 1
        and isinstance(rec.get("original_text"), str)
    ):
        check_quote(
            f,
            f"{entity}/{name}",
            book.chapters[chapters.pop()],
            None,
            rec["original_text"],
            level=WARN,
        )


# --- Phase-3 checks ------------------------------------------------------------------------------
def _is_stub(text: str) -> bool:
    """A note / title that names no source: the extractor's own test (``ibid.``, ``op. cit.``,
    ``see n. 5``, under four characters), plus the placeholder title ``Unknown``."""
    from src.extraction.bibliography import is_stub_citation

    return is_stub_citation(text) or text.strip().lower() == "unknown"


def is_nara_source(rec: Dict[str, Any]) -> bool:
    """Phase 3 found the source at NARA: resolved through it (``search_source`` ``nara_catalog`` /
    ``nara_grok``) or holding a catalog.archives.gov copy. Not the resolver's routing test
    (``_is_nara_searchable``), which sends every citation-shaped entry to NARA to look.
    """
    if str(rec.get("search_source") or "").lower().startswith("nara"):
        return True
    urls = re.findall(r"https?://[^\s\"']+", json.dumps(rec.get("resource_urls") or []))
    return any(_is_nara_host(urlparse(u).hostname or "") for u in urls)


def _is_nara_host(host: str) -> bool:
    return host == "archives.gov" or host.endswith(".archives.gov")


def check_bib_source(f: Findings, where: str, rec: Dict[str, Any]) -> None:
    """P3-B1 (a real source) + P3-R1 (its rights fields) for a bibliography entry of the book."""
    f.checked["P3-B1"] += 1
    title = str(rec.get("title") or "")
    if _is_stub(title):
        f.add(HARD, "P3-B1", where, "stub entry, not a source", title=title[:40])
    elif rec.get("search_status") == "not_citation":
        f.add(WARN, "P3-B1", where, "classed not_citation (awaits disposition)")
    f.checked["P3-R1"] += 1
    license_ = str(rec.get("license") or "").strip()
    if not license_:
        f.add(HARD, "P3-R1", where, "no license")
    elif license_.casefold() == "unknown":
        f.add(WARN, "P3-R1", where, "license unknown")
    if not rec.get("copyright_status"):
        f.add(WARN, "P3-R1", where, "no copyright_status")
    ref = str(rec.get("archive_reference_number") or "").strip()
    if (not ref or ref.casefold() in ("none", "null")) and is_nara_source(rec):
        f.add(WARN, "P3-R1", where, "NARA source without an archive_reference_number")


def check_attribution(f: Findings, where: str, rec: Dict[str, Any]) -> None:
    """P3-A1: an enriched record names where its enrichment came from."""
    if not is_enriched(rec):
        return
    f.checked["P3-A1"] += 1
    if not has_source_link(rec):
        f.add(HARD, "P3-A1", where, "enriched but names no source (un-attributable)")


def check_citations_resolve(f: Findings, book: Book, bib_mentions: set) -> None:
    """P3-C1: every note a sub-event cites that names a source (not a stub - those the extractor
    skips by design) has a bibliography mention (by sub-event + note number). One finding per
    chapter, with counts (one per note would bury the signal)."""
    cited: Counter = Counter()
    missing: Counter = Counter()
    for seid, nums in book.cited_notes.items():
        event_id = book.sub_events.get(seid, ("", frozenset()))[0]
        chapter = book.chapters.get(event_id)
        for n in nums:
            texts = chapter.notes.get(n, []) if chapter else []
            if texts and all(_is_stub(t) for t in texts):
                continue  # a stub note ("Ibid."): no source of its own to resolve
            f.checked["P3-C1"] += 1
            cited[event_id] += 1
            if (seid, n) not in bib_mentions:
                missing[event_id] += 1
    for event_id, n_missing in missing.items():
        chapter = book.chapters.get(event_id)
        f.add(
            WARN,
            "P3-C1",
            f"content/{book.slug}/{chapter.stem if chapter else event_id}",
            "cited notes with no bibliography entry",
            missing=n_missing,
            cited=cited[event_id],
        )


def _phase3_record(
    f: Findings, book: Book, entity: str, name: str, rec: Dict[str, Any], bib: set
) -> None:
    """The Phase-3 checks of one record of the book (any mention in the book)."""
    ours = [
        m
        for m in iter_mentions(rec)
        if isinstance(m, dict) and str(m.get("EventID")) in book.chapters
    ]
    if not ours:
        return
    if entity == "bibliography":
        check_bib_source(f, f"{entity}/{name}", rec)
        bib.update(
            (mention_sub_event(m), str(m.get("reference_number") or "").strip())
            for m in ours
        )
    elif entity in ENRICHED_ENTITIES:
        check_attribution(f, f"{entity}/{name}", rec)
    _safe_source_fields(f, f"{entity}/{name}", entity, rec)


# --- Phase-3 per-entity source fields ------------------------------------------------------------
@dataclass(frozen=True)
class Gap:
    """One missing source field of one record: what the gate reports (and how to fix it)."""

    level: str
    check: str
    reason: str
    fix: str
    detail: Dict[str, Any] = field(default_factory=dict)


def _has(value: Any) -> bool:
    if isinstance(value, (list, dict)):
        return bool(value)
    return value is not None and str(value).strip().lower() not in ("", "none", "null")


def _missing(d: Dict[str, Any], keys: Iterable[str]) -> List[str]:
    return [k for k in keys if not _has(d.get(k))]


def geocode_gaps(rec: Dict[str, Any]) -> List[Gap]:
    """P3-G1: a geocoded place names the geocoder that placed it (``geocode_source``; every
    ``places_grok_geocode`` outcome sets it). Coordinates with no source at all are the Phase-2
    extraction's guess, which Phase 3 should have geocoded or dropped (warn)."""
    if _has(rec.get("geocode_source")):
        return []
    if rec.get("enrichment_status") == "geocoded":
        return [
            Gap(
                HARD,
                "P3-G1",
                "geocoded place without geocode_source",
                "re-run the place geocode for this place (it stamps geocode_source), or clear "
                "its coordinates",
                {"field": "geocode_source"},
            )
        ]
    coords = rec.get("coordinates")
    lat = coords.get("latitude") if isinstance(coords, dict) else None
    if lat not in (None, 0, 0.0) and not coords_verified(rec):
        return [
            Gap(
                WARN,
                "P3-G1",
                "coordinates without geocode_source (an unverified Phase-2 guess)",
                "run the Phase 3 geocode for this place",
                {"field": "geocode_source"},
            )
        ]
    return []


_WEB_KEYS = ("images", "web_results", "veterans_associations")
_CAPTURE_KEYS = (
    "candidate_added_at",
    "url_capture_date",
    "retrieved_at",
    "captured_at",
    "fetched_at",  # OpenSERP web_results: when the page was fetched (find_pages / _fetch)
    "page_fetched_at",
    "archive_capture_date",  # a Wayback-sourced page: the archive's capture date
)
_LICENCE_KEYS = ("copyright_status", "license", "creditText")


def _any(entry: Dict[str, Any], keys: Iterable[str]) -> bool:
    return any(_has(entry.get(k)) for k in keys)


def _entry_fields_missing(entry: Dict[str, Any], source: str, key: str) -> List[str]:
    """Capture date (not for Wikipedia) and, for IMAGES only, a licence: ``web_results`` /
    ``veterans_associations`` are text pages cited by URL, no writer stores a licence for them.
    """
    missing = []
    if source != "wikipedia" and not _any(entry, _CAPTURE_KEYS):
        missing.append("capture date")
    if key == "images" and not _any(entry, _LICENCE_KEYS):
        missing.append("licence")
    return missing


def _entry_missing(key: str, entry: Any) -> Tuple[str, List[str]]:
    """(level, missing fields) of one web entry. ``HARD`` for no url, or (an OpenSERP photo, whose
    writer ``web_photos`` always stamps both) no capture date / licence; ``WARN`` for the rest
    (older, Wikipedia-sourced and bare-URL entries). A book's own image (``document:<book>``) is
    attributed by its SourceSectionID and is not checked."""
    if not isinstance(entry, dict):
        bare = ["capture date"] + (["licence"] if key == "images" else [])
        return (WARN, bare) if _has(entry) else (HARD, ["url"])
    source = str(entry.get("source") or "")
    if source.startswith("document"):
        return WARN, []
    if not _has(entry.get("url")):
        return HARD, ["url"]
    missing = _entry_fields_missing(entry, source, key)
    strict = key == "images" and "openserp" in (source, entry.get("candidate_source"))
    return (HARD if strict else WARN), missing


def web_gaps(rec: Dict[str, Any]) -> List[Gap]:
    """P3-W1: every ``images`` / ``web_results`` / ``veterans_associations`` entry has its url,
    capture date and licence. One gap per list and level, with the count per missing field.
    """
    gaps: List[Gap] = []
    for key in _WEB_KEYS:
        items = rec.get(key)
        if not isinstance(items, list):
            continue
        found: Dict[str, Counter] = {HARD: Counter(), WARN: Counter()}
        for entry in items:
            level, missing = _entry_missing(key, entry)
            found[level].update(missing)
        for level, counts in found.items():
            if counts:
                gaps.append(
                    Gap(
                        level,
                        "P3-W1",
                        f"{key} entries without " + ", ".join(sorted(counts)),
                        f"re-run the OpenSERP / photo enrichment for this record, or retract "
                        f"the {key} entries that name no source",
                        {"list": key, "entries": len(items), "missing": dict(counts)},
                    )
                )
    return gaps


def _observation_gaps(rec: Dict[str, Any]) -> List[Gap]:
    """P3-N1 for ``observations[]`` (every provider's answer): each item names its provider, date,
    fetch time and query; an ``ok`` one also its dataset and url, a station answer its station id
    and a pinned GHCN-Daily one its version."""
    gaps: List[Gap] = []
    for item in rec.get("observations") or []:
        if not isinstance(item, dict):
            continue
        need = ["provider", "date", "fetched_at", "query"]
        if item.get("status") == "ok":
            need += ["dataset", "url"]
            if item.get("provider") in ("ghcnd_pinned", "noaa_cdo"):
                need += ["station"]
            if item.get("provider") == "ghcnd_pinned":
                need += ["version"]
        missing = _missing(item, need)
        if missing:
            gaps.append(
                Gap(
                    HARD,
                    "P3-N1",
                    f"observation from {item.get('provider')} without "
                    + ", ".join(missing),
                    "re-run Phase 3 weather (every provider's answer is stored with its "
                    "dataset, version, url, station and query)",
                    {"missing": missing, "provider": item.get("provider")},
                )
            )
    return gaps


def noaa_gaps(rec: Dict[str, Any]) -> List[Gap]:
    """P3-N1: ``observations[]`` items and the earlier ``noaa_observed`` name their station, source and URL; the pinned GHCN-Daily copy
    also its dataset version and pinned key (``ghcnd.observed``). The live CDO API (``noaa_cdo``)
    has no dataset version to pin: warn, the pinned copy replaces it."""
    gaps = _observation_gaps(rec)
    obs = rec.get("noaa_observed")
    if not isinstance(obs, dict) or not obs:
        return gaps
    need = ["station_id", "source", "source_url"]
    if obs.get("source") == GHCND_SOURCE:
        need += ["ghcnd_version", "pinned_key"]
    missing = _missing(obs, need)
    if missing:
        # ``source`` is stamped only by the current writers: an observation cached in noaa_data
        # before it existed (served as-is) is legacy -> warn; a record that names its source but
        # not the rest was produced by the current writer -> hard.
        legacy = not _has(obs.get("source"))
        return [
            Gap(
                WARN if legacy else HARD,
                "P3-N1",
                "noaa_observed without "
                + ", ".join(missing)
                + (" (cached before the source fields existed)" if legacy else ""),
                "re-run the NOAA weather enrichment for this record (the pinned GHCN-Daily "
                "step stamps all of them)",
                {"missing": missing},
            )
        ]
    if obs.get("source") == "noaa_cdo":
        return [
            Gap(
                WARN,
                "P3-N1",
                "noaa_observed from the live CDO API: dataset version not pinned",
                "run the pinned GHCN-Daily step for this date",
                {"station_id": obs.get("station_id")},
            )
        ]
    return []


def bibliography_gaps(rec: Dict[str, Any]) -> List[Gap]:
    """P3-S1: a resolved bibliography entry says where the resolution came from
    (``search_source``). A held copy and entries resolved before the field existed carry the
    copy itself (``resource_urls`` / ``download_path``): warn. Resolved with neither: hard.
    """
    if rec.get("search_status") != "resolved" or _has(rec.get("search_source")):
        return []
    held = (
        _has(rec.get("resource_urls"))
        or _has(rec.get("download_path"))
        or _has(
            rec.get("archive_reference_number")
        )  # NARA RG-IDENTIFY alone (legacy resolve)
    )
    return [
        Gap(
            WARN if held else HARD,
            "P3-S1",
            "resolved bibliography entry without search_source"
            + (
                " (names its copy / NARA reference only)"
                if held
                else " (and no resource_urls / download_path / archive_reference_number)"
            ),
            "re-run the bibliography resolver for this entry (it stamps search_source), or "
            "set search_status back to unresolved",
            {"field": "search_source"},
        )
    ]


def map_feature_gaps(rec: Dict[str, Any]) -> List[Gap]:
    """P3-M1: a map's feature file names its source map (``MapID``, ``provenance.image_url``)
    and the read that produced it (``provenance.model`` + ``request_ids``)."""
    prov = rec.get("provenance")
    prov = prov if isinstance(prov, dict) else {}
    hard = _missing(rec, ("MapID",)) + (
        _missing(prov, ("model",)) if prov else ["provenance"]
    )
    warn = _missing(prov, ("request_ids", "image_url")) if prov else []
    fix = "delete this map_features file so the Phase 3 map read runs again"
    gaps = []
    if hard:
        reason = "map features without " + ", ".join(hard)
        gaps.append(Gap(HARD, "P3-M1", reason, fix, {"missing": hard}))
    if warn:
        reason = "map features provenance without " + ", ".join(warn)
        gaps.append(Gap(WARN, "P3-M1", reason, fix, {"missing": warn}))
    return gaps


# entity name (from ENTITY_REGISTRY) -> (check code, its checker); ``web_gaps`` (P3-W1) runs on every
# entity whose schema carries a web list (see ``_web_entities``)
ENTITY_GAP_CHECKS = {
    "places": (("P3-G1", geocode_gaps),),
    "weather": (("P3-N1", noaa_gaps),),
    "bibliography": (("P3-S1", bibliography_gaps),),
    "map_features": (("P3-M1", map_feature_gaps),),
}


@lru_cache(maxsize=1)
def web_entities() -> FrozenSet[str]:
    """The registry entities whose output schema declares a web list (images / web_results /
    veterans_associations): read from the schemas (lazily, once), so a new entity is covered
    automatically. A schema that cannot be loaded alerts and is left out; ``schema_problems``
    names it so every validation run reports it as a HARD finding.
    """
    found = set()
    for spec in _er.ENTITY_REGISTRY:
        try:
            props = (_er.load_schema(spec) or {}).get("properties") or {}
        except (
            Exception
        ) as exc:  # noqa: BLE001 - one bad schema must not stop the validators
            _BAD_SCHEMAS[spec.name] = f"{type(exc).__name__}: {exc}"[:200]
            observe_error(
                "provenance",
                "schema_unloadable",
                note="fix this entity's output schema; its web-list source checks are skipped",
                entity=spec.name,
                error=_BAD_SCHEMAS[spec.name],
            )
            continue
        if any(k in props for k in _WEB_KEYS) and spec.name not in ("images",):
            found.add(spec.name)
    return frozenset(found)


_BAD_SCHEMAS: Dict[str, str] = {}


def schema_problems() -> Dict[str, str]:
    """entity -> why its schema could not be read (after ``web_entities`` ran)."""
    web_entities()
    return dict(_BAD_SCHEMAS)


def __getattr__(name: str) -> Any:  # ``WEB_ENTITIES`` kept as a lazy module attribute
    if name == "WEB_ENTITIES":
        return web_entities()
    raise AttributeError(name)


def _checkers(entity: str) -> List[Tuple[str, Any]]:
    out = list(ENTITY_GAP_CHECKS.get(entity, ()))
    if entity in web_entities():
        out.append(("P3-W1", web_gaps))
    return out


def record_gaps(entity: str, rec: Dict[str, Any]) -> List[Gap]:
    """Every Phase-3 source-field gap of one ``entity`` record (the one list both gates use)."""
    return [g for _code, check in _checkers(entity) for g in check(rec)]


def check_source_fields(
    f: Findings, where: str, entity: str, rec: Dict[str, Any]
) -> None:
    """Phase-3 source-field checks of one record, as findings of this book."""
    for code, check in _checkers(entity):
        f.checked[code] += 1
        for g in check(rec):
            f.add(g.level, g.check, where, g.reason, fix=g.fix, **g.detail)


def _spec(name: str) -> Any:
    return next((s for s in _er.ENTITY_REGISTRY if s.name == name), None)


@lru_cache(maxsize=8)
def _all_map_sources(root: str) -> Dict[str, Any]:
    """MapID (file stem) -> its ``source_book``, for every map under ``root`` (read once)."""
    spec = _spec("maps")
    out: Dict[str, Any] = {}
    for path in entity_files(Path(root), spec.output_glob) if spec else ():
        rec = load_json(path)
        if isinstance(rec, dict):
            out[path.stem] = rec.get("source_book")
    return out


def _safe_source_fields(
    f: Findings, where: str, entity: str, rec: Dict[str, Any]
) -> None:
    """``check_source_fields`` that turns a checker exception into a HARD finding naming the
    record (one bad record must not abort the run)."""
    try:
        check_source_fields(f, where, entity, rec)
    except Exception as exc:  # noqa: BLE001
        f.add(
            HARD,
            "P3-CHK",
            where,
            f"source-field check crashed: {type(exc).__name__}: {str(exc)[:120]}",
            fix="fix the record (or the checker) and re-run the validation",
        )
        observe_error(
            "provenance",
            "check_crashed",
            note="a record crashed the Phase-3 source-field check; see the P3-CHK finding",
            where=where,
            error=type(exc).__name__,
        )


def _book_map_ids(root: Path, slug: str) -> set:
    """The MapIDs (file stems) of the maps whose ``source_book`` is the book."""
    return {m for m, book in _all_map_sources(str(root)).items() if book == slug}


def check_map_features(f: Findings, root: Path, slug: str) -> None:
    """P3-M1 over the book's map feature files: those of its maps (``source_book`` == the book)
    and any whose own ``provenance.found_in`` names it."""
    spec = _spec("map_features")
    if spec is None or _spec("maps") is None:
        f.add(
            HARD,
            "P3-M1",
            f"content/{slug}",
            "the entity registry has no maps / map_features: map provenance cannot be checked",
            fix="restore the maps and map_features entries in src/schemas/entity_registry.py",
        )
        return
    ours = _book_map_ids(root, slug)
    for path in entity_files(root, spec.output_glob):
        rec = load_json(path)
        if not isinstance(rec, dict):
            continue
        prov = rec.get("provenance")
        found_in = prov.get("found_in") if isinstance(prov, dict) else None
        if path.stem in ours or found_in == slug:
            _safe_source_fields(f, f"map_features/{path.name}", "map_features", rec)


PHASE_CHECKS = {"2": "P2", "3": "P3"}
# the entities whose records cite the book's text (the corpus a validation run needs)
_TEXT_CITING_SPECS = tuple(
    spec
    for spec in _er.ENTITY_REGISTRY
    if spec.name not in _NOT_TEXT_CITING and spec.output_glob
)
TEXT_CITING_ENTITIES = tuple(spec.name for spec in _TEXT_CITING_SPECS)
GATE_MODES = ("warn", "block")


def gate_mode() -> str:
    """What a failed validation does at a phase end: ``warn`` (report + alert; the book goes on)
    or ``block`` (the next phase is held for review). ``PROVENANCE_GATE`` env (a no-rebuild
    switch) over ``provenance_validation.gate`` in config.yaml; ``warn`` when unset/unreadable.
    """
    mode = os.environ.get("PROVENANCE_GATE", "").strip().lower()
    if not mode:
        try:
            from src.utils.config import load_config

            mode = str(
                (load_config().get("provenance_validation") or {}).get("gate", "")
            ).lower()
        except Exception:  # noqa: BLE001 - a config read error is not a mode
            mode = ""
    return mode if mode in GATE_MODES else "warn"


def _unreadable_record(f: Findings, entity: str, name: str, rec: Any) -> None:
    """A record file that is not a JSON object (or is unreadable: ``load_json`` alerted) is
    counted and reported, never skipped silently."""
    f.checked["P2-REC"] += 1
    f.add(
        HARD,
        "P2-REC",
        f"{entity}/{name}",
        f"record is not a JSON object ({type(rec).__name__}): its mentions are not validated",
        fix="repair or regenerate the record file, then rerun",
    )


def validate(root: Path, slug: str, phase: str = "2") -> Findings:
    """Every check for ``phase`` over one book's records. Never raises on a bad record."""
    f = Findings(slug, phase)
    _all_map_sources.cache_clear()  # the map files may have changed since the last run
    book = load_book(Path(root), slug)
    for sk in book.skipped:  # a skipped chapter must never let the book PASS silently
        f.add(
            sk["level"],
            "P2-SRC",
            f"content/{slug}/{sk['file']}",
            sk["reason"],
            fix=sk["fix"],
        )
    if not book.chapters:
        f.add(
            HARD,
            "P2-SRC",
            f"content/{slug}",
            "no readable event + parsed chapter files",
        )
        return f
    bib_mentions: set = (
        set()
    )  # (Sub-eventID, note number) the book's bibliography holds
    for spec in _TEXT_CITING_SPECS:
        for path in entity_files(Path(root), spec.output_glob):
            rec = load_json(path)
            if not isinstance(rec, dict):
                _unreadable_record(f, spec.name, path.name, rec)
                continue
            _check_record(f, book, spec.name, path.name, rec)  # Phase 2: in every phase
            if phase == "3":
                _phase3_record(f, book, spec.name, path.name, rec, bib_mentions)
    if phase == "3":
        for ent, why in schema_problems().items():
            f.add(
                HARD,
                "P3-CHK",
                f"schema/{ent}",
                f"output schema unreadable: {why}",
                fix="fix the entity schema; its web-list checks were skipped",
            )
        check_citations_resolve(f, book, bib_mentions)
        check_map_features(f, Path(root), slug)
    return f


def write_report(root: Path, f: Findings) -> Path:
    out = Path(root) / report_key(f.book, f.phase)
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(
        out, json.dumps(f.to_json(), indent=1, ensure_ascii=False).encode("utf-8")
    )
    return out


def report_key(book: str, phase: str) -> str:
    """The report's path under the output root (also its S3 key under ``output/``)."""
    return f"reports/provenance/{book}-phase{phase}.json"


def summary_lines(f: Findings) -> List[str]:
    """Counts per check + a few samples: the log and alert text (ids, reasons; no record text)."""
    lines = [
        f"Provenance validation: book={f.book} phase={f.phase} result={'PASS' if f.ok else 'FAIL'}"
    ]
    for check in sorted(f.checked):
        lines.append(
            f"  {check}: checked={f.checked[check]} failed={f.failed[check]} "
            f"warned={f.warned[check]}"
        )
    for check in sorted(f.failed):
        samples = [i for i in f.items if i["check"] == check and i["level"] == HARD]
        for s in samples[:_SAMPLES_PER_CHECK]:
            lines.append(f"    FAIL {check} {s['where']}: {s['reason']}")
    return lines


def validate_and_record(
    root: Path, book: str, phase: str = "2", log_summary: bool = True
) -> Tuple[Findings, Path]:
    """Validate, write the report, log the summary and emit ``OBSERV provenance.validation``
    (status=error on a hard failure: escalated to the operator, with the report's location).
    """
    from src.utils.observe import observe

    f = validate(Path(root), book, phase)
    report: Optional[Path] = None
    write_error = ""
    try:
        report = write_report(Path(root), f)
    except OSError as e:
        write_error = f"{type(e).__name__}: {e}"
    if log_summary:
        for line in summary_lines(f):
            logger.info(line)
    failed_note = "records whose cited source content is wrong - see the report"
    if write_error:
        failed_note = (
            f"the report could not be written ({write_error}); free disk space / fix "
            "permissions on the output root, then rerun. " + failed_note
        )
    observe(
        "provenance",
        "validation",
        status="ok" if f.ok and not write_error else "error",
        note="" if f.ok and not write_error else failed_note,
        book=book,
        phase=phase,
        failed=sum(f.failed.values()),
        warned=sum(f.warned.values()),
        report=f"output/{report_key(book, phase)}",
        report_written=not write_error,
    )
    if report is None:
        raise OSError(f"provenance report not written: {write_error}")
    return f, report


def run(output_root: str, book: str, phase: str = "2") -> int:
    f, _ = validate_and_record(Path(output_root), book, phase, log_summary=False)
    for line in summary_lines(f):
        print(line)
    return 0 if f.ok else 1


def main() -> int:
    p = argparse.ArgumentParser(description="Provenance validation for one book")
    p.add_argument(
        "--book", required=True, help="the book's slug (output/content/<slug>/)"
    )
    p.add_argument("--output-root", default="output")
    p.add_argument("--phase", default="2", choices=sorted(PHASE_CHECKS))
    args = p.parse_args()
    return run(args.output_root, args.book, args.phase)


if __name__ == "__main__":
    sys.exit(main())

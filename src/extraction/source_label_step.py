"""Phase 3 step: stamp each bibliography record (a cited source) with its sourcing label (D8/D9).

The label comes from ``src/utils/source_labels`` (deterministic rules, no Grok). The contemporary
test needs the dates of the events a source describes: the years of the dates records mentioned in
the sub-events (else the Events) that cite it. A label set by a person (``method: manual``) is kept.
Sources no rule can classify are left unlabelled and named in ONE alert (a person classifies them).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from src.utils.observe import observe

logger = logging.getLogger(__name__)
_SAMPLE = 10

Years = Dict[Tuple[str, str], Set[int]]


def _add_years(years: Years, rec: Any) -> None:
    """Add one dates record's year under each (EventID, Sub-eventID) and (EventID, "") it
    mentions."""
    from src.utils.entity_records import mention_sub_event
    from src.utils.source_labels import year_of

    year = year_of(rec.get("date_start")) if isinstance(rec, dict) else None
    if not year:
        return
    for m in rec.get("event_mentions") or []:
        if isinstance(m, dict) and m.get("EventID"):
            eid = str(m["EventID"])
            years.setdefault((eid, mention_sub_event(m)), set()).add(year)
            years.setdefault((eid, ""), set()).add(year)


def event_years(out: Path) -> Years:
    """``{(EventID, Sub-eventID): {year}}`` and ``{(EventID, ""): {year}}`` from the dates records:
    the years the events happened in."""
    from src.utils.entity_records import is_record_file, load_record

    years: Years = {}
    directory = Path(out) / "dates"
    if not directory.is_dir():
        return years
    for f in sorted(directory.glob("*.json")):
        if is_record_file(f) and not f.is_symlink():
            _add_years(years, load_record(f, "source_labels"))
    return years


def years_cited_by(rec: Dict[str, Any], years: Years) -> Set[int]:
    """The years of the events whose sub-events (else Events) cite this record."""
    from src.utils.entity_records import mention_sub_event

    found: Set[int] = set()
    for m in rec.get("mentions") or []:
        if not isinstance(m, dict) or not m.get("EventID"):
            continue
        eid = str(m["EventID"])
        found |= years.get((eid, mention_sub_event(m)), set()) or years.get(
            (eid, ""), set()
        )
    return found


def book_labels(
    out: Path, books_of: Dict[Path, str], years: Optional[Years] = None
) -> Dict[str, Dict[str, Any]]:
    """``{book: its label object}`` for the books of these event files: the book's configured
    document type and publication year against the years of its events."""
    from src.utils.entity_records import load_record
    from src.utils.source_labels import classify_book

    years = event_years(Path(out)) if years is None else years
    per_book: Dict[str, Set[int]] = {}
    for ef, book in books_of.items():
        data = load_record(ef, "source_labels")
        event = data.get("Event") if isinstance(data, dict) else None
        found = per_book.setdefault(book, set())
        if isinstance(event, dict) and event.get("EventID"):
            found |= years.get((str(event["EventID"]), ""), set())
    return {book: classify_book(book, ys) for book, ys in per_book.items()}


def _cites(se: Dict[str, Any], found: Optional[Dict[str, Any]]) -> bool:
    """The sub-event cites a source: a footnote / endnote, or a citation (the bibliography's
    current mentions; its stored list only when the bibliography was not read)."""
    citations = found if found is not None else se.get("cited_sources")
    return bool(
        se.get("Footnote_References") or se.get("Endnote_References") or citations
    )


def _label_sub_event(
    se: Dict[str, Any],
    book_value: Optional[str],
    found: Optional[Dict[str, Any]],
) -> bool:
    """Stamp one sub-event (``found`` None = the bibliography was not read: keep its list)."""
    from src.utils.source_labels import sub_event_label

    changed = False
    if found is not None:
        listed = [
            {"BibliographyID": b, "source_label": found[b]} for b in sorted(found)
        ]
        if se.get("cited_sources") != listed:
            se["cited_sources"] = listed
            changed = True
    new = sub_event_label(book_value, _cites(se, found))
    if se.get("source_label") != new:
        se["source_label"] = new
        changed = True
    return changed


def label_event(
    event: Dict[str, Any],
    book_label: Dict[str, Any],
    cited: Dict[Tuple[str, str], Dict[str, Any]],
    bibliography_present: bool,
) -> bool:
    """Stamp the Event with its book's label and each sub-event with its own label and the
    sources it cites (``cited_sources``: BibliographyID + that source's label). True when changed.

    A sub-event of a secondary book is ``secondary_cited`` when it has a footnote, endnote or
    citation, else ``secondary_uncited``. A cited primary source is listed, not taken over: a
    sub-event cites its sources for SOME of its statements, so the sub-event as a whole keeps its
    book's label (the reader sees which sources it cites and their labels)."""
    from src.utils.source_labels import keep_manual

    changed = False
    book_label = (
        keep_manual(event.get("source_label"), book_label) if book_label else {}
    )
    if book_label and event.get("source_label") != book_label:
        event["source_label"] = book_label
        changed = True
    event_id = str(event.get("EventID") or "")
    for se in event.get("Sub-events") or []:
        if isinstance(se, dict):
            found = (
                cited.get((event_id, str(se.get("Sub-eventID") or "")), {})
                if bibliography_present
                else None
            )
            changed |= _label_sub_event(se, book_label.get("label"), found)
    return changed


def _label_one(f: Path, years: Years) -> Tuple[str, Any]:
    """Stamp one record under its lock. Returns (outcome, its label object)."""
    from src.utils.file_lock import locked_json
    from src.utils.source_labels import classify_citation, keep_manual

    with locked_json(f) as (data, save):
        if not isinstance(data, dict) or not data.get("BibliographyID"):
            return "not_record", None
        new = keep_manual(
            data.get("source_label"),
            classify_citation(data, years_cited_by(data, years)),
        )
        if data.get("source_label") == new:
            return "unchanged", new
        data["source_label"] = new
        return ("labelled" if save(data) else "write_failed"), new


def _in_book(rec: Dict[str, Any], events: Optional[Set[str]]) -> bool:
    """The record cites one of these Events (``events`` None = no book scope: every record)."""
    if events is None:
        return True
    return any(
        isinstance(m, dict) and str(m.get("EventID")) in events
        for m in rec.get("mentions") or []
    )


def label_bibliography(
    out: Path, book: Optional[str] = None, years: Optional[Years] = None
) -> int:
    """Stamp the local bibliography records (one book's citations, or all) with their source
    label. Returns how many changed. Scoped to a book, only the records that book cites are
    labelled, so a label never depends on which OTHER books happen to be synced."""
    from src.extraction.sub_event_links import known_sub_events

    directory = Path(out) / "bibliography"
    if not directory.is_dir():
        return 0
    years = event_years(Path(out)) if years is None else years
    events = set(known_sub_events(Path(out), book)) if book else None
    tally = _Tally()
    for f in _citations(directory, events):
        tally.add(f.name, *_label_safely(f, years))
    tally.report(book)
    return tally.counts.get("labelled", 0)


def _citations(directory: Path, events: Optional[Set[str]]) -> List[Path]:
    """The bibliography record files to label (only those citing ``events`` when scoped)."""
    from src.utils.entity_records import is_record_file, load_record

    return [
        f
        for f in sorted(directory.glob("*.json"))
        if is_record_file(f)
        and not f.is_symlink()
        and (events is None or _in_book(load_record(f, "source_labels") or {}, events))
    ]


def _label_safely(f: Path, years: Years) -> Tuple[str, Any]:
    """``_label_one``; one bad record is counted, never stops the rest."""
    try:
        return _label_one(f, years)
    except Exception as e:  # noqa: BLE001 - one bad record must not stop the rest
        logger.warning("labelling %s failed: %s", f.name, type(e).__name__)
        return "failed", None


class _Tally:
    """What one labelling pass did: outcomes, labels, and the records a person must classify."""

    def __init__(self) -> None:
        self.counts: Dict[str, int] = {}
        self.by_label: Dict[str, int] = {}
        self.review: Dict[str, int] = {}
        self.sample: List[str] = []
        self.failed_files: List[str] = []

    def add(self, name: str, outcome: str, got: Any) -> None:
        self.counts[outcome] = self.counts.get(outcome, 0) + 1
        if outcome in ("write_failed", "failed"):
            if len(self.failed_files) < _SAMPLE:
                self.failed_files.append(name)
            return  # nothing was stored: not counted as labelled
        if not isinstance(got, dict):
            return
        value = got.get("label") or "needs_person"
        self.by_label[value] = self.by_label.get(value, 0) + 1
        if got.get("label") is None:
            basis = str(got.get("basis") or "unknown")[:40]
            self.review[basis] = self.review.get(basis, 0) + 1
            if len(self.sample) < _SAMPLE:
                self.sample.append(name)

    def report(self, book: Optional[str]) -> None:
        from src.utils.observe import observe_error, observe_warn

        failed: Dict[str, Any] = {
            k: self.counts[k] for k in ("write_failed", "failed") if self.counts.get(k)
        }
        if failed:
            observe_error(
                "source_labels",
                "label_write_failed",
                note="these bibliography records were not labelled because the write failed: "
                "see the schema-guard alert (write_failed) or the warning naming the file "
                "(failed), fix the record, then re-run Phase 3 for the book",
                book=book or "",
                files=",".join(self.failed_files),
                **failed,
            )
        if self.review:
            per_basis: Dict[str, Any] = {
                f"review_{k}": v for k, v in self.review.items()
            }
            observe_warn(
                "source_labels",
                "sources_need_a_person",
                note="these cited sources match no labelling rule, so their facts cannot say "
                "where they came from: for each, set source_label = {label: <primary|"
                "secondary_cited|secondary_uncited|unsourced|unlocatable>, method: manual}, or "
                "fill citation.document_type / publication_date so a rule in "
                "config/source_labels.yaml applies; then re-run Phase 3 for the book",
                book=book or "",
                sample=",".join(self.sample),
                **per_basis,
            )
        summary: Dict[str, Any] = {
            f"n_{k}": v for k, v in sorted(self.by_label.items())
        }
        observe(
            "source_labels",
            "labelled",
            status="ok",
            book=book or "",
            labelled=self.counts.get("labelled", 0),
            unchanged=self.counts.get("unchanged", 0),
            **summary,
        )

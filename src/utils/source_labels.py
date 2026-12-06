"""Sourcing classification: where a fact came from (owner decisions D8/D9, 2026-12-06).

Five labels (``LABELS``). A label says where a fact came from, never whether it is accurate: the
consumer judges that. Primary vs secondary is decided by WHEN and BY WHOM a document was made, never
by its citations; cited vs uncited only splits secondary works. Rules (``config/source_labels.yaml``):

* a citation the bibliography lookup searched for and could not find -> ``unlocatable``;
* a participant's account (letter, interview, diary, memoir, manuscript) -> ``primary`` at any date
  (late memoirs count);
* a record made in the course of operations (orders, reports, memos, government documents) ->
  ``primary``, unless it is dated more than ``contemporary_years`` after the events (a person decides);
* a published work -> ``primary`` only when published within ``contemporary_years`` of the events;
  otherwise a person decides (whether it cites its sources is not known to the pipeline);
* anything else held in an archive -> ``primary``; otherwise a person decides.

Facts from a narrative book take the book's label (``books`` in the config); within a secondary
book, a sub-event with a footnote, endnote or citation is ``secondary_cited``, else
``secondary_uncited``. Facts Grok gives with no source are ``unsourced``. A label set by a person
(``method: manual``) is never overwritten. Nothing here calls Grok.

Trust note: a bibliography record's ``citation.document_type`` and dates are read from the citation
text by the bibliography extraction (Grok-assisted). A label is only as good as those fields; its
``basis`` names the rule that applied so a reader can see why.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from src.schemas._common import SOURCE_LABELS

PRIMARY = "primary"
SECONDARY_CITED = "secondary_cited"
SECONDARY_UNCITED = "secondary_uncited"
UNSOURCED = "unsourced"
UNLOCATABLE = "unlocatable"
LABELS = SOURCE_LABELS  # the five the schema declares (one definition)
SECONDARY = (
    "secondary"  # a book's label before its sub-events are split cited / uncited
)

DERIVED = "derived"
MANUAL = "manual"

CONFIG = Path(__file__).resolve().parents[2] / "config" / "source_labels.yaml"
TABLE = "config/source_labels.yaml"  # its runtime_tables name
_YEAR = re.compile(r"\b(1[89]\d\d|20\d\d)\b")


@lru_cache(maxsize=1)
def rules() -> Dict[str, Any]:
    """The classification rules (``config/source_labels.yaml``). A missing or bad file is an
    error the caller cannot work around (every label would be wrong), so it raises."""
    import yaml

    doc = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    return {
        "years": int(doc.get("contemporary_years", 3)),
        "participant": set(doc.get("participant_types") or ()),
        "record": set(doc.get("record_types") or ()),
        "published": set(doc.get("published_types") or ()),
        "books": dict(doc.get("books") or {}),
    }


def year_of(value: Any) -> Optional[int]:
    """The first plausible year in a date-like value (``1944-06-06``, ``1951``, ``June 1944``)."""
    if isinstance(value, int) and 1800 <= value <= 2099:
        return value
    m = _YEAR.search(str(value or ""))
    return int(m.group(1)) if m else None


def _within(year: Optional[int], event_years: Iterable[int]) -> Optional[bool]:
    """Made within the contemporary window of the events it describes? None = unknown.

    The events' year is the MEDIAN of the dated events (not the latest): narrative text also
    dates things outside its story ("promoted in 1950"), and one such date must not move the
    window. A book states its own span instead (``events_through`` in the config)."""
    years = sorted(y for y in event_years if y)
    if year is None or not years:
        return None
    # two-sided: a work made long BEFORE the events is not contemporary either
    return abs(year - years[(len(years) - 1) // 2]) <= rules()["years"]


def label(value: Optional[str], basis: str, method: str = DERIVED) -> Dict[str, Any]:
    """A stored ``source_label`` object (``value`` None = a person must classify it)."""
    return {"label": value, "basis": basis, "method": method}


def _by_type(dtype: str, within: Optional[bool]) -> Optional[Dict[str, Any]]:
    """The label a document TYPE decides (None when the type is not one the rules know)."""
    r = rules()
    if dtype in r["participant"]:
        return label(PRIMARY, "participant_account")
    if dtype in r["record"]:
        if within is False:
            return label(None, "record_dated_outside_window")
        return label(PRIMARY, "record" if within else "record_undated")
    if dtype in r["published"]:
        if within:
            return label(PRIMARY, "published_within_window")
        return label(
            None, "published_outside_window" if within is False else "published_undated"
        )
    return None


def classify_document(
    document_type: Optional[str],
    year: Optional[int],
    event_years: Iterable[int],
    *,
    archived: bool = False,
    not_found: bool = False,
) -> Dict[str, Any]:
    """The label of one source document from what is known about it (see the module rules)."""
    if not_found:
        return label(UNLOCATABLE, "not_found")
    by_type = _by_type(
        (document_type or "").strip().lower(), _within(year, event_years)
    )
    if by_type is not None:
        return by_type
    return (
        label(PRIMARY, "archival_holding") if archived else label(None, "unclassified")
    )


def classify_citation(
    rec: Dict[str, Any], event_years: Iterable[int]
) -> Dict[str, Any]:
    """The label of a bibliography record (a cited source)."""
    raw = rec.get("citation")
    cit: Dict[str, Any] = raw if isinstance(raw, dict) else {}
    year = year_of(cit.get("first_edition_date")) or year_of(
        cit.get("publication_date")
    )
    return classify_document(
        cit.get("document_type"),
        year,
        event_years,
        archived=rec.get("availability") == "archive"
        or bool(rec.get("archive_reference_number"))
        or rec.get("search_status") == "reference_identified",
        not_found=rec.get("search_status") == "not_found",
    )


def classify_book(book: str, event_years: Iterable[int]) -> Dict[str, Any]:
    """The label of a narrative book (``books`` in the config): ``primary``, ``secondary``, or
    None (not configured, or a person must decide)."""
    entry = rules()["books"].get(book)
    if not isinstance(entry, dict):
        return label(None, "book_not_configured")
    through = year_of(entry.get("events_through"))
    got = classify_document(
        entry.get("document_type"),
        year_of(entry.get("published")),
        [through] if through else event_years,
    )
    if got["label"] is None and got["basis"] == "published_outside_window":
        return label(SECONDARY, "published_later")
    return got


def sub_event_label(book_label: Optional[str], cited: bool) -> Optional[str]:
    """A sub-event's label from its book's label and whether it cites a source."""
    if book_label == SECONDARY:
        return SECONDARY_CITED if cited else SECONDARY_UNCITED
    return book_label


def keep_manual(stored: Any, derived: Dict[str, Any]) -> Dict[str, Any]:
    """A label set by a person is never overwritten."""
    if isinstance(stored, dict) and stored.get("method") == MANUAL:
        return stored
    return derived

"""Notes on a copy's problems (D7, owner 2026-11-25): missing pages, an illegible scan, the wrong
edition ..., so the copies of one document from different sites (the copy we hold, a NARA scan, an
archive.org copy) can be compared.

A person writes a note with ``scripts/copy_issues.py`` as a ``copynote#<note_id>`` row in the cache
table (operator credentials only: the pipeline roles cannot write ``copynote#`` rows). The row is the
note's provenance (who, when) and survives Phase 2 rebuilding the record and any run writing it.
Phase 3 puts every valid note for a record (and for the ids it absorbed) on its ``copy_issues``
(bibliography 2.36): the notes are a person's, never the pipeline's.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List, Optional

from src.schemas import ULID_REGEX
from src.schemas.bibliography_output import COPY_ISSUES as ISSUES
from src.utils.ids import new_ulid
from src.utils.observe import observe, observe_error
from src.utils.url_hygiene import scrub

logger = logging.getLogger(__name__)

PREFIX = "copynote#"
_PAGES = re.compile(r"[0-9ivxlcdmp ,.\-]{1,40}")  # "40-52", "iii, 12", "pp. 3-5"
_NOTE_CHARS = 500
MAX_NOTES = 100  # per record (the schema's maxItems)
_ON_RECORD = ("note_id", "copy", "issues", "pages", "note", "noted_by", "noted_on")


def checked_copy(copy: Any) -> str:
    """The copy a note is about: an https URL (as ``clean_url`` gives it) or the path of a copy we
    hold (``local_holdings.is_held_path``). Raises ValueError otherwise."""
    from src.enrichment.local_holdings import is_held_path
    from src.utils.url_hygiene import clean_url

    text = str(copy or "").strip()
    if is_held_path(text):
        return text
    clean = clean_url(text)
    if clean and clean.startswith("https://"):
        return clean
    raise ValueError("--copy must be an https URL or the path of a copy we hold")


def copies_of(rec: Dict[str, Any]) -> List[str]:
    """Every copy the record knows: the one we hold, its online copies, its findings."""
    urls = rec.get("resource_urls") or []
    out = [str(rec.get("download_path") or "")] + [
        u for u in urls if isinstance(u, str)
    ]
    out += _finding_urls(rec)
    return [c for i, c in enumerate(out) if c and c not in out[:i]]


def known_copies(rec: Dict[str, Any]) -> Dict[str, str]:
    """The record's copies as a note names them (``checked_copy``) -> as the record has them."""
    out: Dict[str, str] = {}
    for c in copies_of(rec):
        try:
            out.setdefault(checked_copy(c), c)
        except ValueError:
            continue
    return out


def _finding_urls(rec: Dict[str, Any]) -> List[str]:
    meta = rec.get("source_metadata")
    found = (meta.get("findings") if isinstance(meta, dict) else None) or []
    return [
        f["url"] for f in found if isinstance(f, dict) and isinstance(f.get("url"), str)
    ]


def note(
    *,
    bibliography_id: str,
    copy: str,
    issues: List[str],
    by: str,
    noted_on: str,
    pages: str = "",
    text: str = "",
) -> Dict[str, Any]:
    """A new note's row. Raises ValueError on bad input (the CLI says it)."""
    from src.enrichment.nara_pull_list import _checked_person

    who = _checked_person(bibliography_id, noted_on, by, date_flag="--noted-on")
    picked = sorted(set(issues or []))
    if not picked or any(i not in ISSUES for i in picked):
        raise ValueError(f"--issue must be one or more of {', '.join(ISSUES)}")
    if pages and not _PAGES.fullmatch(pages.strip().lower()):
        raise ValueError("--pages must look like 40-52 or iii, 12")
    return {
        "note_id": new_ulid(),
        "BibliographyID": bibliography_id,
        "copy": checked_copy(copy),
        "issues": picked,
        "pages": pages.strip() or None,
        "note": scrub(text)[:_NOTE_CHARS] or None,
        "noted_by": who,
        "noted_on": noted_on,
        "added_at": int(time.time()),
    }


def valid(row: Dict[str, Any]) -> bool:
    """A row Phase 3 may copy (data read back from the store: every field re-checked)."""
    try:
        return bool(_valid_ids(row) and _valid_issues(row) and _valid_person(row))
    except ValueError:
        return False


def _valid_ids(row: Dict[str, Any]) -> bool:
    return bool(
        ULID_REGEX.fullmatch(str(row.get("note_id") or ""))
        and ULID_REGEX.fullmatch(str(row.get("BibliographyID") or ""))
        and checked_copy(row.get("copy")) == row.get("copy")
    )


def _valid_issues(row: Dict[str, Any]) -> bool:
    issues, pages, text = row.get("issues"), row.get("pages"), row.get("note")
    return bool(
        isinstance(issues, list)
        and issues
        and all(i in ISSUES for i in issues)
        and (
            pages is None
            or (isinstance(pages, str) and _PAGES.fullmatch(pages.lower()))
        )
        and (text is None or _clean_text(text, _NOTE_CHARS))
    )


def _valid_person(row: Dict[str, Any]) -> bool:
    return bool(
        _clean_text(row.get("noted_by"), 60) and _real_date(row.get("noted_on"))
    )


def _clean_text(value: Any, cap: int) -> bool:
    """Text as the CLI writes it: scrubbed already, non-empty, within its cap."""
    return isinstance(value, str) and 0 < len(value) <= cap and scrub(value) == value


def _real_date(value: Any) -> bool:
    from datetime import date

    if not (isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def notes_by_record(
    table: Any, rows: Optional[List[Dict[str, Any]]] = None
) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    """Every valid note by BibliographyID, or None when the rows could not be read (the records
    keep the notes they have). A row that fails the checks is said, never used. ``rows``: already
    read (``operator_rows.load``)."""
    from src.utils import operator_rows

    out: Dict[str, List[Dict[str, Any]]] = {}
    try:
        for row in rows if rows is not None else operator_rows.rows(table, PREFIX):
            if valid(row):
                out.setdefault(str(row["BibliographyID"]), []).append(row)
            else:
                observe_error(  # per row; rate-limited per scope.event
                    "copy_issues",
                    "row_invalid",
                    note_id=scrub(str(row.get("note_id") or ""))[:30],
                    note="a copynote# row fails its checks and is ignored; inspect it (only "
                    "scripts/copy_issues.py writes these)",
                )
        return out
    except Exception as e:  # noqa: BLE001
        observe_error(
            "copy_issues",
            "unreadable",
            err=type(e).__name__,
            note="copy notes are not updated on the bibliography records this run (they keep "
            "the notes they had); check read access to the cache table",
        )
        return None


def apply(
    rec: Dict[str, Any], notes: Optional[Dict[str, List[Dict[str, Any]]]]
) -> bool:
    """Put the person's notes for this record (and the ids it absorbed) on ``copy_issues``, oldest
    first; a record with none has no ``copy_issues``. ``notes`` None (unreadable): left as it is.
    Returns True when the record changed."""
    if notes is None:
        return False
    want = notes_for(rec, notes)
    if want == (rec.get("copy_issues") or []):
        return False
    if want:
        rec["copy_issues"] = want
    else:
        rec.pop("copy_issues", None)
    observe(
        "copy_issues",
        "applied",
        status="ok",
        bib=str(rec.get("BibliographyID") or "")[:26],
        notes=len(want),
    )
    return True


def record_notes(
    rec: Dict[str, Any], notes: Dict[str, List[Dict[str, Any]]]
) -> List[Dict[str, Any]]:
    """Every note for the record and the ids it absorbed, oldest first (as stored)."""
    ids = [str(rec.get("BibliographyID") or "")] + [
        str(i) for i in rec.get("merged_from") or []
    ]
    return sorted(
        (n for i in ids for n in notes.get(i, [])), key=lambda n: str(n["note_id"])
    )


def notes_for(
    rec: Dict[str, Any], notes: Dict[str, List[Dict[str, Any]]]
) -> List[Dict[str, Any]]:
    """The record's notes (and those of the ids it absorbed) on copies it knows, oldest first, at
    most ``MAX_NOTES``. A note on a copy the record does not know, or past the cap, is said.
    """
    mine = record_notes(rec, notes)
    copies = known_copies(rec)
    kept = [n for n in mine if n["copy"] in copies]
    for n in (n for n in mine if n["copy"] not in copies):
        _said_once(
            "not_a_copy", n, "its copy is not one of the record's copies; remove it"
        )
    for n in kept[MAX_NOTES:]:
        _said_once(
            "over_cap", n, f"the record has more than {MAX_NOTES} notes; remove some"
        )
    return [{k: n.get(k) for k in _ON_RECORD} for n in kept[:MAX_NOTES]]


def _said_once(event: str, n: Dict[str, Any], why: str) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "copy_issues",
        event,
        key=(str(n.get("note_id")),),
        note=f"note {n.get('note_id')} is not put on its record: {why} with "
        "scripts/copy_issues.py remove --note-id",
        bib=str(n.get("BibliographyID"))[:26],
    )

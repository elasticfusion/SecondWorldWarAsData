"""Stamp a resolvable SourceSectionID onto every content event (+ its sub-events).

Provenance hardening (XChannel-8 E2E finding): the entity -> event_mentions -> EventID chain
resolved, but the content event itself carried NO back-pointer to the parsed source section —
the tie was filename-convention only (``chapter1full-event.json`` <-> ``chapter1full-parsed.json``),
not a stored ID. This closes that gap by writing ``Event.SourceSectionID`` (and the same onto each
Sub-event) so entity -> event -> SECTION is a hard, enforceable ID chain that the end-of-phase
referential-integrity validator can then resolve like any other edge.

The canonical source entity is ``out/source_section/*.json``; each record carries BOTH its
``SourceSectionID`` and the ``EventID`` of the event it was derived from. We invert that into an
``EventID -> SourceSectionID`` index and stamp it back onto the matching event. Fail-safe: a missing
index entry leaves the field null (the completeness guard reports it; it is never fatal here).
"""

import json
import logging
from pathlib import Path
from typing import Any, Dict
from src.utils.observe import observe

logger = logging.getLogger(__name__)


def _prov_failed(kind: str, exc: Exception, note: str) -> None:
    """An event->section provenance step failed: events go unstamped. One counted warning per step
    and error type."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "event_provenance",
        "step_failed",
        key=(kind, type(exc).__name__),
        step=kind,
        reason=type(exc).__name__,
        note=note,
    )


def _event_section_key(rec: Dict[str, Any]):
    """(EventID, SourceSectionID) of a source_section record, or None (skip)."""
    eid = rec.get("EventID")
    sid = rec.get("SourceSectionID")
    if isinstance(eid, str) and eid and isinstance(sid, str) and sid:
        return (eid, sid)
    return None


def _build_event_section_index(out: Path) -> Dict[str, str]:
    """Map ``EventID`` -> ``SourceSectionID`` from the committed source_section records.

    The source_section is the authoritative source entity; this is the single resolvable join from
    an event back to the section it came from (``source_sections.section_index``: both layouts; an
    unreadable record is said). Fail-safe -> {}.
    """
    from src.utils.source_sections import section_index

    try:
        return section_index(Path(out), _event_section_key, "event_provenance")
    except Exception as e:  # noqa: BLE001
        _prov_failed(
            "section_index",
            e,
            "the event->section index could not be built, so events are not stamped with their "
            "source section (no provenance); fix the error and re-run the stamping step",
        )
        return {}


def _load_event(event_file: Path):
    """(data, event_dict) from an event file. (None, None) when it cannot be parsed (counted by
    the caller as ``unreadable``: alerted); (data, None) when it is valid JSON without an
    ``Event`` object (counted as ``not_event``: not an event file, INFO only). Fail-safe.
    """
    try:
        data = json.loads(event_file.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.warning("event file %s is unreadable: %s", event_file, type(e).__name__)
        return None, None
    if not isinstance(data, dict) or not isinstance(data.get("Event"), dict):
        return data, None
    return data, data["Event"]


def _apply_sid(event: Dict[str, Any], sid: str) -> bool:
    """Set SourceSectionID on the event + each sub-event. Returns True if anything changed."""
    changed = False
    if event.get("SourceSectionID") != sid:
        event["SourceSectionID"] = sid
        changed = True
    for sub in event.get("Sub-events") or []:
        if isinstance(sub, dict) and sub.get("SourceSectionID") != sid:
            sub["SourceSectionID"] = sid
            changed = True
    return changed


def _stamp_one_event(event_file: Path, index: Dict[str, str]) -> str:
    """Stamp SourceSectionID onto one content event + its sub-events. Returns the outcome:
    ``stamped``, ``unchanged`` (already stamped), ``unreadable`` (not parseable), ``not_event``
    (valid JSON without an ``Event`` object: skipped), ``unknown_event`` (its EventID is
    not in the index: left untouched) or ``write_failed`` (the write guard refused the save).

    Resolves the owning SourceSectionID via the event's own EventID. The stamp is applied to the
    event as it is UNDER the file lock (a concurrent writer's update to the event is kept), never
    to the copy read first.
    """
    data, event = _load_event(event_file)
    if data is None:
        return "unreadable"
    if event is None:
        return "not_event"
    eid = event.get("EventID")
    sid = index.get(eid) if isinstance(eid, str) else None
    if not sid:
        return "unknown_event"
    if not _apply_sid(event, sid):
        return "unchanged"
    return "stamped" if _write_event(event_file, sid) else "write_failed"


def _write_event(event_file: Path, sid: str) -> bool:
    """Stamp ``sid`` onto the event as it is now, under the file lock, via the central guarded
    writer (schema-validated). False when nothing was saved (the guard's refusal is alerted by
    ``locked_json``)."""
    from src.utils.file_lock import locked_json

    with locked_json(event_file) as (data, save):
        event = data.get("Event") if isinstance(data, dict) else None
        if not isinstance(event, dict):
            return False  # replaced by something unusable since the first read
        if not _apply_sid(event, sid):
            return False  # a concurrent writer already stamped it
        return bool(save(data))


_PROBLEMS = ("unknown_event", "unreadable", "write_failed")


def _stamp_walk(out: Path, index: Dict[str, str]) -> Dict[str, int]:
    """Stamp every ``*-event.json`` under ``out/content`` (notes events included: they have their
    own source sections and sub-events that entities are extracted from, so their chain must reach
    the section too). One event's failure is counted, never ends the walk. Counts by outcome plus
    ``scanned`` (and ``walk_aborted`` when the directory walk itself failed)."""
    counts: Dict[str, int] = {
        "scanned": 0,
        "stamped": 0,
        "unchanged": 0,
        "not_event": 0,
    }
    counts.update({k: 0 for k in _PROBLEMS})
    try:
        for ef in (out / "content").rglob("*-event.json"):
            counts["scanned"] += 1
            try:
                outcome = _stamp_one_event(ef, index)
            except (
                Exception
            ) as e:  # noqa: BLE001 - one bad event must not skip the rest
                logger.warning("stamping %s failed: %s", ef, type(e).__name__)
                outcome = "write_failed"
            counts[outcome] += 1
    except Exception as e:  # noqa: BLE001 - stamping must never crash the phase
        logger.warning("event stamping walk stopped: %s", type(e).__name__)
        counts["walk_aborted"] = 1
    return counts


def stamp_event_source_sections(out: Path) -> int:
    """Stamp SourceSectionID onto every content event under ``out/content``.

    Returns the number of event files updated. Fail-safe end-to-end; ONE observe_error at the end
    when any event was left unstamped (counts by reason, and what to do).
    """
    out = Path(out)
    index = _build_event_section_index(out)
    if not index:
        from src.utils.observe import observe_warn

        observe_warn(
            "event_provenance",
            "no_source_sections",
            note="no source sections exist under out/source_section, so no event was stamped "
            "with a SourceSectionID: build the source sections (source-section creation), "
            "then re-run the stamping step",
        )
        return 0

    counts = _stamp_walk(out, index)
    problems: Dict[str, Any] = {
        k: counts[k] for k in (*_PROBLEMS, "walk_aborted") if counts.get(k)
    }
    if problems:
        from src.utils.observe import observe_error

        observe_error(
            "event_provenance",
            "events_unstamped",
            note="some events have NO SourceSectionID: unknown_event = its EventID is not in "
            "out/source_section (re-run source-section creation); unreadable = repair or remove "
            "the event file; write_failed = see the schema-guard alert; walk_aborted = fix the "
            "error; then re-run the stamping step",
            scanned=counts["scanned"],
            **problems,
        )
    if counts["not_event"]:
        from src.utils.observe import observe_info

        observe_info(
            "event_provenance",
            "not_event_files",
            not_event=counts["not_event"],
            note="*-event.json files without an Event object were skipped (not event records)",
        )
    observe(
        "event_provenance",
        "stamp",
        status="ok",
        scanned=counts["scanned"],
        stamped=counts["stamped"],
        index_size=len(index),
    )
    return counts["stamped"]

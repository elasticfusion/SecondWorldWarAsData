"""Reading entity records from an ``output/`` tree - the ONE definition of which files in an entity
dir are records and where a record's source mentions are. Shared by the validators
(``scripts/validate_phase2``, ``validate_phase3``, ``validate_provenance``) and the provenance
completeness audit (``src/utils/provenance_integrity``)."""

from __future__ import annotations

import logging
import threading
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from src.utils.observe import observe
from src.schemas.version_steps import LEGACY_MENTION_ID_KEYS

logger = logging.getLogger(__name__)

# Sidecars that live in entity dirs and are not schema records (indexes, reports, curated lists).
SKIP_NAMES = frozenset(
    {
        "index.json",
        ".processed_events.json",
        "duplicate_report.json",
        "not_duplicates.json",
        "related_groups_report.json",
        "surname_frequency_suggestions.json",
        "review_queue.json",
        "not_people.json",
        "not_groups.json",
        "not_related.json",
        "not_citation.json",
        "not_equipment.json",
        "coords.json",  # places/coords.json: the regenerable map coordinates cache
        "openserp_search_history.json",  # cache/: regenerable (shared search cache), not a record
    }
)
# A mention's sub-event reference: entities spell it two ways.
SUBEVENT_FIELDS = ("Sub_eventID", "Sub-eventID")


def is_record_file(f: Path) -> bool:
    """True for an entity record file; False for an index, report, curated list, lock or run state
    file (any dotfile, e.g. ``.processed_events.json`` - pathlib's glob matches dotfiles).
    """
    name = Path(f).name
    return not (name.endswith(".lock") or name in SKIP_NAMES or name.startswith("."))


def entity_files(root: Path, glob: str) -> List[Path]:
    """The record files of an entity's registry ``output_glob`` under ``root`` (the output dir)."""
    return [
        f for f in Path(root).glob(glob.replace("output/", "", 1)) if is_record_file(f)
    ]


def load_json(f: Path) -> Any:
    """The file's JSON, or None when it is missing or unreadable (an unreadable file is alerted:
    ``json_io.read_json``)."""
    from src.utils.json_io import ALERT, read_json

    return read_json(
        Path(f),
        default=None,
        on_corrupt=ALERT,
        scope="entity_records",
        note=f"{Path(f).name} cannot be read, so it is treated as missing; repair or delete the "
        "file (and its S3 copy), then re-run the step",
    )


_MISSING = object()


def read_record(f: Path) -> Any:
    """A stored record's JSON. Raises ``stop_cause.RecordCorrupt`` when the file exists but is
    not text or not JSON (the book's own data is bad: Phase 3 holds the book, owner 2026-11-18);
    an OSError (missing file, disk) is raised as is, since it is not corruption."""
    from src.utils.json_io import RAISE, read_json
    from src.utils.stop_cause import RecordCorrupt

    try:
        data = read_json(Path(f), default=_MISSING, on_corrupt=RAISE)
    except (
        UnicodeDecodeError,
        ValueError,
        RecursionError,
    ) as e:  # too deeply nested too
        raise RecordCorrupt(f, type(e).__name__) from e
    if data is _MISSING:
        raise FileNotFoundError(str(f))
    return data


# The stored records this process found corrupt (task 1.2f PART 2, owner 2026-11-18): each step
# goes on with its other records, and Phase 3 then exits EXIT_DATA_CORRUPT so the book is held for
# the operator (a retry cannot repair a record).
_corrupt: Dict[str, None] = (
    {}
)  # path -> None, in the order found (a set that keeps order)
_corrupt_lock = threading.Lock()


_CORRUPT_NOTE = (
    "A stored record cannot be read, so it was skipped and the book is held at the end of the "
    "run. Repair or delete the file (and its S3 copy), then resume the book"
)


def report_corrupt(f: Path, scope: str, error: BaseException, note: str = "") -> bool:
    """Remember a corrupt stored record (``corrupt_records()``: Phase 3 holds the book at the end
    of the run) and raise ONE ``record.corrupt`` alert per file per run, however many steps or
    writers met it. The one reporter for every reader of stored records (``load_record``,
    ``file_lock.locked_json``). Returns True when this was the first report of ``f``."""
    from src.utils.observe import observe_error

    with _corrupt_lock:
        first = str(f) not in _corrupt
        _corrupt[str(f)] = None
    if first:
        observe_error(
            "record",
            "corrupt",
            note=note or _CORRUPT_NOTE,
            file=Path(f).name,
            entity=Path(f).parent.name,
            step=scope,
            reason=str(error).rsplit(": ", 1)[-1][:60],
        )
    return first


def load_record(f: Path, scope: str, expect: type = dict) -> Any:
    """A stored record for a step to work on, or None to skip it. The ONE loader for records a
    step reads (DRY):

    * not a record file (an index, report, curated list, lock or dotfile state file:
      ``is_record_file``): None, nothing reported - those are not records and some are lists;
    * corrupt (not text, not JSON, or not a ``expect``): a loud ``record.corrupt`` alert naming
      the file (once per file per run, however many steps read it), remembered in
      ``corrupt_records()`` (Phase 3 holds the book at the end of the run), None - the step goes
      on with its other records;
    * gone (merged away mid-run): None, debug only; unreadable from disk (another OSError): an
      OBSERV warning, None. Neither is corruption.
    """
    from src.utils.stop_cause import RecordCorrupt

    if not is_record_file(Path(f)):
        return None
    try:
        data = read_record(f)
        if not isinstance(data, expect):
            raise RecordCorrupt(f, f"not a {expect.__name__}")
    except RecordCorrupt as e:
        report_corrupt(f, scope, e)
        return None
    except FileNotFoundError:
        # merged away or relocated mid-run (dedup): expected, the next run sees the corpus as is
        logger.debug("record %s gone before %s read it", Path(f).name, scope)
        return None
    except OSError as e:
        observe(
            "record",
            "unreadable",
            status="warn",
            step=scope,
            file=Path(f).name,
            err=type(e).__name__,
            note="skipped this run; check the disk / S3 sync if this repeats",
        )
        return None
    return data


def corrupt_records() -> List[str]:
    """The corrupt stored records found by ``load_record`` in this process (each once, in
    order)."""
    with _corrupt_lock:
        return list(_corrupt)


def reset_corrupt_records() -> None:
    with _corrupt_lock:
        _corrupt.clear()


def load_json_index_keys(index_file: Path) -> set:
    """The keys of a name -> file ``index.json`` (empty when missing; an unreadable one is
    alerted and read as empty - this is a lookup, nothing is written from it)."""
    from src.utils.json_io import ALERT, read_json

    data = read_json(
        Path(index_file),
        default={},
        on_corrupt=ALERT,
        scope="entity_records",
        note=f"index {Path(index_file).name} cannot be read, so its names are treated as unknown; "
        "restore it from S3 (versioned bucket), then re-run the step",
    )
    return set(data) if isinstance(data, dict) else set()


def iter_mentions(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A record's source mentions: ``event_mentions[]``; for casualties their single
    ``event_context`` (a present, real EventID - authoritative, see src/loader/load.py); for
    bibliography ``mentions[]``. ``[]`` when it has none."""
    ems = rec.get("event_mentions")
    if isinstance(ems, list) and ems:
        return ems
    ectx = rec.get("event_context")
    if isinstance(ectx, dict):
        eid = str(ectx.get("EventID", "")).strip().lower()
        if eid and eid not in ("none", "null"):
            return [ectx]
    mentions = rec.get("mentions")
    if isinstance(mentions, list) and mentions:
        return mentions
    return ems if isinstance(ems, list) else []


def mention_sub_event(m: Dict[str, Any]) -> str:
    """The sub-event a mention cites ("" when none), whichever spelling it uses."""
    for k in SUBEVENT_FIELDS:
        if m.get(k):
            return str(m[k])
    return ""


# legacy (pydantic alias) spelling -> the schema spelling of an event_mentions item
_LEGACY_MENTION_KEYS = (
    ("Sub-eventID", "Sub_eventID"),
    ("Sub-event_Name", "Sub_event_Name"),
)


def canonical_event_mention(m: Dict[str, Any]) -> Dict[str, Any]:
    """An ``event_mentions`` item with the ONE spelling of the sub-event key (``Sub_eventID``): a
    copy whose legacy ``Sub-eventID`` (e.g. a pydantic ``model_dump(by_alias=True)`` of a model
    with that alias) is renamed, value untouched (a falsy canonical value counts as absent: the
    legacy value is promoted; an equal legacy duplicate is dropped). Not for a bibliography ``mentions`` item, which
    keeps ``Sub-eventID`` (its own schema)."""
    if not any(old in m for old, _ in _LEGACY_MENTION_KEYS):
        return m
    out = dict(m)
    for legacy, canon in _LEGACY_MENTION_KEYS:
        if legacy not in out:
            continue
        if not out.get(canon):  # a falsy new value is absent: promote the old one
            out[canon] = out.pop(legacy)
        elif out[canon] == out[legacy]:
            del out[legacy]
    return out


def mention_identity(m: Dict[str, Any]) -> tuple:
    """What makes two mentions of ONE entity the same mention: the same statement in the same
    place of the source - its sub-event (unique across events; else its EventID) and its
    normalised quote. Every distinct statement is its own mention: a sub-event that names a
    person twice, or reports the weather at Omaha twice, keeps both - as does another sub-event,
    chapter or book. A mention without a quote is told apart by what it says (every field but its
    minted ids): the same statement re-applied is one mention, two different ones are two -
    dropping a real statement is worse than keeping a possible duplicate. A re-extracted chapter
    mints new Sub-eventIDs and new wording - purge it first (scripts/purge_chapter_event.py).
    """
    from src.utils.quote_match import normalize

    seid = mention_sub_event(m)
    where = ("", seid) if seid else (str(m.get("EventID") or ""), "")
    quote = normalize(m.get("original_text"))
    if not quote:
        return where + ("", _statement_fingerprint(m))
    return where + (quote, "")


# Legacy minted mention ids: stored records (dev data is not migrated, owner D38-5) may still carry
# them, and a re-applied answer got new ones, so they never tell two statements apart. A link to
# another record (``DateID``, ``PlaceID``) is content and stays in the fingerprint.
_MINTED_IDS = frozenset(LEGACY_MENTION_ID_KEYS)


def _statement_fingerprint(m: Dict[str, Any]) -> str:
    """What a quote-less mention says - every field but its minted ids - so the same statement
    re-applied (a resumed or retried chapter) is one mention, and two different ones are two.
    """
    import json

    return json.dumps(
        {k: v for k, v in canonical_event_mention(m).items() if k not in _MINTED_IDS},
        sort_keys=True,
        default=str,
    )


def citation_identity(m: Dict[str, Any]) -> tuple:
    """What makes two bibliography mentions the same citation: the same note (event, sub-event,
    note number) - or, for a note without a number, the same quoted text (else every unnumbered
    note of a sub-event would collapse into one and lose its text)."""
    from src.utils.quote_match import normalize

    number = str(m.get("reference_number") or "").strip()
    text = "" if number else normalize(m.get("verbatim_reference"))
    return (str(m.get("EventID") or ""), mention_sub_event(m), number, text)


def note_identity(m: Dict[str, Any]) -> tuple:
    """Which note of which chapter a bibliography mention cites - whatever it has been PLACED in
    (EventID / Sub-eventID) or how much of its quote it carries: (book, chapter, note number), or
    the quote for a note without a number. The shared-record merge (``record_merge``) matches a
    stored mention with ours by it, so a mention placed in its sub-event REPLACES its unplaced
    copy instead of being added beside it (2026-12-10: on S3, 1,204 USA-E-XChannel records held
    both, because whole-content matching saw two different mentions)."""
    from src.utils.quote_match import normalize

    number = str(m.get("reference_number") or "").strip().lower()
    text = "" if number else normalize(m.get("verbatim_reference"))
    return (str(m.get("book") or ""), str(m.get("chapter") or ""), number, text)


def merge_mentions(
    into: List[Dict[str, Any]], more: Any, identity=mention_identity
) -> int:
    """Append to ``into`` (in place) each mention of ``more`` it does not already hold, by
    ``identity``; a kept mention is copied as is (its quote, locator and links untouched). Returns
    how many were added. The ONE mention union of every entity merge (extraction re-runs, dedup
    auto-merge, the Dedup Review UI, bibliography reconcile)."""
    seen = {identity(m) for m in into if isinstance(m, dict)}
    added = 0
    if more is not None and not isinstance(more, list):
        _said_skipped_mentions(type(more).__name__)
        return 0
    for m in more or []:
        if not isinstance(m, dict):
            _said_skipped_mentions(type(m).__name__)
            continue
        key = identity(m)
        if key not in seen:
            into.append(m)
            seen.add(key)
            added += 1
    return added


def entity_target_for(entity_file: Path) -> str:
    """The schema-version target of the entity that OWNS this file, from its ``output/<entity>/``
    directory (the write guard's resolution). A record of ANOTHER entity must not be judged by the
    events version (that wrongly classified newer entities as 'future' and skipped their mention
    backlinks). An unknown directory falls back to the events version."""
    from src.schemas import ENTITY_SCHEMA_VERSIONS
    from src.schemas import entity_version as _entity_version
    from src.utils.file_lock import _resolve_entity_type

    try:
        resolved = _resolve_entity_type(Path(entity_file))
        if resolved in ENTITY_SCHEMA_VERSIONS:
            return _entity_version(resolved)
    except (
        Exception
    ) as e:  # noqa: BLE001 - never block a mention-add on target resolution
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "entity_records",
            "target_unresolved",
            key=(type(e).__name__,),
            error=type(e).__name__,
            note="the schema version of an entity file could not be resolved, so the events "
            "version was used to read it; fix the error (run with DEBUG logging)",
        )
    return _entity_version("events")


class MentionOutcome(str, Enum):
    """What ``add_event_mention_outcome`` did with the mention."""

    ADDED = "added"  # merged and saved
    REPEAT = "repeat"  # the same statement of the same sub-event is already stored
    SKIPPED = (
        "skipped"  # a future-schema record: nothing was read for update or written
    )
    REFUSED = "refused"  # merged, but the write guard refused the save (it alerted)


def add_event_mention_outcome(
    entity_file: Path,
    mention_fields: Union[Dict[str, Any], Callable[[Dict[str, Any]], Dict[str, Any]]],
    *,
    target: Optional[str] = None,
    before: Optional[Callable[[Dict[str, Any]], None]] = None,
    after: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Tuple[Dict[str, Any], MentionOutcome]:
    """Add one event mention to an entity file, under the file lock (the ONE mention writer of
    dates, places, weather and the batch entities), and say what happened.

    ``mention_fields`` is the mention (or a callable taking the locked record and returning it,
    for a mention built from the record). No mention id is minted (owner D38): a mention is
    identified by where it is (EventID + Sub_eventID) and what it says (``mention_identity``).
    The record is read under its own entity's schema contract (``target``, default: the entity
    that owns the file's directory): a FUTURE-schema record is skipped (alerted here, as nothing
    was written), an older one merged. The mention is added by the ONE mention rule
    (``merge_mentions``): the same statement of the same sub-event is a repeat and is not added.
    ``before(data)`` runs on the record before the merge; ``after(data)`` runs only when the
    mention was added, before the save.

    Returns ``(record, outcome)``: the record as read under the lock (with the mention when it
    was merged) and a ``MentionOutcome``. REFUSED is alerted by the write guard.
    """
    from src.schemas.schema_contract import read_for_update
    from src.utils.file_lock import locked_json

    entity_file = Path(entity_file)
    with locked_json(entity_file) as (data, save):
        data, skip = read_for_update(
            data, target or entity_target_for(entity_file), logger, entity_file.name
        )
        if skip:
            _said_future_record(entity_file)
            return data, MentionOutcome.SKIPPED
        if before:
            before(data)
        fields = mention_fields(data) if callable(mention_fields) else mention_fields
        mention = dict(fields)
        if not merge_mentions(data.setdefault("event_mentions", []), [mention]):
            return data, MentionOutcome.REPEAT
        if after:
            after(data)
        saved = bool(save(data))
        return data, MentionOutcome.ADDED if saved else MentionOutcome.REFUSED


def _said_future_record(entity_file: Path) -> None:
    """A mention not written because the record's schema is newer than this code's."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "entity_records",
        "mention_skipped_future_schema",
        key=(entity_file.parent.name,),
        dir=entity_file.parent.name,
        file=entity_file.name,
        note="an event mention was not written because the record's schema is NEWER than this "
        "code, so the entity is not linked to the sub-event: deploy the code that matches the "
        "data (or fix the record's _schema_version), then re-run the phase",
    )


def add_event_mention(
    entity_file: Path,
    mention_fields: Union[Dict[str, Any], Callable[[Dict[str, Any]], Dict[str, Any]]],
    *,
    target: Optional[str] = None,
    before: Optional[Callable[[Dict[str, Any]], None]] = None,
    after: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Tuple[Dict[str, Any], bool]:
    """``add_event_mention_outcome`` reduced to ``(record, added)``: whether the mention was
    added and saved (False: a future-schema record, a repeat, or a write-guard refusal). Callers
    that must tell those apart use ``add_event_mention_outcome``."""
    data, outcome = add_event_mention_outcome(
        entity_file,
        mention_fields,
        target=target,
        before=before,
        after=after,
    )
    return data, outcome is MentionOutcome.ADDED


def map_mention_identity(m: Dict[str, Any]) -> tuple:
    """One map-mention is one feature of one map (``map_mentions`` on places, people_groups and
    dates; D23)."""
    return (str(m.get("MapID") or ""), str(m.get("MapFeatureID") or ""))


def merge_map_mentions(primary: Dict[str, Any], secondary: Dict[str, Any]) -> int:
    """Union the secondary record's ``map_mentions`` into the primary's (in place; the same one
    mention union as ``event_mentions``, keyed by map and feature). Returns how many were added.
    """
    more = secondary.get("map_mentions")
    if not more:
        return 0
    into = primary.get("map_mentions")
    into = list(into) if isinstance(into, list) else []
    added = merge_mentions(into, more, map_mention_identity)
    primary["map_mentions"] = into
    return added


def image_identity(img: Any) -> Any:
    """What makes two ``images[]`` entries one photo: its checksum (the same bytes from another
    site), else its URL. None for an entry that is neither (not merged: kept as it is).
    """
    if not isinstance(img, dict):
        return None
    return img.get("sha256") or img.get("url") or None


def _fill_missing_fields(kept: Dict[str, Any], dup: Any) -> None:
    """Give the kept ``images[]`` entry the fields its duplicate has and it lacks."""
    if isinstance(dup, dict):
        for k, v in dup.items():
            if v is not None and kept.get(k) is None:
                kept[k] = v


def merge_images(
    primary: Dict[str, Any], secondary: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Union the secondary record's ``images`` into the primary's (in place). A duplicate merge
    deletes the secondary, so a photo only it held would otherwise lose its record while its file
    stays (an orphan). An entry the primary holds already (same checksum or URL) is kept, and takes
    the fields the secondary's copy has and it lacks (never overwriting one), so the secondary's
    provenance is not dropped with its file. Returns the entries added (not the completed ones).
    """
    more = secondary.get("images")
    if not isinstance(more, list) or not more:
        return []
    into = primary.get("images")
    into = list(into) if isinstance(into, list) else []
    have = {image_identity(i): i for i in into if image_identity(i) is not None}
    added: List[Dict[str, Any]] = []
    for img in more:
        ident = image_identity(img)
        if ident is not None and ident in have:
            _fill_missing_fields(have[ident], img)
            continue
        into.append(img)
        added.append(img)
        if ident is not None:
            have[ident] = img
    primary["images"] = into
    return added


def _said_skipped_mentions(kind: str) -> None:
    """A mention list (or entry) that is not one is never merged silently (owner 2026-11-25,
    D2-7): counted, warned on the first and every 25th."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "entity_records",
        "mention_skipped",
        key=(kind,),
        kind=kind,
        note="a mention list or entry that is not an object was not merged, so its mentions are "
        "not on the merged record: find the record with the wrong shape (bring_forward reports it "
        "as schema.not_usable) and fix it, then re-run the merge",
    )


def set_alt_title(record: Dict[str, Any], value: Any) -> None:
    """A bibliography record's alt_title, in BOTH places it lives (top level and citation): the
    write guard rejects a record whose two copies differ (file_lock._bibliography_alt_title_ok),
    so setting only one lost the whole write (2026-11-14: reconcile merges of 4 citations).
    """
    citation = record.get("citation")
    if not isinstance(citation, dict):
        citation = record["citation"] = {}
    record["alt_title"] = value
    citation["alt_title"] = value


# Entities whose ``enrichment_status == "enriched"`` means a DESCRIPTIVE external-source
# enrichment, so a source link is expected (validate_phase3 P3-A5, validate_provenance P3-A1).
ENRICHED_ENTITIES = ("people", "people_groups", "equipment")


def is_enriched(rec: Dict[str, Any]) -> bool:
    return str(rec.get("enrichment_status", "")).strip() == "enriched"


# Fields that signal an external-source LINK; checked at top level and inside biographical_profile.
LINK_FIELDS = ("wikipedia_url", "grokipedia_url", "source_url", "archive_url")


def _dict(v: Any) -> Dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _any_link(d: Dict[str, Any]) -> bool:
    return any(d.get(k) for k in LINK_FIELDS)


def _any_entry_with(items: Any, *keys: str) -> bool:
    """A list holding at least one dict with a non-empty value under one of ``keys``."""
    return isinstance(items, list) and any(
        isinstance(i, dict) and any(i.get(k) for k in keys) for i in items
    )


def has_source_link(rec: Dict[str, Any]) -> bool:
    """The record names where its enrichment came from. The ONE attribution predicate
    (validate_phase3 P3-A5, validate_provenance P3-A1). A source is any of:

    * a wiki/grok/archive/source URL at the top level or in ``biographical_profile``;
    * a biography's ``biography_sources[].page`` (a biography built from sources lists each);
    * equipment's ``external_data`` URL or ``additional_sources[].url`` (its schema forbids a
      top-level URL);
    * ``resource_urls``;
    * a structured enrichment's ``enrichment_data._source.type`` (e.g. groups via the Grok
      group_enrichment prompt: {type, query, retrieved_at} - traceable attribution).
    """
    bp, ext = _dict(rec.get("biographical_profile")), _dict(rec.get("external_data"))
    source = _dict(_dict(rec.get("enrichment_data")).get("_source"))
    return bool(
        _any_link(rec)
        or _any_link(bp)
        or _any_entry_with(bp.get("biography_sources"), "page", "url")
        or _any_link(ext)
        or _any_entry_with(ext.get("additional_sources"), "url")
        or (isinstance(rec.get("resource_urls"), list) and rec.get("resource_urls"))
        or source.get("type")
    )

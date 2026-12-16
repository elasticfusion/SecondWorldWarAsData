"""Shared entity-extraction helpers — single source of truth for logic that was copy-pasted across
the per-entity extractors (people, people_groups, places, dates, weather_central).

Book/author/series provenance is stamped onto every extracted entity from the source document's
``-parsed.json`` sibling. Five extractors each hand-rolled this load with DIVERGENT guards (falsy
``if not parsed_data`` / no guard at all / the safe ``isinstance(dict)`` check), so a non-dict or
empty parsed file was handled three different ways — and a fix to one never reached the others.
This module is the one loader they all delegate to, with the SAFE guard.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional, Tuple

from src.utils.entity_index import EntityIndexIncomplete
from src.utils.stop_cause import RecordCorrupt
from src.utils.observe import observe_info, observe_warn


def parsed_sibling(event_file: Path) -> Path:
    """Derive the ``-parsed.json`` sibling of an ``-event.json`` file (same directory)."""
    return event_file.parent / event_file.name.replace("-event.json", "-parsed.json")


def load_book_metadata(parsed_file: Optional[Path]) -> Tuple[str, str, str]:
    """Load ``(book, author, series)`` provenance from a ``-parsed.json`` file.

    Returns empty strings when the file is absent/empty/malformed (the caller fails loud on empty
    provenance). Uses the SAFE ``isinstance(dict)`` guard so a parsed file that is a list/scalar/
    null does not raise — the single consistent behavior for all entity extractors.
    """
    if not parsed_file or not parsed_file.exists():
        return "", "", ""
    with open(parsed_file, "r", encoding="utf-8") as f:
        parsed_data = json.load(f)
    if not isinstance(parsed_data, dict):
        return "", "", ""
    return (
        parsed_data.get("book", ""),
        parsed_data.get("author", ""),
        parsed_data.get("series", ""),
    )


def require_book_provenance(book: str, author: str, entity: str, source: str) -> None:
    """The ONE provenance check for the per-entity extractors (weather, dates, places, groups).

    ``book`` is required: it is the provenance key every record is traced and audited by
    (provenance_integrity), so a record without it cannot be cited - raise ValueError.

    An empty ``author`` is NOT a reason to drop the entity: the records keep ``author: ""`` (as the
    batch path always has) and one actionable alert per book says how to fill it. Raising here lost
    ALL weather of XChannel-8 (2026-11-07) although the chapter describes the sea state, wind and
    tide throughout.
    """
    if not book:
        raise ValueError(
            f"Missing required book metadata for {entity} ({source}): book={book!r}"
        )
    if not author:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "metadata",
            "author_missing",
            key=(book,),
            every=10**9,
            note=(
                "the chapter metadata has no author, so this book's records carry an empty "
                "author in their provenance; fill author (and series/license) in the chapter's "
                "-meta.yaml and re-run Phase 1 for the book"
            ),
            book=book,
            entity=entity,
        )


class EntityFileCorrupt(RecordCorrupt, EntityIndexIncomplete):
    """An entity's index or processed-events registry cannot be read. A ``RecordCorrupt``: the
    book is held (phase 2 re-raises it past its per-event handlers; Phase 3 holds the book at the
    end of the run), and an ``EntityIndexIncomplete``: no step may go on with an empty index.
    """


def _unreadable(path: Path, scope: str, error: BaseException, note: str):
    """Report an unreadable index/registry ONCE per file (``entity_records.report_corrupt``: the
    book is held at the end of the run) and return the exception to raise."""
    from src.utils.entity_records import report_corrupt

    report_corrupt(path, scope, error, note=note)
    return EntityFileCorrupt(path, f"{type(error).__name__}: unreadable")


def load_json_index(index_file: Path, entity_type: Optional[str] = None) -> dict:
    """Load a name -> file ``index.json`` into a dict (``{}`` when there is none yet).

    The ONE index reader of the entity extractors. An unreadable index (not JSON, not an object,
    a disk error) is alerted ONCE per file and raises ``EntityFileCorrupt`` (a ``RecordCorrupt``:
    the book is held): starting it empty would create every existing entity of this type again as
    a duplicate with a new ULID.
    """
    from src.utils.json_io import RAISE, read_json

    entity = entity_type or index_file.parent.name
    try:
        index = read_json(index_file, default={}, on_corrupt=RAISE)
        if not isinstance(index, dict):
            raise ValueError("the index is not a JSON object")
        return index
    except (OSError, ValueError) as e:  # JSON and UTF-8 decode errors are ValueErrors
        raise _unreadable(
            index_file,
            f"{entity}_index",
            e,
            f"the {entity} index is unreadable, so extraction of {entity} is stopped and the "
            f"book is held (an empty index would duplicate every existing entity); restore "
            f"{index_file.name} from S3 (versioned) or a backup, then resume the book",
        ) from e


class IndexWriteVerifyFailed(EntityFileCorrupt):
    """An index write was refused, or what is on disk after it does not hold the written entries.
    A caller must not carry on as if the entities were indexed: the book is held."""


def _verify_index_on_disk(index_file: Path, delta: dict) -> Optional[str]:
    """Read ``index_file`` back; return why it does not hold every ``delta`` entry (None = valid)."""
    try:
        on_disk = json.loads(index_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:  # JSON and UTF-8 decode errors are ValueErrors
        return f"it cannot be read back ({type(e).__name__})"
    if not isinstance(on_disk, dict):
        return f"it is not a JSON object (it is a {type(on_disk).__name__})"
    # what json wrote is what must read back: tuples become lists, non-str keys become str
    expected = json.loads(json.dumps(delta))
    bad = [k for k, v in expected.items() if k not in on_disk or on_disk[k] != v]
    if bad:
        return f"{len(bad)} written entries are missing or differ (first: {bad[0]!r})"
    return None


def _index_write_failed(index_file: Path, why: str) -> IndexWriteVerifyFailed:
    from src.utils.observe import observe_error

    observe_error(
        "index",
        "write_verify_failed",
        file=index_file.name,
        entity=index_file.parent.name,
        why=why,
        note=f"{index_file.parent.name}/{index_file.name} failed its read-back check after a "
        f"write ({why}), so the book is held rather than continue with an index that does not "
        "match the records. Restore the index from its last S3 version "
        "(output/<entity>/index.json is versioned) or rebuild it from the records, then resume "
        "the book",
    )
    return IndexWriteVerifyFailed(index_file, why)


def _merge_delta(disk_index: dict, delta: dict) -> bool:
    """Set the ``delta`` entries on ``disk_index`` in place; True when any differed."""
    changed = False
    for k, v in delta.items():
        if disk_index.get(k) != v:
            disk_index[k] = v
            changed = True
    return changed


def persist_index(index_file: Path, index: dict, base: Optional[dict] = None) -> None:
    """Merge what this caller added or changed into the authoritative on-disk index under the file
    lock - never a full overwrite (which would clobber a concurrent writer's entries). The ONE
    index writer of the entity extractors.

    ``base`` is the snapshot ``index`` was loaded as (``dict(index)`` right after
    ``load_json_index``): only the keys ADDED or whose value CHANGED since then are written, so a
    dedup rename/delete made on disk while the caller worked (Grok calls take minutes) is not
    undone by the stale entries the caller still holds. Without ``base`` every entry is written
    (a caller that built the whole index itself).

    After every write the file is read back under the same lock and must parse, be an object and
    hold every written entry; otherwise (or when the save is refused) ``observe_error`` fires and
    ``IndexWriteVerifyFailed`` (an ``EntityFileCorrupt``: the book is held) is raised.
    """
    from src.utils.file_lock import locked_json

    delta = (
        index
        if base is None
        else {k: v for k, v in index.items() if k not in base or base[k] != v}
    )
    with locked_json(index_file) as (disk_index, save):
        if not isinstance(disk_index, dict):
            raise _index_write_failed(
                index_file,
                f"the index on disk is a {type(disk_index).__name__}, not a JSON object",
            )
        if not _merge_delta(disk_index, delta):
            return
        if not save(disk_index):
            raise _index_write_failed(index_file, "the write guard refused the save")
        why = _verify_index_on_disk(index_file, delta)
        if why:
            raise _index_write_failed(index_file, why)


PROCESSED_REGISTRY = ".processed_events.json"


def load_processed_registry(entity_dir: Path, entity: str) -> dict:
    """The entity's processed-events registry (``{}`` when there is none yet). An unreadable one
    is alerted ONCE per file and raises ``EntityFileCorrupt`` (a ``RecordCorrupt``: the book is
    held): reading it as empty would re-extract every event of the entity (paid Grok calls
    repeat)."""
    from src.utils.json_io import RAISE, read_json

    reg = entity_dir / PROCESSED_REGISTRY
    try:
        data = read_json(reg, default={}, on_corrupt=RAISE)
        if not isinstance(data, dict):
            raise ValueError("the registry is not a JSON object")
        return data
    except (OSError, ValueError) as e:
        raise _unreadable(
            reg,
            f"{entity}_registry",
            e,
            f"{reg.name} in {entity_dir.name} cannot be read, so {entity} is not extracted and "
            "the book is held (an empty registry would repeat every paid call). Restore it from "
            f"S3 (versioned), then resume the book; deleting it re-extracts every event's "
            f"{entity} (paid calls repeat)",
        ) from e


def event_registry_key(event_file: Path) -> str:
    """The location-independent processed-registry key of an event file: ``<book_slug>/<name>``.

    The slug is the file's book folder (``book_slug.chapter_file_book``, the only derivation). A
    file whose folder is no safe slug has no stable key: it is alerted (rename the book folder)
    and keyed by its resolved path, so it can never collide with another book's file.
    """
    from src.ingestion.book_slug import chapter_file_book

    event_file = Path(event_file)
    slug = chapter_file_book(event_file.resolve())
    if slug:
        return f"{slug}/{event_file.name}"
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "registry",
        "event_key_no_book_slug",
        key=(event_file.parent.name,),
        note="the event file's folder is not a safe book slug, so its processed-registry key is "
        "its absolute path (not portable between machines); rename the book folder to a safe slug",
        file=event_file.name,
    )
    return str(event_file.resolve())


def is_event_processed(processed: dict, event_file: Path, *, per_book: bool) -> bool:
    """Whether ``event_file`` is in the registry ``processed``. A legacy bare-name entry (the key
    before ``<book_slug>/<name>``) counts ONLY when the registry is per-book: in a registry shared
    across books ``chapter1-event.json`` belongs to an unknown book, so it is not trusted (alerted
    once, counted: the event is re-processed once and re-keyed)."""
    if event_registry_key(event_file) in processed:
        return True
    name = Path(event_file).name
    if name not in processed:
        return False
    if per_book:
        return True
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "registry",
        "legacy_bare_name_not_trusted",
        key=(name,),
        note="a shared processed registry holds a bare-name entry that may belong to another "
        "book, so the event is re-processed once and re-keyed as <book_slug>/<name>; Grok "
        "answers are cached by prompt, so this re-pays only if that cache entry has expired",
        file=name,
    )
    return False


def save_processed_registry(entity_dir: Path, entity: str, updates: dict) -> bool:
    """Merge ``updates`` into the entity's processed-events registry under the file lock (a
    concurrent writer's entries are kept). A write that fails is alerted (the events are extracted
    again next run) and returns False."""
    from src.utils.file_lock import locked_json
    from src.utils.observe import observe_error

    reg = entity_dir / PROCESSED_REGISTRY
    try:
        with locked_json(reg) as (data, save):
            if not isinstance(data, dict):
                data = {}
            data.update(updates)
            return bool(save(data))
    except OSError as e:
        observe_error(
            entity,
            "processed_registry_write_failed",
            note=f"the {entity} processed registry could not be written, so these events' "
            f"{entity} will be extracted (and paid for) again next run; check disk space and "
            f"permissions on {entity_dir.name}",
            err=type(e).__name__,
        )
        return False


def build_image_entry(
    url: str,
    caption: str,
    book: str,
    source_section_id: Optional[str],
    extra: Optional[dict] = None,
) -> dict:
    """Construct a schema-valid entity image entry with durable ULID attribution.

    Shared by the image->person and image->place linkers (byte-identical): {url, title (caption
    capped 300), source "document:<book>" or "document"} plus an optional SourceSectionID for
    durable provenance attribution.
    """
    entry: dict = {
        "url": url,
        "title": caption[:300],
        "source": f"document:{book}" if book else "document",
    }
    if source_section_id:
        entry["SourceSectionID"] = source_section_id  # durable ULID attribution
    if extra:  # e.g. a book figure's ImageID, stored path, licence and its evidence
        entry.update({k: v for k, v in extra.items() if v is not None})
    return entry


def _complete_entry(have: dict, extra: Optional[dict]) -> bool:
    """Give an entry linked before ``extra`` existed what it lacks (never overwriting a value);
    True when something was added."""
    missing = {
        k: v for k, v in (extra or {}).items() if v is not None and have.get(k) is None
    }
    have.update(missing)
    return bool(missing)


def _upserted_images(
    rec: dict,
    url: str,
    caption: str,
    book: str,
    source_section_id: Optional[str],
    extra: Optional[dict],
) -> Optional[list]:
    """The record's ``images`` with the entry for ``url`` added (or completed from ``extra``), or
    None when it is linked already and has everything."""
    images = rec.get("images")
    if not isinstance(images, list):
        images = []
    have = next(
        (e for e in images if isinstance(e, dict) and e.get("url") == url), None
    )
    if have is None:
        images.append(build_image_entry(url, caption, book, source_section_id, extra))
    elif not _complete_entry(have, extra):
        return None
    return images


def append_entity_image(
    entity_file: Path,
    entity: str,
    url: str,
    caption: str,
    book: str,
    source_section_id: Optional[str] = None,
    extra: Optional[dict] = None,
) -> bool:
    """Append a document-sourced image entry ({url,title,source,SourceSectionID}; dedup by url)
    to an entity record's images[] under a LOCKED read-modify-write, so a concurrent linker (or
    enrich_biographies, which also appends images[]) cannot lose-update it. ``locked_json``'s
    save runs the central write guard (validated as the entity of the path). ``entity`` names
    the log scope (``image_person``/``image_place``). True iff written; a failure raises for the
    caller to report (each linker has its own counted alert)."""
    from src.utils.file_lock import locked_json

    with locked_json(entity_file) as (rec, save):
        if not isinstance(rec, dict) or not rec:
            return False  # missing/non-dict record: nothing to append to
        images = _upserted_images(rec, url, caption, book, source_section_id, extra)
        if images is None:
            return False  # already linked (dedup by url) and nothing to add
        rec["images"] = images
        if not save(rec):
            observe_warn(
                entity,
                "write_blocked",
                file=entity_file.name,
                note="the schema guard refused the write; fix the record so it validates",
            )
            return False
    observe_info(
        entity,
        "linked",
        file=entity_file.stem,
        book=book,
        source_section=source_section_id or "-",
    )
    return True


def _is_ordinary_item_error(e: BaseException) -> bool:
    """True for a per-item error that is best-effort; False for run-stops (NicknameTableError, the
    GrokModelUnavailable family and other BaseException) that must hold the step."""
    from src.dedup.unit_key import NicknameTableError

    return isinstance(e, Exception) and not isinstance(e, NicknameTableError)


def _warn_item_failed(noun: str, stem: str, e: BaseException) -> None:
    """One counted, actionable alert per (noun, error type), not per item."""
    from src.utils.observe import observe_warn_counted

    # the counted alert speaks on the 1st and every 25th failure; each item is still named here
    logging.getLogger(__name__).warning(
        "%s enrichment failed for %s: %s", noun, stem, str(e)[:160]
    )
    observe_warn_counted(
        "enrichment",
        "item_failed",
        key=(noun, type(e).__name__),
        note="an item failed to enrich and was skipped; fix the error named and re-run the "
        "enrichment step (processed items are not redone)",
        noun=noun,
        item=stem,
        err=str(e)[:160],
    )


def _log_progress(log, noun: str, processed: int, total: int, enriched: int) -> None:
    if processed % 10 == 0 or processed == total:
        log.info(
            "  %ss progress: %d/%d done (%d enriched)",
            noun.capitalize(),
            processed,
            total,
            enriched,
        )


def drain_enrichment_futures(futures, total: int, noun: str) -> int:
    """Drain a {future: file} map of enrichment futures, counting successes and logging progress
    every 10 (and at the end). Returns the enriched count.

    Shared by enrich_groups / enrich_places: the loop is identical apart from the log noun (e.g.
    "group"/"Groups", "place"/"Places"). ``noun`` is the singular label used in both the per-failure
    warning and the capitalized progress line.
    """
    import logging as _logging
    from concurrent.futures import as_completed

    from src.grok_client import BatchModeCollecting
    from src.utils.batch_pending import Pending

    log = _logging.getLogger(__name__)
    enriched = 0
    processed = 0
    pending = (
        Pending()
    )  # batch rounds: every item queues its request, the step raises once
    stop: Optional[BaseException] = None  # first run-stop: re-raised after the drain
    for future in as_completed(futures):
        processed += 1
        if future.cancelled():
            continue  # never ran (cancelled after a run-stop): not a failed item
        try:
            if future.result():
                enriched += 1
        except BatchModeCollecting as e:
            pending.note(e)
        except (
            BaseException
        ) as e:  # noqa: BLE001 - classified below; run-stops re-raise
            if _is_ordinary_item_error(e):
                _warn_item_failed(noun, futures[future].stem, e)
            elif stop is None:
                # NicknameTableError / GrokModelUnavailable family / KeyboardInterrupt: the step
                # must hold and retry, never report success. Cancel not-yet-started work.
                stop = e
                for other in futures:
                    other.cancel()
        _log_progress(log, noun, processed, total, enriched)
    if stop is not None:
        raise stop
    pending.raise_if_queued()
    return enriched


def render_source_markdown(
    text: str,
    title: str,
    source_url: str,
    *,
    default_title: str,
    source_label: str,
    max_chars: int = 8000,
) -> str:
    """Render an already-extracted vision ``text`` into a RAW markdown SOURCE body (the same kind of
    content a book chapter supplies to Phase-1 parse). Returns "" if ``text`` is empty.

    Shared by the chart + map source adapters (identical layout): ``## <title>`` + optional
    ``(Source <label>: <url>)`` + the body capped at ``max_chars``. Each adapter keeps its own
    vision-depicted text renderer and passes the result in; only the default title + source label
    differ ("WWII command chart"/"chart" vs "WWII map"/"map").
    """
    if not text:
        return ""
    heading = (title or default_title).strip()
    lines = [f"## {heading}", ""]
    if source_url:
        lines.append(f"(Source {source_label}: {source_url})")
        lines.append("")
    lines.append(text[:max_chars])
    return "\n".join(lines).rstrip() + "\n"

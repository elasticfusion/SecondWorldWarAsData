"""One record per stored photo file, linked both ways with the entities it depicts (owner finding D).

``output/photos/files/<sha256>.<ext>`` is the bytes; ``output/photos/records/<sha256>.json`` is
everything known about them: the source page and image URL, the licence and its evidence, the vision
verdict, the period flag, the kept page's checksum, and ``depicts`` - every entity the photo is of
(``PersonID`` / ``GroupID`` / ``PlaceID`` / ``EquipmentID``, the name as the caption gave it, and its
left-to-right ``position`` in a group shot). An entity's ``images[]`` entry points the other way:
``sha256`` + ``local_path`` (and ``PhotoID``).

The record is keyed by the checksum, so a photo found for a second entity updates ONE record
(``depicts`` grows; the first writer's provenance is kept). It is validated against
``photo_fields.PHOTO_RECORD_SCHEMA`` before it is written, and written through ``Storage.write_json``
(the central guard: it settles the entity from the path's parent directory, which is not an entity
directory, so the record is passed through after this module's own schema check). Every
read-modify-write of a record runs under a lock: a per-process thread lock and, on S3, the shared
``record_lock`` row of the record's key (DynamoDB conditional put, ``src/utils/record_lock``), so
the ECS tasks of different books cannot overwrite each other's ``depicts`` /
``sources`` items. A lock that cannot be taken is an error naming the file; the entity's own
``images[]`` is the other direction and is never lost.

Failure is never silent: a record that cannot be written is an error naming the file.
"""

from __future__ import annotations

import datetime as _dt
import json
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple, cast

from src.schemas.photo_fields import SHA256_TAGGED
from src.utils.observe import observe, observe_error

RECORDS_PATH = "output/photos/records"
_LOCAL_DIR = Path(RECORDS_PATH)
_SHA = SHA256_TAGGED
_LOCK = threading.Lock()
# entity directory -> the id field a ``depicts`` item names it by
ID_FIELDS = {
    "people": "PersonID",
    "people_groups": "GroupID",
    "places": "PlaceID",
    "equipment": "EquipmentID",
}
_ID_FIELD_NAMES = tuple(ID_FIELDS.values())


@contextmanager
def _locked(name: str) -> Iterator[None]:
    """One writer at a time for the record ``name``: this process's threads (``_LOCK``) and, when
    the records are on S3, every other process (``record_lock`` on the record's key)."""
    from src.utils.storage import S3Storage

    with _LOCK:
        if not isinstance(_store(), S3Storage):
            yield
            return
        from src.utils.aws_clients import get_dynamo_table
        from src.utils.record_lock import record_lock

        with record_lock(get_dynamo_table(), f"{RECORDS_PATH}/{name}"):
            yield


def _lock_failed(name: str, e: BaseException) -> None:
    observe_error(
        "photo_records",
        "lock_failed",
        sha=name[:16],
        err=type(e).__name__,
        note="the photo record's lock could not be taken, so the record was not changed (the "
        "photo is attached to its entity without it). Check dynamodb:PutItem/DeleteItem on "
        "reclock# rows for this task's role and that no task holds the lock; "
        "scripts/photo_orphans.py lists files without a record",
    )


def record_name(sha256: str) -> Optional[str]:
    """``<hex>.json`` for a tagged checksum, or None when it is malformed."""
    m = _SHA.fullmatch(sha256 or "")
    return f"{m.group(1)}.json" if m else None


def depicts_item(
    entity_type: str,
    entity_id: str,
    name_as_captioned: Optional[str] = None,
    position: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """One ``depicts`` item for an entity directory name (``people`` ...) and its ULID; None when
    the entity type has no photo id field."""
    field = ID_FIELDS.get(entity_type)
    if not field or not entity_id:
        return None
    return {
        field: entity_id,
        "name_as_captioned": name_as_captioned or None,
        "position": position,
    }


def depicts_from_key(entity_key: str, name: Optional[str]) -> List[Dict[str, Any]]:
    """``depicts`` for a ``<type>#<ULID>`` verdict key (web photos: the entity searched for)."""
    kind, _, ident = (entity_key or "").partition("#")
    item = depicts_item(kind, ident, name)
    return [item] if item else []


def _identity(item: Dict[str, Any]) -> Any:
    for f in _ID_FIELD_NAMES:
        if item.get(f):
            return (f, item[f])
    return None


def _fill_missing(have: Dict[str, Any], item: Dict[str, Any]) -> None:
    """A listed item takes the position / name a later writer knows and it lacks."""
    for k in ("position", "name_as_captioned"):
        if have.get(k) is None and item.get(k) is not None:
            have[k] = item[k]


def merge_depicts(
    old: Iterable[Dict[str, Any]], new: Iterable[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """``old`` plus the ``new`` items whose entity is not listed yet; an item listed without a
    position takes the position a later writer knows."""
    out: List[Dict[str, Any]] = [dict(i) for i in old if isinstance(i, dict)]
    by_id = {_identity(i): i for i in out if _identity(i)}
    for item in new:
        ident = _identity(item)
        if ident is None:
            continue
        if ident in by_id:
            _fill_missing(by_id[ident], item)
        else:
            out.append(dict(item))
            by_id[ident] = out[-1]
    return out


def _store() -> Any:
    from src.utils.find_pages import data_bucket_storage

    return data_bucket_storage(RECORDS_PATH, _LOCAL_DIR)


def _validator() -> Any:
    from jsonschema import Draft7Validator

    from src.schemas.photo_fields import PHOTO_RECORD_SCHEMA

    return Draft7Validator(PHOTO_RECORD_SCHEMA)


class RecordUnreadable(Exception):
    """A photo record that EXISTS could not be read (a transient S3 error, bad JSON). Said once by
    ``read_record``; callers treat it as a failure: nothing is written over the record and a queued
    move stays queued."""


def _failed(name: str, e: BaseException) -> None:
    """Say a failed record operation unless ``read_record`` already did."""
    if not isinstance(e, RecordUnreadable):
        _lock_failed(name, e)


def read_record(sha256: str) -> Optional[Dict[str, Any]]:
    """The stored record of a photo; None when it has none (absent). Raises ``RecordUnreadable``
    (after saying it) when it exists but cannot be read."""
    name = record_name(sha256)
    if not name:
        return None
    store = _store()
    try:
        if not store.exists(name):
            return None
        data = store.read_json(name)
        if not isinstance(data, dict):
            raise ValueError("record is not a JSON object")
        return data
    except Exception as e:  # noqa: BLE001 - said; the caller must not write over it
        observe_error(
            "photo_records",
            "read_failed",
            err=type(e).__name__,
            sha=sha256[:20],
            note="a photo record exists but could not be read, so it was left unchanged and "
            "any queued move for it stays queued. Check s3:GetObject on "
            "output/photos/records/ in the data bucket and the record's JSON",
        )
        raise RecordUnreadable(name) from e


# a later finder only replaces a licence of these bases, and only by a stronger one
_WEAK_BASES = ("unknown", "wikimedia_unstated")
_BASIS_RANK = {
    "unknown": 0,
    "wikimedia_unstated": 1,
    "us_archive": 2,
    "wikimedia": 3,
    "book": 3,
    "us_government": 4,
}
_SOURCE_KEYS = ("url", "source_page_url", "source", "caption", "page_sha256")


def _source_of(item: Dict[str, Any]) -> Dict[str, Any]:
    """The ``sources[]`` item of an entry (or of a legacy record's own top-level fields)."""
    out = {k: item.get(k) for k in _SOURCE_KEYS}
    out["found_at"] = item.get("candidate_added_at") or item.get("found_at")
    out["licence_evidence"] = item.get("licence_evidence")
    return out


def _source_key(src: Dict[str, Any]) -> Any:
    return (src.get("source_page_url") or "", src.get("url") or "")


def merge_sources(
    old: Iterable[Dict[str, Any]], new: Iterable[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """``old`` plus the ``new`` sources whose page and image URL are not listed yet; a listed one
    takes the licence evidence of a later one when its own is unknown or missing."""
    out = [dict(i) for i in old if isinstance(i, dict)]
    by_key = {_source_key(i): i for i in out}
    for src in new:
        have = by_key.get(_source_key(src))
        if have is None:
            out.append(dict(src))
            by_key[_source_key(src)] = out[-1]
        elif _stronger(src.get("licence_evidence"), have.get("licence_evidence")):
            have["licence_evidence"] = src["licence_evidence"]
    return out


def _basis(ev: Any) -> Optional[str]:
    return ev.get("basis") if isinstance(ev, dict) else None


def _stronger(new: Any, old: Any) -> bool:
    """True when ``new`` evidence has a stronger basis than ``old`` and ``old`` is missing or weak."""
    nb = _basis(new)
    if not nb:
        return False
    ob = _basis(old)
    return (not ob or ob in _WEAK_BASES) and _BASIS_RANK.get(nb, 0) > _BASIS_RANK.get(
        ob or "", -1
    )


def _record_fields(item: Dict[str, Any]) -> Dict[str, Any]:
    """The part of an ``images[]`` entry (or an older record) the photo record keeps: only the
    fields the record schema names (``history`` and the entity-only fields stay on the entity).
    """
    from src.schemas.photo_fields import PHOTO_RECORD_SCHEMA

    known = cast(Dict[str, Any], PHOTO_RECORD_SCHEMA["properties"])
    skip = ("history", "depicts", "sources")
    return {k: v for k, v in item.items() if k in known and k not in skip}


def build_record(
    entry: Dict[str, Any],
    depicts: Iterable[Dict[str, Any]],
    existing: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The photo record for an ``images[]`` ``entry`` (a stored web or lead photo): the entry's
    provenance fields, ``depicts`` merged into the ``existing`` record's and ``sources`` growing by
    this entry's page. The existing record's values win for the fields it already has (the first
    finder's provenance is kept), except a licence evidence whose basis is unknown or unstated,
    which a later finder's stronger evidence replaces."""
    from src.schemas.photo_fields import PHOTO_RECORD_VERSION
    from src.utils.deterministic_ids import photo_id

    existing = existing or {}
    record = _record_fields(entry)
    record.update(
        {k: v for k, v in _record_fields(existing).items() if v not in (None, [], "")}
    )
    if _stronger(entry.get("licence_evidence"), existing.get("licence_evidence")):
        record["licence_evidence"] = entry["licence_evidence"]
    record["PhotoID"] = photo_id(str(entry["sha256"]))
    record["depicts"] = merge_depicts(existing.get("depicts") or [], depicts)
    # a record written before ``sources`` existed lists its own first source, then this entry's
    first = existing.get("sources") or ([_source_of(existing)] if existing else [])
    record["sources"] = merge_sources(first, [_source_of(entry)])
    record["_schema_version"] = existing.get("_schema_version") or PHOTO_RECORD_VERSION
    record["recorded_at"] = (
        record.get("recorded_at") or _dt.datetime.now(_dt.timezone.utc).isoformat()
    )
    return record


def _save(name: str, record: Dict[str, Any]) -> bool:
    """Validate and write one record (said, and False, on failure). Caller holds the record's lock (``_locked``)."""
    problems = sorted(_validator().iter_errors(record), key=lambda e: list(e.path))
    if problems:
        observe_error(
            "photo_records",
            "invalid_record",
            sha=name[:16],
            why=problems[0].message[:160],
            note="the photo record does not match photo_fields.PHOTO_RECORD_SCHEMA and was not "
            "written; fix the entry's field named",
        )
        return False
    try:
        return bool(_store().write_json(name, record))
    except Exception as e:  # noqa: BLE001 - said below
        observe_error(
            "photo_records",
            "write_failed",
            err=type(e).__name__,
            sha=name[:16],
            note="the photo record was not written (the photo is attached to its entity without "
            "it). Check s3:PutObject on output/photos/records/ in the data bucket; "
            "scripts/photo_orphans.py lists files without a record",
        )
        return False


def _repoint_one(sha: str, field: str, old_id: str, new_id: str) -> Optional[bool]:
    """Point one photo record's ``depicts`` item of ``old_id`` at ``new_id``; True when changed,
    False when nothing needed changing, None when the write failed (said by ``_save``).
    Caller holds the record's lock (``_locked``)."""
    name = record_name(sha)
    record = read_record(sha) if name else None
    if not name or record is None:
        return False  # no record (an older file): the orphan report lists it
    items = record.get("depicts") or []
    if not any(i.get(field) == old_id for i in items):
        return False
    moved = [dict(i, **{field: new_id}) if i.get(field) == old_id else i for i in items]
    record["depicts"] = merge_depicts([], moved)
    return _save(name, record)


def repoint_checked(
    entries: Iterable[Dict[str, Any]], entity_type: str, old_id: str, new_id: str
) -> Tuple[int, int]:
    """``repoint``, also counting the records whose lock or write FAILED: ``(changed, failed)``.
    A failed record is said and skipped; the other photos still move."""
    field = ID_FIELDS.get(entity_type)
    if not field or not old_id or not new_id or old_id == new_id:
        return 0, 0
    changed = failed = 0
    for entry in entries:
        sha = entry.get("sha256") if isinstance(entry, dict) else None
        name = record_name(str(sha)) if sha else None
        if not name:
            continue
        done = _repoint_locked(name, str(sha), field, old_id, new_id)
        if done is None:
            failed += 1
        else:
            changed += int(done)
    return changed, failed


def _repoint_locked(
    name: str, sha: str, field: str, old_id: str, new_id: str
) -> Optional[bool]:
    """``_repoint_one`` under the record's lock; None (said) when the lock, read or write failed."""
    try:
        with _locked(name):
            return _repoint_one(sha, field, old_id, new_id)
    except Exception as e:  # noqa: BLE001 - said; the other photos still move
        _failed(name, e)
        return None


def repoint(
    entries: Iterable[Dict[str, Any]], entity_type: str, old_id: str, new_id: str
) -> int:
    """After a duplicate merge: in the record of each photo in ``entries`` (the merged-away entity's
    ``images[]``), the merged-away entity's ``depicts`` item becomes the survivor's. Returns the
    records changed. A record whose lock or write failed is said and skipped (the next merge of
    the entity, or ``scripts/repair_photo_records.py``, finishes it). Only a task holding the
    record lock may call this: the dedup UI Lambda queues its moves instead
    (``src/utils/photo_pending``, owner invariant D27)."""
    return repoint_checked(entries, entity_type, old_id, new_id)[0]


def _unlink_one(sha: str, field: str, entity_id: str, reason: str) -> bool:
    """Take ``entity_id``'s ``depicts`` item off a record and flag it when nothing depicts it any
    more. True when changed. Caller holds the record's lock."""
    name = record_name(sha)
    record = read_record(sha) if name else None
    if not name or record is None:
        return False
    items = record.get("depicts") or []
    kept = [i for i in items if i.get(field) != entity_id]
    if len(kept) == len(items):
        return False
    record["depicts"] = kept
    if not kept:
        record["needs_review"] = True
        record["review_reason"] = reason
    return _save(name, record)


def unlink_depicts(sha256: str, entity_type: str, entity_id: str, reason: str) -> bool:
    """A photo taken off an entity (``images[]`` entry detached): the entity's ``depicts`` item
    leaves the photo's record, and a record nothing depicts any more is flagged ``needs_review``
    with ``reason``. True when the record changed."""
    field = ID_FIELDS.get(entity_type)
    name = record_name(sha256)
    if not field or not name or not entity_id:
        return False
    try:
        with _locked(name):
            return _unlink_one(sha256, field, entity_id, reason)
    except Exception as e:  # noqa: BLE001 - said
        _failed(name, e)
        return False


def page_fields(entry: Dict[str, Any]) -> Dict[str, Any]:
    """The source-page fields of an ``images[]`` entry, as a record patch (``patch_record``)."""
    return {
        "source_page_url": entry.get("source_page_url"),
        "page_sha256": entry.get("page_sha256"),
        "needs_review": entry.get("needs_review"),
        "review_reason": entry.get("review_reason"),
    }


def _patch_sources(
    record: Dict[str, Any], fields: Dict[str, Any], bad_page: str
) -> None:
    """The sources whose page was the wrong ``bad_page`` take the corrected page fields."""
    for src in record.get("sources") or []:
        if src.get("source_page_url") == bad_page:
            for k in ("source_page_url", "page_sha256"):
                src[k] = fields.get(k)


def patch_record(
    sha256: str, fields: Dict[str, Any], bad_page: Optional[str] = None
) -> bool:
    """Set ``fields`` on an existing record (the repair of a wrong page: its source page is
    corrected where the first finder's provenance was wrong; ``bad_page`` is the wrong page, so the
    ``sources`` that carry it are corrected too). True when it changed and was written; a record
    that does not exist is not created."""
    name = record_name(sha256)
    if not name:
        return False
    try:
        with _locked(name):
            record = read_record(sha256)
            if record is None:
                return False
            before = json.dumps(record, sort_keys=True)
            record.update(fields)
            if bad_page:
                _patch_sources(record, fields, bad_page)
            if json.dumps(record, sort_keys=True) == before:
                return False
            return _save(name, record)
    except Exception as e:  # noqa: BLE001 - said
        _failed(name, e)
        return False


def write_record(entry: Dict[str, Any], depicts: Iterable[Dict[str, Any]]) -> bool:
    """Create or update the photo record of ``entry`` (it needs ``sha256`` and ``local_path``).
    Returns False (said) when it could not be written; the photo is still attached to its entity.
    """
    name = record_name(str(entry.get("sha256") or ""))
    if not name or not entry.get("local_path"):
        observe_error(
            "photo_records",
            "no_checksum",
            url=str(entry.get("url") or "")[:120],
            note="a photo entry without a checksum or stored path has no record; the writer "
            "must give both (find_pages.keep_photo returns them)",
        )
        return False
    try:
        with _locked(name):
            existing = read_record(entry["sha256"])
            record = build_record(entry, depicts, existing)
            if existing == record:
                return True  # nothing new: not written again
            ok = _save(name, record)
    except Exception as e:  # noqa: BLE001 - said
        _failed(name, e)
        return False
    if ok:
        observe("photo_records", "written", status="ok", depicts=len(record["depicts"]))
    return ok


# --- who holds which file (the orphan report and the repair script) -------------------------------

PHOTO_ENTITY_DIRS = ("people", "people_groups", "places", "equipment")
PHOTO_FILES_PREFIX = "output/photos/files/"  # find_pages.PHOTO_PATH + "/"


def file_sha(name: str) -> str:
    """``sha256:<hex>`` of a ``<hex>.<ext>`` photo file name."""
    return "sha256:" + name.rsplit(".", 1)[0]


def _held_files(rec: Dict[str, Any]) -> List[str]:
    """The photo-store file names a record's ``images[]`` hold (a book figure's copy stays in
    output/images/files, so it is not one)."""
    names = []
    for img in rec.get("images") or []:
        path = img.get("local_path") if isinstance(img, dict) else None
        if isinstance(path, str) and path.startswith(PHOTO_FILES_PREFIX):
            names.append(path.rsplit("/", 1)[-1])
    return names


def _read_entity(f: Path) -> Optional[Dict[str, Any]]:
    try:
        rec = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else {}


def entity_references(output_root: Path) -> Dict[str, List[Dict[str, str]]]:
    """Photo file name -> the entities whose ``images[]`` hold it (``{"entity", "id", "file"}``),
    read from the entity records under ``output_root`` (people, people_groups, places, equipment).
    An unreadable record is listed under the key ``""``."""
    refs: Dict[str, List[Dict[str, str]]] = {}
    for kind in PHOTO_ENTITY_DIRS:
        for f in sorted((Path(output_root) / kind).glob("*.json")):
            rec = _read_entity(f)
            if rec is None:
                refs.setdefault("", []).append(
                    {"entity": kind, "id": "", "file": f.name}
                )
                continue
            ident = str(rec.get(ID_FIELDS[kind]) or "")
            for name in _held_files(rec):
                refs.setdefault(name, []).append(
                    {"entity": kind, "id": ident, "file": f.name}
                )
    return refs

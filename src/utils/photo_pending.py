"""Photo-record moves queued by the dedup UI Lambda, applied later by a phase task (owner D27).

The record locks (``src/utils/record_lock``, ``reclock#`` rows) are taken by the phase tasks only:
no Lambda can forge, hold or delete one. A UI merge therefore does not repoint photo records. It
QUEUES each move as one small object ``output/photos/pending_moves/<ulid>.json``::

    {"entity": "people", "old_id": "<ULID>", "new_id": "<ULID>", "images": [<images[] entries>],
     "queued_at": "<iso utc>", "source": "dedup_ui"}

and ``drain`` (a phase-task step, under the record lock through ``photo_records``) applies each
one, then deletes the object ONLY after every record write of it succeeded. Applying is idempotent
(a record already pointing at the survivor changes nothing), so a crash between the write and the
delete only repeats a no-op. A move that cannot be applied (a record write failed, or its survivor
no longer exists) is kept, counted, and said once per run. Local runs keep the same objects under
``photos/pending_moves/`` of the output root passed to ``queue_moves`` / ``drain``.

The queue is writable by the internet-facing Lambda, so ``drain`` treats it as untrusted: names must
be ULIDs, an object is size-capped before it is parsed, a move is bounded (``MAX_IMAGES``) and must
match a real merge (the merge pointers say ``old_id`` was absorbed by ``new_id``'s current record),
and one bad item never stops the others. ``queue_moves`` splits a large move into several items.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from src.utils.observe import observe, observe_error, observe_info, observe_warn

PENDING_PATH = "output/photos/pending_moves"
_LOCAL_DIR = Path(
    PENDING_PATH
)  # cwd-relative default; pass ``output_root`` to anchor it
SOURCE_DEDUP_UI = "dedup_ui"
MAX_IMAGES = 500  # images[] entries in one queued move (larger moves are split)
MAX_ITEMS_PER_DRAIN = 500  # queue objects handled by one drain (the rest stay queued)
MAX_OBJECT_BYTES = 1024 * 1024  # a queue object larger than this is not parsed
DEFAULT_MAX_AGE_DAYS = 7
MAX_AGE_KEY = "photos.pending_moves_max_age_days"
REJECT_MIN_AGE_S = 600  # a move is deleted as 'rejected' only once it is this old
_NAME = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}\.json")
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_FLOOR = 1577836800.0  # 2020-01-01: no queue object is older than the queue

Move = Tuple[str, str, str, List[Dict[str, Any]]]  # (entity, old_id, new_id, images)


def _store(output_root: Optional[Path] = None) -> Any:
    from src.utils.find_pages import data_bucket_storage

    local = (
        _LOCAL_DIR
        if output_root is None
        else Path(output_root) / "photos/pending_moves"
    )
    return data_bucket_storage(PENDING_PATH, local)


def _sha_ok(img: Any) -> bool:
    """A dict whose ``sha256`` is the ``sha256:<64 hex>`` form ``photo_records.record_name`` accepts (``photo_fields.SHA256_TAGGED``)
    (the one rule for a photo record key)."""
    from src.schemas.photo_fields import SHA256_TAGGED

    sha = img.get("sha256") if isinstance(img, dict) else None
    return isinstance(sha, str) and SHA256_TAGGED.fullmatch(sha) is not None


def _dedupe(images: Iterable[Any]) -> List[Dict[str, Any]]:
    """The well-formed ``images`` without repeated shas (first kept), so one record is not locked
    twice."""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for img in images:
        if _sha_ok(img) and img["sha256"] not in seen:
            seen.add(img["sha256"])
            out.append(img)
    return out


def queue_moves(
    moves: Iterable[Move],
    source: str = SOURCE_DEDUP_UI,
    output_root: Optional[Path] = None,
    queued_out: Optional[List[Dict[str, str]]] = None,
) -> int:
    """Queue each move (one object per ``MAX_IMAGES`` images); returns how many objects were queued.
    A move that could not be queued is said and skipped: the merge is real and the survivor already
    holds the photos in its ``images[]``, and ``scripts/repair_photo_records.py`` finishes the
    record. ``queued_out``: each object written is appended as ``{"name", "old_id", "new_id"}``
    (the review UI journals them, so an undo can retract the ones not applied yet)."""
    queued = sum(_queue_move(m, source, output_root, queued_out) for m in moves)
    if queued:
        observe("photo_pending", "queued", status="ok", moves=queued, source=source)
    return queued


def is_queue_name(name: str) -> bool:
    """Whether ``name`` is the name of a queue object (a ULID and ``.json``)."""
    return _NAME.fullmatch(name) is not None


def _queue_move(
    move: Move,
    source: str,
    output_root: Optional[Path],
    queued_out: Optional[List[Dict[str, str]]],
) -> int:
    """Queue one move (one object per ``MAX_IMAGES`` images); the number of objects written."""
    from src.utils.ids import new_ulid

    entity, old_id, new_id, images = move
    images = _queueable(entity, old_id, new_id, images or [])
    if not images or not old_id or not new_id or old_id == new_id:
        return 0
    written = 0
    for start in range(0, len(images), MAX_IMAGES):
        item = {
            "entity": entity,
            "old_id": old_id,
            "new_id": new_id,
            "images": images[start : start + MAX_IMAGES],
            "queued_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "source": source,
        }
        name = f"{new_ulid()}.json"
        if _queue_one(name, item, output_root):
            written += 1
            if queued_out is not None:
                queued_out.append({"name": name, "old_id": old_id, "new_id": new_id})
    return written


def retract(
    names: Iterable[str], output_root: Optional[Path] = None
) -> Tuple[List[str], List[str], List[str]]:
    """Take back queued moves (the undo of a merge): (deleted, applied, failed). ``deleted``: still
    queued, now removed, so the drain never applies them. ``applied``: no longer queued (a drain
    applied it, or it was never stored): its photo records were already repointed. ``failed``:
    the store could not be read or written (said). A name that is not a queue object name is
    ignored: the names come from a stored journal, never trusted."""
    store = _store(output_root)
    deleted: List[str] = []
    applied: List[str] = []
    failed: List[str] = []
    for name in names:
        if not isinstance(name, str) or not is_queue_name(name):
            continue
        try:
            if store.exists(name):
                store.delete(name)
                deleted.append(name)
            else:
                applied.append(name)
        except Exception as e:  # noqa: BLE001 - said; the undo reports it
            failed.append(name)
            observe_error(
                "photo_pending",
                "retract_failed",
                name=name,
                err=type(e).__name__,
                note="a queued photo move of an undone merge could not be removed, so a phase "
                "task may still repoint those photo records to the survivor: check "
                "s3:DeleteObject on output/photos/pending_moves/ for the dedup UI role, then "
                "undo again",
            )
    return deleted, applied, failed


def _queueable(entity: str, old_id: str, new_id: str, images: List[Any]) -> List[Any]:
    """``images`` that can be moved (well-formed sha256, once each); the rest are said: the drain
    would drop a move carrying them, and the merge already put them in the survivor's images[].
    """
    good = _dedupe(images)
    # entries with no sha256 (book figures, legacy entries) never have a photo record: nothing to
    # move. Only a sha256 that is present but malformed is a broken web-photo entry.
    bad = sum(
        1 for i in images if isinstance(i, dict) and i.get("sha256") and not _sha_ok(i)
    )
    if bad:
        observe_warn(
            "photo_pending",
            "queue_images_skipped",
            entity=entity,
            old=old_id,
            new=new_id,
            skipped=bad,
            note="images whose sha256 is not sha256:<64 hex> were left out of a queued photo move; "
            "fix the sha256 in the survivor's images[] (it should match the file under "
            "output/photos/files/), then run scripts/repair_photo_records.py",
        )
    return good


def _queue_one(name: str, item: Dict[str, Any], output_root: Optional[Path]) -> int:
    """1 when the object was written; else say why and return 0 (never undoes the merge)."""
    try:
        ok = _store(output_root).write_json(name, item)
    except Exception as e:  # noqa: BLE001 - said below
        ok, err = False, type(e).__name__
    else:
        err = "refused"
    if ok:
        return 1
    observe_error(
        "photo_pending",
        "queue_failed",
        entity=item["entity"],
        old=item["old_id"],
        new=item["new_id"],
        err=err,
        note="the merge is complete but its photo-record move was not queued, so the merged-"
        "away record still names the old id in depicts; check s3:PutObject on "
        "output/photos/pending_moves/ for the dedup UI role, then run "
        "scripts/repair_photo_records.py",
    )
    return 0


_INVALID = object()  # not a valid move (malformed, wrong shape, or too large): dropped
_ABSENT = object()  # already applied and deleted by a concurrent drain
_CHANGED = object()  # rewritten since it was stat'ed: kept, handled by the next run


def _is_absent(e: BaseException) -> bool:
    from src.utils.aws_clients import is_s3_not_found

    return isinstance(e, FileNotFoundError) or is_s3_not_found(e)


def _read(store: Any, path: str, st: Dict[str, Any]) -> Any:
    """The move at ``path`` (``st`` is its stat): None when it could not be read (I/O error, kept);
    ``_INVALID`` when it is too large or does not parse (JSON, UTF-8, nesting) or is not a valid
    move; ``_ABSENT`` when it is gone (a concurrent drain applied it); ``_CHANGED`` when it was
    rewritten after ``st``. The read is capped, never trusting the size ``st`` reported.
    """
    from src.utils.storage import ObjectChanged, ObjectTooLarge

    try:
        if st["size"] > MAX_OBJECT_BYTES:
            return _INVALID
        item = store.read_json_capped(path, MAX_OBJECT_BYTES, st.get("stamp"))
    except ObjectChanged:
        return _CHANGED
    except (json.JSONDecodeError, UnicodeDecodeError, ObjectTooLarge, RecursionError):
        # malformed or oversized content: invalid, dropped. Any other ValueError (e.g. a closed
        # stream) is an I/O problem and keeps the move.
        return _INVALID
    except Exception as e:  # noqa: BLE001 - kept and said below
        if _is_absent(e):
            return _ABSENT
        observe_error(
            "photo_pending",
            "unreadable",
            path=path,
            err=type(e).__name__,
            note="a queued photo move cannot be read and is kept; check s3:GetObject and "
            "s3:ListBucket on output/photos/pending_moves/",
        )
        return None
    return item if _valid(item) else _INVALID


def _valid(item: Any) -> bool:
    """A move names a photo entity directory and two ULIDs, and carries at most ``MAX_IMAGES`` image
    dicts (the queue is writable by the internet-facing Lambda, so its content is untrusted).
    """
    from src.schemas import is_ulid
    from src.utils.photo_records import ID_FIELDS

    if not isinstance(item, dict):
        return False
    entity = item.get("entity")
    ids_ok = all(
        isinstance(item.get(k), str) and is_ulid(item[k]) for k in ("old_id", "new_id")
    )
    return (
        isinstance(entity, str) and entity in ID_FIELDS and ids_ok and _images_ok(item)
    )


def _images_ok(item: Dict[str, Any]) -> bool:
    images = item.get("images")
    return (
        isinstance(images, list)
        and len(images) <= MAX_IMAGES
        and all(_sha_ok(i) for i in images)
    )


def _apply(item: Dict[str, Any], target: str) -> bool:
    """Apply one move (to ``target``, the survivor's current id) under the record locks; True when
    every record write succeeded."""
    from src.utils import photo_records

    _, failed = photo_records.repoint_checked(
        _dedupe(item["images"]), item["entity"], item["old_id"], target
    )
    return failed == 0


def _age_limit(value: Any) -> Optional[float]:
    """``value`` as a positive-or-zero finite number of days, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _max_age_days() -> float:
    """Days after which a queued move is 'stuck' (config ``photos.pending_moves_max_age_days``).
    A value that is not a finite non-negative number is said once and replaced by the default.
    """
    from src.utils.config import load_config

    try:
        value = (load_config().get("photos") or {}).get("pending_moves_max_age_days")
    except Exception:  # noqa: BLE001 - no config: the documented default applies
        return float(DEFAULT_MAX_AGE_DAYS)
    if value is None:
        return float(DEFAULT_MAX_AGE_DAYS)
    days = _age_limit(value)
    if days is None:
        observe_warn(
            "photo_pending",
            "bad_max_age",
            key=MAX_AGE_KEY,
            value=repr(value)[:40],
            note=f"{MAX_AGE_KEY} must be a finite number of days >= 0; using "
            f"{DEFAULT_MAX_AGE_DAYS}. Fix it in config.yaml",
        )
        return float(DEFAULT_MAX_AGE_DAYS)
    return days


def _ulid_time(name: str) -> Optional[float]:
    """Epoch seconds encoded in a queue object's ULID name."""
    try:
        ms = 0
        for ch in name[:10]:
            ms = ms * 32 + _CROCKFORD.index(ch)
    except ValueError:
        return None
    # the name is chosen by whoever writes the queue: a time before 2020 or in the future would
    # raise a false stuck alert or hide a real one, so it is not trusted
    t = ms / 1000.0
    return t if _ULID_FLOOR <= t <= _now() + 60 else None


def _queued_at(modified: Any, name: str) -> Optional[float]:
    """When a move was queued: the store's LastModified, else the object name's ULID time. The
    item's own ``queued_at`` is never used: whoever writes the queue controls it, and it would let
    a forged date hide a stuck queue."""
    try:
        if modified is not None and math.isfinite(modified) and float(modified) > 0:
            return float(modified)
    except (KeyError, ValueError, OverflowError, OSError, TypeError):
        pass
    return _ulid_time(name)


_COUNTS = (
    "applied", "kept", "other_book", "dropped", "rejected", "errors", "unreadable",
    "write_failed", "delete_failed", "aliases_unreadable", "changed", "ignored", "over_cap",
    "old_present", "pending_pointer",
)  # fmt: skip
_KEPT_VERDICTS = ("aliases_unreadable", "other_book", "old_present", "pending_pointer")


def _now() -> float:
    return time.time()


def _start(count: int) -> int:
    """A random window start in ``[0, count)``, not derivable from the clock."""
    import secrets

    return secrets.randbelow(count)


def _window(valid: List[str]) -> Tuple[List[str], List[str]]:
    """(handled now, left for later) from the ULID-named ``valid`` objects.

    Up to ``MAX_ITEMS_PER_DRAIN`` objects are handled per run. Poison objects are deleted, so what
    stays queued is only waiting for something (another book's run, the pointers, a retry); if
    those filled the first ``MAX_ITEMS_PER_DRAIN`` names forever, later objects would never be
    reached. The window therefore starts at a random offset (wrapping around): a clock-based start
    can repeat with the run cadence, or be steered by whoever controls the object count, and keep
    the same objects outside the window forever. Each object is reached with probability at least
    ``MAX_ITEMS_PER_DRAIN / count`` per run.
    """
    if len(valid) <= MAX_ITEMS_PER_DRAIN:
        return valid, []
    start = _start(len(valid))
    order = valid[start:] + valid[:start]
    return order[:MAX_ITEMS_PER_DRAIN], order[MAX_ITEMS_PER_DRAIN:]


def drain(
    entity_exists: Optional[Callable[[str, str], bool]] = None,
    output_root: Optional[Path] = None,
) -> Dict[str, int]:
    """Apply and delete every queued move (call only from a task that may take record locks).

    ``entity_exists(entity, id)`` says whether an entity is on this task's disk. A move must match a
    real merge (``old_id`` absorbed into ``new_id``'s current record). One that does not is dropped
    (``rejected``) only when it is older than ``REJECT_MIN_AGE_S`` and a strongly consistent re-read
    of the pointers still says so (younger: ``pending_pointer``, kept). A merge whose ``old_id``
    entity is still on this disk is kept (``old_present``). The survivor is resolved through the
    merge pointers (A->B then B->C applies to C). A survivor not on this task's disk is normally
    another book's entity: the move is kept for that book's run (``other_book``, info);
    ``photo_pending.stuck`` raises the alert when it waits too long. A move is deleted only after
    its record writes succeeded. A queued object that is not a valid move is dropped (``dropped``,
    one warning per run). One item failing never stops the rest. At most ``MAX_ITEMS_PER_DRAIN``
    objects are handled per call (see ``_window``). Returns the counts."""
    summary = {k: 0 for k in _COUNTS}
    max_age = _max_age_days()
    store = _store(output_root)
    names = sorted(store.list_files(""))
    valid = [p for p in names if _NAME.fullmatch(p)]
    summary["ignored"] = len(names) - len(valid)
    handle, later = _window(valid)
    summary["over_cap"] = len(later)
    queued_at: Dict[str, Optional[float]] = {p: _ulid_time(p) for p in later}
    remaining: List[str] = list(later)
    for path in handle:
        when, left = _drain_safely(store, path, summary, entity_exists)
        if left:
            remaining.append(path)
            queued_at[path] = when
    _say(summary, remaining, queued_at, max_age)
    return summary


def _drain_safely(
    store: Any,
    path: str,
    summary: Dict[str, int],
    entity_exists: Optional[Callable[[str, str], bool]],
) -> Tuple[Optional[float], bool]:
    """``_drain_one`` with one item's exception said and counted instead of stopping the run."""
    try:
        return _drain_one(store, path, summary, entity_exists)
    except Exception as e:  # noqa: BLE001 - said; the other items still run
        summary["errors"] += 1
        summary["kept"] += 1
        observe_error(
            "photo_pending",
            "item_failed",
            path=path,
            err=type(e).__name__,
            note="a queued photo move raised while it was handled and is kept; the other "
            "moves were handled. Inspect the object and the log line above; delete it if "
            "it is malformed",
        )
        return _ulid_time(path), True


def _drain_one(
    store: Any,
    path: str,
    summary: Dict[str, int],
    entity_exists: Optional[Callable[[str, str], bool]],
) -> Tuple[Optional[float], bool]:
    """Handle one queue object: (queued-at epoch or None, still queued)."""
    try:
        st = store.stat(path)
    except Exception as e:  # noqa: BLE001 - not-found: applied by a concurrent drain
        if _is_absent(e):
            return None, False
        raise
    item = _read(store, path, st)
    when = _queued_at(st.get("modified"), path)
    if item is _ABSENT:
        return None, False
    if item is _INVALID:
        summary["dropped"] += 1
        return when, not _delete(store, path, summary, st)
    if item is _CHANGED or item is None:
        summary["kept"] += 1
        summary["changed" if item is _CHANGED else "unreadable"] += 1
        return when, True
    return when, _settle(store, path, item, st, summary, entity_exists)


def _settle(
    store: Any,
    path: str,
    item: Dict[str, Any],
    st: Dict[str, Any],
    summary: Dict[str, int],
    entity_exists: Optional[Callable[[str, str], bool]],
) -> bool:
    """Apply or keep one valid move; True when it stays queued."""
    verdict, why = _target(item, entity_exists)
    if verdict == "rejected":
        verdict, why = _confirm_rejected(item, path, st, entity_exists, why)
    if verdict in _KEPT_VERDICTS:
        summary["kept"] += 1
        summary[verdict] += 1
        return True
    if verdict == "rejected":
        _say_rejected(item, why)
        summary["rejected"] += 1
        return not _delete(store, path, summary, st)
    if not _apply(item, verdict):
        # the record write was said; the move stays for the next run
        summary["kept"] += 1
        summary["write_failed"] += 1
        return True
    if not _delete(store, path, summary, st):
        return True
    summary["applied"] += 1
    return False


def _confirm_rejected(
    item: Dict[str, Any],
    path: str,
    st: Dict[str, Any],
    entity_exists: Optional[Callable[[str, str], bool]],
    why: Dict[str, Any],
) -> Tuple[str, Dict[str, Any]]:
    """A 'rejected' verdict rests on eventually consistent pointer reads, so before it deletes
    anything the move must be at least ``REJECT_MIN_AGE_S`` old (the UI stores its pointer before
    it queues) and a strongly consistent re-read must agree; else it is ``pending_pointer`` (kept,
    info) or whatever the consistent read now says."""
    queued = _queued_at(st.get("modified"), path)
    if queued is None or _now() - queued < REJECT_MIN_AGE_S:
        return "pending_pointer", why
    return _target(item, entity_exists, consistent=True)


def _resolve(entity: str, ident: str, consistent: bool) -> Optional[str]:
    from src.utils import id_aliases

    if consistent:
        return id_aliases.resolve(entity, ident, consistent=True)
    return id_aliases.resolve(entity, ident)


def _target(
    item: Dict[str, Any],
    entity_exists: Optional[Callable[[str, str], bool]],
    consistent: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """(the id to apply ``item`` to (the survivor's current id), or why it cannot be applied now:
    ``aliases_unreadable`` / ``other_book`` / ``old_present`` (kept) or ``rejected`` (see
    ``_confirm_rejected``), details for the rejection line).
    """
    entity, old_id, new_id = item["entity"], item["old_id"], item["new_id"]
    old_now = _resolve(entity, old_id, consistent)
    final = _resolve(entity, new_id, consistent)
    still_here = bool(entity_exists and entity_exists(entity, old_id))
    why = {
        "old_resolves_to": old_now,
        "survivor_resolves_to": final,
        "old_entity_present": still_here,
    }
    if old_now is None or final is None:
        # id_aliases said why; the move waits for the next run
        return "aliases_unreadable", why
    if old_now == old_id or old_now != final:
        return "rejected", why
    if (
        still_here
    ):  # a real merge, but the old entity file is here: never delete on that
        return "old_present", why
    if entity_exists and not entity_exists(entity, final):
        return "other_book", why  # photo_pending.stuck carries the actionable signal
    return final, why


def _say_rejected(item: Dict[str, Any], why: Dict[str, Any]) -> None:
    observe_error(
        "photo_pending",
        "rejected",
        entity=item["entity"],
        old=item["old_id"],
        new=item["new_id"],
        **why,
        note="a queued move does not match a real merge (the merge pointers must send old to the "
        "survivor; confirmed by a consistent read on a move older than "
        f"{REJECT_MIN_AGE_S // 60} minutes) and was deleted; check who wrote it to "
        "output/photos/pending_moves/ (the dedup UI stores its pointer before it queues)",
    )


def _delete(
    store: Any,
    path: str,
    summary: Dict[str, int],
    read_stat: Optional[Dict[str, Any]] = None,
) -> bool:
    """Delete a queue object, only if it still has the stamp it was read with (S3: a conditional
    ``DeleteObject`` when the client supports it, else a HEAD compare with a small window that is
    accepted: a move lost in it is recovered by ``scripts/repair_photo_records.py``). False
    (counted kept) when it could not be deleted or changed since it was read (a newer write is
    applied by the next run)."""
    from src.utils.storage import ObjectChanged

    try:
        store.delete(path, stamp=read_stat.get("stamp") if read_stat else None)
        return True
    except ObjectChanged:
        summary["kept"] += 1
        summary["changed"] += 1
        return False
    except Exception as e:  # noqa: BLE001 - applying again is a no-op; said
        if _is_absent(e):
            return True  # a concurrent drain deleted it
        summary["kept"] += 1
        summary["delete_failed"] += 1
        observe_error(
            "photo_pending",
            "delete_failed",
            path=path,
            err=type(e).__name__,
            note="the queue object was not deleted (applying a move again changes nothing); "
            "check s3:DeleteObject on output/photos/pending_moves/ for the task role",
        )
        return False


def output_entity_exists(output_root: Path) -> Callable[[str, str], bool]:
    """An ``entity_exists`` for ``drain`` over the run's ``<output_root>/<entity>/*.json`` files:
    each entity directory is read once, on first use."""
    from src.utils.photo_records import ID_FIELDS

    ids: Dict[str, set] = {}

    def _ids(entity: str) -> set:
        found: set = set()
        field = ID_FIELDS.get(entity)
        for f in (Path(output_root) / entity).glob("*.json"):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # an unreadable file is not an entity here; its own steps say so
            if isinstance(rec, dict) and field and rec.get(field):
                found.add(rec[field])
        return found

    def exists(entity: str, ident: str) -> bool:
        if entity not in ids:
            ids[entity] = _ids(entity)
        return ident in ids[entity]

    return exists


_ACTIONABLE = ("unreadable", "write_failed", "delete_failed", "rejected", "errors")


def _say(
    summary: Dict[str, int],
    remaining: List[str],
    queued_at: Dict[str, Optional[float]],
    max_age_days: float,
) -> None:
    if summary["dropped"]:
        observe_warn(
            "photo_pending",
            "invalid_dropped",
            moves=summary["dropped"],
            note="queued objects that are not valid photo moves (entity / ULID ids / images with "
            "sha256:<64 hex> / JSON / size) were deleted; check who can write "
            "output/photos/pending_moves/",
        )
    _say_waiting(summary)
    _say_age(len(remaining), [queued_at.get(p) for p in remaining], max_age_days)
    counts: Dict[str, Any] = {k: summary[k] for k in _COUNTS}
    actionable = sum(summary[k] for k in _ACTIONABLE)
    observe("photo_pending", "drained", status="warn" if actionable else "ok", **counts)


_WAITING = (
    "other_book", "aliases_unreadable", "ignored", "over_cap", "old_present",
    "pending_pointer", "changed",
)  # fmt: skip


def _say_waiting(summary: Dict[str, int]) -> None:
    if any(summary[k] for k in _WAITING):
        counts: Dict[str, Any] = {k: summary[k] for k in _WAITING}
        observe_info(
            "photo_pending",
            "waiting",
            note="moves whose survivor is not in this run's output stay queued for that book's "
            "run; moves whose old entity is still here, whose pointers are not confirmed yet, "
            "that changed while read, or that are beyond the per-drain cap wait for a later run; "
            "objects not named <ULID>.json are ignored",
            **counts,
        )


def _say_age(length: int, times: List[Optional[float]], max_age_days: float) -> None:
    """One info line with the queue length and oldest age; one error when the oldest is stuck."""
    known = [t for t in times if t]
    oldest_h = round((_now() - min(known)) / 3600.0, 1) if known else 0.0
    observe_info("photo_pending", "queue", length=length, oldest_h=oldest_h)
    if length and oldest_h > max_age_days * 24:
        observe_error(
            "photo_pending",
            "stuck",
            oldest_h=oldest_h,
            count=length,
            note=f"queued photo moves are older than {max_age_days:g} days and are not being "
            "applied: run Phase 3 for the survivor's book, or run scripts/repair_photo_records.py, "
            "or delete the move if its entity is gone",
        )

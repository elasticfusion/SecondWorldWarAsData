"""File locking utilities for concurrent access."""

import json
import logging
import platform
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from src.schemas import ULID_REGEX as _ULID_RE

# ULID pattern: single source of truth (src.schemas.ULID_REGEX).
from src.utils.ids import new_ulid

logger = logging.getLogger(__name__)

# Per-file threading locks (prevents in-process races; flock handles cross-process)
_file_locks: Dict[str, threading.Lock] = {}
_file_locks_guard = threading.Lock()


def _get_file_lock(filepath: Path) -> threading.Lock:
    """Get or create a threading lock for a specific file path."""
    key = str(filepath.resolve())
    with _file_locks_guard:
        if key not in _file_locks:
            _file_locks[key] = threading.Lock()
        return _file_locks[key]


def _advisory_failed(what: str, entity: str, error: BaseException) -> None:
    """An ADVISORY part of the guard failed (flags, result dedup, validation stats): the write
    decision is unaffected, but the failure is counted and said once per (what, entity).
    """
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "file_lock",
        "advisory_failed",
        key=(what, entity),
        what=what,
        entity=entity,
        error=type(error).__name__,
        note=f"The write went ahead without its {what}. Fix the error (run the step locally "
        "with DEBUG logging for the traceback); the next write of the record redoes it",
    )


def _annotate_semantic_flags(filepath: Path, data: Any) -> None:
    """Attach advisory semantic quality flags to an entity record (fail-safe, additive, content
    never altered). Shared by the write guard and the locked_json read-modify-write path so both
    write paths get the same flags. No-op for non-entity files / unknown entities / any error.
    """
    try:
        if not isinstance(data, dict) or _is_non_entity_file(filepath):
            return
        from src.utils.semantic_flags import annotate as _annotate_flags

        _annotate_flags(_resolve_entity_type(filepath), data)
    except Exception as e:  # noqa: BLE001 - advisory: never changes the write decision
        _advisory_failed("semantic_flags", filepath.parent.name, e)


def _fsync_dir(directory: str) -> None:
    """fsync the directory so the rename of ``os.replace`` survives a power loss / SIGKILL of the
    host (the file's own fsync does not cover its directory entry). Best-effort: platforms that
    cannot open a directory skip it."""
    import os as _os

    try:
        fd = _os.open(directory or ".", _os.O_RDONLY)
    except OSError:
        return
    try:
        _os.fsync(fd)
    except OSError as e:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "locked_json",
            "dir_fsync_failed",
            key=(type(e).__name__,),
            reason=type(e).__name__,
            note="a directory could not be fsynced after a write: the rename may not survive a "
            "crash of the host. A repeating error: check the output volume's health",
        )
    finally:
        _os.close(fd)


_TMP_SWEPT: set = set()
_STALE_TMP_SECONDS = 3600.0


def sweep_stale_tmp(directory: str, max_age_s: float = _STALE_TMP_SECONDS) -> int:
    """Delete ``tmp*.tmp`` files older than ``max_age_s`` in ``directory``: the temp file of a
    writer that was SIGKILLed between mkstemp and os.replace is never otherwise removed. Done once
    per directory per process. Returns how many were removed."""
    import os as _os
    import time as _time

    if directory in _TMP_SWEPT:
        return 0
    _TMP_SWEPT.add(directory)
    removed = 0
    try:
        with _os.scandir(directory or ".") as it:
            for entry in it:
                if not (entry.name.startswith("tmp") and entry.name.endswith(".tmp")):
                    continue
                try:
                    if _time.time() - entry.stat().st_mtime > max_age_s:
                        _os.unlink(entry.path)
                        removed += 1
                except OSError:
                    continue  # raced with its writer or another sweeper
    except OSError as e:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "locked_json",
            "tmp_sweep_failed",
            key=(type(e).__name__,),
            reason=type(e).__name__,
            note="stale temp files could not be listed in an output directory; check its "
            "permissions",
        )
    if removed:
        from src.utils.observe import observe_info

        observe_info(
            "locked_json",
            "stale_tmp_removed",
            note="temp files left by a killed writer were removed",
            directory=directory,
            removed=removed,
        )
    return removed


def _atomic_write_json(filepath: Path, data: Any) -> None:
    """Crash-atomic JSON write: serialize fully, temp file in the same dir, fsync, os.replace. Never
    truncate-in-place (a mid-write crash would corrupt the file)."""
    import os as _os
    import tempfile as _tf

    payload = json.dumps(data, indent=2, ensure_ascii=False)
    d = _os.path.dirname(str(filepath)) or "."
    sweep_stale_tmp(d)
    tfd, tname = _tf.mkstemp(dir=d, suffix=".tmp")
    try:
        with _os.fdopen(tfd, "w", encoding="utf-8") as tf:
            tf.write(payload)
            tf.flush()
            _os.fsync(tf.fileno())
        _os.replace(tname, filepath)
        _fsync_dir(d)
    except BaseException as _se:
        if _os.path.exists(tname):
            _os.unlink(tname)
        from src.utils.observe import observe_warn

        observe_warn(
            "locked_json",
            "save_failed",
            file=filepath.name,
            error=type(_se).__name__,
            note="The write did not happen (the previous file is intact). Check disk space and "
            "permissions in the output directory, then re-run the step",
        )
        raise


def atomic_write_bytes(filepath: Path, payload: bytes) -> None:
    """Crash-atomic byte write (temp file in the same dir, fsync, os.replace): a reader sees the
    whole file or the previous one, never a truncated image. Raises OSError on failure.
    """
    import os as _os
    import tempfile as _tf

    try:  # keep the replaced file's mode (mkstemp makes 0600); a new file gets 0644
        mode = _os.stat(filepath).st_mode & 0o777
    except OSError:
        mode = 0o644
    d = _os.path.dirname(str(filepath)) or "."
    sweep_stale_tmp(d)
    tfd, tname = _tf.mkstemp(dir=d, suffix=".tmp")
    try:
        with _os.fdopen(tfd, "wb") as tf:
            tf.write(payload)
            tf.flush()
            _os.fsync(tf.fileno())
        _os.chmod(tname, mode)
        _os.replace(tname, filepath)
        _fsync_dir(d)
    except BaseException:
        if _os.path.exists(tname):
            _os.unlink(tname)
        raise


def _guarded_save(filepath: Path, new_data: Any) -> bool:
    """Shared save() body for locked_json: run the SAME central write-guard as write_json_with_lock
    (_validate_entity blocks a schema-invalid record), then stamp metadata at the record's REAL
    per-entity version, then crash-atomic write. Returns False (and does NOT write) on a block — the
    read-modify-write merge paths (equipment/people/places/people_groups/dates/weather/enrich_write/
    batch_parallel) previously called only _annotate_semantic_flags here, bypassing validation so a
    merge that dropped a required field was persisted unguarded."""
    if not _validate_entity(filepath, new_data):
        # loud HERE, whatever the caller does with False (most read-modify-write callers ignore
        # it): the record keeps its previous content and this update is lost
        _alert_refused("locked_json", filepath)
        return False
    # Stamp metadata ONLY for a KNOWN entity record (a non-entity bookkeeping/index file must
    # round-trip unchanged — the pre-guard save() never stamped). _resolve_entity_type returns the
    # parent dir name for ANY path, so gate on membership in ENTITY_SCHEMA_VERSIONS AND exclude
    # non-entity files (index.json/duplicate_report.json/dotfiles) that live inside an entity dir
    # (also avoids a min-version mis-stamp for an unknown dir, cf. the #498 unknown-entity guard).
    try:
        from src.schemas import inject_metadata

        entity = _stamp_entity(filepath)
        if entity:
            inject_metadata(new_data, entity=entity)
    except Exception as e:  # noqa: BLE001 - stamping must never block a validated write
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "locked_json",
            "stamp_failed",
            key=(filepath.parent.name,),
            file=filepath.name,
            error=type(e).__name__,
            note="A validated record was written WITHOUT its _schema_version/_last_updated "
            "stamp. Fix the error, then re-run the step (the next write stamps it)",
        )
    _atomic_write_json(filepath, new_data)
    return True


def _read_for_update(filepath: Path) -> Any:
    """The current JSON of a file about to be read-modify-written (the caller holds its lock).

    * missing, or only whitespace: ``{}`` (a new file);
    * a corrupt RECORD (not text / not JSON): ``RecordCorrupt``, reported once
      (``entity_records.report_corrupt``: the book is held at the end of the run). The file is
      left as it is: reading it as ``{}`` made the caller's ``save()`` replace the record;
    * a corrupt non-record file (an index, a review queue: rebuilt by its writers): moved aside to
      ``.<name>.corrupt-<UTC>`` next to it, alerted, then ``{}`` - nothing is overwritten;
    * any other OSError (disk): raised - an unreadable file is never read as empty.
    """
    from src.utils.entity_records import is_record_file, read_record, report_corrupt
    from src.utils.stop_cause import RecordCorrupt

    if not filepath.exists():
        return {}
    try:
        return read_record(filepath)
    except RecordCorrupt as e:
        if not filepath.read_bytes().strip():
            if is_record_file(filepath):
                _say_empty_record(filepath)
            return {}
        if is_record_file(filepath):
            report_corrupt(
                filepath,
                "locked_json",
                e,
                note=(
                    "A stored record cannot be read, so the update to it was refused and the "
                    "file left as it is; the book is held at the end of the run. Repair or "
                    "delete the file (and its S3 copy), then resume the book"
                ),
            )
            raise
        return _set_aside(filepath, e)


def _say_empty_record(filepath: Path) -> None:
    """An EMPTY record file is read as a new record (the writers never leave one: their writes are
    atomic), so its earlier content, if any, is gone: said, counted per entity."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "locked_json",
        "empty_record",
        key=(filepath.parent.name,),
        file=filepath.name,
        note="A record file was empty and is rebuilt from this update only. If it held data, "
        "restore it from its S3 copy (versioned bucket) before the next sync overwrites it",
    )


def _set_aside(filepath: Path, error: BaseException) -> Dict[str, Any]:
    """Move a corrupt non-record file aside (kept for repair) and start it afresh."""
    import datetime as _dt
    import os as _os

    from src.utils.observe import observe_error

    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    kept = filepath.with_name(f".{filepath.name}.corrupt-{stamp}")
    _os.replace(filepath, kept)
    observe_error(
        "locked_json",
        "corrupt_file_set_aside",
        file=f"{filepath.parent.name}/{filepath.name}",
        kept=kept.name,
        reason=type(error.__cause__ or error).__name__,
        note=(
            "The file was not valid JSON, so it was moved aside and started afresh. Copy any "
            "entries it held from the set-aside file back into it (or re-run the step that "
            "builds it), then delete the set-aside file"
        ),
    )
    return {}


def is_local_artifact(path: Path) -> bool:
    """A file the writers leave beside the data that must never be synced or read as data: a
    temp file mid-write (``*.tmp``) or a lock sidecar (``<file>.lock``, ``_exclusive``).
    """
    name = Path(path).name
    return name.endswith(".tmp") or name.endswith(".lock")


# The paths each thread holds the exclusive lock of: a writer called while its own thread already
# holds the path (write_json_with_lock inside locked_json) must not wait on itself - the thread lock
# is not re-entrant and a second flock on a new descriptor blocks even in the same process.
_held = threading.local()


@contextmanager
def _exclusive(filepath: Path, reentrant: bool = True):
    """Hold ``filepath``'s exclusive lock: a per-path threading lock (in-process) + flock on a
    sidecar ``<path>.lock`` (cross-process; Linux/macOS, threading lock only elsewhere). The ONE
    lock for every writer (``locked_json``, ``write_json_with_lock``). Re-entrant per thread.

    Cross-process mutual exclusion is held on a STABLE sidecar lockfile that is NEVER renamed or
    unlinked - NOT on the data file's fd. The data write goes through _atomic_write_json (temp +
    os.replace), which swaps in a NEW inode; a flock held on the data fd would protect only the old,
    now-unlinked inode, so a second process could acquire an UNCONTENDED lock on the replaced file
    and the read-modify-write lost-update race would reappear (§1.0d). The data file is never opened
    with a truncating mode.

    ``reentrant=False`` (``locked_json``): a nested read-modify-write of a path this thread is
    already updating is a bug (the outer save would overwrite the inner one), so it raises.
    """
    key = str(filepath.resolve())
    held = getattr(_held, "paths", None)
    if held is None:
        held = _held.paths = set()
    if key in held:
        if not reentrant:
            raise RuntimeError(
                f"nested locked_json of {filepath.name}: the outer save would overwrite the "
                "inner update"
            )
        yield
        return
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with _get_file_lock(filepath):
        held.add(key)
        try:
            if platform.system() in ("Linux", "Darwin"):
                import fcntl

                lock_path = filepath.with_name(filepath.name + ".lock")
                with open(
                    lock_path, "a+", encoding="utf-8"
                ) as lf:  # O_CREAT, no truncate
                    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            else:
                _say_thread_lock_only()
                yield
        finally:
            held.discard(key)


def _say_thread_lock_only() -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "file_lock",
        "no_cross_process_lock",
        key=(platform.system(),),
        every=10_000,
        note="This platform has no flock: writers are locked within this process only, so two "
        "processes writing the same record can lose an update. Run one writer process here",
    )


@contextmanager
def locked_json(filepath: Path):
    """Context manager that holds an exclusive lock across read-modify-write.

    Usage:
        with locked_json(path) as (data, save):
            data["events"].append(new_event)
            save(data)

    If the file doesn't exist, data is an empty dict. A corrupt file is never read as empty
    (``_read_for_update``): a record raises ``RecordCorrupt``, another file is set aside first.
    The data is read only after the lock is held (``_exclusive``).
    """
    with _exclusive(filepath, reentrant=False):
        data = _read_for_update(filepath)

        def save(new_data):
            return _guarded_save(filepath, new_data)

        yield data, save


def _repair_empty_ulids(data: Any, left: Optional[list] = None) -> list:
    """Drop an EMPTY-STRING legacy mention id (a key ending ``MentionID``), in place.

    A mention carries no id of its own any more (owner D38; it is identified by
    ``entity_records.mention_identity``), and a stored record may still hold an empty one: it is
    removed, not filled (nothing is minted). Every OTHER empty ``*ID`` / ``*_id`` value is a reference (``EventID``,
    ``Sub-eventID``, ``PlaceID`` in a mention, ...) or a record's primary key
    (``_repair_primary_key`` handles that, for schema-enforced entities): a random id there is a
    valid-looking pointer to nothing, so it is LEFT as it is and its key returned (the schema then
    decides, and the caller reports it). Never touches a non-empty value or ``None``.
    """
    left = [] if left is None else left
    if isinstance(data, list):
        for item in data:
            _repair_empty_ulids(item, left)
    elif isinstance(data, dict):
        for key, value in list(data.items()):
            if _is_empty_id(key, value):
                _fill_or_leave(data, key, left)
            elif isinstance(value, (dict, list)):
                _repair_empty_ulids(value, left)
    return left


def _is_empty_id(key: str, value: Any) -> bool:
    return value == "" and (key.endswith("ID") or key.endswith("_id"))


def _fill_or_leave(data: Dict[str, Any], key: str, left: list) -> None:
    """Drop an empty legacy mention id; note any other empty id (a reference)."""
    if key.endswith("MentionID"):
        del data[key]
    else:
        left.append(key)


def _repair_failed(
    repair: str, entity_type: str, filepath: Path, error: BaseException
) -> None:
    """A write-time self-heal crashed: the record goes on to the schema check unrepaired."""
    from src.utils.observe import observe_warn

    logger.warning(
        "write guard repair %s failed for %s", repair, filepath, exc_info=error
    )
    observe_warn(
        "file_lock",
        "repair_failed",
        repair=repair,
        entity=entity_type,
        file=filepath.name,
        error=type(error).__name__,
        note=(
            "A write-time repair crashed (traceback logged just before this line); the schema "
            "check still ran on the unrepaired record. Fix the error, then re-run the step"
        ),
    )


def _report_empty_ids(entity_type: str, filepath: Path, keys: list) -> None:
    """One counted warning per (entity, field) whose empty id was left as it is (not invented)."""
    from src.utils.observe import observe_warn_counted

    for key in sorted(set(keys)):
        observe_warn_counted(
            "file_lock",
            "empty_reference_id",
            key=(entity_type, key),
            entity=entity_type,
            field=key,
            file=filepath.name,
            note=(
                "A record was written with an empty id reference (no id is invented for it). "
                "Find the writer of this field (the step that last wrote the file) and make it "
                "set the real id or omit the field, then re-run that step"
            ),
        )


def _repair_primary_key(entity_type: str, data: Dict[str, Any], filepath: Path) -> bool:
    """Settle an entity's PRIMARY-KEY field (registry ``required_id``). True = the write may go on.

    * missing / None / empty: nothing can reference it yet, so a fresh ULID is minted (counted).
    * a valid ULID: untouched.
    * a CASE-only difference (valid lower-case ULID): upper-cased, the same id.
    * anything else (legacy fragment, wrong length, non-string): the write is REFUSED (observe_error
      naming the record and field). A random replacement would be a valid-looking pointer to
      nothing: every reference to the old value would dangle. No entity has a deterministic id
      derivable from the record alone, so none is derived.
    """
    try:
        from src.schemas.entity_registry import ENTITY_REGISTRY

        spec = next((s for s in ENTITY_REGISTRY if s.name == entity_type), None)
        if spec is None or not spec.required_id:
            return True
        return _settle_key(entity_type, spec.required_id, data, filepath)
    except Exception as e:  # noqa: BLE001 - best-effort; the schema check still runs
        _repair_failed("primary_key", entity_type, filepath, e)
        return True


def _settle_key(
    entity_type: str, pk: str, data: Dict[str, Any], filepath: Path
) -> bool:
    """The per-value rules of ``_repair_primary_key`` (True = the write may go on)."""
    val = data.get(pk)
    if isinstance(val, str) and _ULID_RE.match(val):
        return True
    if val is None or val == "":
        data[pk] = new_ulid()
        _report_rekey(entity_type, pk, filepath, val, data[pk])
        return True
    if isinstance(val, str) and val.isascii() and _ULID_RE.match(val.upper()):
        # ascii only: str.upper() maps some non-ASCII characters to ASCII letters
        data[pk] = val.upper()
        _report_case_fixed(entity_type, pk, filepath)
        return True
    _refuse_malformed_key(entity_type, pk, filepath, val)
    return False


def _report_rekey(
    entity_type: str, pk: str, filepath: Path, old: Any, new: str
) -> None:
    """A record WITHOUT a primary key got a fresh one (its own identity; nothing referenced it)."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "file_lock",
        "primary_key_minted",
        key=(entity_type,),
        entity=entity_type,
        field=pk,
        file=filepath.name,
        note="A record without its primary key got a fresh ULID (its own identity; nothing "
        "referenced it). Find why its writer left it out if this repeats",
    )


def _report_case_fixed(entity_type: str, pk: str, filepath: Path) -> None:
    """A lower-case ULID primary key was upper-cased (counted, so a producer that keeps writing
    lower-case ids is visible)."""
    from src.utils.observe import _safe, observe_warn_counted

    observe_warn_counted(
        "file_lock",
        "primary_key_case_fixed",
        key=(entity_type, pk),
        entity=entity_type,
        field=pk,
        file=_safe(filepath.name, 80),
        note=f"The {pk} string of a {entity_type} record changed case (lower to upper); the "
        "file name is unchanged. Readers compare ids as exact strings, so a reference that "
        "still holds the lower-case form no longer matches this record: find the producer "
        "that writes lower-case ids and make it emit upper-case",
    )


_malformed_alerted: set = set()  # (entity, field) already an observe_error this process


def _refuse_malformed_key(entity_type: str, pk: str, filepath: Path, old: Any) -> None:
    """Refuse a write whose primary key is malformed (and cannot be fixed by case alone).

    The FIRST refusal per (entity, field) per process is an observe_error; later ones are
    counted warnings (a whole malformed corpus is rewritten, one alert per file would flood).
    """
    from src.utils.observe import _safe, observe_error, observe_warn_counted

    name = _safe(filepath.name, 80)
    logger.error(
        "BLOCKED %s write (%s): malformed primary key %s",
        entity_type,
        name,
        pk,
    )
    _note_refusal(f"malformed primary key {pk}", alerted=True)
    note = (
        f"The record was NOT written: its {pk} is not a valid ULID and a new random id "
        "would orphan every reference to it. It is refused on EVERY rewrite until repaired. "
        f"List them all: jq -r '.{_safe(pk, 60)}' output/{_safe(entity_type, 60)}/*.json | "
        "grep -vE '^[0-9A-HJKMNP-TV-Z]{26}$'. Find the real id (search output/ for the old "
        "value, or the record's source) and set it in the record, or delete the record and "
        "re-run the step that produced it"
    )
    with _file_locks_guard:
        first = (entity_type, pk) not in _malformed_alerted
        _malformed_alerted.add((entity_type, pk))
    fields: Dict[str, Any] = {
        "entity": entity_type,
        "field": pk,
        "file": name,
        "old": _safe(old, 60),
    }
    if first:
        observe_error("file_lock", "primary_key_malformed", note=note, **fields)
    else:
        observe_warn_counted(
            "file_lock",
            "primary_key_malformed",
            key=(entity_type, pk),
            note=note,
            **fields,
        )


def _repair_schema_version(
    entity_type: str, data: Dict[str, Any], filepath: Path
) -> None:
    """Validate + fix an IMPOSSIBLE ``_schema_version`` (treat it like a ULID: detect-and-repair).

    A record being written cannot legitimately carry a version NEWER than its entity's current
    target — that is either corruption or an LLM hallucination on a fresh extraction. Left alone,
    such a "future" version makes the version-aware guard skip schema validation ("allow AS-IS").
    So repair any present version that is strictly greater than the target down to the target,
    forcing real schema validation. A missing/empty version (handled as strict "ok") and a
    legitimately-OLD version (<= target, the real upgrade path) are left untouched. Fail-safe.
    """
    try:
        from src.schemas import ENTITY_SCHEMA_VERSIONS, _version_tuple, entity_version

        if entity_type not in ENTITY_SCHEMA_VERSIONS:
            return
        declared = str(data.get("_schema_version", "")).strip()
        if not declared:
            return  # no version -> handled as strict "ok"; don't invent one here
        target = entity_version(entity_type)
        if _version_tuple(declared) > _version_tuple(target):
            data["_schema_version"] = target
            logger.warning(
                "Auto-repaired %s _schema_version (%s): %r is NEWER than target %s — "
                "impossible for a write (hallucinated/corrupt); reset to target so the record "
                "is actually schema-validated",
                entity_type,
                filepath.name,
                declared,
                target,
            )
    except Exception as e:  # noqa: BLE001 - best-effort; the schema check still runs
        _repair_failed("schema_version", entity_type, filepath, e)


_LEGACY_ID_CLOSED_ENTITIES = frozenset({"bibliography", "images", "maps"})


def _say_dropped_language(entity_type: str, filepath: Path, value: Any) -> None:
    """A dropped source_language other than the constant "English" may have been a real signal
    (Grok naming the person's or group's language): say it, never silently."""
    if value in (None, "", "English"):
        return
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "write_json",
        "record_language_dropped",
        key=(entity_type, str(value)[:20]),
        every=50,
        entity=entity_type,
        file=filepath.name,
        value=str(value)[:40],
        note='a person / group record\'s source_language other than "English" was dropped '
        "(the record carries none since people 2.37 / people_groups 2.35; a mention has its own "
        "language). If such values carry meaning, record them on the mention or as a fact",
    )


def _prepare_record(entity_type: str, filepath: Path, data: Dict[str, Any]) -> None:
    """The guard's in-place preparation before the schema check: drop legacy mention ids (and
    report empty references), attach the advisory semantic flags, and de-duplicate result lists.
    None of it changes the allow/block decision; each failure is said."""
    # D38: a stored record of an entity whose schema is CLOSED where the old ids sat (bibliography
    # ``mentions`` items, the images and maps top level) is written without the legacy mention-id
    # keys (no value is invented); the other entities' mention items are open and keep theirs.
    if entity_type in _LEGACY_ID_CLOSED_ENTITIES:
        from src.schemas.version_steps import drop_mention_ids

        drop_mention_ids(data)
    # item 9: a person or group is written without the constant source_language every extractor
    # (and the extraction examples) put there - one rule, here, for every writer
    from src.schemas.version_steps import NO_RECORD_LANGUAGE, drop_source_language

    if entity_type in NO_RECORD_LANGUAGE:
        _say_dropped_language(entity_type, filepath, data.get("source_language"))
        drop_source_language(data)
    try:
        empty = _repair_empty_ulids(data)
        if empty:
            _report_empty_ids(entity_type, filepath, empty)
    except (
        Exception
    ) as e:  # noqa: BLE001 - repair is best-effort; the schema still checks
        _repair_failed("empty_mention_ids", entity_type, filepath, e)

    # Advisory semantic quality flags (ocean coords, out-of-window dates, unresolvable citations):
    # observability only - they never alter content fields.
    _annotate_semantic_flags(filepath, data)

    # Centralized result de-duplication (RESULT_DEDUP_DESIGN.md): collapse duplicate result-list
    # entries by SOURCE-URL identity (upsert: refresh checked_at + safe-merge, never downgrade;
    # different URLs preserved = corroboration) uniformly for every entity.
    try:
        from src.utils.result_dedup import dedup_entity as _dedup_entity

        if entity_type:
            _dedup_entity(data, entity_type)
    except Exception as e:  # noqa: BLE001 - dedup must never block a write
        _advisory_failed("result_dedup", entity_type, e)


_refusal = (
    threading.local()
)  # this thread's latest guard refusal: (reason, already_alerted)
_refusal_alerted: set = (
    set()
)  # (entity, reason) already sent as an observe_error this process


def _note_refusal(reason: str, alerted: bool = False) -> None:
    """Remember why the guard just refused a record, for the caller's single `_alert_refused`.
    ``alerted``: the refusing check already raised its own alert (guard_failed)."""
    _refusal.value = (reason, alerted)


def last_refusal_reason() -> str:
    """Why the write guard last refused a record on this thread (the validator keyword and the
    field names, never record values; sanitised, at most 160 characters), or "unknown".
    """
    from src.utils.observe import _safe

    return _safe(getattr(_refusal, "value", ("unknown", False))[0], 160)


def _alert_refused(scope: str, filepath: Path, entity: Optional[str] = None) -> None:
    """The ONE alert for a record the write guard refused (write_json_with_lock and locked_json's
    save share it, so a refusal is never alerted twice). Every refusal is a counted warning keyed
    (entity, reason); the FIRST of each (entity, reason) per process is also an observe_error
    (SNS/Slack; observe_error is itself limited to one per scope.event per window and a global
    cap, so a 1000-record cluster is a handful of messages, and the count rides on the warning).
    """
    from src.utils.observe import _safe, observe_error, observe_warn_counted

    reason, alerted = getattr(_refusal, "value", ("unknown", False))
    _refusal.value = ("unknown", False)
    entity = entity or _resolve_entity_type(filepath)
    reason = _safe(reason, 160)
    note = (
        f"the record was NOT written: fix the producer of {_safe(entity, 60)} records (the "
        "schema error names the field) and re-run the step for the book"
    )
    if alerted:
        return  # the refusing check (guard_failed) already alerted with its own fix
    observe_warn_counted(
        scope,
        "update_refused_count",
        key=(entity, reason),
        note=note,
        entity=entity,
        reason=reason,
    )
    with _file_locks_guard:
        first = (entity, reason) not in _refusal_alerted
        _refusal_alerted.add((entity, reason))
    if first:
        observe_error(
            scope,
            "update_refused",
            entity=entity,
            file=filepath.name,
            reason=reason,
            note=note,
        )


def _validate_entity(
    filepath: Path, data: Dict[str, Any], record_stats: bool = True
) -> bool:
    """Central write-time guard. Returns True if the write should proceed.

    Resolves the entity from the output path, repairs empty/None/invalid ULID fields, then
    jsonschema-validates against the enforced schema (version-aware). On a genuine schema
    violation it LOGS (path + validator keyword only, never record values) and returns False
    (BLOCK the write). Returns True for a non-entity file or an entity with no enforced schema;
    False (refused, alerted) when the schema or validator itself fails. Validation is
    UNCONDITIONAL — there is no opt-out env.

    ``record_stats``: when False, outcomes are NOT fed to the validation-stats catcher — used by
    pre-write checks so the subsequent real write is the single recording point (no double-count).
    """
    _refusal.value = ("unknown", False)
    if _is_non_entity_file(filepath):
        return True
    entity_type = _resolve_entity_type(filepath)
    _prepare_record(entity_type, filepath, data)
    schema = _schema_for_entity(entity_type, filepath)
    if schema is _GUARD_BROKEN:
        _note_refusal("guard_failed", alerted=True)
        if record_stats:
            _record_stat(entity_type, "block", "guard_failed", "unknown")
        return False
    if schema is None:
        return True  # not a schema-enforced entity

    # Auto-repair a missing/empty/malformed PRIMARY-KEY ULID. The PK (PersonID/PlaceID/…) is the
    # record's OWN identity, minted locally (new_ulid()) — it is NOT a reference to another
    # record, so synthesizing one loses nothing and orphans nothing, and needs NO reanalysis of
    # the record. This heals PK-corrupt records (incl. legacy fragments) in-place across ALL
    # features instead of blocking them. Reference IDs (EventID/Sub_eventID)
    # are deliberately NOT regenerated here (that would orphan the link) — only the entity's own
    # required_id primary key.
    if not _repair_primary_key(entity_type, data, filepath):
        return _blocked_key(entity_type, record_stats)
    # Treat _schema_version like a ULID: validate + fix. An LLM can hallucinate a version on a
    # freshly-extracted record (never legitimate — the writer stamps the real one), and a version
    # STRICTLY NEWER than this entity's target would hit the "future -> allow AS-IS" branch below
    # and BYPASS schema validation entirely. So repair an impossible (future / malformed-but-high)
    # version to the real target BEFORE the version-status check, forcing real validation. A
    # legitimately-OLD version (<= target) is left intact so the real upgrade/old-record path runs.
    _repair_schema_version(entity_type, data, filepath)

    status, target = _version_status(data, entity_type, filepath)
    if status == "guard_failed":
        _note_refusal("guard_failed", alerted=True)
        if record_stats:
            _record_stat(entity_type, "block", "guard_failed", "unknown")
        return False
    if status == "future":
        logger.warning(
            "Allowing %s write (%s) AS-IS: record schema %s is NEWER than target %s",
            entity_type,
            filepath.name,
            data.get("_schema_version"),
            target,
        )
        if record_stats:
            _record_stat(entity_type, "allow", None, "future")
        return True

    return _run_schema_validation(
        data, schema, entity_type, filepath, status, target, record_stats
    )


def _blocked_key(entity_type: str, record_stats: bool) -> bool:
    """The guard's refusal of a malformed primary key (already alerted): record it, say False."""
    if record_stats:
        _record_stat(entity_type, "block", "malformed_primary_key", "unknown")
    return False


def _record_stat(
    entity: str, outcome: str, keyword: Optional[str], version_state: str
) -> None:
    """Forward a guard outcome to the validation-stats catcher. Fail-safe: telemetry must never
    break the guard, so any import/record error is swallowed."""
    try:
        from src.utils.validation_stats import record_validation

        record_validation(entity, outcome, keyword, version_state)
    except Exception as e:  # noqa: BLE001 - telemetry must never break the guard
        _advisory_failed("validation_stats", entity, e)


def _record_record_quality(
    entity: str, data: Dict[str, Any], version_state: str
) -> None:
    """Forward low-information + semantic-flag observations for an ALLOWED record to the catcher
    (allow_empty / allow_flagged). Fail-safe: telemetry must never break the guard."""
    try:
        from src.utils.validation_stats import record_record_quality

        record_record_quality(entity, data, version_state)
    except Exception as e:  # noqa: BLE001 - telemetry must never break the guard
        _advisory_failed("record_quality_stats", entity, e)


def _is_non_entity_file(filepath: Path) -> bool:
    """True for metadata/index/report/tracking files that carry no entity schema: the ONE list
    of record files, src/utils/entity_records.is_record_file (DRY)."""
    from src.utils.entity_records import is_record_file

    return not is_record_file(filepath)


def _stamp_entity(filepath: Path, explicit: Optional[str] = None) -> Optional[str]:
    """The entity whose schema version to stamp on ``filepath``, or None to NOT stamp.

    One rule for every writer (write_json_with_lock and locked_json):
    * a non-record file (index.json, reports, sidecars, dotfiles) is NEVER stamped, even if the
      caller passed ``entity=``: stamping it inserts ``_schema_version`` / ``_last_updated`` as if
      they were names in a name->file index;
    * else an explicit entity wins;
    * else a KNOWN entity record is stamped with its own version, resolved from the path;
    * an unknown location returns None here; write_json_with_lock keeps its prior fallback for it.
    Before this, ~30 write_json_with_lock callers omitted ``entity=`` and every one stamped the MINIMUM
    version (2.24): logistics/casualties/events then failed the validator's A1 check, and every
    entity index.json was polluted with the stamp keys (XChannel-8 dev E2E, 2026-11-06).
    """
    if _is_non_entity_file(filepath):
        return None
    if explicit:
        return explicit
    from src.schemas import ENTITY_SCHEMA_VERSIONS

    inferred = _resolve_entity_type(filepath)
    return inferred if inferred in ENTITY_SCHEMA_VERSIONS else None


def _resolve_entity_type(filepath: Path) -> str:
    """Entity type from the path. Events are the exception: they live at
    output/content/<Book>/<chapter>-event.json (parent is the BOOK), so resolve them by their
    '-event.json' filename suffix rather than the parent dir."""
    if filepath.name.endswith("-event.json"):
        return "events"
    parent = filepath.parent.name
    # output/external_maps/ records ARE maps records (MapID + MAPS_OUTPUT_SCHEMA) written by the
    # Phase-3 live-web map import; alias to the registered 'maps' entity so they are schema-
    # validated + version-stamped + counted by validation_stats instead of silently bypassing the
    # guard (an unregistered dir name resolves to no schema -> fail-safe allow = unvalidated write).
    if parent == "external_maps":
        return "maps"
    return parent


_guard_failures: set = set()  # (check, entity) whose traceback was logged
# _schema_for_entity's answer when the guard itself failed (registry/schema could not load): the
# write is BLOCKED, never let through unchecked.
_GUARD_BROKEN: Dict[str, Any] = {}


def _guard_failed(
    check: str, entity_type: str, filepath: Path, error: BaseException
) -> None:
    """The write guard could not run one of its checks: the write is refused (loud, actionable).
    Logged with the traceback so the cause is in the log the note points to."""
    from src.utils.observe import observe_error

    with _file_locks_guard:
        first = (check, entity_type) not in _guard_failures
        _guard_failures.add((check, entity_type))
    # the traceback once per (check, entity): a broken schema fails every write of the entity
    logger.error(
        "write guard %s failed for %s",
        check,
        filepath.name,
        exc_info=error if first else None,
    )
    observe_error(
        "file_lock",
        "guard_failed",
        check=check,
        entity=entity_type,
        file=filepath.name,
        error=type(error).__name__,
        note=(
            "The write guard could not check this record, so the write was REFUSED (nothing "
            "was written). Fix the error in the traceback logged with the first "
            "'write guard <check> failed' line (a schema or registry bug), then re-run the step"
        ),
    )


def _schema_for_entity(entity_type: str, filepath: Path):
    """Return the enforced schema dict for an entity, or None if it is not a schema-enforced
    entity. ``_GUARD_BROKEN`` when the
    registry or the schema cannot be loaded: the caller refuses the write.
    """
    try:
        from src.schemas.entity_registry import ENTITY_REGISTRY, load_schema

        spec = next((s for s in ENTITY_REGISTRY if s.name == entity_type), None)
        if spec is None:
            return None  # not a schema-enforced entity
        return load_schema(spec)
    except (
        Exception
    ) as e:  # noqa: BLE001 - registry/schema unavailable -> refuse the write
        _guard_failed("schema_load", entity_type, filepath, e)
        return _GUARD_BROKEN


def _version_status(data: Dict[str, Any], entity_type: str, filepath: Path):
    """Resolve the version-aware status via schema_contract, applying the version-less rule.

    Returns (status, target). On 'upgraded', `data` is updated in place with the upgraded
    record so the upgraded form is what gets persisted. A record with NO declared
    _schema_version is treated as 'ok' (strict) — it is malformed, not legitimately old.
    ``("guard_failed", "")`` when the contract itself fails (the caller refuses the write).
    """
    try:
        from src.schemas import entity_version
        from src.schemas.schema_contract import read_record

        target = entity_version(entity_type)
        record, status = read_record(data, target, strict=False)
    except Exception as e:  # noqa: BLE001 - the contract is part of the guard: refuse
        _guard_failed("version_contract", entity_type, filepath, e)
        return "guard_failed", ""

    declared_version = str(data.get("_schema_version", "")).strip()
    if status == "needs_upgrade" and not declared_version:
        status = "ok"
    if status == "upgraded" and record is not data:
        data.clear()
        data.update(record)
    return status, target


def _has_identity_floor(entity_type: str, data: Dict[str, Any], filepath: Path) -> bool:
    """The non-negotiable identity invariant that applies to EVERY schema version: the entity's
    primary-key ID must be present + non-empty. A record missing its PK is corrupt regardless of
    version (the PK was never a newly-added field), so the lenient 'needs_upgrade' path must NOT
    excuse it. Returns True if the identity floor holds (or the entity has no required_id);
    False (refuse, alerted) when the check itself fails.
    """
    try:
        from src.schemas.entity_registry import ENTITY_REGISTRY

        spec = next((s for s in ENTITY_REGISTRY if s.name == entity_type), None)
        if spec is None or not spec.required_id:
            return True
        return bool(data.get(spec.required_id))
    except Exception as e:  # noqa: BLE001 - the floor cannot be shown to hold: refuse
        _guard_failed("identity_floor", entity_type, filepath, e)
        return False


def _run_schema_validation(
    data: Dict[str, Any],
    schema: Dict[str, Any],
    entity_type: str,
    filepath: Path,
    status: str,
    target: str,
    record_stats: bool = True,
) -> bool:
    """jsonschema-validate; block on violation unless the record legitimately predates a
    current constraint (needs_upgrade). Logs only the JSON path + validator keyword (no values).
    """
    import jsonschema
    from jsonschema.exceptions import best_match

    from src.schemas.schema_contract import get_validator

    try:
        error = best_match(get_validator(schema).iter_errors(data))
        if error is not None:
            raise error
        # Cross-field consistency jsonschema can't express: bibliography alt_title must be
        # identical at top-level and inside citation (the two copies must never drift).
        if not _bibliography_alt_title_ok(
            data, entity_type, filepath, status, record_stats
        ):
            return False
        if record_stats:
            _record_stat(entity_type, "allow", None, status)
            _record_record_quality(entity_type, data, status)
        return True
    except jsonschema.ValidationError as e:
        return _handle_schema_validation_error(
            e, data, entity_type, filepath, status, target, record_stats
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - the validator itself failed: refuse, never allow unchecked
        _guard_failed("validate", entity_type, filepath, e)
        _note_refusal("guard_failed", alerted=True)
        if record_stats:
            _record_stat(entity_type, "block", "guard_failed", status)
        return False


def _bibliography_alt_title_ok(
    data: Dict[str, Any],
    entity_type: str,
    filepath: Path,
    status: str,
    record_stats: bool,
) -> bool:
    """Bibliography cross-field const check: top-level alt_title must equal citation.alt_title.
    Returns False (and logs/records the block) on drift; True otherwise. Preserves exactly.
    """
    if entity_type == "bibliography" and isinstance(data, dict):
        cit = data.get("citation")
        if isinstance(cit, dict) and data.get("alt_title") != cit.get("alt_title"):
            logger.error(
                "BLOCKED %s write (%s): const at alt_title (top-level != citation.alt_title)",
                entity_type,
                filepath.name,
            )
            _note_refusal("const at alt_title")
            if record_stats:
                _record_stat(entity_type, "block", "const", status)
            return False
    return True


def _handle_schema_validation_error(
    e: Any,
    data: Dict[str, Any],
    entity_type: str,
    filepath: Path,
    status: str,
    target: str,
    record_stats: bool,
) -> bool:
    """Handle a jsonschema.ValidationError: allow a needs_upgrade record that has its identity
    floor (warn), else BLOCK. Preserves exactly the original log text/levels + stat calls.
    """
    loc = "/".join(str(p) for p in e.absolute_path) or "<root>"
    reason = f"{e.validator} at {loc}"
    # ACTIONABLE ALARMS: for additionalProperties, name the EXACT offending key(s) — '<root>' alone
    # is not actionable (you can't fix a field you can't see). jsonschema puts the unexpected keys
    # in e.message ("Additional properties are not allowed ('x','y' were unexpected)"); surface them.
    if e.validator == "additionalProperties":
        import re as _re

        extras = _re.findall(r"'([^']+)'", str(getattr(e, "message", "")))
        if extras:
            reason = f"additionalProperties at {loc}: unexpected {extras}"
    if status == "needs_upgrade" and _has_identity_floor(entity_type, data, filepath):
        logger.warning(
            "Allowing pre-%s %s write (%s) despite current-schema violation (%s): "
            "no registered upgrader — needs targeted reprocess/upgrade",
            target,
            entity_type,
            filepath.name,
            reason,
        )
        if record_stats:
            _record_stat(entity_type, "allow_warn", str(e.validator), "needs_upgrade")
            _record_record_quality(entity_type, data, "needs_upgrade")
        return True
    from src.utils.observe import _safe

    # reason carries model-supplied key names: one sanitized token, so it cannot forge a line
    logger.error(
        "BLOCKED schema-invalid %s write (%s): %s",
        entity_type,
        filepath.name,
        _safe(reason, 300),
    )
    _note_refusal(reason)
    if record_stats:
        _record_stat(entity_type, "block", str(e.validator), status)
    return False


def write_json_with_lock(
    filepath: Path,
    data: Dict[str, Any],
    entity: Optional[str] = None,
    keep_last_updated: bool = False,
) -> bool:
    """Write JSON file with file locking for concurrent access. Returns True if the record was
    written, False if the central guard BLOCKED it (schema-invalid). Callers may gate follow-on
    work (e.g. metrics) on the return value instead of a separate pre-check.

    `entity` selects the per-entity schema version to stamp. When omitted it is resolved from the
    path (see ``_stamp_entity``): a known entity dir (or ``*-event.json``) gets its own version;
    a non-record file (index.json, reports, sidecars) is not stamped; only an UNKNOWN location
    falls back to the MIN version across entities. Passing ``entity`` explicitly is still preferred.

    ``keep_last_updated``: a metadata-only rewrite (e.g. a schema-version stamp with no content
    change) keeps the record's own ``_last_updated``, so change detection downstream (incremental
    publish / re-embedding) does not see an unchanged record as new.
    """
    from src.schemas import inject_metadata

    prior_updated = data.get("_last_updated") if keep_last_updated else None

    # Validate FIRST, on the record's TRUE incoming _schema_version — the version-aware guard
    # (read_record) must see the real version to apply upgrades / allow legitimately-old records.
    # Stamping BEFORE validation would overwrite the incoming version with current and defeat
    # that logic (an old record would be judged against current and wrongly blocked). Only after
    # the guard approves do we stamp the current version + last-updated.
    if not _validate_entity(filepath, data):
        # Schema-invalid record — do NOT persist it. Most of the ~80 callers ignore this False,
        # so the refusal is alerted HERE, once, for all of them.
        _alert_refused("write_json", filepath)
        return False
    stamp = _stamp_entity(filepath, entity)
    if stamp:
        inject_metadata(data, entity=stamp)
    elif not _is_non_entity_file(filepath):
        inject_metadata(data)  # unknown location: prior fallback (minimum version)
    if prior_updated:
        data["_last_updated"] = prior_updated
    filepath.parent.mkdir(parents=True, exist_ok=True)
    _check_disk_space(filepath)
    # Under the SAME exclusive lock as locked_json (it took none before, so a write could land in
    # the middle of another writer's read-modify-write and be overwritten by it), then the
    # crash-atomic + durable write (temp + fsync + os.replace) shared with locked_json.
    with _exclusive(filepath):
        _atomic_write_json(filepath, data)
    return True


class WriteRefused(RuntimeError):
    """The write guard refused a record (already alerted centrally as write_json.update_refused)."""


def write_json_or_raise(
    filepath: Path, data: Dict[str, Any], entity: Optional[str] = None
) -> None:
    """write_json_with_lock for callers with no sensible way to continue after a refusal (report /
    crosswalk / row files): a refused record raises WriteRefused instead of vanishing silently.
    """
    if not write_json_with_lock(filepath, data, entity=entity):
        raise WriteRefused(f"write guard refused {filepath.name}; nothing was written")


_MIN_FREE_BYTES = 50 * 1024 * 1024


def _check_disk_space(filepath: Path) -> None:
    """Refuse a write with under 50 MB free (a full disk truncates the temp file). Checked on
    every path: it used to skip anything under /tmp, which is where the ECS task writes.
    """
    import shutil

    free = shutil.disk_usage(filepath.parent).free
    if free < _MIN_FREE_BYTES:
        raise OSError(
            f"Low disk space ({free // 1024 // 1024}MB free) — aborting write to {filepath.name}"
        )


# Phase-1 parse: a chapter is useless with no readable paragraphs. Below this -> allow_empty flag
# (still written — an empty plate/figure page can be legitimate), never a block.
_PARSED_MIN_PARAGRAPHS = 1


def _usable_paragraph_count(data: Dict[str, Any]) -> int:
    paras = data.get("paragraphs") if isinstance(data, dict) else None
    if not isinstance(paras, list):
        return 0
    return sum(
        1
        for p in paras
        if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip()
    )


def guard_parsed_content(name: str, data: Dict[str, Any]) -> bool:
    """Validate + flag Phase-1 parsed content (shared by the local AND S3/Lambda writers so there
    is ONE validation definition). Returns False if schema-INVALID (caller must NOT persist it),
    True otherwise. Records block/allow/allow_empty to the catcher under entity ``parsed``. ``name``
    is a basename for the log (never content). A validator/import error REFUSES the parse
    (alerted, ``_guard_failed``) like the entity guard: a re-parse is local and idempotent, an
    unchecked parse is not recoverable downstream."""
    import jsonschema
    from jsonschema.exceptions import best_match

    try:
        from src.schemas.parsed_output import PARSED_OUTPUT_SCHEMA
        from src.schemas.schema_contract import get_validator

        error = best_match(get_validator(PARSED_OUTPUT_SCHEMA).iter_errors(data))
        if error is not None:
            raise error
    except jsonschema.ValidationError as e:
        loc = "/".join(str(p) for p in e.absolute_path) or "<root>"
        logger.error(
            "BLOCKED invalid parsed output (%s): %s at %s", name, e.validator, loc
        )
        _record_stat("parsed", "block", str(e.validator), "ok")
        _note_refusal(f"{e.validator} at {loc}")
        _alert_refused("write_json", Path(name), entity="parsed")
        return False
    except Exception as e:  # noqa: BLE001 - the guard could not check: refuse
        _guard_failed("parsed_validate", "parsed", Path(name), e)
        _record_stat("parsed", "block", "guard_failed", "ok")
        return False
    # the stats are advisory: _record_stat absorbs (and says) its own failures
    if _usable_paragraph_count(data) < _PARSED_MIN_PARAGRAPHS:
        _record_stat("parsed", "allow_empty", "below_floor", "ok")
    else:
        _record_stat("parsed", "allow", None, "ok")
    return True


def write_parsed_with_guard(filepath: Path, data: Dict[str, Any]) -> bool:
    """Guarded LOCAL writer for Phase-1 ``*-parsed.json`` (HIGH-4b): guard_parsed_content() then
    atomic write. Returns True if written, False if BLOCKED (garbage not persisted). The S3/Lambda
    path calls guard_parsed_content() directly before its own storage.write_json — same validation.
    Deliberately omits the low-disk pre-check + flock of write_json_with_lock (single producer per
    parsed path, re-parse idempotent → entity-grade locking unnecessary); the write itself is the
    shared crash-atomic one."""
    if not guard_parsed_content(filepath.name, data):
        return False

    filepath.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(filepath, data)
    return True


# Public names for writers outside this module that must take the same lock and write the same
# way (ecs_entrypoint's schema stamping): one lock, one atomic write.
exclusive_lock = _exclusive
atomic_write_json = _atomic_write_json

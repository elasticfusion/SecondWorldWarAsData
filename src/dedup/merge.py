"""Shared merge logic for dedup — used by both ECS scripts and Lambda.

Handles people merge, generic entity merge, event ref updates (``ref_rebase``), and index updates.

THE merge order, for people and every generic entity type (see ``MergeBatch``): write the
survivor, update the name index, store the merge pointer, repoint every ref to the old id in ONE
scan of the corpus (never rewriting the loser's own primary key), and only then delete the loser.
The loser file is the retry marker: a crash at any point leaves it, and the next dedup pass
finishes the merge (every step is idempotent).

Undo material of every merge (written before the loser is deleted; the ECS final sync uploads
the directory to S3 as ``dedup/backups/<entity>/<file>``, where old versions are kept forever):

  dedup/backups/<entity>/<loser_file>                          the loser, as it was
  dedup/backups/<entity>/<winner_file>.pre-merge.<loser_file>  the winner just before this merge
  dedup/backups/<entity>/<loser_file>.merge.json               {entity, loser_file, loser_id,
      winner_file, winner_id, winner_pre_merge_file, merged_at (UTC ISO), source:
      "pipeline-dedup", book (BOOK_NAME or "")}

A same-name re-backup is a new S3 version. A winner that took several losers has one
``.pre-merge.<loser_file>`` per loser (each is the winner before THAT merge).
"""

import copy
import json
import logging
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.dedup.field_union import conflict_note, union_fields
from src.dedup.rank_grades import fuller_name

from src.dedup.ref_rebase import ENTITY_DIR_PK
from src.dedup.ref_rebase import NO_SUBEVENT_REFS as _NO_SUBEVENT_REFS
from src.dedup.ref_rebase import rebase_corpus
from src.dedup.ref_rebase import ref_key_for as _ref_key_for
from src.extraction.people import merge_person
from src.utils.entity_records import (
    has_source_link,
    is_record_file,
    merge_images,
    merge_map_mentions,
    merge_mentions,
)
from src.utils.index_keys import index_key
from src.utils.text_utils import collapse_text
from src.utils.observe import (
    observe,
    observe_error,
    observe_info,
    observe_warn_counted,
)

# The rebase lives in ref_rebase. Its names as this module has always exported them
# (scripts/undo_merge.py, scripts/merge_dates.py, scripts/merge_equipment.py and tests import
# them from here) are re-exported.
from src.dedup.ref_rebase import ENTITY_DIR_PK as _ENTITY_DIR_PK  # noqa: E402,F401
from src.dedup.ref_rebase import (  # noqa: E402,F401
    ID_FIELD_TO_REF_KEY as _ID_FIELD_TO_REF_KEY,
    REBASED_ID_FIELDS as _REBASED_ID_FIELDS,
    _rebase_event_file,
    _repoint_refs,
    update_event_refs,
)

# (entity directory, merged-away id, survivor id, the merged-away record's images[])
PhotoMove = Tuple[str, str, str, List[Dict[str, Any]]]

logger = logging.getLogger(__name__)


def load_for_merge(path: Path, entity: str) -> Optional[Dict]:
    """The record in ``path`` brought to the current schema (``schema_contract.bring_forward``),
    or None: unreadable JSON or a record that cannot be used (wrong shape, needs the upgrade
    release, newer code) is said and left unchanged, so it is never merged into or deleted and
    one bad record never stops a merge (owner 2026-11-25, D2-7)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        observe_error(
            "dedup",
            "merge_load_error",
            entity=entity,
            file=Path(path).name[:120],
            error=type(e).__name__,
            produced=0,
            note="the record is not readable JSON, so it was not merged and was left as it is: "
            "restore its previous S3 version (the bucket is versioned) or remove it, then "
            "re-run the merge",
        )
        return None
    return usable_for_merge(data, entity, Path(path).name)


def member_file_name(member: Any) -> str:
    """A duplicate-report member's file name, or "" when it has none or it is not a plain record
    file name (a path, "..", not ``.json``, an index / dotfile / lock: the report is built from
    record names, so a name is never trusted as a path or as a file a merge may delete).
    """
    name = str(member.get("filename") or "").strip() if isinstance(member, dict) else ""
    if (
        not name
        or "/" in name
        or "\\" in name
        or ".." in name
        or not name.isprintable()
    ):
        return ""  # (not printable: a control / invisible character could forge a log line)
    if not name.endswith(".json") or not is_record_file(Path(name)):
        return ""
    return name


def usable_for_merge(data: Any, entity: str, name: str) -> Optional[Dict]:
    """``data`` brought to the current schema, or None (said: ``schema.not_usable``). The one check
    every merge path makes on a record it has read (the ECS dedup and the Review UI)."""
    from src.schemas.schema_contract import bring_forward, say_unusable

    out = bring_forward(data, entity)
    if not out.usable:
        say_unusable(logger, entity, name, out)
        return None
    return out.record


_OWN_NAME_FIELDS = (
    "name",
    "group_name",
    "current_name",
    "common_name",
    "canonical_name",
)


def extend_aliases(aliases: List, names: List, own: Any = ()) -> None:
    """Append (in place) each non-empty name of ``names`` to ``aliases`` unless it is already there
    or one of ``own`` (the record's own names), case-insensitively. The ONE alias union of every
    merge (the ECS dedup, the Review UI): a merged-away record's names stay findable on the
    survivor (owner 2026-11-25, D3 R2)."""
    seen = {str(n).strip().lower() for n in own if n} | {
        str(a).strip().lower() for a in aliases
    }
    for name in names:
        text = name.strip() if isinstance(name, str) else ""
        if text and text.lower() not in seen:
            aliases.append(text)
            seen.add(text.lower())


def own_names(record: Dict) -> List:
    """The record's own names (never added to its aliases)."""
    return [record.get(f) for f in _OWN_NAME_FIELDS]


def add_aliases(record: Dict, names: List) -> None:
    """``extend_aliases`` on ``record['aliases']`` (created when absent)."""
    aliases = record.get("aliases")
    if not isinstance(aliases, list):
        aliases = []
    extend_aliases(aliases, names, own_names(record))
    record["aliases"] = aliases


def _record_id(record: Dict, entity_dir_name: str, id_field: str) -> str:
    """Resolve a record's REAL primary-key value. Prefer the entity-dir's canonical PK
    (so people_groups reads GroupID even when the caller passed the PeopleGroupID alias),
    then the passed id_field, then the alias — whichever is actually present."""
    pk = ENTITY_DIR_PK.get(entity_dir_name)
    for field in (pk, id_field):
        if field:
            val = record.get(field, "")
            if val:
                return val
    return ""


def _write_entity_guarded(filepath: Path, data: Dict) -> bool:
    """Write an ENTITY record through the central schema write-guard.

    Dedup/merge previously wrote merged entity records with raw json.dump, bypassing the
    write-guard — so a malformed merge (e.g. a person record missing PersonID/name) could be
    persisted. Routing through write_json_with_lock makes every merged entity schema-validated:
    an invalid record is BLOCKED + logged, never written. Entity is derived from the parent dir
    (output/<entity>/<file>.json), matching the guard's path-based resolution. Returns True if
    written, False if the guard blocked it.
    """
    from src.utils.file_lock import write_json_with_lock

    # False = the schema guard refused (it alerts once, centrally: observe_error
    # write_json/update_refused); the prior file, if any, is untouched
    if write_json_with_lock(filepath, data, entity=filepath.parent.name):
        return True
    logger.error(
        "Merge write refused by the schema guard - kept prior: %s", filepath.name
    )
    return False


def _backup_before_delete(filepath: Path) -> bool:
    """Copy file to dedup/backups/ before deletion for undo support.

    Returns True if the backup succeeded (safe to delete the original), False if it failed.
    #30: a failed backup means the delete would be UNDO-IMPOSSIBLE, so callers MUST NOT delete
    when this returns False — the merged-away file is the only remaining copy of its data. The
    failure is emitted as a loud canonical OBSERV at the point of loss.
    """
    try:
        # Find output root (parent of entity dir)
        output_root = filepath.parent.parent
        backup_dir = output_root.parent / "dedup" / "backups" / filepath.parent.name
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(filepath, backup_dir / filepath.name)
        return True
    except Exception as e:  # noqa: BLE001 - loud + fail-safe (do-not-delete) below
        observe_error(
            "dedup",
            "backup_failed",
            reason=type(e).__name__,
            file=filepath.name,
            entity=filepath.parent.name,
            note="the loser's backup under dedup/backups/ failed, so this merge was NOT done "
            "(no repoint, no delete; the merge would be undo-impossible); check the task's "
            "disk space and permissions, the next dedup run retries",
        )
        return False


def read_pre_merge(path: Path) -> Optional[bytes]:
    """The winner's bytes as they are NOW (call before the merged write), None if unreadable. Read
    under the file's lock, so a writer that is mid-update is waited for, not read half-way.
    """
    from src.utils.file_lock import _exclusive
    from src.utils.observe import observe_warn_counted

    try:
        with _exclusive(path):
            return path.read_bytes()
    except OSError as e:
        observe_warn_counted(
            "dedup",
            "pre_merge_unreadable",
            key=(path.parent.name, type(e).__name__),
            note="the winner could not be read before the merge, so this merge has no pre-merge "
            "copy and an undo can only strip the loser's contribution; check the disk",
            entity=path.parent.name,
            file=path.name,
        )
        return None


def _merge_backup_dir(loser: Path) -> Path:
    """Where the undo material of a merge of ``loser`` is kept (see the module docstring)."""
    return loser.parent.parent.parent / "dedup" / "backups" / loser.parent.name


def _sha256(payload: bytes) -> str:
    import hashlib

    return hashlib.sha256(payload).hexdigest()


def _is_retry_of_merge(
    backup_dir: Path, loser: Path, winner: Path, loser_id: str, winner_id: str
) -> bool:
    """True when ``backup_dir`` already holds the UNFINISHED undo record of THIS merge (same loser
    id into the same winner, not marked completed) and its intact pre-merge copy: an earlier run
    crashed after writing them and before deleting the loser. The copy is the winner as it was
    BEFORE the merge; the winner on disk now already holds the loser's data, so the copy must not
    be overwritten by it. A record of a COMPLETED merge is never a retry (the loser was restored or
    re-created and merges again: the winner has moved on, so its pre-merge copy is taken anew), nor
    is a copy that no longer matches the hash the record holds."""
    try:
        old = json.loads((backup_dir / f"{loser.name}.merge.json").read_text("utf-8"))
        pre = (backup_dir / f"{winner.name}.pre-merge.{loser.name}").read_bytes()
    except (OSError, ValueError):
        return False
    return (
        isinstance(old, dict)
        and not old.get("completed_at")
        and bool(loser_id)
        and old.get("loser_id") == loser_id
        and old.get("winner_id") == winner_id
        and old.get("winner_file") == winner.name
        and old.get("winner_pre_merge_sha256") in (None, _sha256(pre))
    )


def _record_merge(
    loser: Path,
    winner: Path,
    winner_pre: Optional[bytes],
    loser_id: str,
    winner_id: str,
) -> bool:
    """Write the undo material of one merge next to the loser's backup (see the module docstring
    for the scheme). True when written; False (alerted) means the caller must NOT delete the loser.
    """
    from src.utils.file_lock import _atomic_write_json, atomic_write_bytes

    entity = loser.parent.name
    try:
        backup_dir = _merge_backup_dir(loser)
        backup_dir.mkdir(parents=True, exist_ok=True)
        retry = _is_retry_of_merge(backup_dir, loser, winner, loser_id, winner_id)
        if winner_pre is not None and not retry:
            atomic_write_bytes(
                backup_dir / f"{winner.name}.pre-merge.{loser.name}", winner_pre
            )
        record = {
            "entity": entity,
            "loser_file": loser.name,
            "loser_id": loser_id,
            "winner_file": winner.name,
            "winner_id": winner_id,
            "winner_pre_merge_file": (
                f"{winner.name}.pre-merge.{loser.name}"
                if winner_pre is not None or retry
                else None
            ),
            "merged_at": datetime.now(timezone.utc).isoformat(),
            "source": "pipeline-dedup",
            "book": os.environ.get("BOOK_NAME", ""),
        }
        if winner_pre is not None and not retry:
            record["winner_pre_merge_sha256"] = _sha256(winner_pre)
        elif (
            retry
        ):  # keep the first attempt's hash and time: the copy is still the first one
            _keep_first_attempt(backup_dir / f"{loser.name}.merge.json", record)
        _atomic_write_json(backup_dir / f"{loser.name}.merge.json", record)
        return True
    except (
        Exception
    ) as e:  # noqa: BLE001 - loud + fail-safe (do-not-delete) by the caller
        observe_error(
            "dedup",
            "merge_record_failed",
            reason=type(e).__name__,
            file=loser.name,
            entity=entity,
            note="the undo record of a merge could not be written, so this merge was NOT "
            "done (no repoint, no delete); check the task's disk space and permissions, "
            "the next dedup run retries",
        )
        return False


def _keep_first_attempt(record_path: Path, record: Dict[str, Any]) -> None:
    """On a retry, the new record keeps the first attempt's hash and time (they describe the
    pre-merge copy that is kept)."""
    old = json.loads(record_path.read_text("utf-8"))
    for key in ("winner_pre_merge_sha256", "merged_at"):
        if old.get(key):
            record[key] = old[key]


def _complete_merge_record(loser: Path) -> None:
    """Mark the merge record of a retired loser completed: it is then history, never a retry of a
    later merge of a restored or re-created loser of the same name (a stale pre-merge copy must not
    be taken for that merge's). A failure is said: the record stays unfinished and the undo of this
    merge still works."""
    from src.utils.file_lock import _atomic_write_json

    path = _merge_backup_dir(loser) / f"{loser.name}.merge.json"
    if not path.exists():
        return  # no undo record was written for this loser: nothing to complete
    try:
        record = json.loads(path.read_text("utf-8"))
        record["completed_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(path, record)
    except (OSError, ValueError) as e:
        observe_warn_counted(
            "dedup",
            "merge_record_not_completed",
            key=(loser.parent.name, type(e).__name__),
            note=f"the merge of {loser.name} is done but its record could not be marked "
            "completed; if the file is ever restored and merged again, delete "
            f"dedup/backups/{loser.parent.name}/{loser.name}.merge.json first",
            entity=loser.parent.name,
            file=loser.name,
        )


def _backup_and_record(
    loser: Path,
    winner: Path,
    winner_pre: Optional[bytes],
    loser_id: str,
    winner_id: str,
) -> bool:
    """Back up the loser and write the merge's undo record: True when the loser may be deleted."""
    return _backup_before_delete(loser) and _record_merge(
        loser, winner, winner_pre, loser_id, winner_id
    )


def _backup_gate(
    loser: Path,
    winner: Path,
    winner_pre: Optional[bytes],
    loser_id: str,
    winner_id: str,
) -> bool:
    """The ONE backup-failure rule of both merges: back the loser up and write its undo record
    BEFORE anything is changed. False (alerted by the failing step with its fix) means the caller
    does nothing for this secondary: no write, no repoint, no delete, and reports it not merged.
    """
    if _backup_and_record(loser, winner, winner_pre, loser_id, winner_id):
        return True
    logger.error(
        "Backup FAILED for %s - merge into %s not done (nothing changed)",
        collapse_text(loser.name, 120),
        collapse_text(winner.name, 120),
    )
    return False


def _discard_merge_record(loser: Path, winner: Path, keep: bool = False) -> None:
    """Remove the undo record and the ``.pre-merge.`` copy written by ``_backup_gate`` when the merge
    then did NOT complete (write blocked, index or pointer failed): the loser stays, and a stale
    ``winner_pre`` must never be restorable by scripts/undo_merge.py over a winner that later
    absorbed other merges. The loser's own backup copy is kept: it is a byte copy of a file that
    still exists, nothing reads it without a merge record, and the retry overwrites it.

    ``keep``: this attempt was a RETRY of an earlier, unfinished one: the record and the pre-merge
    copy are the first attempt's (the true winner before the merge), so they stay until the merge
    completes.
    """
    if keep:
        return
    backup_dir = _merge_backup_dir(loser)
    for path in (
        backup_dir / f"{loser.name}.merge.json",
        backup_dir / f"{winner.name}.pre-merge.{loser.name}",
    ):
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            observe_warn_counted(
                "dedup",
                "merge_record_discard_failed",
                key=(loser.parent.name, type(e).__name__),
                note=f"the merge did not complete but its undo file {path} could not be "
                "removed; delete it by hand, or undo_merge.py may restore a stale winner",
                entity=loser.parent.name,
                file=path.name,
            )


def _refs_resolvable(entity: str, old_id: str, new_id: str, id_field: str) -> bool:
    """True when both ids exist so refs can be repointed. A secondary that has an id but whose
    survivor has none leaves refs to the deleted record dangling (error); a secondary without an
    id has no refs to repoint (counted warning, the record itself lacks its key)."""
    if old_id and new_id:
        return True
    if old_id:
        observe_error(
            "dedup",
            "rebase.noid",
            entity=entity,
            id_field=id_field,
            old=old_id,
            new=new_id,
            note="the surviving record has no id, so refs to the merged-away record are NOT "
            "repointed and now dangle; give the survivor its id, then re-run the repoint",
        )
    else:
        observe_warn_counted(
            "dedup",
            "rebase.noid",
            key=(entity, id_field),
            entity=entity,
            id_field=id_field,
            new=new_id,
            note="a merged-away record has no id, so no refs could be repointed; backfill the "
            "id on that entity's records (provenance of its mentions stays on the survivor)",
        )
    return False


def _note_manifest_move(entity: str, old_name: str, new_name: str) -> None:
    """Tell the book manifests the merged-away file is now the survivor (applied at the end of the
    phase: ``book_manifest.flush_moves``), so a book's scoped Phase 3 gets the survivor.
    """
    from src.utils.book_manifest import note_move

    note_move(entity, old_name, new_name)


def _notify_deletion(path: Path) -> None:
    """Notify that a file was deleted (for S3 cleanup)."""
    if _deletion_callback:
        _deletion_callback(path)


_deletion_callback = None


def set_deletion_callback(callback) -> None:
    """Register a callback for tracking file deletions. Called by ecs_entrypoint."""
    global _deletion_callback
    _deletion_callback = callback


def get_deletion_callback():
    """The currently registered deletion callback (or None). Lets callers save/restore it."""
    return _deletion_callback


def notify_deletion(path: Path) -> None:
    """Public: report a locally deleted entity file so ECS removes it from S3 at final sync."""
    _notify_deletion(path)


def _pointer_precheck(entity: str, old_id: str, survivor_id: str) -> Optional[bool]:
    """What a merge pointer needs before it is stored: True when the secondary may be deleted with
    no pointer (the same record twice, or an old id that is not a ULID: no reference can hold
    it); False when it is refused (a valid old id with no valid survivor would be deleted with
    nowhere to point; said); None when a pointer must be stored."""
    from src.schemas import is_ulid

    if old_id == survivor_id:
        return True
    if not is_ulid(old_id):
        if old_id:  # an empty id is reported by the rebase (rebase.noid)
            observe_warn_counted(
                "dedup",
                "merge_pointer_skipped",
                key=(entity,),
                entity=entity,
                old=str(old_id)[:40],
                note="the merged-away record's id is not a ULID, so no merge pointer was stored "
                "and refs holding it are not redirected; fix that record's id (the write "
                "guard re-mints it) and re-run dedup",
            )
        return True
    if not is_ulid(survivor_id):
        observe_error(
            "dedup",
            "merge_pointer_refused",
            entity=entity,
            old=old_id,
            note="the survivor has no valid id, so the merged-away record is kept (it would "
            "have nowhere to point). Give the survivor a ULID (the central write guard does) "
            "and re-run",
        )
        return False
    return None


def store_merge_pointer(
    entity: str, old_id: str, survivor_id: str, source: str = "dedup"
) -> bool:
    """Store the pointer from the merged-away id to the survivor BEFORE the secondary is deleted
    (``src/utils/id_aliases``): anything holding the old id still reaches the record. True when the
    secondary may be deleted: the pointer is stored, or there is nothing to point from (the same
    record twice, or an old id that is not a ULID: no reference can hold it). A valid old id with
    no valid survivor is refused (False): it would be deleted with nowhere to point. False: keep
    the secondary (retried next run). ``source`` names the writer on the pointer row."""
    from src.utils import id_aliases

    pre = _pointer_precheck(entity, old_id, survivor_id)
    if pre is not None:
        return pre
    return id_aliases.record(entity, old_id, survivor_id, source)


MergePointer = Tuple[str, str, str, str]  # (entity, old id, survivor id, source)


def defer_merge_pointer(
    entity: str,
    old_id: str,
    survivor_id: str,
    sink: List[MergePointer],
    source: str = "dedup",
) -> bool:
    """``store_merge_pointer`` for a caller that commits elsewhere (the review UI: S3 first): the
    same checks, but a pointer that must be stored is only appended to ``sink`` (it is stored by
    the caller once the survivor, the refs and the backups are written). True when the secondary
    may go on; False (keep it) when the pointer would be refused now (a cycle, a pointer leading
    elsewhere, unreadable pointers: said)."""
    from src.utils import id_aliases

    pre = _pointer_precheck(entity, old_id, survivor_id)
    if pre is not None:
        return pre
    if not id_aliases.can_record(entity, old_id, survivor_id):
        return False
    sink.append((entity, old_id, survivor_id, source))
    return True


def load_person(people_dir: Path, filename: str) -> Dict:
    """Load a person/entity file."""
    with open(people_dir / filename, "r", encoding="utf-8") as f:
        return json.load(f)


def _take_fuller_name(person: Dict, other_name: Any) -> None:
    old = person.get("name")
    name = fuller_name(old, other_name)
    if not name or name == old:
        return
    person["name"] = name
    person["aliases"] = [a for a in person.get("aliases") or [] if a != name]
    add_aliases(person, [old])  # the old name stays findable
    observe(
        "dedup",
        "name_completed",
        status="ok",
        old=str(old)[:60],
        new=name[:60],
        note="the merged record takes the more complete name; the old one stays an alias",
    )


def _settle_status(person: Dict) -> None:
    """``enriched`` when the merged record holds a sourced biography (a source answered, or the
    record names its source), so a merged "not_found" does not send it to be searched again.
    """
    from src.extraction import biography_sources as bs

    bio = person.get("biographical_profile")
    if not isinstance(bio, dict) or person.get("enrichment_status") == "enriched":
        return
    # only with a source link (validate_phase3 P3-A5 / validate_provenance P3-A1): a birth date
    # from the book's own text alone is not an enrichment
    if bs.status_after(bio) == "enriched" or has_source_link(person):
        person["enrichment_status"] = "enriched"


def merge_people(primary: Dict, secondary: Dict) -> Dict:
    """Merge secondary person into primary."""
    return merge_person(primary, secondary)


def update_index(index_path: Path, old_name: str, new_filename: str) -> None:
    """Update index.json to point old name to new file (under the key the entity's extractor uses,
    ``index_keys.index_key``, so find-or-create resolves it), under the file lock with a read-back check
    (``persist_index``). Raises ``EntityFileCorrupt`` (the index is unreadable; alerted once) or
    ``IndexWriteVerifyFailed`` (the write was refused or did not read back; alerted): the caller
    must then keep the merged-away record."""
    from src.extraction._entity_common import load_json_index, persist_index

    if not index_path.exists():
        return
    load_json_index(
        index_path
    )  # an unreadable index raises here, not set aside by the lock
    key = index_key(index_path.parent.name, old_name)
    if key:
        persist_index(index_path, {key: new_filename})


def index_updated(index_path: Path, name: Optional[str], filename: str) -> bool:
    """``update_index``; False (alerted) when the index could not be updated or verified. True
    when there is no name to index."""
    if not name:
        return True
    from src.extraction._entity_common import EntityFileCorrupt
    from src.utils.stop_cause import RecordCorrupt

    try:
        update_index(index_path, name, filename)
        return True
    except (EntityFileCorrupt, RecordCorrupt, OSError) as e:
        observe_error(
            "dedup",
            "index_update_failed",
            reason=type(e).__name__,
            entity=index_path.parent.name,
            file=index_path.name,
            note="the merge was written into the survivor but the name index could not be "
            "updated, so the merged-away record is KEPT; restore the index from its last S3 "
            "version, then re-run dedup",
        )
        return False


def _queue_photo_move(
    moves: List[PhotoMove], secondary: Dict, entity_type: str, old_id: str, new_id: str
) -> None:
    """Note that the merged-away record's photos now depict the survivor; applied by
    ``apply_photo_moves`` once the merge is committed (never before)."""
    if secondary.get("images"):
        moves.append((entity_type, old_id, new_id, list(secondary["images"])))


def apply_photo_moves(moves: List[PhotoMove]) -> int:
    """Repoint the photo records of merged-away entities to their survivors
    (``photo_records.repoint``). Called only after the merge is committed. A failure is said and
    never undoes or blocks the merge: the survivor already holds the photos in its ``images[]``,
    and a re-run of ``scripts/repair_photo_records.py`` (or the next merge) moves the record.
    Returns the records changed."""
    from src.utils import photo_records

    changed = 0
    for entity_type, old_id, new_id, entries in moves:
        try:
            changed += photo_records.repoint(entries, entity_type, old_id, new_id)
        except Exception as e:  # noqa: BLE001 - the merge is real; said below
            observe_error(
                "dedup",
                "photo_repoint_failed",
                entity=entity_type,
                old=old_id,
                new=new_id,
                err=type(e).__name__,
                note="the merge is complete but the merged-away record's photo records still "
                "name its old id in depicts; check s3:GetObject/PutObject on "
                "output/photos/records/ and the reclock# DynamoDB rows, then re-run the merge "
                "or scripts/repair_photo_records.py",
            )
    return changed


def _secondary_names(p: Dict, secondary: Dict, name_fields: tuple) -> List[str]:
    """The names the merged-away record answers to in the name index: the report's name and the
    record's own (each once, in the order found)."""
    own = next((secondary.get(n) for n in name_fields if secondary.get(n)), None)
    out: List[str] = []
    for name in (p.get("name"), own):
        if isinstance(name, str) and name.strip() and name.strip() not in out:
            out.append(name.strip())
    return out


def _index_secondary_name(
    entity_dir: Path, p: Dict, secondary: Dict, primary_file: Path, name_fields: tuple
) -> bool:
    """Point the secondary's names at the survivor in the entity index (False when alerted)."""
    return all(
        index_updated(entity_dir / "index.json", name, primary_file.name)
        for name in _secondary_names(p, secondary, name_fields)
    )


@dataclass
class _Retire:
    """One merged-away record waiting in a ``MergeBatch``: its data is in the survivor and its
    merge pointer is stored; only the repoint of the refs to it and its deletion are left.
    """

    loser: Path
    entity: str  # entity dir name
    winner_name: str  # the survivor's file name
    old_id: str
    new_id: str
    id_field: str
    record: Dict[str, Any]
    check_zero: bool  # a rebase that repointed nothing is counted (generic merge)
    winner: Optional[Path] = None  # the survivor's file: never deleted as a loser


class MergeBatch:
    """The merged-away records of one pass (a group, or every group of an entity type), retired
    together so the corpus is scanned ONCE for all of them (code-dedup-schemas MAJOR 7).

    THE merge order, for every entity type (code-dedup-schemas MAJOR 1):

      1. the survivor is written (with the loser's data) and its name index updated;
      2. the merge POINTER old id -> survivor id is stored (``store_merge_pointer``);
      3. ``retire_all``: every ref to the old ids is repointed in ONE scan, skipping the losers' own
         files (a loser's own primary key is never rewritten);
      4. only when that scan was complete, the loser files are deleted.

    The loser file is the retry marker: it exists until step 4, so a crash after step 2 or 3 leaves
    a loser that the next dedup pass finds again; re-running the merge repeats every step with no
    effect where it is done already (the pointer is write-once and accepts the same survivor, the
    mention / field unions and the rebase are idempotent) and finishes it.
    """

    def __init__(
        self,
        output_root: Path,
        photo_moves: Optional[List[PhotoMove]] = None,
        require_scan_dirs: bool = False,
        pointer_sink: Optional[List[MergePointer]] = None,
    ) -> None:
        self.output_root = Path(output_root)
        # None: each merge stores its pointer at once. A list: the pointers are only collected
        # there (``defer_merge_pointer``) for a caller that stores them after its own commit.
        self.pointer_sink = pointer_sink
        self.photo_moves: List[PhotoMove] = (
            photo_moves if photo_moves is not None else []
        )
        self.require_scan_dirs = require_scan_dirs  # see ref_rebase.rebase_corpus
        self._pending: List[_Retire] = []
        self._losers: set = set()  # resolved paths of the queued losers
        self._winners: set = set()  # resolved paths of the survivors they merged into

    def is_queued(self, path: Path) -> bool:
        """True when ``path`` is a loser already queued in this batch (it is deleted when the
        batch is retired, so nothing may be merged into it or out of it again)."""
        return Path(path).resolve() in self._losers

    def queue(self, retire: _Retire) -> None:
        """Queue one loser (its pointer is stored and the survivor holds its data)."""
        self._pending.append(retire)
        self._losers.add(retire.loser.resolve())
        if retire.winner is not None:
            self._winners.add(retire.winner.resolve())

    def retire_all(self) -> List[Path]:
        """Repoint the refs of every queued loser (one scan), then delete the losers. Returns the
        loser files retired. When the scan could not read or save every file, NO loser is deleted
        (said): refs may still name the old ids, so the records stay and the next run retries.
        """
        pending, self._pending = self._pending, []
        if not pending:
            return []
        try:
            maps, blocked = self._ref_maps(pending)
            if not self._rebase(pending, maps):
                return []
            return [
                r.loser for r in pending if id(r) not in blocked and self._retire(r)
            ]
        finally:
            self._losers.clear()
            self._winners.clear()

    def _ref_maps(self, pending: List[_Retire]) -> tuple:
        """(the ref maps of the queued losers, ids of the losers that must be KEPT: their refs
        cannot be repointed because no ref key is known for their id field)."""
        maps: Dict[str, Dict[str, str]] = {}
        blocked: set = set()
        for r in pending:
            if not _refs_resolvable(r.entity, r.old_id, r.new_id, r.id_field):
                continue
            if r.old_id == r.new_id:
                continue
            # An entity type with no sub-event ref array (none since D38) still must rebase its id
            # in OTHER entity records: an empty ref_key (the entity-dir scan still runs).
            ref_key = (
                ""
                if r.entity in _NO_SUBEVENT_REFS
                else _ref_key_for(r.id_field)
                or _ref_key_for(ENTITY_DIR_PK.get(r.entity, ""))
            )
            if ref_key is None:
                blocked.add(id(r))
                observe_warn_counted(
                    "dedup",
                    "rebase.skip",
                    key=(r.entity, r.id_field),
                    reason="unknown_ref_key",
                    entity=r.entity,
                    id_field=r.id_field,
                    old=r.old_id,
                    note="no sub-event ref key is known for this id field, so refs to the "
                    "merged-away record were NOT repointed and the record was KEPT (retried "
                    "next run); add the id field to sub_event_links.linked_entities",
                )
                continue
            maps.setdefault(ref_key, {})[r.old_id] = r.new_id
        return maps, blocked

    def _rebase(self, pending: List[_Retire], maps: Dict[str, Dict[str, str]]) -> bool:
        """The ONE scan. True when every loser may be deleted."""
        if not maps:
            return True
        result = rebase_corpus(
            self.output_root,
            maps,
            skip=frozenset(r.loser for r in pending),
            require_dirs=self.require_scan_dirs,
        )
        self._say_zero_rebases(pending, result)
        if result.incomplete:
            observe_error(
                "dedup",
                "rebase_incomplete",
                files=result.incomplete,
                examples=",".join(result.incomplete_files)[:200],
                losers=len(pending),
                note="refs to merged-away records could not be repointed in these files (said "
                "above: unreadable, locked, or refused by the write guard), so the merged-away "
                "records were NOT deleted and the merge is retried next run; repair or restore "
                "the named files (the survivors already hold the data and the merge pointers "
                "redirect the old ids)",
            )
            return False
        return True

    @staticmethod
    def _say_zero_rebases(pending: List[_Retire], result: Any) -> None:
        """One info line counting the generic merges that repointed no sub-event ref. That is
        normal on a retry (the refs were repointed by the first attempt) and for a record nothing
        mentions, so it is a count, not an alert; a ref_key / PK mismatch shows as every merge of
        an entity type repointing 0."""
        zero = [
            r
            for r in pending
            if r.check_zero
            and r.old_id
            and r.new_id
            and r.old_id != r.new_id
            and result.event_refs[r.old_id] == 0
        ]
        if zero:
            observe_info(
                "dedup",
                "rebase.zero",
                merges=len(pending),
                zero=len(zero),
                entities=",".join(sorted({r.entity for r in zero}))[:80],
                note="merges that repointed 0 sub-event refs (a retry, or nothing mentions the "
                "record); informational",
            )

    def _retire(self, r: _Retire) -> bool:
        if r.loser.resolve() in self._winners:
            observe_error(
                "dedup",
                "retire_refused",
                entity=r.entity,
                file=r.loser.name,
                note="this file is the survivor of another merge in the same pass, so it was "
                "NOT deleted (its data would be lost); the group stays in the report: merge "
                "its members in one group, then re-run dedup",
            )
            return False
        try:
            r.loser.unlink(missing_ok=True)
        except OSError as e:
            observe_error(
                "dedup",
                "retire_failed",
                entity=r.entity,
                file=r.loser.name,
                reason=type(e).__name__,
                note="the merged-away record's refs were repointed but its file could not be "
                "deleted, so it stays and the merge is retried next run; check the task's disk "
                "permissions",
            )
            return False
        _notify_deletion(r.loser)
        _complete_merge_record(r.loser)
        _note_manifest_move(r.entity, r.loser.name, r.winner_name)
        _queue_photo_move(self.photo_moves, r.record, r.entity, r.old_id, r.new_id)
        return True


def _safe_members(
    people: List[Dict], primary_idx: int, entity: str
) -> Optional[List[Dict]]:
    """The group's members with their file name checked (``member_file_name``: a report is an S3
    object, so a name is never trusted as a path): copies carrying the checked name, or None
    (said) when the primary index or ANY member has no plain file name. Nothing is touched then.
    """
    if not 0 <= primary_idx < len(people):
        observe_error(
            "dedup",
            "merge_member_invalid",
            entity=entity,
            members=len(people),
            primary_idx=primary_idx,
            note="the merge named a primary that is not in its group, so nothing was merged; "
            "re-open the group from the report and retry",
        )
        return None
    safe: List[Dict] = []
    for member in people:
        name = member_file_name(member)
        if not name:
            observe_error(
                "dedup",
                "merge_member_invalid",
                entity=entity,
                members=len(people),
                primary_idx=primary_idx,
                note="a duplicate-report member has no plain file name (empty, a path or '..'), "
                "so nothing in its group was merged; re-run duplicate detection to rebuild "
                "the report",
            )
            return None
        safe.append({**member, "filename": name})
    return safe if _members_distinct(safe, primary_idx, entity) else None


def _members_distinct(safe: List[Dict], primary_idx: int, entity: str) -> bool:
    """False (said, nothing touched) when two members name one file: a secondary that is the
    primary would be backed up, merged into itself and then DELETED, losing the survivor.
    """
    names = [m["filename"] for m in safe]
    if len(set(names)) == len(names):
        return True
    observe_error(
        "dedup",
        "merge_member_duplicate",
        entity=entity,
        members=len(safe),
        primary=names[primary_idx][:120],
        note="the merge names one file twice in a group (a secondary equal to the primary or to "
        "another secondary), so nothing was merged and nothing was deleted; re-run duplicate "
        "detection to rebuild the report",
    )
    return False


def _say_field_conflicts(entity: str, loser: Path, conflicts: List[str]) -> None:
    note = conflict_note(entity, loser.name, conflicts)
    if note:
        observe(
            "dedup",
            "merge_field_conflict",
            status="ok",
            entity=entity,
            file=loser.name,
            fields=",".join(conflicts)[:200],
            note=note,
        )


def _absorb(
    primary: Dict, secondary: Dict, entity: str, name_fields: tuple = ("name",)
) -> List[str]:
    """Fold the merged-away record into the survivor record, in place: the ONE absorb of every
    merge (people and the generic entity types). Mentions, photos (and, for people, the
    biography: ``merge_people``), map mentions, the loser's names as aliases, then every other
    field (``field_union``). Returns the field conflicts (the survivor's value was kept).
    """
    if entity == "people":
        merge_people(primary, secondary)
    else:
        mentions = primary.get("event_mentions") or []
        merge_mentions(mentions, secondary.get("event_mentions") or [])
        primary["event_mentions"] = mentions
        merge_images(primary, secondary)
    merge_map_mentions(primary, secondary)  # maps that show the loser show the survivor
    name = next((secondary.get(f) for f in name_fields if secondary.get(f)), "")
    # the merged-away names stay findable on the survivor (they were lost: 2026-11-16 Montgomery)
    names = [name, *(secondary.get("aliases") or [])]
    if (
        any(names) or "aliases" in primary
    ):  # an entity without names (dates) gets no empty list
        add_aliases(primary, names)
    conflicts = union_fields(primary, secondary, entity)
    if entity == "people":
        # owner 2026-12-15 (Barton): the survivor carries the most complete name (the other stays
        # an alias; the file and the PersonID are the record's identity and do not change), and
        # its enrichment status follows what the merged record holds
        _take_fuller_name(primary, secondary.get("name"))
        _settle_status(primary)
    return conflicts


def _merge_one_secondary(
    entity_dir: Path,
    p: Dict,
    primary_data: Dict,
    primary_file: Path,
    id_field: str,
    name_fields: tuple,
    batch: MergeBatch,
) -> bool:
    """Merge one secondary file of ANY entity type (people included) into the primary — the ONE
    order (see ``MergeBatch``): write + validate the primary FIRST, update the name index, store
    the merge pointer, and queue the secondary in ``batch`` for the ref repoint and deletion.
    Returns True iff the secondary is queued (its data is in the primary and its pointer stored);
    on any failure the secondary is left intact and False is returned (said), so the group stays
    in review. ``primary_data`` is updated in place only after a CONFIRMED write.
    """
    entity = entity_dir.name
    f = entity_dir / p["filename"]
    if f.resolve() == primary_file.resolve():
        observe_error(
            "dedup",
            "merge_into_self_refused",
            entity=entity,
            file=f.name[:120],
            note="a secondary resolves to the primary's own file, so it was NOT merged and "
            "NOT deleted; re-run duplicate detection to rebuild the report",
        )
        return False
    if not f.exists():
        logger.info(
            "Skipping %s: file already merged/deleted",
            collapse_text(p.get("name", p["filename"]), 80),
        )
        return False
    secondary = load_for_merge(f, entity)
    if secondary is None:
        return False  # said by load_for_merge; left as it is

    # ids from the record's REAL primary key (people_groups -> GroupID, not the PeopleGroupID alias)
    old_id = _record_id(secondary, entity, id_field)
    new_id = _record_id(primary_data, entity, id_field)
    winner_pre = read_pre_merge(primary_file)
    # an earlier, unfinished attempt's record and pre-merge copy are kept when this one fails
    was_retry = _is_retry_of_merge(
        _merge_backup_dir(f), f, primary_file, old_id, new_id
    )
    # the backup comes FIRST: a merge whose backup fails does nothing
    if not _backup_gate(f, primary_file, winner_pre, old_id, new_id):
        return False
    # Merge into a COPY: a blocked write must not leave this secondary's data in primary_data, or a
    # LATER secondary's successful write would persist it while this secondary's file still
    # exists (a double-count). The copy is adopted only on a confirmed write.
    candidate = copy.deepcopy(primary_data)
    conflicts = _absorb(candidate, secondary, entity, name_fields)
    # the report's name for the secondary is indexed too, so it must stay findable on the survivor
    if any(own_names(candidate)) or "aliases" in candidate:  # dates have no names
        add_aliases(candidate, _secondary_names(p, secondary, name_fields))
    if not _write_entity_guarded(primary_file, candidate):
        logger.error(
            "Merge write BLOCKED for primary %s — keeping secondary %s intact (not merged)",
            collapse_text(primary_file.name, 120),
            collapse_text(p["filename"], 120),
        )
        _discard_merge_record(f, primary_file, was_retry)
        return False
    primary_data.clear()
    primary_data.update(candidate)
    _say_field_conflicts(entity, f, conflicts)

    # the secondary's name must resolve to the survivor
    if not _index_secondary_name(entity_dir, p, secondary, primary_file, name_fields):
        _discard_merge_record(f, primary_file, was_retry)
        return False  # alerted; the secondary stays and the next dedup run retries
    if not _pointer_for(batch, entity, old_id, new_id):
        # the data is in the primary, but the secondary is NOT merged (no pointer = the old id would
        # lead nowhere once it is deleted): it stays, and the group stays in review
        _discard_merge_record(f, primary_file, was_retry)
        return False
    batch.queue(
        _Retire(
            loser=f,
            entity=entity,
            winner_name=primary_file.name,
            old_id=old_id,
            new_id=new_id,
            id_field=id_field,
            record=secondary,
            check_zero=entity != "people",
            winner=primary_file,
        )
    )
    return True


def _pointer_for(batch: MergeBatch, entity: str, old_id: str, new_id: str) -> bool:
    """The merge pointer of one secondary: stored now, or deferred into the batch's sink."""
    if batch.pointer_sink is None:
        return store_merge_pointer(entity, old_id, new_id)
    return defer_merge_pointer(entity, old_id, new_id, batch.pointer_sink)


def _group_free_of_queued(
    entity_dir: Path, safe: List[Dict], batch: MergeBatch
) -> bool:
    """False (said, nothing touched) when a member is a loser already queued in the shared batch:
    it is deleted at the flush, so merging INTO it (it is this group's primary) would lose the
    data and merging it again would count it twice."""
    queued = [
        m["filename"] for m in safe if batch.is_queued(entity_dir / m["filename"])
    ]
    if not queued:
        return True
    observe_error(
        "dedup",
        "merge_member_queued",
        entity=entity_dir.name,
        files=",".join(queued)[:200],
        note="a member of this group is already merged away earlier in this pass (queued for "
        "deletion), so the group was NOT merged and stays in the report; re-run dedup after "
        "this pass to merge it into the survivor",
    )
    return False


def _member_id(entity_dir: Path, member: Dict, id_field: str) -> str:
    """A member record's primary-key value, "" when unreadable (judged without alerting: the
    merge itself reads and reports the record)."""
    try:
        data = json.loads((entity_dir / member["filename"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return _record_id(data, entity_dir.name, id_field) if isinstance(data, dict) else ""


def _stable_primary_idx(
    entity_dir: Path, safe: List[Dict], primary_idx: int, id_field: str
) -> int:
    """The primary to merge into: normally the one asked for; but when an earlier, unfinished
    merge stored a pointer from a member's id to ANOTHER member's id, that other member is the
    survivor. Merging the other way would be refused as a cycle and never finish."""
    if len(safe) < 2:
        return primary_idx
    from src.utils import id_aliases

    ids = [_member_id(entity_dir, m, id_field) for m in safe]
    for mid in ids:
        if not mid:
            continue
        head = id_aliases.resolve(entity_dir.name, mid)
        if head and head != mid and head in ids:
            chosen = ids.index(head)
            if chosen != primary_idx:
                observe_info(
                    "dedup",
                    "merge_primary_kept",
                    entity=entity_dir.name,
                    asked=safe[primary_idx]["filename"][:120],
                    kept=safe[chosen]["filename"][:120],
                    note="an earlier unfinished merge already pointed one member at another, "
                    "so that survivor is kept to finish it",
                )
            return chosen
    return primary_idx


def _ready_group(
    entity_dir: Path,
    people: List[Dict],
    primary_idx: int,
    id_field: str,
    batch: MergeBatch,
) -> Optional[Tuple[List[Dict], int, Dict]]:
    """(the checked members, the primary's index, the primary's record) when the group may be
    merged now; None (said, nothing touched) when a member is unusable or duplicated, is already
    queued in the batch, or the primary cannot be read."""
    safe = _safe_members(people, primary_idx, entity_dir.name)
    if safe is None or not _group_free_of_queued(entity_dir, safe, batch):
        return None
    primary_idx = _stable_primary_idx(entity_dir, safe, primary_idx, id_field)
    primary_data = load_for_merge(
        entity_dir / safe[primary_idx]["filename"], entity_dir.name
    )
    if primary_data is None:
        return None
    return safe, primary_idx, primary_data


def _merge_group(
    entity_dir: Path,
    people: List[Dict],
    primary_idx: int,
    id_field: str,
    name_fields: tuple,
    batch: Optional[MergeBatch],
    photo_moves: Optional[List[PhotoMove]] = None,
    pointer_sink: Optional[List[MergePointer]] = None,
) -> Tuple[Optional[str], MergeBatch]:
    """Merge every secondary of a group into the primary, into ``batch`` (a new one, retired here,
    when none is given: the caller of a shared batch retires it). Returns (the primary's name, or
    None when the primary cannot be used or a secondary was left out; the batch used).
    """
    own = batch is None
    batch = (
        MergeBatch(entity_dir.parent, photo_moves, pointer_sink=pointer_sink)
        if batch is None
        else batch
    )
    ready = _ready_group(entity_dir, people, primary_idx, id_field, batch)
    if ready is None:
        return None, batch
    safe, primary_idx, primary_data = ready
    primary = safe[primary_idx]
    primary_file = entity_dir / primary["filename"]
    queued = 0
    for i, p in enumerate(safe):
        if i != primary_idx and _merge_one_secondary(
            entity_dir, p, primary_data, primary_file, id_field, name_fields, batch
        ):
            queued += 1
    merged = len(batch.retire_all()) if own else queued
    name = primary.get("name") or primary["filename"]
    logger.info(
        "✓ Merged %d of %d into %s", merged, len(safe) - 1, collapse_text(name, 80)
    )
    return (name if merged == len(safe) - 1 else None), batch


def do_merge(
    people_dir: Path,
    people: List[Dict],
    primary_idx: int,
    photo_moves: Optional[List[PhotoMove]] = None,
) -> Optional[str]:
    """Merge secondary people into primary. Returns the primary's name when EVERY secondary merged;
    None when the primary could not be used (said by ``load_for_merge``; nothing merged) or a
    secondary was left out (missing, unusable, its write blocked, its pointer not stored, its refs
    not all repointed; each said), as merge_generic.

    The merged-away people's photo records are repointed to the survivor AFTER the merge is real:
    when ``photo_moves`` is given the moves are appended to it for the caller to apply
    (``apply_photo_moves``) once its own commit (the S3 upload) has happened; otherwise they are
    applied here, after the local merge completes.
    """
    if photo_moves is not None:
        return do_merge_deferred(people_dir, people, primary_idx, photo_moves)
    moves: List[PhotoMove] = []
    name = do_merge_deferred(people_dir, people, primary_idx, moves)
    apply_photo_moves(moves)
    return name


def do_merge_deferred(
    people_dir: Path,
    people: List[Dict],
    primary_idx: int,
    photo_moves: List[PhotoMove],
) -> Optional[str]:
    """``do_merge`` that only COLLECTS the photo moves into ``photo_moves`` and never applies them
    (no photo-record lock is taken). The dedup UI Lambda calls this and queues the moves (D27);
    keeping ``apply_photo_moves`` out of its call graph keeps record locks out of the Lambda.
    """
    return merge_group_deferred(people_dir, people, primary_idx, photo_moves)


GENERIC_NAME_FIELDS = ("name", "current_name", "group_name", "common_name")


def merge_group_deferred(
    entity_dir: Path,
    people: List[Dict],
    primary_idx: int,
    photo_moves: List[PhotoMove],
    pointer_sink: Optional[List[MergePointer]] = None,
) -> Optional[str]:
    """Merge one reviewed group of ANY entity type (``entity_dir.name``: people, places,
    people_groups, equipment, dates) in the ONE merge order (see ``MergeBatch``); the photo moves
    are only COLLECTED in ``photo_moves`` (the Review UI Lambda queues them: D27). The primary key
    and name fields are the entity type's own. Returns the primary's name when EVERY secondary
    merged, else None (each said); a secondary that merged has been retired from ``entity_dir``.
    ``pointer_sink``: the merge pointers are only collected there (``defer_merge_pointer``), not
    stored: the caller stores them once its own commit is written.
    """
    entity = entity_dir.name
    id_field = ENTITY_DIR_PK.get(entity, "PersonID")
    names = ("name",) if entity == "people" else GENERIC_NAME_FIELDS
    name, _ = _merge_group(
        entity_dir,
        people,
        primary_idx,
        id_field,
        names,
        None,
        photo_moves,
        pointer_sink,
    )
    return name


def merge_generic(
    entity_dir: Path,
    people: List[Dict],
    primary_idx: int,
    id_field: str = "PersonID",
    name_fields: tuple = ("name", "current_name", "group_name", "common_name"),
    batch: Optional[MergeBatch] = None,
) -> Optional[str]:
    """Merge generic entity files (places, groups, equipment, dates). Returns the primary's name
    when EVERY secondary merged; None when the primary could not be used (said by
    ``load_for_merge``) or a secondary was left out (each said), so the caller keeps the group for
    review.

    ``batch``: a ``MergeBatch`` shared by a whole pass (one corpus scan for all its merges). The
    secondaries are then only QUEUED here ("merged" = queued, with the data in the primary and the
    pointer stored) and the caller retires the batch and re-checks which files are gone; without
    one the group is retired here and "merged" means deleted.
    """
    name, used = _merge_group(
        entity_dir, people, primary_idx, id_field, name_fields, batch
    )
    if batch is None:
        apply_photo_moves(
            used.photo_moves
        )  # after every secondary's merge is real (retired)
    return name

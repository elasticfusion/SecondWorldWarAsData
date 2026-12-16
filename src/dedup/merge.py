"""Shared merge logic for dedup — used by both ECS scripts and Lambda.

Handles people merge, generic entity merge, event ref updates, and index updates.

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
from datetime import datetime, timezone
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Optional, Tuple

from src.utils.entity_records import merge_images, merge_map_mentions, merge_mentions
from src.dedup.rank_grades import fuller_name
from src.utils.entity_records import has_source_link
from src.utils.observe import observe, observe_error, observe_warn_counted

# (entity directory, merged-away id, survivor id, the merged-away record's images[])
PhotoMove = Tuple[str, str, str, List[Dict[str, Any]]]

logger = logging.getLogger(__name__)


# Map an entity's PRIMARY-KEY field (or a referrer-side alias of it) to the key that event
# sub-events actually store the ref list under. These are the keys the extractor
# (batch_parallel.py:952 key_map + the sub_event_key args) writes into each sub-event:
# dates / places / peoplegroups / people. NOTE the group ref array is "peoplegroups" (one
# word) ON DISK (``sub_event_links._KEY_OVERRIDE``); the events_output schema must declare that
# same key (a "groups" property there is schema/disk drift: REPORTED, schema not changed here).
# update_event_refs reads se.get(ref_key), so ref_key MUST match the on-disk key
# exactly — passing the PK field-name ("PlaceID"/"GroupID") or the wrong spelling ("groups")
# silently matched nothing and left every sub-event ref array dangling on a generic
# auto-merge (§1.0d CRITICAL). Both the PK and the referrer alias map to the same key.
# D38 (2026-12-06): every linked entity type has its sub-event list (src/extraction/
# sub_event_links), so the map is derived from that ONE list; GroupID's referrer alias
# PeopleGroupID maps to the same key.
def _id_field_to_ref_key() -> Dict[str, str]:
    from src.extraction.sub_event_links import linked_entities

    keys = {pk: key for _, pk, key in linked_entities()}
    keys["PeopleGroupID"] = keys["GroupID"]
    return keys


_ID_FIELD_TO_REF_KEY = _id_field_to_ref_key()

# Every field a merged-away id can sit in on another record: the primary key of each linked entity
# type (Person/Place/Group/Equipment/Date/Weather/Logistics/Casualty/Map/Bibliography/Image/
# NarrativeNote ... derived from the registry, so a new entity type is rebased too), the
# PeopleGroupID alias, and the event / sub-event ids.
_REBASED_ID_FIELDS = frozenset(_ID_FIELD_TO_REF_KEY) | {
    "EventID",
    "Sub-eventID",
    "Sub_eventID",
}

# An entity record's own PRIMARY-KEY field, per entity-dir name. people_groups records are
# keyed on GroupID (PeopleGroupID is only the referrer-side alias OTHER entities point with),
# so reading secondary.get("PeopleGroupID") returned "" and skipped the rebase entirely.
_ENTITY_DIR_PK = {
    "people": "PersonID",
    "places": "PlaceID",
    "people_groups": "GroupID",
    "equipment": "EquipmentID",
    "dates": "DateID",
}

# Entity dirs with no event sub-event ref array. Empty since D38 (2026-12-06): every linked
# entity type, equipment included, is listed on its sub-events (src/extraction/sub_event_links).
_NO_SUBEVENT_REFS: frozenset = frozenset()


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
    """A duplicate-report member's file name, or "" when it has none or it is not a plain file name
    (a path, "..": the report is built from record names, so a name is never trusted as a path).
    """
    name = str(member.get("filename") or "").strip() if isinstance(member, dict) else ""
    if not name or "/" in name or "\\" in name or ".." in name:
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


def _ref_key_for(id_field: str) -> Optional[str]:
    """Return the plural sub-event ref key for a PK field/alias (None if unknown)."""
    return _ID_FIELD_TO_REF_KEY.get(id_field)


def _record_id(record: Dict, entity_dir_name: str, id_field: str) -> str:
    """Resolve a record's REAL primary-key value. Prefer the entity-dir's canonical PK
    (so people_groups reads GroupID even when the caller passed the PeopleGroupID alias),
    then the passed id_field, then the alias — whichever is actually present."""
    pk = _ENTITY_DIR_PK.get(entity_dir_name)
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
        backup_dir = loser.parent.parent.parent / "dedup" / "backups" / entity
        backup_dir.mkdir(parents=True, exist_ok=True)
        if winner_pre is not None:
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
                if winner_pre is not None
                else None
            ),
            "merged_at": datetime.now(timezone.utc).isoformat(),
            "source": "pipeline-dedup",
            "book": os.environ.get("BOOK_NAME", ""),
        }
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
        loser.name,
        winner.name,
    )
    return False


def _discard_merge_record(loser: Path, winner: Path) -> None:
    """Remove the undo record and the ``.pre-merge.`` copy written by ``_backup_gate`` when the merge
    then did NOT complete (write blocked, index or pointer failed): the loser stays, and a stale
    ``winner_pre`` must never be restorable by scripts/undo_merge.py over a winner that later
    absorbed other merges. The loser's own backup copy is kept: it is a byte copy of a file that
    still exists, nothing reads it without a merge record, and the retry overwrites it.
    """
    backup_dir = loser.parent.parent.parent / "dedup" / "backups" / loser.parent.name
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


from src.extraction.people import _merge_person


def store_merge_pointer(
    entity: str, old_id: str, survivor_id: str, source: str = "dedup"
) -> bool:
    """Store the pointer from the merged-away id to the survivor BEFORE the secondary is deleted
    (``src/utils/id_aliases``): anything holding the old id still reaches the record. True when the
    secondary may be deleted: the pointer is stored, or there is nothing to point from (the same
    record twice, or an old id that is not a ULID: no reference can hold it). A valid old id with
    no valid survivor is refused (False): it would be deleted with nowhere to point. False: keep
    the secondary (retried next run). ``source`` names the writer on the pointer row."""
    from src.schemas import is_ulid
    from src.utils import id_aliases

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
    return id_aliases.record(entity, old_id, survivor_id, source)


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
    return _merge_person(primary, secondary)


def update_index(index_path: Path, old_name: str, new_filename: str) -> None:
    """Update index.json to point old name to new file, under the file lock with a read-back check
    (``persist_index``). Raises ``EntityFileCorrupt`` (the index is unreadable; alerted once) or
    ``IndexWriteVerifyFailed`` (the write was refused or did not read back; alerted): the caller
    must then keep the merged-away record."""
    from src.extraction._entity_common import load_json_index, persist_index

    if not index_path.exists():
        return
    load_json_index(
        index_path
    )  # an unreadable index raises here, not set aside by the lock
    persist_index(index_path, {old_name.lower().strip(): new_filename})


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


def _rebase_event_file(f: Path, old_id: str, new_id: str, ref_key: str) -> int:
    """Repoint every old_id->new_id in one event file's sub-event ref arrays (under ref_key).
    Returns the number of refs changed; writes the file back only if something changed.
    """
    try:
        with open(f, "r", encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        # #31: an event file that can't be read is silently skipped (return 0), leaving any
        # old_id refs in it DANGLING after the merge with no signal. Make the skip loud.
        observe_error(
            "dedup",
            "ref_rebase_error",
            reason=type(e).__name__,
            file=f.name,
            ref_key=ref_key,
            old_id=old_id,
            new_id=new_id,
            note="event file unreadable — refs may dangle",
        )
        return 0
    if not _repoint_refs(d, old_id, new_id, ref_key):
        return 0  # the common case: no lock, no lock sidecar, no write
    # something to change: redo it under the file's lock on a FRESH read, so a concurrent writer's
    # update is not overwritten by this read-modify-write (crash-atomic, schema-guarded save)
    from src.utils.file_lock import locked_json
    from src.utils.stop_cause import RecordCorrupt

    try:
        with locked_json(f) as (fresh, save):
            changed = _repoint_refs(fresh, old_id, new_id, ref_key)
            if changed and not save(fresh):
                return 0  # the guard refused (it said why): the refs are not repointed
            return changed
    except (OSError, RecordCorrupt) as e:
        observe_error(
            "dedup",
            "ref_rebase_error",
            reason=type(e).__name__,
            file=f.name,
            ref_key=ref_key,
            old_id=old_id,
            new_id=new_id,
            note="event file unreadable under lock — refs may dangle",
        )
        return 0


def _repoint_refs(d: Any, old_id: str, new_id: str, ref_key: str) -> int:
    """Repoint every old_id->new_id in ``d``'s sub-event ``ref_key`` arrays, in place; the count."""
    event = d.get("Event", d) if isinstance(d, dict) else {}
    changed = 0
    sub_events = event.get("Sub-events", []) if isinstance(event, dict) else []
    for se in sub_events if isinstance(sub_events, list) else []:
        if not isinstance(se, dict):
            continue
        refs = se.get(ref_key, [])
        if not isinstance(refs, list):
            continue
        # Repoint EVERY occurrence (an entity can appear more than once in a list).
        for idx, val in enumerate(refs):
            if val == old_id:
                refs[idx] = new_id
                changed += 1
    return changed


def update_event_refs(output_root: Path, old_id: str, new_id: str, ref_key: str) -> int:
    """Replace old entity ID with new ID in all event and entity files.

    ``ref_key`` MUST be the PLURAL sub-event key (places/people/groups/equipment/dates) —
    NOT the PK field-name. Returns the number of event sub-event refs repointed, so callers
    can OBSERV a rebase that matched nothing (a sign of a ref_key/PK mismatch)."""
    event_refs_changed = 0
    for f in sorted(output_root.rglob("*-event.json")):
        event_refs_changed += _rebase_event_file(f, old_id, new_id, ref_key)

    # Update entity files that reference the old ID (targeted field replacement)
    id_fields = _REBASED_ID_FIELDS
    # Scan ALL entity dirs that can hold cross-references (not just logistics/casualties/
    # weather) — e.g. equipment mentions carry PlaceID/PeopleGroupID/PersonID/EquipmentID,
    # so a place/person/group merge must rebase those too or they dangle.
    for subdir in (
        "logistics",
        "casualties",
        "weather",
        "equipment",
        "people",
        "people_groups",
        "dates",
        "maps",
        # D23: a map's features and the places' map_mentions name units, places and dates
        "places",
        "map_features",
        # an image's contentLocation.PlaceID: a merged-away place must not stay on the image
        "images",
    ):
        entity_dir = output_root / subdir
        if not entity_dir.exists():
            continue
        for f in entity_dir.glob("*.json"):
            if f.name.startswith(".") or f.name == "index.json":
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as e:
                # #31: an unreadable entity file is skipped (continue), leaving any cross-entity
                # old_id refs it holds DANGLING with no signal. Make the skip loud.
                observe_error(
                    "dedup",
                    "ref_rebase_error",
                    reason=type(e).__name__,
                    file=f.name,
                    entity=subdir,
                    old_id=old_id,
                    new_id=new_id,
                    note="entity file unreadable — cross-refs may dangle",
                )
                continue
            if _replace_id_in_obj(data, old_id, new_id, id_fields):
                _write_entity_guarded(f, data)
    return event_refs_changed


def _replace_id_in_dict(
    obj: dict, old_id: str, new_id: str, id_fields: AbstractSet[str]
) -> bool:
    """Dict branch of _replace_id_in_obj. Returns True if changed."""
    changed = False
    for key, val in obj.items():
        if key in id_fields and val == old_id:
            obj[key] = new_id
            changed = True
        elif isinstance(val, (dict, list)):
            if _replace_id_in_obj(val, old_id, new_id, id_fields):
                changed = True
    return changed


def _replace_id_in_list(
    obj: list, old_id: str, new_id: str, id_fields: AbstractSet[str]
) -> bool:
    """List branch of _replace_id_in_obj. Returns True if changed."""
    changed = False
    for i, item in enumerate(obj):
        if isinstance(item, str) and item == old_id:
            obj[i] = new_id
            changed = True
        elif isinstance(item, (dict, list)):
            if _replace_id_in_obj(item, old_id, new_id, id_fields):
                changed = True
    return changed


def _replace_id_in_obj(
    obj, old_id: str, new_id: str, id_fields: AbstractSet[str]
) -> bool:
    """Recursively replace old_id with new_id only in known ID fields. Returns True if changed."""
    if isinstance(obj, dict):
        return _replace_id_in_dict(obj, old_id, new_id, id_fields)
    elif isinstance(obj, list):
        return _replace_id_in_list(obj, old_id, new_id, id_fields)
    return False


def _reread_primary(path: Path, current: Dict) -> Dict:
    """The primary as it is on disk now (``update_event_refs`` may have rebased ids inside it).
    ``current`` is kept, with an alert, when the file cannot be read back."""
    from src.utils.json_io import ALERT, read_json

    fresh = read_json(
        path,
        default=None,
        on_corrupt=ALERT,
        scope="dedup",
        note="the primary was just written and cannot be read back; restore it from its "
        "last S3 version and re-run dedup",
    )
    if isinstance(fresh, dict):
        return fresh
    observe_error(
        "dedup",
        "primary_reread_failed",
        file=path.name,
        entity=path.parent.name,
        note="the merged primary could not be re-read after the ref rebase, so the next "
        "secondary merges into the in-memory copy and may revert rebased ids; re-run dedup "
        "after checking the file",
    )
    return current


def _refresh_generic_primary(
    path: Path, primary_data: Dict, primary_mentions: List, aliases: List
) -> None:
    """Reload ``primary_data`` / ``primary_mentions`` / ``aliases`` IN PLACE (callers share
    them) from the primary on disk after the ref rebase."""
    fresh = _reread_primary(path, primary_data)
    if fresh is primary_data:
        return
    primary_data.clear()
    primary_data.update(fresh)
    primary_mentions[:] = primary_data.get("event_mentions") or []
    aliases[:] = primary_data.get("aliases") or []
    primary_data["event_mentions"] = primary_mentions
    primary_data["aliases"] = aliases


def _merge_one_person_secondary(
    people_dir: Path,
    person: Dict,
    primary_data: Dict,
    primary_id: str,
    primary_person: Dict,
    output_root: Path,
    photo_moves: List[PhotoMove],
) -> Tuple[Dict, bool]:
    """Process one secondary person merge into primary_data — CRASH-ATOMIC ordering.

    Returns (updated_primary_data, merged). The merged primary is WRITTEN + VALIDATED FIRST;
    only on a confirmed write is the secondary deleted + its event refs repointed. Previously the
    secondary was unlinked BEFORE the (end-of-loop) primary write, so a crash or a schema-blocked
    primary write between the two lost the secondary's mentions permanently / left dangling refs
    (§1.0d WARNING). If the guarded write is BLOCKED, the secondary is left intact and the merge
    is skipped (merged=False) rather than destroying data.
    """
    secondary_file = people_dir / person["filename"]
    if not secondary_file.exists():
        logger.info(
            "Skipping %s: file already merged/deleted",
            person.get("name", person.get("filename")),
        )
        return primary_data, False
    secondary_data = load_for_merge(secondary_file, "people")
    if secondary_data is None:
        return primary_data, False  # said by load_for_merge; left as it is

    secondary_id = secondary_data.get("PersonID", "")
    winner_file = people_dir / primary_person["filename"]
    winner_pre = read_pre_merge(winner_file)
    # the backup comes FIRST: a merge whose backup fails does nothing (same rule as merge_generic)
    if not _backup_gate(
        secondary_file, winner_file, winner_pre, secondary_id, primary_id
    ):
        return primary_data, False
    # Merge into a COPY: merge_people/_merge_person mutate the primary IN PLACE, so a blocked write
    # would otherwise leave this secondary's data in primary_data and a LATER secondary's successful
    # write would persist it while this secondary's file still exists (a double-count). Only adopt
    # the merged copy as the new primary_data on a CONFIRMED write.
    candidate = merge_people(copy.deepcopy(primary_data), secondary_data)
    # the merged-away names stay findable on the survivor (they were lost: 2026-11-16 Montgomery)
    add_aliases(
        candidate,
        [secondary_data.get("name"), *(secondary_data.get("aliases") or [])],
    )
    # owner 2026-12-15 (Barton): the survivor carries the most complete name (the other stays an
    # alias; the file and the PersonID are the record's identity and do not change), and its
    # enrichment status follows what the merged record holds
    _take_fuller_name(candidate, secondary_data.get("name"))
    _settle_status(candidate)

    # Persist the merged primary FIRST (validated + crash-atomic). Only if it actually lands do we
    # destroy the secondary / repoint refs — so a blocked/crashed write never loses the secondary.
    if not _write_entity_guarded(winner_file, candidate):
        logger.error(
            "Merge write BLOCKED for primary %s — keeping secondary %s intact (not merged)",
            primary_person["filename"],
            person["filename"],
        )
        _discard_merge_record(secondary_file, winner_file)
        return primary_data, False

    index_path = people_dir / "index.json"
    if not index_updated(index_path, person.get("name"), primary_person["filename"]):
        # the merged primary is persisted; the secondary stays (its name would otherwise resolve
        # to the primary with no way back) and the next dedup run retries
        _discard_merge_record(secondary_file, winner_file)
        return candidate, False

    if not store_merge_pointer("people", secondary_id, primary_id):
        _discard_merge_record(secondary_file, winner_file)
        return (
            candidate,
            False,
        )  # merge data is in the primary; the secondary waits for its pointer
    secondary_file.unlink()
    _notify_deletion(secondary_file)
    _note_manifest_move("people", secondary_file.name, primary_person["filename"])
    _queue_photo_move(photo_moves, secondary_data, "people", secondary_id, primary_id)

    if _refs_resolvable("people", secondary_id, primary_id, "PersonID"):
        update_event_refs(output_root, secondary_id, primary_id, "people")
        # update_event_refs scans the people dir, so it may have rewritten the primary on disk
        # (rebased ids); the next secondary must merge into THAT, not the stale in-memory copy
        candidate = _reread_primary(winner_file, candidate)
    return candidate, True


def do_merge(
    people_dir: Path,
    people: List[Dict],
    primary_idx: int,
    photo_moves: Optional[List[PhotoMove]] = None,
) -> Optional[str]:
    """Merge secondary people into primary. Returns the primary's name when EVERY secondary merged;
    None when the primary could not be used (said by ``load_for_merge``; nothing merged) or a
    secondary was left out (missing, unusable, or its write blocked; each said), as merge_generic.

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
    primary_person = people[primary_idx]
    primary_data = load_for_merge(people_dir / primary_person["filename"], "people")
    if primary_data is None:
        return None

    primary_id = primary_data.get("PersonID", "")
    output_root = people_dir.parent
    merged_count = 0
    moves = photo_moves

    for i, person in enumerate(people):
        if i == primary_idx:
            continue
        primary_data, merged = _merge_one_person_secondary(
            people_dir,
            person,
            primary_data,
            primary_id,
            primary_person,
            output_root,
            moves,
        )
        if merged:
            merged_count += 1

    # NOTE: the merged primary is already persisted crash-atomically INSIDE the loop (before each
    # secondary is deleted), so no end-of-loop write is needed. If merged_count==0 the primary was
    # never modified. This ordering is what makes the merge safe against a mid-loop crash.

    logger.info(
        "✓ Merged %d duplicate(s) into %s", merged_count, primary_person.get("name", "")
    )
    if merged_count < len(people) - 1:
        return None  # each left-out secondary was said; the caller keeps the group
    return primary_person.get("name") or primary_person.get("filename", "")


def merge_generic(
    entity_dir: Path,
    people: List[Dict],
    primary_idx: int,
    id_field: str = "PersonID",
    name_fields: tuple = ("name", "current_name", "group_name", "common_name"),
) -> Optional[str]:
    """Merge generic entity files (places, groups, equipment). Returns the primary's name when
    EVERY secondary merged; None when the primary could not be used (said by
    ``load_for_merge``) or a secondary was left out, so the caller keeps the group for review.
    """
    primary = people[primary_idx]
    primary_data = load_for_merge(entity_dir / primary["filename"], entity_dir.name)
    if primary_data is None:
        return None

    primary_mentions = primary_data.get("event_mentions", [])
    aliases = primary_data.get("aliases", []) or []
    primary_file = entity_dir / primary["filename"]
    merged = 0
    moves: List[PhotoMove] = []

    for i, p in enumerate(people):
        if i == primary_idx:
            continue
        if _merge_one_secondary(
            entity_dir,
            p,
            primary_data,
            primary_file,
            primary_mentions,
            aliases,
            id_field,
            name_fields,
            moves,
        ):
            merged += 1
    apply_photo_moves(moves)  # after every secondary's merge is real (written, retired)

    # The merged primary is persisted crash-atomically INSIDE the loop (before each secondary is
    # deleted), so no end-of-loop write is needed. If nothing merged the primary was unchanged.

    primary_name = primary.get("name", primary.get("filename", ""))
    logger.info("✓ Merged %d of %d into %s", merged, len(people) - 1, primary_name)
    return primary_name if merged == len(people) - 1 else None


def _merge_one_secondary(
    entity_dir: Path,
    p: Dict,
    primary_data: Dict,
    primary_file: Path,
    primary_mentions: List,
    aliases: List,
    id_field: str,
    name_fields: tuple,
    photo_moves: List[PhotoMove],
) -> bool:
    """Merge one secondary entity file into the primary — CRASH-ATOMIC ordering: union its
    event_mentions (entity_records.merge_mentions) + alias, WRITE+VALIDATE the primary FIRST, and only on a
    confirmed write repoint event refs old->primary id + delete the secondary. Previously the
    secondary was unlinked BEFORE the (end-of-loop) primary write, so a crash or a schema-blocked
    primary write lost the secondary's mentions / left dangling refs (§1.0d WARNING). Returns True
    iff the secondary was merged; on a blocked write the secondary is left intact (merged=False).
    """
    f = entity_dir / p["filename"]
    if not f.exists():
        return False
    secondary = load_for_merge(f, entity_dir.name)
    if secondary is None:
        return False  # said by load_for_merge; left as it is

    # ids from the record's REAL primary key (people_groups -> GroupID, not the PeopleGroupID alias)
    old_id = _record_id(secondary, entity_dir.name, id_field)
    new_id = _record_id(primary_data, entity_dir.name, id_field)
    winner_pre = read_pre_merge(primary_file)
    # the backup comes FIRST: a merge whose backup fails does nothing (same rule as do_merge)
    if not _backup_gate(f, primary_file, winner_pre, old_id, new_id):
        return False
    # Union mentions (entity_records.merge_mentions) + record the secondary name as an alias. Snapshot the
    # shared accumulation state FIRST so a blocked write can roll back — otherwise this secondary's
    # mentions would linger in primary_mentions and get persisted by a LATER secondary's successful
    # write while this secondary's file still exists (a double-count). Lists are shared refs mutated
    # in place by callers, so snapshot/restore CONTENTS (not rebind).
    _mentions_snapshot = list(primary_mentions)
    _aliases_snapshot = list(aliases)
    _map_mentions_snapshot = copy.deepcopy(primary_data.get("map_mentions"))
    _images_snapshot = copy.deepcopy(primary_data.get("images"))
    _absorb_secondary_fields(
        secondary, primary_mentions, aliases, name_fields, own_names(primary_data)
    )
    merge_map_mentions(
        primary_data, secondary
    )  # maps that show the secondary show the primary
    merge_images(primary_data, secondary)  # its photos must not be lost with its file

    # Persist the merged primary FIRST (validated + crash-atomic). Only if it lands do we repoint
    # refs / delete the secondary — a blocked or crashed write must never lose the secondary.
    primary_data["event_mentions"] = primary_mentions
    primary_data["aliases"] = aliases
    if not _write_entity_guarded(primary_file, primary_data):
        logger.error(
            "Merge write BLOCKED for primary %s — keeping secondary %s intact (not merged)",
            primary_file.name,
            p["filename"],
        )
        # Roll back the in-place accumulation so a later secondary's write doesn't persist THIS
        # (unmerged, still-on-disk) secondary's mentions.
        primary_mentions[:] = _mentions_snapshot
        aliases[:] = _aliases_snapshot
        primary_data["event_mentions"] = primary_mentions
        primary_data["aliases"] = aliases
        if _map_mentions_snapshot is None:
            primary_data.pop("map_mentions", None)
        else:
            primary_data["map_mentions"] = _map_mentions_snapshot
        if _images_snapshot is None:
            primary_data.pop("images", None)
        else:
            primary_data["images"] = _images_snapshot
        _discard_merge_record(f, primary_file)
        return False

    # Update event files: replace old ID with primary ID. Derive both ids from the record's
    # REAL primary key (people_groups -> GroupID, not the PeopleGroupID alias), and rebase the
    # sub-event arrays under the on-disk ref key — the two §1.0d CRITICAL bugs lived here.
    # the secondary's name must resolve to the survivor (people already did this; generic never)
    if not _index_secondary_name(entity_dir, p, secondary, primary_file, name_fields):
        _discard_merge_record(f, primary_file)
        return False  # alerted; the secondary stays and the next dedup run retries
    _rebase_refs_for_merge(entity_dir, old_id, new_id, id_field)
    _refresh_generic_primary(primary_file, primary_data, primary_mentions, aliases)

    if not store_merge_pointer(entity_dir.name, old_id, new_id):
        _discard_merge_record(f, primary_file)
        return (
            True  # merged into the primary; the file stays until its pointer is stored
        )
    f.unlink()
    _notify_deletion(f)
    _note_manifest_move(entity_dir.name, f.name, primary_file.name)
    _queue_photo_move(photo_moves, secondary, entity_dir.name, old_id, new_id)
    return True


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


def _index_secondary_name(
    entity_dir: Path, p: Dict, secondary: Dict, primary_file: Path, name_fields: tuple
) -> bool:
    """Point the secondary's name at the survivor in the entity index (False when alerted)."""
    name = p.get("name") or next(
        (secondary.get(n) for n in name_fields if secondary.get(n)), None
    )
    return index_updated(entity_dir / "index.json", name, primary_file.name)


def _absorb_secondary_fields(
    secondary: Dict,
    primary_mentions: List,
    aliases: List,
    name_fields: tuple,
    own: List,
) -> None:
    """Union the secondary's event_mentions into primary_mentions (entity_records
    .merge_mentions) and append its first available name field to aliases (not the primary's
    ``own`` names)."""
    merge_mentions(primary_mentions, secondary.get("event_mentions", []))
    sec_name = next(
        (secondary.get(f) for f in name_fields if secondary.get(f)), ""
    )  # its first name field, as before
    extend_aliases(aliases, [sec_name, *(secondary.get("aliases") or [])], own)


def _rebase_refs_for_merge(
    entity_dir: Path, old_id: str, new_id: str, id_field: str
) -> None:
    """Repoint event sub-event refs old_id->new_id for a generic merge, resolving the on-disk
    ref_key from the PK field and OBSERV-logging an unknown-ref-key or 0-ref rebase."""
    if not _refs_resolvable(entity_dir.name, old_id, new_id, id_field):
        return
    if old_id == new_id:
        return
    # An entity type with no sub-event ref array (none since D38) still must rebase its id in
    # OTHER entity records: run with an empty ref_key (the entity-dir scan still runs).
    if entity_dir.name in _NO_SUBEVENT_REFS:
        update_event_refs(entity_dir.parent, old_id, new_id, "")
        return
    ref_key = _ref_key_for(id_field) or _ref_key_for(
        _ENTITY_DIR_PK.get(entity_dir.name, "")
    )
    if not ref_key:
        observe(
            "dedup",
            "rebase.skip",
            status="warn",
            reason="unknown_ref_key",
            entity=entity_dir.name,
            id_field=id_field,
            old=old_id,
            note="sub-event refs NOT repointed",
        )
        return
    n = update_event_refs(entity_dir.parent, old_id, new_id, ref_key)
    if n == 0:
        observe(
            "dedup",
            "rebase.zero",
            status="warn",
            entity=entity_dir.name,
            ref_key=ref_key,
            old=old_id,
            new=new_id,
            note=(
                "merged a secondary but repointed 0 event sub-event refs (possible "
                "ref_key/PK mismatch or no referencing events)"
            ),
        )

"""Lambda handler for dedup review web UI.

Serves an HTML page showing duplicate groups and handles merge/skip/exclude actions.
Protected by API Gateway Lambda authorizer (basic auth).

Routes:
  GET  /dedup              — HTML review page
  GET  /dedup/api/groups   — JSON list of pending duplicate groups
  POST /dedup/api/action   — merge, skip, or exclude a group
  GET  /dedup/api/status   — review completion status
  POST /dedup/api/complete — mark review as done, ungate Phase 3
"""

import hashlib
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

from src.dedup import merge as dedup_merge  # noqa: E402
from src.dedup.ref_rebase import (  # noqa: E402
    ID_FIELD_TO_REF_KEY,
    repoint_list_tracked,
    restore_list_tracked,
)
from src.utils.aws_clients import (  # noqa: E402
    cache_table_name,
    data_bucket,
    get_aws_region,
    get_dynamo_table,
)
from lambda_handlers import _ui_common as ui_common  # noqa: E402
from lambda_handlers._ui_common import (  # noqa: E402
    UiError,
    json_response as _json_response,
)
from src.utils.book_manifest import (  # noqa: E402
    BookManifest,
    discard_moves,
    flush_moves,
)
from src.utils.entity_records import is_record_file  # noqa: E402
from src.utils.file_lock import last_refusal_reason  # noqa: E402
from src.ingestion.av_scan import staged_key  # noqa: E402
from src.utils.ids import new_ulid  # noqa: E402
from src.utils.photo_pending import (  # noqa: E402
    is_queue_name,
    queue_moves,
    retract,
)
from src.utils.observe import (  # noqa: E402
    observe,
    observe_error,
    observe_info,
    observe_warn_counted,
)

from src.dedup import REVIEW_STATUS_KEY as STATUS_KEY  # noqa: E402


def _append_to_manifest(keys: list) -> None:
    """Add changed S3 keys to the Phase 2 manifest in DynamoDB (``manifest#phase2``, field
    ``keys``: the list ``ecs_entrypoint._read_manifest`` reads). One atomic ``list_append``: two
    reviewers' keys never overwrite each other (the earlier read-merge-put lost one side's). The
    row is rewritten whole by the next Phase 2 ``_write_manifest``, so it does not grow without
    bound."""
    if not keys:
        return
    try:
        table = get_dynamo_table(cache_table_name())
        table.update_item(
            Key={"cache_key": "manifest#phase2"},
            UpdateExpression="SET #k = list_append(if_not_exists(#k, :empty), :k)",
            ExpressionAttributeNames={"#k": "keys"},
            ExpressionAttributeValues={":k": list(dict.fromkeys(keys)), ":empty": []},
        )
    except Exception as e:
        observe_error(
            "dedup_ui",
            "manifest_append_failed",
            note=(
                "changed keys were NOT added to manifest#phase2, so Phase 2 will not pick these "
                "records up: check the cache table and this Lambda's DynamoDB permission, then "
                "re-run the action"
            ),
            keys=len(keys),
            error_type=type(e).__name__,
        )


def handler(event, context):
    """API Gateway proxy handler: every failure becomes a generic JSON response (the detail goes
    to the log and an observe_error, never to the client)."""
    try:
        return _dispatch(event, context)
    except Exception as e:  # noqa: BLE001 - the UI must never return an unhandled 500
        if not isinstance(e, UiError):
            logger.exception("dedup UI request failed")
        return ui_common.error_response("dedup_ui", e, where="handler")


def _dispatch(event, _context):
    from src.utils.config import load_config
    from src.utils.storage import S3Storage

    method = event.get("httpMethod", "GET")
    path = event.get("path", "/dedup")
    if method == "POST":
        ui_common.check_post(event)  # CSRF: same-origin JSON only, before any work

    config = load_config()
    bucket = data_bucket()
    region = get_aws_region(config)
    storage = S3Storage(bucket=bucket, region=region) if bucket else None
    route_key = f"{method} {path}"

    routes = {
        "GET /dedup": lambda: _serve_ui(),
        "GET /dedup/api/groups": lambda: _get_groups(storage),
        "POST /dedup/api/action": lambda: _handle_action(event, storage, config),
        "GET /dedup/api/status": lambda: _get_status(storage),
        "POST /dedup/api/complete": lambda: _mark_complete(storage, config, event),
        "POST /dedup/api/undo": lambda: _handle_undo(event, storage),
        "POST /dedup/api/reclassify": lambda: _reclassify(event, storage),
        "POST /dedup/api/assign": lambda: _assign_to_person(event, storage),
        "POST /dedup/api/rename": lambda: _rename_to_match_content(event, storage),
    }

    # Handle parameterized routes
    detail_resp = _route_detail(storage, path)
    if detail_resp is not None:
        return detail_resp

    search_resp = _route_search(storage, path)
    if search_resp is not None:
        return search_resp

    return routes.get(route_key, lambda: _json_response(404, {"error": "not found"}))()


def _route_detail(storage, path):
    """Parameterized GET /dedup/api/detail/<entity>/<filename> route. Returns a response, or None
    if the path is not a detail route. Preserves the exact filename validation."""
    if not path.startswith("/dedup/api/detail/"):
        return None
    from urllib.parse import unquote

    decoded_path = unquote(path)
    parts = decoded_path.split("/")
    if len(parts) >= 6:
        entity_type = ui_common.closed_choice(parts[4], ENTITY_TYPES, "entity type")
        filename = ui_common.safe_name(parts[5])
        return _get_detail(storage, entity_type, filename)
    return None


def _route_search(storage, path):
    """Parameterized GET /dedup/api/search/<entity>/<query> route. Returns a response, or None if
    the path is not a search route. Preserves the exact query validation."""
    if not path.startswith("/dedup/api/search/"):
        return None
    from urllib.parse import unquote

    decoded_path = unquote(path)
    parts = decoded_path.split("/")
    if len(parts) >= 6:
        entity_type = ui_common.closed_choice(parts[4], ENTITY_TYPES, "entity type")
        query = parts[5]
        if not query.strip() or len(query) > 100 or ".." in query or "\x00" in query:
            return _json_response(400, {"error": "invalid query"})
        return _search_entities(storage, entity_type, query)
    return None


ENTITY_PREFIXES = {
    "people": "output/people",
    "places": "output/places",
    "groups": "output/people_groups",
    "equipment": "output/equipment",
}
# The closed set of entity types every client-supplied ``entity_type`` is checked against, once.
ENTITY_TYPES = tuple(ENTITY_PREFIXES)

# For each dedup-UI entity_type: the record's REAL primary-key field and the key that event
# sub-events store the ref list under (the ON-DISK key the extractor writes — batch_parallel
# key_map: dates/places/peoplegroups/people; the group array is "peoplegroups", NOT "groups").
# A UI merge must repoint these refs across the event corpus or every reference to the deleted
# secondary dangles (§1.0d CRITICAL path 3). Since D38 (2026-12-06) sub-events list equipment
# too (src/extraction/sub_event_links), so an equipment merge repoints its refs as well.
ENTITY_PK_AND_REFKEY = {
    "people": ("PersonID", "people"),
    "places": ("PlaceID", "places"),
    "groups": ("GroupID", "peoplegroups"),  # people_groups records keyed on GroupID
    "equipment": ("EquipmentID", "equipment"),  # D38: sub-events list equipment too
}


class EventListUnavailable(RuntimeError):
    """output/content could not be listed: whether events reference a record is unknown."""


def _list_event_files(storage, strict: bool = False):
    """Every event file key under ``output/content`` (``output/content/<book>/<ch>-event.json``:
    the handler's S3Storage has an EMPTY prefix and ``list_files`` is recursive, matching the
    base name). ``strict``: a failed listing raises ``EventListUnavailable`` (after the counted
    warning) instead of reading as "no events"."""
    try:
        return sorted(set(storage.list_files("output/content", "*-event.json")))
    except Exception as e:  # noqa: BLE001
        if strict:
            raise EventListUnavailable("*-event.json") from e
        observe_warn_counted(
            "dedup_ui",
            "event_list_failed",
            key=("event_list",),
            note=(
                "listing output/content failed, so event refs may not be repointed: check "
                "this Lambda's S3 list permission on output/content"
            ),
            error_type=type(e).__name__,
        )
        return []


@dataclass
class RebaseOutcome:
    """What one ``_rebase_event_refs`` pass did: refs repointed, files it could not read / save
    (``failed``: the caller must then keep every merged-away record) and where each ref was (for
    the undo)."""

    refs: int = 0
    failed: int = 0
    moved: list = field(default_factory=list)


def _rebase_event_refs(storage, ref_maps):
    """Repoint every ``{ref_key: {old id: new id}}`` in EVERY event file's sub-events in ONE pass
    (one listing, one read per file, one write per changed file) through ``storage``. A file that
    cannot be read, is not an event object or is refused by the write guard, or a listing that
    fails, counts in ``failed`` (each said): the caller then deletes nothing."""
    out = RebaseOutcome()
    if not any(ref_maps.values()):
        return out
    try:
        files = _list_event_files(storage, strict=True)
    except EventListUnavailable as e:
        out.failed += 1
        observe_error(
            "dedup_ui",
            "rebase.list_failed",
            note=(
                "output/content could not be listed, so event refs were NOT repointed and the "
                "merged-away records were kept: check this Lambda's s3:ListBucket on the data "
                "bucket, then retry the merge"
            ),
            error_type=type(e.__cause__).__name__,
        )
        return out
    for rel in files:
        _rebase_one_event_file(storage, rel, ref_maps, out)
    _say_unreferenced(ref_maps, out)
    return out


def _rebase_one_event_file(storage, rel, ref_maps, out):
    """Repoint one event file; writes back only on a change. Never raises: a failure is said and
    counted in ``out.failed``."""
    try:
        d = storage.read_json(rel)
        event = d.get("Event", d) if isinstance(d, dict) else None
        if not isinstance(event, dict):
            raise ValueError("not an event object")
    except Exception as e:  # noqa: BLE001
        out.failed += 1
        observe_error(
            "dedup_ui",
            "rebase.read_failed",
            note=(
                "an event file could not be read, so its refs to a merged-away id were NOT "
                "repointed and the merged-away records were kept: repair or restore the file "
                "in output/content, then retry the merge"
            ),
            file=rel,
            error_type=type(e).__name__,
        )
        return
    moved = _repoint_subevents(event, ref_maps)
    if not moved:
        return
    try:
        written = ui_common.write_json_checked(storage, rel, d)
    except Exception as e:  # noqa: BLE001
        written = False
        err = type(e).__name__
    else:
        err = "write_guard"
    if not written:
        out.failed += 1
        observe_error(
            "dedup_ui",
            "rebase.write_failed",
            note=(
                "an event file's refs were not repointed (S3 write failed or the schema guard "
                "refused the file) and the merged-away records were kept: check S3 write access "
                "to output/content and the BLOCKED line in this log, then retry the merge"
            ),
            file=rel,
            error_type=err,
        )
        return
    out.refs += len(moved)
    out.moved.extend({"file": rel, **m} for m in moved)


def _say_unreferenced(ref_maps, out):
    """One info line when some merged-away id was in no event: normal for a retry or a record no
    sub-event lists; a ref-key mismatch shows as every merge of a type repointing 0."""
    hit = {m["old"] for m in out.moved}
    ids = {o for m in ref_maps.values() for o in m}
    observe_info(
        "dedup_ui",
        "rebase.done",
        refs=out.refs,
        ids=len(ids),
        ids_without_refs=len(ids - hit),
        note="event refs repointed in one pass (ids_without_refs: nothing listed them; "
        "informational)",
    )


def _repoint_subevents(event, ref_maps):
    """Repoint the ids of ``ref_maps`` (``{ref_key: {old: new}}``) in an event's sub-event ref
    arrays, in place and in position. Returns where each ref was: ``{sub, key, pos, old, new}``
    (the undo puts ``old`` back at that position). Defensive against non-dict / non-list shapes.
    """
    moved = []
    subs = event.get("Sub-events", [])
    for i, se in enumerate(subs if isinstance(subs, list) else []):
        if not isinstance(se, dict):
            continue
        for key, id_map in ref_maps.items():
            moved.extend(_repoint_list(se.get(key), id_map, i, key))
    return moved


def _repoint_list(refs, id_map, sub, key):
    """Repoint one ref array in place by the rule every merge uses (``ref_rebase``: a survivor id
    the list then holds twice is kept once); the changes as ``_repoint_subevents`` describes
    them (``new`` is None for an entry dropped as a repeat)."""
    if not isinstance(refs, list):
        return []
    return [{"sub": sub, "key": key, **m} for m in repoint_list_tracked(refs, id_map)]


def _restore_ref_positions(event, positions):
    """Undo ``_repoint_subevents`` for the recorded ``positions`` of one event (all of one
    repoint pass): each ref array goes back as it was, entries dropped as repeats included. An
    array that no longer holds what the repoint left (it changed since) is left as it is.
    Returns the number of entries restored."""
    subs = event.get("Sub-events", [])
    subs = subs if isinstance(subs, list) else []
    by_list: dict = {}
    for p in positions:
        if p["key"] in _REF_KEYS:  # only the ref arrays a merge repoints
            by_list.setdefault((p["sub"], p["key"]), []).append(p)
    restored = 0
    for (sub, key), moves in by_list.items():
        se = subs[sub] if 0 <= sub < len(subs) else None
        refs = se.get(key) if isinstance(se, dict) else None
        if isinstance(refs, list) and restore_list_tracked(refs, moves):
            restored += len(moves)
    return restored


def _get_detail(storage, entity_type, filename):
    """Return sanitized JSON for a specific entity file."""
    prefix = ENTITY_PREFIXES[entity_type]
    try:
        data = storage.read_json(f"{prefix}/{filename}")
    except Exception as e:  # noqa: BLE001
        if ui_common.is_not_found(e):
            return _json_response(
                200, {"_deleted": True, "error": f"File not found: {filename}"}
            )
        return ui_common.error_response("dedup_ui", e, where="detail")
    # Summarize event_mentions as event name counts
    if "event_mentions" in data and isinstance(data["event_mentions"], list):
        from collections import Counter

        events = Counter(m.get("Event_Name", "Unknown") for m in data["event_mentions"])
        data["event_mentions"] = [
            f"{name} ({count})" for name, count in events.most_common()
        ]
    # Summarize enrichment_data
    if "enrichment_data" in data and isinstance(data["enrichment_data"], dict):
        data["enrichment_data"] = f"[{len(data['enrichment_data'])} fields]"
    return _json_response(200, data)


def _report_groups(storage, entity_type):
    """The entity type's reported groups (members of a group listed once), or [] when it has no
    report yet. ONLY a not-found answer reads as "no duplicates": any other read error or a
    malformed report raises ``UiError(500)`` after a ``report_unreadable`` alert, so an unreadable
    report is never shown as "No duplicates found" and never lets the review be marked complete.
    """
    try:
        data = storage.read_json(_report_path(entity_type))
        items = data.get("duplicates", data.get("related", []))
        if not isinstance(items, list) or not all(isinstance(g, dict) for g in items):
            raise ValueError("the report's groups are not a list of objects")
        return _dedupe_groups(items)
    except (
        Exception
    ) as e:  # noqa: BLE001 - re-raised as the alerted 500 unless not-found
        if ui_common.is_not_found(e):
            return []
        observe_error(
            "dedup_ui",
            "report_unreadable",
            note=(
                f"the {entity_type} duplicate report could not be read, so its groups are not "
                f"shown and Mark Review Complete is refused: check this Lambda's S3 read access "
                f"to {_report_path(entity_type)} and that the file is valid JSON, then reload"
            ),
            entity=entity_type,
            error_type=type(e).__name__,
        )
        raise UiError(
            500,
            f"the {entity_type} duplicate report could not be read (see the Lambda log)",
        ) from None


def _get_groups(storage):
    """Return pending duplicate groups for every entity type (each group's members sorted for
    display: people longest name first, others alphabetically). The report itself keeps its own
    order: the page sends member FILE NAMES, never positions in this display order."""
    result = {}
    for entity in ENTITY_TYPES:
        items = _report_groups(storage, entity)
        for item in items:
            members = _members(item)
            if entity == "people":
                members.sort(key=lambda p: len(_display_name(p)), reverse=True)
            else:
                members.sort(key=lambda p: _display_name(p).lower())
        items.sort(
            key=lambda g: max(
                (_display_name(p) for p in _members(g)), key=len, default=""
            ).lower()
        )
        result[entity] = items
    return _json_response(200, result)


def _display_name(member):
    """A report member's name as text ("" when it has none: a malformed entry never raises)."""
    return str(member.get("name") or "") if isinstance(member, dict) else ""


def _members(group):
    """A group's member list (``people``, or ``groups`` for the unit report)."""
    members = group.get("people", group.get("groups", []))
    return members if isinstance(members, list) else []


def _handle_action(event, storage, config):
    """Process merge/skip/exclude for a duplicate group. The group and its members are named by
    FILE NAME (the page's display order is not the report's stored order)."""
    body = ui_common.parse_json_body(event)
    action = ui_common.closed_choice(
        body.get("action"), ("merge", "exclude", "skip"), "action"
    )
    entity_type = ui_common.closed_choice(
        body.get("entity_type"), ENTITY_TYPES, "entity type"
    )
    group_filenames = ui_common.body_str_set(body, "group_filenames")
    primary, excluded = _merge_choice(body) if action == "merge" else ("", set())
    # Find group index in the raw report by matching filenames
    group_index = _resolve_group_index(storage, entity_type, group_filenames, body)
    if group_index is None:
        # NEVER fall back to another group: a re-sent action (its first try committed, but the
        # browser saw a network error) would otherwise merge whatever group is now first
        observe(
            "dedup",
            "action_group_gone",
            status="warn",
            entity=entity_type,
            action=action,
            files=len(group_filenames),
        )
        return _json_response(
            409,
            {
                "result": "gone",
                "error": "this group is no longer in the report (already committed?)",
            },
        )

    if action == "merge":
        return _do_merge(
            entity_type,
            group_index,
            primary,
            excluded,
            storage,
            config,
            group_filenames=frozenset(group_filenames),
        )
    elif action == "exclude":
        return _do_exclude(entity_type, group_index, storage)
    return _do_skip(entity_type, group_index, storage)


def _merge_choice(body):
    """(primary file name, excluded file names) of a merge action. The primary is required: an
    action queued by an older page (positions instead of names) is refused, never guessed.
    """
    if "primary_filename" not in body:
        raise UiError(
            400,
            "this queued merge has no primary_filename (queued by an older page): clear the "
            "queue and choose the group's members again",
        )
    primary = ui_common.safe_name(body.get("primary_filename"), "primary_filename")
    return primary, ui_common.body_str_set(body, "excluded_filenames")


def _resolve_group_index(storage, entity_type, group_filenames, body):
    """The index of the report group holding ``group_filenames``, or None when the action names
    no files, the report does not exist, or no group holds ALL of them (the group was already
    committed or changed). Any other read error propagates (a 500, never a silent "gone").
    """
    if not group_filenames:
        return None  # an action must name its group's files: no index guess
    try:
        rpt = storage.read_json(_report_path(entity_type))
    except Exception as e:  # noqa: BLE001
        if ui_common.is_not_found(e):
            return None  # no report: the group is gone (the caller answers 409)
        raise  # any other read error is a 500 (handler -> observe_error), never a silent "gone"
    raw_groups = rpt.get("duplicates", rpt.get("related", []))
    for i, g in enumerate(raw_groups):
        if group_filenames <= {p.get("filename", "") for p in _members(g)}:
            return i
    return None


def _do_skip(entity_type, group_index, storage):
    """Record 'reviewed but no action' state so the pair is suppressed on the next run, then
    remove the group from the report."""
    try:
        rpt = storage.read_json(_report_path(entity_type))
        grps = rpt.get("duplicates", rpt.get("related", []))
        grp_people = _members(grps[group_index]) if group_index < len(grps) else []
    except Exception as e:  # noqa: BLE001
        grp_people = []
        observe_warn_counted(
            "dedup_ui",
            "skip_report_unreadable",
            key=("skip", entity_type),
            note=(
                "the report could not be read, so this skip was NOT recorded as reviewed and "
                "the pair will be offered again: check S3 access to the duplicate report"
            ),
            entity=entity_type,
            error_type=type(e).__name__,
        )
    # Record "reviewed but no action" state so pair is suppressed on next run
    _record_reviewed(entity_type, grp_people)
    _remove_group_from_report(entity_type, group_index, storage, grp_people)
    return _json_response(200, {"result": "skipped"})


def _dedupe_groups(groups):
    """Remove entries within groups that point to the same file."""
    cleaned = []
    for item in groups:
        key = "people" if "people" in item else "groups"
        people = item.get(key, [])
        seen = set()
        unique = []
        for p in people:
            fn = p.get("filename", "")
            if fn and fn not in seen:
                seen.add(fn)
                unique.append(p)
        if len(unique) >= 2:
            item[key] = unique
            cleaned.append(item)
    return cleaned


def _do_merge(
    entity_type,
    group_index,
    primary_filename,
    excluded_filenames,
    storage,
    _config,
    group_filenames=frozenset(),
):
    """Merge a duplicate group: the members named by file name (``excluded_filenames`` left out,
    ``primary_filename`` the survivor), resolved against the RAW report group. Only members the
    reviewer saw (``group_filenames``, the page's list) are merged: a report group that holds
    another member now is a 409 and nothing is merged."""
    report = storage.read_json(_report_path(entity_type))
    groups = report.get("duplicates", report.get("related", []))

    if group_index >= len(groups):
        return _json_response(400, {"error": "invalid group_index"})

    all_people = _members(groups[group_index])
    people, primary_index = _select_members(
        all_people, primary_filename, excluded_filenames, group_filenames
    )
    logger.info(
        "Merge: entity=%s idx=%d people=%d excluded=%d",
        entity_type,
        group_index,
        len(all_people),
        len(excluded_filenames),
    )
    if len(people) < 2:
        _remove_group_from_report(entity_type, group_index, storage, all_people)
        return _json_response(
            200,
            {"result": "skipped", "reason": "fewer than 2 entries after exclusions"},
        )

    snapshot_id, result = _merge_with_snapshot(
        entity_type, people, primary_index, storage
    )
    if result is not None:
        if not _keeps_group(result):
            _remove_group_from_report(entity_type, group_index, storage, all_people)
        return result  # a refusal or a partial merge leaves the group for review
    _remove_group_from_report(entity_type, group_index, storage, all_people)
    excluded_people = [
        p for p in all_people if dedup_merge.member_file_name(p) in excluded_filenames
    ]
    if len(excluded_people) >= 2:
        _re_cluster_and_add(entity_type, excluded_people, storage)
    return _json_response(
        200,
        {
            "result": "merged",
            "primary": _display_name(people[primary_index]) or primary_filename,
            "snapshot_id": snapshot_id,
        },
    )


def _select_members(all_people, primary_filename, excluded_filenames, seen=frozenset()):
    """(the members that are merged, the primary's index among them): the members the reviewer
    saw (``seen``: the page's file names; empty = no check) less those named in
    ``excluded_filenames``. A report group that holds a member the reviewer did not see (it
    gained one since the page loaded) is a 409: an unseen record is never merged. A primary that
    is not one of the included members is a 422 (nothing is merged): the survivor is never
    guessed."""
    _refuse_unseen(all_people, seen)
    people = [
        p
        for p in all_people
        if dedup_merge.member_file_name(p) not in excluded_filenames
    ]
    for i, p in enumerate(people):
        if dedup_merge.member_file_name(p) == primary_filename:
            return people, i
    raise UiError(
        422,
        "the chosen primary is not an included member of this group; nothing was merged",
    )


def _refuse_unseen(all_people, seen):
    """A 409 (said) when the report group holds a member that is not in ``seen``."""
    unseen = [
        n
        for n in (dedup_merge.member_file_name(p) for p in all_people)
        if seen and n and n not in seen
    ]
    if not unseen:
        return
    observe(
        "dedup_ui",
        "group_gained_members",
        status="warn",
        files=len(unseen),
        note="the report group holds members the reviewer did not see, so nothing was "
        "merged: reload the page and review the group again",
    )
    raise UiError(
        409,
        "this group changed since the page loaded (it holds records you have not seen); "
        "nothing was merged - reload and review it again",
    )


def _merge_with_snapshot(entity_type, people, primary_index, storage):
    """(snapshot id, ``_merge_files`` result) of one merge: the undo snapshot and journal first
    (a merge is never started without them; a retry of an unfinished merge of the same members
    continues the first attempt's), the merge, then the book manifests (also when the merge raised
    after it deleted a file)."""
    snapshot_id, journal = _open_merge(entity_type, people, storage)
    discard_moves()  # a warm container may hold moves of an earlier, unfinished merge
    result = None
    try:
        result = _merge_files(entity_type, people, primary_index, storage, journal)
    finally:
        _repoint_manifests(result, journal)
    return snapshot_id, result


def _merge_marker_key(entity_type, people):
    """The key that names the UNFINISHED merge of exactly these members (one per entity type and
    member set, whichever member is the primary): it holds the snapshot id a retry continues.
    """
    names = sorted({n for n in (dedup_merge.member_file_name(p) for p in people) if n})
    digest = hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()[:32]
    return f"dedup/history/open/{entity_type}-{digest}.json"


def _open_merge(entity_type, people, storage):
    """(snapshot id, journal) of the merge about to run. A retry of an unfinished merge of the
    same members continues the FIRST attempt's snapshot and journal: that snapshot is the only
    true pre-merge state (a later one would copy half-merged records), and the one journal then
    holds what every attempt did, so one undo reverses all of it."""
    marker = _merge_marker_key(entity_type, people)
    resumed = _resume_merge(entity_type, storage, marker)
    if resumed is not None:
        return resumed
    snapshot_id = _save_merge_snapshot(entity_type, people, storage)
    journal = _Journal(storage, snapshot_id, entity_type)
    journal.save()
    _remember_open_merge(storage, marker, entity_type, snapshot_id)
    return snapshot_id, journal


def _remember_open_merge(storage, marker, entity_type, snapshot_id):
    """Store the marker a retry finds. A failure refuses the merge (nothing is merged yet): a
    retry that could not find its first snapshot would take a second one of half-merged records.
    """
    try:
        ok = ui_common.write_json_checked(
            storage, marker, {"entity_type": entity_type, "snapshot_id": snapshot_id}
        )
        err = "refused"
    except Exception as e:  # noqa: BLE001 - said below
        ok, err = False, type(e).__name__
    if ok:
        return
    observe_error(
        "dedup_ui",
        "merge_marker_failed",
        note=(
            "the marker that lets a retry continue this merge's snapshot could not be stored, "
            "so the merge was refused and nothing changed: check this Lambda's s3:PutObject on "
            "dedup/*, then retry"
        ),
        entity=entity_type,
        error_type=err,
    )
    raise UiError(503, "the merge could not be recorded; nothing was merged")


def _resume_merge(entity_type, storage, marker):
    """(snapshot id, journal) of the unfinished merge ``marker`` names, or None when there is none
    (no marker, or its merge is finished or undone). A marker that cannot be read refuses the
    merge: starting a second snapshot over half-merged records is what the marker prevents.
    """
    try:
        found = storage.read_json(marker)
    except Exception as e:  # noqa: BLE001
        if ui_common.is_not_found(e):
            return None
        observe_error(
            "dedup_ui",
            "merge_marker_unreadable",
            note=(
                "the marker of an earlier, unfinished merge of this group could not be read, so "
                "the merge was refused and nothing changed (a second snapshot would copy "
                "half-merged records): check this Lambda's s3:GetObject on dedup/*, then retry"
            ),
            entity=entity_type,
            error_type=type(e).__name__,
        )
        raise UiError(
            503, "an earlier merge of this group could not be read; nothing was merged"
        ) from None
    try:
        snapshot_id = ui_common.safe_snapshot_id(
            found.get("snapshot_id") if isinstance(found, dict) else None
        )
    except UiError:
        return None
    journal = _read_journal(storage, snapshot_id, ENTITY_PREFIXES[entity_type])
    if journal is not None and (
        journal.get("complete")
        or journal.get("undone")
        or journal.get("entity_type") != entity_type
    ):
        return None
    if storage.exists(f"dedup/history/{snapshot_id}/manifest.json") is not True:
        return None
    observe_info(
        "dedup_ui",
        "merge_resumed",
        snapshot_id=snapshot_id,
        entity=entity_type,
        note="a retry of an unfinished merge continues its first snapshot and journal",
    )
    return snapshot_id, _Journal(storage, snapshot_id, entity_type, journal)


def _repoint_manifests(result, journal=None):
    """D26-3: the files this merge removed are replaced by the survivor in every book's manifest.
    A merge that removed nothing (refused, failed) drops the noted moves. With a ``journal`` the
    journal says whether a file was deleted, so a merge that raised AFTER its deletes still
    repoints the books; without one the response says (an error status removed nothing). Before
    the flush the books that list a merged-away file are read into ``journal`` (the undo lists the
    file there again)."""
    if journal is not None:
        removed = journal.deleted
    else:
        removed = result is None or int(result.get("statusCode", 200)) < 400
    if not removed:
        discard_moves()
        return
    table = get_dynamo_table(cache_table_name())
    if journal is not None:
        journal.record_manifest_books(BookManifest(dynamo_table=table))
    flush_moves(BookManifest(dynamo_table=table))


def _keeps_group(result):
    """An error, a refusal or a partial merge leaves the group in the report (before, a failed
    merge still removed it, so the duplicates left review unmerged)."""
    status = int(result.get("statusCode", 200))
    return status >= 400 or status == 202


def _new_snapshot_id():
    """A snapshot id nobody else has: the milliseconds since the epoch, then 12 characters of a
    ULID's random part. Two merges in one millisecond (or two Lambda containers) never share, and
    so never overwrite, a snapshot: no free-id search (its check-then-write window was a race).
    """
    import time

    return f"{int(time.time() * 1000)}-{new_ulid()[-12:]}"


def _save_merge_snapshot(entity_type, people, storage):
    """Save pre-merge snapshots for undo support. Returns snapshot_id. A merge is never started
    with an incomplete snapshot: a member that exists but could not be copied (or a manifest that
    could not be written) raises ``UiError(503)`` and nothing is merged - an undo that silently
    restores less than was merged is worse than a refused merge the reviewer can retry. A member
    already gone (merged earlier) has nothing to save."""
    prefix = ENTITY_PREFIXES[entity_type]
    snapshot_id = _new_snapshot_id()
    snapshot_prefix = f"dedup/history/{snapshot_id}"
    files_saved, failed = [], []
    for person in people:
        filename = dedup_merge.member_file_name(person)
        if not filename:
            continue
        try:
            data = storage.read_json(f"{prefix}/{filename}")
            if not ui_common.write_json_checked(
                storage, f"{snapshot_prefix}/{entity_type}/{filename}", data
            ):
                failed.append(
                    filename
                )  # the schema guard blocked the copy: no undo for it
                continue
            files_saved.append(filename)
        except Exception as e:  # noqa: BLE001
            if not ui_common.is_not_found(e):
                failed.append(filename)
    if failed:
        observe_error(
            "dedup_ui",
            "snapshot_incomplete",
            note=(
                "the undo snapshot could not be saved, so the merge was refused and nothing "
                "changed: a member the schema guard blocks (a BLOCKED line in this log names the "
                "field) or no S3 write access to dedup/history; fix that, then retry the merge"
            ),
            entity=entity_type,
            failed=len(failed),
            saved=len(files_saved),
        )
        raise UiError(503, "undo snapshot could not be saved; nothing was merged")
    storage.write_json(
        f"{snapshot_prefix}/manifest.json",
        {
            "entity_type": entity_type,
            "prefix": prefix,
            "files": files_saved,
            "timestamp": snapshot_id.split("-")[0],
        },
    )
    logger.info("Saved merge snapshot %s: %d files", snapshot_id, len(files_saved))
    return snapshot_id


def _union_by(key):
    """A journal merger: the old entries, then the new ones whose ``key(entry)`` is not there."""

    def merge(old, new):
        have = {key(x) for x in old or []}
        return list(old or []) + [x for x in new if key(x) not in have]

    return merge


def _merge_index_changes(old, new):
    """Index entry changes of several attempts as one: each name keeps the value it had BEFORE the
    first attempt and the value the last attempt set."""
    out = {k: list(v) for k, v in (old or {}).items()}
    for name, (before, after) in new.items():
        out[name] = [out[name][0] if name in out else before, after]
    return out


def _merge_books(old, new):
    """``{file: [books]}`` of several attempts: the books of each file, once each."""
    out = {k: list(v) for k, v in (old or {}).items()}
    for name, books in new.items():
        out[name] = list(dict.fromkeys([*out.get(name, []), *books]))
    return out


# How ``_Journal.add`` folds a field into what the journal already holds (an unfinished merge is
# retried, and one journal then covers every attempt); a field not listed here is replaced.
_JOURNAL_MERGERS = {
    "retired": _union_by(lambda r: r["file"]),
    "pointers": _union_by(lambda p: (p["old"], p["new"])),
    "refs": lambda old, new: list(old or []) + list(new),
    "queued_moves": lambda old, new: list(old or []) + list(new),
    "index": _merge_index_changes,
    "manifest_books": _merge_books,
    # members deleted by an earlier attempt keep their stamp, so undo still sees a recreated file
    "expected": lambda old, new: {**(old or {}), **new},
}
# NOTE: ``retired`` lists every secondary STAGED for retirement (unioned across attempts), not
# only those deleted: undo restores each from the snapshot, which is a no-op for one still there.


class _Journal:
    """What one merge changed beyond the member files, saved as
    ``dedup/history/<snapshot>/journal.json`` BEFORE the merged-away files are deleted (and again
    when done), so the undo can reverse it: the merge pointers, every event ref repointed (file,
    sub-event, position, repoint pass), the name-index entries (before / after), the books whose
    manifest listed a merged-away file, the photo moves queued, and ``expected``: each member's
    state right after the merge (the undo refuses a finished merge when a record changed since).
    A retry of an unfinished merge continues the same journal (``add`` folds each attempt in), so
    an undo reverses every attempt. ``deleted``: this process deleted a merged-away file.
    """

    def __init__(self, storage, snapshot_id, entity_type, data=None):
        self.storage = storage
        self.key = f"dedup/history/{snapshot_id}/journal.json"
        self.data = (
            data
            if data is not None
            else {
                "entity_type": entity_type,
                "entity_dir": ENTITY_PREFIXES[entity_type].rsplit("/", 1)[-1],
                "complete": False,
            }
        )
        self.deleted = False

    def save(self, **fields):
        """Replace ``fields`` in the journal and store it. A failed write is tried once more; a
        second failure raises (before the deletes: nothing is deleted then; after them: said by
        the caller)."""
        self.data.update(fields)
        self._write()

    def add(self, **fields):
        """Fold ``fields`` into the journal (``_JOURNAL_MERGERS``: what an earlier attempt of this
        merge recorded stays) and store it."""
        for name, value in fields.items():
            merger = _JOURNAL_MERGERS.get(name)
            self.data[name] = merger(self.data.get(name), value) if merger else value
        self._write()

    def _write(self):
        try:
            self.storage.write_json(self.key, self.data)
        except (
            Exception
        ):  # noqa: BLE001 - one retry (a transient S3 error), then it raises
            logger.warning("journal save failed, retrying once", exc_info=True)
            self.storage.write_json(self.key, self.data)

    def record_manifest_books(self, manifest):
        """Read which books list each retired file (before the manifests are repointed) and store
        it. A failure is said and the merge goes on: the undo then does not list the file again.
        """
        names = [r["file"] for r in self.data.get("retired", [])]
        try:
            books = manifest.books_listing(self.data["entity_dir"], names)
            self.add(manifest_books=books)
        except Exception as e:  # noqa: BLE001 - the merge stands; said below
            observe_error(
                "dedup_ui",
                "journal_manifest_failed",
                note=(
                    "the books that list the merged-away files could not be read, so an undo of "
                    "this merge will NOT list them in those books again: check this Lambda's "
                    "DynamoDB Scan on the cache table, or repoint by hand with "
                    "scripts/repoint_manifest.py after an undo"
                ),
                files=len(names),
                error_type=type(e).__name__,
            )


def _read_manifest_for_undo(storage, snapshot_id):
    """The snapshot manifest re-validated against ENTITY_PREFIXES and the safe-name rule (it is
    stored data, not trusted): (entity_type, prefix, files) or a UiError."""
    try:
        manifest = storage.read_json(f"dedup/history/{snapshot_id}/manifest.json")
    except Exception as e:  # noqa: BLE001
        if ui_common.is_not_found(e):
            raise UiError(404, "snapshot not found") from None
        raise
    entity_type = manifest.get("entity_type") if isinstance(manifest, dict) else None
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if (
        entity_type not in ENTITY_TYPES
        or manifest.get("prefix") != ENTITY_PREFIXES[entity_type]
        or not isinstance(files, list)
    ):
        observe_error(
            "dedup_ui",
            "undo_manifest_invalid",
            note=(
                "a snapshot manifest does not match the known entity prefixes, so the undo was "
                "refused: inspect dedup/history/<snapshot_id>/manifest.json"
            ),
            snapshot_id=snapshot_id,
        )
        raise UiError(422, "snapshot manifest is invalid; nothing was restored")
    return (
        entity_type,
        ENTITY_PREFIXES[entity_type],
        [ui_common.safe_name(f, "snapshot file") for f in files],
    )


class _RestoreBlocked(Exception):
    """The write-time schema guard refused a snapshot record on restore."""


def _read_journal(storage, snapshot_id, prefix):
    """The snapshot's journal (``_Journal``), or None for a snapshot made before journals existed
    (its undo restores the record files only). Re-validated like the manifest: it is stored data,
    not trusted (``_journal_problem``); a malformed one is a 400 and an alert. ``prefix`` is the
    entity prefix of the snapshot's manifest."""
    try:
        journal = storage.read_json(f"dedup/history/{snapshot_id}/journal.json")
    except Exception as e:  # noqa: BLE001
        if ui_common.is_not_found(e):
            return None
        raise
    problem = _journal_problem(journal, prefix)
    if problem:
        observe_error(
            "dedup_ui",
            "undo_journal_invalid",
            note=(
                "a snapshot journal is malformed, so the undo was refused and nothing was "
                "restored: inspect dedup/history/<snapshot_id>/journal.json (the problem "
                "names the field)"
            ),
            snapshot_id=snapshot_id,
            problem=problem,
        )
        raise UiError(400, "snapshot journal is invalid; nothing was restored")
    return journal


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_str_or_none(value):
    return value is None or isinstance(value, str)


def _ref_file_ok(file):
    """A journal ref must name an event file under output/content (no ``..``)."""
    return (
        isinstance(file, str)
        and file.startswith("output/content/")
        and file.endswith("-event.json")
        and ".." not in file.split("/")
    )


# the sub-event ref arrays a merge repoints (``ref_rebase``): a journal naming another key is
# not one this handler wrote and is never applied to an event
_REF_KEYS = frozenset(ID_FIELD_TO_REF_KEY.values())


def _ref_where_ok(r):
    return _is_int(r.get("sub")) and r.get("key") in _REF_KEYS and _is_int(r.get("pos"))


def _ref_ids_ok(r):
    return (
        isinstance(r.get("old"), str)
        and _is_str_or_none(r.get("new"))
        and (r.get("pass") is None or _is_int(r["pass"]))
    )


def _refs_ok(refs):
    """Every entry has the shape ``_repoint_subevents`` records (plus its ``pass``)."""
    return isinstance(refs, list) and all(
        isinstance(r, dict)
        and _ref_file_ok(r.get("file"))
        and _ref_where_ok(r)
        and _ref_ids_ok(r)
        for r in refs
    )


def _pointers_ok(pointers):
    from src.schemas import is_ulid

    return isinstance(pointers, list) and all(
        isinstance(x, dict) and is_ulid(x.get("old")) and is_ulid(x.get("new"))
        for x in pointers
    )


def _retired_ok(retired):
    return isinstance(retired, list) and all(
        isinstance(r, dict)
        and bool(dedup_merge.member_file_name({"filename": r.get("file")}))
        for r in retired
    )


def _queued_ok(moves):
    return isinstance(moves, list) and all(
        isinstance(m, dict)
        and isinstance(m.get("name"), str)
        and is_queue_name(m["name"])
        for m in moves
    )


def _index_ok(index):
    """``{name: [before, after]}`` with each of the two a string or None."""
    return isinstance(index, dict) and all(
        isinstance(k, str)
        and isinstance(v, list)
        and len(v) == 2
        and all(_is_str_or_none(x) for x in v)
        for k, v in index.items()
    )


def _safe_name_ok(name):
    try:
        ui_common.safe_name(name, "file")
    except UiError:
        return False
    return True


def _safe_book_ok(book):
    try:
        ui_common.safe_book(book)
    except UiError:
        return False
    return True


def _books_ok(books):
    """``{file name: [book, ...]}``: each file a plain record file name (``safe_name``), each book
    a safe slug (``safe_book``)."""
    return isinstance(books, dict) and all(
        _safe_name_ok(k) and isinstance(v, list) and all(_safe_book_ok(b) for b in v)
        for k, v in books.items()
    )


def _expected_ok(expected):
    return isinstance(expected, dict) and all(
        isinstance(k, str) and _is_str_or_none(v) for k, v in expected.items()
    )


# the journal fields ``_Journal`` writes, each with the check of its shape
_JOURNAL_CHECKS = (
    ("refs", _refs_ok),
    ("pointers", _pointers_ok),
    ("retired", _retired_ok),
    ("queued_moves", _queued_ok),
    ("index", _index_ok),
    ("manifest_books", _books_ok),
    ("expected", _expected_ok),
    ("passes", _is_int),
)


def _journal_problem(journal, prefix):
    """The name of the first journal field that is not what ``_Journal`` writes ("" when it is
    sound): ``entity_dir`` must be the manifest prefix's entity, ``pointers`` ULID pairs, ``index``
    a dict of two-element lists, ``refs`` event-file refs, the others their shapes."""
    if not isinstance(journal, dict):
        return "journal"
    if journal.get("entity_dir") != prefix.rsplit("/", 1)[-1]:
        return "entity_dir"
    for name, ok in _JOURNAL_CHECKS:
        if name in journal and not ok(journal[name]):
            return name
    for flag in ("complete", "undone"):
        if flag in journal and not isinstance(journal[flag], bool):
            return flag
    return ""


def _changed_since_merge(storage, prefix, snapshot_id, entity_type, journal, files):
    """The member files whose stored state is neither the one recorded right after the merge nor
    the snapshot's copy (already restored by an earlier, interrupted undo): somebody changed them
    since, and an undo would overwrite that."""
    expected = journal.get("expected") or {}
    changed = []
    for name in files:
        if name not in expected:
            continue
        current = _stored_stamp(storage, f"{prefix}/{name}")
        snap = _stored_stamp(
            storage, f"dedup/history/{snapshot_id}/{entity_type}/{name}"
        )
        if current not in (expected[name], snap):
            changed.append(name)
    return changed


def _handle_undo(event, storage):
    """Undo a merge: restore the member files from the snapshot and reverse what the merge did
    around them (merge pointers, repointed event refs, name-index entries, book manifests, queued
    photo moves). Refused (409, nothing changed) when a finished merge's records changed since;
    an unfinished merge can be undone (its journal lists everything done so far).
    """
    body = ui_common.parse_json_body(event)
    snapshot_id = ui_common.safe_snapshot_id(body.get("snapshot_id"))
    entity_type, prefix, files = _read_manifest_for_undo(storage, snapshot_id)
    journal = _read_journal(storage, snapshot_id, prefix)
    blocked = _undo_blocked(storage, prefix, snapshot_id, entity_type, journal, files)
    if blocked is not None:
        return blocked
    moves_ok, applied = _retract_photo_moves(journal)
    restored, failed = _restore_records(
        storage, prefix, snapshot_id, entity_type, files
    )
    logger.info("Undo: restored %d files from snapshot %s", restored, snapshot_id)
    if failed:
        return _json_response(
            500,
            {
                "error": f"{failed} of {restored + failed} files could not be restored "
                "(see the Lambda log); nothing else was reversed, undo again after fixing it",
                "restored": restored,
            },
        )
    unreversed = [] if journal is None else _reverse_journal(storage, prefix, journal)
    if not moves_ok:
        unreversed.append("queued photo moves")
    if unreversed:
        return _json_response(
            500,
            {
                "error": "the records were restored but these could not be reversed: "
                + ", ".join(unreversed)
                + " (see the Lambda log); undo again after fixing it",
                "restored": restored,
            },
        )
    _mark_undone(storage, snapshot_id, journal)
    out = {"result": "undone", "restored": restored, "snapshot_id": snapshot_id}
    if applied:
        out["photo_moves_already_applied"] = applied
    if journal is None:
        out["note"] = "an older snapshot: only the record files were restored"
    return _json_response(200, out)


def _mark_undone(storage, snapshot_id, journal):
    """Store ``undone`` in the journal: a retry of the same group then takes a fresh snapshot
    instead of continuing this one (its records are as before the merge again)."""
    if journal is None:
        return
    try:
        storage.write_json(
            f"dedup/history/{snapshot_id}/journal.json", {**journal, "undone": True}
        )
    except Exception as e:  # noqa: BLE001 - the undo itself is done; said
        observe_error(
            "dedup_ui",
            "undo_mark_failed",
            note=(
                "the undo is done but its journal could not be marked undone, so a later merge "
                "of the same records may continue this snapshot: check this Lambda's "
                "s3:PutObject on dedup/*, then re-run the undo (it is idempotent)"
            ),
            snapshot_id=snapshot_id,
            error_type=type(e).__name__,
        )


def _retract_photo_moves(journal):
    """(ok, applied): take back the photo moves the merge queued that no phase task has applied
    yet. ``applied``: ``{name, old_id, new_id}`` of the moves already applied (said: those photo
    records still name the survivor and are repointed by hand). ``ok`` False: a queued move could
    not be removed (said by ``photo_pending.retract``)."""
    queued = [] if journal is None else journal.get("queued_moves", [])
    if not queued:
        return True, []
    _, applied_names, failed = retract([m["name"] for m in queued])
    applied = [m for m in queued if m["name"] in applied_names]
    if applied:
        observe_error(
            "dedup_ui",
            "undo_photo_moves_applied",
            note=(
                "these photo moves of the undone merge were already applied, so the photo "
                "records still name the survivor instead of the restored record: repoint them "
                "by hand (the ids are in the undo response and the journal's queued_moves)"
            ),
            moves=len(applied),
            ids=",".join(
                f"{m.get('old_id', '')}>{m.get('new_id', '')}" for m in applied
            )[:190],
        )
    return not failed, applied


def _undo_blocked(storage, prefix, snapshot_id, entity_type, journal, files):
    """A 409 response when a record changed since the merge finished, else None. An unfinished
    merge has no recorded end state to compare with: its undo is allowed."""
    if journal is None or not journal.get("complete"):
        return None
    changed = _changed_since_merge(
        storage, prefix, snapshot_id, entity_type, journal, files
    )
    if not changed:
        return None
    observe_info(
        "dedup_ui",
        "undo_refused_changed",
        snapshot_id=snapshot_id,
        files=",".join(changed)[:200],
        note="the undo was refused because these records changed after the merge; the reviewer "
        "was told which",
    )
    return _json_response(
        409,
        {
            "error": "these records changed after the merge, so nothing was restored: "
            + ", ".join(n[:60] for n in changed[:5]),
            "changed": changed[:20],
        },
    )


def _restore_records(storage, prefix, snapshot_id, entity_type, files):
    """Copy each snapshot file back (schema-checked). (restored, failed) counts; each failure is
    said."""
    restored, failed = 0, 0
    for filename in files:
        try:
            data = storage.read_json(
                f"dedup/history/{snapshot_id}/{entity_type}/{filename}"
            )
            if not ui_common.write_json_checked(storage, f"{prefix}/{filename}", data):
                raise _RestoreBlocked(filename)
            restored += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            observe_error(
                "dedup_ui",
                "undo_restore_failed",
                note=(
                    "a snapshot file could not be restored (error_type _RestoreBlocked: the "
                    "schema guard refused the record): fix or copy it by hand from "
                    "dedup/history/<snapshot_id>/<entity>/ to its entity directory"
                ),
                snapshot_id=snapshot_id,
                file=filename,
                error_type=type(e).__name__,
            )
    return restored, failed


def _reverse_journal(storage, prefix, journal):
    """Reverse the pointers, event refs, index entries and manifest listings of a merge (each step
    idempotent). The names of the steps that could not be completed (each said where it failed).
    """
    steps = (
        ("pointers", _remove_pointers),
        ("event refs", _restore_event_refs),
        ("name index", _restore_index),
        ("book manifests", _relist_manifests),
    )
    return [name for name, step in steps if not step(storage, prefix, journal)]


def _remove_pointers(storage, prefix, journal):
    """Delete the merge pointers (the restored records' ids lead to themselves again)."""
    from src.utils import id_aliases

    entity = journal["entity_dir"]
    return all(
        [
            id_aliases.remove(entity, p["old"], p["new"])
            for p in journal.get("pointers", [])
        ]
    )


def _restore_event_refs(storage, prefix, journal):
    """Put each repointed ref back at its position (only where it still holds the survivor's id).
    True when every event file was read and saved."""
    by_file = {}
    for r in journal.get("refs", []):
        by_file.setdefault(r["file"], []).append(r)
    ok = True
    for rel, positions in by_file.items():
        ok = _restore_one_event_file(storage, rel, positions) and ok
    return ok


def _restore_one_event_file(storage, rel, positions):
    """Restore one event file: the repoint passes last to first (a later pass may have repointed
    what an earlier one wrote)."""
    try:
        d = storage.read_json(rel)
        event = d.get("Event", d)
        restored = 0
        for n in sorted({p.get("pass") or 0 for p in positions}, reverse=True):
            restored += _restore_ref_positions(
                event, [p for p in positions if (p.get("pass") or 0) == n]
            )
        if restored:
            return ui_common.write_json_checked(storage, rel, d)
        return True
    except Exception as e:  # noqa: BLE001
        observe_error(
            "dedup_ui",
            "undo_refs_failed",
            note=(
                "an event file's refs could not be put back after an undo, so it still names "
                "the survivor instead of the restored record: check the file in output/content "
                "and S3 write access, then undo again"
            ),
            file=rel,
            error_type=type(e).__name__,
        )
        return False


def _restore_index(storage, prefix, journal):
    """Put the name-index entries the merge changed back, where they still hold what the merge set.
    True when the index was saved (or nothing changed)."""
    changes = journal.get("index") or {}
    if not changes:
        return True
    key = f"{prefix}/index.json"
    try:
        index = storage.read_json(key)
        for name, (before, after) in changes.items():
            if index.get(name) != after:
                continue  # changed since the merge: left as it is
            if before is None:
                index.pop(name)
            else:
                index[name] = before
        return ui_common.write_json_checked(storage, key, index)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "dedup_ui",
            "undo_index_failed",
            note=(
                "the name index could not be put back after an undo, so the restored records' "
                "names still lead to the survivor: check S3 access to the entity index.json, "
                "then undo again"
            ),
            entity=journal.get("entity_dir", ""),
            error_type=type(e).__name__,
        )
        return False


def _relist_manifests(storage, prefix, journal):
    """List each restored file in the books whose manifest listed it before the merge (the
    survivor stays listed too: it is a real record and a scoped Phase 3 may fetch both).
    """
    books = journal.get("manifest_books") or {}
    if not books:
        return True
    manifest = BookManifest(dynamo_table=get_dynamo_table(cache_table_name()))
    try:
        for name, listed in books.items():
            name = ui_common.safe_name(name, "file")
            for book in listed:
                manifest.register(
                    ui_common.safe_book(book), journal["entity_dir"], name
                )
        return True
    except Exception as e:  # noqa: BLE001
        observe_error(
            "dedup_ui",
            "undo_manifest_failed",
            note=(
                "a restored file could not be listed in its books again: check this Lambda's "
                "DynamoDB access to the cache table, then undo again"
            ),
            error_type=type(e).__name__,
        )
        return False


@dataclass
class _Staged:
    """A reviewed group downloaded to a temp ``output/<entity>/`` directory: the members as the
    merge sees them (``available``, checked names), the primary's index, every file as downloaded
    (``baseline``, to tell what the merge changed) and the members that were retired (their file
    is gone from the temp directory once merged) and ``pointers`` the merge pointers the merge
    collected, ``(entity, old id, survivor id, source)``: they are stored by ``_commit`` after the
    S3 writes, never before."""

    edir: Path
    available: list
    primary: int
    baseline: dict
    retired: list = field(default_factory=list)
    pointers: list = field(default_factory=list)


def _merge_files(entity_type, people, primary_index, storage, journal=None):
    """Merge a reviewed group of ANY entity type with the ONE merge (``src/dedup/merge.py``: the
    ECS dedup's merge order, field union, aliases, name index, merge pointers, photo moves) on a
    temp copy, then commit it to S3 in a crash-safe order:

      1. every changed file (survivor, name index) is written with the schema check; one refused
         stops here and nothing is deleted;
      2. ONE pass repoints every merged-away id in the event files; any file it could not read or
         save stops here and nothing is deleted;
      3. the journal (undo record) is stored;
      4. only then are the merged-away files deleted.

    Returns None when every secondary was merged and deleted, else the response: 422 (refused,
    nothing changed), 502 (refs not all repointed, nothing deleted), 200 'skipped' (fewer than two
    left) or 202 'partial' (some secondaries kept; the group stays in the report).
    """
    prefix = ENTITY_PREFIXES[entity_type]
    entity = prefix.rsplit("/", 1)[-1]
    safe = _checked_members(people, primary_index, entity)
    if isinstance(safe, dict):
        return safe
    with tempfile.TemporaryDirectory() as tmp:
        edir = Path(tmp) / "output" / entity
        edir.mkdir(parents=True)
        staged = _stage(prefix, safe, primary_index, edir, storage)
        if isinstance(staged, dict):
            return staged
        photo_moves: list = []
        refused = _merge_in_temp(staged, photo_moves)
        if refused is not None:
            return refused
        return _commit(entity_type, storage, staged, photo_moves, journal)


def _stage(prefix, people, primary_index, edir, storage):
    """The group downloaded into ``edir`` with the name index next to it (``_Staged``), or the
    response to return (nothing merged)."""
    available = _download_members(prefix, people, edir, storage)
    if isinstance(available, dict):
        return available
    primary = _downloaded_primary(people, primary_index, available)
    if isinstance(primary, dict):
        return primary
    _stage_index(prefix, edir, storage)
    baseline = {f.name: json.loads(f.read_text("utf-8")) for f in edir.glob("*.json")}
    return _Staged(edir, available, primary, baseline)


def _stage_index(prefix, edir, storage):
    """Download the entity's name ``index.json`` next to the records ({} when it does not exist
    yet). Any other read error refuses the merge: an index staged as {} would be uploaded over the
    real one and orphan every name in it."""
    try:
        index_data = storage.read_json(f"{prefix}/index.json")
    except Exception as e:  # noqa: BLE001
        if not ui_common.is_not_found(e):
            observe_error(
                "dedup_ui",
                "index_unreadable",
                note=(
                    f"{prefix}/index.json could not be read, so the merge was refused and "
                    "nothing changed (writing an empty index would orphan every name in it): "
                    "check this Lambda's S3 read access to the index and that it is valid JSON, "
                    "then retry"
                ),
                error_type=type(e).__name__,
            )
            raise UiError(
                500, "the name index could not be read; nothing was merged"
            ) from None
        index_data = {}
    (edir / "index.json").write_text(
        json.dumps(index_data, ensure_ascii=False), encoding="utf-8"
    )


def _merge_in_temp(staged, photo_moves):
    """Run the merge on the temp copies: None when at least one secondary merged (``staged.retired``
    lists them), else the response (nothing is uploaded, so S3 is unchanged). The photo-record
    moves are collected in ``photo_moves`` (never applied here) and queued after the commit
    (D27)."""
    try:
        dedup_merge.merge_group_deferred(
            staged.edir,
            staged.available,
            staged.primary,
            photo_moves,
            pointer_sink=staged.pointers,
        )
    except Exception as e:  # noqa: BLE001 - the detail goes to the log, not the caller
        logger.error("Merge failed", exc_info=True)
        observe_error(
            "dedup_ui",
            "merge_failed",
            note=(
                "the merge raised before anything was written, so nothing was merged: open this "
                "Lambda's CloudWatch log for the traceback and fix the record it names"
            ),
            error_type=type(e).__name__,
        )
        return _json_response(
            500, {"error": "merge failed; nothing was merged (see the Lambda log)"}
        )
    staged.retired = [
        p
        for i, p in enumerate(staged.available)
        if i != staged.primary and not (staged.edir / p["filename"]).exists()
    ]
    if staged.retired:
        return None
    kept = [
        p["filename"][:120]
        for i, p in enumerate(staged.available)
        if i != staged.primary
    ]
    return _json_response(
        422,
        {
            "error": "no record of this group could be merged (unusable, or its merge pointer "
            "not stored: see the schema.not_usable / dedup.merge_load_error / id_aliases log "
            "lines); nothing was merged: " + ", ".join(kept[:5])
        },
    )


def _commit(entity_type, storage, staged, photo_moves, journal):
    """Steps 1-4 of ``_merge_files``: upload, repoint, journal, pointers + delete. Returns None or
    the response. The merge pointers are stored only now (after the survivor, the refs and the
    backups are written, just before the deletes): a merge that fails earlier leaves no pointer
    behind, so a retry that picks the other member as the survivor is not refused as a cycle.
    """
    prefix = ENTITY_PREFIXES[entity_type]
    pk = ENTITY_PK_AND_REFKEY[entity_type][0]
    pairs = _id_pairs(staged, pk)
    if (
        journal is not None
    ):  # BEFORE the first write: the index "before" values survive a crash
        journal.add(**_journal_fields(entity_type, staged, pairs))
    uploaded = _upload_changed(storage, prefix, staged)
    if uploaded is None:
        discard_moves()
        return _json_response(
            422,
            {
                "error": "a merged record was refused by the schema check (see the BLOCKED "
                "line in the Lambda log); nothing was deleted - fix that record, then retry",
                "reason": last_refusal_reason(),
            },
        )
    refused = _repoint_refs(entity_type, storage, staged, journal, pairs)
    if refused is None and not _upload_backups(storage, staged.edir):
        refused = _json_response(
            502,
            {
                "error": "the merge backups could not be stored; the merged-away records "
                "were kept - retry the merge (see the Lambda log)"
            },
        )
    if refused is not None:
        discard_moves()
        return refused
    deleted, queued = _retire(storage, prefix, pk, staged, photo_moves, journal)
    _append_to_manifest(uploaded)
    partial = _partial_response(
        len(staged.available) - 1, len(staged.retired), len(deleted)
    )
    if journal is not None:
        complete = partial is None and len(deleted) == len(staged.retired)
        _journal_done(journal, storage, prefix, staged, deleted, pk, queued, complete)
    return partial


def _repoint_refs(entity_type, storage, staged, journal, pairs):
    """Journal what the merge did so far, repoint every event ref of the merged-away ids in ONE
    pass and journal the refs moved (whether or not the pass failed: an undo reverses what was
    done). None, or the 502 when the pass could not read or save every file (nothing is deleted).
    """
    ref_key = ENTITY_PK_AND_REFKEY[entity_type][1]
    outcome = _rebase_event_refs(storage, _ref_maps(ref_key, pairs))
    if journal is not None and outcome.moved:
        _journal_refs(journal, outcome)
    if outcome.failed:
        return _rebase_incomplete(outcome, len(staged.retired))
    return None


def _retire(storage, prefix, pk, staged, photo_moves, journal):
    """Store the merge pointers, delete the merged-away files whose pointer is stored, retract the
    pointer of one that could not be deleted and queue the photo moves of the deleted ones.
    (the files deleted, the queued moves)."""
    stored = _store_pointers(staged, pk)
    deleted = _delete_retired(storage, prefix, _deletable(staged, pk, stored))
    _retract_pointers(staged, pk, stored, deleted)
    if journal is not None:
        journal.deleted = bool(
            deleted
        )  # the books' manifests follow what is really gone
    deleted_ids = {_retired_id(staged, pk, r) for r in deleted}
    queued: list = []
    queue_moves([m for m in photo_moves if m[1] in deleted_ids], queued_out=queued)
    return deleted, queued


def _id_pairs(staged, pk):
    """(merged-away id, survivor id) of every retired member."""
    survivor = staged.baseline[staged.available[staged.primary]["filename"]].get(pk, "")
    return [
        (staged.baseline[r["filename"]].get(pk, ""), survivor) for r in staged.retired
    ]


def _journal_refs(journal, outcome):
    """Fold one repoint pass into the journal: its refs (tagged with the pass number: the undo
    reverses the passes last to first). Said when it cannot be stored: refs were repointed that
    no undo can then put back."""
    passes = int(journal.data.get("passes", 0)) + 1
    try:
        journal.add(refs=[{**m, "pass": passes} for m in outcome.moved], passes=passes)
    except Exception as e:  # noqa: BLE001 - said, then it stops the merge
        observe_error(
            "dedup_ui",
            "journal_refs_failed",
            note=(
                "event refs were repointed but the journal could not record them, so an undo "
                "will NOT put them back: check this Lambda's s3:PutObject on dedup/*, then "
                "retry the merge (the retry records the passes it makes)"
            ),
            refs=len(outcome.moved),
            error_type=type(e).__name__,
        )
        raise


def _journal_done(journal, storage, prefix, staged, deleted, pk, queued, complete):
    """Store the final journal: the files really deleted, the photo moves queued, each member's
    state right after the merge (the undo's "changed since" check) and ``complete`` (only when
    every staged secondary was merged and deleted: an unfinished journal is resumed by a retry). The save is
    tried twice; a second failure is said and raised (the files are deleted already)."""
    try:
        journal.add(
            retired=[
                {
                    "file": r["filename"],
                    "id": staged.baseline[r["filename"]].get(pk, ""),
                }
                for r in deleted
            ],
            queued_moves=queued,
            expected=_expected_states(storage, prefix, staged, deleted),
            complete=bool(complete),
        )
    except Exception as e:  # noqa: BLE001 - said, then re-raised
        observe_error(
            "dedup_ui",
            "journal_done_failed",
            note=(
                "the merge is done (the merged-away files are deleted) but its journal could "
                "not be marked complete: the merge stands and can still be undone, but the undo "
                "will not check for later edits; check this Lambda's s3:PutObject on dedup/*"
            ),
            deleted=len(deleted),
            error_type=type(e).__name__,
        )
        raise


def _upload_backups(storage, edir):
    """Store the merge's undo material (``merge.py``: the loser as it was, the winner before the
    merge, the merge record) under the S3 keys the ECS dedup uses, ``dedup/backups/<entity>/``:
    the temp directory it was written to is deleted with the request. False (said) when one could
    not be stored: the caller then deletes no merged-away record."""
    root = edir.parent.parent / "dedup" / "backups" / edir.name
    files = sorted(f for f in root.glob("*") if f.is_file()) if root.is_dir() else []
    for f in files:
        key = f"dedup/backups/{edir.name}/{f.name}"
        body = f.read_bytes()
        if staged_key(key, body) != key:
            observe_error(
                "dedup_ui",
                "backup_would_be_staged",
                note=(
                    "a merge backup is not plain JSON text (the AV staging would hold it under "
                    "unscanned/, not at its key), so no merged-away record was deleted: open the "
                    "record named here, repair its bytes, then retry the merge"
                ),
                file=key[:160],
            )
            return False
        try:
            storage.write_bytes(key, body)
        except Exception as e:  # noqa: BLE001 - said; the caller keeps the records
            observe_error(
                "dedup_ui",
                "backup_upload_failed",
                note=(
                    "a merge backup could not be stored under dedup/backups/, so no merged-away "
                    "record was deleted (the survivor and the event refs are already updated; "
                    "the merge pointers redirect the old ids): check this Lambda's s3:PutObject "
                    "on dedup/backups/, then retry the merge (it is idempotent)"
                ),
                file=key[:160],
                error_type=type(e).__name__,
            )
            return False
    return True


def _ref_maps(ref_key, pairs):
    """``{ref_key: {old id: survivor id}}`` from the (old, survivor) id pairs; empty when the
    entity type has no sub-event ref array or no pair has two different ids."""
    id_map = {o: n for o, n in pairs if o and n and o != n}
    return {ref_key: id_map} if ref_key and id_map else {}


def _upload_changed(storage, prefix, staged):
    """Write every file the merge changed (the survivor first, the name index last) with the
    schema check. The keys written, or None (said) when one was refused: the rest is NOT written
    and the caller deletes nothing."""
    keys = []
    changed = sorted(
        (
            f
            for f in staged.edir.glob("*.json")
            if json.loads(f.read_text("utf-8")) != staged.baseline.get(f.name)
        ),
        key=lambda f: (f.name == "index.json", f.name),
    )
    for f in changed:
        key = f"{prefix}/{f.name}"
        data = json.loads(f.read_text("utf-8"))
        if f.name == "index.json":
            data = _index_now_with(storage, key, staged.baseline.get(f.name, {}), data)
        if not ui_common.write_json_checked(storage, key, data):
            observe_error(
                "dedup_ui",
                "merge_write_refused",
                note=(
                    "the write-time schema check refused a merged record, so nothing was "
                    "deleted and the group stays in the report: the BLOCKED line in this log "
                    "names the field; fix that record, then retry the merge"
                ),
                file=f.name[:120],
                reason=last_refusal_reason(),
            )
            return None
        keys.append(key)
    return keys


def _index_now_with(storage, key, before, after):
    """The STORED name index (read again now) with only this merge's entry changes applied:
    an entry another writer added or changed since the merge staged its copy is kept (the staged
    copy is never uploaded over it). A read error other than not-found raises (nothing is
    deleted yet: the merge is retried)."""
    try:
        current = storage.read_json(key)
    except Exception as e:  # noqa: BLE001 - not-found is an empty index; else re-raised
        if not ui_common.is_not_found(e):
            raise
        current = {}
    for name, (_was, now) in _index_changes(before, after).items():
        if now is None:
            current.pop(name, None)
        else:
            current[name] = now
    return current


def _rebase_incomplete(outcome, losers):
    """502 for a repoint pass that could not read or save every file: nothing was deleted."""
    observe_error(
        "dedup_ui",
        "rebase_incomplete",
        files=outcome.failed,
        losers=losers,
        note=(
            "event refs to the merged-away records could not all be repointed (the rebase.* "
            "lines above name the file or the listing), so NO merged-away record was deleted: "
            "the survivor already holds their data and the merge pointers redirect their ids; "
            "repair the named files or S3 access, then retry the merge (it is idempotent)"
        ),
    )
    return _json_response(
        502,
        {
            "error": "event references could not all be repointed; the merged-away records "
            "were kept - retry the merge (see the Lambda log)"
        },
    )


def _journal_fields(entity_type, staged, pairs):
    """The undo record before the repoint and the deletes: survivor, retired files, merge
    pointers (listed before they are stored: the undo's removal is idempotent) and the name
    index change. The repointed refs follow once the pass has run (``_journal_refs``).
    """
    from src.schemas import is_ulid

    pk = ENTITY_PK_AND_REFKEY[entity_type][0]
    survivor = staged.available[staged.primary]["filename"]
    index_after = json.loads((staged.edir / "index.json").read_text("utf-8"))
    return {
        "survivor": {"file": survivor, "id": staged.baseline[survivor].get(pk, "")},
        "retired": [
            {"file": r["filename"], "id": staged.baseline[r["filename"]].get(pk, "")}
            for r in staged.retired
        ],
        "pointers": [
            {"old": o, "new": n}
            for o, n in pairs
            if o != n and is_ulid(o) and is_ulid(n)
        ],
        "index": _index_changes(staged.baseline.get("index.json", {}), index_after),
    }


def _index_changes(before, after):
    """``{name key: [value before, value after]}`` for every index entry the merge changed."""
    return {
        k: [before.get(k), after.get(k)]
        for k in set(before) | set(after)
        if before.get(k) != after.get(k)
    }


def _retired_id(staged, pk, r):
    return staged.baseline[r["filename"]].get(pk, "")


def _store_pointers(staged, pk):
    """Store the merge pointers of the retired members (``id_aliases``; each is said when it
    cannot be stored). The old ids whose pointer is stored: a member whose pointer is not stored
    is kept (``_deletable``), so every id still resolves."""
    from src.utils import id_aliases

    retired = {_retired_id(staged, pk, r) for r in staged.retired}
    return {
        old
        for entity, old, new, source in staged.pointers
        if old in retired and id_aliases.record(entity, old, new, source)
    }


def _deletable(staged, pk, stored):
    """The retired members that may be deleted: those with no pointer to store (no reference can
    hold their id) or whose pointer is stored."""
    needing = {old for _, old, _, _ in staged.pointers}
    return [
        r
        for r in staged.retired
        if _retired_id(staged, pk, r) not in needing
        or _retired_id(staged, pk, r) in stored
    ]


def _retract_pointers(staged, pk, stored, deleted):
    """Remove the pointer of a member that is NOT deleted (its delete failed): its file still
    exists, so its id must lead to itself, and a retry may pick either member as the survivor.
    """
    from src.utils import id_aliases

    gone = {_retired_id(staged, pk, r) for r in deleted}
    for entity, old, new, _ in staged.pointers:
        if old in stored and old not in gone:
            id_aliases.remove(entity, old, new)


def _delete_retired(storage, prefix, retired):
    """Delete the merged-away files from S3 (their data, refs and pointers are in place): the
    members deleted. One that could not be is kept and said (the merge is then partial).
    """
    deleted = []
    for r in retired:
        try:
            storage.delete(f"{prefix}/{r['filename']}")
        except Exception as e:  # noqa: BLE001 - kept; the merge is reported partial
            _retire_failed(r, e)
            continue
        deleted.append(r)
    return deleted


def _expected_states(storage, prefix, staged, deleted):
    """Each member's state right after the merge, for the undo's "changed since" check: None for a
    deleted file, else its stamp (``_stamp``)."""
    gone = {r["filename"] for r in deleted}
    out = {}
    for p in staged.available:
        name = p["filename"]
        out[name] = None if name in gone else _stored_stamp(storage, f"{prefix}/{name}")
    return out


# fields a write stamps without any change of the record's content (``file_lock``): never part of
# a record's state
_VOLATILE_FIELDS = frozenset({"_last_updated", "_schema_version"})


def _stamp(record):
    """A record's state: a hash of its content without the fields every write re-stamps
    (``_VOLATILE_FIELDS``), so a rewrite that only moves ``_last_updated`` is no change and a
    changed value is one even when ``_last_updated`` was not touched."""
    body = (
        {k: v for k, v in record.items() if k not in _VOLATILE_FIELDS}
        if isinstance(record, dict)
        else record
    )
    raw = json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _stored_stamp(storage, key):
    """``_stamp`` of the stored record; None when it is not stored; "unreadable" on any other
    error (never equal to a recorded state, so an undo is then refused)."""
    try:
        return _stamp(storage.read_json(key))
    except Exception as e:  # noqa: BLE001
        return None if ui_common.is_not_found(e) else "unreadable"


def _retire_failed(p, e):
    """Say a merged record could not be deleted; the group stays reported."""
    observe_error(
        "dedup_ui",
        "retire_failed",
        note=(
            "the merged record's data is in the survivor but its file could not be deleted, so "
            "the group stays in the report: check this Lambda's s3:DeleteObject on the entity "
            "directory, then retry the merge"
        ),
        file=str(p.get("filename", ""))[:120],
        error_type=type(e).__name__,
    )


def _download_members(prefix, people, dest, storage):
    """Download the members to ``dest``: the entries downloaded (carrying the checked name),
    leaving out those already merged away (no longer stored), or a 422 response (nothing merged)
    when a member has no usable file name or a stored one cannot be read - so every stored member
    is either merged or the whole merge is refused."""
    entity = prefix.rsplit("/", 1)[-1]
    available = []
    for p in people:
        name = dedup_merge.member_file_name(p)
        if not name:
            return _refuse_unnamed(entity)
        key = f"{prefix}/{name}"
        if not storage.exists(key):
            observe(
                "dedup_ui",
                "member_gone",
                status="ok",
                file=name[:120],
                note="already merged away, left out",
            )
            continue
        data = _read_for_merge(storage, entity, key, name)
        if isinstance(data, dict) and "statusCode" in data:
            return data
        (dest / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        available.append({**p, "filename": name})
    return available


def _partial_response(secondaries, absorbed, retired):
    """None when every secondary was absorbed AND retired; else a 202 'partial' (the group stays
    in the report and the page keeps the action queued, so a retry finishes it)."""
    if retired >= secondaries:
        return None
    if absorbed < secondaries:
        why = (
            f"{secondaries - absorbed} of {secondaries} records could not be merged (see the "
            "schema.not_usable / dedup.merge_load_error log lines); the rest were merged"
        )
    else:
        why = (
            f"{secondaries - retired} of {secondaries} merged records could not be retired "
            "(see the dedup_ui.retire_failed / id_aliases log lines); retry the merge"
        )
    return _json_response(202, {"result": "partial", "error": why})


def _checked_members(people, primary_index, entity):
    """The members as copies carrying their checked (stripped) file name, or a 422 response
    (nothing read, written or deleted) when one has no plain name or two members name one file
    (``merge._members_distinct``: a secondary equal to the primary would be merged into itself and
    then deleted)."""
    from src.dedup.merge import _members_distinct, member_file_name

    safe = [{**p, "filename": member_file_name(p)} for p in people]
    if not all(p["filename"] for p in safe):
        return _refuse_unnamed(entity)
    if 0 <= primary_index < len(safe) and not _members_distinct(
        safe, primary_index, entity
    ):
        return _json_response(
            422,
            {
                "error": "the group names one file twice (a secondary equal to the primary or "
                "to another secondary); nothing was merged - re-run duplicate detection"
            },
        )
    return safe


def _refuse_unnamed(entity):
    """422 for a group member with no usable file name (said in the log; nothing merged)."""
    observe(
        "dedup_ui",
        "member_unnamed",
        status="warn",
        entity=entity,
        note=(
            "a duplicate-report member has no usable file name, so nothing was "
            "merged: re-run duplicate detection"
        ),
    )
    return _json_response(
        422, {"error": "a group member has no usable file name; nothing was merged"}
    )


def _read_for_merge(storage, entity, key, name):
    """The stored record, or a 422 response when it cannot be read (said in the log)."""
    try:
        return storage.read_json(key)
    except Exception as e:  # noqa: BLE001 - unreadable: the merge is not started
        observe(
            "dedup_ui",
            "merge_unreadable",
            status="warn",
            entity=entity,
            file=name[:120],
            error=type(e).__name__,
        )
        return _json_response(
            422, {"error": f"{name[:120]} could not be read; nothing was merged"}
        )


def _record_name(data):
    """A record's display name (the first of the name fields it carries), as a string."""
    for name_field in ("name", "current_name", "group_name", "common_name"):
        value = data.get(name_field)
        if isinstance(value, str) and value:
            return value
    return ""


def _rename_to_match_content(event, storage):
    """Rename an entity file to match the name field in its JSON content."""
    body = ui_common.parse_json_body(event)
    entity_type = ui_common.closed_choice(
        body.get("entity_type", "people"), ENTITY_TYPES, "entity type"
    )
    filename = ui_common.safe_name(body.get("filename"))
    prefix = ENTITY_PREFIXES[entity_type]

    try:
        data = storage.read_json(f"{prefix}/{filename}")
    except Exception as e:  # noqa: BLE001
        if ui_common.is_not_found(e):
            return _json_response(404, {"error": "file not found"})
        raise
    name = _record_name(data)
    if not name:
        return _json_response(400, {"error": "no name field in file"})
    # the new key comes from LLM-derived text: it must be a plain file name ('/' would write under
    # a sub-prefix)
    new_filename = ui_common.safe_name(
        _content_filename(entity_type, name, data), "name as a file name"
    )
    if new_filename == filename:
        # Filename matches content — but fix any stale index entries
        return _rename_fix_stale_index(storage, entity_type, prefix, filename, name)
    resume = False
    if storage.exists(f"{prefix}/{new_filename}"):
        if not _is_unfinished_rename(storage, entity_type, prefix, new_filename, data):
            return _json_response(
                409,
                {"error": "a record with that name already exists; merge them instead"},
            )
        resume = True
    return _rename_apply(
        storage, entity_type, prefix, filename, new_filename, name, data, resume
    )


def _is_unfinished_rename(storage, entity_type, prefix, new_filename, data):
    """True when the file already at the new name is this record's own copy (the same primary
    key: an earlier Fix name copied it and then failed before it updated the index), so a retry
    finishes that rename. Another record at that name is a conflict. An unreadable target is not
    guessed at (a conflict; the reviewer retries)."""
    pk = ENTITY_PK_AND_REFKEY[entity_type][0]
    mine = data.get(pk)
    try:
        theirs = storage.read_json(f"{prefix}/{new_filename}").get(pk)
    except Exception:  # noqa: BLE001 - not guessed at: reported as a conflict
        return False
    return isinstance(mine, str) and bool(mine) and mine == theirs


def _content_filename(entity_type, name, data):
    """The file name a record of this name gets: the entity's own convention (the name with its
    special characters dropped, then the random part of the record's id, as extraction names it),
    or the plain lower-case name when the record has no id."""
    from src.extraction.people import _name_to_filename

    record_id = data.get(ENTITY_PK_AND_REFKEY[entity_type][0])
    if isinstance(record_id, str) and record_id:
        return _name_to_filename(name, record_id)
    return name.lower() + ".json"


def _rename_fix_stale_index(storage, entity_type, prefix, filename, name):
    """Content already matches the filename: remove any stale index aliases pointing at this
    file, re-add the canonical entry, and drop the record from the report. Returns the response.
    """
    from src.utils.index_keys import index_key

    canonical = index_key(prefix.rsplit("/", 1)[-1], name)
    try:
        index = storage.read_json(f"{prefix}/index.json")
        stale = [k for k, v in index.items() if v == filename and k != canonical]
        if stale and _write_fixed_index(
            storage, prefix, index, stale, canonical, filename
        ):
            _remove_entry_from_report(entity_type, filename, storage)
            return _json_response(
                200,
                {
                    "result": "fixed_index",
                    "old": filename,
                    "new": filename,
                    "removed_aliases": stale,
                },
            )
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "dedup_ui",
            "index_fix_failed",
            key=("index_fix", entity_type),
            note=(
                "the stale index entries were not fixed: check S3 access to the entity "
                "index.json and retry Fix name"
            ),
            entity=entity_type,
            error_type=type(e).__name__,
        )
    return _json_response(200, {"result": "unchanged", "filename": filename})


def _write_fixed_index(storage, prefix, index, stale, canonical, filename):
    """Save ``index`` without its ``stale`` keys and with the canonical entry (checked write)."""
    for k in stale:
        del index[k]
    index[canonical] = filename
    return ui_common.write_json_checked(storage, f"{prefix}/index.json", index)


def _rename_apply(
    storage, entity_type, prefix, filename, new_filename, name, data, resume=False
):
    """Copy the record to the new key (schema-checked: a refusal stops here, the old file stays),
    delete the old, move the book manifests, update the name index and the report. Returns the
    response. ``resume``: the copy was made by an earlier try that failed at the index update; when
    its content equals the old file's the rest is finished, else it is rewritten from the old
    file's content first (the old file is never deleted unless its content is in the new one).
    """
    entity = prefix.rsplit("/", 1)[-1]
    # no copy yet, or one older than the old file (its stamp differs): (re)write it from ``data``
    write = not resume or _stamp(data) != _stored_stamp(
        storage, f"{prefix}/{new_filename}"
    )
    if write and not ui_common.write_json_checked(
        storage, f"{prefix}/{new_filename}", data
    ):
        observe_error(
            "dedup_ui",
            "rename_write_refused",
            note=(
                "the write-time schema check refused the record under its new name, so the old "
                "file was kept: the BLOCKED line in this log names the field; fix that record, "
                "then retry Fix name"
            ),
            entity=entity_type,
            file=filename[:120],
            reason=last_refusal_reason(),
        )
        return _json_response(
            409 if resume else 422,
            {
                "error": "the record is not valid under its new name; nothing was renamed",
                "reason": last_refusal_reason(),
            },
        )
    if not _index_renamed(storage, entity_type, prefix, filename, new_filename, name):
        # the index still names the old file: keep it, so every name keeps resolving
        return _json_response(
            500,
            {
                "error": "the name index could not be updated; the record was copied but the "
                "old file was kept (see the Lambda log); retry Fix name"
            },
        )
    storage.delete(f"{prefix}/{filename}")
    from src.utils.book_manifest import note_move

    note_move(entity, filename, new_filename)
    flush_moves(BookManifest(dynamo_table=get_dynamo_table(cache_table_name())))
    _append_to_manifest([f"{prefix}/{new_filename}"])
    _update_filename_in_report(entity_type, filename, new_filename, storage)
    logger.info("Renamed %s -> %s", filename, new_filename)
    return _json_response(
        200, {"result": "renamed", "old": filename, "new": new_filename}
    )


def _index_renamed(storage, entity_type, prefix, filename, new_filename, name):
    """Point the entity's name index at the new file (under the key its extractor uses,
    ``index_keys.index_key``), dropping the entries for the old one. False (said) when the index
    could not be read or saved."""
    from src.utils.index_keys import index_key

    key = f"{prefix}/index.json"
    try:
        try:
            index = storage.read_json(key)
        except Exception as e:  # noqa: BLE001
            if not ui_common.is_not_found(e):
                raise
            index = {}
        for k, v in list(index.items()):
            if v == filename:
                del index[k]
        index[index_key(prefix.rsplit("/", 1)[-1], name)] = new_filename
        return ui_common.write_json_checked(storage, key, index)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "dedup_ui",
            "index_update_failed",
            note=(
                "the record was copied to its new name but index.json could not be updated, so "
                "the old file was kept: check S3 access to the entity index.json and retry "
                "Fix name"
            ),
            entity=entity_type,
            old=filename,
            new=new_filename,
            error_type=type(e).__name__,
        )
        return False


def _update_filename_in_report(entity_type, old_filename, new_filename, storage):
    """Update filename references in the duplicate report."""
    report_path = _report_path(entity_type)
    try:
        report = storage.read_json(report_path)
        for group in report.get("duplicates", report.get("related", [])):
            for person in group.get("people", group.get("groups", [])):
                if person.get("filename") == old_filename:
                    person["filename"] = new_filename
        storage.write_json(report_path, report)
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "dedup_ui",
            "report_update_failed",
            key=("report_rename", entity_type),
            note=(
                "the duplicate report still names the old file: re-run duplicate detection or "
                "check S3 write access to the report"
            ),
            entity=entity_type,
            error_type=type(e).__name__,
        )


def _downloaded_primary(people, primary_index, available):
    """The chosen primary's index among the downloaded entries, or the response to return: 422 when
    it was already merged away (no other record is silently made the primary), 200 'skipped' when
    fewer than two are left."""
    from src.dedup.merge import member_file_name

    primary = (
        member_file_name(people[primary_index]) if primary_index < len(people) else ""
    )  # ``available`` holds copies carrying the checked name, so match by that name
    found = next(
        (i for i, p in enumerate(available) if primary and p["filename"] == primary),
        None,
    )
    if found is None:
        return _json_response(
            422, {"error": "the chosen primary was already merged away; pick another"}
        )
    if len(available) < 2:
        return _json_response(
            200, {"result": "skipped", "reason": "already merged or missing files"}
        )
    return found


def _do_exclude(entity_type, group_index, storage):
    """Add group to exclusion list (DynamoDB in AWS, local JSON otherwise)."""
    report_path = _report_path(entity_type)
    report = storage.read_json(report_path)
    groups = report.get("duplicates", report.get("related", []))

    if group_index >= len(groups):
        return _json_response(400, {"error": "invalid group_index"})

    group = groups[group_index]
    people = group.get("people", group.get("groups", []))

    from src.dedup.exclusions import ExclusionStore

    table = get_dynamo_table(cache_table_name())
    store = ExclusionStore(entity_type, dynamo_table=table)
    filenames = [p.get("filename", p.get("name", "")) for p in people]
    store.add_group(filenames)

    # Also store name-based exclusions (survives file recreation)
    names = [p.get("name", "") for p in people if p.get("name")]
    if names:
        store.add_group_by_name(names)

    _remove_group_from_report(entity_type, group_index, storage, people)
    return _json_response(200, {"result": "excluded"})


def _search_entities(storage, entity_type, query):
    """Search entity records by partial name match (the file name without its id tail and
    extension). Returns the top 10 matches."""
    from src.utils.entity_index import strip_id_tail

    prefix = ENTITY_PREFIXES[entity_type]
    query_lower = query.lower()
    matches = []
    try:
        for filepath in storage.list_files(prefix, "*.json"):
            filename = filepath.split("/")[-1]
            if not is_record_file(Path(filename)):
                continue  # the index, reports and curated lists are not records
            name = strip_id_tail(filename[: -len(".json")]).replace("_", " ")
            if query_lower in name.lower():
                matches.append({"name": name, "filename": filename})
                if len(matches) >= 10:
                    break
    except Exception as e:  # noqa: BLE001
        return ui_common.error_response("dedup_ui", e, where="search")
    return _json_response(200, {"matches": matches, "query": query})


def _assign_to_person(event, storage):
    """ "Assign to...": merge one reported record (the source) into an existing record of the same
    entity type (the target) - a 1-into-1 merge through the same machinery as a group merge (undo
    snapshot, field union, aliases, name index, merge pointer, event refs, book manifests, checked
    writes). The source must be listed in the entity's duplicate report (the control is on a
    reported member), the target must exist."""
    body = ui_common.parse_json_body(event)
    entity_type = ui_common.closed_choice(
        body.get("entity_type", "people"), ENTITY_TYPES, "entity type"
    )
    source_file = ui_common.safe_name(body.get("source_file"), "source_file")
    target_file = ui_common.safe_name(body.get("target_file"), "target_file")
    if source_file == target_file:
        return _json_response(
            400, {"error": "source_file and target_file must be different records"}
        )
    prefix = ENTITY_PREFIXES[entity_type]
    refused = _assign_refusal(storage, entity_type, prefix, source_file, target_file)
    if refused is not None:
        return refused
    snapshot_id, result = _merge_with_snapshot(
        entity_type, [{"filename": target_file}, {"filename": source_file}], 0, storage
    )
    if result is not None:
        return result
    _remove_entry_from_report(entity_type, source_file, storage)
    logger.info("Assigned %s -> %s", source_file, target_file)
    return _json_response(
        200,
        {
            "result": "assigned",
            "source": source_file,
            "target": target_file,
            "snapshot_id": snapshot_id,
        },
    )


def _assign_refusal(storage, entity_type, prefix, source_file, target_file):
    """The response refusing an assignment (nothing changed), or None: the source must be listed in
    the entity's report, and both records must exist."""
    if not any(
        p.get("filename") == source_file
        for g in _report_groups(storage, entity_type)
        for p in _members(g)
    ):
        return _json_response(
            409,
            {
                "error": "the source is not in this entity's duplicate report (already handled?)"
            },
        )
    if not (
        storage.exists(f"{prefix}/{source_file}")
        and storage.exists(f"{prefix}/{target_file}")
    ):
        return _json_response(404, {"error": "source or target not found"})
    return None


def _reclassify(event, storage):
    """Move an entity file from one category to another, transforming the schema. Never
    overwrites a record already in the target category."""
    body = ui_common.parse_json_body(event)
    source_type = ui_common.closed_choice(
        body.get("entity_type"), ENTITY_TYPES, "entity type"
    )
    target_type = ui_common.closed_choice(
        body.get("target_type"), ENTITY_TYPES, "target type"
    )
    filename = ui_common.safe_name(body.get("filename"))
    if source_type == target_type:
        return _json_response(400, {"error": "invalid reclassify request"})
    source_prefix = ENTITY_PREFIXES[source_type]
    target_key = f"{ENTITY_PREFIXES[target_type]}/{filename}"

    try:
        data = storage.read_json(f"{source_prefix}/{filename}")
    except Exception as e:  # noqa: BLE001
        if not ui_common.is_not_found(e):
            raise
        # File already moved or deleted — clean up the report and return
        _remove_entry_from_report(source_type, filename, storage)
        return _json_response(200, {"result": "skipped", "reason": "file not found"})
    if storage.exists(target_key):
        return _json_response(
            409,
            {
                "error": "a record with that file name already exists in the target category"
            },
        )
    refused = _refuse_if_referenced(storage, data, source_type, filename)
    if refused is not None:
        return refused
    if not ui_common.write_json_checked(
        storage, target_key, _transform_schema(data, source_type, target_type)
    ):
        # the write guard refused the record (it is not valid in the target schema): keep the source
        reason = last_refusal_reason()
        observe_error(
            "dedup_ui",
            "reclassify_not_written",
            note=(
                "the record was not valid in the target category's schema and was NOT moved: "
                "the source is untouched; fix the field the reason names or leave it in place"
            ),
            source_type=source_type,
            target_type=target_type,
            reason=reason,
        )
        return _json_response(
            422,
            {
                "error": "the record is not valid as that category; nothing was moved",
                "reason": reason,
            },
        )
    storage.delete(f"{source_prefix}/{filename}")
    _relist_reclassified(source_type, target_type, filename)
    _append_to_manifest([target_key])
    observe(
        "dedup",
        "reclassified",
        status="ok",
        file=filename,
        from_=source_type,
        to=target_type,
        old_id=data.get(ENTITY_PK_AND_REFKEY[source_type][0], ""),
    )
    # Remove any groups containing this file from the source report
    _remove_entry_from_report(source_type, filename, storage)
    return _json_response(
        200, {"result": "reclassified", "from": source_type, "to": target_type}
    )


def _relist_reclassified(source_type, target_type, filename):
    """m14: list the moved file in the TARGET category's manifest of every book whose SOURCE
    manifest listed it, so a scoped Phase 3 of that book still fetches it. The source listing is
    left (manifests have no remove; Phase 3 skips a listed file that is gone). Never raises.
    """
    src_dir = ENTITY_PREFIXES[source_type].rsplit("/", 1)[-1]
    dst_dir = ENTITY_PREFIXES[target_type].rsplit("/", 1)[-1]
    try:
        manifest = BookManifest(dynamo_table=get_dynamo_table(cache_table_name()))
        books = manifest.books_listing(src_dir, [filename]).get(filename, [])
        for book in books:
            manifest.register(book, dst_dir, filename)
    except Exception as e:  # noqa: BLE001 - the move stands; said
        observe_error(
            "dedup_ui",
            "reclassify_manifest_failed",
            note=(
                f"the reclassified record was moved to {dst_dir} but its books' manifests do "
                f"not list it there, so a scoped Phase 3 of those books will miss it: check "
                f"this Lambda's DynamoDB access to the cache table, then register it with "
                f"scripts/repoint_manifest.py"
            ),
            file=filename[:120],
            error_type=type(e).__name__,
        )


def _event_refs(storage, old_id, ref_key):
    """How many event sub-events reference ``old_id`` under ``ref_key``; None when that cannot be
    established (an event file unreadable): the caller must then assume it is referenced.
    """
    count = 0
    try:
        event_files = _list_event_files(storage, strict=True)
    except EventListUnavailable as e:
        observe_error(
            "dedup_ui",
            "reclassify_refs_unlisted",
            note=(
                "output/content could not be listed, so Reclassify was refused (it cannot tell "
                "whether events reference the record): check this Lambda's s3:ListBucket on the "
                "data bucket and retry"
            ),
            error_type=type(e.__cause__).__name__,
        )
        return None
    for rel in event_files:
        try:
            d = storage.read_json(rel)
        except Exception as e:  # noqa: BLE001
            observe_error(
                "dedup_ui",
                "reclassify_refs_unreadable",
                note=(
                    "an event file could not be read, so Reclassify was refused (it cannot tell "
                    "whether events reference the record): check the file in output/content "
                    "and retry"
                ),
                file=rel,
                error_type=type(e).__name__,
            )
            return None
        count += _refs_in_event(d, old_id, ref_key)
    return count


def _refs_in_event(d, old_id, ref_key) -> int:
    """How many of one event file's sub-events reference ``old_id`` under ``ref_key``."""
    probe = d.get("Event", d) if isinstance(d, dict) else None
    subs = probe.get("Sub-events", []) if isinstance(probe, dict) else []
    count = 0
    for se in subs if isinstance(subs, list) else []:
        refs = se.get(ref_key, []) if isinstance(se, dict) else []
        count += sum(1 for v in refs if v == old_id) if isinstance(refs, list) else 0
    return count


def _refuse_if_referenced(storage, data, source_type, filename):
    """A 409 response when the record's ID is still referenced by events (or that cannot be
    checked), else None.

    Reclassify mints the target category's NEW ID. The merge path's mechanisms cannot carry that:
    an id-alias pointer (``src/utils/id_aliases``) maps an id to a survivor of the SAME entity
    (``resolve(entity, id)``), and the event-ref rebase swaps an id inside ONE ref array, while a
    person -> unit move would have to MOVE the ref between the ``people`` and ``peoplegroups``
    arrays. So a referenced record is refused (nothing changes: merge or fix the events instead);
    an unreferenced one is moved and its old id is logged (an extra "former id" field would be
    refused by the categories' ``additionalProperties: false`` schemas).
    """
    pk, ref_key = ENTITY_PK_AND_REFKEY[source_type]
    old_id = data.get(pk)
    if not ref_key or not isinstance(old_id, str) or not old_id:
        return None  # equipment has no event ref array; a record with no id has no references
    refs = _event_refs(storage, old_id, ref_key)
    if refs == 0:
        return None
    observe(
        "dedup",
        "reclassify_refused",
        status="ok",
        file=filename,
        refs=refs,
    )
    return _json_response(
        409,
        {
            "error": "events still reference this record's id, so it cannot change category "
            "without leaving them dangling; nothing was moved"
        },
    )


def _transform_schema(data, source_type, target_type):
    """The record as the target category: every field it has is kept (provenance, aliases,
    enrichment), the source category's own ID is dropped, and the target's ID is a NEW ULID (never
    an empty or another type's ID) unless the record already carries one."""
    name = _record_name(data)
    mentions = data.get("event_mentions", [])
    nation = data.get("nationality", data.get("country_of_origin", ""))
    source_pk = ENTITY_PK_AND_REFKEY[source_type][0]
    target_pk = ENTITY_PK_AND_REFKEY[target_type][0]
    out = {k: v for k, v in data.items() if k != source_pk}
    existing = data.get(target_pk)
    out[target_pk] = existing if isinstance(existing, str) and existing else new_ulid()
    out.update({"name": name, "event_mentions": mentions})
    if target_type != "places":
        out.pop(
            "source_language", None
        )  # a place's is its toponym's; people / groups have none
    if target_type == "groups":
        out.update(group_name=name, country_of_origin=nation)
        out.setdefault("group_type", "military_unit")
        out["description"] = data.get(
            "biographical_details", data.get("description", "")
        )
    elif target_type == "people":
        out["nationality"] = data.get("country_of_origin", data.get("nationality", ""))
    elif target_type == "places":
        out.update(current_name=name)
        out.setdefault("geography_type", "other")
    else:  # equipment
        out.update(common_name=name, country_of_origin=nation)
        out.setdefault("category", "other")
    return out


def _re_cluster_and_add(entity_type, people, storage):
    """Re-cluster excluded entries into sub-groups before adding back to report."""
    from difflib import SequenceMatcher

    if len(people) < 2:
        return

    # Simple clustering: group entries with >=0.65 name similarity
    clusters = []
    used = set()
    for i, p1 in enumerate(people):
        if i in used:
            continue
        cluster = [p1]
        used.add(i)
        for j, p2 in enumerate(people[i + 1 :], i + 1):
            if j in used:
                continue
            sim = SequenceMatcher(
                None, _display_name(p1).lower(), _display_name(p2).lower()
            ).ratio()
            if sim >= 0.65:
                cluster.append(p2)
                used.add(j)
        if len(cluster) >= 2:
            clusters.append(cluster)

    for cluster in clusters:
        _add_group_to_report(entity_type, cluster, storage)


def _add_group_to_report(entity_type, people, storage):
    """Add a new group to the duplicate report (for excluded entries that need re-review)."""
    report_path = _report_path(entity_type)
    try:
        report = storage.read_json(report_path)
        groups = report.get("duplicates", report.get("related", []))
        groups.append(
            {
                "confidence": 0.5,
                "reasons": ["split from previous group"],
                "people": people,
            }
        )
        report["duplicate_groups"] = len(groups)
        storage.write_json(report_path, report)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "dedup_ui",
            "report_add_failed",
            note=(
                "excluded entries were not added back to the report for re-review: re-run "
                "duplicate detection"
            ),
            entity=entity_type,
            error_type=type(e).__name__,
        )


def _remove_entry_from_report(entity_type, filename, storage):
    """Remove a reclassified / assigned entry from all groups in the duplicate report (a group
    left with fewer than two members is dropped; each group keeps the key its members are stored
    under)."""
    report_path = _report_path(entity_type)
    try:
        report = storage.read_json(report_path)
        key = "duplicates" if "duplicates" in report else "related"
        updated = []
        for g in report.get(key, []):
            members = _members(g)
            filtered = [p for p in members if p.get("filename") != filename]
            if len(filtered) == len(members):
                updated.append(g)  # entry wasn't in this group
            elif len(filtered) >= 2:
                g["people" if "people" in g else "groups"] = filtered
                updated.append(g)  # still a group to review
            # a group left with one member is no duplicate group: dropped
        report[key] = updated
        report["duplicate_groups"] = len(updated)
        storage.write_json(report_path, report)
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "dedup_ui",
            "report_entry_remove_failed",
            key=("report_entry", entity_type),
            note=(
                "the record moved but the duplicate report still lists it: check S3 write "
                "access to the report"
            ),
            entity=entity_type,
            error_type=type(e).__name__,
        )


def _record_reviewed(entity_type: str, people: list) -> None:
    """Store reviewed_at timestamp for all pairs in a group (suppresses on next run)."""
    import time

    if not os.environ.get("CACHE_TABLE", "") or len(people) < 2:
        return
    try:
        table = get_dynamo_table(cache_table_name())
        now = int(time.time())
        filenames = [p.get("filename", "") for p in people if p.get("filename")]
        with table.batch_writer() as batch:
            for i, f1 in enumerate(filenames):
                for f2 in filenames[i + 1 :]:
                    key = "#".join(sorted([f1, f2]))
                    batch.put_item(
                        Item={
                            "cache_key": f"reviewed#{entity_type}#{key}",
                            "reviewed_at": now,
                            "ttl": now + 90 * 86400,
                        }
                    )
    except Exception as e:  # noqa: BLE001
        observe_error(
            "dedup_ui",
            "reviewed_not_recorded",
            note=(
                "the reviewed state was not stored, so this pair will be offered again on the "
                "next dedup run: check this Lambda's DynamoDB write permission"
            ),
            entity=entity_type,
            error_type=type(e).__name__,
        )


def _remove_group_from_report(entity_type, group_index, storage, group_people=None):
    """Remove a processed group from the duplicate report. The report's members and groups keep
    their stored order (the page names members by file name, never by position)."""
    report_path = _report_path(entity_type)
    try:
        report = storage.read_json(report_path)
        groups = report.get("duplicates", report.get("related", []))
        removed = False
        if group_people:
            names = {p.get("filename", p.get("name", "")) for p in group_people}
            for i, g in enumerate(groups):
                g_names = {p.get("filename", p.get("name", "")) for p in _members(g)}
                if names & g_names:  # any filename overlap
                    groups.pop(i)
                    removed = True
                    break
        if not removed and 0 <= group_index < len(groups):
            groups.pop(group_index)
        report["duplicate_groups"] = len(groups)
        storage.write_json(report_path, report)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "dedup_ui",
            "group_remove_failed",
            note=(
                "the group was processed but is still in the duplicate report and will "
                "reappear: check S3 write access to the report, then dismiss it again"
            ),
            entity=entity_type,
            error_type=type(e).__name__,
        )


def _get_status(storage):
    """Return review status: how many groups remain per entity type. An unreadable report or
    status is an error (``UiError(500)``), never "0 remaining"."""
    try:
        status = storage.read_json(STATUS_KEY)
    except Exception as e:  # noqa: BLE001
        if not ui_common.is_not_found(e):
            return _status_unreadable(e)
        status = {"complete": False}
    totals = {e: {"total": len(_report_groups(storage, e))} for e in ENTITY_TYPES}
    return _json_response(
        200, {"entities": totals, "complete": status.get("complete", False)}
    )


def _mark_complete(storage, config, event=None):
    """Mark dedup review as complete, allowing Phase 3 to proceed. The status is written FIRST
    (the trigger reads it, not the message). If the release message then cannot be published, the
    flag is rolled back and the reviewer gets a 502, so the state is never complete=true with
    nobody released."""
    if event is not None:
        ui_common.parse_json_body(event)  # an action needs a JSON body ({} is enough)
    for entity in ENTITY_TYPES:
        _report_groups(
            storage, entity
        )  # an unreadable report refuses the release (500)
    try:
        status = storage.read_json(STATUS_KEY)
    except Exception as e:  # noqa: BLE001
        if not ui_common.is_not_found(e):
            # an unreadable status must not be overwritten with a fresh one (it would drop the
            # reviewed-groups record): refuse, the reviewer retries
            return _status_unreadable(e)
        status = {"reviewed": {}}  # no status file yet: the first completion
    status["complete"] = True
    storage.write_json(STATUS_KEY, status)

    # Publish to SNS to trigger Phase 3
    topic_arn = os.getenv("DEDUP_COMPLETE_TOPIC_ARN", "")
    if topic_arn:
        try:
            import boto3

            region = get_aws_region(config)
            sns = boto3.client("sns", region_name=region)
            sns.publish(
                TopicArn=topic_arn, Message=json.dumps({"dedup_complete": True})
            )
        except Exception as e:  # noqa: BLE001
            return _complete_publish_failed(storage, status, e)

    return _json_response(200, {"result": "complete", "phase3_unblocked": True})


def _status_unreadable(exc):
    """The review status exists but could not be read: nothing is written (500, observed)."""
    observe_error(
        "dedup_ui",
        "status_unreadable",
        note=(
            f"Mark Review Complete was refused because {STATUS_KEY} could not be read (it was "
            "NOT overwritten): check this Lambda's S3 read access and the file, then retry"
        ),
        error_type=type(exc).__name__,
    )
    return _json_response(
        500, {"error": "review status unreadable (see the Lambda log)"}
    )


def _complete_publish_failed(storage, status, exc):
    """The release message failed: undo the flag (said loudly if even that fails)."""
    rolled_back = True
    try:
        status["complete"] = False
        storage.write_json(STATUS_KEY, status)
    except Exception:  # noqa: BLE001
        rolled_back = False
    observe_error(
        "dedup_ui",
        "complete_publish_failed",
        note=(
            "the dedup-complete message was not published, so no held book was released; "
            + (
                "the complete flag was rolled back: click Mark Review Complete again"
                if rolled_back
                else f"the complete flag is STILL true in {STATUS_KEY}: set it to false, then "
                "click Mark Review Complete again"
            )
        ),
        rolled_back=rolled_back,
        error_type=type(exc).__name__,
    )
    return _json_response(
        502, {"error": "Phase 3 could not be released; try again (see the Lambda log)"}
    )


def _report_path(entity_type):
    """The entity type's duplicate report key ("" for an unknown type)."""
    prefix = ENTITY_PREFIXES.get(entity_type)
    return f"{prefix}/duplicate_report.json" if prefix else ""


def _serve_ui():
    """Return the HTML review interface (CSP, no framing, nosniff, no referrer)."""
    return ui_common.html_response(200, _HTML_UI)


_HTML_UI = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Dedup Review</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:system-ui,sans-serif;background:#f5f7fa;color:#1f2937}
.header{background:linear-gradient(135deg,#667eea,#764ba2);color:#fff;padding:20px;text-align:center}
.container{max-width:900px;margin:20px auto;padding:0 20px}
.status-bar{display:flex;gap:20px;margin:20px 0;flex-wrap:wrap}
.status-card{background:#fff;padding:15px 20px;border-radius:8px;box-shadow:0 1px 3px rgba(0,0,0,.1);flex:1;min-width:150px;text-align:center}
.status-card h3{font-size:14px;color:#6b7280;text-transform:uppercase;letter-spacing:1px}
.status-card .num{font-size:32px;font-weight:700;margin:5px 0}
.group-card{background:#fff;border-radius:8px;box-shadow:0 1px 3px rgba(0,0,0,.1);margin:15px 0;overflow:hidden}
.group-header{padding:15px 20px;border-bottom:1px solid #e5e7eb;display:flex;justify-content:space-between;align-items:center}
.confidence{font-weight:600;color:#059669}
.reasons{font-size:13px;color:#6b7280}
.person-row{padding:10px 20px;border-bottom:1px solid #f3f4f6;display:flex;justify-content:space-between;align-items:center}
.person-row:last-child{border-bottom:none}
.person-name{font-weight:500}
.person-file{font-size:12px;color:#9ca3af}
.actions{padding:15px 20px;background:#f9fafb;display:flex;gap:10px;flex-wrap:wrap}
.btn{padding:8px 16px;border:none;border-radius:6px;cursor:pointer;font-size:14px;font-weight:500}
.btn-merge{background:#059669;color:#fff}
.btn-skip{background:#6b7280;color:#fff}
.btn-exclude{background:#dc2626;color:#fff}
.btn-complete{background:#2563eb;color:#fff;padding:12px 24px;font-size:16px;width:100%;margin-top:20px}
.btn:hover{opacity:.9}
.btn:disabled{opacity:.5;cursor:not-allowed}
.tab-bar{display:flex;gap:0;margin:20px 0 0}
.tab{padding:10px 20px;background:#e5e7eb;cursor:pointer;border:none;font-size:14px}
.tab.active{background:#fff;font-weight:600}
.tab:first-child{border-radius:8px 0 0 0}
.tab:last-child{border-radius:0 8px 0 0}
.done{text-decoration:line-through;opacity:.5}
.radio-primary{margin-right:8px}
.btn-detail{background:none;border:1px solid #d1d5db;border-radius:4px;padding:2px 8px;font-size:11px;cursor:pointer;color:#6b7280;margin-left:4px}
.btn-detail:hover{background:#e5e7eb}
.reclassify-sel{font-size:11px;padding:1px 4px;border:1px solid #d1d5db;border-radius:4px;color:#6b7280;margin-left:8px}
</style>
</head>
<body>
<div class="header"><h1>Dedup Review</h1><p>Review and merge duplicates before Phase 3 enrichment</p></div>
<div class="container">
<div class="status-bar" id="status-bar"></div>
<div class="tab-bar" id="tab-bar"></div>
<div id="groups"></div>
<button class="btn btn-complete" id="complete-btn">Mark Review Complete &amp; Start Phase 3</button>
</div>
<script>
const API = window.location.pathname.replace(/\\/$/, '') + '/api';
const ENTITIES = ['people','places','groups','equipment'];
let data = {}, currentTab = 'people';

// Every value that came from the data (names, file names, reasons) is set with textContent or a
// property, never parsed as HTML, and handlers are closures over indices (no inline handlers).
function el(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === 'on') { for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn); }
    else if (k === 'data') { Object.assign(e.dataset, v); }
    else if (k === 'style') { e.style.cssText = v; }
    else { e[k] = v; }
  }
  for (const kid of kids) e.append(kid);
  return e;
}
function postJSON(path, body) {
  return fetch(API + path, {method:'POST', body:JSON.stringify(body || {}), headers:{'Content-Type':'application/json'}, credentials:'include'});
}
function groupPeople(g) { return (g && (g.people || g.groups)) || []; }

async function load() {
  try {
    const [grResp, stResp] = await Promise.all([
      fetch(API+'/groups', {credentials:'include'}),
      fetch(API+'/status', {credentials:'include'})
    ]);
    if (!grResp.ok || !stResp.ok) {
      if (grResp.status === 403 || stResp.status === 403) {
        window.location.reload();
        return;
      }
      // never show an unreadable report as "No duplicates found"
      console.error('API error:', grResp.status, stResp.status);
      document.getElementById('groups').replaceChildren(el('p', {style:'padding:20px;text-align:center;color:#dc2626', textContent:'The duplicate reports could not be read ('+grResp.status+'/'+stResp.status+'): see the Lambda log. Do not mark the review complete.'}));
      return;
    }
    const [gr, st] = await Promise.all([grResp.json(), stResp.json()]);
    data = gr;
    if (st.complete) document.getElementById('complete-btn').disabled = true;
    renderStatus(st);
    renderTabs();
    renderGroups();
  } catch(e) {
    console.error('Load failed:', e);
    setTimeout(load, 2000);
  }
}

function renderStatus(st) {
  const bar = document.getElementById('status-bar');
  bar.replaceChildren();
  for (const [entity, info] of Object.entries(st.entities||{})) {
    bar.append(el('div', {className:'status-card'},
      el('h3', {textContent: entity}),
      el('div', {className:'num', textContent: String(info.total)})));
  }
}

function renderTabs() {
  const bar = document.getElementById('tab-bar');
  bar.replaceChildren();
  for (const entity of ENTITIES) {
    bar.append(el('button', {className: entity===currentTab ? 'tab active' : 'tab',
      textContent: entity+' ('+(data[entity]||[]).length+')', on:{click: () => switchTab(entity)}}));
  }
}

function switchTab(t) { currentTab=t; renderTabs(); renderGroups(); }

function renderPerson(i, j, p) {
  const include = el('input', {type:'checkbox', className:'include-cb', checked:true, title:'Include in merge', data:{group:String(i), idx:String(j)}});
  include.addEventListener('change', () => syncInclude(i, j));
  const primary = el('input', {type:'radio', name:'primary-'+i, value:String(j), className:'radio-primary', checked:(j===0), title:'Merge target'});
  primary.addEventListener('click', () => ensureIncluded(i, j));
  const panel = el('div', {className:'detail-panel', style:'display:none;padding:5px 20px 10px 50px;background:#f9fafb;font-size:12px;overflow-x:auto'}, el('pre', {textContent:'Loading...'}));
  const sel = el('select', {className:'reclassify-sel'}, el('option', {value:'', textContent:'Move to...'}));
  for (const e of ENTITIES) sel.append(el('option', {value:e, textContent:e}));
  const assign = el('input', {type:'text', className:'assign-input', placeholder:'Assign to...', style:'width:120px;font-size:11px;padding:1px 4px;border:1px solid #d1d5db;border-radius:4px;margin-left:4px'});
  const left = el('div', {}, include, ' ', primary,
    el('span', {className:'person-name', textContent: p.name || ''}), ' ',
    el('button', {className:'btn-detail', textContent:'▶ Details', on:{click: () => toggleDetail(i, j, panel)}}));
  const right = el('div', {className:'person-file'}, (p.filename || p.PersonID || p.GroupID || '') + ' ', sel,
    el('button', {className:'btn-detail', textContent:'↗', on:{click: () => reclassify(i, j, sel)}}), ' ', assign,
    el('button', {className:'btn-detail', textContent:'→', on:{click: () => searchAndAssign(i, j, assign)}}),
    el('button', {className:'btn-detail', textContent:'✎ Fix name', on:{click: () => renameFile(i, j)}}));
  return [el('div', {className:'person-row'}, left, right), panel];
}

function renderActions(i, n) {
  const box = el('div', {className:'actions'});
  const btn = (cls, text, action) => el('button', {className:'btn '+cls, textContent:text, on:{click: () => doAction(i, action)}});
  if (n >= 2) {
    box.append(btn('btn-merge', 'Merge Selected', 'merge'), btn('btn-skip', 'Skip', 'skip'), btn('btn-exclude', 'Not Duplicates', 'exclude'));
  } else {
    box.append(btn('btn-skip', 'Dismiss', 'skip'), ' ', el('span', {style:'color:#6b7280;font-size:13px', textContent:'Use ↗ to reclassify'}));
  }
  return box;
}

function renderGroups() {
  const root = document.getElementById('groups');
  root.replaceChildren();
  const groups = data[currentTab] || [];
  if (!groups.length) { root.append(el('p', {style:'padding:20px;text-align:center;color:#9ca3af', textContent:'No duplicates found'})); return; }
  groups.forEach((g, i) => {
    const people = groupPeople(g);
    const card = el('div', {className:'group-card'},
      el('div', {className:'group-header'},
        el('div', {}, el('span', {className:'confidence', textContent:(Number(g.confidence)*100).toFixed(0)+'% match'}), ' ',
          el('span', {className:'reasons', textContent:(g.reasons||[]).join(', ')})),
        el('div', {textContent:'#'+(i+1)})),
      el('div', {className:'person-row', style:'font-size:11px;color:#9ca3af;padding:5px 20px'}, el('div', {textContent:'Include   Primary'})));
    people.forEach((p, j) => card.append(...renderPerson(i, j, p)));
    card.append(renderActions(i, people.length));
    root.append(card);
  });
}

let processing = false;
// The queue survives a reload or a failed commit (localStorage): decisions are never lost.
let pendingActions = JSON.parse(localStorage.getItem('dedupPending') || '[]');
let lastSnapshots = [];
function saveQueue() { localStorage.setItem('dedupPending', JSON.stringify(pendingActions)); }

function queueAction(idx, action) {
  // members are sent by FILE NAME: the server resolves them against the stored report group, whose
  // order is not the order shown here
  const members = groupPeople((data[currentTab]||[])[idx]);
  const primary = document.querySelector('input[name="primary-'+idx+'"]:checked');
  const excluded = [];
  document.querySelectorAll('.include-cb[data-group="'+idx+'"]').forEach(cb => {
    if (!cb.checked) excluded.push((members[parseInt(cb.dataset.idx)] || {}).filename || '');
  });
  const first = (members[primary ? parseInt(primary.value) : 0] || {}).filename || '';
  const body = {action, entity_type:currentTab, group_filenames: members.map(p=>p.filename), primary_filename: first, excluded_filenames: excluded};
  pendingActions.push(body);
  saveQueue();
  // Mark group as queued visually
  const cards = document.querySelectorAll('.group-card');
  if (cards[idx]) {
    cards[idx].style.opacity = '0.5';
    const actions = cards[idx].querySelector('.actions');
    actions.replaceChildren(el('span', {style:'color:#2563eb', textContent:'⏳ Queued: '+action}), ' ',
      el('button', {className:'btn', style:'background:#dc2626;color:#fff;padding:4px 10px;font-size:12px', textContent:'✕', on:{click: () => unqueue(body)}}));
  }
  updateCommitBar();
}

function unqueue(body) {
  const n = pendingActions.indexOf(body);
  if (n >= 0) pendingActions.splice(n, 1);
  saveQueue();
  renderGroups();
  updateCommitBar();
}

function clearQueue() { pendingActions=[]; saveQueue(); renderGroups(); updateCommitBar(); }

function updateCommitBar() {
  let bar = document.getElementById('commit-bar');
  if (!bar) { bar = document.createElement('div'); bar.id='commit-bar'; bar.style.cssText='position:sticky;bottom:0;background:#1f2937;color:#fff;padding:12px 20px;display:flex;justify-content:space-between;align-items:center;border-radius:8px;margin:10px 0'; document.querySelector('.container').appendChild(bar); }
  if (pendingActions.length === 0) { bar.style.display='none'; return; }
  bar.style.display='flex';
  bar.replaceChildren(el('span', {textContent: pendingActions.length+' action(s) queued'}),
    el('div', {},
      el('button', {className:'btn', style:'background:#6b7280;color:#fff;margin-right:8px', textContent:'Clear', on:{click: clearQueue}}),
      el('button', {className:'btn', style:'background:#059669;color:#fff', textContent:'Commit All', on:{click: commitAll}})));
}

// After a lost response the first try may still be running server-side: wait out the Lambda
// timeout (30 s) before a retry, so "gone" (409) really means committed and no merge runs twice.
let retryAfter = parseInt(localStorage.getItem('dedupRetryAfter') || '0');  // survives a reload
async function commitAll() {
  if (processing || !pendingActions.length) return;
  const wait = Math.ceil((retryAfter - Date.now()) / 1000);
  if (wait > 0) { alert('The last commit lost its response; wait '+wait+' s before retrying (it may still be finishing).'); return; }
  processing = true;
  const bar = document.getElementById('commit-bar');
  const total = pendingActions.length;
  lastSnapshots = [];
  let done = 0;
  // Each action leaves the queue only once the server answered it; on any failure the rest stay
  // queued (saved) for "Commit All" again. A 409 means it was already committed: dropped.
  while (pendingActions.length) {
    bar.replaceChildren(el('span', {textContent:'Committing '+(done+1)+'/'+total+'...'}));
    let resp, result;
    try {
      resp = await fetch(API+'/action', {method:'POST', body:JSON.stringify(pendingActions[0]), headers:{'Content-Type':'application/json'}, credentials:'include'});
      result = await resp.json();
    } catch(e) {
      retryAfter = Date.now() + 35000; localStorage.setItem('dedupRetryAfter', retryAfter);
      alert('Network error on item '+(done+1)+' of '+total+'. It may have been committed; '+pendingActions.length+' action(s) are still queued - click Commit All to continue (an already-committed one is skipped).');
      break;
    }
    if (!resp.ok && resp.status !== 409) {
      if (resp.status >= 500) { retryAfter = Date.now() + 35000; localStorage.setItem('dedupRetryAfter', retryAfter); }  // a gateway timeout may still be running
      alert('Error on item '+(done+1)+' ('+resp.status+'): '+(result.error || result.message || 'request failed')+' - '+pendingActions.length+' action(s) still queued.');
      break;
    }
    if (result.result === 'partial') {  // the Lambda ran out of time: the rest is still to merge
      alert('Item '+(done+1)+' was only partly merged ('+(result.error || '')+'); it stays queued - click Commit All to finish it.');
      break;
    }
    if (result.snapshot_id) lastSnapshots.push(result.snapshot_id);
    pendingActions.shift();
    saveQueue();
    done++;
  }
  processing = false;
  await load();
  updateCommitBar();
  if (lastSnapshots.length) showUndoBar();
}

function showUndoBar() {
  let bar = document.getElementById('undo-bar');
  if (!bar) { bar = document.createElement('div'); bar.id='undo-bar'; bar.style.cssText='background:#fef3c7;padding:10px 20px;border-radius:8px;margin:10px 0;display:flex;justify-content:space-between;align-items:center'; document.querySelector('.container').insertBefore(bar, document.getElementById('groups')); }
  bar.style.display='flex';
  bar.replaceChildren(el('span', {textContent: lastSnapshots.length+' merge(s) committed'}),
    el('button', {className:'btn', style:'background:#d97706;color:#fff', textContent:'Undo Last', on:{click: undoLast}}));
}

async function undoLast() {
  if (!lastSnapshots.length) return;
  const sid = lastSnapshots.pop();
  const resp = await postJSON('/undo', {snapshot_id:sid});
  const result = await resp.json();
  if (result.error) { alert('Undo failed: '+result.error); return; }
  await load();
  if (!lastSnapshots.length) { const bar = document.getElementById('undo-bar'); if(bar) bar.style.display='none'; }
}

async function doAction(idx, action) {
  queueAction(idx, action);
}

async function markComplete() {
  if (processing) return;
  if (!confirm('Mark review complete and unblock Phase 3?')) return;
  processing = true;
  const btn = document.getElementById('complete-btn');
  btn.disabled = true;
  try {
    const resp = await postJSON('/complete', {});
    if (resp.ok) { alert('Phase 3 unblocked!'); }
    else { btn.disabled = false; alert('Phase 3 was NOT unblocked (' + resp.status + '); try again.'); }
  } finally { processing = false; }
}

function personAt(groupIdx, personIdx) { return groupPeople((data[currentTab]||[])[groupIdx])[personIdx] || {}; }

async function searchAndAssign(groupIdx, personIdx, input) {
  const query = input.value.trim();
  if (!query) { alert('Enter a partial name to search'); return; }
  if (processing) return;
  processing = true;
  try {
    const resp = await fetch(API+'/search/'+currentTab+'/'+encodeURIComponent(query), {credentials:'include'});
    const found = await resp.json();
    const matches = found.matches || [];
    if (!matches.length) { alert('No matches found for: '+query); return; }
    const names = matches.map((m,i) => (i+1)+'. '+m.name+' ('+m.filename+')').join('\\n');
    const choice = prompt('Select a match (enter number):\\n\\n'+names+'\\n\\nOr 0 to cancel:');
    if (!choice || choice === '0') return;
    const idx = parseInt(choice) - 1;
    if (idx < 0 || idx >= matches.length) { alert('Invalid selection'); return; }
    const target = matches[idx];
    const body = {source_file: personAt(groupIdx, personIdx).filename || '', target_file: target.filename, entity_type: currentTab};
    const assignResp = await postJSON('/assign', body);
    const result = await assignResp.json();
    if (result.error) { alert(result.error); } else { alert('Assigned to: '+target.name); if (result.snapshot_id) { lastSnapshots.push(result.snapshot_id); showUndoBar(); } await load(); }
  } finally { processing = false; }
}

async function reclassify(groupIdx, personIdx, sel) {
  const target = sel.value;
  if (!target || target === currentTab) { alert('Select a different category'); return; }
  if (processing) return;
  processing = true;
  try {
    const body = {entity_type: currentTab, target_type: target, filename: personAt(groupIdx, personIdx).filename || ''};
    const resp = await postJSON('/reclassify', body);
    const result = await resp.json();
    if (result.error) { alert(result.error); } else { await load(); }
  } finally { processing = false; }
}

async function renameFile(groupIdx, personIdx) {
  if (processing) return;
  if (!confirm('Rename file to match its JSON name field?')) return;
  processing = true;
  try {
    const body = {entity_type: currentTab, filename: personAt(groupIdx, personIdx).filename || ''};
    const resp = await postJSON('/rename', body);
    const result = await resp.json();
    if (result.error) { alert(result.error); } else if (result.result === 'unchanged') { alert('Filename already matches content'); } else if (result.result === 'fixed_index') { alert('Fixed stale index entries for: '+(result['new']||'?')); await load(); } else { alert('Renamed: '+(result.old||'?')+' → '+(result['new']||'?')); await load(); }
  } finally { processing = false; }
}

function syncInclude(groupIdx, personIdx) {
  const cb = document.querySelector('.include-cb[data-group="'+groupIdx+'"][data-idx="'+personIdx+'"]');
  if (!cb.checked) {
    const radio = document.querySelector('input[name="primary-'+groupIdx+'"][value="'+personIdx+'"]');
    if (radio && radio.checked) {
      const firstChecked = document.querySelector('.include-cb[data-group="'+groupIdx+'"]:checked');
      if (firstChecked) {
        document.querySelector('input[name="primary-'+groupIdx+'"][value="'+firstChecked.dataset.idx+'"]').checked = true;
      }
    }
  }
}

function ensureIncluded(groupIdx, personIdx) {
  const cb = document.querySelector('.include-cb[data-group="'+groupIdx+'"][data-idx="'+personIdx+'"]');
  if (cb && !cb.checked) cb.checked = true;
}

async function toggleDetail(groupIdx, personIdx, panel) {
  if (panel.style.display === 'none') {
    panel.style.display = 'block';
    if (panel.querySelector('pre').textContent === 'Loading...') {
      try {
        const filename = personAt(groupIdx, personIdx).filename || '';
        const resp = await fetch(API+'/detail/'+currentTab+'/'+encodeURIComponent(filename), {credentials:'include'});
        const detail = await resp.json();
        if (detail._deleted) {
          panel.querySelector('pre').textContent = '⚠ File deleted (already merged)';
          const cb = document.querySelector('.include-cb[data-group="'+groupIdx+'"][data-idx="'+personIdx+'"]');
          if (cb) cb.checked = false;
          const row = panel.previousElementSibling;
          if (row) { row.style.opacity = '0.4'; row.style.textDecoration = 'line-through'; }
        } else {
          panel.querySelector('pre').textContent = JSON.stringify(detail, null, 2);
        }
      } catch(e) {
        panel.querySelector('pre').textContent = 'Error loading: '+e.message;
      }
    }
  } else {
    panel.style.display = 'none';
  }
}

document.getElementById('complete-btn').addEventListener('click', markComplete);
load().then(updateCommitBar);  // show a queue restored from localStorage
</script>
</body>
</html>"""

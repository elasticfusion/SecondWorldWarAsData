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

import json
import logging
import os
from pathlib import Path

import boto3

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

from src.utils.entity_records import merge_map_mentions, merge_mentions  # noqa: E402
from src.utils.aws_clients import get_dynamo_table  # noqa: E402
from src.utils.book_manifest import (  # noqa: E402
    BookManifest,
    discard_moves,
    flush_moves,
)
from src.utils.observe import observe_error  # noqa: E402

STATUS_KEY = "dedup/review_status.json"


def _append_to_manifest(keys: list) -> None:
    """Append changed S3 keys to the Phase 2 manifest in DynamoDB."""
    if not keys:
        return
    try:
        table_name = os.environ.get("CACHE_TABLE", "dev-wwii-api-cache")
        region = os.environ.get("AWS_REGION", "us-east-1")
        table = boto3.resource("dynamodb", region_name=region).Table(table_name)
        resp = table.get_item(Key={"cache_key": "manifest#phase2"})
        existing = resp.get("Item", {}).get("keys", [])
        merged = list(set(existing) | set(keys))
        table.put_item(Item={"cache_key": "manifest#phase2", "keys": merged})
    except Exception as e:
        logger.warning("Failed to append to manifest: %s", e)


_lambda_context = None


def handler(event, context):
    """API Gateway proxy handler."""
    global _lambda_context
    _lambda_context = context
    from src.utils.config import load_config
    from src.utils.storage import S3Storage

    config = load_config()
    bucket = os.environ.get("S3_BUCKET", "")
    region = config.get("aws", {}).get("region", "us-east-1")
    storage = S3Storage(bucket=bucket, region=region) if bucket else None

    method = event.get("httpMethod", "GET")
    path = event.get("path", "/dedup")
    route_key = f"{method} {path}"

    routes = {
        "GET /dedup": lambda: _serve_ui(),
        "GET /dedup/api/groups": lambda: _get_groups(storage),
        "POST /dedup/api/action": lambda: _handle_action(event, storage, config),
        "GET /dedup/api/status": lambda: _get_status(storage),
        "POST /dedup/api/complete": lambda: _mark_complete(storage, config),
        "POST /dedup/api/undo": lambda: _handle_undo(event, storage),
    }

    # Handle parameterized routes
    detail_resp = _route_detail(storage, path)
    if detail_resp is not None:
        return detail_resp

    search_resp = _route_search(storage, path)
    if search_resp is not None:
        return search_resp

    if route_key == "POST /dedup/api/reclassify":
        return _reclassify(event, storage)

    if route_key == "POST /dedup/api/assign":
        return _assign_to_person(event, storage)

    if route_key == "POST /dedup/api/rename":
        return _rename_to_match_content(event, storage)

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
        filename = parts[5]
        if ".." in filename or "/" in filename:
            return _json_response(400, {"error": "invalid filename"})
        return _get_detail(storage, parts[4], filename)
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
        query = parts[5]
        if ".." in query:
            return _json_response(400, {"error": "invalid query"})
        return _search_entities(storage, parts[4], query)
    return None


ENTITY_PREFIXES = {
    "people": "output/people",
    "places": "output/places",
    "groups": "output/people_groups",
    "equipment": "output/equipment",
}

# For each dedup-UI entity_type: the record's REAL primary-key field and the key that event
# sub-events store the ref list under (the ON-DISK key the extractor writes — batch_parallel
# key_map: dates/places/peoplegroups/people; the group array is "peoplegroups", NOT "groups").
# A UI merge must repoint these refs across the event corpus or every reference to the deleted
# secondary dangles (§1.0d CRITICAL path 3). Equipment is intentionally omitted: it has no
# sub-event ref array (links via its own mention records), so there is nothing to repoint.
ENTITY_PK_AND_REFKEY = {
    "people": ("PersonID", "people"),
    "places": ("PlaceID", "places"),
    "groups": ("GroupID", "peoplegroups"),  # people_groups records keyed on GroupID
    "equipment": ("EquipmentID", ""),
}


def _list_event_files(storage):
    """List every event file key via storage. The dedup-UI handler builds S3Storage with an
    EMPTY prefix, so event files are at the full key ``output/content/<book>/<ch>-event.json``.
    S3Storage.list_files is recursive; LocalStorage.glob is not, so (mirroring
    referential_integrity._event_files) try a nested pattern first, then fall back. Returns a
    de-duplicated list of keys ending in ``-event.json``."""
    seen = []
    for pattern in ("*/*-event.json", "*-event.json", "*.json"):
        try:
            for rel in storage.list_files("output/content", pattern):
                if rel.endswith("-event.json") and rel not in seen:
                    seen.append(rel)
        except Exception:  # noqa: BLE001
            continue
        if seen:
            break
    return seen


def _rebase_event_refs_storage(storage, old_id, new_id, ref_key):
    """Repoint old_id->new_id in every event file's sub-event ``ref_key`` array, via the storage
    backend (S3/local). Returns the number of refs repointed; OBSERV-logs the result so a rebase
    that matches nothing (ref_key/PK mismatch) is visible. Best-effort per file — a single
    unreadable event file never aborts the merge."""
    if not (old_id and new_id):
        logger.info(
            "OBSERV dedup.rebase.noid ref_key=%s old=%r new=%r — missing id, refs NOT repointed",
            ref_key,
            old_id,
            new_id,
        )
        return 0
    if old_id == new_id or not ref_key:
        # ref_key="" is the equipment case (no sub-event ref array) — nothing to repoint.
        return 0
    total = 0
    try:
        event_files = _list_event_files(storage)
    except Exception as e:  # noqa: BLE001
        logger.error(
            "OBSERV dedup.rebase.list_failed ref_key=%s old=%s err=%s — refs NOT repointed",
            ref_key,
            old_id,
            e,
        )
        return 0
    for rel in event_files:
        total += _rebase_one_event_file(storage, rel, old_id, new_id, ref_key)
    if total == 0:
        logger.warning(
            "OBSERV dedup.rebase.zero ref_key=%s old=%s new=%s — UI merge repointed 0 event "
            "sub-event refs (ref_key/PK mismatch or no referencing events)",
            ref_key,
            old_id,
            new_id,
        )
    else:
        logger.info(
            "OBSERV dedup.rebase.ok ref_key=%s old=%s new=%s refs=%d",
            ref_key,
            old_id,
            new_id,
            total,
        )
    return total


def _rebase_one_event_file(storage, rel, old_id, new_id, ref_key):
    """Repoint old_id->new_id in one event file's sub-event ``ref_key`` arrays via storage.
    Returns the count changed; writes back only on a change. Best-effort (never raises).
    """
    try:
        d = storage.read_json(rel)
    except Exception:
        return 0
    changed = _repoint_subevents(d.get("Event", d), old_id, new_id, ref_key)
    if changed:
        try:
            storage.write_json(rel, d)
        except Exception as e:
            observe_error("dedup", "rebase.write_failed", file=rel, err=e)
            return 0
    return changed


def _repoint_subevents(event, old_id, new_id, ref_key):
    """Repoint old_id->new_id in an event's sub-event ``ref_key`` arrays (in place). Returns the
    count changed. Defensive against non-dict/non-list shapes."""
    changed = 0
    sub_events = event.get("Sub-events", []) if isinstance(event, dict) else []
    for se in sub_events if isinstance(sub_events, list) else []:
        if not isinstance(se, dict):
            continue
        refs = se.get(ref_key, [])
        if not isinstance(refs, list):
            continue
        for idx, val in enumerate(refs):
            if val == old_id:
                refs[idx] = new_id
                changed += 1
    return changed


def _get_detail(storage, entity_type, filename):
    """Return sanitized JSON for a specific entity file."""
    prefix = ENTITY_PREFIXES.get(entity_type)
    if not prefix:
        return _json_response(400, {"error": f"unknown entity type: {entity_type}"})
    try:
        data = storage.read_json(f"{prefix}/{filename}")
        # Summarize event_mentions as event name counts
        if "event_mentions" in data and isinstance(data["event_mentions"], list):
            from collections import Counter

            events = Counter(
                m.get("Event_Name", "Unknown") for m in data["event_mentions"]
            )
            data["event_mentions"] = [
                f"{name} ({count})" for name, count in events.most_common()
            ]
        # Summarize enrichment_data
        if "enrichment_data" in data and isinstance(data["enrichment_data"], dict):
            data["enrichment_data"] = f"[{len(data['enrichment_data'])} fields]"
        return _json_response(200, data)
    except Exception as e:
        return _json_response(
            200, {"_deleted": True, "error": f"File not found: {filename}"}
        )


def _get_groups(storage):
    """Return pending duplicate groups for people, places, and groups."""
    result = {}
    for entity, report_path in [
        ("people", "output/people/duplicate_report.json"),
        ("places", "output/places/duplicate_report.json"),
        ("groups", "output/people_groups/duplicate_report.json"),
        ("equipment", "output/equipment/duplicate_report.json"),
    ]:
        try:
            data = storage.read_json(report_path)
            items = data.get("duplicates", data.get("related", []))
            items = _dedupe_groups(items)
            # Sort within each group: people by longest name first, others alphabetically
            for item in items:
                people = item.get("people", item.get("groups", []))
                if entity == "people":
                    people.sort(key=lambda p: len(p.get("name", "")), reverse=True)
                else:
                    people.sort(key=lambda p: p.get("name", "").lower())
            items.sort(
                key=lambda g: max(
                    (p.get("name", "") for p in g.get("people", g.get("groups", [{}]))),
                    key=len,
                    default="",
                ).lower()
            )
            result[entity] = items
        except Exception:
            result[entity] = []
    return _json_response(200, result)


def _handle_action(event, storage, config):
    """Process merge/skip/exclude for a duplicate group."""
    body = json.loads(event.get("body", "{}"))
    action = body.get("action")  # merge, skip, exclude
    entity_type = body.get("entity_type")  # people, places, groups
    group_filenames = set(body.get("group_filenames", []))
    primary_index = body.get("primary_index", 0)
    excluded_indices = set(body.get("excluded_indices", []))

    if action not in ("merge", "exclude", "skip"):
        return _json_response(400, {"error": f"unknown action: {action}"})
    # Find group index in the raw report by matching filenames
    group_index = _resolve_group_index(storage, entity_type, group_filenames, body)
    if group_index is None:
        # NEVER fall back to another group: a re-sent action (its first try committed, but the
        # browser saw a network error) would otherwise merge whatever group is now first
        logger.warning(
            "OBSERV dedup.action_group_gone entity=%s action=%s files=%d",
            entity_type,
            action,
            len(group_filenames),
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
            entity_type, group_index, primary_index, excluded_indices, storage, config
        )
    elif action == "exclude":
        return _do_exclude(entity_type, group_index, storage)
    elif action == "skip":
        return _do_skip(entity_type, group_index, storage)
    return _json_response(400, {"error": f"unknown action: {action}"})


def _resolve_group_index(storage, entity_type, group_filenames, body):
    """The index of the report group holding ``group_filenames``, or None when the action names
    files and no group holds ALL of them (the group was already committed or changed). Only an
    action without filenames uses the body-provided ``group_index``."""
    if not group_filenames:
        return None  # an action must name its group's files: no index guess
    try:
        rpt = storage.read_json(_report_path(entity_type))
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "OBSERV dedup.report_unreadable entity=%s err=%s", entity_type, e
        )
        return None
    raw_groups = rpt.get("duplicates", rpt.get("related", []))
    for i, g in enumerate(raw_groups):
        g_files = {p.get("filename", "") for p in g.get("people", g.get("groups", []))}
        if group_filenames <= g_files:
            return i
    return None


def _do_skip(entity_type, group_index, storage):
    """Record 'reviewed but no action' state so the pair is suppressed on the next run, then
    remove the group from the report."""
    try:
        rpt = storage.read_json(_report_path(entity_type))
        grps = rpt.get("duplicates", rpt.get("related", []))
        grp_people = (
            grps[group_index].get("people", []) if group_index < len(grps) else []
        )
    except Exception:
        grp_people = []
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
    entity_type, group_index, primary_index, excluded_indices, storage, _config
):
    """Merge a duplicate group, skipping excluded entries."""
    report_path = _report_path(entity_type)
    report = storage.read_json(report_path)
    groups = report.get("duplicates", report.get("related", []))

    if group_index >= len(groups):
        return _json_response(400, {"error": "invalid group_index"})

    group = groups[group_index]
    all_people = group.get("people", group.get("groups", []))
    logger.info(
        "Merge: entity=%s idx=%d people=%d excluded=%s",
        entity_type,
        group_index,
        len(all_people),
        excluded_indices,
    )
    people, primary_index = _filter_and_remap(
        all_people, excluded_indices, primary_index
    )

    if len(people) < 2:
        _remove_group_from_report(entity_type, group_index, storage, all_people)
        return _json_response(
            200,
            {"result": "skipped", "reason": "fewer than 2 entries after exclusions"},
        )

    snapshot_id = _save_merge_snapshot(entity_type, people, storage)
    discard_moves()  # a warm container may hold moves of an earlier, unfinished merge
    result = _run_merge(entity_type, people, primary_index, storage)
    _repoint_manifests(entity_type, result)
    if result is not None:
        if _keeps_group(result):
            return (
                result  # not (fully) merged: the group stays in the report for review
            )
        _remove_group_from_report(entity_type, group_index, storage, all_people)
        return result

    _remove_group_from_report(entity_type, group_index, storage, all_people)

    excluded_people = [p for i, p in enumerate(all_people) if i in excluded_indices]
    if len(excluded_people) >= 2:
        _re_cluster_and_add(entity_type, excluded_people, storage)

    return _json_response(
        200,
        {
            "result": "merged",
            "primary": people[primary_index]["name"],
            "snapshot_id": snapshot_id,
        },
    )


def _repoint_manifests(entity_type, result):
    """D26-3: the files this merge removed are replaced by the survivor in every book's manifest.
    A people merge that failed removed nothing (S3 unchanged): its noted moves are dropped; a
    partial generic merge keeps the moves of the records it did retire."""
    if entity_type == "people" and result is not None:
        discard_moves()
        return
    region = os.environ.get("AWS_REGION", "us-east-1")
    table_name = os.environ.get("CACHE_TABLE", "dev-wwii-api-cache")
    table = get_dynamo_table(table_name, region=region)
    flush_moves(BookManifest(dynamo_table=table))


def _run_merge(entity_type, people, primary_index, storage):
    """The merge itself: None when merged, else the response to return."""
    if entity_type == "people":
        return _merge_people_files(people, primary_index, storage)
    return _merge_generic_files(entity_type, people, primary_index, storage)


def _keeps_group(result):
    """An error, a refusal or a partial merge leaves the group in the report (before, a failed
    merge still removed it, so the duplicates left review unmerged)."""
    status = int(result.get("statusCode", 200))
    return status >= 400 or status == 202


def _save_merge_snapshot(entity_type, people, storage):
    """Save pre-merge snapshots for undo support. Returns snapshot_id."""
    import time

    prefix = ENTITY_PREFIXES.get(entity_type, f"output/{entity_type}")
    snapshot_id = str(int(time.time() * 1000))
    snapshot_prefix = f"dedup/history/{snapshot_id}"
    files_saved = []
    for person in people:
        filename = person.get("filename", "")
        if not filename:
            continue
        try:
            data = storage.read_json(f"{prefix}/{filename}")
            storage.write_json(f"{snapshot_prefix}/{entity_type}/{filename}", data)
            files_saved.append(filename)
        except Exception:
            pass
    # Save snapshot manifest
    storage.write_json(
        f"{snapshot_prefix}/manifest.json",
        {
            "entity_type": entity_type,
            "prefix": prefix,
            "files": files_saved,
            "timestamp": snapshot_id,
        },
    )
    logger.info("Saved merge snapshot %s: %d files", snapshot_id, len(files_saved))
    return snapshot_id


def _handle_undo(event, storage):
    """Restore files from the most recent merge snapshot."""
    body = json.loads(event.get("body", "{}"))
    snapshot_id = body.get("snapshot_id", "")

    if not snapshot_id:
        # Find most recent snapshot
        try:
            # List snapshots by scanning dedup/history/
            # For simplicity, use the snapshot_id from the client
            return _json_response(400, {"error": "snapshot_id required"})
        except Exception:
            return _json_response(400, {"error": "no snapshots found"})

    manifest_path = f"dedup/history/{snapshot_id}/manifest.json"
    try:
        manifest = storage.read_json(manifest_path)
    except Exception:
        return _json_response(404, {"error": f"snapshot {snapshot_id} not found"})

    entity_type = manifest["entity_type"]
    prefix = manifest["prefix"]
    restored = 0
    for filename in manifest["files"]:
        try:
            data = storage.read_json(
                f"dedup/history/{snapshot_id}/{entity_type}/{filename}"
            )
            storage.write_json(f"{prefix}/{filename}", data)
            restored += 1
        except Exception as e:
            logger.warning("Failed to restore %s: %s", filename, e)

    logger.info("Undo: restored %d files from snapshot %s", restored, snapshot_id)
    return _json_response(
        200, {"result": "undone", "restored": restored, "snapshot_id": snapshot_id}
    )


def _filter_and_remap(all_people, excluded_indices, primary_index):
    """Filter excluded entries and remap primary_index."""
    people = [p for i, p in enumerate(all_people) if i not in excluded_indices]
    if primary_index < len(all_people) and primary_index not in excluded_indices:
        primary_entry = all_people[primary_index]
        primary_index = next((i for i, p in enumerate(people) if p is primary_entry), 0)
    else:
        primary_index = 0
    return people, primary_index


def _merge_generic_files(entity_type, people, primary_index, storage):
    """Merge entity files for non-people types (places, groups, equipment). Returns None when
    merged, a 422 response naming a record that cannot be used, a 200 'skipped' when fewer than two
    are left, or a 202 'partial' when the Lambda ran out of time part-way (the rest stays queued).
    Every record is brought to the current schema first (owner 2026-11-25, D2-7): a merge with an
    unusable record is not started, so nothing is changed and the group stays for review.
    """
    prefix = ENTITY_PREFIXES.get(entity_type, "")
    if not prefix:
        return None
    loaded = _load_group_for_merge(storage, prefix, people, primary_index)
    if isinstance(loaded, dict):
        return loaded
    people, records, primary_index = loaded
    pk_field, ref_key = ENTITY_PK_AND_REFKEY.get(entity_type, ("", ""))
    primary = people[primary_index]
    primary_data = records[primary_index]
    primary_mentions = primary_data.get("event_mentions", [])
    aliases = primary_data.get("aliases", []) or []
    primary_id = primary_data.get(pk_field, "") if pk_field else ""

    absorbed = _absorb_secondaries(
        records, people, primary_index, primary_mentions, aliases
    )
    for _entry, secondary in absorbed:
        merge_map_mentions(
            primary_data, secondary
        )  # the maps that show it show the survivor
    # Write the merged primary FIRST: only once it holds the secondaries' mentions are their refs
    # repointed and their files deleted (a failed write leaves every secondary intact).
    primary_data["event_mentions"] = primary_mentions
    primary_data["aliases"] = aliases
    storage.write_json(f"{prefix}/{primary['filename']}", primary_data)
    _append_to_manifest([f"{prefix}/{primary['filename']}"])
    retired = _retire_absorbed(
        storage, prefix, absorbed, pk_field, ref_key, primary_id, primary["filename"]
    )
    return _partial_response(len(people) - 1, len(absorbed), retired)


def _partial_response(secondaries, absorbed, retired):
    """None when every secondary was absorbed AND retired; else a 202 'partial' (the group stays
    in the report and the page keeps the action queued, so a retry finishes it)."""
    if retired >= secondaries:
        return None
    if absorbed < secondaries:
        why = f"{absorbed} of {secondaries} merged before the time limit"
    else:
        why = (
            f"{secondaries - retired} of {secondaries} merged records could not be retired "
            "(see the dedup_ui.retire_failed / id_aliases log lines); retry the merge"
        )
    return _json_response(202, {"result": "partial", "error": why})


def _retire_absorbed(
    storage, prefix, absorbed, pk_field, ref_key, primary_id, primary_filename
):
    """Repoint each absorbed secondary's refs, store its merge pointer, then delete it. Returns how
    many were retired (deleted); one kept is said and makes the merge partial."""
    from src.dedup.merge import store_merge_pointer
    from src.utils.book_manifest import note_move

    retired = 0
    for p, secondary in absorbed:
        secondary_id = secondary.get(pk_field, "") if pk_field else ""
        _rebase_event_refs_storage(storage, secondary_id, primary_id, ref_key)
        # pointers name the entity by its directory (people_groups), as the dedup merge does
        if not store_merge_pointer(prefix.split("/")[-1], secondary_id, primary_id):
            continue  # kept until its pointer is stored (id_aliases logged the error)
        try:
            storage.delete(f"{prefix}/{p['filename']}")
            retired += 1
            note_move(prefix.split("/")[-1], p["filename"], primary_filename)
        except Exception as e:  # noqa: BLE001 - kept; the merge is reported partial
            logger.warning(
                "OBSERV dedup_ui.retire_failed file=%r error=%s status=warn - the merged record "
                "was not deleted; the group stays in the report: retry the merge",
                str(p.get("filename", ""))[:120],
                type(e).__name__,
            )
    return retired


def _load_group_for_merge(storage, prefix, people, primary_index):
    """(people, records, primary_index) with every record brought to the current schema
    (``merge.usable_for_merge``, shared with the ECS dedup), or a response: 422 naming the first
    record that cannot be read or used (nothing merged); 200 'skipped' when fewer than two are
    left. A secondary already gone (merged earlier) is left out, as before."""
    from src.dedup.merge import member_file_name, usable_for_merge

    entity = prefix.split("/")[-1]
    kept, records, new_primary = [], [], 0
    for i, p in enumerate(people):
        name = member_file_name(p)
        if not name:
            return _refuse_unnamed(entity)
        key = f"{prefix}/{name}"
        if i != primary_index and not storage.exists(key):
            continue  # already merged away
        data = _read_for_merge(storage, entity, key, name)
        if isinstance(data, dict) and "statusCode" in data:
            return data
        record = usable_for_merge(data, entity, name)
        if record is None:
            return _json_response(
                422,
                {
                    "error": f"{name[:120]} cannot be merged (see the schema.not_usable log "
                    "line); nothing was merged - fix that record first"
                },
            )
        if i == primary_index:
            new_primary = len(kept)
        kept.append(p)
        records.append(record)
    if len(kept) < 2:
        return _json_response(
            200, {"result": "skipped", "reason": "already merged or missing files"}
        )
    return kept, records, new_primary


def _refuse_unnamed(entity):
    """422 for a group member with no usable file name (said in the log; nothing merged)."""
    logger.warning(
        "OBSERV dedup_ui.member_unnamed entity=%s status=warn - a duplicate-report member has no "
        "usable file name, so nothing was merged: re-run duplicate detection",
        entity,
    )
    return _json_response(
        422, {"error": "a group member has no usable file name; nothing was merged"}
    )


def _read_for_merge(storage, entity, key, name):
    """The stored record, or a 422 response when it cannot be read (said in the log)."""
    try:
        return storage.read_json(key)
    except Exception as e:  # noqa: BLE001 - unreadable: the merge is not started
        logger.warning(
            "OBSERV dedup_ui.merge_unreadable entity=%s file=%r error=%s status=warn",
            entity,
            name[:120],
            type(e).__name__,
        )
        return _json_response(
            422, {"error": f"{name[:120]} could not be read; nothing was merged"}
        )


def _absorb_secondaries(loaded, people, primary_index, primary_mentions, aliases):
    """Absorb every secondary (already loaded and brought forward) into the primary lists (until
    the Lambda nears its timeout). Returns [(entry, secondary record)] of those absorbed - nothing
    is deleted here."""
    absorbed = []
    for i, p in enumerate(people):
        if i == primary_index:
            continue
        # Bail if Lambda is about to timeout (leave 10s buffer)
        if _lambda_context and _lambda_context.get_remaining_time_in_millis() < 10000:
            logger.warning("Lambda timeout approaching — saving partial merge")
            break
        absorbed.append(
            (
                p,
                _absorb_secondary_generic(
                    loaded[i], primary_mentions, aliases, loaded[primary_index]
                ),
            )
        )
    return absorbed


def _absorb_secondary_generic(secondary, primary_mentions, aliases, primary):
    """Union one secondary's mentions (entity_records.merge_mentions) and its name + own aliases
    (merge.extend_aliases: the same rules as every other merge) into the primary lists.
    """
    from src.dedup.merge import extend_aliases, own_names

    merge_mentions(primary_mentions, secondary.get("event_mentions", []))
    sec_name = secondary.get(
        "name",
        secondary.get(
            "current_name",
            secondary.get("group_name", secondary.get("common_name", "")),
        ),
    )
    extend_aliases(
        aliases, [sec_name, *(secondary.get("aliases") or [])], own_names(primary)
    )
    return secondary


def _rename_to_match_content(event, storage):
    """Rename an entity file to match the name field in its JSON content."""
    body = json.loads(event.get("body", "{}"))
    entity_type = body.get("entity_type", "people")
    filename = body.get("filename", "")
    prefix = ENTITY_PREFIXES.get(entity_type)
    if not prefix or not filename:
        return _json_response(400, {"error": "missing entity_type or filename"})

    try:
        data = storage.read_json(f"{prefix}/{filename}")
        name = data.get(
            "name",
            data.get(
                "current_name", data.get("group_name", data.get("common_name", ""))
            ),
        )
        if not name:
            return _json_response(400, {"error": "no name field in file"})

        new_filename = name.lower().replace(" ", " ") + ".json"
        if new_filename == filename:
            # Filename matches content — but fix any stale index entries
            return _rename_fix_stale_index(storage, entity_type, prefix, filename, name)

        return _rename_apply(
            storage, entity_type, prefix, filename, new_filename, name, data
        )
    except Exception as e:
        return _json_response(500, {"error": str(e)})


def _rename_fix_stale_index(storage, entity_type, prefix, filename, name):
    """Content already matches the filename — remove any stale index aliases pointing at this
    file, re-add the canonical entry, and drop the record from the report. Returns the response.
    """
    try:
        index = storage.read_json(f"{prefix}/index.json")
        stale = [k for k, v in index.items() if v == filename and k != name.lower()]
        for k in stale:
            del index[k]
        if stale:
            index[name.lower()] = filename
            storage.write_json(f"{prefix}/index.json", index)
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
    except Exception as e:
        logger.warning("DynamoDB entity sync failed: %s", e)
    return _json_response(200, {"result": "unchanged", "filename": filename})


def _rename_apply(storage, entity_type, prefix, filename, new_filename, name, data):
    """Copy the record to the new key, delete the old, sync/manifest, update the index, and update
    report references. Preserves the exact storage calls + order. Returns the response.
    """
    # Copy to new key, delete old
    storage.write_json(f"{prefix}/{new_filename}", data)
    storage.delete(f"{prefix}/{filename}")
    _append_to_manifest([f"{prefix}/{new_filename}"])

    # Update index.json
    try:
        index = storage.read_json(f"{prefix}/index.json")
        # Remove old entry, add new
        for k, v in list(index.items()):
            if v == filename:
                del index[k]
        index[name.lower()] = new_filename
        storage.write_json(f"{prefix}/index.json", index)
    except Exception as e:
        logger.warning("Index update failed: %s", e)

    # Update duplicate report references
    _update_filename_in_report(entity_type, filename, new_filename, storage)

    logger.info("Renamed %s → %s", filename, new_filename)
    return _json_response(
        200, {"result": "renamed", "old": filename, "new": new_filename}
    )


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
    except Exception as e:
        logger.warning("Report update failed: %s", e)


def _merge_people_files(people, primary_index, storage):
    """Download, merge, and re-upload people files. Returns error response or None."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        people_dir = tmpdir / "people"
        people_dir.mkdir()
        available = _download_people(people, people_dir, storage)
        if isinstance(available, dict):
            return available  # refused: nothing merged
        prim_idx = _downloaded_primary(people, primary_index, available)
        if isinstance(prim_idx, dict):
            return prim_idx
        _stage_people_index(tmpdir, storage)

        # Capture the real PersonIDs BEFORE the merge deletes the secondary files, so we can
        # rebase the event corpus ourselves — do_merge's own update_event_refs runs against the
        # people-only tmpdir and finds NO event files, so it never actually rebases (§1.0d).
        primary_id = _person_id_from_dir(people_dir, available[prim_idx]["filename"])
        secondary_ids = [
            _person_id_from_dir(people_dir, p["filename"])
            for i, p in enumerate(available)
            if i != prim_idx
        ]
        refused = _merge_people_in_temp(people_dir, available, prim_idx)
        if refused is not None:
            return refused
        # Rebase every event sub-event people[] ref from each merged-away PersonID -> primary
        # BEFORE _upload_merged deletes the secondary S3 files (rebase-before-delete, matching
        # the generic path — no window where an event ref points at a deleted person).
        for old_id in secondary_ids:
            _rebase_event_refs_storage(storage, old_id, primary_id, "people")
        _upload_merged(available, prim_idx, people_dir, storage)
    return None


def _downloaded_primary(people, primary_index, available):
    """The chosen primary's index among the downloaded entries, or the response to return: 422 when
    it was already merged away (no other record is silently made the primary), 200 'skipped' when
    fewer than two are left."""
    primary = people[primary_index] if primary_index < len(people) else None
    found = next((i for i, p in enumerate(available) if p is primary), None)
    if found is None:
        return _json_response(
            422, {"error": "the chosen primary was already merged away; pick another"}
        )
    if len(available) < 2:
        return _json_response(
            200, {"result": "skipped", "reason": "already merged or missing files"}
        )
    return found


def _stage_people_index(tmpdir, storage):
    """Download (or create) the people index.json next to the downloaded records."""
    try:
        index_data = storage.read_json("output/people/index.json")
    except Exception:
        index_data = {}
    (tmpdir / "people" / "index.json").write_text(
        json.dumps(index_data, ensure_ascii=False), encoding="utf-8"
    )
    (tmpdir / "output").mkdir(exist_ok=True)


def _merge_people_in_temp(people_dir, available, prim_idx):
    """Run the people merge on the temp copies: None when every record merged, else the response
    (nothing is uploaded, so S3 is unchanged)."""
    from src.dedup.merge import do_merge as do_merge_people

    try:
        if do_merge_people(people_dir, available, prim_idx) is None:
            return _json_response(
                422,
                {
                    "error": "a record in this group cannot be merged (see the "
                    "schema.not_usable / dedup.merge_load_error log line); nothing was merged"
                },
            )
    except Exception:  # noqa: BLE001 - the detail goes to the log, not the caller
        logger.error("Merge failed", exc_info=True)
        return _json_response(
            500, {"error": "merge failed; nothing was merged (see the Lambda log)"}
        )
    return None


def _person_id_from_dir(people_dir, filename):
    """Read a downloaded person file's PersonID (empty string if unreadable)."""
    try:
        data = json.loads((people_dir / filename).read_text(encoding="utf-8"))
        return data.get("PersonID", "")
    except (OSError, json.JSONDecodeError):
        return ""


def _download_people(people, people_dir, storage):
    """Download person files to the temp dir: the entries downloaded, leaving out those already
    merged away (no longer stored), or a 422 response (nothing merged) when a member has no usable
    file name or a stored one cannot be read - so every stored member is either merged or the
    whole merge is refused (before, a skipped one was then deleted unmerged)."""
    from src.dedup.merge import member_file_name

    available = []
    for p in people:
        name = member_file_name(p)
        if not name:
            return _refuse_unnamed("people")
        key = f"output/people/{name}"
        if not storage.exists(key):
            logger.info(
                "OBSERV dedup_ui.person_gone file=%r - already merged away, left out",
                name[:120],
            )
            continue
        data = _read_for_merge(storage, "people", key, name)
        if isinstance(data, dict) and "statusCode" in data:
            return data
        (people_dir / name).write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        available.append(p)
    return available


def _upload_merged(people, primary_index, people_dir, storage):
    """Upload merged files and delete removed ones. ``people`` are the DOWNLOADED entries only, so
    only a record this merge absorbed is ever deleted."""
    changed_keys = []
    for f in people_dir.glob("*.json"):
        key = f"output/people/{f.name}"
        storage.write_json(
            key,
            json.loads(f.read_text(encoding="utf-8")),
        )
        changed_keys.append(key)
    for i, p in enumerate(people):
        if i != primary_index and not (people_dir / p["filename"]).exists():
            storage.delete(f"output/people/{p['filename']}")
    _append_to_manifest(changed_keys)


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

    table_name = os.environ.get("CACHE_TABLE", "dev-wwii-api-cache")
    region = os.environ.get("AWS_REGION", "us-east-1")
    table = get_dynamo_table(table_name, region=region)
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
    """Search entities by partial name match. Returns top 10 matches."""
    prefix = ENTITY_PREFIXES.get(entity_type)
    if not prefix:
        return _json_response(400, {"error": f"unknown entity type: {entity_type}"})
    query_lower = query.lower()
    matches = []
    try:
        files = storage.list_files(prefix, "*.json")
        for filepath in files:
            filename = filepath.split("/")[-1]
            if filename in (
                "index.json",
                "duplicate_report.json",
                "not_duplicates.json",
            ):
                continue
            name = filename.replace(".json", "").replace("_", " ")
            if query_lower in name.lower():
                matches.append({"name": name, "filename": filename})
                if len(matches) >= 10:
                    break
    except Exception as e:
        return _json_response(500, {"error": str(e)})
    return _json_response(200, {"matches": matches, "query": query})


def _assign_to_person(event, storage):
    """Merge a title-only entry into an existing named person."""
    body = json.loads(event.get("body", "{}"))
    source_file = body.get("source_file", "")
    target_file = body.get("target_file", "")
    entity_type = body.get("entity_type", "people")
    prefix = ENTITY_PREFIXES.get(entity_type)
    if not prefix or not source_file or not target_file:
        return _json_response(
            400, {"error": "missing source_file, target_file, or entity_type"}
        )
    try:
        source = storage.read_json(f"{prefix}/{source_file}")
        target = storage.read_json(f"{prefix}/{target_file}")
        source_mentions = source.get("event_mentions", [])
        target_mentions = target.get("event_mentions", [])
        aliases = target.get("aliases", []) or []
        source_name = source.get("name", "")
        if source_name and source_name not in aliases:
            aliases.append(source_name)
        target["aliases"] = aliases
        merge_mentions(target_mentions, source_mentions)
        target["event_mentions"] = target_mentions
        storage.write_json(f"{prefix}/{target_file}", target)
        storage.delete(f"{prefix}/{source_file}")
        _append_to_manifest([f"{prefix}/{target_file}"])
        _remove_entry_from_report(entity_type, source_file, storage)
        logger.info("Assigned %s → %s", source_file, target_file)
        return _json_response(
            200, {"result": "assigned", "source": source_file, "target": target_file}
        )
    except Exception as e:
        return _json_response(500, {"error": str(e)})


def _reclassify(event, storage):
    """Move an entity file from one category to another, transforming the schema."""
    body = json.loads(event.get("body", "{}"))
    source_type = body.get("entity_type")
    target_type = body.get("target_type")
    filename = body.get("filename", "")

    if not all([source_type, target_type, filename]) or source_type == target_type:
        return _json_response(400, {"error": "invalid reclassify request"})

    source_prefix = ENTITY_PREFIXES.get(source_type)
    target_prefix = ENTITY_PREFIXES.get(target_type)
    if not source_prefix or not target_prefix:
        return _json_response(400, {"error": "unknown entity type"})

    try:
        data = storage.read_json(f"{source_prefix}/{filename}")
    except Exception:
        # File already moved or deleted — clean up the report and return
        _remove_entry_from_report(source_type, filename, storage)
        return _json_response(200, {"result": "skipped", "reason": "file not found"})

    try:
        transformed = _transform_schema(data, source_type, target_type)
        storage.write_json(f"{target_prefix}/{filename}", transformed)
        storage.delete(f"{source_prefix}/{filename}")
        _append_to_manifest([f"{target_prefix}/{filename}"])
        logger.info("Reclassified %s from %s to %s", filename, source_type, target_type)
        # Remove any groups containing this file from the source report
        _remove_entry_from_report(source_type, filename, storage)
        return _json_response(
            200, {"result": "reclassified", "from": source_type, "to": target_type}
        )
    except Exception as e:
        return _json_response(500, {"error": str(e)})


def _transform_schema(data, source_type, target_type):
    """Transform entity data from one schema to another."""
    name = data.get("name", data.get("current_name", data.get("group_name", "")))
    mentions = data.get("event_mentions", [])
    lang = data.get("source_language", "English")

    if target_type == "groups":
        return {
            "GroupID": data.get(
                "GroupID", data.get("PersonID", data.get("PlaceID", ""))
            ),
            "name": name,
            "group_name": name,
            "group_type": "military_unit",
            "source_language": lang,
            "country_of_origin": data.get(
                "nationality", data.get("country_of_origin", "")
            ),
            "description": data.get(
                "biographical_details", data.get("description", "")
            ),
            "event_mentions": mentions,
        }
    elif target_type == "people":
        return {
            "PersonID": data.get(
                "PersonID", data.get("GroupID", data.get("PlaceID", ""))
            ),
            "name": name,
            "source_language": lang,
            "nationality": data.get("country_of_origin", data.get("nationality", "")),
            "event_mentions": mentions,
        }
    elif target_type == "places":
        return {
            "PlaceID": data.get(
                "PlaceID", data.get("PersonID", data.get("GroupID", ""))
            ),
            "current_name": name,
            "name": name,
            "source_language": lang,
            "geography_type": "other",
            "event_mentions": mentions,
        }
    elif target_type == "equipment":
        return {
            "EquipmentID": data.get(
                "EquipmentID",
                data.get("PersonID", data.get("GroupID", data.get("PlaceID", ""))),
            ),
            "common_name": name,
            "name": name,
            "category": "other",
            "country_of_origin": data.get(
                "nationality", data.get("country_of_origin", "")
            ),
            "event_mentions": mentions,
        }
    return data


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
            sim = SequenceMatcher(None, p1["name"].lower(), p2["name"].lower()).ratio()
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
    except Exception as e:
        logger.warning("Failed to add group to report %s: %s", report_path, e)


def _remove_entry_from_report(entity_type, filename, storage):
    """Remove a reclassified entry from all groups in the duplicate report."""
    report_path = _report_path(entity_type)
    try:
        report = storage.read_json(report_path)
        groups = report.get("duplicates", report.get("related", []))
        updated = []
        for g in groups:
            people = g.get("people", g.get("groups", []))
            filtered = [p for p in people if p.get("filename") != filename]
            if len(filtered) == len(people):
                updated.append(g)  # entry wasn't in this group
            elif len(filtered) >= 1:
                g["people"] = filtered
                updated.append(g)  # keep for further reclassification
            # else: empty group, drop it
        report["duplicates"] = updated
        report["duplicate_groups"] = len(updated)
        storage.write_json(report_path, report)
    except Exception as e:
        logger.warning("Failed to update report after reclassify: %s", e)


def _sort_groups(groups):
    """Sort groups same as UI display — alphabetically by longest name."""
    for g in groups:
        people = g.get("people", g.get("groups", []))
        people.sort(key=lambda p: p.get("name", "").lower())
    groups.sort(
        key=lambda g: max(
            (p.get("name", "") for p in g.get("people", g.get("groups", [{}]))),
            key=len,
            default="",
        ).lower()
    )
    return groups


def _record_reviewed(entity_type: str, people: list) -> None:
    """Store reviewed_at timestamp for all pairs in a group (suppresses on next run)."""
    import time

    table_name = os.environ.get("CACHE_TABLE", "")
    if not table_name or len(people) < 2:
        return
    try:
        import boto3

        region = os.environ.get("AWS_REGION", "us-east-1")
        table = boto3.resource("dynamodb", region_name=region).Table(table_name)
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
    except Exception as e:
        logger.warning("Failed to record reviewed state: %s", e)


def _remove_group_from_report(entity_type, group_index, storage, group_people=None):
    """Remove a processed group from the duplicate report."""
    report_path = _report_path(entity_type)
    try:
        report = storage.read_json(report_path)
        groups = _sort_groups(report.get("duplicates", report.get("related", [])))
        removed = False
        if group_people:
            names = {p.get("filename", p.get("name", "")) for p in group_people}
            for i, g in enumerate(groups):
                g_names = {
                    p.get("filename", p.get("name", ""))
                    for p in g.get("people", g.get("groups", []))
                }
                if names & g_names:  # any filename overlap
                    groups.pop(i)
                    removed = True
                    break
        if not removed and 0 <= group_index < len(groups):
            groups.pop(group_index)
        report["duplicate_groups"] = len(groups)
        storage.write_json(report_path, report)
    except Exception as e:
        logger.warning("Failed to update report %s: %s", report_path, e)


def _get_status(storage):
    """Return review status — how many groups remaining."""
    try:
        status = storage.read_json(STATUS_KEY)
    except Exception:
        status = {"complete": False}

    totals = {}
    for entity, report_path in [
        ("people", "output/people/duplicate_report.json"),
        ("places", "output/places/duplicate_report.json"),
        ("groups", "output/people_groups/duplicate_report.json"),
        ("equipment", "output/equipment/duplicate_report.json"),
    ]:
        try:
            data = storage.read_json(report_path)
            items = data.get("duplicates", data.get("related", []))
            items = _dedupe_groups(items)
            totals[entity] = {
                "total": len(items),
                "reviewed": 0,
                "reviewed_indices": [],
            }
        except Exception:
            totals[entity] = {"total": 0, "reviewed": 0, "reviewed_indices": []}

    return _json_response(
        200,
        {"entities": totals, "complete": status.get("complete", False)},
    )


def _mark_complete(storage, config):
    """Mark dedup review as complete, allowing Phase 3 to proceed."""
    try:
        status = storage.read_json(STATUS_KEY)
    except Exception:
        status = {"reviewed": {}}
    status["complete"] = True
    storage.write_json(STATUS_KEY, status)

    # Publish to SNS to trigger Phase 3
    topic_arn = os.getenv("DEDUP_COMPLETE_TOPIC_ARN", "")
    if topic_arn:
        import boto3

        region = config.get("aws", {}).get("region", "us-east-1")
        sns = boto3.client("sns", region_name=region)
        sns.publish(TopicArn=topic_arn, Message=json.dumps({"dedup_complete": True}))

    return _json_response(200, {"result": "complete", "phase3_unblocked": True})


def _report_path(entity_type):
    paths = {
        "people": "output/people/duplicate_report.json",
        "places": "output/places/duplicate_report.json",
        "groups": "output/people_groups/duplicate_report.json",
        "equipment": "output/equipment/duplicate_report.json",
    }
    return paths.get(entity_type, "")


def _exclusion_path(entity_type):
    paths = {
        "people": "output/people/not_duplicates.json",
        "places": "output/places/not_duplicates.json",
        "groups": "output/people_groups/not_related.json",
        "equipment": "output/equipment/not_duplicates.json",
    }
    return paths.get(entity_type, "")


def _json_response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
        },
        "body": json.dumps(body),
    }


def _serve_ui():
    """Return the HTML review interface."""
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/html"},
        "body": _HTML_UI,
    }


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
<button class="btn btn-complete" id="complete-btn" onclick="markComplete()">Mark Review Complete &amp; Start Phase 3</button>
</div>
<script>
const API = window.location.pathname.replace(/\\/$/, '') + '/api';
let data = {}, reviewed = {}, currentTab = 'people';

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
      console.error('API error:', grResp.status, stResp.status);
      return;
    }
    const [gr, st] = await Promise.all([grResp.json(), stResp.json()]);
    data = gr;
    reviewed = {};
    for (const [k,v] of Object.entries(st.entities||{})) reviewed[k] = new Set(v.reviewed_indices||[]);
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
  bar.innerHTML = '';
  for (const [entity, info] of Object.entries(st.entities||{})) {
    bar.innerHTML += '<div class="status-card"><h3>'+entity+'</h3><div class="num">'+info.reviewed+'/'+info.total+'</div></div>';
  }
}

function renderTabs() {
  const bar = document.getElementById('tab-bar');
  bar.innerHTML = '';
  for (const entity of ['people','places','groups','equipment']) {
    const cls = entity===currentTab?'tab active':'tab';
    bar.innerHTML += '<button class="'+cls+'" onclick="switchTab(\\''+entity+'\\')">'+entity+' ('+(data[entity]||[]).length+')</button>';
  }
}

function switchTab(t) { currentTab=t; renderTabs(); renderGroups(); }

function renderGroups() {
  const el = document.getElementById('groups');
  const groups = data[currentTab] || [];
  if (!groups.length) { el.innerHTML='<p style="padding:20px;text-align:center;color:#9ca3af">No duplicates found</p>'; return; }
  el.innerHTML = groups.map((g,i) => {
    const done = (reviewed[currentTab]||new Set()).has(i);
    const people = g.people || g.groups || [];
    return '<div class="group-card'+(done?' done':'')+'"><div class="group-header"><div><span class="confidence">'+
      (g.confidence*100).toFixed(0)+'% match</span> <span class="reasons">'+
      (g.reasons||[]).join(', ')+'</span></div><div>#'+(i+1)+'</div></div>'+
      '<div class="person-row" style="font-size:11px;color:#9ca3af;padding:5px 20px"><div>Include &nbsp; Primary</div></div>'+
      people.map((p,j)=>'<div class="person-row"><div><input type="checkbox" class="include-cb" data-group="'+i+'" data-idx="'+j+'" checked title="Include in merge" onchange="syncInclude('+i+','+j+')"> <input type="radio" name="primary-'+i+'" value="'+j+'" class="radio-primary"'+(j===0?' checked':'')+' title="Merge target" onclick="ensureIncluded('+i+','+j+')">'+
        '<span class="person-name">'+p.name+'</span> <button class="btn-detail" onclick="toggleDetail('+i+','+j+',\\''+encodeURIComponent(p.filename||'')+'\\')">▶ Details</button></div><div class="person-file">'+
        (p.filename||p.PersonID||p.GroupID||'')+' <select class="reclassify-sel" id="recl-'+i+'-'+j+'"><option value="">Move to...</option><option value="people">people</option><option value="places">places</option><option value="groups">groups</option><option value="equipment">equipment</option></select><button class="btn-detail" onclick="reclassify('+i+','+j+',\\''+encodeURIComponent(p.filename||'')+'\\')">↗</button> <input type="text" class="assign-input" id="assign-'+i+'-'+j+'" placeholder="Assign to..." style="width:120px;font-size:11px;padding:1px 4px;border:1px solid #d1d5db;border-radius:4px;margin-left:4px"><button class="btn-detail" onclick="searchAndAssign('+i+','+j+',\\''+encodeURIComponent(p.filename||'')+'\\')">→</button><button class="btn-detail" onclick="renameFile('+i+','+j+',\\''+encodeURIComponent(p.filename||'')+'\\')">✎ Fix name</button></div></div><div class="detail-panel" id="detail-'+i+'-'+j+'" style="display:none;padding:5px 20px 10px 50px;background:#f9fafb;font-size:12px;overflow-x:auto"><pre>Loading...</pre></div>').join('')+
      '<div class="actions">'+
        (done?'<span style="color:#059669">✓ Reviewed</span>':
        (people.length>=2?'<button class="btn btn-merge" onclick="doAction('+i+',\\'merge\\')">Merge Selected</button>'+
        '<button class="btn btn-skip" onclick="doAction('+i+',\\'skip\\')">Skip</button>'+
        '<button class="btn btn-exclude" onclick="doAction('+i+',\\'exclude\\')">Not Duplicates</button>':
        '<button class="btn btn-skip" onclick="doAction('+i+',\\'skip\\')">Dismiss</button> <span style="color:#6b7280;font-size:13px">Use ↗ to reclassify</span>'))+
      '</div></div>';
  }).join('');
}

let processing = false;
// The queue survives a reload or a failed commit (localStorage): decisions are never lost.
let pendingActions = JSON.parse(localStorage.getItem('dedupPending') || '[]');
let lastSnapshots = [];
function saveQueue() { localStorage.setItem('dedupPending', JSON.stringify(pendingActions)); }

function queueAction(idx, action) {
  const primary = document.querySelector('input[name="primary-'+idx+'"]:checked');
  const excluded = [];
  document.querySelectorAll('.include-cb[data-group="'+idx+'"]').forEach(cb => {
    if (!cb.checked) excluded.push(parseInt(cb.dataset.idx));
  });
  const body = {action, entity_type:currentTab, group_filenames: (((data[currentTab]||[])[idx]||{}).people || ((data[currentTab]||[])[idx]||{}).groups || []).map(p=>p.filename), primary_index: primary?parseInt(primary.value):0, excluded_indices: excluded};
  pendingActions.push(body);
  saveQueue();
  // Mark group as queued visually
  const cards = document.querySelectorAll('.group-card');
  if (cards[idx]) { cards[idx].style.opacity = '0.5'; cards[idx].querySelector('.actions').innerHTML = '<span style="color:#2563eb">⏳ Queued: '+action+'</span> <button class="btn" style="background:#dc2626;color:#fff;padding:4px 10px;font-size:12px" onclick="unqueue('+pendingActions.length+')">✕</button>'; }
  updateCommitBar();
}

function unqueue(n) {
  pendingActions.splice(n-1, 1);
  saveQueue();
  renderGroups();
  updateCommitBar();
}

function updateCommitBar() {
  let bar = document.getElementById('commit-bar');
  if (!bar) { bar = document.createElement('div'); bar.id='commit-bar'; bar.style.cssText='position:sticky;bottom:0;background:#1f2937;color:#fff;padding:12px 20px;display:flex;justify-content:space-between;align-items:center;border-radius:8px;margin:10px 0'; document.querySelector('.container').appendChild(bar); }
  if (pendingActions.length === 0) { bar.style.display='none'; return; }
  bar.style.display='flex';
  bar.innerHTML = '<span>'+pendingActions.length+' action(s) queued</span><div><button class="btn" style="background:#6b7280;color:#fff;margin-right:8px" onclick="pendingActions=[];saveQueue();renderGroups();updateCommitBar()">Clear</button><button class="btn" style="background:#059669;color:#fff" onclick="commitAll()">Commit All</button></div>';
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
    bar.innerHTML = '<span>Committing '+(done+1)+'/'+total+'...</span>';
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
  bar.innerHTML = '<span>'+lastSnapshots.length+' merge(s) committed</span><button class="btn" style="background:#d97706;color:#fff" onclick="undoLast()">Undo Last</button>';
}

async function undoLast() {
  if (!lastSnapshots.length) return;
  const sid = lastSnapshots.pop();
  const resp = await fetch(API+'/undo', {method:'POST', body:JSON.stringify({snapshot_id:sid}), headers:{'Content-Type':'application/json'}, credentials:'include'});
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
  document.getElementById('complete-btn').disabled = true;
  await fetch(API+'/complete', {method:'POST', credentials:'include'});
  alert('Phase 3 unblocked!');
  processing = false;
}

async function searchAndAssign(groupIdx, personIdx, filename) {
  const input = document.getElementById('assign-'+groupIdx+'-'+personIdx);
  const query = input.value.trim();
  if (!query) { alert('Enter a partial name to search'); return; }
  if (processing) return;
  processing = true;
  try {
    const resp = await fetch(API+'/search/'+currentTab+'/'+encodeURIComponent(query), {credentials:'include'});
    const data = await resp.json();
    const matches = data.matches || [];
    if (!matches.length) { alert('No matches found for: '+query); return; }
    const names = matches.map((m,i) => (i+1)+'. '+m.name+' ('+m.filename+')').join('\\n');
    const choice = prompt('Select a match (enter number):\\n\\n'+names+'\\n\\nOr 0 to cancel:');
    if (!choice || choice === '0') return;
    const idx = parseInt(choice) - 1;
    if (idx < 0 || idx >= matches.length) { alert('Invalid selection'); return; }
    const target = matches[idx];
    const body = {source_file: decodeURIComponent(filename), target_file: target.filename, entity_type: currentTab};
    const assignResp = await fetch(API+'/assign', {method:'POST', body:JSON.stringify(body), headers:{'Content-Type':'application/json'}, credentials:'include'});
    const result = await assignResp.json();
    if (result.error) { alert(result.error); } else { alert('Assigned to: '+target.name); await load(); }
  } finally { processing = false; }
}

async function reclassify(groupIdx, personIdx, filename) {
  const sel = document.getElementById('recl-'+groupIdx+'-'+personIdx);
  const target = sel.value;
  if (!target || target === currentTab) { alert('Select a different category'); return; }
  if (processing) return;
  processing = true;
  try {
    const body = {entity_type: currentTab, target_type: target, filename: decodeURIComponent(filename)};
    const resp = await fetch(API+'/reclassify', {method:'POST', body:JSON.stringify(body), headers:{'Content-Type':'application/json'}, credentials:'include'});
    const data = await resp.json();
    if (data.error) { alert(data.error); } else { await load(); }
  } finally { processing = false; }
}

async function renameFile(groupIdx, personIdx, filename) {
  if (processing) return;
  if (!confirm('Rename file to match its JSON name field?')) return;
  processing = true;
  try {
    const body = {entity_type: currentTab, filename: decodeURIComponent(filename)};
    const resp = await fetch(API+'/rename', {method:'POST', body:JSON.stringify(body), headers:{'Content-Type':'application/json'}, credentials:'include'});
    const data = await resp.json();
    if (data.error) { alert(data.error); } else if (data.result === 'unchanged') { alert('Filename already matches content'); } else if (data.result === 'fixed_index') { alert('Fixed stale index entries for: '+(data['new']||'?')); await load(); } else { alert('Renamed: '+(data.old||'?')+' → '+(data['new']||'?')); await load(); }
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

async function toggleDetail(groupIdx, personIdx, filename) {
  const panel = document.getElementById('detail-'+groupIdx+'-'+personIdx);
  if (panel.style.display === 'none') {
    panel.style.display = 'block';
    if (panel.querySelector('pre').textContent === 'Loading...') {
      try {
        const resp = await fetch(API+'/detail/'+currentTab+'/'+filename, {credentials:'include'});
        const data = await resp.json();
        if (data._deleted) {
          panel.querySelector('pre').textContent = '⚠ File deleted (already merged)';
          const cb = document.querySelector('.include-cb[data-group="'+groupIdx+'"][data-idx="'+personIdx+'"]');
          if (cb) cb.checked = false;
          const row = panel.previousElementSibling;
          if (row) { row.style.opacity = '0.4'; row.style.textDecoration = 'line-through'; }
        } else {
          panel.querySelector('pre').textContent = JSON.stringify(data, null, 2);
        }
      } catch(e) {
        panel.querySelector('pre').textContent = 'Error loading: '+e.message;
      }
    }
  } else {
    panel.style.display = 'none';
  }
}

load().then(updateCommitBar);  // show a queue restored from localStorage
</script>
</body>
</html>"""

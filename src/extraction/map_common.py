"""Shared Map-record builders — the single home for the fields common to EVERY map source.

Step 2 of the maps refactor (consolidation): the source-document (`maps.py`), curated-external
(`external_maps.py`) and web-search (`openserp_maps.py`) builders each hand-wrote the SAME ~18
common Map fields (MapID, title, Event/Place/Date links, local_path, extracted_date, map_type,
storage_backend, ...). That is genuine copy-paste. This module owns the common skeleton; each
source-specific builder calls it and MERGES only its own fields (source_book/figure for the
source-document map; license/creator/external_source for the external/web maps). No behavior
change — the emitted keys/values are identical to the former inline dicts.
"""

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

from src.utils.clock import utc_now_iso_z
from src.utils.ids import new_ulid
from src.utils.observe import observe, observe_warn, observe_warn_counted  # noqa: E402


def base_map_record(
    *,
    map_id: str,
    map_title: Optional[str],
    description: Optional[str],
    map_type: Optional[str],
    source_url: Optional[str],
    local_path: Optional[str],
    local_image_path: Optional[str],
    file_format: Optional[str],
    storage_backend: str,
    event_id: Optional[str] = None,
    event_name: Optional[str] = None,
    sub_event_id: Optional[str] = None,
    sub_event_name: Optional[str] = None,
    place_name: Optional[str] = None,
    place_id: Optional[str] = None,
    date: Optional[str] = None,
    date_id: Optional[str] = None,
    people_group_id: Optional[str] = None,
    people_group_name: Optional[str] = None,
) -> Dict[str, Any]:
    """The fields common to every Map record, regardless of source. Source-specific builders merge
    their own keys onto this (``{**base_map_record(...), "license": ...}``)."""
    return {
        "MapID": map_id,
        "map_title": map_title,
        "description": description,
        "map_type": map_type,
        "source_url": source_url,
        "local_path": local_path,
        "local_image_path": local_image_path,
        "file_format": file_format,
        "storage_backend": storage_backend,
        "EventID": event_id,
        "Event_Name": event_name,
        "Sub_eventID": sub_event_id,
        "Sub_event_Name": sub_event_name,
        "place_name": place_name,
        "PlaceID": place_id,
        "date": date,
        "DateID": date_id,
        "PeopleGroupID": people_group_id,
        "PeopleGroup_Name": people_group_name,
        "is_map": None,
        "map_vision_checked_at": None,
        "extracted_date": utc_now_iso_z(),
    }


def external_map_fields(
    *,
    external_source: Optional[str],
    external_source_url: Optional[str],
    archive_id: Optional[str] = None,
    license_: Optional[str] = None,
    license_url: Optional[str] = None,
    date_created: Optional[str] = None,
    creator: Optional[str] = None,
    found_via: Optional[str] = None,
    found_date: Optional[str] = None,
) -> Dict[str, Any]:
    """The fields shared by the EXTERNAL map sources (curated `external_maps` + web `openserp_maps`),
    which were identical copy-paste between them."""
    return {
        "external_source": external_source,
        "external_source_url": external_source_url,
        "archive_id": archive_id,
        "license": license_,
        "license_url": license_url,
        "date_created": date_created,
        "creator": creator,
        "found_via": found_via,
        "found_date": found_date,
    }


def _dedup_references(existing: list, incoming: list) -> tuple:
    """Merge incoming reference footprints into existing, deduping by (book, paragraph_number,
    the paragraph's text, else its Sub_eventID) and, when both name one, the chapter. Returns
    (merged_list, num_added). The text, not the sub-event, names a paragraph: ``map_provenance``
    later adds the sub-event and chapter to a stored reference, and a chapter's next read of the
    same paragraph (which may not name its chapter) must still be that reference. Paragraph
    numbers restart in every chapter, so the same text in two named chapters is two references.
    """
    from src.extraction.map_provenance import text_key

    def _key(r: Dict[str, Any]) -> tuple:
        return (
            r.get("book") or r.get("source_book") or "",
            r.get("paragraph_number"),
            text_key(r.get("text"))
            or r.get("Sub_eventID")
            or r.get("sub_event_id")
            or "",
        )

    seen: Dict[tuple, set] = {}
    for r in existing:
        seen.setdefault(_key(r), set()).add(r.get("chapter"))

    def _known(r: Dict[str, Any]) -> bool:
        chapters = seen.get(_key(r), set())
        chapter = r.get("chapter")
        return bool(chapters) and (
            chapter is None or None in chapters or chapter in chapters
        )

    added = 0
    merged = list(existing)
    for r in incoming or []:
        if not _known(r):
            merged.append(r)
            seen.setdefault(_key(r), set()).add(r.get("chapter"))
            added += 1
    return merged, added


def find_or_create_map_by_url(
    *,
    url: str,
    maps_dir: Path,
    url_index: Dict[str, str],
    references: list,
    build_record,
) -> Optional[Path]:
    """URL-keyed find-or-create for a Map (cross-chapter shared maps — roman-numeral campaign
    foldouts are referenced from many chapters/books). Identity = the map URL.

    - EXISTING (url in url_index): APPEND the new chapter's reference footprint to the existing
      record's ``references[]`` (deduped), rewrite it, OBSERV maps.shared_appended. No duplicate.
    - NEW: ``build_record(map_id)`` must return the full record dict; mint the MapID, write it,
      register url -> filename, OBSERV maps.created.

    Returns the map file path (or None on a contained-path failure). Never raises into extraction.
    """
    from src.utils.file_lock import write_json_with_lock  # noqa: F401 (used by helpers)

    key = (url or "").strip()
    if not key:
        return None
    if key in url_index:
        return _append_shared_map(key, maps_dir, url_index, references)
    return _create_new_map(key, maps_dir, url_index, references, build_record)


def _append_shared_map(
    key: str, maps_dir: Path, url_index: Dict[str, str], references: list
) -> Optional[Path]:
    """EXISTING map: append this chapter's footprint to the shared record (deduped). Containment on
    READ too (defense-in-depth) — a crafted index value (if ever rehydrated from untrusted input)
    is refused, not path-joined blindly."""
    from src.extraction.batch_parallel import _contained_entity_path
    from src.utils.file_lock import locked_json
    from src.utils.stop_cause import RecordCorrupt

    existing_file = _contained_entity_path(maps_dir, Path(url_index[key]).name)
    if existing_file is None:
        observe(
            "maps",
            "shared_path_unsafe",
            status="warn",
            url=key[:120],
            value=str(url_index[key])[:120],
        )
        return None
    try:
        # read-modify-write under ONE lock: a concurrent chapter's footprint (or a vision answer
        # stored on the record) is merged, never overwritten by a stale snapshot
        with locked_json(existing_file) as (rec, save):
            merged, added = _dedup_references(rec.get("references") or [], references)
            if added:
                rec["references"] = merged
                if not save(rec):  # refused: locked_json alerted update_refused
                    return None
    except RecordCorrupt as e:
        # locked_json already alerted (report_corrupt); the record is left as it is
        observe(
            "maps",
            "shared_read_failed",
            status="warn",
            url=key[:120],
            file=url_index[key],
            reason=type(e).__name__,
        )
        return existing_file
    if added:
        observe(
            "maps",
            "shared_appended",
            status="ok",
            url=key[:120],
            map_id=rec.get("MapID"),
            refs_added=added,
        )
    return existing_file


def remove_orphan_image(record: Dict[str, Any]) -> None:
    """Delete the image downloaded for a Map record that was refused (it has no record to cite it)."""
    path = record.get("local_image_path")
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError as e:
        observe_warn_counted(
            "maps",
            "orphan_image_delete_failed",
            key=(type(e).__name__,),
            file=Path(path).name,
            note="a refused Map record left its downloaded image behind; delete the file by hand",
        )


def _create_new_map(
    key: str, maps_dir: Path, url_index: Dict[str, str], references: list, build_record
) -> Optional[Path]:
    """NEW map: mint MapID, build + write the record, register url -> filename. Path-traversal safe
    (server-minted ULID filename + contained path)."""
    from src.extraction.batch_parallel import (
        _contained_entity_path,
        _safe_entity_filename,
    )
    from src.utils.file_lock import write_json_with_lock

    map_id = new_ulid()
    record = build_record(map_id)
    record.setdefault("references", references or [])
    filename = _safe_entity_filename(f"{map_id}.json", f"map_{map_id[:12]}")
    map_file = _contained_entity_path(maps_dir, filename)
    if map_file is None:
        observe_warn("maps", "create_path_unsafe", url=key[:120])
        return None
    if not write_json_with_lock(map_file, record, entity="maps"):
        # refused by the schema guard (central update_refused alert): the map is not registered, and
        # the image downloaded for it is an orphan
        remove_orphan_image(record)
        return None
    url_index[key] = map_file.name
    observe(
        "maps",
        "created",
        status="ok",
        url=key[:120],
        map_id=map_id,
        refs=len(references or []),
    )
    return map_file


# Default map-type vocabulary (source-agnostic; config may override via classify_map_type's keywords).
# Keyed broad->specific; first match wins. Deterministic keyword classification (no LLM).
_MAP_TYPE_VOCAB = {
    "situation": ("situation", "disposition", "front line", "the front"),
    "operational": (
        "operation",
        "campaign",
        "advance",
        "offensive",
        "assault",
        "landing",
    ),
    "tactical": ("tactical", "sector", "beach", "bridgehead", "crossing"),
    "strategic": ("strategic", "theater", "theatre", "overview", "europe"),
    "terrain": ("terrain", "relief", "topograph", "elevation"),
}


def classify_map_type(title: str, context: str = "") -> Optional[str]:
    """Deterministic map-type classification from the title/context text (no LLM). Source-agnostic
    keyword vocab; returns the first matching type or None (unknown is honest, not guessed).
    """
    text = f"{title or ''} {context or ''}".lower()
    for map_type, terms in _MAP_TYPE_VOCAB.items():
        if any(t in text for t in terms):
            return map_type
    return None


def download_map_image(
    url: str,
    map_id: str,
    files_dir: Path,
    allowed_exts: Optional[tuple] = None,
) -> tuple:
    """SSRF-safe download of a map image to ``files_dir/{map_id}.{ext}`` (reuses the central
    images.fetch_image_bytes gate; the file is written atomically, so a crash never leaves a
    truncated image). ``allowed_exts``: when given, any other extension is saved as ``jpg``.
    Returns (local_image_path|None, file_format|None). Fail-safe: a blocked/non-image/failed
    download or write returns (None, None) with a loud OBSERV, never raises.
    """
    from src.extraction.images import fetch_image_bytes

    try:
        body, ext = fetch_image_bytes(url)
    except Exception as e:  # noqa: BLE001 - download failure is loud, not fatal
        observe(
            "maps",
            "download_failed",
            status="warn",
            url=(url or "")[:120],
            reason=type(e).__name__,
        )
        return None, None
    if not body:
        observe_warn(
            "maps",
            "download_blocked",
            url=(url or "")[:120],
            note="non-image or blocked; the URL was not used",
        )
        return None, None
    ext = (ext or "jpg").lstrip(".")
    if allowed_exts is not None and ext not in allowed_exts:
        ext = "jpg"
    out = _save_image(url, map_id, files_dir, ext, body)
    return (str(out), ext) if out else (None, None)


def _save_image(url: str, map_id: str, files_dir: Path, ext: str, body: bytes):
    """Write the image atomically inside ``files_dir``; the path, or None (alerted)."""
    from src.extraction.batch_parallel import _contained_entity_path
    from src.utils.file_lock import atomic_write_bytes

    try:
        files_dir.mkdir(parents=True, exist_ok=True)
        out = _contained_entity_path(files_dir, f"{map_id}.{ext}")
        if out is None:
            observe_warn("maps", "download_path_unsafe", map_id=map_id)
            return None
        atomic_write_bytes(out, body)
        return out
    except OSError as e:
        observe_warn(
            "maps",
            "download_write_failed",
            url=(url or "")[:120],
            map_id=map_id,
            error=type(e).__name__,
            note="the map image could not be saved; check disk space and permissions, then re-run",
        )
        return None


def _sub_event_ids(references: list) -> set:
    """Collect the Sub_eventIDs from a map's reference footprint (Step 1 captures them)."""
    out = set()
    for r in references or []:
        sid = r.get("Sub_eventID") or r.get("sub_event_id")
        if sid:
            out.add(sid)
    return out


# (entity dir, id_field, name_field) -> (index signature, {Sub_eventID: {entity id: name}}).
# Built once per directory per run, not once per map; rebuilt when the directory signature changes
# (see _directory_signature). Entries are (signature, index, last checked, monotonic).
_SUBEVENT_INDEX_CACHE: Dict[tuple, tuple] = {}
_SUBEVENT_INDEX_LOCK = threading.Lock()


def reset_subevent_index_cache() -> None:
    """Forget the cached sub-event -> entity indexes (a new run, or a test)."""
    with _SUBEVENT_INDEX_LOCK:
        _SUBEVENT_INDEX_CACHE.clear()


def _index_unreadable(entity_dir: Path, exc: Exception) -> None:
    observe_warn_counted(
        "maps",
        "link_index_unreadable",
        key=(entity_dir.name, type(exc).__name__),
        note=f"the {entity_dir.name} index.json is unreadable, so maps get no {entity_dir.name} "
        "link this run; repair or restore it and re-run the map link step",
        directory=entity_dir.name,
        error=type(exc).__name__,
    )


def _build_subevent_index(
    entity_dir: Path, index_path: Path, id_field: str, name_field: str
) -> Dict[str, Dict[str, Any]]:
    """{Sub_eventID: {entity id: name}} over every entity the directory's index.json lists."""
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
        files = list(index.values())
    except (OSError, ValueError, AttributeError) as e:
        _index_unreadable(entity_dir, e)
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for fname in files:
        rec = _read_entity(entity_dir, fname)
        if not rec:
            continue
        ent_id = rec.get(id_field)
        if not ent_id:
            continue
        for m in rec.get("event_mentions") or []:
            sid = m.get("Sub_eventID") if isinstance(m, dict) else None
            if sid:
                out.setdefault(sid, {})[ent_id] = rec.get(name_field)
    return out


def _read_entity(entity_dir: Path, fname: Any) -> Optional[Dict[str, Any]]:
    """One entity record named by an index value, or None (missing, refused or unreadable)."""
    from src.extraction.batch_parallel import _contained_entity_path

    # Containment + basename strip: a poisoned index value (traversal/absolute/symlink-escape)
    # is refused, not followed.
    f = _contained_entity_path(entity_dir, Path(str(fname)).name)
    if f is None or not f.exists():
        return None
    try:
        rec = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        _index_unreadable(entity_dir, e)
        return None
    return rec if isinstance(rec, dict) else None


# The directory signature (a stat of every entity file) is re-checked at most this often per
# directory: new event_mentions written to an existing entity file during a long run are picked up
# within this many seconds, while a batch of maps costs one scan, not one per map. The cache is
# per process, so a new phase run (a new process) always starts empty.
_SIGNATURE_RECHECK_SECONDS = 30.0


def _directory_signature(entity_dir: Path, index_path: Path) -> Optional[tuple]:
    """(index.json mtime/size, entity file count, max entity mtime): changes when an entity file
    is added, removed or rewritten in place. None when there is no index.json."""
    try:
        st = index_path.stat()
        newest, count = 0, 0
        with os.scandir(entity_dir) as it:
            for entry in it:
                if entry.name.endswith(".json") and entry.name != "index.json":
                    count += 1
                    try:
                        newest = max(newest, entry.stat().st_mtime_ns)
                    except FileNotFoundError:
                        continue  # removed mid-scan (a merge): the count still changes
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, count, newest)


def _subevent_index(
    entity_dir: Path, id_field: str, name_field: str
) -> Dict[str, Dict[str, Any]]:
    """The cached sub-event -> entity index of one entity directory ({} when it has none)."""
    index_path = entity_dir / "index.json"
    key = (str(entity_dir), id_field, name_field)
    with _SUBEVENT_INDEX_LOCK:
        hit = _SUBEVENT_INDEX_CACHE.get(key)
        if hit and time.monotonic() - hit[2] < _SIGNATURE_RECHECK_SECONDS:
            return hit[1]
    sig = _directory_signature(entity_dir, index_path)
    if sig is None:
        return {}
    if hit and hit[0] == sig:
        built = hit[1]
    else:
        built = _build_subevent_index(entity_dir, index_path, id_field, name_field)
    with _SUBEVENT_INDEX_LOCK:
        _SUBEVENT_INDEX_CACHE[key] = (sig, built, time.monotonic())
    return built


def _named_among(cands: Dict[str, Any], names: list) -> Dict[str, Any]:
    """The candidates whose name is one of ``names`` (case-insensitive)."""
    wanted = {str(n).strip().lower() for n in names if n}
    return {
        i: n
        for i, n in cands.items()
        if isinstance(n, str) and n.strip().lower() in wanted
    }


def _resolve_entity_for_subevents(
    entity_dir: Path,
    sub_event_ids: set,
    id_field: str,
    name_field: str,
    prefer_names: Optional[list] = None,
) -> tuple:
    """The entity whose event_mentions share the map's sub-events: (entity_id, name), or
    (None, None). Linked only when exactly ONE entity matches; several are ambiguous and counted
    (never the first one found). ``prefer_names`` (the places/names the map itself depicts) narrows
    several candidates to the one whose name is among them. Generic over places/dates/people_groups.
    Read-only; the directory is indexed once per run (``_subevent_index``)."""
    if not sub_event_ids:
        return None, None
    by_sub = _subevent_index(entity_dir, id_field, name_field)
    cands: Dict[str, Any] = {}
    for sid in sub_event_ids:
        cands.update(by_sub.get(sid, {}))
    if len(cands) > 1 and prefer_names:
        cands = _named_among(cands, prefer_names)
    if len(cands) > 1:
        observe_warn_counted(
            "maps",
            "link_ambiguous",
            key=(entity_dir.name,),
            note=f"several {entity_dir.name} share this map's sub-events and the map names none "
            "of them as depicted, so no link was stamped; link it by hand or read the map's "
            "depicted places (map vision) and re-run the map link step",
            directory=entity_dir.name,
            candidates=len(cands),
        )
        return None, None
    if not cands:
        return None, None
    ((ent_id, name),) = cands.items()
    return ent_id, name


def _depicted_places(record: Dict[str, Any]) -> list:
    """The place names the map itself depicts (map vision ``depicted.places``), else []."""
    depicted = record.get("depicted")
    places = depicted.get("places") if isinstance(depicted, dict) else None
    return [p for p in places if isinstance(p, str)] if isinstance(places, list) else []


def link_map_entities(
    record: Dict[str, Any],
    output_root: Path,
) -> None:
    """Step 5c-i - stamp Place/Date/Organization links onto a Map record from its reference-footprint
    sub-events (deterministic, no Grok). Mutates `record` in place. Only fills a link that is
    currently empty (idempotent on re-run), and only when ONE entity matches the footprint (or the
    map's own depicted places pick one); ambiguous matches are counted, not guessed. OBSERV
    maps.linked with the dimensions resolved.
    """
    sids = _sub_event_ids(record.get("references") or [])
    if not sids:
        return
    linked = []
    if not record.get("PlaceID"):
        pid, pname = _resolve_entity_for_subevents(
            output_root / "places",
            sids,
            "PlaceID",
            "current_name",
            prefer_names=_depicted_places(record),
        )
        if pid:
            record["PlaceID"], record["place_name"] = pid, pname
            linked.append("place")
    if not record.get("DateID"):
        did, dname = _resolve_entity_for_subevents(
            output_root / "dates", sids, "DateID", "date_start"
        )
        if did:
            record["DateID"], record["date"] = did, dname
            linked.append("date")
    if not record.get("PeopleGroupID"):
        gid, gname = _resolve_entity_for_subevents(
            output_root / "people_groups", sids, "GroupID", "group_name"
        )
        if gid:
            record["PeopleGroupID"], record["PeopleGroup_Name"] = gid, gname
            linked.append("organization")
    if linked:
        observe(
            "maps",
            "linked",
            status="ok",
            map_id=record.get("MapID"),
            dims=",".join(linked),
        )


# --- Tiered map classification + idempotent Grok-vision backstop (5c-ii) --------------------------
# The deterministic tier comes from the ONE shared classifier (src/extraction/media_classify):
# ibiblio URL paths decide map/not-map; every other host is AMBIGUOUS and falls back to the
# Grok-vision "is this an image of a map?" classifier (prompts/map_vision STEP-1). The vision call
# is IDEMPOTENT: it runs ONLY when the record has no map_vision_checked_at; a re-run never
# re-submits an already-classified image (the don't-resubmit-maps-to-Grok TODO).


def classify_image_tier(name: str, url: str) -> str:
    """Deterministic tier: 'map' (tier 1), 'not_map' (tier 2), or 'ambiguous' (tier 3 -> vision)."""
    from src.extraction.media_classify import classify_media

    kind = classify_media(name, url).kind
    return {"map": "map", "image": "not_map"}.get(kind, "ambiguous")


def _record_tier(record: Dict[str, Any]) -> str:
    """The deterministic tier of a Map record (``classify_image_tier`` on its name and URL)."""
    return classify_image_tier(
        str(
            record.get("common_name")
            or record.get("map_title")
            or record.get("figure_number")
            or ""
        ),
        str(record.get("source_url") or ""),
    )


def needs_vision_image(record: Dict[str, Any]) -> bool:
    """True when ``maybe_vision_classify_map`` still owes this map its tier-3 vision check (no
    verdict yet, and its name and URL are ambiguous): the ONLY case in which an existing map's
    image file is read. Phase 3 downloads just these binaries (ecs_entrypoint)."""
    return (
        not record.get("map_vision_checked_at") and _record_tier(record) == "ambiguous"
    )


def maybe_vision_classify_map(
    record: Dict[str, Any], image_bytes_loader, grok_client
) -> None:
    """Set record['is_map'] via the tier model, using the Grok-vision backstop ONLY for AMBIGUOUS
    images and ONLY once (idempotent). Mutates record in place. image_bytes_loader() -> bytes|None
    is called lazily (only for the tier-3 vision path). Fail-safe; never raises into the phase.
    """

    if record.get("map_vision_checked_at"):
        return  # already classified -> never re-submit (don't-resubmit guarantee)
    tier = _record_tier(record)
    if tier == "map":
        record["is_map"] = True
        observe(
            "maps",
            "tier",
            status="ok",
            map_id=record.get("MapID"),
            tier="1",
            is_map="true",
        )
        return
    if tier == "not_map":
        record["is_map"] = False
        observe(
            "maps",
            "tier",
            status="ok",
            map_id=record.get("MapID"),
            tier="2",
            is_map="false",
        )
        return
    # Tier 3 — ambiguous: the Grok-vision backstop. Stamp checked_at ONLY when vision DECIDED — no
    # image yet / vision error / 'unknown' leaves it UNSET so a later pass re-classifies it (the
    # backstop must never silently self-disable, nor record a failed call as a verdict).
    vision_ran = _vision_classify_ambiguous(record, image_bytes_loader, grok_client)
    if vision_ran:
        record["map_vision_checked_at"] = utc_now_iso_z()


def _vision_classify_ambiguous(
    record: Dict[str, Any], image_bytes_loader, grok_client
) -> bool:
    """Tier-3 Grok-vision 'is this an image of a map?' via the shared media_classify.vision_is_map.
    Returns True iff vision DECIDED (is_map set) — the caller stamps map_vision_checked_at only
    then. No image, no client, a vision error or an 'unknown' answer returns False: is_map stays
    unset and the record stays re-classifiable on the next run (deferred, never silently dropped),
    with a loud OBSERV line.
    """
    try:
        body = image_bytes_loader()
    except Exception as e:  # noqa: BLE001
        body = None
        observe(
            "maps",
            "vision_load_failed",
            status="warn",
            map_id=record.get("MapID"),
            reason=type(e).__name__,
        )
    if not body:
        observe(
            "maps",
            "vision_skipped",
            status="warn",
            map_id=record.get("MapID"),
            reason="no_image",
        )
        return False  # no image -> NOT attempted; stays re-classifiable on a later pass
    from src.extraction.media_classify import vision_is_map

    is_map, caption = vision_is_map(
        body,
        {
            "alt_text": str(record.get("map_title") or record.get("common_name") or ""),
            "place_name": str(record.get("place_name") or ""),
            "date": str(record.get("date") or ""),
            "sub_event_name": str(
                record.get("PeopleGroup_Name") or record.get("Event_Name") or ""
            ),
        },
        grok_client,
    )
    if is_map is None:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "maps",
            "vision_undecided",
            key=(getattr(caption, "method", "not_attempted"),),
            note=(
                "map vision could not classify; these maps stay unclassified and are retried "
                "next run — check XAI_API_KEY / Grok errors in this task's log"
            ),
            map_id=record.get("MapID"),
        )
        return False
    record["is_map"] = is_map
    observe(
        "maps",
        "tier",
        status="ok",
        map_id=record.get("MapID"),
        tier="3",
        is_map=is_map,
    )
    return True

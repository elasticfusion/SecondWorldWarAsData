"""Who checks a map URL before it becomes a map record (D17, owner 2026-11-25).

* **human-submitted** (the curated ``external_maps.yaml``, Phase 2): trusted - imported as it is.
* **Wikipedia / Wikimedia** (``external_maps.trusted_hosts``): trusted - imported once Grok has said
  it is a map of the place (the relevance and licence checks every web find gets), when the image
  is on a trusted host too.
* **OpenSERP**: Grok-validated (vision relevance + licence), then human-validated.
* **Grok search**: re-checked by Grok as a separate job (a vision request on the image itself),
  then human-evaluated.

A find that needs a person is queued as a ``map-find`` review item carrying the map record it
would become (``map_draft``) and the checksum of the image Grok looked at (``image_sha256``); it is
never judged by Grok again (``seen``). Phase 3 turns an approved one into its record
(``apply_approved``) only with that same image. Every record says how it was trusted
(``found_trust``: the basis, the finder, the review event that approved it).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Set
from urllib.parse import urlparse

from src.utils.hashing import sha256_file, sha256_hex
from src.utils.observe import observe, observe_error, observe_warn

logger = logging.getLogger(__name__)

PROVIDER = "map-find"
HUMAN_SUBMITTED, TRUSTED_HOST, HUMAN_REVIEWED = (
    "human_submitted",
    "trusted_host",
    "human_reviewed",
)
OPENSERP, GROK, CURATED = "openserp", "grok_search", "external_maps_yaml"
DEFAULT_TRUSTED_HOSTS = ("wikipedia.org", "wikimedia.org")
_FORMATS = {"jpg", "jpeg", "png", "tif", "tiff", "gif", "pdf"}
_MAX_URL = (
    500  # a review item keeps text fields to 500 characters (find_queue._clean_value)
)


class Refused(Exception):
    """A map find that is not queued (said where it is raised)."""


def trusted_hosts(ext_config: Optional[Dict[str, Any]]) -> Sequence[str]:
    """The map hosts that are trusted (config ``external_maps.trusted_hosts``, else Wikipedia and
    Wikimedia). An entry that is not a domain (no dot, a leading dot) is said and ignored.
    """
    hosts = (ext_config or {}).get("trusted_hosts")
    if not isinstance(hosts, list):
        return DEFAULT_TRUSTED_HOSTS
    out = []
    for h in hosts:
        text = str(h).strip().lower()
        if "." in text and not text.startswith(".") and not text.endswith("."):
            out.append(text)
        else:
            observe_warn(
                "map_finds",
                "trusted_host_ignored",
                entry=text[:60],
                note="not a domain; fix external_maps.trusted_hosts in config.yaml",
            )
    return tuple(out)


def is_trusted_host(url: Any, hosts: Sequence[str]) -> bool:
    """``url`` is https (default port) on a trusted host or one of its subdomains."""
    try:
        parts = urlparse(str(url or ""))
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "https"
        and port in (None, 443)
        and any(host == h or host.endswith("." + h) for h in hosts)
    )


def trust(basis: str, finder: str, review_event_id: Optional[str] = None) -> Dict:
    """The ``found_trust`` a map record carries (its provenance: why it may be used)."""
    return {"basis": basis, "finder": finder, "review_event_id": review_event_id}


def _origin(place_data: Dict[str, Any], query: str = "") -> Any:
    from src.utils import find_queue

    return find_queue.entity_origin("place", place_data, query)


def can_queue(place_data: Dict[str, Any], url: str) -> bool:
    """A find of this place may be queued for a person (checked BEFORE any Grok request): the place
    has an id, the URL fits a review item, and it is not queued already (pending or decided).
    """
    from src.utils import find_queue

    if len(url or "") > _MAX_URL:
        observe(
            "map_finds",
            "url_too_long",
            status="ok",
            len=len(url or ""),
            note="not queued",
        )
        return False
    origin = _origin(place_data)  # a place with no id is said by entity_origin
    return origin is not None and not find_queue.already_queued(PROVIDER, url, origin)


def image_sha256(
    image_url: Optional[str], data: Optional[bytes] = None
) -> Optional[str]:
    """The checksum of the image Grok looked at (``data``, else fetched through the SSRF-safe image
    fetch). None when there is no image to pin."""
    if data is None and image_url:
        from src.extraction.images import fetch_image_bytes

        data, _ext = fetch_image_bytes(image_url)
    return sha256_hex(data) if data else None


def queue(
    place_data: Dict[str, Any],
    url: str,
    draft: Dict[str, Any],
    finder: str,
    image_url: Optional[str],
    sha256: Optional[str],
    reason: str = "",
) -> str:
    """Queue a map find for a person, with the record it becomes and its image's checksum. Returns
    the ``find_queue`` status; raises ``find_queue.FindNotStored`` when it could not be stored (the
    place is searched again next run) and ``Refused`` when there is no image to pin."""
    from src.utils import find_queue

    if not sha256:
        raise Refused("the image could not be fetched to pin it")
    origin = _origin(place_data, str(draft.get("map_title") or ""))
    if origin is None:
        return find_queue.REFUSED  # said by entity_origin
    status = find_queue.enqueue_find(
        provider=PROVIDER,
        url=url,
        verdict=find_queue.RELEVANT,
        origin=origin,
        summary=f"Map of {draft.get('place_name') or '?'}: {draft.get('map_title') or ''} "
        f"({finder}) {reason}".strip(),
        params={
            "finder": finder,
            "image_url": image_url,
            "image_sha256": sha256,
            "map_draft": draft,
        },
    )
    observe(
        "map_finds",
        "queued",
        status="warn" if status == find_queue.FAILED else "ok",
        queue_status=status,
        finder=finder,
        url=find_queue.clean_for_log(url),
    )
    if status == find_queue.FAILED:
        raise find_queue.FindNotStored(find_queue.clean_for_log(url))
    return status


def finished(
    draft: Dict[str, Any],
    found: Dict[str, Any],
    image_url: Optional[str],
    image_storage_path: Optional[str],
    timeouts: Sequence[int] = (10, 30),
    sha256: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """The record a draft becomes: its own paths (never the draft's), its trust (``found``), and -
    when images are kept - the image Grok approved (``image_url``), which must be the one pinned
    (``sha256``). None when it cannot be finished now (the image could not be fetched, or it is not
    the approved one): said, and tried again next run."""
    record = {
        **draft,
        "local_path": f"output/external_maps/{draft['MapID']}.json",
        "local_image_path": None,
        "file_format": None,
        "found_trust": found,
    }
    if not image_storage_path:
        return record
    path = _image(record, image_url, image_storage_path, timeouts)
    if path is None:
        _not_now(record, "its image could not be downloaded")
        return None
    if sha256 and sha256_file(path) != sha256:
        Path(path).unlink(missing_ok=True)
        _not_now(
            record, "the image is no longer the one Grok approved; reject the item"
        )
        return None
    ext = Path(path).suffix.lstrip(".").lower()
    record["local_image_path"] = path
    record["file_format"] = "jpg" if ext == "jpeg" else ext if ext in _FORMATS else None
    return record


def _image(
    record: Dict[str, Any],
    image_url: Optional[str],
    image_storage_path: str,
    timeouts: Sequence[int],
) -> Optional[str]:
    from src.extraction.openserp_maps import _download_map_image
    from src.utils.url_hygiene import clean_url

    url = str(record.get("external_source_url") or "")
    image = clean_url(str(image_url or record.get("source_url") or ""))
    if not (url and image and image.startswith("https://")):
        return None
    ok, path = _download_map_image(
        url, str(record["MapID"]), image_storage_path, timeouts[0], timeouts[1],
        approved_image_url=image,
    )  # fmt: skip
    return path if ok and path else None


def _not_now(record: Dict[str, Any], why: str) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "map_finds",
        "not_imported",
        key=(str(record.get("MapID")),),
        note=f"an approved map is not imported: {why}; it is tried again next run",
        map=str(record.get("MapID")),
    )


def write(output_dir: Path, record: Dict[str, Any]) -> bool:
    """Write a map record through the schema guard. When it is refused the image downloaded for it
    is deleted (an orphan) and the operator told what to do: the item would otherwise be fetched
    and refused again on every run."""
    from src.extraction.map_common import remove_orphan_image
    from src.utils.file_lock import write_json_with_lock

    if write_json_with_lock(
        output_dir / f"{record['MapID']}.json", record, entity="maps"
    ):
        return True
    remove_orphan_image(record)
    observe_error(
        "map_finds",
        "write_refused",
        map=str(record.get("MapID")),
        note="the schema guard refused an approved map find, so it is not imported and is "
        "tried (and refused) again every run. Check the record against MAPS_OUTPUT_SCHEMA "
        "(the BLOCKED line names the field), or reject the review item",
    )
    return False


def apply_approved(output_dir: Path, ext_config: Optional[Dict[str, Any]]) -> int:
    """Turn every map find a person approved into its map record (once: a record already written,
    or another record of the same map, is left as it is). Returns the number written. An
    unreadable review queue is said and changes nothing."""
    from src.enrichment import fetch_review

    events, errors = fetch_review.load_events()
    if errors:
        observe_error(
            "map_finds",
            "queue_unreadable",
            errors=errors,
            note="approved map finds are not imported this run; check the task role's read "
            "access to the api-cache table",
        )
        return 0
    output_dir.mkdir(parents=True, exist_ok=True)
    known = _known(output_dir)
    if known is None:
        return 0
    approved = [d for d in (_approved_draft(e) for e in events) if d is not None]
    written = sum(
        _import_one(output_dir, e, d, ext_config or {}, known) for e, d in approved
    )
    observe(
        "map_finds",
        "apply",
        status="ok",
        approved=len(approved),
        written=written,
    )
    return written


def _known(output_dir: Path) -> Optional[Set[str]]:
    """The MapIDs and source URLs of the map records written already (read once per run), or None
    when a record cannot be read: the known set is then UNKNOWN (an unreadable record may be the
    very map a find would import again), never guessed as "not present"."""
    import json

    out: Set[str] = set()
    unreadable = []
    for f in sorted(output_dir.glob("*.json")):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            unreadable.append(f.name)
            continue
        if isinstance(rec, dict):
            out.update(
                str(rec.get(k)) for k in ("MapID", "external_source_url") if rec.get(k)
            )
    if unreadable:
        observe_error(
            "map_finds",
            "known_maps_unreadable",
            unreadable=len(unreadable),
            first=unreadable[0],
            note="approved map finds are not imported this run because a map record cannot be "
            "read, so a find could be imported twice; repair or restore that file (first=), "
            "then re-run",
        )
        return None
    return out


def _import_one(
    output_dir: Path,
    event: Dict[str, Any],
    draft: Dict[str, Any],
    cfg: Dict[str, Any],
    known: Set[str],
) -> int:
    """1 when this approved map find became its record now, else 0."""
    if draft["MapID"] in known:
        return 0
    if draft.get("external_source_url") in known:
        observe(
            "map_finds",
            "already_a_record",
            status="ok",
            map=draft["MapID"],
            note="another approved item of the same map was imported first",
        )
        return 0
    p = event.get("request_params") or {}
    record = finished(
        draft,
        trust(HUMAN_REVIEWED, str(p.get("finder") or ""), event.get("fetch_event_id")),
        p.get("image_url") if isinstance(p.get("image_url"), str) else None,
        cfg.get("image_storage_path"),
        (cfg.get("page_download_timeout", 10), cfg.get("image_download_timeout", 30)),
        p.get("image_sha256") if isinstance(p.get("image_sha256"), str) else None,
    )
    if record is None or not write(output_dir, record):
        return 0
    known.update((record["MapID"], str(record.get("external_source_url"))))
    observe(
        "map_finds",
        "imported",
        status="ok",
        map=record["MapID"],
        review=str(event.get("fetch_event_id") or "")[:40],
    )
    return 1


def _approved_draft(event: Dict[str, Any]) -> Optional[tuple]:
    """(event, the record an approved map find becomes), or None. The event is read back from the
    store: the draft must be the find's own (a map id, the find's URL)."""
    from src.schemas import ULID_REGEX
    from src.utils import fetch_provenance as fp
    from src.utils.url_hygiene import clean_url

    if event.get("provider") != PROVIDER or event.get("review_status") not in (
        fp.AFFIRMED,
        fp.SUBMITTED,
    ):
        return None
    draft = (event.get("request_params") or {}).get("map_draft")
    if not isinstance(draft, dict) or not ULID_REGEX.fullmatch(
        str(draft.get("MapID") or "")
    ):
        _bad(event, "no map record")
        return None
    if clean_url(str(draft.get("external_source_url") or "")) != clean_url(
        str(event.get("endpoint") or "")
    ):
        _bad(event, "its map record is for another URL")
        return None
    return event, draft


def _bad(
    event: Dict[str, Any], why: str
) -> None:  # says why an approved item is not used
    observe_error(  # per item; rate-limited per scope.event
        "map_finds",
        "draft_invalid",
        fetch_event_id=str(event.get("fetch_event_id") or "")[:40],
        note=f"an approved map find is not imported: {why}; inspect the review item (only "
        "map_finds.queue writes these)",
    )

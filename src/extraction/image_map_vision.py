"""Phase 3: resolve images whose map-vs-image decision was DEFERRED (``map_check=pending_vision``).

Phase 2 classifies document images with the shared rule (src/extraction/media_classify): ibiblio
URL paths decide deterministically; every other host is ambiguous and is marked
``pending_vision`` — Grok vision is deferred to Phase 3 (here), never skipped.

For each pending image record:
  * vision says MAP   -> persist a Map entity through the SAME in-doc map path
    (map_link_source.persist_map_entities: URL-keyed find-or-create, footprint, linking) and mark
    the image ``map_check=map`` + ``superseded_by_map_id`` (provenance both ways, no silent loss).
  * vision says NOT   -> ``map_check=not_map``.
  * vision undecided  -> left pending (retried next run) and counted; any remaining pending images
    raise ONE actionable alert at the end of the step.

A Phase 2 vision caption verdict, when present, is reused (no second Grok call). An ibiblio
``maps/`` image the parser did not list in maps[] arrives as ``map_check=map`` without a Map and is
persisted here without vision.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional

from src.extraction.media_classify import (
    MAP_CHECK_MAP,
    MAP_CHECK_NOT_MAP,
    MAP_CHECK_PENDING,
    verdict_from_classification,
    vision_is_map,
)
from src.grok_client import BatchModeCollecting
from src.utils.batch_pending import Pending
from src.utils.clock import utc_now_iso
from src.utils.observe import observe, observe_warn, observe_warn_counted

logger = logging.getLogger(__name__)


_MAX_LOCAL_BYTES = 25 * 1024 * 1024  # same cap as the Phase 2 image fetch


def _image_bytes(rec: Dict[str, Any], output_root: Path) -> Optional[bytes]:
    """Local copy first — ONLY from output/images/files/ (by basename) and size-capped, so a
    tampered record cannot send another file to Grok — else an SSRF-safe fetch of the URL.
    """
    local = rec.get("local_copy")
    if local:
        p = output_root / "images" / "files" / Path(str(local)).name
        if p.is_file() and p.stat().st_size <= _MAX_LOCAL_BYTES:
            return p.read_bytes()
    url = rec.get("url")
    if not url:
        return None
    from src.extraction.images import (
        TRANSIENT_FETCH_REASONS,
        fetch_image_bytes_with_reason,
    )

    body, _ext, reason = fetch_image_bytes_with_reason(url)
    if body is None and reason in TRANSIENT_FETCH_REASONS:
        raise ImageHostUnavailable(reason)
    return body


class ImageHostUnavailable(Exception):
    """The image host did not answer (network, 429, 5xx): not a vision attempt (task 1.2f)."""


def _context(rec: Dict[str, Any]) -> Dict[str, str]:
    return {
        "alt_text": str(rec.get("image_title") or ""),
        "caption": str(rec.get("caption") or ""),
        "sub_event_name": str(rec.get("Sub-event_Name") or ""),
        "place_name": str(rec.get("place_name") or ""),
        "date": str(rec.get("date") or ""),
        "book": _book_of(rec),
    }


def _book_of(rec: Dict[str, Any]) -> str:
    from src.extraction.images import book_from_image_source

    return book_from_image_source(rec)


def _persist_as_map(
    rec: Dict[str, Any],
    output_root: Path,
    checked_at: Optional[str],
    download: bool,
    grok_client: Any = None,
) -> Optional[str]:
    """Create/append the Map entity for an image vision identified as a map. Returns the MapID."""
    from src.extraction.map_link_source import _load_url_index, persist_map_entities
    from src.utils.url_hygiene import clean_url

    url = clean_url(str(rec.get("url") or "")) or ""
    if not url:
        return None  # never publish an unvetted URL as a Map source
    refs = []
    if rec.get("Sub-eventID"):
        # The image's located sub-event is its footprint; the paragraph is not known for images
        # (null-over-guess). source_image_id keeps provenance back to the image record.
        refs.append(
            {
                "paragraph_number": None,
                "Sub_eventID": rec["Sub-eventID"],
                "source_image_id": rec.get("ImageID"),
            }
        )
    maps_dir = output_root / "maps"
    persist_map_entities(
        [
            {
                "book": _book_of(rec),
                "maps": [
                    {
                        "url": url,
                        "map_id": url.rsplit("/", 1)[-1].rsplit(".", 1)[0],
                        "description": rec.get("image_title") or "",
                        "references": refs,
                        "is_map": True,
                        "map_vision_checked_at": checked_at,
                    }
                ],
            }
        ],
        maps_dir,
        download=download,
        output_root=output_root,
        grok_client=grok_client,
    )
    filename = _load_url_index(maps_dir / "index.json").get(url)
    return Path(filename).stem if filename else None


class VisionCallFailed(Exception):
    """The vision call itself failed (our code, the client, the API): Grok gave no answer, so it
    is not one of the image's vision attempts (owner 2026-12-16: 92 images were handed to a person
    after three runs in which a code error stopped every call)."""


def _decide(rec: Dict[str, Any], output_root: Path, grok_client):
    """(is_map, classification, description, date_written). Reuses a Phase 2 vision caption
    verdict when one exists (no second Grok call); otherwise asks vision. is_map None = Grok
    answered but did not decide; a failed call raises ``VisionCallFailed``."""
    stored = verdict_from_classification(
        str(rec.get("caption_method") or ""),
        str(rec.get("vision_classification") or ""),
    )
    if stored is not None:
        return stored, rec.get("vision_classification"), "", ""
    return _ask_vision(rec, output_root, grok_client)


def _ask_vision(rec: Dict[str, Any], output_root: Path, grok_client):
    """The vision call of ``_decide`` (same return)."""
    # no client: nothing was asked of Grok, so it is not an attempt (owner 2026-12-16). No bytes
    # from a DEAD link (404 - a transient outage raised ImageHostUnavailable above) IS an attempt:
    # the image can never be read, so after the attempt cap it goes to a person
    if grok_client is None:
        raise VisionCallFailed()
    image = _image_bytes(rec, output_root)
    if image is None:
        return None, None, "", ""
    is_map, caption = vision_is_map(image, _context(rec), grok_client)
    if caption is not None and getattr(caption, "method", "") == "error":
        raise VisionCallFailed()
    if caption is None:
        return None, None, "", ""
    written = str(getattr(caption, "date_written", "") or "")
    if is_map is None:
        return (
            None,
            None,
            "",
            written,
        )  # answered, not decided: the written date still counts
    return is_map, caption.classification, caption.description, written


# After this many undecided vision attempts the image is handed to a human (needs_review) instead
# of being re-sent to Grok on every run (cost cap). It stays pending and keeps alerting.
MAX_VISION_ATTEMPTS = 3
# Phase 3 runs in which the image host did not answer before the image goes to a human
MAX_HOST_UNAVAILABLE_RUNS = 5
# Phase 3 runs in which the vision CALL failed (no answer) before the image goes to a human
MAX_VISION_CALL_FAILURES = 5


def _to_person(rec: Dict[str, Any]) -> str:
    """Hand the image's map decision to a person: ``map_vision_needs_human`` (its own marker:
    ``needs_review`` is also set by the caption step for unrelated reasons) and ``needs_review``
    (what a person looks at). Not re-asked or re-alerted until a person clears the marker.
    """
    rec["needs_review"] = True
    rec["map_vision_needs_human"] = True
    return "needs_human"


def _keep_date_written(rec: Dict[str, Any], text: str) -> None:
    """A date written in the image, verbatim (src/extraction/image_date_place links it)."""
    if text and not rec.get("date_in_image"):
        rec["date_in_image"] = {"text": text, "source": "grok_vision"}


def release_uncalled(rec: Dict[str, Any]) -> bool:
    """ONCE per image: an image handed to a person although Grok never answered for it (no vision
    classification recorded: every attempt was a failed call, the 2026-12-11/12 code error) is
    given back to vision. ``map_vision_released_at`` makes it once, so an image Grok truly cannot
    decide is not re-asked for ever."""
    if not (
        rec.get("map_check") == MAP_CHECK_PENDING
        and rec.get("map_vision_needs_human")
        and not rec.get("vision_classification")
        and rec.get("caption_method") != "grok-vision"
        and not rec.get("map_vision_released_at")
    ):
        return False
    rec["map_vision_needs_human"] = False
    rec["map_vision_attempts"] = 0
    rec["map_vision_call_failures"] = 0
    rec["host_unavailable_runs"] = 0
    # needs_review came from the hand-over unless the captioner ran (caption_confidence set: it
    # may have flagged the image for its own reason, which stays)
    if rec.get("caption_confidence") is None:
        rec["needs_review"] = False
    rec["map_vision_released_at"] = utc_now_iso()
    return True


def _vision_step(rec: Dict[str, Any], output_root: Path, grok_client) -> str:
    """Decide a pending image's map-vs-image. Returns 'map' | 'not_map' | 'undecided' |
    'needs_human' (attempt cap reached) | 'host_unavailable' | 'call_failed'."""
    attempts = int(rec.get("map_vision_attempts") or 0)
    if attempts >= MAX_VISION_ATTEMPTS:
        return _to_person(rec)
    try:
        is_map, classification, description, date_written = _decide(
            rec, output_root, grok_client
        )
    except ImageHostUnavailable as e:
        # an outage must not use up the image's vision attempts: retried next run - but a host
        # that never answers (or answers 503 on purpose) must not keep the image pending for
        # ever: after MAX_HOST_UNAVAILABLE_RUNS runs it goes to a human
        from src.utils import service_outage

        service_outage.failed("image_host", "map_vision_fetch", str(e))
        return _no_answer(
            rec, "host_unavailable_runs", MAX_HOST_UNAVAILABLE_RUNS, "host_unavailable"
        )
    except VisionCallFailed:
        return _no_answer(
            rec, "map_vision_call_failures", MAX_VISION_CALL_FAILURES, "call_failed"
        )
    _keep_date_written(rec, date_written)
    if is_map is None:
        rec["map_vision_attempts"] = attempts + 1
        return "undecided"
    return _stamp_verdict(rec, is_map, classification, description)


def _no_answer(rec: Dict[str, Any], counter: str, cap: int, outcome: str) -> str:
    """A run with no Grok answer (host down, call failed) is not an attempt: counted on its own
    ``counter``, and at ``cap`` runs the image goes to a person (never pending for ever).
    """
    runs = int(rec.get(counter) or 0) + 1
    rec[counter] = runs
    return _to_person(rec) if runs >= cap else outcome


def _stamp_verdict(
    rec: Dict[str, Any], is_map: bool, classification: Any, description: str
) -> str:
    rec["is_map"] = is_map
    rec["map_vision_checked_at"] = utc_now_iso()
    rec["map_check_basis"] = "grok_vision"
    rec["vision_classification"] = classification
    if rec.get("map_vision_released_at") and rec.get("caption_confidence") is None:
        rec["needs_review"] = (
            False  # the captioner never ran: the hand-over was the only reason
        )
    if description and not rec.get("description"):
        rec["description"] = description
    if not is_map:
        rec["map_check"] = MAP_CHECK_NOT_MAP
        return "not_map"
    return "map"


def _resolve_one(
    rec: Dict[str, Any], output_root: Path, grok_client, download: bool
) -> str:
    """Decide/persist one image in place. Returns 'map' | 'not_map' | 'undecided' |
    'needs_human' | 'persist_failed'.

    Two inputs: ``pending_vision`` (ambiguous -> vision decides) and an already-decided
    ``map_check=map`` with no Map yet (an ibiblio maps/ image the parser did not list in maps[])
    -> persisted as a Map WITHOUT vision (so no vision timestamp is claimed for it)."""
    already_map = rec.get("map_check_basis") == "grok_vision" and rec.get("is_map")
    if rec.get("map_check") == MAP_CHECK_PENDING and not already_map:
        # (already_map: a previous run's vision said MAP but the Map could not be saved —
        # retry only the save, never re-ask Grok.)
        outcome = _vision_step(rec, output_root, grok_client)
        if outcome != "map":
            return outcome
    vision_at = (
        rec.get("map_vision_checked_at")
        if rec.get("map_check_basis") == "grok_vision"
        else None
    )
    from src.utils.url_hygiene import clean_url

    if not clean_url(str(rec.get("url") or "")):
        # a URL that is rejected never becomes acceptable on a retry: a terminal state for a
        # person, not a "persist_failed" that alerts every run for ever
        return _to_person(rec)
    map_id = _persist_as_map(rec, output_root, vision_at, download, grok_client)
    if not map_id:
        # Classified as a map but the Map could not be created: keep it retryable (pending) WITH
        # its vision verdict, so the next run retries only the save (no second Grok call).
        if rec.get("map_check") != MAP_CHECK_MAP:
            rec["map_check"] = MAP_CHECK_PENDING
        return "persist_failed"
    rec["map_check"] = MAP_CHECK_MAP
    rec["is_map"] = True
    rec["content_type"] = "map"
    rec["superseded_by_map_id"] = map_id
    return "map"


def _needs_resolution(rec: Any) -> bool:
    if not isinstance(rec, dict):
        return False
    check = rec.get("map_check")
    if check == MAP_CHECK_PENDING and rec.get("map_vision_needs_human"):
        return False  # handed to a person (alerted when it was): not re-asked or re-alerted
    return check == MAP_CHECK_PENDING or (
        check == MAP_CHECK_MAP and not rec.get("superseded_by_map_id")
    )


def _resolve_file(
    f: Path, output_root: Path, grok_client, download: bool
) -> Optional[str]:
    """Resolve one image file. Returns the outcome, 'unreadable', or None (not pending)."""
    import copy

    from src.utils.record_delta import persist_delta
    from src.utils.entity_records import is_record_file, load_record

    if not is_record_file(f):
        return None
    rec = load_record(f, "image_map_vision")  # corrupt: alerted, the book is held
    if rec is None:
        return "unreadable"
    snapshot = copy.deepcopy(rec)
    if release_uncalled(rec):
        observe("images", "map_vision_released", status="ok", image=f.name)
    if not _needs_resolution(rec):
        return None
    try:
        outcome = _resolve_one(rec, output_root, grok_client, download)
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:  # noqa: BLE001 - one image must not abort the step
        logger.exception("map vision failed for %s", f.name)
        observe(
            "images",
            "map_vision_error",
            status="warn",
            image=f.name,
            err=type(e).__name__,
            note="map vision raised after (maybe) a verdict; the verdict is saved so Grok is not "
            "asked again. Fix the error in the traceback above and re-run Phase 3",
        )
        # a verdict reached before the exception (is_map / map_vision_checked_at on ``rec``) is
        # kept: the next run retries only what failed, not the paid vision call
        if rec != snapshot and not persist_delta(f, snapshot, rec, f.parent.name):
            observe_warn_counted(
                "images",
                "map_vision_verdict_not_saved",
                key=(type(e).__name__,),
                note="a vision verdict could not be saved after an error, so Grok is asked "
                "again next run; fix the write error in this task's log",
                image=f.name,
            )
        return "undecided"
    # Every outcome changes the record (verdict, attempt counter, needs_review) — persist it so
    # the next run neither loses the verdict nor re-asks Grok.
    # (only this step's fields, onto the CURRENT record: the vision call took long enough for
    # another writer to add an image link or a mention)
    if not persist_delta(f, snapshot, rec, f.parent.name):
        # The guarded write was refused: the verdict did not persist — count it as undecided so
        # the end-of-step alert fires (it would otherwise be re-asked silently next run).
        observe(
            "images",
            "map_vision_write_refused",
            status="warn",
            image=f.name,
            outcome=outcome,
        )
        return "undecided"
    return outcome


# One actionable alert per cause (each says what to do), never a generic "something failed".
_ALERTS = {
    "undecided": (
        "map_vision_incomplete",
        "images still unclassified (map vs image) and NOT yet on the map pages; check "
        "XAI_API_KEY / Grok vision errors and image fetch (SSRF/404) in this task's log, then "
        "re-run Phase 3 for the book",
    ),
    "unreadable": (
        "map_vision_unreadable",
        "image records could not be read (see images.map_vision_unreadable lines for the "
        "files); re-run Phase 2 for the book to rewrite them",
    ),
    "needs_human": (
        "map_vision_needs_human",
        f"vision could not decide after {MAX_VISION_ATTEMPTS} attempts; these images are marked "
        "needs_review — open each and set map_check to map or not_map by hand",
    ),
    "call_failed": (
        "map_vision_call_failed",
        "the Grok vision CALL failed for these images (see images.caption_failed lines for the "
        "error and where it was raised), so no vision attempt was used. Fix the error, then "
        f"re-run Phase 3 for the book; after {MAX_VISION_CALL_FAILURES} such runs an image goes "
        "to needs_review",
    ),
    "host_unavailable": (
        "map_vision_host_unavailable",
        "image hosts did not answer for these images (see image_host.unavailable lines for the "
        "hosts), so no vision attempt was used. Check the hosts, then re-run Phase 3 for the "
        f"book; after {MAX_HOST_UNAVAILABLE_RUNS} such runs an image goes to needs_review",
    ),
    "persist_failed": (
        "map_persist_failed",
        "images classified as maps could not be saved as Map entities (URL rejected or write "
        "failed; see maps.* lines in this task's log); fix the cause and re-run Phase 3",
    ),
}


def _report(counts: Dict[str, int]) -> None:
    bad = any(counts[k] for k in _ALERTS)
    observe(
        "images",
        "map_vision",
        status=("warn" if bad else "ok"),
        pending=counts["pending"],
        map=counts["map"],
        not_map=counts["not_map"],
        undecided=counts["undecided"],
        needs_human=counts["needs_human"],
        persist_failed=counts["persist_failed"],
        unreadable=counts["unreadable"],
        host_unavailable=counts["host_unavailable"],
        call_failed=counts["call_failed"],
    )
    for key, (event, note) in _ALERTS.items():
        if counts[key]:
            observe_warn("images", event, note=note, count=counts[key])


def resolve_pending(
    output_root: Path, grok_client, download: bool = True
) -> Dict[str, int]:
    """Run deferred map vision over every ``pending_vision`` image record. Never raises, except
    BatchModeCollecting after the whole pass when requests were queued for a batch round.
    """
    counts: Dict[str, int] = {
        k: 0
        for k in (
            "pending",
            "map",
            "not_map",
            "undecided",
            "needs_human",
            "persist_failed",
            "unreadable",
            "host_unavailable",
            "call_failed",
        )
    }
    images_dir = output_root / "images"
    files = sorted(images_dir.glob("*.json")) if images_dir.is_dir() else []
    pending = Pending()
    for f in files:
        if f.name == "index.json":
            continue
        # a queued vision request: not undecided (no alert, no attempt counted); every image
        # queues its own and the step raises once below
        outcome = pending.call(_resolve_file, f, output_root, grok_client, download)
        if outcome is None:
            continue
        if outcome != "unreadable":
            counts["pending"] += 1
        counts[outcome] += 1
    _report(counts)
    pending.raise_if_queued()  # batch rounds: the step is pending, the next pass has the answers
    return counts

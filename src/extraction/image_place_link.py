"""Link terrain/aerial document photos to the PlaceID they depict (M5, multimodal epic).

HyperWar pages carry landscape photos whose captions describe a PLACE rather than people — "HEDGEROW
COUNTRY", "AERIAL VIEW OF OMAHA BEACH", "TERRAIN ON OMAHA BEACH". M2 captured those captions onto the
parsed images (``Image.caption``); today nothing classifies them as terrain/aerial or links them to
the place they show. This module closes that gap, mirroring the M3 image->person linker.

Design (owner steer: lean on descriptions; when in doubt, ask Grok to describe the subject matter):
  parsed image + caption
    -> CLASSIFY terrain/aerial (deterministic caption keywords first; ambiguous -> Grok vision
       describes the subject matter + classifies)
    -> RESOLVE the depicted place (place names in the caption -> PlaceID via the place name-index;
       when the caption names no resolvable place -> Grok names it from the vision description)
    -> APPEND {url, title=caption, source="document:<book>"} to that place's images[] via the central
       guarded writer (schema-validated, entity="places"), dedup by url.

Fail-safe (never raises into the pipeline); OBSERV image_place.* .
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

from src.grok_client import BatchModeCollecting
from src.utils.batch_pending import Pending
from src.utils.observe import observe, observe_warn, observe_warn_counted  # noqa: E402

# Deterministic terrain/aerial cues in a caption (lowercased). Conservative: a people/equipment photo
# caption should NOT trip these.
_TERRAIN_CUES = (
    "aerial view",
    "aerial photograph",
    "aerial of",
    "terrain",
    "hedgerow",
    "landscape",
    "topography",
    "beachhead",
    "looking inland",
    "looking toward",
    "view of the",
    "panorama",
)
# "AERIAL VIEW OF <PLACE>" / "TERRAIN ON <PLACE>" - capture the place tail. Loose words such as
# "over", "near", "at" and "view of" are NOT cues: they precede ordinary prose, not place names.
_PLACE_TAIL = re.compile(
    r"\b(?:aerial\s+view\s+of|aerial\s+of|terrain\s+(?:on|at|near))\s+(.+)",
    re.IGNORECASE,
)


def classify_terrain_aerial(
    caption: str, url: str = "", *, grok_client: Any = None
) -> Tuple[bool, str]:
    """Is this image a terrain/aerial photo of a place? Returns (is_terrain, method).

    Caption-first (deterministic keyword match). When the caption is ambiguous AND a Grok client is
    available, ask vision to describe the subject matter and decide. Fail-safe -> (False, ...).
    """
    text = f"{caption} {url}".lower()
    if any(cue in text for cue in _TERRAIN_CUES):
        return (True, "caption")
    if grok_client is None:
        return (False, "caption")
    return _grok_is_terrain(caption, grok_client)


def _grok_is_terrain(caption: str, grok_client: Any) -> Tuple[bool, str]:
    """Ask Grok to describe the subject matter and say if it is a terrain/landscape/aerial view of a
    place (vs people/equipment/diagram). One-word gate; fail-safe -> (False, 'grok-error').
    """
    try:
        prompt = (
            "A WWII source document shows an image with this caption: "
            f"{caption!r}\nIs the image primarily a TERRAIN, landscape, or AERIAL view of a PLACE "
            "(as opposed to a portrait of people, equipment, or a diagram/chart)?\n"
            "Answer with exactly one word: TERRAIN or OTHER."
        )
        from src.utils.grok_choice import ask_choice, can_reask, evictor

        choice = ask_choice(
            lambda: grok_client.chat_completion(prompt),
            ("TERRAIN", "OTHER"),
            evictor(grok_client, prompt),
            what="image_place.terrain",
            reask=can_reask(grok_client),
        )
        if choice is None:  # unusable twice: not linked (fail-safe), retried next run
            return (False, "grok-unparsed")
        return (choice == "TERRAIN", "grok")
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:  # noqa: BLE001
        observe_warn("image_place", "grok_error", reason=str(e)[:120])
        return (False, "grok-error")


def _link_failed(kind: str, exc: Exception, note: str) -> None:
    """A place-link step failed and its data was lost or skipped: one counted warning per step
    kind and error type."""
    observe_warn_counted(
        "image_place",
        "step_failed",
        key=(kind, type(exc).__name__),
        step=kind,
        reason=type(exc).__name__,
        note=note,
    )


def _clean_place(raw: str) -> str:
    """Trim a captured place tail to a clean place phrase: cut at a comma / sentence / trailing
    prose cue (dates, 'looking inland', 'during'...), strip leading articles + generic 'port of'
    style prefixes, and drop punctuation."""
    # cut at the first comma, period+space, or trailing-prose cue
    s = re.split(
        r",|\.\s|[;:]|\blooking\b|\bduring\b|\bafter\b|\bbefore\b|\bwhere\b|\bon\s+\d",
        raw,
        maxsplit=1,
    )[0]
    s = s.strip(" ,.-\u2014").strip()
    # strip a leading article / generic locative prefix ("THE PORT OF CHERBOURG" -> "CHERBOURG")
    s = re.sub(
        r"^(?:the\s+)?(?:port|city|town|village|harbou?r|area|region|outskirts)\s+of\s+",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"^the\s+", "", s, flags=re.IGNORECASE)
    return s.strip()


def parse_caption_place_names(caption: str) -> List[str]:
    """Candidate place names from a terrain/aerial caption. Handles "AERIAL VIEW OF UTAH/OMAHA BEACH"
    (split on '/' keeps a shared 'BEACH' suffix) and "TERRAIN ON OMAHA BEACH". Order-preserving,
    deduped. Pure; never raises."""
    out: List[str] = []
    seen: set = set()
    try:
        m = _PLACE_TAIL.search(caption or "")
        if not m:
            return out
        for cand in _split_place_tail(m.group(1)):
            cand = _clean_place(cand)
            key = cand.lower()
            if cand and key not in seen and 1 < len(cand) <= 60:
                out.append(cand)
                seen.add(key)
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "parse_caption",
            e,
            "a caption's place names were not parsed, so that image is not linked to a place; "
            "code defect in parse_caption_place_names, fix it and re-run the image-place step",
        )
    return out


def _split_place_tail(tail: str) -> List[str]:
    """Split a place tail on '/' or ' and ', preserving a shared trailing NOUN ("UTAH/OMAHA BEACH"
    -> ["UTAH BEACH", "OMAHA BEACH"]). The shared suffix is taken from the LAST part's cleaned
    place phrase so a trailing date/prose never becomes the suffix."""
    tail = tail.strip()
    parts = [p.strip() for p in re.split(r"\s*/\s*|\s+and\s+", tail) if p.strip()]
    if len(parts) <= 1:
        return [tail]
    last_clean = _clean_place(parts[-1])
    suffix = last_clean.split()[-1] if last_clean.split() else ""
    out = []
    for p in parts[:-1]:
        pc = _clean_place(p)
        # a bare single token (e.g. "UTAH") inherits the shared noun suffix ("BEACH")
        if suffix and len(pc.split()) == 1 and not pc.lower().endswith(suffix.lower()):
            out.append(f"{pc} {suffix}")
        else:
            out.append(pc)
    out.append(last_clean)
    return out


def _resolve_existing_place(
    place_name: str, places_dir: Path, index: Dict[str, str]
) -> Optional[Path]:
    """The file of the EXISTING place this name or alias resolves to (``index``: lowercase name or
    alias -> place file name), else None. A photo is only ever linked to a place that already
    exists; this step never mints a place (a caption fragment is not evidence of one).
    """
    key = place_name.lower().strip()
    fname = index.get(key) if key else None
    if not isinstance(fname, str) or not fname:
        return None
    pf = places_dir / fname
    return pf if pf.is_file() else None


def _read_place_id(place_file: Path) -> Optional[str]:
    """PlaceID from a resolved place file, or None. Fail-safe."""
    try:
        import json as _json

        rec = _json.loads(place_file.read_text(encoding="utf-8"))
        return rec.get("PlaceID") if isinstance(rec, dict) else None
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "read_place_id",
            e,
            "a place file could not be read, so its image is not linked; repair or remove the "
            "unreadable place file and re-run the image-place step",
        )
        return None


_IMAGE_URL_INDEX: Dict[str, Any] = {}


def _build_image_url_index(images_dir: Path) -> Dict[str, Path]:
    """url -> images/*.json record file, built in ONE pass over the directory. Records are read in
    sorted filename order and the first record of a url wins, so the choice is the same every run.
    An unreadable record is alerted and skipped."""
    import json as _json

    index: Dict[str, Path] = {}
    for imf in sorted(images_dir.glob("*.json")):
        if imf.name == "index.json":
            continue
        try:
            rec = _json.loads(imf.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            _link_failed(
                "read_image_record",
                e,
                "an image record could not be read while linking, so it can be skipped; "
                "repair or remove the unreadable file in images/",
            )
            continue
        if isinstance(rec, dict) and isinstance(rec.get("url"), str) and rec["url"]:
            index.setdefault(rec["url"], imf)
    return index


def _find_image_record_by_url(images_dir: Path, url: str) -> Optional[Path]:
    """The images/*.json record file whose url matches, or None. Fail-safe. The url index is built
    once per directory and rebuilt only when the directory changed (O(n) per run, not per name).
    """
    try:
        stamp = images_dir.stat().st_mtime_ns
        cached = _IMAGE_URL_INDEX.get(str(images_dir))
        if cached is None or cached[0] != stamp:
            cached = (stamp, _build_image_url_index(images_dir))
            _IMAGE_URL_INDEX[str(images_dir)] = cached
        return cached[1].get(url)
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "scan_images",
            e,
            "the images directory could not be scanned, so the image is not linked; check the "
            "images directory and re-run the image-place step",
        )
        return None


def _warn_second_place(imf: Path, kept: str, ignored: str) -> None:
    """Alert when an image already has a DIFFERENT place than the one now offered (same = quiet)."""
    if kept == ignored:
        return
    observe_warn_counted(
        "image_place",
        "two_candidate_places",
        key=("two_candidate_places",),
        note="image has two candidate places, kept the first and ignored the second; check "
        "which place the image depicts and fix contentLocation on the image record by hand "
        "if the kept one is wrong",
        image=imf.stem,
        kept=kept,
        ignored=ignored,
    )


def _set_image_content_location(
    out: Path, url: str, place_file: Path, place_name: str
) -> bool:
    """Set schema.org ``contentLocation`` ({PlaceID,name}) = the depicted place on the first-class
    image record (out/images/*.json) whose url matches. Deterministic (PlaceID read from the resolved
    place file, not guessed). Idempotent + fail-safe; True iff written."""
    try:
        images_dir = out / "images"
        if not images_dir.exists():
            return False
        place_id = _read_place_id(place_file)
        if not place_id:
            return False
        imf = _find_image_record_by_url(images_dir, url)
        if imf is None:
            return False
        from src.utils.file_lock import locked_json

        # read, check and write under one lock: a concurrent writer of this image record
        # (another linker, the vision step) keeps its fields. A refusal is alerted by the guard.
        with locked_json(imf) as (rec, save):
            if not isinstance(rec, dict) or not rec:
                return False
            existing = rec.get("contentLocation")
            if isinstance(existing, dict) and existing.get("PlaceID"):
                # STABLE CHOICE: the first place recorded is kept (the same place = idempotent).
                # A caption naming several places must not flip the location between runs; there
                # is no evidence ranking here, so a new place is never strictly better.
                _warn_second_place(imf, existing["PlaceID"], place_id)
                return False
            rec["contentLocation"] = {"PlaceID": place_id, "name": place_name}
            if not save(rec):
                return False
        observe(
            "image_place",
            "content_location",
            status="ok",
            image=imf.stem,
            place=place_id,
        )
        return True
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "set_content_location",
            e,
            "an image's depicted place was not recorded; check the image record and re-run "
            "the image-place step",
        )
        return False


def _append_place_image(
    place_file: Path,
    url: str,
    caption: str,
    book: str,
    source_section_id: Optional[str] = None,
) -> bool:
    """Append a document-sourced image entry to a place's images[]
    (``_entity_common.append_entity_image``). Fail-safe; True iff written."""
    from src.extraction._entity_common import append_entity_image

    try:
        return append_entity_image(
            place_file, "image_place", url, caption, book, source_section_id
        )
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "append_image",
            e,
            "an image was not added to its place record, so the place lacks that image; check "
            "the places directory and re-run the image-place step",
        )
        return False


def link_images_to_places(
    parsed_docs: List[Dict[str, Any]],
    places_dir: Path,
    *,
    grok_client: Any = None,
) -> Dict[str, int]:
    """For each parsed doc's captioned images, classify terrain/aerial and link the depicted place
    (resolving to an EXISTING place by name or alias; a place is never created here). Returns a
    summary. Caption names that resolve to no place are reported in one alert per run. Fail-safe;
    OBSERV.
    """
    summary = {
        "images": 0,
        "terrain": 0,
        "places": 0,
        "linked": 0,
        "skipped": 0,
        "unlinked": 0,
    }
    from src.extraction._entity_common import load_json_index
    from src.extraction.places import _build_place_name_index, _record_names

    _, file_data = _build_place_name_index(places_dir)
    index = _safe_load_index(places_dir, lambda d: load_json_index(d / "index.json"))
    for pf, rec in file_data.items():  # an alias counts as the place it names
        for alias in _record_names(rec):
            index.setdefault(alias, pf.name)
    # CRITICAL provenance: map book -> SourceSectionID ULID so every link is ULID-attributed.
    book_to_section = _build_book_section_index(places_dir.parent)
    pending = Pending()
    unresolved: Dict[str, None] = (
        {}
    )  # ordered set of caption names with no existing place
    for doc in parsed_docs:
        if isinstance(doc, dict):
            _link_doc_images(
                doc,
                places_dir,
                index,
                book_to_section,
                grok_client,
                summary,
                pending,
                unresolved,
            )
    observe(
        "image_place",
        "summary",
        status="ok",
        images=summary["images"],
        terrain=summary["terrain"],
        places=summary["places"],
        linked=summary["linked"],
        skipped=summary["skipped"],
        unlinked=summary["unlinked"],
    )
    _report_unlinked(unresolved, summary["unlinked"])
    pending.raise_if_queued()  # batch rounds: the step is pending, the next pass has the answers
    return summary


MAX_REPORTED_NAMES = 20


def _report_unlinked(unresolved: Dict[str, None], count: int) -> None:
    """One alert per run listing (bounded) the caption names that matched no existing place."""
    if not unresolved:
        return
    names = list(unresolved)[:MAX_REPORTED_NAMES]
    observe_warn_counted(
        "image_place",
        "caption_place_not_found",
        key=("run",),
        every=1,
        note="these caption place names match no existing place (by name or alias), so their "
        "photos are not linked; no place is created here. If a name is a real place, add it "
        "(or an alias on the place it is) in the place pipeline and re-run the image-place step",
        unlinked=count,
        distinct=len(unresolved),
        names="; ".join(n[:60] for n in names),
        truncated=len(unresolved) > len(names),
    )


def _safe_load_index(places_dir: Path, loader) -> Dict[str, str]:
    """Load the places index via the canonical pipeline loader; {} on a failure of the loader itself (an unreadable index raises)."""
    from src.utils.entity_index import EntityIndexIncomplete

    try:
        return loader(places_dir) or {}
    except EntityIndexIncomplete:
        raise  # an unreadable index is never read as empty: it would duplicate every place
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "load_places_index",
            e,
            "the places index could not be loaded, so existing places are not matched and "
            "duplicates may be created; fix the error and re-run the image-place step",
        )
        return {}


def _book_section_key(rec: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """(book_lower, SourceSectionID) of a source_section record, or None (skip)."""
    sid = rec.get("SourceSectionID")
    book = (rec.get("source") or {}).get("book")
    if isinstance(sid, str) and sid and isinstance(book, str) and book.strip():
        return (book.strip().lower(), sid)
    return None


def _build_book_section_index(out: Path) -> Dict[str, str]:
    """Map lowercased book name -> SourceSectionID ULID from the committed source_section records
    (``source_sections.section_index``). The source_section is the canonical source entity; this
    gives every image link a durable ULID attribution back to its source. Fail-safe -> {}.
    """
    from src.utils.source_sections import section_index

    try:
        return section_index(out, _book_section_key, "image_place")
    except Exception as e:  # noqa: BLE001
        _link_failed(
            "section_index",
            e,
            "the book->section index could not be built, so image places carry no source "
            "section; fix the error and re-run the image-place step",
        )
        return {}


def _link_doc_images(
    doc: Dict[str, Any],
    places_dir: Path,
    index: Dict[str, str],
    book_to_section: Dict[str, str],
    grok_client: Any,
    summary: Dict[str, int],
    pending: Pending,
    unresolved: Dict[str, None],
) -> None:
    """Classify + link one parsed doc's terrain/aerial images (mutates ``summary``). Fail-safe.
    An image whose terrain verdict was QUEUED for the batch is noted in ``pending`` (neither
    skipped nor linked) and the next image is visited."""
    book = str(doc.get("book", ""))
    section_id = book_to_section.get(book.strip().lower()) if book else None
    for img in doc.get("images") or []:
        if not isinstance(img, dict):
            continue
        caption = (img.get("caption") or "").strip()
        url = (img.get("url") or "").strip()
        if not caption or not url:
            continue
        summary["images"] += 1
        pending.call(
            _link_one_image,
            caption,
            url,
            book,
            section_id,
            places_dir,
            index,
            grok_client,
            summary,
            unresolved,
        )


def _link_one_image(
    caption: str,
    url: str,
    book: str,
    section_id: Optional[str],
    places_dir: Path,
    index: Dict[str, str],
    grok_client: Any,
    summary: Dict[str, int],
    unresolved: Dict[str, None],
) -> None:
    """Classify terrain/aerial, resolve the existing place(s), and link the image. Fail-safe."""
    try:
        is_terrain, _method = classify_terrain_aerial(
            caption, url, grok_client=grok_client
        )
        if not is_terrain:
            summary["skipped"] += 1
            observe(
                "image_place",
                "not_terrain",
                status="ok",
                method=_method,
                url=url,
            )
            return
        summary["terrain"] += 1
        observe(
            "image_place",
            "terrain",
            status="ok",
            method=_method,
            url=url,
        )
        names = parse_caption_place_names(caption)
        if not names:
            summary["skipped"] += 1
            observe(
                "image_place",
                "no_place",
                status="ok",
                url=url,
            )
            return
        for name in names:
            summary["places"] += 1
            pf = _resolve_existing_place(name, places_dir, index)
            if pf is None:
                summary["skipped"] += 1
                summary["unlinked"] += 1
                unresolved.setdefault(name, None)
                continue
            if _append_place_image(pf, url, caption, book, section_id):
                summary["linked"] += 1
                # Tier-1: also set contentLocation (the depicted PlaceID) on the image record.
                _set_image_content_location(places_dir.parent, url, pf, name)
            else:
                summary["skipped"] += 1
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except Exception as e:  # noqa: BLE001 - linking must never crash the pipeline
        _link_failed(
            "link_image",
            e,
            "an image was not linked to its place; check the caption and place records and "
            "re-run the image-place step",
        )

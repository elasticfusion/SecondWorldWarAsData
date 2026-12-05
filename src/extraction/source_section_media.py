"""Wikipedia MEDIA fetch for the source_section entity (Phase 2, step 5).

Pulls photos + maps from a derived operation's Wikipedia article and writes them as
FIRST-CLASS ``images`` records (output/images/*.json), cross-linked back to the section by
``SourceSectionID`` + ``EventID``, with full provenance (source_url, license, attribution;
null-over-fake — a missing license is null, never guessed).

Wikipedia only (Grokipedia has no media). Maps are tagged ``image_type: "map"`` and captured
as image records too — the GeoJSON ``map_features`` entity is produced ONLY by the Grok-vision
map-interior extractor, not fabricated here; a captured map raster can later feed that
extractor (the "section -> map" path).
"""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.utils.clock import utc_today_iso
from src.utils.deterministic_ids import image_id
from src.utils.text_utils import collapse_text

logger = logging.getLogger(__name__)

_WIKI_API = "https://en.wikipedia.org/w/api.php"
_COMMONS_API = "https://commons.wikimedia.org/w/api.php"
_MAX_META_CHARS = 2048  # cap on one Commons Artist/Credit value
_MAX_MEDIA = 25  # bound how many images we pull per section

# File-name WORDS that mark a Commons image as a MAP rather than a photo. Matched as whole words
# (not substrings): "Airplane" must not match "plan", "Frontline" must not match "front". The old
# "_de_" hint (any French/Spanish "de") is dropped: "carte" already covers the map case.
_MAP_RE = re.compile(
    r"(?<![a-z0-9])(?:maps?|karten?|cartes?|offensive|front|advance|plan)(?![a-z0-9])"
)
# Skip chrome/icon/flag/UI clutter that Wikipedia embeds (not real content media).
_SKIP_HINTS = (
    "icon",
    "logo",
    "flag_of",
    "commons-logo",
    "edit-",
    "ambox",
    "wiki.png",
    "protection",
    "shackle",
    "symbol",
    "wiktionary",
    "wikisource",
    "wikidata",
    "padlock",
    "question_book",
    "red_pog",
    "disambig",
    "arrow",
    "_logo",
    "ooui",
)


def _classify(filename: str) -> Optional[str]:
    """Return 'map' | 'photo' for a real content image, or None to skip chrome/icons."""
    low = filename.lower()
    if any(h in low for h in _SKIP_HINTS):
        return None
    if not low.endswith((".jpg", ".jpeg", ".png", ".tif", ".tiff", ".gif", ".svg")):
        return None
    return "map" if _MAP_RE.search(low) else "photo"


def _list_article_image_titles(title: str, timeout: int) -> Optional[List[str]]:
    """List the File: titles embedded in a Wikipedia article (action=parse prop=images).

    ``[]`` is a genuine answer (no images / no such page); ``None`` means Wikipedia could not answer
    (transient: rate limit / block / 5xx / network), so the caller must not record the article as
    checked.
    """
    from src.utils.search_cache import TRANSIENT
    from src.utils.wikimedia_client import wikimedia_json_or_transient

    data = wikimedia_json_or_transient(
        "wikipedia",
        _WIKI_API,
        {"action": "parse", "page": title, "prop": "images", "redirects": "1"},
        title,
        timeout=timeout,
        summary="parse-images",
    )
    if data is TRANSIENT:
        return None
    imgs = ((data or {}).get("parse") or {}).get("images") or []
    return [f"File:{name}" for name in imgs]


def _commons_record(ii: Dict[str, Any]) -> Dict[str, Any]:
    """The URL + license metadata of one Commons imageinfo entry (None where Commons does not
    assert a value: null-over-fake)."""
    meta = ii.get("extmetadata") or {}

    def _m(key: str) -> Optional[str]:
        val = (meta.get(key) or {}).get("value")
        if not isinstance(val, str):
            return None
        # cap BEFORE the regex (remote text: many unclosed '<' make the strip quadratic)
        text = html.unescape(re.sub(r"<[^>]{0,500}>", "", val[:_MAX_META_CHARS]))
        return collapse_text(text) or None

    return {
        "url": ii.get("url"),
        "mime": ii.get("mime"),
        "license": _m("LicenseShortName"),
        "attribution": _m("Artist"),
        "credit": _m("Credit"),
        "copyright_status": _m("Copyrighted"),
        "file_page_url": ii.get("descriptionurl"),
    }


def _resolve_commons_image(file_title: str, timeout: int) -> Any:
    """Resolve a File: title to its URL + license metadata via Commons imageinfo.

    Returns the metadata dict, None (Commons has no imageinfo for it: a genuine miss) or
    ``search_cache.TRANSIENT`` (Commons could not answer: not a miss)."""
    from src.utils.search_cache import TRANSIENT
    from src.utils.wikimedia_client import wikimedia_json_or_transient

    data = wikimedia_json_or_transient(
        "wikimedia-commons",
        _COMMONS_API,
        {
            "action": "query",
            "titles": file_title,
            "prop": "imageinfo",
            "iiprop": "url|extmetadata|mime",
        },
        file_title,
        timeout=timeout,
        summary="imageinfo",
    )
    if data is TRANSIENT:
        return TRANSIENT
    pages = ((data or {}).get("query") or {}).get("pages") or {}
    for pdata in pages.values():
        ii = (pdata.get("imageinfo") or [None])[0]
        if ii:
            return _commons_record(ii)
    return None


def _build_image_record(
    *,
    source_section_id: Optional[str],
    event_id: Optional[str],
    file_title: str,
    kind: str,
    resolved: Dict[str, Any],
    local_copy: Optional[str],
    image_id_: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a schema-valid images record from resolved Wikipedia/Commons media."""
    url = resolved.get("url")
    return {
        "ImageID": image_id_ or image_id(source_section_id, url or file_title),
        "image_title": file_title.replace("File:", ""),
        "image_type": kind,  # "map" | "photo"
        "content_type": kind,
        "resource_type": "online" if url else "offline",
        "source": "Wikipedia / Wikimedia Commons",
        "url": url,
        "local_copy": local_copy,
        "url_capture_date": datetime.now(timezone.utc).isoformat(),
        "license": resolved.get("license"),  # null-over-fake
        # CC-BY etc. attribution (schema.org ImageObject names): author, credit line and the
        # Commons file page that documents the licence. Never put in `description`.
        "creditText": resolved.get("credit") or resolved.get("attribution"),
        "copyrightHolder": resolved.get("attribution"),
        "acquireLicensePage": resolved.get("file_page_url"),
        "extracted_date": datetime.now(timezone.utc).isoformat(),
        "EventID": event_id,
        "SourceSectionID": source_section_id,
    }


def _apply_media_meta(rec: Dict[str, Any], w, h, mime) -> None:
    """Set schema.org media metadata (width/height/encodingFormat) on an image record when known."""
    if w is not None and h is not None:
        rec["width"] = w
        rec["height"] = h
    if mime:
        rec["encodingFormat"] = mime


def _section_book(record: Dict[str, Any]) -> str:
    """The book a source-section record belongs to ("" when unknown)."""
    return str((record.get("source") or {}).get("book") or "")


def _write_one_image(
    record: Dict[str, Any],
    images_dir: Path,
    file_title: str,
    kind: str,
    resolved: Dict[str, Any],
    download: bool,
) -> Optional[bool]:
    """Write one image record. True = written and registered; False = the write guard refused it
    (alerted); None = already on disk from an earlier run (same deterministic ImageID): not rewritten, but
    registered again (idempotent). A book figure that could not be read now (S3 outage) is also
    False: nothing is written, so the section stays unstamped and the image is retried next run
    (alerted once by images' ``figure_deferred``).
    """
    from src.extraction.images import (
        FigureDeferred,
        _alert_figure_deferred,
        _download_image,
        register_image,
    )
    from src.utils.file_lock import write_json_with_lock

    section_id = record.get("SourceSectionID")
    img_id = image_id(section_id, resolved["url"])
    path = images_dir / f"{img_id}.json"
    if path.exists():
        # written by an earlier run, which may have died before registering it: register again
        # (a manifest add is idempotent), so the image is never left out of the book manifest
        register_image(_section_book(record), f"{img_id}.json")
        return None
    local_copy = None
    _fmt = None
    _w = _h = _mime = None
    if download:
        try:
            local_copy, _fmt, _w, _h, _mime = _download_image(
                resolved["url"], img_id, images_dir / "files", defer_transient=True
            )
        except FigureDeferred:
            _alert_figure_deferred(_section_book(record), str(resolved["url"]))
            return False
    rec = _build_image_record(
        source_section_id=section_id,
        event_id=record.get("EventID"),
        file_title=file_title,
        kind=kind,
        resolved=resolved,
        local_copy=local_copy,
        image_id_=img_id,
    )
    # Tier-1 deterministic media metadata (schema.org images 2.27), from the bytes we downloaded.
    _apply_media_meta(rec, _w, _h, _mime)
    if not write_json_with_lock(path, rec, entity="images"):
        from src.utils.observe import observe_error

        _remove_orphan_download(images_dir / "files", img_id, local_copy, _fmt)
        observe_error(
            "source_section",
            "media_write_refused",
            image=img_id,
            url=str(resolved["url"])[:200],
            section=section_id,
            note="the images write guard refused this record, so it is NOT counted or registered "
            "and the section stays unstamped (retried next run); inspect the record against the "
            "images schema (a license/field the guard rejects)",
        )
        return False
    register_image(_section_book(record), f"{img_id}.json")
    return True


def _remove_orphan_download(
    files_dir: Path, img_id: str, local_copy: Optional[str], fmt: Optional[str]
) -> None:
    """Delete the file this call just downloaded when its record was refused: no record points at
    it, so it would be an orphan nothing ever cleans up."""
    if not local_copy or not fmt:
        return
    try:
        (files_dir / f"{img_id}.{fmt}").unlink(missing_ok=True)
    except OSError as e:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "source_section",
            "orphan_image_not_removed",
            key=(type(e).__name__,),
            note="a downloaded image whose record was refused could not be deleted; remove the "
            "file named from the images files directory",
            image=img_id,
            err=type(e).__name__,
        )


def _write_article_images(
    record: Dict[str, Any],
    images_dir: Path,
    titles: List[str],
    download: bool,
    timeout: int,
) -> Tuple[int, bool]:
    """Write the images of ``titles``. Returns ``(written, complete)``; ``complete`` is False when
    any image could not be resolved (transient) or its write was refused."""
    from src.utils.search_cache import TRANSIENT

    written, complete = 0, True
    for file_title in titles:
        kind = _classify(file_title)
        if kind is None:
            continue
        resolved = _resolve_commons_image(file_title, timeout)
        if resolved is TRANSIENT:
            complete = False  # Commons could not answer: retried next run
            continue
        if not resolved or not resolved.get("url"):
            continue
        outcome = _write_one_image(
            record, images_dir, file_title, kind, resolved, download
        )
        if outcome:
            written += 1
        elif outcome is False:
            complete = False
    return written, complete


def fetch_section_media(
    record: Dict[str, Any],
    output_dir: Path,
    download: bool = True,
    timeout: int = 20,
) -> int:
    """Pull Wikipedia photos + maps for the section's operation and write first-class images
    records cross-linked by SourceSectionID + EventID. Returns the count written. No-op (0)
    when there is no operation.

    ``media_checked_at`` is stamped only when every lookup answered and every write landed (an
    article with no media is an answer). A transient failure or refused write leaves it unstamped,
    so the next run retries; ImageIDs are deterministic, so records already written are reused,
    never duplicated."""
    operation = record.get("operation")
    if not operation or record.get("media_checked_at"):
        return 0
    title = operation.get("wikipedia_title") or operation.get("name")
    if not title:
        record["media_checked_at"] = (
            utc_today_iso()
        )  # nothing to look up: a final answer
        return 0

    titles = _list_article_image_titles(title, timeout)
    if titles is None:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "source_section",
            "media_deferred",
            key=(str(record.get("SourceSectionID")),),
            section=record.get("SourceSectionID"),
            note="Wikipedia could not answer the image list; the section is NOT marked checked "
            "and is retried next run. If it repeats every run, check the wikimedia outage alerts",
        )
        return 0
    images_dir = output_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    written, complete = _write_article_images(
        record, images_dir, titles[:_MAX_MEDIA], download, timeout
    )
    if complete:
        record["media_checked_at"] = utc_today_iso()
    logger.info(
        "source_section media: wrote %d image(s) for operation %r (complete=%s)",
        written,
        title,
        complete,
    )
    return written

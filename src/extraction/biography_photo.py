"""A person's Wikipedia lead image, vetted and stored like every other photo (owner finding B).

The biography step used to read the article's lead image and keep only its URL and licence in a
module cache nobody read (and its bytes under ``person_photos/``): of 130 people with a Wikipedia
page, 50 had no photo. This step is the one path that gives a person that image:

1. the article's lead image and its file name come from the Wikipedia API (``pageimages``);
2. its licence comes from the Wikimedia Commons file page (``enrich_biographies._fetch_image_license``,
   the one implementation; a licence that could not be looked up is a failed step, never stored as
   "unknown");
3. the bytes are fetched SSRF-safe and checked by the Q14 portrait check (``portrait_check.vet``:
   Grok vision, once per image; NO throws the image away, UNKNOWN keeps it flagged for review);
4. a kept image is stored in ``output/photos/files`` by checksum (``find_pages.keep_photo``, the
   same store and AV staging as a web photo), gets its photo record (``photo_records``) and an
   ``images[]`` entry built by ``web_photos.photo_entry`` - the article's permalink as the source
   page, the stated licence as ``licence_evidence``.

It runs as the biography source ``"Wikipedia photo"`` (``biography_sources.PHOTO``): asked after
the article has answered, recorded in ``biography_lookups`` like every source.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from src.extraction import biography_sources as bs
from src.grok_client import BatchModeCollecting
from src.utils.clock import utc_today_iso
from src.utils.observe import observe, observe_warn_counted

_DUPLICATE = "duplicate"
_FAILED = "failed"
_EXT = re.compile(r"\.([A-Za-z0-9]{2,5})$")


def photo_step(
    person_name: str,
    person_data: Dict[str, Any],
    bio_profile: Dict[str, Any],
    grok_client: Any,
    due: List[str],
) -> bool:
    """Ask for the Wikipedia lead image when it is due (``due``, or now that the article answered
    in this pass). True when an image was added to ``person_data["images"]``. Never raises except
    ``BatchModeCollecting`` (the portrait check was queued: the run is collected)."""
    if bs.PHOTO not in due and not bs._due(bs.PHOTO, person_data, bio_profile):
        return False
    page = _wikipedia_page(bio_profile)
    if page is None:
        return False
    today = utc_today_iso()
    try:
        result, added = _lead_image(person_name, person_data, page, grok_client)
    except BatchModeCollecting:
        raise
    except (
        Exception
    ) as e:  # noqa: BLE001 - one person's image must not lose the others' data
        observe_warn_counted(
            "biographies",
            "lead_photo_failed",
            key=(type(e).__name__,),
            person=person_name[:60],
            err=type(e).__name__,
            note="the Wikipedia lead-image step raised; recorded as failed and asked again next "
            "run. If it repeats, open the person's article and check src/extraction/"
            "biography_photo against it",
        )
        result, added = bs.FAILED, False
    bs.record_lookup(bio_profile, bs.PHOTO, result, page["url"], today)
    return added


def _wikipedia_page(bio_profile: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """The recorded Wikipedia biography source's title and permalink, or None."""
    for entry in bio_profile.get("biography_sources") or []:
        if isinstance(entry, dict) and entry.get("source") == "Wikipedia":
            title, url = entry.get("page_title"), entry.get("page")
            if isinstance(title, str) and title and isinstance(url, str) and url:
                return {"title": title, "url": url}
    return None


def _api_image(
    person_name: str, page: Dict[str, str]
) -> "tuple[str, Optional[str], Optional[str]]":
    """``(result, image URL, file name)`` of the article's lead image from the Wikipedia API;
    ``result`` says why there is none (failed: the client said why, asked next run; not found: the
    article has no lead image yet)."""
    from src.extraction import enrich_biographies as eb
    from src.utils.wikimedia_client import (
        TRANSIENT,
        WIKIPEDIA_API,
        wikimedia_json_or_transient,
    )

    data = wikimedia_json_or_transient(
        "wikipedia",
        WIKIPEDIA_API,
        {
            "action": "query",
            "titles": page["title"],
            "prop": "pageimages",
            "piprop": "original|name",
            "redirects": "1",
        },
        person_name,
        summary="lead image",
    )
    if data is TRANSIENT:
        return bs.FAILED, None, None
    url = eb._extract_page_image(data) if isinstance(data, dict) else None
    if not url:
        return bs.NOT_FOUND, None, None
    return bs.FOUND, url, eb._extract_page_image_filename(data)


def _lead_image(
    person_name: str,
    person_data: Dict[str, Any],
    page: Dict[str, str],
    grok_client: Any,
) -> "tuple[str, bool]":
    """(the lookup result, whether an image was added)."""
    from src.extraction import enrich_biographies as eb

    result, image_url, filename = _api_image(person_name, page)
    if not image_url:
        return result, False
    if _holds(person_data, image_url):
        return bs.FOUND, False
    licence = eb._fetch_image_license(filename) if filename else None
    if licence is None:  # Commons gave no answer: never stored as a licence
        return bs.FAILED, False
    entry = _vetted_entry(
        person_name, person_data, page, image_url, licence, grok_client
    )
    if isinstance(entry, dict):
        person_data["images"] = [entry] + [
            i for i in person_data.get("images") or [] if i
        ]
        observe("biographies", "lead_photo_added", status="ok", person=person_name[:60])
        return bs.FOUND, True
    return {None: bs.NOT_FOUND, _DUPLICATE: bs.FOUND}.get(entry, bs.FAILED), False


def _holds(person_data: Dict[str, Any], image_url: str) -> bool:
    return any(
        isinstance(i, dict) and i.get("url") == image_url
        for i in person_data.get("images") or []
    )


def _decodable(body: bytes, image_url: str) -> bool:
    """Without a vision client nothing else opens the image before it is stored: read its header
    with Pillow (no pixel decode) and refuse one that is not an image or has more pixels than the
    vision step decodes (a decompression bomb is never stored). Said when refused."""
    from io import BytesIO

    from PIL import Image

    from src.extraction.equipment import _DECODE_FORMATS, _VISION_MAX_PIXELS
    from src.utils.url_hygiene import redact_url

    try:
        with Image.open(BytesIO(body), formats=_DECODE_FORMATS) as img:
            pixels = img.width * img.height
    except Exception as e:  # noqa: BLE001 - any decoder error: not an image
        observe_warn_counted(
            "biographies",
            "lead_photo_not_image",
            key=(type(e).__name__,),
            err=type(e).__name__,
            url=redact_url(image_url)[:200],
            note="a lead image could not be opened as an image, so it was not stored; asked "
            "again next run. If it repeats, open the image URL",
        )
        return False
    if pixels > _VISION_MAX_PIXELS:
        observe_warn_counted(
            "biographies",
            "lead_photo_too_large",
            key=("pixels",),
            pixels=pixels,
            url=redact_url(image_url)[:200],
            note="a lead image has more pixels than the image checks decode, so it was not "
            "stored (possible decompression bomb); no action unless the image is wanted, then "
            "downscale it by hand",
        )
        return False
    return True


def _fetched(image_url: str, grok_client: Any) -> Optional[bytes]:
    """The image's bytes (said when it cannot be fetched), or None; without a vision client also
    only bytes ``_decodable`` accepts."""
    from src.enrichment import portrait_check as pc

    body = pc.fetch_image(image_url)  # said (counted, with the status) when it fails
    if body is not None and grok_client is None and not _decodable(body, image_url):
        return None
    return body


def _vetted_bytes(
    person_name: str, person_data: Dict[str, Any], image_url: str, grok_client: Any
) -> "Optional[tuple[bytes, Any, Dict[str, Any]] | str]":
    """``(bytes, portrait verdict, stored)`` for an image that is fetched, passes the portrait check
    and is stored; None when the check threw it away; ``"failed"`` when it could not be fetched or
    stored; ``"duplicate"`` when its bytes are on the record already."""
    from src.enrichment import portrait_check as pc
    from src.utils import find_pages

    body = _fetched(image_url, grok_client)
    if body is None:
        return _FAILED
    verdict = pc.vet(
        body, person_name, pc.PERSON, image_url, pc.year_range(person_data), grok_client
    )
    if not verdict.keep:
        return None  # thrown away: counted and warned by portrait_check
    ext = _EXT.search(image_url.split("?", 1)[0])
    stored = find_pages.keep_photo(body, ext.group(1) if ext else "")
    if not stored["photo_kept"]:
        return _FAILED  # find_pages said why
    if any(
        isinstance(i, dict) and i.get("sha256") == stored["sha256"]
        for i in person_data.get("images") or []
    ):
        return _DUPLICATE
    return body, verdict, stored


def _vetted_entry(
    person_name: str,
    person_data: Dict[str, Any],
    page: Dict[str, str],
    image_url: str,
    licence: str,
    grok_client: Any,
) -> "Optional[Dict[str, Any] | str]":
    """The ``images[]`` entry for a vetted, stored image (see ``_vetted_bytes`` for the others)."""
    from src.enrichment import portrait_check as pc
    from src.enrichment import web_photos
    from src.enrichment.photo_licence import plain_text
    from src.extraction.equipment import _compute_image_hash

    got = _vetted_bytes(person_name, person_data, image_url, grok_client)
    if got is None or isinstance(got, str):
        return got
    body, verdict, stored = got
    fields = pc.image_fields(verdict)
    sure = verdict.verdict == pc.YES
    entry = web_photos.photo_entry(
        url=image_url,
        source="wikipedia",
        caption=page["title"],
        page_url=page["url"],
        page_sha256=None,
        stored=stored,
        phash=_compute_image_hash(body),
        vision_reason=fields["vision_reason"],
        period_photo=None,
        licence_text=licence,
        needs_review=not sure,
        review_reason=(
            None
            if sure
            else "the portrait check could not confirm the image (vision_reason)"
        ),
        vision_checked_at=fields.get("vision_checked_at"),
        vision_verified=sure,
    )
    # a licence the file page states is the evidence; "unknown" leaves the assumption as it is
    if licence != "unknown":
        entry["copyright_status"] = plain_text(licence) or entry["copyright_status"]
    key = f"people#{person_data.get('PersonID') or ''}"
    return web_photos.attach_record(entry, key, person_name)

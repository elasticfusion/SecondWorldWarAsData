"""Unit-patch acquisition for people_groups (ARTIFACT_STORE_DESIGN.md, M0).

Given candidate image URLs for a military unit, select and durably store the
SINGLE highest-resolution image that Grok VISION confirms is that unit's
shoulder-sleeve insignia / patch. Fail-closed: no vision client, a vision error,
or no confirmed patch -> store nothing (null-over-fake).

Flow:
  1. Download every candidate IMAGE URL (SSRF-vetted) and measure it (no paid call).
  2. Ask Grok vision "is this a unit patch for {unit}?" on the bytes, largest first, and stop
     at the first confirmed one (= the largest confirmed).
  3. Store its master via artifact_store; return a ``unit_patch`` record for the group.
"""

from __future__ import annotations

import base64
import contextlib
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from src.utils import artifact_store
from src.grok_client import BatchModeCollecting
from src.utils.clock import utc_now_iso
from src.utils.observe import observe_warn_counted

logger = logging.getLogger(__name__)

_MAX_BYTES = 15 * 1024 * 1024  # 15 MB cap per candidate image
# Strict decoded-pixel cap (defuse image/decompression bombs: a few-KB file can
# decode to billions of pixels). ~50 MP is far above any real unit patch.
_MAX_PIXELS = 50_000_000
# Most candidates downloaded per unit (at most one paid vision call is spent per readable image,
# largest first, stopping at the first confirmed).
_MAX_CANDIDATES = 6
# What vision looked at: the prepared (resized/re-encoded) derivative of the STORED bytes.
VISION_INPUT = "prepared_from_stored"
_VISION_SYSTEM = "You identify military unit insignia in images. Answer strictly."
VISION_KIND = "unit_patch_vision"  # request-bound (request_identity.REQUEST_BOUND)
FETCH_PROVIDER = (
    "unit-patch"  # fetch_provenance provider of the stored patch's download
)


def _safe_url(url: str) -> Optional[str]:
    """SSRF gate for an attacker-influenceable candidate URL (OpenSERP results).
    Returns the https URL iff it is well-formed AND its host resolves to ONLY public IPs
    (DNS-rebinding/metadata defense), else None. Delegates to the shared
    url_hygiene.vet_url_for_fetch chokepoint; _download re-vets + pins as defense-in-depth.
    """
    from src.utils.url_hygiene import vet_url_for_fetch

    vet = vet_url_for_fetch(url, scope="unit_patch")
    return vet.url if vet is not None else None


def _vision_prompt(unit_name: str, nationality: str) -> str:
    return (
        f"Does this image show the official shoulder-sleeve insignia (unit patch) "
        f'of the {nationality} military unit "{unit_name}" from World War II?\n'
        "It must be the PATCH/INSIGNIA itself (a cloth/embroidered emblem), NOT a "
        "photograph of soldiers, a map, a vehicle, or a document.\n"
        'Return ONLY JSON: {"is_patch": true|false}.'
    )


def _vision_is_patch(
    image_bytes: bytes, unit_name: str, nationality: str, grok_client: Any
) -> Optional[Dict[str, Optional[str]]]:
    """Grok-vision verdict on the BYTES that will be stored (sent base64, never fetched again by
    URL; vision sees the prepared derivative of those bytes): ``{"model", "request_id",
    "checked_at"}`` when the image is the
    unit's shoulder-sleeve insignia, else None (no client / unusable image / error / non-YES).
    Fail-closed. A queued batch request raises ``BatchModeCollecting`` (not a rejection).
    """
    if not grok_client or not image_bytes:
        return None
    from src.enrichment.openserp_enrichment import _model_for
    from src.extraction.equipment import _prepare_image_for_vision

    prepared, problem = _prepare_image_for_vision(image_bytes)
    if prepared is None:  # about the bytes: not something vision can look at
        logger.debug("patch candidate not sent to vision: %s", problem)
        return None
    prompt = _vision_prompt(unit_name, nationality)
    b64 = base64.b64encode(prepared).decode("ascii")
    try:
        result = grok_client.extract_json_with_image_base64(
            prompt=prompt,
            image_base64=b64,
            system_prompt=_VISION_SYSTEM,
            temperature=0.0,
            use_cache=True,
            cache_type=VISION_KIND,
        )
    except BatchModeCollecting:
        raise  # queued for the batch, not a rejection
    except Exception as e:  # noqa: BLE001 - fail-closed
        observe_warn_counted(
            "unit_patch",
            "vision_failed",
            key=(type(e).__name__,),
            err=type(e).__name__,
            note="no vision answer: the candidate is skipped and the unit is asked again "
            "next run. If this repeats, check Grok availability / the XAI key",
        )
        return None
    checked_at = utc_now_iso()  # the vision call's time, not the download's
    if not (isinstance(result, dict) and result.get("is_patch") is True):
        return None
    try:
        rid = grok_client.vision_base64_request_id(
            prompt, b64, VISION_KIND, _VISION_SYSTEM
        )
    except Exception:  # noqa: BLE001 - provenance field: unknown is recorded as null
        rid = None
    return {
        "model": _model_for(grok_client, VISION_KIND) or None,
        "request_id": rid,
        "checked_at": checked_at,
    }


def _download(image_url: str) -> Optional[bytes]:
    """Download image bytes (capped, streamed, NO redirects), PINNED to a vetted IP. Caller must
    pass an already-clean_url'd URL. Redirects are disabled because a redirect reopens SSRF (a
    clean host can 302 -> 169.254.169.254). We re-resolve+vet the host HERE and pin the connection
    to a vetted IP (keeping Host + TLS SNI = host) so a DNS rebind between _safe_url's earlier check
    and this fetch cannot reach an internal address (§1.0d). None on any error / unsafe host.
    """
    from src.utils.url_hygiene import _pinned_get, redact_url, resolved_host_is_safe

    shown = redact_url(image_url)
    try:
        host = (urlparse(image_url).hostname or "").lower()
        vetted = resolved_host_is_safe(host)
        if not host or vetted is None:
            logger.debug("patch download blocked (host resolves non-public): %s", host)
            return None
        headers = {"User-Agent": "WWII-DataPipeline/1.0 (+research; contact in repo)"}
        resp = _pinned_get(image_url, host, vetted, timeout=30, headers=headers)
        with contextlib.closing(resp):
            if resp.status_code != 200:
                logger.debug("patch download non-200 (%s): %s", resp.status_code, shown)
                return None
            buf = bytearray()
            for chunk in resp.iter_content(8192):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > _MAX_BYTES:
                    logger.debug("patch candidate exceeds cap, skipping: %s", shown)
                    return None
            return bytes(buf)
    except Exception as e:  # noqa: BLE001
        logger.debug("patch download failed for %s: %s", shown, e)
        return None


def _dimensions(data: bytes) -> Optional[tuple]:
    """(width, height) via PIL, or None if unreadable / a decompression bomb
    (treated as not a usable image). Enforces a strict decoded-pixel cap."""
    try:
        import io

        from PIL import Image

        # Hard cap decoded pixels (bomb defense); PIL raises if exceeded.
        prev = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = _MAX_PIXELS
        try:
            with Image.open(io.BytesIO(data)) as img:
                img.verify()  # force header/bomb check without full decode
            with Image.open(io.BytesIO(data)) as img2:
                w, h = int(img2.width), int(img2.height)
        finally:
            Image.MAX_IMAGE_PIXELS = prev
        if w <= 0 or h <= 0 or (w * h) > _MAX_PIXELS:
            return None
        return (w, h)
    except Exception as e:  # noqa: BLE001 (incl. PIL DecompressionBombError)
        logger.debug("patch candidate not a readable/safe image: %s", e)
        return None


def _clean_page_url(page_url: Optional[str]) -> Optional[str]:
    """The page a candidate was found on, for provenance: http(s) only (a javascript:/file:/data:
    value is attacker text, not a source), credential/tracking params removed. None otherwise.
    """
    from src.utils.url_hygiene import clean_url, redact_url

    if not isinstance(page_url, str) or urlparse(page_url.strip()).scheme not in (
        "http",
        "https",
    ):
        return None
    cleaned = clean_url(page_url.strip())
    return cleaned if cleaned else redact_url(page_url.strip())


def _ext_for(url: str, content_type: str) -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "gif" in ct:
        return ".gif"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif"} else ".jpg"


def _fetch_and_measure(url: str) -> Optional[tuple]:
    """(bytes, (width, height), fetched_at) of one download, or None: not fetched, or not a
    readable/safe image (then no paid vision call is made)."""
    data = _download(url)
    if not data:
        return None
    fetched_at = utc_now_iso()
    dims = _dimensions(data)
    return (data, dims, fetched_at) if dims else None


def _fetch_patch_candidate(cand: Dict[str, str], seen: set) -> Optional[Dict[str, Any]]:
    """SSRF-gate, download ONCE and measure one candidate (no paid call). Mutates `seen` for
    dedup. Returns {url,title,page_url,data,width,height,area,fetched_at} or None to skip.
    """
    raw = (cand or {}).get("url", "")
    if not raw:
        return None
    # SSRF gate FIRST: clean + require public-resolving host before ANY fetch. Reject
    # private/metadata/rebind.
    url = _safe_url(raw)
    if not url or url in seen:
        return None
    seen.add(url)
    got = _fetch_and_measure(url)
    if got is None:
        return None
    data, dims, fetched_at = got
    return {
        "url": url,
        "title": (cand or {}).get("title", ""),
        "page_url": _clean_page_url((cand or {}).get("page_url")),
        "fetched_at": fetched_at,
        "data": data,
        "width": dims[0],
        "height": dims[1],
        "area": dims[0] * dims[1],
    }


def _evaluate_patch_candidate(
    cand: Dict[str, str],
    unit_name: str,
    nationality: str,
    grok_client: Any,
    seen: set,
) -> Optional[Dict[str, Any]]:
    """SSRF-gate, download ONCE, measure, then vision-confirm those same bytes (one candidate).

    Order: _safe_url -> _download -> _dimensions -> _vision_is_patch(bytes). The bytes that
    vision verified are the bytes stored (the vision call carries them base64; nothing is fetched
    a second time). Mutates `seen` for dedup. Returns {url,title,page_url,data,width,height,area,
    fetched_at,vision} or None to skip."""
    fetched = _fetch_patch_candidate(cand, seen)
    if fetched is None:
        return None
    vision = _vision_is_patch(fetched["data"], unit_name, nationality, grok_client)
    if not vision:
        return None
    return {**fetched, "vision": vision}


def _select_best_patch(
    candidates: List[Dict[str, str]],
    unit_name: str,
    nationality: str,
    grok_client: Any,
) -> Optional[Dict[str, Any]]:
    """The highest-resolution VISION-CONFIRMED patch among candidates, paying for as few vision
    calls as possible: every candidate is SSRF-gated, downloaded and measured first (free), then
    the decodable ones go to vision LARGEST FIRST and the first confirmed one wins (it is the
    largest confirmed). Returns the winning entry (without ``area``) or None."""
    fetched: List[Dict[str, Any]] = []
    seen: set = set()
    for cand in candidates:
        if len(seen) >= _MAX_CANDIDATES:  # bound downloads per unit
            break
        got = _fetch_patch_candidate(cand, seen)
        if got is not None:
            fetched.append(got)
    if not fetched:
        observe_warn_counted(
            "unit_patch",
            "no_decodable_candidate",
            key=(unit_name,),
            unit=unit_name[:80],
            candidates=len(candidates),
            note="None of a unit's patch image candidates could be downloaded as a readable "
            "image (blocked host, non-200, too large or not an image), so no vision call was "
            "made and no patch stored. If this is common, check the image search results "
            "(url must be an image file) and the download errors in the DEBUG log",
        )
        return None
    for item in sorted(fetched, key=lambda c: c["area"], reverse=True):
        vision = _vision_is_patch(item["data"], unit_name, nationality, grok_client)
        if vision:
            return {k: v for k, v in {**item, "vision": vision}.items() if k != "area"}
    return None


def acquire_unit_patch(
    candidates: List[Dict[str, str]],
    *,
    group_id: str,
    unit_name: str,
    nationality: str,
    grok_client: Any,
    output_root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Select + store the single highest-resolution vision-confirmed unit patch.

    ``candidates`` are ``{"url","title",...}`` dicts (e.g. OpenSERP image hits).
    Returns a ``unit_patch`` record (url, local_path, source, caption, vision_verified, width,
    height, sha256 + the web_photos provenance set: source_page_url, fetched_at,
    copyright_status, vision model / request id / time, fetch_event_id) or None if nothing is
    confirmed.
    Fail-closed + fail-safe: never raises."""
    if not grok_client or not candidates or not group_id:
        return None
    if output_root is None:
        # No synced local store root (e.g. the S3-storage-based SQS worker). Writing
        # a master to ./artifacts there would NEVER sync -> a durable dangling
        # pointer. Skip rather than lie. (M1: give the worker an S3-backed store.)
        observe_warn_counted(
            "unit_patch",
            "no_output_root",
            key=("output_root_none",),
            note="Unit patches are skipped in this process: it has no synced artifact root "
            "(output_root=None, e.g. the S3-storage SQS worker), so no unit gets a patch. Give "
            "the worker an S3-backed artifact store, or run unit-patch acquisition where "
            "output_root is set",
        )
        return None

    best = _select_best_patch(candidates, unit_name, nationality, grok_client)

    if not best:
        return None  # null-over-fake: no confirmed patch -> store nothing

    manifest = artifact_store.store_master(
        best["data"],
        source="openserp",
        artifact_id=group_id,
        filename=f"unit_patch{_ext_for(best['url'], '')}",
        content_type="image",
        status="stored",
        provenance={
            "kind": "unit_patch",
            "url": best["url"],
            "group_id": group_id,
            "unit_name": unit_name,
            "nationality": nationality,
        },
        output_root=output_root,
    )
    if not manifest:
        return None

    from src.enrichment.web_photos import COPYRIGHT_ASSUMED

    return {
        "url": best["url"],
        "local_path": manifest["local_path"],
        "source": "openserp",
        "candidate_source": "openserp",
        "caption": best["title"],
        "vision_verified": True,
        "vision_check": "verified",
        "vision_checked_at": best["vision"]["checked_at"],
        "vision_input": VISION_INPUT,
        "vision_model": best["vision"]["model"],
        "vision_request_id": best["vision"]["request_id"],
        "width": best["width"],
        "height": best["height"],
        "sha256": manifest["sha256"],
        "source_page_url": best["page_url"],
        "fetched_at": best["fetched_at"],
        "copyright_status": COPYRIGHT_ASSUMED,
        "fetch_event_id": _record_fetch(best, group_id, manifest["sha256"]) or None,
    }


def _record_fetch(best: Dict[str, Any], group_id: str, sha256: str) -> str:
    """The fetch-provenance event of the stored patch's download (what was fetched, when, the
    page it was on, its checksum). Fail-safe: '' when it could not be recorded (said by
    fetch_provenance)."""
    from src.utils import fetch_provenance as fp
    from src.utils.url_hygiene import redact_url

    return fp.record_fetch_event(
        provider=FETCH_PROVIDER,
        endpoint=redact_url(best["url"]),
        kind=fp.STRUCTURED,
        request_params={"group_id": group_id, "page_url": best["page_url"]},
        http_status=200,
        outcome=fp.HIT,
        result_summary=f"sha256={sha256} {best['width']}x{best['height']}",
        queried_at=best["fetched_at"],
    )

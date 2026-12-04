"""
OpenSERP integration for external maps search.

Uses real search engines (Google, Bing, DuckDuckGo) via OpenSERP
instead of asking Grok to search (which causes hallucinations).
"""

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse

from src.extraction.map_common import base_map_record, external_map_fields
from src.extraction.search_external_maps import (
    VerificationUnavailable,
    _verify_map_relevance,
    fetch_or_unknown,
)
from src.grok_client import BatchModeCollecting, GrokClient
from src.utils.batch_pending import Pending
from src.utils.clock import utc_today_iso
from src.utils.http_pool import BROWSER_USER_AGENT
from src.utils.ids import new_ulid

# User-Agent to avoid bot detection
USER_AGENT = BROWSER_USER_AGENT

logger = logging.getLogger(__name__)


def _is_trusted_domain(domain: str) -> bool:
    """Check if domain is trusted (.gov or .edu)."""
    return domain.endswith(".gov") or domain.endswith(".edu")


def _find_license_link(
    html: str, base_url: str, page_timeout: int, headers: dict
) -> tuple[str, str]:
    """Find and fetch license page from HTML links. Returns (license_text, license_url)."""
    import re

    license_link_patterns = [
        r'href=["\']([^"\']*(?:copyright|license|terms)[^"\']*)["\']',
    ]

    for pattern in license_link_patterns:
        matches = re.findall(pattern, html, re.IGNORECASE)
        if matches:
            link = matches[0]
            if not link.startswith("http"):
                link = f"{base_url}/{link.lstrip('/')}"
            # a transient failure raises VerificationUnavailable (UNKNOWN), never "no license"
            response = fetch_or_unknown(
                link, timeout=page_timeout, headers=headers, stage="license"
            )
            if response is not None:
                logger.info(f"   📄 Found license page via link: {link}")
                return response.text[:10000], link

    return "", ""


def _try_common_license_paths(
    base_url: str, page_timeout: int, headers: dict
) -> tuple[str, str]:
    """Try common license page paths. Returns (license_text, license_url)."""
    license_paths = [
        "/terms",
        "/terms-of-use",
        "/license",
        "/copyright",
        "/about/terms",
        "/legal",
        "/terms-and-conditions",
    ]

    for path in license_paths:
        # a 404 is a real "no such page"; a timeout / 429 / 5xx raises VerificationUnavailable
        response = fetch_or_unknown(
            f"{base_url}{path}", timeout=page_timeout, headers=headers, stage="license"
        )
        if response is not None:
            logger.info(f"   📄 Found license page: {path}")
            return response.text[:10000], f"{base_url}{path}"

    return "", ""


def _extract_footer_license(html: str) -> str:
    """Extract license info from page footer/copyright sections."""
    import re

    patterns = [
        r"(?i)<footer.*?>(.*?)</footer>",
        r"(?i)copyright.*?(?=<|$).{0,500}",
        r"(?i)license.*?(?=<|$).{0,500}",
        r"(?i)terms.*?(?=<|$).{0,500}",
    ]

    license_text = ""
    for pattern in patterns:
        matches = re.findall(pattern, html, re.DOTALL)
        if matches:
            license_text += " ".join(matches[:3])
            if len(license_text) > 2000:
                break

    return license_text


def _discard_license_answer(prompt: str, grok_client: GrokClient) -> None:
    """Evict the cached unusable licence answer (extract_json caches any JSON that parses; same
    request key as supplemental_advanced._discard_unusable_answer), so the next run asks again.
    """
    discard = getattr(type(grok_client), "discard_cached_completion", None)
    if discard is None:
        return
    try:
        grok_client.discard_cached_completion(
            prompt, temperature=0.0, cache_type="license_check"
        )
    except Exception as e:  # noqa: BLE001 - best effort; the check is already UNKNOWN
        logger.debug("Could not discard the licence answer: %s", e)


def _analyze_license_with_grok(
    domain: str, url: str, license_text: str, grok_client: GrokClient
) -> tuple[bool, str]:
    """Analyze license terms with Grok. Returns (allowed, license_url)."""
    from src.utils.prompt_loader import render_prompt
    from src.utils.url_hygiene import scrub

    # the page cannot close its own fence (prompts/license_check.yaml: <<<PAGE ... PAGE>>>)
    fenced = scrub(license_text).replace("PAGE>>>", "PAGE> >>")
    prompt = render_prompt("license_check", url=scrub(url), page_content=fenced)

    result = grok_client.extract_json(
        prompt=prompt, cache_type="license_check", temperature=0.0
    )

    # prompts/license_check.yaml answers {"license", "non_commercial_allowed", ...}
    allowed = result.get("non_commercial_allowed") if isinstance(result, dict) else None
    if not isinstance(allowed, bool):
        _discard_license_answer(
            prompt, grok_client
        )  # else the bad answer repeats every run
        raise VerificationUnavailable(
            "license", "the answer has no boolean non_commercial_allowed"
        )
    logger.info(
        f"   📋 License: {result.get('license', 'Unknown')} - {result.get('reason', 'Unknown')}"
    )
    if not allowed:  # only a real "not allowed" answer blacklists the domain
        _add_to_blacklist(domain, url)
        logger.warning(f"   🚫 Added {domain} to blacklist (license prohibits use)")
    return allowed, url


def _license_from_page_links(
    url: str, base_url: str, page_timeout: int, headers: dict
) -> tuple:
    """Try license page via links on the page. Returns (text, license_url) or ("", "").
    Raises ``VerificationUnavailable`` on a transient fetch failure."""
    # a transient failure raises VerificationUnavailable: never "no license found"
    response = fetch_or_unknown(
        url, timeout=page_timeout, headers=headers, stage="license"
    )
    if response is not None:
        text, found_url = _find_license_link(
            response.text, base_url, page_timeout, headers
        )
        if text:
            return text, found_url
    return "", ""


class TermsUnreadable(Exception):
    """The terms page answered permanently (blocked host, 403/404): the terms cannot be read, so
    the licence is NOT known to be free. A rejection (never "public domain") that does not
    blacklist the domain and does not retry."""


def _license_from_footer(url: str, page_timeout: int, headers: dict) -> tuple:
    """Check main page footer for license text. Returns (text, url), or ("", "") when the page
    answered but states no license. Raises ``VerificationUnavailable`` on a transient failure
    (timeout, 429, 5xx) and ``TermsUnreadable`` on a permanent one (blocked host, 4xx).
    """
    response = fetch_or_unknown(
        url, timeout=page_timeout, headers=headers, stage="license"
    )
    if response is None:
        raise TermsUnreadable(url)
    text = _extract_footer_license(response.text)
    return (text, url) if text else ("", "")


def _find_license_text(url: str, page_timeout: int, headers: dict) -> tuple:
    """Try to find license text from a URL. Returns (text, license_url)."""
    base_url = f"{urlparse(url).scheme}://{urlparse(url).netloc}"

    # Try license page via links on the page
    text, found_url = _license_from_page_links(url, base_url, page_timeout, headers)
    if text:
        return text, found_url

    # Try common paths
    text, found_url = _try_common_license_paths(base_url, page_timeout, headers)
    if text:
        return text, found_url or url

    # Check main page footer
    text, found_url = _license_from_footer(url, page_timeout, headers)
    if text:
        return text, found_url

    return "", url


def _check_license_terms(
    url: str, grok_client: GrokClient, page_timeout: int = 10
) -> tuple[bool, str]:
    """Check if website allows non-commercial use of images.

    Args:
        url: URL to check
        grok_client: Grok API client
        page_timeout: Timeout for page download

    Returns: (allowed, license_url) - True if non-commercial use allowed, False when the terms
    forbid it. Returns False when the terms page is permanently unreadable (blocked host / 4xx).
    Raises ``VerificationUnavailable`` when undecided (Grok error, transient fetch failure, answer without ``non_commercial_allowed``): never a rejection.
    """
    try:
        domain = urlparse(url).netloc

        if _is_trusted_domain(domain):
            logger.info(f"   ✅ Trusted domain ({domain}) - skipping license check")
            return True, url

        headers = {"User-Agent": USER_AGENT}
        license_text, license_url = _find_license_text(url, page_timeout, headers)

        if not license_text or len(license_text) < 50:
            logger.info(f"   ✅ No license found for {domain} - assuming public domain")
            return True, url

        return _analyze_license_with_grok(domain, url, license_text, grok_client)

    except (BatchModeCollecting, VerificationUnavailable):
        raise  # queued for the batch / unknown: not an answer
    except TermsUnreadable:
        logger.info(f"   🚫 Terms not readable for {url}: treated as rejected")
        return False, url
    except Exception as e:
        raise VerificationUnavailable("license", f"{type(e).__name__}: {e}") from e


_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def _add_to_blacklist(domain: str, url: str = "") -> None:
    """Add domain to blacklist file with comment showing the URL. Both values come from a
    hostile page's world: control characters are stripped and the domain must be a plain
    hostname (a port is dropped), so neither can inject YAML lines."""
    from src.utils.url_hygiene import scrub

    domain = re.sub(r":\d+$", "", scrub(domain).strip().lower())
    url = " ".join(scrub(url).split())
    if not _HOSTNAME.match(domain):
        logger.error(
            f"   ❌ Not blacklisting {domain[:80]!r}: not a hostname; add the real domain to "
            "config/domain_blacklist.yaml by hand if it should be blocked"
        )
        return
    blacklist_file = Path("config/domain_blacklist.yaml")

    try:
        # Read entire file
        if not blacklist_file.exists():
            return

        with open(blacklist_file) as f:
            lines = f.readlines()

        # Check if domain already exists
        if any(f"- {domain}\n" in line for line in lines):
            return  # Already blacklisted

        # Find the blacklist section and insert before source_material_paths
        insert_index = None
        for i, line in enumerate(lines):
            if line.startswith("source_material_paths:"):
                insert_index = i
                break

        if insert_index is None:
            # No source_material_paths, append to end
            insert_index = len(lines)

        # Insert domain and comment
        lines.insert(insert_index, f"- {domain}\n")
        if url:
            lines.insert(insert_index + 1, f"# Blacklisted: {url} (license rejected)\n")

        # Write back
        with open(blacklist_file, "w") as f:
            f.writelines(lines)

        logger.info(f"   ✅ Added {domain} to domain_blacklist.yaml")

    except Exception as e:
        logger.error(f"   ❌ Failed to update blacklist: {e}")


def search_with_openserp(
    place_name: str,
    date: Optional[str],
    limit: int = 50,
    openserp_url: str = "http://localhost:7001",
) -> Optional[List[Dict[str, Any]]]:
    """Search for maps using OpenSERP (real search engines).

    Returns: List of search results with url, title, description, engine; ``[]`` when the search
    answered with nothing; ``None`` when it FAILED (tool missing or erroring, timeout, bad output),
    which is not an answer: the caller must not mark the place searched (TODO gap 13).
    """
    try:
        # Build search query
        year = ""
        if date:
            year = date.split("-")[0]
        query = f'WWII map "{place_name}" {year}'.strip()

        # Log the search URL
        import urllib.parse

        encoded_query = urllib.parse.quote(query)
        search_url = f"{openserp_url}/mega/search?text={encoded_query}&engines=google,bing,duckduckgo&limit={limit}"
        logger.info(f"   OpenSERP URL: {search_url}")

        # Run Go search tool
        cmd = [
            "./tools/search_maps",
            "-place",
            place_name,
            "-limit",
            str(limit),
            "-openserp",
            openserp_url,
        ]

        if date:
            cmd.extend(["-date", date])

        result = subprocess.run(  # nosec B603 B404
            cmd,
            capture_output=True,
            text=True,
            timeout=120,  # OpenSERP can take 40-60 seconds per search
        )

        if result.returncode != 0:
            return _search_failed(place_name, f"exit {result.returncode}")
        found = json.loads(result.stdout)
        if not isinstance(found, list):
            return _search_failed(place_name, "output is not a list")
        return found

    except subprocess.TimeoutExpired:
        return _search_failed(place_name, "timeout >120s")
    except FileNotFoundError:
        return _search_failed(place_name, "./tools/search_maps is not in this image")
    except Exception as e:  # pylint: disable=broad-exception-caught
        return _search_failed(place_name, type(e).__name__)


def _search_failed(place_name: str, reason: str) -> Optional[List[Dict[str, Any]]]:
    """Log a failed external map search (not an answer: the place stays unsearched)."""
    logger.warning(
        "OBSERV openserp_maps.search_failed place=%r reason=%s status=warn - the place is left "
        "unsearched and is tried again next run; if the tool is missing, build it "
        "(go build -o tools/search_maps tools/search_maps.go) and COPY it in the Dockerfile, or set "
        "external_maps.enabled: false",
        place_name[:80],
        reason,
    )
    return None


def _get_event_context(place_data: dict) -> tuple[str, Optional[str]]:
    """Extract event context and date from place data. Returns (event_context, date)."""
    event_mentions = place_data.get("event_mentions", [])
    event_context = "WWII operations"
    date = None

    if event_mentions:
        first_mention = event_mentions[0]
        event_name = first_mention.get("Event_Name", "")
        sub_event_name = first_mention.get("Sub_event_Name", "")
        if event_name and sub_event_name:
            event_context = f"{event_name} - {sub_event_name}"

    return event_context, date


def _check_duplicate_map(url: str, output_dir: Path) -> bool:
    """Check if map URL already exists in output. Returns True if duplicate."""
    existing = list(output_dir.glob("*.json"))
    for existing_file in existing:
        if existing_file.name in ("index.json", "duplicate_report.json"):
            continue
        try:
            with open(existing_file) as f:
                existing_data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue  # malformed/non-record file -> skip (don't drop the whole place)
        if existing_data.get("external_source_url") == url:
            return True
    return False


def _download_map_image(
    url: str,
    map_id: str,
    image_storage_path: str,
    page_timeout: int,
    image_timeout: int,
    approved_image_url: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Download map image to storage. Returns (success, image_path).

    ``approved_image_url`` is the exact image the vision verifier approved — download THAT (not a
    re-extracted map_images[0], which could be a different/unverified image on the page). Only
    re-extract (and take the first) when no approved url is threaded (back-compat)."""
    try:
        from src.extraction.images import fetch_image_bytes

        storage_dir = Path(image_storage_path)
        storage_dir.mkdir(parents=True, exist_ok=True)

        if approved_image_url:
            img_url = approved_image_url
        else:
            from src.extraction.search_external_maps import _extract_map_images
            from src.utils.url_hygiene import safe_get

            headers = {"User-Agent": USER_AGENT}
            page_response = safe_get(url, timeout=page_timeout, headers=headers)
            if page_response is None or page_response.status_code != 200:
                logger.info(
                    "   ⚠ map page fetch yielded no content (blocked/non-200): %s", url
                )
                return False, None
            map_images = _extract_map_images(
                page_response.text, url, page_has_map_keyword=True
            )
            if not map_images:
                logger.info("   ⚠ no map images found on page: %s", url)
                return False, None
            img_url = map_images[0]["url"]

        # SSRF-safe image fetch (clean_url + resolved-host + no-redirect + size/content checks).
        img_bytes, ext = fetch_image_bytes(img_url)
        if not img_bytes:
            return False, None
        ext = (ext or "jpg").lstrip(".")
        if ext not in ["jpg", "jpeg", "png", "gif", "tif", "tiff"]:
            ext = "jpg"

        image_filename = f"{map_id}.{ext}"
        image_file_path = storage_dir / image_filename
        image_file_path.write_bytes(img_bytes)

        logger.info(f"   💾 Saved image: {image_filename}")
        return True, str(image_file_path)

    except Exception as e:
        logger.warning(f"   ⚠️  Failed to download image: {e}")
        return False, None


def _create_map_record(
    map_id: str,
    result: dict,
    place_data: dict,
    place_name: str,
    date: Optional[str],
    image_path: Optional[str],
    event_id: Optional[str] = None,
    event_name: Optional[str] = None,
    sub_event_id: Optional[str] = None,
    sub_event_name: Optional[str] = None,
) -> dict:
    """Create map record dictionary."""
    # Detect file format from image path
    file_format = None
    if image_path:
        ext = Path(image_path).suffix.lstrip(".")
        if ext in ("jpg", "jpeg", "png", "tif", "tiff", "gif", "pdf"):
            file_format = "jpg" if ext == "jpeg" else ext

    return {
        **base_map_record(
            map_id=map_id,
            map_title=result["title"],
            description=result.get("description", ""),
            map_type=None,
            source_url=result.get("url"),
            local_path=f"output/external_maps/{map_id}.json",
            local_image_path=image_path,
            file_format=file_format,
            storage_backend="filesystem",
            event_id=event_id,
            event_name=event_name,
            sub_event_id=sub_event_id,
            sub_event_name=sub_event_name,
            place_name=place_name,
            place_mention_id=None,
            date=date,
            date_mention_id=None,
        ),
        **external_map_fields(
            external_source=result["engine"].title(),
            external_source_url=result["url"],
            archive_id=None,
            license_="Unknown",
            license_url=None,
            date_created=None,
            creator=None,
            found_via=f"OpenSERP {result['engine']} search",
            found_date=utc_today_iso(),
        ),
    }


_MAP_VISION_KIND = (
    "external_maps_verification"  # search_external_maps._verify_map_relevance
)


def _process_search_result(
    result: dict,
    place_name: str,
    place_data: dict,
    date: Optional[str],
    event_context: str,
    grok_client: GrokClient,
    page_timeout: int,
    image_timeout: int,
    image_storage_path: Optional[str],
    output_dir: Path,
    downloaded_urls: set,
    event_id: Optional[str] = None,
    event_name: Optional[str] = None,
    sub_event_id: Optional[str] = None,
    sub_event_name: Optional[str] = None,
    trusted_hosts: Optional[Sequence[str]] = None,
) -> tuple[bool, int]:
    """Process a single search result. Returns (imported, skipped_count). D17: a find on a trusted
    host (Wikipedia / Wikimedia) is imported once Grok approves it; any other goes to a person
    (``map_finds.queue``) - and a find already queued is never judged by Grok again."""
    from src.extraction import map_finds

    url = result["url"]
    if url in downloaded_urls:
        logger.info(f"   ⏭  Already downloaded: {result['title'][:60]}...")
        return False, 1
    hosts = map_finds.DEFAULT_TRUSTED_HOSTS if trusted_hosts is None else trusted_hosts
    trusted = map_finds.is_trusted_host(url, hosts)
    if not trusted and not map_finds.can_queue(place_data, url):
        logger.info(f"   ⏭  Already in the review queue: {result['title'][:60]}...")
        return False, 1
    judged = _judge(result, place_name, date, event_context, grok_client, page_timeout, image_timeout, output_dir)  # fmt: skip
    if judged is None:
        return False, 0
    depicted, request_id, approved_image_url = judged
    draft = _create_map_record(
        new_ulid(), result, place_data, place_name, date, None,
        event_id, event_name, sub_event_id, sub_event_name,
    )  # fmt: skip
    _apply_depicted(draft, depicted, grok_client, request_id, approved_image_url or url)
    downloaded_urls.add(url)
    if not (trusted and map_finds.is_trusted_host(approved_image_url or url, hosts)):
        _queue_for_a_person(place_data, url, draft, approved_image_url, trusted)
        return False, 0
    timeouts = (page_timeout, image_timeout)
    ok = _import_trusted(
        draft, approved_image_url, image_storage_path, timeouts, output_dir
    )
    return ok, 0


def _import_trusted(
    draft: dict,
    image_url: Optional[str],
    image_storage_path: Optional[str],
    timeouts: tuple,
    output_dir: Path,
) -> bool:
    """A trusted-host find Grok approved becomes its record now (D17: no person needed)."""
    from src.extraction import map_finds

    record = map_finds.finished(
        draft,
        map_finds.trust(map_finds.TRUSTED_HOST, map_finds.OPENSERP),
        image_url,
        image_storage_path,
        timeouts,
    )
    if record is None or not map_finds.write(output_dir, record):
        return False
    logger.info(f"   ✅ Imported (trusted host): {str(draft.get('map_title'))[:60]}")
    return True


def _queue_for_a_person(
    place_data: dict,
    url: str,
    draft: dict,
    image_url: Optional[str],
    trusted_page: bool,
) -> None:
    """D17: a person decides (a trusted page whose image is elsewhere, too). Raises
    ``find_queue.FindNotStored`` when it could not be stored (the place is searched again).
    """
    from src.extraction import map_finds

    if trusted_page and not map_finds.can_queue(place_data, url):
        return
    try:
        map_finds.queue(
            place_data, url, draft, map_finds.OPENSERP, image_url,
            map_finds.image_sha256(image_url),
        )  # fmt: skip
    except map_finds.Refused as e:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(  # not retried: a retry would spend Grok again on the same find
            "map_finds",
            "not_queued",
            key=(str(e),),
            note="a map Grok approved was not queued for review: its image could not be "
            "fetched to pin it; check the image host (or the image fetch) if this repeats",
            url=url[:120],
        )


def _judge(
    result: dict,
    place_name: str,
    date: Optional[str],
    event_context: str,
    grok_client: GrokClient,
    page_timeout: int,
    image_timeout: int,
    output_dir: Path,
) -> Optional[tuple]:
    """Grok's validation of a web find (vision relevance, then the licence unless a government
    map) and the duplicate check: (depicted, request_id, approved_image_url), or None (refused).
    """
    url = result["url"]
    logger.info(f"   🔍 Verifying: {result['title'][:60]}...")
    is_relevant, is_government_map, approved_image_url, depicted, request_id = (
        _verify_map_relevance(
            map_url=url,
            map_title=result["title"],
            map_description=result.get("description", ""),
            place_name=place_name,
            date=date,
            event_context=event_context,
            grok_client=grok_client,
            page_timeout=page_timeout,
            image_timeout=image_timeout,
        )
    )
    if not is_relevant:
        logger.info("   ⚠  Rejected by verification")
        return None
    if not is_government_map:
        allowed, _ = _check_license_terms(
            url=url, grok_client=grok_client, page_timeout=page_timeout
        )
        if not allowed:
            logger.info("   ⚠  Rejected by license check")
            return None
    if _check_duplicate_map(url, output_dir):
        logger.info("   ⚠  Already imported")
        return None
    return depicted, request_id, approved_image_url


def _apply_depicted(
    record: dict,
    depicted: Any,
    grok_client: GrokClient,
    request_id: Any,
    image_url: str,
) -> None:
    """What the map shows (the vision answer that approved it), kept on the record with provenance
    (owner 2026-11-17: no longer recycled as a prose source)."""
    from src.extraction import map_depicted

    map_depicted.apply(
        record,
        depicted,
        map_depicted.provenance(
            map_depicted.verdict_for({"is_relevant": True, "depicted": depicted}),
            kind=_MAP_VISION_KIND,
            model=map_depicted.model_for(grok_client, _MAP_VISION_KIND),
            request_id=request_id,  # the approving vision request's id (provenance)
            image_url=image_url,
            found_in="openserp",
        ),
    )


def _is_map_derived_only(event_mentions: Any) -> bool:
    """True iff a place's provenance is ENTIRELY map-derived (every event_mention's book is
    'map-*'). Such places must not seed new map searches (map-as-source loop guard). A place with
    any prose source (or no mentions) returns False and searches normally."""
    ems = event_mentions or []
    books = [m.get("book") for m in ems if isinstance(m, dict)]
    return bool(books) and all(
        isinstance(b, str) and b.startswith("map-") for b in books
    )


def _event_fields(place_data: dict) -> tuple:
    """First event_mention's (context, date, EventID, Event_Name, Sub_eventID, Sub_event_Name)."""
    ems = place_data.get("event_mentions", []) or []
    if not ems:
        return "WWII operations", None, None, None, None, None
    first = ems[0]
    en = first.get("Event_Name", "")
    sn = first.get("Sub_event_Name", "")
    ctx = f"{en} - {sn}" if en and sn else "WWII operations"
    return (
        ctx,
        None,
        first.get("EventID"),
        en,
        first.get("Sub_eventID"),
        sn,
    )


def _unverified(url: str, err: VerificationUnavailable) -> None:
    """A candidate's verdict is UNKNOWN (an error, not a rejection): an actionable alert; the
    candidate is skipped and its place is left unmarked so the next run asks again."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "openserp_maps",
        "verification_unavailable",
        key=(err.stage, err.reason[:60]),
        note="Grok (vision/license) or a terms page did not answer, so a map was skipped "
        "UNJUDGED (not rejected) and its place will be searched again next run; check "
        "https://status.x.ai, the Grok key/credit and the map host if this repeats",
        stage=err.stage,
        reason=err.reason[:120],
        url=url[:120],
    )


def _process_results(
    results: list,
    place_name: str,
    place_data: dict,
    date: Optional[str],
    event_context: str,
    grok_client: GrokClient,
    page_timeout: int,
    image_timeout: int,
    image_storage_path: Optional[str],
    output_dir: Path,
    downloaded_urls: set,
    event_ids: tuple,
    trusted_hosts: Optional[Sequence[str]],
) -> tuple:
    """Judge a place's search results: (imported, skipped_downloaded, leave_unmarked) - unmarked
    when a find a person must see could not be stored or any verdict was unknown."""
    from src.utils.find_queue import FindNotStored

    imported = skipped_downloaded = 0
    unverified = False
    for result in results:
        try:
            event_id, event_name, sub_event_id, sub_event_name = event_ids
            was_imported, skipped = _process_search_result(
                result,
                place_name,
                place_data,
                date,
                event_context,
                grok_client,
                page_timeout,
                image_timeout,
                image_storage_path,
                output_dir,
                downloaded_urls,
                event_id=event_id,
                event_name=event_name,
                sub_event_id=sub_event_id,
                sub_event_name=sub_event_name,
                trusted_hosts=trusted_hosts,
            )
        except FindNotStored:
            return imported, skipped_downloaded, True
        except VerificationUnavailable as e:
            _unverified(result.get("url", ""), e)
            unverified = True
            continue
        imported += 1 if was_imported else 0
        skipped_downloaded += skipped
    return imported, skipped_downloaded, unverified


def _process_place_file(
    place_file: Path,
    idx: int,
    total: int,
    history,
    skip_searched: bool,
    search_limit: int,
    openserp_url: str,
    grok_client: GrokClient,
    page_timeout: int,
    image_timeout: int,
    image_storage_path: Optional[str],
    output_dir: Path,
    downloaded_urls: set,
    trusted_hosts: Optional[Sequence[str]] = None,
) -> tuple:
    """Process a single place file for map search. Returns (imported, skipped_searched, skipped_downloaded)."""
    with open(place_file) as f:
        place_data = json.load(f)

    place_name = place_data.get("current_name", "")
    if not place_name:
        return 0, 0, 0

    # LOOP GUARD (map-as-source): a place whose provenance is ONLY a map source must NOT seed new
    # map searches (else map -> place -> map -> ... recursion). Prose-sourced places search normally.
    if _is_map_derived_only(place_data.get("event_mentions")):
        logger.info(
            "OBSERV map_source.search_skipped place=%s reason=map_derived_only "
            "(loop guard: a map-derived place does not seed new map searches)",
            place_name,
        )
        return 0, 1, 0

    if skip_searched and history.has_searched(place_name):
        logger.info(f"[{idx}/{total}] {place_name} - ⏭️  Previously searched")
        return 0, 1, 0

    logger.info(f"[{idx}/{total}] {place_name}")

    event_context, date, event_id, event_name, sub_event_id, sub_event_name = (
        _event_fields(place_data)
    )

    results = search_with_openserp(
        place_name, date, limit=search_limit, openserp_url=openserp_url
    )

    if results is None:
        return (
            0,
            0,
            0,
        )  # the search failed (said by _search_failed): not an answer, not marked
    if not results:
        logger.info("   ⚠ No results from OpenSERP")
        history.mark_searched(place_name)  # an answer: nothing found
        return 0, 0, 0

    logger.info(f"   ✓ Found {len(results)} potential map(s) from OpenSERP")

    imported, skipped_downloaded, unmarked = _process_results(
        results,
        place_name,
        place_data,
        date,
        event_context,
        grok_client,
        page_timeout,
        image_timeout,
        image_storage_path,
        output_dir,
        downloaded_urls,
        (event_id, event_name, sub_event_id, sub_event_name),
        trusted_hosts,
    )
    if unmarked:
        # a find a person must see could not be stored, or a verdict was unknown (Grok / terms
        # page down): the place is searched again next run (said by find_queue / _unverified)
        return imported, 0, skipped_downloaded

    # marked only now (task 1.2f): a run killed while processing the results searches again
    history.mark_searched(place_name)
    return imported, 0, skipped_downloaded


def import_openserp_maps(
    places_dir: Path,
    output_dir: Path,
    grok_client: GrokClient,
    max_places: Optional[int] = None,
    search_limit: int = 50,
    openserp_url: str = "http://localhost:7001",
    page_timeout: int = 10,
    image_timeout: int = 30,
    image_storage_path: Optional[str] = None,
    skip_searched: bool = True,
    trusted_hosts: Optional[Sequence[str]] = None,
) -> int:
    """Search for maps using OpenSERP: a find Grok approves on a trusted host (Wikipedia /
    Wikimedia) is imported; any other goes to a person first (D17, ``map_finds``).

    Args:
        places_dir: Directory containing place JSON files
        output_dir: Directory to save imported maps
        grok_client: Grok API client for verification
        max_places: Maximum number of places to search (None for all)
        search_limit: Maximum results per search
        openserp_url: OpenSERP service URL
        page_timeout: Timeout for page downloads (seconds)
        image_timeout: Timeout for image downloads (seconds)
        image_storage_path: Path to store downloaded images (if enabled)
        skip_searched: Skip places that have been searched before

    Returns: Number of maps imported
    """
    from src.extraction.search_history import SearchHistory

    output_dir.mkdir(parents=True, exist_ok=True)

    # Initialize search history
    history = SearchHistory()
    downloaded_urls = history.get_downloaded_urls(output_dir)

    if skip_searched:
        logger.info(
            f"Search history: {len(history.searched_places)} places previously searched"
        )
    if downloaded_urls:
        logger.info(
            f"Found {len(downloaded_urls)} previously downloaded URLs (will skip)"
        )

    # Get all places
    place_files = sorted(places_dir.glob("*.json"))
    total_places = len(place_files)

    if max_places:
        place_files = place_files[:max_places]
        logger.info(
            f"Searching maps for {len(place_files)} of {total_places} places via OpenSERP (limited for testing)..."
        )
    else:
        logger.info(f"Searching maps for {len(place_files)} places via OpenSERP...")

    imported = 0
    skipped_searched = 0
    skipped_downloaded = 0
    pending = Pending()

    for idx, place_file in enumerate(place_files, 1):
        try:
            result_imported, result_skipped_s, result_skipped_d = _process_place_file(
                place_file,
                idx,
                len(place_files),
                history,
                skip_searched,
                search_limit,
                openserp_url,
                grok_client,
                page_timeout,
                image_timeout,
                image_storage_path,
                output_dir,
                downloaded_urls,
                trusted_hosts,
            )
            imported += result_imported
            skipped_searched += result_skipped_s
            skipped_downloaded += result_skipped_d
        except BatchModeCollecting as e:
            pending.note(
                e
            )  # queued for the batch: the next place's requests are queued too
            continue
        except Exception as e:
            logger.warning(f"Error processing {place_file.name}: {e}")
            continue

    # Summary
    if skipped_searched > 0:
        logger.info(f"\n⏭️  Skipped {skipped_searched} previously searched place(s)")
    if skipped_downloaded > 0:
        logger.info(f"⏭️  Skipped {skipped_downloaded} previously downloaded URL(s)")

    pending.raise_if_queued()  # batch rounds: the step is pending, the next pass has the answers
    return imported

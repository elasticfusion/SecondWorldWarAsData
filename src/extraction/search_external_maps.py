"""Search for external maps using Grok AI.

Automated workflow:
1. Read places from output/places/*.json
2. Extract place name, date, event context
3. Use Grok to search online for maps
4. Import found maps directly
"""

import json
import logging
from pathlib import Path
from typing import Optional, Dict, Any, List
import re

from src.grok_client import BatchModeCollecting, GrokClient
from src.utils.observe import observe_warn_counted

logger = logging.getLogger(__name__)

# Rate limiting: 1 request per 2 seconds (30 requests/minute)
RATE_LIMIT_DELAY = 2.0
# Image validation timeout
IMAGE_VALIDATION_TIMEOUT = 5.0
# User-Agent to avoid bot detection
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def _validate_map_data(map_data: Dict[str, Any]) -> bool:
    """Validate required fields in map data.

    Returns: True if valid, False otherwise
    """
    required = ["title", "external_source", "external_source_url"]
    return all(map_data.get(field) for field in required)


def _check_relevance(
    map_data: Dict[str, Any], place_name: str, date: Optional[str]
) -> bool:
    """Check if map is relevant to the search.

    Returns: True if relevant, False if likely hallucination
    """
    title = map_data.get("title", "").lower()
    description = map_data.get("description", "").lower()
    place_lower = place_name.lower()

    # STRICT: Require place name in title OR description
    place_mentioned = place_lower in title or place_lower in description

    # Check date range - WWII is 1939-1945 (with buffer)
    date_created = map_data.get("date_created", "")
    date_valid = True
    if date_created:
        try:
            year = int(date_created.split("-")[0])
            # Reject maps outside WWII era (1935-1950 buffer)
            date_valid = 1935 <= year <= 1950
        except (ValueError, IndexError):
            pass

    # BOTH must be true: place mentioned AND date valid
    return place_mentioned and date_valid


def _check_duplicate(output_dir: Path, external_source_url: str) -> bool:
    """Check if map already exists.

    Returns: True if duplicate found
    """
    if not external_source_url:
        return False

    for existing_file in output_dir.glob("*.json"):
        try:
            with open(existing_file, encoding="utf-8") as f:
                existing = json.load(f)
            if existing.get("external_source_url") == external_source_url:
                return True
        except Exception as e:  # nosec B112
            _step_failed(
                "duplicate_check",
                e,
                "an existing map record could not be read during the duplicate check, so a "
                "duplicate may be created; fix or remove the unreadable file in the output "
                "directory",
            )
            continue  # Skip invalid files
    return False


def _step_failed(op: str, error: BaseException, note: str) -> None:
    """One external-map search step failed (counted per op and error type, not one line per map)."""
    observe_warn_counted(
        "external_maps",
        "step_failed",
        key=(op, type(error).__name__),
        note=note,
        op=op,
        err=type(error).__name__,
    )


def _validate_image_url(url: Optional[str]) -> bool:
    """Validate that image URL is accessible and returns image content.

    Returns: True if URL returns 200 with image content, False otherwise
    """
    if not url:
        return False

    try:
        from src.utils.url_hygiene import safe_get

        # SSRF-safe GET (untrusted map image URL). safe_get caps the body; pass Range as a hint
        # and a small max_bytes so a server that ignores Range doesn't trigger a full read on a
        # validation-only probe.
        response = safe_get(
            url,
            timeout=IMAGE_VALIDATION_TIMEOUT,
            headers={"User-Agent": USER_AGENT, "Range": "bytes=0-1023"},
            max_bytes=65536,
        )
        if response is None:
            return False

        # Check status
        if response.status_code not in (200, 206):
            return False

        # Check content-type - reject HTML error pages
        content_type = response.headers.get("content-type", "").lower()
        if "text/html" in content_type:
            return False

        # Check if we got actual content
        if len(response.content) > 0:
            return True

        return False

    except Exception as e:
        _step_failed(
            "image_validate",
            e,
            "a candidate map image could not be validated and was skipped; if every search "
            "fails, check the network path to the map hosts",
        )
        return False


def _extract_loc_image_url(catalog_url: str) -> Optional[str]:
    """Extract actual image URL from LOC.gov catalog page.

    LOC.gov catalog URLs like /item/2007626644/ return 404.
    Need to fetch page and extract download URL from resources section.

    Returns: Direct image URL or None
    """
    if "loc.gov" not in catalog_url:
        return None

    try:
        from src.utils.url_hygiene import safe_get

        response = safe_get(catalog_url, timeout=10, headers={"User-Agent": USER_AGENT})
        if response is None:
            return None

        if response.status_code != 200:
            return None

        html = response.text

        # Look for tile.loc.gov image URLs (most common)
        match = re.search(r'https://tile\.loc\.gov/[^"\'>\s]+\.(?:jpg|tif)', html)
        if match:
            return match.group(0)

        return None

    except Exception as e:
        _step_failed(
            "loc_image",
            e,
            "the LOC catalog page could not be read for its image and the map was skipped; "
            "check loc.gov reachability if this repeats",
        )
        return None


def _is_photograph(title: str, description: str) -> bool:
    """Check if title/description indicates this is a photograph, not a map.

    Returns: True if likely a photograph
    """
    text = f"{title} {description}".lower()
    photo_indicators = [
        "photograph",
        "photo of",
        "picture of",
        "image of",
        "showing",
        "looking at",
        "pointing at",
        "examining",
        "studying",
        "officers",
        "soldiers",
        "men",
        "general",
        "admiral",
    ]
    return any(indicator in text for indicator in photo_indicators)


def _extract_map_images(
    html_content: str, base_url: str, page_has_map_keyword: bool = False
) -> List[Dict[str, str]]:
    """Extract images that are likely maps from HTML.

    Args:
        html_content: HTML content to parse
        base_url: Base URL for resolving relative URLs
        page_has_map_keyword: If True, extract all images (page title/desc mentions maps)

    Returns: List of dicts with {url, alt, title, caption}
    """
    from html.parser import HTMLParser
    from urllib.parse import urljoin

    class MapImageParser(HTMLParser):
        def __init__(self, extract_all=False):
            super().__init__()
            self.images = []
            self.current_img = None
            self.in_figcaption = False
            self.in_figure_div = False
            self.caption_text = ""
            self.extract_all = extract_all

        def handle_starttag(self, tag, attrs):
            attrs_dict = dict(attrs)

            # Check for figure/map container divs
            if tag == "div":
                class_name = attrs_dict.get("class", "")
                if any(x in class_name.lower() for x in ["fig", "map", "image", "img"]):
                    self.in_figure_div = True

            if tag == "img":
                src = attrs_dict.get("src", "") or attrs_dict.get("data-original", "")
                alt = attrs_dict.get("alt", "")
                title = attrs_dict.get("title", "")
                class_name = attrs_dict.get("class", "")

                # Skip tiny images (icons, logos, artifacts)
                if any(
                    x in src.lower()
                    for x in [
                        "icon",
                        "logo",
                        "button",
                        "arrow",
                        "dot-gov",
                        "flag",
                        "email",
                        "banner",
                        "header",
                        "footer",
                        "nav",
                    ]
                ):
                    return

                # Skip images with width/height attributes indicating small size
                width = attrs_dict.get("width", "")
                height = attrs_dict.get("height", "")
                try:
                    if width and int(width) < 200:
                        return
                    if height and int(height) < 200:
                        return
                except (ValueError, TypeError):
                    pass

                # Check CSS classes for map/figure hints
                has_map_class = any(
                    x in class_name.lower() for x in ["map", "fig", "image", "img"]
                )

                # Check if likely a map
                text = f"{src} {alt} {title}".lower()
                has_map_keyword = "map" in text or "carte" in text or "karte" in text

                if (
                    self.extract_all
                    or has_map_keyword
                    or has_map_class
                    or self.in_figure_div
                ):
                    self.current_img = {
                        "url": urljoin(base_url, src),
                        "alt": alt,
                        "title": title,
                        "caption": "",
                    }

            elif tag == "figcaption":
                self.in_figcaption = True
                self.caption_text = ""
            elif tag == "p":
                # Check for caption-like paragraphs
                class_name = attrs_dict.get("class", "")
                if any(x in class_name.lower() for x in ["caption", "fig", "imgmark"]):
                    self.in_figcaption = True
                    self.caption_text = ""

        def handle_endtag(self, tag):
            if tag == "figcaption" or (tag == "p" and self.in_figcaption):
                self.in_figcaption = False
                if self.current_img:
                    self.current_img["caption"] = self.caption_text.strip()
                    self.images.append(self.current_img)
                    self.current_img = None
            elif tag == "div":
                self.in_figure_div = False

        def handle_data(self, data):
            if self.in_figcaption:
                self.caption_text += data
            elif self.current_img and not self.in_figcaption:
                # Image without figcaption - add it now
                self.images.append(self.current_img)
                self.current_img = None

    parser = MapImageParser(extract_all=page_has_map_keyword)
    try:
        parser.feed(html_content)
    except Exception as e:
        _step_failed(
            "html_parse",
            e,
            "a map page could not be parsed and its images were skipped; this is a code or "
            "markup problem if it repeats",
        )

    return parser.images


def _download_page(map_url: str, page_timeout: int) -> Optional[str]:
    """Download page content. Returns HTML or None if failed."""
    try:
        from src.utils.url_hygiene import fetch_text_safe

        text, status = fetch_text_safe(
            map_url, timeout=page_timeout, headers={"User-Agent": USER_AGENT}
        )
        if text is None:
            if status not in (None, 200):
                logger.info(f"   ⚠ URL returned {status}")
            return None
        return text
    except Exception as e:
        _step_failed(
            "page_download",
            e,
            "a map page could not be downloaded and was skipped; check the network path to "
            "the map host if this repeats",
        )
        return None


def _check_page_for_maps(map_title: str, map_description: str) -> bool:
    """Check if page title/description mentions maps."""
    page_text = f"{map_title} {map_description}".lower()
    return "map" in page_text or "carte" in page_text or "karte" in page_text


def _build_verification_prompt(
    place_name: str,
    date: Optional[str],
    event_context: str,
    map_title: str,
    alt_text: str,
    caption: str,
) -> str:
    """Build the Grok vision prompt for a map image — the externalized, upgraded `map_vision`
    prompt that BOTH verifies relevance (is_relevant/is_government_map/reason) AND extracts the
    `depicted` block (units/places/sector/date/operation/movements/description) with WWII-tactical-
    map reading guidance + anti-hallucination. Single source of truth: prompts/map_vision.yaml.
    """
    from src.utils.prompt_loader import render_prompt

    return render_prompt(
        "map_vision",
        place_name=place_name,
        date=date or "WWII era (1939-1945)",
        event_context=event_context,
        title=f"{map_title} (image alt={alt_text!r} caption={caption!r})"[:300],
    )


def _ssrf_safe_image_url(img_url: str) -> Optional[str]:
    """Return the SSRF-cleaned image URL if its host resolves to ONLY public IPs (reject
    loopback/private/link-local/cloud-metadata + DNS-rebinding), else None. The image is scraped
    from untrusted page HTML and the vision call downloads it, so this gate runs BEFORE any fetch.
    """
    from urllib.parse import urlparse

    from src.utils.url_hygiene import clean_url, resolved_host_is_safe

    cleaned = clean_url(img_url)
    host = (urlparse(cleaned).hostname or "") if cleaned else ""
    if not cleaned or not host or resolved_host_is_safe(host) is None:
        return None
    return cleaned


def _verify_single_image(
    img: dict,
    place_name: str,
    date: Optional[str],
    event_context: str,
    map_title: str,
    grok_client: GrokClient,
    image_timeout: int,
) -> Optional[tuple[bool, bool, str, Optional[dict], Optional[str]]]:
    """Verify a single image with Grok vision. Returns (is_relevant, is_government, approved_url,
    depicted, request_id) for an approved image, or None. approved_url is the SSRF-cleaned url so the
    caller downloads exactly the image vision approved (not a re-extracted map_images[0]);
    request_id is the RequestID the vision request was asked and checked with (provenance).
    """
    img_url = img["url"]
    alt_text = img.get("alt", "")
    caption = img.get("caption", "")

    # SSRF gate FIRST: img_url is built from scraped page HTML (untrusted) and the vision call
    # downloads it. Require a clean http(s) URL whose host resolves to ONLY public IPs before fetch.
    cleaned = _ssrf_safe_image_url(img_url)
    if not cleaned:
        logger.info(
            "   ⚠ OBSERV maps.image_skipped reason=ssrf_unsafe_url url=%s",
            img_url[:120],
        )
        return None
    img_url = cleaned

    logger.info(f"   🔍 Analyzing image: {alt_text[:50] or img_url[-50:]}")

    prompt = _build_verification_prompt(
        place_name, date, event_context, map_title, alt_text, caption
    )

    result = grok_client.extract_json_with_image(
        prompt=prompt,
        image_url=img_url,
        cache_type="external_maps_verification",
        image_timeout=image_timeout,
    )

    if isinstance(result, dict):
        is_relevant = result.get("is_relevant", False)
        is_government = result.get("is_government_map", False)
        reason = result.get("reason", "No reason provided")
        depicted = result.get("depicted") if isinstance(result, dict) else None

        if is_relevant:
            if is_government:
                logger.info(f"   ✓ Government map confirmed: {reason}")
            else:
                logger.info(f"   ✓ Grok confirmed: {reason}")
            from src.extraction.map_depicted import request_id_for

            rid = request_id_for(
                grok_client, prompt, img_url, "external_maps_verification"
            )
            return True, is_government, img_url, depicted, rid
        else:
            logger.info(f"   ⚠ Grok rejected: {reason}")

    return None


def _verify_map_relevance(
    map_url: str,
    map_title: str,
    map_description: str,
    place_name: str,
    date: Optional[str],
    event_context: str,
    grok_client: GrokClient,
    page_timeout: int = 10,
    image_timeout: int = 30,
) -> tuple[bool, bool, Optional[str], Optional[dict], Optional[str]]:
    """Download page, extract map images, and verify with Grok using vision.

    Args:
        map_url: URL of the page to check
        map_title: Title of the page
        map_description: Description/snippet from search results
        place_name: Place being searched for
        date: Date context
        event_context: Event context
        grok_client: Grok API client
        page_timeout: Timeout for page download
        image_timeout: Timeout for image download

    Returns: (is_relevant, is_government_map, approved_image_url, depicted, request_id) — relevance,
    whether a government document, the SSRF-cleaned approved image URL, the vision `depicted`
    extraction (or None; populated only for an approved map with a `depicted` block) and the
    approving request's RequestID (or None).
    """
    try:
        # Download page
        html_content = _download_page(map_url, page_timeout)
        if not html_content:
            return False, False, None, None, None

        # Check for map keywords
        page_has_map_keyword = _check_page_for_maps(map_title, map_description)

        # Extract map images
        map_images = _extract_map_images(
            html_content, map_url, page_has_map_keyword=page_has_map_keyword
        )

        if not map_images:
            logger.info("   ⚠ No map images found in HTML")
            return False, False, None, None, None

        logger.info(f"   Found {len(map_images)} potential map image(s)")

        # Check each image (limit to first 3)
        for img in map_images[:3]:
            result = _verify_single_image(
                img,
                place_name,
                date,
                event_context,
                map_title,
                grok_client,
                image_timeout,
            )
            if result:
                return result

        logger.info(f"   ⚠ No relevant maps found in {len(map_images)} image(s)")
        return False, False, None, None, None

    except BatchModeCollecting:
        raise  # queued for the batch, not a rejection
    except Exception as e:
        _step_failed(
            "verify",
            e,
            "the map verification errored and the candidate was rejected unverified; check "
            "the Grok errors in this log and re-run the external map search",
        )
        return False, False, None, None, None

"""
Biographical enrichment from external sources.

Searches Grokipedia and Wikipedia for additional biographical data
after person extraction. Follows references for deeper enrichment.
Validates source URLs by fetching content and verifying relevance via Grok.
"""

import copy
from functools import lru_cache
import json
import logging
import math
import re
import threading
from pathlib import Path
from typing import Any, Dict, Optional

import requests

from src.grok_client import BatchModeCollecting, GrokClient
from src.extraction._entity_common import load_json_index
from src.utils.record_delta import persist_delta
from src.utils.clock import utc_today_iso
from src.utils.entity_records import (
    canonical_event_mention,
    is_record_file,
    load_record,
)
from src.utils.find_queue import FindNotStored
from src.utils.http_pool import BROWSER_HEADERS
from src.utils.observe import (
    observe_anomaly,
    observe_error,
    observe_info,
    observe_warn,
    observe_warn_counted,
)

logger = logging.getLogger(__name__)


def _source_award_citations(person_data: Dict[str, Any]) -> None:
    """Fill authoritative award citations + provenance for people in an award
    context, routed by AWARDING POWER through the YAML source registry
    (config/award_sources.yaml). Opt-in via config ``enrichment.award_citations``
    (default false; env AWARD_CITATIONS_ENABLED=true/false overrides;
    makes polite network calls). Behaviour:

      * each award routes to the record system of the power that issued it
        (e.g. an Iron Cross -> German sources even for a French recipient);
      * only ENABLED, implemented adapters run; disabled/offline sources no-op;
      * every fetch is polite (per-host crawl-delay) + cached + the fetched page is
        PRESERVED as a primary-source record (local/S3);
      * non-English citations are TRANSLATED to English (original + language kept).

    Fail-safe: any error leaves awards unchanged.
    """
    if not _award_citations_enabled():
        return
    try:
        from src.enrichment.award_hall_of_valor import reverify_person_citations
        from src.enrichment.award_registry import make_selector, sources_for
        from src.enrichment.award_sources import (
            enrich_person_awards,
            should_source_awards,
        )

        if not should_source_awards(person_data):
            return
        storage = _award_storage()
        # Older Hall of Valor citations (first-initial rule) are re-verified BEFORE sourcing, so a
        # removed one is re-sourced with the full-name rule in this same pass.
        reverify_person_citations(person_data, sources_for("USA", storage=storage))
        selector = make_selector(storage=storage)
        n = enrich_person_awards(person_data, selector)
        if n:
            logger.info("  ✓ Sourced %d authoritative award citation(s)", n)
        # Persist any errored attempts durably (S3/local) for later retry + UI review.
        _persist_award_errors(person_data, storage)
    except Exception as e:  # noqa: BLE001 - enrichment extra; never block the person
        observe_warn_counted(
            "enrich_biographies",
            "award_sourcing_skipped",
            key=(type(e).__name__,),
            error=type(e).__name__,
            reason=str(e)[:200],
            note="Award-citation sourcing raised for a person, so their awards got no citation "
            "this run (the person is still enriched). Check the error type: the award registry "
            "config, the Hall of Valor source or award storage",
        )


def _derive_and_validate_title_memberships(
    person_data: Dict[str, Any], grok_client
) -> None:
    """Derive civilian group memberships from title/aliases (born date-unverified), then
    OPTIONALLY run the deliberate Grok temporal validation to confirm them. The
    validation is gated by TITLE_MEMBERSHIP_VALIDATE=true (makes Grok calls). Deriving
    is always safe (nothing is asserted as fact until verified). Fail-safe."""
    import os

    try:
        from src.extraction.title_memberships import (
            enrich_title_memberships,
            validate_membership_dates,
        )

        added = enrich_title_memberships(person_data)
        if added:
            logger.info(
                "  ✓ Derived %d title-implied membership(s) [date-unverified]", added
            )
        if (
            os.getenv("TITLE_MEMBERSHIP_VALIDATE", "false").lower() == "true"
            and grok_client is not None
        ):
            v = validate_membership_dates(person_data, grok_client)
            if v:
                logger.info("  ✓ Temporal-validated %d membership(s)", v)
    except Exception as e:  # noqa: BLE001 - never block the person
        observe_warn_counted(
            "enrich_biographies",
            "title_membership_skipped",
            key=(type(e).__name__,),
            error=type(e).__name__,
            reason=str(e)[:200],
            note="Title-implied group memberships could not be derived/validated for a person, "
            "so none were added this run. Check the error type (title_memberships module or "
            "the Grok validation)",
        )


def _persist_award_errors(person_data: Dict[str, Any], storage) -> None:
    """Write any errored sourcing attempts to the durable error log (fail-safe)."""
    if storage is None:
        return
    try:
        _persist_award_attempts(person_data, storage)
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "enrich_biographies",
            "award_errors_not_persisted",
            key=(type(e).__name__,),
            error=type(e).__name__,
            reason=str(e)[:200],
            note="Award sourcing attempts could not be written to the durable error log, so "
            "failed award lookups are not recorded for retry/review. Check the award storage "
            "(S3 permissions / path)",
        )


def _persist_award_attempts(person_data: Dict[str, Any], storage) -> None:
    """Persist each award's sourcing_attempts to the durable error log. Extracted
    verbatim from _persist_award_errors' try-body — same field fallbacks (get-based,
    no hard index), same skip of non-dict awards, same persist call. Exceptions
    propagate to the caller's fail-safe handler (unchanged)."""
    from src.enrichment.award_source_pages import persist_sourcing_errors

    bp = person_data.get("biographical_profile") or {}
    awards = bp.get("military_awards") or person_data.get("military_awards") or []
    pid = person_data.get("PersonID") or person_data.get("person_id") or ""
    pname = person_data.get("name") or person_data.get("current_name") or ""
    for award in awards:
        _persist_one_award_attempt(persist_sourcing_errors, storage, pid, pname, award)


def _persist_one_award_attempt(persist_sourcing_errors, storage, pid, pname, award):
    """Persist a single award's sourcing_attempts (skip non-dict awards / empty
    attempts). Extracted verbatim from _persist_award_attempts' loop body — same
    get-based field access (no hard index), same skip semantics."""
    if not isinstance(award, dict):
        return
    attempts = award.get("sourcing_attempts")
    if attempts:
        persist_sourcing_errors(storage, pid, pname, award.get("award", ""), attempts)


_AWARD_STORAGE_LOCK_PREFIX = "award_storage"


class _SerializedStorage:
    """Storage wrapper that serializes access per PATH, so the bounded-parallel enrichment workers
    (bio_enrich_parallel) cannot interleave on one key. The shared keys are the content-addressed
    preserved pages (``award_sources/<source>/<sha>.<ext>``: two persons citing one page) and the
    day-keyed error records (``award_sourcing_errors/<person>/<award>-<date>-<hash>.json``, the hash of the (source, error type) pairs). ``exists``,
    ``write_bytes`` and ``write_json`` each take the path's lock on their own, so two writes to one
    path never interleave their bytes and ``exists`` never sees a half-written file. Any other
    method (reads) passes through unlocked. ``exists`` then ``write_bytes`` (preserve_page) is NOT
    one locked check-then-write: two writers may both see "absent" and both write the same
    content-addressed page, a duplicate write with the same result. Different paths never contend.
    """

    def __init__(self, inner):
        self._inner = inner

    def _locked(self, path: str):
        from src.utils.file_lock import _get_file_lock

        return _get_file_lock(Path(_AWARD_STORAGE_LOCK_PREFIX) / str(path))

    def exists(self, path: str) -> bool:
        with self._locked(path):
            return self._inner.exists(path)

    def write_bytes(self, path: str, data: bytes) -> None:
        with self._locked(path):
            self._inner.write_bytes(path, data)

    def write_json(self, path: str, data) -> bool:
        with self._locked(path):
            return self._inner.write_json(path, data)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _award_citations_enabled() -> bool:
    """Award-citation sourcing switch: env AWARD_CITATIONS_ENABLED (true/false) when set, else
    config ``enrichment.award_citations`` (default false). Same env-over-config order as the
    other operator switches (e.g. WINDOW_PARAGRAPHS)."""
    import os

    env = os.getenv("AWARD_CITATIONS_ENABLED", "").strip().lower()
    if env:
        return env == "true"
    try:
        from src.utils.config import load_config

        return bool((load_config().get("enrichment") or {}).get("award_citations"))
    except Exception as e:  # noqa: BLE001 - a missing config means the default: off
        observe_warn_counted(
            "enrich_biographies",
            "award_config_unreadable",
            key=(type(e).__name__,),
            error=str(e),
            note="config.yaml could not be read, so award-citation sourcing stays OFF. Fix the "
            "config file, or set AWARD_CITATIONS_ENABLED=true to force it on",
        )
        return False


def _award_storage():
    """Build the storage backend for award-page preservation (local/S3) from config.
    Returns None on any failure (preservation is best-effort, never fatal)."""
    import os

    try:
        from src.utils.backends import create_storage
        from src.utils.config import load_config

        config = load_config()
        base = Path(os.getenv("AWARD_PAGES_DIR", "output"))
        return _SerializedStorage(create_storage(config, base))
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "enrich_biographies",
            "award_storage_unavailable",
            key=(type(e).__name__,),
            error=type(e).__name__,
            reason=str(e)[:200],
            note="The storage backend for award pages could not be built, so source pages of "
            "award citations are NOT preserved (a citation without its preserved page loses "
            "provenance). Check the storage config / AWARD_PAGES_DIR / S3 access",
        )
        return None


# Award pages and Grokipedia are not Wikimedia sites: many public sources answer a plain client
# only with a browser profile (see src.utils.http_pool.BROWSER_HEADERS), so they keep that one
# shared browser User-Agent. Wikipedia calls use src.utils.wikimedia_client.USER_AGENT.
_URL_HEADERS = {"User-Agent": BROWSER_HEADERS["User-Agent"]}


from src.enrichment.grokipedia import (  # noqa: E402 - the one home of Grokipedia URLs
    GROKIPEDIA_PAGE_PREFIX as _GROKIPEDIA_PAGE,
    slug_from_page_url as _slug_from_page_url,
)

# A cached article carries the page it came from on its first line (citation provenance that
# survives across runs; the in-memory slug map does not).
_SOURCE_HEADER = "SOURCE_URL: "


def _pack_article(url: str, text: str) -> str:
    return f"{_SOURCE_HEADER}{url}\n{text}"


def _unpack_article(person_name: str, cached: str) -> str:
    """Article text from a cache value, restoring the slug (Wikipedia hint + source page)."""
    if not cached.startswith(_SOURCE_HEADER):
        return cached
    header, _, text = cached.partition("\n")
    url = header[len(_SOURCE_HEADER) :].strip()
    slug = _slug_from_page_url(url)
    if slug is not None:
        with _bio_cache_lock:
            _grokipedia_slugs[person_name] = slug
    return text


def _as_text(result) -> Optional[str]:
    """A fetch outcome as text: the article string, or None (miss or TRANSIENT)."""
    return result if isinstance(result, str) and result else None


def _grokipedia_outcome(person_name: str, result, reason: str = "unavailable"):
    """The article text or None for a fetch outcome. ``search_cache.TRANSIENT`` (429 / 5xx /
    timeout / transport error) is an OUTAGE, not an answer: report it (service_outage) and mark the
    person's lookup deferred so the caller leaves them unstamped (no ``not_found``) and the next
    pass re-asks. Grokipedia is a website fetched over HTTP, not the xAI API."""
    from src.utils import service_outage
    from src.utils.search_cache import TRANSIENT

    if result is TRANSIENT:
        _mark_transient_miss(person_name, f"grokipedia:{reason}")
        service_outage.failed("grokipedia", "search", reason)
        return None
    service_outage.ok("grokipedia")
    return _as_text(result)


def _from_grokipedia_cache(person_name: str, cached: str, timeout: int):
    """(handled, result) for a cached value. Article text is served directly; a legacy SEARCH
    page HTML value (its first 5000 chars are <head>/script, so it never yielded a bio) has
    its matched slug re-derived and the article fetched (``result`` may then be TRANSIENT).
    Unmatched legacy HTML is not handled (the caller runs the live search)."""
    if cached == "NOT_FOUND":
        return True, None
    if not _is_search_page_html(cached):
        return True, _unpack_article(person_name, cached)
    last_name, first_initial = _name_match_tokens(person_name)
    slug = _match_grokipedia_page(cached, last_name.lower(), first_initial.lower())
    if slug:
        return True, _grokipedia_article(person_name, slug, timeout)
    return False, None


def search_grokipedia(
    person_name: str, timeout: int = 30, max_retries: int = 2
) -> Optional[str]:
    """Search Grokipedia for a person and return the matched ARTICLE TEXT (not the search page).
    Genuine misses are negative-cached; transient failures (429 / 5xx / timeout / network) are
    not: they are reported as a ``grokipedia`` outage and the person's lookup is marked deferred
    (still returns None, but the caller does not stamp ``not_found``).
    """
    from src.utils.search_cache import get_cached

    cached = get_cached("grokipedia", person_name)
    if cached:
        handled, result = _from_grokipedia_cache(person_name, cached, timeout)
        if handled:
            return _grokipedia_outcome(person_name, result, "article")

    reason = "error"
    for attempt in range(max_retries):
        try:
            result = _grokipedia_query_scan(person_name, timeout)
            return _grokipedia_outcome(person_name, result, "http_status")
        except requests.Timeout as e:
            reason = "timeout"
            logger.debug(
                "Grokipedia timeout for %s (%d/%d): %s",
                person_name,
                attempt + 1,
                max_retries,
                e,
            )
        except (
            requests.RequestException,
            OSError,
        ) as e:  # network/transport: an outage, not a miss. A code bug (TypeError...) propagates
            reason = f"error:{type(e).__name__}"
            logger.debug("Grokipedia search failed for %s: %s", person_name, e)
            break

    from src.utils.search_cache import TRANSIENT

    return _grokipedia_outcome(person_name, TRANSIENT, reason)


def _grokipedia_query_scan(person_name: str, timeout: int):
    """Run the Grokipedia search queries for one attempt. On a name-matched result return the
    article text (see ``_grokipedia_article``); on a genuine miss write the NEGATIVE cache and
    return None; if a search answered 429 / 5xx return ``search_cache.TRANSIENT`` without
    caching (an outage must not suppress the person for NEGATIVE_TTL_DAYS). requests.Timeout /
    other exceptions are NOT caught here (the caller retries / treats them as transient).
    """
    from src.enrichment.grokipedia import fetch_search_body
    from src.utils.search_cache import TRANSIENT, cache_result

    last_name, first_initial = _name_match_tokens(person_name)
    first_initial = first_initial.lower()
    transient = False
    for search_q in (f"{person_name} World War", f"{last_name} World War"):
        body = fetch_search_body(search_q, timeout, subject=person_name)
        if not isinstance(
            body, str
        ):  # TRANSIENT (non-200): observed by the owner; next query
            transient = True
            continue
        if "/page/" not in body:
            continue
        slug = _match_grokipedia_page(body, last_name.lower(), first_initial)
        if slug:
            return _grokipedia_article(person_name, slug, timeout)

    if transient:
        return TRANSIENT
    cache_result("grokipedia", person_name, None)  # genuine miss
    return None


def _is_search_page_html(cached: str) -> bool:
    """A legacy cache value holding the raw search page instead of article text."""
    head = cached.lstrip()[:200].lower()
    return head.startswith(("<!doctype", "<html"))


def _grokipedia_article(person_name: str, slug: str, timeout: int):
    """Fetch the matched person's article text and cache it (positive, with its source URL);
    record the slug (Wikipedia title hint + citation page). A page with no article is a genuine
    miss (negative-cached); a transient fetch failure returns TRANSIENT, uncached."""
    from src.enrichment.grokipedia import (
        fetch_grokipedia_article_text,
        grokipedia_page_url,
    )
    from src.utils.search_cache import TRANSIENT, cache_result

    url = grokipedia_page_url(slug)
    if url is None:
        # the slug comes from scraped HTML: never splice an unusable value into a URL
        observe_warn(
            "grokipedia",
            "unclean_slug",
            person=person_name[:60],
            slug=slug[:80],
            note=(
                "search-result markup changed; check "
                "src/extraction/enrich_biographies._match_grokipedia_page"
            ),
        )
        return None
    with _bio_cache_lock:
        _grokipedia_slugs[person_name] = slug
    text = fetch_grokipedia_article_text(url, timeout=timeout)
    if text is TRANSIENT:
        return TRANSIENT
    if not isinstance(text, str) or not text:
        cache_result("grokipedia", person_name, None)
        return None
    cache_result("grokipedia", person_name, _pack_article(url, text))
    return text


def _match_grokipedia_page(
    html: str, last_name_lower: str, first_initial: str
) -> Optional[str]:
    """Scan Grokipedia search-result HTML for a slug whose name matches (last name present +
    first-initial agreement) and whose snippet is military-relevant. Returns the slug or None.
    """
    import html as _html
    import re as _re

    results = _re.findall(
        r'data-slug="([^"]+)"[^>]*data-search-result-link="true"[^>]*data-scroll-anchor-text="([^"]*)"',
        html,
    )
    for raw_slug, snippet in results:
        slug = _html.unescape(
            raw_slug
        )  # attribute values are HTML-escaped ("A_&amp;_B")
        slug_lower = slug.lower().replace("_", " ")
        if last_name_lower not in slug_lower:
            continue
        if first_initial and slug_lower.split()[0][0] != first_initial:
            continue
        # Short snippets may lack context — only enforce military relevance for longer ones.
        if len(snippet) > 50 and not _is_military_relevant(snippet):
            continue
        return slug
    return None


def _build_wikipedia_request(
    person_name: str, api_url: Optional[str] = None
) -> tuple[str, dict]:
    """Build Wikipedia API request parameters (English Wikipedia unless ``api_url`` names
    another language's API). Returns (url, params). The page's Wikidata item comes back in
    ``pageprops`` (no extra request)."""
    from src.utils.wikimedia_client import WIKIPEDIA_API

    api_url = api_url or WIKIPEDIA_API
    params = {
        "action": "query",
        "titles": person_name,
        "prop": "extracts|pageimages|info|pageprops",
        "ppprop": "wikibase_item",
        "inprop": "url",
        # the whole article (not exintro, the lead section only: Barton's was 648 characters)
        "explaintext": "True",
        "redirects": "1",
        "piprop": "original",
    }
    return api_url, params


def _extract_page_content(response_data: dict) -> Optional[str]:
    """Extract page content from Wikipedia API response."""
    pages = response_data.get("query", {}).get("pages", {})

    for page_id, page_data in pages.items():
        if page_id != "-1":  # Page exists
            return page_data.get("extract", "")

    return None


def _extract_page(response_data: dict) -> Optional[dict]:
    """The (single) existing page object of a Wikipedia API response, or None."""
    pages = response_data.get("query", {}).get("pages", {})
    for page_id, page_data in pages.items():
        if page_id != "-1":
            return page_data
    return None


def _extract_page_image(response_data: dict) -> Optional[str]:
    """Extract primary image URL from Wikipedia API response."""
    pages = response_data.get("query", {}).get("pages", {})

    for page_id, page_data in pages.items():
        if page_id != "-1":
            return page_data.get("original", {}).get("source")

    return None


def _extract_page_image_filename(response_data: dict) -> Optional[str]:
    """Extract the pageimage filename for license lookup."""
    pages = response_data.get("query", {}).get("pages", {})

    for page_id, page_data in pages.items():
        if page_id != "-1":
            # Try pageimage field first, fall back to extracting from URL
            filename = page_data.get("pageimage")
            if filename:
                return filename
            url = page_data.get("original", {}).get("source", "")
            if url:
                return url.rsplit("/", 1)[-1]

    return None


def _fetch_image_license(filename: str) -> Optional[str]:
    """Fetch license info for a Wikipedia/Commons image file (shared implementation)."""
    from src.enrichment._wikipedia_common import fetch_commons_license

    return fetch_commons_license(filename)


# Module-level store for Wikipedia images found during search
_wikipedia_images: dict = {}

# Grokipedia slug for each person (used to hint Wikipedia lookup)
_grokipedia_slugs: dict = {}

# Citation metadata of the Wikipedia page each person's accepted text came from
# (title, permalink URL, revision, retrieved_at, confidence + its basis).
_wikipedia_pages: dict = {}

# Guards the per-person module caches above. Each worker in the bounded-parallel
# Phase-2 fetch writes/reads its OWN person key (distinct keys never collide), but a
# concurrent insert can still resize the dict while another thread iterates/reads it;
# this lock makes those mutations atomic so parallel fetch can never corrupt the cache.
_bio_cache_lock = threading.Lock()


def get_wikipedia_image(person_name: str) -> Optional[dict]:
    """Get cached Wikipedia image info for a person (found during search_wikipedia).

    Returns dict with 'url', 'license', and (when preserved) 'preserved_path' keys,
    or None.
    """
    with _bio_cache_lock:
        return _wikipedia_images.get(person_name)


class _PortraitRejected(Exception):
    """The portrait check said NO: the image is thrown away (Q14), nothing is stored."""


# Per person, set for the span of one enrichment (``_run_enrichment_steps``): the Grok client and
# the years of the person's events, which the portrait check needs deep inside the Wikipedia fetch.
_portrait_contexts: dict = {}
# People whose portrait check was queued under --batch: the run is collected, not marked not_found.
_portrait_pending: set = set()


def _store_wikipedia_image(person_name: str, response_json: dict) -> None:
    """Record a person's Wikipedia portrait (url + license) AND preserve the photo
    itself to storage (S3/local) as a retained source record — same principle as the
    award source pages. The image is first checked ONCE by Grok vision (Q14,
    src/enrichment/portrait_check): a NO (not this person / another time frame) is thrown away
    (not stored); YES / UNKNOWN keep it with the verdict in ``info["portrait_check"]``.
    Fail-safe: any error leaves the text enrichment unaffected."""
    img_url = _extract_page_image(response_json)
    if not img_url:
        return
    filename = _extract_page_image_filename(response_json)
    license_info = _fetch_image_license(filename) if filename else None
    info = {"url": img_url, "license": license_info or "unknown"}
    # Download + check + preserve the actual photo bytes.
    try:
        preserved = _preserve_person_photo(person_name, img_url, info)
        if preserved:
            info["preserved_path"] = preserved
    except _PortraitRejected:
        return  # thrown away (counted and warned by portrait_check)
    except BatchModeCollecting:
        with _bio_cache_lock:
            _portrait_pending.add(person_name)  # re-raised by _run_enrichment_steps
        return
    except Exception as e:  # noqa: BLE001 - preservation best-effort, never fatal
        observe_warn_counted(
            "enrich_biographies",
            "photo_preservation_failed",
            key=(type(e).__name__,),
            error=type(e).__name__,
            reason=str(e)[:200],
            name=person_name[:60],
            note="A person's Wikipedia portrait could not be preserved to storage, so the image "
            "has no preserved_path (provenance) this run. Check the award/person_photos storage "
            "backend (S3 permissions / path)",
        )
    with _bio_cache_lock:
        _wikipedia_images[person_name] = info


def _check_person_photo(
    person_name: str, img_url: str, body: Optional[bytes], info: dict
) -> None:
    """The Q14 portrait check on the fetched bytes (``body`` None: not fetched, so not checked).
    Records the verdict on ``info``; raises ``_PortraitRejected`` on NO, ``BatchModeCollecting``
    when the check was queued."""
    from src.enrichment import portrait_check as pc

    with _bio_cache_lock:
        client, time_range = _portrait_contexts.get(person_name, (None, None))
    verdict = pc.vet(body, person_name, pc.PERSON, img_url, time_range, client)
    if not verdict.keep:
        raise _PortraitRejected(person_name)
    info["portrait_check"] = pc.cache_fields(verdict)


def _preserve_person_photo(
    person_name: str, img_url: str, info: Optional[dict] = None
) -> Optional[str]:
    """Fetch the portrait bytes (polite UA), check them (Q14: ``_PortraitRejected`` on NO, nothing
    stored) and store them to the configured storage backend as a retained record under
    person_photos/. Returns the stored path."""
    from src.enrichment.award_source_pages import preserve_page
    from src.utils.http_pool import browser_headers

    info = {} if info is None else info
    # img_url is UNTRUSTED (Grokipedia/Wikipedia response), so route through safe_get (SSRF-safe:
    # clean_url + DNS-rebind resolve-check + no redirects + byte cap), preserving .content/.headers.
    from src.utils.url_hygiene import safe_get

    resp = safe_get(img_url, headers=browser_headers(), timeout=30)
    if resp is None:
        observe_info(
            "bio",
            "photo_blocked",
            url=str(img_url)[:120],
            note="ssrf_or_fetch_fail",
        )
        _check_person_photo(person_name, img_url, None, info)
        return None
    if resp.status_code != 200 or not resp.content:
        observe_warn_counted(
            "enrich_biographies",
            "photo_fetch_failed",
            key=(resp.status_code,),
            url=str(img_url)[:120],
            http_status=resp.status_code,
            note="A person's Wikipedia portrait download returned a non-200, so the image is not "
            "preserved. A 403/429 from upload.wikimedia.org means Wikimedia is blocking us: check "
            "the User-Agent/IP standing before the next run",
        )
        _check_person_photo(person_name, img_url, None, info)
        return None
    _check_person_photo(person_name, img_url, resp.content, info)
    storage = _award_storage()  # reuse the configured storage backend (local/S3)
    if storage is None:
        return None  # checked above, so the image's verdict is kept; just not preserved
    content_type = resp.headers.get("Content-Type", "image/jpeg")
    person_slug = "".join(c if c.isalnum() or c in "-_" else "_" for c in person_name)[
        :60
    ]
    return preserve_page(
        storage,
        person_slug,
        img_url,
        resp.content,
        content_type,
        prefix="person_photos",
    )


_MILITARY_KEYWORDS = frozenset(
    [
        "military",
        "army",
        "navy",
        "general",
        "colonel",
        "major",
        "captain",
        "lieutenant",
        "brigadier",
        "world war",
        "wwii",
        "division",
        "regiment",
        "battalion",
        "infantry",
        "armor",
        "artillery",
        "combat",
        "campaign",
        "luftwaffe",
        "wehrmacht",
        "panzer",
        "allied",
        "soldier",
        "officer",
    ]
)


def _is_military_relevant(text: str) -> bool:
    """Check if Wikipedia extract is about a military figure."""
    lower = text.lower()
    return sum(1 for kw in _MILITARY_KEYWORDS if kw in lower) >= 2


def _search_wikipedia_fallback(person_name: str, timeout: int) -> Any:
    """Fall back to Wikipedia search API when direct title lookup misses.

    Returns the content, None (genuine miss) or ``search_cache.TRANSIENT`` (rate limit / block /
    error: unknown, must not be negative-cached)."""
    try:
        last_name, first_initial = _name_match_tokens(person_name)
        search_queries = [
            f'"{person_name}" "World War"',
            f'{last_name} "World War" {" ".join(p[0] for p in person_name.split() if p[0].isupper() and len(p) <= 2)}',
        ]

        for srsearch in search_queries:
            # Shared thread-safe courtesy delay (not a naive per-call sleep): under the
            # bounded-parallel Phase-2 fetch, every Wikipedia request — direct lookup AND
            # this search fallback — funnels through the same _wikipedia_rate_limit lock, so
            # TOTAL Wikipedia request rate stays <= the politeness bound across all threads.
            _wikipedia_rate_limit()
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
                    "list": "search",
                    "srsearch": srsearch,
                    "srlimit": "3",
                },
                person_name,
                timeout=timeout,
                summary="search",
            )
            if data is TRANSIENT:
                return TRANSIENT
            if data is None:
                return None
            results = data.get("query", {}).get("search", [])
            if not results:
                continue
            content = _wiki_fallback_match(
                results, person_name, last_name, first_initial, timeout
            )
            if (
                content
            ):  # a page's content, or TRANSIENT (truthy sentinel): either ends the search
                return content
    except (
        Exception
    ) as e:  # noqa: BLE001 - unknown failure: defer, never negative-cache
        logger.warning("Wikipedia search fallback failed for %s: %s", person_name, e)
        from src.utils.search_cache import TRANSIENT

        return TRANSIENT
    return None


def _name_match_tokens(person_name: str) -> "tuple[str, str]":
    """Return (last_name, first_initial) used to match a candidate title/slug to the person.
    last_name = last 'real' name part (len>2, not an abbreviation); first_initial = first
    capitalized token's initial."""
    name_parts = [p for p in person_name.split() if len(p) > 2 and not p.endswith(".")]
    last_name = name_parts[-1] if name_parts else person_name
    first_initial = ""
    for p in person_name.split():
        if p and p[0].isupper():
            first_initial = p[0]
            break
    return last_name, first_initial


def _has_word(title: str, word: str) -> bool:
    """Does ``title`` contain ``word`` as a whole word (case-insensitive)? 'lee' is not in 'Leeds'."""
    if not word:
        return False
    return (
        re.search(rf"(?<!\w){re.escape(word)}(?!\w)", title, re.IGNORECASE) is not None
    )


def _title_matches_person(title: str, last_name: str, first_initial: str) -> bool:
    """Search-hit title must contain the last name and (if known) start with the first initial."""
    if not _has_word(title, last_name):
        return False
    if first_initial:
        title_words = title.split()
        if title_words and title_words[0][0].upper() != first_initial.upper():
            return False
    return True


def _wiki_fallback_match(
    results: "list",
    person_name: str,
    last_name: str,
    first_initial: str,
    timeout: int,
) -> Any:
    """For each Wikipedia search hit, require last-name + first-initial agreement, then fetch the
    intro extract and keep it if military-relevant. Returns the content, None, or TRANSIENT.
    """
    for result in results:
        if not _title_matches_person(result.get("title", ""), last_name, first_initial):
            continue
        from src.utils.wikimedia_client import (
            TRANSIENT,
            wikimedia_json_or_transient,
        )

        api_url, params = _build_wikipedia_request(result["title"])
        data = wikimedia_json_or_transient(
            "wikipedia",
            api_url,
            params,
            person_name,
            timeout=timeout,
            summary="extract",
        )
        if data is TRANSIENT:
            return TRANSIENT
        if data is not None:
            content = _extract_page_content(data)
            if content and _is_military_relevant(content):
                _store_wikipedia_image(person_name, data)
                _record_wikipedia_page(person_name, data, "search")
                return content
    return None


def search_wikipedia(person_name: str, timeout: int = 30) -> Optional[str]:
    """Search Wikipedia for person biographical data."""
    from src.utils.search_cache import get_cached

    # the cache first: a cached answer costs no request, so it waits for no rate-limit slot (the
    # 5 s wait ran before it, under a lock - every repeat mention of a person paid it)
    cached = get_cached(_WIKI_CACHE, person_name)
    with _bio_cache_lock:
        _wikipedia_pages.pop(person_name, None)  # never carry a previous page forward
    if cached == "NOT_FOUND":
        return None
    if cached:
        text = _unpack_wikipedia(person_name, cached)
        if text is not None:
            return text
        # old-format / invalid entry: a miss, re-fetched below (and overwritten with metadata)
    _wikipedia_rate_limit()

    # If Grokipedia already found a page, use slug as Wikipedia title hint
    with _bio_cache_lock:
        grok_slug = _grokipedia_slugs.get(person_name)
    if grok_slug:
        # Convert "albin_f_irzyk" → "Albin F Irzyk" for targeted lookup
        wiki_title = grok_slug.replace("_", " ").title()
        logger.debug(
            "Wikipedia: using Grokipedia hint '%s' for %s", wiki_title, person_name
        )
    else:
        wiki_title = person_name

    try:
        return _fetch_wikipedia_bio(person_name, wiki_title, timeout)
    except (
        Exception
    ) as e:  # noqa: BLE001 - contract: never raises; an unknown failure defers
        logger.warning("Wikipedia lookup failed for %s: %s", person_name, e)
        _mark_transient_miss(person_name, f"error:{type(e).__name__}")
        return None


def _fetch_wikipedia_bio(
    person_name: str, wiki_title: str, timeout: int
) -> Optional[str]:
    """Direct-title lookup (then search fallback) through the shared Wikimedia client."""
    from src.utils.wikimedia_client import TRANSIENT, wikimedia_json_or_transient

    api_url, params = _build_wikipedia_request(wiki_title)
    # 429 / 503 / 403 / 5xx / transport errors are handled once, in the shared client (polite
    # back-off, loud OBSERV); here they mean "unknown, try next run", never "not found".
    data = wikimedia_json_or_transient(
        "wikipedia", api_url, params, person_name, timeout=timeout, summary="bio"
    )
    if data is TRANSIENT:
        _mark_transient_miss(person_name, "lookup")
        return None
    if data is None:
        logger.debug("Wikipedia returned no usable answer for %s", person_name)
        return None
    return _handle_wikipedia_200(person_name, data, timeout)


def _mark_transient_miss(person_name: str, reason: str) -> None:
    """Shared rule (src.utils.wikimedia_client): a transient miss leaves the record unstamped."""
    from src.utils.wikimedia_client import PEOPLE, mark_transient

    mark_transient(PEOPLE, person_name, reason)


_rate_limit_init_lock = threading.Lock()


def _wikipedia_rate_limit() -> None:
    """Global rate limit: max 1 Wikipedia request per 5 seconds across all threads.
    Extracted verbatim from search_wikipedia's prelude (same lock/_last_call attrs
    on search_wikipedia, same 5s window)."""
    import time

    with _rate_limit_init_lock:  # two first callers must not each create their own lock
        if not hasattr(search_wikipedia, "_lock"):
            search_wikipedia._lock = threading.Lock()  # type: ignore[attr-defined]
            search_wikipedia._last_call = 0.0  # type: ignore[attr-defined]
    with search_wikipedia._lock:  # type: ignore[attr-defined]
        elapsed = time.time() - search_wikipedia._last_call  # type: ignore[attr-defined]
        if elapsed < 5:
            time.sleep(5 - elapsed)
        search_wikipedia._last_call = time.time()  # type: ignore[attr-defined]


# the cache of a person's Wikipedia text: the WHOLE article since 2026-12-15 (TODO item 5; the
# lead-section answers under "wikipedia" are not reused, so a person is fetched once in full)
_WIKI_CACHE = "wikipedia_article"
_WIKI_CACHE_BYTES = (
    300_000  # under DynamoDB's 400 KB item limit, with the key and attributes
)
_WIKI_META_HEADER = "WIKI_META: "
_WIKI_PAGE_URL = "https://en.wikipedia.org/"
_CONF_EXACT_TITLE, _CONF_NAME_INITIAL, _CONF_SEARCH, _CONF_SURNAME = 0.9, 0.8, 0.7, 0.6


def _norm_title(title: str) -> str:
    """Casefolded title without a trailing disambiguation, e.g. 'Omar Bradley (general)'."""
    return title.split(" (")[0].strip().casefold()


def _wikipedia_match(person_name: str, title: str, via: str) -> "tuple[float, str]":
    """(confidence, basis) from how well the page title matches the person. The page already
    passed the military-relevance check. Rule: exact title == name 0.9; surname + first initial
    0.8 (direct title); found through the search API (surname + initial) 0.7; surname only 0.6.
    """
    if _norm_title(title) == person_name.strip().casefold():
        return _CONF_EXACT_TITLE, "exact title match; military-relevant extract"
    last_name, first_initial = _name_match_tokens(person_name)
    if _title_matches_person(title, last_name, first_initial):
        if via == "search":
            return (
                _CONF_SEARCH,
                "search hit, surname+initial title match; military-relevant",
            )
        return _CONF_NAME_INITIAL, "surname+initial title match; military-relevant"
    return _CONF_SURNAME, "surname-only title match; military-relevant"


def wikipedia_page_meta(page: dict, base: str = "") -> dict:
    """A Wikipedia API page's title, permalink (``base``: the wiki's root, English by default),
    revision, retrieval date and Wikidata item (when the page has one)."""
    from urllib.parse import quote

    from src.extraction.wikidata_person import valid_qid

    base = base or _WIKI_PAGE_URL
    title = str(page.get("title") or "")
    try:
        revision: Optional[int] = int(page.get("lastrevid"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        revision = None
    slug = quote(title.replace(" ", "_"), safe="_-.,()'")
    url: Optional[str] = None  # no title, no citation to nowhere
    if title.strip():
        url = f"{base}wiki/{slug}"
        if revision:
            url = f"{base}w/index.php?title={slug}&oldid={revision}"
    meta: Dict[str, Any] = {
        "title": title,
        "url": url,
        "revision": revision,
        "retrieved_at": utc_today_iso(),
    }
    qid = (page.get("pageprops") or {}).get("wikibase_item")
    if valid_qid(qid):
        meta["wikidata"] = qid
    return meta


def _record_wikipedia_page(person_name: str, data: dict, via: str) -> dict:
    """Remember which page (title, permalink, revision, Wikidata item) the accepted text came
    from; returns the recorded metadata (callers use it instead of re-reading the shared dict).
    """
    meta = wikipedia_page_meta(_extract_page(data) or {})
    confidence, basis = _wikipedia_match(person_name, meta["title"], via)
    meta.update(confidence=confidence, confidence_basis=basis)
    with _bio_cache_lock:
        _wikipedia_pages[person_name] = meta
    return meta


def _pack_wikipedia(meta: dict, text: str) -> str:
    """Cache value: page metadata on the first line (survives across runs) + the extract.
    ALWAYS packed (``{}`` when no page is known), so an extract that itself starts with the
    header marker is only ever read as text, after the header line this function wrote.
    """
    header = f"{_WIKI_META_HEADER}{json.dumps(meta, sort_keys=True)}\n"
    # a DynamoDB item holds at most 400 KB, and the longest articles run past it: the value is
    # capped in BYTES (UTF-8), so non-Latin text cannot overflow it (a refused write counts as a
    # DynamoDB outage, and enough of them stop the run)
    room = max(0, _WIKI_CACHE_BYTES - len(header.encode("utf-8")))
    return header + text.encode("utf-8")[:room].decode("utf-8", errors="ignore")


def _valid_wikipedia_meta(meta: Any) -> bool:
    """Is a cached page-metadata dict complete and sane (str title/url/retrieved_at/basis, url
    on Wikipedia, int-or-absent revision, finite 0 <= confidence <= 1)?"""
    if not isinstance(meta, dict):
        return False
    strs = [meta.get(k) for k in ("title", "url", "retrieved_at", "confidence_basis")]
    if not all(isinstance(v, str) and v for v in strs):
        return False
    from src.extraction.wikidata_person import valid_qid

    return (
        meta["url"].startswith(_WIKI_PAGE_URL)
        and _valid_revision(meta.get("revision"))
        and _valid_confidence(meta.get("confidence"))
        and ("wikidata" not in meta or valid_qid(meta["wikidata"]))
    )


def _valid_revision(revision: Any) -> bool:
    return revision is None or (
        isinstance(revision, int) and not isinstance(revision, bool)
    )


def _valid_confidence(conf: Any) -> bool:
    if isinstance(conf, bool) or not isinstance(conf, (int, float)):
        return False
    return math.isfinite(conf) and 0 <= conf <= 1


def _unpack_wikipedia(person_name: str, cached: str) -> Optional[str]:
    """Extract text from a cache value and restore its page metadata. None = a cache MISS:
    a value without a valid header (the old unvetted direct-title format, a ``{}`` header, or
    malformed metadata) is not served; the caller re-fetches (Wikipedia is free)."""
    if not cached.startswith(_WIKI_META_HEADER):
        return None
    header, _, text = cached.partition("\n")
    try:
        meta = json.loads(header[len(_WIKI_META_HEADER) :])
    except ValueError:
        return None
    if not _valid_wikipedia_meta(meta) or not text:
        return None
    with _bio_cache_lock:
        _wikipedia_pages[person_name] = meta
    return text


def _direct_hit_rejection(person_name: str, title: str, content: str) -> Optional[str]:
    """Why a direct-title hit is not this person's biography (None = accept): the title must
    carry the surname and the extract must read as military (same checks as a search hit).
    """
    last_name, _ = _name_match_tokens(person_name)
    if not _has_word(title, last_name):
        return "name_mismatch"
    if not _is_military_relevant(content):
        return "not_military"
    return None


def _handle_wikipedia_200(person_name: str, data: dict, timeout: int) -> Optional[str]:
    """Handle a 200 Wikipedia API response: vet a direct-title page (surname + military
    relevance), preserve its photo (image + license), cache it with its page metadata, and fall
    back to the search API on a direct-title miss or rejection."""
    from src.utils.search_cache import cache_result

    page = _extract_page(data) or {}
    content = page.get("extract") or ""
    title = str(page.get("title") or "")
    if content:
        reason = _direct_hit_rejection(person_name, title, content)
        if reason is None:
            _store_wikipedia_image(person_name, data)
            meta = _record_wikipedia_page(person_name, data, "direct")
            cache_result(_WIKI_CACHE, person_name, _pack_wikipedia(meta, content))
            return content
        observe_warn_counted(
            "enrich_biographies",
            "wikipedia_direct_hit_rejected",
            key=(reason,),
            note="a direct-title Wikipedia page was not accepted as this person (name or "
            "military check failed); the search fallback ran. If many, review the person's "
            "name or add the right title",
            person=person_name,
            page_title=title,
        )
    # Direct title miss or rejection: try search API
    content = _search_wikipedia_fallback(person_name, timeout)
    from src.utils.search_cache import TRANSIENT

    if content is TRANSIENT:
        # Unknown, not a miss: do NOT write NOT_FOUND (the next run would stamp not_found).
        _mark_transient_miss(person_name, "search_fallback")
        return None
    with _bio_cache_lock:
        page_meta = _wikipedia_pages.get(person_name)
    if content:
        cache_result(
            _WIKI_CACHE, person_name, _pack_wikipedia(page_meta or {}, content)
        )
    else:
        cache_result(_WIKI_CACHE, person_name, content)  # "" / None: a genuine miss
    return content


# Provenance keys only this module sets (from the fetched page, never from Grok's JSON).
_PRIVATE_SOURCE_KEYS = (
    "_source_url",
    "_page_title",
    "_retrieved_at",
    "_confidence",
    "_confidence_basis",
    "_source_text",  # the text the answer was extracted from (affiliation sentences are checked)
    "_language",  # the language of that text (English, German, ...); none for structured data
    "_translated",  # the answer is an English rendering of a text in another language
    "_original_excerpt",  # the start of a translated text, in its own language
)


_BIO_TEXT_CHARS_DEFAULT = 30000


def _bio_text_chars() -> int:
    """``enrichment.biography_text_chars`` (1000-200000, default 30000): how much of a source's
    text the extraction reads (was 5000; a whole Wikipedia article runs to tens of thousands).
    """
    from src.utils.config import load_config

    raw = (load_config().get("enrichment") or {}).get(
        "biography_text_chars", _BIO_TEXT_CHARS_DEFAULT
    )
    if isinstance(raw, int) and not isinstance(raw, bool) and 1000 <= raw <= 200000:
        return raw
    observe_warn_counted(
        "enrich_biographies",
        "bad_biography_text_chars",
        key=("biography_text_chars",),
        every=500,
        value=str(raw)[:20],
        note=f"not a whole number from 1000 to 200000; using {_BIO_TEXT_CHARS_DEFAULT}. Fix "
        "enrichment.biography_text_chars in config.yaml",
    )
    return _BIO_TEXT_CHARS_DEFAULT


def extract_biographical_data(
    person_name: str,
    source_text: str,
    source_name: str,
    grok_client: GrokClient,
) -> Optional[Dict[str, Any]]:
    """Extract structured biographical data from source text using Grok (one billed call; None
    for an empty answer or a failure, the latter leaving the person unstamped)."""
    from src.utils.prompt_loader import render_prompt

    prompt = render_prompt(
        "biography",
        person_name=person_name,
        source_name=source_name,
        text=source_text[: _bio_text_chars()],
    )

    # ONE billed call: a failure is not retried here (a retry with use_cache=False paid a second
    # time for the same prompt). The person is left unstamped (``_mark_transient_miss``), so the
    # next run asks again (answered from the cache if the first call did land).
    try:
        result = grok_client.extract_json(
            prompt=prompt,
            cache_type="api",
            temperature=0.1,
            use_cache=True,
        )
    except BatchModeCollecting:
        raise
    except Exception as e:  # noqa: BLE001 - an outage is not "no data"
        _mark_transient_miss(person_name, f"grok_extract:{type(e).__name__}")
        observe_warn_counted(
            "enrich_biographies",
            "grok_extract_failed",
            key=(type(e).__name__,),
            error=type(e).__name__,
            reason=str(e)[:200],
            name=person_name[:60],
            note="The Grok biography extraction failed; the person is NOT stamped not_found and "
            "is asked again next run (no immediate paid retry). If it repeats, check Grok "
            "availability, the XAI key and credit",
        )
        return None

    if isinstance(result, dict) and result:
        # Add source tracking
        # Grok's JSON comes from untrusted page text: it may never set our private
        # provenance keys (a "_source_url" there would become a citation)
        for private in _PRIVATE_SOURCE_KEYS:
            result.pop(private, None)
        result["_source"] = source_name
        return result
    return None


def search_references(
    references: list[str],
    grok_client: GrokClient,
    max_references: int = 3,
) -> list[Dict[str, Any]]:
    """Search for additional data from referenced entities."""
    enrichment_data = []
    searched = set()  # Track searched references

    for ref in references[:max_references]:
        # Skip if already searched
        ref_normalized = ref.lower().strip()
        if ref_normalized in searched:
            logger.debug("  Skipping duplicate reference: %s", ref)
            continue

        searched.add(ref_normalized)
        logger.info("  Searching reference: %s", ref)

        # Try Grokipedia first
        text = search_grokipedia(ref)
        if text:
            data = extract_biographical_data(
                ref, text, f"Grokipedia: {ref}", grok_client
            )
            if data:
                _attach_source_meta(data, ref, "Grokipedia")
                enrichment_data.append(data)
                continue

        # Try Wikipedia
        text = search_wikipedia(ref)
        from src.utils.wikimedia_client import PEOPLE, lookup_was_transient

        # ref is a referenced name, not the person being stamped: clear any transient flag the
        # lookup set so it cannot leak onto a later record of the same name.
        lookup_was_transient(PEOPLE, ref, text)
        if text:
            data = extract_biographical_data(
                ref, text, f"Wikipedia: {ref}", grok_client
            )
            if data:
                _attach_source_meta(data, ref, "Wikipedia")
                enrichment_data.append(data)

    return enrichment_data


def _fetch_url_content(
    url: str,
    timeout: int = 15,
    provenance: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Fetch URL content. Returns text or None on failure.

    If the live page is blocked by a bot-protection/WAF layer (Incapsula/Cloudflare/
    etc. — often served as an HTTP-200 *block page*) or is unreachable, transparently
    falls back to the Internet Archive Wayback Machine (politely rate-limited) and
    returns the archived HTML when a usable snapshot exists. When a caller passes a
    ``provenance`` dict and the archive is used, it is populated with
    ``source`` = "wayback", ``archived_url`` and ``wayback_capture_timestamp`` so the
    record can truthfully reflect that content came from the archive, not the live site.
    """
    from src.enrichment import wayback

    live_html: Optional[str] = None
    status: Optional[int] = None
    # url is UNTRUSTED (Grok-derived source_urls), so route the LIVE fetch through fetch_text_safe
    # (SSRF-safe: clean_url + DNS-rebind resolve-check + no redirects + byte cap) rather than a bare
    # requests.get(allow_redirects=True). A blocked/failed live fetch falls through to the Wayback
    # fallback (archive.org, a trusted literal host) exactly as a WAF-block/unreachable did before.
    from src.utils.url_hygiene import fetch_text_safe

    live_html, status = fetch_text_safe(url, timeout=timeout, headers=_URL_HEADERS)
    if status is None and live_html is None:
        observe_info(
            "bio", "url_blocked", url=str(url)[:120], note="ssrf_or_fetch_fail"
        )
    elif status is not None and status != 200:
        logger.debug("  URL returned %d: %s", status, url)
        live_html = None

    # Live content is good only if it is not a WAF/bot-block page.
    if live_html is not None and not wayback.is_block_page(live_html, status):
        return live_html

    # Blocked or unreachable -> try the Wayback Machine (polite, rate-limited).
    recovered = wayback.fetch_archived(url, timeout=max(timeout, 20))
    if recovered is not None:
        html, archived_url, ts = recovered
        if provenance is not None:
            provenance["source"] = "wayback"
            provenance["archived_url"] = archived_url
            provenance["wayback_capture_timestamp"] = ts
        return html
    return None


def _validate_url_relevance(
    url: str,
    page_text: str,
    person_name: str,
    grok_client: GrokClient,
) -> bool:
    """Ask Grok whether page content is relevant to the person."""
    prompt = (
        f"I fetched the following web page to verify biographical information "
        f'about the WWII-era person "{person_name}".\n\n'
        f"URL: {url}\n\n"
        f"Page content (first 3000 chars):\n{page_text[:3000]}\n\n"
        f'Is this page genuinely about "{person_name}" and does it contain '
        f"relevant biographical or military-service information?\n\n"
        f'Return JSON: {{"relevant": true/false, "reason": "brief explanation"}}'
    )
    try:
        result = grok_client.extract_json(
            prompt=prompt, cache_type="api", temperature=0.1
        )
        if isinstance(result, dict):
            relevant = bool(result.get("relevant"))
            logger.info(
                "Verify bio URL: %s | person=%s | url=%s | reason=%s",
                "ACCEPT" if relevant else "REJECT",
                person_name[:40],
                url[:100],
                result.get("reason", "")[:80],
            )
            return relevant
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer (the next round asks again)
    except Exception as exc:
        logger.debug("  URL relevance check failed: %s", exc)
    return False


def validate_source_urls(
    urls: list[str],
    person_name: str,
    grok_client: GrokClient,
    max_urls: int = 5,
) -> list[dict]:
    """Fetch each URL, verify it exists and is relevant via Grok.

    Returns list of validated source dicts with url, status and relevance; a relevant one also
    carries the fetched ``page`` and its ``provenance`` (live, or the Internet Archive copy), so the
    find keeps the page it was judged on.
    """
    from src.utils.batch_pending import Pending

    validated = []
    pending = Pending()  # batch rounds: every URL's check is queued in the same round
    for url in urls[:max_urls]:
        if not url or not url.startswith("http"):
            continue

        logger.info("  Validating URL: %s", url)

        prov: Dict[str, Any] = {}
        page_text = _fetch_url_content(url, provenance=prov)
        if page_text is None:
            logger.info("    ❌ URL unreachable")
            validated.append({"url": url, "status": "broken", "relevant": False})
            continue

        try:
            relevant = _validate_url_relevance(url, page_text, person_name, grok_client)
        except BatchModeCollecting as e:
            pending.note(e)
            continue
        status = "validated" if relevant else "irrelevant"
        logger.info("    %s %s", "✅" if relevant else "❌", status)
        found = {"url": url, "status": status, "relevant": relevant}
        if relevant:
            found.update(page=page_text, provenance=prov)
        validated.append(found)
    pending.raise_if_queued()
    return validated


def _search_and_enrich(
    person_name: str,
    source_name: str,
    search_func,
    bio_profile: Dict[str, Any],
    grok_client: GrokClient,
) -> bool:
    """Ask one source and record its answer and the lookup (found / not_found / failed, with
    the page). Returns True when it gave data. A batch-collected extraction records nothing.
    """
    from src.extraction import biography_sources as bs
    from src.utils.wikimedia_client import PEOPLE, lookup_was_transient

    logger.info("  Searching %s...", source_name)
    today = utc_today_iso()
    text = search_func(person_name)
    data = (
        extract_biographical_data(person_name, text, source_name, grok_client)
        if text
        else None
    )
    if lookup_was_transient(PEOPLE, person_name, data):
        bs.record_lookup(bio_profile, source_name, bs.FAILED, None, today)
        return False
    if not data:
        bs.record_lookup(bio_profile, source_name, bs.NOT_FOUND, None, today)
        return False
    _attach_source_meta(data, person_name, source_name)
    data["_source_text"] = text[
        : _bio_text_chars()
    ]  # what Grok read: sentences are checked
    page = _pop_source_provenance(dict(data))["page"]  # the validated page, as merged
    added = _merge_enrichment(bio_profile, data)
    bs.record_lookup(
        bio_profile, source_name, bs.FOUND if added else bs.NOT_FOUND, page, today
    )
    return added


def _attach_source_meta(
    data: Dict[str, Any], person_name: str, source_name: str
) -> None:
    """Stamp the page the text came from (URL, title, retrieved date, match confidence + basis)
    onto the extracted data so _merge_enrichment can cite it."""
    if source_name == "Wikipedia":
        with _bio_cache_lock:
            meta = _wikipedia_pages.get(person_name)
        if not meta:
            observe_warn_counted(
                "enrich_biographies",
                "wikipedia_text_without_page",
                key=("no_page_recorded",),
                note="Wikipedia text arrived with no recorded page, so its facts are "
                "uncitable; check _record_wikipedia_page ran for this person's fetch path",
                person=person_name,
            )
            return
        data["_source_url"] = meta.get("url")
        data["_page_title"] = meta.get("title")
        data["_retrieved_at"] = meta.get("retrieved_at")
        data["_confidence"] = meta.get("confidence")
        data["_confidence_basis"] = meta.get("confidence_basis")
        data["_language"] = "English"
        return
    data["_language"] = "English"  # Grokipedia is English
    page = _source_page_url(person_name, source_name)
    if page:
        data["_source_url"] = page


def _source_page_url(person_name: str, source_name: str) -> Optional[str]:
    """The page a source's text came from, when known (the matched Grokipedia article)."""
    if source_name != "Grokipedia":
        return None
    from src.enrichment.grokipedia import grokipedia_page_url

    with _bio_cache_lock:
        slug = _grokipedia_slugs.get(person_name)
    return grokipedia_page_url(slug) if slug else None


def _follow_references(bio_profile: Dict[str, Any], grok_client: GrokClient) -> bool:
    """Follow entity references and merge any enrichment data found."""
    references = bio_profile.get("references", [])
    if not references:
        return False
    logger.info("  Following %d reference(s)...", len(references))
    enriched = False
    for data in search_references(references, grok_client):
        enriched = _merge_enrichment(bio_profile, data, reference=True) or enriched
    return enriched


_FIND_PROVIDER = "llm-find"


def _find_not_stored(person_name: str, error: Exception) -> None:
    """The review queue refused a write: the person is left unstamped (not enriched, not
    ``not_found``), so the next run asks again."""
    observe_warn(
        "enrich_biographies",
        "find_not_stored",
        person=str(person_name)[:60],
        err=str(error)[:120],
        note=(
            "left unstamped; the next run asks again. Check the task role's DynamoDB access "
            "to the api-cache table"
        ),
    )


_MAX_SUGGESTED_URLS = 5  # the most URLs Grok may suggest per person that are looked at


def _fresh_suggested_urls(bio_profile: Dict[str, Any], origin: Any) -> "list[str]":
    """The suggested URLs (popped from the profile; at most ``_MAX_SUGGESTED_URLS``, strings only)
    that no earlier run queued, whatever its review status: those cost no fetch and no Grok request.
    """
    from src.utils import find_queue

    suggested = bio_profile.pop("source_urls", [])
    urls = [
        u
        for u in (suggested if isinstance(suggested, list) else [])[
            :_MAX_SUGGESTED_URLS
        ]
        if isinstance(u, str)
    ]
    return [
        u
        for u in urls
        if find_queue.is_queueable(
            u
        )  # a malformed or unsafe URL is never logged or fetched
        and not find_queue.already_queued(_FIND_PROVIDER, u, origin)
    ]


def _queue_suggested_urls(
    bio_profile: Dict[str, Any],
    person_data: Dict[str, Any],
    person_name: str,
    grok_client: GrokClient,
) -> int:
    """Validate the source URLs Grok suggested and queue each relevant page for human review
    (provider ``llm-find``, origin: the person record's ULID). Nothing is written to
    ``biography_sources[]``: a find is held in the queue until a human approves it, so the record is
    not changed by it. The same-site links on each relevant page are followed first (D20). Returns
    the number of finds queued. Raises ``find_queue.FindNotStored`` when the queue refused a write:
    the caller leaves the person unstamped, so the next run asks again (Grok's answer is cached, so
    nothing is paid twice)."""
    from src.utils import find_queue

    origin = find_queue.entity_origin("person", person_data, query=person_name)
    if origin is None:
        bio_profile.pop("source_urls", None)
        return 0
    fresh = _fresh_suggested_urls(bio_profile, origin)
    if not fresh:
        return 0
    logger.info("  Validating %d source URL(s)...", len(fresh))
    from src.utils.batch_pending import Pending

    queued = 0
    pending = Pending()  # batch rounds: every page's link checks go in the same round
    for r in validate_source_urls(fresh, person_name, grok_client):
        if r["relevant"]:
            try:
                queued += _follow_and_queue(
                    r, origin, person_name, grok_client, skip=set(fresh)
                )
            except BatchModeCollecting as e:
                pending.note(e)
    pending.raise_if_queued()
    return queued


def _follow_and_queue(
    r: Dict[str, Any],
    origin: Any,
    person_name: str,
    grok_client: GrokClient,
    followed_from: Optional[str] = None,
    skip: Optional[set] = None,
) -> int:
    """Queue one relevant page (1 when newly queued). D20: a suggested page's same-site links are
    followed BEFORE it is queued (Grok checks each; a yes is validated like a suggested URL and
    queued with ``followed_from``); a followed page is not followed again (one hop)."""
    from src.enrichment import followed_links
    from src.utils import find_pages, find_queue

    if followed_from is None:
        followed_links.follow(
            r["url"],
            followed_links.cleaned_html(r["url"], r.get("page") or ""),
            context=person_name,
            grok_client=grok_client,
            handle=lambda u, _text: _followed_page(
                u, r["url"], origin, person_name, grok_client
            ),
            skip=lambda u: u in (skip or set())
            or find_queue.already_queued(_FIND_PROVIDER, u, origin),
        )
    page = find_pages.keep(r["url"], r.get("page") or "", r.get("provenance"))
    params = {"suggested_by": "grok", "validation": r["status"], **page}
    if followed_from:
        params["followed_from"] = followed_from
    status = find_queue.enqueue_find(
        provider=_FIND_PROVIDER,
        url=r["url"],
        verdict=find_queue.RELEVANT,  # fetched, and Grok called the page relevant
        origin=origin,
        summary=f"Grok-suggested source for {person_name}"
        + (" (linked from a verified page)" if followed_from else ""),
        params=params,
    )
    if status == find_queue.FAILED:
        raise find_queue.FindNotStored(find_queue.clean_for_log(r["url"]))
    return 1 if status == find_queue.ENQUEUED else 0


def _followed_page(
    url: str, parent: str, origin: Any, person_name: str, grok_client: GrokClient
) -> int:
    """Grok's page check of a followed link (the suggested-URL check) and, when relevant, its queue."""
    for r in validate_source_urls([url], person_name, grok_client, max_urls=1):
        if r["relevant"]:
            return _follow_and_queue(r, origin, person_name, grok_client, parent)
    return 0


def _load_person_for_enrichment(person_file: Path) -> Optional[tuple]:
    """Load person file, return (data, name, bio_profile) or None if skip."""
    from src.utils.entity_records import load_record

    # a corrupt record is alerted (record.corrupt) and the book held at the end of the run
    person_data = load_record(person_file, "enrich_biographies")
    if person_data is None:
        return None

    person_name = person_data.get("name", "")
    if not person_name:
        return None

    bio_profile = person_data.get("biographical_profile") or {}
    if _is_already_enriched(
        person_data
    ):  # the ONE gate (the in-place path uses it too)
        logger.debug(
            "  Already enriched or recently not found: %s, skipping", person_name
        )
        return None
    if person_data.get("enrichment_status") == "not_found":
        logger.info("  Re-searching (stale not_found): %s", person_name)

    return person_data, person_name, bio_profile


def _run_enrichment_steps(
    person_name: str,
    bio_profile: Dict[str, Any],
    grok_client: GrokClient,
    search_references_flag: bool,
    person_data: Dict[str, Any],
) -> bool:
    """Run all enrichment steps, return True if any data added. Pages Grok suggested are queued
    for review (``person_data``'s ULID is their origin) and do not count as data added.
    """
    from src.enrichment import portrait_check as pc

    with _bio_cache_lock:
        _portrait_contexts[person_name] = (grok_client, pc.year_range(person_data))
        _portrait_pending.discard(person_name)
    from src.extraction import biography_sources as bs

    due = bs.sources_to_ask(person_data)
    searches = (("Grokipedia", search_grokipedia), ("Wikipedia", search_wikipedia))
    try:
        added = False
        for source_name, search in searches:
            if source_name in due:
                added = (
                    _search_and_enrich(
                        person_name, source_name, search, bio_profile, grok_client
                    )
                    or added
                )
        # Wikidata (facts, identity check) and the native-language article, from the
        # Wikipedia page's item: TODO items 6 and 10
        from src.extraction.biography_wikidata import wikidata_steps

        added = wikidata_steps(person_name, bio_profile, grok_client, due) or added
        with _bio_cache_lock:
            queued = person_name in _portrait_pending
        if (
            queued
        ):  # the portrait check was queued: collect the run, do not mark not_found
            raise BatchModeCollecting(f"portrait_check queued for {person_name}")
    finally:
        with _bio_cache_lock:
            _portrait_contexts.pop(person_name, None)
            _portrait_pending.discard(person_name)
    if search_references_flag:
        added = _follow_references(bio_profile, grok_client) or added
    _queue_suggested_urls(bio_profile, person_data, person_name, grok_client)
    return added


def enrich_person_biography(
    person_file: Path,
    grok_client: GrokClient,
    search_references_flag: bool = True,
) -> bool:
    """Enrich person biography from external sources."""

    loaded = _load_person_for_enrichment(person_file)
    if not loaded:
        return False

    person_data, person_name, bio_profile = loaded
    base = copy.deepcopy(
        person_data
    )  # what is on disk now; the final write applies the diff
    logger.info("Enriching: %s", person_name)

    try:
        added = _run_enrichment_steps(
            person_name, bio_profile, grok_client, search_references_flag, person_data
        )
    except BatchModeCollecting:
        # Batch mode — request collected, don't mark as not_found
        return False
    except FindNotStored as e:
        _find_not_stored(person_name, e)
        return False

    enriched, changed = _finish_enrichment(
        person_data, bio_profile, grok_client, bool(added)
    )
    if not changed:
        return False  # an outage before any lookup was recorded: left as it was
    try:
        from src.extraction.people import (
            Person,
        )  # pylint: disable=import-outside-toplevel

        if (
            person_data.get("enrichment_status") == "enriched"
        ):  # as before: a lookup-only
            Person(
                **person_data
            )  # update of a record with no data is not model-validated
    except Exception as e:
        observe_error(
            "biographies",
            "validation_failed",
            note="the enriched person record failed validation and was NOT saved; the person "
            "is retried next run. If it repeats, fix the field the error type points at and "
            "re-run Phase 3 biography enrichment",
            file=getattr(person_file, "name", str(person_file)),
            err=type(e).__name__,
        )
        return False

    if not persist_delta(person_file, base, person_data, "people", entity="people"):
        return False  # refused (the guard alerted) or gone: not saved, not counted
    if enriched:
        logger.info("  ✅ Enriched %s", person_name)
    else:
        logger.info("  No new data found")
    return enriched


def _finish_enrichment(
    person_data: Dict[str, Any],
    bio_profile: Dict[str, Any],
    grok_client: Any,
    added: bool = False,
) -> "tuple[bool, bool]":
    """After the due sources were asked (both entry points): the status from what has been
    recorded (``enriched`` once any source answered; ``not_found`` only when none failed this
    pass, so an outage is not taken for a miss), the search date, then the award citations for
    every person with an award (whatever the biography lookups found: TODO item 12b) and the
    title memberships. Returns (has biography data, the record changed)."""
    from src.extraction import biography_sources as bs
    from src.utils.wikimedia_client import PEOPLE, lookup_was_transient

    person_data["biographical_profile"] = bio_profile
    if bs.apply_full_name(
        person_data
    ):  # the page's own title; ``name`` stays the book's
        observe_info(
            "biographies",
            "full_name_set",
            name=str(person_data.get("name"))[:60],
            full_name=str(person_data.get("full_name"))[:80],
        )
    # an outage this pass (a failed lookup, or one flagged by any other step) is not a miss
    flagged = lookup_was_transient(PEOPLE, person_data.get("name", ""), None)
    status, stamped, asked = bs.stamp_status(person_data, bio_profile, added, flagged)
    # Authoritative award citations (Hall of Valor ...): fail-safe, see AWARD_SOURCING.md
    _source_award_citations(person_data)
    if status == "enriched":
        # Civilian group memberships implied by title/aliases (date-unverified; an opt-in Grok
        # temporal validation confirms them). Fail-safe.
        _derive_and_validate_title_memberships(person_data, grok_client)
    return bool(added), stamped or asked


def _is_already_enriched(person_data: Dict[str, Any]) -> bool:
    """Gate: True if this person should be SKIPPED (already enriched or a fresh
    not_found). Mirrors the skip logic in ``_load_person_for_enrichment`` so the
    in-place and file-based paths gate identically.
    """
    from src.extraction import biography_sources as bs

    return not bs.sources_to_ask(person_data)


def enrich_person_from_sources(person_data: Dict[str, Any], grok_client) -> bool:
    """Enrich ONE person record from Grokipedia/Wikipedia IN PLACE (Phase 2).

    Augments ``person_data`` with: Grokipedia bio + Wikipedia bio (with search
    fallback) + Wikipedia portrait image (preserved to storage) + authoritative award
    citations + title-implied memberships. Returns True if anything changed.

    Does **no file I/O** on person files — the caller (the Phase-2 people extractor)
    owns the save path (``write_json_with_lock``). Reuses all the existing fetch /
    caching helpers.

    GATED: skips (returns False) when the record is already enriched or is a fresh
    ``not_found`` (same staleness logic as ``enrich_all_people`` via
    ``_load_person_for_enrichment`` / ``enrichment_gate.should_re_search``). On a genuine
    ``BatchModeCollecting`` the request is collected and False is returned (not marked
    not_found).
    """
    person_name = person_data.get("name", "")
    if not person_name:
        return False

    if _is_already_enriched(person_data):
        logger.debug("  Already enriched / fresh not_found: %s, skipping", person_name)
        return False

    bio_profile = person_data.get("biographical_profile") or {}
    logger.info("Enriching (phase 2): %s", person_name)

    try:
        added = _run_enrichment_steps(
            person_name,
            bio_profile,
            grok_client,
            search_references_flag=True,
            person_data=person_data,
        )
    except BatchModeCollecting:
        # Batch mode — request collected; leave record untouched (don't mark not_found).
        raise
    except FindNotStored as e:
        _find_not_stored(person_name, e)
        return False

    return _finish_enrichment(person_data, bio_profile, grok_client, bool(added))[1]


def _merge_simple_fields(
    bio_profile: Dict[str, Any], enrichment: Dict[str, Any]
) -> bool:
    """Merge simple fields. Returns True if modified."""
    from src.extraction.people import BIO_SIMPLE_FIELDS

    modified = False
    for field in BIO_SIMPLE_FIELDS:
        if enrichment.get(field) and not bio_profile.get(field):
            bio_profile[field] = enrichment[field]
            modified = True

    return modified


def _merge_list_fields(bio_profile: Dict[str, Any], enrichment: Dict[str, Any]) -> bool:
    """Merge list fields without duplicates. Returns True if modified."""
    from src.extraction.people import (
        _deduplicate_awards,
        _deduplicate_ranks,
        _deduplicate_units,
        _merge_list_field,
    )

    modified = False

    # Map fields to their deduplication functions
    field_handlers = {
        "ranks": _deduplicate_ranks,
        "units_served": _deduplicate_units,
        "military_awards": _deduplicate_awards,
        "education": None,
        "aliases": None,
    }

    for field, dedupe_func in field_handlers.items():
        if enrichment.get(field):
            existing = bio_profile.get(field, [])
            merged = _merge_list_field(existing.copy(), enrichment[field], dedupe_func)
            if merged != existing:
                bio_profile[field] = merged
                modified = True

    return modified


def _merge_family(bio_profile: Dict[str, Any], enrichment: Dict[str, Any]) -> bool:
    """Merge family data. Returns True if modified."""
    modified = False

    if enrichment.get("family"):
        existing_family = bio_profile.get("family", {})
        new_family = enrichment["family"]

        if new_family.get("spouse") and not existing_family.get("spouse"):
            existing_family["spouse"] = new_family["spouse"]
            modified = True

        if new_family.get("children"):
            existing_children = existing_family.get("children", [])
            child_set = set(existing_children)
            for child in new_family["children"]:
                if child not in child_set:
                    existing_children.append(child)
                    modified = True
            existing_family["children"] = existing_children

        bio_profile["family"] = existing_family

    return modified


def _pop_source_provenance(enrichment: Dict[str, Any]) -> Dict[str, Any]:
    """Remove and validate the private provenance keys. Only a page URL this module builds
    (Grokipedia article / Wikipedia permalink) is accepted; a missing/invalid confidence falls
    back to the documented default with its basis recorded."""
    page = enrichment.pop("_source_url", None)
    if not _citable_page(page):
        page = None
    confidence = enrichment.pop("_confidence", None)
    basis = enrichment.pop("_confidence_basis", None)
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
        confidence, basis = (
            _DEFAULT_EXTERNAL_CONFIDENCE,
            "default for an external source",
        )
    language = enrichment.pop("_language", None)
    excerpt = enrichment.pop("_original_excerpt", None)
    return {
        "page": page,
        "page_title": enrichment.pop("_page_title", None),
        "retrieved_at": enrichment.pop("_retrieved_at", None),
        "confidence": confidence,
        "confidence_basis": basis,
        "language": language if isinstance(language, str) else None,
        "translated": enrichment.pop("_translated", None) is True,
        "original_excerpt": str(excerpt)[:_EXCERPT_CHARS] if excerpt else None,
    }


_EXCERPT_CHARS = 500  # a translated source's own words kept with its entry
_OTHER_WIKIPEDIA = re.compile(r"^https://[a-z]{2,3}\.wikipedia\.org/")


def _citable_page(page: Any) -> bool:
    """A page URL this module builds: a Grokipedia article, a Wikipedia permalink (English or
    another language's), a Wikidata item."""
    from src.extraction.wikidata_person import WIKIDATA_PAGE

    return isinstance(page, str) and (
        page.startswith((_GROKIPEDIA_PAGE, _WIKI_PAGE_URL, WIKIDATA_PAGE))
        or bool(_OTHER_WIKIPEDIA.match(page))
    )


def _merge_enrichment(
    bio_profile: Dict[str, Any], enrichment: Dict[str, Any], reference: bool = False
) -> bool:
    """Record one source's answer (``biography_sources``: owner 2026-12-15, "DO NOT RESOLVE
    CONFLICTS, simply record the data"): its whole answer in its own entry; top-level fields keep
    the first value recorded (an empty one is filled), list fields are the union, stated group
    affiliations are added citing the page (only when their sentence is in the text the source
    gave). ``reference``: a page about ANOTHER entity the person's source points to (a unit, a
    related person) - it only fills empty fields, as before; its answer, differences and
    affiliations are not this person's. Returns True when the source gave any data.
    """
    from src.extraction import biography_sources as bs
    from src.extraction.people import BIO_SIMPLE_FIELDS

    source = enrichment.pop("_source", "Unknown")
    prov = _pop_source_provenance(enrichment)
    source_text = str(enrichment.pop("_source_text", "") or "")
    values = bs.answer_values(enrichment)
    if not values:
        return False
    before = copy.deepcopy(bio_profile)
    _merge_simple_fields(bio_profile, enrichment)
    _merge_list_fields(bio_profile, enrichment)
    _merge_family(bio_profile, enrichment)
    if reference:
        return _record_reference(bio_profile, before, source, prov, enrichment)
    _add_stated_affiliations(bio_profile, values, source, prov["page"], source_text)
    entry = bs.source_entry(
        before, bio_profile, source, prov, values, BIO_SIMPLE_FIELDS
    )
    bs.put_entry(bio_profile, entry)
    if entry.get("differs_from"):
        observe_info(
            "biographies",
            "sources_differ",
            source=source,
            fields=",".join(sorted(entry["differs_from"])),
            note="recorded, not resolved: the entry's differs_from names the other source",
        )
    return True


def _record_reference(bio_profile, before, source, prov, enrichment) -> bool:
    """A followed reference's entry: the fields it filled, as before (no values / affiliations)."""
    filled = [k for k in enrichment if bio_profile.get(k) != before.get(k)]
    if not filled:
        return False
    entry: Dict[str, Any] = {
        "source": source,
        "page": prov["page"],
        "confidence": prov["confidence"],
        "confidence_basis": prov["confidence_basis"],
        "fields_sourced": filled,
        "fields_set": filled,
    }
    bio_profile.setdefault("biography_sources", []).append(entry)
    return True


def _add_stated_affiliations(bio_profile, values, source, page, source_text) -> None:
    from src.extraction import biography_sources as bs
    from src.extraction.people import _merge_group_affiliations

    stated, dropped = bs.cite_affiliations(values, source, page, source_text)
    if stated:
        bio_profile["group_affiliations"] = _merge_group_affiliations(
            bio_profile.get("group_affiliations", []), stated
        )
    if dropped:
        observe_warn_counted(
            "biographies",
            "affiliations_not_recorded",
            key=(source,),
            every=50,
            source=source,
            dropped=dropped,
            note="group affiliations Grok gave without a sentence found in the source's text "
            "(or past the per-answer cap) were not recorded; they stay in the entry's values. "
            "Many of these: check prompts/biography.yaml's evidence rule against the answers",
        )


_DEFAULT_EXTERNAL_CONFIDENCE = (
    0.8  # non-Wikipedia external sources: no match quality known
)


def _find_group_file(
    unit_name: str, group_index: Dict[str, str], groups_dir: Path
) -> Optional[Path]:
    """Find a people group file for a unit name.

    Fast path: exact case-insensitive name match. Otherwise match via the canonical
    unit key (number + service + arm + echelon, nickname-resolved) so that
    '9th Division' links to a group stored as '9th Infantry Division', and
    'Screaming Eagles' links to the '101st Airborne Division' — the SAME matcher the
    group deduper uses. Service/arm/echelon/number vetoes still apply (never a false link).
    """
    # Fast path: exact name.
    for key, filename in group_index.items():
        if key.lower() == unit_name.lower():
            path = groups_dir / filename
            if path.exists():
                return path

    # Canonical-key path (unify linker with deduper).
    return _find_group_file_by_key(unit_name, group_index, groups_dir)


class GroupLookupFailed(Exception):
    """The canonical-key group lookup raised: the unit's group is UNKNOWN (not "absent")."""


@lru_cache(maxsize=16384)
def _unit_key(name: str):
    """``derive_unit_key(name)``, once per distinct name (the group index is walked for every
    unit of every person)."""
    from src.dedup.unit_key import derive_unit_key

    return derive_unit_key(name)


def _find_group_file_by_key(
    unit_name: str, group_index: Dict[str, str], groups_dir: Path
) -> Optional[Path]:
    """The group whose canonical unit key matches ``unit_name``'s. A missing/corrupt nickname
    table (``NicknameTableError``) propagates so the step holds; any other failure is a miss.
    """
    from src.dedup.unit_key import NicknameTableError

    try:
        from src.dedup.unit_key import unit_keys_match

        uk = _unit_key(unit_name)
        if not uk.numbers:
            return None  # no number -> can't canonical-key match (avoid false links)
        for key, filename in group_index.items():
            gk = _unit_key(
                key
            )  # derived once per distinct name (cached), not per person x unit
            if not gk.numbers:
                continue
            matched, _ = unit_keys_match(uk, gk)
            if matched:
                path = groups_dir / filename
                if path.exists():
                    return path
    except NicknameTableError:
        raise  # the table is missing/corrupt (alerted once): hold the step, never link blindly
    except (
        Exception
    ) as e:  # noqa: BLE001 - linking is best-effort; never block enrichment
        observe_warn_counted(
            "biographies",
            "group_lookup_failed",
            key=(type(e).__name__,),
            unit=unit_name[:80],
            error=type(e).__name__,
            reason=str(e)[:200],
            note="Looking up the group of a unit raised, so the person is not linked to it and "
            "NO provisional group is created for it (that would duplicate an existing group). "
            "Check the error type (src.dedup.unit_key) and re-run Phase 3 biography enrichment",
        )
        raise GroupLookupFailed(unit_name) from e
    return None


def _member_entry(
    person_id: str, person_name: str, unit: Dict[str, Any]
) -> Dict[str, Any]:
    """The group-side member entry for a person (civilian memberships keep their provenance)."""
    member = {
        "PersonID": person_id,
        "name": person_name,
        "role": unit.get("role", "Member"),
        "from_date": unit.get("from"),
        "to_date": unit.get("to"),
        "source": "biographical_enrichment",
        "confidence": 0.8,
    }
    # Civilian memberships carry provenance so the group side knows an unverified
    # title membership is PROVISIONAL (not a confirmed member).
    for extra in (
        "membership_kind",
        "date_verified",
        "implied_from_title",
        "source_page",
    ):
        if unit.get(extra) is not None:
            member[extra] = unit[extra]
    if unit.get(
        "source"
    ):  # the biography source that states the membership (its page above)
        member["stated_by"] = unit["source"]
    # A date-unverified membership is lower confidence on the group side.
    if unit.get("date_verified") is False and unit.get("implied_from_title"):
        member["confidence"] = 0.3
    return member


def _add_member_to_group(
    group_file: Path, person_id: str, person_name: str, unit: Dict[str, Any]
) -> bool:
    """Add person as member to a group file. Returns True if added.

    The read, the membership check and the write all happen under one ``locked_json`` (no slow
    call between them), so a concurrent member add or enrichment of the group is not lost. A
    refused write is alerted once by the guard; here it only means "not linked"."""
    from src.utils.file_lock import locked_json

    if load_record(group_file, "enrich_biographies") is None:  # corrupt: alerted once
        return False
    with locked_json(group_file) as (group_data, save):
        if not isinstance(group_data, dict) or not group_data:
            return False
        members = group_data.setdefault("members", [])
        if any(m.get("PersonID") == person_id for m in members):
            return False
        members.append(_member_entry(person_id, person_name, unit))
        return bool(save(group_data))


def _link_person_to_groups(
    person_file: Path, people_groups_dir: Path, grok_client: Any = None
) -> int:
    """Add person as member to matching people groups based on units_served."""
    if not people_groups_dir.exists():
        return 0

    person_data = load_record(
        person_file, "enrich_biographies"
    )  # corrupt: alerted once
    if person_data is None:
        return 0

    bio = person_data.get("biographical_profile", {})
    units = bio.get("units_served", [])
    affiliations = bio.get("group_affiliations", [])
    if not units and not affiliations:
        return 0

    person_id = person_data.get("PersonID", "")
    person_name = person_data.get("name", "")
    if not person_name:
        return 0

    index_file = people_groups_dir / "index.json"
    if not index_file.exists():
        return 0
    group_index = load_json_index(
        index_file, "people_groups"
    )  # unreadable: raises, holds

    linked = _link_units(
        units,
        group_index,
        people_groups_dir,
        person_id,
        person_name,
        grok_client=grok_client,
        person_data=person_data,
    )
    linked += _link_affiliations(
        affiliations,
        group_index,
        people_groups_dir,
        person_id,
        person_name,
        person_data=person_data,
    )
    return linked


def _validate_and_canonicalize_unit(
    grok_client: Any, unit_name: str
) -> Optional[Dict[str, str]]:
    """LLM validity + canonicalization gate before minting a group from a person's unit.

    A person's ``units_served`` entry is a free-text string ("4th Division"); we only create a
    group for it if Grok confirms it is a REAL, identifiable military formation and returns a
    canonical name. Returns ``{"canonical": <name>, "echelon": <echelon|"">}`` or ``None`` when
    unverifiable / unknown (fail-safe: on any error or UNKNOWN we do NOT create — null-over-fake).
    """
    try:
        prompt = (
            "You are validating a World War II military unit reference for a database. "
            f'Is "{unit_name}" a real, identifiable military formation (not a vague/garbled '
            "fragment)? If YES, reply with exactly one line of JSON: "
            '{"valid": true, "canonical_name": "<full canonical unit name>", '
            '"echelon": "<division|regiment|battalion|company|corps|army|brigade|"">"}. '
            'If it is NOT a real identifiable unit, reply exactly: {"valid": false}. '
            "Reply with ONLY the JSON, no prose."
        )
        raw = grok_client.chat_completion(prompt).strip()
        start, end = raw.find("{"), raw.rfind("}")
        if start == -1 or end == -1:
            return None
        parsed = json.loads(raw[start : end + 1])
        if not isinstance(parsed, dict) or not parsed.get("valid"):
            return None
        canonical = str(parsed.get("canonical_name") or "").strip()
        if not canonical:
            return None
        return {
            "canonical": canonical,
            "echelon": str(parsed.get("echelon") or "").strip(),
        }
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer, not a failure
    except (
        Exception
    ) as e:  # noqa: BLE001 - validation is best-effort; never block linking
        observe_warn_counted(
            "biographies",
            "unit_validation_failed",
            key=(type(e).__name__,),
            note="Grok's unit validation errored, so the unit got no group and the person is "
            "not linked to it; check the Grok errors in this log and re-run Phase 3 biography "
            "enrichment",
            err=type(e).__name__,
        )
        return None


def _provisional_group_event_mentions(
    person_data: Dict[str, Any],
    context: str = "Unit membership derived from a person's service record",
) -> list:
    """Carry the person's event/source lineage onto a minted group so the group is traceable
    back to WHERE it came from ("track the event source"). No mention id (owner D38); the
    EventID/Sub_eventID references are preserved verbatim (never re-minted)."""

    out = []
    for em in person_data.get("event_mentions", []) or []:
        if not isinstance(em, dict):
            continue
        em = canonical_event_mention(em)  # an old record may still spell Sub-eventID
        # Build omitting falsy keys: the GROUPS event_mentions schema makes EventID NON-nullable,
        # while a person's EventID is nullable — so a None/absent reference must be OMITTED, never
        # written as null (the item has no `required` list, so omission is schema-valid).
        item: Dict[str, Any] = {"context": context}
        for key in (
            "EventID",
            "Event_Name",
            "Sub_eventID",
            "Sub_event_Name",
            "book",
            "author",
            "series",
        ):
            val = em.get(key)
            if val:
                item[key] = val
        out.append(item)
    return out


def _unit_group_kind(unit_name: str, person_name: str) -> Dict[str, Any]:
    """The provisional-group fields of a military unit minted from a person's units_served."""
    return {
        "group_type": "military_unit",
        "context": "Unit membership derived from a person's service record",
        "description": (
            f"Military unit, provisionally created from the service record of "
            f"{person_name or 'a person'} (source reference: \"{unit_name}\"). "
            "Not yet independently extracted from a narrative source."
        ),
        "reason": (
            "provisional: bootstrapped from a person's units_served (LLM-validated as a real "
            f'formation, canonicalized from "{unit_name}"); awaiting narrative extraction / '
            "dedup confirmation"
        ),
    }


# a stated affiliation's group_kind -> the people_group's group_type
# (prompts/people_groups.yaml's group_type vocabulary; it has no civilian type, so
# civilian_organization is new)
_AFFILIATION_GROUP_TYPES = {
    "party": "political_party",
    "armed_service": "military_unit",
    "government": "government_organization",
    "paramilitary": "military_unit",
    "civilian_org": "civilian_organization",
}


def _affiliation_aliases(aff: Dict[str, Any]) -> list:
    """A created group's other names: the native name and the abbreviations."""
    names = [aff.get("native_name"), *(aff.get("abbreviations") or [])]
    return [
        n.strip()
        for n in names
        if isinstance(n, str) and len(n.strip()) >= 3 and n.strip() != aff.get("group")
    ]


def _affiliation_group_kind(aff: Dict[str, Any], person_name: str) -> Dict[str, Any]:
    """The provisional-group fields of a group minted from a biography source's stated
    affiliation: its sentence and page are the group's provenance."""
    who = person_name or "a person"
    source = aff.get("source") or "a biography source"
    page = aff.get("source_page") or ""
    at = f" ({page})" if page else ""
    return {
        "group_type": _AFFILIATION_GROUP_TYPES[str(aff.get("group_kind"))],
        "context": f"Affiliation of {who} stated by {source}",
        # the page's own sentence is kept as the name's provenance, not in the description (a
        # later prompt reads descriptions)
        "description": f"Created from {source}'s statement that {who} belonged to it{at}. "
        "Not yet independently extracted from a narrative source.",
        "provenance": {
            "group_name": {
                "sourced_from": "biography_affiliation",
                "source": source,
                "page": page or None,
                "evidence": str(aff.get("evidence") or "")[:500],
                "person": who,
            }
        },
        "reason": f"provisional: created from a biography source's stated affiliation "
        f"({source}{at}); awaiting narrative extraction / dedup confirmation",
        "aliases": _affiliation_aliases(aff),
    }


def _create_provisional_group(
    unit_name: str,
    canon: Dict[str, str],
    group_index: Dict[str, str],
    people_groups_dir: Path,
    person_data: Dict[str, Any],
    kind: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """Mint a PROVISIONAL military-unit people_group derived from a person's unit affiliation.

    Born ``enrichment_status="ambiguous"`` with an ``enrichment_ambiguity_reason`` recording that
    it was bootstrapped from a single person (not independently extracted), and carrying the
    person's event/source lineage in ``event_mentions`` so dedup/Phase-3 can confirm + enrich it.
    Persistence (GroupID mint, merge-vs-create, index.json, write_json_with_lock) is delegated to
    the shared ``people_groups._save_group`` — this helper only assembles the provisional record.
    Returns the new/merged file path (or None on failure).
    """
    try:
        from src.extraction.people_groups import (
            _save_group,
        )

        canonical = canon["canonical"]
        person_name = person_data.get("name", "")
        spec = kind or _unit_group_kind(unit_name, person_name)
        ems = _provisional_group_event_mentions(person_data, spec["context"])
        first_em = ems[0] if ems else {}
        group: Dict[str, Any] = {
            "group_name": canonical,
            "name": canonical,
            "group_type": spec["group_type"],
            "description": spec["description"],
            "members": [],
            "event_mentions": ems,
            "enrichment_status": "ambiguous",
            "enrichment_ambiguity_reason": spec["reason"],
        }
        if spec.get("aliases"):
            group["aliases"] = list(spec["aliases"])
        if spec.get("provenance"):
            group["_provenance"] = spec["provenance"]
        if canon.get("echelon"):
            group["military_hierarchy"] = {"echelon": canon["echelon"]}

        index_file = people_groups_dir / "index.json"
        # Reuse the canonical persist path (mints GroupID, merges-or-creates, updates index,
        # schema-validated write, stamps book/author/series onto event_mentions from the source).
        _save_group(
            people_groups_dir,
            index_file,
            group,
            first_em.get("book") or "",
            first_em.get("author") or "",
            first_em.get("series") or "",
        )
        # Resolve the file _save_group wrote/merged, and keep this run's in-memory index hot.
        return _resolve_saved_group_path(
            canonical, group, group_index, people_groups_dir, unit_name, person_data
        )
    except Exception as e:  # noqa: BLE001 - best-effort; never block linking
        observe_warn_counted(
            "group",
            "provisional_create_failed",
            key=(type(e).__name__,),
            unit=unit_name[:80],
            error=type(e).__name__,
            reason=str(e)[:200],
            note="A provisional group could not be created for a person's unit, so the person "
            "is not linked to it (retried next run). Check the error type (people_groups."
            "_save_group, the group index) and re-run Phase 3 biography enrichment",
        )
        return None


def _resolve_saved_group_path(
    canonical, group, group_index, people_groups_dir, unit_name, person_data
) -> Optional[Path]:
    """Resolve the path _save_group wrote (via index.json), update the in-memory index, and
    verify the file actually exists (a blocked write must NOT yield a phantom path)."""
    from src.extraction.people_groups import _name_to_filename
    from src.utils.find_queue import clean_for_log
    from src.utils.text_utils import normalize_name

    index_file = people_groups_dir / "index.json"
    norm = normalize_name(canonical)
    filename = load_json_index(index_file, "people_groups").get(norm)
    if not filename:
        filename = _name_to_filename(canonical, str(group.get("GroupID", "")))
    group_index[norm] = filename
    created_path = people_groups_dir / filename
    if not created_path.exists():
        # _save_group's write was blocked (schema guard). Do NOT hand back a phantom path —
        # that would make _add_member_to_group open() a nonexistent file and crash linking.
        observe_warn(
            "group",
            "provisional_create_blocked",
            unit=unit_name,
            note="write not persisted; the schema guard or lock refused it, rerun after fixing the group file",
        )
        return None
    observe_info(
        "group",
        "provisional_created",
        unit=clean_for_log(unit_name, 80),
        canonical=clean_for_log(canonical, 80),
        derived_from_person=person_data.get("PersonID", ""),
    )
    return created_path


def _resolve_or_create_group_file(
    unit_name, group_index, people_groups_dir, grok_client, person_data
):
    """Find the matching group file; if none and creation is enabled (grok_client+person_data
    both present), LLM-validate the unit and mint a provisional group. Returns a path or None.
    """
    try:
        group_file = _find_group_file(unit_name, group_index, people_groups_dir)
    except GroupLookupFailed:
        return None  # alerted: absent is not known, so nothing is minted
    if group_file or grok_client is None or person_data is None:
        return group_file
    canon = _validate_and_canonicalize_unit(grok_client, unit_name)
    if not canon:
        return None
    return _create_provisional_group(
        unit_name, canon, group_index, people_groups_dir, person_data
    )


def _link_units(
    units,
    group_index,
    people_groups_dir,
    person_id,
    person_name,
    grok_client=None,
    person_data=None,
) -> int:
    """Link a person to each matching military-unit group (by unit key). Returns count linked.

    When no group matches AND provisional creation is enabled (env ``PROVISIONAL_GROUPS=true``)
    and a grok_client is available, LLM-validate the unit and mint a provisional group, then link
    into it — so a person's stated unit no longer silently fails to connect (coverage gap close).
    """
    import os

    create_missing = (
        os.getenv("PROVISIONAL_GROUPS", "false").lower() == "true"
        and grok_client is not None
        and person_data is not None
    )
    linked = 0
    for unit in units:
        unit_name = unit.get("unit", "")
        if not unit_name:
            continue
        group_file = _resolve_or_create_group_file(
            unit_name,
            group_index,
            people_groups_dir,
            grok_client if create_missing else None,
            person_data if create_missing else None,
        )
        if not group_file:
            continue
        try:
            added = _add_member_to_group(group_file, person_id, person_name, unit)
        except (
            Exception
        ) as e:  # noqa: BLE001 - one bad group file must not abort linking others
            observe_warn_counted(
                "biographies",
                "member_link_failed",
                key=(type(e).__name__,),
                note="a person was NOT linked to a group because its file could not be read or "
                "written; fix the group file named in the next errors and re-run Phase 3 "
                "biography enrichment",
                file=getattr(group_file, "name", ""),
                err=type(e).__name__,
            )
            continue
        if added:
            linked += 1
            logger.info("  Linked %s → %s", person_name, unit_name)
    return linked


def _affiliation_names(aff: Dict[str, Any]) -> list:
    """The names a group affiliation is looked up by: its name and native name - not its
    abbreviations (a short one, "SS" or "Army", would join the person to whichever group has that
    name; they are kept as the created group's aliases)."""
    names = [aff.get("group"), aff.get("native_name")]
    return [n for n in names if isinstance(n, str) and n.strip()]


def _affiliation_group_file(aff, group_index, people_groups_dir, person_data):
    """The group of an affiliation: found under any of its names; else, for a membership a
    biography source states (with its sentence), created (TODO item 3: "if need create a
    People_Group"), when its kind is one the prompt names. A title-implied membership never
    creates one."""
    for name in _affiliation_names(aff):
        found = _find_group_file_by_name(name, group_index, people_groups_dir)
        if found:
            return found
    if (
        person_data is None
        or aff.get("implied_from_title")
        or not aff.get("evidence")
        or aff.get("group_kind") not in _AFFILIATION_GROUP_TYPES
    ):
        return None
    canon = {"canonical": str(aff["group"]).strip(), "echelon": ""}
    kind = _affiliation_group_kind(aff, person_data.get("name", ""))
    return _create_provisional_group(
        canon["canonical"], canon, group_index, people_groups_dir, person_data, kind
    )


def _link_affiliations(
    affiliations,
    group_index,
    people_groups_dir,
    person_id,
    person_name,
    person_data=None,
) -> int:
    """Link a person to non-unit group memberships (party, armed service, government body,
    organisation; title-implied ones too). The membership's date_verified flag travels onto the
    member record (unverified -> PROVISIONAL member). Returns count linked."""
    linked = 0
    for aff in affiliations:
        if not isinstance(aff, dict):
            continue
        gname = aff.get("group", "")
        if not gname:
            continue
        group_file = _affiliation_group_file(
            aff, group_index, people_groups_dir, person_data
        )
        if not group_file:
            continue
        member = {
            "role": aff.get("role") or "Member",
            "from": aff.get("from") or aff.get("as_of_source_date"),
            "to": aff.get("to"),
            "source": aff.get("source"),
            "source_page": aff.get("source_page"),
            "membership_kind": aff.get("group_kind"),
            "date_verified": bool(aff.get("date_verified")),
            "implied_from_title": bool(aff.get("implied_from_title")),
        }
        if _add_member_to_group(group_file, person_id, person_name, member):
            linked += 1
            tag = "verified" if member["date_verified"] else "provisional"
            from src.utils.find_queue import clean_for_log

            logger.info(
                "  Linked %s → %s [%s]", person_name, clean_for_log(gname, 80), tag
            )
    return linked


def _find_group_file_by_name(name, group_index, groups_dir):
    """Find a group file for a civilian membership by name (case-insensitive, or the index's
    normalised form). (Civilian org names are not unit-key resolvable; GroupID-based
    reconciliation is handled by dedup/merge, not here.)"""
    from src.utils.text_utils import normalize_name

    wanted = {(name or "").lower(), normalize_name(name or "")}
    for key, filename in group_index.items():
        if key.lower() in wanted:
            p = groups_dir / filename
            if p.exists():
                return p
    return None


def enrich_all_people(
    people_dir: Path,
    grok_client: GrokClient,
    max_people: Optional[int] = None,
    search_references_flag: bool = True,
    max_workers: int = 6,
) -> int:
    """Enrich all people in directory from external sources.

    Args:
        people_dir: Directory containing person JSON files
        grok_client: Grok API client
        max_people: Maximum people to enrich (None for all)
        search_references_flag: Whether to follow references

    Returns:
        Number of people enriched
    """
    if not people_dir.exists():
        logger.error("Directory not found: %s", people_dir)
        return 0

    person_files = [f for f in people_dir.glob("*.json") if is_record_file(f)]

    if max_people:
        person_files = person_files[:max_people]

    logger.info("Enriching %d people from external sources...", len(person_files))

    enriched = _enrich_people_parallel(
        person_files, grok_client, search_references_flag, max_workers
    )

    # Link enriched people to people groups
    _link_people_to_groups(person_files, people_dir, grok_client)

    logger.info("=" * 60)
    logger.info(
        "Enrichment complete: %d/%d people enriched", enriched, len(person_files)
    )
    if _award_citations_enabled():
        from src.enrichment.award_hall_of_valor import log_run_summary

        log_run_summary()  # the run's Hall of Valor match counts (one line, not per person)

    return enriched


def _enrich_people_parallel(
    person_files: list,
    grok_client: GrokClient,
    search_references_flag: bool,
    max_workers: int,
) -> int:
    """Enrich all person files in a thread pool; return the enriched count.
    Extracted verbatim from enrich_all_people — same Heartbeat lifecycle, same
    per-future error handling and progress logging."""
    from src.utils.heartbeat import Heartbeat

    heartbeat = Heartbeat(timeout=300, label="Phase 3")
    heartbeat.start()

    enriched = 0
    processed = 0
    total = len(person_files)

    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _enrich_one(pf):
        return enrich_person_biography(pf, grok_client, search_references_flag)

    failed = 0
    try:
        from src.utils.pool_abort import cancel_queued_on_abort

        with (
            ThreadPoolExecutor(max_workers=max_workers) as pool,
            cancel_queued_on_abort(pool),
        ):
            futures = {pool.submit(_enrich_one, pf): pf for pf in person_files}
            for future in as_completed(futures):
                pf = futures[future]
                processed += 1
                try:
                    if future.result():
                        enriched += 1
                except (
                    Exception
                ) as e:  # noqa: BLE001 - one person must not stop the rest
                    failed += 1
                    observe_warn_counted(
                        "enrich_biographies",
                        "person_worker_failed",
                        key=(type(e).__name__,),
                        file=pf.stem,
                        error=type(e).__name__,
                        reason=str(e)[:200],
                        note="Enriching one person raised; the person is skipped this run and "
                        "retried next run. Check the error type; a code bug repeats for every "
                        "person",
                    )
                if processed % 10 == 0 or processed == total:
                    logger.info(
                        "  People progress: %d/%d done (%d enriched)",
                        processed,
                        total,
                        enriched,
                    )
                heartbeat.ping(f"{pf.stem} ({enriched} enriched)")
    finally:
        heartbeat.stop()
    if failed:
        observe_anomaly(
            "enrich_biographies",
            "people_workers_failed",
            note="Some people could not be enriched because their worker raised (see the "
            "person_worker_failed alerts); they are retried next run",
            needed=total,
            enriched=enriched,
            failed=failed,
        )
    return enriched


def _link_people_to_groups(
    person_files: list, people_dir: Path, grok_client: Any = None
) -> None:
    """Link enriched people to people-group files (if the dir exists). Extracted
    verbatim from enrich_all_people — same path, same logging."""
    people_groups_dir = people_dir.parent / "people_groups"
    if people_groups_dir.exists():
        logger.info("Linking people to groups...")
        groups_linked = 0
        for person_file in person_files:
            groups_linked += _link_person_to_groups(
                person_file, people_groups_dir, grok_client
            )
        if groups_linked:
            logger.info("Linked %d person-group membership(s)", groups_linked)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Enrich people biographies from external sources"
    )
    parser.add_argument("--max-people", type=int, help="Maximum people to enrich")
    parser.add_argument(
        "--no-references", action="store_true", help="Don't follow references"
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    people_dir = Path("output/people")
    cache_dir = Path("cache/grok_cache")
    grok_client = GrokClient(cache_dir)

    enrich_all_people(
        people_dir,
        grok_client,
        max_people=args.max_people,
        search_references_flag=not args.no_references,
    )

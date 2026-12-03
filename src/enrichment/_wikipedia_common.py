"""Shared Wikipedia/Wikimedia-Commons enrichment helpers.

equipment_wikipedia and groups_wikipedia are parallel entity-specific enrichers. What legitimately
differs by entity kind stays in each module (keyword whitelist, title variants, the WWII rule, cache
namespace, record fields). Everything else is owned here: the Wikipedia page lookup
(:func:`lookup_wikipedia_page`), the result dict (:func:`page_result`, which strips Wikipedia's
tracking query before the Commons licence lookup), the per-file enrich step (:func:`enrich_file`),
the directory loop (:func:`enrich_files`), image dedup (:func:`add_wikipedia_image`) and the Commons
licence lookup (:func:`fetch_commons_license`).
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from src.utils.wikimedia_client import HEADERS as WIKI_HEADERS

logger = logging.getLogger(__name__)

_WIKI_API = "https://en.wikipedia.org/w/api.php"
_PAGE_PARAMS = {
    "action": "query",
    "prop": "extracts|pageimages",
    "exintro": "True",
    "explaintext": "True",
    "redirects": "1",
    "piprop": "original",
}


def _wiki_url(title: str) -> str:
    return f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"


def lookup_wikipedia_page(
    title: str,
    *,
    subject: str,
    accept_page: Callable[[dict, str], Optional[dict]],
) -> Any:  # -> dict | None | search_cache.TRANSIENT sentinel
    """Direct Wikipedia lookup of ``title`` for an ``subject`` kind (``equipment`` / ``group``).

    ``accept_page(page_data, title)`` applies the entity rules and returns the result dict or None.
    Returns the first accepted result, None (a genuine miss, or the article URL was fetched <90 days
    ago), or ``TRANSIENT`` (rate limit / block / 5xx / network / an unparseable answer: not a miss, so
    the caller must not negative-cache it). A url_registry or lookup failure is observed.
    """
    from src.utils.observe import observe_warn_counted
    from src.utils.search_cache import TRANSIENT
    from src.utils.wikimedia_client import wikimedia_json_or_transient

    # URL-keyed dedup (not entity-keyed): skip if this article URL was fetched <90d ago.
    try:
        from src.utils import url_registry

        if not url_registry.should_fetch_content(_wiki_url(title)):
            return None
    except (
        Exception
    ) as e:  # noqa: BLE001 - registry is an optimisation; observe, then look up
        observe_warn_counted(
            "wikipedia",
            "url_registry_failed",
            key=(subject, "should_fetch_content", type(e).__name__),
            subject=subject,
            error=type(e).__name__,
            note="url_registry.should_fetch_content failed, so the 90-day article dedup is "
            "skipped and the article is fetched again; check the url registry table/credentials",
        )
    try:
        data = wikimedia_json_or_transient(
            "wikipedia",
            _WIKI_API,
            {**_PAGE_PARAMS, "titles": title},
            title,
            summary=f"{subject} title={title[:40]!r}",
        )
        if not isinstance(data, dict):
            return TRANSIENT  # TRANSIENT, or non-200 / not JSON / error body: not a genuine miss
        for page_id, page_data in (data.get("query") or {}).get("pages", {}).items():
            if page_id == "-1":
                continue
            result = accept_page(page_data, title)
            if result is not None:
                return result
    except (
        Exception
    ) as e:  # noqa: BLE001 - unknown failure: defer, never negative-cache
        observe_warn_counted(
            "wikipedia",
            "lookup_failed",
            key=(subject, type(e).__name__),
            subject=subject,
            title=title[:80],
            error=type(e).__name__,
            note=f"{subject} Wikipedia lookup raised; it is retried next run (not cached as a "
            "miss). If it repeats for every title, check the Wikipedia response format/network",
        )
        return TRANSIENT
    return None


def page_result(
    page_data: dict, title: str, fetch_license: Callable[[str], Optional[str]]
) -> dict:
    """The result dict for an accepted page: extract, article URL, image URL and its Commons licence.

    Wikipedia appends tracking params (``?utm_source=...``) to image URLs; query and fragment are
    stripped so the Commons ``File:`` title is valid for the licence lookup (the image URL kept in
    the result is unchanged). The article is recorded in url_registry as searched; a registry
    failure is observed.
    """
    from src.utils.observe import observe_warn_counted

    img_url = page_data.get("original", {}).get("source", "")
    license_info = None
    if img_url:
        clean_url = img_url.split("?", 1)[0].split("#", 1)[0]
        license_info = fetch_license(clean_url.rsplit("/", 1)[-1])
    resolved = _wiki_url(page_data.get("title", title))
    try:
        from src.utils import url_registry

        url_registry.finalize_searched(
            resolved, relevant=True, context="wikipedia", source="wikipedia"
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - provenance bookkeeping; observe, keep the result
        observe_warn_counted(
            "wikipedia",
            "url_registry_failed",
            key=("page_result", "finalize_searched", type(e).__name__),
            error=type(e).__name__,
            note="url_registry.finalize_searched failed, so this article is not recorded as "
            "searched and may be fetched again within 90 days; check the url registry table",
        )
    return {
        "extract": page_data.get("extract", ""),
        "wikipedia_url": resolved,
        "image": img_url,
        "license": license_info or "unknown",
    }


def add_wikipedia_image(rec: dict, result: dict) -> None:
    """Put the article's image first in ``rec['images']``, once: a re-run (retry) whose image URL is
    already listed adds no second copy."""
    image = result.get("image")
    known = {i.get("url") for i in rec.get("images") or [] if isinstance(i, dict)}
    if image and image not in known:
        rec.setdefault("images", []).insert(
            0,
            {
                "url": image,
                "license": result.get("license", "unknown"),
                "source": "wikipedia",
            },
        )


def enrich_file(
    f: Path,
    *,
    scope: str,
    name_field: str,
    entity: str,
    namespace: str,
    search: Callable[[str], Optional[dict]],
    apply: Callable[[dict, Optional[dict]], dict],
    label: str,
) -> Tuple[bool, bool]:
    """Enrich one entity file. Returns ``(did_lookup, enriched)``.

    ``did_lookup`` is True only when the file passed every gate and a lookup ran (the caller then
    sleeps for the rate limit). Gates: corrupt record (alerted by ``load_record``), already enriched
    or checked, missing or short name. A transient lookup is not stamped (looked up again next run).
    """
    from src.enrichment.enrich_write import update_enriched
    from src.utils.entity_records import load_record
    from src.utils.wikimedia_client import lookup_was_transient

    data = load_record(f, scope)  # corrupt: alerted, the book is held
    if data is None:
        return False, False
    if data.get("wikipedia_url") or data.get("wikipedia_checked_at"):
        return False, False
    name = data.get(name_field, "")
    if not name or len(name) < 3:
        return False, False

    result = search(name)
    if lookup_was_transient(namespace, name, result):
        return True, False  # unknown, not a miss: do NOT stamp wikipedia_checked_at
    update_enriched(f, entity, lambda rec: apply(rec, result))
    if result:
        logger.info(
            "  ✓ Wikipedia enriched %s: %s → %s", label, name, result["wikipedia_url"]
        )
        return True, True
    return True, False


def enrich_files(
    directory: Path,
    enrich_one: Callable[[Path], Tuple[bool, bool]],
    *,
    label: str,
    max_items: Optional[int] = None,
) -> int:
    """Run ``enrich_one`` over ``directory/*.json`` (not ``index.json``), sleeping 1 s after each
    lookup (rate limit). Stops after ``max_items`` enriched. Returns the number enriched.
    """
    enriched = 0
    for f in sorted(directory.glob("*.json")):
        if f.name == "index.json":
            continue
        if max_items and enriched >= max_items:
            break
        did_lookup, was_enriched = enrich_one(f)
        if was_enriched:
            enriched += 1
        if did_lookup:
            time.sleep(1)  # Rate limit
    logger.info("%s Wikipedia enrichment: %d enriched", label, enriched)
    return enriched


def cached_variant_search(
    cache_ns: str,
    name: str,
    lookup: Callable[[str], Any],
    titles: Iterable[str],
    images: Dict[str, dict],
    images_lock: Any,
) -> Optional[dict]:
    """Shared search for the groups/equipment enrichers: search-cache read, then try each title in
    order (first real hit wins), then cache the outcome.

    ``lookup(title)`` returns a result dict, None (genuine miss) or ``search_cache.TRANSIENT``.
    A hit is cached and its image remembered; a genuine miss on every title is negative-cached; if
    any title failed TRANSIENTLY and nothing hit, nothing is cached and ``name`` is marked transient
    (src.utils.wikimedia_client) so the caller does not stamp the record as checked.
    """
    from src.utils.search_cache import TRANSIENT, cache_result, get_cached
    from src.utils.wikimedia_client import mark_transient

    cached = get_cached(cache_ns, name)
    if cached == "NOT_FOUND":
        return None
    if cached:
        return json.loads(cached)

    result, transient = None, False
    for title in titles:
        r = lookup(title)
        if r is TRANSIENT:
            transient = True
        elif r:
            result = r
            break

    if result:
        cache_result(cache_ns, name, json.dumps(result))
        with images_lock:
            images[name] = {
                "url": result.get("image", ""),
                "license": result.get("license", "unknown"),
            }
    elif transient:
        mark_transient(cache_ns, name, "lookup")
    else:
        cache_result(cache_ns, name, None)  # genuine miss -> negative-cache
    return result


def fetch_commons_license(filename: str) -> Optional[str]:
    """Return the Wikimedia Commons ``LicenseShortName`` for ``File:<filename>``, or None.

    Best-effort (a license lookup must never break enrichment): any error is observed and
    None is returned. Routed through src.utils.wikimedia_client (shared rate-limit policy; provenance-recorded).
    """
    try:
        from src.utils.wikimedia_client import TRANSIENT, wikimedia_get

        resp = wikimedia_get(
            "wikimedia-commons",
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query",
                "format": "json",
                "titles": f"File:{filename}",
                "prop": "imageinfo",
                "iiprop": "extmetadata",
            },
            headers=WIKI_HEADERS,
            timeout=10,
            subject=filename,
            result_summary_fn=lambda r: f"license status={r.status_code}",
        )
        if resp is TRANSIENT:
            return (
                None  # license is best-effort; the client already logged the transient
            )
        if resp.status_code == 200:
            pages = resp.json().get("query", {}).get("pages", {})
            for page_data in pages.values():
                ii = page_data.get("imageinfo", [])
                if ii:
                    meta = ii[0].get("extmetadata", {})
                    return meta.get("LicenseShortName", {}).get("value", "unknown")
    except (
        Exception
    ) as e:  # noqa: BLE001 - license is best-effort: observed, never breaks enrichment
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "wikipedia",
            "license_lookup_failed",
            key=(type(e).__name__,),
            file=filename[:80],
            error=type(e).__name__,
            note="Commons licence lookup raised; the image is recorded with licence 'unknown'. "
            "If it repeats, check the Commons API response format/network",
        )
    return None

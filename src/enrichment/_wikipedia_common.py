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

import functools
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from src.utils.wikimedia_client import COMMONS_API, WIKIPEDIA_API
from src.utils.wikimedia_client import HEADERS as WIKI_HEADERS

logger = logging.getLogger(__name__)

_WIKI_API = WIKIPEDIA_API  # the one constant lives in wikimedia_client
_PAGE_PARAMS = {
    "action": "query",
    "prop": "extracts|pageimages|pageprops",
    "ppprop": "disambiguation",  # only that property: a disambiguation page carries it (any value)
    "exintro": "True",
    "explaintext": "True",
    "redirects": "1",
    "piprop": "original",
}


#: marker set by :func:`page_result` when the image was omitted (licence unresolved); popped by
#: :func:`lookup_wikipedia_page`, so it never reaches a record
IMAGE_PENDING = "_image_pending"


def _wiki_url(title: str) -> str:
    return f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"


def _article_cache_ns(subject: str) -> str:
    return f"wikipedia_article_{subject}"


def _cached_article(subject: str, title: str) -> Optional[dict]:
    """The accepted result stored for this article URL by an earlier lookup, or None."""
    from src.utils.search_cache import get_cached

    cached = get_cached(_article_cache_ns(subject), _wiki_url(title))
    if not cached or cached == "NOT_FOUND":
        return None
    try:
        out = json.loads(cached)
    except ValueError:
        return None  # unreadable entry: fetch again
    return out if isinstance(out, dict) else None


def _remember_article(subject: str, title: str, result: dict) -> None:
    """Keep the accepted result under the article URL, so a later entity that shares the article
    (or a re-run) is answered from it while url_registry says the URL was fetched <90 days ago.
    """
    from src.utils.search_cache import cache_result

    from src.utils.url_registry import RETENTION_DAYS

    # kept for the registry's own window (not the 30-day default): the registry skips the fetch for
    # that long, so the result it relies on must outlive it
    cache_result(
        _article_cache_ns(subject),
        _wiki_url(title),
        json.dumps(result),
        positive_days=RETENTION_DAYS,
    )


def is_disambiguation(page_data: dict) -> bool:
    """True for a Wikipedia disambiguation page (MediaWiki ``pageprops.disambiguation`` is present
    on one, with an empty value)."""
    return "disambiguation" in (page_data.get("pageprops") or {})


def _entity_pages(data: dict, title: str):
    """The answer's real pages: not the missing page ("-1") and not a disambiguation page ("X
    may refer to ..." lists other articles: never an entity's own article, though its extract can
    pass a keyword / WWII check, so a genuine miss for this title)."""
    query = data.get("query") or {}
    for page_id, page_data in query.get("pages", {}).items():
        if page_id == "-1":
            continue
        if is_disambiguation(page_data):
            logger.debug("wikipedia disambiguation page skipped title=%s", title[:80])
            continue
        sources = redirect_sources(query, page_data.get("title"))
        yield {**page_data, "redirected_from": sources} if sources else page_data


def redirect_sources(query: dict, target: Any) -> list:
    """The titles Wikipedia redirected to ``target`` (``query.redirects[].from``): what was asked
    for, when the page answering it has another title."""
    return [
        r["from"]
        for r in query.get("redirects") or []
        if isinstance(r, dict) and r.get("to") == target and r.get("from")
    ]


def _first_accepted(data: dict, subject: str, title: str, accept_page) -> Any:
    """The first page ``accept_page`` accepts (kept unless its image licence is pending),
    TRANSIENT when a page cannot be judged yet, else None."""
    from src.utils.search_cache import TRANSIENT

    for page_data in _entity_pages(data, title):
        result = accept_page(page_data, title)
        if result is TRANSIENT:
            return (
                TRANSIENT  # e.g. an unresolved image licence: never kept as an answer
            )
        if result is not None:
            # an article whose image licence was unresolved is not kept: the next lookup fetches
            # it again and so re-resolves the image (the licence lookup is only ever cached on
            # success)
            if not result.pop(IMAGE_PENDING, False):
                _remember_article(subject, title, result)
            return result
    return None


def lookup_wikipedia_page(
    title: str,
    *,
    subject: str,
    accept_page: Callable[[dict, str], Optional[dict]],
) -> Any:  # -> dict | None | search_cache.TRANSIENT sentinel
    """Direct Wikipedia lookup of ``title`` for an ``subject`` kind (``equipment`` / ``group``).

    ``accept_page(page_data, title)`` applies the entity rules and returns the result dict or None.
    Returns the first accepted result, None (a genuine miss), or ``TRANSIENT`` (rate limit / block /
    5xx / network / an unparseable answer: not a miss, so the caller must not negative-cache it
    nor stamp the record checked). An article fetched <90 days ago is answered from the result kept
    for it; when url_registry says "recent" but no result was kept (an entry from before results
    were kept, or an entity write that did not land) the article is fetched for real: the registry
    is only an optimisation and must never turn into a deferral. A url_registry or lookup failure
    is observed.
    """
    from src.utils.observe import observe_warn_counted
    from src.utils.search_cache import TRANSIENT
    from src.utils.wikimedia_client import wikimedia_json_or_transient

    kept = _cached_article(subject, title)
    if kept is not None:
        return kept
    # URL-keyed dedup is served by the kept result above. url_registry saying "recent" with no kept
    # result is NOT consulted: it falls through to a real fetch (the registry is an optimisation).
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
        return _first_accepted(data, subject, title, accept_page)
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


def page_result(
    page_data: dict, title: str, fetch_license: Callable[[str], Optional[str]]
) -> dict:
    """The result dict for an accepted page: extract, article URL, image URL and its Commons licence.

    An unresolved Commons licence omits the image (the article is kept) and sets ``IMAGE_PENDING``.

    Wikipedia appends tracking params (``?utm_source=...``) to image URLs; query and fragment are
    stripped so the Commons ``File:`` title is valid for the licence lookup (the image URL kept in
    the result is unchanged). It does NOT touch url_registry: the article is recorded as searched
    by :func:`record_article_searched` only after the caller has written the entity record.
    """
    from src.utils.clock import utc_today_iso
    from src.utils.observe import observe_warn_counted

    image_pending = False
    img_url = page_data.get("original", {}).get("source", "")
    license_info = None
    if img_url:
        clean_url = img_url.split("?", 1)[0].split("#", 1)[0]
        license_info = fetch_license(clean_url.rsplit("/", 1)[-1])
        if not license_info:
            # Commons could not answer: the licence is UNRESOLVED, which is not the answer
            # "unknown" and must not be recorded as one. Keep the article (extract + URL) but omit
            # the image (no URL, no licence); IMAGE_PENDING keeps the article out of the cache so a
            # later lookup retries the image.
            img_url = ""
            image_pending = True
            observe_warn_counted(
                "wikipedia",
                "image_omitted_license_unresolved",
                key=("page_result",),
                title=title[:80],
                note="Commons gave no licence for the article image, so the image is omitted and "
                "the article is kept without it (not cached; the image is retried on the next "
                "lookup). If it repeats, check Commons availability or the file",
            )
    resolved = _wiki_url(page_data.get("title", title))
    out = {
        "extract": page_data.get("extract", ""),
        "wikipedia_url": resolved,
        "image": img_url,
        "license": license_info or "unknown",  # "unknown" only without an image
        "retrieved": utc_today_iso(),
    }
    if page_data.get("redirected_from"):
        out["redirected_from"] = list(page_data["redirected_from"])
    if image_pending:
        out[IMAGE_PENDING] = True
    return out


def record_article_searched(result: dict) -> bool:
    """Record the article of an accepted ``result`` in url_registry as searched (90-day dedup).

    Call it only AFTER the entity record carrying the result was written: "searched" must imply the
    data landed. Returns True when recorded; a failure is observed and returns False (the article
    is then simply fetched again within 90 days).
    """
    from src.utils.observe import observe_warn_counted

    url = result.get("wikipedia_url")
    try:
        from src.utils import url_registry

        if url and url_registry.finalize_searched(
            url, relevant=True, context="wikipedia", source="wikipedia"
        ):
            return True
        failure = "returned_none"
    except (
        Exception
    ) as e:  # noqa: BLE001 - provenance bookkeeping; observe, keep the record
        failure = type(e).__name__
    observe_warn_counted(
        "wikipedia",
        "url_registry_failed",
        key=("record_article_searched", failure),
        error=failure,
        note="url_registry.finalize_searched failed, so this article is not recorded as "
        "searched and may be fetched again within 90 days; check the url registry table",
    )
    return False


def add_wikipedia_image(rec: dict, result: dict) -> None:
    """Put the article's image first in ``rec['images']``, once: a re-run (retry) whose image URL is
    already listed adds no second copy."""
    image = result.get("image")
    known = {i.get("url") for i in rec.get("images") or [] if isinstance(i, dict)}
    if image and image not in known:
        entry = {
            "url": image,
            "license": result.get("license", "unknown"),
            "source": "wikipedia",
            "candidate_source": "wikipedia",
            # provenance: the article the image is on, and when it was retrieved (a result kept
            # from before these were recorded has no date: omitted, never invented)
            "source_page_url": result.get("wikipedia_url"),
        }
        if result.get("retrieved"):
            entry["candidate_added_at"] = result["retrieved"]
        rec.setdefault("images", []).insert(0, entry)


def enrich_file(
    f: Path,
    *,
    scope: str,
    name_field: str,
    entity: str,
    namespace: str,
    search: Callable[[str], Optional[dict]],
    apply: Callable[..., dict],
    label: str,
    prepare: Optional[Callable[[dict, dict], Any]] = None,
) -> Tuple[bool, bool]:
    """Enrich one entity file. Returns ``(did_lookup, enriched)``.

    ``prepare(record, result)`` (optional, only for a found article) runs BEFORE the record's file
    lock is taken, for slow work (a download, a Grok call); its return is passed to ``apply`` as a
    third argument. ``BatchModeCollecting`` from it means the work was queued: nothing is stamped.

    ``did_lookup`` is True only when the file passed every gate and a lookup ran (the caller then
    sleeps for the rate limit). Gates: corrupt record (alerted by ``load_record``), already enriched
    or checked, missing or short name. A transient lookup is not stamped (looked up again next run).
    """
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
    if prepare is not None and result:
        from src.grok_client import BatchModeCollecting

        try:
            prepared = prepare(data, result)
        except BatchModeCollecting:
            return True, False  # queued: looked at again after the batch
        apply = functools.partial(_apply_prepared, apply, prepared)
    return _write_and_record(f, scope, entity, apply, result, name, label)


def _apply_prepared(
    apply: Callable[..., dict], prepared: Any, rec: dict, result: Optional[dict]
) -> dict:
    return apply(rec, result, prepared)


def _write_and_record(
    f: Path,
    scope: str,
    entity: str,
    apply: Callable[[dict, Optional[dict]], dict],
    result: Optional[dict],
    name: str,
    label: str,
) -> Tuple[bool, bool]:
    """Write the entity record, THEN record the article as searched (only if it landed).
    Returns ``(did_lookup, enriched)``."""
    from src.enrichment.enrich_write import update_enriched

    written = update_enriched(f, entity, lambda rec: apply(rec, result))
    if not result:
        return True, False
    if not written:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            scope,
            "enrichment_not_written",
            key=(f.name,),
            file=f.name,
            note="the Wikipedia result was found but the record was not written (future-schema "
            "record, vanished file, or refused by the write guard); it is retried next run. "
            "See the preceding schema/write-guard alert",
        )
        return True, False
    record_article_searched(result)  # only after the record landed
    logger.info(
        "  ✓ Wikipedia enriched %s: %s → %s", label, name, result["wikipedia_url"]
    )
    return True, True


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
                "source_page_url": result.get("wikipedia_url"),
                "retrieved": result.get("retrieved"),
            }
    elif transient:
        mark_transient(cache_ns, name, "lookup")
    else:
        cache_result(cache_ns, name, None)  # genuine miss -> negative-cache
    return result


def fetch_commons_license(filename: str) -> Optional[str]:
    """Return the Wikimedia Commons ``LicenseShortName`` for ``File:<filename>``, ``"unknown"`` when
    Commons answers but asserts no licence (or has no such file), or None when it could not answer.

    None means UNRESOLVED (outage / non-200 / error): the caller must not store or cache it as a
    licence (:func:`page_result` omits the image). A lookup never breaks enrichment: any error
    is observed and None is returned. Routed through src.utils.wikimedia_client (shared rate-limit policy; provenance-recorded).
    """
    try:
        from src.utils.wikimedia_client import TRANSIENT, wikimedia_get

        resp = wikimedia_get(
            "wikimedia-commons",
            COMMONS_API,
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
        if resp is TRANSIENT or resp is None:
            # an outage (TRANSIENT) or a request Commons refused for this name (None, counted
            # bad_subject by the client): unresolved, the image is omitted, never "unknown"
            return None
        status = getattr(resp, "status_code", None)
        if status == 200:
            pages = resp.json().get("query", {}).get("pages", {})
            for page_data in pages.values():
                ii = page_data.get("imageinfo", [])
                if ii:
                    meta = ii[0].get("extmetadata", {})
                    return meta.get("LicenseShortName", {}).get("value", "unknown")
            return "unknown"  # Commons answered: it has no such file (a genuine answer)
        _warn_license_unresolved(filename, f"http_{status}")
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
            note="Commons licence lookup raised; the image is omitted and retried "
            "on the next lookup. If it repeats, check the Commons API response format/network",
        )
    return None


def _warn_license_unresolved(filename: str, reason: str) -> None:
    """Alert that Commons gave no usable licence answer (the article image is omitted)."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "wikipedia",
        "license_unresolved",
        key=(reason,),
        file=filename[:80],
        reason=reason,
        note="Commons gave no licence answer; the article image is omitted (article not "
        "cached) and retried on the next lookup. If it repeats, check Commons availability",
    )

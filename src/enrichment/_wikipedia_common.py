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
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

from src.utils.wikimedia_client import COMMONS_API, WIKIPEDIA_API, wiki_page_url
from src.utils.wikimedia_client import HEADERS as WIKI_HEADERS

logger = logging.getLogger(__name__)

_WIKI_API = WIKIPEDIA_API  # the one constant lives in wikimedia_client
_PAGE_PARAMS = {
    "action": "query",
    # info+revisions: the revision the extract was read from (CC BY-SA attribution cites it)
    "prop": "extracts|pageimages|pageprops|info|revisions",  # info: lastrevid
    "rvprop": "ids|timestamp",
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
    if not isinstance(out, dict) or lacks_revision(out):
        return (
            None  # no revision id (kept before they were recorded): fetched again, once
        )
    return out


#: set on a result whose answer carried no revision id (its value: the day it was read), so an
#: article the API never gives a revision for is fetched again at most once a day, not on every lookup
REVISION_UNAVAILABLE = "revision_unavailable"


def lacks_revision(result: dict) -> bool:
    """True for a kept Wikipedia result without the revision id its extract was read from (stored
    before revisions were recorded): stale, fetched again ONCE (the fresh result carries it). A
    result marked ``revision_unavailable`` today (the API gave none) is not stale until tomorrow.
    """
    if result.get("revision_id"):
        return False
    from src.utils.clock import utc_today_iso

    return result.get(REVISION_UNAVAILABLE) != utc_today_iso()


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
    for page_id, page_data in (data.get("query") or {}).get("pages", {}).items():
        if page_id == "-1":
            continue
        if is_disambiguation(page_data):
            logger.debug("wikipedia disambiguation page skipped title=%s", title[:80])
            continue
        yield page_data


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
    page_data: dict, title: str, fetch_license: Callable[[str], Any]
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
    image_info = None
    if img_url:
        clean_url = img_url.split("?", 1)[0].split("#", 1)[0]
        image_info = as_image_info(fetch_license(clean_url.rsplit("/", 1)[-1]))
        if not image_info:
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
    image_info = image_info or {}
    page_title = page_data.get("title", title)
    out = {
        "extract": page_data.get("extract", ""),
        "wikipedia_url": _wiki_url(page_title),
        "image": img_url,
        "license": image_info.get("license")
        or "unknown",  # "unknown" only without an image
        "retrieved": utc_today_iso(),
        **_revision_fields(page_data, page_title),
        **{f"image_{k}": v for k, v in image_info.items() if k != "license" and v},
    }
    if image_pending:
        out[IMAGE_PENDING] = True
    return out


def _revision_fields(page_data: dict, title: str) -> dict:
    """``revision_id`` / ``revision_timestamp`` / ``permalink`` of the revision the extract was read
    from (``prop=info|revisions``: the newest revision is the one the extract text is of). Empty
    except for the ``revision_unavailable`` marker when the answer carries no revision id (the
    caller records that loudly, nothing is invented). A ``revisions`` entry that is not an object
    is ignored; a timestamp that is not ISO-8601 is dropped.
    """
    from src.utils.clock import utc_today_iso

    revisions = page_data.get("revisions")
    first = revisions[0] if isinstance(revisions, list) and revisions else None
    newest = first if isinstance(first, dict) else {}
    revision = newest.get("revid") or page_data.get("lastrevid")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision <= 0:
        return {REVISION_UNAVAILABLE: utc_today_iso()}
    out: Dict[str, Any] = {
        "revision_id": revision,
        "permalink": wiki_page_url(title, revision),
    }
    if _is_iso_timestamp(newest.get("timestamp")):
        out["revision_timestamp"] = newest["timestamp"]
    return out


def _is_iso_timestamp(value: Any) -> bool:
    """True for an ISO-8601 date-time string (MediaWiki's ``2024-05-01T12:00:00Z``)."""
    from datetime import datetime

    if not isinstance(value, str) or not value:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def as_image_info(fetched: Any) -> Optional[dict]:
    """The Commons answer as a dict: a dict stays, a bare licence string (older ``fetch_license``
    callables) becomes ``{"license": ...}``, anything else (None: unresolved) is None.
    """
    if isinstance(fetched, dict):
        return fetched if fetched.get("license") else None
    if isinstance(fetched, str) and fetched:
        return {"license": fetched}
    return None


#: the record fields of the revision an article's text was read from
REVISION_FIELDS = (
    "wikipedia_revision_id",
    "wikipedia_revision_timestamp",
    "wikipedia_permalink",
)
#: stamped when a refresh could not resolve a revision (so the record is not refetched every pass)
REVISION_UNRESOLVED_FIELD = "wikipedia_revision_unresolved_at"


def needs_revision(rec: dict) -> bool:
    """True for a record that holds a Wikipedia article stored without the revision id (before
    revisions were recorded) and whose refresh was not already tried: its article is fetched again
    on the next enrichment pass, this record only (no mass re-fetch)."""
    external = rec.get("external_data")
    article = rec.get("wikipedia_url") or (
        external.get("wikipedia_url") if isinstance(external, dict) else None
    )
    return bool(
        article
        and not rec.get("wikipedia_revision_id")
        and not rec.get(REVISION_UNRESOLVED_FIELD)
    )


def apply_revision(rec: dict, result: Optional[dict], reason: str = "") -> None:
    """Record on ``rec`` the revision ``result``'s extract was read from. Without one a record that
    still lacks it is stamped ``wikipedia_revision_unresolved_at`` (not refetched every pass) and
    the gap is alerted with ``reason`` (what actually happened: the answer carried no revision id,
    the stored article could not be re-read, ...).
    """
    from src.utils.clock import utc_today_iso

    if result and result.get("revision_id"):
        rec["wikipedia_revision_id"] = result["revision_id"]
        rec["wikipedia_permalink"] = result.get("permalink")
        if result.get("revision_timestamp"):
            rec["wikipedia_revision_timestamp"] = result["revision_timestamp"]
        rec.pop(REVISION_UNRESOLVED_FIELD, None)
        return
    if rec.get("wikipedia_revision_id") or not (result or needs_revision(rec)):
        return
    from src.utils.observe import observe_warn_counted

    rec[REVISION_UNRESOLVED_FIELD] = utc_today_iso()
    why = reason or (
        "the Wikipedia answer carried no revision id"
        if result
        else "no Wikipedia result for the record"
    )
    observe_warn_counted(
        "wikipedia",
        "revision_unresolved",
        key=("apply_revision", why[:60]),
        reason=why[:200],
        note=f"a Wikipedia article is stored without the revision id its text came from ({why}), "
        "so CC BY-SA attribution cannot name the revision; the record is stamped and not "
        "refetched. Check the article on the record (wikipedia_url) and clear "
        f"{REVISION_UNRESOLVED_FIELD} to retry",
    )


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


#: the Commons credit kept on an image entry: author (Artist), credit (Credit line), the licence's
#: URL and the file's description page
_IMAGE_CREDIT_FIELDS = ("author", "credit", "license_url", "file_page_url")


def add_wikipedia_image(rec: dict, result: dict) -> None:
    """Put the article's image first in ``rec['images']``, once: a re-run (retry) whose image URL is
    already listed adds no second copy."""
    image = result.get("image")
    credit = _image_credit(result)
    existing = next(
        (
            i
            for i in rec.get("images") or []
            if isinstance(i, dict) and i.get("url") == image
        ),
        None,
    )
    if existing is not None:
        # a refresh of an earlier entry: fill the credit it lacks, change nothing it already has
        for field, value in credit.items():
            existing.setdefault(field, value)
    elif image:
        entry = {
            "url": image,
            "license": result.get("license", "unknown"),
            "source": "wikipedia",
            "candidate_source": "wikipedia",
            # provenance: the article the image is on, and when it was retrieved (a result kept
            # from before these were recorded has no date: omitted, never invented)
            "source_page_url": result.get("wikipedia_url"),
            **credit,
        }
        if result.get("retrieved"):
            entry["candidate_added_at"] = result["retrieved"]
        rec.setdefault("images", []).insert(0, entry)


def credit_fields(info: Optional[dict]) -> dict:
    """The credit fields of a Commons answer (:func:`fetch_commons_info`), named as on an
    ``images[]`` entry: what it carries, nothing invented."""
    info = info or {}
    return {f: info[f] for f in _IMAGE_CREDIT_FIELDS if info.get(f)}


def _image_credit(result: dict) -> dict:
    """The Commons credit fields ``result`` carries (``image_<field>``), named as on an
    ``images[]`` entry."""
    return credit_fields({f: result.get(f"image_{f}") for f in _IMAGE_CREDIT_FIELDS})


def already_checked(data: dict) -> bool:
    """A record that holds a Wikipedia article or was checked (hit or miss), revision or not."""
    return bool(data.get("wikipedia_url") or data.get("wikipedia_checked_at"))


def _already_done(data: dict) -> bool:
    """A record already enriched or checked, unless its article lacks the revision id (refreshed)."""
    return already_checked(data) and not needs_revision(data)


def stored_article_url(rec: dict) -> str:
    """The Wikipedia article URL a record holds (top level, or ``external_data`` for equipment)."""
    external = rec.get("external_data")
    return str(
        rec.get("wikipedia_url")
        or (external.get("wikipedia_url") if isinstance(external, dict) else "")
        or ""
    )


def _article_title(url: str) -> Tuple[Optional[str], str]:
    """``(title, "")`` of an English-Wikipedia article URL (``/wiki/<title>`` or
    ``/w/index.php?title=<title>``), else ``(None, why it cannot be read)``. Underscores are
    spaces and the first letter is upper-case, so a spelling variant of one title compares equal.
    """
    from urllib.parse import parse_qs, unquote, urlsplit

    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host != "en.wikipedia.org":
        return (
            None,
            f"the stored URL is not an https en.wikipedia.org article ({host!r})",
        )
    raw = ""
    if parts.path.startswith("/wiki/"):
        raw = unquote(parts.path[len("/wiki/") :])
    elif parts.path == "/w/index.php":
        raw = (parse_qs(parts.query).get("title") or [""])[0]
    title = " ".join(raw.replace("_", " ").split())
    if not title:
        return None, "the stored URL names no article title"
    return title[0].upper() + title[1:], ""


def _refresh_stored_article(
    rec: dict, lookup: Callable[[str], Any]
) -> Tuple[Any, Optional[dict], str]:
    """Re-read the article a record ALREADY holds, never a name search (which could pick another
    article than the one chosen in Phase 2). ``(status, result, reason)``: ``result`` is the page
    only when its canonical (redirect-resolved) URL equals the stored one; else ``reason`` says why
    the stored article was not re-read. ``status`` is the TRANSIENT sentinel when the lookup could
    not answer (nothing is stamped; tried again next run), else None.
    """
    from src.utils.search_cache import TRANSIENT

    stored = stored_article_url(rec)
    title, why = _article_title(stored)
    prefix = "stored article could not be re-read: "
    if title is None:
        return None, None, prefix + why
    found = lookup(title)
    if found is TRANSIENT:
        return TRANSIENT, None, ""
    if not isinstance(found, dict):
        return (
            None,
            None,
            prefix
            + (
                f"Wikipedia returned no accepted page for {title[:80]!r} (the page is missing, a "
                "disambiguation page, or no longer passes the entity rules)"
            ),
        )
    if _article_title(str(found.get("wikipedia_url") or ""))[0] != title:
        return (
            None,
            None,
            prefix
            + (
                f"{title[:80]!r} now resolves to a different article ({found.get('wikipedia_url')})"
            ),
        )
    return None, found, ""


def _apply_refresh(rec: dict, result: Optional[dict], reason: str) -> dict:
    """Fold a refresh of the STORED article into ``rec``: the extract and revision it was read
    from, and the credit of an image already listed. Nothing else changes (no new image, no
    vetting): the article and its image were chosen and checked when the record was enriched.
    """
    if result:
        rec["wikipedia_extract"] = result["extract"][:500]
        if result.get("image") in listed_image_urls(rec):
            add_wikipedia_image(rec, result)  # only fills the credit it lacks
    apply_revision(rec, result, reason)
    return rec


def listed_image_urls(rec: dict) -> set:
    return {i.get("url") for i in rec.get("images") or [] if isinstance(i, dict)}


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
    lookup: Optional[Callable[[str], Any]] = None,
) -> Tuple[bool, bool]:
    """Enrich one entity file. Returns ``(did_lookup, enriched)``.

    A record that holds an article without its revision id is REFRESHED from that stored article
    (``lookup(title)``, no name search: see :func:`_refresh_stored_article`) when ``lookup`` is
    given; the article is never swapped.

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
    name = _name_to_enrich(data, name_field)
    if data is None or not name:
        return False, False

    if lookup is not None and needs_revision(data):
        return _refresh_file(f, scope, entity, data, lookup, name, label)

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


def _name_to_enrich(data: Optional[dict], name_field: str) -> str:
    """The entity's name when it passes the gates (a record that is not already enriched or
    checked, with a name of 3+ characters), else ""."""
    if data is None or _already_done(data):
        return ""
    name = data.get(name_field, "")
    return name if name and len(name) >= 3 else ""


def _refresh_file(
    f: Path,
    scope: str,
    entity: str,
    data: dict,
    lookup: Callable[[str], Any],
    name: str,
    label: str,
) -> Tuple[bool, bool]:
    """Refresh the revision of the article ``data`` already holds (see
    :func:`_refresh_stored_article`) and write it. A transient lookup writes nothing."""
    status, result, reason = _refresh_stored_article(data, lookup)
    if status is not None:
        return True, False  # transient: not stamped, tried again next run
    refresh = functools.partial(_apply_refresh, reason=reason)
    return _write_and_record(f, scope, entity, refresh, result, name, label)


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
        kept = json.loads(cached)
        if not (isinstance(kept, dict) and lacks_revision(kept)):
            return kept
        # kept without a revision id: looked up again (once; the new result is cached with it)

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
    """The Wikimedia Commons ``LicenseShortName`` for ``File:<filename>``: ``"unknown"`` when
    Commons answers but asserts no licence (or has no such file), None when it could not answer
    (see :func:`fetch_commons_info`, which also returns the credit)."""
    info = fetch_commons_info(filename)
    return info["license"] if info else None


#: longest Artist / Credit kept (an attribution line, not a page)
MAX_CREDIT_CHARS = 500


def _plain(value: Any, limit: int = MAX_CREDIT_CHARS) -> str:
    """A Commons extmetadata value as plain text (Artist / Credit are HTML, and an uploader writes
    them): entities decoded FIRST (so an escaped tag is seen as a tag), tags removed by an HTML
    parser, any leftover angle bracket removed, control and invisible characters scrubbed,
    whitespace collapsed, at most ``limit`` characters.
    """
    import html

    from src.utils.html_safety import html_to_text
    from src.utils.text_controls import scrub

    text = value.get("value") if isinstance(value, dict) else value
    plain = scrub(html_to_text(html.unescape(str(text or ""))))
    return " ".join(plain.replace("<", " ").replace(">", " ").split())[:limit]


def commons_file_url(filename: str) -> str:
    """The Commons description page of ``File:<filename>`` (the name percent-encoded)."""
    from urllib.parse import quote

    slug = quote(filename.replace(" ", "_"), safe="_-.,()")
    return f"https://commons.wikimedia.org/wiki/File:{slug}"


#: hosts a licence URL may be on besides Wikimedia: the Creative Commons licence deeds
_LICENSE_HOSTS = ("creativecommons.org",)


_HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


def _plain_url_chars(url: Any) -> bool:
    """ASCII with no backslash, whitespace or control character. Browsers read "\\" as "/" and some
    trim spaces inside a host, but urlsplit does not, so "https://evil.com\\.wikimedia.org/" would
    look like a Wikimedia host to urlsplit: such a URL is refused before it is parsed.
    """
    return (
        isinstance(url, str)
        and url.isascii()
        and not any(
            c == "\\" or c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url
        )
    )


def _https_parts_ok(parts: Any, host: str, port: Optional[int]) -> bool:
    """https, no credentials, the default port, a plain DNS host name."""
    return (
        parts.scheme == "https"
        and not parts.username
        and not parts.password
        and port in (None, 443)
        and bool(_HOSTNAME.fullmatch(host))
    )


def _https_url_on(url: str, extra_hosts: Tuple[str, ...] = ()) -> Optional[str]:
    """The canonical form of ``url`` when it is an https URL, without credentials, on a Wikimedia
    host (or on one of ``extra_hosts``, or a subdomain), else None. The canonical form (lowercase
    scheme and host) is what is stored, so the schema's ^https:// pattern never refuses a URL
    accepted here."""
    from urllib.parse import urlsplit, urlunsplit

    from src.utils.wikimedia_client import is_wikimedia_host

    if not _plain_url_chars(url):
        return None
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port
    except ValueError:
        return None
    on_host = is_wikimedia_host(host) or any(
        host == h or host.endswith("." + h) for h in extra_hosts
    )
    if not (on_host and _https_parts_ok(parts, host, port)):
        return None
    return urlunsplit(("https", host, parts.path, parts.query, parts.fragment))


def _safe_url(field: str, url: str, extra_hosts: Tuple[str, ...] = ()) -> str:
    """:func:`_https_url_on`, or "" for a rejected URL (counted and alerted: Commons metadata is
    written by uploaders, so a ``javascript:`` / ``data:`` / off-site URL is never stored).
    """
    if not url:
        return ""
    canonical = _https_url_on(url, extra_hosts)
    if canonical:
        return canonical
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "wikipedia",
        "commons_url_rejected",
        key=(field,),
        field=field,
        url=url[:80],
        note=f"a Commons {field} was not an https URL on a Wikimedia"
        f"{' or Creative Commons' if extra_hosts else ''} host, so it was dropped (the image keeps "
        "its other credit fields). If this repeats for many files, check the Commons response",
    )
    return ""


def _info_from_imageinfo(filename: str, imageinfo: dict) -> dict:
    """``{license, license_url, author, credit, file_page_url}`` from one Commons ``imageinfo``
    entry. ``license`` is always set (``"unknown"`` when Commons asserts none); the other keys only
    when Commons gives them (never invented); the description page falls back to the file's URL.
    """
    meta = imageinfo.get("extmetadata") or {}
    info = {
        "license": _plain(meta.get("LicenseShortName")) or "unknown",
        "license_url": _safe_url(
            "license_url", _plain(meta.get("LicenseUrl"), 300), _LICENSE_HOSTS
        ),
        "author": _plain(meta.get("Artist")),
        "credit": _plain(meta.get("Credit")),
        "file_page_url": _safe_url(
            "file_page_url", str(imageinfo.get("descriptionurl") or "")
        )
        or commons_file_url(filename),
    }
    return {k: v for k, v in info.items() if v}


def fetch_commons_info(filename: str) -> Optional[dict]:
    """What Wikimedia Commons says of ``File:<filename>`` (``_info_from_imageinfo``), or None when
    it could not answer.

    None means UNRESOLVED (outage / non-200 / error): the caller must not store or cache it as a
    licence (:func:`page_result` omits the image). Commons answering that it has no such file is a
    genuine answer: ``{"license": "unknown", "file_page_url": ...}``. A lookup never breaks
    enrichment: any error is observed and None is returned. Routed through
    src.utils.wikimedia_client (shared rate-limit policy; provenance-recorded).
    """
    from urllib.parse import unquote

    name = unquote(
        filename
    )  # an image URL's basename is percent-encoded; the title is not
    try:
        from src.utils.wikimedia_client import TRANSIENT, wikimedia_get

        resp = wikimedia_get(
            "wikimedia-commons",
            COMMONS_API,
            params={
                "action": "query",
                "format": "json",
                "titles": f"File:{name}",
                "prop": "imageinfo",
                "iiprop": "extmetadata|url",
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
                    return _info_from_imageinfo(name, ii[0])
            # Commons answered: it has no such file (a genuine answer)
            return {"license": "unknown", "file_page_url": commons_file_url(name)}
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

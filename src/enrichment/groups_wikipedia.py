"""People groups (military units) enrichment via Wikipedia.

Searches Wikipedia for military unit articles, extracts images + metadata.
"""

import logging
import threading
from pathlib import Path
from typing import Any, Optional, Tuple

from src.grok_client import BatchModeCollecting
from src.utils.clock import utc_today_iso
from src.utils.observe import observe

logger = logging.getLogger(__name__)

# a search_cache namespace of its own: the shared "grokipedia_url" one holds first hits chosen
# without the group's names (SHAEF -> a fish)
GROKIPEDIA_NAMESPACE = "grokipedia_group_url"
_groups_wiki_images: dict = {}
# H3: guarded — written during the threaded Wikipedia enrich + read later.
_groups_wiki_images_lock = threading.Lock()


def get_group_wikipedia_image(name: str) -> Optional[dict]:
    """Get cached Wikipedia image for a group."""
    with _groups_wiki_images_lock:
        return _groups_wiki_images.get(name)


def search_group_wikipedia(name: str) -> Optional[dict]:
    """Search Wikipedia for a military unit/group. Returns {extract, url, image, license} or None."""
    from src.enrichment._wikipedia_common import cached_variant_search
    from src.utils.wikimedia_client import GROUPS

    found = cached_variant_search(
        GROUPS,
        name,
        lambda title: _lookup_group(title),  # late-bound (tests patch _lookup_group)
        [name, f"{name} (World War II)"],
        _groups_wiki_images,
        _groups_wiki_images_lock,
    )
    # a cached answer from before the WWII rule is held to it too
    if isinstance(found, dict) and not _in_wwii(found.get("extract")):
        return None
    return found


def _in_wwii(extract: Optional[str]) -> bool:
    """The unit's article places it in WWII (names the war or 1939-1945) - the deterministic
    text rule equipment uses (equipment_identity.mentions_wwii); no Grok request."""
    from src.extraction.equipment_identity import mentions_wwii

    return mentions_wwii(extract)


def _lookup_group(title: str):  # -> dict | None | search_cache.TRANSIENT sentinel
    """Direct Wikipedia lookup for a military unit page (shared HTTP lookup, group rules)."""
    from src.enrichment._wikipedia_common import lookup_wikipedia_page

    return lookup_wikipedia_page(
        title, subject="group", accept_page=_extract_group_page
    )


# Keywords that mark a Wikipedia extract as a military UNIT/organization.
_GROUP_KEYWORDS = (
    "division",
    "regiment",
    "brigade",
    "corps",
    "army",
    "battalion",
    "infantry",
    "armored",
    "armoured",
    "airborne",
    "panzer",
    "military",
    "forces",
    "command",
    "group",
)


def _extract_group_page(page_data: dict, title: str) -> Optional[dict]:
    """Build the group result dict from one Wikipedia page, or None if it has no usable extract or
    isn't about a military unit. Extracted from _lookup_group to keep it below the C gate.
    """
    extract = page_data.get("extract", "")
    if not extract:
        return None
    lower = extract.lower()
    if not any(kw in lower for kw in _GROUP_KEYWORDS):
        return None  # not a military unit/organization
    if not _in_wwii(extract):
        observe(
            "groups_wikipedia",
            "not_wwii",
            status="ok",
            title=title[:80],
            note="page does not place the unit in WWII; the next title variant is tried",
        )
        return None  # a same-named modern / other-war unit (the next title variant is tried)

    from src.enrichment._wikipedia_common import page_result

    return page_result(page_data, title, _fetch_license)  # late-bound (tests patch it)


def _fetch_license(filename: str) -> Optional[str]:
    """Fetch license from Wikimedia Commons."""
    from src.enrichment._wikipedia_common import fetch_commons_license

    return fetch_commons_license(filename)


def _vetted_result(
    rec: dict,
    name: str,
    result: dict,
    grok_client: Any = None,
    years: Any = None,
    vetted: Optional[dict] = None,
) -> Tuple[dict, Any]:
    """``(result, verdict)``: the article's lead image checked ONCE (Q14, src/enrichment/
    portrait_check) against this unit and the years of its event mentions. A NO returns a copy of
    ``result`` without the image (thrown away: not stored); YES / UNKNOWN keep it. An image the
    record already lists is not asked about again. ``vetted`` is ``{image url: Verdict}`` from
    ``prevet_group_image`` (the check done before any file lock); an image in it is not fetched or
    asked about here. Without it, this fetches and asks (so never call it under a file lock).
    May raise ``BatchModeCollecting`` (queued).
    """
    image = result.get("image")
    if not image or image in _listed_images(rec):
        return result, None
    from src.enrichment import portrait_check as pc

    verdict = (vetted or {}).get(image) or pc.vet_url(
        image, name, pc.UNIT, rec, grok_client, years
    )
    if verdict.verdict == pc.NO:
        return {k: v for k, v in result.items() if k != "image"}, verdict
    return result, verdict


def _listed_images(rec: dict) -> set:
    return {i.get("url") for i in rec.get("images") or [] if isinstance(i, dict)}


def prevet_group_image(
    group: dict,
    grok_client: Any = None,
    years: Any = None,
    result: Optional[dict] = None,
) -> dict:
    """The lead-image check for ``group``'s article, done BEFORE the record's file lock is taken
    (the download and the Grok vision call must not run under it): ``{image url: Verdict}``, empty
    when there is nothing to check. ``result`` is the article (``search_group_wikipedia`` when not
    given: it is search-cached). Raises ``BatchModeCollecting`` when the check was queued.
    """
    name = str(group.get("group_name") or "")
    if group.get("wikipedia_checked_at") or len(name) < 3:
        return {}
    if result is None:
        result = search_group_wikipedia(name)
    if not isinstance(result, dict) or not result.get("image"):
        return {}  # no article, or a transient-lookup sentinel, or no image
    from src.enrichment import group_page_match as gpm

    if not gpm.check_page(
        group,
        result.get("wikipedia_url") or "",
        result.get("extract"),
        result.get("redirected_from"),
    )[0]:
        return {}  # not this group's page: its image is not checked (no vision request)
    _, verdict = _vetted_result(group, name, result, grok_client, years)
    return {} if verdict is None else {result["image"]: verdict}


def _keep_redirects(rec: dict, result: dict) -> None:
    """Keep the titles Wikipedia redirected to the page (``group_page_match`` accepts a page its
    redirect gave, and a later re-check of the stored record must see the same)."""
    sources = result.get("redirected_from")
    if sources:
        rec["wikipedia_redirected_from"] = [str(r)[:160] for r in sources][:5]
    else:
        rec.pop("wikipedia_redirected_from", None)


def _add_vetted_image(rec: dict, result: dict, verdict: Any) -> None:
    """Add the article's image (once) and carry the check's verdict on its record."""
    from src.enrichment import portrait_check as pc
    from src.enrichment._wikipedia_common import add_wikipedia_image

    add_wikipedia_image(rec, result)
    if verdict is None:
        return
    for entry in rec.get("images") or []:
        if isinstance(entry, dict) and entry.get("url") == result.get("image"):
            entry.update(pc.image_fields(verdict))
            return


def enrich_group_from_wikipedia(
    group: dict,
    grok_client: Any = None,
    years: Any = None,
    vetted: Optional[dict] = None,
) -> bool:
    """Phase-2 in-place Wikipedia enrichment for a single group record.

    Reuses search_group_wikipedia (the single source of the Wikipedia HTTP code — we do
    NOT duplicate it) to set wikipedia_url + wikipedia_extract + images on the group
    record. wikipedia_checked_at is stamped even on a MISS so we never re-fetch, and the
    whole step is GATED on wikipedia_checked_at (idempotent across runs). Performs NO
    file I/O — the caller (extractor) owns the native save path. The lead image is checked by
    Grok vision (``grok_client``; none: kept, flagged pending); a caller that holds a file lock
    passes ``vetted`` (``prevet_group_image``, run before the lock) so nothing slow runs under it.

    Returns True if a Wikipedia hit was applied, else False.
    """

    # Gate: already checked (hit or miss) -> never re-fetch.
    if group.get("wikipedia_checked_at"):
        return False

    group["wikipedia_checked_at"] = utc_today_iso()

    name = group.get("group_name", "")
    if not name or len(name) < 3:
        return False

    # Grokipedia (independent of the Wikipedia outcome; runs within the same gate).
    changed = _apply_group_grokipedia(group, name)

    result = search_group_wikipedia(name)
    from src.utils.wikimedia_client import GROUPS, lookup_was_transient

    if lookup_was_transient(GROUPS, name, result):
        group.pop(
            "wikipedia_checked_at", None
        )  # unknown, not a miss: look again next run
        return changed
    if not result or not _wikipedia_result_ok(group, result):
        logger.debug("No Wikipedia page for group %s", name)
        return changed

    try:
        result, verdict = _vetted_result(
            group, name, result, grok_client, years, vetted
        )
    except BatchModeCollecting:
        group.pop(
            "wikipedia_checked_at", None
        )  # the image check is queued: look again next run
        return changed
    group["wikipedia_url"] = result["wikipedia_url"]
    group["wikipedia_extract"] = result["extract"][:500]
    _keep_redirects(group, result)
    _add_vetted_image(group, result, verdict)
    logger.debug("Wikipedia enriched group %s → %s", name, result["wikipedia_url"])
    return True


def _apply_group_grokipedia(group: dict, name: str) -> bool:
    """Set the unit's grokipedia_url; True when set. The page is the first search result whose
    slug is one of the group's names (``group_page_match.slug_picker``: an acronym needs its
    expansion), and a page from the cache is checked the same way; one that fails is recorded in
    ``rejected_pages``. A transient failure clears the one checked_at marker that gates both
    lookups (a rate limit / outage must not lose the unit's link for good; the Wikipedia answer is
    search-cached, so looking again costs no request).
    """
    try:
        from src.enrichment import group_page_match as gpm
        from src.enrichment.grokipedia import resolve_grokipedia_url_status

        if all(gpm.is_acronym(n) for n in gpm.group_names(group)):
            return False  # an acronym alone matches no page; not searched, not negative-cached
        grok_url, grok_transient = resolve_grokipedia_url_status(
            name, namespace=GROKIPEDIA_NAMESPACE, pick=gpm.slug_picker(group)
        )
        if grok_transient:
            group.pop("wikipedia_checked_at", None)
        if grok_url:
            ok, reason = gpm.check_page(group, grok_url)
            if not ok:
                if reason != "already_rejected":
                    gpm.reject_page(group, grok_url, "grokipedia", reason)
                return False
            group["grokipedia_url"] = grok_url
            return True
    except Exception as e:  # noqa: BLE001 - best-effort, never block
        logger.debug("Grokipedia lookup failed for group %s: %s", name, e)
    return False


def _wikipedia_result_ok(group: dict, result: Any) -> bool:
    """The Wikipedia hit is this group's page (``group_page_match``: the title is one of the
    group's names, a generic topic page is not). A page that is not is recorded in the group's
    ``rejected_pages`` and read as no page."""
    from src.enrichment import group_page_match as gpm

    if not isinstance(result, dict) or not result.get("wikipedia_url"):
        return False
    ok, reason = gpm.check_page(
        group,
        result["wikipedia_url"],
        str(result.get("extract") or ""),
        result.get("redirected_from"),
    )
    if not ok and reason != "already_rejected":
        gpm.reject_page(group, result["wikipedia_url"], "wikipedia", reason)
    return ok


def _apply_group_wikipedia(rec, result, vetted: Optional[dict] = None):
    """Stamp wikipedia_checked_at always; fold in result fields when present (the lead image only
    when the portrait check keeps it). Runs under the record's file lock: the image check was done
    before it (``vetted``, from ``prevet_group_image``)."""

    verdict = None
    if result and not _wikipedia_result_ok(rec, result):
        result = (
            None  # a page that is not this group's: recorded as rejected, never applied
        )
    if result:
        try:
            result, verdict = _vetted_result(
                rec, str(rec.get("group_name") or ""), result, vetted=vetted
            )
        except BatchModeCollecting:
            return rec  # the image check is queued: nothing stamped, looked at again next run
    rec["wikipedia_checked_at"] = utc_today_iso()
    if result:
        rec["wikipedia_url"] = result["wikipedia_url"]
        rec["wikipedia_extract"] = result["extract"][:500]
        _keep_redirects(rec, result)
        _add_vetted_image(rec, result, verdict)
        rec["enrichment_status"] = "enriched"
    return rec


def _merge_rejected(have: Any, new: Any) -> list:
    """The rejected pages of the record (as it is NOW, under its lock) plus the new ones: by URL,
    a new entry replaces an old one of the same URL, no other entry is lost."""
    by_url: dict = {}
    for r in list(have or []) + list(new or []):
        if isinstance(r, dict) and r.get("url"):
            by_url[r["url"]] = r
    return list(by_url.values())


def _grokipedia_for_file(f: Path) -> bool:
    """Look up the Grokipedia page of a stored group that has none and has not been checked (a
    group whose wrong pages were cleared is looked at again here), with the group's own names
    (``group_page_match``). Returns True when the record was changed. The lookup runs before the
    record's lock; the write is the schema guard's (``update_enriched``)."""
    from src.enrichment.enrich_write import update_enriched
    from src.utils.entity_records import load_record

    data = load_record(f, "groups_wikipedia")
    if not isinstance(data, dict) or data.get("grokipedia_url"):
        return False
    if data.get("wikipedia_checked_at") or len(str(data.get("group_name") or "")) < 3:
        return False
    probe = dict(data)
    found = _apply_group_grokipedia(probe, str(data["group_name"]))
    keys = ("grokipedia_url", "related_page", "related_pages")
    if (
        not found
        and probe.get("rejected_pages") == data.get("rejected_pages")
        and probe.get("related_page") == data.get("related_page")
        and probe.get("related_pages") == data.get("related_pages")
    ):
        return False

    def _set(rec: dict) -> dict:
        for k in keys:
            if probe.get(k) is not None:
                rec[k] = probe[k]
        merged = _merge_rejected(rec.get("rejected_pages"), probe.get("rejected_pages"))
        if merged:
            rec["rejected_pages"] = merged
        return rec

    return bool(update_enriched(f, "people_groups", _set))


def _enrich_one_group_file(f: Path, grok_client: Any = None) -> tuple[bool, bool]:
    """Process one group file. Returns (did_lookup, enriched): see ``enrich_file``. The lead image
    is checked before the file lock is taken (``grok_client`` None: kept, flagged pending).
    """
    from src.enrichment._wikipedia_common import enrich_file
    from src.utils.wikimedia_client import GROUPS

    _grokipedia_for_file(f)
    return enrich_file(
        f,
        scope="groups_wikipedia",
        name_field="group_name",
        entity="people_groups",
        namespace=GROUPS,
        search=search_group_wikipedia,  # resolved at call time (tests patch it)
        apply=_apply_group_wikipedia,
        label="group",
        prepare=lambda data, result: prevet_group_image(
            data, grok_client, result=result
        ),
    )


def enrich_all_groups_wikipedia(
    groups_dir: Path, max_items: Optional[int] = None, grok_client: Any = None
) -> int:
    """Enrich people_groups entities with Wikipedia data. Returns count enriched. Pass the
    pipeline's ``grok_client`` for the lead-image check (none: images kept, flagged pending).
    """
    from src.enrichment._wikipedia_common import enrich_files

    return enrich_files(
        groups_dir,
        lambda f: _enrich_one_group_file(f, grok_client),
        label="Groups",
        max_items=max_items,
    )

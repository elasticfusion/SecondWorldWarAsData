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


def _fetch_license(filename: str) -> Optional[dict]:
    """Fetch the licence and credit of a Wikimedia Commons file (``fetch_commons_info``)."""
    from src.enrichment._wikipedia_common import fetch_commons_info

    return fetch_commons_info(filename)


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
    from src.enrichment._wikipedia_common import listed_image_urls

    return listed_image_urls(rec)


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
    from src.enrichment._wikipedia_common import already_checked

    name = str(group.get("group_name") or "")
    if already_checked(group) or len(name) < 3:
        return (
            {}
        )  # incl. a refresh pass (stale revision): its image was vetted when it was added
    if result is None:
        result = search_group_wikipedia(name)
    if not isinstance(result, dict) or not result.get("image"):
        return {}  # no article, or a transient-lookup sentinel, or no image
    _, verdict = _vetted_result(group, name, result, grok_client, years)
    return {} if verdict is None else {result["image"]: verdict}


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
    if not result:
        logger.debug("No Wikipedia extract for group %s", name)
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
    from src.enrichment._wikipedia_common import apply_revision

    group["wikipedia_url"] = result["wikipedia_url"]
    group["wikipedia_extract"] = result["extract"][:500]
    _add_vetted_image(group, result, verdict)
    apply_revision(group, result)
    logger.debug("Wikipedia enriched group %s → %s", name, result["wikipedia_url"])
    return True


def _apply_group_grokipedia(group: dict, name: str) -> bool:
    """Set the unit's grokipedia_url; True when set. A transient failure clears the one
    checked_at marker that gates both lookups (a rate limit / outage must not lose the unit's
    link for good; the Wikipedia answer is search-cached, so looking again costs no request).
    """
    try:
        from src.enrichment.grokipedia import resolve_grokipedia_url_status

        grok_url, grok_transient = resolve_grokipedia_url_status(name)
        if grok_transient:
            group.pop("wikipedia_checked_at", None)
        if grok_url:
            group["grokipedia_url"] = grok_url
            return True
    except Exception as e:  # noqa: BLE001 - best-effort, never block
        logger.debug("Grokipedia lookup failed for group %s: %s", name, e)
    return False


def _apply_group_wikipedia(rec, result, vetted: Optional[dict] = None):
    """Stamp wikipedia_checked_at always; fold in result fields when present (the lead image only
    when the portrait check keeps it). Runs under the record's file lock: the image check was done
    before it (``vetted``, from ``prevet_group_image``)."""

    from src.enrichment._wikipedia_common import apply_revision

    verdict = None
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
        _add_vetted_image(rec, result, verdict)
        rec["enrichment_status"] = "enriched"
    apply_revision(
        rec, result
    )  # the revision the extract is of (a stale record: refreshed)
    return rec


def _enrich_one_group_file(f: Path, grok_client: Any = None) -> tuple[bool, bool]:
    """Process one group file. Returns (did_lookup, enriched): see ``enrich_file``. The lead image
    is checked before the file lock is taken (``grok_client`` None: kept, flagged pending).
    """
    from src.enrichment._wikipedia_common import enrich_file
    from src.utils.wikimedia_client import GROUPS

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
        lookup=lambda title: _lookup_group(
            title
        ),  # a refresh re-reads the STORED article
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

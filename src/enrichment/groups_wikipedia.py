"""People groups (military units) enrichment via Wikipedia.

Searches Wikipedia for military unit articles, extracts images + metadata.
"""

import logging
import threading
from pathlib import Path
from typing import Optional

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


def _fetch_license(filename: str) -> Optional[str]:
    """Fetch license from Wikimedia Commons."""
    from src.enrichment._wikipedia_common import fetch_commons_license

    return fetch_commons_license(filename)


def enrich_group_from_wikipedia(group: dict) -> bool:
    """Phase-2 in-place Wikipedia enrichment for a single group record.

    Reuses search_group_wikipedia (the single source of the Wikipedia HTTP code — we do
    NOT duplicate it) to set wikipedia_url + wikipedia_extract + images on the group
    record. wikipedia_checked_at is stamped even on a MISS so we never re-fetch, and the
    whole step is GATED on wikipedia_checked_at (idempotent across runs). Performs NO
    file I/O — the caller (extractor) owns the native save path.

    Returns True if a Wikipedia hit was applied, else False.
    """

    from src.enrichment._wikipedia_common import add_wikipedia_image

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

    group["wikipedia_url"] = result["wikipedia_url"]
    group["wikipedia_extract"] = result["extract"][:500]
    add_wikipedia_image(group, result)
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


def _apply_group_wikipedia(rec, result):
    """Stamp wikipedia_checked_at always; fold in result fields when present."""

    from src.enrichment._wikipedia_common import add_wikipedia_image

    rec["wikipedia_checked_at"] = utc_today_iso()
    if result:
        rec["wikipedia_url"] = result["wikipedia_url"]
        rec["wikipedia_extract"] = result["extract"][:500]
        add_wikipedia_image(rec, result)
        rec["enrichment_status"] = "enriched"
    return rec


def _enrich_one_group_file(f: Path) -> tuple[bool, bool]:
    """Process one group file. Returns (did_lookup, enriched): see ``enrich_file``."""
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
    )


def enrich_all_groups_wikipedia(
    groups_dir: Path, max_items: Optional[int] = None
) -> int:
    """Enrich people_groups entities with Wikipedia data. Returns count enriched."""
    from src.enrichment._wikipedia_common import enrich_files

    return enrich_files(
        groups_dir, _enrich_one_group_file, label="Groups", max_items=max_items
    )

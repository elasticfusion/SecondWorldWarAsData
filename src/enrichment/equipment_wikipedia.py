"""Equipment enrichment via Wikipedia.

Searches Wikipedia for equipment articles, extracts images + metadata.
Runs before OpenSERP so we can skip OpenSERP image search for items
that already have a Wikipedia photo.
"""

import logging
import threading
from pathlib import Path
from typing import Optional

from src.utils.clock import utc_today_iso

logger = logging.getLogger(__name__)

# Store Wikipedia images for equipment (checked by OpenSERP to skip duplicates)
_equipment_wiki_images: dict = {}
# H3: guarded — written during the threaded Wikipedia enrich + read later.
_equipment_wiki_images_lock = threading.Lock()


def get_equipment_wikipedia_image(name: str) -> Optional[dict]:
    """Get cached Wikipedia image for equipment (found during enrich)."""
    with _equipment_wiki_images_lock:
        return _equipment_wiki_images.get(name)


def search_equipment_wikipedia(name: str) -> Optional[dict]:
    """Search Wikipedia for an equipment article. Returns {extract, url, image, license} or None.
    Direct title first, then common type suffixes."""
    from src.enrichment._wikipedia_common import cached_variant_search
    from src.utils.wikimedia_client import EQUIPMENT

    suffixes = [" tank", " aircraft", " gun", " rifle", " vehicle", " ship"]
    return cached_variant_search(
        EQUIPMENT,
        name,
        lambda title: _lookup_equipment(
            title
        ),  # late-bound (tests patch _lookup_equipment)
        [name] + [name + s for s in suffixes],
        _equipment_wiki_images,
        _equipment_wiki_images_lock,
    )


def _lookup_equipment(title: str):  # -> dict | None | search_cache.TRANSIENT sentinel
    """Direct Wikipedia lookup for equipment page (shared HTTP lookup, equipment rules)."""
    from src.enrichment._wikipedia_common import lookup_wikipedia_page

    return lookup_wikipedia_page(
        title, subject="equipment", accept_page=_extract_equipment_page
    )


# Keywords that mark a Wikipedia extract as military EQUIPMENT (not a person/place).
_EQUIPMENT_KEYWORDS = (
    "tank",
    "gun",
    "aircraft",
    "rifle",
    "weapon",
    "vehicle",
    "armored",
    "armoured",
    "artillery",
    "bomber",
    "fighter",
    "caliber",
    "calibre",
    "cannon",
    "machine gun",
    "mortar",
    "self-propelled",
    "howitzer",
    "anti-aircraft",
    "ship",
)


def _extract_equipment_page(page_data: dict, title: str) -> Optional[dict]:
    """Build the equipment result dict from one Wikipedia page, or None if it has no usable extract
    or isn't about equipment. Extracted from _lookup_equipment to keep it below the C gate.
    """
    extract = page_data.get("extract", "")
    if not extract:
        return None
    lower = extract.lower()
    if not any(kw in lower for kw in _EQUIPMENT_KEYWORDS):
        return None  # not military equipment (a person/place article)

    from src.enrichment._wikipedia_common import page_result

    return page_result(page_data, title, _fetch_license)  # late-bound (tests patch it)


def _fetch_license(filename: str) -> Optional[dict]:
    """Fetch the licence and credit of a Wikimedia Commons file (``fetch_commons_info``)."""
    from src.enrichment._wikipedia_common import fetch_commons_info

    return fetch_commons_info(filename)


def _apply_equipment_wikipedia(rec, result):
    """Stamp last-checked marker always; fold in result fields on a hit (negative-cache on miss)."""
    # Stamp a last-checked marker even on a miss, so we don't re-pull next run.

    from src.enrichment._wikipedia_common import add_wikipedia_image, apply_revision

    rec["wikipedia_checked_at"] = utc_today_iso()
    if result:
        # The equipment schema has no top-level wikipedia_url (additionalProperties false would
        # refuse the write): the article URL lives in external_data.
        external = rec.get("external_data")
        if not isinstance(external, dict):
            external = rec["external_data"] = {}
        external["wikipedia_url"] = result["wikipedia_url"]
        rec["wikipedia_extract"] = result["extract"][:500]
        add_wikipedia_image(rec, result)  # once: a re-run adds no second copy
        rec["enrichment_status"] = "enriched"
    apply_revision(
        rec, result
    )  # the revision the extract is of (a stale record: refreshed)
    return rec


def _enrich_one_equipment_file(f: Path) -> tuple[bool, bool]:
    """Process one equipment file. Returns (did_lookup, enriched): see ``enrich_file``."""
    from src.enrichment._wikipedia_common import enrich_file
    from src.utils.wikimedia_client import EQUIPMENT

    return enrich_file(
        f,
        scope="equipment_wikipedia",
        name_field="common_name",
        entity="equipment",
        namespace=EQUIPMENT,
        search=search_equipment_wikipedia,  # resolved at call time (tests patch it)
        apply=_apply_equipment_wikipedia,
        label="equipment",
        lookup=lambda title: _lookup_equipment(
            title
        ),  # a refresh re-reads the STORED article
    )


def enrich_all_equipment_wikipedia(
    equipment_dir: Path, max_items: Optional[int] = None
) -> int:
    """Enrich equipment entities with Wikipedia data. Returns count enriched."""
    from src.enrichment._wikipedia_common import enrich_files

    return enrich_files(
        equipment_dir,
        _enrich_one_equipment_file,
        label="Equipment",
        max_items=max_items,
    )

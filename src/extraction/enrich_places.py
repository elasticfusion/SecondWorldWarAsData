"""Enrich places with hierarchy and historical names via Grok + Wikipedia fallback."""

import copy
import json
import logging
import threading
from pathlib import Path
from typing import Any, Dict, Optional

import requests

from src.enrichment.enrichment_gate import should_re_search
from src.grok_client import BatchModeCollecting, GrokClient
from src.utils.record_delta import persist_delta
from src.utils.clock import utc_today_iso
from src.utils.http_pool import BROWSER_HEADERS
from src.utils.observe import (
    observe,
    observe_anomaly,
    observe_info,
    observe_warn_counted,
)

logger = logging.getLogger(__name__)


def _add_place_sameas(place: dict, extra: Optional[list] = None) -> None:
    """Tier-1/T2-A (deterministic, no new fetch): fold the already-resolved external URLs
    (wikipedia_url / grokipedia_url) + any ``extra`` urls (e.g. the Wikidata QID url) into
    schema.org ``sameAs[]`` — the identity cross-walk.
    Deduped, order-preserving, idempotent. Fail-safe (mutates ``place`` in place)."""
    try:
        existing = place.get("sameAs")
        same: list = list(existing) if isinstance(existing, list) else []
        candidates = [place.get("wikipedia_url"), place.get("grokipedia_url")]
        candidates += list(extra or [])
        for u in candidates:
            if isinstance(u, str) and u.strip() and u not in same:
                same.append(u.strip())
        if same:
            place["sameAs"] = same
    except (
        Exception
    ) as e:  # noqa: BLE001 - provenance enrichment must never crash the pass
        logger.debug("sameAs derivation skipped: %s", e)


SKIP_FILES = frozenset(
    ["index.json", "duplicate_report.json", ".processed_events.json"]
)

# Grokipedia is not a Wikimedia site: it is fetched with the shared browser profile (see
# src.utils.http_pool.BROWSER_HEADERS); Wikipedia calls use src.utils.wikimedia_client.USER_AGENT.
_GROKIPEDIA_HEADERS = {"User-Agent": BROWSER_HEADERS["User-Agent"]}

_WIKI_API = "https://en.wikipedia.org/w/api.php"

PROMPT = """Look up this WWII-era geographic location: {name}

Return JSON with:
- continent: Which continent (Europe, Asia, Africa, North America, South America, Oceania)
- country: Country name (use WWII-era country if different from modern, e.g. "Germany" not "West Germany")
- region: Administrative region/state/province (e.g. "Normandy", "Bavaria"). null if unknown
- historical_names: Array of {{"name": "...", "language": "English|German|French|Russian|Italian|Japanese|Polish|Other", "date_range": "1939-1945"}} for names used during WWII that differ from the current name. Empty array if name unchanged.

CRITICAL: Only include facts you are confident about. Use null for unknown fields.
Return ONLY valid JSON, no markdown."""

# --- Recognised countries (WWII-era names included) -> continent. A place's hierarchy.country must
# be one of these; a region/province read from a Wikipedia category ("Normandy") is never a country,
# and the continent is derived from the country, never from keywords in page text. ---
_COUNTRIES_BY_CONTINENT: Dict[str, str] = {
    "Europe": (
        "Albania, Austria, Belgium, Bulgaria, Czechoslovakia, Czech Republic, Slovakia, Denmark, "
        "Estonia, Finland, France, Germany, Greece, Hungary, Iceland, Ireland, Italy, Latvia, "
        "Lithuania, Luxembourg, Malta, Monaco, Netherlands, Norway, Poland, Portugal, Romania, "
        "San Marino, Soviet Union, Russia, Ukraine, Belarus, Spain, Sweden, Switzerland, "
        "United Kingdom, Yugoslavia, Serbia, Croatia, Slovenia, Bosnia and Herzegovina, "
        "Montenegro, North Macedonia, Liechtenstein, Andorra, Vatican City, Cyprus, Moldova, "
        "Prussia"
    ),
    "Asia": (
        "China, Japan, India, Burma, Thailand, Vietnam, Laos, Cambodia, Malaysia, Singapore, "
        "Indonesia, Philippines, Korea, North Korea, South Korea, Mongolia, Iran, Iraq, Israel, "
        "Syria, Lebanon, Jordan, Saudi Arabia, Turkey, Afghanistan, Pakistan, Bangladesh, "
        "Sri Lanka, Nepal, Bhutan, Taiwan, Brunei, Yemen, Kuwait, Oman, Qatar, Bahrain, "
        "United Arab Emirates, Georgia, Armenia, Azerbaijan, Kazakhstan, Uzbekistan, "
        "Turkmenistan, Kyrgyzstan, Tajikistan, East Timor, Palestine, Hong Kong, Macau, "
        # WWII-era names: stored as the source gives them (the schema has no modern-country field)
        "Dutch East Indies, Netherlands East Indies, French Indochina, Siam, Ceylon, Persia, "
        "Malaya, Manchukuo, Manchuria, British India, Transjordan"
    ),
    "Africa": (
        "Egypt, Libya, Tunisia, Algeria, Morocco, Sudan, Ethiopia, Eritrea, Somalia, Kenya, "
        "Tanzania, Uganda, South Africa, Namibia, Mozambique, Madagascar, Angola, Nigeria, "
        "Ghana, Senegal, Mali, Niger, Chad, Cameroon, Liberia, Sierra Leone, Gambia, Zambia, "
        "Zimbabwe, Botswana, Congo, Democratic Republic of the Congo, Ivory Coast, Guinea, "
        "Mauritania, Djibouti, Rwanda, Burundi, Malawi, Gabon, Togo, Benin, "
        "Anglo-Egyptian Sudan, French West Africa, Belgian Congo, Rhodesia, Southern Rhodesia, "
        "Northern Rhodesia"
    ),
    "North America": (
        "United States, Canada, Mexico, Cuba, Guatemala, Honduras, Nicaragua, Costa Rica, "
        "Panama, El Salvador, Belize, Haiti, Dominican Republic, Jamaica, Bahamas, "
        "Trinidad and Tobago, Barbados, Greenland, Newfoundland"
    ),
    "South America": (
        "Brazil, Argentina, Chile, Peru, Colombia, Venezuela, Ecuador, Bolivia, Paraguay, "
        "Uruguay, Guyana, Suriname"
    ),
    "Oceania": (
        "Australia, New Zealand, Papua New Guinea, Fiji, Solomon Islands, Vanuatu, Samoa, Tonga, "
        "Kiribati, Nauru, Palau, Micronesia, Marshall Islands, Tuvalu, New Caledonia, Guam"
    ),
}

COUNTRY_CONTINENT: Dict[str, str] = {
    name.strip(): continent
    for continent, names in _COUNTRIES_BY_CONTINENT.items()
    for name in names.split(",")
}
CONTINENTS = frozenset(_COUNTRIES_BY_CONTINENT)

# alias (lower case) -> canonical name
_COUNTRY_ALIASES: Dict[str, str] = {
    "usa": "United States",
    "us": "United States",
    "u.s.": "United States",
    "united states of america": "United States",
    "uk": "United Kingdom",
    "great britain": "United Kingdom",
    "britain": "United Kingdom",
    "england": "United Kingdom",
    "scotland": "United Kingdom",
    "wales": "United Kingdom",
    "northern ireland": "United Kingdom",
    "ussr": "Soviet Union",
    "russian federation": "Russia",
    "the netherlands": "Netherlands",
    "holland": "Netherlands",
    "deutschland": "Germany",
    "nazi germany": "Germany",
    "german reich": "Germany",
    "west germany": "Germany",
    "east germany": "Germany",
    "myanmar": "Burma",
    "republic of china": "China",
    "people's republic of china": "China",
    "czechia": "Czech Republic",
    "türkiye": "Turkey",
    "turkiye": "Turkey",
    "the philippines": "Philippines",
    "the bahamas": "Bahamas",
    "the gambia": "Gambia",
    "dr congo": "Democratic Republic of the Congo",
    "cote d'ivoire": "Ivory Coast",
    "côte d'ivoire": "Ivory Coast",
    # variants of the WWII-era names (the historical name itself is a table entry)
    "the dutch east indies": "Dutch East Indies",
    "east indies": "Dutch East Indies",
    "indochina": "French Indochina",
    "french indo-china": "French Indochina",
    "british raj": "British India",
    "anglo egyptian sudan": "Anglo-Egyptian Sudan",
    "anglo-egyptian sudan": "Anglo-Egyptian Sudan",
    "kingdom of prussia": "Prussia",
}
_COUNTRY_LOWER: Dict[str, str] = {n.lower(): n for n in COUNTRY_CONTINENT}


def canonical_country(text: object) -> Optional[str]:
    """The canonical country for ``text`` (exact name or alias, case-insensitive), else None.
    No substring matching: "Normandy" or "Geography of France" is not a country."""
    if not isinstance(text, str):
        return None
    key = " ".join(text.split()).lower()
    return _COUNTRY_LOWER.get(key) or _COUNTRY_ALIASES.get(key)


def continent_of(country: object) -> Optional[str]:
    """The continent of a recognised country, else None."""
    name = canonical_country(country)
    return COUNTRY_CONTINENT.get(name) if name else None


def _build_wiki_place_result(name: str, page_data: dict) -> dict:
    """Build the Wikipedia place result dict from one page: resolve URL, image + license, and
    the {country, continent, region} hierarchy (parsed from the SAME fetch's categories).
    Records the resolved URL in the url_registry so a duplicate is skipped for 90 days.
    """
    page_title = page_data.get("title", name)
    img_url = page_data.get("original", {}).get("source", "")
    license_info = None
    if img_url:
        filename = img_url.rsplit("/", 1)[-1]
        license_info = _fetch_image_license(filename)
    resolved_url = f"https://en.wikipedia.org/wiki/{page_title.replace(' ', '_')}"
    # T2-A: the Wikidata QID comes back in pageprops (piggybacked on this same fetch — no new
    # request). Turn it into a canonical wikidata URL for the sameAs cross-walk. Confident-only.
    qid = (page_data.get("pageprops") or {}).get("wikibase_item")
    wikidata_url = (
        f"https://www.wikidata.org/wiki/{qid}"
        if isinstance(qid, str) and qid.strip()
        else None
    )
    # Record the fetch (resolved URL) so a duplicate is skipped for 90 days.
    try:
        from src.utils import url_registry as _reg

        _reg.finalize_searched(
            resolved_url, relevant=True, context="wikipedia", source="wikipedia"
        )
    except Exception:  # noqa: BLE001
        pass
    return {
        "wikipedia_url": resolved_url,
        "wikidata_url": wikidata_url,
        "image": img_url,
        "license": license_info or "unknown",
        # Structured hierarchy parsed from the SAME fetch (categories) — this is
        # what Phase 3 used to make a second Wikipedia call for.
        "hierarchy": _parse_wiki_page(page_data),
    }


def _fetch_place_wikipedia_full(name: str) -> Optional[dict]:
    """Fetch Wikipedia URL + image + structured hierarchy for a place in ONE request.

    Requests categories alongside the extract/image so the Phase-2 place Wikipedia fetch
    also yields the {country, continent, region} hierarchy — Phase 3 no longer makes a
    second Wikipedia call for that."""
    # URL-keyed dedup (NOT entity-keyed): if the canonical article URL for this name was
    # already fetched within the 90-day window (any entity / either phase), skip.
    _canon = f"https://en.wikipedia.org/wiki/{name.replace(' ', '_')}"
    try:
        from src.utils import url_registry

        if not url_registry.should_fetch_content(_canon):
            return None
    except Exception:  # noqa: BLE001
        pass
    from src.utils.wikimedia_client import (
        PLACES,
        TRANSIENT,
        mark_transient,
        wikimedia_json_or_transient,
    )

    try:
        data = wikimedia_json_or_transient(
            "wikipedia",
            _WIKI_API,
            {
                "action": "query",
                "titles": name,
                "prop": "extracts|pageimages|categories|pageprops",
                "ppprop": "wikibase_item",
                "exintro": "True",
                "explaintext": "True",
                "redirects": "1",
                "piprop": "original",
                "cllimit": 20,
            },
            name,
            summary=f"place={name[:40]!r}",
        )
        if data is TRANSIENT:
            mark_transient(PLACES, name, "place_lookup")
            return None
        if data is None:
            return None
        pages = data.get("query", {}).get("pages", {})
        for page_id, page_data in pages.items():
            if page_id == "-1" or page_data.get("missing") is not None:
                continue
            return _build_wiki_place_result(name, page_data)
    except (
        Exception
    ) as e:  # noqa: BLE001 - observed; the place is looked up again next run
        mark_transient(PLACES, name, f"error:{type(e).__name__}")
        observe_warn_counted(
            "wikipedia",
            "place_lookup_failed",
            key=(type(e).__name__,),
            place=name[:80],
            error=type(e).__name__,
            note="place Wikipedia lookup raised; the place is left unstamped and retried next run. "
            "If it repeats, check the Wikipedia response format",
        )
    return None


def _fetch_image_license(filename: str) -> Optional[str]:
    """Fetch license from Wikimedia Commons (shared implementation)."""
    from src.enrichment._wikipedia_common import fetch_commons_license

    return fetch_commons_license(filename)


def enrich_place_from_grokipedia(place: dict) -> bool:
    """Phase-2 in-place Grokipedia descriptive lookup for a single place record.

    Reuses _search_grokipedia_place (the single source of the Grokipedia HTTP code — we
    do NOT duplicate it) to set grokipedia_url on the place record. A
    grokipedia_checked_at marker is stamped even on a MISS so we never re-fetch, and the
    step is GATED on grokipedia_checked_at OR an existing grokipedia_url (idempotent
    across runs). Performs NO file I/O — the caller (extractor) owns the native save
    path. Hierarchy/names + geocoding remain a Phase-3 concern.

    Returns True if a Grokipedia URL was applied, else False.
    """

    # Gate: already have a URL, or already checked (hit or miss) -> never re-fetch.
    if place.get("grokipedia_url") or place.get("grokipedia_checked_at"):
        return False

    place["grokipedia_checked_at"] = utc_today_iso()

    name = place.get("current_name") or place.get("name", "")
    if not name:
        return False

    url = _search_grokipedia_place_status(name)
    if url is _TRANSIENT:
        # unknown, not a miss: grokipedia_checked_at means "never re-fetch", so a rate limit or
        # an outage must not leave it set (the place's link would be lost for good)
        place.pop("grokipedia_checked_at", None)
        return False
    if not url:
        logger.debug("No Grokipedia page for place %s", name)
        return False

    place["grokipedia_url"] = url
    _add_place_sameas(place)  # Tier-1: fold into sameAs[]
    logger.debug("Grokipedia enriched place %s → %s", name, url)
    return True


def enrich_place_from_wikipedia(place: dict) -> bool:
    """Phase-2 in-place Wikipedia descriptive lookup (text URL + image) for a place.

    Reuses _fetch_place_wikipedia_full (the single source of the place-Wikipedia HTTP
    code — not duplicated) to set wikipedia_url + an image entry under images. A
    wikipedia_checked_at marker is stamped even on a MISS so we never re-fetch, and the
    step is GATED on wikipedia_url OR wikipedia_checked_at (idempotent across runs). This
    mirrors the equipment/groups Phase-2 Wikipedia pattern. Performs NO file I/O — the
    caller (extractor) owns the native save path. Hierarchy/names (Grok + category
    parsing) and geocoding remain a Phase-3 concern.

    Returns True if a Wikipedia URL was applied, else False.
    """

    # Gate: already have a URL, or already checked (hit or miss) -> never re-fetch.
    if place.get("wikipedia_url") or place.get("wikipedia_checked_at"):
        return False

    place["wikipedia_checked_at"] = utc_today_iso()

    name = place.get("current_name") or place.get("name", "")
    if not name:
        return False

    wiki_data = _fetch_place_wikipedia_full(name)
    from src.utils.wikimedia_client import PLACES, lookup_was_transient

    if lookup_was_transient(PLACES, name, wiki_data):
        # Unknown, not a miss: wikipedia_checked_at means "never re-fetch", so a rate limit must
        # not leave it set (that would lose this place's Wikipedia link permanently).
        place.pop("wikipedia_checked_at", None)
        return False
    if not wiki_data or not wiki_data.get("wikipedia_url"):
        logger.debug("No Wikipedia page for place %s", name)
        return False

    _apply_place_wikipedia(place, wiki_data)
    logger.debug("Wikipedia enriched place %s → %s", name, wiki_data["wikipedia_url"])
    return True


def _apply_place_wikipedia(place: dict, wiki_data: dict) -> None:
    """Fold a Wikipedia hit (URL, Wikidata sameAs, lead image, hierarchy) into ``place``."""
    place["wikipedia_url"] = wiki_data["wikipedia_url"]
    # T2-A: the Wikidata QID url goes into sameAs[] (NOT a new top-level field — places schema is
    # additionalProperties:false and has no wikidata_url slot). sameAs is exactly the cross-walk home.
    _add_place_sameas(place, extra=[wiki_data.get("wikidata_url")])
    if wiki_data.get("image") and not place.get("images"):
        place.setdefault("images", []).insert(
            0,
            {
                "url": wiki_data["image"],
                "license": wiki_data.get("license", "unknown"),
                "source": "wikipedia",
            },
        )
    # Structured hierarchy came from the SAME fetch (categories) — apply it here so Phase 3
    # no longer needs a second Wikipedia call for it.
    hierarchy = wiki_data.get("hierarchy")
    if hierarchy:
        _merge_hierarchy(
            place,
            hierarchy,
            source="wikipedia_category",
            ref=wiki_data["wikipedia_url"],
        )


_TRANSIENT = (
    object()
)  # _search_grokipedia_place_status: a transient failure, not a miss


def _search_grokipedia_place(name: str) -> Optional[str]:
    """Search Grokipedia for a place. Returns page URL or None. A genuine miss is
    negative-cached; a transient failure (429 / 5xx / network) is not - an outage must not
    suppress the place for NEGATIVE_TTL_DAYS."""
    url = _search_grokipedia_place_status(name)
    return None if url is _TRANSIENT else url  # type: ignore[return-value]


def _search_grokipedia_place_status(name: str) -> Any:
    """``_search_grokipedia_place``, but a transient failure returns ``_TRANSIENT``."""
    from src.enrichment.grokipedia import response_text
    from src.utils.fetch_provenance import TEXTUAL, recorded_fetch
    from src.utils.search_cache import cache_result, get_cached

    cached = get_cached("grokipedia_place", name)
    if cached == "NOT_FOUND":
        return None
    # Only a URL this function built is served from cache: the namespace was once shared with
    # situational_geocode, whose page TEXT is still stored under it for some terms. Anything
    # else falls through to a live lookup, which overwrites the entry.
    if cached and cached.startswith("https://grokipedia.com/page/"):
        return cached

    try:
        resp = recorded_fetch(
            "grokipedia",
            "https://grokipedia.com/search",
            kind=TEXTUAL,
            method="GET",
            params={"q": f"{name} World War"},
            headers=_GROKIPEDIA_HEADERS,
            timeout=15,
            result_summary_fn=lambda r: f"status={r.status_code} place={name[:40]!r}",
        )
    except (requests.RequestException, ValueError) as e:
        observe_info("grokipedia", "transient", place=name[:60], err=str(e)[:80])
        return _TRANSIENT
    if resp.status_code != 200:
        observe_info(
            "grokipedia",
            "transient",
            place=name[:60],
            http_status=resp.status_code,
        )
        return _TRANSIENT
    url = _matching_place_page(name, response_text(resp))  # UTF-8: accents must match
    cache_result("grokipedia_place", name, url)
    return url


def _matching_place_page(name: str, search_html: str) -> Optional[str]:
    """The /page/ URL of the first search result whose slug contains (or is contained in) the
    place name, else None. hrefs are percent-encoded ("Sainte-M%C3%A8re-%C3%89glise").
    """
    import re
    from urllib.parse import unquote

    from src.enrichment.grokipedia import grokipedia_page_url

    name_lower = name.lower().replace(" ", "")
    for link in re.findall(r'href="/page/([^"]+)"', search_html):
        slug = unquote(link)
        slug_lower = slug.lower().replace("_", "")
        if name_lower in slug_lower or slug_lower in name_lower:
            url = grokipedia_page_url(slug)
            if url:
                return url
    return None


_COUNTRY_CATEGORY_PREFIXES = (
    "Cities in ",
    "Towns in ",
    "Villages in ",
    "Populated places in ",
    "Geography of ",
)

# Who said it, weakest first. A higher-trust source replaces a lower-trust one; a value with no
# recorded source (older records) ranks below all of them.
# "legacy" / "derived_from_country" are values the deterministic legacy repair kept or derived: weaker
# than any lookup, so a later source replaces them, yet they are not a Wikipedia guess to re-ask.
SOURCE_TRUST = {
    "legacy": 0.5,
    "derived_from_country": 0.5,
    "wikipedia_category": 1,
    "grok": 2,
    "geocoder": 3,
}
_PROVENANCE_KEY = "field_provenance"
_GROK_ASKED_KEY = (
    "grok_asked_at"  # date Grok last gave a clean answer (inside field_provenance)
)


def _parse_wiki_page(page: dict) -> dict:
    """Hierarchy from Wikipedia page categories: the country only when a category names a
    recognised country, and the continent derived from that country (never from keywords).
    """
    cats = [c.get("title", "") for c in page.get("categories", [])]
    country = _extract_country_from_cats(cats)
    if not country:
        return {}
    result = {"country": country}
    continent = COUNTRY_CONTINENT.get(country)
    if continent:
        result["continent"] = continent
    return result


def _extract_country_from_cats(cats: list) -> Optional[str]:
    """The recognised country named by a category such as "Cities in France". A region or
    province ("Geography of Normandy") is not a country and is skipped."""
    for cat in cats:
        title = cat.replace("Category:", "").strip()
        for prefix in _COUNTRY_CATEGORY_PREFIXES:
            if title.startswith(prefix):
                country = canonical_country(title[len(prefix) :].split(",")[0])
                if country:
                    return country
    return None


def _provenance_entry(source: str, ref: Optional[str]) -> dict:
    entry: Dict[str, Any] = {"source": source, "date": utc_today_iso()}
    if isinstance(ref, str) and ref:
        entry["model" if source == "grok" else "source_url"] = ref
    return entry


def _trust_of(prov: dict, field: str) -> float:
    entry = prov.get(field)
    source = entry.get("source") if isinstance(entry, dict) else None
    return SOURCE_TRUST.get(str(source), 0) if source else 0


def _set_hierarchy_field(
    hierarchy: dict, prov: dict, field: str, value: str, source: str, ref: Optional[str]
) -> bool:
    """Set ``field`` with provenance when empty, or when ``source`` outranks the one that wrote the
    current value (the same value from a higher-trust source only upgrades the provenance).
    """
    old = hierarchy.get(field)
    held = _trust_of(prov, field)
    # a value with no recorded source (older record) is never overwritten: it may be curated
    if old and (held == 0 or SOURCE_TRUST[source] <= held):
        return False
    if old == value and prov.get(field, {}).get("source") == source:
        return False
    hierarchy[field] = value
    prov[field] = _provenance_entry(source, ref)
    return True


def _clean_hierarchy_values(enrichment: dict, source: str) -> dict:
    """The enrichment's {continent, country, region}: country recognised, continent derived."""
    out: Dict[str, str] = {}
    raw_country = enrichment.get("country")
    if raw_country:
        country = canonical_country(raw_country)
        if country:
            out["country"] = country
            out["continent"] = COUNTRY_CONTINENT[country]
        else:
            observe_warn_counted(
                "places",
                "hierarchy_country_unrecognised",
                key=(source,),
                note="a source named a place country that is not a recognised country (a region, "
                "or a name missing from COUNTRY_CONTINENT in enrich_places.py); it was not "
                "stored. Add the country to the table if it is a real WWII-era country",
                source=source,
                value=str(raw_country)[:60],
            )
    if "continent" not in out and enrichment.get("continent") in CONTINENTS:
        out["continent"] = enrichment["continent"]
    region = enrichment.get("region")
    if isinstance(region, str) and region.strip():
        out["region"] = region.strip()
    return out


def _merge_hierarchy(data, enrichment, source="grok", ref=None):
    """Merge hierarchy fields from ``enrichment`` into ``data`` with per-field provenance
    (``hierarchy.field_provenance``). A higher-trust source replaces a lower-trust value
    (see SOURCE_TRUST); it is not first-writer-wins. Returns True if changed."""
    hierarchy = data.get("hierarchy") or {}
    if not isinstance(hierarchy, dict):
        return False
    prov = hierarchy.get(_PROVENANCE_KEY)
    prov = prov if isinstance(prov, dict) else {}
    changed = False
    for field, val in _clean_hierarchy_values(enrichment, source).items():
        changed |= _set_hierarchy_field(hierarchy, prov, field, val, source, ref)
    if changed:
        hierarchy[_PROVENANCE_KEY] = prov
        data["hierarchy"] = hierarchy
    return changed


def _merge_historical_names(data, enrichment):
    """Merge historical names from enrichment. Returns True if changed."""
    hist = enrichment.get("historical_names")
    if not isinstance(hist, list) or not hist:
        return False
    existing = {
        h["name"]
        for h in data.get("historical_names", [])
        if isinstance(h, dict) and "name" in h
    }
    changed = False
    for entry in hist:
        if isinstance(entry, dict) and entry.get("name") not in existing:
            data.setdefault("historical_names", []).append(entry)
            changed = True
    return changed


def _apply_enrichment(data, enrichment, model=None):
    """Apply enrichment data to place record."""
    if not isinstance(enrichment, dict):
        return False
    h = _merge_hierarchy(data, enrichment, source="grok", ref=model)
    n = _merge_historical_names(data, enrichment)
    return h or n


def _needs_enrichment(data):
    """Check if place still needs hierarchy enrichment."""
    hierarchy = data.get("hierarchy") or {}
    prov = hierarchy.get(_PROVENANCE_KEY)
    prov = prov if isinstance(prov, dict) else {}
    if prov.get(_GROK_ASKED_KEY):
        # Grok answered once (even "unknown" or an unrecognised country): a still-missing field is
        # not re-asked every run. A not_found place is retried by the caller's should_re_search.
        return False
    if not (hierarchy.get("continent") and hierarchy.get("country")):
        return True
    # A country that only a Wikipedia category guessed is asked of Grok once, so the better source
    # can replace it. Values with no recorded source (older records) are not re-asked (cost).
    return (
        SOURCE_TRUST["wikipedia_category"]
        <= _trust_of(prov, "country")
        < SOURCE_TRUST["grok"]
    )


def _stamp_grok_asked(data: dict) -> None:
    """Record that Grok answered the hierarchy question (a clean answer, even an empty one), so
    ``_needs_enrichment`` does not ask again every run. A transient error is not an answer and is
    never stamped."""
    hierarchy = data.get("hierarchy")
    if hierarchy is None:
        hierarchy = data["hierarchy"] = {}
    if not isinstance(hierarchy, dict):
        return
    prov = hierarchy.get(_PROVENANCE_KEY)
    if not isinstance(prov, dict):
        prov = hierarchy[_PROVENANCE_KEY] = {}
    prov[_GROK_ASKED_KEY] = utc_today_iso()


_LEGACY_KEYS = ("kept", "cleared", "rederived", "region_is_country")
_legacy_stats: Dict[str, int] = dict.fromkeys(_LEGACY_KEYS, 0)
_legacy_lock = threading.Lock()


def _legacy_count(outcome: str) -> None:
    with _legacy_lock:
        _legacy_stats[outcome] += 1


def _reset_legacy_stats() -> None:
    with _legacy_lock:
        _legacy_stats.update(dict.fromkeys(_LEGACY_KEYS, 0))


def _legacy_summary_line() -> str:
    with _legacy_lock:
        return " ".join(f"{k}={_legacy_stats[k]}" for k in _LEGACY_KEYS)


def _cleared_entry(previous: str, reason: str) -> dict:
    return {
        "source": "cleared",
        "previous": previous[:80],
        "reason": reason,
        "date": utc_today_iso(),
    }


def _repair_legacy_country(hierarchy: dict, prov: dict, dry_run: bool) -> Optional[str]:
    """A stored country with no provenance (written by the old keyword/category parser): keep a
    recognised one (provenance "legacy"), clear anything else (provenance "cleared"). Returns the
    outcome ("kept" / "cleared") or None when there is nothing to repair."""
    country = hierarchy.get("country")
    if not country or prov.get("country"):
        return None
    if not isinstance(country, str) or not canonical_country(country):
        reason = "not a recognised country"
        prov["country"] = _cleared_entry(str(country), reason)
        hierarchy.pop("country", None)
        prov.pop(
            _GROK_ASKED_KEY, None
        )  # an earlier answer predates the repair: ask once more
        if not dry_run:
            observe_warn_counted(
                "places",
                "legacy_hierarchy_cleared",
                key=(reason,),
                note="an old place record held a country that is not a recognised country (a "
                "region or garbage); it was cleared and Grok is asked once. If it is a real "
                "WWII-era country, add it to COUNTRY_CONTINENT in enrich_places.py",
                value=str(country)[:60],
            )
        return "cleared"
    entry = {"source": "legacy", "date": utc_today_iso()}
    canonical = canonical_country(country)
    if (
        canonical != country
    ):  # an alias ("USA"): store the canonical name, keep the original
        entry["original"] = country[:80]
        hierarchy["country"] = canonical
    prov["country"] = entry
    return "kept"


def _repair_legacy_continent(hierarchy: dict, prov: dict) -> Optional[str]:
    """A stored continent with no provenance: replace it with the table's continent when it
    disagrees with a recognised country; clear it when the country was just cleared (it was
    derived from that country). Returns "rederived" / "cleared" / None."""
    continent = hierarchy.get("continent")
    if not continent or prov.get("continent"):
        return None
    country = canonical_country(hierarchy.get("country"))
    if country:
        wanted = COUNTRY_CONTINENT[country]
        if continent == wanted:
            return None
        hierarchy["continent"] = wanted
        prov["continent"] = {
            "source": "derived_from_country",
            "previous": str(continent)[:40],
            "date": utc_today_iso(),
        }
        return "rederived"
    if (prov.get("country") or {}).get("source") != "cleared":
        return None
    prov["continent"] = _cleared_entry(
        str(continent), "its country was cleared as not a recognised country"
    )
    hierarchy.pop("continent", None)
    return "cleared"


def repair_legacy_hierarchy(data: dict, dry_run: bool = False) -> bool:
    """Deterministic, no-Grok re-check of a hierarchy written before per-field provenance existed
    (owner decision 2026-12-05). Gives provenance to what is kept, clears an unrecognised country
    (so ``_needs_enrichment`` asks Grok once) and rederives a continent that contradicts the
    country table. Runs once per record: afterwards every value carries provenance. A region that
    is really a country name is only counted. Returns True if ``data`` changed."""
    hierarchy = data.get("hierarchy")
    if not isinstance(hierarchy, dict):
        return False
    prov = hierarchy.get(_PROVENANCE_KEY)
    prov = dict(prov) if isinstance(prov, dict) else {}
    outcomes = [
        _repair_legacy_country(hierarchy, prov, dry_run),
        _repair_legacy_continent(hierarchy, prov),
    ]
    outcomes = [o for o in outcomes if o]
    if not dry_run:
        for o in set(
            outcomes
        ):  # a cleared country and its continent count as one record
            _legacy_count(o)
        if canonical_country(hierarchy.get("region")):
            _legacy_count("region_is_country")
    if outcomes:
        hierarchy[_PROVENANCE_KEY] = prov
    return bool(outcomes)


def _commit_place(place_file: Path, base: dict, data: dict) -> bool:
    """Save only what this step changed in ``data`` (vs ``base``, the snapshot it started from)
    into the record on disk, re-read under the lock, so a concurrent writer's fields survive the
    Grok/Wikipedia calls between the read and this write. False = not written (the guard alerts).
    """
    return persist_delta(place_file, base, data, "places", entity="places")


def _write_repaired(place_file: Path, base: dict, data: dict) -> bool:
    """Write the legacy-repaired record through the normal write path (the S3 sync uploads it)."""
    if _commit_place(place_file, base, data):
        return True
    observe_warn_counted(
        "places",
        "legacy_repair_write_refused",
        key=("schema_guard",),
        note="the schema guard refused the legacy-hierarchy repair write for a place record; the "
        "repair is not saved. Fix the place schema/record named in the log, then re-run Phase 3",
        file=place_file.name,
    )
    return False


def _repair_and_persist(place_file: Path, data: dict) -> bool:
    """Repair ``data`` in place and persist the repair. False when the repair is not on disk."""
    base = copy.deepcopy(data)
    if repair_legacy_hierarchy(data):
        return _write_repaired(place_file, base, data)
    return True


def _alias_names(place: dict) -> str:
    aliases = place.get("aliases") or place.get("historical_names")
    if not isinstance(aliases, list):
        return ""
    names = [a.get("name") if isinstance(a, dict) else a for a in aliases]
    return ", ".join(str(n) for n in names if n)[:200]


def _context_bits(place: dict) -> list:
    """Context lines for the prompt: map area, aliases, the current (unverified) hierarchy."""
    from src.utils import geocode_context

    bits = []
    area = geocode_context.from_record(place)
    if area:
        bits.append(f"Expected area: {geocode_context.describe(area)}")
    if _alias_names(place):
        bits.append(f"Also known as: {_alias_names(place)}")
    h = place.get("hierarchy")
    known = (
        {k: h[k] for k in ("continent", "country", "region") if h.get(k)}
        if isinstance(h, dict)
        else {}
    )
    if known:
        bits.append(f"Unverified earlier guess (may be wrong): {known}")
    return bits


def _grok_prompt(name: str, place: Optional[dict]) -> str:
    """The place-enrichment prompt: the bare name plus whatever context the record carries (map
    geocode_context, aliases, current hierarchy), so a common name resolves to the right place.
    """
    prompt = PROMPT.format(name=name)
    bits = _context_bits(place) if isinstance(place, dict) else []
    if not bits:
        return prompt
    return prompt.replace(
        "\nReturn JSON with:", "\n" + "\n".join(bits) + "\n\nReturn JSON with:", 1
    )


def _try_grok(name, grok_client, place=None):
    """Try Grok enrichment. Returns a dict, or None for a clean no-result.

    Raises on a TRANSIENT error (so the caller does not cache it as a durable
    'not_found'); BatchModeCollecting propagates separately as usual."""
    try:
        return grok_client.extract_json(
            prompt=_grok_prompt(name, place),
            use_cache=True,
            cache_type="place_enrichment",
        )
    except BatchModeCollecting:
        raise
    except Exception as exc:
        logger.warning("Grok place-enrichment errored for %s: %s", name, exc)
        raise  # M3: transient error must NOT be recorded as a clean not_found


def _stamp_place_status(
    data: dict, name: str, changed: bool, errored: bool
) -> Optional[bool]:
    """Apply the enrichment outcome to ``data`` (in place) and decide the return value.

    - changed  -> stamp enriched + search date, return True.
    - errored  -> TRANSIENT: do NOT stamp (so it retries), return False (caller returns early).
    - neither  -> clean negative: stamp not_found + search date, return None (continue to write).
    """
    if changed:
        data["enrichment_status"] = "enriched"
        data["last_enrichment_search"] = utc_today_iso()
        return True
    if errored:
        # M3: a transient source error is NOT a clean negative — do NOT stamp
        # not_found/last_enrichment_search (that would suppress retries for the
        # whole re-search window). Leave the entity unstamped so it retries.
        logger.warning("Place '%s' enrichment errored — leaving for retry", name)
        return False
    data["enrichment_status"] = "not_found"
    data["last_enrichment_search"] = utc_today_iso()
    return None


def _place_needs_work(place_file: Path) -> bool:
    """Cheap pre-scan mirroring enrich_place's gates: True if this place would actually attempt
    enrichment (readable + named + needs hierarchy + not a fresh not_found). Used to gate the
    coverage anomaly so a benign re-run of an already-enriched corpus doesn't false-fire.
    """
    try:
        data = json.loads(place_file.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    name = data.get("current_name") or data.get("name", "")
    repair_legacy_hierarchy(
        data, dry_run=True
    )  # what enrich_place will see after its repair
    if not name or not _needs_enrichment(data):
        return False
    if data.get("enrichment_status") == "not_found" and not should_re_search(data):
        return False
    return True


def _stale_or_new(data: dict, name: str) -> bool:
    """False when a fresh not_found stamp says this place was searched recently."""
    if data.get("enrichment_status") != "not_found":
        return True
    if not should_re_search(data):
        logger.debug("Previously searched, not found: %s", name)
        return False
    logger.info("Re-searching (stale not_found): %s", name)
    return True


def enrich_place(place_file: Path, grok_client: GrokClient) -> bool:
    """Enrich a single place file. Returns True if enriched."""
    try:
        data = json.loads(place_file.read_text(encoding="utf-8"))
    except Exception as exc:
        observe_warn_counted(
            "places",
            "enrich_file_unreadable",
            key=(type(exc).__name__,),
            note="a place record cannot be read and is not enriched; fix or restore the file "
            "named, then re-run Phase 3 place enrichment",
            file=place_file.name,
            err=type(exc).__name__,
        )
        return False

    # persisted now: the repair is once per record even if Grok is not asked or errors
    _repair_and_persist(place_file, data)
    base = copy.deepcopy(
        data
    )  # what is on disk now; the final write applies only the diff

    name = data.get("current_name") or data.get("name", "")
    if not name or not _needs_enrichment(data):
        return False

    if not _stale_or_new(data, name):
        return False

    logger.info("Enriching place: %s", name)
    try:
        changed, errored = _enrich_place_data(data, name, grok_client)
    except BatchModeCollecting:
        raise  # queued for the batch: not an answer; the pass is repeated on the answer
    status = _stamp_place_status(data, name, changed, errored)
    if status is False:
        return False
    if not _commit_place(place_file, base, data):
        return (
            False  # refused (alerted by the guard) or gone: not enriched, not counted
        )
    if changed:
        logger.info("  ✓ Enriched %s", name)
    return changed


def _enrich_place_data(data, name, grok_client):
    """Try Grok then Wikipedia then Grokipedia to enrich place.

    Returns ``(changed, errored)``: ``errored`` is True if a source raised a
    transient error (so the caller must NOT stamp a durable ``not_found`` — the
    entity should be retried next run)."""
    errored = False
    try:
        enrichment = _try_grok(name, grok_client, data)
    except BatchModeCollecting:
        raise
    except Exception:  # noqa: BLE001 - transient; already logged in _try_grok
        enrichment = None
        errored = True
    else:
        _stamp_grok_asked(data)
    changed = (
        _apply_enrichment(data, enrichment, getattr(grok_client, "model", None))
        if enrichment
        else False
    )
    # Wikipedia hierarchy parsing MOVED TO PHASE 2 (enrich_place_from_wikipedia parses the
    # {country, continent, region} hierarchy from the SAME Wikipedia fetch that gets the
    # descriptive URL/image). Phase 3 no longer makes a second Wikipedia call — it keeps
    # ONLY the Grok structured-facts enrichment above + geocoding (a separate step). Phase 3
    # is now Grokipedia/Wikipedia-free.
    return changed, errored


def _collect_place_enrichments(futures, total: int) -> int:
    """Drain the place-enrichment futures, counting successes + logging progress. Returns the
    enriched count."""
    from src.extraction._entity_common import drain_enrichment_futures

    return drain_enrichment_futures(futures, total, "place")


def enrich_all_places(
    places_dir: Path,
    grok_client: GrokClient,
    max_places: Optional[int] = None,
    max_workers: int = 6,
) -> int:
    """Enrich all places. Returns count enriched."""
    if not places_dir.exists():
        logger.error("Directory not found: %s", places_dir)
        return 0

    files = [f for f in places_dir.glob("*.json") if f.name not in SKIP_FILES]
    if max_places:
        files = files[:max_places]

    logger.info("Enriching %d places...", len(files))

    from concurrent.futures import ThreadPoolExecutor

    total = len(files)
    # Snapshot how many places NEED work BEFORE the enrichment loop — _place_needs_work returns
    # False for a just-enriched record, so counting it AFTER the loop always yields ~0 (a misleading
    # summary). Measuring up-front gives a truthful "needed" and a correct anomaly gate.
    needed = sum(1 for f in files if _place_needs_work(f))
    _reset_legacy_stats()
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(enrich_place, f, grok_client): f for f in files}
        enriched = _collect_place_enrichments(futures, total)

    logger.info("Place enrichment complete: %d/%d enriched", enriched, len(files))
    observe_info("places", "legacy_hierarchy", summary=_legacy_summary_line())
    # Canonical coverage rollup + anomaly, gated on how many places actually NEEDED work (so a
    # benign re-run of an already-enriched corpus does not false-fire).
    observe(
        "places",
        "summary",
        status="ok",
        total=total,
        needed=needed,
        enriched=enriched,
        skipped=(total - enriched),
    )
    if needed > 0 and enriched == 0:
        observe_anomaly(
            "places",
            "zero_enriched",
            needed=needed,
            enriched=0,
            note="no enrichable place was enriched; hierarchy/historical-name enrichment is "
            "failing or unreachable. Check the Grok logs and re-run place enrichment",
        )
    return enriched

"""D22: the OpenSERP searches one entity's Phase 3 enrichment will send, so the SQS workers can
send them first, in parallel, while Phase 3 waits.

A worker only SEARCHES: each answer lands in the shared search cache (``openserp_search_v1`` /
``openserp_image_v1``, keyed on (query, limit, start), ``supplemental_material.openserp_cache_days``).
No Grok request is made there. Phase 3 then runs its normal OpenSERP steps: every planned search is
a cache hit, and Grok judges the results in its batched rounds (owner 2026-11-29: OpenSERP finds
are validated by Grok as a batch job, then a person reviews them).

The plan is built from the same query builders the enrichment uses (``person_queries``,
``group_queries``, ``place_queries``, ...) and the same gates (recently searched, no ULID, no
usable name, caps). The enrichment sends its queries lazily and stops at an entity's caps; the plan
lists them all, so a worker may send a few searches Phase 3 would not have needed (OpenSERP is
self-hosted: a few more scraped pages, no paid request). ``tests/test_openserp_plan.py`` pins the
plan to the searches each ``enrich_one_*`` sends when nothing is found.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from src.enrichment import openserp_enrichment as oe
from src.utils import find_queue

# (query, image search?, result offset, results per query): exactly what _search_openserp keys on
Search = Tuple[str, bool, int, int]
MAX_SEARCHES = 100  # per entity message: far below SQS's 256 KB batch limit


def _origin(kind: str, data: Dict, name: str) -> Any:
    """The record's find origin, or None without a ULID (silently: the OpenSERP step itself
    logs that record once)."""
    if not find_queue.has_entity_id(kind, data):
        return None
    return find_queue.entity_origin(kind, data, query=name)


def _searches(
    queries: Any, limit: int, images: bool = False, start: int = 0
) -> List[Search]:
    return [(q, images, start, limit) for q in queries]


def _person(data: Dict, limit: int) -> List[Search]:
    name = data.get("name", "")
    if not oe._usable_entity_name(name):
        return []
    origin = _origin("person", data, name)
    if origin is None:
        return []
    out = _searches(
        oe.person_queries(name, data, "web_results"),
        limit,
        start=oe._page_start(origin),
    )
    if oe._room_for(data, oe._entity_caps()[0]):
        out += _searches(oe.person_queries(name, data, "portrait_images"), limit, True)
    return out


def _equipment(data: Dict, limit: int) -> List[Search]:
    from src.enrichment.equipment_images import record_scope
    from src.extraction.equipment_identity import SPECIFIC

    name = data.get("common_name", data.get("name", ""))
    if not oe._usable_entity_name(name) or data.get("images"):
        return []
    if not data.get("EquipmentID") or not oe._entity_caps()[0]:
        return []
    # without Grok an undecided scope is None: not planned (Phase 3 decides, then searches)
    if record_scope(data, None) != SPECIFIC:
        return []
    return _searches(oe.equipment_image_queries(name, data), limit, True)


def _group(data: Dict, limit: int) -> List[Search]:
    name = data.get("group_name", "")
    if not oe._usable_entity_name(name, min_len=3):
        return []
    origin = _origin("people_group", data, name)
    if origin is None:
        return []
    nationality = data.get("nationality") or ""
    out: List[Search] = []
    if oe._room_for(data, oe._entity_caps()[0]):
        out += _searches(oe.group_queries("images", name, nationality), limit, True)
    start = oe._page_start(origin)
    for category in ("web_results", "veterans_association"):
        out += _searches(
            oe.group_queries(category, name, nationality), limit, start=start
        )
    if not data.get("unit_patch") and data.get("GroupID"):
        # image searches: Phase 3 reads unit-patch candidates from the image results; a patch
        # query already planned as a photo image search is the same search (planned once)
        out += [
            s
            for s in _searches(oe.unit_patch_queries(name, nationality), limit, True)
            if s not in out
        ]
    return out


def _place(data: Dict, limit: int) -> List[Search]:
    variants = oe.place_name_variants(data)
    if not variants or not oe._usable_entity_name(variants[0], min_len=2):
        return []
    origin = _origin("place", data, variants[0])
    if origin is None:
        return []
    out: List[Search] = []
    if oe._room_for(data, oe._entity_caps()[0]):
        out += _searches(oe.place_queries(variants, "images"), limit, True)
    out += _searches(
        oe.place_queries(variants, "sources"), limit, start=oe._page_start(origin)
    )
    return out


def _source_section(data: Dict, limit: int) -> List[Search]:
    operation = data.get("operation") or {}
    name = operation.get("name") if isinstance(operation, dict) else None
    if not name:
        return []
    origin = _origin("source_section", data, name)
    if origin is None:
        return []
    queries = oe.event_queries(name, operation.get("aliases") or [])
    return _searches(queries, limit, start=oe._page_start(origin))


_PLANNERS = {
    "people": _person,
    "equipment": _equipment,
    "people_groups": _group,
    "places": _place,
    "source_section": _source_section,
}
ENTITY_TYPES = tuple(_PLANNERS)


def plan(entity: str, data: Dict, limit: Optional[int] = None) -> List[Search]:
    """The searches ``entity``'s record will send in Phase 3, deduplicated in order; [] when it is
    not searched this run (recently searched, no ULID, no usable name, nothing to look for).
    The paging cursor is read from the cache as the enrichment reads it (the cursor moves only
    after Grok has judged, so Phase 3 starts at the same offset)."""
    planner = _PLANNERS.get(entity)
    if planner is None or not isinstance(data, dict):
        return []
    if oe._openserp_recently_searched(data):
        return []
    if limit is None:
        from src.utils.config import load_config

        limit = oe._results_per_query(load_config().get("openserp", {}))
    trace = oe._new_trace(entity, "", data, "")
    with oe._tracing(
        trace
    ):  # _page_start reads the cursor only inside an entity's trace
        searches = planner(data, limit)
    return list(dict.fromkeys(searches))

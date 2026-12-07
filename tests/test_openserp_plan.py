"""D22: the plan a worker searches is the searches Phase 3's enrichment sends.

When nothing is found the enrichment sends every query it has (no cap is reached), so for each
kind of entity the plan must equal what ``enrich_one_*`` sent: the same (query, image search?,
start, limit), which is the search cache's key. A drift here would make the workers search what
Phase 3 never asks for, and Phase 3 search live what the workers never sent.
"""

import time

import pytest

import src.enrichment.openserp_enrichment as oe
from src.enrichment import openserp_plan as plan_mod

ULID = "01HX7YZABCDEFGHJKMNPQRSTVW"
LIMIT = 5

PERSON = {
    "name": "Bruce C. Clarke",
    "PersonID": ULID,
    "biographical_profile": {
        "rank": "Brigadier General",
        "units_served": [{"designation": "CCB, 7th Armored Division"}],
        "nationality": "American",
    },
}
EQUIPMENT = {
    "common_name": "M4 Sherman",
    "EquipmentID": ULID,
    "identity_scope": "specific",
    "category": "tank",
    "country_of_origin": "USA",
    "technical_identifier": "M4A3",
}
GROUP = {
    "group_name": "7th Armored Division",
    "GroupID": ULID,
    "nationality": "American",
}
PLACE = {
    "PlaceID": ULID,
    "current_name": "Sankt Vith",
    "name": "St. Vith",
    "aliases": ["Saint-Vith"],
    "historical_names": [{"name": "St Vith"}],
}
SECTION = {
    "SourceSectionID": ULID,
    "operation": {
        "name": "Battle of the Bulge",
        "aliases": ["Ardennes", "Wacht am Rhein"],
    },
}

KINDS = {
    "people": (PERSON, "enrich_one_person"),
    "equipment": (EQUIPMENT, "enrich_one_equipment"),
    "people_groups": (GROUP, "enrich_one_group"),
    "places": (PLACE, "enrich_one_place"),
    "source_section": (SECTION, "enrich_one_source_section"),
}


class _Backend:
    def __init__(self):
        self.store = {}

    def get(self, k):
        return self.store.get(k)

    def put(self, k, v, ttl_days=30):
        self.store[k] = v


@pytest.fixture
def world(monkeypatch, queued_finds):
    backend = _Backend()
    monkeypatch.setattr("src.utils.search_cache._get_backend", lambda: backend)
    monkeypatch.setattr(
        "src.utils.config.load_config",
        lambda *a, **k: {
            "openserp": {
                "results_per_query": LIMIT,
                "max_result_pages": 3,
                "max_web_results_per_entity": 3,
                "max_images_per_entity": 3,
            }
        },
    )
    sent = []

    def search(q, url, limit=None, start=0, images=False):
        sent.append((q, images, start, LIMIT if limit is None else limit))
        oe._trace_query(q, "empty")
        return []

    monkeypatch.setattr(oe, "_search_openserp", search)
    oe.reset_metrics()
    yield backend, sent
    oe.reset_metrics()


def _sent_by_enrichment(kind, data, sent):
    record, fn = dict(data), KINDS[kind][1]
    sent.clear()
    with oe._tracing(oe._new_trace(kind, "", record, "")):
        getattr(oe, fn)(record, "http://serp", object())
    return list(dict.fromkeys(sent))


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_the_plan_is_what_the_enrichment_sends(world, kind):
    _backend, sent = world
    data = KINDS[kind][0]
    planned = plan_mod.plan(kind, dict(data))
    assert planned, "every fixture has searches"
    assert sorted(planned) == sorted(_sent_by_enrichment(kind, data, sent))


@pytest.mark.parametrize(
    "kind", ["people", "people_groups", "places", "source_section"]
)
def test_the_plan_starts_where_the_paging_cursor_says(world, kind):
    backend, sent = world
    data = KINDS[kind][0]
    origin_kind = oe._ORIGIN_TYPE[kind]
    from src.utils import find_queue
    from src.utils.search_cache import _make_key

    origin = find_queue.entity_origin(origin_kind, data)
    key = _make_key("openserp_page", oe._page_cursor_key(oe._entity_key(origin)))
    backend.store[key] = "5"
    planned = plan_mod.plan(kind, dict(data))
    patch = set(oe.unit_patch_queries(GROUP["group_name"], GROUP["nationality"]))
    finds = [s for s in planned if not s[1] and s[0] not in patch]
    assert {s[2] for s in finds} == {5}  # find searches are paged
    assert {s[2] for s in planned if s[1] or s[0] in patch} <= {
        0
    }  # photos, patches: never
    assert sorted(planned) == sorted(_sent_by_enrichment(kind, data, sent))


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_a_recently_searched_record_has_no_plan(world, kind):
    data = dict(
        KINDS[kind][0], openserp_searched=True, openserp_searched_at=int(time.time())
    )
    assert plan_mod.plan(kind, data) == []


@pytest.mark.parametrize(
    "kind", ["people", "people_groups", "places", "source_section"]
)
def test_a_record_without_a_ulid_has_no_plan_and_logs_nothing(world, kind, caplog):
    data = {
        k: v
        for k, v in KINDS[kind][0].items()
        if k not in ("PersonID", "GroupID", "PlaceID", "SourceSectionID")
    }
    assert plan_mod.plan(kind, data) == []
    assert "entity_without_id" not in caplog.text  # the OpenSERP step logs it, once


def test_full_records_plan_no_photo_searches(world):
    full = [{"url": f"https://e.org/{i}.jpg"} for i in range(3)]
    # a unit-patch search is an image search too, but for the patch, not for photos
    patches = set(oe.unit_patch_queries(GROUP["group_name"], GROUP["nationality"]))
    for kind in ("people", "people_groups", "places"):
        planned = plan_mod.plan(kind, dict(KINDS[kind][0], images=full))
        assert planned and not [
            s for s in planned if s[1] and s[0] not in patches
        ], kind
    assert plan_mod.plan("equipment", dict(EQUIPMENT, images=full)) == []


def test_equipment_of_undecided_or_generic_scope_is_not_planned(world):
    undecided = {k: v for k, v in EQUIPMENT.items() if k != "identity_scope"}
    undecided["common_name"] = "Thing"
    undecided["category"] = None
    assert plan_mod.plan("equipment", undecided) == []
    assert plan_mod.plan("equipment", dict(EQUIPMENT, identity_scope="generic")) == []


def test_a_group_with_a_patch_plans_no_patch_search(world):
    with_patch = plan_mod.plan("people_groups", dict(GROUP, unit_patch={"url": "x"}))
    patch_queries = set(
        oe.unit_patch_queries(GROUP["group_name"], GROUP["nationality"])
    )
    without = plan_mod.plan("people_groups", dict(GROUP, images=[]))
    # the patch queries are also photo image searches: each is planned exactly once either way
    for q in patch_queries:
        assert [s[0] for s in with_patch].count(q) <= 1
        assert [s[0] for s in without].count(q) == 1


def test_an_unknown_kind_or_a_non_record_has_no_plan(world):
    assert plan_mod.plan("bibliography", dict(PERSON)) == []
    assert plan_mod.plan("people", ["not", "a", "record"]) == []  # type: ignore[arg-type]

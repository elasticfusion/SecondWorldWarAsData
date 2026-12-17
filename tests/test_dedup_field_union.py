"""A generic merge carries the merged-away record's fields into the survivor (code-dedup-schemas
MAJOR 2): lists unioned by identity, scalars fill-only, geocode as one block, conflicts said.
"""

import json
from unittest import mock

import pytest

from src.dedup import merge as M
from src.dedup.field_union import union_fields
from src.utils import id_aliases as ia

A = "01HX7YZABCDEFGHJKMNPQRSTVA"
B = "01HX7YZABCDEFGHJKMNPQRSTVB"
C = "01HX7YZABCDEFGHJKMNPQRSTVC"
EV = "01HX7YZABCDEFGHJKMNPQRSTVE"
SE = "01HX7YZABCDEFGHJKMNPQRSTVS"


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.setattr(ia, "_table", lambda: None)
    monkeypatch.setattr(M, "_note_manifest_move", lambda *a: None)


def _merge(tmp_path, entity, pk, primary, loser, name_field):
    d = tmp_path / "output" / entity
    d.mkdir(parents=True)
    (d / "a.json").write_text(json.dumps({pk: A, "event_mentions": [], **primary}))
    (d / "b.json").write_text(json.dumps({pk: B, "event_mentions": [], **loser}))
    members = [{"filename": "a.json", "name": "x"}, {"filename": "b.json", "name": "x"}]
    assert M.merge_generic(d, members, 0, pk) == "x"
    assert not (d / "b.json").exists()
    return json.loads((d / "a.json").read_text())


def _mention(text):
    return {"EventID": EV, "Sub_eventID": SE, "original_text": text}


def test_places_carry_urls_images_names_and_the_geocode_block(tmp_path):
    primary = {
        "current_name": "Metz",
        "sameAs": ["https://www.wikidata.org/wiki/Q1"],
        "web_results": [{"url": "https://a.example/metz", "title": "A"}],
        "images": [{"url": "https://img.example/1.jpg", "sha256": "aa"}],
    }
    loser = {
        "current_name": "Metz",
        "description_note": None,
        "sameAs": [
            "https://www.wikidata.org/wiki/Q1",
            "https://en.wikipedia.org/wiki/Metz",
        ],
        "web_results": [
            {"url": "https://a.example/metz", "title": "A", "extra": "kept"},
            {"url": "https://b.example/metz", "title": "B"},
        ],
        "images": [
            {"url": "https://img.example/other-mirror.jpg", "sha256": "aa"},
            {"url": "https://img.example/2.jpg", "sha256": "bb"},
        ],
        "historical_names": ["Divodurum"],
        "wikipedia_url": "https://en.wikipedia.org/wiki/Metz",
        "country": "France",
        "latitude": 49.12,
        "longitude": 6.17,
        "geocode_source": "nominatim",
        "geocode_query": "Metz, France",
        "geocode_license": "ODbL",
        "geocoded_at": "2026-01-02T00:00:00Z",
    }
    loser.pop("description_note")
    out = _merge(tmp_path, "places", "PlaceID", primary, loser, "current_name")
    assert out["sameAs"] == [
        "https://www.wikidata.org/wiki/Q1",
        "https://en.wikipedia.org/wiki/Metz",
    ]
    assert [r["url"] for r in out["web_results"]] == [
        "https://a.example/metz",
        "https://b.example/metz",
    ]
    assert (
        out["web_results"][0]["extra"] == "kept"
    )  # same URL: fields filled, one entry
    assert [i["sha256"] for i in out["images"]] == ["aa", "bb"]  # by checksum
    assert out["historical_names"] == ["Divodurum"]
    assert out["wikipedia_url"] == "https://en.wikipedia.org/wiki/Metz"
    assert out["country"] == "France"
    # the survivor had no coordinates: the coordinates AND their provenance block move together
    assert (out["latitude"], out["longitude"]) == (49.12, 6.17)
    assert out["geocode_source"] == "nominatim"
    assert out["geocode_query"] == "Metz, France"
    assert out["geocode_license"] == "ODbL"


def test_a_survivor_with_coordinates_keeps_its_own_block_whole():
    primary = {
        "latitude": 1.0,
        "longitude": 2.0,
        "geocode_source": "grok",
    }
    loser = {
        "latitude": 10.0,
        "longitude": 20.0,
        "geocode_source": "nominatim",
        "geocode_query": "q",
        "geocoded_at": "2026-01-01T00:00:00Z",
    }
    conflicts = union_fields(primary, loser, "places")
    assert primary == {"latitude": 1.0, "longitude": 2.0, "geocode_source": "grok"}
    assert conflicts == ["coordinates"]  # said: the loser's place is elsewhere


def test_agreeing_coordinates_are_no_conflict():
    primary = {"latitude": 1.00001, "longitude": 2.0}
    assert (
        union_fields(primary, {"latitude": 1.00002, "longitude": 2.0}, "places") == []
    )


def test_scalars_fill_only_and_a_difference_is_a_conflict_not_an_overwrite():
    primary = {"country": "France", "geography_type": "", "place_type": None}
    loser = {"country": "Germany", "geography_type": "city", "place_type": "town"}
    conflicts = union_fields(primary, loser, "places")
    assert primary["country"] == "France"  # never overwritten
    assert primary["geography_type"] == "city" and primary["place_type"] == "town"
    assert conflicts == ["country"]


def test_conflicts_are_said_with_where_the_loser_value_lives(tmp_path, caplog):
    with caplog.at_level("INFO", logger="observe"):
        _merge(
            tmp_path,
            "places",
            "PlaceID",
            {"current_name": "Metz", "country": "France"},
            {"current_name": "Metz", "country": "Germany"},
            "current_name",
        )
    assert "OBSERV dedup.merge_field_conflict" in caplog.text
    assert "dedup/backups/places/b.json" in caplog.text


def test_run_state_differences_are_not_conflicts():
    primary = {"openserp_searched": True, "wikipedia_checked_at": "2026-01-01"}
    loser = {"openserp_searched": False, "wikipedia_checked_at": "2026-02-02"}
    assert union_fields(primary, loser, "places") == []
    assert primary["wikipedia_checked_at"] == "2026-01-01"


def test_an_enriched_loser_makes_the_survivor_enriched():
    primary = {"enrichment_status": "not_found"}
    union_fields(
        primary, {"enrichment_status": "enriched", "wikipedia_url": "u"}, "places"
    )
    assert primary["enrichment_status"] == "enriched"


def test_people_groups_carry_members_units_and_sources(tmp_path):
    primary = {
        "group_name": "1st Infantry Division",
        "members": ["Smith", {"PersonID": A}],
        "constituent_units": ["16th Infantry"],
    }
    loser = {
        "group_name": "1st Infantry Division",
        "members": ["smith", "Jones", {"PersonID": A}, {"PersonID": C}],
        "constituent_units": ["16th Infantry", "18th Infantry"],
        "sub_organizations": ["Div Artillery"],
        "unit_patch": {"caption": "red 1"},
        "grokipedia_url": "https://grokipedia.com/page/1st",
        "web_results": [{"url": "https://w.example/1id", "title": "x"}],
        "images": [{"url": "https://img.example/patch.png"}],
        "description": "Big Red One",
        "nationality": "US",
    }
    out = _merge(tmp_path, "people_groups", "GroupID", primary, loser, "group_name")
    assert out["members"] == ["Smith", {"PersonID": A}, "Jones", {"PersonID": C}]
    assert out["constituent_units"] == ["16th Infantry", "18th Infantry"]
    assert out["sub_organizations"] == ["Div Artillery"]
    assert out["unit_patch"] == {"caption": "red 1"}
    assert out["grokipedia_url"].endswith("/1st")
    assert out["web_results"][0]["url"] == "https://w.example/1id"
    assert [i["url"] for i in out["images"]] == ["https://img.example/patch.png"]
    assert out["description"] == "Big Red One" and out["nationality"] == "US"


def test_equipment_carries_lists_dicts_and_text(tmp_path):
    primary = {
        "common_name": "Sherman",
        "specifications": {"crew": 5},
        "crew_accounts": [{"person_name": "A", "original_text": "t1"}],
        "variants": [{"name": "M4A1"}],
    }
    loser = {
        "common_name": "Sherman",
        "specifications": {"crew": 5, "armament": "75mm"},
        "crew_accounts": [
            {"person_name": "A", "original_text": "t1"},
            {"person_name": "A", "original_text": "t2"},
        ],
        "variants": [{"name": "M4A1"}, {"name": "M4A3"}],
        "description": "A medium tank",
        "wikipedia_extract": "The M4 Sherman was a tank.",
    }
    out = _merge(tmp_path, "equipment", "EquipmentID", primary, loser, "common_name")
    assert out["specifications"] == {"crew": 5, "armament": "75mm"}
    assert [c["original_text"] for c in out["crew_accounts"]] == ["t1", "t2"]
    assert [v["name"] for v in out["variants"]] == ["M4A1", "M4A3"]
    assert out["description"] == "A medium tank"


def test_dates_carry_their_resolution(tmp_path):
    primary = {"date_start": "1944-10-24", "mention_count": 3}
    loser = {
        "date_start": "1944-10-24",
        "date_end": "1944-10-24",
        "date_precision": "day",
        "original_text": "October 24, 1944",
        "mention_count": 5,
        "quality_flags": ["x"],
    }
    out = _merge(tmp_path, "dates", "DateID", primary, loser, "date_start")
    assert out["date_end"] == "1944-10-24" and out["date_precision"] == "day"
    assert out["original_text"] == "October 24, 1944"
    assert out["quality_flags"] == ["x"]
    assert out["mention_count"] == 3  # bookkeeping: the survivor's, no conflict


def test_mentions_and_aliases_of_the_loser_still_arrive(tmp_path):
    out = _merge(
        tmp_path,
        "places",
        "PlaceID",
        {"current_name": "Metz", "event_mentions": [_mention("one")]},
        {
            "current_name": "Metz-Ville",
            "aliases": ["Divodurum"],
            "event_mentions": [_mention("two")],
        },
        "current_name",
    )
    assert {m["original_text"] for m in out["event_mentions"]} == {"one", "two"}
    assert {"Metz-Ville", "Divodurum"} <= set(out["aliases"])
    assert out["current_name"] == "Metz"  # never overwritten


def test_people_merged_by_the_generic_path_keep_the_loser_biography(tmp_path):
    d = tmp_path / "output" / "people"
    d.mkdir(parents=True)
    (d / "a.json").write_text(
        json.dumps({"PersonID": A, "name": "John Smith", "event_mentions": []})
    )
    (d / "b.json").write_text(
        json.dumps(
            {
                "PersonID": B,
                "name": "John Smith",
                "event_mentions": [],
                "nationality": "US",
                "biographical_profile": {"birth_date": "1900-01-01"},
            }
        )
    )
    members = [{"filename": "a.json", "name": "x"}, {"filename": "b.json", "name": "x"}]
    assert M.merge_generic(d, members, 0, "PersonID") == "x"
    out = json.loads((d / "a.json").read_text())
    assert out["biographical_profile"]["birth_date"] == "1900-01-01"
    assert out["nationality"] == "US"


def test_a_blocked_write_leaves_the_survivor_unchanged_in_memory(tmp_path):
    d = tmp_path / "output" / "places"
    d.mkdir(parents=True)
    (d / "a.json").write_text(json.dumps({"PlaceID": A, "current_name": "Metz"}))
    (d / "b.json").write_text(
        json.dumps({"PlaceID": B, "current_name": "Metz", "country": "France"})
    )
    members = [{"filename": "a.json", "name": "x"}, {"filename": "b.json", "name": "x"}]
    with mock.patch.object(M, "_write_entity_guarded", return_value=False):
        assert M.merge_generic(d, members, 0, "PlaceID") is None
    assert (d / "b.json").exists()
    assert "country" not in json.loads((d / "a.json").read_text())


def test_the_people_merge_uses_the_public_name_not_a_private_import():
    from src.extraction import people

    assert M.merge_person is people.merge_person
    assert people._merge_person is people.merge_person  # the extraction code's own name
    assert (
        "from src.extraction.people import _merge_person" not in open(M.__file__).read()
    )


# --- review M-A / M-B / minor 8 ------------------------------------------------------------


def _prop(value, pid="hill_number"):
    return {"propertyID": pid, "value": value}


def test_additional_properties_with_different_values_are_both_kept():
    primary = {"additionalProperty": [_prop("192")]}
    union_fields(primary, {"additionalProperty": [_prop("400")]}, "places")
    assert [p["value"] for p in primary["additionalProperty"]] == ["192", "400"]


def test_an_id_item_with_the_same_id_and_payload_is_still_one_item():
    primary = {"additionalProperty": [_prop("192")]}
    union_fields(primary, {"additionalProperty": [_prop("192")]}, "places")
    assert primary["additionalProperty"] == [_prop("192")]


def test_a_bare_id_item_is_identified_by_its_id_and_relationship():
    ref = {"PersonID": A, "relationship": "commander"}
    primary = {"related": [dict(ref)]}
    union_fields(primary, {"related": [dict(ref), {**ref, "PersonID": B}]}, "places")
    assert [r["PersonID"] for r in primary["related"]] == [A, B]


GEO = {
    "latitude": 49.1,
    "longitude": 6.17,
    "geocode_source": "nominatim",
    "geocode_query": "Metz",
    "geocode_license": "ODbL",
}


def test_the_survivors_stale_geocode_block_is_cleared_before_the_losers_moves():
    primary = {
        "geocode_source": "old-source",
        "geocode_query": "stale",
        "geocode_osm_id": 7,
    }
    union_fields(primary, dict(GEO), "places")
    assert primary["geocode_source"] == "nominatim" and primary["latitude"] == 49.1
    assert primary["geocode_query"] == "Metz"
    assert (
        "geocode_osm_id" not in primary
    )  # never paired with the other geocode's coordinates


def test_a_loser_geocode_without_coordinates_moves_nothing():
    primary = {"geocode_source": "kept"}
    union_fields(primary, {"geocode_source": "other", "geocode_query": "q"}, "places")
    assert primary == {"geocode_source": "kept"}


def test_a_survivor_with_coordinates_keeps_its_block_whole():
    primary = {"latitude": 1.0, "longitude": 2.0, "geocode_source": "mine"}
    out = union_fields(primary, {**GEO, "geocode_license": "L"}, "places")
    assert out == ["coordinates"]
    assert primary["geocode_source"] == "mine" and "geocode_license" not in primary


WIKI = {
    "wikipedia_url": "https://en.wikipedia.org/wiki/Metz",
    "wikipedia_extract": "Metz is a city.",
    "wikipedia_checked_at": "2026-01-01",
}


def test_a_source_block_moves_whole_onto_a_survivor_with_none_of_it():
    primary = {"current_name": "Metz"}
    assert union_fields(primary, dict(WIKI), "places") == []
    assert {k: primary[k] for k in WIKI} == WIKI


def test_a_survivor_with_only_a_checked_stamp_takes_the_losers_block_whole():
    primary = {"wikipedia_checked_at": "2025-05-05"}
    union_fields(primary, dict(WIKI), "places")
    assert {k: primary[k] for k in WIKI} == WIKI


def test_a_survivors_block_is_never_mixed_with_the_losers():
    mine = {
        "wikipedia_url": "https://en.wikipedia.org/wiki/Metz_(city)",
        "wikipedia_extract": "Metz, a French city.",
    }
    primary = dict(mine)
    out = union_fields(primary, dict(WIKI), "places")
    assert out == ["wikipedia"]  # reported, loser's block stays in dedup/backups
    assert primary == mine


def test_an_equal_block_is_no_conflict_and_a_description_travels_with_its_url():
    primary = {"grokipedia_url": "u", "grokipedia_extract": "e"}
    assert (
        union_fields(
            primary, {"grokipedia_url": "u", "grokipedia_extract": "e"}, "places"
        )
        == []
    )
    eq = {}
    union_fields(
        eq,
        {"description": "A tank.", "description_source_url": "https://x/y"},
        "equipment",
    )
    assert eq == {"description": "A tank.", "description_source_url": "https://x/y"}
    kept = {"description": "Mine."}
    out = union_fields(
        kept,
        {"description": "Other.", "description_source_url": "https://x/y"},
        "equipment",
    )
    assert out == ["description"] and kept == {"description": "Mine."}


def test_identity_and_lineage_sources_are_blocks():
    primary = {}
    union_fields(
        primary,
        {"identity_source": "grok", "lineage_source": "grok_disambiguation"},
        "equipment",
    )
    assert primary == {
        "identity_source": "grok",
        "lineage_source": "grok_disambiguation",
    }
    out = union_fields(primary, {"identity_source": "other"}, "equipment")
    assert out == ["identity_source"] and primary["identity_source"] == "grok"


def test_results_the_survivor_already_holds_keep_their_own_stamps():
    mine = {
        "url": "https://a.example/x",
        "title": "A",
        "checked_at": "2025-01-01",
        "history": [{"checked_at": "2025-01-01"}],
    }
    theirs = {
        "url": "https://a.example/x",
        "title": "A",
        "checked_at": "2026-06-06",
        "history": [{"checked_at": "2026-06-06"}],
    }
    primary = {"web_results": [dict(mine)]}
    union_fields(primary, {"web_results": [dict(theirs)]}, "places")
    assert primary["web_results"] == [mine]  # not restamped by the merge


def test_a_new_result_from_the_loser_is_added_and_an_untouched_one_is_not_restamped():
    mine = {"url": "https://a.example/x", "title": "A"}  # never stamped
    primary = {"web_results": [dict(mine)]}
    new = {"url": "https://b.example/y", "title": "B"}
    union_fields(primary, {"web_results": [dict(new)]}, "places")
    assert primary["web_results"] == [mine, new]


@pytest.mark.parametrize(
    "block,text_field,extra",
    [
        (
            "description",
            "description",
            {"description_source_url": "https://m.example/a"},
        ),
        (
            "wikipedia",
            "wikipedia_extract",
            {"wikipedia_url": "https://en.wikipedia.org/wiki/A"},
        ),
        (
            "grokipedia",
            "grokipedia_article_text",
            {"grokipedia_url": "https://grokipedia.com/a"},
        ),
    ],
)
def test_a_block_with_empty_text_takes_the_losers_real_text(block, text_field, extra):
    primary = {text_field: "", **{k: "https://old.example/x" for k in extra}}
    loser = {text_field: "Real text.", **extra}
    out = union_fields(primary, loser, "places")
    assert out == []  # not a conflict: the survivor had nothing
    assert primary[text_field] == "Real text."
    assert all(
        primary[k] == v for k, v in extra.items()
    )  # moved whole, with its source


def test_a_block_with_real_text_still_conflicts_with_a_different_loser_block():
    primary = {"description": "Mine.", "description_source_url": "https://a.example/x"}
    out = union_fields(
        primary,
        {"description": "Theirs.", "description_source_url": "https://b.example/y"},
        "places",
    )
    assert out == ["description"] and primary["description"] == "Mine."

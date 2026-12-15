"""Repair of the removed source-book nationality prior (owner 2026-12-03).

Groups in three US Army volumes were stamped nationality USA (provenance ``source_book_hint``)
when their text gave none, and then enriched under "<name> (United States)". The repair drops
the prior, the enrichment looked up under it and the fields it filled, so Grok judges the unit
from its text and it is enriched again.
"""

from __future__ import annotations

import json

from src.extraction import enrich_groups as eg


def _hinted(**over):
    enrich = {
        "nationality": "USA",
        "description": "A US division",
        "unit_type": "division",
    }
    rec = {
        "name": "116th Panzer Division",
        "nationality": "USA",
        "_provenance": {
            "nationality": {"sourced_from": "source_book_hint", "confidence": 0.6},
            "parent_organization": {"sourced_from": "original_text", "confidence": 0.8},
        },
        "enrichment_data": enrich,
        "enrichment_status": "enriched",
        "last_enrichment_search": "2026-11-01",
        "country_of_origin": "USA",
        "description": "A US division",
        "group_type": "military_unit",
        "military_hierarchy": "division",
        "alliance_membership": ["Allied Powers"],
        "parent_organization": "LVIII Panzer Corps",
    }
    rec.update(over)
    return rec


def test_the_book_prior_and_what_was_looked_up_under_it_are_dropped(caplog):
    rec = _hinted()
    with caplog.at_level("INFO"):
        assert eg.reset_book_prior(rec, "g.json") is True
    for gone in (
        "nationality",
        "enrichment_data",
        "enrichment_status",
        "last_enrichment_search",
        "country_of_origin",
        "description",
        "military_hierarchy",
        "alliance_membership",
    ):
        assert gone not in rec, gone
    assert rec["group_type"] == "military_unit"  # never undone
    assert "nationality" not in rec["_provenance"]
    assert rec["_provenance"]["parent_organization"]  # other provenance kept
    assert (
        rec["parent_organization"] == "LVIII Panzer Corps"
    )  # not the enrichment's value
    assert "groups.book_prior_reset" in caplog.text and "dropped=" in caplog.text


def test_the_alliance_the_enrichment_filled_is_dropped():
    rec = _hinted()
    assert rec["alliance_membership"] == [eg._ALLIANCE_MAP["USA"]]
    eg.reset_book_prior(rec)
    assert "alliance_membership" not in rec


def test_a_nationality_from_the_text_is_never_touched():
    rec = _hinted()
    rec["_provenance"]["nationality"]["sourced_from"] = "original_text"
    assert eg.reset_book_prior(rec) is False
    assert rec["nationality"] == "USA" and rec["enrichment_data"]


def test_a_record_without_provenance_is_never_touched():
    rec = {"name": "x", "nationality": "USA", "enrichment_data": {"nationality": "USA"}}
    assert eg.reset_book_prior(rec) is False and rec["nationality"] == "USA"


def test_an_enriched_book_prior_record_is_saved_reset_and_enriched_again(tmp_path):
    f = tmp_path / "g.json"
    f.write_text(json.dumps(_hinted()))
    loaded = eg._load_enrichable_group(f)
    assert loaded is not None  # no longer skipped as "already enriched"
    data, name = loaded
    assert name == "116th Panzer Division" and "nationality" not in data
    stored = json.loads(
        f.read_text()
    )  # saved at once: a failed enrichment leaves no USA behind
    assert "nationality" not in stored and "enrichment_data" not in stored
    assert eg._load_enrichable_group(f) is not None  # idempotent: nothing left to reset


def test_a_field_with_its_own_provenance_is_kept():
    rec = _hinted()
    rec["_provenance"]["description"] = {
        "sourced_from": "original_text",
        "confidence": 0.8,
    }
    eg.reset_book_prior(rec)
    assert rec["description"] == "A US division"


def test_a_malformed_provenance_or_nationality_never_crashes():
    from src.extraction.group_source_recheck import from_book_prior

    assert from_book_prior({"_provenance": "x"}) is False
    assert (
        from_book_prior({"_provenance": {"nationality": "source_book_hint"}}) is False
    )
    assert eg._promoted({"nationality": ["USA"]})["alliance_membership"] is None


def test_promotion_still_fills_only_empty_fields():
    rec = {
        "enrichment_data": {
            "nationality": "DEU",
            "description": "d",
            "unit_type": "division",
        },
        "description": "mine",
    }
    eg._promote_enrichment(rec)
    assert rec["country_of_origin"] == "DEU" and rec["description"] == "mine"
    assert rec["alliance_membership"] == [eg._ALLIANCE_MAP["DEU"]]

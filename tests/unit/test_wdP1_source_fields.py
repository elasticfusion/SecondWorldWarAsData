"""P1: Phase-3 per-entity source-field checks (geocode, web entries, NOAA, bibliography, map
features) shared by scripts/validate_provenance.py (per book) and scripts/validate_phase3.py.
"""

import json
from pathlib import Path

import pytest

from scripts import validate_phase3 as vp3
from scripts import validate_provenance as vp
from scripts._validate_common import Report
from src.schemas import entity_registry as er

HARD, WARN = vp.HARD, vp.WARN


def _one(gaps, level, check):
    hits = [g for g in gaps if g.level == level and g.check == check]
    assert len(hits) == 1, gaps
    return hits[0]


# --- registry wiring ----------------------------------------------------------------------------
def test_checked_entities_are_registry_entities():
    names = {s.name for s in er.ENTITY_REGISTRY}
    assert set(vp.ENTITY_GAP_CHECKS) <= names
    assert vp.WEB_ENTITIES <= names
    assert {"people", "people_groups", "places", "equipment"} <= vp.WEB_ENTITIES


# --- P3-G1 geocode ------------------------------------------------------------------------------
def test_geocoded_place_without_source_is_hard():
    g = _one(vp.geocode_gaps({"enrichment_status": "geocoded"}), HARD, "P3-G1")
    assert g.detail["field"] == "geocode_source" and g.fix


def test_geocoded_place_with_source_passes():
    rec = {"enrichment_status": "geocoded", "geocode_source": "nominatim"}
    assert vp.geocode_gaps(rec) == []


def test_unsourced_coordinate_guess_warns():
    rec = {
        "coordinates": {"latitude": 49.3, "longitude": -1.2, "precision": "approximate"}
    }
    _one(vp.geocode_gaps(rec), WARN, "P3-G1")


def test_stated_exact_coordinates_and_no_coordinates_pass():
    exact = {"coordinates": {"latitude": 49.3, "longitude": -1.2, "precision": "exact"}}
    assert vp.geocode_gaps(exact) == []
    assert vp.geocode_gaps({"enrichment_status": "not_found"}) == []


# --- P3-W1 web entries --------------------------------------------------------------------------
_GOOD_PHOTO = {
    "url": "https://x/p.jpg",
    "source": "openserp",
    "candidate_source": "openserp",
    "candidate_added_at": "2026-01-01T00:00:00+00:00",
    "copyright_status": "assumed_public_domain",
}


def test_complete_openserp_photo_passes():
    assert vp.web_gaps({"images": [_GOOD_PHOTO]}) == []


@pytest.mark.parametrize(
    "drop,word",
    [("candidate_added_at", "capture date"), ("copyright_status", "licence")],
)
def test_openserp_photo_missing_capture_or_licence_is_hard(drop, word):
    photo = {k: v for k, v in _GOOD_PHOTO.items() if k != drop}
    g = _one(vp.web_gaps({"images": [photo]}), HARD, "P3-W1")
    assert word in g.reason and g.detail["list"] == "images"


def test_entry_without_url_is_hard_even_for_web_results():
    g = _one(
        vp.web_gaps({"web_results": [{"title": "t", "retrieved_at": "x"}]}),
        HARD,
        "P3-W1",
    )
    assert g.detail["missing"] == {"url": 1}


def test_older_entries_warn_not_fail():
    rec = {
        "images": [
            {"url": "https://x/w.jpg", "source": "wikipedia"},
            "https://x/old.jpg",
        ],
        "web_results": [{"url": "https://x/page"}],
    }
    gaps = vp.web_gaps(rec)
    assert {g.level for g in gaps} == {WARN}
    assert {g.detail["list"] for g in gaps} == {"images", "web_results"}


def test_wikipedia_image_with_license_passes_and_own_document_image_is_skipped():
    rec = {
        "images": [
            {"url": "https://x/w.jpg", "source": "wikipedia", "license": "CC-BY"},
            {"url": "u", "source": "document:Book", "SourceSectionID": "x"},
        ]
    }
    assert vp.web_gaps(rec) == []


# --- P3-N1 NOAA ---------------------------------------------------------------------------------
_PINNED = {
    "station_id": "USW1",
    "source": "noaa_ghcnd_pinned",
    "source_url": "https://noaa/2020.csv.gz",
    "ghcnd_version": "2024-01-01",
    "pinned_key": "k",
}


def test_pinned_noaa_complete_passes_and_absent_is_ignored():
    assert vp.noaa_gaps({"noaa_observed": _PINNED}) == []
    assert vp.noaa_gaps({"noaa_observed": None}) == []
    assert vp.noaa_gaps({}) == []


def test_pinned_noaa_without_version_is_hard_and_names_the_field():
    obs = {k: v for k, v in _PINNED.items() if k != "ghcnd_version"}
    g = _one(vp.noaa_gaps({"noaa_observed": obs}), HARD, "P3-N1")
    assert g.detail["missing"] == ["ghcnd_version"]


def test_noaa_without_station_is_hard():
    obs = {"source": "noaa_cdo", "source_url": "https://x"}
    g = _one(vp.noaa_gaps({"noaa_observed": obs}), HARD, "P3-N1")
    assert "station_id" in g.detail["missing"]


def test_live_cdo_noaa_warns_unpinned():
    obs = {"station_id": "S", "source": "noaa_cdo", "source_url": "https://x"}
    _one(vp.noaa_gaps({"noaa_observed": obs}), WARN, "P3-N1")


# --- P3-S1 bibliography -------------------------------------------------------------------------
def test_resolved_with_search_source_passes_and_unresolved_is_ignored():
    assert (
        vp.bibliography_gaps({"search_status": "resolved", "search_source": "x"}) == []
    )
    assert vp.bibliography_gaps({"search_status": "unresolved"}) == []


def test_resolved_with_nothing_to_attribute_is_hard():
    _one(vp.bibliography_gaps({"search_status": "resolved"}), HARD, "P3-S1")
    _one(
        vp.bibliography_gaps({"search_status": "resolved", "search_source": ""}),
        HARD,
        "P3-S1",
    )


def test_resolved_with_only_a_copy_warns():
    rec = {"search_status": "resolved", "resource_urls": ["https://x/b.pdf"]}
    _one(vp.bibliography_gaps(rec), WARN, "P3-S1")
    rec = {"search_status": "resolved", "download_path": "output/held/b.pdf"}
    _one(vp.bibliography_gaps(rec), WARN, "P3-S1")


# --- P3-M1 map features -------------------------------------------------------------------------
_FC = {
    "MapID": "01HX7YZABCDEFGHJKMNPQRSTVW",
    "provenance": {
        "model": "grok",
        "request_ids": ["r1"],
        "image_url": "https://x/m.png",
    },
}


def test_complete_map_features_pass():
    assert vp.map_feature_gaps(_FC) == []


def test_map_features_without_provenance_is_hard():
    g = _one(vp.map_feature_gaps({"MapID": _FC["MapID"]}), HARD, "P3-M1")
    assert g.detail["missing"] == ["provenance"]


def test_map_features_without_mapid_or_model_is_hard():
    fc = {"provenance": {"request_ids": ["r"], "image_url": "u"}}
    g = _one(vp.map_feature_gaps(fc), HARD, "P3-M1")
    assert g.detail["missing"] == ["MapID", "model"]


def test_map_features_without_request_ids_or_image_url_warn():
    fc = {"MapID": "m", "provenance": {"model": "grok"}}
    g = _one(vp.map_feature_gaps(fc), WARN, "P3-M1")
    assert g.detail["missing"] == ["request_ids", "image_url"]


# --- the per-book gate --------------------------------------------------------------------------
def _w(p: Path, body):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(body), encoding="utf-8")


def test_check_map_features_scopes_to_the_book(tmp_path):
    _w(tmp_path / "maps" / "mine.json", {"MapID": "mine", "source_book": "B1"})
    _w(tmp_path / "maps" / "other.json", {"MapID": "other", "source_book": "B2"})
    _w(tmp_path / "map_features" / "mine.json", {"MapID": "mine"})  # no provenance
    _w(tmp_path / "map_features" / "other.json", {"MapID": "other"})
    _w(
        tmp_path / "map_features" / "named.json",
        {"MapID": "named", "provenance": {"found_in": "B1"}},  # no model
    )
    f = vp.Findings("B1", "3")
    vp.check_map_features(f, tmp_path, "B1")
    wheres = sorted(i["where"] for i in f.items if i["level"] == HARD)
    assert wheres == ["map_features/mine.json", "map_features/named.json"]
    assert f.checked["P3-M1"] == 2
    assert all("fix" in i for i in f.items)


def test_check_source_fields_records_findings_with_fix_and_counts():
    f = vp.Findings("B", "3")
    vp.check_source_fields(
        f, "places/p.json", "places", {"enrichment_status": "geocoded"}
    )
    vp.check_source_fields(f, "places/q.json", "places", {})
    assert f.checked["P3-G1"] == 2 and f.failed["P3-G1"] == 1
    item = f.items[0]
    assert item["where"] == "places/p.json" and item["fix"] and not f.ok


def test_phase3_record_runs_the_source_checks_for_a_book_mention():
    book = vp.Book(slug="B")
    book.chapters = {"E1": object()}
    f = vp.Findings("B", "3")
    rec = {
        "enrichment_status": "geocoded",
        "event_mentions": [{"EventID": "E1"}],
    }
    vp._phase3_record(f, book, "places", "p.json", rec, set())
    assert f.failed["P3-G1"] == 1


# --- the corpus gate (validate_phase3) ----------------------------------------------------------
def test_phase3_gate_fails_hard_gaps_and_warns_soft_ones(tmp_path):
    _w(tmp_path / "places" / "a.json", {"enrichment_status": "geocoded"})
    _w(
        tmp_path / "weather" / "w.json",
        {"noaa_observed": {"station_id": "S", "source": "noaa_cdo", "source_url": "u"}},
    )
    rep = Report()
    rep.root = tmp_path
    vp3.check_source_fields(tmp_path, rep)
    assert any(
        x.startswith("[P3-G1] places/a.json") and "fix:" in x for x in rep.failures
    )
    assert any(x.startswith("[P3-N1]") and "1 records" in x for x in rep.warnings)
    assert not any("P3-N1" in x for x in rep.failures)
    assert rep.record_failures["places/a.json"]


def test_phase3_gate_clean_corpus_has_no_findings(tmp_path):
    _w(
        tmp_path / "places" / "a.json",
        {"enrichment_status": "geocoded", "geocode_source": "nominatim"},
    )
    rep = Report()
    rep.root = tmp_path
    vp3.check_source_fields(tmp_path, rep)
    assert rep.failures == [] and rep.warnings == []

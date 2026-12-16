"""Q3 regression: Phase-3 weather (NOAA) + bibliography enrichment now persist via the central
write-guard (write_json_with_lock), so a schema-invalid enriched record is BLOCKED + recorded —
not silently raw-written (the pre-fix bypass at noaa_weather.py:327 / supplemental_advanced.py:348).
"""

import json
from pathlib import Path
from unittest import mock


def _item(provider="noaa_cdo"):
    return {
        "provider": provider,
        "status": "ok",
        "date": "1944-12-16",
        "fetched_at": "2026-12-16T00:00:00+00:00",
        "query": {},
    }


def test_observations_route_through_write_guard(tmp_path, monkeypatch):
    from src.enrichment import weather_observations as wo
    from tests.weather_fixtures import weather_record

    wf = tmp_path / "w.json"
    wf.write_text(json.dumps(weather_record()))
    calls = {}

    def _guard(f, before, after, scope):
        calls["after"] = after
        return True

    monkeypatch.setattr("src.utils.record_delta.persist_delta", _guard)
    assert wo._write(wf, [_item()]) is True
    # routed through the locked delta writer (and so the guard), carrying the observation
    assert [i["provider"] for i in calls["after"]["observations"]] == ["noaa_cdo"]
    assert calls["after"]["source_type"] == "hybrid"  # narrative + provider data


def test_blocked_observation_write_returns_false(tmp_path, monkeypatch):
    from src.enrichment import weather_observations as wo
    from tests.weather_fixtures import weather_record

    wf = tmp_path / "w.json"
    wf.write_text(json.dumps(weather_record()))
    monkeypatch.setattr(
        "src.utils.record_delta.persist_delta", lambda f, before, after, scope: False
    )
    assert wo._write(wf, [_item()]) is False  # blocked -> not written


def test_bibliography_save_routes_through_guard(tmp_path, monkeypatch):
    import src.extraction.supplemental_advanced as S

    calls = {}

    def _guard(f, data, entity=None):
        calls["entity"] = entity
        return True

    monkeypatch.setattr("src.utils.file_lock.write_json_with_lock", _guard)
    ok = S._save_enriched_data(
        tmp_path / "bib.json",
        {"BibliographyID": "x", "title": "T"},
        1,
        entity="bibliography",
    )
    assert ok is True and calls["entity"] == "bibliography"


def test_supplemental_container_still_raw_write(tmp_path):
    """entity=None path stays a raw write (the supplemental container is not a schema entity)."""
    import src.extraction.supplemental_advanced as S

    f = tmp_path / "supp.json"
    assert S._save_enriched_data(f, {"Supplemental_Material": []}, 1) is True
    assert f.exists()  # written raw, no guard

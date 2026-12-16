"""TODO B 1918 - Phase 3 provenance: weather noaa_observed, OpenSERP web_results / images and map
features. (1) every record the WRITER builds passes the Phase-3 source-field checkers (the same
``record_gaps`` the gate uses): nothing written lacks its provenance; (2) the gate
(validate_phase3.check_source_fields) fails a record that lacks it, per entity, naming the check.
"""

import json
import os
from pathlib import Path

os.environ.setdefault("S3_BUCKET", "test-bucket")

import pytest

from scripts import validate_provenance as vp
from scripts.validate_phase2 import Report
from scripts.validate_phase3 import check_source_fields
from src.enrichment import ghcnd, openserp_enrichment as oe, web_photos
from src.extraction import map_features


# ---- the writers' output carries the provenance -------------------------------------------
def test_ghcnd_noaa_observed_names_station_source_url_and_pinned_version():
    stations = {"USW00014739": (42.36, -71.01, "BOSTON")}
    obs = ghcnd.build_observed(
        {"TMAX": [("USW00014739", 21.0)]},
        stations,
        42.36,
        -71.0,
        "1944-06-06",
        "2024-01-01",
        max_km=50,
    )
    assert obs is not None
    for k in ("station_id", "source", "source_url", "ghcnd_version", "pinned_key"):
        assert obs.get(k), k
    assert obs["source_url"].endswith("1944.csv.gz")
    assert vp.noaa_gaps({"noaa_observed": obs}) == []


def test_openserp_photo_entry_has_url_capture_date_and_licence(monkeypatch):
    from src.utils import find_pages

    monkeypatch.setattr(
        find_pages,
        "keep_photo",
        lambda body, ext: {
            "photo_kept": True,
            "sha256": "sha256:" + "ab" * 32,
            "local_path": "output/photos/files/" + "ab" * 32 + ".jpg",
        },
    )
    entry = web_photos._accepted(
        {"url": "https://x.test/a.jpg", "page_url": "https://x.test/p"},
        b"img",
        "jpg",
        "phash",
        {"caption": "c"},
        {"reason": "ok", "period_photo": "yes"},
        web_photos.Subject("equipment#01HEQPMNT00000000000000000", "t", "s", "w"),
    )
    assert entry["url"] and entry["candidate_added_at"] and entry["copyright_status"]
    assert vp.web_gaps({"images": [entry]}) == []


def test_openserp_web_result_has_url_and_capture_date(monkeypatch):
    from src.utils import find_pages

    monkeypatch.setattr(oe, "_url_verdict_cached", lambda url: None)
    monkeypatch.setattr(oe, "_verify_result", lambda *a, **k: True)
    monkeypatch.setattr(
        oe, "_summarize_url_page", lambda url, ctx, gc, provenance=None: "A summary."
    )
    monkeypatch.setattr(oe, "_cache_url_verdict", lambda *a, **k: None)
    monkeypatch.setattr(oe, "_take_reliability", lambda prov: {})
    monkeypatch.setattr(
        find_pages, "keep", lambda *a, **k: {"page_kept": True, "page_sha256": "x"}
    )
    monkeypatch.setattr(oe, "_with_document", lambda result, html: result)
    result = oe.process_positive_url(
        "https://x.test/page", "T", "snip", "ctx", object(), entity_key="k"
    )
    assert result and result["url"] == "https://x.test/page"
    assert result["fetched_at"]
    assert vp.web_gaps({"web_results": [result]}) == []


def test_map_feature_collection_carries_map_id_and_read_provenance():
    read = map_features.Read(
        legend={"map_number": "1", "title": "t"},
        tiles=[],
        request_ids=["req-1"],
        model="grok-x",
    )
    fc = map_features.to_feature_collection(
        "01HX1MGZZZZZZZZZZZZZZZZZZZ",
        read,
        image_url="https://x.test/m.png",
        found_in="Book",
    )
    prov = fc["provenance"]
    assert fc["MapID"] == "01HX1MGZZZZZZZZZZZZZZZZZZZ"
    assert (prov["model"], prov["request_ids"], prov["image_url"]) == (
        "grok-x",
        ["req-1"],
        "https://x.test/m.png",
    )
    assert prov["read_at"]
    assert vp.map_feature_gaps(fc) == []


# ---- the gate fails a record without it ---------------------------------------------------
def _w(root: Path, rel: str, body: dict) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(body))


@pytest.mark.parametrize(
    "rel,body,check",
    [
        (
            "output/weather/w.json",
            {"noaa_observed": {"source": "ghcnd", "station_id": "S"}},
            "P3-N1",
        ),
        (
            "output/places/p.json",
            {"web_results": [{"title": "t", "source": "openserp"}]},
            "P3-W1",
        ),
        (
            "output/places/p.json",
            {
                "images": [
                    {
                        "url": "https://x.test/a.jpg",
                        "source": "openserp",
                        "candidate_source": "openserp",
                    }
                ]
            },
            "P3-W1",
        ),
        (
            "output/map_features/m.json",
            {"type": "FeatureCollection", "features": []},
            "P3-M1",
        ),
    ],
)
def test_gate_fails_a_record_missing_its_provenance(tmp_path, rel, body, check):
    vp.web_entities.cache_clear()
    rep = Report()
    _w(tmp_path, rel, body)
    check_source_fields(tmp_path / "output", rep)
    assert any(check in f for f in rep.failures), (rep.failures, rep.warnings)

"""TODO 4897: what a map shows is kept in files the Phase 3 sync uploads.

The old recycle wrote ``contentrepository/map-<id>/`` on the container, which no sync uploaded.
Now the answer sits on the Map record under ``output/maps/``, and the final sync uploads that
directory.
"""

import importlib.util
import json
import os

os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.extraction.map_link_source as MLS  # noqa: E402
from src.schemas.entity_registry import PHASE23_ENTITY_DIRS  # noqa: E402

URL = "https://www.ibiblio.org/x/maps/VIII.jpg"


class _Grok:
    def extract_json_with_image(self, **k):
        return {
            "is_relevant": True,
            "depicted": {"units": ["101st Airborne"], "legibility_confidence": 0.9},
        }

    def vision_request_id(self, prompt, image_url, kind):
        return "abcdef0123456789"

    def _get_model(self, kind):
        return "grok-test"


def test_the_map_recycle_is_gone():
    assert importlib.util.find_spec("src.extraction.map_source_adapter") is None


def test_maps_and_map_features_are_synced_entity_dirs():
    assert "maps" in PHASE23_ENTITY_DIRS and "map_features" in PHASE23_ENTITY_DIRS
    import ecs_entrypoint as ep

    assert "maps" in ep._PHASE23_ENTITY_DIRS


def test_the_answer_is_written_under_output_and_nothing_under_contentrepository(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(MLS, "_ssrf_safe_image_url", lambda u: u)
    import src.extraction.search_external_maps as SEM

    monkeypatch.setattr(SEM, "_build_verification_prompt", lambda *a, **k: "PROMPT")
    workdir = tmp_path
    maps_dir = workdir / "output" / "maps"
    docs = [{"book": "B", "maps": [{"url": URL, "map_id": "VIII", "description": "m"}]}]
    MLS.persist_map_entities(docs, maps_dir, download=False)
    assert MLS.read_in_doc_maps(docs, _Grok(), maps_dir)["read"] == 1

    files = [f for f in maps_dir.glob("*.json") if f.name != "index.json"]
    assert len(files) == 1
    rec = json.loads(files[0].read_text())
    assert rec["depicted"]["units"] == ["101st Airborne"]
    assert rec["depicted_provenance"]["verdict"] == "depicted"
    assert rec["depicted_provenance"]["found_in"] == "B"
    # no "book" written for Phase 1 to pick up, and nothing outside output/
    assert not list(workdir.rglob("map-*"))
    assert not (workdir / "contentrepository").exists()
    assert {
        p.relative_to(workdir).parts[0] for p in workdir.rglob("*") if p.is_file()
    } == {"output"}


def test_final_sync_uploads_the_maps_directory(tmp_path, monkeypatch):
    import ecs_entrypoint as ep

    maps = tmp_path / "output" / "maps"
    maps.mkdir(parents=True)
    (maps / "m.json").write_text("{}")
    uploaded = []

    def _fake_sync_up(local_dir, prefix, skip_keys=None, **k):
        uploaded.append((local_dir, prefix))
        return 1, [f"{prefix}/m.json"]

    monkeypatch.setattr(ep, "WORKDIR", tmp_path)
    monkeypatch.setattr(ep, "s3_sync_up", _fake_sync_up)
    monkeypatch.setattr(ep, "_unchanged_downloads", lambda *a, **k: set())
    monkeypatch.setattr(ep, "_removed_downloads", lambda *a, **k: set())
    monkeypatch.setattr(ep, "_sync_diagnostics_cache", lambda: None)
    monkeypatch.setattr(ep, "_upload_merge_backups", lambda: True)
    monkeypatch.setattr(ep, "_delete_unless_deferred", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_write_manifest", lambda keys: None)

    ep._final_sync_phase23("phase3_enrich_data.py")
    assert (maps, "output/maps") in uploaded

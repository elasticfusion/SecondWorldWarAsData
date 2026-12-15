"""TODO 4965: a Phase 3 re-run over an already-processed book issues ZERO new map Grok calls.

Each step is driven twice over the same records with a fake Grok that counts calls: the first
pass must ask (so the count is meaningful), the second must not.
"""

import json
from types import SimpleNamespace

from PIL import Image

import src.extraction.image_map_vision as imv
import src.extraction.map_features as mf
import src.extraction.map_link_source as MLS
from src.extraction import map_depicted

URL = "https://www.ibiblio.org/x/maps/VIII.jpg"
MAP_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


class CountingGrok:
    """Counts every kind of vision call (URL, base64) the three map steps can make."""

    def __init__(self):
        self.vision_calls = 0
        self.base64_calls = 0

    @property
    def total(self):
        return self.vision_calls + self.base64_calls

    def extract_json_with_image(self, **k):
        self.vision_calls += 1
        return {
            "is_relevant": True,
            "depicted": {"units": ["101st Airborne"], "legibility_confidence": 0.9},
        }

    def extract_json_with_image_base64(self, prompt, image_base64, cache_type, **k):
        self.base64_calls += 1
        if cache_type == mf.KIND_LEGEND:
            return {
                "map_number": "MAP III",
                "title": "T",
                "title_en": None,
                "legend": [],
                "elevation_scale": None,
                "distance_scale": None,
            }
        return {
            "places": [{"label": "Stavelot", "name_en": None}],
            "units": [],
            "lines": [],
        }

    def vision_request_id(self, prompt, image_url, kind):
        return "abcdef0123456789"

    def vision_base64_request_id(self, prompt, data, kind, system_prompt=None):
        return f"rid-{kind}"

    def _get_model(self, kind):
        return "grok-test"


def test_in_doc_map_vision_second_pass_makes_zero_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(MLS, "_ssrf_safe_image_url", lambda u: u)
    import src.extraction.search_external_maps as SEM

    monkeypatch.setattr(SEM, "_build_verification_prompt", lambda *a, **k: "PROMPT")
    maps_dir = tmp_path / "maps"
    docs = [
        {
            "book": "XChannel",
            "chapter_title": "c",
            "maps": [{"url": URL, "map_id": "VIII", "description": "Map VIII"}],
        }
    ]
    MLS.persist_map_entities(docs, maps_dir, download=False)
    grok = CountingGrok()

    first = MLS.read_in_doc_maps(docs, grok, maps_dir)
    assert first["read"] == 1 and grok.total == 1
    rec_file = next(f for f in maps_dir.glob("*.json") if f.name != "index.json")
    assert map_depicted.was_read(json.loads(rec_file.read_text()))

    # the re-run: records are re-persisted (as Phase 3 does) and read again
    MLS.persist_map_entities(docs, maps_dir, download=False)
    before = grok.total
    second = MLS.read_in_doc_maps(docs, grok, maps_dir)
    assert grok.total == before  # ZERO new Grok calls
    assert second["read"] == 0 and second["already"] == 1


def test_not_relevant_verdict_is_also_never_asked_again(tmp_path, monkeypatch):
    """``was_read`` holds for either verdict: a not-a-map answer is not re-bought either."""
    monkeypatch.setattr(MLS, "_ssrf_safe_image_url", lambda u: u)
    import src.extraction.search_external_maps as SEM

    monkeypatch.setattr(SEM, "_build_verification_prompt", lambda *a, **k: "PROMPT")
    maps_dir = tmp_path / "maps"
    docs = [{"book": "B", "maps": [{"url": URL, "map_id": "VIII", "description": "x"}]}]
    MLS.persist_map_entities(docs, maps_dir, download=False)
    grok = CountingGrok()
    grok.extract_json_with_image = lambda **k: (
        setattr(grok, "vision_calls", grok.vision_calls + 1) or {"is_relevant": False}
    )
    MLS.read_in_doc_maps(docs, grok, maps_dir)
    assert grok.vision_calls == 1
    rec_file = next(f for f in maps_dir.glob("*.json") if f.name != "index.json")
    assert (
        json.loads(rec_file.read_text())["depicted_provenance"]["verdict"]
        == map_depicted.NOT_RELEVANT
    )
    MLS.read_in_doc_maps(docs, grok, maps_dir)
    assert grok.vision_calls == 1


def test_image_map_vision_second_pass_makes_zero_calls(tmp_path, monkeypatch):
    images = tmp_path / "images"
    images.mkdir()
    rec = {
        "ImageID": MAP_ID,
        "image_title": "Figure 1",
        "url": "https://example.org/fig/f1.jpg",
        "source": "Original book illustration - B",
        "map_check": "pending_vision",
        "is_map": None,
        "description": "",
    }
    f = images / f"{MAP_ID}.json"
    f.write_text(json.dumps(rec))
    calls = {"n": 0}

    def _vision(body, ctx, client):
        calls["n"] += 1
        return True, SimpleNamespace(classification="map", description="a map")

    monkeypatch.setattr(imv, "_image_bytes", lambda r, root: b"img")
    monkeypatch.setattr(imv, "vision_is_map", _vision)

    first = imv.resolve_pending(tmp_path, object(), download=False)
    assert first["map"] == 1 and calls["n"] == 1
    saved = json.loads(f.read_text())
    assert saved["map_check"] == "map" and saved["map_vision_checked_at"]

    second = imv.resolve_pending(tmp_path, object(), download=False)
    assert calls["n"] == 1  # ZERO new vision calls
    assert second["pending"] == 0

    # a NOT-a-map verdict is persisted too and is not re-asked
    f.write_text(json.dumps({**rec, "map_check": "pending_vision"}))
    monkeypatch.setattr(
        imv,
        "vision_is_map",
        lambda b, c, g: calls.__setitem__("n", calls["n"] + 1)
        or (False, SimpleNamespace(classification="photograph", description="p")),
    )
    imv.resolve_pending(tmp_path, object(), download=False)
    after_not_map = calls["n"]
    imv.resolve_pending(tmp_path, object(), download=False)
    assert calls["n"] == after_not_map
    assert json.loads(f.read_text())["map_check"] == "not_map"


def test_map_features_second_pass_makes_zero_calls(tmp_path):
    out = tmp_path / "output"
    (out / "maps" / "files").mkdir(parents=True)
    for d in ("places", "people_groups", "dates"):
        (out / d).mkdir()
    Image.new("RGB", (800, 600), "white").save(out / "maps" / "files" / "m3.jpg")
    rec = {
        "MapID": MAP_ID,
        "map_title": "Map III",
        "source_book": "Book",
        "source_url": "http://x/m3.jpg",
        "local_image_path": "output/maps/files/m3.jpg",
        "depicted_provenance": {"verdict": "depicted", "kind": "k", "checked_at": "t"},
        "depicted": {"legibility_confidence": 0.9},
    }
    (out / "maps" / f"{MAP_ID}.json").write_text(json.dumps(rec))
    cfg = {"map_features": {"enabled": True}}
    grok = CountingGrok()

    first = mf.read_pending_maps(out, grok, cfg)
    assert first["read"] == 1 and grok.base64_calls >= 2  # legend + tile(s)
    calls_after_first = grok.total

    second = mf.read_pending_maps(out, grok, cfg)
    assert grok.total == calls_after_first  # ZERO new calls
    assert second["maps"] == 0 and second["read"] == 0


def test_a_book_reprocessed_end_to_end_counts_zero_on_the_second_run(
    tmp_path, monkeypatch
):
    """All three steps over the same tree, twice: only the first run spends."""
    monkeypatch.setattr(MLS, "_ssrf_safe_image_url", lambda u: u)
    import src.extraction.search_external_maps as SEM

    monkeypatch.setattr(SEM, "_build_verification_prompt", lambda *a, **k: "PROMPT")
    out = tmp_path / "output"
    maps_dir = out / "maps"
    (out / "images").mkdir(parents=True)
    docs = [{"book": "B", "maps": [{"url": URL, "map_id": "VIII", "description": "m"}]}]
    grok = CountingGrok()
    vision = {"n": 0}
    monkeypatch.setattr(imv, "_image_bytes", lambda r, root: b"img")
    monkeypatch.setattr(
        imv,
        "vision_is_map",
        lambda b, c, g: vision.__setitem__("n", vision["n"] + 1)
        or (True, SimpleNamespace(classification="map", description="d")),
    )
    (out / "images" / f"{MAP_ID}.json").write_text(
        json.dumps(
            {
                "ImageID": MAP_ID,
                "image_title": "F",
                "url": "https://example.org/fig/f9.jpg",
                "map_check": "pending_vision",
                "is_map": None,
            }
        )
    )

    def run():
        MLS.persist_map_entities(docs, maps_dir, download=False)
        imv.resolve_pending(out, grok, download=False)
        MLS.read_in_doc_maps(docs, grok, maps_dir)
        mf.read_pending_maps(out, grok, {"map_features": {"enabled": True}})
        return grok.total + vision["n"]

    first = run()
    assert first >= 2
    assert run() == first  # the second run adds nothing

"""Backlog batch D (G1): licence verdict, map vision, images, captioner, geocoders, geo helpers."""

import json
import math
from pathlib import Path

import pytest
import yaml

from src.extraction import enrich_places as ep
from src.extraction import image_captioner as ic
from src.extraction import image_map_vision as imv
from src.extraction import images as images_mod
from src.extraction import openserp_maps as om
from src.enrichment import elevation_verify as ev
from src.enrichment import nominatim_geocode as ng
from src.enrichment import places_grok_geocode as pg
from src.utils import geo, geocode_context

ROOT = Path(__file__).resolve().parents[1]


def _collect(monkeypatch, module, name="observe_warn_counted"):
    seen = []
    monkeypatch.setattr(module, name, lambda *a, **k: seen.append((a, k)))
    return seen


# --- 909 / 913: the real prompt schema example through _analyze_license_with_grok -------------
class _Grok:
    def __init__(self, answer):
        self.answer = answer

    def extract_json(self, **_k):
        return self.answer


def _schema_example():
    return json.loads(
        yaml.safe_load((ROOT / "prompts/license_check.yaml").read_text())["schema"]
    )


def test_prompt_schema_example_is_read_as_allowed():
    verdict = om._analyze_license_with_grok(
        "x.org", "https://x.org/t", "t" * 80, _Grok(_schema_example())
    )
    assert verdict["allowed"] is True and verdict["license"] == "Public Domain"


@pytest.mark.parametrize("lic", ["Unknown", "All Rights Reserved", " unknown "])
def test_allowed_with_a_non_free_licence_fails_closed(lic):
    answer = {**_schema_example(), "license": lic}
    verdict = om._analyze_license_with_grok(
        "x.org", "https://x.org/t", "t" * 80, _Grok(answer)
    )
    assert verdict["allowed"] is False


# --- 1212: the free duplicate check runs before the paid vision / licence calls ------------------
def test_duplicate_is_checked_before_paid_verification(monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(
        om, "_check_duplicate_map", lambda u, d: order.append("dup") or True
    )
    monkeypatch.setattr(
        om, "_verify_map_relevance", lambda **k: order.append("vision") or None
    )
    res = om._judge({"url": "https://x.org/m", "title": "T"}, "P", None, "", None, 1, 1, tmp_path)  # fmt: skip
    assert res is None and order == ["dup"]


# --- 1208: a verdict survives an exception; a rejected URL is terminal ---------------------------
def test_unusable_url_goes_to_needs_review(tmp_path):
    rec = {"map_check": "map", "is_map": True, "url": "javascript:alert(1)"}
    assert imv._resolve_one(rec, tmp_path, None, False) == "needs_human"
    assert rec["needs_review"] is True


def test_a_pending_image_handed_to_a_person_is_not_resolved_again():
    pending = imv.MAP_CHECK_PENDING
    assert imv._needs_resolution({"map_check": pending}) is True
    handed = {"map_check": pending, "map_vision_needs_human": True}
    assert imv._needs_resolution(handed) is False


def test_verdict_is_saved_when_persisting_the_map_raises(monkeypatch, tmp_path):
    f = tmp_path / "images" / "a.json"
    f.parent.mkdir()
    rec = {
        "ImageID": "a",
        "map_check": imv.MAP_CHECK_PENDING,
        "url": "https://x.org/i.png",
    }
    f.write_text(json.dumps(rec))

    def boom(r, *_a):
        r["is_map"] = True
        r["map_vision_checked_at"] = "now"
        raise RuntimeError("write")

    monkeypatch.setattr(imv, "_resolve_one", boom)
    saved = []
    import src.utils.record_delta as rd

    monkeypatch.setattr(rd, "persist_delta", lambda path, before, after, scope: saved.append(after) or True)  # fmt: skip
    monkeypatch.setattr("src.utils.entity_records.is_record_file", lambda p: True)
    monkeypatch.setattr("src.utils.entity_records.load_record", lambda p, s: dict(rec))
    assert imv._resolve_file(f, tmp_path, None, False) == "undecided"
    assert saved and saved[0]["is_map"] is True


# --- 1443: url-less images are deduped; a captioner init failure is an error ------------------
def test_no_url_key_is_stable_and_distinguishes():
    a = {"source": "document:b", "image_title": "T", "caption": "c", "Sub-eventID": "s"}
    assert images_mod.no_url_key(a) == images_mod.no_url_key(dict(a))
    assert images_mod.no_url_key(a) != images_mod.no_url_key({**a, "caption": "d"})


def test_url_less_image_is_written_once(tmp_path):
    rec = {"ImageID": "01" * 13, "source": "document:b", "image_title": "T", "caption": None, "url": None}  # fmt: skip
    existing: set = set()
    ctx = (tmp_path, tmp_path, {}, existing, "b")
    first = images_mod._write_image_record(dict(rec), None, ctx, "T", "")
    second = images_mod._write_image_record(dict(rec, ImageID="02" * 13), None, ctx, "T", "")  # fmt: skip
    assert second == (0, 0, 1)
    assert first[0] == 1 and images_mod.no_url_key(rec) in existing


def test_captioner_init_failure_is_an_error(monkeypatch, tmp_path):
    seen = _collect(monkeypatch, images_mod, "observe_error")
    monkeypatch.setattr("src.utils.config.load_config", lambda *a, **k: {"images": {"vision_caption": True}})  # fmt: skip

    def boom(*a, **k):
        raise RuntimeError("no key")

    monkeypatch.setattr(ic, "ImageCaptioner", boom)
    images_mod.extract_images(tmp_path, tmp_path / "p", tmp_path / "d", download=False)
    assert seen and seen[0][0][1] == "captioner_init_failed"


# --- 1444: captioner validates its answer --------------------------------------------------
class _Vision:
    def __init__(self, answer):
        self.answer = answer

    def extract_json_with_image_base64(self, **_k):
        return self.answer


@pytest.mark.parametrize("conf", [float("nan"), float("inf"), "x", None])
def test_unusable_confidence_is_never_auto_accepted(conf, monkeypatch):
    _collect(monkeypatch, ic)
    cap = ic.ImageCaptioner(_Vision({"description": "d", "classification": "map", "confidence": conf})).caption(b"x", {})  # fmt: skip
    assert cap.needs_review is True and cap.confidence == 0.0


def test_confidence_is_clamped_and_classification_validated(monkeypatch):
    _collect(monkeypatch, ic)
    ok = ic.ImageCaptioner(_Vision({"description": "d", "classification": "Photograph", "confidence": 7})).caption(b"x", {})  # fmt: skip
    assert ok.confidence == 1.0 and ok.classification == "photograph" and not ok.needs_review  # fmt: skip
    bad = ic.ImageCaptioner(_Vision({"description": "d", "classification": "banana", "confidence": 0.9})).caption(b"x", {})  # fmt: skip
    assert bad.classification == "unknown" and bad.needs_review


def test_caption_failure_names_the_image(monkeypatch):
    seen = _collect(monkeypatch, ic)

    class Boom:
        def extract_json_with_image_base64(self, **_k):
            raise RuntimeError("x")

    cap = ic.ImageCaptioner(Boom()).caption(b"x", {"image_id": "IMG1", "url": "https://x/i.png"})  # fmt: skip
    assert cap.method == "error" and seen[0][1]["image_id"] == "IMG1"


# --- 1445: a missing places directory is an error, not a silent 0 ---------------------------
def test_enrich_all_places_missing_dir_is_an_error(monkeypatch, tmp_path):
    seen = _collect(monkeypatch, ep, "observe_error")
    assert ep.enrich_all_places(tmp_path / "nope", object()) == 0
    assert seen and seen[0][0][1] == "enrich_dir_missing"


# --- 1624: nominatim ------------------------------------------------------------------------
def test_country_hint_needs_a_whole_word():
    assert ng._country_hint({"hierarchy": "North America, Indiana, USA"}) is None
    assert ng._country_hint({"hierarchy": "Asia, India"}) == "india"


def test_normalize_country_keeps_comma_names():
    assert ng._normalize_country("Korea, Republic of") == "Korea, Republic of"
    assert ng._normalize_country("België / Belgique") == "België"


def test_transient_primary_failure_skips_the_alias_loop(monkeypatch, tmp_path):
    calls = []

    def fail(query, *_a):
        calls.append(query)
        raise RuntimeError("503")

    monkeypatch.setattr(ng, "_query_nominatim", fail)
    monkeypatch.setattr(ng, "_shared_get", lambda i: None)
    monkeypatch.setattr(ng, "_shared_put", lambda *a: None)
    geocode = ng.make_nominatim_geocoder(tmp_path, session=object())
    res = geocode("Aachen", {"aliases": ["Aken", "Aix"]})
    assert res.transient and calls == ["Aachen"]


# --- 1641: elevation -----------------------------------------------------------------------
def test_stale_or_malformed_cached_elevation_is_looked_up_again(monkeypatch, tmp_path):
    cache = ev._cache_path(tmp_path, 1.0, 2.0)
    for bad in ("[]", '{"elevation": null}', '{"elevation": "x"}'):
        cache.write_text(bad)
        monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))  # fmt: skip
        seen = _collect(monkeypatch, __import__("src.utils.observe", fromlist=["x"]))
        assert ev.terrain_elevation(1.0, 2.0, tmp_path, session=object()) is None
        assert seen and seen[0][0][1] == "lookup_failed"


def test_non_numeric_response_is_not_cached(monkeypatch, tmp_path):
    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": [{"elevation": "high"}]}

    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch", lambda *a, **k: R()
    )
    monkeypatch.setattr("src.utils.observe.observe_warn_counted", lambda *a, **k: None)
    assert ev.terrain_elevation(1.0, 2.0, tmp_path, session=object()) is None
    assert not ev._cache_path(tmp_path, 1.0, 2.0).exists()


# --- 1645 / 1741: geocoder -------------------------------------------------------------------
def test_stem_name_drops_the_ulid_tail():
    assert pg._place_name({}, stem="Aachen_01HZX3Y5N8QK4M2P7R9T6V0WAB") == "Aachen"
    assert pg._place_name({}, stem="ulm") == "ulm"


def test_grok_free_text_is_scrubbed_and_capped():
    out = pg._parse_geocode_reply(json.dumps({"found": True, "latitude": 1, "longitude": 2, "confidence": 0.9, "note": "a\u202eb\n" + "x" * 500, "country": "Fr\x00ance"}))  # fmt: skip
    assert "\u202e" not in out.note and "\n" not in out.note and len(out.note) <= 200
    assert out.country == "Fr\x00ance".replace("\x00", "") or out.country.startswith(
        "Fr"
    )


def test_grok_error_text_is_capped():
    class Boom:
        def chat_completion(self, **_k):
            raise RuntimeError("e" * 900)

    res = pg.ask_geocode(Boom(), "p", "s", "grok")
    assert res.transient and len(res.note) <= 220


def test_elevation_failure_is_observed(monkeypatch, tmp_path):
    seen = _collect(monkeypatch, pg)
    monkeypatch.setattr(pg, "_ELEVATION_ENABLED", True)
    monkeypatch.setattr(pg, "_ELEVATION_CACHE_DIR", tmp_path)
    monkeypatch.setattr("src.enrichment.elevation_verify.terrain_elevation", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))  # fmt: skip
    pg._capture_elevation({}, 1.0, 2.0)
    assert seen and seen[0][0][1] == "elevation_capture_failed"


# --- 1655: geo helpers -------------------------------------------------------------------------
def test_haversine_near_antipodal_does_not_raise():
    d = geo.haversine_km(0.0, 0.0, 0.0, 180.0)
    assert d == pytest.approx(math.pi * geo.EARTH_RADIUS_KM, rel=1e-6)
    assert geo.haversine_km(10.0, 20.0, -10.0, -160.0) > 19000


def test_median_longitude_across_the_antimeridian():
    assert abs(abs(geo.median_lon([179.5, -179.5, 179.9])) - 180) < 1
    assert geo.median_lon([10.0, 12.0, 14.0]) == pytest.approx(12.0)


def test_area_and_viewbox_wrap_the_antimeridian():
    places = [
        {
            "PlaceID": "A",
            "coordinates": {"latitude": 0.0, "longitude": 179.9, "confidence": 0.9},
        },
        {
            "PlaceID": "B",
            "coordinates": {"latitude": 0.0, "longitude": -179.9, "confidence": 0.9},
        },
    ]
    area = geocode_context.area_of(places)
    assert abs(abs(area.longitude) - 180) < 1
    for corner in geocode_context.viewbox(area).split(",")[::2]:
        assert -180 <= float(corner) <= 180


def test_fargate_refresh_uses_the_utc_day(monkeypatch):
    from datetime import datetime, timezone

    from src.utils import fargate_prices as fp

    seen = {}
    monkeypatch.setattr(fp, "utc_now", lambda: datetime(2026, 1, 2, 23, 30, tzinfo=timezone.utc))  # fmt: skip

    def spot(ce, region, today):
        seen["today"] = today
        raise LookupError("stop")

    monkeypatch.setattr(fp, "spot_rates_from_ce", spot)
    with pytest.raises(LookupError):
        fp.refresh(None, None, None, "us-east-1")
    assert str(seen["today"]) == "2026-01-02"

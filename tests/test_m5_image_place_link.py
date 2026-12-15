"""M5: terrain/aerial image -> PlaceID linkage (caption-first, Grok fallback, link-existing-only)."""

import json
import pathlib
import tempfile

import ulid

import src.extraction.image_place_link as IPL


# --- classifier ---
def test_classify_caption_terrain():
    assert IPL.classify_terrain_aerial("AERIAL VIEW OF OMAHA BEACH")[0] is True
    assert IPL.classify_terrain_aerial("HEDGEROW COUNTRY. Typical terrain.")[0] is True
    assert (
        IPL.classify_terrain_aerial("ALLIED INVASION CHIEFS. General Bradley.")[0]
        is False
    )


def test_classify_grok_fallback_describes_subject():
    class Grok:
        def chat_completion(self, p):
            return "TERRAIN"

    # ambiguous caption (no keyword) -> Grok decides
    is_t, method = IPL.classify_terrain_aerial(
        "Scene near the coast.", grok_client=Grok()
    )
    assert is_t and method == "grok"

    class GrokOther:
        def chat_completion(self, p):
            return "OTHER"

    assert (
        IPL.classify_terrain_aerial("Scene near the coast.", grok_client=GrokOther())[0]
        is False
    )


def test_classify_grok_error_failsafe():
    class Boom:
        def chat_completion(self, p):
            raise RuntimeError("x")

    assert IPL.classify_terrain_aerial("Scene.", grok_client=Boom()) == (
        False,
        "grok-error",
    )


# --- place-name parser ---
def test_parse_place_names():
    assert IPL.parse_caption_place_names(
        "AERIAL VIEW OF UTAH/OMAHA BEACH, 6 June 1944."
    ) == [
        "UTAH BEACH",
        "OMAHA BEACH",
    ]
    assert IPL.parse_caption_place_names("TERRAIN ON OMAHA BEACH looking inland.") == [
        "OMAHA BEACH"
    ]
    assert IPL.parse_caption_place_names("AERIAL VIEW OF THE PORT OF CHERBOURG.") == [
        "CHERBOURG"
    ]
    assert IPL.parse_caption_place_names("HEDGEROW COUNTRY.") == []


# --- end-to-end (real guarded write, valid ULID PlaceIDs) ---
def _places(tmp_path, names):
    d = tmp_path / "places"
    d.mkdir()
    index = {}
    for i, n in enumerate(names):
        pid = str(ulid.new())
        fn = f"p{i}.json"
        (d / fn).write_text(
            json.dumps({"PlaceID": pid, "current_name": n, "aliases": []})
        )
        index[n.lower()] = fn
    (d / "index.json").write_text(json.dumps(index))
    return d


def test_link_appends_to_existing_place(tmp_path):
    d = _places(tmp_path, ["Omaha Beach"])
    docs = [
        {
            "book": "XChannel",
            "images": [
                {
                    "url": "https://ibiblio.org/x/terrain.jpg",
                    "caption": "TERRAIN ON OMAHA BEACH.",
                }
            ],
        }
    ]
    s = IPL.link_images_to_places(docs, d, grok_client=None)
    assert s["terrain"] == 1 and s["linked"] == 1 and s["unlinked"] == 0
    rec = json.loads((d / "p0.json").read_text())
    assert rec["images"][0]["url"].endswith("terrain.jpg")
    assert rec["images"][0]["source"] == "document:XChannel"


def test_link_never_creates_a_place_and_reports_it(tmp_path, monkeypatch):
    d = _places(tmp_path, ["Omaha Beach"])
    alerts = []
    monkeypatch.setattr(
        IPL, "observe_warn_counted", lambda *a, **k: alerts.append((a, k))
    )
    docs = [
        {
            "book": "X",
            "images": [
                {"url": "https://x/a.jpg", "caption": "AERIAL VIEW OF CARENTAN."},
                {"url": "https://x/b.jpg", "caption": "AERIAL VIEW OF CARENTAN."},
            ],
        }
    ]
    s = IPL.link_images_to_places(docs, d, grok_client=None)
    assert s["linked"] == 0 and s["unlinked"] == 2
    assert sorted(p.name for p in d.glob("*.json")) == ["index.json", "p0.json"]
    assert len(alerts) == 1  # one alert per run, not per image
    assert alerts[0][1]["names"] == "CARENTAN" and alerts[0][1]["distinct"] == 1


def test_alias_matches_the_existing_place_not_a_duplicate(tmp_path):
    d = _places(tmp_path, ["Omaha Beach"])
    rec = json.loads((d / "p0.json").read_text())
    rec["aliases"] = ["Easy Red"]
    (d / "p0.json").write_text(json.dumps(rec))
    docs = [
        {
            "book": "X",
            "images": [{"url": "https://x/a.jpg", "caption": "TERRAIN ON EASY RED."}],
        }
    ]
    s = IPL.link_images_to_places(docs, d, grok_client=None)
    assert s["linked"] == 1 and s["unlinked"] == 0
    assert len(list(d.glob("p*.json"))) == 1
    assert (
        json.loads((d / "p0.json").read_text())["images"][0]["url"] == "https://x/a.jpg"
    )


def test_loose_cue_words_are_not_place_cues():
    for caption in ("Troops at dawn.", "Smoke over the field.", "A view of the hills"):
        assert IPL.parse_caption_place_names(caption) == []


def test_unlinked_report_is_bounded(monkeypatch):
    alerts = []
    monkeypatch.setattr(IPL, "observe_warn_counted", lambda *a, **k: alerts.append(k))
    names = {f"Place{i}": None for i in range(IPL.MAX_REPORTED_NAMES + 10)}
    IPL._report_unlinked(names, 99)
    assert alerts[0]["names"].count(";") == IPL.MAX_REPORTED_NAMES - 1
    assert alerts[0]["truncated"] is True


def test_link_dedup_by_url(tmp_path):
    d = _places(tmp_path, ["Omaha Beach"])
    docs = [
        {
            "book": "X",
            "images": [
                {"url": "https://x/a.jpg", "caption": "TERRAIN ON OMAHA BEACH."}
            ],
        }
    ]
    IPL.link_images_to_places(docs, d, grok_client=None)
    IPL.link_images_to_places(docs, d, grok_client=None)
    rec = json.loads((d / "p0.json").read_text())
    assert len([i for i in rec["images"] if i["url"] == "https://x/a.jpg"]) == 1


def test_link_skips_non_terrain(tmp_path):
    d = _places(tmp_path, ["Omaha Beach"])
    docs = [
        {
            "book": "X",
            "images": [{"url": "https://x/p.jpg", "caption": "General Bradley at HQ."}],
        }
    ]
    s = IPL.link_images_to_places(docs, d, grok_client=None)
    assert s["linked"] == 0 and s["terrain"] == 0


def test_link_failsafe_bad_docs(tmp_path):
    d = _places(tmp_path, ["Omaha Beach"])
    s = IPL.link_images_to_places([None, {"images": "x"}, {}], d, grok_client=None)
    assert s["linked"] == 0


def test_ulid_attribution_from_source_section(tmp_path):
    """CRITICAL: the linked image carries the SourceSectionID ULID of its source_section."""
    import ulid as _ulid

    d = _places(tmp_path, ["Omaha Beach"])
    # a committed source_section for book 'XChannel' with a ULID
    sid = str(_ulid.new())
    sec = tmp_path / "source_section"
    sec.mkdir()
    (sec / f"{sid}.json").write_text(
        json.dumps({"SourceSectionID": sid, "source": {"book": "XChannel"}})
    )
    docs = [
        {
            "book": "XChannel",
            "images": [
                {"url": "https://x/t.jpg", "caption": "TERRAIN ON OMAHA BEACH."}
            ],
        }
    ]
    s = IPL.link_images_to_places(docs, d, grok_client=None)
    assert s["linked"] == 1
    rec = json.loads((d / "p0.json").read_text())
    assert (
        rec["images"][0]["SourceSectionID"] == sid
    )  # durable ULID attribution written
    assert rec["images"][0]["source"] == "document:XChannel"


def test_content_location_set_on_image_record(tmp_path):
    """Tier-1: the depicted PlaceID is written as contentLocation on the images/*.json record."""
    import json as _json

    d = _places(tmp_path, ["Omaha Beach"])
    pid = _json.loads((d / "p0.json").read_text())["PlaceID"]
    # a Phase-2 image record for the same url
    images = tmp_path / "images"
    images.mkdir()
    (images / "01HX1MGZZZZZZZZZZZZZZZZZZZ.json").write_text(
        _json.dumps(
            {"ImageID": "01HX1MGZZZZZZZZZZZZZZZZZZZ", "url": "https://x/terrain.jpg"}
        )
    )
    docs = [
        {
            "book": "X",
            "images": [
                {"url": "https://x/terrain.jpg", "caption": "TERRAIN ON OMAHA BEACH."}
            ],
        }
    ]
    IPL.link_images_to_places(docs, d, grok_client=None)
    rec = _json.loads((images / "01HX1MGZZZZZZZZZZZZZZZZZZZ.json").read_text())
    assert rec["contentLocation"]["PlaceID"] == pid
    assert rec["contentLocation"]["name"] == "OMAHA BEACH"

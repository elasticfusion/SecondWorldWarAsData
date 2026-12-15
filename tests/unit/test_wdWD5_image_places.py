"""WD5: photos link only to existing places; see also tests/test_m5_image_place_link.py."""

import json

import src.extraction.image_place_link as IPL


def test_summary_has_no_created_and_no_place_file_is_minted(tmp_path):
    d = tmp_path / "places"
    d.mkdir()
    (d / "index.json").write_text("{}")
    docs = [
        {
            "book": "B",
            "images": [{"url": "https://x/a.jpg", "caption": "TERRAIN ON NOWHERE."}],
        }
    ]
    s = IPL.link_images_to_places(docs, d, grok_client=None)
    assert "created" not in s and s["unlinked"] == 1
    assert [p.name for p in d.glob("*.json")] == ["index.json"]
    assert json.loads((d / "index.json").read_text()) == {}

"""Finding 7: source_section checked_at markers are stamped only on an answer; a refused image
write is neither counted nor registered; ImageIDs are deterministic."""

import json
from unittest.mock import patch

import src.extraction.source_section as ss
import src.extraction.source_section_articles as ssa
import src.extraction.source_section_media as ssm
from src.utils.search_cache import TRANSIENT

OP = {"name": "Battle of the Bulge", "wikipedia_title": "Battle of the Bulge"}


def _rec(**kw):
    return {
        "SourceSectionID": "01HX7YZABCDEFGHJKMNPQRSTVW",
        "EventID": "01HX7YZABCDEFGHJKMNPQRSTVX",
        "source": {"book": "bk"},
        "operation": dict(OP),
        **kw,
    }


# --- articles ---------------------------------------------------------------------------------


def test_articles_transient_does_not_stamp_or_keep_a_partial_result():
    rec = _rec()
    with (
        patch.object(
            ssa, "fetch_grokipedia_article", return_value={"source": "g", "url": "u"}
        ),
        patch.object(ssa, "fetch_wikipedia_article", return_value=TRANSIENT),
    ):
        assert ss.fetch_section_articles(rec) is False
    assert "wikipedia_checked_at" not in rec
    assert "reference_articles" not in rec


def test_articles_genuine_miss_and_hit_stamp_without_duplicates():
    rec = _rec()
    with (
        patch.object(ssa, "fetch_grokipedia_article", return_value=None),
        patch.object(ssa, "fetch_wikipedia_article", return_value=None),
    ):
        assert ss.fetch_section_articles(rec) is True
    assert rec["wikipedia_checked_at"]
    assert "reference_articles" not in rec

    rec2 = _rec(reference_articles=[{"source": "wikipedia", "url": "w"}])
    with (
        patch.object(ssa, "fetch_grokipedia_article", return_value=None),
        patch.object(
            ssa,
            "fetch_wikipedia_article",
            return_value={"source": "wikipedia", "url": "w"},
        ),
    ):
        ss.fetch_section_articles(rec2)
    assert len(rec2["reference_articles"]) == 1


# --- media ------------------------------------------------------------------------------------

GOOD = {"url": "http://x/Map.png", "license": "PD", "attribution": None}


def _run(rec, tmp_path, titles=("File:Map_offensive.png",), resolved=GOOD):
    with (
        patch.object(ssm, "_list_article_image_titles", return_value=titles),
        patch.object(ssm, "_resolve_commons_image", return_value=resolved),
        patch("src.extraction.images.register_image") as reg,
    ):
        n = ssm.fetch_section_media(rec, tmp_path, download=False)
    return n, reg


def test_media_list_transient_does_not_stamp(tmp_path):
    rec = _rec()
    n, _ = _run(rec, tmp_path, titles=None)
    assert n == 0 and "media_checked_at" not in rec


def test_media_image_transient_does_not_stamp_then_retry_stamps(tmp_path):
    rec = _rec()
    n, _ = _run(rec, tmp_path, resolved=TRANSIENT)
    assert n == 0 and "media_checked_at" not in rec
    n, _ = _run(rec, tmp_path)
    assert n == 1 and rec["media_checked_at"]


def test_media_genuine_no_images_stamps(tmp_path):
    rec = _rec()
    n, _ = _run(rec, tmp_path, titles=[])
    assert n == 0 and rec["media_checked_at"]


def test_refused_write_is_not_counted_or_registered_and_alerts(tmp_path):
    rec = _rec()
    seen = []
    with (
        patch("src.utils.file_lock.write_json_with_lock", return_value=False),
        patch(
            "src.utils.observe.observe_error",
            side_effect=lambda *a, **k: seen.append((a, k)),
        ),
    ):
        n, reg = _run(rec, tmp_path)
    assert n == 0
    reg.assert_not_called()
    assert "media_checked_at" not in rec
    assert seen[0][0][:2] == ("source_section", "media_write_refused")
    assert seen[0][1]["note"]


def test_written_image_is_registered(tmp_path):
    rec = _rec()
    n, reg = _run(rec, tmp_path)
    assert n == 1
    reg.assert_called_once()


def test_image_id_is_deterministic_and_rerun_does_not_duplicate(tmp_path):
    a = ssm.image_id("S1", "http://x/a.png")
    assert a == ssm.image_id("S1", "http://x/a.png")
    assert a != ssm.image_id("S2", "http://x/a.png")
    assert a != ssm.image_id("S1", "http://x/b.png")

    rec = _rec()
    _run(rec, tmp_path)
    rec.pop("media_checked_at")  # force a re-run
    n, reg = _run(rec, tmp_path)
    files = list((tmp_path / "images").glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text())["ImageID"] == files[0].stem
    assert n == 0  # already written: not counted again (registered again, idempotently)
    reg.assert_called_once()
    assert rec["media_checked_at"]


def test_existing_unregistered_record_is_registered_on_rerun_without_rewrite(tmp_path):
    """A crash between the write and register_image leaves the record on disk, unregistered."""
    rec = _rec()
    img_id = ssm.image_id(rec["SourceSectionID"], GOOD["url"])
    images = tmp_path / "images"
    images.mkdir()
    existing = images / f"{img_id}.json"
    existing.write_text('{"ImageID": "kept"}')
    n, reg = _run(rec, tmp_path)
    assert n == 0  # not newly written
    reg.assert_called_once_with("bk", f"{img_id}.json")
    assert existing.read_text() == '{"ImageID": "kept"}'  # untouched
    assert rec["media_checked_at"]


def test_rerun_registers_again_idempotently(tmp_path):
    rec = _rec()
    _, reg1 = _run(rec, tmp_path)
    rec.pop("media_checked_at")
    _, reg2 = _run(rec, tmp_path)
    assert reg1.call_args == reg2.call_args


def test_media_uses_the_public_image_id_helper():
    import src.utils.deterministic_ids as di

    assert ssm.image_id is di.image_id

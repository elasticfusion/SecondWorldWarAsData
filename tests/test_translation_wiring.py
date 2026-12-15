"""Tests for translation wiring across the Phase-0 tracks.

Shared adapter + per-track integration: English/disabled/error pass through
unchanged (fail-safe); non-English is translated to English before promote-to-parse.
"""

import logging
import os
from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

from src.ingestion import translation as tr

# --- shared adapter ---


def test_normalize_disabled_passthrough():
    with patch.object(tr, "translation_enabled", return_value=False):
        assert tr.normalize_markdown_to_english("Hallo Welt") == "Hallo Welt"


def test_normalize_english_passthrough():
    grok = MagicMock()
    grok.chat_completion.return_value = "English"  # detect -> English
    with patch.object(tr, "translation_enabled", return_value=True):
        out = tr.normalize_markdown_to_english("A clearly English sentence.", grok=grok)
    assert out == "A clearly English sentence."


def test_normalize_non_english_translates():
    grok = MagicMock()
    # first call = detect (German), subsequent = translate
    grok.chat_completion.side_effect = ["German", "The attack began at dawn."]
    with patch.object(tr, "translation_enabled", return_value=True):
        out = tr.normalize_markdown_to_english(
            "Der Angriff begann im Morgengrauen.", grok=grok
        )
    # the translated section carries its provenance marker (inert to the parser)
    assert out == "The attack began at dawn. <!-- translated from German by grok -->"


def test_normalize_error_raises_never_returns_foreign_text():
    grok = MagicMock()
    grok.chat_completion.side_effect = RuntimeError("grok down")
    with patch.object(tr, "translation_enabled", return_value=True):
        with pytest.raises(RuntimeError):
            tr.normalize_markdown_to_english("Der Angriff.", grok=grok)


def test_translation_is_on_by_default_and_can_be_switched_off():
    """Owner 2026-11-16: non-English documents are translated by default (English ones cost
    nothing: translation.clearly_english)."""
    with patch.dict(os.environ, {"PHASE0_TRANSLATE": ""}):
        assert tr.translation_enabled({"ingestion": {}}) is True
        assert tr.translation_enabled({}) is True
        assert tr.translation_enabled({"ingestion": {"translate": False}}) is False
    with patch.dict(os.environ, {"PHASE0_TRANSLATE": "0"}):
        assert tr.translation_enabled({"ingestion": {"translate": True}}) is False
    with patch.dict(os.environ, {"PHASE0_TRANSLATE": "1"}):
        assert tr.translation_enabled({"ingestion": {"translate": False}}) is True


# --- CONVERT track integration ---


def test_convert_translates_before_promote(monkeypatch):
    import phase0_convert as pc

    monkeypatch.setattr(pc, "BUCKET", "buck")
    s3 = MagicMock()
    monkeypatch.setattr(pc, "boto3", MagicMock(client=lambda *a, **k: s3))
    monkeypatch.setattr(
        pc, "convert_to_markdown", lambda *a, **k: "# Kapitel\n\nDeutscher Text."
    )
    # translation returns English
    monkeypatch.setattr(
        "src.ingestion.translation.normalize_markdown_to_english",
        lambda md, **k: "# Chapter\n\nEnglish text.",
    )
    with patch("src.ingestion.media_detection.detect_media_mismatch") as mm:
        mm.return_value = MagicMock(is_mismatch=False)
        pc.convert_key("contentrepository/x/book.docx")
    # the content.md written carries the ENGLISH markdown
    content_writes = [
        c
        for c in s3.put_object.call_args_list
        if c.kwargs.get("Key", "").endswith("chapter1-content.md")
    ]
    assert content_writes
    assert b"English text" in content_writes[0].kwargs["Body"]


# --- OCR-narrative integration (per-page) ---


def test_ocr_merge_translates_narrative(monkeypatch):
    import lambda_handlers.ocr_merge_handler as mh
    from tests.fake_s3 import FakeS3

    monkeypatch.setattr(mh, "BUCKET", "buck")
    s3 = FakeS3(
        {
            "ocr-output/B9/input/input.md": "# Doc\n\nDeutscher Bericht mit genug Text hier."
        }
    )
    called = {}

    def fake_norm(md, **k):
        called["per_page"] = k.get("per_page")
        return "# Doc\n\nEnglish report with enough text here."

    with (
        patch.object(mh, "_s3", return_value=s3),
        patch("src.ingestion.translation.normalize_markdown_to_english", fake_norm),
        patch("src.ingestion.review_reject.reject_to_review"),
    ):
        out = mh.merge_ocr_output("B9")
    assert out == "contentrepository/B9/chapter1/chapter1-content.md"
    assert called["per_page"] is True  # OCR uses per-page detection
    assert "English report" in s3.text(out)
    assert "Deutscher" in s3.text("ocr-output/B9/merged/raw.md")  # the raw OCR is kept


def test_video_translate_segments_preserves_structure(monkeypatch):
    import phase0_video as pv

    class Seg:
        def __init__(self, text, tc, spk):
            self.text, self.timecode, self.speaker = text, tc, spk

    segs = [
        Seg("Der Angriff.", "00:00:01-00:00:03", 0),
        Seg("", "00:00:03-00:00:04", 1),
    ]

    grok = MagicMock()
    grok.chat_completion.side_effect = ["German", "The attack."]
    with (
        patch("src.ingestion.translation.translation_enabled", return_value=True),
        patch("src.grok_client.GrokClient", return_value=grok),
        patch("src.utils.config.load_config", return_value={}),
        patch("src.utils.config.get_paths", return_value={"api_cache": "x"}),
    ):
        pv._translate_segments(segs)
    assert segs[0].text == "The attack."  # translated
    assert segs[0].timecode == "00:00:01-00:00:03"  # timecode preserved
    assert segs[0].speaker == 0  # speaker preserved
    assert segs[1].text == ""  # empty untouched


def test_video_translate_segments_english_untouched(monkeypatch):
    import phase0_video as pv

    class Seg:
        def __init__(self, text):
            self.text = text

    segs = [Seg("The attack began at dawn.")]
    grok = MagicMock()
    grok.chat_completion.return_value = "English"  # detect -> English, no translate
    with (
        patch("src.ingestion.translation.translation_enabled", return_value=True),
        patch("src.grok_client.GrokClient", return_value=grok),
        patch("src.utils.config.load_config", return_value={}),
        patch("src.utils.config.get_paths", return_value={"api_cache": "x"}),
    ):
        pv._translate_segments(segs)
    assert segs[0].text == "The attack began at dawn."  # unchanged


# --- failed translation is deferred, never promoted ---


def _rejecting(*a, **k):
    raise tr.TranslationRejected("refusal: 100-char German chunk")


def test_video_failed_translation_raises_and_leaves_segments_untouched():
    import phase0_video as pv

    class Seg:
        def __init__(self, text):
            self.text = text

    segs = [Seg("Der Angriff."), Seg("Der Rückzug.")]
    grok = MagicMock()
    with (
        patch("src.ingestion.translation.translation_enabled", return_value=True),
        patch("src.ingestion.translation.detect_language", return_value="German"),
        patch("src.ingestion.translation.translate_markdown", _rejecting),
        patch("src.grok_client.GrokClient", return_value=grok),
        patch("src.utils.config.load_config", return_value={}),
        patch("src.utils.config.get_paths", return_value={"api_cache": "x"}),
    ):
        with pytest.raises(tr.TranslationRejected):
            pv._translate_segments(segs)
    assert [s.text for s in segs] == ["Der Angriff.", "Der Rückzug."]


def test_convert_failed_translation_writes_nothing_and_alerts(monkeypatch):
    import phase0_convert as pc

    monkeypatch.setattr(pc, "BUCKET", "buck")
    s3 = MagicMock()
    monkeypatch.setattr(pc, "boto3", MagicMock(client=lambda *a, **k: s3))
    monkeypatch.setattr(
        pc, "convert_to_markdown", lambda *a, **k: "# Kapitel\n\nDeutscher Text."
    )
    monkeypatch.setattr(
        "src.ingestion.translation.normalize_markdown_to_english", _rejecting
    )
    alerts = []
    monkeypatch.setattr(
        "src.utils.observe.observe_error", lambda *a, **k: alerts.append((a, k))
    )
    with patch("src.ingestion.media_detection.detect_media_mismatch") as mm:
        mm.return_value = MagicMock(is_mismatch=False)
        assert pc.convert_key("contentrepository/x/book.docx") == ""
    assert not [
        c
        for c in s3.put_object.call_args_list
        if c.kwargs.get("Key", "").endswith("chapter1-content.md")
    ]
    assert alerts and alerts[0][1]["note"]


def test_ingest_failed_file_is_deferred_and_not_parsed(tmp_path, monkeypatch):
    import phase0_ingest as pi

    ocr = tmp_path / "book" / "ocr_output"
    ocr.mkdir(parents=True)
    bad = ocr / "bad.md"
    bad.write_text("Deutscher Text.", encoding="utf-8")
    monkeypatch.setattr(
        "src.ingestion.translation.normalize_pages_to_english", _rejecting
    )
    monkeypatch.setattr("src.grok_client.GrokClient", lambda *a, **k: MagicMock())
    deferred: list = []
    pi._translate_converted_markdown(
        tmp_path, {}, tmp_path, logging.getLogger("t"), deferred=deferred
    )
    assert deferred == [bad]
    assert bad.read_text(encoding="utf-8") == "Deutscher Text."  # untouched
    assert not (ocr / "bad.orig.md").exists()  # so the next run retries it
    alerts = []
    monkeypatch.setattr(
        "src.utils.observe.observe_error", lambda *a, **k: alerts.append((a, k))
    )
    assert pi._without_deferred([bad, ocr / "ok.md"], deferred) == [ocr / "ok.md"]
    assert alerts and "bad.md" in alerts[0][1]["files"]
    assert pi._without_deferred([bad], []) == [bad]


def test_video_detects_language_before_the_vision_spend(monkeypatch):
    """An undetectable transcript aborts process_video before roster / speaker vision work."""
    import phase0_video as pv

    class Seg:
        def __init__(self):
            self.text = "Der Angriff beginnt morgen früh, hieß es im Befehl."

    order = []
    monkeypatch.setattr(pv, "BUCKET", "buck")
    monkeypatch.setattr(pv, "boto3", MagicMock())
    monkeypatch.setattr(pv, "_load_grok_key", lambda: None)
    monkeypatch.setattr(pv, "_extract_audio", lambda *a: True)
    monkeypatch.setattr(pv, "_alert", lambda kind, msg: order.append("alert"))
    monkeypatch.setattr(pv, "_observe", lambda *a, **k: None)

    def undetected(segs):
        order.append("detect")
        raise tr.LanguageUndetected("no language")

    monkeypatch.setattr(pv, "_detect_transcript", undetected)
    monkeypatch.setattr(
        "src.ingestion.web_video.GrokTranscriber",
        lambda **k: MagicMock(transcribe=lambda wav: [Seg()]),
    )
    vision = MagicMock()
    monkeypatch.setattr("src.ingestion.video_perception.identify_speakers", vision)
    monkeypatch.setattr("src.ingestion.video_roster.build_roster", vision)
    assert pv.process_video("contentrepository/x/clip.mp4") == ""
    assert order == ["detect", "alert"]
    vision.assert_not_called()


def test_video_translate_segments_uses_predetected_language(monkeypatch):
    import phase0_video as pv

    class Seg:
        def __init__(self, text):
            self.text = text

    segs = [Seg("Der Angriff.")]
    grok = MagicMock()
    with patch(
        "src.ingestion.translation.translate_markdown", return_value="The attack."
    ) as tm:
        pv._translate_segments(segs, (grok, "German"))
    assert segs[0].text == "The attack." and tm.call_args[0][1] == "German"
    pv._translate_segments(segs, None)  # English / disabled: nothing, no detection
    assert segs[0].text == "The attack."


def test_ingest_exits_nonzero_when_files_were_deferred():
    import phase0_ingest as pi

    log = logging.getLogger("t")
    pi._exit_if_deferred([], log)  # nothing deferred: returns
    with pytest.raises(SystemExit) as exc:
        pi._exit_if_deferred([Path("bad.md")], log)
    assert exc.value.code == 1

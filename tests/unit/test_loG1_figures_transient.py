"""loG1: S3-outage deferral in section media / map-link vision, atomic figures report,
S3-key provenance, ETag-based currency, malformed stored figure guard."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.extraction import images, map_link_source, source_section_media as ssm
from src.ingestion import book_figures
from src.utils.search_cache import TRANSIENT

KEY = "contentrepository/Book/_figures/files/f1.png"


def test_section_media_defers_on_figure_outage(tmp_path, monkeypatch):
    seen = {}

    def boom(url, img_id, d, defer_transient=False):
        seen["defer"] = defer_transient
        raise images.FigureDeferred(url)

    alerts = []
    monkeypatch.setattr(images, "_download_image", boom)
    monkeypatch.setattr(
        images, "_alert_figure_deferred", lambda b, u: alerts.append((b, u))
    )
    reg = MagicMock()
    monkeypatch.setattr(images, "register_image", reg)
    rec = {"SourceSectionID": "S1", "EventID": "E1", "source": {"book": "Book"}}
    out = ssm._write_one_image(rec, tmp_path, "File:x.jpg", "photo", {"url": KEY}, True)
    assert out is False and seen["defer"] is True
    assert list(tmp_path.glob("*.json")) == []  # no record: retried next run
    assert alerts == [("Book", KEY)]
    reg.assert_not_called()


def _how():
    return SimpleNamespace(grok_client=MagicMock(), context="", image_timeout=5)


def test_map_link_vision_transient_is_deferred_not_unreadable(tmp_path, monkeypatch):
    monkeypatch.setattr(
        book_figures, "read_figure_tri_state", lambda k: (TRANSIENT, None)
    )
    from src.extraction import map_features

    called = MagicMock()
    monkeypatch.setattr(map_features, "image_from_bytes", called)
    summary = {"skipped": 0, "deferred": 0}
    map_link_source._read_figure_vision(
        KEY, "Map I", _how(), tmp_path / "m.json", "Book", summary
    )
    assert summary == {"skipped": 0, "deferred": 1}
    called.assert_not_called()


def test_map_link_vision_missing_still_counts_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(book_figures, "read_figure_tri_state", lambda k: (None, None))
    summary = {"skipped": 0, "deferred": 0}
    map_link_source._read_figure_vision(
        KEY, "Map I", _how(), tmp_path / "m.json", "Book", summary
    )
    assert summary == {"skipped": 1, "deferred": 0}


def test_write_report_atomic(tmp_path, monkeypatch):
    book_figures.write_report(tmp_path / "o", {"a": 1})
    assert json.loads((tmp_path / "o" / "figures.json").read_text()) == {"a": 1}
    from src.utils import file_lock

    calls = []
    real = file_lock.atomic_write_bytes
    monkeypatch.setattr(
        file_lock, "atomic_write_bytes", lambda p, b: (calls.append(p), real(p, b))
    )
    book_figures.write_report(tmp_path / "o", {"a": 2})
    assert calls and not list((tmp_path / "o").glob("*.tmp"))


def test_current_uses_etag_without_hashing(tmp_path, monkeypatch):
    (tmp_path / "figures.json").write_text(
        json.dumps(
            {
                "ocr_submission": "s",
                "pdf_sha256": "old",
                "pdf_etag": '"e1"',
                "figures": [],
            }
        )
    )
    boom = MagicMock(side_effect=AssertionError("hashed"))
    monkeypatch.setattr(book_figures, "sha256", boom)
    assert book_figures._current(tmp_path, "s", tmp_path / "x.pdf", '"e1"') is not None
    # changed ETag falls back to the hash (which differs here): rebuild
    monkeypatch.setattr(book_figures, "sha256", lambda p: "new")
    assert book_figures._current(tmp_path, "s", tmp_path / "x.pdf", '"e2"') is None
    # no ETag: hash decides, unchanged hash is current
    monkeypatch.setattr(book_figures, "sha256", lambda p: "old")
    assert book_figures._current(tmp_path, "s", tmp_path / "x.pdf", None) is not None


def test_etag_failure_falls_back(monkeypatch):
    s3 = MagicMock()
    s3.head_object.side_effect = RuntimeError("x")
    assert book_figures._etag(s3, "b", "k") is None
    s3.head_object.side_effect = None
    s3.head_object.return_value = {"ETag": '"abc"'}
    assert book_figures._etag(s3, "b", "k") == '"abc"'


def test_malformed_stored_figure_skipped():
    good = {"file": "files/a.png", "pdf_page": 3, "kind": "chart"}
    report = {
        "figures": [
            good,
            {"kind": "map", "number": "I"},
            {"file": "f", "pdf_page": "x"},
            "junk",
        ]
    }
    assert book_figures._figures_of(report) == [good]


def test_extract_records_s3_source_key(tmp_path, monkeypatch):
    import contextlib
    import sys

    from src.ingestion import pdf_figures as F
    from src.ingestion import pdf_html_crosscheck as X

    fake = SimpleNamespace(open=lambda p: contextlib.nullcontext([]))
    monkeypatch.setitem(sys.modules, "fitz", fake)
    monkeypatch.setattr(X, "printed_pages", lambda *a: {})
    monkeypatch.setattr(F, "build_figures", lambda *a: [])
    monkeypatch.setattr(F, "attach_references", lambda *a: [])
    monkeypatch.setattr(book_figures, "sha256", lambda p: "h")
    front = SimpleNamespace(entries=[])
    rep = book_figures.extract(
        Path("/tmp/tmpabc/x.pdf"),
        [],
        front,
        tmp_path,
        source_key="contentrepository/B/x.pdf",
    )
    assert rep["pdf"] == "contentrepository/B/x.pdf"
    assert (
        json.loads((tmp_path / "figures.json").read_text())["pdf"]
        == "contentrepository/B/x.pdf"
    )

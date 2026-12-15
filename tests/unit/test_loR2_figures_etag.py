"""loR2: the figures report's pdf_etag comes from ONE HEAD taken before the build and is trusted
only for the local PDF it describes."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.ingestion import book_figures as bf
from src.ingestion import ocr_chunk_manifest as cm


def _setup(tmp_path, monkeypatch, heads):
    book_dir = tmp_path / "Book"
    book_dir.mkdir()
    pdf = book_dir / "b.pdf"
    pdf.write_bytes(b"12345")
    manifest = SimpleNamespace(
        submission="s1", source_key="contentrepository/Book/b.pdf", chunks=[""]
    )
    monkeypatch.setattr(cm, "read_manifest", lambda *a: manifest)
    monkeypatch.setattr(bf, "_download_chunks", lambda *a: [])
    monkeypatch.setattr(bf, "front_of", lambda c: object())
    monkeypatch.setattr(bf, "extract", lambda *a, **k: {"figures": []})
    monkeypatch.setattr(bf, "_store", lambda *a: None)
    monkeypatch.setattr(bf, "_observe_built", lambda *a: None)
    s3 = MagicMock()
    s3.head_object.side_effect = heads
    work = tmp_path / "w"
    work.mkdir()
    return s3, book_dir, work


def _etag_of(report):
    return report["pdf_etag"]


def test_matching_size_stores_etag_single_head_before_build(tmp_path, monkeypatch):
    head = {"ETag": '"e1"', "ContentLength": 5}
    s3, bd, work = _setup(tmp_path, monkeypatch, [head, head])
    assert _etag_of(bf._ensure(s3, "b", "Book", bd, work)) == '"e1"'


def test_size_mismatch_stores_no_etag(tmp_path, monkeypatch):
    head = {"ETag": '"e1"', "ContentLength": 99}
    s3, bd, work = _setup(tmp_path, monkeypatch, [head, head])
    assert _etag_of(bf._ensure(s3, "b", "Book", bd, work)) is None


def test_object_changed_during_build_stores_no_etag(tmp_path, monkeypatch):
    before = {"ETag": '"e1"', "ContentLength": 5}
    after = {"ETag": '"e2"', "ContentLength": 5}
    s3, bd, work = _setup(tmp_path, monkeypatch, [before, after])
    assert _etag_of(bf._ensure(s3, "b", "Book", bd, work)) is None


def test_matching_etag_and_size_reuses_without_hashing(tmp_path, monkeypatch):
    head = {"ETag": '"e1"', "ContentLength": 5}
    s3, bd, work = _setup(tmp_path, monkeypatch, [head])
    (bd / bf.FIGURES_DIR).mkdir()
    (bd / bf.FIGURES_DIR / bf.REPORT_NAME).write_text(
        json.dumps({"ocr_submission": "s1", "pdf_etag": '"e1"', "figures": []})
    )
    monkeypatch.setattr(bf, "sha256", MagicMock(side_effect=AssertionError("hashed")))
    assert bf._ensure(s3, "b", "Book", bd, work)["pdf_etag"] == '"e1"'
    assert s3.head_object.call_count == 1

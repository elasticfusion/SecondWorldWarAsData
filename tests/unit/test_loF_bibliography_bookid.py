"""Group F: a bibliography mention carries the citing book's BookID; Grok verify requests are
explicitly not book-bound (one-word YES/NO answers)."""

import json

from src.extraction import bibliography as bib
from src.schemas.bibliography_output import BIBLIOGRAPHY_OUTPUT_SCHEMA as SCHEMA
from src.utils import request_identity as ri
from src.utils.deterministic_ids import book_id

MAT = {
    "citation": {"title": "The Siegfried Line Campaign"},
    "verbatim_reference": "Siegfried Line Campaign, p. 5",
    "reference_type": "book",
    "reference_number": "1",
}


def _shards(d):
    return [json.loads(p.read_text()) for p in sorted(d.glob("bib_*.json"))]


def test_new_mention_carries_book_id(tmp_path):
    bib.store_bibliography_entry(tmp_path, MAT, "Book_A", "chapter1")
    (rec,) = _shards(tmp_path)
    assert rec["mentions"][0]["BookID"] == book_id("Book_A")


def test_two_books_each_mention_has_own_book_id(tmp_path):
    bib.store_bibliography_entry(tmp_path, MAT, "Book_A", "chapter1")
    bib.store_bibliography_entry(
        tmp_path, {**MAT, "reference_number": "2"}, "Book_B", "chapter2"
    )
    (rec,) = _shards(tmp_path)
    ids = {m["BookID"] for m in rec["mentions"]}
    assert ids == {book_id("Book_A"), book_id("Book_B")}


def test_old_mention_without_book_id_is_stamped_on_rerun(tmp_path):
    bib.store_bibliography_entry(tmp_path, MAT, "Book_A", "chapter1")
    (path,) = tmp_path.glob("bib_*.json")
    rec = json.loads(path.read_text())
    del rec["mentions"][0]["BookID"]
    path.write_text(json.dumps(rec))
    bib.store_bibliography_entry(tmp_path, MAT, "Book_A", "chapter1")
    (rec,) = _shards(tmp_path)
    assert len(rec["mentions"]) == 1
    assert rec["mentions"][0]["BookID"] == book_id("Book_A")


def test_schema_accepts_mention_book_id():
    props = SCHEMA["properties"]["mentions"]["items"]["properties"]
    assert "BookID" in props


def test_verify_requests_are_declared_not_book_bound():
    assert not ri.is_bound("bibliography_verify", "Book_A")
    assert not ri.is_request_bound("bibliography_verify")

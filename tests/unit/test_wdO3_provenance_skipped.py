"""A skipped chapter (unreadable / duplicate EventID) is a P2-SRC finding, never a silent PASS."""

import json
from pathlib import Path

from scripts import validate_provenance as V

EV = "01HZZZZZZZZZZZZZZZZZZZZEV1"


def _w(p: Path, d) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(d if isinstance(d, str) else json.dumps(d), encoding="utf-8")


def _chapter(book: Path, n: int, event_id: str = EV) -> None:
    _w(book / f"chapter{n}-parsed.json", {"paragraphs": [{"number": 1, "text": "x"}]})
    _w(
        book / f"chapter{n}-event.json",
        {"Event": {"EventID": event_id, "Sub-events": []}},
    )


def _src(f):
    return [i for i in f.items if i["check"] == "P2-SRC"]


def test_unreadable_chapter_fails_book(tmp_path):
    book = tmp_path / "content" / "B"
    _chapter(book, 1)
    _w(book / "chapter2-event.json", "{not json")
    f = V.validate(tmp_path, "B")
    assert not f.ok
    (item,) = _src(f)
    assert item["level"] == V.HARD and "chapter2-event.json" in item["where"]
    assert "chapter2-event.json" in item["fix"]


def test_missing_parsed_names_parsed_file(tmp_path):
    book = tmp_path / "content" / "B"
    _chapter(book, 1)
    _w(
        book / "chapter2-event.json",
        {"Event": {"EventID": "01HZZZZZZZZZZZZZZZZZZZZEV2"}},
    )
    f = V.validate(tmp_path, "B")
    assert not f.ok
    assert "chapter2-parsed.json" in _src(f)[0]["fix"]


def test_duplicate_differing_is_hard(tmp_path):
    book = tmp_path / "content" / "B"
    _chapter(book, 1)
    _chapter(book, 2)
    _w(
        book / "chapter2-event.json",
        {"Event": {"EventID": EV, "Sub-events": [], "x": 1}},
    )
    f = V.validate(tmp_path, "B")
    assert not f.ok
    (item,) = _src(f)
    assert item["level"] == V.HARD and "chapter2-event.json" in item["where"]


def test_duplicate_identical_is_warning_only(tmp_path):
    book = tmp_path / "content" / "B"
    _chapter(book, 1)
    _chapter(book, 2)
    f = V.validate(tmp_path, "B")
    assert f.ok
    (item,) = _src(f)
    assert item["level"] == V.WARN
    assert item["fix"] == "delete chapter2-event.json"
    assert f.warned["P2-SRC"] == 1


def test_all_unreadable_keeps_per_file_findings(tmp_path):
    book = tmp_path / "content" / "B"
    _w(book / "chapter1-event.json", "oops")
    f = V.validate(tmp_path, "B")
    assert not f.ok
    assert len(_src(f)) == 2  # the skipped file + "no readable chapter files"


def test_clean_book_has_no_src_finding(tmp_path):
    _chapter(tmp_path / "content" / "B", 1)
    assert _src(V.validate(tmp_path, "B")) == []

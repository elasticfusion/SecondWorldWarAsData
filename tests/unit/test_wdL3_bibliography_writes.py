"""Group L3: lost-write fixes in the bibliography resolver / extraction and supplemental."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.enrichment import bibliography_resolver as br
from src.extraction import bibliography as bib
from src.extraction import supplemental as sup

ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


class _ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def _record(f: Path) -> dict:
    data = {
        "BibliographyID": ULID,
        "title": "Unknown",
        "mentions": [{"verbatim_reference": "An American heavy tank arrived in 1945"}],
        "citation": {},
    }
    f.write_text(json.dumps(data), encoding="utf-8")
    return data


@pytest.fixture
def observed(monkeypatch):
    errors = []
    monkeypatch.setattr(
        br, "observe_error", lambda scope, event, **kw: errors.append((scope, event))
    )
    return errors


def _setup(tmp_path, monkeypatch, s3):
    bibdir = tmp_path / "bibliography"
    bibdir.mkdir()
    f = bibdir / "bib_abc.json"
    data = _record(f)
    shard = bibdir / "bib_abc__w1.json"
    shard.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(br, "data_bucket", lambda: "bkt")
    monkeypatch.setattr(br, "get_s3", lambda: s3)
    # these tests are about the S3 archive; the footnote confirmation has its own tests
    monkeypatch.setattr(br, "_confirm_footnotes", lambda f, d: True)
    return f, data, shard


def test_relocate_s3_failure_keeps_local_record_and_alerts(
    tmp_path, monkeypatch, observed
):
    s3 = MagicMock()
    s3.list_objects_v2.return_value = {}
    s3.copy_object.side_effect = _ClientError("AccessDenied")
    f, data, shard = _setup(tmp_path, monkeypatch, s3)
    br._relocate_narrative_note(f, data)
    assert f.exists() and shard.exists()  # no zombie on the next sync
    assert ("bibliography", "relocate_s3_failed") in observed
    s3.delete_object.assert_not_called()  # never delete after a failed archive


def test_relocate_s3_success_archives_then_unlinks(tmp_path, monkeypatch, observed):
    s3 = MagicMock()
    s3.list_objects_v2.return_value = {
        "Contents": [{"Key": "output/bibliography/bib_abc__w2.json"}]
    }
    f, data, shard = _setup(tmp_path, monkeypatch, s3)
    br._relocate_narrative_note(f, data)
    assert not f.exists() and not shard.exists()
    assert not (tmp_path / "narrative_notes").exists()  # no second (prose) record
    archived = {c.kwargs["Key"] for c in s3.copy_object.call_args_list}
    assert archived == {
        "relocated/bibliography/bib_abc.json",
        "relocated/bibliography/bib_abc__w1.json",
        "relocated/bibliography/bib_abc__w2.json",  # S3-only shard
    }
    assert s3.delete_object.call_count == 3
    assert observed == []


def test_relocate_missing_s3_object_is_not_a_failure(tmp_path, monkeypatch, observed):
    s3 = MagicMock()
    s3.list_objects_v2.return_value = {}
    s3.copy_object.side_effect = _ClientError("NoSuchKey")  # never uploaded yet
    f, data, shard = _setup(tmp_path, monkeypatch, s3)
    br._relocate_narrative_note(f, data)
    assert not f.exists()
    assert observed == []


def test_title_backfill_merges_under_lock_keeps_concurrent_change(tmp_path):
    f = tmp_path / "bib_x.json"
    rec = {
        "BibliographyID": ULID,
        "title": "Unknown",
        "alt_title": "MS # B-810",
        "citation": {"title": "Unknown", "alt_title": "MS # B-810"},
        "mentions": [{"verbatim_reference": "MS # B-810"}],
    }
    f.write_text(json.dumps(rec), encoding="utf-8")
    stale = json.loads(f.read_text())
    # a concurrent writer adds a field after our snapshot was read
    fresh = dict(rec, search_status="not_found")
    f.write_text(json.dumps(fresh), encoding="utf-8")
    assert bib._repair_bib_title(str(f), stale, "Unknown") == 1
    out = json.loads(f.read_text())
    assert out["title"] == "MS # B-810"
    assert out["search_status"] == "not_found"  # the other writer's change survived


def test_title_backfill_failure_is_alerted(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        bib, "observe_error", lambda scope, event, **kw: seen.append(event)
    )
    f = tmp_path / "bib_y.json"
    f.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        bib, "load_record", lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
    )
    assert bib._backfill_one_bib_file(str(f)) == (0, 0)
    assert seen == ["title_backfill_failed"]


def test_duplicate_atomic_writer_removed():
    assert not hasattr(bib, "_atomic_write_json")


def test_store_bibliography_entry_honours_refused_write(tmp_path, monkeypatch):
    import src.utils.file_lock as fl

    monkeypatch.setattr(fl, "write_json_with_lock", lambda *a, **k: False)
    got = bib.store_bibliography_entry(
        tmp_path,
        {"citation": {"title": "A Book"}, "verbatim_reference": "A Book"},
        "book",
        "chapter1",
    )
    assert got is None
    assert not list(tmp_path.glob("bib_*.json"))


def test_notes_event_refused_write_returns_none(tmp_path, monkeypatch):
    import src.utils.file_lock as fl
    from src.extraction import footnote_notes as fnn

    out = tmp_path / "output"
    book = out / "content" / "b"
    book.mkdir(parents=True)
    (book / "chapter1-parsed.json").write_text(
        json.dumps(
            {
                "book": "b",
                "chapter_number": 1,
                "paragraphs": [{"absolute_number": 1, "text": "x<sup>[1]</sup>"}],
                "footnotes": [{"number": 1, "text": "text", "paragraph_number": 1}],
            }
        ),
        encoding="utf-8",
    )
    ev = book / "chapter1-event.json"
    ev.write_text(json.dumps({"Event": {"EventID": ULID, "Sub-events": []}}))
    monkeypatch.setattr(fl, "write_json_with_lock", lambda *a, **k: False)
    assert fnn.write_chapter_notes(ev, out) is None


def test_append_to_file_keeps_concurrent_subevent(tmp_path, monkeypatch):
    """The read-modify-write is one locked step: a sub-event another writer added survives."""
    import src.utils.file_lock as fl

    f = tmp_path / "c-event.json"
    f.write_text(
        json.dumps({"Event": {"EventID": ULID, "Sub-events": [{"Sub-eventID": "a"}]}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(fl, "_validate_entity", lambda *a, **k: True)
    sup._append_to_file(f, [{"Sub-eventID": "b"}, {"Sub-eventID": "a"}], "event")
    ids = [s["Sub-eventID"] for s in json.loads(f.read_text())["Event"]["Sub-events"]]
    assert ids == ["a", "b"]


def test_append_to_file_corrupt_is_alerted_not_overwritten(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        sup, "observe_error", lambda scope, event, **kw: seen.append(event)
    )
    f = tmp_path / "c-event.json"
    f.write_text("{not json", encoding="utf-8")
    sup._append_to_file(f, [{"Sub-eventID": "b"}], "event")
    assert seen == ["append_subevents_failed"]
    assert (
        f.read_text(encoding="utf-8") == "{not json"
    )  # never replaced by a fresh record

"""D26-3 (owner 2026-11-25): a merge replaces the merged-away file by the survivor in every book's
manifest, so a book's scoped Phase 3 download gets the survivor and never asks for a deleted file.
"""

import json
import os
from pathlib import Path
from unittest import mock

import boto3
import pytest
from moto import mock_aws

from src.utils import book_manifest as bm

os.environ.setdefault("S3_BUCKET", "test-bucket")


@pytest.fixture(autouse=True)
def _clean_moves():
    bm.discard_moves()
    yield
    bm.discard_moves()


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        t = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="dev-wwii-api-cache",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield t


def _two_books(table):
    m = bm.BookManifest(dynamo_table=table)
    for book in ("Utah", "Omaha"):
        m.register(book, "people", "Smith_A.json")
        m.register(book, "people", f"Only_{book}.json")
    m.register("Utah", "places", "Smith_A.json")  # same name, another entity: untouched
    return m


def test_repoint_replaces_old_by_survivor_in_every_book(table):
    m = _two_books(table)
    assert m.repoint("people", {"Smith_A.json": "Smith_B.json"}) == 2
    for book in ("Utah", "Omaha"):
        assert sorted(m.get_files(book, "people")) == sorted(
            ["Smith_B.json", f"Only_{book}.json"]
        )
    assert m.get_files("Utah", "places") == ["Smith_A.json"]


def test_repoint_is_idempotent_and_ignores_unlisted(table):
    m = _two_books(table)
    m.repoint("people", {"Smith_A.json": "Smith_B.json"})
    assert m.repoint("people", {"Smith_A.json": "Smith_B.json"}) == 0
    assert m.repoint("people", {"Nobody.json": "X.json"}) == 0


def test_a_chain_of_merges_ends_at_the_last_survivor(table):
    m = _two_books(table)
    bm.note_move("people", "Smith_A.json", "Smith_B.json")
    bm.note_move("people", "Smith_B.json", "Smith_C.json")
    assert bm.flush_moves(m) == 2
    assert "Smith_C.json" in m.get_files("Utah", "people")
    assert "Smith_B.json" not in m.get_files("Utah", "people")


def test_a_move_noted_after_its_survivor_was_merged_still_ends_at_the_last(table):
    m = _two_books(table)
    bm.note_move("people", "Smith_B.json", "Smith_C.json")
    bm.note_move("people", "Smith_A.json", "Smith_B.json")  # A into B, B already into C
    assert bm.flush_moves(m) == 2
    assert "Smith_C.json" in m.get_files("Utah", "people")
    assert "Smith_B.json" not in m.get_files("Utah", "people")


def test_the_repoint_script_applies_one_pair(table, capsys):
    import scripts.repoint_manifest as script

    m = _two_books(table)
    with mock.patch.object(script, "get_dynamo_table", return_value=table):
        assert script.main(["people", "Smith_A.json", "Smith_B.json"]) == 0
    assert "2 book manifest(s)" in capsys.readouterr().out
    assert "Smith_B.json" in m.get_files("Omaha", "people")


def test_flush_clears_the_noted_moves_and_failure_keeps_them(table):
    m = _two_books(table)
    bm.note_move("people", "Smith_A.json", "Smith_B.json")
    broken = mock.MagicMock()
    broken.repoint.side_effect = RuntimeError("ddb")
    assert bm.flush_moves(broken) == 0
    assert bm.flush_moves(m) == 2  # still noted: the retry applies it
    assert bm.flush_moves(m) == 0  # and now it is gone


def test_a_failed_flush_is_an_error_with_the_way_out(caplog):
    bm.note_move("people", "A.json", "B.json")
    broken = mock.MagicMock()
    broken.repoint.side_effect = RuntimeError("ddb")
    bm.flush_moves(broken)
    assert "book_manifest.repoint_failed status=error" in caplog.text
    assert "scripts/repoint_manifest.py" in caplog.text
    assert "people:A.json>B.json" in caplog.text


def test_local_manifests_are_repointed(tmp_path):
    m = bm.BookManifest(local_dir=tmp_path)
    m.register("Utah", "people", "Smith_A.json")
    m.register("Utah", "people", "Keep.json")
    assert m.repoint("people", {"Smith_A.json": "Smith_B.json"}) == 1
    assert sorted(m.get_files("Utah", "people")) == ["Keep.json", "Smith_B.json"]


def test_note_move_ignores_empty_and_self():
    bm.note_move("people", "", "B.json")
    bm.note_move("people", "A.json", "A.json")
    assert bm.flush_moves(mock.MagicMock()) == 0


# --- the merge sites note the move ---------------------------------------------------------


def _person(pid, name):
    return {
        "PersonID": pid,
        "name": name,
        "event_mentions": [],
        "aliases": [],
    }


def test_the_generic_merge_notes_the_survivor(tmp_path, monkeypatch):
    """merge_generic -> _merge_one_secondary notes (entity dir, secondary file, primary file)."""
    import src.dedup.merge as merge

    noted = []
    monkeypatch.setattr(bm, "note_move", lambda *a: noted.append(a))
    monkeypatch.setattr(merge, "_backup_before_delete", lambda f: True)
    monkeypatch.setattr(merge, "store_merge_pointer", lambda *a, **k: True)
    monkeypatch.setattr(merge, "_write_entity_guarded", lambda f, d: True)
    d = tmp_path / "places"
    d.mkdir()
    for n, pid in (
        ("A.json", "01ARZ3NDEKTSV4RRFFQ69G5FAV"),
        ("B.json", "01ARZ3NDEKTSV4RRFFQ69G5FAW"),
    ):
        (d / n).write_text(
            json.dumps({"PlaceID": pid, "name": n, "event_mentions": []})
        )
    members = [{"filename": "A.json", "name": "A"}, {"filename": "B.json", "name": "B"}]
    assert merge.merge_generic(d, members, 0, "PlaceID") == "A"
    assert noted == [("places", "B.json", "A.json")]
    assert not (d / "B.json").exists()


def test_the_review_ui_retire_notes_the_survivor(monkeypatch):
    import lambda_handlers.dedup_ui_handler as ui
    from tests.test_dedup_ui_rebase_refs import FakeStorage

    noted = []
    monkeypatch.setattr(bm, "note_move", lambda *a: noted.append(a))
    import src.dedup.merge as merge

    monkeypatch.setattr(merge, "store_merge_pointer", lambda *a, **k: True)
    monkeypatch.setattr(ui, "_append_to_manifest", lambda keys: None)
    storage = FakeStorage()
    for name, pid in (
        ("A.json", "01M00000000000000000000001"),
        ("B.json", "01M00000000000000000000002"),
    ):
        storage.write_json(f"output/places/{name}", {"PlaceID": pid, "name": "Caen"})
    members = [{"filename": "A.json"}, {"filename": "B.json"}]
    assert ui._merge_files("places", members, 0, storage) is None
    assert noted == [("places", "B.json", "A.json")]
    assert "output/places/B.json" not in storage.data


def test_a_failed_people_merge_drops_its_noted_moves(monkeypatch):
    import lambda_handlers.dedup_ui_handler as ui

    bm.note_move("people", "B.json", "A.json")
    flushed = []
    monkeypatch.setattr(ui, "flush_moves", lambda m=None: flushed.append(m))
    monkeypatch.setattr(ui, "get_dynamo_table", lambda name: mock.MagicMock())
    ui._repoint_manifests({"statusCode": 422})
    assert flushed == []
    ui._repoint_manifests(None)
    assert len(flushed) == 1


def test_each_books_phase3_download_lists_the_survivor_after_a_cross_book_merge(
    table, monkeypatch
):
    """Two books share a duplicate person; the review merges it; each book's scoped download is
    the surviving record (and never the deleted one)."""
    import ecs_entrypoint as ee

    m = _two_books(table)
    monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
    bm.note_move("people", "Smith_A.json", "Smith_B.json")
    bm.flush_moves(m)
    for book in ("Utah", "Omaha"):
        keys = ee._get_book_entity_files(mock.MagicMock(), book)
        assert "output/people/Smith_B.json" in keys
        assert "output/people/Smith_A.json" not in keys
        assert f"output/people/Only_{book}.json" in keys

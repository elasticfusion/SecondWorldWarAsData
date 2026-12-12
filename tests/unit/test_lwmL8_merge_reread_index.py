"""Merge: re-read the primary after the ref rebase; generic merges update the name index."""

import json
from unittest.mock import patch

from src.dedup import merge
from src.dedup.merge import _reread_primary, _refresh_generic_primary


def test_reread_primary_returns_disk_copy(tmp_path):
    f = tmp_path / "people" / "a.json"
    f.parent.mkdir()
    f.write_text(json.dumps({"PersonID": "NEW", "x": 1}))
    assert _reread_primary(f, {"PersonID": "STALE"}) == {"PersonID": "NEW", "x": 1}


def test_reread_primary_keeps_current_and_alerts_when_unreadable(tmp_path):
    f = tmp_path / "people" / "a.json"
    f.parent.mkdir()
    cur = {"PersonID": "STALE"}
    with patch.object(merge, "observe_error") as oe:
        assert _reread_primary(f, cur) is cur
    assert oe.called


def test_refresh_generic_updates_shared_lists_in_place(tmp_path):
    f = tmp_path / "places" / "a.json"
    f.parent.mkdir()
    f.write_text(
        json.dumps({"PlaceID": "P", "event_mentions": [{"k": 1}], "aliases": ["z"]})
    )
    data = {"PlaceID": "P", "event_mentions": [], "aliases": []}
    ments, al = data["event_mentions"], data["aliases"]
    _refresh_generic_primary(f, data, ments, al)
    assert ments == [{"k": 1}] and al == ["z"]
    assert data["event_mentions"] is ments and data["aliases"] is al


def test_merge_generic_updates_index_and_blocks_on_index_failure(tmp_path):
    d = tmp_path / "places"
    d.mkdir()
    (d / "index.json").write_text(json.dumps({"old": "sec.json"}))
    called = []

    def fake_index(path, name, filename):
        called.append((path.name, name, filename))
        return True

    prim = {"PlaceID": "P1", "name": "Prim", "event_mentions": [], "aliases": []}
    sec = {"PlaceID": "P2", "name": "Sec", "event_mentions": [], "aliases": []}
    rec = [
        {"filename": "prim.json", "name": "Prim"},
        {"filename": "sec.json", "name": "Sec"},
    ]
    with (
        patch.object(merge, "load_for_merge", side_effect=[prim, sec]),
        patch.object(merge, "_write_entity_guarded", return_value=True),
        patch.object(merge, "index_updated", side_effect=fake_index),
        patch.object(merge, "_rebase_refs_for_merge"),
        patch.object(merge, "_backup_and_record", return_value=True),
        patch.object(merge, "store_merge_pointer", return_value=False),
    ):
        (d / "prim.json").write_text(json.dumps(prim))
        (d / "sec.json").write_text(json.dumps(sec))
        merge.merge_generic(d, rec, 0, "PlaceID")
    assert called == [("index.json", "Sec", "prim.json")]

    (d / "sec.json").write_text(json.dumps(sec))
    with (
        patch.object(merge, "load_for_merge", side_effect=[prim, sec]),
        patch.object(merge, "_write_entity_guarded", return_value=True),
        patch.object(merge, "index_updated", return_value=False),
        patch.object(merge, "_rebase_refs_for_merge") as rb,
        patch.object(merge, "_backup_and_record", return_value=True),
    ):
        assert merge.merge_generic(d, rec, 0, "PlaceID") is None
    rb.assert_not_called()
    assert (d / "sec.json").exists()


def test_a_merged_place_is_rebased_on_image_content_location(tmp_path):
    old, new, image = (
        "01HX0000000000000000000ABC",
        "01HX0000000000000000000NEW",
        "01HX00000000000000000XYZ00",
    )
    img = tmp_path / "images" / "i.json"
    img.parent.mkdir()
    img.write_text(json.dumps({"ImageID": image, "contentLocation": {"PlaceID": old}}))
    merge.update_event_refs(tmp_path, old, new, "places")
    assert json.loads(img.read_text())["contentLocation"]["PlaceID"] == new

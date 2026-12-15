"""L4: equipment writes honour a refused write, and slow work happens outside the lock."""

import json
import threading

import src.extraction.equipment as eq
from src.enrichment import equipment_images as ei
from src.utils.file_lock import locked_json


def _rec(**kw):
    return {
        "EquipmentID": "01EQ",
        "common_name": "M4 Sherman",
        "event_mentions": [],
        **kw,
    }


def test_create_refused_write_is_not_indexed(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock", lambda *a, **k: False
    )
    index = {}
    try:
        eq._create_new_equipment(
            {"common_name": "M4 Sherman"},
            {"MentionID": "m"},
            tmp_path,
            index,
            None,
            False,
        )
        raise AssertionError("expected EquipmentWriteRefused")
    except eq.EquipmentWriteRefused:
        pass
    assert index == {}


def test_autocreate_refused_write_not_indexed(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock", lambda *a, **k: False
    )
    index = {}
    assert (
        eq._autocreate_minimal_equipment("M26 Pershing", index, tmp_path, None) is None
    )
    assert index == {}


def test_stub_backfill_uses_fresh_record_and_keeps_other_writer(tmp_path):
    stub = tmp_path / "stub.json"
    stub.write_text(
        json.dumps({"EquipmentID": "01S", "common_name": "Jeep", "event_mentions": []})
    )
    # another writer adds a field after the directory was loaded
    with locked_json(stub) as (d, save):
        d["note_from_other_writer"] = "kept"
        save(d)
    assert eq._store_stub_mention(stub, {"MentionID": "m", "EventID": "e"})
    out = json.loads(stub.read_text())
    assert out["note_from_other_writer"] == "kept" and out["event_mentions"]
    # a second call does not replace a mention that is there
    assert not eq._store_stub_mention(stub, {"MentionID": "m2", "EventID": "e2"})


def test_merge_enrichment_runs_without_the_lock(tmp_path, monkeypatch):
    f = tmp_path / "M4.json"
    f.write_text(
        json.dumps(_rec(event_mentions=[{"EventID": "e1", "Sub_eventID": "s1"}]))
    )
    seen = {}

    def fake_enrich(rec, grok):
        # a lock held here would deadlock this other thread's locked_json
        def other():
            with locked_json(f) as (d, save):
                d["other"] = 1
                save(d)

        t = threading.Thread(target=other)
        t.start()
        t.join(5)
        seen["other_done"] = not t.is_alive()
        rec["enrichment_status"] = "enriched"
        rec["wikipedia_extract"] = "text"

    monkeypatch.setattr(eq, "_enrich_on_identity", fake_enrich)
    eq._merge_into_existing(
        f, {"MentionID": "m2", "EventID": "e2", "Sub_eventID": "s2"}, {}, "M4", object()
    )
    out = json.loads(f.read_text())
    assert (
        seen["other_done"] and out["other"] == 1
    )  # the other writer's update survived
    assert out["enrichment_status"] == "enriched" and len(out["event_mentions"]) == 2


def test_images_concurrent_writer_image_survives(tmp_path):
    f = tmp_path / "M4.json"
    base = _rec(images=[{"url": "u1", "vision_check": "pending"}])
    f.write_text(json.dumps(base))
    before = json.loads(f.read_text())
    after = json.loads(f.read_text())
    after["images"][0]["vision_check"] = "verified"
    with locked_json(f) as (d, save):  # another writer attaches an image meanwhile
        d["images"].append({"url": "u2"})
        save(d)
    assert ei._store_changes(f, before, after)
    out = json.loads(f.read_text())
    assert [i["url"] for i in out["images"]] == ["u1", "u2"]
    assert out["images"][0]["vision_check"] == "verified"


def test_images_store_false_when_record_gone(tmp_path):
    f = tmp_path / "gone.json"
    assert ei._store_changes(f, _rec(), _rec(x=1)) is False
    assert not f.exists() or json.loads(f.read_text() or "{}") == {}

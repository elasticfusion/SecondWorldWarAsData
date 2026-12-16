"""Group L5: index write verification, maps URL index rebuild, locked read-modify-write."""

import json

import pytest

from src.extraction import _entity_common as ec
from src.extraction import map_common, map_depicted, map_link_source as mls
from src.utils.deterministic_ids import weather_id

MAP_ID = "01HZX0000000000000000000A1"


def _map_rec(map_id=MAP_ID, url="https://x.example/m.jpg", **kw):
    return {"MapID": map_id, "source_url": url, "references": [], **kw}


@pytest.fixture(autouse=True)
def _alerts(monkeypatch):
    calls = []
    import src.utils.observe as obs

    monkeypatch.setattr(
        obs, "observe_error", lambda *a, **k: calls.append((a, k)), raising=True
    )
    return calls


def test_persist_index_merges_and_verifies(tmp_path):
    f = tmp_path / "index.json"
    f.write_text(json.dumps({"a": "1"}))
    ec.persist_index(f, {"a": "1", "b": "2"})
    assert json.loads(f.read_text()) == {"a": "1", "b": "2"}


def test_persist_index_readback_failure_raises_and_alerts(
    tmp_path, monkeypatch, _alerts
):
    f = tmp_path / "index.json"
    monkeypatch.setattr(ec, "_verify_index_on_disk", lambda *_: "x is wrong")
    with pytest.raises(ec.IndexWriteVerifyFailed):
        ec.persist_index(f, {"a": "1"})
    assert _alerts and _alerts[0][0][:2] == ("index", "write_verify_failed")


def test_verify_detects_non_dict_missing_and_differing(tmp_path):
    f = tmp_path / "index.json"
    f.write_text("[1]")
    assert "not a JSON object" in ec._verify_index_on_disk(f, {"a": 1})
    f.write_text('{"a": 2}')
    assert "differ" in ec._verify_index_on_disk(f, {"a": 1})
    assert ec._verify_index_on_disk(f, {"a": 2}) is None
    f.write_text("{")
    assert "cannot be read" in ec._verify_index_on_disk(f, {"a": 1})


def test_persist_index_refuses_non_dict_on_disk(tmp_path):
    f = tmp_path / "index.json"
    f.write_text("[1, 2]")
    with pytest.raises(ec.IndexWriteVerifyFailed):
        ec.persist_index(f, {"a": "1"})
    assert json.loads(f.read_text()) == [1, 2]  # never overwritten


@pytest.mark.parametrize("bad", ["{not json", "[]", "null"])
def test_corrupt_url_index_rebuilt_from_records(tmp_path, bad, _alerts):
    (tmp_path / MAP_ID).with_suffix(".json").write_text(json.dumps(_map_rec()))
    (tmp_path / "index.json").write_text(bad)
    idx = mls._load_url_index(tmp_path / "index.json")
    assert idx == {"https://x.example/m.jpg": f"{MAP_ID}.json"}
    assert json.loads((tmp_path / "index.json").read_text()) == idx
    assert any(c[0][1] == "index_rebuilt" for c in _alerts)
    assert list(tmp_path.glob(".index.json.corrupt-*"))  # the bad file is kept


def test_url_index_rebuild_held_when_a_record_is_unreadable(tmp_path, monkeypatch):
    (tmp_path / "bad.json").write_text("{oops")
    (tmp_path / "index.json").write_text("{bad")
    monkeypatch.setattr("src.utils.entity_records.report_corrupt", lambda *a, **k: None)
    with pytest.raises(ec.EntityFileCorrupt):
        mls._load_url_index(tmp_path / "index.json")
    assert (tmp_path / "index.json").read_text() == "{bad"


def test_rebuild_crash_keeps_the_old_index_in_place(tmp_path, monkeypatch):
    (tmp_path / f"{MAP_ID}.json").write_text(json.dumps(_map_rec()))
    (tmp_path / "index.json").write_text("{bad")
    import src.utils.file_lock as fl

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(fl, "_atomic_write_json", boom)
    with pytest.raises(OSError):
        mls._load_url_index(tmp_path / "index.json")
    assert (tmp_path / "index.json").read_text() == "{bad"  # never moved away
    assert list(tmp_path.glob(".index.json.corrupt-*"))


def test_missing_url_index_with_map_records_is_rebuilt(tmp_path, _alerts):
    (tmp_path / f"{MAP_ID}.json").write_text(json.dumps(_map_rec()))
    idx = mls._load_url_index(tmp_path / "index.json")
    assert idx == {"https://x.example/m.jpg": f"{MAP_ID}.json"}
    assert json.loads((tmp_path / "index.json").read_text()) == idx
    assert any(c[0][1] == "index_rebuilt" for c in _alerts)


def test_verify_normalises_json_roundtrip(tmp_path):
    f = tmp_path / "index.json"
    f.write_text(json.dumps({"1": [1, 2], "a": "x"}))
    assert ec._verify_index_on_disk(f, {1: (1, 2), "a": "x"}) is None


def test_missing_url_index_is_empty(tmp_path):
    assert mls._load_url_index(tmp_path / "index.json") == {}


def test_append_shared_map_keeps_concurrent_change(tmp_path):
    f = tmp_path / f"{MAP_ID}.json"
    f.write_text(json.dumps(_map_rec(description="kept")))
    url = "https://x.example/m.jpg"
    out = map_common._append_shared_map(
        url, tmp_path, {url: f.name}, [{"book": "b", "paragraph_number": 1}]
    )
    assert out == f
    rec = json.loads(f.read_text())
    assert rec["description"] == "kept" and len(rec["references"]) == 1


def test_create_new_map_refused_is_not_indexed_and_image_removed(tmp_path, monkeypatch):
    img = tmp_path / "img.jpg"
    img.write_bytes(b"x")
    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock", lambda *a, **k: False
    )
    idx = {}
    out = map_common._create_new_map(
        "u", tmp_path, idx, [], lambda mid: {"MapID": mid, "local_image_path": str(img)}
    )
    assert out is None and idx == {} and not img.exists()


def test_map_depicted_store_keeps_other_fields(tmp_path):
    f = tmp_path / f"{MAP_ID}.json"
    f.write_text(json.dumps(_map_rec(description="d")))
    prov = map_depicted.provenance(
        "not_a_map", kind="k", model="m", request_id="r", image_url="u", found_in="f"
    )
    assert map_depicted.store(f, None, prov)
    rec = json.loads(f.read_text())
    assert rec["description"] == "d" and rec["depicted_provenance"]["model"] == "m"


def test_map_depicted_store_unreadable_alerts(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(map_depicted, "observe_error", lambda *a, **k: seen.append(a))
    f = tmp_path / f"{MAP_ID}.json"
    f.write_text("{bad")
    assert map_depicted.store(f, None, {"verdict": "x"}) is False
    assert seen and seen[0][1] == "read_failed"


def test_weather_id_deterministic_and_distinct():
    assert weather_id("1944-06-06_pid_A") == weather_id("1944-06-06_pid_A")
    assert weather_id("1944-06-06_pid_A") != weather_id("1944-06-06_pid_B")


def _weather(monkeypatch, wc):
    monkeypatch.setattr(wc, "_lookup_coordinates", lambda *a: (None, None, "P1", ""))


def test_weather_created_record_is_indexed_at_once_with_a_deterministic_id(
    tmp_path, monkeypatch
):
    from src.extraction import weather_central as wc

    _weather(monkeypatch, wc)
    index = {}
    mention = {
        "date": "1944-06-06",
        "DateID": "01M6W8ZCHP9A3NYBQSXBHDN9GA",
        "place_name": "Saint-Lo",
    }
    f = wc._find_or_create_weather(mention, tmp_path, index, tmp_path)
    on_disk = json.loads((tmp_path / "index.json").read_text())
    assert on_disk == index and list(on_disk.values()) == [f.name]
    key = next(iter(index))
    assert json.loads(f.read_text())["WeatherID"] == weather_id(key)


def test_weather_orphan_file_is_adopted_not_overwritten(tmp_path, monkeypatch):
    from src.extraction import weather_central as wc

    _weather(monkeypatch, wc)
    mention = {
        "date": "1944-06-06",
        "DateID": "01M6W8ZCHP9A3NYBQSXBHDN9GA",
        "place_name": "Saint-Lo",
    }
    f = wc._find_or_create_weather(mention, tmp_path, {}, tmp_path)
    rec = json.loads(f.read_text())
    rec["extracted_data"] = {"description": "rain"}
    f.write_text(json.dumps(rec))
    (tmp_path / "index.json").unlink()  # the crash: record written, index not
    index = {}
    f2 = wc._find_or_create_weather(dict(mention), tmp_path, index, tmp_path)
    assert f2 == f and len(list(tmp_path.glob("*.json"))) == 2
    assert json.loads(f2.read_text())["extracted_data"] == {"description": "rain"}
    assert json.loads((tmp_path / "index.json").read_text()) == index


def test_weather_refused_new_record_is_not_indexed(tmp_path, monkeypatch):
    from src.extraction import weather_central as wc

    _weather(monkeypatch, wc)
    monkeypatch.setattr(wc, "write_json_with_lock", lambda *a, **k: False)
    index = {}
    out = wc._find_or_create_weather(
        {
            "date": "1944-06-06",
            "DateID": "01M6W8ZCHP9A3NYBQSXBHDN9GA",
            "place_name": "X",
        },
        tmp_path,
        index,
        tmp_path,
    )
    assert out is None and index == {} and not (tmp_path / "index.json").exists()

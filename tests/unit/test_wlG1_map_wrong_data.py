"""Round WL group G1: map feature reading, linking and OpenSERP result handling."""

import json
import sys
from pathlib import Path

import pytest

from src.extraction import map_feature_links as links
from src.extraction import map_features as mf
from src.extraction import openserp_maps as om

MAP_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def _read(n):
    places = {"places": [{"label": f"Place {i}"} for i in range(n)]}
    return mf.Read({}, [("full", places)], ["r1"], "grok-test")


def test_features_over_the_cap_are_alerted_and_remembered(monkeypatch):
    warns = []
    monkeypatch.setattr(
        mf, "observe_warn_counted", lambda *a, **k: warns.append((a, k))
    )
    fc = mf.to_feature_collection(
        MAP_ID, _read(mf.MAX_FEATURES + 5), image_url=None, found_in=None
    )
    assert (
        len(fc["features"]) == mf.MAX_FEATURES
        and fc["provenance"]["features_dropped"] == 5
        and fc["provenance"]["features_truncated"]
    )
    assert warns[0][0][1] == "features_dropped"
    assert (
        warns[0][1]["kept"] == mf.MAX_FEATURES and warns[0][1]["dropped_over_cap"] == 5
    )


def test_a_map_within_the_cap_is_silent(monkeypatch):
    warns = []
    monkeypatch.setattr(mf, "observe_warn_counted", lambda *a, **k: warns.append(a))
    fc = mf.to_feature_collection(MAP_ID, _read(3), image_url=None, found_in=None)
    assert "features_truncated" not in fc["provenance"] and not warns


def test_a_cut_map_is_stored_with_the_flag_marked_read_and_not_read_again(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(links, "resolve", lambda *a, **k: {"unresolved": 0})
    monkeypatch.setattr(links, "build_geometry", lambda *a: None)
    monkeypatch.setattr(links, "collect_mentions", lambda *a: {})
    monkeypatch.setattr(links, "derive_extent", lambda *a: None)
    monkeypatch.setattr(links, "_report", lambda *a, **k: None)
    written = {}
    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock",
        lambda path, data, **k: written.update(data=data) or True,
    )
    monkeypatch.setattr(
        "src.utils.record_delta.persist_delta", lambda f, before, rec, name: True
    )
    linker = links.Linker(tmp_path)
    fc = mf.to_feature_collection(
        MAP_ID, _read(mf.MAX_FEATURES + 1), image_url=None, found_in=None
    )
    map_rec = {"MapID": MAP_ID}
    stats = links.persist(linker, tmp_path / "m.json", map_rec, fc)
    assert stats["complete"] is True
    assert written["data"]["provenance"]["features_truncated"] is True
    assert written["data"]["provenance"]["features_dropped"] == 1
    fp = map_rec["features_provenance"]
    assert fp["features_truncated"] is True and fp["features_dropped"] == 1
    assert mf.needs_features({**map_rec, "features_provenance": fp}) is False
    json.dumps(fc)  # the flag survives a JSON round trip (it is data, not an attribute)


def test_a_date_is_not_remembered_when_its_record_is_not_made(tmp_path, monkeypatch):
    from src.extraction import entity_writers as ew

    linker = links.Linker(tmp_path)
    monkeypatch.setattr(links, "_record_id", lambda f, field: None)
    monkeypatch.setattr(ew, "find_or_create_date", lambda *a, **k: tmp_path / "x.json")
    assert linker.date("1944-12-17") is None
    assert linker.refused == 1 and linker.created["dates"] == 0
    assert not linker._date_known(
        "1944-12-17"
    )  # still unknown: counted when it is made


def test_a_date_is_remembered_after_success(tmp_path, monkeypatch):
    from src.extraction import entity_writers as ew

    linker = links.Linker(tmp_path)
    monkeypatch.setattr(links, "_record_id", lambda f, field: "01D")
    monkeypatch.setattr(ew, "find_or_create_date", lambda *a, **k: tmp_path / "x.json")
    assert linker.date("1944-12-17") == "01D"
    assert linker.created["dates"] == 1 and linker._date_known("1944-12-17")


def test_an_unreadable_place_record_is_alerted(tmp_path, monkeypatch):
    bad = tmp_path / "p.json"
    bad.write_text("{not json", encoding="utf-8")
    warns = []
    monkeypatch.setattr(links, "observe_warn_counted", lambda *a, **k: warns.append(a))
    assert links._record_id(bad, "PlaceID") is None
    assert warns and warns[0][1] == "record_unreadable"


def test_fill_coordinates_counts_a_refused_write(tmp_path, monkeypatch):
    d = tmp_path / "map_features"
    d.mkdir()
    (d / "a.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(links, "build_geometry", lambda fc, c: True)
    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock", lambda *a, **k: False
    )
    errs = []
    monkeypatch.setattr(links, "observe_error", lambda *a, **k: errs.append(k))
    assert links.fill_coordinates(tmp_path) == 0
    assert errs and errs[0]["refused"] == 1


# --- openserp_maps --------------------------------------------------------------------------


def _good(url):
    return {"url": url, "title": "T", "engine": "google"}


def test_a_malformed_result_does_not_abort_the_place(monkeypatch):
    seen = []

    def fake(result, *a, **k):
        seen.append(result["url"])
        return True, 0

    monkeypatch.setattr(om, "_process_search_result", fake)
    warns = []
    monkeypatch.setattr(
        om, "observe_warn_counted", lambda *a, **k: warns.append((a, k))
    )
    monkeypatch.setattr(om, "observe_warn", lambda *a, **k: warns.append((a, k)))
    imported, skipped, unverified = om._process_results(
        [{"title": "bad"}, "str", _good("u1")],
        "Place", {}, None, "", None, 1, 1, None, Path("."), set(),
        (None, None, None, None), None,
    )  # fmt: skip
    assert imported == 1 and seen == ["u1"] and not unverified
    # one counted alert per malformed result (keyed by reason), no duplicate aggregate alert
    assert [w[0][1] for w in warns] == ["malformed_result", "malformed_result"]
    assert [w[1]["key"] for w in warns] == [("bad_url",), ("not_a_dict:str",)]


def test_a_real_bug_in_processing_is_not_swallowed(monkeypatch):
    def fake(*a, **k):
        raise KeyError("code bug")

    monkeypatch.setattr(om, "_process_search_result", fake)
    with pytest.raises(KeyError):
        om._process_results(
            [_good("u")], "P", {}, None, "", None, 1, 1, None, Path("."), set(),
            (None, None, None, None), None,
        )  # fmt: skip


def test_a_batch_collecting_signal_still_propagates(monkeypatch):
    from src.grok_client import BatchModeCollecting

    def fake(*a, **k):
        raise BatchModeCollecting()

    monkeypatch.setattr(om, "_process_search_result", fake)
    with pytest.raises(BatchModeCollecting):
        om._process_results(
            [_good("u")], "P", {}, None, "", None, 1, 1, None, Path("."), set(),
            (None, None, None, None), None,
        )  # fmt: skip


def test_duplicate_check_reads_utf8_and_skips_undecodable(tmp_path):
    (tmp_path / "a.json").write_bytes(b"\xff\xfe\x00bad")
    (tmp_path / "b.json").write_text(
        json.dumps({"external_source_url": "http://é"}), encoding="utf-8"
    )
    assert om._check_duplicate_map("http://é", tmp_path) is True


# --- the operator script --------------------------------------------------------------------


def _run_script(tmp_path, monkeypatch, fc_error, extra=()):
    from src.extraction import map_features

    sys.path.insert(0, str(Path("scripts").resolve()))
    import read_map_features as script

    img = tmp_path / "m.jpg"
    img.write_bytes(b"x")
    made = {}
    monkeypatch.setattr(
        map_features, "open_image", lambda p: type("I", (), {"size": (1, 1)})()
    )
    monkeypatch.setattr(map_features, "tile_grid", lambda i: [])
    monkeypatch.setattr(
        map_features, "read_map", lambda c, i: made.setdefault("c", c) and object()
    )
    fc = {"features": [], "legend": [], "map_number": "1", "map_title": "t"}
    monkeypatch.setattr(
        map_features,
        "to_feature_collection",
        lambda mid, *a, **k: made.update(mid=mid) or fc,
    )
    monkeypatch.setattr(
        "src.schemas.schema_contract._first_error", lambda e, r: fc_error
    )
    monkeypatch.setattr("src.grok_client.GrokClient", lambda cache_dir: cache_dir)
    rc = script.main([str(img), "--yes", *extra])
    return rc, made, img


def test_script_uses_a_new_ulid_the_grok_cache_and_exits_1_on_invalid(
    tmp_path, monkeypatch
):
    from src.schemas import is_ulid

    rc, made, img = _run_script(tmp_path, monkeypatch, "/x required")
    assert rc == 1 and not img.with_suffix(".features.json").exists()
    assert is_ulid(made["mid"]) and made["mid"] != "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    assert made["c"] == Path("cache/api")  # shared with map_link_source


def test_script_writes_a_valid_result_and_rejects_a_bad_map_id(tmp_path, monkeypatch):
    rc, _, img = _run_script(tmp_path, monkeypatch, "")
    assert rc == 0 and img.with_suffix(".features.json").exists()
    rc, _, _ = _run_script(tmp_path, monkeypatch, "", ("--map-id", "nope"))
    assert rc == 1

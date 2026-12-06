"""LWM L4: stable image contentLocation + one-pass url index; equipment stub creation under the
create lock with a deterministic id; suggestions append under the file lock."""

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from src.extraction import equipment as eq
from src.extraction import equipment_disambiguation as ed
from src.extraction import image_place_link as ipl

PLACE_A = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
PLACE_B = "01BX5ZZKBKACTAV9WEVGEMMVRY"


def _place(tmp_path, name, pid):
    f = tmp_path / f"{name}.json"
    f.write_text(json.dumps({"PlaceID": pid}))
    return f


def _images(tmp_path, n=3):
    d = tmp_path / "images"
    d.mkdir()
    for i in range(n):
        (d / f"img{i}.json").write_text(
            json.dumps({"url": f"u{i}", "ImageID": f"01JD{i:022d}"})
        )
    (d / "index.json").write_text("{}")
    return d


@pytest.fixture(autouse=True)
def _clean():
    ipl._IMAGE_URL_INDEX.clear()
    eq._CREATED_THIS_RUN.clear()
    yield
    ipl._IMAGE_URL_INDEX.clear()
    eq._CREATED_THIS_RUN.clear()


def test_content_location_is_stable_across_names_and_runs(tmp_path):
    _images(tmp_path)
    a, b = _place(tmp_path, "a", PLACE_A), _place(tmp_path, "b", PLACE_B)
    assert ipl._set_image_content_location(tmp_path, "u1", a, "A") is True
    # a later place (or a later run, other name order) does not flip it
    assert ipl._set_image_content_location(tmp_path, "u1", b, "B") is False
    assert ipl._set_image_content_location(tmp_path, "u1", a, "A") is False
    rec = json.loads((tmp_path / "images" / "img1.json").read_text())
    assert rec["contentLocation"] == {"PlaceID": PLACE_A, "name": "A"}


def test_url_index_reads_each_record_once(tmp_path):
    d = _images(tmp_path, 5)
    reads = []
    real = Path.read_text

    def spy(self, *a, **k):
        reads.append(self.name)
        return real(self, *a, **k)

    with patch.object(Path, "read_text", spy):
        for i in range(5):
            assert ipl._find_image_record_by_url(d, f"u{i}").name == f"img{i}.json"
    assert len(reads) == 5  # one pass, not one per lookup
    assert ipl._find_image_record_by_url(d, "missing") is None


def test_url_index_refreshes_when_directory_changes(tmp_path):
    d = _images(tmp_path, 1)
    assert ipl._find_image_record_by_url(d, "new") is None
    (d / "zz.json").write_text(json.dumps({"url": "new"}))
    import os

    os.utime(d, ns=(1, d.stat().st_mtime_ns + 10**9))
    assert ipl._find_image_record_by_url(d, "new").name == "zz.json"


def test_duplicate_url_first_sorted_record_wins(tmp_path):
    d = tmp_path / "images"
    d.mkdir()
    (d / "b.json").write_text(json.dumps({"url": "u"}))
    (d / "a.json").write_text(json.dumps({"url": "u"}))
    assert ipl._find_image_record_by_url(d, "u").name == "a.json"


def test_set_content_location_failure_is_alerted_with_note(tmp_path):
    _images(tmp_path)
    p = _place(tmp_path, "a", PLACE_A)
    with patch.object(ipl, "_find_image_record_by_url", side_effect=OSError("x")):
        with patch.object(ipl, "observe_warn_counted") as w:
            assert ipl._set_image_content_location(tmp_path, "u1", p, "A") is False
    assert w.call_args.kwargs["note"]


def test_stub_id_is_deterministic_and_name_normalised():
    assert eq._stub_equipment_id("M26 Pershing") == eq._stub_equipment_id(
        "m26  pershing"
    )
    assert eq._stub_equipment_id("M26 Pershing") != eq._stub_equipment_id("M4 Sherman")
    assert eq._stub_equipment_id("!!!")  # no letters: random ULID, still valid


def test_autocreate_registers_and_is_not_duplicated(tmp_path):
    out = tmp_path
    idx_a, idx_b = {}, {}  # two chapter threads, own index snapshots
    with patch.object(eq, "_enrich_on_identity"):
        id1 = eq._autocreate_minimal_equipment("M26 Pershing", idx_a, out, None, None)
        id2 = eq._autocreate_minimal_equipment("M26 Pershing", idx_b, out, None, None)
    assert id1 and id1 == id2
    assert len(list(out.glob("*.json"))) == 1
    assert "M26 Pershing" in eq._CREATED_THIS_RUN


def test_autocreate_parallel_threads_make_one_file(tmp_path):
    ids = []

    def run():
        ids.append(
            eq._autocreate_minimal_equipment("Jagdpanther", {}, tmp_path, None, None)
        )

    # patched ONCE around the threads: a patch.object per thread races its own restore and can
    # leave the mock installed for every later test
    with patch.object(eq, "_enrich_on_identity"):
        ts = [threading.Thread(target=run) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    assert len(set(ids)) == 1 and None not in ids
    assert len(list(tmp_path.glob("*.json"))) == 1


def test_two_tasks_same_stub_same_file_never_overwritten(tmp_path):
    with patch.object(eq, "_enrich_on_identity"):
        first = eq._autocreate_minimal_equipment(
            "Wespe", {}, tmp_path, None, {"EventID": "E"}
        )
    f = next(tmp_path.glob("*.json"))
    rec = json.loads(f.read_text())
    rec["event_mentions"] = [{"MentionID": "kept"}]
    f.write_text(json.dumps(rec))
    eq._CREATED_THIS_RUN.clear()  # a second task: no shared memory
    with patch.object(eq, "_enrich_on_identity"):
        second = eq._autocreate_minimal_equipment("Wespe", {}, tmp_path, None, None)
    assert first == second
    assert json.loads(f.read_text())["event_mentions"] == [{"MentionID": "kept"}]


def test_index_rebuild_failure_is_alerted_not_raised(tmp_path):
    with patch.object(eq, "generate_equipment_index", side_effect=OSError("disk")):
        with patch.object(eq, "observe_error") as err:
            eq._rebuild_index_alerted(tmp_path)
    assert err.call_args.args[:2] == ("equipment", "index_generation_failed")
    assert err.call_args.kwargs["note"]


def test_suggestions_append_whole_lines_from_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(ed, "_SUGGESTIONS_PATH", tmp_path / "s.jsonl")
    res = {"canonical_name": "X", "confidence": 0.9}
    ts = [
        threading.Thread(target=ed._write_suggestion, args=(f"r{i}", res))
        for i in range(20)
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    lines = (tmp_path / "s.jsonl").read_text().splitlines()
    assert len(lines) == 20 and all(
        json.loads(x)["canonical_name"] == "X" for x in lines
    )


def test_suggestions_failure_is_counted_with_note(tmp_path, monkeypatch):
    monkeypatch.setattr(ed, "_SUGGESTIONS_PATH", tmp_path / "s.jsonl")
    with patch("builtins.open", side_effect=OSError("full")):
        with patch("src.utils.observe.observe_warn_counted") as w:
            ed._write_suggestion("r", {"canonical_name": "X"})
    assert w.call_args.kwargs["note"]


def test_equipment_stub_id_is_pinned():
    from src.utils.deterministic_ids import equipment_stub_id

    assert equipment_stub_id("M4A3 Sherman (76mm)") == "0PHFTCA5X8E1YX4G712VFT5J57"
    assert equipment_stub_id("m4a3  sherman 76mm") == "0PHFTCA5X8E1YX4G712VFT5J57"
    assert equipment_stub_id("!!!") is None


def test_unreadable_existing_stub_is_alerted_not_overwritten(tmp_path):
    with patch.object(eq, "_enrich_on_identity"):
        eq._autocreate_minimal_equipment("Wespe", {}, tmp_path, None, None)
    f = next(tmp_path.glob("*.json"))
    f.write_text("{not json")
    eq._CREATED_THIS_RUN.clear()
    with (
        patch.object(eq, "_enrich_on_identity"),
        patch("src.utils.observe.observe_error") as err,
    ):
        eq._autocreate_minimal_equipment("Wespe", {}, tmp_path, None, None)
    assert f.read_text() == "{not json"
    assert any(c.args[1] == "stub_file_unreadable" for c in err.call_args_list)

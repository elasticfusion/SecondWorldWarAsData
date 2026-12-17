# ruff: noqa: F811
"""R2: undo resets the name index and marks the record; merge routes the index through
persist_index and writes its undo material atomically; undo_merge / restore_s3_versions nits.
"""

import importlib.util
import json
import threading
from pathlib import Path
from unittest import mock

import pytest

from src.dedup import merge as M
from src.extraction._entity_common import EntityFileCorrupt, IndexWriteVerifyFailed
from src.utils import observe
from tests.unit.test_wdL2_undo_merge import (  # noqa: F401  (fixtures + helpers)
    L,
    W,
    _env,
    _get,
    _put,
    mod,
    run,
    s3,
    scenario,
    storage,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def seen(monkeypatch):
    sent = []
    monkeypatch.setattr(M, "observe_error", lambda s, e, **k: sent.append((e, k)))
    return sent


# --- 1. undo resets the name index ------------------------------------------------------------


def _with_index(s3, **entries):
    _put(s3, "output/places/index.json", entries)


def test_undo_points_the_loser_name_back_at_the_loser(mod, s3, storage):
    scenario(mod, s3)
    _with_index(s3, **{"loser town": "Winner.json", "winner": "Winner.json"})
    rpt = run(mod, storage, apply=True)
    assert rpt["ok"], rpt
    idx = _get(s3, "output/places/index.json")
    assert idx == {"loser town": "Loser.json", "winner": "Winner.json"}


def test_index_step_is_dry_run_idempotent_and_leaves_other_entries(mod, s3, storage):
    scenario(mod, s3)
    _with_index(s3, **{"loser town": "Winner.json"})
    plan = run(mod, storage)
    step = next(s for s in plan["steps"] if s["step"] == "index")
    assert step["status"] == "planned"
    assert _get(s3, "output/places/index.json") == {"loser town": "Winner.json"}
    # an entry that names something else is a later writer's: left
    _with_index(s3, **{"loser town": "Other.json"})
    rpt = run(mod, storage, apply=True)
    assert _get(s3, "output/places/index.json") == {"loser town": "Other.json"}
    assert next(s for s in rpt["steps"] if s["step"] == "index")["status"] == "done"


def test_no_index_is_not_a_failure(mod, s3, storage):
    scenario(mod, s3)
    assert run(mod, storage, apply=True)["ok"]


# --- 4. undo_merge nits ------------------------------------------------------------------------


def test_undone_record_is_marked_and_refused_next_time(mod, s3, storage):
    scenario(mod, s3)
    assert run(mod, storage, apply=True)["ok"]
    rec = _get(s3, "dedup/backups/places/Loser.json.merge.json")
    assert rec["undone_at"]
    with pytest.raises(mod.UndoRefused, match="already undone"):
        run(mod, storage, apply=True)


def test_dry_run_and_failed_run_do_not_mark(mod, s3, storage):
    scenario(mod, s3)
    run(mod, storage)
    assert "undone_at" not in _get(s3, "dedup/backups/places/Loser.json.merge.json")


def test_bad_merged_at_is_a_clear_refusal(mod):
    with pytest.raises(mod.UndoRefused, match="merged_at"):
        mod._parse_time("not-a-time")
    with pytest.raises(mod.UndoRefused, match="merged_at"):
        mod._parse_time(None)


def test_winner_file_is_checked_before_the_version_lookup(mod, s3, storage):
    scenario(mod, s3, record=False)
    with pytest.raises(mod.UndoRefused, match="plain file name"):
        mod.context_without_record(
            storage,
            "places",
            "Loser.json",
            "../x.json",
            mock.Mock(lookup=lambda e, i: W),
        )


def test_find_winner_counts_unreadable_records(mod, monkeypatch):
    st = mock.Mock()
    st.list_files.return_value = ["output/places/a.json", "output/places/b.json"]

    def read(key):
        raise OSError("boom")

    st.read_json.side_effect = read
    with pytest.raises(mod.UndoRefused, match=r"2 record\(s\) could not be read"):
        mod.find_winner_file(st, "places", W)
    assert observe.counted_warning_totals("undo_merge", "winner_scan_unreadable")


# --- 5. restore --max ---------------------------------------------------------------------------


def test_restore_rejects_max_below_one():
    spec = importlib.util.spec_from_file_location(
        "restore_s3_versions", ROOT / "scripts" / "restore_s3_versions.py"
    )
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    with pytest.raises(SystemExit):
        m.main(["--prefix", "output/x/", "--at", "2026-01-01T00:00:00", "--max", "0"])


# --- 2. update_index through persist_index ------------------------------------------------------


def test_update_index_merges_under_the_lock_and_reads_back(tmp_path):
    (tmp_path / "places").mkdir()
    idx = tmp_path / "places" / "index.json"  # places key on the lower-cased name
    idx.write_text(json.dumps({"a": "a.json"}))
    M.update_index(idx, "  Old Name ", "w.json")
    assert json.loads(idx.read_text()) == {"a": "a.json", "old name": "w.json"}


def test_update_index_raises_on_an_unreadable_index_and_leaves_it(tmp_path):
    idx = tmp_path / "index.json"
    idx.write_text("{not json")
    with pytest.raises(EntityFileCorrupt):
        M.update_index(idx, "x", "w.json")
    assert idx.read_text() == "{not json"


def test_update_index_two_writers_both_survive(tmp_path):
    idx = tmp_path / "index.json"
    idx.write_text("{}")
    ts = [
        threading.Thread(target=M.update_index, args=(idx, f"n{i}", f"{i}.json"))
        for i in range(8)
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(json.loads(idx.read_text())) == 8


def _people(tmp_path):
    people = tmp_path / "output" / "people"
    people.mkdir(parents=True)
    (people / "index.json").write_text("{}")
    for fn, pid, name in (
        ("a.json", "01" + "A" * 24, "A"),
        ("b.json", "01" + "B" * 24, "B"),
    ):
        (people / fn).write_text(
            json.dumps({"PersonID": pid, "name": name, "event_mentions": []})
        )
    return people, [
        {"filename": "a.json", "name": "A"},
        {"filename": "b.json", "name": "B"},
    ]


def test_merge_keeps_the_loser_when_the_index_cannot_be_updated(tmp_path, seen):
    people, entries = _people(tmp_path)
    with mock.patch.object(
        M,
        "update_index",
        side_effect=IndexWriteVerifyFailed(people / "index.json", "x"),
    ):
        M.do_merge(people, entries, 0)
    assert (people / "b.json").exists()
    assert [e for e, _ in seen].count("index_update_failed") == 1


def test_merge_with_an_unreadable_index_alerts_and_keeps_the_loser(tmp_path, seen):
    people, entries = _people(tmp_path)
    (people / "index.json").write_text("{broken")
    with mock.patch("src.utils.entity_records.report_corrupt"):
        M.do_merge(people, entries, 0)
    assert (people / "b.json").exists()
    assert "index_update_failed" in [e for e, _ in seen]


# --- 3. _record_merge: read under lock, atomic writes ------------------------------------------


def test_read_pre_merge_reads_under_the_file_lock(tmp_path):
    f = tmp_path / "w.json"
    f.write_bytes(b'{"a": 1}')
    with mock.patch("src.utils.file_lock._exclusive") as ex:
        assert M.read_pre_merge(f) == b'{"a": 1}'
    ex.assert_called_once_with(f)


def test_record_merge_writes_atomically_and_failure_keeps_the_loser(tmp_path, seen):
    ent = tmp_path / "output" / "people"
    ent.mkdir(parents=True)
    loser, winner = ent / "l.json", ent / "w.json"
    loser.write_text("{}")
    with mock.patch("src.utils.file_lock._atomic_write_json") as aw:
        with mock.patch("src.utils.file_lock.atomic_write_bytes") as ab:
            assert M._record_merge(loser, winner, b'{"k": 1}', "L", "W")
    assert aw.call_args.args[0].name == "l.json.merge.json"
    assert ab.call_args.args[0].name == "w.json.pre-merge.l.json"
    with mock.patch(
        "src.utils.file_lock.atomic_write_bytes", side_effect=OSError("full")
    ):
        assert M._record_merge(loser, winner, b'{"k": 1}', "L", "W") is False
    assert [e for e, _ in seen] == ["merge_record_failed"]


def test_record_merge_files_hold_the_pre_merge_and_record(tmp_path):
    ent = tmp_path / "output" / "people"
    ent.mkdir(parents=True)
    loser, winner = ent / "l.json", ent / "w.json"
    assert M._record_merge(loser, winner, b'{"k": 1}', "L", "W")
    b = tmp_path / "dedup" / "backups" / "people"
    assert json.loads((b / "w.json.pre-merge.l.json").read_text()) == {"k": 1}
    assert json.loads((b / "l.json.merge.json").read_text())["loser_id"] == "L"

"""Group L11: a refused write is honoured (nothing indexed / counted / stamped), the entity indexes
are merged under the lock, and slow enrichment never runs while a record's lock is held.
"""

import asyncio
import copy
import json
from pathlib import Path
from unittest import mock

import pytest

from src.extraction import batch_parallel as bp
from src.extraction import casualties as cas
from src.extraction import date_summary as ds
from src.extraction import dates as dates_mod
from src.extraction import event_provenance as ep
from src.extraction import logistics as lg
from src.extraction import people as pe
from src.extraction import people_groups as pg
from src.extraction import places as pl
from src.extraction import source_section as ss
from src.extraction import source_section_media as ssm
from src.grok_client import BatchModeCollecting
from src.utils import file_lock

PID = "01HX7YZABCDEFGHJKMNPQRSTVW"


def _read(p):
    return json.loads(Path(p).read_text())


def _refuse(monkeypatch):
    """The schema guard refuses every save (what write_json_with_lock/locked_json do on a block)."""
    monkeypatch.setattr(file_lock, "_guarded_save", lambda *a, **k: False)


# --- batch_parallel: the entity index is merged under the cross-process lock ------------------


def test_batch_extract_merges_the_index_and_keeps_a_concurrent_entry(tmp_path):
    (tmp_path / "people").mkdir()
    index_file = tmp_path / "people" / "index.json"
    index_file.write_text(json.dumps({"old": "old.json"}))

    def process(*args, **kw):
        index = args[6]
        # another process adds its entry to the on-disk index while this one works
        index_file.write_text(json.dumps({"old": "old.json", "other": "other.json"}))
        index["mine"] = "mine.json"
        return {"count": 1, "links": {}}

    class Client:
        def extract_json(self, *a, **k):
            return {"people": []}

    async def run():
        return await bp._batch_extract(
            {"Event": {"EventID": "E", "Sub-events": [{"Sub-eventID": "S"}]}},
            Client(),
            tmp_path,
            "people",
            "people",
            "H",
            "people",
            "x",
            mock.Mock(),
            mock.Mock(),
            book_meta={"book": "B"},
        )

    with (
        mock.patch.object(bp, "_process_batch_response", side_effect=process),
        mock.patch.object(bp, "_build_date_id_lookup", return_value={}),
    ):
        assert asyncio.run(run())["count"] == 1
    assert _read(index_file) == {
        "old": "old.json",
        "other": "other.json",
        "mine": "mine.json",
    }


def test_batch_extract_alerts_and_raises_when_the_index_write_is_refused(
    tmp_path, monkeypatch
):
    from src.extraction._entity_common import IndexWriteVerifyFailed

    (tmp_path / "people").mkdir()
    (tmp_path / "people" / "index.json").write_text("{}")
    _refuse(monkeypatch)

    def process(*args, **kw):
        args[6]["mine"] = "mine.json"
        return {"count": 1, "links": {}}

    class Client:
        def extract_json(self, *a, **k):
            return {"people": []}

    async def run():
        return await bp._batch_extract(
            {"Event": {"EventID": "E", "Sub-events": [{"Sub-eventID": "S"}]}},
            Client(),
            tmp_path,
            "people",
            "people",
            "H",
            "people",
            "x",
            mock.Mock(),
            mock.Mock(),
            book_meta={"book": "B"},
        )

    with (
        mock.patch.object(bp, "_process_batch_response", side_effect=process),
        mock.patch.object(bp, "_build_date_id_lookup", return_value={}),
        pytest.raises(IndexWriteVerifyFailed),
    ):
        asyncio.run(run())


# --- people: enrichment runs on a copy with NO lock held; merge keeps a concurrent write -------


def _person_file(tmp_path, **extra):
    d = tmp_path / "output" / "people"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "able_AAAA.json"
    f.write_text(json.dumps({"PersonID": PID, "name": "Able", **extra}))
    return f


def _lock_held(path) -> bool:
    """True when the record's file lock is held by someone else right now."""
    from src.utils import file_lock as fl

    try:
        with fl.locked_json(path):
            return False
    except Exception:  # noqa: BLE001 - a timeout / refusal means it is held
        return True


def test_update_existing_person_enriches_outside_the_lock_and_keeps_concurrent_write(
    tmp_path,
):
    f = _person_file(tmp_path, event_mentions=[])
    seen = {}

    def enrich(data, client, prefetched=False):
        # slow network work: the record must NOT be locked, and another writer gets in
        seen["locked"] = _lock_held_nonblocking(f)
        other = _read(f)
        other["other_writer_field"] = "kept"
        f.write_text(json.dumps(other))
        data["biographical_profile"] = {"summary": "enriched"}

    with (
        mock.patch.object(pe, "_enrich_person_phase2", side_effect=enrich),
        mock.patch.object(file_lock, "_validate_entity", return_value=True),
    ):
        assert pe._update_existing_person(
            f, {"name": "Able", "event_mentions": []}, "Able", PID, object()
        )
    assert seen["locked"] is False
    out = _read(f)
    assert out["other_writer_field"] == "kept"
    assert out["biographical_profile"] == {"summary": "enriched"}


def _lock_held_nonblocking(path) -> bool:
    """Try to take the file lock; if this thread cannot get it at once it is held elsewhere."""
    import threading

    got = []

    def attempt():
        try:
            with file_lock.locked_json(path):
                got.append(True)
        except Exception:  # noqa: BLE001
            got.append(False)

    t = threading.Thread(target=attempt)
    t.start()
    t.join(2)
    return t.is_alive() or not got or got[0] is False


def test_update_existing_person_invalid_record_alerts_and_is_not_saved(tmp_path):
    f = _person_file(tmp_path)
    before = f.read_text()
    with (
        mock.patch.object(pe, "_enrich_person_phase2"),
        mock.patch.object(pe, "Person", side_effect=ValueError("bad field")),
        mock.patch.object(pe, "observe_error") as alert,
    ):
        assert (
            pe._update_existing_person(
                f, {"name": "Able", "event_mentions": []}, "Able", PID, None
            )
            is False
        )
    assert f.read_text() == before
    assert alert.call_args.args[:2] == ("people", "person_invalid")
    assert "re-run" in alert.call_args.kwargs["note"]


def test_update_existing_person_refused_save_is_not_counted_updated(
    tmp_path, monkeypatch
):
    f = _person_file(tmp_path)
    _refuse(monkeypatch)
    with mock.patch.object(pe, "_enrich_person_phase2"):
        updated = pe._update_existing_person(
            f, {"name": "Able", "event_mentions": []}, "Able", PID, None
        )
    assert updated is False
    index = {"able": f.name}
    with mock.patch.object(pe, "_update_existing_person", return_value=False):
        assert pe._process_person({"name": "Able"}, f.parent, index, None, False) == (
            False,
            False,
        )


def test_a_batch_collect_propagates_before_anything_is_written(tmp_path):
    f = _person_file(tmp_path)
    before = f.read_text()
    with mock.patch.object(
        pe, "_enrich_person_phase2", side_effect=BatchModeCollecting("q")
    ):
        with pytest.raises(BatchModeCollecting):
            pe._update_existing_person(f, {"name": "Able"}, "Able", PID, object())
    assert f.read_text() == before


def test_batch_apply_enriches_outside_the_lock_and_keeps_a_concurrent_write(tmp_path):
    f = _person_file(tmp_path)
    seen = {}

    def enrich(data, client, prefetched=False):
        seen["locked"] = _lock_held_nonblocking(f)
        other = _read(f)
        other["aliases"] = ["Abe"]
        f.write_text(json.dumps(other))
        data["biographical_profile"] = {"summary": "enriched"}

    with (
        mock.patch.object(pe, "_enrich_person_phase2", side_effect=enrich),
        mock.patch.object(file_lock, "_validate_entity", return_value=True),
    ):
        pe._enrich_person_batch_apply(f, object())
    assert seen["locked"] is False
    out = _read(f)
    assert out["aliases"] == ["Abe"]
    assert out["biographical_profile"] == {"summary": "enriched"}


def test_batch_apply_invalid_person_alerts_and_is_not_saved(tmp_path):
    f = _person_file(tmp_path)
    before = f.read_text()
    with (
        mock.patch.object(pe, "_enrich_person_phase2"),
        mock.patch.object(pe, "Person", side_effect=ValueError("bad")),
        mock.patch.object(pe, "observe_error") as alert,
    ):
        pe._enrich_person_batch_apply(f, object())
    assert f.read_text() == before
    assert alert.call_args.args[:2] == ("people", "person_invalid")


def test_backfill_identity_counts_a_refused_repair_as_blocked_not_fixed(
    tmp_path, monkeypatch
):
    d = tmp_path / "people"
    d.mkdir()
    (d / "Nameless.json").write_text(json.dumps({"event_mentions": []}))
    _refuse(monkeypatch)
    with mock.patch.object(pe, "observe_error") as alert:
        scanned, fixed = pe.backfill_people_identity(d)
    assert (scanned, fixed) == (1, 0)
    assert alert.call_args.args[:2] == ("people", "identity_backfill_blocked")


def test_backfill_identity_repairs_under_the_lock(tmp_path):
    d = tmp_path / "people"
    d.mkdir()
    (d / "Nameless.json").write_text(json.dumps({"event_mentions": []}))
    with mock.patch.object(file_lock, "_validate_entity", return_value=True):
        assert pe.backfill_people_identity(d) == (1, 1)
    rec = _read(d / "Nameless.json")
    assert rec["name"] == "Nameless" and rec["PersonID"]


# --- people_groups ----------------------------------------------------------------------------


def test_group_merge_refused_save_is_not_reported_saved(tmp_path, monkeypatch):
    groups = tmp_path / "people_groups"
    groups.mkdir()
    gf = groups / "g.json"
    gf.write_text(json.dumps({"GroupID": PID, "group_name": "1st Div"}))
    (groups / "index.json").write_text(json.dumps({"1st div": "g.json"}))
    _refuse(monkeypatch)
    with mock.patch.object(pg, "require_name_key", return_value="1st div"):
        out = pg._save_group(
            groups,
            groups / "index.json",
            {"group_name": "1st Div", "event_mentions": []},
            "B",
            "A",
            "",
        )
    assert out is None


def test_group_new_file_is_not_reported_when_the_index_save_is_refused(
    tmp_path, monkeypatch
):
    groups = tmp_path / "people_groups"
    groups.mkdir()
    (groups / "index.json").write_text("{}")
    monkeypatch.setattr(pg, "_create_new_group", lambda *a, **k: "new.json")
    _refuse(monkeypatch)
    with mock.patch.object(pg, "require_name_key", return_value="new group"):
        out = pg._save_group(
            groups,
            groups / "index.json",
            {"group_name": "New Group", "event_mentions": []},
            "B",
            "A",
            "",
        )
    assert out is None
    assert _read(groups / "index.json") == {}


def test_unsaved_groups_leave_the_event_unmarked_and_alert(tmp_path):
    with (
        mock.patch.object(pg, "_save_group", return_value=None),
        mock.patch.object(pg, "observe_error") as alert,
        mock.patch.object(pg, "observe_extraction"),
    ):
        n = pg._enrich_and_save_groups([{"group_name": "x"}], tmp_path, "B", "A", "")
        assert n == 1
        pg._alert_groups_unsaved(n, [{}], {"Event": {"EventID": "E"}}, Path("e.json"))
    assert alert.call_args.args[:2] == ("groups", "save_failed")
    assert "re-run" in alert.call_args.kwargs["note"]


# --- places: network build runs with NO lock; refused index save is not handed out ------------


def _place_record(pid=PID):
    return {"PlaceID": pid, "current_name": "Utah"}


def test_find_or_create_place_builds_outside_the_index_lock(tmp_path):
    seen = {}

    def build(name, mention):
        seen["locked"] = _lock_held_nonblocking(tmp_path / "index.json")
        return _place_record()

    with (
        mock.patch.object(pl, "_build_new_place_record", side_effect=build),
        mock.patch.object(file_lock, "_validate_entity", return_value=True),
    ):
        out = pl._find_or_create_place("Utah", {}, tmp_path, {})
    assert seen["locked"] is False
    assert _read(tmp_path / "index.json") == {"utah": out.name}
    assert out.exists()


def test_find_or_create_place_race_keeps_the_winners_record(tmp_path):
    def build(name, mention):
        # another writer creates the place while this one is on the network
        (tmp_path / "index.json").write_text(json.dumps({"utah": "winner.json"}))
        return _place_record()

    with mock.patch.object(pl, "_build_new_place_record", side_effect=build):
        out = pl._find_or_create_place("Utah", {}, tmp_path, {})
    assert out.name == "winner.json"
    assert sorted(p.name for p in tmp_path.glob("*.json")) == ["index.json"]


def test_find_or_create_place_refused_index_save_raises(tmp_path):
    real_save = file_lock._guarded_save

    def guarded(path, data):
        return False if Path(path).name == "index.json" else real_save(path, data)

    with (
        mock.patch.object(pl, "_build_new_place_record", return_value=_place_record()),
        mock.patch.object(file_lock, "_validate_entity", return_value=True),
        mock.patch.object(file_lock, "_guarded_save", side_effect=guarded),
        pytest.raises(RuntimeError, match="index entry"),
    ):
        pl._find_or_create_place("Utah", {}, tmp_path, {})


# --- dates --------------------------------------------------------------------------------------


def test_a_refused_date_record_is_not_indexed_and_raises(tmp_path):
    index: dict = {}
    with (
        mock.patch.object(dates_mod, "write_json_with_lock", return_value=False),
        pytest.raises(dates_mod.DateRecordRefused),
    ):
        dates_mod._find_or_create_date({"date_start": "1944-06-06"}, tmp_path, index)
    assert index == {}


def test_extract_dates_merges_the_index_under_the_lock(tmp_path):
    ev = tmp_path / "e-event.json"
    ev.write_text(
        json.dumps({"Chapter": "c", "Event": {"EventID": "E", "Sub-events": []}})
    )
    d = tmp_path / "dates"
    d.mkdir()
    (d / "index.json").write_text(json.dumps({"a": "a.json"}))

    def fake_sub(*args, **kw):
        (d / "index.json").write_text(json.dumps({"a": "a.json", "other": "o.json"}))
        args[5]["mine"] = "m.json"
        return 1

    ev.write_text(
        json.dumps({"Chapter": "c", "Event": {"EventID": "E", "Sub-events": [{}]}})
    )
    with (
        mock.patch.object(dates_mod, "load_book_metadata", return_value=("B", "A", "")),
        mock.patch.object(
            dates_mod, "_extract_dates_for_sub_event", side_effect=fake_sub
        ),
        mock.patch("src.extraction._entity_common.require_book_provenance"),
        mock.patch.object(dates_mod, "observe_extraction"),
    ):
        dates_mod.extract_dates(ev, object(), d)
    assert _read(d / "index.json") == {
        "a": "a.json",
        "other": "o.json",
        "mine": "m.json",
    }


# --- event_provenance ---------------------------------------------------------------------------


def _event_file(tmp_path):
    f = tmp_path / "c-event.json"
    f.write_text(
        json.dumps(
            {"Event": {"EventID": "E1", "Sub-events": [{"Sub-eventID": "S1"}]}, "n": 1}
        )
    )
    return f


def test_event_stamp_is_applied_to_the_current_event_under_the_lock(tmp_path):
    f = _event_file(tmp_path)
    real = ep._load_event

    def load(path):
        out = real(path)
        # a concurrent writer changes the event after our first read
        cur = _read(path)
        cur["added_by_other"] = True
        path.write_text(json.dumps(cur))
        return out

    with (
        mock.patch.object(ep, "_load_event", side_effect=load),
        mock.patch.object(file_lock, "_validate_entity", return_value=True),
    ):
        assert ep._stamp_one_event(f, {"E1": "SID"}) == "stamped"
    out = _read(f)
    assert out["added_by_other"] is True
    assert out["Event"]["SourceSectionID"] == "SID"
    assert out["Event"]["Sub-events"][0]["SourceSectionID"] == "SID"


def test_event_stamp_refused_save_is_not_counted(tmp_path, monkeypatch):
    f = _event_file(tmp_path)
    _refuse(monkeypatch)
    assert ep._stamp_one_event(f, {"E1": "SID"}) == "write_failed"


def test_one_failing_event_does_not_stop_the_walk(tmp_path):
    content = tmp_path / "content" / "b"
    content.mkdir(parents=True)
    for n in ("a", "b"):
        (content / f"{n}-event.json").write_text(
            json.dumps({"Event": {"EventID": n, "Sub-events": []}})
        )
    calls = []

    def stamp(path, index):
        calls.append(path.name)
        if path.name == "a-event.json":
            raise OSError("disk")
        return "stamped"

    with (
        mock.patch.object(ep, "_build_event_section_index", return_value={"x": "y"}),
        mock.patch.object(ep, "_stamp_one_event", side_effect=stamp),
        mock.patch("src.utils.observe.observe_error") as warn,
    ):
        assert ep.stamp_event_source_sections(tmp_path) == 1
    assert sorted(calls) == ["a-event.json", "b-event.json"]
    assert warn.called


# --- date_summary -------------------------------------------------------------------------------


def test_date_summary_keeps_a_mention_added_while_grok_ran(tmp_path):
    d = tmp_path / "dates"
    d.mkdir()
    f = d / "d.json"
    f.write_text(
        json.dumps({"DateID": PID, "date_start": "1944-06-06", "event_mentions": []})
    )

    def gen(data, client):
        cur = _read(f)
        cur["event_mentions"].append({"x": 1})
        f.write_text(json.dumps(cur))
        data["summary"] = "s"
        data["summary_mention_count"] = 0

    with (
        mock.patch.object(ds, "generate_date_summary", side_effect=gen),
        mock.patch.object(file_lock, "_validate_entity", return_value=True),
    ):
        assert ds.summarize_dates(d, object(), max_workers=1) == 1
    out = _read(f)
    assert out["summary"] == "s"
    assert out["event_mentions"] == [{"x": 1}]


def test_date_summary_refused_write_is_not_counted(tmp_path, monkeypatch):
    d = tmp_path / "dates"
    d.mkdir()
    (d / "d.json").write_text(json.dumps({"DateID": PID, "event_mentions": []}))

    def gen(data, client):
        data["summary"] = "s"

    _refuse(monkeypatch)
    with mock.patch.object(ds, "generate_date_summary", side_effect=gen):
        assert ds.summarize_dates(d, object(), max_workers=1) == 0


# --- casualties ---------------------------------------------------------------------------------


def test_a_refused_casualty_is_unsaved_and_the_event_is_not_marked(tmp_path):
    c = {"CasualtyID": PID, "type": "killed", "source": {}}
    with mock.patch("src.utils.file_lock.write_json_with_lock", return_value=False):
        assert cas._save_casualty(c, tmp_path) is False
        assert cas._save_new([c], tmp_path) == 1
    from src.utils.chunked_extract import ChunksDropped

    with (
        mock.patch.object(cas, "observe_error") as alert,
        pytest.raises(ChunksDropped),
    ):
        cas._raise_if_unsaved(1, Path("e-event.json"))
    assert alert.call_args.args[:2] == ("casualties", "save_failed")
    cas._raise_if_unsaved(0, Path("e-event.json"))  # nothing unsaved: no raise


# --- logistics ----------------------------------------------------------------------------------
# (the refused-write path is covered through the dedup key in test below)


def test_logistics_source_does_not_remember_a_refused_write():
    src = Path(lg.__file__).read_text()
    refused = src.index("exclude_none=True)):")
    assert "return False" in src[refused : refused + 400]
    assert src.index("existing_keys.add(dedup_key)") > refused


# --- source_section -----------------------------------------------------------------------------


def test_section_commit_writes_only_changed_fields_onto_the_current_record(tmp_path):
    ev_dir = tmp_path / "book"
    ev_dir.mkdir()
    path = ev_dir / "sec.json"
    path.write_text(json.dumps({"SourceSectionID": PID, "section_title": "t"}))
    snapshot = _read(path)
    record = copy.deepcopy(snapshot)
    record["section_summary"] = "derived"
    # a concurrent writer changes another field meanwhile
    cur = _read(path)
    cur["section_title"] = "renamed"
    path.write_text(json.dumps(cur))
    with mock.patch.object(file_lock, "_validate_entity", return_value=True):
        status = ss._commit_section(
            record, path, ev_dir / "x-event.json", tmp_path, "E", True, snapshot
        )
    assert status == "enriched"
    out = _read(path)
    assert out["section_summary"] == "derived" and out["section_title"] == "renamed"


# --- source_section_media -----------------------------------------------------------------------


def test_a_refused_image_record_deletes_the_file_it_downloaded(tmp_path):
    files = tmp_path / "files"
    files.mkdir()
    orphan = files / "IMG.png"
    orphan.write_bytes(b"x")
    ssm._remove_orphan_download(files, "IMG", "images/files/IMG.png", "png")
    assert not orphan.exists()
    ssm._remove_orphan_download(files, "IMG", None, None)  # nothing downloaded: no-op

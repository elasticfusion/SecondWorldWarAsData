"""Merge guards from the security / code review of fix/dedup-merge: the survivor is never deleted
(H1), a stale undo record is never reused (M2), a retry with another primary finishes (minor 4),
an unknown ref key keeps the loser (minor 1), the retry's first pre-merge copy survives a failed
attempt (minor 3), exclusions are written atomically under a lock (L5), the Review UI carries
every field (M-D)."""

import json
import threading
from unittest import mock

import pytest

from src.dedup import exclusions as ex
from src.dedup import merge as M
from src.dedup import ref_rebase
from src.utils import id_aliases as ia

A = "01HX7YZABCDEFGHJKMNPQRSTVA"
B = "01HX7YZABCDEFGHJKMNPQRSTVB"
C = "01HX7YZABCDEFGHJKMNPQRSTVC"
D = "01HX7YZABCDEFGHJKMNPQRSTVD"


@pytest.fixture(autouse=True)
def _local(monkeypatch):
    monkeypatch.setattr(ia, "_table", lambda: None)
    monkeypatch.setattr(M, "_note_manifest_move", lambda *a: None)
    ia.reset_local()


def _place(d, fn, pid, name="Metz", **extra):
    (d / fn).write_text(
        json.dumps(
            {"PlaceID": pid, "current_name": name, "event_mentions": [], **extra}
        )
    )


def _members(*files):
    return [{"filename": f, "name": "Metz"} for f in files]


@pytest.fixture
def d(tmp_path):
    p = tmp_path / "output" / "places"
    p.mkdir(parents=True)
    return p


def _names(d):
    return sorted(f.name for f in d.glob("*.json"))


# --- H1: the survivor is never deleted -------------------------------------------------------


def test_a_secondary_equal_to_the_primary_deletes_nothing(d, caplog):
    _place(d, "a.json", A)
    with caplog.at_level("ERROR", logger="observe"):
        assert M.merge_generic(d, _members("a.json", "a.json"), 0, "PlaceID") is None
    assert _names(d) == ["a.json"]
    assert "OBSERV dedup.merge_member_duplicate" in caplog.text


def test_two_secondaries_naming_one_file_are_refused_before_anything_changes(d):
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    assert (
        M.merge_generic(d, _members("a.json", "b.json", "b.json"), 0, "PlaceID") is None
    )
    assert _names(d) == ["a.json", "b.json"]
    assert json.loads((d / "a.json").read_text())["event_mentions"] == []


def test_a_secondary_that_resolves_to_the_primarys_file_is_not_merged(d, caplog):
    _place(d, "a.json", A)
    (d / "alias.json").symlink_to(d / "a.json")
    with caplog.at_level("ERROR", logger="observe"):
        assert (
            M.merge_generic(d, _members("a.json", "alias.json"), 0, "PlaceID") is None
        )
    assert (d / "a.json").exists() and not (d / "a.json").is_symlink()
    assert "OBSERV dedup.merge_into_self_refused" in caplog.text


def test_a_primary_that_is_an_earlier_groups_queued_loser_is_refused(d, caplog):
    _place(d, "a.json", A)
    _place(d, "b.json", B, current_name="Metz-Fr")
    _place(d, "c.json", C, current_name="Metz-Ville")
    batch = M.MergeBatch(d.parent)
    assert M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID", batch=batch)
    assert batch.is_queued(d / "b.json")
    with caplog.at_level("ERROR", logger="observe"):
        # group B: its primary b.json is group A's queued loser, it would absorb c then be deleted
        assert (
            M.merge_generic(d, _members("b.json", "c.json"), 0, "PlaceID", batch=batch)
            is None
        )
    assert "OBSERV dedup.merge_member_queued" in caplog.text
    assert (d / "c.json").exists()
    assert batch.retire_all() == [d / "b.json"]
    assert _names(d) == [
        "a.json",
        "c.json",
    ]  # c's data was never moved into the deleted b
    assert json.loads((d / "c.json").read_text())["PlaceID"] == C


def test_a_secondary_already_queued_by_another_group_is_refused(d):
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    _place(d, "c.json", C)
    batch = M.MergeBatch(d.parent)
    assert M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID", batch=batch)
    assert (
        M.merge_generic(d, _members("c.json", "b.json"), 0, "PlaceID", batch=batch)
        is None
    )
    assert batch.retire_all() == [d / "b.json"]
    assert _names(d) == ["a.json", "c.json"]


def test_retire_never_unlinks_a_queued_winner(d, caplog):
    _place(d, "w.json", A)
    _place(d, "x.json", B)
    batch = M.MergeBatch(d.parent)
    for loser, winner in (("w.json", "x.json"), ("x.json", "w.json")):
        batch.queue(
            M._Retire(
                d / loser, "places", winner, "", "", "PlaceID", {}, False, d / winner
            )
        )
    with caplog.at_level("ERROR", logger="observe"):
        assert batch.retire_all() == []
    assert _names(d) == ["w.json", "x.json"]
    assert "OBSERV dedup.retire_refused" in caplog.text


@pytest.mark.parametrize(
    "name",
    ["a.json", "Metz_1.json"],
)
def test_member_file_name_accepts_record_files(name):
    assert M.member_file_name({"filename": name}) == name


@pytest.mark.parametrize(
    "name",
    [
        "a.txt",
        "a",
        "index.json",
        "duplicate_report.json",
        ".name_exclusions.json",
        "a.json.lock",
        "../a.json",
        "x/a.json",
        "a\\b.json",
        "",
    ],
)
def test_member_file_name_rejects_what_is_not_a_record_file(name):
    assert M.member_file_name({"filename": name}) == ""


def test_the_legacy_names_are_plain_imports_not_a_module_getattr():
    assert not hasattr(M, "__getattr__")
    assert M.update_event_refs is ref_rebase.update_event_refs
    assert M._repoint_refs is ref_rebase._repoint_refs
    assert M._ENTITY_DIR_PK is ref_rebase.ENTITY_DIR_PK


# --- M2 / minor 3: the undo record --------------------------------------------------------


def _backups(d):
    return d.parent.parent / "dedup" / "backups" / "places"


def test_the_merge_record_is_completed_when_the_loser_is_retired(d):
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    assert M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID")
    rec = json.loads((_backups(d) / "b.json.merge.json").read_text())
    assert rec["completed_at"] and rec["winner_pre_merge_sha256"]


def test_a_remerge_of_a_restored_loser_takes_a_fresh_pre_merge_copy(d):
    """Undo after a re-merge must not restore the first merge's winner over a changed winner."""
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID")
    first = (_backups(d) / "a.json.pre-merge.b.json").read_bytes()
    # the loser is restored (an undo) and the winner moves on before it is merged again
    _place(d, "b.json", B)
    w = json.loads((d / "a.json").read_text())
    w["aliases"] = ["Metz-sur-Moselle"]
    (d / "a.json").write_text(json.dumps(w))
    now = (d / "a.json").read_bytes()
    assert M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID")
    second = (_backups(d) / "a.json.pre-merge.b.json").read_bytes()
    assert second == now and second != first


def _crash_after_pointer(d):
    with mock.patch.object(M, "rebase_corpus", side_effect=RuntimeError("killed")):
        with pytest.raises(RuntimeError):
            M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID")


def test_an_unfinished_attempt_is_a_retry_and_keeps_its_first_pre_merge_copy(d):
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    first_bytes = (d / "a.json").read_bytes()
    _crash_after_pointer(d)
    pre = _backups(d) / "a.json.pre-merge.b.json"
    assert pre.read_bytes() == first_bytes
    assert not json.loads((_backups(d) / "b.json.merge.json").read_text()).get(
        "completed_at"
    )
    M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID")
    assert (
        pre.read_bytes() == first_bytes
    )  # the retry did not replace it with the merged winner


def test_a_failed_retry_keeps_the_first_attempts_record_and_copy(d):
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    _crash_after_pointer(d)
    with mock.patch.object(M, "_write_entity_guarded", return_value=False):
        assert M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID") is None
    assert (_backups(d) / "a.json.pre-merge.b.json").exists()
    assert (_backups(d) / "b.json.merge.json").exists()


def test_a_first_failed_attempt_still_discards_its_undo_files(d):
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    with mock.patch.object(M, "_write_entity_guarded", return_value=False):
        M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID")
    assert not (_backups(d) / "b.json.merge.json").exists()
    assert not (_backups(d) / "a.json.pre-merge.b.json").exists()


def test_a_pre_merge_copy_that_no_longer_matches_its_hash_is_not_a_retry(d):
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    _crash_after_pointer(d)
    pre = _backups(d) / "a.json.pre-merge.b.json"
    pre.write_bytes(b"tampered")
    M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID")
    assert pre.read_bytes() != b"tampered"


# --- minor 1 / minor 4 ------------------------------------------------------------------


def test_an_unknown_ref_key_keeps_the_loser_and_is_counted(d):
    _place(d, "w.json", A)
    _place(d, "x.json", B)
    batch = M.MergeBatch(d.parent)
    batch.queue(
        M._Retire(
            d / "x.json", "places", "w.json", B, A, "UnknownID", {}, False, d / "w.json"
        )
    )
    with (
        mock.patch.object(M, "_ref_key_for", return_value=None),
        mock.patch.object(ref_rebase, "ENTITY_DIR_PK", {}),
        mock.patch.object(M, "ENTITY_DIR_PK", {}),
        mock.patch.object(M, "observe_warn_counted") as warn,
    ):
        assert batch.retire_all() == []
    assert (d / "x.json").exists()
    assert warn.call_args.args[:2] == ("dedup", "rebase.skip")
    assert "KEPT" in warn.call_args.kwargs["note"]


def test_a_retry_that_names_the_other_primary_finishes_the_earlier_merge(d):
    """A pointer a -> b exists (an earlier run crashed): asking for a as primary merges into b."""
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    assert ia.record("places", A, B, "test")
    assert M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID") == "Metz"
    assert _names(d) == ["b.json"]
    assert ia.resolve("places", A) == B


# --- L5: exclusions are written under a lock, atomically ----------------------------------


def test_concurrent_exclusion_adds_all_survive(tmp_path):
    store = ex.ExclusionStore("people", entity_dir=tmp_path)
    ts = [
        threading.Thread(target=store.add, args=(f"a{i}.json", f"b{i}.json"))
        for i in range(25)
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(store.load()) == 25
    assert not list(tmp_path.glob("*.tmp"))


def test_concurrent_name_exclusion_adds_all_survive(tmp_path):
    store = ex.ExclusionStore("people", entity_dir=tmp_path)
    ts = [
        threading.Thread(target=store.add_by_name, args=(f"Name {i}", f"Other {i}"))
        for i in range(15)
    ]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(store.load_name_exclusions()) == 15


def test_a_crash_mid_write_leaves_the_curated_file_intact(tmp_path):
    store = ex.ExclusionStore("people", entity_dir=tmp_path)
    store.add("a.json", "b.json")
    before = (tmp_path / "not_duplicates.json").read_text()
    from src.utils import file_lock

    with mock.patch.object(
        file_lock, "_atomic_write_json", side_effect=OSError("disk")
    ):
        with pytest.raises(OSError):
            store.add("c.json", "d.json")
    assert (tmp_path / "not_duplicates.json").read_text() == before


def test_an_unreadable_exclusion_file_is_never_overwritten(tmp_path, caplog):
    (tmp_path / "not_duplicates.json").write_text("{ broken")
    store = ex.ExclusionStore("people", entity_dir=tmp_path)
    with caplog.at_level("ERROR", logger="observe"):
        store.add("a.json", "b.json")
    assert (tmp_path / "not_duplicates.json").read_text() == "{ broken"
    assert "OBSERV dedup.exclusions_reset" in caplog.text


# --- L4: one scan for the operator scripts, a cheap pre-filter ------------------------------


def test_the_scan_does_not_parse_files_that_name_no_merged_away_id(tmp_path):
    root = tmp_path / "output"
    ev = root / "content" / "b" / "x-event.json"
    ev.parent.mkdir(parents=True)
    ev.write_text(json.dumps({"Event": {"Sub-events": [{"places": [C]}]}}))
    ent = root / "weather"
    ent.mkdir()
    (ent / "w.json").write_text(json.dumps({"PlaceID": C}))
    with (
        mock.patch.object(ref_rebase.json, "loads", side_effect=AssertionError),
        mock.patch("src.utils.entity_records.load_record", side_effect=AssertionError),
    ):
        res = ref_rebase.rebase_corpus(root, {"places": {A: B}})
    assert res.incomplete == 0 and res.event_refs[A] == 0


def test_repoint_ids_scans_the_corpus_once_for_many_pairs(tmp_path):
    with mock.patch.object(
        ref_rebase, "rebase_corpus", wraps=ref_rebase.rebase_corpus
    ) as scan:
        ref_rebase.repoint_ids(tmp_path, "dates", {A: B, C: D, "": D, B: B})
    assert scan.call_count == 1
    assert scan.call_args.args[1] == {"dates": {A: B, C: D}}


def test_merge_dates_repoints_every_pair_in_one_scan(tmp_path, monkeypatch):
    from scripts import merge_dates

    monkeypatch.chdir(tmp_path)
    with mock.patch.object(
        ref_rebase, "rebase_corpus", wraps=ref_rebase.rebase_corpus
    ) as scan:
        assert merge_dates.update_cross_references({A: B, C: D}, dry_run=False) == 2
    assert scan.call_count == 1


def test_repoint_ids_says_when_the_scan_was_incomplete(tmp_path, caplog):
    root = tmp_path / "output"
    (root / "content").mkdir(parents=True)
    (root / "content" / "bad-event.json").write_text("{ not json " + A)
    with caplog.at_level("ERROR", logger="observe"):
        res = ref_rebase.repoint_ids(root, "places", {A: B})
    assert res.incomplete == 1 and "OBSERV dedup.rebase_incomplete" in caplog.text


def test_an_absent_scanned_directory_is_incomplete_only_when_required(tmp_path, caplog):
    root = tmp_path / "output"
    root.mkdir()
    assert ref_rebase.rebase_corpus(root, {"places": {A: B}}).incomplete == 0
    with caplog.at_level("ERROR", logger="observe"):
        res = ref_rebase.rebase_corpus(root, {"places": {A: B}}, require_dirs=True)
    assert res.incomplete == len(ref_rebase.ENTITY_SCAN_DIRS)
    assert "OBSERV dedup.rebase_dir_missing" in caplog.text


@pytest.mark.parametrize(
    "name", ["a\n.json", "a\x00.json", "a\u202e.json", "a\x1b[2J.json"]
)
def test_member_file_name_rejects_control_and_invisible_characters(name):
    assert M.member_file_name({"filename": name}) == ""


def test_the_blocked_write_log_line_is_one_clean_line(d, caplog, monkeypatch):
    _place(d, "a.json", A)
    _place(d, "b.json", B)
    monkeypatch.setattr(M, "_write_entity_guarded", lambda *a, **k: False)
    with caplog.at_level("ERROR"):
        M.merge_generic(d, _members("a.json", "b.json"), 0, "PlaceID")
    line = next(
        r.getMessage()
        for r in caplog.records
        if "Merge write BLOCKED" in r.getMessage()
    )
    assert "\n" not in line and "a.json" in line and "b.json" in line


def test_a_backup_failed_line_neutralises_control_characters(
    tmp_path, caplog, monkeypatch
):
    monkeypatch.setattr(M, "_backup_and_record", lambda *a, **k: False)
    loser = tmp_path / "b\x1b[2Jx\n.json"
    with caplog.at_level("ERROR"):
        assert not M._backup_gate(loser, tmp_path / "a.json", {}, "x", "y")
    line = next(
        r.getMessage() for r in caplog.records if "Backup FAILED" in r.getMessage()
    )
    assert "\n" not in line and "\x1b" not in line


def test_a_name_exclusion_file_that_is_not_a_list_is_never_overwritten(
    tmp_path, caplog
):
    f = tmp_path / ".name_exclusions.json"
    f.write_text('{"a": "b"}')
    store = ex.ExclusionStore("people", entity_dir=tmp_path)
    with caplog.at_level("ERROR", logger="observe"):
        store.add_by_name("Ann Lee", "Bob Lee")
    assert f.read_text() == '{"a": "b"}'
    assert "OBSERV dedup.exclusions_reset" in caplog.text

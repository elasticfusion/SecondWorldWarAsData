"""One merge order for every entity type, crash-recoverable and batched (code-dedup-schemas
MAJOR 1 / MAJOR 7, MINOR 8 / 9, sec-data-2 H2 / M1 / M2 / M3 / M4).

The order: write the survivor -> store the merge pointer -> repoint every ref in ONE scan (never
rewriting a loser's own primary key) -> delete the loser. The loser file is the retry marker.
"""

import json
from unittest import mock

import pytest

from src.dedup import merge as M
from src.dedup import ref_rebase
from src.utils import id_aliases as ia

WIN = "01HX7YZABCDEFGHJKMNPQRSTVA"
LOSE = "01HX7YZABCDEFGHJKMNPQRSTVB"
LOSE2 = "01HX7YZABCDEFGHJKMNPQRSTVC"
EVENT = "01HX7YZABCDEFGHJKMNPQRSTVE"
SUB = "01HX7YZABCDEFGHJKMNPQRSTVS"
OTHER = "01HX7YZABCDEFGHJKMNPQRSTVZ"


@pytest.fixture(autouse=True)
def _quiet_backup_and_manifest(monkeypatch):
    monkeypatch.setattr(M, "_note_manifest_move", lambda *a: None)
    monkeypatch.setattr(ia, "_table", lambda: None)


def _place(d, fn, pid, name, **extra):
    rec = {"PlaceID": pid, "current_name": name, "event_mentions": [], **extra}
    (d / fn).write_text(json.dumps(rec), encoding="utf-8")


def _event(root, refs, key="places"):
    f = root / "content" / "book" / "chapter1" / "ch1-event.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(
        json.dumps(
            {
                "Event": {
                    "EventID": EVENT,
                    "Sub-events": [{"Sub-eventID": SUB, key: refs}],
                }
            }
        ),
        encoding="utf-8",
    )
    return f


def _refs(f, key="places"):
    return json.loads(f.read_text(encoding="utf-8"))["Event"]["Sub-events"][0][key]


@pytest.fixture
def corpus(tmp_path):
    root = tmp_path / "output"
    d = root / "places"
    d.mkdir(parents=True)
    _place(d, "winner.json", WIN, "Metz")
    _place(d, "loser.json", LOSE, "Metz")
    ev = _event(root, [LOSE, OTHER])
    members = [{"filename": "winner.json", "name": "Metz"}] + [
        {"filename": "loser.json", "name": "Metz"}
    ]
    return root, d, ev, members


def _pk(path):
    return json.loads(path.read_text(encoding="utf-8"))["PlaceID"]


def test_generic_merge_repoints_refs_then_deletes_the_loser(corpus):
    root, d, ev, members = corpus
    assert M.merge_generic(d, members, 0, "PlaceID") == "Metz"
    assert not (d / "loser.json").exists()
    assert _refs(ev) == [WIN, OTHER]
    assert ia.resolve("places", LOSE) == WIN


def test_the_losers_own_primary_key_is_never_rewritten(corpus, monkeypatch):
    """H2: the rebase must skip the loser file; a crash before the delete leaves ONE file per id."""
    root, d, ev, members = corpus
    monkeypatch.setattr(
        M.MergeBatch, "_retire", mock.Mock(side_effect=RuntimeError("killed"))
    )
    with pytest.raises(RuntimeError):
        M.merge_generic(d, members, 0, "PlaceID")
    assert _pk(d / "loser.json") == LOSE  # its real id, not the winner's
    assert _pk(d / "winner.json") == WIN
    assert _refs(ev) == [WIN, OTHER]  # the rebase had run


def test_crash_after_the_pointer_before_the_rebase_is_finished_by_the_next_pass(
    corpus, monkeypatch
):
    root, d, ev, members = corpus
    with mock.patch.object(M, "rebase_corpus", side_effect=RuntimeError("killed")):
        with pytest.raises(RuntimeError):
            M.merge_generic(d, members, 0, "PlaceID")
    assert ia.resolve("places", LOSE) == WIN  # the pointer is stored
    assert _refs(ev) == [LOSE, OTHER]  # refs still old
    assert (d / "loser.json").exists() and _pk(d / "loser.json") == LOSE
    # the next dedup pass finds the loser again and finishes the merge
    assert M.merge_generic(d, members, 0, "PlaceID") == "Metz"
    assert _refs(ev) == [WIN, OTHER]
    assert not (d / "loser.json").exists()


def test_crash_after_the_rebase_before_the_unlink_is_finished_by_the_next_pass(
    corpus, monkeypatch
):
    root, d, ev, members = corpus
    real = M.MergeBatch._retire
    monkeypatch.setattr(M.MergeBatch, "_retire", mock.Mock(side_effect=OSError("kill")))
    with pytest.raises(OSError):
        M.merge_generic(d, members, 0, "PlaceID")
    assert _refs(ev) == [WIN, OTHER]
    assert (d / "loser.json").exists()
    monkeypatch.setattr(M.MergeBatch, "_retire", real)
    assert M.merge_generic(d, members, 0, "PlaceID") == "Metz"
    assert not (d / "loser.json").exists()
    assert _refs(ev) == [WIN, OTHER]  # the second rebase changed nothing
    assert json.loads((d / "winner.json").read_text())["PlaceID"] == WIN


def test_the_retry_keeps_the_pre_merge_copy_of_the_winner(corpus, monkeypatch):
    """An undo needs the winner as it was BEFORE the merge, not as the crashed first try left it."""
    root, d, ev, members = corpus
    before = (d / "winner.json").read_bytes()
    with mock.patch.object(M, "rebase_corpus", side_effect=RuntimeError("killed")):
        with pytest.raises(RuntimeError):
            M.merge_generic(d, members, 0, "PlaceID")
    backups = root.parent / "dedup" / "backups" / "places"
    pre = backups / "winner.json.pre-merge.loser.json"
    assert pre.read_bytes() == before
    M.merge_generic(d, members, 0, "PlaceID")
    assert pre.read_bytes() == before


def test_a_pointer_that_cannot_be_stored_is_not_merged(corpus):
    """MINOR 8: the group stays in review (None), the loser keeps its id and its file."""
    root, d, ev, members = corpus
    with mock.patch.object(M, "store_merge_pointer", return_value=False):
        assert M.merge_generic(d, members, 0, "PlaceID") is None
    assert (d / "loser.json").exists() and _pk(d / "loser.json") == LOSE
    assert _refs(ev) == [LOSE, OTHER]  # nothing repointed without a pointer


def test_an_incomplete_rebase_keeps_the_loser_and_says_why(corpus, caplog):
    root, d, ev, members = corpus
    bad = root / "content" / "book" / "chapter1" / "bad-event.json"
    bad.write_text("{ not json " + LOSE, encoding="utf-8")
    with caplog.at_level("ERROR", logger="observe"):
        assert M.merge_generic(d, members, 0, "PlaceID") is None
    assert (d / "loser.json").exists()
    assert "OBSERV dedup.rebase_incomplete" in caplog.text
    assert "retried next run" in caplog.text
    bad.unlink()  # repaired: the next pass completes
    assert M.merge_generic(d, members, 0, "PlaceID") == "Metz"
    assert not (d / "loser.json").exists()


def test_a_ref_list_holding_both_ids_lists_the_survivor_once(corpus):
    root, d, ev, members = corpus
    _event(root, [WIN, LOSE, OTHER])
    M.merge_generic(d, members, 0, "PlaceID")
    assert _refs(ev) == [WIN, OTHER]


def test_the_people_path_uses_the_same_order(tmp_path):
    root = tmp_path / "output"
    d = root / "people"
    d.mkdir(parents=True)
    for fn, pid in (("a.json", WIN), ("b.json", LOSE)):
        (d / fn).write_text(
            json.dumps({"PersonID": pid, "name": "John Smith", "event_mentions": []})
        )
    ev = _event(root, [LOSE], key="people")
    people = [{"filename": "a.json", "name": "John Smith"}, {"filename": "b.json"}]
    with mock.patch.object(
        M.MergeBatch, "_retire", mock.Mock(side_effect=RuntimeError("killed"))
    ):
        with pytest.raises(RuntimeError):
            M.do_merge(d, people, 0)
    # the loser file kept its own id; refs were repointed BEFORE the (failed) delete
    assert json.loads((d / "b.json").read_text())["PersonID"] == LOSE
    assert _refs(ev, "people") == [WIN]
    assert M.do_merge(d, people, 0) == "John Smith"
    assert not (d / "b.json").exists()


def test_the_people_path_crash_before_the_rebase_leaves_a_retryable_loser(tmp_path):
    """sec-data-2 M2: the old people order deleted the loser first, so refs dangled for good."""
    root = tmp_path / "output"
    d = root / "people"
    d.mkdir(parents=True)
    for fn, pid in (("a.json", WIN), ("b.json", LOSE)):
        (d / fn).write_text(
            json.dumps({"PersonID": pid, "name": "John Smith", "event_mentions": []})
        )
    ev = _event(root, [LOSE], key="people")
    people = [{"filename": "a.json", "name": "John Smith"}, {"filename": "b.json"}]
    with mock.patch.object(M, "rebase_corpus", side_effect=RuntimeError("killed")):
        with pytest.raises(RuntimeError):
            M.do_merge(d, people, 0)
    assert (d / "b.json").exists()  # not deleted before its refs were repointed
    assert _refs(ev, "people") == [LOSE]
    assert M.do_merge(d, people, 0) == "John Smith"
    assert _refs(ev, "people") == [WIN]


def test_a_pass_of_merges_scans_the_corpus_once(tmp_path):
    root = tmp_path / "output"
    d = root / "places"
    d.mkdir(parents=True)
    ids = [
        ("01HX7YZABCDEFGHJKMNPQRSTV" + c, f"{c}.json") for c in "FGHJKMN"
    ]  # 3 groups of 2 + 1
    ev = _event(root, [i for i, _ in ids])
    groups = []
    for n in range(0, 6, 2):
        for pid, fn in ids[n : n + 2]:
            _place(d, fn, pid, f"Town{n}")
        groups.append(
            [
                {"filename": ids[n][1], "name": "t"},
                {"filename": ids[n + 1][1], "name": "t"},
            ]
        )
    batch = M.MergeBatch(root)
    with mock.patch.object(M, "rebase_corpus", wraps=ref_rebase.rebase_corpus) as scan:
        for g in groups:
            assert M.merge_generic(d, g, 0, "PlaceID", batch=batch) == "t"
        assert all(
            (d / g[1]["filename"]).exists() for g in groups
        )  # queued, not yet deleted
        assert len(batch.retire_all()) == 3
    assert scan.call_count == 1  # ONE scan for three merges
    assert not any((d / g[1]["filename"]).exists() for g in groups)
    assert _refs(ev) == [ids[0][0], ids[2][0], ids[4][0], ids[6][0]]


def test_a_member_file_name_that_is_a_path_merges_nothing(tmp_path, caplog):
    """sec-data-2 M4: a report is an S3 object; its names are never trusted as paths."""
    root = tmp_path / "output"
    d = root / "places"
    d.mkdir(parents=True)
    _place(d, "winner.json", WIN, "Metz")
    victim = tmp_path / "victim.json"
    victim.write_text("{}")
    for bad in ("../../victim.json", "/abs/victim.json", ""):
        with caplog.at_level("ERROR", logger="observe"):
            assert (
                M.merge_generic(
                    d,
                    [{"filename": "winner.json"}, {"filename": bad}],
                    0,
                    "PlaceID",
                )
                is None
            )
            assert (
                M.merge_generic(
                    d, [{"filename": bad}, {"filename": "winner.json"}], 0, "PlaceID"
                )
                is None
            )
    assert victim.exists() and (d / "winner.json").exists()
    assert "OBSERV dedup.merge_member_invalid" in caplog.text
    pdir = root / "people"
    pdir.mkdir()
    (pdir / "a.json").write_text(
        json.dumps({"PersonID": WIN, "name": "J", "event_mentions": []})
    )
    assert (
        M.do_merge(pdir, [{"filename": "a.json"}, {"filename": "../../victim.json"}], 0)
        is None
    )
    assert victim.exists()


def test_a_primary_index_outside_the_group_merges_nothing(corpus):
    root, d, ev, members = corpus
    assert M.merge_generic(d, members, 5, "PlaceID") is None
    assert (d / "loser.json").exists()


def test_update_event_refs_wrapper_keeps_its_api_and_never_touches_a_loser(tmp_path):
    root = tmp_path / "output"
    d = root / "places"
    d.mkdir(parents=True)
    _place(d, "loser.json", LOSE, "Metz")
    _place(d, "other.json", OTHER, "Nancy", related_places=[{"PlaceID": LOSE}])
    ev = _event(root, [LOSE])
    assert M.update_event_refs(root, LOSE, WIN, "places") == 1
    assert _refs(ev) == [WIN]
    assert _pk(d / "loser.json") == LOSE
    assert json.loads((d / "other.json").read_text())["related_places"] == [
        {"PlaceID": WIN}
    ]


def test_entity_file_rewrites_hold_the_file_lock_and_a_refusal_is_counted(
    tmp_path, caplog
):
    root = tmp_path / "output"
    d = root / "places"
    d.mkdir(parents=True)
    _place(d, "other.json", OTHER, "Nancy", related_places=[{"PlaceID": LOSE}])
    ev = _event(root, [LOSE])
    seen = []
    real = ref_rebase.rebase_corpus
    from src.utils import file_lock

    orig = file_lock.locked_json

    def spy(path):
        seen.append(path.name)
        return orig(path)

    with mock.patch.object(file_lock, "locked_json", spy):
        result = real(root, {"places": {LOSE: WIN}})
    assert "other.json" in seen and ev.name in seen
    assert result.incomplete == 0 and result.entity_files == 1
    # a guard refusal: counted, said, and the file is left as it was
    _place(
        d,
        "third.json",
        "01HX7YZABCDEFGHJKMNPQRSTVY",
        "Toul",
        related_places=[{"PlaceID": LOSE}],
    )
    before = (d / "third.json").read_bytes()
    with mock.patch.object(file_lock, "_validate_entity", return_value=False):
        result = real(root, {"places": {LOSE: WIN}})
    assert result.incomplete == 1 and result.incomplete_files == ["third.json"]
    assert (d / "third.json").read_bytes() == before


def test_the_script_wrapper_says_when_the_repoint_was_incomplete(tmp_path, caplog):
    root = tmp_path / "output"
    (root / "content").mkdir(parents=True)
    (root / "content" / "bad-event.json").write_text("{ not json " + LOSE)
    with caplog.at_level("ERROR", logger="observe"):
        assert M.update_event_refs(root, LOSE, WIN, "places") == 0
    assert "OBSERV dedup.rebase_incomplete" in caplog.text
    assert "run the repoint again" in caplog.text


def test_a_new_loser_of_a_reused_file_name_overwrites_a_stale_pre_merge_copy(corpus):
    """The retry rule is for the SAME loser id only: another record in that file name is a new merge."""
    root, d, ev, members = corpus
    backups = root.parent / "dedup" / "backups" / "places"
    backups.mkdir(parents=True)
    (backups / "winner.json.pre-merge.loser.json").write_bytes(b"stale")
    (backups / "loser.json.merge.json").write_text(
        json.dumps({"loser_id": LOSE2, "winner_id": WIN, "winner_file": "winner.json"})
    )
    M.merge_generic(d, members, 0, "PlaceID")
    assert (backups / "winner.json.pre-merge.loser.json").read_bytes() != b"stale"


def test_repointing_dedups_only_the_survivor_and_counts_every_replacement():
    refs = [LOSE, OTHER, WIN, LOSE, OTHER]
    counted = ref_rebase.Counter()
    assert ref_rebase._repoint_list(refs, {LOSE: WIN}, counted) == 2
    assert refs == [
        WIN,
        OTHER,
        OTHER,
    ]  # the survivor once; an unrelated repeat is left alone
    assert counted[LOSE] == 2
    untouched = [OTHER, OTHER]
    assert ref_rebase._repoint_list(untouched, {LOSE: WIN}) == 0
    assert untouched == [OTHER, OTHER]


def test_the_legacy_names_of_the_rebase_still_resolve_from_merge():
    """Scripts and tests import these from src.dedup.merge; they resolve lazily (PEP 562) so the
    review UI Lambda, which imports merge for member_file_name, does not load the rebase.
    """
    assert M.update_event_refs is ref_rebase.update_event_refs
    assert M._ENTITY_DIR_PK is ref_rebase.ENTITY_DIR_PK
    assert M._REBASED_ID_FIELDS is ref_rebase.REBASED_ID_FIELDS
    assert M._ID_FIELD_TO_REF_KEY is ref_rebase.ID_FIELD_TO_REF_KEY
    assert M._rebase_event_file is ref_rebase._rebase_event_file
    assert M._repoint_refs is ref_rebase._repoint_refs
    with pytest.raises(AttributeError):
        M.not_a_name

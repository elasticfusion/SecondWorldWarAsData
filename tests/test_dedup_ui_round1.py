"""fix/people-dedup round-1 review (docs/current/review_out/branch_reviews/people-dedup-round1.md):
the dedup review UI's merge / undo / rename items C1-C14, S1, S2, S5. One test or more per item;
each names the item it pins."""

import json
from pathlib import Path
from unittest import mock

import pytest

import lambda_handlers.dedup_ui_handler as ui
from lambda_handlers import _ui_common as common
from src.dedup import ref_rebase
from src.utils import id_aliases, photo_pending
from tests.test_dedup_ui_rebase_refs import FakeStorage

ROOT = Path(__file__).resolve().parents[1]
A_ID = "01HX7YZABCDEFGHJKMNPQRSTBA"
B_ID = "01HX7YZABCDEFGHJKMNPQRSTBB"
SHA = "sha256:" + "ab" * 32
MEMBERS = [
    {"filename": "a.json", "name": "Ann Doe"},
    {"filename": "b.json", "name": "Anne Doe"},
]


class Flaky(FakeStorage):
    """FakeStorage whose writes / deletes of chosen keys fail (``fail_writes`` always;
    ``flaky[key]`` that many times, then work)."""

    def __init__(self):
        super().__init__()
        self.fail_writes = set()
        self.fail_deletes = set()
        self.flaky = {}

    def write_json(self, path, data):
        if path in self.fail_writes:
            raise OSError("S3 down")
        if self.flaky.get(path, 0) > 0:
            self.flaky[path] -= 1
            raise OSError("S3 hiccup")
        super().write_json(path, data)

    def delete(self, path):
        if path in self.fail_deletes:
            raise OSError("S3 delete denied")
        super().delete(path)


class _Books:
    def __init__(self, dynamo_table=None):
        pass

    def books_listing(self, entity_dir, names):
        return {}

    def register(self, book, entity_dir, name):
        pass


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(ui, "_append_to_manifest", lambda keys: None)
    monkeypatch.setattr(ui, "get_dynamo_table", lambda name: mock.MagicMock())
    monkeypatch.setattr(ui, "cache_table_name", lambda *a: "t")
    monkeypatch.setattr(ui, "BookManifest", _Books)
    flushed = []
    monkeypatch.setattr(ui, "flush_moves", lambda m=None: flushed.append(1))
    monkeypatch.setattr(ui, "discard_moves", lambda: None)
    monkeypatch.setattr(photo_pending, "_store", lambda root=None: _QUEUE)
    _QUEUE.data.clear()
    return flushed


class _Queue(FakeStorage):
    def write_json(self, path, data):
        super().write_json(path, data)
        return True  # the real stores answer True when written


_QUEUE = _Queue()


@pytest.fixture
def observed(monkeypatch):
    seen = []
    for mod in (ui, common):
        monkeypatch.setattr(
            mod, "observe_error", lambda scope, event, **kw: seen.append((event, kw))
        )
    return seen


def _people(st, images=None, third=False):
    st.write_json(
        "output/people/a.json",
        {"PersonID": A_ID, "name": "Ann Doe", "event_mentions": []},
    )
    b = {"PersonID": B_ID, "name": "Anne Doe", "event_mentions": []}
    if images:
        b["images"] = images
    st.write_json("output/people/b.json", b)
    st.write_json(
        "output/people/index.json", {"ann doe": "a.json", "anne doe": "b.json"}
    )


def _event(refs):
    return {
        "Event": {
            "EventID": "01HX7YZABCDEFGHJKMNPQRSTBE",
            "Sub-events": [
                {"Sub-eventID": "01HX7YZABCDEFGHJKMNPQRSTBF", "people": list(refs)}
            ],
        }
    }


def _events(st, refs=(B_ID, "X"), n=3):
    keys = [f"output/content/book1/ch0{i}-event.json" for i in range(1, n + 1)]
    for k in keys:
        st.write_json(k, _event(refs))
    return keys


def _undo(st, sid):
    try:
        return ui._handle_undo({"body": json.dumps({"snapshot_id": sid})}, st)
    except common.UiError as e:  # what ``handler`` turns into the response
        return {"statusCode": e.status, "body": json.dumps({"error": e.message})}


def _snapshot_of(st):
    return {
        k: json.loads(json.dumps(v)) for k, v in st.data.items() if isinstance(v, dict)
    }


# ---------- C1: one snapshot per group across retries; undo after a failed + retried merge ------


def test_c1_a_retry_continues_the_first_snapshot_and_one_undo_restores_everything():
    st = Flaky()
    _people(st)
    keys = _events(st)
    before = _snapshot_of(st)
    st.fail_writes = {keys[1]}  # the rebase fails on file 2 of 3
    sid1, first = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert first["statusCode"] == 502
    j = st.read_json(f"dedup/history/{sid1}/journal.json")
    # the pass goes on past the failed file: files 1 and 3 were repointed (and journaled)
    assert j["complete"] is False and [r["file"] for r in j["refs"]] == [
        keys[0],
        keys[2],
    ]
    assert j["pointers"] == [{"old": B_ID, "new": A_ID}]

    st.fail_writes = set()
    sid2, second = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert second is None and sid2 == sid1  # the first snapshot, not a half-merged copy
    j = st.read_json(f"dedup/history/{sid1}/journal.json")
    assert j["complete"] is True and j["passes"] == 2
    assert sorted(r["file"] for r in j["refs"]) == keys
    assert not st.exists("output/people/b.json")
    assert sum(1 for k in st.data if k.endswith("/manifest.json")) == 1  # one snapshot

    resp = _undo(st, sid1)
    assert resp["statusCode"] == 200
    for k in keys:
        assert st.read_json(k) == before[k]
    assert st.read_json("output/people/a.json") == before["output/people/a.json"]
    assert st.read_json("output/people/b.json") == before["output/people/b.json"]
    assert id_aliases.resolve("people", B_ID) == B_ID


def test_c1_a_primary_flip_retry_also_continues_the_same_snapshot():
    st = Flaky()
    _people(st)
    keys = _events(st)
    st.fail_writes = {keys[1]}
    sid1, _ = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    st.fail_writes = set()
    sid2, out = ui._merge_with_snapshot(
        "people", MEMBERS, 1, st
    )  # b is the survivor now
    assert out is None and sid2 == sid1 and st.exists("output/people/b.json")
    assert not st.exists("output/people/a.json")


def test_c1_an_undone_or_finished_merge_is_not_continued():
    st = Flaky()
    _people(st)
    sid1, out = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert out is None
    _people(st)  # the same members again (they were re-created)
    sid2, _ = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert sid2 != sid1  # the first one is complete


def test_c1_an_incomplete_merge_can_be_undone():
    st = Flaky()
    _people(st)
    keys = _events(st)
    before = _snapshot_of(st)
    st.fail_writes = {keys[1]}
    sid, first = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert first["statusCode"] == 502
    assert _undo(st, sid)["statusCode"] == 200  # was a 409 "did not finish"
    for k in keys + ["output/people/a.json", "output/people/b.json"]:
        assert st.read_json(k) == before[k]
    # an undone merge is not continued: the retry takes a fresh snapshot
    assert st.read_json(f"dedup/history/{sid}/journal.json")["undone"] is True
    st.fail_writes = set()
    sid2, _ = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert sid2 != sid


def test_c1_an_unreadable_marker_refuses_the_merge(observed):
    st = Flaky()
    _people(st)
    marker = ui._merge_marker_key("people", MEMBERS)
    st.write_json(marker, {"snapshot_id": "1700000000000"})
    real = st.read_json

    def boom(path):
        if path == marker:
            raise OSError("denied")
        return real(path)

    st.read_json = boom
    with pytest.raises(common.UiError) as exc:
        ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert exc.value.status == 503 and observed[0][0] == "merge_marker_unreadable"
    assert st.exists("output/people/b.json")


# ---------- C2: merge pointers are not stored before the S3 commit ------------------------------


def test_c2_a_failed_rebase_leaves_no_pointer_and_a_flipped_retry_is_not_a_cycle():
    st = Flaky()
    _people(st)
    keys = _events(st)
    st.fail_writes = {keys[1]}
    _, first = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert first["statusCode"] == 502
    assert (
        id_aliases.resolve("people", B_ID) == B_ID
    )  # nothing stored by the failed try
    st.fail_writes = set()
    _, out = ui._merge_with_snapshot("people", MEMBERS, 1, st)  # the other member wins
    assert out is None  # not refused as "would close a cycle"
    assert id_aliases.resolve("people", A_ID) == B_ID


def test_c2_a_failed_backup_upload_leaves_no_pointer(monkeypatch):
    st = Flaky()
    _people(st)
    monkeypatch.setattr(ui, "_upload_backups", lambda *a: False)
    out = ui._merge_files("people", MEMBERS, 0, st)
    assert out["statusCode"] == 502
    assert id_aliases.resolve("people", B_ID) == B_ID and st.exists(
        "output/people/b.json"
    )


def test_c2_the_pointer_exists_once_the_loser_is_deleted():
    st = Flaky()
    _people(st)
    assert ui._merge_files("people", MEMBERS, 0, st) is None
    assert id_aliases.resolve("people", B_ID) == A_ID
    assert not st.exists("output/people/b.json")


def test_c2_a_loser_whose_delete_failed_keeps_no_pointer():
    st = Flaky()
    _people(st)
    st.fail_deletes = {"output/people/b.json"}
    out = ui._merge_files("people", MEMBERS, 0, st)
    assert out["statusCode"] == 202  # partial: the group stays in the report
    assert st.exists("output/people/b.json")
    assert id_aliases.resolve("people", B_ID) == B_ID  # its id leads to itself
    # so the retry may pick either member as the survivor
    st.fail_deletes = set()
    assert ui._merge_files("people", MEMBERS, 1, st) is None


def test_c2_a_pointer_that_would_be_refused_changes_nothing():
    st = Flaky()
    _people(st)
    assert id_aliases.record("people", A_ID, B_ID, "test")  # a -> b exists already
    before = _snapshot_of(st)
    out = ui._merge_files("people", MEMBERS, 0, st)  # b -> a would close a cycle
    assert out["statusCode"] == 422
    assert _snapshot_of(st) == before and st.exists("output/people/b.json")
    # the same direction as the stored pointer finishes
    assert ui._merge_files("people", MEMBERS, 1, st) is None


def test_c2_can_record_stores_nothing():
    assert id_aliases.can_record("people", B_ID, A_ID) is True
    assert id_aliases.resolve("people", B_ID) == B_ID
    assert id_aliases.can_record("people", A_ID, A_ID) is False


# ---------- C3: only the members the reviewer saw are merged ------------------------------------


def _report(st, files):
    st.write_json(
        "output/people/duplicate_report.json",
        {"duplicates": [{"people": [{"filename": f, "name": f[:-5]} for f in files]}]},
    )


def _action(files, primary, excluded=()):
    return {
        "body": json.dumps(
            {
                "action": "merge",
                "entity_type": "people",
                "group_filenames": list(files),
                "primary_filename": primary,
                "excluded_filenames": list(excluded),
            }
        )
    }


def test_c3_a_member_gained_since_the_page_loaded_is_a_409_and_nothing_merges():
    st = Flaky()
    _people(st)
    st.write_json(
        "output/people/c.json", {"PersonID": "01HX7YZABCDEFGHJKMNPQRSTBC", "name": "C"}
    )
    _report(st, ["a.json", "b.json", "c.json"])  # c joined after the page loaded
    before = _snapshot_of(st)
    with pytest.raises(common.UiError) as exc:
        ui._handle_action(_action(["a.json", "b.json"], "a.json"), st, {})
    assert exc.value.status == 409
    assert _snapshot_of(st) == before  # nothing merged, no snapshot


def test_c3_only_the_seen_members_less_the_excluded_are_merged():
    st = Flaky()
    _people(st)
    st.write_json(
        "output/people/c.json", {"PersonID": "01HX7YZABCDEFGHJKMNPQRSTBC", "name": "C"}
    )
    _report(st, ["a.json", "b.json", "c.json"])
    resp = ui._handle_action(
        _action(["a.json", "b.json", "c.json"], "a.json", ["c.json"]), st, {}
    )
    assert resp["statusCode"] == 200
    assert st.exists("output/people/c.json") and not st.exists("output/people/b.json")


def test_c3_the_primary_must_be_among_the_included_members():
    st = Flaky()
    _people(st)
    _report(st, ["a.json", "b.json"])
    with pytest.raises(common.UiError) as exc:
        ui._handle_action(_action(["a.json", "b.json"], "b.json", ["b.json"]), st, {})
    assert exc.value.status == 422


# ---------- C4: a rename retry after an index-update failure resumes ----------------------------


def _rename_event(filename):
    return {"body": json.dumps({"entity_type": "people", "filename": filename})}


def test_c4_a_retry_after_an_index_failure_finishes_the_rename(monkeypatch):
    monkeypatch.setattr("src.utils.book_manifest.note_move", lambda *a: None)
    st = Flaky()
    rec = {"PersonID": A_ID, "name": "Ann Doe", "event_mentions": []}
    st.write_json("output/people/old.json", rec)
    st.write_json("output/people/index.json", {"ann doe": "old.json"})
    new = ui._content_filename("people", "Ann Doe", rec)
    st.fail_writes = {"output/people/index.json"}
    first = ui._rename_to_match_content(_rename_event("old.json"), st)
    assert first["statusCode"] == 500 and st.exists(f"output/people/{new}")
    st.fail_writes = set()
    second = ui._rename_to_match_content(_rename_event("old.json"), st)
    assert second["statusCode"] == 200
    assert json.loads(second["body"])["result"] == "renamed"
    assert not st.exists("output/people/old.json")
    assert st.read_json("output/people/index.json")["ann doe"] == new


def test_c4_another_record_at_the_new_name_is_still_a_409():
    st = Flaky()
    rec = {"PersonID": A_ID, "name": "Ann Doe", "event_mentions": []}
    st.write_json("output/people/old.json", rec)
    new = ui._content_filename("people", "Ann Doe", rec)
    st.write_json(f"output/people/{new}", {**rec, "PersonID": B_ID})
    resp = ui._rename_to_match_content(_rename_event("old.json"), st)
    assert resp["statusCode"] == 409 and st.exists("output/people/old.json")


# ---------- C5: a repoint never leaves duplicate ids; undo re-inserts the loser's id ------------


@pytest.mark.parametrize(
    "refs,expected",
    [
        ([A_ID, B_ID], [A_ID]),
        ([B_ID, A_ID], [A_ID]),
        (["X", B_ID, "Y", A_ID, B_ID], ["X", A_ID, "Y"]),
        ([B_ID], [A_ID]),
    ],
)
def test_c5_the_repoint_keeps_the_survivor_once_and_the_undo_restores_the_list(
    refs, expected
):
    d = _event(refs)
    moved = ui._repoint_subevents(d["Event"], {"people": {B_ID: A_ID}})
    assert d["Event"]["Sub-events"][0]["people"] == expected
    assert ui._restore_ref_positions(d["Event"], moved) == len(moved)
    assert d["Event"]["Sub-events"][0]["people"] == refs


def test_c5_the_rule_is_the_one_merge_uses():
    refs = [B_ID, "X", A_ID]
    shared = list(refs)
    ref_rebase._repoint_list(shared, {B_ID: A_ID})
    d = _event(refs)
    ui._repoint_subevents(d["Event"], {"people": {B_ID: A_ID}})
    assert d["Event"]["Sub-events"][0]["people"] == shared


def test_c5_an_entry_added_after_the_merge_is_kept_and_a_replaced_one_changed_is_left():
    d = _event([A_ID, B_ID])
    moved = ui._repoint_subevents(d["Event"], {"people": {B_ID: A_ID}})
    d["Event"]["Sub-events"][0]["people"].append("Z")  # added after the merge
    assert ui._restore_ref_positions(d["Event"], moved) == len(moved)
    assert d["Event"]["Sub-events"][0]["people"] == [A_ID, B_ID, "Z"]
    d = _event([B_ID])
    moved = ui._repoint_subevents(d["Event"], {"people": {B_ID: A_ID}})
    d["Event"]["Sub-events"][0]["people"] = ["Q"]  # the survivor's id edited away
    assert ui._restore_ref_positions(d["Event"], moved) == 0
    assert d["Event"]["Sub-events"][0]["people"] == ["Q"]


def test_c5_a_merge_then_undo_restores_a_list_holding_both_ids():
    st = Flaky()
    _people(st)
    keys = _events(st, refs=(A_ID, "X", B_ID))
    before = _snapshot_of(st)
    sid, out = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert out is None
    assert st.read_json(keys[0])["Event"]["Sub-events"][0]["people"] == [A_ID, "X"]
    assert _undo(st, sid)["statusCode"] == 200
    for k in keys:
        assert st.read_json(k) == before[k]


# ---------- C6: queued photo moves are journaled; undo retracts them ----------------------------


def _with_photo():
    st = Flaky()
    _people(
        st, images=[{"url": "https://a.org/i.jpg", "sha256": SHA, "source": "openserp"}]
    )
    return st


def test_c6_the_queued_moves_are_journaled_and_an_undo_deletes_the_undrained_ones():
    st = _with_photo()
    sid, out = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert out is None
    queued = st.read_json(f"dedup/history/{sid}/journal.json")["queued_moves"]
    assert (
        len(queued) == 1 and queued[0]["old_id"] == B_ID and queued[0]["new_id"] == A_ID
    )
    assert _QUEUE.exists(queued[0]["name"])
    resp = _undo(st, sid)
    assert resp[
        "statusCode"
    ] == 200 and "photo_moves_already_applied" not in json.loads(resp["body"])
    assert not _QUEUE.exists(queued[0]["name"])  # the drain never applies it


def test_c6_a_drained_move_is_reported_in_an_actionable_alert(observed):
    st = _with_photo()
    sid, _ = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    queued = st.read_json(f"dedup/history/{sid}/journal.json")["queued_moves"]
    _QUEUE.delete(queued[0]["name"])  # a phase task applied and deleted it
    resp = _undo(st, sid)
    body = json.loads(resp["body"])
    assert resp["statusCode"] == 200
    assert body["photo_moves_already_applied"][0]["new_id"] == A_ID
    event, kw = next(o for o in observed if o[0] == "undo_photo_moves_applied")
    assert kw["moves"] == 1 and B_ID in kw["ids"]


def test_c6_retract_ignores_names_that_are_not_queue_objects():
    assert photo_pending.retract(["../x.json", 5, "nope"]) == ([], [], [])


# ---------- C7: the final journal save is retried; the manifests flush in a finally -------------


def test_c7_a_failed_journal_done_save_is_retried_once(monkeypatch):
    st = Flaky()
    _people(st)
    real = ui._expected_states

    def arm(storage, *a):
        for k in list(st.data):
            if k.endswith("/journal.json"):
                st.flaky[k] = 1  # the next save fails once
        return real(storage, *a)

    monkeypatch.setattr(ui, "_expected_states", arm)
    sid, out = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert out is None
    assert st.read_json(f"dedup/history/{sid}/journal.json")["complete"] is True


def test_c7_a_journal_that_cannot_be_saved_still_flushes_the_manifests(
    monkeypatch, observed, _env
):
    st = Flaky()
    _people(st)
    real = ui._expected_states

    def arm(storage, *a):
        for k in list(st.data):
            if k.endswith("/journal.json"):
                st.flaky[k] = 5  # both tries fail
        return real(storage, *a)

    monkeypatch.setattr(ui, "_expected_states", arm)
    with pytest.raises(OSError):
        ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert not st.exists("output/people/b.json")  # the delete happened
    assert _env == [1]  # so the books were repointed in the finally
    assert any(e == "journal_done_failed" for e, _ in observed)


def test_c7_a_merge_that_deleted_nothing_does_not_flush(_env):
    st = Flaky()
    _people(st)
    st.fail_deletes = {"output/people/b.json"}
    ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert _env == []


# ---------- C9: the "changed since" check is a content hash minus volatile fields ---------------


def test_c9_the_stamp_ignores_the_fields_every_write_restamps():
    a = {"name": "A", "_last_updated": "2026-01-01", "_schema_version": "2.6"}
    b = {"name": "A", "_last_updated": "2027-02-02", "_schema_version": "2.7"}
    assert ui._stamp(a) == ui._stamp(b)
    assert ui._stamp(a) != ui._stamp({**a, "name": "B"})
    assert ui._stamp({**a, "x": 1}) != ui._stamp(
        a
    )  # a value changed, _last_updated did not


def test_c9_a_restamp_alone_does_not_block_the_undo_but_an_edit_does():
    st = Flaky()
    _people(st)
    sid, _ = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    survivor = st.read_json("output/people/a.json")
    st.write_json("output/people/a.json", {**survivor, "_last_updated": "2099-01-01"})
    assert _undo(st, sid)["statusCode"] == 200
    # again: merge, then change a value while _last_updated stays
    st2 = Flaky()
    _people(st2)
    sid2, _ = ui._merge_with_snapshot("people", MEMBERS, 0, st2)
    survivor = st2.read_json("output/people/a.json")
    st2.write_json("output/people/a.json", {**survivor, "rank": "Colonel"})
    resp = _undo(st2, sid2)
    assert resp["statusCode"] == 409 and json.loads(resp["body"])["changed"] == [
        "a.json"
    ]


# ---------- C10 / S2: the stored journal is validated on undo -----------------------------------


def _journal_for_undo(st, **over):
    st.write_json(
        "dedup/history/1700000000000/manifest.json",
        {"entity_type": "people", "prefix": "output/people", "files": ["a.json"]},
    )
    st.write_json("dedup/history/1700000000000/people/a.json", {"name": "A"})
    j = {"entity_type": "people", "entity_dir": "people", "complete": False}
    j.update(over)
    st.write_json("dedup/history/1700000000000/journal.json", j)


_REF_OK = {
    "file": "output/content/b/c-event.json",
    "sub": 0,
    "key": "people",
    "pos": 0,
    "old": "a",
    "new": "b",
}


@pytest.mark.parametrize(
    "over",
    [
        {"entity_dir": "places"},
        {"entity_dir": "../people"},
        {"pointers": [{"old": "x", "new": B_ID}]},
        {"pointers": [{"old": A_ID}]},
        {"pointers": "no"},
        {"index": {"a": ["only-one"]}},
        {"index": {"a": [1, 2]}},
        {"index": ["a"]},
        {"index": {"a": ["x", "y", "z"]}},
        {
            "refs": [
                {
                    "file": "output/people/a.json",
                    "sub": 0,
                    "key": "people",
                    "pos": 0,
                    "old": "a",
                    "new": "b",
                }
            ]
        },
        {
            "refs": [
                {
                    "file": "output/content/b/c-event.json",
                    "sub": "0",
                    "key": "people",
                    "pos": 0,
                    "old": "a",
                    "new": "b",
                }
            ]
        },
        {"retired": [{"id": "x"}]},
        {"manifest_books": {"a.json": "b"}},
        {"queued_moves": [{"name": "../x"}]},
        {"expected": {"a.json": 5}},
        {"complete": "yes"},
        {"undone": 1},
        {"refs": [{**_REF_OK, "key": "event_mentions"}]},
        {"manifest_books": {"../x.json": ["b"]}},
        {"manifest_books": {"index.json": ["b"]}},
        {
            "manifest_books": {"a.json": ["x#people"]}
        },  # a book is a safe slug, not a key part
        {"manifest_books": {"a.json": [".."]}},
        {"retired": [{"file": "../x.json"}]},
        {"retired": [{"file": "index.json"}]},
    ],
)
def test_c10_an_invalid_journal_is_a_400_and_an_alert_and_restores_nothing(
    over, observed
):
    st = Flaky()
    _journal_for_undo(st, **over)
    resp = _undo(st, "1700000000000")
    assert resp["statusCode"] == 400
    assert any(e == "undo_journal_invalid" for e, _ in observed)
    assert not st.exists("output/people/a.json")


def test_c10_a_sound_journal_is_accepted():
    st = Flaky()
    _journal_for_undo(
        st,
        pointers=[{"old": B_ID, "new": A_ID}],
        index={"a": [None, "a.json"], "b": ["b.json", "a.json"]},
        refs=[
            {
                "file": "output/content/b/c-event.json",
                "sub": 0,
                "key": "people",
                "pos": 1,
                "old": B_ID,
                "new": None,
                "pass": 1,
            }
        ],
        retired=[{"file": "b.json", "id": B_ID}],
        manifest_books={"b.json": ["book1"]},
    )
    st.write_json("output/content/b/c-event.json", _event([A_ID]))
    st.write_json("output/people/index.json", {"a": "a.json", "b": "a.json"})
    assert _undo(st, "1700000000000")["statusCode"] == 200


# ---------- C13 / C14 ---------------------------------------------------------------------------


def test_c13_re_clustering_members_without_a_name_does_not_raise():
    st = Flaky()
    _report(st, ["x.json", "y.json"])
    people = [{"filename": "p.json", "group_name": "1st Div"}, {"filename": "q.json"}]
    ui._re_cluster_and_add("people", people, st)  # was a KeyError on p1["name"]


def test_c14_the_refused_commit_and_rename_422s_carry_the_reason(monkeypatch):
    monkeypatch.setattr(ui, "last_refusal_reason", lambda: "schema: rank")
    monkeypatch.setattr(ui.ui_common, "write_json_checked", lambda *a: False)
    st = Flaky()
    _people(st)
    out = ui._merge_files("people", MEMBERS, 0, st)
    assert (
        out["statusCode"] == 422 and json.loads(out["body"])["reason"] == "schema: rank"
    )
    rec = {"PersonID": A_ID, "name": "Ann Doe"}
    resp = ui._rename_apply(
        st, "people", "output/people", "a.json", "z.json", "Ann Doe", rec
    )
    assert (
        resp["statusCode"] == 422
        and json.loads(resp["body"])["reason"] == "schema: rank"
    )


# ---------- S1: IAM -----------------------------------------------------------------------------


def _template(name):
    import yaml

    class L(yaml.SafeLoader):
        pass

    L.add_multi_constructor(
        "!",
        lambda loader, suffix, node: (
            loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode) else None
        ),
    )
    return yaml.load((ROOT / "cloudformation" / name).read_text(), Loader=L)


def _dedup_ui_statements():
    role = _template("compute.yaml")["Resources"]["DedupUIRole"]
    return role["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]


def test_s1_the_pointer_delete_is_limited_to_the_entities_the_review_ui_merges():
    statements = {s["Sid"]: s for s in _dedup_ui_statements()}
    assert "dynamodb:DeleteItem" not in statements["MergePointers"]["Action"]
    retract = statements["MergePointerRetract"]
    assert retract["Action"] == "dynamodb:DeleteItem"
    keys = retract["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
    assert sorted(keys) == ["equipment#*", "people#*", "people_groups#*", "places#*"]
    deleters = [
        s["Sid"]
        for s in _dedup_ui_statements()
        if "dynamodb:DeleteItem"
        in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    ]
    assert deleters == ["MergePointerRetract"]


def test_s1_the_id_aliases_table_has_point_in_time_recovery():
    table = _template("storage.yaml")["Resources"]["IdAliasTable"]["Properties"]
    assert (
        table["PointInTimeRecoverySpecification"]["PointInTimeRecoveryEnabled"] is True
    )


def test_s1_the_undo_may_delete_queued_photo_moves_and_nothing_more_in_output_photos():
    statements = {s["Sid"]: s for s in _dedup_ui_statements()}
    res = [r for r in statements["S3DeleteMergedRecords"]["Resource"]]
    assert any(r.endswith("/output/photos/pending_moves/*") for r in res)
    assert not any("/output/photos/" in r and "pending_moves" not in r for r in res)


# ---------- S5: the backups land on their real key ----------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["b.json", "a.json.pre-merge.b.json", "b.json.merge.json"],
)
def test_s5_a_json_backup_is_not_diverted_to_the_av_staging_area(name):
    from src.ingestion.av_scan import staged_key

    body = json.dumps(
        {"name": "Ünïcode Straße", "x": [1, 2]}, ensure_ascii=False
    ).encode()
    key = f"dedup/backups/people/{name}"
    assert staged_key(key, body) == key


def test_s5_a_backup_that_would_be_staged_stops_the_deletes(tmp_path, observed):
    root = tmp_path / "dedup" / "backups" / "people"
    root.mkdir(parents=True)
    (root / "b.json").write_bytes(b"\x00\x01 not text")
    edir = tmp_path / "output" / "people"
    edir.mkdir(parents=True)
    st = Flaky()
    assert ui._upload_backups(st, edir) is False
    assert observed[0][0] == "backup_would_be_staged" and not st.data


def test_s5_the_backups_of_a_merge_are_written_at_their_keys():
    st = Flaky()
    _people(st)
    assert ui._merge_files("people", MEMBERS, 0, st) is None
    assert json.loads(st.data["dedup/backups/people/b.json"])["PersonID"] == B_ID
    assert not any(k.startswith("unscanned/") for k in st.data)


# ---------- ref_rebase: the tracked repoint and its inverse -------------------------------------


@pytest.mark.parametrize(
    "moves",
    [
        [{"pos": 5, "old": "a", "new": "b"}],  # past the end
        [{"pos": 0, "old": "a", "new": "zzz"}],  # the list no longer holds that id
        [
            {"pos": 0, "old": "a", "new": "b"},
            {"pos": 0, "old": "c", "new": "b"},
        ],  # twice
    ],
)
def test_restore_list_tracked_refuses_what_does_not_match_and_changes_nothing(moves):
    items = ["b", "x"]
    assert ref_rebase.restore_list_tracked(items, moves) is False
    assert items == ["b", "x"]


def test_repoint_list_tracked_reports_replaced_and_dropped_positions():
    items = ["B", "x", "A", "B"]
    moves = ref_rebase.repoint_list_tracked(items, {"B": "A"})
    assert items == ["A", "x"]
    assert moves == [
        {"pos": 0, "old": "B", "new": "A"},
        {"pos": 2, "old": "A", "new": None},
        {"pos": 3, "old": "B", "new": None},
    ]
    assert ref_rebase.restore_list_tracked(items, moves) is True
    assert items == ["B", "x", "A", "B"]


# ---------- round 2: partial merge stays resumable, index journaled first, rename resume --------


def test_r2_a_partial_merge_is_not_complete_and_one_undo_restores_everything():
    st = Flaky()
    _people(st)
    keys = _events(st)
    before = _snapshot_of(st)
    st.fail_deletes = {"output/people/b.json"}
    sid1, first = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert first["statusCode"] == 202
    j = st.read_json(f"dedup/history/{sid1}/journal.json")
    assert j["complete"] is False  # was True: a retry then took a second snapshot
    st.fail_deletes = set()
    sid2, second = ui._merge_with_snapshot("people", MEMBERS, 0, st)
    assert second is None and sid2 == sid1
    assert sum(1 for k in st.data if k.endswith("/manifest.json")) == 1
    assert st.read_json(f"dedup/history/{sid1}/journal.json")["complete"] is True
    assert _undo(st, sid1)["statusCode"] == 200
    for k in keys + ["output/people/a.json", "output/people/b.json"]:
        assert st.read_json(k) == before[k]
    assert (
        st.read_json("output/people/index.json") == before["output/people/index.json"]
    )


def test_r2_the_index_change_is_journaled_before_the_first_upload(monkeypatch):
    st = Flaky()
    _people(st)
    order = []
    real_add = ui._Journal.add

    def add(self, **fields):
        order.append(("journal", sorted(fields)))
        return real_add(self, **fields)

    real_write = st.write_json

    def write(path, data):
        order.append(("write", path))
        return real_write(path, data)

    monkeypatch.setattr(ui._Journal, "add", add)
    monkeypatch.setattr(st, "write_json", write)
    ui._merge_with_snapshot("people", MEMBERS, 0, st)
    first_upload = next(
        i
        for i, (k, v) in enumerate(order)
        if k == "write" and v.startswith("output/people/")
    )
    idx = next(i for i, (k, v) in enumerate(order) if k == "journal" and "index" in v)
    assert idx < first_upload


def test_r2_a_journal_failure_before_the_upload_writes_nothing():
    st = Flaky()
    _people(st)
    before = _snapshot_of(st)
    real = st.write_json

    def write(path, data):
        if path.endswith("/journal.json") and data.get("index"):
            raise OSError("journal down")
        return real(path, data)

    st.write_json = write
    with pytest.raises(OSError):
        ui._merge_with_snapshot("people", MEMBERS, 0, st)
    for k in (
        "output/people/a.json",
        "output/people/b.json",
        "output/people/index.json",
    ):
        assert st.read_json(k) == before[k]  # no survivor / index upload happened


def test_r2_a_resumed_rename_rewrites_a_diverged_copy_before_deleting_the_old(
    monkeypatch,
):
    monkeypatch.setattr("src.utils.book_manifest.note_move", lambda *a: None)
    st = Flaky()
    rec = {"PersonID": A_ID, "name": "Ann Doe", "event_mentions": [], "rank": "Sgt"}
    st.write_json("output/people/old.json", rec)
    st.write_json("output/people/index.json", {"ann doe": "old.json"})
    new = ui._content_filename("people", "Ann Doe", rec)
    st.write_json(f"output/people/{new}", {**rec, "rank": "Pvt"})  # stale copy, same PK
    resp = ui._rename_to_match_content(_rename_event("old.json"), st)
    assert resp["statusCode"] == 200
    assert st.read_json(f"output/people/{new}")["rank"] == "Sgt"
    assert not st.exists("output/people/old.json")


def test_r2_a_diverged_copy_that_cannot_be_rewritten_keeps_the_old_file(monkeypatch):
    monkeypatch.setattr("src.utils.book_manifest.note_move", lambda *a: None)
    monkeypatch.setattr(ui.ui_common, "write_json_checked", lambda *a: False)
    st = Flaky()
    rec = {"PersonID": A_ID, "name": "Ann Doe", "event_mentions": [], "rank": "Sgt"}
    st.write_json("output/people/old.json", rec)
    new = ui._content_filename("people", "Ann Doe", rec)
    st.write_json(f"output/people/{new}", {**rec, "rank": "Pvt"})
    resp = ui._rename_to_match_content(_rename_event("old.json"), st)
    assert resp["statusCode"] == 409 and st.exists("output/people/old.json")


def test_r3_expected_stamps_are_kept_across_attempts():
    """A member deleted by an earlier attempt keeps its stamp in the journal (review round 3)."""
    merge = ui._JOURNAL_MERGERS["expected"]
    assert merge({"a.json": "s1", "b.json": "s2"}, {"a.json": "s3"}) == {
        "a.json": "s3",
        "b.json": "s2",
    }
    assert merge(None, {"a.json": "s1"}) == {"a.json": "s1"}

"""The dedup UI queues photo moves and never locks; a phase task drains them (owner D27)."""

import json
import os
import time

import pytest

from src.utils import photo_pending as pp
from src.utils import photo_records as pr

OLD, NEW = "01HAAAAAAAAAAAAAAAAAAAAAAA", "01HBBBBBBBBBBBBBBBBBBBBBBB"
SHA = "sha256:" + "a" * 64
C = "01HCCCCCCCCCCCCCCCCCCCCCCC"
NAME1 = "01HZZZZZZZZZZZZZZZZZZZZZZ1"
NAME2 = "01HZZZZZZZZZZZZZZZZZZZZZZ2"
D = "01HDDDDDDDDDDDDDDDDDDDDDDD"


POINTERS = {}  # old id -> survivor id: the merge pointers the tests set up


@pytest.fixture(autouse=True)
def _local(tmp_path, monkeypatch):
    from src.utils import id_aliases

    monkeypatch.delenv("S3_BUCKET", raising=False)
    monkeypatch.chdir(tmp_path)
    POINTERS.clear()
    POINTERS[OLD] = NEW

    def resolve(entity, rid, consistent=False):
        seen = 0
        while rid in POINTERS and seen < 20:
            rid, seen = POINTERS[rid], seen + 1
        return rid

    monkeypatch.setattr(id_aliases, "resolve", resolve)
    monkeypatch.setattr(pp, "_max_age_days", lambda: 7.0)
    return tmp_path


def _image():
    return {"sha256": SHA, "local_path": "output/photos/files/" + "a" * 64 + ".jpg"}


def _files():
    return sorted((pp._LOCAL_DIR).glob("*.json"))


def test_queue_writes_one_object_per_move():
    assert pp.queue_moves([("people", OLD, NEW, [_image()])]) == 1
    (f,) = _files()
    item = json.loads(f.read_text())
    assert (item["entity"], item["old_id"], item["new_id"]) == ("people", OLD, NEW)
    assert item["source"] == "dedup_ui" and item["images"] == [_image()]


def test_queue_skips_empty_and_identity_moves():
    assert (
        pp.queue_moves([("people", OLD, NEW, []), ("people", OLD, OLD, [_image()])])
        == 0
    )
    assert _files() == []


def test_queue_never_takes_a_lock(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the Lambda path must not lock")

    monkeypatch.setattr(pr, "_locked", boom)
    monkeypatch.setattr(pr, "repoint_checked", boom)
    assert pp.queue_moves([("people", OLD, NEW, [_image()])]) == 1


def test_a_failed_queue_write_is_said(monkeypatch):
    class Bad:
        def write_json(self, *a):
            raise OSError("denied")

    monkeypatch.setattr(pp, "_store", lambda: Bad())
    errors = []
    monkeypatch.setattr(pp, "observe_error", lambda *a, **k: errors.append(a[1]))
    assert pp.queue_moves([("people", OLD, NEW, [_image()])]) == 0
    assert errors == ["queue_failed"]


def test_drain_applies_then_deletes(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    seen = []
    monkeypatch.setattr(pr, "repoint_checked", lambda *a: seen.append(a) or (1, 0))
    s = pp.drain(lambda e, i: i == NEW)
    assert (s["applied"], s["kept"], s["other_book"], s["dropped"]) == (1, 0, 0, 0)
    assert seen[0][1:] == ("people", OLD, NEW)
    assert _files() == []


def test_drain_keeps_a_move_whose_record_write_failed(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    monkeypatch.setattr(pr, "repoint_checked", lambda *a: (0, 1))
    assert pp.drain()["kept"] == 1
    assert len(_files()) == 1


def _two_moves():
    pp.queue_moves(
        [
            ("people", OLD, NEW, [_image()]),
            ("people", C, NEW, [_image()]),
        ]
    )
    POINTERS[C] = NEW


def test_a_survivor_on_another_books_disk_stays_queued_with_an_info_line(monkeypatch):
    _two_moves()
    infos, warns = [], []
    monkeypatch.setattr(pp, "observe_info", lambda *a, **k: infos.append(a[1]))
    monkeypatch.setattr(pp, "observe_warn", lambda *a, **k: warns.append(a[1]))
    s = pp.drain(lambda e, i: False)
    assert (s["kept"], s["other_book"]) == (2, 2)
    assert "waiting" in infos and warns == [] and len(_files()) == 2


def test_a_survivor_merged_away_again_and_not_here_is_other_book_not_a_warning(
    monkeypatch,
):
    _two_moves()
    said = _capture(monkeypatch)
    POINTERS[NEW] = D  # the survivor was merged away again, and D is not on this disk
    s = pp.drain(lambda e, i: False)
    assert (s["kept"], s["other_book"]) == (2, 2)
    assert said["warn"] == [] and said["error"] == [] and len(_files()) == 2
    assert dict(said["obs"])["drained"]["status"] == "ok"


@pytest.mark.parametrize(
    "bad",
    [
        {"entity": "../x", "old_id": OLD, "new_id": NEW, "images": []},
        {"entity": "people", "old_id": "nope", "new_id": NEW, "images": []},
        {"entity": "people", "old_id": OLD, "new_id": NEW, "images": "x"},
        {"entity": "people"},
        {"entity": [], "old_id": OLD, "new_id": NEW, "images": []},
        {"entity": {}, "old_id": OLD, "new_id": NEW, "images": []},
        {"entity": "people", "old_id": [OLD], "new_id": NEW, "images": []},
        {"entity": "people", "old_id": OLD, "new_id": NEW, "images": ["x"]},
        {"entity": "people", "old_id": OLD, "new_id": NEW, "images": [{}] * 501},
        {"entity": "people", "old_id": OLD, "new_id": NEW, "images": [{}]},
        {
            "entity": "people",
            "old_id": OLD,
            "new_id": NEW,
            "images": [{"sha256": [SHA]}],
        },
        {"entity": "people", "old_id": OLD, "new_id": NEW, "images": [{"sha256": 5}]},
        {
            "entity": "people",
            "old_id": OLD,
            "new_id": NEW,
            "images": [{"sha256": "a" * 64}],
        },
        {
            "entity": "people",
            "old_id": OLD,
            "new_id": NEW,
            "images": [{"sha256": SHA.upper()}],
        },
        {
            "entity": "people",
            "old_id": OLD,
            "new_id": NEW,
            "images": [{"sha256": SHA + "0"}],
        },
    ],
)
def test_an_invalid_move_is_dropped_with_one_warning(bad, monkeypatch):
    pp._store().write_json(f"{NAME1}.json", bad)
    pp._store().write_json(f"{NAME2}.json", bad)
    warns = []
    monkeypatch.setattr(pp, "observe_warn", lambda *a, **k: warns.append(a[1]))
    s = pp.drain()
    assert s["dropped"] == 2 and warns == ["invalid_dropped"] and _files() == []


def test_an_unreadable_record_keeps_the_move_and_writes_nothing(monkeypatch):
    entry = {"sha256": SHA, "local_path": _image()["local_path"]}
    pr.write_record(
        dict(entry, url="https://x.org/a.jpg"),
        pr.depicts_from_key(f"people#{OLD}", "A"),
    )
    before = pr._store().read_json(pr.record_name(SHA))
    pp.queue_moves([("people", OLD, NEW, [entry])])
    real = pr._store()

    class Flaky:
        def exists(self, n):
            return True

        def read_json(self, n):
            raise OSError("503")

        def write_json(self, *a):
            raise AssertionError("must not write over an unreadable record")

    monkeypatch.setattr(pr, "_store", lambda: Flaky())
    assert pp.drain()["kept"] == 1 and len(_files()) == 1
    monkeypatch.setattr(pr, "_store", lambda: real)
    assert real.read_json(pr.record_name(SHA)) == before
    assert pp.drain()["applied"] == 1 and _files() == []


def test_read_record_tells_absent_from_unreadable(monkeypatch):
    assert pr.read_record(SHA) is None

    class Bad:
        def exists(self, n):
            return True

        def read_json(self, n):
            return ["not", "a", "dict"]

    monkeypatch.setattr(pr, "_store", lambda: Bad())
    with pytest.raises(pr.RecordUnreadable):
        pr.read_record(SHA)
    assert pr.write_record({"sha256": SHA, "local_path": "x"}, []) is False
    assert pr.patch_record(SHA, {"a": 1}) is False
    assert pr.unlink_depicts(SHA, "people", OLD, "r") is False


def test_drain_is_idempotent_on_a_real_record():
    entry = {"sha256": SHA, "local_path": _image()["local_path"]}
    pr_name = pr.record_name(SHA)
    assert pr_name
    pp.queue_moves([("people", OLD, NEW, [entry])])
    assert pp.drain()["applied"] == 1  # no record: nothing to change, move is done
    assert _files() == []
    assert pp.drain()["applied"] == 0


@pytest.mark.parametrize(
    "raw",
    [
        b"{",  # malformed JSON
        b"[" * 200000,  # RecursionError
        b"\xff\xfe{}",  # bad UTF-8
        b"[]",  # not an object
    ],
    ids=["json", "nesting", "utf8", "not-object"],
)
def test_a_body_that_does_not_parse_is_dropped_not_kept_forever(raw, monkeypatch):
    pp._LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    (pp._LOCAL_DIR / f"{NAME1}.json").write_bytes(raw)
    said = _capture(monkeypatch)
    s = pp.drain()
    assert (s["dropped"], s["kept"], s["unreadable"], _files()) == (1, 0, 0, [])
    assert said["warn"] == ["invalid_dropped"] and said["error"] == []


def test_an_io_error_on_read_is_kept_as_unreadable(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    real = pp._store()

    class Down:
        def __getattr__(self, n):
            return getattr(real, n)

        def read_json_capped(self, *a):
            raise OSError("503")

    monkeypatch.setattr(pp, "_store", lambda root=None: Down())
    said = _capture(monkeypatch)
    s = pp.drain()
    assert (s["unreadable"], s["kept"], s["dropped"], len(_files())) == (1, 1, 0, 1)
    assert said["error"][0][0] == "unreadable"


def test_queue_skips_images_without_a_valid_sha_and_says_so(monkeypatch):
    said = _capture(monkeypatch)
    bad = [{"local_path": "x"}, {"sha256": ["x"]}, "str", {"sha256": "a" * 64}]
    assert pp.queue_moves([("people", OLD, NEW, bad + [_image()])]) == 1
    (f,) = _files()
    assert json.loads(f.read_text())["images"] == [_image()]
    assert said["warn"] == ["queue_images_skipped"]
    assert pp.queue_moves([("people", OLD, NEW, bad)]) == 0


def test_output_entity_exists(tmp_path):
    d = tmp_path / "out" / "people"
    d.mkdir(parents=True)
    (d / "a.json").write_text(json.dumps({"PersonID": NEW}))
    (d / "bad.json").write_text("{")
    ex = pp.output_entity_exists(tmp_path / "out")
    assert ex("people", NEW) and not ex("people", OLD) and not ex("places", NEW)


# --- review fixes: robustness, chains, real-merge check, queue age, bounds ----------------------------


def _capture(monkeypatch):
    said = {"error": [], "warn": [], "info": [], "obs": []}
    monkeypatch.setattr(
        pp, "observe_error", lambda *a, **k: said["error"].append((a[1], k))
    )
    monkeypatch.setattr(pp, "observe_warn", lambda *a, **k: said["warn"].append(a[1]))
    monkeypatch.setattr(
        pp, "observe_info", lambda *a, **k: said["info"].append((a[1], k))
    )
    monkeypatch.setattr(pp, "observe", lambda *a, **k: said["obs"].append((a[1], k)))
    return said


def test_an_exception_in_one_item_does_not_stop_the_others(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()]), ("people", C, NEW, [_image()])])
    POINTERS[C] = NEW
    said = _capture(monkeypatch)
    calls = []

    def flaky(images, entity, old, new):
        calls.append(old)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return (1, 0)

    monkeypatch.setattr(pr, "repoint_checked", flaky)
    s = pp.drain()
    assert (s["errors"], s["applied"], s["kept"]) == (1, 1, 1)
    name, fields = said["error"][0]
    assert name == "item_failed" and fields["err"] == "RuntimeError" and fields["path"]
    assert "note" in fields and len(_files()) == 1


def test_a_chain_applies_to_the_final_survivor(monkeypatch):
    POINTERS.update({OLD: NEW, NEW: C})
    entry = {"sha256": SHA, "local_path": _image()["local_path"]}
    pr.write_record(
        dict(entry, url="https://x.org/a.jpg"),
        pr.depicts_from_key(f"people#{OLD}", "A"),
    )
    pp.queue_moves([("people", OLD, NEW, [entry]), ("people", NEW, C, [])])
    exists = lambda e, i: i == C  # noqa: E731 - only the final survivor is on this disk
    s = pp.drain(exists)
    assert s["applied"] == 1 and _files() == []
    assert [d["PersonID"] for d in pr.read_record(SHA)["depicts"]] == [C]


def test_unreadable_aliases_keep_the_move_quietly(monkeypatch):
    from src.utils import id_aliases

    pp.queue_moves([("people", OLD, NEW, [_image()])])
    said = _capture(monkeypatch)
    monkeypatch.setattr(id_aliases, "resolve", lambda e, i: None)
    s = pp.drain(lambda e, i: True)
    assert (s["kept"], s["aliases_unreadable"], len(_files())) == (1, 1, 1)
    assert said["error"] == [] and said["warn"] == []
    assert dict(said["obs"])["drained"]["status"] == "ok"


@pytest.mark.parametrize(
    "setup,exists",
    [
        (lambda: POINTERS.pop(OLD), lambda e, i: True),  # no merge pointer at all
        (lambda: POINTERS.update({OLD: D}), lambda e, i: True),  # points elsewhere
    ],
)
def test_a_move_that_is_not_a_real_merge_is_rejected(setup, exists, monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    setup()
    _later(monkeypatch)
    said = _capture(monkeypatch)
    monkeypatch.setattr(
        pr, "repoint_checked", lambda *a: (_ for _ in ()).throw(AssertionError("no"))
    )
    s = pp.drain(exists)
    assert (s["rejected"], s["applied"], _files()) == (1, 0, [])
    name, f = said["error"][0]
    assert name == "rejected" and f["old"] == OLD and f["new"] == NEW and f["note"]
    assert dict(said["obs"])["drained"]["status"] == "warn"


def _later(monkeypatch, seconds=3600):
    """Run the drain `seconds` after the objects were written (a move must be 10 min old to be
    rejected)."""
    t = time.time() + seconds
    monkeypatch.setattr(pp, "_now", lambda: t)


def test_a_merge_whose_old_entity_is_still_here_is_kept_not_deleted(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    _later(monkeypatch)
    said = _capture(monkeypatch)
    s = pp.drain(lambda e, i: True)  # NEW and OLD are both on this disk
    assert (s["old_present"], s["kept"], s["rejected"], len(_files())) == (1, 1, 0, 1)
    assert said["error"] == [] and said["warn"] == []
    assert dict(said["info"])["waiting"]["old_present"] == 1
    assert dict(said["obs"])["drained"]["status"] == "ok"


def test_a_young_rejection_waits_as_pending_pointer(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    POINTERS.pop(OLD)
    said = _capture(monkeypatch)
    s = pp.drain(lambda e, i: False)  # just queued: the pointer may not be visible yet
    assert (s["pending_pointer"], s["rejected"], s["kept"], len(_files())) == (
        1,
        0,
        1,
        1,
    )
    assert said["error"] == [] and dict(said["info"])["waiting"]["pending_pointer"] == 1


def test_an_old_rejection_is_rechecked_with_a_consistent_read(monkeypatch):
    from src.utils import id_aliases

    pp.queue_moves([("people", OLD, NEW, [_image()])])
    calls = []

    def resolve(entity, rid, consistent=False):
        calls.append(consistent)
        if not consistent:
            return rid  # the stale (eventually consistent) read: no pointer yet
        return POINTERS.get(rid, rid)  # the strongly consistent read sees the merge

    monkeypatch.setattr(id_aliases, "resolve", resolve)
    monkeypatch.setattr(pr, "repoint_checked", lambda *a: (1, 0))
    _later(monkeypatch)
    s = pp.drain(lambda e, i: i == NEW)
    assert (s["applied"], s["rejected"], _files()) == (1, 0, [])
    assert calls[:2] == [False, False] and calls[2:] == [True, True]


def test_resolve_consistent_reads_with_consistent_read(monkeypatch):
    from unittest import mock

    from src.utils import id_aliases

    monkeypatch.undo()  # drop the fixture's stub of resolve
    table = mock.MagicMock()
    table.get_item.return_value = {}
    monkeypatch.setattr(id_aliases, "_table", lambda: table)
    assert id_aliases.resolve("people", OLD, consistent=True) == OLD
    assert table.get_item.call_args.kwargs["ConsistentRead"] is True
    id_aliases.resolve("people", OLD)
    assert table.get_item.call_args.kwargs["ConsistentRead"] is False


def test_the_queue_line_reports_length_and_age_and_stuck_raises_once(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    (f,) = _files()
    d = json.loads(f.read_text())
    d["queued_at"] = "2999-01-01T00:00:00+00:00"  # a forged date cannot hide the age
    f.write_text(json.dumps(d))
    old = time.time() - 30 * 86400
    os.utime(f, (old, old))
    said = _capture(monkeypatch)
    pp.drain(lambda e, i: False)  # another book's survivor: stays queued
    info = dict(said["info"])["queue"]
    assert info["length"] == 1 and info["oldest_h"] > 7 * 24
    name, fields = [e for e in said["error"] if e[0] == "stuck"][0]
    assert (
        fields["count"] == 1 and fields["oldest_h"] > 24 and "Phase 3" in fields["note"]
    )


@pytest.mark.parametrize("forged", ["0001-01-01", "2999-01-01T00:00:00+00:00", "x", 5])
def test_the_item_queued_at_is_ignored_for_age(forged, monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    (f,) = _files()
    d = json.loads(f.read_text())
    d["queued_at"] = forged
    f.write_text(json.dumps(d))
    said = _capture(monkeypatch)
    pp.drain(lambda e, i: False)
    assert dict(said["info"])["queue"]["oldest_h"] < 1
    assert [e for e in said["error"] if e[0] == "stuck"] == []


def test_queued_at_survives_odd_values():
    name = "01ARZ3NDEKTSV4RRFFQ69G5FAV.json"
    for bad in (float("nan"), float("inf"), "x", -1, 0, None, 10**400):
        assert pp._queued_at(bad, name) == pp._ulid_time(name)
    assert pp._queued_at(1234.5, name) == 1234.5
    assert pp._queued_at(None, "zzz") is None


def test_a_fresh_queue_is_not_stuck(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    said = _capture(monkeypatch)
    pp.drain(lambda e, i: False)
    assert dict(said["info"])["queue"]["length"] == 1
    assert [e for e in said["error"] if e[0] == "stuck"] == []


def test_the_age_limit_comes_from_config(monkeypatch):
    from src.utils import config

    monkeypatch.undo()  # drop the fixture's stub of _max_age_days
    monkeypatch.setattr(
        config, "load_config", lambda: {"photos": {"pending_moves_max_age_days": 3}}
    )
    assert pp._max_age_days() == 3.0
    monkeypatch.setattr(config, "load_config", lambda: {})
    assert pp._max_age_days() == 7.0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, "7", True, [3]])
def test_a_bad_age_limit_is_said_once_and_replaced_by_the_default(bad, monkeypatch):
    from src.utils import config

    monkeypatch.undo()
    monkeypatch.setattr(
        config, "load_config", lambda: {"photos": {"pending_moves_max_age_days": bad}}
    )
    warns = []
    monkeypatch.setattr(pp, "observe_warn", lambda *a, **k: warns.append((a[1], k)))
    assert pp._max_age_days() == 7.0
    ((name, f),) = warns
    assert name == "bad_max_age" and f["key"] == pp.MAX_AGE_KEY and f["note"]


def test_the_age_limit_is_read_once_per_drain(monkeypatch):
    calls = []
    monkeypatch.setattr(pp, "_max_age_days", lambda: calls.append(1) or 7.0)
    for _ in range(3):
        pp.queue_moves([("people", OLD, NEW, [_image()])])
    pp.drain(lambda e, i: False)
    assert calls == [1]


def test_only_actionable_kept_moves_make_the_final_line_warn(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    said = _capture(monkeypatch)
    pp.drain(lambda e, i: False)  # other_book: info
    assert dict(said["obs"])["drained"]["status"] == "ok"
    monkeypatch.setattr(pr, "repoint_checked", lambda *a: (0, 1))
    said = _capture(monkeypatch)
    pp.drain(lambda e, i: i == NEW)  # write failed: warn
    assert dict(said["obs"])["drained"]["status"] == "warn"


def test_an_item_already_applied_by_a_concurrent_drain_is_skipped_silently(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    said = _capture(monkeypatch)
    real = pp._store()

    class Racing:
        def __getattr__(self, n):
            return getattr(real, n)

        def read_json_capped(self, path, *a):
            real.delete(path)
            raise FileNotFoundError(path)

    monkeypatch.setattr(pp, "_store", lambda root=None: Racing())
    s = pp.drain(lambda e, i: True)
    assert (s["kept"], s["applied"], s["errors"], s["unreadable"]) == (0, 0, 0, 0)
    assert said["error"] == [] and said["warn"] == []


def test_an_s3_not_found_on_read_counts_as_already_applied(monkeypatch):
    class NoSuchKey(Exception):
        pass

    assert pp._is_absent(NoSuchKey()) and pp._is_absent(FileNotFoundError())
    assert not pp._is_absent(OSError("503"))


def test_queue_dedupes_chunks_and_caps_images():
    imgs = [{"sha256": f"sha256:{i:064x}", "local_path": "x"} for i in range(1200)]
    assert pp.queue_moves([("people", OLD, NEW, imgs + imgs[:5])]) == 3
    sizes = sorted(len(json.loads(f.read_text())["images"]) for f in _files())
    assert sizes == [200, 500, 500]


def test_apply_dedupes_shas_before_locking(monkeypatch):
    pp._store().write_json(
        f"{NAME1}.json",
        {"entity": "people", "old_id": OLD, "new_id": NEW, "images": [_image()] * 3},
    )
    seen = []
    monkeypatch.setattr(pr, "repoint_checked", lambda im, *a: seen.append(im) or (1, 0))
    pp.drain(lambda e, i: i == NEW)
    assert len(seen[0]) == 1


def test_drain_handles_at_most_the_cap_per_run(monkeypatch):
    monkeypatch.setattr(pp, "MAX_ITEMS_PER_DRAIN", 2)
    for _ in range(3):
        pp.queue_moves([("people", OLD, NEW, [_image()])])
    said = _capture(monkeypatch)
    s = pp.drain(lambda e, i: i == NEW)
    assert (s["applied"], s["over_cap"], len(_files())) == (2, 1, 1)
    assert dict(said["info"])["queue"]["length"] == 1
    assert dict(said["info"])["waiting"]["over_cap"] == 1


def test_an_oversized_object_is_dropped_unparsed(monkeypatch):
    monkeypatch.setattr(pp, "MAX_OBJECT_BYTES", 10)
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    store = pp._store()
    monkeypatch.setattr(
        store,
        "read_json_capped",
        lambda *a: (_ for _ in ()).throw(AssertionError("parsed")),
    )
    s = pp.drain(lambda e, i: True)
    assert s["dropped"] == 1 and _files() == []


def test_names_that_are_not_ulids_are_ignored_with_one_info_line(monkeypatch):
    pp._LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    (pp._LOCAL_DIR / "x.json").write_text("{")
    (pp._LOCAL_DIR / "lower0000000000000000000000.json").write_text("{")
    said = _capture(monkeypatch)
    s = pp.drain()
    assert (s["ignored"], s["kept"], s["dropped"]) == (2, 0, 0)
    assert said["error"] == [] and said["warn"] == []
    assert [n for n, _ in said["info"]].count("waiting") == 1
    assert len(list(pp._LOCAL_DIR.glob("*.json"))) == 2


def test_an_object_rewritten_since_it_was_read_is_kept(monkeypatch):
    pp.queue_moves([("people", OLD, NEW, [_image()])])
    (f,) = _files()
    real = pp._store()

    class Rewriting:
        def __getattr__(self, name):
            return getattr(real, name)

        def delete(self, path, stamp=None):
            f.write_text(f.read_text() + " ")  # a newer write lands before the delete
            return real.delete(path, stamp=stamp)

    monkeypatch.setattr(pp, "_store", lambda root=None: Rewriting())
    monkeypatch.setattr(pr, "repoint_checked", lambda *a: (1, 0))
    s = pp.drain(lambda e, i: i == NEW)
    assert (s["changed"], s["kept"], s["applied"]) == (1, 1, 0) and len(_files()) == 1


def test_a_move_rewritten_between_stat_and_read_is_kept_for_the_next_run(monkeypatch):
    from src.utils.storage import ObjectChanged

    pp.queue_moves([("people", OLD, NEW, [_image()])])
    real = pp._store()

    class Racy:
        def __getattr__(self, name):
            return getattr(real, name)

        def read_json_capped(self, *a):
            raise ObjectChanged("x")

    monkeypatch.setattr(pp, "_store", lambda root=None: Racy())
    s = pp.drain(lambda e, i: i == NEW)
    assert (s["changed"], s["kept"], s["dropped"], len(_files())) == (1, 1, 0, 1)


def test_500_kept_moves_cannot_starve_a_valid_one_beyond_one_extra_run(monkeypatch):
    # 500 moves wait for another book (kept; they sort first) and one valid move sorts last
    POINTERS[C] = D  # C was merged into D, which is not on this disk
    d = pp._LOCAL_DIR
    d.mkdir(parents=True, exist_ok=True)

    def body(old, new):
        return json.dumps(
            {"entity": "people", "old_id": old, "new_id": new, "images": [_image()]}
        )

    for n in range(500):
        (d / f"01A{n:023d}.json").write_text(body(C, D))
    good = d / "01Z00000000000000000000000.json"
    good.write_text(body(OLD, NEW))
    monkeypatch.setattr(pr, "repoint_checked", lambda *a: (1, 0))
    t = [0]  # start 0: the window is the first 500 names and misses the valid one
    monkeypatch.setattr(pp, "_start", lambda n: t[0])
    s = pp.drain(lambda e, i: i == NEW)
    assert (s["applied"], s["other_book"], s["over_cap"]) == (
        0,
        500,
        1,
    ) and good.exists()
    t[0] += 1  # the next run starts one name later and reaches it
    s = pp.drain(lambda e, i: i == NEW)
    assert s["applied"] == 1 and not good.exists() and len(_files()) == 500


def test_a_queue_within_the_cap_keeps_name_order(monkeypatch):
    names = [f"01A{n:023d}.json" for n in range(5)]
    assert pp._window(names) == (names, [])
    monkeypatch.setattr(pp, "MAX_ITEMS_PER_DRAIN", 2)
    monkeypatch.setattr(pp, "_start", lambda n: 3)
    assert pp._window(names) == (names[3:5], names[0:3])


def test_the_window_start_is_random_not_the_clock(monkeypatch):
    names = [f"01A{n:023d}.json" for n in range(600)]
    monkeypatch.setattr(pp, "_now", lambda: 3600.0)
    starts = {pp._window(names)[0][0] for _ in range(40)}
    assert len(starts) > 1  # a fixed clock no longer fixes the window


def test_a_forged_ulid_time_is_not_trusted(monkeypatch):
    monkeypatch.setattr(pp, "_now", lambda: 1_900_000_000.0)
    assert pp._ulid_time("00000000010000000000000000.json") is None  # 1970
    assert pp._ulid_time("7ZZZZZZZZZ0000000000000000.json") is None  # far future
    real = pp._ulid_time("01M9CB9G4SJAE65KPP8YPD05TD.json")
    assert real is not None and real >= pp._ULID_FLOOR


def test_a_closed_stream_value_error_keeps_the_move(tmp_path):
    class _Store:
        def read_json_capped(self, *a, **k):
            raise ValueError("I/O operation on closed file")

    item = pp._read(
        _Store(), "01M9CB9G4SJAE65KPP8YPD05TD.json", {"size": 10, "stamp": "x"}
    )
    assert item is None  # unreadable: kept and said, never dropped


def test_images_without_a_sha_are_skipped_silently(monkeypatch):
    said = []
    monkeypatch.setattr(pp, "observe_warn", lambda *a, **k: said.append(a[1]))
    pp._queueable("people", OLD, NEW, [{"ImageID": "x", "local_path": "book/fig1.png"}])
    assert said == []
    pp._queueable("people", OLD, NEW, [{"sha256": "sha256:nothex"}])
    assert said == ["queue_images_skipped"]


def test_a_409_conditional_conflict_counts_as_changed():
    from botocore.exceptions import ClientError

    from src.utils.storage import _precondition_failed

    for code in ("409", "ConditionalRequestConflict", "412", "PreconditionFailed"):
        assert _precondition_failed(
            ClientError({"Error": {"Code": code}}, "DeleteObject")
        )
    assert not _precondition_failed(
        ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject")
    )


def test_local_stat_stamp_changes_with_content(tmp_path):
    from src.utils.storage import LocalStorage

    st = LocalStorage(tmp_path)
    st.write_bytes("a.json", b"{}")
    a = st.stat("a.json")
    st.write_bytes("a.json", b'{"a": 1}')
    b = st.stat("a.json")
    assert a["size"] == 2 and a["stamp"] != b["stamp"] and b["modified"]
    with pytest.raises(FileNotFoundError):
        st.stat("nope.json")


def test_s3_stat_reads_one_head(monkeypatch):
    import datetime as dt
    from unittest import mock

    from src.utils.storage import S3Storage

    s3 = mock.MagicMock()
    s3.head_object.return_value = {
        "ContentLength": 7,
        "ETag": '"abc"',
        "LastModified": dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
    }
    with mock.patch("src.utils.aws_clients.get_s3", return_value=s3):
        st = S3Storage("b", "p")
    got = st.stat("x.json")
    assert got["size"] == 7 and got["stamp"] == '"abc"' and got["modified"] > 0


def test_the_local_queue_lives_under_the_output_root_not_the_cwd(tmp_path, monkeypatch):
    root = tmp_path / "elsewhere" / "output"
    other = tmp_path / "cwd"
    other.mkdir()
    monkeypatch.chdir(other)
    assert pp.queue_moves([("people", OLD, NEW, [_image()])], output_root=root) == 1
    assert len(list((root / "photos/pending_moves").glob("*.json"))) == 1
    assert not (other / "output").exists()
    monkeypatch.setattr(pr, "repoint_checked", lambda *a: (1, 0))
    assert pp.drain(lambda e, i: i == NEW, output_root=root)["applied"] == 1


# --- bounded + conditional storage primitives (both backends) -------------------------------------


@pytest.fixture
def s3_store():
    import boto3
    from moto import mock_aws

    from src.utils.storage import S3Storage

    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="test-bucket")
        yield S3Storage(bucket="test-bucket", region="us-east-1")


@pytest.fixture(params=["local", "s3"])
def any_store(request, tmp_path):
    from src.utils.storage import LocalStorage

    if request.param == "local":
        return LocalStorage(tmp_path / "st")
    return request.getfixturevalue("s3_store")


def _put(store, name, data):
    if hasattr(store, "s3"):
        store.s3.put_object(Bucket=store.bucket, Key=store._key(name), Body=data)
    else:
        store.write_bytes(name, data)


def test_read_json_capped_reads_within_the_cap(any_store):
    _put(any_store, "a.json", b'{"a": 1}')
    assert any_store.read_json_capped("a.json", 100) == {"a": 1}
    assert any_store.read_json_capped("a.json", 8) == {"a": 1}  # exactly the cap
    st = any_store.stat("a.json")
    assert any_store.read_json_capped("a.json", 100, st["stamp"]) == {"a": 1}


def test_read_json_capped_refuses_past_the_cap_without_reading_it_all(any_store):
    from src.utils.storage import ObjectTooLarge

    _put(any_store, "big.json", b'{"a": "' + b"x" * 5000 + b'"}')
    with pytest.raises(ObjectTooLarge):
        any_store.read_json_capped("big.json", 100)
    assert issubclass(ObjectTooLarge, ValueError)


@pytest.mark.parametrize(
    "raw,exc",
    [
        (b"{", ValueError),
        (b"\xff{}", UnicodeDecodeError),
        (b"[" * 200000 + b"]" * 200000, RecursionError),
    ],
    ids=["json", "utf8", "nesting"],
)
def test_read_json_capped_raises_parse_failures(any_store, raw, exc):
    _put(any_store, "bad.json", raw)
    with pytest.raises(exc):
        any_store.read_json_capped("bad.json", 1_000_000)


def test_read_json_capped_with_an_old_stamp_raises_changed(any_store):
    from src.utils.storage import ObjectChanged

    _put(any_store, "a.json", b'{"a": 1}')
    stamp = any_store.stat("a.json")["stamp"]
    _put(any_store, "a.json", b'{"a": 22}')
    with pytest.raises(ObjectChanged):
        any_store.read_json_capped("a.json", 100, stamp)


def test_read_json_capped_missing_is_the_not_found_error(any_store):
    with pytest.raises(Exception) as e:
        any_store.read_json_capped("nope.json", 100)
    assert pp._is_absent(e.value)


def test_delete_with_a_stale_stamp_keeps_the_object(any_store):
    from src.utils.storage import ObjectChanged

    _put(any_store, "a.json", b"{}")
    stamp = any_store.stat("a.json")["stamp"]
    _put(any_store, "a.json", b'{"v": 2}')
    with pytest.raises(ObjectChanged):
        any_store.delete("a.json", stamp=stamp)
    assert any_store.exists("a.json")
    any_store.delete("a.json", stamp=any_store.stat("a.json")["stamp"])
    assert not any_store.exists("a.json")
    any_store.delete("gone.json")  # unconditional delete of nothing is quiet


def test_s3_delete_uses_if_match_when_the_client_supports_it(s3_store):
    assert s3_store._conditional_delete()
    calls = []
    real = s3_store.s3.delete_object
    s3_store.s3.delete_object = lambda **k: calls.append(k) or real(**k)
    _put(s3_store, "a.json", b"{}")
    s3_store.delete("a.json", stamp=s3_store.stat("a.json")["stamp"])
    assert calls[0]["IfMatch"]


def test_s3_delete_without_conditional_support_compares_a_fresh_head(
    s3_store, monkeypatch
):
    from src.utils.storage import ObjectChanged

    monkeypatch.setattr(s3_store, "_conditional_delete", lambda: False)
    _put(s3_store, "a.json", b"{}")
    stamp = s3_store.stat("a.json")["stamp"]
    _put(s3_store, "a.json", b'{"v": 2}')
    with pytest.raises(ObjectChanged):
        s3_store.delete("a.json", stamp=stamp)
    s3_store.delete("a.json", stamp=s3_store.stat("a.json")["stamp"])
    assert not s3_store.exists("a.json")

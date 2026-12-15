"""L12: the one lost-write helper (src/utils/record_delta): apply_delta merge rules and
persist_delta under the lock (concurrent writer survives, gone record alerted, guard refusal
False, optional schema-contract path)."""

import json
from pathlib import Path
from unittest import mock

from src.utils.record_delta import apply_delta, persist_delta, snapshot

PID = "01HX7YZABCDEFGHJKMNPQRSTVW"
IMG_A = {"url": "https://i.example/a.png"}
IMG_B = {"url": "https://i.example/b.png"}
IMG_C = {"url": "https://i.example/c.png"}


def _person(tmp_path, **extra):
    d = tmp_path / "output" / "people"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "p.json"
    f.write_text(json.dumps({"PersonID": PID, "name": "Able", **extra}))
    return f


def _read(f):
    return json.loads(Path(f).read_text())


def test_snapshot_is_a_deep_copy():
    rec = {"a": {"b": [1]}}
    snap = snapshot(rec)
    rec["a"]["b"].append(2)
    assert snap == {"a": {"b": [1]}}


def test_apply_delta_keeps_concurrent_field_and_merges_nested_and_lists():
    base = {"a": 1, "nest": {"x": 1}, "items": ["i1"]}
    mine = {"a": 1, "nest": {"x": 1, "y": 2}, "items": ["i1", "mine"], "new": True}
    fresh = {"a": 1, "nest": {"x": 1, "z": 3}, "items": ["i1", "theirs"], "other": 9}
    apply_delta(fresh, base, mine)
    assert fresh == {
        "a": 1,
        "nest": {"x": 1, "y": 2, "z": 3},
        "items": ["i1", "theirs", "mine"],
        "new": True,
        "other": 9,
    }


def test_apply_delta_removes_only_what_the_step_removed():
    fresh = {"a": 1, "b": 2, "c": 3, "items": ["x", "y", "z"]}
    apply_delta(
        fresh,
        {"a": 1, "b": 2, "items": ["x", "y"]},
        {"a": 1, "items": ["x"]},
    )
    assert fresh == {"a": 1, "c": 3, "items": ["x", "z"]}


def test_apply_delta_replaces_a_fresh_non_list_and_a_list_new_to_the_step():
    fresh = {"items": "scalar", "tags": ["t1"]}
    apply_delta(fresh, {}, {"items": ["a"], "tags": ["t2"]})
    assert fresh == {"items": ["a"], "tags": ["t1", "t2"]}


def test_apply_delta_does_not_alias_the_step_data():
    after = {"nest": {"x": [1]}}
    fresh = {}
    apply_delta(fresh, {}, after)
    fresh["nest"]["x"].append(2)
    assert after == {"nest": {"x": [1]}}


def test_persist_delta_keeps_a_concurrent_writers_field_and_list_item(tmp_path):
    f = _person(tmp_path, images=[IMG_A])
    data = _read(f)
    before = snapshot(data)
    data["images"].append(IMG_B)
    data["openserp_searched"] = True
    other = _read(f)
    other["images"].append(IMG_C)
    other["aliases"] = ["Abe"]
    f.write_text(json.dumps(other))

    assert persist_delta(f, before, data, "test") is True

    now = _read(f)
    assert [i["url"] for i in now["images"]] == [
        i["url"] for i in (IMG_A, IMG_C, IMG_B)
    ]
    assert now["aliases"] == ["Abe"]
    assert now["openserp_searched"] is True


def test_persist_delta_no_change_is_true_and_writes_nothing(tmp_path):
    f = tmp_path / "gone.json"  # not even read when there is nothing to write
    assert persist_delta(f, {"a": 1}, {"a": 1}, "test") is True
    assert not f.exists()


def test_persist_delta_missing_record_is_alerted_once_path_and_false(tmp_path):
    f = tmp_path / "output" / "people" / "gone.json"
    f.parent.mkdir(parents=True)
    with mock.patch("src.utils.observe.observe_warn_counted") as warn:
        assert persist_delta(f, {"a": 1}, {"a": 2}, "test") is False
    assert warn.call_args.args[:2] == ("test", "delta_target_missing")
    assert "restore_s3_versions.py" in warn.call_args.kwargs["note"]
    assert not f.exists()  # never re-created from a stale snapshot


def test_persist_delta_empty_record_is_alerted_and_false(tmp_path):
    f = tmp_path / "output" / "people" / "empty.json"
    f.parent.mkdir(parents=True)
    f.write_text("{}")
    with mock.patch("src.utils.observe.observe_warn_counted") as warn:
        assert persist_delta(f, {"a": 1}, {"a": 2}, "test") is False
    assert warn.call_args.args[:2] == ("test", "delta_target_missing")


def test_persist_delta_refused_write_is_false(tmp_path):
    f = _person(tmp_path)
    data = _read(f)
    before = snapshot(data)
    data["not_in_the_schema"] = 1
    assert persist_delta(f, before, data, "test") is False
    assert "not_in_the_schema" not in _read(f)


def test_persist_delta_with_entity_stamps_schema_metadata(tmp_path):
    f = _person(tmp_path)
    data = _read(f)
    before = snapshot(data)
    data["name"] = "Baker"
    assert persist_delta(f, before, data, "people", entity="people") is True
    now = _read(f)
    assert now["name"] == "Baker" and "_schema_version" in now


def test_persist_delta_with_entity_skips_a_future_schema_record(tmp_path):
    f = _person(tmp_path, _schema_version="99.0")
    before = _read(f)
    after = {**before, "name": "Baker"}
    assert persist_delta(f, before, after, "people", entity="people") is False
    assert _read(f)["name"] == "Able"


# ---- list merge (R6) ----
def _m(i, **kw):
    """A mention: it has no id (D38); it is told apart by its sub-event and its quote."""
    return {"EventID": "E", "Sub_eventID": f"SE-{i}", "original_text": i, **kw}


def copy_of(x):
    import copy

    return copy.deepcopy(x)


def _merge(fresh, before, after, key="l"):
    f = {key: fresh}
    n = apply_delta(f, {key: before}, {key: after})
    return f[key], n


def _mmerge(fresh, before, after):
    """The merge of an ``event_mentions`` list (merged by mention identity)."""
    return _merge(fresh, before, after, "event_mentions")


def test_no_concurrent_change_keeps_exact_order_scalar_and_dict():
    base = [1, 2, 3]
    assert _merge(copy_of(base), base, [3, 1, 2]) == ([3, 1, 2], 0)
    d = [_m("a"), _m("b"), _m("c")]
    after = [_m("a"), _m("b", x=1), _m("c")]
    assert _mmerge(copy_of(d), d, after) == (after, 0)
    assert _mmerge(copy_of(d), d, [_m("c"), _m("a")]) == ([_m("c"), _m("a")], 0)


def test_concurrent_insert_and_edit_of_one_of_three_shared_url_items():
    a, b, c = ({"url": "u", "n": i} for i in (1, 2, 3))
    before = [a, b, c]
    after = [a, {**b, "caption": "x"}, c]
    fresh = [{"url": "u", "n": 0}, a, b, c]  # a writer inserted at the front
    out, n = _merge(fresh, before, after)
    assert n == 0
    assert out == [{"url": "u", "n": 0}, a, c, {**b, "caption": "x"}]


def test_mention_field_level_concurrent_change_survives():
    base = [_m("a", x=1, y=1), _m("b")]
    after = [_m("a", x=2, y=1), _m("b")]
    fresh = [_m("a", x=1, y=9), _m("b"), _m("w")]
    out, n = _mmerge(fresh, base, after)
    assert out == [_m("a", x=2, y=9), _m("b"), _m("w")] and n == 0


def test_mention_added_removed_and_concurrent_add_kept():
    base = [_m("a"), _m("b")]
    after = [_m("a"), _m("s")]
    out, n = _mmerge([_m("a"), _m("b"), _m("c")], base, after)
    assert out == [_m("a"), _m("c"), _m("s")] and n == 0


def test_mention_step_edit_of_writer_deleted_item_not_resurrected_and_counted():
    base = [_m("a"), _m("b", x=1)]
    after = [_m("a"), _m("b", x=2)]
    out, n = _mmerge([_m("a"), _m("c")], base, after)
    assert out == [_m("a"), _m("c")] and n == 1


def test_duplicate_mention_identities_fall_back_to_content_mmerge():
    base = [_m("a", x=1), _m("a", x=2)]
    after = [_m("a", x=1)]
    assert _mmerge(copy_of(base) + [_m("z")], base, after) == (
        [_m("a", x=1), _m("z")],
        0,
    )


def test_content_conflict_both_edited_keeps_both():
    base = ["x", "y"]
    after = ["x", "y2"]
    out, n = _merge(["x", "y1", "w"], base, after)
    assert out == ["x", "y1", "w", "y2"] and n == 1


def test_removing_one_of_two_equal_items_removes_one():
    out, n = _merge([1, 2, 2, 3, 9], [1, 2, 2, 3], [1, 2, 3])
    assert out == [1, 2, 3, 9] and n == 0


def test_identical_concurrent_addition_is_not_duplicated():
    out, n = _merge(["a", "s"], ["a"], ["a", "s"])
    assert out == ["a", "s"] and n == 0


def test_apply_delta_collects_conflict_key_paths():
    fresh = {"n": {"l": ["x", "w"]}}
    keys = []
    n = apply_delta(
        fresh, {"n": {"l": ["x", "y"]}}, {"n": {"l": ["x", "z"]}}, conflicts=keys
    )
    assert n == 1 and keys == ["n.l"]


def test_persist_delta_alerts_once_on_conflicts(tmp_path):
    f = _person(tmp_path, aliases=["a", "b", "c"])
    data = _read(f)
    before = snapshot(data)
    data["aliases"] = ["a", "b2", "c2"]
    other = _read(f)
    other["aliases"] = ["a", "b1", "c1"]
    f.write_text(json.dumps(other))
    with mock.patch("src.utils.observe.observe_warn_counted") as warn:
        assert persist_delta(f, before, data, "test") is True
    assert warn.call_count == 1
    assert warn.call_args.args[:2] == ("test", "delta_conflict")
    assert warn.call_args.kwargs["conflicts"] == 2
    assert warn.call_args.kwargs["keys"] == ["aliases"]
    assert sorted(_read(f)["aliases"]) == ["a", "b1", "b2", "c1", "c2"]


def test_persist_delta_no_conflict_no_alert(tmp_path):
    f = _person(tmp_path)
    data = _read(f)
    before = snapshot(data)
    data["name"] = "Baker"
    with mock.patch("src.utils.observe.observe_warn_counted") as warn:
        assert persist_delta(f, before, data, "people", entity="people") is True
    warn.assert_not_called()


def test_large_list_is_fast():
    import time

    base = [_m(str(i)) for i in range(50000)]
    after = base + [_m("new")]
    fresh = copy_of(base) + [_m("theirs")]
    t = time.time()
    out, n = _mmerge(fresh, base, after)
    assert len(out) == 50002 and n == 0
    plain = [{"v": i} for i in range(50000)]
    out2, _ = _merge(copy_of(plain) + [{"v": -1}], plain, plain + [{"v": -2}])
    assert len(out2) == 50002
    assert time.time() - t < 8.0


def test_mixed_key_type_dict_does_not_raise():
    odd = {1: "a", "b": 2}
    out, n = _merge([odd, "w"], [odd], [odd, {"k": 1}])
    assert out == [odd, "w", {"k": 1}] and n == 0
    out, n = _merge([odd, "w"], [odd], [])
    assert out == ["w"] and n == 0


def test_new_key_dict_merges_with_fresh_dict():
    fresh = {"d": {"theirs": 1}}
    apply_delta(fresh, {}, {"d": {"mine": 2}})
    assert fresh == {"d": {"theirs": 1, "mine": 2}}


def test_pure_removal_of_an_item_already_gone_is_not_a_conflict():
    before = {"tags": ["a", "b"]}
    after = {"tags": ["a"]}
    fresh = {"tags": ["a"]}  # a concurrent writer removed "b" too
    found: list = []
    assert apply_delta(fresh, before, after, conflicts=found) == 0
    assert fresh == {"tags": ["a"]} and found == []

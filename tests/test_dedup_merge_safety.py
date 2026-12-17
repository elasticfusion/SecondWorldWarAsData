"""Dedup merges never stop on one bad record and merge exact matches only (owner 2026-11-25, D2-7/D3).

Before: a record of the wrong shape (event_mentions a string) made the dedup auto-merge raise with no
handler, so the dedup step stopped part-way; the auto-merge merged any group whose names matched
after transliteration (a surname alone included) or on the canonical unit key; a merged-away
person's names were not kept as aliases (2026-11-16 Montgomery); a mention list of the wrong shape
was dropped silently; the Review UI's generic merge removed the group from the report even when it
could not read the primary.
"""

import json
import logging
import os
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as E
from src.dedup import merge as M

ULID = "01M0000000000000000000000{}"


def _person(i, name, **extra):
    return {"PersonID": ULID.format(i), "name": name, "event_mentions": [], **extra}


@pytest.fixture
def people(tmp_path, monkeypatch):
    d = tmp_path / "output" / "people"
    d.mkdir(parents=True)
    from src.dedup.ref_rebase import ENTITY_SCAN_DIRS

    for sub in ENTITY_SCAN_DIRS:  # the ECS task downloads every scanned directory
        (d.parent / sub).mkdir(exist_ok=True)
    monkeypatch.setattr(M, "store_merge_pointer", lambda *a: True)
    monkeypatch.setattr(M, "_backup_before_delete", lambda f: True)
    monkeypatch.setattr(
        M,
        "_write_entity_guarded",
        lambda f, data: f.write_text(json.dumps(data)) or True,
    )
    return d


def _group(d, *records):
    members = []
    for n, rec in enumerate(records, 1):
        fn = f"p{n}.json"
        (d / fn).write_text(rec if isinstance(rec, str) else json.dumps(rec))
        members.append({"filename": fn, "name": "x"})
    (d / "duplicate_report.json").write_text(
        json.dumps({"duplicate_groups": 1, "duplicates": [{"people": members}]})
    )


def _report(d):
    return json.loads((d / "duplicate_report.json").read_text())


def test_a_full_name_transliteration_merges_and_keeps_the_variant(people):
    _group(people, _person(1, "Karl Dönitz"), _person(2, "Karl Doenitz"))
    assert E._auto_merge_entity_type(people, "PersonID") == 1
    survivor = json.loads((people / "p1.json").read_text())
    assert "Karl Doenitz" in survivor["aliases"]
    assert _report(people)["duplicates"] == []


def test_a_surname_only_match_stays_for_review(people):
    _group(people, _person(1, "Dönitz"), _person(2, "Doenitz"))
    assert E._auto_merge_entity_type(people, "PersonID") == 0
    assert len(_report(people)["duplicates"]) == 1
    assert (people / "p2.json").exists()


@pytest.mark.parametrize(
    "bad",
    [
        _person(2, "Karl Doenitz", event_mentions="x", _schema_version="2.27"),
        '{"PersonID": "01M0',
    ],
)
def test_a_bad_record_keeps_its_group_and_never_stops_the_step(people, caplog, bad):
    _group(people, _person(1, "Karl Dönitz"), bad)
    with caplog.at_level(logging.WARNING):
        assert E._auto_merge_entity_type(people, "PersonID") == 0
    assert len(_report(people)["duplicates"]) == 1
    assert (people / "p2.json").exists()
    assert "schema.not_usable" in caplog.text or "dedup.merge_load_error" in caplog.text


def test_an_error_merging_one_group_does_not_stop_the_others(
    people, monkeypatch, caplog
):
    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(M, "merge_generic", boom)
    _group(people, _person(1, "Karl Dönitz"), _person(2, "Karl Dönitz"))
    with caplog.at_level(logging.WARNING):
        assert E._auto_merge_entity_type(people, "PersonID") == 0
    assert "dedup.auto_merge_group_failed" in caplog.text
    assert len(_report(people)["duplicates"]) == 1


def test_the_people_merge_keeps_the_merged_away_names(people):
    """The 2026-11-16 Montgomery merge lost "Bernard Montgomery" and "Montgomery"."""
    (people / "a.json").write_text(json.dumps(_person(1, "Bernard L Montgomery")))
    (people / "b.json").write_text(
        json.dumps(_person(2, "Bernard Montgomery", aliases=["Monty"]))
    )
    (people / "index.json").write_text("{}")
    M.do_merge(
        people,
        [
            {"filename": "a.json", "name": "Bernard L Montgomery"},
            {"filename": "b.json", "name": "Bernard Montgomery"},
        ],
        0,
    )
    survivor = json.loads((people / "a.json").read_text())
    assert survivor["aliases"] == ["Bernard Montgomery", "Monty"]


def test_a_mention_list_of_the_wrong_shape_is_said(caplog):
    from src.utils import observe
    from src.utils.entity_records import merge_mentions

    observe.reset_counted_warnings()
    with caplog.at_level(logging.WARNING):
        assert merge_mentions([], "not a list") == 0
    assert "entity_records.mention_skipped" in caplog.text


def test_the_review_ui_refuses_a_merge_with_an_unusable_record():
    import lambda_handlers.dedup_ui_handler as ui

    prefix = ui.ENTITY_PREFIXES["places"]
    store = {
        f"{prefix}/a.json": {"PlaceID": ULID.format(1), "name": "Caen"},
        f"{prefix}/b.json": {
            "PlaceID": ULID.format(2),
            "name": "Caen",
            "event_mentions": "x",
            "_schema_version": "2.30",
        },
    }
    st = mock.Mock()
    st.read_json.side_effect = lambda k: json.loads(json.dumps(store[k]))
    st.exists.side_effect = lambda k: k in store
    out = ui._merge_files(
        "places", [{"filename": "a.json"}, {"filename": "b.json"}], 0, st
    )
    assert out["statusCode"] == 422 and "b.json" in out["body"]
    st.write_json.assert_not_called()
    st.delete.assert_not_called()


# --- review fixes (2026-11-25): pairwise rule, names that identify one record, partial merges ---


def test_a_one_word_person_name_never_merges_by_itself():
    from src.dedup.exact_match import auto_merge_rule, link

    assert link(_person(1, "Smith"), _person(2, "smith"), "people") is None
    # "Smith" as an alias of John Smith does not make a bare "Smith" the same man
    a = _person(1, "John Smith", aliases=["Smith"])
    assert link(a, _person(2, "Smith"), "people") is None
    assert auto_merge_rule([a, _person(2, "Smith")], "people")[0] is None


def test_a_name_of_only_markdown_never_merges():
    from src.dedup.exact_match import exact_key, link

    assert exact_key("***") == ""
    assert link({"name": "***"}, {"name": "**"}, "places") is None
    assert link({"name": "Caen"}, {"name": "x", "aliases": ["***"]}, "places") is None


def test_two_records_linked_only_through_a_third_stay_for_review():
    from src.dedup.exact_match import ALIAS, auto_merge_rule

    a = _person(1, "Bernard Montgomery", aliases=["Monty Montgomery", "B L Montgomery"])
    b = _person(2, "Monty Montgomery")
    c = _person(3, "B L Montgomery")
    assert auto_merge_rule([a, b], "people") == (ALIAS, "")
    rule, why = auto_merge_rule([a, b, c], "people")
    assert rule is None and "not an exact" in why


def test_a_partial_merge_keeps_only_the_members_still_on_disk(people, monkeypatch):
    def partial(entity_dir, members, primary, id_field, batch=None):
        (entity_dir / "p2.json").unlink()  # p2 merged, p3 not
        return None

    monkeypatch.setattr(M, "merge_generic", partial)
    _group(
        people,
        _person(1, "Karl Dönitz"),
        _person(2, "Karl Dönitz"),
        _person(3, "Karl Dönitz"),
    )
    assert E._auto_merge_entity_type(people, "PersonID") == 1
    [kept] = _report(people)["duplicates"]
    assert [m["filename"] for m in kept["people"]] == ["p1.json", "p3.json"]


def test_a_member_with_no_file_name_keeps_its_group(people, caplog):
    _group(people, _person(1, "Karl Dönitz"), _person(2, "Karl Dönitz"))
    rep = _report(people)
    rep["duplicates"][0]["people"][1]["filename"] = ""
    (people / "duplicate_report.json").write_text(json.dumps(rep))
    with caplog.at_level(logging.WARNING):
        assert E._auto_merge_entity_type(people, "PersonID") == 0
    assert "dedup.auto_merge_member_unnamed" in caplog.text
    assert (people / "p2.json").exists()


def _ui_store(records):
    import lambda_handlers.dedup_ui_handler as ui

    prefix = ui.ENTITY_PREFIXES["places"]
    store = {f"{prefix}/{k}": v for k, v in records.items()}
    st = mock.Mock()

    def read(k):
        if k not in store:
            raise KeyError(k)
        return json.loads(json.dumps(store[k]))

    st.read_json.side_effect = read
    st.exists.side_effect = lambda k: k in store
    st.delete.side_effect = lambda k: store.pop(k, None)
    return ui, st, store


def _place(i, name="Caen"):
    return {"PlaceID": ULID.format(i), "name": name, "event_mentions": []}


def test_the_review_ui_refuses_an_unreadable_primary(caplog):
    ui, st, _ = _ui_store({"b.json": _place(2)})
    st.exists.side_effect = lambda k: True  # stored, but every read of a.json fails
    with caplog.at_level(logging.WARNING):
        out = ui._merge_files(
            "places", [{"filename": "a.json"}, {"filename": "b.json"}], 0, st
        )
    assert out["statusCode"] == 422 and "a.json" in out["body"]
    assert "dedup_ui.merge_unreadable" in caplog.text
    assert ui._keeps_group(out)
    st.write_json.assert_not_called()


def test_the_review_ui_skips_a_secondary_already_merged_away():
    ui, st, _ = _ui_store({"a.json": _place(1)})
    out = ui._merge_files(
        "places", [{"filename": "a.json"}, {"filename": "gone.json"}], 0, st
    )
    assert out["statusCode"] == 200 and "skipped" in out["body"]
    st.write_json.assert_not_called()


def test_the_review_ui_reports_a_partial_merge_and_keeps_the_group(monkeypatch):
    bad = {**_place(3), "event_mentions": "x", "_schema_version": "2.30"}
    ui, st, store = _ui_store({"a.json": _place(1), "b.json": _place(2), "c.json": bad})
    st.write_json.side_effect = lambda k, d: store.__setitem__(k, d)
    monkeypatch.setattr(ui, "_append_to_manifest", lambda keys: None)
    monkeypatch.setattr(ui, "_rebase_event_refs", lambda *a: ui.RebaseOutcome())
    monkeypatch.setattr(M, "store_merge_pointer", lambda *a: True)
    out = ui._merge_files(
        "places",
        [{"filename": "a.json"}, {"filename": "b.json"}, {"filename": "c.json"}],
        0,
        st,
    )
    assert out["statusCode"] == 202 and '"partial"' in out["body"]
    assert ui._keeps_group(out)
    prefix = ui.ENTITY_PREFIXES["places"]
    assert f"{prefix}/b.json" not in store and f"{prefix}/c.json" in store


# --- round 2 review fixes: gone members, errors after a partial merge, retire failures ---


def test_a_member_already_merged_away_is_dropped_and_the_rest_merge(people):
    _group(
        people,
        _person(1, "Karl Dönitz"),
        _person(2, "Karl Dönitz"),
        _person(3, "Karl Dönitz"),
    )
    (people / "p2.json").unlink()
    assert E._auto_merge_entity_type(people, "PersonID") == 1
    assert _report(people)["duplicates"] == []
    assert not (people / "p3.json").exists()


def test_an_error_after_a_partial_merge_keeps_only_the_members_on_disk(
    people, monkeypatch, caplog
):
    def half_then_boom(entity_dir, members, primary, id_field, batch=None):
        (entity_dir / "p2.json").unlink()
        raise RuntimeError("x")

    monkeypatch.setattr(M, "merge_generic", half_then_boom)
    _group(
        people,
        _person(1, "Karl Dönitz"),
        _person(2, "Karl Dönitz"),
        _person(3, "Karl Dönitz"),
    )
    with caplog.at_level(logging.WARNING):
        E._auto_merge_entity_type(people, "PersonID")
    assert "dedup.auto_merge_group_failed" in caplog.text
    [kept] = _report(people)["duplicates"]
    assert [m["filename"] for m in kept["people"]] == ["p1.json", "p3.json"]


def test_a_member_whose_file_name_is_a_path_keeps_its_group(people, caplog):
    _group(people, _person(1, "Karl Dönitz"), _person(2, "Karl Dönitz"))
    rep = _report(people)
    rep["duplicates"][0]["people"][1]["filename"] = "../p2.json"
    (people / "duplicate_report.json").write_text(json.dumps(rep))
    with caplog.at_level(logging.WARNING):
        assert E._auto_merge_entity_type(people, "PersonID") == 0
    assert "dedup.auto_merge_member_unnamed" in caplog.text
    assert len(_report(people)["duplicates"]) == 1


def test_a_group_too_big_is_left_for_review_before_any_record_is_read(
    people, monkeypatch
):
    from src.dedup.exact_match import MAX_AUTO_GROUP

    _group(people, *[_person(i, "Karl Dönitz") for i in range(MAX_AUTO_GROUP + 1)])
    monkeypatch.setattr(
        M, "load_for_merge", mock.Mock(side_effect=AssertionError("read"))
    )
    assert E._auto_merge_entity_type(people, "PersonID") == 0
    assert len(_report(people)["duplicates"]) == 1


def test_a_secondary_whose_pointer_cannot_be_stored_is_not_merged(monkeypatch):
    ui, st, store = _ui_store({"a.json": _place(1), "b.json": _place(2)})
    monkeypatch.setattr(ui, "_append_to_manifest", lambda keys: None)
    monkeypatch.setattr(ui, "_rebase_event_refs", lambda *a: ui.RebaseOutcome())
    monkeypatch.setattr("src.utils.id_aliases.record", lambda *a, **k: False)
    out = ui._merge_files(
        "places", [{"filename": "a.json"}, {"filename": "b.json"}], 0, st
    )
    # the pointers are stored after the S3 commit (C2): one that cannot be stored keeps the
    # secondary (nothing is deleted), and the merge is reported partial so a retry finishes it
    assert out["statusCode"] == 202
    assert f"{ui.ENTITY_PREFIXES['places']}/b.json" in store
    st.delete.assert_not_called()


def test_a_people_merge_with_an_unusable_secondary_changes_nothing(monkeypatch):
    import lambda_handlers.dedup_ui_handler as ui

    store = {
        "output/people/a.json": _person(1, "Karl Dönitz"),
        "output/people/b.json": _person(
            2, "Karl Dönitz", event_mentions="x", _schema_version="2.27"
        ),
    }
    st = mock.Mock()
    st.read_json.side_effect = lambda k: json.loads(json.dumps(store[k]))
    out = ui._merge_files(
        "people", [{"filename": "a.json"}, {"filename": "b.json"}], 0, st
    )
    assert out["statusCode"] == 422
    st.write_json.assert_not_called()
    st.delete.assert_not_called()


@pytest.mark.parametrize(
    "result, status",
    [
        ({"statusCode": 422, "body": "{}"}, 422),
        ({"statusCode": 202, "body": '{"result": "partial"}'}, 202),
    ],
)
def test_the_review_ui_keeps_the_group_when_the_merge_is_refused_or_partial(
    monkeypatch, result, status
):
    import lambda_handlers.dedup_ui_handler as ui

    group = {"people": [{"filename": "a.json"}, {"filename": "b.json"}]}
    st = mock.Mock()
    st.read_json.return_value = {"duplicates": [group]}
    removed = mock.Mock()
    monkeypatch.setattr(ui, "_remove_group_from_report", removed)
    monkeypatch.setattr(ui, "_merge_with_snapshot", lambda *a: ("1", result))
    out = ui._do_merge("places", 0, "a.json", set(), st, {})
    assert out["statusCode"] == status
    removed.assert_not_called()


# --- round 3 security fix: the people UI merge never deletes a record it did not merge ---


def _people_store(records):
    import lambda_handlers.dedup_ui_handler as ui

    store = {f"output/people/{k}": v for k, v in records.items()}
    st = mock.Mock()

    def read(k):
        if k not in store:
            raise KeyError(k)
        if store[k] == "BROKEN":
            raise OSError("transient")
        return json.loads(json.dumps(store[k]))

    st.read_json.side_effect = read
    st.exists.side_effect = lambda k: k in store
    st.write_json.side_effect = lambda k, d: store.__setitem__(k, d)
    st.delete.side_effect = lambda k: store.pop(k, None)
    return ui, st, store


@pytest.mark.parametrize("bad", ["unreadable", "path"])
def test_a_people_merge_with_a_member_it_cannot_download_changes_nothing(bad):
    recs = {"a.json": _person(1, "Karl Dönitz"), "b.json": _person(2, "Karl Dönitz")}
    members = [{"filename": "a.json"}, {"filename": "b.json"}]
    if bad == "unreadable":
        recs["c.json"] = "BROKEN"
        members.append({"filename": "c.json"})
    else:
        members.append({"filename": "../c.json"})
    ui, st, store = _people_store(recs)
    before = dict(store)
    out = ui._merge_files("people", members, 0, st)
    assert out["statusCode"] == 422
    st.delete.assert_not_called()
    assert store == before


def test_the_people_merge_keeps_the_chosen_primary_when_an_earlier_one_is_gone(
    people, monkeypatch
):
    ui, st, store = _people_store(
        {"b.json": _person(2, "Karl Dönitz"), "c.json": _person(3, "Karl Doenitz")}
    )
    monkeypatch.setattr(ui, "_append_to_manifest", lambda keys: None)
    monkeypatch.setattr(ui, "_rebase_event_refs", lambda *a: ui.RebaseOutcome())
    out = ui._merge_files(
        "people",
        [{"filename": "a.json"}, {"filename": "b.json"}, {"filename": "c.json"}],
        1,
        st,
    )
    assert out is None
    assert "output/people/b.json" in store and "output/people/c.json" not in store
    assert store["output/people/b.json"]["PersonID"] == ULID.format(2)


def test_a_people_merge_whose_primary_is_gone_is_refused():
    ui, st, store = _people_store(
        {"b.json": _person(2, "Karl Dönitz"), "c.json": _person(3, "Karl Dönitz")}
    )
    out = ui._merge_files(
        "people",
        [{"filename": "a.json"}, {"filename": "b.json"}, {"filename": "c.json"}],
        0,
        st,
    )
    assert out["statusCode"] == 422 and "primary" in out["body"]
    st.delete.assert_not_called()


def test_an_exact_duplicate_merge_does_not_alias_the_survivor_to_itself(monkeypatch):
    ui, st, store = _ui_store({"a.json": _place(1), "b.json": _place(2)})
    st.write_json.side_effect = lambda k, d: store.__setitem__(k, d)
    monkeypatch.setattr(ui, "_append_to_manifest", lambda keys: None)
    monkeypatch.setattr(ui, "_rebase_event_refs", lambda *a: ui.RebaseOutcome())
    monkeypatch.setattr(M, "store_merge_pointer", lambda *a: True)
    assert (
        ui._merge_files(
            "places", [{"filename": "a.json"}, {"filename": "b.json"}], 0, st
        )
        is None
    )
    assert store[f"{ui.ENTITY_PREFIXES['places']}/a.json"]["aliases"] == []

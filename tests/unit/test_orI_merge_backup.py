"""One backup-failure rule for both merges: no backup -> nothing is done (no write, no repoint,
no delete), the merge reports not-merged; ids missing -> an actionable alert, not an info line.
"""

import json
from unittest.mock import patch

import pytest

from src.dedup import merge as m

A = "01HX7YZABCDEFGHJKMNPQRSTVA"
B = "01HX7YZABCDEFGHJKMNPQRSTVB"
EV = "01HX7YZABCDEFGHJKMNPQRSTVC"


def _write(p, d):
    p.write_text(json.dumps(d), encoding="utf-8")


def _setup(tmp_path, entity, pk, name_key):
    root = tmp_path / "output"
    d = root / entity
    d.mkdir(parents=True)
    _write(
        d / "a.json", {pk: A, name_key: "Alpha", "event_mentions": [], "aliases": []}
    )
    _write(d / "b.json", {pk: B, name_key: "Beta", "event_mentions": [], "aliases": []})
    ev = root / "events"
    ev.mkdir()
    _write(ev / "x-event.json", {"EventID": EV, "sub_events": []})
    return root, d


MEMBERS = [
    {"filename": "a.json", "name": "Alpha"},
    {"filename": "b.json", "name": "Beta"},
]


@pytest.fixture
def alerts():
    with (
        patch.object(m, "observe_error") as err,
        patch.object(m, "observe_warn_counted") as warn,
    ):
        yield err, warn


def test_generic_backup_failure_does_nothing(tmp_path, alerts):
    _, d = _setup(tmp_path, "places", "PlaceID", "current_name")
    before_a = (d / "a.json").read_bytes()
    with (
        patch.object(m, "_backup_before_delete", return_value=False),
        patch.object(m, "update_event_refs") as repoint,
    ):
        assert m.merge_generic(d, MEMBERS, 0, id_field="PlaceID") is None
    repoint.assert_not_called()
    assert (d / "b.json").exists()
    assert (d / "a.json").read_bytes() == before_a  # the winner was not written either


def test_people_backup_failure_does_nothing(tmp_path, alerts):
    _, d = _setup(tmp_path, "people", "PersonID", "name")
    before_a = (d / "a.json").read_bytes()
    with (
        patch.object(m, "_backup_before_delete", return_value=False),
        patch.object(m, "update_event_refs") as repoint,
    ):
        assert m.do_merge(d, MEMBERS, 0) is None
    repoint.assert_not_called()
    assert (d / "b.json").exists()
    assert (d / "a.json").read_bytes() == before_a


def test_backup_failure_note_names_the_fix(tmp_path):
    f = tmp_path / "output" / "places" / "b.json"
    f.parent.mkdir(parents=True)
    with (
        patch.object(m, "observe_error") as err,
        patch.object(m.shutil, "copy2", side_effect=OSError("disk full")),
    ):
        assert m._backup_before_delete(f) is False
    kw = err.call_args.kwargs
    assert "NOT done" in kw["note"] and "disk space" in kw["note"]


def test_generic_success_still_backs_up_then_deletes(tmp_path):
    root, d = _setup(tmp_path, "places", "PlaceID", "current_name")
    assert m.merge_generic(d, MEMBERS, 0, id_field="PlaceID") == "Alpha"
    assert not (d / "b.json").exists()
    assert (root.parent / "dedup" / "backups" / "places" / "b.json").exists()
    assert (root.parent / "dedup" / "backups" / "places" / "b.json.merge.json").exists()


def test_refs_resolvable_survivor_without_id_is_an_error(alerts):
    err, warn = alerts
    assert m._refs_resolvable("places", A, "", "PlaceID") is False
    assert err.call_args.args[:2] == ("dedup", "rebase.noid")
    assert err.call_args.kwargs["note"]
    warn.assert_not_called()


def test_refs_resolvable_loser_without_id_is_counted_warning(alerts):
    err, warn = alerts
    assert m._refs_resolvable("places", "", B, "PlaceID") is False
    assert warn.call_args.args[:2] == ("dedup", "rebase.noid")
    assert warn.call_args.kwargs["key"] == ("places", "PlaceID")
    assert warn.call_args.kwargs["note"]
    err.assert_not_called()


def test_refs_resolvable_both_ids_is_silent(alerts):
    err, warn = alerts
    assert m._refs_resolvable("places", A, B, "PlaceID") is True
    err.assert_not_called()
    warn.assert_not_called()


def test_generic_rebase_without_ids_uses_the_shared_alert(tmp_path, alerts):
    err, warn = alerts
    d = tmp_path / "places"
    d.mkdir()
    batch = m.MergeBatch(tmp_path)
    for old, new in (("", B), (A, "")):
        batch.queue(
            m._Retire(d / "x.json", "places", "w.json", old, new, "PlaceID", {}, True)
        )
    with patch.object(m, "rebase_corpus") as repoint:
        batch.retire_all()
    repoint.assert_not_called()
    assert warn.call_count == 1 and err.call_count == 1


def _undo_files(root, entity):
    bdir = root.parent / "dedup" / "backups" / entity
    if not bdir.exists():
        return []
    return sorted(
        p.name
        for p in bdir.iterdir()
        if ".merge.json" in p.name or ".pre-merge." in p.name
    )


@pytest.mark.parametrize(
    "entity,pk,name_key,call",
    [
        (
            "places",
            "PlaceID",
            "current_name",
            lambda d: m.merge_generic(d, MEMBERS, 0, id_field="PlaceID"),
        ),
        ("people", "PersonID", "name", lambda d: m.do_merge(d, MEMBERS, 0)),
    ],
)
def test_blocked_write_leaves_no_undo_record(
    tmp_path, alerts, entity, pk, name_key, call
):
    root, d = _setup(tmp_path, entity, pk, name_key)
    a, b = (d / "a.json").read_bytes(), (d / "b.json").read_bytes()
    with patch.object(m, "_write_entity_guarded", return_value=False):
        assert call(d) is None
    assert _undo_files(root, entity) == []
    assert (d / "a.json").read_bytes() == a
    assert (d / "b.json").read_bytes() == b


@pytest.mark.parametrize(
    "entity,pk,name_key,call",
    [
        (
            "places",
            "PlaceID",
            "current_name",
            lambda d: m.merge_generic(d, MEMBERS, 0, id_field="PlaceID"),
        ),
        ("people", "PersonID", "name", lambda d: m.do_merge(d, MEMBERS, 0)),
    ],
)
def test_pointer_failure_leaves_no_undo_record(
    tmp_path, alerts, entity, pk, name_key, call
):
    root, d = _setup(tmp_path, entity, pk, name_key)
    with patch.object(m, "store_merge_pointer", return_value=False):
        call(d)
    assert _undo_files(root, entity) == []
    assert (d / "b.json").exists()


def test_generic_index_failure_leaves_no_undo_record(tmp_path, alerts):
    root, d = _setup(tmp_path, "places", "PlaceID", "current_name")
    with patch.object(m, "_index_secondary_name", return_value=False):
        assert m.merge_generic(d, MEMBERS, 0, id_field="PlaceID") is None
    assert _undo_files(root, "places") == []
    assert (d / "b.json").exists()


def test_success_keeps_undo_record_and_pre_merge(tmp_path, alerts):
    root, d = _setup(tmp_path, "places", "PlaceID", "current_name")
    assert m.merge_generic(d, MEMBERS, 0, id_field="PlaceID") == "Alpha"
    assert _undo_files(root, "places") == [
        "a.json.pre-merge.b.json",
        "b.json.merge.json",
    ]


def test_discard_failure_alerts_with_file_name(tmp_path, alerts):
    _, warn = alerts
    root, d = _setup(tmp_path, "places", "PlaceID", "current_name")
    with patch("pathlib.Path.unlink", side_effect=PermissionError("x")):
        m._discard_merge_record(d / "b.json", d / "a.json")
    assert warn.called
    assert "delete it by hand" in warn.call_args.kwargs["note"]

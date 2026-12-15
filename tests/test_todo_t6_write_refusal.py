"""TODO B 1886 - a schema-refused write_json_with_lock (returns False) must be alerted centrally
and every call site must USE the result (not index/register/count a record that was not written).

Coverage: (1) the writer itself (False, nothing persisted, observe_error write_json.update_refused);
(2) a static AST walk over EVERY src call site (no discarded result; an assigned result is read
afterwards) - this is the "all call sites" check, one parametrized case per site; (3) a behavioural
representative consumer (_create_new_map: not registered, orphan image deleted).
"""

import ast
from pathlib import Path

import pytest

from src.utils import file_lock
from src.utils.file_lock import WriteRefused, write_json_or_raise, write_json_with_lock

SRC = Path(__file__).resolve().parent.parent / "src"


def _sites():
    out = []
    for p in sorted(SRC.rglob("*.py")):
        tree = ast.parse(p.read_text())
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            name = getattr(n.func, "id", getattr(n.func, "attr", None))
            if name != "write_json_with_lock":
                continue
            fn = n
            while fn in parents and not isinstance(
                fn, (ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                fn = parents[fn]
            out.append((p.relative_to(SRC.parent).as_posix(), n.lineno, n, parents, fn))
    return out


SITES = _sites()


def test_site_inventory_is_not_empty():
    # the TODO names dozens of sites; a scan that finds none would make the parametrized test vacuous
    assert len(SITES) >= 30


@pytest.mark.parametrize(
    "path,line,call,parents,fn", SITES, ids=[f"{s[0]}:{s[1]}" for s in SITES]
)
def test_every_call_site_uses_the_result(path, line, call, parents, fn):
    parent = parents[call]
    assert not isinstance(parent, ast.Expr), (
        f"{path}:{line} discards write_json_with_lock's result: a refused record would be "
        "indexed/counted as written"
    )
    if isinstance(parent, (ast.Assign, ast.AnnAssign)):
        target = parent.targets[0] if isinstance(parent, ast.Assign) else parent.target
        name = getattr(target, "id", None)
        assert name, f"{path}:{line} assigns the result to a non-name target"
        loads = [
            x
            for x in ast.walk(fn)
            if isinstance(x, ast.Name)
            and isinstance(x.ctx, ast.Load)
            and x.id == name
            and x.lineno > parent.lineno
        ]
        assert loads, f"{path}:{line} stores the result in {name!r} but never reads it"


def _invalid_people(tmp_path):
    p = tmp_path / "output" / "people" / "bad.json"
    p.parent.mkdir(parents=True)
    return p


def test_refused_write_returns_false_persists_nothing_and_alerts(tmp_path, monkeypatch):
    import src.utils.observe as observe_mod

    errors = []
    monkeypatch.setattr(
        observe_mod,
        "observe_error",
        lambda scope, event, **kw: errors.append((scope, event, kw)),
    )
    monkeypatch.setattr(file_lock, "_refusal_alerted", set())
    p = _invalid_people(tmp_path)
    assert write_json_with_lock(p, {"rank": "General"}, entity="people") is False
    assert not p.exists() or "rank" not in p.read_text()
    assert [(s, e) for s, e, _ in errors] == [("write_json", "update_refused")]
    kw = errors[0][2]
    assert kw["entity"] == "people" and kw["file"] == "bad.json"
    assert kw["reason"] and kw["note"]


def test_write_json_or_raise_raises_on_refusal(tmp_path):
    with pytest.raises(WriteRefused):
        write_json_or_raise(_invalid_people(tmp_path), {"rank": "General"}, "people")


def test_create_new_map_refused_is_not_registered_and_orphan_image_removed(
    tmp_path, monkeypatch
):
    from src.extraction import map_common

    monkeypatch.setattr(file_lock, "_refusal_alerted", set())
    maps_dir = tmp_path / "output" / "maps"
    maps_dir.mkdir(parents=True)
    img = tmp_path / "downloaded.png"
    img.write_bytes(b"x")
    url_index: dict = {}
    # the guard refuses the record (the writer's own refusal is tested above)
    monkeypatch.setattr(file_lock, "write_json_with_lock", lambda *a, **k: False)
    out = map_common._create_new_map(
        "http://example.test/m",
        maps_dir,
        url_index,
        [],
        lambda map_id: {"local_image_path": str(img), "bogus_only": True},
    )
    assert out is None
    assert url_index == {}  # not registered
    assert not img.exists()  # orphan download deleted
    assert not list(maps_dir.glob("*.json"))

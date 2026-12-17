"""DRY P2.9 guard: the live merge_equipment script no longer defines its own update_index clone; it
routes to the canonical src.dedup.merge.update_index (prevents index-write drift between the script
and production dedup)."""

import ast
from pathlib import Path


def test_merge_equipment_has_no_local_update_index():
    src = Path("scripts/merge_equipment.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    top_defs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert "update_index" not in top_defs  # the script-local clone is gone


def test_merge_equipment_imports_canonical_index_updated():
    # Formatting-independent: assert via AST that update_index is imported from src.dedup.merge
    # (black may wrap the import across lines, so a source substring check would be brittle).
    src = Path("scripts/merge_equipment.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = any(
        isinstance(n, ast.ImportFrom)
        and n.module == "src.dedup.merge"
        and any(a.name == "index_updated" for a in n.names)
        for n in ast.walk(tree)
    )
    assert imported


def test_canonical_update_index_still_works(tmp_path):
    import json
    from src.dedup.merge import update_index

    (tmp_path / "places").mkdir()
    idx = tmp_path / "places" / "index.json"  # places key on the lower-cased name
    idx.write_text(json.dumps({"old name": "a.json"}), encoding="utf-8")
    update_index(idx, "Old Name", "b.json")
    data = json.loads(idx.read_text(encoding="utf-8"))
    assert data["old name"] == "b.json"  # lowercased+stripped key repointed


def test_index_failure_keeps_the_merged_away_file(tmp_path, monkeypatch):
    """An index that cannot be updated keeps the secondary (alerted), never deletes it."""
    import json

    import scripts.merge_equipment as me
    import src.dedup.merge as M

    d = tmp_path / "equipment"
    d.mkdir()
    for name, eid in (
        ("a.json", "01HZZZZZZZZZZZZZZZZZZZZZZA"),
        ("b.json", "01HZZZZZZZZZZZZZZZZZZZZZZB"),
    ):
        (d / name).write_text(
            json.dumps({"EquipmentID": eid, "name": name}), encoding="utf-8"
        )
    (d / "index.json").write_text("{not json", encoding="utf-8")
    alerts = []
    monkeypatch.setattr(M, "observe_error", lambda *a, **k: alerts.append((a, k)))
    monkeypatch.setattr(M, "store_merge_pointer", lambda *a, **k: True)
    monkeypatch.setattr(M, "update_event_refs", lambda *a, **k: 0)
    items = [
        {"filename": "a.json", "name": "a"},
        {"filename": "b.json", "name": "b"},
    ]
    me._do_merge(d, items, 0)
    assert (d / "b.json").exists()
    assert any(a[1] == "index_update_failed" for a, _ in alerts)

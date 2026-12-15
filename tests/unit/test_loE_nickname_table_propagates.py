"""NicknameTableError (missing/corrupt unit nickname table) must propagate from every unit-key
caller in the group resolvers/enrichers: never swallowed into 'no match'."""

from pathlib import Path

import pytest

from src.dedup import unit_key
from src.dedup.unit_key import NicknameTableError


@pytest.fixture(autouse=True)
def broken_table(monkeypatch, tmp_path):
    monkeypatch.setenv("UNIT_NICKNAMES_PATH", str(tmp_path / "missing.yaml"))
    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    unit_key.reset_nickname_state()
    yield
    unit_key.reset_nickname_state()


def test_build_group_unitkey_index_raises_even_for_empty_dir(tmp_path):
    from src.extraction.group_resolver import build_group_unitkey_index

    with pytest.raises(NicknameTableError):
        build_group_unitkey_index(tmp_path / "nope")


def test_resolve_group_id_raises():
    from src.extraction.group_resolver import resolve_group_id

    with pytest.raises(NicknameTableError):
        resolve_group_id("2nd Infantry Division", [])


def test_map_unit_match_raises(tmp_path):
    from src.extraction.map_unit_match import (
        index_entry,
        load_group_index,
        resolve_unit,
    )

    with pytest.raises(NicknameTableError):
        load_group_index(tmp_path / "nope")
    f = tmp_path / "g.json"
    f.write_text('{"GroupID": "G1", "name": "2nd Infantry Division"}')
    with pytest.raises(NicknameTableError):
        index_entry(f)
    with pytest.raises(NicknameTableError):
        resolve_unit("2nd Infantry Division", None, None, [])


def test_enrich_query_raises():
    from src.extraction.enrich_groups import _build_enrichment_query

    with pytest.raises(NicknameTableError):
        _build_enrichment_query({"name": "Screaming Eagles"})


def test_enrich_all_groups_raises_not_swallowed_by_drain(tmp_path):
    from src.extraction.enrich_groups import enrich_all_groups

    d = tmp_path / "people_groups"
    d.mkdir()
    (d / "a.json").write_text('{"GroupID": "G1", "name": "2nd Infantry Division"}')
    with pytest.raises(NicknameTableError):
        enrich_all_groups(d, object())


def test_biographies_find_group_file_raises(tmp_path):
    from src.extraction.enrich_biographies import _find_group_file

    with pytest.raises(NicknameTableError):
        _find_group_file(
            "9th Division", {"2nd Infantry Division": "a.json"}, Path(tmp_path)
        )


def test_find_duplicate_groups_cluster_raises():
    from src.dedup.find_duplicate_groups import _find_group_cluster

    g = [{"name": "2nd Infantry Division"}, {"name": "2nd Division"}]
    with pytest.raises(NicknameTableError):
        _find_group_cluster(0, g[0], g, set())


def test_readable_table_works(tmp_path, monkeypatch):
    p = tmp_path / "n.yaml"
    p.write_text("nicknames:\n  screaming eagles: 101st Airborne Division\n")
    monkeypatch.setenv("UNIT_NICKNAMES_PATH", str(p))
    unit_key.reset_nickname_state()
    from src.extraction.group_resolver import build_group_unitkey_index

    assert build_group_unitkey_index(tmp_path / "nope") == []

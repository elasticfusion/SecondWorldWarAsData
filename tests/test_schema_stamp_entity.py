"""Regression — §1.0c CRITICAL: schema-version stamping must honor the ENTITY.

Before: ecs_entrypoint._stamp_file called needs_migration/inject_metadata with NO entity, so both fell
back to entity_version(None) = the MIN version (2.24). A places record (real version 2.30) was seen as
"needs migration" and re-stamped DOWN to 2.24 -> permanently "needs_upgrade" on the write guard's
lenient path. And a single global weather-only fast-path early-returned (weather's version == the min)
so higher-versioned dirs were never stamped. Now the dir name is threaded as the entity, and the
fast-path is per-entity.
"""

import json
import os

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import ecs_entrypoint as E
from src.schemas import (
    ENTITY_SCHEMA_VERSIONS,
    entity_version,
)

CURRENT = entity_version("places")  # places' current version (not a pinned number)


def test_entity_version_distinguishes_entities():
    # sanity: these differ, so a None-fallback (min) is demonstrably wrong for places
    assert entity_version("places") != entity_version(None)
    assert (
        entity_version("weather")
        == ENTITY_SCHEMA_VERSIONS["weather"]
        != entity_version(None)
    )
    assert (
        entity_version(None) == "2.26"
    )  # the MIN (map_features) — the old buggy fallback


def _forward_ok(data, entity):
    """Stand-in for bring_forward on a minimal record (real fixtures need every required field)."""
    from src.schemas.schema_contract import BROUGHT_FORWARD, Forward

    rec = dict(data)
    rec["_schema_version"] = entity_version(entity)
    return Forward(rec, BROUGHT_FORWARD)


def _write_ok(path, data, entity=None, keep_last_updated=False):
    path.write_text(json.dumps(data))
    return True


def test_stamp_file_threads_entity_stamps_real_version(tmp_path, monkeypatch):
    # an OLD places record -> must be stamped to places' REAL version (not the minimum)
    monkeypatch.setattr("src.schemas.schema_contract.bring_forward", _forward_ok)
    monkeypatch.setattr("src.utils.file_lock.write_json_with_lock", _write_ok)
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"PlaceID": "X", "_schema_version": "2.0"}))
    assert E._stamp_file(f, "places") == 1
    assert json.loads(f.read_text())["_schema_version"] == entity_version("places")


def test_stamp_file_does_not_downgrade_or_rewrite_current_places(tmp_path, monkeypatch):
    # a places record ALREADY at its current version is not touched at all (no rewrite)
    def boom(*a, **k):
        raise AssertionError("a current record must not be rewritten")

    monkeypatch.setattr("src.utils.file_lock.write_json_with_lock", boom)
    f = tmp_path / "p.json"
    body = json.dumps({"PlaceID": "X", "_schema_version": CURRENT})
    f.write_text(body)
    assert E._stamp_file(f, "places") == 0
    assert f.read_text() == body


def test_stamp_entity_dir_stamps_only_out_of_date_records(tmp_path, monkeypatch):
    monkeypatch.setattr("src.schemas.schema_contract.bring_forward", _forward_ok)
    monkeypatch.setattr("src.utils.file_lock.write_json_with_lock", _write_ok)
    p = tmp_path / "places"
    p.mkdir()
    (p / "one.json").write_text(json.dumps({"PlaceID": "A", "_schema_version": "2.1"}))
    (p / "two.json").write_text(
        json.dumps({"PlaceID": "B", "_schema_version": CURRENT})
    )
    (p / "index.json").write_text("{}")  # skipped
    assert E._stamp_entity_dir(p, "places", {"index.json"}) == 1
    assert json.loads((p / "one.json").read_text())["_schema_version"] == CURRENT
    assert json.loads((p / "index.json").read_text()) == {}


def test_stamp_entity_dir_refuses_unknown_entity(tmp_path):
    """A typo'd/unknown dir name must NOT silently fall back to the MIN version - refuse + log."""
    p = tmp_path / "plases"  # typo
    p.mkdir()
    (p / "one.json").write_text(json.dumps({"_schema_version": "2.0"}))
    assert E._stamp_entity_dir(p, "plases", set()) == 0  # refused
    assert json.loads((p / "one.json").read_text())["_schema_version"] == "2.0"

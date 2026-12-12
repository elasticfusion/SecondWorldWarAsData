"""U1: ecs_entrypoint._stamp_schema_versions uses the registry dirs, the WORKDIR output root, stamps
only validating records through the guarded writer, and never rewrites a current record.
"""

import dataclasses
import json

import pytest

from src.schemas.schema_contract import BROUGHT_FORWARD, INVALID, Forward


@pytest.fixture
def ee(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    import ecs_entrypoint

    return ecs_entrypoint


def _spy_dirs(ee, monkeypatch):
    seen = []
    monkeypatch.setattr(
        ee, "_stamp_entity_dir", lambda p, entity, skip: seen.append((p, entity)) or 0
    )
    return seen


def test_dirs_come_from_registry_and_workdir(ee, monkeypatch, tmp_path):
    from src.schemas import entity_registry as er

    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    for d in er.PHASE23_ENTITY_DIRS:
        (tmp_path / "output" / d).mkdir(parents=True)
    seen = _spy_dirs(ee, monkeypatch)
    ee._stamp_schema_versions()
    names = {e for _, e in seen}
    assert {"map_features", "images", "maps", "bibliography"} <= names
    assert all(str(p).startswith(str(tmp_path)) for p, _ in seen)


def test_dir_without_schema_is_skipped_with_note(ee, monkeypatch, tmp_path):
    from src.schemas import entity_registry as er

    monkeypatch.setattr(
        er,
        "ENTITY_REGISTRY",
        [s for s in er.ENTITY_REGISTRY if s.name != "supplemental"],
    )
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    (tmp_path / "output" / "supplemental").mkdir(parents=True)
    seen = _spy_dirs(ee, monkeypatch)
    warned = []
    monkeypatch.setattr(
        ee, "observe_warn_counted", lambda *a, **k: warned.append((a, k))
    )
    ee._stamp_schema_versions()
    assert "supplemental" not in {e for _, e in seen}
    assert any(a[1] == "stamp_skip_no_schema" and k["note"] for a, k in warned)


def test_adding_a_registry_entry_adds_the_dir(ee, monkeypatch, tmp_path):
    from src.schemas import entity_registry as er

    spec = er.ENTITY_REGISTRY[0]
    new = dataclasses.replace(spec, name="supplemental")
    rest = [s for s in er.ENTITY_REGISTRY if s.name != "supplemental"]
    monkeypatch.setattr(er, "ENTITY_REGISTRY", [*rest, new])
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    (tmp_path / "output" / "supplemental").mkdir(parents=True)
    seen = _spy_dirs(ee, monkeypatch)
    ee._stamp_schema_versions()
    assert "supplemental" in {e for _, e in seen}


def test_invalid_record_is_not_stamped_and_is_counted(ee, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "src.schemas.schema_contract.bring_forward",
        lambda d, e: Forward(None, INVALID, "bad field"),
    )
    f = tmp_path / "p.json"
    body = json.dumps({"PlaceID": "nope", "_schema_version": "2.0"})
    f.write_text(body)
    warned = []
    from unittest import mock

    with mock.patch.object(
        ee, "observe_warn_counted", lambda *a, **k: warned.append((a, k))
    ):
        assert ee._stamp_file(f, "places") == 0
    assert f.read_text() == body
    a, k = warned[0]
    assert a[1] == "stamp_not_usable" and k["forward_status"] == INVALID and k["note"]


def test_valid_record_is_written_via_guarded_writer(ee, monkeypatch, tmp_path):
    from src.schemas import entity_version

    calls = []
    monkeypatch.setattr(
        "src.schemas.schema_contract.bring_forward",
        lambda d, e: Forward(
            {**d, "_schema_version": entity_version(e)}, BROUGHT_FORWARD
        ),
    )
    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock",
        lambda p, d, entity=None, keep_last_updated=False: calls.append((p, d, entity))
        or True,
    )
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"_schema_version": "2.0"}))
    assert ee._stamp_file(f, "places") == 1
    assert calls[0][2] == "places"
    assert calls[0][1]["_schema_version"] == entity_version("places")


def test_guard_refusal_is_not_counted_as_stamped(ee, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "src.schemas.schema_contract.bring_forward",
        lambda d, e: Forward(dict(d), BROUGHT_FORWARD),
    )
    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock",
        lambda p, d, entity=None, keep_last_updated=False: False,
    )
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"_schema_version": "2.0"}))
    assert ee._stamp_file(f, "places") == 0


def test_current_record_is_not_rewritten_and_keeps_last_updated(
    ee, monkeypatch, tmp_path
):
    from src.schemas import entity_version

    monkeypatch.setattr(
        "src.utils.file_lock.write_json_with_lock",
        lambda *a, **k: pytest.fail("rewrote a current record"),
    )
    f = tmp_path / "p.json"
    body = json.dumps(
        {"_schema_version": entity_version("places"), "_last_updated": "2020-01-01"}
    )
    f.write_text(body)
    assert ee._stamp_file(f, "places") == 0
    assert f.read_text() == body


def test_a_pure_version_stamp_keeps_last_updated(ee):
    assert ee._same_content(
        {"a": 1, "_schema_version": "2.1", "_last_updated": "x"},
        {"a": 1, "_schema_version": "2.2", "_last_updated": "y"},
    )
    assert not ee._same_content({"a": 1}, {"a": 2})


def test_write_json_with_lock_can_keep_last_updated(tmp_path):
    import json as _json

    from src.utils.file_lock import write_json_with_lock

    p = tmp_path / "notes.json"  # not an entity dir: no schema guard
    rec = {"x": 1, "_last_updated": "2020-01-01T00:00:00Z"}
    assert write_json_with_lock(p, dict(rec), keep_last_updated=True)
    assert _json.loads(p.read_text())["_last_updated"] == "2020-01-01T00:00:00Z"


def test_list_shaped_legacy_record_is_skipped_not_stamp_failed(
    ee, monkeypatch, tmp_path
):
    f = tmp_path / "legacy.json"
    f.write_text(
        json.dumps([{"EventID": "x", "Supplemental_Material": []}]), encoding="utf-8"
    )
    calls = []
    monkeypatch.setattr(
        ee, "observe_warn_counted", lambda *a, **k: calls.append((a, k))
    )
    infos = []
    monkeypatch.setattr(ee, "observe_info", lambda *a, **k: infos.append((a, k)))
    monkeypatch.setattr(ee, "_NON_DICT_SKIPS", {})
    assert ee._stamp_file(f, "supplemental") == 0
    assert ee._stamp_file(f, "supplemental") == 0
    assert calls == []  # never stamp_failed
    assert len(infos) == 1 and infos[0][0][:2] == ("schema", "stamp_skipped_non_dict")
    assert infos[0][1]["count"] == 1
    assert json.loads(f.read_text(encoding="utf-8"))[0]["EventID"] == "x"  # untouched

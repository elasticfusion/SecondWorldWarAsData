"""cleanup_indexes keeps the aliases merges create, writes atomically under the lock, survives bad
records and bad indexes, and is a dry run unless --apply (code-dedup-schemas MAJOR 3, sec-data-2 H1,
deep-ecs-2 M3)."""

import json
import os
from pathlib import Path
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

from src.dedup import cleanup_indexes as ci
from src.dedup import merge as M
from src.utils import id_aliases as ia

A = "01HX7YZABCDEFGHJKMNPQRSTVA"
B = "01HX7YZABCDEFGHJKMNPQRSTVB"


def _write(d: Path, fn: str, rec) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / fn).write_text(rec if isinstance(rec, str) else json.dumps(rec))


def _index(d: Path, index) -> dict:
    (d / "index.json").write_text(json.dumps(index))
    return index


def _read(d: Path) -> dict:
    return json.loads((d / "index.json").read_text())


def test_a_merge_alias_entry_survives_the_cleanup(tmp_path, monkeypatch):
    """The regression: cleanup removed 'merged name -> survivor file', so the duplicate came back."""
    monkeypatch.setattr(ia, "_table", lambda: None)
    monkeypatch.setattr(M, "_note_manifest_move", lambda *a: None)
    root = tmp_path / "output"
    d = root / "places"
    _write(d, "metz.json", {"PlaceID": A, "current_name": "Metz", "event_mentions": []})
    _write(
        d,
        "metz_fr.json",
        {"PlaceID": B, "current_name": "Metz-Fr", "event_mentions": []},
    )
    _index(d, {"metz": "metz.json", "metz-fr": "metz_fr.json"})
    members = [
        {"filename": "metz.json", "name": "Metz"},
        {"filename": "metz_fr.json", "name": "Metz-Fr"},
    ]
    assert M.merge_generic(d, members, 0, "PlaceID") == "Metz"
    assert _read(d) == {"metz": "metz.json", "metz-fr": "metz.json"}  # the redirect
    stats = ci.cleanup_index(d, "current_name", dry_run=False)
    assert stats["removed_stale"] == 0 and stats["removed_missing"] == 0
    assert _read(d)["metz-fr"] == "metz.json"  # still resolves to the survivor


def test_entries_of_a_missing_file_and_unlisted_names_are_removed(tmp_path):
    d = tmp_path / "people"
    _write(d, "real.json", {"name": "Real Person", "aliases": ["R. Person"]})
    _index(
        d,
        {
            "real person": "real.json",
            "r. person": "real.json",  # an alias the record lists: kept
            "ghost person": "ghost.json",  # file gone: removed
            "someone else": "real.json",  # the record does not list it: removed
        },
    )
    stats = ci.cleanup_index(d, "name", dry_run=False)
    assert (stats["removed_missing"], stats["removed_stale"]) == (1, 1)
    assert _read(d) == {"real person": "real.json", "r. person": "real.json"}


def test_names_compare_case_and_underscore_tolerant(tmp_path):
    d = tmp_path / "people"
    _write(d, "a.json", {"name": "John Smith"})
    _index(d, {"John_Smith": "a.json", "JOHN SMITH": "a.json"})
    assert ci.cleanup_index(d, "name", dry_run=False)["removed_stale"] == 0


def test_a_record_without_an_entry_gets_one_and_a_null_name_is_safe(tmp_path):
    d = tmp_path / "people"
    _write(d, "new.json", {"name": "New Person"})
    _write(d, "nameless.json", {"name": None})
    _write(d, "other.json", {"name": None, "group_name": 5})
    _index(d, {})
    stats = ci.cleanup_index(d, "name", dry_run=False)
    assert stats["added"] == 1
    assert _read(d) == {"new person": "new.json"}


def test_an_unreadable_record_keeps_its_entries_and_is_alerted(tmp_path, caplog):
    d = tmp_path / "people"
    _write(d, "bad.json", "{ not json")
    _write(d, "ok.json", {"name": "Ok"})
    _index(d, {"bad name": "bad.json", "ok": "ok.json"})
    with caplog.at_level("ERROR", logger="observe"):
        stats = ci.cleanup_index(d, "name", dry_run=False)
    assert stats["removed_stale"] == 0
    assert _read(d) == {"bad name": "bad.json", "ok": "ok.json"}  # nothing dropped
    assert "OBSERV record.corrupt" in caplog.text  # not a silent pass


def test_dry_run_writes_nothing(tmp_path):
    d = tmp_path / "people"
    _write(d, "a.json", {"name": "A"})
    original = _index(d, {"a": "a.json", "ghost": "ghost.json"})
    stats = ci.cleanup_index(d, "name", dry_run=True)
    assert stats["removed_missing"] == 1
    assert _read(d) == original


def test_the_write_is_locked_atomic_and_keeps_a_concurrent_writers_entries(tmp_path):
    d = tmp_path / "people"
    _write(d, "a.json", {"name": "A"})
    _index(d, {"a": "a.json", "ghost": "ghost.json"})
    from src.utils import file_lock

    real = file_lock.locked_json
    seen = []

    def concurrent(path):
        seen.append(path.name)
        # another writer adds an entry between our read and our locked write
        (path.parent / "index.json").write_text(
            json.dumps({"a": "a.json", "ghost": "ghost.json", "late": "a.json"})
        )
        return real(path)

    with mock.patch.object(file_lock, "locked_json", concurrent):
        ci.cleanup_index(d, "name", dry_run=False)
    assert seen == ["index.json"]
    after = _read(d)
    assert (
        "ghost" not in after and after["late"] == "a.json"
    )  # fresh read, not overwritten


def test_an_unreadable_index_skips_that_entity_only(tmp_path, caplog):
    out = tmp_path / "output"
    _write(out / "people", "a.json", {"name": "A"})
    (out / "people" / "index.json").write_text("{ not json")
    _write(out / "places", "p.json", {"current_name": "Metz"})
    _index(out / "places", {"metz": "p.json", "ghost": "ghost.json"})
    with caplog.at_level("ERROR", logger="observe"):
        results = ci.clean_entity_indexes(out, dry_run=False)
    by = {r["entity"]: r for r in results}
    assert by["people"].get("error") is True
    assert by["places"]["removed_missing"] == 1  # the others went on
    assert _read(out / "places") == {"metz": "p.json"}
    assert "OBSERV dedup.index_cleanup_skipped" in caplog.text
    assert "restore the index" in caplog.text
    assert (out / "people" / "index.json").read_text() == "{ not json"  # left as it was


def test_a_mass_removal_is_refused(tmp_path, caplog):
    d = tmp_path / "people"
    d.mkdir()
    _index(d, {f"n{i}": f"gone{i}.json" for i in range(60)})  # no record file exists
    with caplog.at_level("ERROR", logger="observe"):
        stats = ci.cleanup_index(d, "name", dry_run=False)
    assert stats["error"] is True
    assert len(_read(d)) == 60
    assert "OBSERV dedup.index_cleanup_refused" in caplog.text


def test_a_failed_write_is_alerted_and_changes_nothing(tmp_path, caplog):
    d = tmp_path / "people"
    _write(d, "a.json", {"name": "A"})
    original = _index(d, {"a": "a.json", "ghost": "ghost.json"})
    from src.utils import file_lock

    with (
        mock.patch.object(file_lock, "_validate_entity", return_value=False),
        caplog.at_level("ERROR", logger="observe"),
    ):
        stats = ci.cleanup_index(d, "name", dry_run=False)
    assert stats["error"] is True
    assert _read(d) == original
    assert "OBSERV dedup.index_cleanup_write_failed" in caplog.text


def test_the_cli_is_a_dry_run_unless_apply(tmp_path):
    out = tmp_path / "output"
    d = out / "people"
    _write(d, "a.json", {"name": "A"})
    original = _index(d, {"a": "a.json", "ghost": "ghost.json"})
    assert ci.main(["--output-root", str(out)]) == 0
    assert _read(d) == original
    assert ci.main(["--output-root", str(out), "--dry-run"]) == 0
    assert _read(d) == original
    assert ci.main(["--output-root", str(out), "--apply"]) == 0
    assert _read(d) == {"a": "a.json"}
    with pytest.raises(SystemExit):
        ci.main(["--apply", "--dry-run"])


def test_the_cli_exits_nonzero_when_an_index_could_not_be_cleaned(tmp_path):
    out = tmp_path / "output"
    _write(out / "people", "a.json", {"name": "A"})
    (out / "people" / "index.json").write_text("{ not json")
    assert ci.main(["--output-root", str(out), "--apply"]) == 1


def test_an_index_value_that_is_a_path_is_never_followed(tmp_path):
    d = tmp_path / "people"
    _write(d, "a.json", {"name": "A"})
    original = _index(d, {"a": "a.json", "evil": "../people/a.json"})
    assert ci.cleanup_index(d, "name", dry_run=False)["removed_stale"] == 0
    assert _read(d) == original


def test_the_script_wrapper_delegates_to_the_module():
    src = (
        Path(__file__).resolve().parents[1] / "scripts" / "cleanup_indexes.py"
    ).read_text()
    assert "from src.dedup.cleanup_indexes import main" in src and "--apply" in src

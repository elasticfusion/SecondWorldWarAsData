"""Regression tests for _auto_merge_entity_type report-shape handling.

The real duplicate_report.json stores the group LIST under "duplicates" and an
INT count under "duplicate_groups". A prior bug read "duplicate_groups" (the int)
and iterated it -> "'int' object is not iterable", which failed dedup detection
for EVERY document and blocked the whole pipeline at the dedup gate (never
reaching Phase 3). These tests pin the correct behavior.
"""

import json
import os
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ee


def _fake_merge(entity_dir, members, primary, id_field, batch=None):
    """A completed merge (the merger itself is not under test): the losers' files are gone."""
    for m in members[1:]:
        (entity_dir / m["filename"]).unlink()
    return "merged"


def _write_report(entity_dir: Path, report: dict) -> None:
    entity_dir.mkdir(parents=True, exist_ok=True)
    (entity_dir / "duplicate_report.json").write_text(
        json.dumps(report), encoding="utf-8"
    )


_PK = {"people": "PersonID", "places": "PlaceID", "equipment": "EquipmentID"}
_PK["people_groups"] = "GroupID"
_NAME = {"people": "name", "places": "current_name", "equipment": "canonical_name"}
_NAME["people_groups"] = "group_name"


def _members(entity_dir: Path, *names):
    """Real record files for a duplicate-report group (the merge reads them: owner D2-7)."""
    entity_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for i, name in enumerate(names, 1):
        fn = f"r{i}.json"
        rec = {
            _PK[entity_dir.name]: f"01M0000000000000000000000{i}",
            _NAME[entity_dir.name]: name,
        }
        (entity_dir / fn).write_text(json.dumps(rec), encoding="utf-8")
        out.append({"filename": fn, "name": name})
    return out


def test_auto_merge_reads_duplicates_list_not_int_count(tmp_path):
    """The real report shape: duplicate_groups is an INT, the list is 'duplicates'.
    Must not raise 'int' object is not iterable."""
    entity_dir = tmp_path / "people"
    _write_report(
        entity_dir,
        {
            "total_people": 2,
            "duplicate_groups": 1,  # INT count — must NOT be iterated
            "duplicates": [
                {"people": _members(entity_dir, "John Smith", "John Smith")}
            ],
        },
    )
    with (
        patch.object(ee, "merge_generic", create=True),
        patch("src.dedup.merge.merge_generic", side_effect=_fake_merge),
    ):
        merged = ee._auto_merge_entity_type(entity_dir, "PersonID")
    # One exact-duplicate pair -> one merge (len-1). Crucially: no exception.
    assert merged == 1


def test_auto_merge_int_count_only_does_not_raise(tmp_path):
    """A report with ONLY the int count (no list) must return 0, not raise."""
    entity_dir = tmp_path / "places"
    _write_report(entity_dir, {"duplicate_groups": 5})
    assert ee._auto_merge_entity_type(entity_dir, "PlaceID") == 0


def test_auto_merge_legacy_groups_key_still_works(tmp_path):
    """Backwards-compat: a report using the 'groups' list key still merges."""
    entity_dir = tmp_path / "equipment"
    _write_report(
        entity_dir,
        {"groups": [{"people": _members(entity_dir, "M4 Sherman", "M4 Sherman")}]},
    )
    with patch("src.dedup.merge.merge_generic", side_effect=_fake_merge):
        merged = ee._auto_merge_entity_type(entity_dir, "EquipmentID")
    assert merged == 1


def test_auto_merge_no_report_returns_zero(tmp_path):
    """No report file -> 0, no error."""
    assert ee._auto_merge_entity_type(tmp_path / "nope", "PersonID") == 0


def test_auto_merge_recomputes_duplicate_groups_count(tmp_path, monkeypatch):
    """Regression: after auto-merging the only exact-dup group, the INT 'duplicate_groups'
    count MUST be recomputed to 0 (len of the pruned list) — otherwise the dedup GATE (reads the
    int) blocks Phase 3 forever while the review UI (reads the empty list) shows nothing. This was
    the live stuck-gate: people_groups report had duplicate_groups=1, duplicates=[]."""
    entity_dir = tmp_path / "people_groups"
    _write_report(
        entity_dir,
        {
            "total_groups": 2,
            "duplicate_groups": 1,
            "duplicates": [
                {"people": _members(entity_dir, "28th Division", "28th Division")}
            ],
        },
    )
    # merge_generic is the real merger; stub it so the test is hermetic (we only assert the
    # report-count bookkeeping, not the merge mechanics).
    import src.dedup.merge as _m

    monkeypatch.setattr(_m, "merge_generic", _fake_merge, raising=False)
    merged = ee._auto_merge_entity_type(entity_dir, "GroupID")
    report = json.loads((entity_dir / "duplicate_report.json").read_text())
    assert merged == 1
    assert report["duplicates"] == []
    assert (
        report["duplicate_groups"] == 0
    )  # count tracked the pruned list (was stale=1)

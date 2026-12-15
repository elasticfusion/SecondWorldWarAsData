"""TODO G 6244 - the schema-registry ``output_glob`` readers must read the per-book source_section
layout ``output/content/<book>/source_section/<id>.json``: scripts/validate_phase2.py and
src/utils/provenance_integrity.py (both resolve the glob from the entity registry)."""

import json
from pathlib import Path

import ulid

from scripts.validate_phase2 import Report, check_schema_and_version
from src.schemas import entity_registry as er
from src.utils import provenance_integrity as pi


def _spec():
    return next(s for s in er.ENTITY_REGISTRY if s.name == "source_section")


def _section(out: Path, book: str, rec: dict) -> Path:
    d = out / "content" / book / "source_section"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{rec['SourceSectionID']}.json"
    f.write_text(json.dumps(rec))
    return f


def test_registry_glob_is_the_per_book_layout():
    assert _spec().output_glob == "output/content/*/source_section/*.json"


def test_validate_phase2_reads_the_per_book_section_records(tmp_path):
    sid = str(ulid.new())
    f = _section(
        tmp_path, "Book_One", {"SourceSectionID": sid}
    )  # versionless: A1 fails
    _section(tmp_path, "Book_Two", {"SourceSectionID": str(ulid.new())})
    rep = Report()
    check_schema_and_version(tmp_path, rep)
    named = [x for x in rep.failures if "source_section/" in x]
    assert f.name in " ".join(named)
    assert (
        len([x for x in named if "A1" in x or "_schema_version" in x]) >= 2
    )  # both books


def test_validate_phase2_does_not_look_for_the_old_top_level_dir(tmp_path):
    old = tmp_path / "source_section"
    old.mkdir()
    (old / "x.json").write_text(json.dumps({"SourceSectionID": str(ulid.new())}))
    rep = Report()
    check_schema_and_version(tmp_path, rep)
    assert not [x for x in rep.failures if "source_section/" in x]


def test_provenance_integrity_audit_counts_the_per_book_section_records(tmp_path):
    _section(tmp_path, "Book_One", {"SourceSectionID": str(ulid.new())})
    _section(tmp_path, "Book_Two", {"SourceSectionID": str(ulid.new())})
    report = pi.audit(tmp_path)
    row = next(r for r in report["entities"] if r["entity"] == "source_section")
    assert row["total"] == 2

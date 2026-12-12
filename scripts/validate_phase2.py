#!/usr/bin/env python3
"""Post-Phase-2 data validation (spec: docs/current/PHASE2_DATA_VALIDATION.md).

Runs AFTER Phase 2 finishes and asserts the generated entity data is schema-correct,
spec-compliant, traceable to source, and enriched as intended. A-level failures are HARD
(non-zero exit + ``VALIDATION FAIL``); B-level issues are WARNINGS (listed, non-fatal).

Reuses existing mechanisms (no re-derivation):
  • schemas + versions : ENTITY_REGISTRY schema_import / ENTITY_SCHEMA_VERSIONS / entity_version
  • cross-refs         : referential_integrity.audit  (0 dangling gate)
  • storage            : LocalStorage (runs against a local ``output/`` tree)

Usage:
  python scripts/validate_phase2.py [--output-root output] [--strict-enrichment]
    --strict-enrichment : treat A4 enrichment-anomaly (0-of-N people enriched) as HARD fail
                          (default: WARN, because a standalone Phase-1+2 run may defer people
                          enrichment to a pending batch — see the spec's pre-Phase-3 note).
Exit: 0 = PASS (no A failures); 1 = FAIL (≥1 A failure).
"""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

import jsonschema

# --- reuse real mechanisms ---------------------------------------------------------------------
# Repo root on sys.path so `src.*` imports work when run as `python3 scripts/<name>.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._validate_common import Report, run_checks  # noqa: E402,F401
from src.schemas import ENTITY_SCHEMA_VERSIONS  # noqa: E402
from src.schemas import entity_registry as _er  # noqa: E402
from src.utils.storage import LocalStorage  # noqa: E402

# record files, JSON loading and mention iteration: ONE definition (src/utils/entity_records)
from src.utils.entity_records import entity_files as _entity_files  # noqa: E402
from src.utils.entity_records import iter_mentions as _iter_mentions  # noqa: E402
from src.utils.entity_records import load_json as _load  # noqa: E402


def _resolve_schema(spec: str) -> Dict[str, Any]:
    mod, attr = spec.split(":")
    return getattr(importlib.import_module(mod), attr)


# --- A1 + A2: schema version match + schema/mandatory-field compliance -------------------------
def check_schema_and_version(root: Path, rep: Report) -> None:
    for e in _er.ENTITY_REGISTRY:
        try:
            schema = _resolve_schema(e.schema_import)
        except Exception as ex:  # noqa: BLE001
            rep.fail("A2", f"{e.name}: cannot resolve schema ({ex})")
            continue
        files = _entity_files(root, e.output_glob)
        if not files:
            continue
        validator = jsonschema.Draft7Validator(schema)
        target_ver = ENTITY_SCHEMA_VERSIONS.get(e.name)
        for f in files:
            rep.checks_run += 1
            _check_one_record(e.name, f, validator, target_ver, rep)


def _check_one_record(entity, f, validator, target_ver, rep) -> None:
    """A1 (version match) + A2 (schema/required/additionalProperties) for one record."""
    rec = _load(f)
    if rec is None:
        rep.fail("A2", f"{entity}/{f.name}: unreadable JSON", record=f)
        return
    if not isinstance(rec, dict):
        # A non-dict (e.g. a list-shaped sidecar that slipped past _SKIP_NAMES) is not a schema
        # record — fail cleanly rather than crashing the whole check on .get()/iter_errors.
        rep.fail(
            "A2",
            f"{entity}/{f.name}: not a JSON object (got {type(rec).__name__})",
            record=f,
        )
        return
    sv = str(rec.get("_schema_version", "")).strip()
    if target_ver and not sv:
        rep.fail(
            "A1",
            f"{entity}/{f.name}: missing _schema_version (expected {target_ver!r})",
            record=f,
        )
    elif target_ver and sv != target_ver:
        rep.fail(
            "A1",
            f"{entity}/{f.name}: _schema_version={sv!r} != target {target_ver!r}",
            record=f,
        )
    for err in sorted(validator.iter_errors(rec), key=lambda x: list(x.path))[:3]:
        loc = "/".join(map(str, err.path)) or "(root)"
        rep.fail("A2", f"{entity}/{f.name} @ {loc}: {err.message[:120]}", record=f)


# --- A3: source traceback ----------------------------------------------------------------------
# Entity types whose records are source-anchored via event_mentions (not every type: a map/image
# may anchor differently). People/places/people_groups/equipment/dates carry event_mentions.
_MENTION_ENTITIES = {
    "people",
    "places",
    "people_groups",
    "equipment",
    "dates",
    "casualties",
}


def check_source_traceback(root: Path, rep: Report) -> None:
    for e in _er.ENTITY_REGISTRY:
        if e.name not in _MENTION_ENTITIES:
            continue
        for f in _entity_files(root, e.output_glob):
            rec = _load(f)
            if rec is None:
                continue
            if not isinstance(rec, dict):
                rep.fail(
                    "A3",
                    f"{e.name}/{f.name}: not a JSON object (got {type(rec).__name__})",
                    record=f,
                )
                continue
            _check_record_mentions(e.name, f, rec, rep)


def _check_record_mentions(entity, f, rec, rep: Report) -> None:
    """A3 per-record: ≥1 event_mention, each a dict with an EventID (hard); original_text/book (warn)."""
    mentions = _iter_mentions(rec)
    if not mentions:
        rep.fail(
            "A3", f"{entity}/{f.name}: no event_mentions (orphan — no source)", record=f
        )
        return
    for m in mentions:
        if not isinstance(m, dict):
            rep.fail(
                "A3", f"{entity}/{f.name}: non-dict event_mention element", record=f
            )
            continue
        if not str(m.get("EventID", "")).strip():
            rep.fail("A3", f"{entity}/{f.name}: a mention has no EventID", record=f)
        # a casualty's quote is the record's (its event_context has no quote field in the schema)
        quote = (
            rec.get("original_text")
            if m is rec.get("event_context")
            else m.get("original_text")
        )
        if not str(quote or "").strip():
            rep.warn("A3", f"{entity}/{f.name}: a mention has empty original_text")
        if not str(m.get("book", "")).strip():
            rep.warn("A3", f"{entity}/{f.name}: a mention has no book")


def check_referential_integrity(root: Path, rep: Report) -> None:
    try:
        from src.utils.referential_integrity import audit

        result = audit(LocalStorage(base_dir=root))
    except Exception as ex:  # noqa: BLE001
        # This is a HARD check (0 dangling cross-refs). If the audit itself can't run, we must NOT
        # report PASS — a skipped integrity check is a validation failure, not a warning (unlike the
        # in-pipeline enforcer, which fail-safes to not crash a phase; the standalone validator's
        # mandate is loud).
        rep.fail("A3/B1", f"referential-integrity audit could not run: {ex}")
        return
    total = result.get("total_dangling", 0)
    if total:
        worst = [ed for ed in result.get("edges", []) if ed.get("dangling")]
        detail = ", ".join(
            f"{ed.get('edge', '?')}={ed['dangling']}" for ed in worst[:5]
        )
        rep.fail("A3/B1", f"{total} dangling cross-reference(s): {detail}")


# --- A4: enrichment coverage + source linkage --------------------------------------------------
def _enrichment_signals(rec: Dict[str, Any]) -> Tuple[bool, bool, list]:
    """(is_enriched, has_source_link, biography_sources) for a person record. The link test is the
    ONE attribution predicate (``entity_records.has_source_link``, as Phase 3's P3-A5/P3-A1): a
    biography built from sources names them in ``biography_sources[].page`` (2026-12-09: all 224
    enriched USA-E-XChannel people did, and this check - which looked only for a top-level
    wikipedia_url / grokipedia_url - failed every one)."""
    from src.utils.entity_records import has_source_link

    bp = rec.get("biographical_profile")
    bp = bp if isinstance(bp, dict) else {}
    has_link = has_source_link(rec)
    sources = bp.get("biography_sources") or []
    is_enriched = bool(
        rec.get("enrichment_status") == "enriched" or has_link or sources
    )
    return is_enriched, has_link, sources


def _check_one_person_enrichment(f: Path, rec: Dict[str, Any], rep: Report) -> bool:
    """Validate one person's enrichment linkage; return True if the record is enriched."""
    is_enriched, has_link, sources = _enrichment_signals(rec)
    if not is_enriched:
        return False
    if not has_link:
        rep.fail(
            "A4",
            f"people/{f.name}: enriched but names no source (no wiki/grok URL, no biography_sources page)",
            record=f,
        )
    if not sources:
        rep.warn(
            "A4",
            f"people/{f.name}: enriched but biography_sources empty (un-attributed)",
        )
    return True


def check_people_enrichment(root: Path, rep: Report, strict: bool) -> None:
    people = _entity_files(root, "output/people/*.json")
    if not people:
        return
    total = enriched = 0
    for f in people:
        rec = _load(f)
        if not isinstance(rec, dict):
            continue
        total += 1
        if _check_one_person_enrichment(f, rec, rep):
            enriched += 1
    if total > 0 and enriched == 0:
        msg = f"{total} people but 0 enriched (Grokipedia/Wikipedia enrichment did not occur)"
        (rep.fail if strict else rep.warn)("A4", msg)


# --- B3: dedup sanity (index name->filename, no duplicate canonical identity) ------------------
def check_dedup_indexes(root: Path, rep: Report) -> None:
    for name in ("people", "places", "people_groups", "equipment", "dates"):
        idx = root / name / "index.json"
        if not idx.exists():
            continue
        data = _load(idx)
        if not isinstance(data, dict):
            continue
        for key, filename in data.items():
            if not (root / name / str(filename)).exists():
                rep.warn("B3", f"{name}/index.json: '{key}' -> missing file {filename}")


def run(output_root: str, strict_enrichment: bool) -> int:
    checks = [
        ("A1/A2", check_schema_and_version),
        ("A3", check_source_traceback),
        ("A3/B1", check_referential_integrity),
        ("A4", lambda root, rep: check_people_enrichment(root, rep, strict_enrichment)),
        ("B3", check_dedup_indexes),
    ]
    return run_checks("phase2", output_root, checks)


def main() -> int:
    p = argparse.ArgumentParser(description="Post-Phase-2 data validation")
    p.add_argument(
        "--output-root", default="output", help="Local output/ tree to validate"
    )
    p.add_argument(
        "--strict-enrichment",
        action="store_true",
        help="Treat the A4 0-of-N people-enrichment anomaly as a HARD fail (default: warn)",
    )
    args = p.parse_args()
    return run(args.output_root, args.strict_enrichment)


if __name__ == "__main__":
    sys.exit(main())

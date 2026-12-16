#!/usr/bin/env python3
"""Post-Phase-3 data validation (spec: docs/current/PHASE3_DATA_VALIDATION.md).

Runs AFTER Phase 3 (enrichment) finishes and asserts the ENRICHED entity data is still
schema-correct, version-matched, traceable to source, and that the enrichments that DID occur are
internally consistent (an enriched record carrying an external source must carry the source link).
A-level failures are HARD (non-zero exit + ``VALIDATION FAIL``); B-level issues are WARNINGS.

Deliberately REUSES the Phase-2 validator's building blocks (no re-derivation) so the two stay in
lock-step on schema/version/traceback/referential-integrity semantics:
  • A1/A2 schema+version    : validate_phase2.check_schema_and_version
  • A3    source traceback  : validate_phase2.check_source_traceback
  • A3/B1 referential audit  : validate_phase2.check_referential_integrity (0-dangling gate)
  • Report / _entity_files / _load helpers

Phase-3-SPECIFIC checks layered on top:
  • P3-A5 enriched-record source linkage: a record whose ``enrichment_status == "enriched"`` MUST
    carry a resolvable source LINK — otherwise the enrichment is un-attributable (the standalone
    analogue of the Q3 write-guard). HARD.
  • P3-G1/W1/N1/S1/M1 per-entity source fields (checkers shared with validate_provenance's
    ``record_gaps``, driven by the entity registry): a geocoded place has ``geocode_source``; an
    ``images`` / ``web_results`` entry has url + capture date + licence; ``noaa_observed`` names its
    station and pinned dataset version; a resolved bibliography entry has ``search_source``; a map's
    feature file has its MapID and provenance. Hard gaps FAIL (per record, with the fix); soft ones
    (older records predating a field) are one WARN per check with a count.
  • P3-B4 coverage floors (WARN, never hard — external services may be down in dev):
      - places: 0-of-N geocoded when places exist (geocoder cascade down).
      - bibliography / weather: 0-of-N enriched when records exist.
    OpenSERP coverage is intentionally NOT gated (fully service-dependent, often off in dev).

Usage:
  python -m scripts.validate_phase3 [--output-root output] [--strict-coverage]
    --strict-coverage : promote the P3-B4 0-of-N coverage warnings to HARD failures.
Exit: 0 = PASS (no A failures); 1 = FAIL (>=1 A failure).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, Optional

# Repo root on sys.path so `src.*` imports work when run as `python3 scripts/<name>.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._validate_common import Report, run_checks  # noqa: E402
from src.schemas.schema_contract import get_validator  # noqa: E402
from scripts.validate_phase2 import (  # noqa: E402
    _entity_files,
    _iter_mentions,
    _load,
    _resolve_schema,
    check_referential_integrity,
    check_schema_and_version,
    check_source_traceback,
)
from src.schemas import ENTITY_SCHEMA_VERSIONS  # noqa: E402
from src.utils.entity_records import ENRICHED_ENTITIES, is_enriched  # noqa: E402
from src.utils.entity_records import has_source_link as _has_link  # noqa: E402
from src.schemas import entity_registry as _er  # noqa: E402
from scripts.validate_provenance import HARD, record_gaps  # noqa: E402


# entity name -> (schema dict, target version) for the P3-A5 full-compliance check. Built lazily
# from the registry so it can never drift from A1/A2.
def _entity_schema(entity: str):
    for e in _er.ENTITY_REGISTRY:
        if e.name == entity:
            try:
                return _resolve_schema(e.schema_import), ENTITY_SCHEMA_VERSIONS.get(
                    entity
                )
            except Exception:  # noqa: BLE001
                return None, ENTITY_SCHEMA_VERSIONS.get(entity)
    return None, None


# --- P3-A5: enriched-record source linkage -----------------------------------------------------
# Entity dirs gated by P3-A5. ONLY entities whose ``enrichment_status == "enriched"`` means a
# DESCRIPTIVE external-source enrichment (so a link is genuinely expected) are listed here:
#   • people / people_groups : Wikipedia/Grokipedia descriptive enrichment -> link expected.
#   • equipment              : Wikipedia/Grokipedia enrichment; link lives nested under
#                              external_data (the schema forbids a top-level *_url) -> see _has_link.
# Deliberately EXCLUDED (would be false-fails):
#   • places        : Phase-3 place "enriched" means hierarchy + historical_names (structured, and
#                     deliberately link-free — a place with no Wikipedia article is still enriched).
#   • bibliography  : has NO enrichment_status field (uses search_status) -> never matches this gate.
#   • weather       : attribution is covered at the aggregate level by P3-B4 (NOAA coverage).
_ENRICHED_ENTITIES = {e: f"output/{e}/*.json" for e in ENRICHED_ENTITIES}


def _check_enriched_record_compliance(entity, f, rec, schema, target_ver, rep) -> None:
    """P3-A5 full compliance for ONE enriched record — the same rigor as A1/A2/A3, asserted at the
    point of enrichment so an enrichment that corrupted/under-populated the record is caught here:
      • schema-valid + mandatory fields (jsonschema required + additionalProperties),
      • version-matched (_schema_version == target),
      • source-linked (attribution: a resolvable wiki/grok/archive/source URL),
      • origin-traceable (>=1 event_mention carrying an EventID back to the source event).
    """
    # (a) source link — the enrichment must be attributable.
    if not _has_link(rec):
        rep.fail(
            "P3-A5",
            f"{entity}/{f.name}: enrichment_status=enriched but no source link "
            f"(top-level/biographical_profile/external_data) — un-attributable enrichment",
            record=f,
        )
    # (b) schema + mandatory-field validity of the enriched record.
    if schema is not None:
        for err in sorted(
            get_validator(schema).iter_errors(rec),
            key=lambda x: list(x.path),
        )[:3]:
            loc = "/".join(map(str, err.path)) or "(root)"
            rep.fail(
                "P3-A5",
                f"{entity}/{f.name} @ {loc}: enriched record schema-invalid: {err.message[:110]}",
                record=f,
            )
    # (c) schema-version match.
    sv = str(rec.get("_schema_version", "")).strip()
    if target_ver and sv != target_ver:
        rep.fail(
            "P3-A5",
            f"{entity}/{f.name}: enriched record _schema_version={sv!r} != target {target_ver!r}",
            record=f,
        )
    # (d) traceability back to the original source event(s): >=1 event_mention with an EventID.
    mentions = _iter_mentions(rec)
    if not mentions:
        rep.fail(
            "P3-A5",
            f"{entity}/{f.name}: enriched but no event_mentions — enrichment not traceable to source",
            record=f,
        )
    elif not any(
        isinstance(m, dict) and str(m.get("EventID", "")).strip() for m in mentions
    ):
        rep.fail(
            "P3-A5",
            f"{entity}/{f.name}: enriched but no event_mention carries an EventID (untraceable)",
            record=f,
        )


def check_enriched_source_linkage(root: Path, rep: Report) -> None:
    """P3-A5: every record stamped enrichment_status=='enriched' (people/people_groups/equipment)
    must be fully compliant — schema-valid + mandatory-complete + version-matched + source-linked +
    traceable to its origin event(s). This gives enriched records the SAME rigor A1/A2/A3 apply to
    the corpus, asserted specifically where enrichment mutated the record. (places/bibliography/
    weather are not gated here — see _ENRICHED_ENTITIES — but are still covered by A1/A2/A3 +
    the A3/B1 referential audit, which resolves EventID AND Sub_eventID edges to the events.)
    """
    for entity, glob in _ENRICHED_ENTITIES.items():
        schema, target_ver = _entity_schema(entity)
        for f in _entity_files(root, glob):
            rec = _load(f)
            if not isinstance(rec, dict):
                continue
            if not is_enriched(rec):
                continue
            _check_enriched_record_compliance(entity, f, rec, schema, target_ver, rep)


# --- P3-G1/W1/N1/S1/M1: per-entity source fields ----------------------------------------------
def _source_field_entities() -> list:
    """The registry entities with a Phase-3 source-field check (``validate_provenance``)."""
    from scripts.validate_provenance import ENTITY_GAP_CHECKS, web_entities

    wanted = set(ENTITY_GAP_CHECKS) | set(web_entities())
    return [e for e in _er.ENTITY_REGISTRY if e.name in wanted and e.output_glob]


def check_source_fields(root: Path, rep: Report) -> None:
    """Hard gaps fail, naming the record, the missing field and the fix; soft gaps (a record
    that predates the field) are one warning per check, with the count and a sample record.
    """
    soft: Dict[str, list] = {}
    for spec in _source_field_entities():
        for f in _entity_files(root, spec.output_glob):
            rec = _load(f)
            if not isinstance(rec, dict):
                continue
            try:
                gaps = record_gaps(spec.name, rec)
            except Exception as exc:  # noqa: BLE001 - name the record, keep scanning
                rep.fail(
                    "P3-CHK",
                    f"{spec.name}/{f.name}: source-field check crashed: "
                    f"{type(exc).__name__}: {str(exc)[:120]} - fix: repair the record",
                    record=f,
                )
                continue
            for g in gaps:
                if g.level == HARD:
                    rep.fail(
                        g.check,
                        f"{spec.name}/{f.name}: {g.reason} {g.detail} - fix: {g.fix}",
                        record=f,
                    )
                else:
                    soft.setdefault(g.check, []).append(
                        (f"{spec.name}/{f.name}", g.reason, g.fix)
                    )
    for check, where in sorted(soft.items()):
        first, reason, fix = where[0]
        rep.warn(check, f"{len(where)} records: {reason}, e.g. {first} - fix: {fix}")


# --- P3-B4: coverage floors (WARN unless --strict-coverage) ------------------------------------
def _places_with_coords(root: Path) -> int:
    n = 0
    for f in _entity_files(root, "output/places/*.json"):
        rec = _load(f)
        if not isinstance(rec, dict):
            continue
        loc = rec.get("location") or rec.get("coordinates") or {}
        if isinstance(loc, dict):
            lat, lon = loc.get("latitude", 0.0), loc.get("longitude", 0.0)
            if (lat or lon) and not (lat == 0.0 and lon == 0.0):
                n += 1
    return n


def _weather_observed(r: Dict[str, Any]) -> bool:
    """A weather record with any provider answer (``observations``, or the earlier block)."""
    return bool(r.get("observations") or r.get("noaa_observed"))


def check_coverage_floors(root: Path, rep: Report, strict: bool) -> None:
    emit = rep.fail if strict else rep.warn
    total_places = len(_entity_files(root, "output/places/*.json"))
    if total_places > 0 and _places_with_coords(root) == 0:
        emit(
            "P3-B4",
            f"{total_places} places but 0 have coordinates after Phase 3 "
            "(geocoder cascade down / step skipped?)",
        )

    # Per-entity "was this record enriched/resolved?" predicate. NOTE: bibliography's resolution
    # signal is search_status=='resolved' (or resource_urls populated) — NOT a top-level 'isbn'
    # (isbn lives nested under citation, so a top-level r.get('isbn') is ALWAYS falsy and would
    # raise a permanent false coverage warning / hard-fail under --strict-coverage).
    def _bib_resolved(r: Dict[str, Any]) -> bool:
        return r.get("search_status") == "resolved" or bool(r.get("resource_urls"))

    for entity, glob, label, predicate in (
        ("bibliography", "output/bibliography/*.json", "resolved", _bib_resolved),
        (
            "weather",
            "output/weather/*.json",
            "observations (or the earlier noaa_observed)",
            _weather_observed,
        ),
    ):
        files = _entity_files(root, glob)
        if not files:
            continue
        enriched = sum(
            1 for f in files if isinstance((r := _load(f)), dict) and predicate(r)
        )
        if enriched == 0:
            emit(
                "P3-B4",
                f"{len(files)} {entity} records but 0 are {label} "
                "(enrichment source down / not run?)",
            )


def run(
    output_root: str, strict_coverage: bool, report: Optional[Report] = None
) -> int:
    """Exit 0 (pass) / 1 (hard failures); ``report`` (a ``_validate_common.Report``) is filled in
    when given."""
    checks = [
        ("A1/A2", check_schema_and_version),
        ("A3", check_source_traceback),
        ("A3/B1", check_referential_integrity),
        ("P3-A5", check_enriched_source_linkage),
        ("P3-G1/W1/N1/S1/M1", check_source_fields),
        ("P3-B4", lambda root, rep: check_coverage_floors(root, rep, strict_coverage)),
    ]
    return run_checks("phase3", output_root, checks, report)


def main() -> int:
    p = argparse.ArgumentParser(description="Post-Phase-3 data validation")
    p.add_argument(
        "--output-root", default="output", help="Local output/ tree to validate"
    )
    p.add_argument(
        "--strict-coverage",
        action="store_true",
        help="Promote P3-B4 0-of-N coverage warnings to HARD failures (default: warn)",
    )
    args = p.parse_args()
    return run(args.output_root, args.strict_coverage)


if __name__ == "__main__":
    sys.exit(main())

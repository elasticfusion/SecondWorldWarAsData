# Phase-3 Data Validation — Design, Audit & Plan

**Status (2026-11-17):** `scripts/validate_phase3.py` is implemented (see "The validator" below). The Q3 write-guard bypasses (weather, bibliography) are fixed, and Q2 coverage rollups now exist for geocode, bibliography, weather, places and groups. Q1 (a live run stepping through each enhancer) is not recorded here. The step inventory and the "delete steps 1/6 + 2/6" decision below are historical: groups and places structured enrichment stayed in Phase 3 (`phase3_enrich_data.py`); the current step order is in [core/PHASE3_ENRICHMENT.md](core/PHASE3_ENRICHMENT.md). The Phase-3 provenance checks (`P3-B1`, `P3-R1`, `P3-A1`, `P3-C1`) live in `scripts/validate_provenance.py --phase 3`.

See [dataquality/PROVENANCE_AND_INTEGRITY_GATES.md](dataquality/PROVENANCE_AND_INTEGRITY_GATES.md) for how the validation, completeness and referential gates fit together, where they run, and the alerts.

**Owner-driven.** Three questions, per enhancer:
1. **Do the data enhancements work as expected?** (step through each)
2. **Do we have complete observability?** (a coverage rollup + loud anomaly per enhancer)
3. **Is the produced JSON schema-compliant, are mandatory fields completed, and do we ALERT when
   not?** (every enhancer MUST persist through the central write-guard so a schema violation is
   caught + surfaced — never a silent raw write.)

Mirrors `PHASE2_DATA_VALIDATION.md`. Phase 3 is the enrichment layer; it reads Phase-2 entities and
augments them in place (idempotent/resumable). The write-guard (`write_json_with_lock` /
`locked_json` → `_validate_entity`) is the single mechanism that enforces schema + mandatory fields
+ records a block in `validation_stats`; **any enricher that raw-writes bypasses all of that.**

## Phase-3 enhancer inventory (original 6-step audit; current order in core/PHASE3_ENRICHMENT.md)
| Step | Enhancer | Source | Entity | code |
|---|---|---|---|---|
| 1/6 | people_groups Wikipedia/Grokipedia | wiki/grok | people_groups | `src/extraction/enrich_groups.py` |
| 2/6 | places Wikipedia/Grokipedia | wiki/grok | places | `src/extraction/enrich_places.py` |
| 3/6 | places geocoding (coords) | nominatim→hill→grok cascade | places | `src/enrichment/places_grok_geocode.py` |
| 4/6 | bibliography (ISBN/copyright/archive/NARA/death-date) | supplemental_advanced | bibliography | `src/extraction/supplemental_advanced.py` |
| 5/6 | OpenSERP (images/urls) | openserp | people, equipment, groups, places, source_section | `src/enrichment/openserp_enrichment.py` |
| 6/6 | NOAA weather | noaa | weather | `src/enrichment/noaa_weather.py` |
| (+) | `link_parent_place_ids` (hierarchy) | — | places | `places.py` |

## Audit findings (initial static pass — the 3 questions)

### Q3 — schema-guard coverage (CRITICAL; two confirmed bypasses)
- ✅ **people_groups** (`enrich_groups`) — writes via `write_json_with_lock` (guarded). 
- ✅ **places** (`enrich_places`) + **geocode** (`places_grok_geocode`) — guarded.
- ✅ **OpenSERP** (`openserp_enrichment`) — uses `write_json_with_lock` (has a few raw writes to
  verify are metrics/cache, not entities).
- ✅ **FIXED (verified 2026-11-16):** `noaa_weather.py` `_enrich_weather_file` now writes via `write_json_with_lock(f, data, entity="weather")` (src/enrichment/noaa_weather.py:354-356). Original finding follows.
- (historical) **weather** (`noaa_weather.py` `_enrich_weather_file`) — **RAW `f.write_text(json.dumps(...))`
  of a weather ENTITY → BYPASSES the schema guard.** A NOAA-enriched weather record is not
  schema-validated on write; a malformed/missing-mandatory record is neither caught nor alerted.
  (Contrast: `weather_central.py` Phase-2 writes DO use the guard.)
- ✅ **FIXED (verified 2026-11-17):** bibliography enrichment writes through `_save_enriched_data(..., entity="bibliography")` (src/extraction/supplemental_advanced.py:531), which calls `write_json_with_lock` (line 360). The raw `json.dump` fallback at line 372 only runs when `entity` is None (the supplemental container file). Original finding: raw `json.dump` bypassed the guard.
- ◻ **geocode helpers** (`nominatim`/`hill`) — return coords to a guarded caller; they don't write
  entities themselves (OK) — confirm.

**Fix (Q3, done):** route the weather + bibliography enrichment writes through `write_json_with_lock`
(entity=`weather` / `bibliography`) so schema + mandatory fields are enforced and a violation is
recorded/alerted via `validation_stats` (the `block`/`allow_flagged` path + the existing systematic-
failure SNS alert). These are also 2 of the repo's counted raw-write sites — moving them tightens
the raw-write gate.

### Q2 — observability / coverage rollup (per enhancer) — initial findings; now emitted: `geocode.summary`/`.anomaly` (phase3_enrich_data.py), `bibliography.summary`, `bibliography.resolve_summary`/`.resolve_anomaly`, `weather.summary`/`.anomaly`, `places.summary`/`.anomaly`, `groups.summary`/`.anomaly`, `openserp.summary`/`.anomaly`
- people_groups / places / openserp: emit OBSERV / metrics (openserp has `write_metrics`).
- bibliography: only a plain `"Enriched N of M"` log — **no `OBSERV *.summary` + no 0-of-N anomaly**
  (same silent-aggregate class as the pre-fix enrichment/supplemental blind spots).
- weather: has transient OBSERV but **no coverage rollup** (weather enriched M of N, 0-of-N anomaly).
- geocode: has notes/metrics; confirm a coverage rollup (geocoded M of N, failed K).
**Fix (Q2):** add an `OBSERV <enricher>.summary attempted=N enriched=M skipped=K failed=E` + a
0-of-N / high-failure anomaly WARNING to each enhancer that lacks one (bibliography, weather,
geocode), matching `enrich.summary`/`supplemental.anomaly`.

### Q1 — do they work as expected? (requires a live Phase-3 run)
Step through each on a real run (the upcoming clean Phase-1+2+3 RoerDams run with Phase 3 UN-
suppressed): assert each enhancer actually populates its target fields on obvious candidates —
- people_groups/places: `wikipedia_url`/`grokipedia_url` + extract on e.g. "28th Infantry Division",
  "Hürtgen Forest".
- geocode: `latitude`/`longitude` populated for gazetteer places (the Phase-2 `geo_missing_coords`
  flag should clear here); hills/situational resolved via the cascade.
- bibliography: ISBN/copyright/archive/NARA fields on cited documents.
- openserp: images/resource_urls on people/equipment (gated on the OpenSERP service being up).
- weather: NOAA temp/precip on dated+placed weather mentions.
Each with the **source link captured + traceable** (the Phase-2 A4 rule, applied to Phase-3 sources).

## The validator — `scripts/validate_phase3.py` (post-Phase-3)
Extends `validate_phase2.py`'s A/B model with Phase-3-specific checks:
Implemented. It runs the Phase-2 checks A1/A2 (schema + version), A3 (source traceback) and A3/B1 (referential integrity) unchanged, then:
- **P3-A5 (hard):** every record with `enrichment_status == "enriched"` in people, people_groups and equipment (`entity_records.ENRICHED_ENTITIES`) is schema-valid, version-matched, traceable and carries a source link (`entity_records.has_source_link`). Places, bibliography and weather are deliberately not gated by A5.
- **P3-B4 (warn; hard with `--strict-coverage`):** places exist but 0 have coordinates; bibliography records exist but 0 are resolved (`search_status == "resolved"` or `resource_urls`); weather records exist but 0 have `noaa_observed`. OpenSERP coverage is not gated.
- CLI: `python -m scripts.validate_phase3 [--output-root output] [--strict-coverage]`. Output: `OBSERV phase3.validation result=PASS|FAIL ...`; exit 1 on any hard failure.
- Wiring: `phase3_enrich_data.py` runs it only for local runs (no `S3_BUCKET`). On ECS it runs in `ecs_entrypoint.py` after the final sync, in `_phase3_durable_referential_fix` and its caller (around lines 2280-2320), against the synced corpus. The `geo_missing_coords` semantic flag is resolved in Phase 3 (`src/utils/semantic_flags.py` `RESOLVED_IN_PHASE3`), so it is not alerted at Phase 2.

## Plan / sequencing (steps 1-3 done 2026-11; step 4 open)
1. **Fix Q3 bypasses** (weather + bibliography → write-guard) — correctness-critical, their own PR.
2. **Fill Q2 gaps** (coverage summary + anomaly for bibliography/weather/geocode).
3. **`validate_phase3.py`** + wire post-Phase-3.
4. **Q1** — run clean Phase-1+2+3 (Phase 3 un-suppressed) and step through each enhancer's output.
Each step: gate + concurrent code+security review + PR.

## Open questions
1. Confirm the A/B hard/warn split for Phase-3 (e.g. is "0 places geocoded" hard or warn — depends
   on whether the OpenSERP/geocode services are expected up in dev).
2. OpenSERP depends on an external service; its 0-coverage must be WARN (service-down) not FAIL.
3. Per-enhancer "expected floor" for the coverage anomaly (absolute 0-of-N, or a ratio?).

## REDUNDANCY QUESTION (owner-flagged) — RESOLVED: steps 1/6 + 2/6 are NOT redundant
Initial read suspected steps 1/6 (groups) + 2/6 (places) duplicated Phase-2 Wikipedia/Grokipedia
enrichment (both mention "wiki/grok"). **On reading the actual enrichment bodies, they are NOT
duplicates — they populate DIFFERENT fields (complementary layers):**
- **Phase 2** (`groups_wikipedia.enrich_group_from_wikipedia`, `enrich_places.enrich_place_from_*`):
  DESCRIPTIVE — sets `wikipedia_url` / `grokipedia_url` + images/description.
- **Phase 3 step 1/6** (`enrich_groups.enrich_group`): STRUCTURED FACTS via a dedicated
  `group_enrichment` Grok prompt, with nickname-resolution + nationality/echelon DISAMBIGUATION +
  a wrong-article guard (`_enrichment_agrees`). Different data, different safeguards.
- **Phase 3 step 2/6** (`enrich_places.enrich_place` / `_enrich_place_data`): STRUCTURED GEOGRAPHIC
  data — `hierarchy` (country/region/continent) + `historical_names` (per-language former names).
  Phase 2 does NOT produce these.
- **Verdict: KEEP both steps — they are load-bearing, not a re-run of Phase-2 work.** (The earlier
  "all records created in Phase 2 → delete the steps" reasoning was correct about creation timing
  but IRRELEVANT: the steps aren't re-doing creation-time enrichment, they add structured fields.
  Deleting them would lose hierarchy, historical_names, and disambiguated group facts.) The
  `enrichment_status` idempotency gate already prevents re-enriching an already-structured record,
  so the only cost is a cheap skip-scan — acceptable. NO consolidation; Task withdrawn.
- OpenSERP step 5/6 (images/resource_urls) remains a DISTINCT enhancement (also not redundant).

### VERIFIED (2026-10-24): ALL group/place records are CREATED in Phase 2 → consolidate, don't backstop
Traced every people_groups/places record-CREATION site (not update):
- **groups created only at:** `people_groups._save_group` ← `extract_people_groups` (Phase 2 extractor)
  AND ← `enrich_biographies._create_provisional_group` (Phase-2 people-enrichment, #536). BOTH Phase 2.
- **places created only at:** `places._find_or_create_place` (Phase-2 extractor). Phase 2.
- `enrich_groups`(1/6), `enrich_places`(2/6), `*_geocode`(3/6), `openserp`(5/6) only UPDATE existing
  files (glob `*.json`); **dedup MERGES already-created (already-enriched) records — it creates no
  net-new un-enriched group/place.** (This corrects an earlier over-claim that dedup created groups
  Phase 2 couldn't see — it does not.)
- **Conclusion:** nothing creates a net-new group/place after Phase 2, so Phase-3 steps 1/6 + 2/6 are
  NOT a required creation-time backstop. The ONLY record that misses Phase-2 wiki/grok enrichment is
  a **provisional group**, which is minted (during Phase-2 people enrichment) with
  `enrichment_status="ambiguous"` and deliberately defers enrichment to Phase 3.
- **Decision: fully consolidate into Phase 2 + DELETE steps 1/6 + 2/6**, with one prerequisite:
  **enrich the provisional group at mint time** in `_create_provisional_group` (call the same
  wiki/grok enrichment, like people are enriched in place). After that, no record misses Phase-2
  enrichment and the Phase-3 steps are safely removable (stronger than the "targeted backstop"
  above, which is the fallback if provisional-mint enrichment proves impractical).

## Q2 OBSERVABILITY AUDIT (live run 027c, 2026-10-25) — coverage is INCONSISTENT
Per-step audit of whether each Phase-3 step emits a CANONICAL `OBSERV <name>.summary` + `.anomaly`
on the REALLY-executed code path:
- 1/6 groups (enrich_all_groups): GAP — only per-record `enrich.persisted`/`groups.enrich_skip`; NO coverage summary, NO anomaly.
- 2/6 places (enrich_all_places): GAP (worst) — NO OBSERV coverage line at all.
- 3/6 geocode (phase3 inline, #560): OK — geocode.summary + anomaly.
- 4/6a bibliography-enrich (supplemental_advanced.enrich_bibliography, #560): OK — bibliography.summary + anomaly. (ISBN/copyright/alt_title sub-step.)
- 4/6b bibliography-resolve (bibliography_resolver.resolve_bibliography_dir): PARTIAL — rich `bib.resolve` line but NON-CANONICAL name + NO `.anomaly`. The systemic local_source_path block (14/17) produced only per-record ERRORs, NO anomaly rollup.
- 5/6 openserp (write_metrics): PARTIAL — rich `OpenSERP metrics` line but NOT `OBSERV *.summary`, NO `.anomaly` (breaker_opened counted but no anomaly emitted even when the breaker OPENS).
- 6/6 weather (noaa, #560): OK — weather.summary + anomaly.
- wrapper `_run_step`: OK — `OBSERV phase3.step_start` + `OBSERV phase3.step name=... enriched=... warnings=... errors=... seconds=...` per step + status=error path.
CONCLUSION (confirms owner's 'hit or miss'): #560 standardized the 3 steps it touched; groups+places
have no rollup; resolve+openserp are non-canonical and anomaly-less. FIX PLAN: (a) add
`OBSERV groups.summary`/`places.summary` + anomaly (mirror enrich.summary); (b) add a canonical
`OBSERV bibliography.resolve_summary` alias + a `.anomaly` on high block/not-found rate; (c) rename
openserp `OpenSERP metrics` to also emit `OBSERV openserp.summary` + `.anomaly` on breaker-open /
0-of-N; (d) CROSS-CUTTING: emit an anomaly when the write-guard BLOCKS at scale (the 14 blocked
bibliography writes should raise one loud `OBSERV <entity>.write_blocked count=N` anomaly, not just
N silent per-record ERRORs) — this is the single highest-value observability fix.

# archive/

Retired code. Nothing here is imported, packaged, linted, type-checked, formatted or tested. It is kept
in git (not deleted) so it can be read or brought back.

## Why

Owner request, 2026-12-16: "Identify unused code and archive it". Evidence for every item is in the
cross-cutting review reports `review_out/reports/xcut-unused.md` and `xcut-unused-archive.json`
(method: graph candidates, AST import reachability, a transitive dead-name pass to a fixpoint, then a
manual check of aliases, CloudFormation `Handler:` lines, string-loaded registries and runbooks;
analysed at origin/main c742d870). `lambda_handlers/dedup_gate_handler.py` was added by a separate
parent check: no event source mapping, never invoked, and its target `PHASE3_FUNCTION_NAME` names an
ECS task family, not a Lambda.

This is step 1 of 2. Step 2 (removing dead functions inside live modules) is tracked in
`docs/current/TODO.md` ("Archive step 2").

## Layout (mirrors the original paths)

| Archived path | Original path | Note |
|---|---|---|
| `src/enrichment/award_offline_source.py` | same, minus `archive/` | `OfflineAwardDataset`, never wired |
| `src/extraction/anchor_resolve.py` | same | proposed resolver, no caller |
| `src/extraction/chart_source_adapter.py` | same | `ingest_affirmed_chart`, no caller |
| `src/extraction/date_summary.py` | same | `generate_date_summary`, no caller |
| `src/extraction/map_registration.py` | same | owner retired it (TODO Q25) |
| `src/extraction/maps.py` | same | no pipeline caller; `openserp_maps` has its own record builder |
| `src/extraction/people_consolidation.py` | same | `consolidate_people`, no caller |
| `src/utils/entity_store.py` | same | tombstone, `get_entity_store()` returned `None` |
| `src/utils/schema_evolution.py` | same | superseded by `src/schemas/version_steps` |
| `src/migrations/` | same | only user of `schema_evolution` |
| `lambda_handlers/phase1_handler.py`, `phase2_handler.py` | same | no CloudFormation `Handler:` |
| `lambda_handlers/dedup_gate_handler.py` | same | removed from `cloudformation/compute.yaml` and `deploy.yml` |
| `prompts/date_summary.yaml`, `people_consolidation.yaml`, `chart_vision.yaml` | same | loaded only by archived modules |
| `tests/...` | same | tests of the archived modules only |

Two dead shell scripts went to the existing `scripts/archive/` (`setup_nfs_share.sh`,
`json_quality_report.sh`).

Left in place on purpose: `src/enrichment/source_acquisition.py` (still imported by the live
`acquisition_fetchers.py`, whose dead functions go in step 2) and
`src/extraction/bio_enrich_parallel.py` (dead only once the `people.extract_people` chain is removed, TODO "Archive step 2").

## Restore

```bash
git mv archive/src/extraction/anchor_resolve.py src/extraction/anchor_resolve.py
git mv archive/tests/test_anchor_resolve.py tests/test_anchor_resolve.py
```

Restore the module, its tests and any prompt together. Also restore what the archive removed around
it: partial test edits (see the archive commit), `scripts/.raw_writes_allowlist` rows, and for
`dedup_gate_handler` the `DedupGate*` resources in `cloudformation/compute.yaml` and `dedup-gate` in
the `deploy.yml` loop. `git log --follow` on an archived path shows its history.

## Guards

`tests/test_archive_excluded.py` fails if a live file imports from `archive`, or if the pytest, black,
ruff, coverage, vulture, pyright, Docker or lint scopes stop excluding it.
`scripts/check_unreachable_modules.py` ignores `archive/`, and now treats a Lambda handler as an entry
point only when a CloudFormation `Handler:` names it.

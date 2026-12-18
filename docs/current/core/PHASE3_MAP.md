# Phase 3: current behaviour, entity map and OpenSERP

Verified against code on 2026-11-17 (main 0dac86fa). Method: source read and grep, with
`trace_path` for caller checks. Nothing was run.

This is the single authoritative description of what Phase 3 does today. It describes CURRENT code
only: flaws, owner decisions and planned features from the Phase 3 review (started 2026-11-17) are
in [TODO.md, Phase 3 work order](../TODO.md#phase-3-work-order-dependency-grouped-2026-11-17), and sections that have entries there link to them as "Planned changes". The narrative overview is
[PHASE3_ENRICHMENT.md](PHASE3_ENRICHMENT.md). Every Grok request Phase 3 makes is listed in
[GROK_REQUESTS.md](GROK_REQUESTS.md). The SQS fan-out design is
[OPENSERP_SQS_SCALING_DESIGN.md](../dataquality/OPENSERP_SQS_SCALING_DESIGN.md). Counter definitions
are in [EXTERNAL_SOURCE_USAGE.md](../dataquality/EXTERNAL_SOURCE_USAGE.md).

Abbreviations: `P3` = `phase3_enrich_data.py`, `EP` = `ecs_entrypoint.py`, `OE` =
`src/enrichment/openserp_enrichment.py`.

Contents: 1 Step order · 2 Per-entity table · 3 OpenSERP · 4 Other enrichers · 5 Batch mode ·
6 Known gaps (moved to TODO.md).

---

## 1. Step order

Phase 3 is a whole-corpus, run-until-done, resumable job over everything under `--output-dir`
(default `output`). It is not scoped to one book, and there is no corpus-size ceiling (comment at
`P3:781`). Cost is bounded by per-record "already done" stamps and by `--max-items N` (a per-entity-type
cap). Phase 2 owns all Grokipedia and Wikipedia enrichment. Phase 3 owns every other external source.

CLI (`P3:_parse_phase3_args`, line 99): `--output-dir`, `--cache-dir` (default `cache/grok_cache`),
`--max-items`, `--no-references` (parsed and logged only, no other effect), `--people-only`,
`--log-level`, `--batch`. `--people-only` is guarded by `not args.people_only` on every step, so it
skips all of them and only writes the results file.

```mermaid
flowchart TD
  EPS["EP run_phase: secrets, credit + model preflight, patch config, ensure NAT<br/>(see §1 ECS wrapper)"] --> UP["EP _start_openserp_if_needed: scale OpenSERP to 1, find IP, patch URL + use_openserp=true<br/>(see §3.1)"]
  UP --> DL["EP _download_inputs: download steps 1-5, then _stamp_schema_versions<br/>(see §1 What EP _download_inputs does)"]
  DL --> RESET["EP _reset_openserp_searched: clear marker on people/equipment with no images or military_awards<br/>(see §3.9)"]
  RESET --> G1["1 people_groups: Grok unit facts<br/>(see §4.1)"]
  G1 --> PL["2 places: Grok hierarchy, then link_parent_places<br/>(see §4.2)"]
  PL --> GEO["geocode: Nominatim -> hill -> Grok; not a _run_step<br/>(see §4.2)"]
  GEO --> BIB["3 bibliography: alt titles, ISBN/copyright if on<br/>(see §4.3)"]
  BIB --> BRES["4 bibliography_resolve: NARA, OpenSERP, Archive.org, Gutenberg, Grok LLM<br/>(see §4.3)"]
  BRES --> MEDIA["5 in_doc_map_links, image_map_vision, map_features: always run, not gated by OpenSERP<br/>(see §4.4)"]
  MEDIA --> OS{"supplemental_material.use_openserp?<br/>(see §3)"}
  OS -- yes --> OSG["6 OpenSERP group: people, equipment, groups, places, source_sections, external_maps if enabled<br/>(see §3.2-§3.11)"]
  OSG --> NS["same function, not searches: image_person_link, link_asset_review, image_place_link, intra_corpus_links, event_provenance_stamp<br/>(see §1 step table; TODO.md, was gap 3)"]
  OS -- no --> EQ
  NS --> EQ["7 equipment_images: Grok vision, not gated by OpenSERP<br/>(see §4.5)"]
  EQ --> NOAA{"api.noaa_api_token set and output/weather exists?<br/>(see §4.6)"}
  NOAA -- yes --> W["8 noaa_weather<br/>(see §4.6)"]
  NOAA -- no --> RES
  W --> RES["batch re-run if --batch; .phase_results.json<br/>(see §5)"]
  RES --> POST["EP after S3 sync: _phase3_durable_referential_fix, provenance gate, stop OpenSERP if no demand<br/>(see §1 ECS wrapper, on success)"]
```

**From the chart:** each box names the section that describes it (GitHub does not make Mermaid boxes
clickable). The main ones: [ECS wrapper](#ecs-wrapper-eprun_phase-lines-975-1000),
[What `EP _download_inputs` does](#what-ep-_download_inputs-does) (steps 1-5),
[3. OpenSERP in detail](#3-openserp-in-detail), [4. Other enrichers](#4-other-enrichers),
[5. Batch mode](#5-batch-mode), [TODO.md, Phase 3 review](../TODO.md#phase-3-work-order-dependency-grouped-2026-11-17) (known gaps and planned changes).

Order in `P3:main()` (lines 873-960): people_groups; places and link_parent_places and geocode
(`_enrich_places_and_geocode`, line 145); bibliography; bibliography_resolve; document media; OpenSERP
group; equipment_images; noaa_weather.

| # | Step name (`source_stats` key) | What it does | Gate |
|---|---|---|---|
| 1 | `people_groups` | `enrich_all_groups`: Grok unit facts, thread pool `concurrency.max_enrichment_workers` (4 in `config.yaml`, code default 6) | not `--people-only` |
| 2 | `places`, `link_parent_places`, then `geocode` | Grok hierarchy and names, parent linking, geocoding cascade. `geocode` is recorded in `source_stats` directly (`P3:223`, `:236`), not through `_run_step` | not `--people-only` |
| 3 | `bibliography` | `enrich_bibliography`: alt-title expansion; ISBN, copyright and archive-URL checks are off in `config.yaml` | not `--people-only` |
| 4 | `bibliography_resolve` | `resolve_bibliography_dir` | not `--people-only` |
| 5 | `in_doc_map_links`, `image_map_vision`, `image_date_place`, `map_features` (D23), `map_feature_repairs` | `_run_document_media_steps` (`P3:244`) | not `--people-only`; NOT gated by `use_openserp` or `external_maps.enabled` |
| 6 | `openserp_people`, `openserp_equipment`, `openserp_groups`, `openserp_places`, `openserp_source_sections`, `openserp_external_maps`, `image_person_link`, `link_asset_review`, `image_place_link`, `intra_corpus_links`, `event_provenance_stamp` | `_run_openserp_enrichment` (`P3:269`) | not `--people-only` and `supplemental_material.use_openserp` (true in `config.yaml`). The last five are not searches (section 6, gap 3) |
| 7 | `equipment_images` | `_resolve_equipment_images`: candidates confirmed by Grok vision | not `--people-only`; not gated by `use_openserp` |
| 8 | `noaa_weather` | NOAA GHCND observations | `api.noaa_api_token` non-empty and `output/weather` exists (`P3:945`) |

`_run_step` (`P3:821`) wraps every step except geocode. It records `{enriched, status[, error]}` in
`source_stats`, logs `OBSERV phase3.step_start name=<n>` and then `OBSERV phase3.step name=<n>
enriched=<c> outcome=ok|pending warnings=<w> errors=<e> seconds=<s>` (status=warn when nothing was
enriched but errors were logged, or the step returned something other than a count), and never lets
one step abort the phase. A raising step is logged with `exc_info` and a status=error step line that
is not sent on its own: the run's failure alert names the step.

After the steps: `log_cache_stats`, the optional batch submit and re-run (section 5), `close_session`,
then `output/.phase_results.json` (`enriched`, `entity_counts` for people, people_groups, places, dates,
equipment, weather, logistics, casualties, maps, supplemental; `source_stats`; `errored_sources`),
and `write_validation_stats`. Referential-integrity repair, provenance enforcement and
`scripts.validate_phase3` run in-process only when `S3_BUCKET` is unset (`P3:1061` onward). On ECS they
run after the final sync in `EP:_phase3_durable_referential_fix` (`EP:2329`, called at `EP:2501`).

Steps that read parsed documents (in_doc_map_links, image_map_vision, image_person_link,
link_asset_review, image_place_link, intra_corpus_links) need `output/content/**/*-parsed.json`. With
none, `_load_parsed_docs` logs `OBSERV phase3.no_parsed_docs` once and each step returns 0.

### ECS wrapper (`EP:run_phase`, lines 975-1000)

1. Load secrets, `_preflight_credit_check` (also checks every configured Grok model, `EP:799`),
   `_patch_config`.
2. `_ensure_nat_if_needed` (`EP:623`): NAT for Phase 2 and 3, waits for the nat-manager to report ready.
3. `_start_openserp_if_needed` (`EP:732`, Phase 3 only).
4. `_download_inputs` (`EP:1298`, called at `EP:1005`): copies the entity records Phase 3 enriches from
   S3 to the task's local disk. See [What `EP _download_inputs` does](#what-ep-_download_inputs-does).
5. `_stamp_schema_versions()` then `_reset_openserp_searched()` (`EP:1009`). Stamping brings every
   downloaded record below its entity's schema version up to it, on local disk only (written with
   `os.replace`, not the write guard; an unreadable file is skipped without a log). While it runs it
   sets the trigger Lambda's reserved concurrency to 0 and removes the limit in a `finally`
   (`EP:3708`, `EP:3756`). Planned changes: [TODO.md, Phase 3 review](../TODO.md#phase-3-work-order-dependency-grouped-2026-11-17), "Step: EP _download_inputs".
6. Background S3 sync every `SYNC_INTERVAL` (120 s) while `phase3_enrich_data.py` runs as a subprocess.

#### What `EP _download_inputs` does

Phase 3 runs `phase3_enrich_data.py` against a local `output/` tree, not against S3 directly. Before
it starts, `_download_inputs` fills that tree from the S3 bucket, and the background sync and final
sync copy the enriched files back afterwards. One function serves every phase: it picks the download
by the phase script name (`EP:1298-1315`). For Phase 3 the steps are:

1. (The DynamoDB "shortcut" stub `_materialize_from_dynamo()` was removed 2026-11-21: S3 is the only
   entity store, so the S3 download below always runs.)
2. **Wait for the bibliography reconcile barrier.** `_download_phase3_from_s3` (`EP:1548`) first
   calls `_wait_for_reconcile_barrier` (`EP:1407`). The dedup step's full-corpus bibliography
   reconcile (`_reconcile_bibliography_full_corpus`, `EP:2883`) collapses the per-task bibliography
   shards and, when done, publishes `manifests/reconcile_complete/_all.json`. Phase 3 polls every 5 s
   for that file (or `<book>.json`) for up to `RECONCILE_BARRIER_WAIT_SECS` (default 300 s; 0 turns
   the wait off). A barrier counts as fresh when its `run_id` matches the latest reconcile run marker
   (`manifests/reconcile_complete/_run.json`) and it completed after that run started, so a reconcile
   finished by an earlier task is accepted at once. When the barrier has no valid run id, or the
   marker is missing or unreadable, it must have completed no earlier than 30 s before this task
   started (`_judge_barrier`, `EP:3016`).
   On timeout Phase 3 continues anyway (fail-open) and logs `OBSERV reconcile.barrier_timeout...`;
   the `_incomplete` variant means batches for the book are still queued, so late bibliography
   records will be missing from this run. Only the full-corpus `_all.json` barrier is ever written
   (`EP:2926`); the `<BOOK_NAME>.json` key is polled but nothing publishes it. If the reconcile itself
   fails it only logs a warning (`EP:2935`), after it has deleted the old barrier, so Phase 3 then waits
   out the full timeout. The barrier's `canonical_count` is logged, not compared with the download.
   Reference copies of the current barrier files: `docs/phase3-review/reconcile-barrier/`. Planned
   changes: [TODO.md, Phase 3 review](../TODO.md#phase-3-work-order-dependency-grouped-2026-11-17), "Step: EP _download_inputs".
3. **Download the entity records.** The directories are `_PHASE23_ENTITY_DIRS` (`EP:56-78`): people,
   people_groups, places, dates, equipment, weather, logistics, casualties, maps, images,
   supplemental, bibliography and narrative_notes.
   - **`BOOK_NAME` set (one book):** every directory is one of two kinds, and a test pins that each
     is one or the other (`tests/unit/test_phase3_scoped_download.py`):
     - **Per book** (`MANIFESTED_ENTITY_TYPES`, `src/utils/book_manifest.py:19-30`: people,
       people_groups, places, dates, equipment, weather, logistics, casualties, images; bibliography
       records are registered too, but that directory is downloaded in full): it gets the book's file
       list from `_get_book_entity_files` (`EP:1241`), which reads the per-book
       `book_manifest#<book>#<entity>` rows in DynamoDB that Phase 2 writes as it saves each record
       (`batch_parallel._register_entity`; every image writer goes through `images.register_image`,
       including the Wikipedia media of a source section). It downloads each directory's `index.json`
       and only the listed files.
     - **Shared across books** (`_PHASE3_CROSS_BOOK_DIRS`, `EP:76`: bibliography, supplemental, maps,
       narrative_notes): downloaded in full. Bibliography and supplemental records are keyed by
       citation, a map is keyed by its URL and one foldout is referenced from many chapters and books,
       and narrative notes are relocated out of the shared bibliography, so the per-book manifest
       cannot list them. The map image binaries under `output/maps/files/` are not downloaded in
       bulk (`_PHASE3_DOWNLOAD_EXCLUDE`, `EP:83`): downloading them made every task fetch the whole
       corpus's map images and then re-stage them all for the AV scan. Phase 3 reads an existing map
       image only to retry a vision check that has not decided yet, so after the records are
       downloaded `_download_pending_map_images` (`EP:1600`) fetches the binary of each map that still
       needs it (`map_common.needs_vision_image`: no `map_vision_checked_at`, and the name and URL do
       not decide map or not-map) and logs `OBSERV phase3.map_images_for_vision pending=<n>
       downloaded=<n>`.

     If the book has no manifest rows, or the DynamoDB lookup fails, the fallback reads the
     `index.json` of the per-book directories and takes every file they name, for all books, plus every
     file under `bibliography/` (`EP:1261-1285`). The run logs
     `OBSERV phase3.scoped_download book=<book> <dir>=<files> ...` with the count per directory
     (`EP:1581`), so a directory that downloads 0 files is visible.
   - **`BOOK_NAME` empty (all books):** it downloads every directory in full, except the map image
     binaries (same exclusion and the same fetch of the binaries a vision retry needs). Files already on local disk are skipped
     (`_download_s3_prefix_skip_existing`, `EP:1961`). This is the case when the
     dedup review starts Phase 3, because that launch carries no book (see
     [DEDUP_REVIEW_GATE.md](DEDUP_REVIEW_GATE.md) §5).
4. **Download the content tree for provenance.** `_download_phase3_provenance_inputs` (`EP:1510`)
   syncs `output/content/<book>/` (or all of `output/content/` when no book is set). That tree holds
   the event files, the parsed documents and the source-section records. Without it the
   `event_provenance_stamp` step finds no source sections, and the in-document map, image-to-person
   and link-review steps have no parsed documents to read. A failure here is logged as a warning and
   Phase 3 continues.
5. **Check the bibliography arrived.** `_observe_bibliography_download_coverage` (`EP:1629`) counts
   bibliography records in S3 and on local disk and logs
   `OBSERV phase3.bib_download s3=<n> local=<n> status=ok|SHORTFALL barrier=<status>`, where
   `<status>` is the barrier outcome: `seen`, `timeout`, `timeout_incomplete`, `disabled` or `unknown`.
   A `SHORTFALL` means the bibliography resolver will run on a partial set; the `barrier` value says
   whether the reconcile wait timed out.

**Uploading back.** At the end, `_final_sync` (`EP:3470`) uploads only the downloaded files the task
changed (or created): a file whose modification time still equals the one recorded at download is
skipped (`_unchanged_downloads`, `EP:262`), as the background sync and Phase 2 already did. So a
book-scoped run that downloads every shared map and bibliography record re-uploads only the ones it
touched. Two tasks that change the same shared record at the same time can still overwrite each other
(gap 28).

Every step writes through `write_json_with_lock`, and the background sync (`EP:399`, every 120 s) uploads
any changed file under `output/` and `artifacts/` as well, so changed records are uploaded twice. Files
deleted locally (for example a `not_citation` bibliography record moved to `narrative_notes/`) are not
deleted from S3, and files written outside `output/` (the map-as-source `contentrepository/map-<id>/`) are
not uploaded (Planned changes: `TODO.md` "Cross-cutting: how Phase 3 results reach the S3 JSON").

It does not read `manifest#phase2` (only Phase 2 does) and it does not download `external_maps/`, so
the external-maps step works from what is on local disk.

On a non-zero exit (`EP:1053-1069`): failure notification, final sync, NAT lease released. The Phase 3
lock is not removed (`if "phase3" not in phase_script`), and OpenSERP is not scaled down. The lock
expires by TTL after 2 h (`EP:4135`).

On success (`EP:2493` onward): remove lock; `_phase3_durable_referential_fix`; `_notify_url_review_pending`;
provenance gate (`_provenance_gate("3")`, mode from `provenance_validation.gate`, default `warn`); doc
lifecycle to done; trigger the next pending enrich book through the trigger Lambda. OpenSERP is
scaled to 0 only if no other book is pending in either queue (`EP:2537`) and `_openserp_demand_present`
(`EP:3831`) is false (section 3.1).

### Reliability and observability (all steps)

- A source that raises is logged, recorded and surfaced in `.phase_results.json` (`errored_sources`),
  which feeds the completion notification (SNS `phase2-complete`, Slack and email).
- `OBSERV` events: `phase3.step`, `phase3.batch_step`, `phase3.openserp_skipped`,
  `phase3.openserp_metrics_write_failed`, `phase3.parsed_doc_unreadable`, `phase3.parsed_docs_load`,
  `phase3.parsed_docs_scan_failed`, `phase3.no_parsed_docs`, `phase3.bib_download`, `geocode.*`,
  `openserp.*` (section 3.9), `noaa.transient`, `noaa.file_unreadable`, `weather.summary`,
  `weather.anomaly`, `bibliography.summary`, `bibliography.resolve_summary`, `bib.*`, `equipment.image_*`,
  `vision.image_blocked`.
- The `[phase3 step N/6]` log labels and the lock status text (`_update_lock_status`, DynamoDB key
  `lock#<env>-wwii-phase3-enrich`) exist only on groups (1/6, `P3:89`), geocode (3/6, `P3:161`),
  bibliography (4/6, `P3:893`), OpenSERP (5/6, `P3:272`) and NOAA (6/6, `P3:947`). They do not match the step list above.

---

## 2. Per-entity table

"Skip rule" is what makes a re-run cheap. `(none)` means Phase 3 does nothing for that entity.

| Entity | Steps | External source | Skip rule | Fields written |
|---|---|---|---|---|
| people | `openserp_people`; `image_person_link` | OpenSERP web and image search; Grok verify | 90-day `openserp_searched` (but see gap 6); portrait search only if `images` is empty; web search only if `military_awards` is empty | `images[]` `{url,title,source:"openserp"}`; `military_awards[]` `{url,title,summary,fetched_at,source:"openserp"[,Wayback fields]}`; from `image_person_link` `images[]` `{url,title=caption,source:"document:<book>"}`; `openserp_searched`, `openserp_searched_at` |
| people_groups | `enrich_all_groups` (facts); `openserp_groups` (images, web, veterans associations, unit patch) | Grok; OpenSERP | facts: skip when `enrichment_data` exists; `not_found` is retried after `enrichment.re_search_after_days` (180 in `config.yaml`, code default 90); `ambiguous` has no skip rule and is retried every run. OpenSERP: 90-day marker; name length at least 3 | `enrichment_data` with `_source:{type:"grok",query,retrieved_at}`, `enrichment_status` (`enriched`/`not_found`/`ambiguous`), `enrichment_ambiguity_reason`, `last_enrichment_search`; `images[]`, `web_results[]`, `veterans_associations[]` (max 3 per category per run), `unit_patch`; marker |
| places | `enrich_all_places`; `link_parent_place_ids`; geocode cascade; `openserp_places`; `image_place_link` | Grok; Nominatim; elevation (DEM); OpenSERP | hierarchy: only if `hierarchy.continent` or `hierarchy.country` is missing (`enrich_places.py:447`); `not_found` retried after 180 days. Geocode: skipped if it has coordinates, was already attempted, or has a non-geocodable name. OpenSERP: 90-day marker | `hierarchy`, `historical_names`, `enrichment_status`, `last_enrichment_search` (no `_source` stamp); coordinates with geocode provenance, `geocode_low_confidence`, optional `elevation_m`; `images[]`, `web_results[]`; marker |
| bibliography | `enrich_bibliography`; `resolve_bibliography_dir` | NARA, OpenSERP, Archive.org, Gutenberg, Grok | entry with `resource_urls` is `resolved` and short-circuited (`bibliography_resolver.py:180`) | `citation.alt_title`, `search_status`, `resource_urls`, `source_metadata.findings`, `archive_reference_number`; review queue `bibliography/review_queue.json` |
| maps | `in_doc_map_links`; `image_map_vision`; `map_features` + `map_feature_coordinates` (D23); `openserp_external_maps` (off) | Grok vision; OpenSERP | Map entities URL-keyed; `map_vision_checked_at` stamped once decided; `features_provenance` once the interior is read; external maps only if `external_maps.enabled` (false) | Map entities (`is_map`, footprints, links); `output/map_features/<MapID>.json` (GeoJSON) + `map_mentions` on places, people_groups, dates; `output/external_maps/` |
| images | `image_map_vision`; `image_date_place`; `image_person_link`; `image_place_link` | Grok vision; captions; sub-event paragraphs and dates | `map_check=pending_vision` images; undecided images stay pending; a stronger `date_basis` is never replaced | `map_check`, `is_map`, `date_in_image`, `PlaceID`/`DateID` with `place_basis`/`date_basis`, links to people and places |
| equipment | `openserp_equipment`; `equipment_images` | OpenSERP; Grok vision | OpenSERP: `record_scope == SPECIFIC` only, no existing `images`, 90-day marker (generic records are never searched and never stamped). `equipment_images`: stamped records skipped | `images[]` (up to 3 candidates per search call); after vision, verified images with `vision_check`, `needs_review` |
| source_section | `openserp_source_sections` | OpenSERP | needs `operation.name`; 90-day marker | `primary_sources[]` (max 5 per run) with `type`; marker |
| events, sub-events | `event_provenance_stamp` | none | already stamped | `SourceSectionID` |
| weather | `noaa_weather` | NOAA CDO | `noaa_observed` present, zero coordinates or pre-1940 date are skipped | `noaa_observed` |
| dates, logistics, casualties, supplemental | none (counted and integrity-checked only) | none | n/a | none |
| map_features | `map_features` (Grok vision: legend + 1 or 4 tile calls per map, once) then `map_feature_coordinates` (after the late geocode) | Grok vision; the places' coordinates | maps with a `depicted` verdict, legible, no `features_provenance` | `output/map_features/<MapID>.json`; `map_mentions` on the places, units and dates it names |

Moved to Phase 2 and not Phase 3 steps: people Grokipedia/Wikipedia biography, portrait and award
citations; equipment Wikipedia extract and images; people_groups Wikipedia text and images; places
Grokipedia/Wikipedia text and image. `enrich_all_people`, `enrich_all_groups_wikipedia` and
`enrich_all_equipment_wikipedia` remain defined for CLI and tests only.

---

## 3. OpenSERP in detail

### 3.1 Service lifecycle, scale up and down, NAT

OpenSERP is the Go service in the git submodule `openserp/` (`.gitmodules`), driving headless Chromium
across several search engines. The pipeline calls it over HTTP on port 7001.

- **Resources** (`cloudformation/compute.yaml`): ECS service `{env}-wwii-openserp` (`OpenSerpService`,
  line 1554), `DesiredCount: 0`, capacity strategy Fargate Spot weight 4 and Fargate weight 1. Task
  definition 512 CPU and 1024 MiB, command `serve --host 0.0.0.0 --port 7001`, health check
  `wget http://localhost:7001/health` with a 60 s start period (line 1521). Security group
  `OpenSerpSG` (`network.yaml:167`) accepts 7001 from `LambdaSG`, which both the Lambdas and the phase
  tasks use. No load balancer exists in any template. The comment "Internal ALB for OpenSERP"
  (`compute.yaml:1553`) is stale, and the pipeline reaches the task by private IP.
- **Scale up** (`EP:_start_openserp_if_needed`, line 719, Phase 3 only): if `runningCount > 0` it only
  discovers the IP; if `desiredCount` is 0 it sets 1; if desired is already 1 but nothing runs it
  forces a new deployment. It polls `_get_openserp_alb_dns` (`EP:519`; despite the name it reads the
  running task's `privateIPv4Address`) every 10 s, 72 tries (12 min). On success `_patch_openserp_url`
  (`EP:786`) writes `external_maps.openserp_url = http://<ip>:7001` and
  `supplemental_material.use_openserp = true` into `/app/config.yaml`. The service is started whether
  or not `use_openserp` is set.
- **Start failure**: a timeout or an exception only logs a warning (`EP:781-783`). `_patch_openserp_url`
  is not called, so `use_openserp` keeps its `config.yaml` value (true), and `external_maps.openserp_url`
  is not in `config.yaml`, so the code default `http://localhost:7001` applies, which does not exist in
  the Phase 3 task. See gap 1.
- **NAT**: `_ensure_nat_if_needed` (`EP:623`) runs for Phases 2 and 3, invokes the nat-manager Lambda
  and retries up to `NAT_READY_MAX_ATTEMPTS` (6) until it reports ready. Phases do not tear NAT down.
  The task also holds a NAT lease (`_acquire_nat_lease`).
- **Scale down at phase end**: `_stop_openserp_if_running` (`EP:3875`) sets `desiredCount=0` unless
  `_openserp_demand_present` (`EP:3831`) is true. Demand means any Phase 2 or Phase 3 lock held
  (any book) or any other running or pending Phase 2 or Phase 3 task (this task is excluded by
  `ECS_TASK_ID`). Any lookup error keeps OpenSERP up. After Phase 3 success it is also skipped when
  another book is pending (`EP:2537-2539`).
- **Backstops**: `openserp_manager` Lambda on `{env}-wwii-openserp-idle-monitor` (every 10 min,
  `events.yaml:267`) scales the service to 0 and tears NAT down after `IDLE_MINUTES` (30) with no
  pipeline tasks, and force-tears down if NAT is older than 2 h with no pipeline task and no lock. It
  filters tasks with `"openserp" not in t` on task ARNs (`openserp_manager.py:31`, `:81`), and ARNs
  (`.../task/<cluster>/<taskId>`) never contain "openserp", so OpenSERP's own task counts as pipeline
  work (gap 11; `nat_manager.py:125-137` already fixed this by matching the task group).
  `idle_backstop_reaper` (hourly) forces the service to 0 after two consecutive no-progress
  observations with NAT up, no lock or lease and no growth in `output/` objects, then alerts through
  `phase2-complete`.

### 3.2 Query construction

Queries come from `search_queries/*.yaml` through `render_search_queries`; `OE._render_queries`
(line 283) squeezes whitespace and drops unfilled `{placeholders}`.

| Driver | File and category (count) | Variables |
|---|---|---|
| people | `people.yaml`: `portrait_images` (2), `web_results` (2). `academic_sources` (3) is only used by the unwired `search_academic_sources` | `{name}`, `{facts}` = first unit, rank, nationality (`OE:1310`) |
| equipment | `equipment.yaml`: `images` (3); stops at 3 verified images | `{name}` (`common_name`), `{identifier}` (`technical_identifier`), `{facts}` = category, `country_of_origin`, `{year}` |
| groups | `people_groups.yaml`: `images` (3), `web_results` (2), `veterans_association` (3), then 2 insignia/patch queries re-run for the patch | `{name}`, `{nationality}` |
| places | `places.yaml`: `images` (2), `sources` (2), per name variant | `{name}` = each of `current_name`, `name`, `aliases`, `historical_names[].name` (`OE:1983`) |
| source_section | `events.yaml`: `primary_sources` (3), plus `"<alias>" témoignage` and `"<alias>" Zeitzeuge` for the first two operation aliases (`OE:1174`) | `{event_name}` = `operation.name` |
| bibliography resolver | `bibliography.yaml`: `openserp` (6), `gutenberg` (1), `archive_org` (1) | `{title}`, `{author}` |

Every query costs at least the 5 s sleep, so the minimum time per entity is 5 s times its query count.

### 3.3 The `/mega/search` request (`OE._search_openserp`, line 350)

`GET {openserp_url}/mega/search?text=<q>&limit=5&mode=any`, through
`fetch_provenance.recorded_fetch("openserp", ..., TEXTUAL)`. The Go server serves `/mega/search`,
`/mega/image`, `/mega/engines` and per-engine `/<engine>/search` (`openserp/core/server.go:207-235`).
Without an `engines` parameter it uses every configured engine (`resolveEngines`, `server.go:1232`).
`mode` is `fast`, `any` or `balanced` (`server.go:1154`); the pipeline sends `any`. `limit` is the
literal 5. `openserp.results_per_query` (10 in `config.yaml`) is read by no code. The server's
`MegaTimeout` default is 90 s (`server.go:124`), longer than the client timeout of 60 s.

The response may be a list or `{"results": [...]}`; each hit becomes `{url, title, description=snippet}`.

Other callers use different parameters:

| Caller | Request | Timeout | Notes |
|---|---|---|---|
| `bibliography_resolver._run_openserp_queries` (`:977`) | `GET /mega/search` with `engines=google,bing,duckduckgo`, `limit=5`, `mode=any` | 15 s | fixed 5 s sleep, at most 5 verifications per citation |
| `openserp_maps.search_with_openserp` (`:276`) | `./tools/search_maps` subprocess; the `/mega/search` URL is only logged | 120 s | `tools/` is not copied into the image (gap 13) |
| health probe | `GET /health` | 3 s, single try | before every driver |

### 3.4 Rate limit, timeout and circuit breaker

- Each search sleeps `openserp.rate_limit_seconds` (5) first and uses `openserp.request_timeout_seconds`
  (60). Searches are serial (`OE:363-372`).
- The breaker (`OE:24-67`) counts consecutive failures. A failure is: an exception, a non-200 status,
  an empty body, or an empty result list (`OE:385-413`). Any non-empty result resets the count. The
  threshold is 5 (`_CIRCUIT_BREAKER_THRESHOLD`). Once open, `_search_openserp` returns `[]` with
  `OpenSERP circuit breaker SKIP` and no request, and it increments `breaker_opened` on opening.
  Five legitimately empty queries in a row open it.
- `reset_circuit()` runs at the start of every inline driver (`_reset_and_check_reachable`, `OE:1428`),
  so the breaker lasts at most one entity type. The SQS worker resets it after its outage pause (section 3.12).
- `_reset_and_check_reachable` also probes `/health`. If it fails, the driver logs
  `OpenSERP not reachable at ... - skipping` and returns 0. This sets no metric and raises no alert.

### 3.5 Filtering

- Site denylist: results on a host in the persistent exclusion list (`url_registry.is_domain_excluded`,
  DynamoDB `excludedomain#<host>`) are dropped (`OE:321`, `OBSERV openserp.site_excluded`). Fail-open. With
  no DynamoDB table (`aws.enabled` false) nothing is excluded.
- People: `_skip_result` drops award-site domains (`award_registry.is_award_domain`) and `ibiblio.org`
  (`OE:1285`); `_name_initial_matches` (`OE:897`) needs the surname and a word starting with the first
  initial in the title.
- Groups: `_group_name_matches` (`OE:1749`) needs any token longer than 2 characters from the unit name in the title.
- Places and equipment: no title pre-filter, so every hit (up to 5 per query) reaches Grok.
- Equipment: only `record_scope == SPECIFIC` records (`equipment_images.record_scope`, which may itself
  make a Grok disambiguation request); generic, unresolved and undecided records are skipped before any
  search and are not stamped.

### 3.6 Grok verification and caching

`OE._verify_result` (`OE:417`) asks one Grok YES/NO question per result (temperature 0, cache type
`openserp_verify`) from the title, snippet and URL against a context string. Fail-closed: no client, or
any Grok error, returns False and caches nothing.

Caches, in lookup order:

| Cache | Key | TTL | Source |
|---|---|---|---|
| `search_cache` source `openserp_verify` | `context[:50]|title[:50]|url[:60]` | **30 days for YES and for NO** | `search_cache.py:17,77` |
| Grok response cache, cache type `openserp_verify` | hash of prompt, temperature, model, system prompt | `aws.cache_ttl_days` (90) in DynamoDB | `grok_client.py:1531` |
| `search_cache` source `openserp_url_verdict` | the URL | 90 days (`_URL_FETCH_RETENTION_DAYS`, `OE:650`) | `OE:763-790` |
| Grok response cache, cache type `openserp_page_verdict` | hash of prompt (page text), temperature, model | `aws.cache_ttl_days` (90) in DynamoDB | `grok_client` (the summary is also stored inside the URL verdict) |

`cache_result` stores any truthy string with the positive TTL and only `None` or `""` with the 7-day
negative TTL (`search_cache.py:77-80`). `_verify_result` stores the literal string `"NO"`, which is
truthy, so a NO verdict lives 30 days, not 7. The Grok response cache then keeps the same answer for
the same prompt for up to 90 days, so a repeat costs no API call.

Weakened keys (2026-11-24: `_apply_verified_images` is gone; people photos are now vision-checked
by `find_entity_photos`): `_apply_verified_images` for people (`OE:1235`) passed no snippet or URL, so people
image verdicts are keyed and judged on title and context only. The truncation to 50, 50 and 60
characters can collide.

### 3.7 `process_positive_url` (`OE:808`)

Used for every textual result: people web hits, group `web_results` and `veterans_association`, place
`sources`, source-section primary sources.

1. `openserp_url_verdict` lookup. `REJECT` returns None. A stored summary is returned as a result with
   no fetch.
2. `_verify_result`. A NO caches `REJECT` for 90 days.
3. `_summarize_url_page` (`OE:696`): `url_fetch.fetch` (shared URL registry go/no-go, SSRF-safe per-hop
   redirects, per-domain politeness, live then Wayback fallback). `SKIP` and `DEFERRED` return a
   sentinel that is not cached. `DEAD`, `BLOCKED_NO_ARCHIVE` and `RATE_LIMITED` return None. Otherwise
   the page text (`_page_text`: boilerplate stripped, tags removed, first 6000 characters, fenced as
   data) goes to Grok in ONE JSON request (`openserp_page_verdict`, request-bound, temperature 0.0):
   is the page about the entity, and a 1-2 sentence summary. Then
   `url_registry.finalize_searched(..., source="openserp")`, relevant only on a YES.
4. Page NO: not queued, `pages_not_about` counted, no `REJECT` cached (the page was fetched; the
   registry already records it as looked at). No clear verdict after one re-ask: `summarize_failed`,
   retried next run. Fetch gave no content: `REJECT` cached for 90 days. YES: summary cached,
   `pages_about` and `urls_fetched` counted, and the record is
   `{url (always the original), title, summary, fetched_at (epoch), source:"openserp"}`. When Wayback
   supplied the content it adds `retrieved_from:"wayback"`, `archived_url`, `wayback_capture_timestamp`,
   `archive_capture_date` (ISO) and `retrieved_at`.

Image results are verify-only: the search-result URL is stored as is, with no fetch and no vision check.
For equipment, `equipment_images` later runs a vision check. For people, groups (except the unit patch)
and places there is none.

Planned change: confirmed finds go to the URL-review queue and, on approval, to Phase 0 (`TODO.md` "Step: OpenSERP group").

### 3.8 Fields written and provenance

| Entity | Field | Cap per run | Item |
|---|---|---|---|
| people | `images[]` | `openserp.max_images_per_entity` (3 in `config.yaml`, code default 1) | `{url,title,source:"openserp"}` |
| people | `military_awards[]` | `max_web_results_per_entity` (3; code default 5) | process_positive_url record (`OE:1247`). The field holds web pages of any kind, not only awards, and shares the field with Phase 2 award citations |
| equipment | `images[]` | 3 per search call, only if empty | `{url,title,source}` |
| groups | `images[]`, `web_results[]`, `veterans_associations[]` | 3 each | image or process_positive_url record |
| groups | `unit_patch` | one, only if absent and the record has a `GroupID` | Grok vision (`unit_patch_vision`) picks the largest confirmed shoulder patch, stored through the artifact store (`unit_patch.acquire_unit_patch`) |
| places | `images[]` (verify-only), `web_results[]` | none | as above |
| source_section | `primary_sources[]` | 5 | process_positive_url record plus `type` from `_classify_source` |

Provenance: every search is recorded as a fetch event (`recorded_fetch`; DynamoDB key
`fetchevent#<id>` in AWS, `output/_fetch_events/openserp.jsonl` locally). Textual items carry `url`,
`fetched_at` and, when relevant, the Wayback fields. Image items carry only `url`, `title` and
`source`. They store no query, engine or verifier verdict, and the fetch event is not linked to the item.

### 3.9 The 90-day marker, what sets it and what resets it

- `_openserp_recently_searched` (`OE:1407`): true when `openserp_searched` is set and
  `openserp_searched_at` is under `90 * 86400` s old (hard-coded, independent of
  `enrichment.re_search_after_days`).
- `_mark_openserp_searched` (`OE:1418`) sets both fields. Every inline driver calls it after trying an
  entity, **found or not, and whether or not the breaker was open or Grok failed**. A refused write
  (`write_json_with_lock` returns False) leaves the entity out of `entities_enriched`; equipment and
  source sections also count `write_failed` and log `OBSERV openserp.*_write_failed`, while people, groups
  and places do not.
- `EP._reset_openserp_searched` (`EP:3583`) runs at every Phase 3 task start. In `/app/output/people` and
  `/app/output/equipment` it deletes `openserp_searched` (not `openserp_searched_at`) from any record
  with the marker and neither `images` nor `military_awards`, writing with `write_text`. Those records
  are searched again on every run. Groups, places and source sections are not reset.

### 3.10 Metrics, OBSERV events and alerts

`reset_metrics()` at group start; `write_metrics(out)` at the end writes
`output/metrics/openserp_metrics.json` (synced to S3 with `output/`) and logs `OpenSERP metrics: ...` plus
`OBSERV openserp.summary` (eligible, searched, enriched, skipped_no_name, queries, results, zero,
verify_yes, verify_no, breaker_opened, items_added, hit and search permille). Counters
(`OE:91`): `entities_eligible`, `entities_searched`, `entities_enriched`, `entities_skipped_no_name`,
`queries_issued`, `results_returned`, `zero_result_queries`, `verify_yes`, `verify_no`, `breaker_opened`,
`urls_fetched`, `items_added`, `write_failed`, `records_unreadable`. `results_site_excluded` is
incremented but is not in `_METRIC_KEYS`, so it is neither listed nor reset.

`OBSERV openserp.anomaly` warnings (`OE:246`), each independent: breaker opened; searched > 0 and
enriched == 0; searched below 50% of eligible; 50% or more of candidates skipped for a missing or short
name. Other events: `openserp.site_excluded`, `openserp.equipment_unreadable`,
`openserp.equipment_write_failed`, `openserp.source_section_write_failed`, `openserp.source_sections`,
`openserp.source_sections_none`, `phase3.openserp_skipped`.

`enrich_places_with_openserp` never calls `_record_eligible()`, so places are in `entities_searched`
but not in `entities_eligible`, and the starvation ratio is blind to them. `.phase_results.json` carries
`source_stats` and `errored_sources`; the metrics snapshot is not embedded in it. There is no alert for
"OpenSERP never reachable" (gap 1).

### 3.11 Inline path (live)

`_run_openserp_enrichment` runs serially, one entity at a time, in the order in section 1 row 6. If the
import or `reset_metrics` fails it logs `OBSERV phase3.openserp_skipped` and returns 0, which also skips
the five non-search steps. People run two passes: collect candidates for every eligible person (all
searches), then verify and write. The other drivers search, stamp and write per entity.
`--max-items` caps candidates for people and enriched records for the others, so entities that yield
nothing do not count against it.

| Driver | Function (`OE`) | Eligibility |
|---|---|---|
| people | `enrich_people_with_openserp` (1459) | usable name, not recently searched |
| equipment | `enrich_equipment_with_openserp` (1535) | SPECIFIC scope, usable name (`common_name` or `name`), not recently searched, no `images` |
| groups | `enrich_groups_with_openserp` (1808) | `group_name` of 3+ characters |
| places | `enrich_places_with_openserp` (2004) | at least one name variant |
| source_section | `enrich_source_sections_with_openserp` (1641), takes the output root and reads `content/*/source_section/*.json` and legacy `source_section/*.json` (`source_sections.SECTION_GLOBS`) | `operation.name` present |

### 3.12 SQS path (D22, 2026-11-29: search-only workers)

Components: queue `{env}-wwii-openserp-work` (visibility 900 s, 14-day retention, long poll 20 s, DLQ after 5
receives, alarm on the DLQ in `events.yaml`), `phase3_enqueue_openserp.py` (the fill), `openserp_worker.py`
(consumer), ECS service `{env}-wwii-openserp-worker` (`OpenSerpWorkerPoolSize`, default 0; 1024 CPU, 2048 MiB; the
worker plus its own OpenSERP sidecar at `localhost:7001`), the `openserp-worker-autoscaler` Lambda and one row per
book in the api-cache table (`src/utils/openserp_drain.py`: filling -> draining -> drained -> done).

- Fill (`_run_openserp_enrichment` -> `phase3_enqueue_openserp.decide`, once per run, batch runs with
  `openserp.workers_enabled` and `OPENSERP_WORK_QUEUE_URL`): for every record of `people`, `equipment`,
  `people_groups`, `places` and the source sections (`iter_section_files`), `openserp_plan.plan` lists the
  searches its OpenSERP step will send (same query builders and gates: recently searched, ULID, usable name,
  photo room, equipment scope, unit patch, paging cursor). One message per entity (`schema: 2`, at most 100
  searches). The run skips its five OpenSERP entity steps (the map steps still run) and exits 75 with
  `pending_drain`; `ecs_entrypoint._leave_phase3_for_workers` syncs, gives the attempt back, frees the lock and
  the NAT lease. While it waits the whole group is skipped (the map steps run with the entity steps in the
  resumed run). Nothing to search, workers off or a failed send: the steps run now.
- Worker (own task role `OpenSerpWorkerTaskRole`; switches its config to the api-cache table at start):
  long-polls one message at a time (heartbeat every VT/3, 45 min cap), validates every search (types, lengths,
  the configured results per query and page offsets), sends each through `prefetch_search` (the cached answer,
  unfiltered; Phase 3 applies link safety and the site exclusions), and deletes the message. No Grok request, no
  record write, no paging commit. All searches failed with OpenSERP down, or the breaker opened: the message is
  re-queued delayed (`_requeue`, capped at 24 h of deferrals); failed searches with OpenSERP up are left to Phase 3. Exits after 5 empty polls.
- Autoscaler (every `WorkerAutoscalerIntervalMinutes`): scales on `visible + in-flight` as before; for each book
  on the `openserp_drain_active` list with a draining fill it records the queue length (`visible + in-flight +
  delayed`; shorter = progress), claims the fill drained after 10 minutes empty and invokes the trigger
  (`openserp-drained`, the book) to launch it. The trigger holds a book while its fill is filling (15 min) or
  draining with progress in the last 6 h (`_phase3_waits_for_workers`). Without progress for 6 h: one alert a day
  (at most 3 books a tick), and the book's next run sends the searches itself.
- Resumed run: the OpenSERP steps find the planned searches in the cache, Grok judges the results in the batched
  rounds, and the run's clean end closes the fill (`phase3_enqueue_openserp.close`). A drained fill serves the
  resumed run and its batch rounds for up to 3 days; a later run fills again with only what the cache lacks.
- `lambda_handlers/phase2_handler.py` (S3-event per-entity enrichment) is not referenced by any
  template or script; `phase3_handler.py` was deleted (task 1.2f, 2026-11-20).

---

## 4. Other enrichers

### 4.1 People groups (`enrich_groups.py`)

One Grok `extract_json` per group (`group_enrichment`, `enrich_groups.py:260`) with a disambiguated query
(`_build_enrichment_query`: nickname-resolved plus `(Country)`). Before it, `_maybe_source_recheck`
(env `GROUP_SOURCE_RECHECK`, default true) makes one more request that gap-fills missing nationality or
parent from retained source text. `_enrichment_agrees` rejects an answer that contradicts the known
nationality or echelon: the record gets `enrichment_status: ambiguous` and nothing is promoted. A
transient error leaves the record unstamped so the next run retries. Facts are written with
`_source: {type:"grok", query, retrieved_at}` and no URL (gap 16). `diff_enrichment` skips a rewrite when
the facts are unchanged.

### 4.2 Places and the geocoding cascade (`enrich_places.py`, `places_grok_geocode.py`)

Hierarchy: one Grok `extract_json` per place (`place_enrichment`, `enrich_places.py:459`) for continent,
country, region and historical names. A transient error raises so the record is not stamped `not_found`.
Phase 3 makes no Wikipedia call here.

Geocoding (`geocode_places_dir` with `cascade_geocoder`, `places_grok_geocode.py:788`): Nominatim (no Grok,
at most 1 request per second, disk cache `<cache-dir>/geocode/nominatim`), then the hill geocoder (Grok and
an elevation check, `hill_geocode.py`), then `geocode_place` (Grok). The first result with `found` and
`confidence > 0.5` (`MIN_GEOCODE_CONFIDENCE`, line 44) wins. Otherwise the best result is stored as
`geocode_low_confidence`, and a transient failure is preferred over a genuine miss so an outage is retried.
A place is attempted only if `places_geo.is_geocodable_name` is true, it needs coordinates, it was not
already attempted, and its name is not a known person's name. `--max-items` caps attempts.
`places.capture_elevation` (default false) also stores `elevation_m`. `situational_geocode.py` is not in the
cascade. OBSERV: `geocode.summary`, `geocode.anomaly` (0 geocoded, or errors at least half of attempts),
`geocode.file_unreadable`, `geocode.person_crosscheck_*`. `source_stats["geocode"]` is `error` when any lookup errored.

### 4.3 Bibliography (`supplemental_advanced.py`, `bibliography_resolver.py`)

`enrich_bibliography`: per file, `_enrich_alt_title` (Grok expands citation shorthand), and, only if enabled
(all false in `config.yaml`), `extract_isbn`, `determine_copyright_status`, `verify_archive_urls`.

`resolve_bibliography_dir`, per entry (`resolve_bibliography_entry`, `:171`): has `resource_urls` ->
local holdings -> not-a-citation guard -> green-book bibliographical note -> resolver chosen by
`document_type` (`_pick_resolver`, `:286`). A record that fails the deterministic not-a-citation guard
(`_looks_like_citation`; 534 of the 2,035 USA-E-XChannel records on 2026-11-17) is never searched: it
is moved to `output/narrative_notes/` and its bibliography file and S3 object are archived
(`_relocate_narrative_note`). Phase 2 does not consult `narrative_notes`, so a Phase 2 re-run recreates
it and the next Phase 3 moves it again.

- One search order per kind of citation (owner 2026-11-25, D13; `bibliography_resolver._SEARCH_ORDER`,
  `_search_in_order`). A copy we hold wins first (`_apply_local_holding`). Each source is asked once (the
  best title: `alt_title`, else the title, else the verbatim) and every verified copy is kept for review:
  - archival records (archive types, or untyped but NARA-searchable): the record group first
    (`_identify_record_group`, deterministic, `config/nara_record_groups.yaml`: `record_group`, the
    reference, and the address NARA's own index gives), then NARA catalog, Archive.org, OpenSERP;
  - books (book types, and untyped citations that are not archival: mostly published works):
    Archive.org, Gutenberg (skipped when the copyright rule says in copyright), OpenSERP;
  - articles: Archive.org, OpenSERP;
  - then, only if none found a copy, the Grok "LLM search" (content-verified).
- Every Archive.org / Gutenberg / OpenSERP find is checked against its page (D14, `_content_checked` ->
  `_page_verdict`: an SSRF-safe fetch; Grok reads the page's title and description first, then its
  body text, fenced as untrusted data). A mismatch drops the find; a fetch or Grok failure drops it
  and marks the record `backend_down` (searched again, never a not-found). NARA finds are their catalog
  record (title + series check, scan vision check). An Archive.org find carries its item metadata
  (PDF link, page count) onto the review item.
- A bookseller (Amazon) listing is searched only when no source found a copy (D13-Q3).
- No book data (ISBN, edition) is taken from bookseller pages, and a bookseller listing that passes
  verification is stored like any other finding. `amazon.com` was removed from
  `config/domain_blacklist.yaml` on 2026-11-17 (owner: Amazon wanted for affiliate links); the resolver
  never read that list.
- Verification: every candidate is Grok-verified (`bibliography_verify`), one synchronous request per
  candidate (not batched). NARA hits are checked on the catalog title and series context
  (`_verify_nara_match`); Archive.org, Gutenberg and OpenSERP hits on the archive and generic paths on
  the result title and URL only (`_verify_openserp_match` via `_collect_verified_candidates`, which
  accepts candidates unverified when there is no Grok client); the LLM search and the book and article
  paths fetch the page and check its content (`_verify_url_content`). `_verify_nara_match`,
  `_verify_openserp_match` and `_verify_url_content` fail closed. `_verify_match` accepts when there is no
  Grok client or when a title-only check errors (`:1915-1960`), then fetches and checks a URL's page
  through `_verify_url_content`.
- `_search_openserp_archive` (`:914`): negative-cached for 7 days only if at least one query returned 200
  (a 503 while the service scales up is not cached). A connection error sets the module flag
  `_openserp_down` for the rest of the process, and later entries are tagged `backend_down` instead of
  `not_found`.
- Planned changes (search order, content verification, batched verify, finding kinds, book and
  article paths, Amazon affiliate and BookFinder links): [TODO.md, Phase 3 review](../TODO.md#phase-3-work-order-dependency-grouped-2026-11-17), "Step: bibliography_resolve".
- Unresolved citations go to `bibliography/review_queue.json`. `_bibliography_resolve_config` (`P3:680`)
  supplies `nara_api_key`, `search_gutenberg`, `search_archive_org`, `llm_search` (default true),
  `use_openserp` (same flag) and `openserp_url`.

### 4.4 Document media (`_run_document_media_steps`)

- `in_doc_map_links`: always persists the parsed documents' `maps[]` as Map entities (URL-keyed, footprints
  accumulate, image download per `external_maps.download`) and runs a Tier-3 Grok vision backstop
  (`map_common.maybe_vision_classify_map`) once for ambiguous images that have a local file. Only when
  `external_maps.recycle_in_doc_maps` (true in `config.yaml`) and `follow_in_doc_links` (default true) is
  set does it also fetch each map and run a place-relevance vision request (`in_doc_map_vision`), up to
  `max_recycled_per_doc` (50), to feed the map back as a source document.
- `image_map_vision`: Phase 2 marks images on non-ibiblio hosts `map_check=pending_vision`. Here Grok
  vision decides map or not; a map becomes a Map entity linked both ways. An undecided image stays pending
  and one alert covers the leftovers. A failed vision CALL (no answer) is not an attempt
  (`map_vision_call_failures`, at 5 runs the image goes to a person); an image handed to a person
  although Grok never answered for it is given back to vision once (`map_vision_released_at`). The
  same request asks for a date WRITTEN in the image, kept verbatim as `date_in_image`.
- `image_date_place` (no Grok, owner 2026-12-16): fills each document image's place and the date of
  the ACTION it illustrates (not when the photo was taken: `dateCreated`). Date order, recorded in
  `date_basis`: caption (names a sub-event date, or D-Day / D plus N / H Hour resolved by the book's own
  date mention with those words) > image_text (`date_in_image`) > nearby_text (the dated paragraph of
  the sub-event closest to the figure) > sub_event_range > event_range; the Date entity is linked
  (`DateID`) with `date_source_text` and `date_paragraph`. The place is the one the caption names
  among its sub-event's places (accents folded, aliases, the most specific, the lead sentence), else
  the sub-event's only place (`place_basis`).
- `map_features` (D23, Grok vision) reads what is DRAWN on a legible map: places, unit positions,
  lines, areas, as GeoJSON in `output/map_features/<MapID>.json`, linked to places, people_groups
  and dates (each linked record gets a `map_mentions` entry for the feature). A unit label is
  military map notation, so `map_unit_label.parse_unit_label` takes it apart before the unit is
  looked up: "XX 4" is the 4th Division, "XXX 8" VIII Corps, "K 116" / "G/327" Company K of the
  116th / Company G of the 327th, "Elms 507th Col Millett" elements of the 507th with commander
  Col Millett, "TF 175th Inf" a task force of the 175th Infantry, "Lehr (-)" Panzer Lehr minus
  detachments, "505 Prcht" the 505th Parachute Infantry. The unit resolver gets the DESIGNATION
  (the raw label only as a fallback); a group is created only from a parsed designation (owner
  2026-12-01: a unit new to us is created) and never from a label that names only a person. The
  feature keeps `sub_unit` and `commander` (as printed); `PersonID` is set when ONE person record's
  surname fits (`map_person_match`: rank, then the book), and that person gets the feature in
  `map_mentions` (people 2.38). A label that does not read cleanly (two numbers, an unknown
  abbreviation, a list) has no designation: it is tried by its raw label, and no group is made.
- `map_feature_repairs` (no Grok, idempotent, runs on every Phase 3 right after `map_features`;
  also `repair_map_features(out)` on any output dir): (1) provenance: each Map `references[]` item
  ("paragraph 45", which restarts in every chapter) is found in the book's parsed chapters, by the
  paragraph number and the first 60 characters of its text, and gets `chapter`, `EventID`,
  `Event_Name`, `Sub_eventID`, `Sub_event_Name`, `page_number`; the Map record's empty EventID /
  Sub_eventID are filled when every resolved reference agrees on one (the EventID alone when they
  agree only on the event); a features file is stamped with `book` and `BookID`. (2) units: a unit
  feature whose group only maps show (no event mention) and whose parsed designation is an existing
  group with event mentions is repointed to it and the map-only group is folded into the real one
  (`dedup.merge.merge_generic`: merge pointer kept, `map_mentions` unioned, the old label kept as
  an alias), only when every feature naming it resolves to that one group and its record names
  nothing else. A label that names only a commander takes the person and no group. What cannot be
  resolved stays and is counted: one warning with a sample, "review these map-only groups in the
  Dedup Review UI". (3) people: each resolved commander gets its `map_mentions`; a commander needs
  the rank or the map's book to corroborate the surname, and the symbol's side to fit his.
  Owner rule (2026-12-16): a unit shown on a map is recorded on its people_groups record as a
  `map_mention` (the map and the symbol), never as a second record: a label is matched to an
  existing group first, and only when no existing group matches is a new group created (from a
  label that reads as a unit designation; bare numbers/letters, lone arm or echelon words and
  over-long labels never create one). "Fold" = merging a map-only duplicate made earlier into the
  real group (map mentions moved, ids repointed, merge pointer kept, the map-only record deleted).
  Owner rule: EVERY map is linked to its sub-events. The Map record takes an EventID / Sub_eventID
  only when EVERY reference resolves and agrees (a stored one that disagrees is corrected). Counters
  `maps_fully_linked`, `maps_not_linked`, `maps_no_references`, `references_no_text`,
  `references_unresolved`, `references_no_event`, `references_no_sub_event` (no sub-event holds the
  paragraph, or more than one does: none or ambiguous), `references_out_of_scope`, `maps_book_unknown`;
  ONE warning `maps_not_linked` gives the totals, and every unlinked map id is in
  `output/metrics/map_link_report-<book>.json` (write-only, one per book, uploaded by the Phase 2/3 final sync
  (`metrics` dir) and on a `map_not_linked` line. A map's book is the FIRST book it
  claims (its references', then where it was found, then the features file's) that has an
  `output/content/<book>` folder. In a book-scoped run only the references of that book are
  resolved. A book is used only when it is a
  safe slug with an `output/content/<book>` folder. The fold of map-only groups is REPORT-ONLY
  unless `maps.repair_fold_apply: true` (config): the plan is logged as `fold_plan` lines (old id
  -> target id -> label, plus `discards`: the keys the fold would not carry over). A group is folded
  only when it holds nothing beyond `FOLDABLE_KEYS` (ids, names, aliases, map mentions, record
  metadata, and the two lookup stamps `wikipedia_checked_at` and `grokipedia_url`: both are made
  from the group's raw label alone, so they describe nothing the real unit lacks; any other key
  with a value, such as a description or a human edit, leaves the group for review), and no human marked the pair "not duplicates"; the features files are
  written first and the group deleted last, so a rerun after a crash converges. A group is not
  folded when a features file naming it could not be written, when any features file was
  unreadable (`features_unreadable`), or when its record gained data since the scan. Report-only
  still WRITES the provenance, `sub_unit` / `commander` / `PersonID` (a stored PersonID the
  resolver no longer returns is cleared: `features_person_cleared`, and his mention is dropped),
  person `map_mentions` and the repoints that follow a merge pointer; only the merge, delete and
  release are withheld. `BOOK_NAME` scopes the repair to that book's maps, features and groups:
  in a scoped run a fold target or commander that lives in another book is not found
  (conservative: the unit stays a separate map-only group). Symbol affiliation (friendly / hostile)
  is relative to the map's MAKER, so on a map made by the enemy a unit's side reads the other
  way: `_fits_side` can then miss (the unit or commander is not linked) but never links the wrong
  side. A group left empty because its features are
  the commander's alone keeps its record (a delete needs a merge pointer) and is listed apart; the
  "left", `maps_not_linked` and `fold_plan_not_applied` warnings are not repeated while their set is
  unchanged: the shared cache table holds one `alert_window` claim per book + alert + fingerprint of
  the set (`map_repair#<book>#<alert>#<fingerprint>`, 30 days), so a fresh task does not warn
  again; a local run (no table) warns once per run.
- Map coordinates (`map_features`, `map_feature_coordinates`): a feature's geometry is GeoJSON
  [longitude, latitude] taken from the gazetteer, never measured from the image. A place feature is
  its place's coordinates; a unit sits at its anchor place; a line, route or movement runs through
  its anchor places in order; an area is a polygon through three or more. They are APPROXIMATE (the
  place's point, not where the symbol is drawn), `coordinate_source` says which
  (`placeid_gazetteer`, `anchor_place`, or `none`: no pixel position exists). A place with no
  lat/lon leaves the geometry null: a geocoding gap, filled by `map_feature_coordinates` after the
  geocoder has run. Georeferencing the image (pixel to lat/lon) is future work (`TODO.md`).
- Non-search steps inside the OpenSERP function (they sit in section 3.11's function): `image_person_link`
  (`images.link_people`, caption-driven; makes no Grok request, because it calls
  `ImageCaptioner.caption(None, ...)`), `link_asset_review` (`links.review_external`, relevancy gate,
  queues survivors for human review, nothing is auto-ingested), `image_place_link` (`images.link_places`),
  `intra_corpus_links` (`links.intra_corpus`), and `event_provenance_stamp` (always, writes `SourceSectionID`
  on events and sub-events). All default on and are fail-safe.

Planned change: map vision results are written to the Map, Place, Date and PeopleGroup JSON through the existing entity writers, replacing the map-as-source recycle (`TODO.md` "Step: in_doc_map_links, image_map_vision").

### 4.5 Equipment images (`equipment_images.py`)

Candidates for SPECIFIC equipment come from the qualified Wikipedia article and from the OpenSERP
candidates, and each needs a Grok vision verdict (`vision_verification`), up to `equipment.images_per_record`
(3). Three undecided answers mark `needs_review` and stop calls; five failed downloads do the same.
Generic records are cleaned. See [EQUIPMENT_MEDIA_INTEGRATION.md](../features/equipment/EQUIPMENT_MEDIA_INTEGRATION.md).

### 4.6 NOAA weather (`noaa_weather.py`)

Finds the nearest GHCND station for a weather record's coordinates and date and writes `noaa_observed`.
`config.yaml` ships `api.noaa_api_token: ""` and no environment variable or secret supplies it, so the step
never runs and logs nothing (`P3:945`). `validate_phase3` still raises a P3-B4 warning when weather records
exist and none has `noaa_observed` (`validate_phase3.py:172-208`), on every run.

---

## 5. Batch mode

`config.yaml` has `batch.phase3: false`, so Phase 3 makes live calls by default. With `--batch`
(Group 2 step 2, 2026-11-20; design: [PHASE3_BATCHING_DESIGN.md](PHASE3_BATCHING_DESIGN.md)):

1. `GrokClient(batch_mode=True)`: a cache miss (text or vision) queues the request and raises
   `BatchModeCollecting` (`grok_client._queue_messages`). It derives from `Exception`.
   `run_enrichment_step` records a step that raised it as `pending`, not `error`.
2. **Per-step batches, fired without waiting (owner 2026-12-14: "these jobs need to be batched"; "as they
   accumulate, we should be submitting more").** Every step runs through `_run_step` (the two geocode passes
   report through `_after_step`), which calls `StepBatches.after_step`: a step that leaves `batch.min_requests`
   (50, env `BATCH_MIN_REQUESTS`) or more requests queued is a round of its own, submitted by `fire_round` /
   `GrokClient.fire_batch` WITHOUT waiting - its job row is `pending` at once, so the poller retrieves and
   caches its answers while the task goes on and later steps fire their own batches. Fewer stay queued for
   the next step. A request already in a fired batch is never queued again (`GrokClient._awaiting_ids`:
   paid once). At the pass's end `_run_batch_rounds` fires the remainder (fewer than `min_requests` are
   answered live, `_answer_small_batch_live`), waits for the pass's batches (`wait_for_fired`, job rows), and
   runs the WHOLE pass again on the answers, until a pass fires and queues nothing. Every step is
   stamp-driven, so a repeat only does what is left. A later question that depends on an earlier answer (the
   bibliography cascade) is simply a later round. A stop loses at most one step's collection.
3. Rounds use `src/utils/batch_rounds.BatchRounds` (shared with Phase 2): each round logs
   `OBSERV batch.round` (and `OBSERV batch.fired`), repeats are flagged, and the round cap
   `batch.phase3_max_rounds` (default 100: every step's batch is a round; owner "I don't care how many
   rounds") is SOFT, a runaway guard only (Phase 2 keeps `batch.max_rounds`, 8): at the
   cap the run stops (exit 1, `incomplete` in `.phase_results.json`) with an alert that names the command
   to allow more: `python3 scripts/approve_batch_rounds.py --phase phase3 --scope <book> --extra N`
   (`src/utils/round_approval`; the next run of that phase and book gets `cap + N`; the approval expires after 7
   days).
4. A request submitted `batch.max_request_attempts` (default 3) times without an answer is SET ASIDE
   (`BatchRounds.drop_stuck`): it leaves the batch, one alert names it, its step stays `pending` and its
   record unstamped (`OBSERV phase3.steps_pending`), and the run ends without it. The next run asks again.
5. At a pass's end the task waits up to `batch.in_task_wait_minutes` (default 5, shared with Phase 2) for the
   pass's fired batches. Any not answered by then: exit `HANDED_OFF_EXIT` (75) with `fired_batches` (and
   `pending_batch`, the last) in the results file; `_settle_handed_off` checks each is the poller's
   (`_fired_enqueued`: a row still `in_task` is enqueued from its metrics), and the poller retrieves each as it
   is answered. Only the LAST one answered resumes the run (`_book_batches_still_out`: a retrieve with other
   batches of the book still out caches its answers and ends, `OBSERV batch.resume_left_to_last`); the
   resumed run continues the round count from the book's highest round (`job_queue.latest_round`). As
   before, the task gives back the task's attempt (a round trip is progress, not a failure),
   frees the lock and drops the NAT lease, and the task ends (log line `OBSERV batch.handed_off_task`, not an alert: owner 2026-12-09).
   While the batch is live (`batch_job#` pending / ready / in_task) the trigger does not launch the book
   again (`trigger_handler._phase3_batch_live`): a second run would submit and pay for the same requests.
   When the poller sees the batch answered it starts `--retrieve-only`: the answers are cached, the job is
   `retrieved`, and `_begin_phase3_resume` does what the start of a run does (claim an attempt, take the lock,
   waiting up to 30 min for another book's Phase 3 in serial mode, credit floor, NAT lease, OpenSERP), then
   phase 3 runs again with `--batch` and `BATCH_ROUND_START` set to the next round. A resume that cannot
   start (attempt cap, lock) leaves the book queued; its answers are cached, so the reconcile resumes it.
   A failed Phase 3 run, in the task or after a resume, takes the one failure path `ecs_entrypoint._fail_run`.
6. "Queued is not a verdict" (Group 2 step 2b, 2026-11-20). Every handler on a Phase 3 path to a Grok call
   re-raises `BatchModeCollecting` before its broad `except Exception`; before this, a queued request was
   read as an answer or a failure. The worst: OpenSERP's URL summary stamped the page "searched" and cached
   `REJECT` for 90 days (gap 5), a queued death-date lookup wrote an "unknown" copyright status, a queued
   NARA verify was cached as a genuine not-found, a queued link-relevancy check sent the link to human review,
   a queued license check marked the place searched, and queued geocodes counted as errors and tripped the
   "geocoder is down" streak. A loop over many items visits every item (so every request is queued in one
   round) and raises once after it (`src/utils/batch_pending.Pending`); a queued URL claim is given back
   (`url_registry.release`). `tests/test_batch_queued_is_not_a_verdict.py` pins each. `batch.phase3`
   can be switched on.

---

## 6. Known gaps and findings

Moved on 2026-11-17 to [TODO.md, Phase 3 review](../TODO.md#phase-3-work-order-dependency-grouped-2026-11-17), so
every Phase 3 flaw and planned change is listed in one place. A "gap N" in this document is the entry
tagged "(was gap N)" there.

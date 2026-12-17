# JSON Schema Versioning — What To Bump, When

**Source of version truth:** `src/schemas/__init__.py::ENTITY_SCHEMA_VERSIONS` — a central map
of **per-entity** versions (each entity has its OWN version). A change to one entity bumps
ONLY that entity; the others are untouched (no cross-entity coupling, nothing "left behind").
`SCHEMA_VERSION` remains as a deprecated alias (= the max across the map) for un-migrated
callers; new code uses `entity_version("<entity>")`.

Everything derives from this one map: each schema module's `"version"` field
(`entity_version("places")`), each extractor's `SCHEMA_TARGET` (`entity_version("places")`),
and the guards. Records are stamped `_schema_version` with their entity's version at the
shared write layer (`inject_metadata(data, entity=...)`).

---

## When to bump an entity's version

Bump the ONE entity you changed (edit its line in `ENTITY_SCHEMA_VERSIONS`) when you change
the SHAPE of its enforced schema: add/remove/rename a field, change a type/nullability, change
an enum, or change `required`/`additionalProperties`. Do NOT bump for doc/prompt/refactor
changes that don't change output shape, or for index/report files.

### Additive vs. breaking (owner rule — determines reprocessing)

- **ADDITIVE** (new **optional** field, widened type): bump that entity + re-pin its
  fingerprint. **No reprocessing** — existing records remain valid, confirmed automatically
  by `tests/test_entity_schema_consistency.py` (old records still validate against the new
  schema).
- **BREAKING** (new **required** field, removed/renamed field, tightened type): bump that
  entity AND declare it a breaking step in `src/schemas/version_steps.py` (done only by the upgrade release:
  owner 2026-11-25, D2) OR run a **targeted reprocess of that one entity**. (`schema_contract.register_upgrade`
  is the older, never-used mechanism, replaced by `version_steps.TRANSFORMS`; it goes once its readers move to
  `bring_forward`.) Never a global reprocess; other entities are not touched.
  The consistency test will FAIL on old records until upgraded/reprocessed — that failure is
  the signal that a breaking change needs one of those two actions.

### Declared steps and `bring_forward` (owner 2026-11-25, D2)

Every version change is declared once in `src/schemas/version_steps.py` (from -> to, kind):
- **forward-compatible** (additive): an older record is brought forward on the fly, in memory, before a merge or
  update - `schema_contract.bring_forward(record, entity)` applies each step's transform (most need none) and
  checks the result against the CURRENT schema: `current` / `brought_forward` (usable, returned as a stamped
  copy), `invalid` (kept out, alerted by the caller), `needs_release_upgrade`, `future`;
- **breaking**: never on the fly - only the upgrade release script; until it has run, work on the affected
  records is held (D2-Q2).
`tests/test_version_steps.py` fails when an entity's version is bumped without its step.

### The guard chain (all per-entity)

- `tests/test_schema_fingerprint.py` — a schema SHAPE change that doesn't bump THAT entity's
  version fails the build (fingerprint excludes the version field, so a version bump alone
  doesn't trip it). Pins are per-entity: `(version, fingerprint)`.
- `tests/test_schema_target_guard.py` — each read-rewrite module's `SCHEMA_TARGET` must equal
  ITS entity's version; a new writer with no target fails.
- `tests/test_entity_schema_consistency.py` — real records of each entity validate against
  its enforced schema (catches drift; is the additive-vs-breaking gate above).

---

## Comprehensive entity → schema map

Every JSON entity type, its enforced schema module, its output location, and whether code
reads-then-rewrites it (= has a `SCHEMA_TARGET` contract that must track the version). Contract modules live in `src/extraction/` (see `src/schemas/entity_registry.py`).

| Entity | Output location | Enforced schema module | Read-rewrite contract (SCHEMA_TARGET) |
|---|---|---|---|
| Events | `output/content/{Book}/*-event.json` | `events_output.py` | — (written whole) |
| Dates | `output/dates/*.json` | `dates_output.py` | ✅ `dates.py` |
| Places | `output/places/*.json` | `places_output.py` | ✅ `places.py` |
| People | `output/people/*.json` | `people_output.py` | ✅ `people.py` |
| People-groups | `output/people_groups/*.json` | `groups_output.py` | ✅ `people_groups.py` |
| Equipment | `output/equipment/*.json` | `equipment_output.py` | ✅ `equipment.py` |
| Weather | `output/weather/*.json` | `weather_output.py` | ✅ `weather_central.py` |
| Logistics | `output/logistics/*.json` | `logistics_output.py` | — (written whole) |
| Casualties | `output/casualties/*.json` | `casualties_output.py` | — (written whole) |
| Maps (catalog) | `output/maps/*.json` | `maps_output.py` | — |
| Map features | `output/map_features/*.json` | `map_features_output.py` | — (prototype) |
| Bibliography | `output/bibliography/*.json` | `bibliography_output.py` | — |
| Images | `output/images/*.json` | `images_output.py` | — |
| Source sections | `output/content/{Book}/source_section/*.json` | `source_section_output.py` | ✅ `source_section.py` |
| Batch mentions | (per-entity dirs) | per-entity | ✅ `batch_parallel.py` (its `SCHEMA_TARGET` is the events version) |

**Images** (`output/images/*.json`) — enforced by `images_output.py` (added; all 567 real
records validate). No unenforced entity types remain.

**Not entity records (no schema / no version concern):** `index.json`,
`duplicate_report.json`, `not_duplicates.json`, `.processed_events.json`,
`output/metrics/*.json`.

---

## Checklist when changing an entity's JSON shape

1. [ ] Edit the enforced `*_output.py` schema.
2. [ ] Bump THAT entity's version in `ENTITY_SCHEMA_VERSIONS` (src/schemas/__init__.py).
3. [ ] SCHEMA_TARGET auto-derives from the map; for a BREAKING change declare it breaking in
   `src/schemas/version_steps.py` (the upgrade release does it) or targeted-reprocess that entity.
   [ ] Declare the step in `src/schemas/version_steps.py` (forward, with a transform if the record must be
   reshaped; or breaking, which needs the upgrade release).
4. [ ] Update `docs/current/SCHEMA_REFERENCE.md` (version header + the entity's field table).
5. [ ] Validate real `output/<entity>/*.json` records against the updated schema (0 drift).
6. [ ] Run the guard test (`tests/test_schema_target_guard.py`) — must pass.
7. [ ] ARCHIVE the new shape to `src/schemas/history/<entity>/<version>.json`
   (see `src/schemas/history/README.md`) — the diffable twin of the fingerprint pin.
8. [ ] Add a row to the **Change Log** below (version, additive/breaking, backward-compat note).

---

## Change Log (per-entity shape changes + backward compatibility)

Append a row for every schema SHAPE change. "Compat" = ADDITIVE (existing records stay valid,
no reprocess) or BREAKING (upgrade registered / targeted reprocess). This is the human-readable
companion to the per-entity fingerprint pins in `tests/test_schema_fingerprint.py`.

| Date | Entity | Version | Change | Compat |
|---|---|---|---|---|
| 2026-10-27 | people | 2.26 → 2.27 | `images[]` item gains nullable `SourceSectionID` (durable ULID attribution back to the source_section) — multimodal epic M5 | ADDITIVE — existing people records without the field remain valid (confirmed by test_entity_schema_consistency); no reprocess |
| 2026-10-27 | places | 2.29 → 2.30 | First schema.org adoption (SCHEMA_ORG_REVIEW.md): nullable `sameAs[]` (external-ID cross-walk), `containedInPlace`/`containsPlace` (ID-typed hierarchy edges), `geo` (closed GeoShape: point/line/polygon/circle + provenance), `additionalProperty[]` (typed {propertyID,value,unitCode}), dedicated `elevation_m` | ADDITIVE — all nullable; existing places records remain valid (confirmed by test_entity_schema_consistency); no reprocess |
| 2026-10-27 | images | 2.26 → 2.27 | schema.org ImageObject adoption (SCHEMA_ORG_REVIEW.md §5): nullable contentUrl/thumbnailUrl, creditText/copyrightNotice/copyrightHolder/acquireLicensePage (licensing), contentLocation (typed {PlaceID,name} depicted place), dateCreated/datePublished (when taken/published, distinct from ingestion dates), caption, width/height/encodingFormat/exifData | ADDITIVE — all nullable; existing image records remain valid (test_entity_schema_consistency); no reprocess |
| 2026-10-28 | events | 2.24 → 2.25 | `Event` + each `Sub-event` gain nullable `SourceSectionID` (ULID) — stamped in Phase 3 from the committed source_section records so entity → event → SECTION is a hard, enforceable ID chain (was filename-convention only). Provenance hardening (XChannel-8 E2E). | ADDITIVE — nullable; existing event records without the field remain valid (test_entity_schema_consistency); no reprocess |
| 2026-11-07 | images | 2.27 → 2.28 | Map-vs-image decision (`src/extraction/media_classify`): nullable `map_check` (not_map/map/pending_vision), `map_check_basis`, `is_map`, `map_vision_checked_at`, `superseded_by_map_id` (ULID → the Map created when Phase 3 vision finds a map), `map_vision_attempts` (undecided-vision retry counter; capped → needs_review), `vision_classification` (the captioner verdict, previously discarded) | ADDITIVE — all nullable; existing image records remain valid; no reprocess |
| 2026-11-18 | images | 2.28 → 2.29 | Nullable `host_unavailable_runs`: Phase 3 runs in which the image host did not answer (429/5xx/timeout); an outage no longer uses a `map_vision_attempts` slot, and at 5 such runs the image goes to needs_review (task 1.2f, `src/extraction/image_map_vision`) | ADDITIVE — nullable; existing image records remain valid; no reprocess |
| 2026-11-20 | bibliography | 2.29 → 2.30 | `source_metadata` (still open: provenance keys vary) now models `findings[]` ({url, source, kind: bookseller\|null}), `bookseller[]` (a bookseller listing - a pointer to buy, never an online copy; url pattern `^https://www\.amazon\.com/dp/[A-Z0-9]{10}$`, source `amazon`, kind `bookseller`) and `bookseller_searched_at` (integer epoch, when the listing search last ran) - Amazon as a bibliography source (task 1.2f, `bibliography_resolver._find_bookseller`) | ADDITIVE - all optional; existing records remain valid (test_entity_schema_consistency); no reprocess |
| 2026-11-21 | bibliography | 2.30 → 2.31 | Nullable `merged_from[]` (unique ULIDs): the BibliographyIDs of records the Phase 2 reconcile combined into this one because they cite the same footnote text (owner 2026-11-21: combine them, keeping provenance for both: each citing source keeps its mention). A reference to an absorbed id resolves to the survivor (`bibliography_finds.finds_for`). `source_metadata.findings[]` items written by the review queue also carry `fetch_event_id`, `verified_by`, `naId`, `digital_objects` (open object, no schema change) | ADDITIVE - nullable; existing records remain valid; no reprocess (the next full-corpus reconcile combines the 348 duplicate groups found 2026-11-21) |
| 2026-11-23 | equipment | 2.30 → 2.31 | `images[]` items gain nullable `page_sha256` (the kept page the photo is on, `find_pages`), `sha256` (the photo's own checksum; kept under it in the AV staging area), `period_photo` (`yes`/`no`/`unsure`, Grok vision: a 1939-1945 photograph) and `copyright_status` (owner 2026-11-23: web photos are `assumed_public_domain`). Written by `src/enrichment/web_photos` (OpenSERP image search, every photo vision-confirmed) | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-11-23 | people 2.27 → 2.28, places 2.30 → 2.31, people_groups 2.29 → 2.30 | `images[]` items name the web-photo fields (`src/schemas/photo_fields.WEB_PHOTO_PROPERTIES`, shared with equipment: url, local_path, caption, vision_*, phash, source_page_url, page_sha256, sha256, period_photo, copyright_status, ...), written by `src/enrichment/web_photos` now that people, places and groups get vision-confirmed photos (step 2). Places and groups keep accepting a legacy string entry | ADDITIVE - nullable; the items already accepted extra keys; existing records remain valid; no reprocess |
| 2026-11-24 | bibliography | 2.31 → 2.32 | `held_in_corpus` (BookID, book, volume, format, edition, copyright_date of the defining copy we hold; linked_at; evidence = the notes whose links matched), written by `src/extraction/bibliography_corpus` when a note links a volume the corpus holds | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-11-27 | bibliography | 2.32 → 2.33 | `record_group` (the NARA record group number, D12) and `record_group_source` (`cited`: written in the citation's reference; `pattern`: inferred from its words), set by `bibliography_resolver._identify_record_group` from `config/nara_record_groups.yaml` (D15); `archive_reference_number` keeps the full reference | ADDITIVE - nullable; existing records remain valid (readers fall back to the `RG N` in `archive_reference_number`, `nara_record_groups.number_of`); no reprocess |
| 2026-11-27 | bibliography | 2.33 → 2.34 | `editions` (D13-Q4 / D13-Q5): every edition of the cited work found - `found_in` held / online / open_library / amazon, source URL, title, publisher, year, raw date, ISBN-10/13 (only on the edition they came from), edition name, format, pages, `cited` (the citation's year); written by `src/enrichment/book_editions` | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-11-28 | bibliography | 2.34 → 2.35 | findings `access` (D10-IA): `download` (a public PDF/EPUB/DjVu, film or sound file or an original image; no lending marker; no private file or DRM copy) or `borrow` (anything else answered: lending library, private/encrypted content, nothing downloadable), written by `src/enrichment/bibliography_resolver`; `license_origin` (`rule`: `copyright_calculator.apply_license` wrote the licence and may replace it when new facts arrive; `null`: decided elsewhere and never replaced), written by `copyright_calculator.apply_license`, carried by `bibliography._build_bib_entry`, cleared by `nara_pull_list` for a scanner's statement; drives the archive.org licence presumption in `copyright_calculator` | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-11-28 | bibliography | 2.35 → 2.36 | `copy_issues` (D7): a person's notes on a copy's problems - `note_id` (its `copynote#` row), `copy` (URL or held key), `issues` (missing_pages / illegible / incomplete / damaged / wrong_edition / wrong_document / other), `pages`, `note`, `noted_by`, `noted_on`; written by `src/enrichment/copy_issues.apply` from the rows `scripts/copy_issues.py` writes | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-11-24 | maps | 2.26 → 2.27 | `depicted` (the Grok map-vision block: units, places, movements, front_line_or_sector, date_or_window, operation, description, legibility_confidence; null = not a relevant map) and `depicted_provenance` (verdict, kind, model, request_id, checked_at, image_url, found_in), written by `src/extraction/map_depicted` (in-document maps and OpenSERP maps) instead of recycling the map as a prose source | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-11-28 | maps | 2.27 → 2.28 | `found_trust` (D17): why the map may be used - `basis` (`human_submitted`: the curated `external_maps.yaml`; `trusted_host`: Wikipedia / Wikimedia after Grok's check; `human_reviewed`: a person approved the `map-find` review item), `finder` (openserp / grok_search / external_maps_yaml), `review_event_id` (the approving review item: provenance); written by `src/extraction/map_finds` | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-11-07 | equipment | 2.28 → 2.29 | Identity scope + Phase 3 image vision (`src/extraction/equipment_identity`, `src/enrichment/equipment_images`): nullable `identity_scope` (specific/generic/unresolved), `identity_resolution` (named-vessel disambiguation: resolved_title, method, candidates with service periods, date_used), `identity_source` gains `vessel_disambiguation`, `wikipedia_wwii_relevant`, `description_source_url`, `image_candidates_checked_at`; `images[]` items gain `vision_check` (pending/verified/rejected), `vision_reason`, `vision_checked_at`, `vision_attempts`, `fetch_failures`, `phash`, `needs_review`, `candidate_source`, `source_page_url`, `candidate_added_at`; `identity_resolution.transient` | ADDITIVE — all nullable; existing records remain valid. Phase 3 `equipment_images` re-queues their unverified images for vision and strips enrichment from generic records |
| 2026-11-07 | weather | 2.24 → 2.25 | Sea/air conditions + statement kind (XChannel-8: the chapter's weather is wind, sea state and tide): `extracted_data` gains `observation_type` (observed/forecast/planning_requirement), `wind_text`, `wind_speed_low`/`wind_speed_high`/`wind_speed_unit` (stated numbers only), `wind_direction`, `sea_state_text`, `visibility_text`, `cloud_text`, `tide_text`, `light_text`; each `event_mentions[]` item keeps its own `weather_description`, `original_text`, `observation_type` and the same condition fields (later mentions' text was lost before). A forecast / planning requirement is its own record (index key suffixed `_forecast` / `_planning_requirement`) | ADDITIVE — all nullable; existing records remain valid and keep their keys |
| 2026-11-30 | weather | 2.25 → 2.26 | `noaa_observed` gains nullable `station_bearing_deg`, `station_direction` (16-point compass name, from the place to the station), `ghcnd_version`, `element_stations` (per element: station id, name, coordinates, distance, bearing, direction), `pinned_key`; `source` may be `noaa_ghcnd_pinned` (D25-N: the pinned GHCN-Daily copy; each element from the closest station that recorded it) | ADDITIVE - nullable; existing records remain valid; Phase 3 redoes API-sourced observations for pinned years |
| 2026-12-01 | places | 2.31 → 2.32 | nullable `map_mentions[]` ({MapID, MapFeatureID, feature_kind, original_label, confidence, date_text}): the map features (Grok vision, D23) that show this place; unioned by map + feature on a merge | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-12-01 | people_groups | 2.30 → 2.31 | nullable `map_mentions[]` (as places): the map features that show this unit | ADDITIVE - nullable; no reprocess |
| 2026-12-01 | dates | 2.25 → 2.26 | nullable `map_mentions[]` (as places): the map features that show this date | ADDITIVE - nullable; no reprocess |
| 2026-12-01 | maps | 2.28 → 2.29 | nullable `features_provenance` ({read_at, features, tiles, model, request_ids, image_url, found_in}): the map's interior was read into `output/map_features/<MapID>.json` | ADDITIVE - nullable; no reprocess |
| 2026-12-01 | map_features | 2.24 → 2.25 | each feature gets a required `FeatureID`; `anchors[]` ({label, PlaceID}) for lines, arrows and areas; new kinds `movement` and `area`; top-level `provenance` and `coordinates_filled_at` | ADDITIVE for the schema; no production record existed (prototype only) |
| 2026-12-02 | places | 2.32 → 2.33 | nullable `geocode_context` ({latitude, longitude, radius_km, country, text, MapID, source}): where a place read off a map is expected to be (the map's area, from its citing passages and its own geocoded places); a hint for matching and geocoding, never the place's coordinates | ADDITIVE - nullable; no reprocess |
| 2026-12-02 | ALL 14 entities | +1 each (events 2.26, dates 2.27, places 2.34, people 2.29, people_groups 2.32, equipment 2.32, weather 2.27, logistics 2.26, casualties 2.28, maps 2.30, map_features 2.26, bibliography 2.37, images 2.30, source_section 2.27) | the shared `ULID_PATTERN` is tightened: first character 0-7 (a ULID is 128 bits) and no trailing newline (`(?![\s\S])` instead of `$`, which matched before a final newline) | FORWARD - every id ulid-py or `deterministic_ids` makes already matches; a stored record with a malformed id now reads invalid (it always was); no reprocess |
| 2026-12-04 | bibliography | 2.37 → 2.38 | `copyright_status.death_date_source` (nullable object: source open_library\|grok, url, model, cache_type, death_date, asked_at): where the author's death date used for the licence came from (provenance; review 2 "errors recorded as answers") | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-12-04 | maps | 2.30 → 2.31 | Nullable `license`, `license_url`, `license_reason`, `license_checked_at`: the site's licence verdict from its terms page (Grok), kept on the map record instead of discarded (`openserp_maps._apply_license`) | ADDITIVE - nullable; existing records remain valid; no reprocess |
| 2026-12-05 | people | 2.29 → 2.30 | `biography_sources[]` items gain optional `page_title`, `retrieved_at` and `confidence_basis`: a Wikipedia fact names the page (title + revision permalink) it came from and how its confidence was set (`src/extraction/enrich_biographies._record_wikipedia_page`) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-05 | weather | 2.27 → 2.28 | `extracted_data` and `event_mentions` items gain optional `quote_status` (`unquoted`) and `window` ({start, end} paragraph): an observation the source gives no verbatim quote for keeps `original_text` null and records the window it was asked about instead of crediting every paragraph (`src/extraction/windows.settle_item`, `weather_central._describe_unquoted`) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-05 | people | 2.30 → 2.31 | `event_mentions[].Sub-eventID` renamed `Sub_eventID` (the spelling every writer and the other entities use); `Sub_event_Name` declared. Transform `version_steps.rename_mention_sub_event` renames stored mentions (an existing `Sub_eventID` is kept; differing values keep both) | ADDITIVE (FORWARD with transform) - existing records brought forward on the fly; no reprocess |
| 2026-12-05 | weather | 2.28 → 2.29 | `event_mentions[].Sub-eventID` renamed `Sub_eventID` (the written key was unvalidated before); `MentionID`, `Event_Name`, `Sub_event_Name`, `book`, `author`, `series` declared (already written). Same transform | ADDITIVE (FORWARD with transform); a blank sub-event is written null |
| 2026-12-05 | maps | 2.31 → 2.32 | `features_provenance` gains optional `features_truncated` and `features_dropped`: a map read whose answer exceeded `map_features.MAX_FEATURES` is stored, marked read and says how many features were cut (`map_feature_links._mark_read`) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-05 | map_features | 2.26 → 2.27 | `provenance` gains optional `features_truncated` and `features_dropped` (same cut, on the feature collection) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-05 | bibliography | 2.38 → 2.39 | `mentions[]` items gain optional `BookID` (`deterministic_ids.book_id(book)`): each citation names the book that cites it by its stable id (`bibliography._build_mention`; an older mention is stamped when the same book cites it again) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-05 | bibliography | 2.39 → 2.40 | `mentions[]` items: `Sub-eventID` nullable (as on casualties/images), optional `SourceSectionID` (the citing note's section); `source_metadata.download` declares `scans[]` (url/size/sha256, max 25) and `manifest_sha256` of an exact NARA download | ADDITIVE - optional/widened; existing records remain valid; no reprocess. Requiring `MentionID` is NOT done (breaking step, owner question) |
| 2026-12-05 | people | 2.31 → 2.32 | `military_awards[]` items gain optional `retrieved_date` (true fetch date) and `preserved_path` (kept source page); `group_affiliations[]` items declare `checked_at`, `check_answer`, `check_model`, `check_request_id` (title-membership answers) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-05 | people_groups | 2.32 → 2.33 | `unit_patch` gains optional `vision_input` (the vision check saw a derivative prepared from the stored bytes); the writer now fills its declared provenance fields; top-level optional `_provenance` (source_recheck per-field provenance, as on equipment; it was written but not declared, so such a record failed validation) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-05 | places | 2.34 → 2.35 | optional `geocoded_at`, `geocode_query`, `geocode_model`, `geocode_request_id`, `geocode_osm_type`, `geocode_osm_id`, `geocode_license` (ODbL), `geocode_attribution` | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-05 | images | 2.30 → 2.31 | optional `copyright_date` (from the chapter meta, with `license`) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-05 | supplemental, narrative_notes | (new) 2.26 | first registry schemas (`src/schemas/supplemental_output.py`, `narrative_notes_output.py`); supplemental is permissive (reference ids plain nullable strings, so no stored container becomes unwritable); narrative_notes requires `NarrativeNoteID` (ULID) | ADDITIVE for supplemental; narrative_notes records without a ULID `NarrativeNoteID` are now refused on rewrite (writer always sets it) |
| 2026-12-06 | places | 2.35 → 2.36 | `event_mentions[].MentionID`, `DateMentionID` removed; `event_mentions[].DateID` declared (nullable ULID). `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-06 | people | 2.32 → 2.33 | `event_mentions[].MentionID`, `DateMentionID` removed; `event_mentions[].DateID` declared. `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-06 | people_groups | 2.33 → 2.34 | `event_mentions[].MentionID` removed. `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-15 | people | 2.33 → 2.34 | `biographical_profile.biography_sources[]` gains optional `values` (the source's whole answer), `fields_set` (the top-level fields it set first) and `differs_from` (per field, the source whose top-level value it disagrees with; recorded, never resolved: owner 2026-12-15); `biographical_profile.biography_lookups` (per source: `asked_at`, `result` found/not_found/failed, `page`); `group_affiliations[]` gains `role`, `from`, `to`, `native_name`, `abbreviations`, `evidence`, `source`, `source_page` (a membership a biography source states) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-16 | people | 2.36 → 2.37 | `event_mentions[]` gains optional `language` (the language of the text the mention's quote is in: English, or the language its paragraph was translated from) and `translated`; filled by `src/extraction/mention_repairs` from the chapter's parsed paragraphs (no Grok). The record-level `source_language` is no longer written (a constant "English"; TODO item 9): the write guard drops it on every write and transform `version_steps.drop_source_language` brings stored records forward without it; the schema still accepts it (deprecated) so a stored record stays valid | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess |
| 2026-12-16 | people_groups | 2.34 → 2.35 | as people 2.37: `event_mentions[]` `language` / `translated`; record-level `source_language` no longer written (guard + `drop_source_language`; deprecated in the schema) | FORWARD (with transform) - no reprocess |
| 2026-12-16 | places | 2.36 → 2.37 | `event_mentions[]` gains optional `language` / `translated` (as people 2.37). The record's `source_language` stays: it is the TOPONYM's language (prompts/places.yaml) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-16 | people | 2.35 → 2.36 | `biographical_profile.biography_sources[]` gains optional `language` (the source text's language; none for Wikidata), `translated` (values are an English rendering), `original_excerpt` (the start of a translated text in its own words) and `identity_check` (birth / death year disagrees with the Wikidata item: recorded, never removed); `biography_lookups` gains the sources "Wikidata" and "Wikipedia (native language)" (`src/extraction/biography_wikidata`) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-15 | people | 2.34 → 2.35 | `biographical_profile.military_awards[]` gains optional `listed_in` (the book's award list naming the person: EventID, Sub_eventID, book, heading, line; `src/extraction/award_lists`) and `posthumous` ("(P)" on that line) | ADDITIVE - optional; existing records remain valid; no reprocess |
| 2026-12-06 | equipment | 2.32 → 2.33 | `event_mentions[].MentionID`, `DateMentionID` removed (`DateID` kept). `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-06 | weather | 2.29 → 2.30 | `event_mentions[].MentionID` removed. `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-06 | dates | 2.27 → 2.28 | `event_mentions[].DateMentionID` removed. `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-06 | logistics | 2.26 → 2.27 | `event_mentions[].EventMentionID` removed. `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-06 | bibliography | 2.40 → 2.41 | `mentions[].MentionID` removed (the items are CLOSED: the transform is what keeps a stored record valid). `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-06 | images | 2.31 → 2.32 | top-level `PlaceMentionID` / `DateMentionID` removed; nullable `PlaceID`, `DateID` added (the place and date linked by the image's sub-event). The top level is CLOSED: the transform keeps a stored record valid. `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-06 | maps | 2.32 → 2.33 | `PlaceMentionID` / `DateMentionID` / `PeopleGroupMentionID` removed; nullable `PlaceID`, `DateID` added (the old fields held a PlaceID / DateID); `PeopleGroupID` stays. `MentionID`, `PlaceMentionID`, `DateMentionID`, `EventMentionID`, `WeatherMentionID`, `PeopleGroupMentionID` removed (owner D38, 2026-12-06): links are entity ids, a mention is identified by EventID + Sub_eventID + quote. Transform `version_steps.drop_mention_ids` pops the legacy keys | FORWARD (with transform) - stored records are brought forward on the fly; no reprocess, no migration of dev data (D38-5); the old keys stay valid in open mention items |
| 2026-12-06 | events | 2.26 → 2.27 | Each `Sub-events[]` item declares one entity-id list per linked entity type (`dates`, `places`, `people`, `peoplegroups`, `equipment`, `weather`, `logistics`, `casualties`, `maps`, `bibliography`, `images`, `narrative_notes`), written by `src/extraction/sub_event_links` (D38) | ADDITIVE — nullable lists on an open item; existing events remain valid; no reprocess |
| 2026-12-06 | events | 2.27 → 2.28 | `Event.source_label` {label, basis, method}: the book's sourcing label; each `Sub-events[]` item gains `source_label` (primary / secondary_cited / secondary_uncited / unsourced / unlocatable) and `cited_sources[]` {BibliographyID, source_label} (D8/D9, `src/extraction/source_label_step`) | ADDITIVE — nullable; existing events remain valid; no reprocess |
| 2026-12-06 | bibliography | 2.41 → 2.42 | `source_label` {label, basis, method}: the cited source's sourcing label, derived by rule (`config/source_labels.yaml`) or set by a person (`method: manual`, never overwritten) (D8/D9) | ADDITIVE — nullable; existing records remain valid; no reprocess |
| 2026-12-07 | images | 2.32 → 2.33 | nullable `map_vision_needs_human`: the map-vs-image decision was handed to a person (attempt cap, host never answers, rejected URL); `image_map_vision` skips the image until it is cleared (`needs_review` is also set by the caption step, so it could not mark this) | ADDITIVE — nullable; no reprocess |
| 2026-12-17 | equipment 2.33 → 2.34, people_groups 2.35 → 2.36 | optional `wikipedia_revision_id`, `wikipedia_revision_timestamp`, `wikipedia_permalink` (`https://en.wikipedia.org/w/index.php?title=...&oldid=...`, the one builder `wikimedia_client.wiki_page_url` shared with the Phase 2 biography permalink) and `wikipedia_revision_unresolved_at`: the revision the stored extract was read from (CC BY-SA attribution; code-enrich MAJOR 5). A record holding an article without `wikipedia_revision_id` (and without `..._unresolved_at`) is stale: its article is fetched again once on the next Phase 3 pass (this record only; the kept article and search-cache entries without a revision id are ignored the same way); a refresh that finds no revision stamps `wikipedia_revision_unresolved_at` and alerts, so it is never refetched every pass | ADDITIVE - optional; existing records remain valid; refreshed one by one by the next enrichment pass, no mass re-fetch |
| 2026-12-17 | people 2.37 → 2.38, places 2.37 → 2.38 (and equipment / people_groups, above) | `images[]` items (`photo_fields.WEB_PHOTO_PROPERTIES`) gain optional `author` (Commons Artist), `credit` (Commons Credit), `license_url` (LicenseUrl) and `file_page_url` (the file's Commons description page), written for a Wikipedia article image by `_wikipedia_common.add_wikipedia_image`; `license` keeps the short name, `unknown` only when Commons gives none; `author`/`credit` are plain text (max 500 chars: entities decoded, tags stripped), `license_url`/`file_page_url` are `https://` URLs on a Wikimedia (licence: or creativecommons.org) host, else dropped. Written for a Wikipedia article image of equipment/groups (`add_wikipedia_image`), people (`enrich_biographies._store_wikipedia_image`) and places (`enrich_places`) | ADDITIVE - optional; existing records remain valid; no reprocess |

> **Version collision (open branches).** The 2026-12-17 versions above (equipment 2.34, people_groups
> 2.36, people 2.38, places 2.38) collide with the same version numbers taken by other open
> branches (dedup-merge, person-photos, people-groups, weather, logistics, map-features). Whichever
> branch merges later renumbers its bump (version, `version_steps`, history snapshot, fingerprint
> pin, golden fixture) when it rebases; the shape changes themselves do not conflict.


Earlier changes and changes recorded as bullets (dates where known; all ADDITIVE unless stated):

- people_groups 2.28 -> 2.29 (ADDITIVE, no reprocess): + organization_lifecycle, active_period{start,end,precision,original_text}, constituent_units — ephemeral mission-scoped orgs (naval task forces: date-bound + compositional). Unknown dates allowed (precision=unresolved) per the capture-despite-unknowns principle.
- casualties 2.26 -> 2.27 (ADDITIVE, no reprocess): + magnitude (none/light/moderate/heavy/severe), + is_comparative — qualitative/comparative/rate/absence casualty granularity (gold-standard review: 27+ casualty mentions, 2 extracted).
- logistics 2.24 -> 2.25 (ADDITIVE): + original_text (verbatim provenance anchor). Paired with prompt positive-logistics + per-item-shortage + clamp-set expansion (_VALID_TYPES/_CATEGORIES).
- equipment 2.25 -> 2.26 (ADDITIVE): + presence + absence_reason to the OUTPUT schema root. REGRESSION FIX: #652 added these to the model+builder but not the schema -> 18/18 additionalProperties block (total equipment loss, 2026-10-31 measurement run).
- equipment 2.26 -> 2.27 (ADDITIVE): + place_name, quantity, quantity_text, _provenance to the OUTPUT schema root. Completes the #663 fix — these are added by _process_equipment_item (mention/place/quantity linking + provenance stamp) and were STILL causing additionalProperties blocks after 2.26 (presence/absence_reason). Found via the new actionable block-logging on the 2026-11-01 run.
- **equipment 2.27 → 2.28** (2026-11-01): add `extended_text` (nullable string) — the code-assembled 3-paragraph window (reference paragraph + before + after) carried for multi-run refine attribution context + audit/provenance. Additive/nullable; no migration.
- **maps 2.24 → 2.25** (2026-11-02): add `PeopleGroupID` + `PeopleGroupMentionID` + `PeopleGroup_Name` (nullable) — link a map to the ORGANIZATION (people_group) it depicts/belongs to, per the maps target architecture (Event/Place/Date/Organization). Additive/nullable; no migration.
- **maps 2.25 → 2.26** (2026-11-02): add `is_map` (nullable bool) + `map_vision_checked_at` (nullable) — Tier-3 Grok-vision backstop verdict + idempotency gate (a re-run never re-submits an already-classified image). Additive/nullable; no migration.
- **equipment 2.29 → 2.30** (no log entry before 2026-11-16): lineage fields `variant_of` / `distinguishing_features` (nullable strings) in `src/schemas/equipment_output.py`; snapshot `src/schemas/history/equipment/2.30.json`. Additive/nullable.

---

## Machine-checkable registry (code)

The entity list above is mirrored in code at `src/schemas/entity_registry.py`
(`ENTITY_REGISTRY`), and `tests/test_entity_schema_consistency.py` validates real records of
each entity against its enforced schema — so code↔schema drift (an extractor writing a field
the strict schema forbids) fails the build. Add a new entity to the registry when you add a
new JSON entity type.

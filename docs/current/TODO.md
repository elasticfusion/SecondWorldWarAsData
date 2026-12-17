# Pipeline Backlog

**Last Updated:** 2026-12-06 (all open owner questions moved to the top); 2026-11-17 (Phase 3 open items reorganized into a dependency-ordered work order with test groups and owner decisions: first section; Phase 3 review started; all-docs review: code defects it found, see the first section); 2026-11-16 (docs review: three items marked done/partly done, see 2026-11-16 notes); previously 2026-10-29 (Pattern-8 observability P1 remediation A-E shipped + deployed; Slack Chatbot fixed to us-east-1; P2/P3 sweep + 3 review follow-ups + GIT_SHA gap logged below).

---

## Open questions (owner)

Every open question in this file is listed here (moved 2026-12-06). Each says what the code does
today; nothing changes until you answer. Where a question was asked further down, that place now
points here.

### Data model and ids

- **Q1 - event mentions: require `MentionID` and `EventID`?** **Answered 2026-12-06: remove
  `MentionID`; link entities through shared statements (PHASE3_DECISIONS D38, work item "Entity
  links through shared sub-events" below the open questions).** Original question: (was ULID/schema Q1 and Provenance Q1)
  Making them required, with `additionalProperties: false` and one sub-event key, is a BREAKING
  schema step for people, people_groups, places, equipment, dates (key `DateMentionID`), logistics
  (key `EventMentionID`, nullable `EventID`), weather and bibliography `mentions`. It needs rename
  and upgrade steps and a check of the stored records (S3 not checked).
  > **Explanation (2026-12-06), what the two ids are:**
  >
  > - **`EventID` is a pointer.** It names the Event the mention was found in: one Event per source
  >   section (chapter), derived from book + chapter (`deterministic_ids.event_id`). With
  >   `Sub_eventID` (one paragraph range inside that chapter) it says WHERE in the source the
  >   entity appears, and it is the key to the citation (book, chapter, paragraphs, quote).
  > - **`MentionID` is not a pointer.** It is the mention's own primary key: a fresh ULID minted
  >   when the mention is stored (`entity_records.add_event_mention_outcome`). It identifies one
  >   appearance, so the same person in two sub-events has one `PersonID` and two `MentionID`s.
  >   Other records use it to link to that exact appearance: an image's place link stores the
  >   place mention's `MentionID` (`images._place_links`), equipment and images link a date by the
  >   dates mention's `DateMentionID`.
  > - So the entity record is the "who/what", the mention row is the junction ("appears here"),
  >   `EventID`/`Sub_eventID` point at the source location, `MentionID` names the row.
  > - **Naming traps found while answering:** (1) on dates records the mention's own id is stored
  >   under `DateMentionID`, not `MentionID`; (2) on people mentions, `DateMentionID` is filled
  >   with the date's `DateID` (`batch_parallel._build_date_id_lookup`), not a mention id; (3)
  >   `PlaceMentionID` on weather/maps should hold a `PlaceID` but some hold a place mention id
  >   (`ENTITY_RELATIONSHIP_MAP.md`). A required, closed mention schema would make all three
  >   visible. Suggested: one own-id key (`MentionID`) on every entity, and link fields named by
  >   what they hold (`DateID`, `PlaceID`).
  >
- **Q2 - re-key EventIDs/Sub-eventIDs (Unicode-aware normalisation, raw slug in `event_id`)?**
  > **Answered 2026-12-06:** OK: one book, dev environment. To do: one deliberate `_SCHEMA` v2
  > re-key of `deterministic_ids`, old ids kept in `id_aliases`, then re-run the book.
  > **Built 2026-12-06 (not yet run on dev):** EventID / Sub-eventID v2 only (BookID and the other
  > derived ids keep v1: the BookID must never change). The book is its exact slug; the chapter is
  > `chapter<N>` (from `chapter_number`), not its title; names are NFKC + casefold, every script
  > kept. Found while measuring: every v1 NOTES EventID was minted with no book (the same id for a
  > chapter of every book); v2 takes the book from the parsed chapter. `scripts/rekey_event_ids.py`
  > (dry run by default) writes `events#<v1> -> <v2>` pointers for the 21 chapter events of
  > USA-E-XChannel (the 10 notes events get none: their v1 id was shared by every book). Sub-eventIDs
  > are not pointed (the re-run redraws them from paragraph ranges). Nothing reads `events#` pointers
  > yet (for old ids kept outside the data: review items, links). Next, in this order: deploy to dev;
  > write the pointers; purge EVERY chapter (`purge_chapter_event.py`, it finds mentions by the
  > stored v1 id); re-run the book (every Grok request of the book is asked again). An e2e reset
  > deletes the id-aliases table (pointers lost). This also
  > settles "events: plan a migration?" from the Wrong-data round (EventID from `chapter_title`,
  > Sub-eventIDs from the LLM paragraph range).
  >
- **Q3 - records with a malformed primary key.**
  > **Answered 2026-12-06:** yes, audit; the owner's concern is the original cause.
  >
  > - **Cause found (code read, 2026-12-06):** no current writer creates a NEW record with a
  >   malformed key (every one mints with `new_ulid()` or a hashed deterministic ULID). They come
  >   from paths that COPY a key instead of minting one:
  >   1. records written before server-side minting (HIGH#7a), when `PlaceID` reused the LLM's
  >      `PlaceMentionID` and the LLM's own PersonID/GroupID/EquipmentID were trusted; the
  >      keep-existing merge paths still carry them forward unchecked
  >      (`people._merge_with_identity`, `people.py:707` set a PersonID only when it is missing,
  >      not when it is malformed);
  >   2. keys copied from another field: `reclassify_military_units.transform_place_to_group`
  >      (`GroupID = PlaceID`, or `""`), `bibliography_resolver._narrative_note`
  >      (`NarrativeNoteID = BibliographyID`);
  >   3. 8-character id fragments taken from file names: `entity_index._name_and_id_from_file`
  >      accepts `_[ULID chars]{8,26}$`, and new files are named with the last 8 characters of the
  >      ULID, so a record without an id in its content is indexed under a fragment, which then
  >      flows into references (and through `dedup/merge` id replacement, possibly into a key);
  >   4. map ids from file stems (`map_registration.py:59`, `external_maps.py:448`).
  > - Until 1f0cdcf4 the write guard replaced a malformed key with a RANDOM ULID on every rewrite,
  >   which hid all four and orphaned whatever referenced the old value.
  > - **Proposed fix:** validate with `ULID_REGEX` at each copy point (mint, or refuse and alert);
  >   `_name_and_id_from_file` returns no id for a fragment (alert); then the audit (list every
  >   record whose key fails the regex, per entity, with file name and value) and a re-key that
  >   rewrites every reference (`dedup/merge._replace_id_in_obj`). The audit needs the dev S3 data
  >   (not available locally; no AWS credentials in this session).
  >
- **Q4 - dates mentions stored with `MentionID` instead of `DateMentionID` (batch path): rename?**
  **Moot (owner 2026-12-06, D38-5): both keys go and the dev data is not repaired; the book is re-run.**
  > Pending Q1 (owner 2026-12-06: "answer Q1, then decide"). What it affects: images and
  > equipment find a date's mention by its `DateMentionID` (`images._date_links`,
  > `equipment._link_date_to_mention`), so a dates mention stored under `MentionID` cannot be
  > linked by them. Renaming repairs those links; nothing reads a dates mention by `MentionID`.
  > If Q1 goes to "one `MentionID` key everywhere", the rename goes the other way (every dates
  > mention `DateMentionID` -> `MentionID`, and the readers change).
  >

### Grok answers and re-asks

- **Q5 - title memberships: re-ask a NO/UNKNOWN answer after some time?** (was Provenance Q2)

  > **Explanation (2026-12-06):** a person's title implies memberships ("Senator X" -> Senate).
  > Each one is born `date_verified: false`, and the opt-in check (`title_memberships. validate_membership_dates`, from `enrich_biographies`) asks Grok "Was X a member of G in
  >
  > <source year>? YES/NO/UNKNOWN".
  > - Before 2026-12-05 nothing was recorded for NO/UNKNOWN, so every run asked again: free while
  >   Grok's response cache held the answer (90 days), then paid again for the same answer.
  > - Since d0871786 every answer is stored on the affiliation (`checked_at`, `check_answer`, model,
  >   RequestID) and an answered one is never asked again. A YES verifies it; NO/UNKNOWN leaves it
  >   unverified for good.
  > - The question: should NO/UNKNOWN be asked again later (e.g. after `recheck_days`, or when the
  >   model changes), since UNKNOWN is "Grok didn't know" rather than "false"? Cost: one small
  >   call per unverified membership per interval.
  >
- **Q6 - batch answers xAI did not return** (`batch_api.align_by_request_id`): Phase 1/2 retry
  only the missing requests live; Phase 3 uses none of an unmatched round and asks the whole set
  again next round (paid again). Resubmit only requests without a proven answer?

  > rereqquest, then if it fails a second time set aside for human review
  >
- **Q7 - places: make geocoding request-bound** so Grok echoes a RequestID and the client verifies
  it (today none is stored for places)?

  > yes
  >

### Review queue and statuses

- **Q8 - find_recheck:** a find whose kept page is lost gets `needs_review` and an alert. Also put
  it in the review queue?

  > yes, although I don't understand how a page can be "lost"
  >
- **Q9 - exact_download:** a gated NARA record over the scan limit is released by copying the file
  by hand. Build an approval item for it?
  What is the scan limit?  The API limit?  It should alert. Higher levels of NARA API limits can be requested.
- **Q10 - NARA `nara_query_invalid`:** a query NARA rejects with 400 is cached as invalid and never
  asked again; the citation is not recorded as not found. List these citations for review too
  (today only the counted alert shows them)?

  > Invalid queries shouldn't be cached, and they should be human reviewable.
  >
- **Q11 - unreadable NARA pull-list row** (`nara_pull_list.py`): shows as "needed" with the note
  "UNREADABLE pull# row - status unknown". Give it its own status (`unreadable`)?

  > Like Q10, is this a malformed request?   A bad guess at it's location?
  >
- **Q12 - fetch_review:** a find with no kept page is refused (counted alert) and stays approved.
  A terminal status for it?

  > Why would this happen?
  >
- **Q13 - Phase 2 photo URLs:** do Wikipedia/Grokipedia images that Phase 2 attaches to people,
  groups and equipment go to the URL-review queue? (details: "Step: photos from Phase 2")

  > No
  >
- **Q14 - Wikipedia/Grokipedia images that are not the person** (or show the unit in another war):
  what should happen? (details: "Wikipedia / Grokipedia images on people and units")

  They should be thrown away.  Don't think "war" think time frame.

### Failure handling

- **Q15 - exit 84 (`EXIT_CONFIG`):** a Phase 2/3 run whose config forbids Grok calls is held until
  `scripts/resume_book.py <book>`. Keep holding for a person, or retry automatically once the
  config is fixed?

  > In Dev, the configs should all be enabled.  If the config says "no", then people (and other entities) should continue to be processed by Grok.
  >
- **Q16 - `bibliography_resolve` where every item errors:** the step still reports `status=ok` (the
  error count is in it, and a high rate alerts). Fail the step instead?

  > We need to get to the root cause of the failure.  Alert loudly and for human review.
  >
- **Q17 - NOAA circuit breaker** (`noaa_weather.BREAKER_AFTER = 5`): 5 failures in a row stop NOAA for
  the run; a 401/403 stops it at once. Is 5 right?

  Yes, also pause for 500 errors.  This falls into resiliency.  I thought we downloaded that data to belocal, does this still apply?
- **Q18 - Wikimedia 403:** read as a host-wide block: back off `BLOCK_BACKOFF_SECONDS` and alert. Back
  off, or stop the run?

  > Stop, but a human needs to understand why it is failing, Are we looking at all at disambiguation links?
  >

### Data values and licences

- **Q19 - France's wartime copyright extensions** are not modelled (noted on the France row of
  `config/copyright_jurisdictions.yaml`). Model them?

  > Add as to-do.
  >
- **Q20 - date-only values:** `normalized_datetime` ends in `Z` only for a Zulu/GMT/UTC source
  time; should the date-only `T00:00:00Z` placeholder lose its `Z` (changes stored values)?
  No, although the normalization implies it, it provides clarity.
- **Q21 - `logs/processing_summary.json`:** its writer is removed but the file is still tracked in
  git. `git rm` it?

  > yes
  >
- **Q22 - Wikipedia images with an unresolved Commons licence** are omitted and retried only when
  the article is looked up again. Add a `wikipedia_image_pending` field (schema bump) so the image
  is retried by itself?

  > What is the frequency of this?  I think we can assum Commons license, with a note saying this may need to be reexamined.
  >
- **Q23 - recall_gap surname rule:** a surname matches only as the last token or before a
  connector (of/de/van/von). Add `du`, `der`, `la`, `y`?

  > No
  >
- **Q24 - government works:** project policy treats a work by any government or its forces as
  public domain. Keep it, or limit it to US federal works plus governments whose term has run out
  (e.g. UK Crown works published 50+ years ago)? (asked 2026-12-04, no answer recorded)

  > treat as always public domain.
  >

### Code to retire

- **Q25 - `map_features` (was D23):** retire the GeoJSON placement model and
  `map_registration`? Suggested: retire. May already be settled by the 2026-12-03 map-interiors
  decision (`map_features.enabled: true` on dev); confirm.

  > Yes.
  >

---

## Work item: Archive step 2 - remove dead code inside live modules (owner request 2026-12-16)

Step 1 moved whole dead modules to `archive/` (see `archive/README.md`). Step 2 is the dead code that
remains inside live files. Evidence: `docs/current/review_out/reports/xcut-unused.md` and
`xcut-unused-archive.json` (origin/main c742d870). Not done yet.

- [ ] **Remove 171 unused top-level functions**, grouped by file (each has no caller; remove the tests that
  only exercise it, listed in the JSON `tests` field; chains are listed in xcut-unused.md section 4):
  - `ecs_entrypoint.py` (1): `_map_batch_results_by_index`
  - `lambda_handlers/_ui_common.py` (1): `body_str`
  - `lambda_handlers/dedup_ui_handler.py` (1): `_exclusion_path`
  - `lambda_handlers/trigger_handler.py` (2): `_source_from_key`, `_derive_title_candidate`
  - `scripts/check_prompt_schema_alignment.py` (1): `_norm_passthrough`
  - `scripts/clean_eto_oob_dates.py` (1): `same_day_month`
  - `scripts/extract_eto_order_of_battle.py` (3): `parse_attachment_segment`, `page_has_attached_to_layout`, `parse_attachments_page_attached_to_spatial`
  - `scripts/extract_loc_vhp_wwii_personal_narratives.py` (1): `write_veteran_csv`
  - `scripts/lambda_api_audit.py` (1): `stale_allowlist`
  - `scripts/suggest_group_aliases.py` (1): `format_yaml_additions`
  - `scripts/utils/benchmark_performance.py` (1): `get_memory_usage`
  - `src/dedup/find_duplicate_people.py` (3): `_get_person_titles`, `_names_within_distance`, `_check_proximity`
  - `src/dedup/find_duplicate_places_v2.py` (1): `_distinctive_start`
  - `src/dedup/merge.py` (2): `get_deletion_callback`, `load_person`
  - `src/enrichment/acquisition_fetchers.py` (8): `register_all`, `_nara_fetcher`, `_archive_org_fetcher`, `_openserp_fetcher`, `_http_only`, `_manifest_moved`, `_approved_manifest`, `_nara_object_urls`
  - `src/enrichment/award_sources.py` (2): `is_us_person`, `person_nationality`
  - `src/enrichment/bibliography_resolver.py` (2): `_verify_match`, `_verify_url_content`
  - `src/enrichment/enrich_write.py` (1): `save_enriched`
  - `src/enrichment/enrichment_gate.py` (1): `apply_enrichment_diff`
  - `src/enrichment/equipment_wikipedia.py` (4): `_enrich_one_equipment_file`, `_apply_equipment_wikipedia`, `get_equipment_wikipedia_image`, `enrich_all_equipment_wikipedia`
  - `src/enrichment/fetch_review.py` (2): `_register_content_hash_if_new`, `_load_events`
  - `src/enrichment/groups_wikipedia.py` (4): `_enrich_one_group_file`, `_apply_group_wikipedia`, `get_group_wikipedia_image`, `enrich_all_groups_wikipedia`
  - `src/enrichment/openserp_enrichment.py` (3): `_validate_before_write`, `enrich_one_person`, `search_academic_sources`
  - `src/enrichment/places_geo.py` (3): `_is_out_of_theater`, `write_geo_report`, `_asdict_report`
  - `src/enrichment/places_grok_geocode.py` (1): `_parse_geocode_reply`
  - `src/enrichment/situational_geocode.py` (5): `make_situational_geocoder`, `encyclopedia_context`, `grokipedia_context`, `_lookup_terms`, `_grokipedia_fetch`
  - `src/enrichment/unit_patch.py` (1): `_evaluate_patch_candidate`
  - `src/extraction/_entity_common.py` (1): `render_source_markdown`
  - `src/extraction/bibliography.py` (6): `_find_match`, `backfill_bib_titles`, `_backfill_one_bib_file`, `_repair_bib_title`, `_set_title_locked`, `_slugify`
  - `src/extraction/enrich_places.py` (1): `continent_of`
  - `src/extraction/equipment.py` (7): `_build_search_query`, `_run_openserp_search`, `_extract_images_from_pages`, `_extract_image_urls_from_page`, `_media_search_failed`, `_extract_media_with_openserp`, `_equipment_cache_key`
  - `src/extraction/logistics.py` (1): `_extract_logistics_with_llm`
  - `src/extraction/openserp_maps.py` (2): `_is_government_host`, `_get_event_context`
  - `src/extraction/people.py` (11): `backfill_people_identity`, `extract_people`, `_backfill_identity_locked`, `_check_if_processed`, `_extract_people_for_sub_event`, `_mark_event_processed`, `_record_recall_gaps_safe`, `_maybe_prefetch_enrichment`, `create_people_prompt`, `_partition_already_enriched`, `_already_enriched_on_disk_view`
  - `src/extraction/places.py` (5): `extract_places`, `_extract_place_for_sub_event`, `_observe_places_yield`, `drop_idless_related_places`, `create_place_prompt`
  - `src/extraction/search_external_maps.py` (6): `_validate_map_data`, `_check_relevance`, `_check_duplicate`, `_validate_image_url`, `_extract_loc_image_url`, `_is_photograph`
  - `src/extraction/source_recheck.py` (1): `set_sourced`
  - `src/extraction/source_section_articles.py` (1): `fetch_reference_articles`
  - `src/extraction/supplemental.py` (9): `_resolve_author_ids`, `_resolve_mentioned_people`, `_resolve_mentioned_organizations`, `_append_to_file`, `_append_locked`, `append_subevents_to_files`, `_resolve_entities_in_materials`, `_get_source_copyright_year`, `_filter_anachronistic_citations`
  - `src/extraction/supplemental_advanced.py` (2): `enrich_with_advanced_features`, `_is_us_government_work`
  - `src/extraction/weather_central.py` (3): `_filter_invalid_weather`, `create_weather_prompt`, `_is_valid_weather_mention`
  - `src/ingestion/doc_lifecycle.py` (1): `is_dispatchable`
  - `src/ingestion/prestage.py` (11): `prestage_dir`, `expand_archive`, `prestage_file`, `_observe_prestage_summary`, `_doc_id_for`, `_observe_expansion`, `_expand_rar`, `_extract_member`, `_bomb_reject`, `_declared_reject_reason`, `_copy_bounded`
  - `src/ingestion/web_video.py` (2): `capture_web_page_with_video`, `write_transcript_markdown`
  - `src/parser.py` (2): `_build_page_map`, `extract_page_markers`
  - `src/utils/content_source.py` (3): `parse_content_key`, `_parse_with_source_segment`, `_parse_legacy_content_key`
  - `src/utils/credit_gate.py` (1): `current_spend_usd`
  - `src/utils/custom_validators.py` (9): `sanitize_json_response`, `validate_data_with_custom_validators`, `_validate_ulid_fields`, `_validate_date_fields`, `_validate_url_fields`, `_validate_cross_references`, `validate_ulid`, `validate_iso_date`, `validate_cross_reference`
  - `src/utils/deterministic_ids.py` (2): `observe_embedded_ulid`, `verify_embedded_ulid`
  - `src/utils/entity_index.py` (4): `_build_from_s3_index_json`, `_build_from_s3_listing`, `_read_s3_ids`, `build_name_index_s3`
  - `src/utils/grok_models.py` (1): `transient_stop_class`
  - `src/utils/item_attempts.py` (1): `new_run_id`
  - `src/utils/job_queue.py` (1): `remove_job`
  - `src/utils/json_validator.py` (9): `_fix_invalid_ulids`, `register_pre_validation_hook`, `register_post_validation_hook`, `_parse_data_if_string`, `_run_custom_validators`, `_validate_against_schema`, `_run_hooks`, `enable_custom_validators`, `disable_custom_validators`
  - `src/utils/nat_lease.py` (2): `has_nat_demand`, `live_lease_count`
  - `src/utils/openserp_client.py` (2): `_wait_for_healthy`, `get_openserp_url`
  - `src/utils/referential_integrity.py` (1): `_repair_record_subevents`
  - `src/utils/text_utils.py` (1): `truncate_text`
  - `src/utils/url_hygiene.py` (2): `is_clean_url`, `_read_capped_body`
  - `src/utils/url_registry.py` (2): `should_examine`, `register`
  - `src/utils/wikimedia_client.py` (1): `wikipedia_json_or_transient`
- [ ] **`src/extraction/bio_enrich_parallel.py`**: left in place. Its only user is `people._maybe_prefetch_enrichment`,
  itself in the dead `people.extract_people` chain, so it becomes dead once that chain is removed (above). Its test
  `tests/test_parallel_bio_enrichment.py` is already in `archive/tests/`; archive the module with the chain.
- [ ] **`src/enrichment/source_acquisition.py`**: left in place, imported by the live
  `acquisition_fetchers.py`. Removing the `acquisition_fetchers` fetcher cluster (above) makes it dead: archive it with
  `tests/unit/test_source_acquisition.py` and the `plan_acquisition` test in `tests/test_bibliography_finds.py`.
- [ ] **`lambda_handlers/_handler_common.py`**: left in place. No live importer remains (the archived phase1/phase2
  handlers were its users); only its own tests use it. Archive it with its tests.
- [ ] **6 unused imports/locals (ruff F401/F841)**: `lambda_handlers/trigger_handler.py:500` `content_checksum`;
  `phase2_extract.py:1533` `process_chapters_parallel`; `phase2_extract.py:107` local `summary`;
  `phase2_retry.py:57` local `output_root`; `phase3_enrich_data.py:661` local `log`;
  `src/extraction/map_common.py:145` `write_json_with_lock`.
- [ ] **Owner decisions pending** (listed in xcut-unused.md, not archived): `src/loader` (module and tests),
  `failure_taxonomy`, `url_content_verdict` (also has an unused `json` import), and `table_merge_back`, where an
  unwired entry may be a wiring bug rather than dead code (decide: wire it or archive it).
  Also open there: `title_uniqueness.decide_identity`, `grok_client.extract_structured`, the donovan/eisenhower
  scrapers, and the one-off backfills `repair_date_duplicates.py` / `reverify_award_citations.py`.
- [ ] After each removal: update the docs that name the function (for example `API_REFERENCE.md:224`,
  `CODE_ARCHITECTURE.md:569`, `DOC_LIFECYCLE.md:160`).

## Work item: Entity links through shared sub-events (owner 2026-12-06, PHASE3_DECISIONS D38)

In progress (2026-12-06). JSON only, no dev-data migration. Order:

1. Writers stop minting `MentionID` (`entity_records.add_event_mention_outcome`, people, batch path).
2. Cross-record links hold entity ids: images, equipment, weather, maps store `PlaceID` / `DateID`
   instead of `PlaceMentionID` / `DateMentionID`.
3. Schemas, pydantic models, prompts and `types.py` drop the mention-id fields; mention items stay
   open so stored records with the old keys still validate.
4. Concurrent-write list merge (`record_delta`) and mention dedup work without mention ids.
5. Each sub-event of the Event record lists the ids of every entity linked to it (all entity types).
6. Re-run the book on dev.

## Work item: Cross-source episodes (owner 2026-12-06; design docs/current/design/CROSS_SOURCE_EPISODES.md)

Deferred until a second source that overlaps a corpus book is ingested (a NARA AAR, a German KTB,
a memoir): with one book there is nothing to link and nothing real to test against. All design
questions are answered. Order: (1) episode record + `EpisodeIDs` on sub-events; (2) citation-chain
links; (3) scored matching (place + date + units / people), weaker matches to a review queue;
(4) Grok confirms mid-score candidates. Later: an "undo" for a wrong link.

## Work item: Biography provenance, identity and languages (owner 2026-12-15, data review of USA-E-XChannel)

Found while the owner explored the S3 data of USA-E-XChannel after release 1.0. Owner decisions are
quoted.

**Status 2026-12-16:** items 1-12 and 14 are built (branch `fix/biography-provenance`, PR #776:
07f41d12, 67b29ae2, ab238054, 901ca1b3, 77de9098, 37e7f83c, 5568a56b, 8b115f24), deployed to
dev 2026-12-16; the data re-run follows on the owner's go (owner: no split of the earlier wrong merges, "this is a dev
environment").

- [ ] **OPEN - ABMC (item 13):** add the American Battle Monuments Commission database
  (weremember.abmc.gov) as a source for US war dead buried or memorialised overseas, once the site
  works again (owner 2026-12-15: "when it is back to working, we should include it"; re-asked
  2026-12-16: "Add ABMC to the to-do list"). Check it is back before building; details in item 13.

1. **Record every source's data; never resolve conflicts** (owner: "We should capture all data in
   Grokipedia and Wikipedia. If there are disagreements, we leave that to the user ... DO NOT RESOLVE
   CONFLICTS, simply record the data"). Today `enrich_biographies._merge_enrichment` only fills EMPTY
   fields and adds a `biography_sources` entry only when it filled one, so the second source is lost:
   Albert Speer's Wikipedia page (exact title, 0.9, born 1905, Nazi Party 1931) was fetched and dropped
   because Grokipedia (`Albert_Speer_(born_1934)`, the son) had filled every field first; Raymond O.
   Barton's Wikipedia entry is credited only `ranks` / `units_served`. Proposed (owner to confirm the
   shape): each `biography_sources` entry carries its full answer (`values`); top-level fields keep the
   first value recorded (never overwritten); a later differing value is noted (`differs_from`), not chosen.
2. **Per-source lookups** (owner: "yes, the fix would seem correct"). `_is_already_enriched` skips a
   person for good once `enriched` or holding a birth date / details, so a person found by one source
   is never asked of the other (Andrew B. Cunningham: Wikipedia only, Grokipedia never re-asked).
   Track each source per person (asked when, found + page / not found / failed); a source that answered
   is not asked again, a source that missed is asked again after the staleness window.
3. **Group affiliations** (owner: "Extract affiliation and if need create a People_Group, remember DRY").
   0 of 533 people have one: `prompts/biography.yaml` never asks for party / organisation membership and
   `_merge_list_fields` has no rule for it (only `title_memberships` fills the field). Extract them
   (name, role, dates, the sentence) from every biography source, merge with
   `people._merge_group_affiliations`, link / create the people group through the title-membership
   path, each citing its source page. Speer: NSDAP (National Socialist German Workers' Party /
   Nationalsozialistische Deutsche Arbeiterpartei); Cunningham: Royal Navy.
4. **Units and ranks dropped by extraction**: Cunningham's Wikipedia text names the Royal Navy, the
   Mediterranean Fleet, First Sea Lord and Admiral of the Fleet, yet his profile has no `units_served`
   or `ranks`. Read his cached extraction answer to tell a prompt miss from a parse miss.
   **Read 2026-12-15: a PROMPT miss.** The cached answer (DynamoDB api cache, rebuilt key of the
   1.0 prompt + the cached Wikipedia intro, revision 1381998123, 1,856 chars) has no `ranks`,
   `units_served` or `education`, though the text names Admiral of the Fleet, the Royal Navy, the
   Mediterranean Fleet, a destroyer, Stubbington House School and the training ship Britannia; the
   schema's examples were all US. Fixed in `prompts/biography.yaml` (rules for ranks of any
   service, units / ships / fleets / commands, schools). Also: the `role_type values: ...` rule
   was YAML-parsed as a mapping and sent to Grok as a Python dict; fixed there. The same defect is
   in casualties, dates, logistics, people, people_groups and supplemental prompts: fixed
   2026-12-16 (owner "fix them") centrally in `prompt_loader.rule_lines` (a mapping rule renders as
   "Key: value"). This re-keys those prompts' cached Phase 1/2 extractions: the next run of a book
   asks Grok again for them.
5. **Full Wikipedia text**: `_build_wikipedia_request` asks `exintro` (the lead section only; Barton:
   648 characters) and extraction cuts every source to 5,000 characters (`source_text[:5000]`). Fetch the
   whole article and raise or chunk the limit.
6. **Wrong-person matches**: `_match_grokipedia_page` takes the first slug with the surname and first
   initial; a qualifier ("(born 1934)") and the person's era are not checked. Owner: record it (the
   provenance shows the page); the matching itself is not to filter it out. Also found: "Gavin"
   (born 1964), "Robert A. Ballard" (born 1942). Wikidata (item 10) gives a cheap identity check.
7. **Dedup ties and rank** (Arnold): "Arnold" (General, 11 mentions) scored 1.30 against both
   "Edgar L. Arnold" (Capt.) and "Henry H. Arnold" (Lt. Gen.); `_limit_single_name_matches` keeps one
   best match and a tie goes to the first file alphabetically, so the general was merged with the
   captain (both people dedup runs, 2026-11-16 and 2026-12-10) and never with Henry H. Arnold. Rank is
   only used inside proximity scoring. Make rank a signal of its own (General ~ Lt. Gen.; General vs
   Capt. strongly negative); a tie is never broken silently (review or the Grok check, with the reason).
   Repair (when the owner says): split Capt. Edgar L. Arnold out; merge "Arnold" into Henry H. Arnold.
8. **Merged record name and status** (Barton): a merge keeps the primary's `name` and file and adds the
   other name to `aliases`, so "Raymond O. Barton" is an alias of "Barton". After a merge the record
   takes the most complete name (the others stay aliases; the file name follows the name, the PersonID
   is the identity); its `enrichment_status` is worked out from the merged record (Barton says
   `not_found` while holding a full biography, so a bare "Barton" will be searched again). Normalise
   branch names (U.S. Army = United States Army) so a rank is not recorded twice.
9. **Language belongs to the source, not the record** (owner: "A german book could easily mention any
   american general"). `source_language` is a constant "English" on people (`people.py:631`,
   `batch_parallel.py`), the first mention's language on places (`places.py:878`), "English" on groups
   (`enrich_groups.py:280`). Store the detected language on the book (Phase 0 `translation` detects it),
   per mention (from its book; its own when it keeps original wording) and per external source; the
   entity record has none (a derived list of languages if needed). Schema version bump.
10. **Foreign-language sources and native-language Wikipedia** (owner: "we should declare the original
    language? Do we ignore non-English findings? ... an excellent chance they might have an entry in
    their native language wikipedia"). Today: people Wikipedia is English only (`WIKIPEDIA_API` is
    en.wikipedia); Grokipedia is English only; OpenSERP searches are English and a non-English page is
    summarised "in English" with no language recorded. Add: the original language on every biography
    source and web find, an English summary marked as translated, a short original-language excerpt kept;
    for people not from the US / UK / Canada, the native-language article through the person's Wikidata
    item (sitelinks), extracted the same way; Wikidata's own structured facts (birth / death, "member
    of political party", P102) as a source needing no Grok call, and as an identity check (item 6).
11. **Scans offered (read-only, S3)**: every surname-only person record against its full-name candidates
    (ties, rank conflicts, merged records whose name is shorter than an alias).
12. **Awards and their citations** (Capt. Robert D. Rae, DSC). The owner's DuckDuckGo search "WWII
    Capt. R. D. Rae" returns homeofheroes.com, sonsoflibertymuseum.org, tracesofwar.com and
    valor.militarytimes.com (Hall of Valor) pages with his DSC and some biography; none reached the
    pipeline (no URL-registry record) and his records have neither the award nor the citation.
    (a) Awards from the book: `robert d rae.json` was made from Appendix I, the DSC recipients list
    ("Rae, Capt. Robert D."), yet has no `military_awards`; every person in an award list gets that
    award, citing the list's sub-event, with the (P) posthumous flag. (b) `_source_award_citations`
    runs only inside a successful biography enrichment (both Rae records are `not_found`) and only
    cites awards already recorded: run it for every person with an award, whatever the biography
    lookups found. (c) Dedup: "R. D. Rae" (la Fiere causeway) and "Robert D. Rae" were never paired;
    initials that agree with a full name, with the same rank and nationality, are a match signal.
    (d) Search: "R. D. Rae" was searched on 2026-12-12 (the degraded-engine day); its two web queries
    returned 5 results each and none reached Grok; "Robert D. Rae" has no search outcome recorded.
    Queries use the most complete name and the person's known awards ("Robert D. Rae Distinguished
    Service Cross"). A find still goes to the URL-review queue before it reaches the record.
13. **Burial and memorial sources** (Lt. Col. William L. Turner, DSC (P)). The owner's DuckDuckGo search
    "WWII William L. Turner" (5th link) returns project-legacy.org (veteran page with his burial plot);
    the American Battle Monuments Commission (ABMC) database, weremember.abmc.gov (search
    `https://weremember.abmc.gov/s?q=*&type=16&v=G&a=c`), was not working on 2026-12-15 - owner: "when
    it is back to working, we should include it". Nothing in the code uses ABMC (only the NARA record
    group listing). Add ABMC as a source for US war dead buried or memorialised overseas (cemetery,
    plot, row, grave, date of death, unit, awards), first for people with a posthumous award or a
    death in the book's period; add project-legacy.org pages as a known source. Each fact cites its
    page; the site's terms and robots rules are checked first. His record is `not_found` with no award
    (item 12(a): Appendix I lists "Turner, Lt. Col. William L. (P)").
14. **Missing search outcomes** (observability): "William L. Turner" (searched 2026-12-13) and "Robert D.
    Rae" have no line in `output/review/openserp_misses/`, so what their queries returned is unknown;
    "R. D. Rae" has one. Every searched entity gets an outcome line (queries, results, verdicts, why
    nothing was queued), whatever the outcome.

## Owner reminders

- **Rule (owner 2026-12-08): shared code changed -> deploy-all, then re-run from the earliest
  affected phase** (RUNBOOK "Re-run a Failed Phase"). The 2026-12-08 Phase 2 re-run ran deployed
  code on Phase 1 output made by the parser / notes code from before the G1 fixes: not an
  end-to-end test. Redo: deploy, clear the book's generated output and the DynamoDB run queues,
  re-run Phase 1, then 2, dedup, 3.

- **DONE in code 2026-12-09 (deploy pending) — Grok request provenance + xAI file clean-up.** Every
  batch file is named `wwii~<env>~<batch name>~<UTC>.jsonl` (`batch_api.request_file_name`; `~`
  is outside the slug set), archived on S3 under `grok-requests/` BEFORE upload (each line's
  `custom_id` is the answer's cache key: an answer traces to its exact prompt), and uploaded with
  `expires_after` 7 days (`BATCH_FILE_EXPIRY_HOURS`). S3 lifecycle `GrokRequestArchive`: Glacier IR
  at 30 days, deleted after `RequestArchiveExpireDays` (dev 90; prod 0 = kept).
- **DONE 2026-12-09 (owner go-ahead): 394 files (4.44 GiB) deleted, 9 kept (under 7 days old, or used by the pending round-4 batch). — was TODO (owner 2026-12-09) [MED · cost] Clean up the batch files already on xAI.** 402 files,
  4.85 GiB, never expiring (~$0.12/day), 400 named `batch_requests.jsonl` (no env). Delete every
  file older than 7 days that no unfinished batch uses. Needs the owner's go-ahead (permanent).
- **TODO (owner 2026-12-09) [MED · cost] Cross-task duplicate Grok requests once `multi_doc` is
  on.** Today one Phase 2/3 task per phase runs (`lock#<family>`), so an unanswered request is never
  sent twice. With `multi_doc`, books run the same phase at once and the shared kinds (places,
  equipment, units) can be sent again while the first batch is at xAI. Plan: a DynamoDB "sent" row
  per request (`request#<type>#<key>` -> batch id/name/env, conditional put), released when its
  batch fails or expires; a round waits on another task's batch instead of resending. Must be built
  before `multi_doc` is turned on.
- **TODO (owner 2026-12-09) [MED · cost/isolation] A separate xAI team for prod.** Files and
  prepaid credit are per team: with one team, dev runs share prod's file list and can drain prod's
  balance or trip its credit floor. Prod gets its own team, key secret and management key.
- **DONE (owner 2026-12-10) The xAI balance floor holds for the whole run; the cumulative budget
  is off.** Was: `credit_alert_usd` (10) below `credit_floor_usd` (50), and the only in-run guard
  was the cumulative `cost.budget_usd` counter (`credit#spend`), which reached $99.9998 since
  2026-12-03 and held Phase 3 at a $100 balance (reset to 0 by hand, old value in
  `tmp/credit_spend_before_reset_20261210.json`). Now: `api.grok.credit_warn_usd` ($60, above the
  floor) warns hourly during a run; under `credit_floor_usd` ($50) the ECS wrapper's balance monitor
  writes the funds-stop file named in the phase's environment (`grok_models.FUNDS_STOP_ENV`), and
  the phase's next Grok call (live, batch or `billed_post`) stops as `GrokFundsExhausted` (exit 80,
  book deferred `funding`, resumed after a top-up). The billing key stays in the wrapper only.
  `cost.credit_gating: false` in the deployed config. The balance is read every
  `balance_check_minutes` (15), so spend between two reads can take it a little under the floor.
  **Not covered yet (TODO, LOW):** the submit-only and retrieve re-run phase launches
  (`ecs_entrypoint` `run_submit_only` and the retrieve re-run `_run_child`) start no monitor and get
  no stop file; they are short and still checked at the start (preflight floor). Wire them to the
  same `_funds_stop_file` / `_start_balance_monitor` if they grow.
- **TODO (owner 2026-12-09) [LOW · quality/cost] Compare grok-4.3 with grok-4.7 by simulating our
  most complex request.** Owner: "I'd want to simulate our most complex request." 4.3 is the
  cheapest current model ($1.25/$2.50 per 1M in/out; 4.5-4.7 are $2/$6 and 4.7 reasons `high` by
  default: likely 3-5x per request). Step 1: pick the most complex request from the S3 request
  archive (`grok-requests/`) - the largest/most demanding kind (e.g. a whole-chapter `events`
  request; chapter2/chapter8 failed event coverage on 4.3). Step 2: send the SAME request to both
  models live (a handful of calls, cents to a few dollars), with each one's reasoning effort set
  explicitly. Step 3: compare against the source text: coverage, quotes found in the source,
  dates, identity echo, tokens and cost. Only a request type where 4.7 is clearly better moves
  (`model_map`); a model change is a new request (D39), so every moved request is paid again.
- **DONE in code 2026-12-10 (S3 data repaired; deploy pending): equipment mentions now take the book from `current_book` (event files carry no `metadata`), a casualty `event_context` names its book and chapter, and `mention_repairs` fills stored mentions from the EventID's event file (2,678 filled). — was TODO (found 2026-12-10, XChannel validation) [MED · provenance] 2,678 mentions have no
  `book` (mostly equipment; validate_phase2 A3 warning).** Each has its EventID, and an event
  file's folder IS the book slug: fill `book` (and `BookID`) deterministically in the link-step
  repairs, like quote_relocation / footnote_sub_events, then find the extractor that omits it.
- **DONE in code 2026-12-10 for 79 of 92: the check read the quote from `event_context`, which the schema gives no quote field (now the record's `original_text`); 19 records with no quote take their `description`, proven verbatim in the chapter. LEFT: 13 casualties whose description is a paraphrase - their source sentence needs Grok or a person (validate_phase2 still warns). — was TODO (found 2026-12-10) [MED · provenance] 92 casualty records with an empty `original_text`
  (validate_phase2 A3 warning).** Find why the casualty extractor stores no quote; a casualty
  figure must trace to its sentence.
- **TODO (owner 2026-12-09) [HIGH · cost/AV] Skip AV for figures derived from an already-scanned
  source; one ClamAV task per drained set.** (1) a figure read from
  `contentrepository/<book>/_figures/files/` and written to `output/images/files/` is registered
  as a trusted copy (figure key + sha256 of the bytes); the sync uploads it to `output/` only when
  the key is a real figure key and the bytes still match, recording the source as the image's scan
  provenance; every other binary is still staged in `unscanned/`. (2) the drain hands the whole
  queue to one ClamAV task (98 images took 5 Lambda-deadline-bound runs). (3) "scan started" stays
  an alert until 1 and 2 are proven on a real run, then becomes a log line (owner).
- **DONE (2026-12-10) [HIGH · dev cost/speed] The gate's test suite runs in parallel
  (pytest-xdist).** `scripts/gate.sh` (and so the deploy's QA step) runs `-n 8`
  (`GATE_TEST_WORKERS`, 0 = serial), CI `-n 4`; a FIXED count, never `-n auto` (24 workers ran
  this machine out of memory; 8 peak ~7 GB). Suite ~1,224 s serial -> ~120 s; the whole gate
  ~25 min -> ~4 min. Shared state fixed: `tests/conftest._fresh_entrypoint_lock_state` resets the
  entrypoint's lock globals per test, `test_removed_records_reach_s3` no longer depends on an
  earlier test sending the once-per-process `no_table` alert, the ReDoS timing check compares
  quarter vs full input (8x bound), each worker writes its own `logs/test-gwN.log`. Verified under
  `--dist load`, `loadfile` and `worksteal` (pytest-randomly is not installed; the distributions
  stand in for random order). `config.yaml` swap unchanged (the parent gate swaps once; workers
  only read). Pinned by `tests/test_parallel_test_runs.py`.
- **TODO (owner 2026-12-09) [HIGH · ops/security] Deploys must not depend on the operator's local
  AWS login.** `scripts/deploy_all.sh` runs on the owner's machine with AWS SSO credentials; on
  2026-12-09 the SSO token expired mid-deploy (`TokenRetrievalError` in the schema-upgrade check)
  and the deploy aborted. Enable the CI deploy path that is built but off
  (`docs/current/GITHUB_ACTIONS_AWS_SETUP.md`): (1) deploy the IAM stack with `GitHubOrg` set, which
  creates the GitHub OIDC provider and a least-privilege deploy role (`cloudformation/iam.yaml`) -
  the one step that needs admin credentials; (2) add `AWS_DEPLOY_ROLE_ARN` to the repo;
  (3) turn on the `deploy.yml` trigger so a commit that passes the pipeline tests deploys from
  GitHub with short-lived credentials; (4) every check `deploy_all.sh` runs (gate, trivy,
  schema-upgrade check, QA) runs in the workflow; (5) RUNBOOK: local `deploy_all.sh` becomes the
  documented fallback only. Starting a book's run (the trigger Lambda) is the only operator action
  left; moving that behind an API/UI is a separate decision. Do after the XChannel rebuild.
  (6) Today the deploy runs as the owner's SSO `AWSAdministratorAccess` (no deploy role exists, the
  script never assumes one): define ONE least-privilege deploy role (ECR push, the stacks,
  Lambda/ECS updates, the S3 config and schema-upgrade prefixes) that both GitHub (OIDC) and a
  local fallback deploy assume (`deploy_all.sh` calls `sts assume-role` first), and fail fast at
  the start when the session will not last a full deploy (~50 min).
- **TODO (owner 2026-12-08, D39) [HIGH · cost/provenance] Grok cache: key on the request as sent.**
  See `PHASE3_DECISIONS.md` D39. (1) Request-only kinds: key on the prompt WITH its identity block
  (`GrokClient.extract_json` keys them on the prompt before it); re-key, at no cost, the cached
  answers that echo their RequestID (they answered the full prompt). (2) The six callers with their
  own keys (`equipment_disambiguation._grok_cache_key`, `equipment.py` broad/refine/enrichment,
  `casualties.py`, `fetch_review.py`) add a hash of the prompt template. (3) Stamp model + prompt
  hash + date on every record built from a Grok answer. (4) With (1) done, `grok.identity_missing`
  only counts fresh answers that did not echo: check that alert's note still says what to do.
  Cost counted on dev 2026-12-08 (cache scan, 47,622 rows) - answers that would be asked again:
  `equipment_source_recheck` 3,385 (none echo), `equipment_disambiguation` 1,882 (none echo);
  `portrait_check` 60 all echo (re-keyed free). For the custom-key kinds the owner decides whether
  answers that echo are taken as answers to the CURRENT template (re-keyed free) or asked again:
  `equipment_refine` 5,429, `equipment_broad` 1,230, `casualties` 282, `equipment_enrichment` 53.
  Book-bound kinds without their own key (events, dates, places, people, ...) already key on the
  full prompt: no change.
- **DONE in code 2026-12-08 (deploy, then the clean-up below) — was TODO (found 2026-12-08, XChannel re-run) [HIGH · data] Fix the bibliography ID.** Now `deterministic_ids.bibliography_id(<file hash>)`; a stored record keeps its id (`bibliography._survivor_bib_id`); tests `tests/test_bibliography_deterministic_id.py`.
  `BibliographyID` is a random ULID minted on every build (`bibliography._build_bib_entry`:
  `new_ulid()`), while the file name comes from the citation (`_deterministic_bib_filename`). When
  the bibliography pass runs again in the same task (after each batch round) it rebuilds the
  record with a NEW id: the upload guard refuses it (`record_lock.key_collision`, 497 copies held
  under `needs-review/conflicting-shared-records/` on dev, identical except the id), and a
  citation has two ids (S3 vs the task's copy), so sub-event `cited_sources` can point at the one
  not stored. Fix: derive `BibliographyID` deterministically from the citation's match key
  (`deterministic_ids`, like EventID / ImageID) and keep the id a stored record already has. Then:
  clear `output/bibliography/` and the held copies, re-run the bibliography pass (cached answers),
  re-run the sub-event link step.
- **2026-12-09 second case, fixed in code:** `pietro_badoglio.json` (`role_type` answered as a list
  of two roles; now kept as comma-separated text, `BiographicalProfile._role_type_as_text`). The
  check below should also cover a model answering a LIST for a single-value field.
- **TODO (found 2026-12-08, XChannel re-run) [MED · data] Pydantic models stricter than the JSON
  schemas.** `werner_ostendorff.json` was refused (`people.person_invalid`): `Education.institution`
  was a required `str` in the Person model while the people schema allows null, so one
  education entry without a school made the whole person go unsaved. Fixed for `Education`
  (nullable). Check every extraction model against its output schema (a test that each model
  field's nullability matches the schema) so no other field drops a whole record.
- **DONE in code 2026-12-09 (deploy pending) — root cause: `scripts/update_lambdas.sh` updated a
  hand-kept list of functions that left out credit-check, clamp-pool, enumerate-pending, human-gate
  and price-refresh (all still on their first package), and the metrics API's handler
  (`scripts/view_metrics.py`) was not packaged. The list is now discovered
  (`scripts/lambda_targets.py`), every handler module is checked in the package before upload, and
  every function's CodeSha256 is checked after. Also 2026-12-09: a 413 on a batch upload is cut in
  two and resent (`GrokClient._resplit`, up to 4 cuts) instead of failing the run; a Phase 2 stop
  whose book is still queued says it resumes by itself (the scheduled reconcile relaunches it).**
  Was:
- **TODO (found 2026-12-08, XChannel re-run start) [HIGH · ops] The credit-check Lambda does not load.**
  `dev-wwii-credit-check` fails every call with `Runtime.ImportModuleError: No module named
  'lambda_handlers.credit_check'` (the deployed package lacks the module, or the handler name is
  wrong). The trigger then cannot read the xAI balance and launches anyway (`credit.gate_unreadable`
  warn); the task's own preflight still checks. Fix the package / handler, add a deploy check that
  every Lambda imports.
- **TODO (found 2026-12-08) [MED · ops] First Phase 2 task after a cold NAT fails its preflight.** The
  NAT gateway is created on demand (created 02:47:08, route switched 02:50:24); the task's "NAT
  ready" check passed and its first outbound calls (xAI balance, SNS publish) timed out 6-16 s later,
  so the phase stopped before any spend (correctly) and the alert reached nobody. A manual re-trigger
  worked. Make the preflight retry the connectivity-dependent checks for about a minute before
  stopping, and treat an alert that cannot be published as a reason to retry.
- **TODO (found 2026-12-08) [LOW · data] people_groups index entry for a deleted file.**
  `entity_index.load_skipped dir=people_groups key=kampfgruppe err=FileNotFoundError`: the purge left
  an index entry whose file is gone. Drop index entries whose file is missing when the index loads,
  and check purge_chapter_event's index cleanup.
- **TODO (owner 2026-12-07) [MED · ops] Slack notification for Phase 3.** Send a Slack message (and
  email, the project's two-channel rule: publish to `{env}-wwii-phase2-complete`, formatted by
  `{env}-wwii-slack-formatter`) when a book's Phase 3 starts, finishes (with its counts: records
  enriched, sources labelled, sub-event links, alerts raised) or stops / is held (with the cause and
  what to do). Today Phase 2 completion and failure alerts reach Slack; Phase 3 completion does not.
  Check which Phase 3 outcomes already publish before adding any, so none is sent twice.

- **Remove `LambdaExecutionRole` after the per-Lambda roles are deployed (two-release change, owner rule:
  never delete before the replacement is live).** Release 1 (this branch) moves every function to its own
  role and keeps `LambdaExecutionRole` + the `LambdaExecutionRoleArn` output in `cloudformation/iam.yaml`,
  unused (`tests/unit/test_lambda_roles.py` asserts no function uses it). Release 2: once release 1 is
  deployed and every function shows its new role, delete the role and the output, and change that test to
  assert they are gone.
- **Map interiors on dev: enabled 2026-12-03** (`map_features.enabled: true` in dev's `config.yaml`; paid
  Grok vision, 2-5 calls per map, once). Takes effect when `refactor/phase3` is deployed to dev; then run
  Phase 3 on `USA-E-XChannel` (about 30 maps, 90-180 vision calls).
- **Credit gating on in dev (owner 2026-12-03), `cost.budget_usd: 100`.** The budget is a cumulative
  ceiling on the `credit#spend` counter (dev's counter does not exist yet, so it starts at $0). Over
  budget, every Grok submission is held (funding) and alerted; raise the budget to resume.
- **TODO (2026-12-05, owner: "may make sense against bibliography data") [MED · licence] Check 1931–63
  US books against the copyright renewal records.** A US book published 1931–1963 is public domain unless
  its copyright was renewed; only ~25% were (NYPL). `copyright_calculator` presumes every one renewed, so most
  are marked copyrighted. Load NYPL's Catalog of Copyright Entries renewals
  (github.com/NYPL/catalog_of_copyright_entries_project, 1923–1977 book registrations + renewals) into a
  lookup and match the bibliography's 1931–63 US books by title + author + year. A found renewal confirms
  copyright; "no renewal found" can be a missed match, so it should give public domain only with a strong
  match (or hold the record for a person), like the Open Library edition rule. Free data, no Grok cost.
- **TODO (2026-12-05, owner: "not a priority right now") [LOW · licence] Confirm the copyright country
  rows.** `config/copyright_jurisdictions.yaml` 1996 home terms not verified from primary sources: life + 50
  for POL, CZE, CHN, NZL; life + 70 for NLD, BEL, NOR, AUT; life + 60 for IND. HUN and YUG/SRB were left out
  (not verified). A wrong term only matters for a foreign pre-1978 work whose author died 1926–1945.
- **TODO (2026-12-03) [MED · dedup review] Reclassify a referenced record.** The Dedup Review "reclassify"
  (e.g. a person who is really a unit) refuses any record that events reference, which is nearly all of them.
  Build the move: mint the new-type ID, repoint every event's sub-event ref from the old entity array to the
  new one (`people` -> `peoplegroups`, ...), record the old ID for provenance (the target schemas have
  `additionalProperties: false`, so this needs a schema field + version bump), take an undo snapshot first.
  Code: `lambda_handlers/dedup_ui_handler.py` `_reclassify` / `_refuse_if_referenced`.
- **Owner rule (2026-12-10) for the people-dedup items below: deterministic first, then answers the
  LLM already gave, and a NEW Grok call only as the last resort.** Most of the evidence a reviewer
  needs is already in the records Phase 2 wrote (`event_mentions[].original_text` with
  book/chapter/page, `biographical_profile.units_served` with `GroupID`, rank, positions,
  nationality, sub-event dates, co-mentioned people, cached Wikipedia/Grokipedia URLs). Use it before
  asking Grok anything. Today people dedup uses no LLM at all: Phase 3 runs
  `src.dedup.find_duplicate_people.main()`, which calls `generate_duplicate_report` without a Grok
  client, so the scoring is fully deterministic.
- **TODO (owner 2026-12-10) [HIGH · dedup review] A context card per candidate in the Dedup Review
  UI (deterministic, no Grok).** The UI shows a record's JSON and the reasons, not the evidence a
  historian decides on. For each person, show: 2-3 of its own quotes (`original_text`) with book,
  chapter and page; the date range of its mentions; its units served, linked to the people-group
  records; rank, positions, nationality; the people named alongside it; and the score broken down by
  reason (the `_score_pair` checks and their weights). All read from the records already on S3.
  Code: `lambda_handlers/dedup_ui_handler.py`; the score parts from
  `src/dedup/find_duplicate_people._score_pair` (return them per check, not only the sum).
- **TODO (owner 2026-12-10) [HIGH · dedup correctness] A group must not join two people the
  scoring kept apart.** `find_duplicate_people._union_find_groups` joins every linked pair, so a
  name that matches both "Robert J Smith" and "Robert M Smith" (e.g. "Bob Smith", two words, so not
  limited by `_limit_single_name_matches`) puts all three on one card, though the conflicting
  middle initial (`_check_conflicting_middle`) scored J and M as different people. One Merge click
  would merge all three. Never join two records into one group when the pair between them is vetoed
  (conflicting middle initial, different surnames, nationality); show the bridging record as a
  choice instead ("same as A / same as B / neither"). Test: the Robert J / Bob / Robert M case.
- **TODO (owner 2026-12-10) [HIGH · dedup review] Remove one record from a group's queue
  without acting on the group.** Today the UI acts on a whole group only: Merge (with unticked
  records left out), Skip/Dismiss (`_do_skip`: remembered as reviewed, group removed from the
  report) and Not Duplicates (`_do_exclude`). There is no way to take ONE record out of a group (the
  "Robert M Smith" a bridging "Bob Smith" pulled onto the card) and leave the rest for review. Add a
  per-record "Remove from this group" action: record the removed record against EACH other member
  as not-the-same (the exclusion store, so the next detector run does not offer those pairs again),
  rewrite the group in `duplicate_report.json` without it (drop the group when fewer than two
  remain), and keep the record itself untouched in `output/people/` (no delete). Take an undo
  snapshot first, like a merge, and log `dedup_ui.record_removed` (entity, record, group files).
  Same for every entity type the UI serves (people, places, groups, equipment). Code:
  `lambda_handlers/dedup_ui_handler.py` `_handle_action` / `_do_skip` / `_do_exclude` /
  `_remove_group_from_report`.
- **TODO (owner 2026-12-10) [HIGH · dedup] Rank as a real dedup signal, especially for
  common-named enlisted men (deterministic, from data Phase 2 already extracted).** Today rank is
  used once: `find_duplicate_people._rank_proximity_penalty` gives -0.6 / -0.2 when the two records'
  rank strings are disjoint AND their names appear close together in the text, and 0 otherwise. So
  across books or far-apart chapters rank counts for nothing, and the same rank never counts for
  anything. The extracted data has more than the scoring uses: each `biographical_profile.ranks[]`
  entry carries `date` and `branch`, and each `units_served[]` entry carries `from` / `to`.
  Build:
  1. **A rank table** (`data/ranks.yaml`, loaded the way the unit nickname table is): every
     written form mapped to one rank with its grade order and its class (enlisted / NCO / warrant /
     officer / general officer), per army: US (Pvt, PFC, T/5, Cpl, T/4, Sgt, S/Sgt, T/Sgt, 1st Sgt,
     M/Sgt, 2nd Lt / 2d Lt, ...), British and Commonwealth (L/Cpl, Bdr, ...), German (Schütze,
     Gefreiter, Unteroffizier, Feldwebel, ... Oberst, Generalleutnant), and others as they appear. Today
     `_RANK_TOKENS` has 18 English words, and "S/Sgt", "T/5" and "PFC" are not matched to anything.
  2. **Dated rank sequences.** With dates on both sides, a sequence that only goes up over time
     (Captain 1943, Major 1944) supports one person. A reversal (Major in 1943, Captain in 1944),
     or a gap no career covers in the dates given (a private and a colonel in the same year), counts
     strongly against, whatever the distance in the text. Without dates, use only the class: a
     private and a general with the same name are not one person. One move between classes is
     allowed: a battlefield commission takes an NCO to second lieutenant.
  3. **Enlisted men with common names need more than the name.** Thousands of "John Smith"
     privates served, and they rarely have a Wikipedia/Grokipedia page to settle it. For an
     enlisted or NCO record with a common surname (`_is_common_surname`), never auto-merge on the
     name or an alias. Raise the pair for review only with a corroborating signal at the smallest
     echelon (same company or battalion in `units_served` at overlapping dates, same sub-event, or
     same serial number if one was extracted). A same-name pair with nothing more stays out of the
     queue, so it doesn't fill the review with guesses.
  4. **Same rank counts for something only when it is rare.** Two generals with the same surname
     in the same army are a strong signal; two privates are not.
  5. **A bare "Sgt. Smith" stays ambiguous.** It links to at most one full name, as
     `_limit_single_name_matches` does today. It goes to the Robert J / Robert M choice card (the
     group-bridging TODO), never into a group with both. Its rank and the date of its mention can
     still pick out the right candidate.
  6. **The context card shows each record's dated ranks and units**, so the reviewer can see why
     rank counted.
  Tests: the US enlisted abbreviations; a promotion in date order versus a reversal; a private and
  a general with the same name; two "John Smith" privates in different companies with nothing else
  in common are not offered; the same company at the same date is offered.
- **TODO (owner 2026-12-10) [MED · people_groups dedup] The most complete unit name is the
  default.** For "115th", "115th Infantry" and "115th Infantry Regiment" the merged record should be
  named "115th Infantry Regiment". Today the shorter form usually wins:
  - The Review UI sorts a unit group's records alphabetically and pre-selects the first as the
    merge target (`dedup_ui_handler.py`, the `radio-primary` default `checked:(j===0)` after the
    `p.get("name").lower()` sort). "115th" sorts first.
  - Auto-merge keeps the first record in the report (`ecs_entrypoint._auto_merge_group` ->
    `merge_generic(..., 0, ...)`), whatever its name.
  - The survivor keeps its own name and the others become aliases (`merge_generic`, `name_fields`).

  Build one deterministic rule, used by both paths (DRY, in `src/dedup/`): the most complete form is
  the one whose words contain every other member's words, after expanding abbreviations ("Inf" /
  "Infantry", "Regt" / "Regiment", "2d" / "2nd", from the unit-key normalisation in
  `src/dedup/unit_key.py`). Ties go to the form with more mentions, then the alphabetical one.
  "Longest" alone is not the rule:
  - a longer name can carry noise ("115th Infantry Regiment, 29th Division, near St-Lô");
  - a longer name can be a different unit;
  - when no form contains all the others, nothing is pre-selected by this rule; the UI marks the
    group so the reviewer picks.

  In the UI, pre-select that record as the merge target, but the reviewer can still choose
  another. When the reviewer keeps a shorter record (for its ID or its data), offer to take the
  complete form as its name, with the short forms kept as aliases. Every alias must stay, so a
  search for "115th Infantry" still finds the record. Log the choice
  (`dedup.display_name_chosen`: rule, chosen, others). Tests: the 115th case; abbreviations
  ("115th Inf Regt"); a noisy longer name is not chosen; two names that do not contain each other
  ("115th Infantry Regiment" vs "115th Regimental Combat Team") are left to the reviewer.
- **TODO (owner 2026-12-11) [HIGH · NARA] Cascade through candidate record groups, ordered by
  stored success counts.** Today each citation gets ONE record group (the first matching pattern
  of `config/nara_record_groups.yaml`, a hand order), the NARA search is scoped to it
  (`recordGroupNumber=N`), tried twice (the footnote's first 100 characters, then `alt_title`), and
  a miss is cached for good: a citation in the wrong group (e.g. "First Army G-3 Jnl" in RG 407
  vs RG 338) can never be found. Owner: store the record groups that SUCCEEDED and use their counts
  to prioritise. Build:
  1. **Candidates:** the group written in the citation (truly cited), then EVERY matching pattern
     (not only the first), then an unscoped search as the last resort; capped (e.g.
     `nara.max_groups_per_citation: 3`, plus the unscoped try), every limit in config.
  2. **Success counts:** each APPROVED NARA find records which group the item is in
     (`record_group` of the catalog record, its `ancestors`), and a counter per (pattern, group)
     is incremented - DynamoDB `nara#rg_success#<pattern id>` (or a table in the bucket),
     deterministic, no Grok. A rejected find counts against the group for that pattern.
  3. **Order:** try the candidate groups by their success rate for the patterns the citation
     matched (Laplace-smoothed, so a new group is still tried; today's hand order breaks ties and
     is the prior until there are counts). Stop at the first verified find.
  4. **Misses per group:** a cached miss is per (query, group) with an expiry (the NARA counter
     TODO), so the next run moves to the next untried group instead of repeating.
  5. **Provenance:** the record stores every group tried, in order, which one found it, and why
     that order (the counts at the time).
  6. **Budget:** every try counts against the monthly NARA counter; with the AWS dataset (the TODO
     below) the cascade can run locally and only the final read uses the API.
  Tests: the order follows the counts; a new group is still tried; the cap; an approved find
  increments its (pattern, group); a rejected one counts against; the record lists the tries.
- **TODO (owner 2026-12-11) [HIGH · NARA] Investigate searching NARA's Catalog dataset on the AWS
  Registry of Open Data instead of (or before) the Catalog API.** Owner: "I wasn't aware of the
  AWS dataset." What it is (checked 2026-12-11): the full National Archives Catalog - descriptions,
  authority records, digital-object URLs (over 148 million), tags / transcriptions / comments - as
  JSONL in `s3://nara-national-archives-catalog/` (us-east-2, public, `--no-sign-request`), a US
  Government work, refreshed twice a year (the current one as of 1 March 2026), sponsored by the
  AWS Open Data programme (https://registry.opendata.aws/nara-national-archives-catalog,
  https://www.archives.gov/developer/national-archives-catalog-dataset). It is organised by record
  group (`descriptions/record-groups/rg_<N>/rg_<N>-<k>.jsonl`): RG 218 ~27 MB, RG 331 ~580 MB,
  RG 407 ~11.5 GB, RG 242 ~40 GB. Each line is one description (`record.naId`, `title`,
  `levelOfDescription` - series / fileUnit / item - `ancestors`, `physicalOccurrences`, access /
  use restrictions, digital objects). NARA's API terms point bulk users here. Why it matters: no
  10,000-queries-a-month cap for search (the API only for a fresh read of one record), no rate
  limit, no caching question (the data is published for download), and the record-group cascade
  becomes cheap (search several groups locally). Investigate:
  1. **Coverage for our citations.** Take this book's 759 NARA-only and 303 archival citations;
     for the groups they map to (218, 242, 331, 407, 549, 165, 18...) check whether the cited
     series / file units are described in the dataset (e.g. the 82d Airborne AAR, First Army G-3
     Jnl, SHAEF SGS file 381, CCS 126th Mtg) and at what level (a file unit, or only the series).
  2. **Search design.** Load only the groups we need (the WWII ones) into our own index: an Athena
     table over a copy in our bucket, or a compact search index (title, ancestors, dates, naId,
     digital-object count) built once per refresh; query it from Phase 3 deterministically.
     Compare its finds with the API's on the same citations.
  3. **Cost.** Storage of a copy (the WWII groups: tens of GB), the cross-region read (the dataset
     is in us-east-2, we are in us-east-1: does the sponsorship cover transfer, or copy once), the
     index build per refresh, query cost. Against the API's monthly cap and its higher tiers.
  4. **Freshness and provenance.** Twice-yearly snapshots: a find carries the snapshot date and
     the naId; the catalog URL is stable; re-read a find's current state with one API call when
     it is approved or shown (the cache expiry rule of the NARA counter TODO).
  5. **Licence and citation.** US Government work; cite as the registry asks ("National Archives
     Catalog was accessed on DATE from https://registry.opendata.aws/nara-national-archives-catalog").
  Outcome: a decision (dataset-first search with the API for single reads, or API only), recorded
  here, before the record-group cascade and the NARA counter are built. **Owner direction
  (2026-12-11): local search first, the NARA API as the last resort** - (1) the cascade runs over
  the local index (free, no cap); (2) the API is searched only for a citation the local index
  cannot find (a description newer than the snapshot), counted by the NARA counter; (3) one API
  read of a local find when it is approved or shown, to confirm its current state. **Update
  frequency (checked 2026-12-11):** the registry says "Biannual"; in practice irregular and per
  record group - authority exports 2020-11, 2021-08, 2022-01, 2022-07, 2024-03, 2024-09, 2025-04
  (a 20-month gap 2022-07 to 2024-03); current RG 407 files written 2026-04-09, RG 218 2026-09-28.
  So: store each find's group snapshot date (the file's date) with its naId, and refresh the local
  index per group only when that group's files change. **Owner (2026-12-11): a MONTHLY scheduled
  check for updates.** An EventBridge rule (`cron(0 6 2 * ? *)`, the 2nd of each month, a
  configurable schedule) runs a small job that lists `descriptions/record-groups/rg_<N>/` for the
  groups we index and compares each file's ETag / LastModified with a manifest we keep (DynamoDB
  `nara#dataset#rg_<N>` or a JSON in our bucket); for a changed group it runs that group's rebuild
  (Athena CTAS -> our Parquet) and records the new snapshot date; an unchanged month does nothing
  and sends nothing (a log line, no benign alert). It alerts only when a rebuild fails, or when a
  group we index disappears or shrinks sharply (a NARA reorganisation to look at). New groups our
  citations start to need are added by config, not code. **Size (checked 2026-12-11):** current
  descriptions by record group 857.7 GiB + by collection 26.3 GiB + authority records 223 MiB
  (~884 GiB uncompressed JSONL; NARA's "261 GB" is older); the 14 groups our citations map to are
  ~78 GB (RG 242 41 GB, RG 59 17 GB, RG 407 12 GB, RG 38 4 GB, RG 165 1.7 GB, the rest under 1 GB
  each). **Owner design (2026-12-11): Athena + DuckDB.** Athena (in us-east-1, reading NARA's
  us-east-2 bucket cross-region - owner: "just eat the cross-region costs", ~$0.02/GB, ~$1.50 a
  full rebuild + ~$0.40 of scan; possibly waived for a sponsored dataset) builds a slim Parquet
  index of the WWII groups (naId, title, level, ancestors' titles, dates, record group, location,
  digital-object count) into OUR bucket in us-east-1, per changed group; DuckDB queries it inside
  the Phase 3 task (from S3 or a local copy; full-text search with BM25 ranking over title +
  ancestors), deterministic, no Grok, no API call. Alternative to weigh: DuckDB alone for the
  build too (`read_json` over httpfs -> Parquet on Fargate): one tool, slower single-node build.
  Check: Athena cross-region reads, transfer cost, BM25 recall on green-book shorthand vs the API
  on the same citations.
- **TODO (owner 2026-12-11) [MED · RAG] Investigate S3 + DuckDB as the store for RAG / search.**
  Owner: "investigate using S3 plus DuckDB as a RAG." The recorded architecture decision (steering
  architecture-decisions: Storage) is PostgreSQL + pgvector on Aurora Serverless v2 (scale to zero,
  ~15 s cold start), with live search in Phase 2 behind API Gateway. Investigate the alternative:
  embeddings and the structured records as Parquet in S3, queried by DuckDB (its VSS extension:
  HNSW vector index; FTS: BM25; plain SQL for the entity / date / unit filters, e.g. "what
  happened on 24 October 1944") from a Lambda or Fargate task. Compare on: (1) cost at our scale
  (no database to run or resume; S3 storage + Lambda time) against Aurora's storage + ACU-seconds;
  (2) latency (DuckDB in a warm Lambda reading Parquet / a downloaded index, vs Aurora's resume);
  (3) the incremental-ingest rule (new items only, re-embed only changed content: how a Parquet
  index is appended and an HNSW index rebuilt); (4) concurrency and freshness for the paid API
  tier; (5) one engine shared with the NARA local index (Athena + DuckDB, the TODO above) - DRY;
  (6) provenance: every hit resolves to its EventID / Sub-eventID and citation, as today. Outcome:
  keep the recorded decision or change it (a decision for the owner, recorded in the steering
  file). Not blocking: the project's current focus is ingestion and data quality; RAG is built
  against the complete, schema-stable corpus.
- **TODO (owner 2026-12-11) [HIGH · cost/availability] Count NARA catalog requests per month,
  against a configured limit.** NARA allows 10,000 queries per month per API key (default tier;
  higher tiers 150,000 / 500,000 / 1,500,000 on request to Catalog_API@nara.gov); over it the key is
  BLOCKED until the 1st of the next month (https://www.archives.gov/research/catalog/help/api).
  Our only limit is a politeness throttle (`bibliography_resolver._nara_rate_limit`, 6 s between
  calls, ~600/h: 10,000 calls in under a day), and nothing counts the month: a 429 is handled as an
  outage, so we would learn of the cap only after the key is blocked. One book (USA-E-XChannel,
  2026-12-11) can use ~2,100 calls (2 per searched citation); a record-group cascade would double
  that. Build:
  1. **The limit in configuration** (owner: soft-coded, so it follows a raised limit):
     `nara.monthly_query_limit: 10000`, `nara.warn_at_pct: 80`, `nara.stop_at_pct: 95`.
  2. **One counter for the cluster**, like `credit#spend`: DynamoDB `nara#queries#<YYYY-MM>`,
     an atomic add per request, a new item each month (the month is in the key, so it never needs
     a reset). Count EVERY request sent - 200, 4xx, 429, 5xx, and a timeout after the request left
     (NARA does not say a failed call is free; counting it can only overstate). Only a request that
     never left (connect refused, DNS) is not counted.
  3. **Warn at `warn_at_pct`** (one alert per month: the count, the limit, the reset date, and
     "ask NARA for the higher tier"); **at `stop_at_pct` stop asking NARA** - the citations are
     `backend_down` (retried, never "not found") and the book is deferred `source_outage` until the
     1st, so the key is never blocked.
  4. **Every NARA call goes through it** (`_search_nara` and any other catalog request: the vision /
     digital-object reads, `nara_pull_list`), checked before the call.
  Also from NARA's terms (same page), for the owner: (a) "Please do not cache or store any content
  returned by the API" - we cache search results (finds and misses, `search_cache` "nara") and
  store a find's catalog URL and metadata on the record. Owner 2026-12-11: "why not good ones? a
  cached response reduces load on them." The likely intent is staleness, not load: the same page
  says the Catalog "is still under development and the content is always growing" (descriptions
  corrected, digital objects added, restrictions changed, records re-described), and content may
  not be modified or falsely represented as NARA's; for load they point to the full Catalog dataset
  on the AWS Registry of Open Data. Proposal: keep the POINTER of a find (NAID + catalog URL: a
  citation, stable); cache the CONTENT (title, description, digital objects) with a configurable
  expiry (e.g. `nara.cache_days: 60`) and re-read it after; give a MISS an expiry too (today a
  "not found" is kept forever, the riskiest entry, since NARA keeps adding records); ask NARA to
  confirm this reading. (c) Evaluate searching NARA's Catalog dataset on the AWS Registry of Open
  Data (S3; Athena or our own index) instead of the API: no monthly query cap for searches, the API
  only for fresh single-record reads - weigh against the record-group cascade, which multiplies
  API calls. (b) a service that uses the API
  must display "This product uses the National Archives Catalog API but is not endorsed or
  certified by the National Archives and Records Administration." - on the website when it
  launches. Ask NARA in the same email whether failed calls count. Tests: a request is counted,
  a never-sent one is not; the warn and the stop at the configured percentages; the stop defers
  the book; a new month starts at 0.
- **TODO (owner 2026-12-12) [HIGH · OpenSERP] Degraded search engines must never become answers.**
  Found 2026-12-12 (probes from the ECS NAT egress + OpenSERP's own logs, USA-E-XChannel Phase 3
  step 5): Google and Yandex answer CAPTCHAs, Baidu fails, DuckDuckGo is absent; only Bing answers,
  and OpenSERP's Bing engine searches the FIRST WORD only ("John W. Merrill Lt. Col. USA World War
  II military service" -> Bible Gateway "John 1"; "Carl Spaatz WWII general biography" -> Carl's
  Jr.). Our request is encoded correctly (`text=Carl+Spaatz+WWII+general+biography`); forcing
  `engines=` changes nothing. ~1,200 Google /goto links answered HTTP 200 (a CAPTCHA/consent page,
  not a redirect) and were dropped; the junk answers were cached for 14 days. Agreed with the owner:
  1. **Not cached when degraded:** a /goto that answers 200 is "Google did not answer"
     (service_outage: not cached, retried); an answer whose results all miss the query's distinctive
     words (e.g. the surname) is "engine degraded", not "nothing found" - not cached, retried.
     Healthy answers keep the 14-day window (owner: "I agree on the healthy").
  2. **Stop step 5 while degraded:** OpenSERP reporting CAPTCHA / degraded answers trips our breaker
     (as an OpenSERP outage does): the step ends and the book is deferred, no Grok spent on junk.
  3. **Upgrade OpenSERP** (v0.8.12, 22 commits behind v0.8.22) and re-probe the Bing first-word cut.
  4. **Clear the damaged cache:** OpenSERP answers cached during the degraded window are deleted, so
     those searches run again.
  5. **Permanent rejections (owner: "a permanent cache of banned, non-relevant URLs"):** a page
     rejected for an entity stays rejected for that (entity, page) permanently (today 30 / 90
     days); a SITE whose pages are rejected for N different entities and never accepted joins the
     existing permanent site denylist (`url_registry.exclude_domain`) with an actionable notice
     (N soft-coded in config.yaml; 5, owner-confirmed 2026-12-15). A page rejected for one person
     is never banned for everyone (it may be about someone else).
  6. **Change detection without ads (owner: "is the page updated, exclusive of advertising"):**
     `find_recheck` compares `find_pages.text_sha256`, which drops scripts and markup but keeps all
     visible text (ad copy, menus, related/trending boxes, cookie banners, counters, "updated
     today"), so those changes queue a false new find. Compute the checksum on the same content
     text Grok judges (`openserp_enrichment._page_text`: `_strip_html_boilerplate`), plus removal
     of elements whose class/id marks ads or promotions (ad, advert, sponsor, promo, cookie,
     newsletter, related) and iframes - ONE definition of "the page's content" for the verdict and
     the checksum. Existing approved finds are re-baselined silently on their first check under the
     new checksum (never queued as changed for that alone).
  Update 2026-12-12: items 1-4 done; OpenSERP is v0.8.22 (fork `elasticfusion/openserp`, branch
  `wwii/v0.8.22`). Google and DuckDuckGo now answer from the NAT. Bing still answers first-word
  junk from the NAT but correct results via Proton VPN (New York) and a residential Verizon line,
  with the same image and the same query hash: Bing treats the AWS egress differently, not an
  OpenSERP bug. Yandex CAPTCHAs from all three egresses (OpenSERP's browser is detected). Both are
  disabled (`OPENSERP_{BING,YANDEX}_DISABLED` in both OpenSERP task definitions, compute.yaml).
  Baidu is disabled too (owner, same day): from the NAT it answers mostly Chinese pages (Baidu
  Baike, social posts) of little value for US personnel, and finds are not translated. Remaining
  engines: Google, DuckDuckGo, Ecosia (DuckDuckGo and Ecosia both draw largely on Bing's index,
  which is why DuckDuckGo's answers look like Bing's from a non-AWS egress).
  Update 2026-12-15: items 5 and 6 built (`src/utils/page_rejections.py`, `src/utils/page_content.py`;
  tests `tests/test_page_rejections.py`, `tests/test_page_content.py`).
  5: a title / snippet NO is cached for good (10 years) under its verdict key (entity + its
  context: a new alias asks again); a NO on the page's OWN TEXT, or a page graded unreliable, is kept
  for good per (entity, `page_key`) whatever the context, and checked before any Grok question
  (read-only; the planner never writes). Only own-text relevance rejections count toward a site ban
  (not title NOs: a good site returns many namesake pages; not unreliable grades). Never banned: a site
  with any accepted page, a name that is not a plain host (it goes into a shell command in the notice),
  or a site under `openserp.site_ban_exempt` (.gov, .mil, .edu, wikipedia.org) or `open_blocklists`'
  exclusions (archive.org, ibiblio.org, gutenberg.org, hathitrust.org, ...). The ban is
  `exclude_domain` + an alert (Slack + email) naming `scripts/lift_site_ban.py <site>` (marks the site
  accepted, then lifts). `openserp.site_ban_entities` = 5 (owner-confirmed 2026-12-15). No site is banned
  in an environment until `scripts/lift_site_ban.py --backfill-accepted` has run once there (marks the
  site of every stored OpenSERP find accepted; `OBSERV page_rejections.backfill_missing` says so).
  6: one content definition (chrome, iframes, and class/id ad / sponsor / promo / cookie / newsletter /
  related elements removed) for the Grok page text and the re-check checksum; the checksum is taken
  of the page as fetched (`page_content_sha256` on the find; the kept copy has lost class/id to the
  sanitizer) and stamped `text_sha_algo`; a find kept or checked under the old checksum is
  re-baselined silently (`OBSERV find_recheck.rebaselined`), never queued as changed for that.
- **TODO (owner 2026-12-12) [EXPLORATION · OpenSERP egress] VPN to other regions and compare
  engine results.** Re-run the engine probe (Google, Bing, Yandex, Baidu, DuckDuckGo; the same
  three queries) through VPN exits in several regions (e.g. EU, UK, Asia) and from other AWS
  regions, to learn whether Bing/Yandex recover from some egress and whether Baidu turns on-topic.
  Outcome decides whether a different egress (region, Elastic IP, proxy) is worth its cost.
- **TODO (owner 2026-12-12) [PROD · OpenSERP updater] Before/after analytics before auto-promoting
  OpenSERP in prod.** Dev promotes a passing weekly OpenSERP build straight to the live service.
  For prod the owner wants to see before/after analytics first: per engine and per release, the
  probe verdicts plus pipeline metrics (rows per query, degraded answers, CAPTCHAs, finds queued,
  page verdict YES/NO rates, latency) for the old and the new image, side by side.
- **TODO (owner 2026-12-12) [OpenSERP · site reliability] Weigh SITES by their reliability before
  asking Grok.** Since 2026-12-12 the page check grades every judged page 1 (high) to 5 (low) as a
  source (`openserp_enrichment._PAGE_VERDICT_SYSTEM`); a page at or past
  `openserp.reliability_reject_grade` (default 5) is not queued; queued finds carry
  `reliability_grade` / `reliability_reason`. Every grade is a row of
  `output/review/site_reliability/<book>/<date>-<task>.jsonl` in S3 (site, url, grade, reason,
  relevant, model, entity). Next: once enough rows exist, compute per-site statistics (count,
  mean/median grade, spread) and use them BEFORE the Grok checks (e.g. skip sites with a
  consistently poor grade, order results by site grade, lower the Grok spend on known-good
  sites). Decide the minimum sample size per site and how a site's grade decays over time.
  Caveats for the analysis (reviews 2026-12-12): grades start with pages judged after this
  change (pages accepted earlier come from the URL-verdict cache and carry no grade); one URL
  judged for several entities is several rows (dedupe by url per site); a grade is the model's
  own report, which a page can try to steer - one signal, advisory, never a sole authority (a
  deterministic domain allow/deny list is the stronger control); a page rejected as unreliable
  is recorded in the URL registry as looked at and not relevant for its 90-day window, so
  lowering `reliability_reject_grade` later does not reconsider it within that window.
- **TODO (owner 2026-12-14) [OpenSERP updater · build host] Move the CodeBuild host to Amazon
  Linux 2023 (kernel 6).** AWS recommends moving off Amazon Linux 2. On an AL2023 host (cgroup v2)
  the docker daemon inside `aws/codebuild/standard:7.0` fails the sandboxed `docker run` with
  `unable to apply cgroup configuration: cannot enter cgroupv2 "/sys/fs/cgroup/docker" with domain
  controllers -- it is in threaded mode` (build ce73ad85, 2026-12-14): `--memory` / `--pids-limit`
  need the domain controllers. The sandbox check passed (its containers set no limits). Do: in
  `scripts/openserp_updater/buildspec.yml` pre_build, the docker:dind cgroup v2 setup (move the
  build's processes into a child cgroup, enable the subtree controllers) before docker starts
  (or a CodeBuild image with it), prove a limited container runs, then
  `HostKernel: LINUX_KERNEL_6` in `cloudformation/openserp_updater.yaml` (pinned, not LATEST) and
  `tests/test_openserp_updater.py`. Never drop the container limits instead (the sandbox runs
  untrusted upstream code).
- **TODO (owner 2026-12-14) [SEARCH · precision] Make every image search specific before the next
  fill.** Owner: "if we need to fine tune image searches to be highly specific in all cases, we
  should"; option 1: tonight's Phase 3 run keeps the cached queries, the specific ones are the
  default for the next fill. Today `search_queries/places.yaml` images are `"{name}" WWII
  photograph` / `"{name}" 1944 war photo` (no country or region: "Paris" also finds Paris, Texas) and
  `people_groups.yaml` images carry only `{nationality}` (no theater: the 101st in Normandy vs
  Bastogne). Do: a `{facts}` part for places (country, admin region) as people and equipment have;
  the book's context (its sub-event places and dates) for place and unit image queries and for
  Grok's photo check (the book-scoped search context item); the cache key is the query text, so
  deploy only between Phase 3 runs and expect the image part of the next fill to be searched anew.
- **TODO (owner 2026-12-15) [SEARCH · verify] Test the top-10-unique-links search on live data.**
  Built and deployed (`prefetch_search` / `_Unique`, `mode=balanced`, `results_per_query` 10);
  unit tests use fake engines only. Do, on the first fill after the deploy: (1) sample about 20
  cached searches (`openserp_search_v1` answers) and confirm each holds up to 10 distinct pages
  (`page_identity.page_key`) from more than one engine, ranked; (2) read `pages_continued` and
  `queries_issued` in `output/metrics/openserp_metrics.json` (how often a second or third page
  was needed, and the engine load per query); (3) watch the worker log
  (`/ecs/<env>-wwii-openserp-worker`) for blocked engines now that every query asks every
  engine; (4) compare the Grok link checks per entity and the YES share
  (`scripts/batch_verdicts.py`) with the 5-per-query rounds r1-r6 of 2026-12-15 (YES 35.8%);
  (5) confirm the planner sees a missing continuation page (`search_is_cached`) and a top-up
  asks it. Report the findings and any setting change (pages, limit, engines) to the owner.
- **TODO (owner 2026-12-15) [SEARCH · cost] A page visited once is never visited again.** Owner:
  "once a page has been visited, there is no reason to visit it again". Today a page on an entity's
  record or queued for review is never re-examined, but one only looked at (judged not relevant) is
  skipped for 90 days (`url_registry.RETENTION_DAYS`, `_find_known` "looked_at") and then fetched
  and Grok-checked again. Do: make "looked at" permanent per (entity, URL), keeping the 90-day
  window only where the entity's context changed (a new alias or book: the verify key already
  includes the context, `_verify_key`); fold into the 90-day soft-coding item below.
- **DONE 2026-12-15 (built; live test is the item above) [SEARCH · precision] Top 10 unique links per query, across engines.**
  Owner: "top 10 unique links, so if bing returns 10 links but overlaps with google, it should keep
  going until 10 is reached"; "the lower ranking by the search engine, the less relevancy". Today:
  `openserp.results_per_query` 5 in `mode=any` (the first engine that answers; no cross-engine
  merge). Do: `mode=balanced` (every approved engine, merged and de-duplicated by OpenSERP's
  `DeduplicateResults`), limit 10, and the next result page while fewer than 10 unique links
  remain (at most `max_result_pages`). Costs: about twice the Grok link checks, each engine asked
  every query (block risk), and the search cache is keyed on the limit, so every search is sent
  again: ship with the specific-image-queries item below, in one re-search.
- **TODO (owner 2026-12-14) [CONFIG · soft-coding] Soft-code every 90-day window.** One setting
  exists, `enrichment.re_search_after_days` (default 90), but only `src/enrichment/enrichment_gate.py`
  reads it. The same 90 days is hard-coded in: `openserp_enrichment._openserp_recently_searched`
  (`90 * 86400`: an entity is not OpenSERP-searched again for 90 days), `url_registry.RETENTION_DAYS`
  (a page looked at for any entity is skipped for 90 days, `_find_known` "looked_at"), and
  `openserp_enrichment._URL_FETCH_RETENTION_DAYS` (a fetched page's result is kept 90 days). Changing
  the setting today moves only the enrichment gate, so the four can drift apart. Do: read the value
  from config in all four places (one setting, or separate entity re-search / page re-examine
  settings: owner to choose), invalid values said and defaulted, plus a test that pins them
  together. Also sweep for other hard-coded windows (cache TTLs such as the 14-day
  `supplemental_material.openserp_cache_days` is already config; check the rest) and soft-code them
  the same way.
- **TODO (owner 2026-12-11) [EXPLORATION · TNA; priority not yet set] Explore resolving British
  archival citations against The National Archives (TNA, Kew) instead of NARA.** Background: the
  British Chiefs of Staff Committee papers ("COS (43) 416 (O)", minutes and memoranda: CAB 79 /
  CAB 80) and the British copies of the COSSAC/SHAEF records (WO 219) are held at TNA; NARA holds
  at most American copies (RG 218 combined chiefs, RG 331 COSSAC/SHAEF). This replaces the open
  record-group decision "British COS papers" (route them to TNA, not a NARA record group).
  What exists (checked 2026-12-11):
  - **API: yes.** The Discovery API (https://discovery.nationalarchives.gov.uk/API, listed at
    https://www.api.gov.uk/tna/discovery/) is open with a sandbox; it searches Discovery's 35M+
    record descriptions with paged results. No published rate limit or key requirement was found:
    ask discovery@nationalarchives.gov.uk before building on it.
  - **Downloadable index: no.** There is no counterpart of NARA's AWS open dataset. Discovery can
    export one search's results as CSV (one series at a time, e.g. CAB 80), and TNA's terms prohibit
    bulk downloads and web crawlers (cited in TNA FOI response
    https://www.nationalarchives.gov.uk/freedom-of-information/requests/cas-241528/). Reuse of their
    data is under the TNA Developer Licence
    (https://www.nationalarchives.gov.uk/documents/information-management/developer-licence.pdf):
    read it before storing catalogue entries.
  Proposed shape (to evaluate): British citations are usually exact (series/piece, e.g.
  `CAB 79/56`), so one targeted API lookup per reference, cached per reference (pointer = TNA
  reference + Discovery URL, stable; content with an expiry, as proposed for NARA), counted against
  a soft-coded limit in config.yaml, with provenance of the lookup on the record. To explore: hit
  rate on the book's COS/CAB/WO citations, the API's real limits, licence terms for a public site,
  and whether the record-group cascade gains a "TNA" branch for British series.
- **TODO (owner 2026-12-11) [HIGH · provenance] Strengthen the split of a footnote into its
  citation and its prose.** Example: chapter 8 n. 53, "82d Div AAR. At noon, 8 June, the division
  reported still only 2,100 effectives—or less than a third of its combat strength." Today the
  deterministic pass (`bibliography._note_to_material`) stores every footnote whole as a
  `document_reference`; the Grok overlay (`supplemental._route_one_material`) classes it `hybrid`
  and writes the prose to the chapter's notes-event (`chapter8full-notes-event.json`, sub-event
  `3YNMFC0034W33VPZMC3HPM699E`), but:
  1. **Trim the stored citation.** The bibliography record (`bib_2b7a5648262a8bb1`) keeps the whole
     note, prose included, so the NARA query (first 100 chars) carries "At noon, 8 June, the
     division reported...". When a note is a hybrid, store the citation half ("82d Div AAR.") as
     the record's search text, keeping the full note on the mention (`original_text`) for
     provenance. Deterministic where possible (the citation ends at the first sentence that
     carries the citation signals); the Grok class decides only when it is ambiguous.
  2. **Link the prose to its source.** The notes sub-event has `BibliographyID: null` and
     `source_label: "secondary_uncited"` although the note names its source: the overlay's
     `_BibliographyID` is empty because the deterministic pass wrote the record. Fill it
     deterministically from `note_identity` (book, chapter, note number - the same key both
     share) and label it cited.
  3. **Extract entities from notes sub-events.** Its `peoplegroups`, `dates`, `casualties` are
     empty: "the division" is not the 82d Airborne, "8 June" is not a date, the 2,100 effectives are
     not a strength. Run the same entity extraction as for main-text sub-events, resolving "the
     division" through the citation's unit, so "what happened on 8 June 1944" finds it.
  4. **Expand unit names from our own records.** Grok's `alt_title` says "82nd Division After
     Action Report" (the 82d was the 82d Airborne Division in 1944). Map "82d Div" to the
     people-group record's full name deterministically before (or instead of) asking Grok, and
     use it in the NARA query.
  Tests: the 82d note end to end (citation trimmed, prose linked and labelled cited, 82d Airborne
  + 8 June 1944 + strength extracted, NARA query "82d Airborne Division after action report").
- **TODO (owner 2026-12-11) [HIGH · review with the owner] Walk through the NARA search logic
  together.** Owner: "I want to walk through the NARA search logic again." Cover, with the code and
  this run's numbers in front of us (USA-E-XChannel Phase 3, 2026-12-11: 1,204 citations; 759 went
  NARA-only as archival papers and produced all 23 finds now waiting for review; record group
  identified for 700; 340 not found; 97 "backend down"; 0 resolved until a find is approved):
  (1) routing - which citations reach NARA: `_is_archival_paper` / `_resolver_for`,
  `_is_nara_searchable` + `_NARA_INDICATORS`, `_pick_resolver`; (2) record-group identification -
  `_identify_record_group` and `src/enrichment/nara_record_groups.py` (deterministic first, when
  Grok is asked); (3) the catalog search itself - `_find_in_nara` (query building, what is sent to
  the NARA API, digital objects `_nara_digital_object_count`, `_nara_match_context`, the cache and
  `_nara_not_asked`), and when a hit is Grok-verified; (4) what a find becomes - review queue,
  approval, the pull list (`nara_pull_list.py`) for records with no digital copy, and
  `nara_vision.py`; (5) why 340 were not found and which service the 97 outages were; (6) what
  provenance each step stores on the record. Outcome: the owner's decisions on what to change,
  recorded here.
- **TODO (owner 2026-12-11) [LOW · portability] No hard-coded war, theater or dates in the
  code.** Owner: "Remove all hard coded dating and reference to WWII, ETO, etc... move to
  configuration files." The code names the war and its theaters directly (e.g. "WWII" in search
  queries and prompts, "ETO"/"ETOUSA"/"SHAEF" in the NARA indicators and citation patterns of
  `bibliography_resolver`, 1939-1945 date bounds, "WWII map" in `openserp_maps`). Move every such
  value into configuration (a corpus profile: the conflict's name, date range, theaters,
  commands, archival series), read through one loader, with the current values as the WWII
  profile, so another conflict or period is a new profile and not a code change. Inventory with a
  grep first (WWII, World War, ETO, SHAEF, 19[34]\d, ...) and list what each use does.
- **DONE (owner 2026-12-11) Archival papers are looked up in NARA only.** `bibliography_resolver
  ._is_archival_paper` (an archival signal - RG, file, military document type, CCS/JCS/COS series,
  minutes, KTB - and no published-work one, a page or volume): `_search_in_order` uses the
  `archival_paper` order, NARA alone (record group still identified), whatever route the citation
  came by; no web search, archive.org or LLM search, so no Grok verification of web results. On the
  S3 bibliography: 719 of 1,204 citations are papers. A letter quoted in a published book (a page
  number) keeps the full search, as do the online collections (FRUS, Hansard, DGFP, the official
  histories, the Foreign Military Studies "MS # B-441"); a paper typed as a book gets no Open
  Library / bookseller search and is routed to the archive resolver (record group identified).
  `grok_client` no longer warns "very short response" for a one-word YES/NO verdict. Known edge
  (review): a published diary cited with no page ("Halder Diary") is NARA-only; 25 of the 719
  papers rely on Diary/Cable/Memo alone and the sample was archival. Was the TODO below.
- **TODO (owner 2026-12-11) [HIGH · cost/time] Archival citations are not web-searched and
  Grok-verified.** Cross-Channel Attack's bibliography_resolve ran 11.3 h and resolved 0 of 1,479:
  CCS/JCS/COSSAC/SHAEF papers are archival documents, not online, yet each was searched through
  OpenSERP and every result sent to Grok to verify (about 2,776 yes/no calls, about $4, 2,723 NO,
  e.g. "JCS 167/5, 10 January 1943" against a 1945-47 book). Route a citation that is an archival
  document series (the `_STRUCT_PATTERNS` series of `bibliography_resolver`) to the NARA/archival
  path only (record group identification, `nara_pull_list`), never to web search + verify; count
  them as `archival` in the summary, not "not found". Also: (1) the search results carry
  `https://www.google.com/goto?...` redirect URLs (url_hygiene should resolve or drop them before
  verify); (2) `grok_client` logs "API returned very short response" as a WARNING for every
  one-word verify answer (2,776 overnight) - a benign warning (owner rule): skip it when the
  caller asked for a one-word verdict; (3) footnote cross-references ("See above, Ch. IX, n. 31",
  "ROUNDUP Plan cited n. 18") are kept as narrative notes but should link to the note they point
  to (provenance); (4) `ecs_entrypoint._get_openserp_alb_dns` repeats
  `openserp_client._get_task_url` (DRY: use the client's); (5) some bibliography records whose text
  is narrative ("General Montgomery came to this post with a brilliant record...") count as
  citations through their structured fields (citation.title etc.): check what put those fields
  there. The routing part of this TODO is DONE (above).
- **DONE (owner 2026-12-11) Archival citations are no longer moved out as narrative notes; a
  replaced OpenSERP task is followed.** `bibliography_resolver._STRUCT_PATTERNS` recognises the
  strategic-planning document series (CCS/JCS/COSSAC/JB/ABC/OPD..., meeting minutes, directives,
  KTB). 197 of the 472 records Cross-Channel Attack's run had moved to `narrative_notes/` were
  citations by the fixed rule and were moved back (`output/bibliography/` 1,206,
  `narrative_notes/` 275; list in `backups/pre-phase3-20261210/restored_bibliography_20261211.txt`;
  the originals also stay in `relocated/bibliography/`). OpenSERP: `openserp_client.rediscover` /
  `current_url`; both breakers and every step's start check follow the service's new task before
  stopping the phase. `review_queue.json` restored to 421 rows (stored + held copies).
- **TODO (owner 2026-12-10) [HIGH · Phase 3 start-up] Retry the xAI balance read before
  deferring the book.** The first Phase 3 start on 2026-12-10 (task `a95e6694…`) read the balance
  about 6 s after the NAT default route became active and got one `ConnectionError` on the team
  lookup (`GET /v1/api-key`); `src/utils/grok_balance._get` makes ONE attempt (timeout `(5, 15)`)
  and raises `BalanceUnreadable("connectivity")`, so the whole launch was thrown away
  (`queue.enrich_deferred`, about 7 minutes and a NAT with a 4-hour lease floor) and the book waited
  for the hourly reconcile. A second start 2 minutes later read $105.28 at once. Retry
  connectivity failures (transport errors, 429, 5xx) 3 times with backoff (2, 5, 10 s) inside the
  balance read, logging each retry (`grok.balance_retry`: attempt, reason); defer only after the
  last. Never retry a `config` failure (401/403, bad JSON): that does not fix itself. Tests: one
  `ConnectionError` then 200 reads the balance; three failures defer as today; a 401 is not retried.
- **TODO (owner 2026-12-10) [HIGH · Phase 3 start-up] The task's nat-manager call must wait as
  long as the Lambda can take.** `ecs_entrypoint._invoke_nat_manager` uses a default boto3 Lambda
  client (60 s read timeout, legacy retries). On 2026-12-10 the trigger's create took 165 s
  (VPC endpoints + NAT, nat-manager REPORT `Duration: 165060 ms`), and the task's own create call
  failed after about 6 minutes with `InvalidSignatureException: Signature expired` (signed 19:15:45,
  received 19:21:33); the retry 10 s later succeeded in 3 s. Give that client
  `botocore.config.Config(read_timeout=<nat-manager timeout + margin>, connect_timeout=10,
  retries={"max_attempts": 0})`, with the outer `_nat_attempt` loop the only retry, so a slow
  create is waited for once instead of re-sent with a stale signature. Read the timeout from the
  function (or the template) rather than hard-coding it. Also check why the task's request took
  6 minutes to arrive while the trigger's create was running (nat-manager reserved concurrency of 1
  queuing the second call?) and say it in the log (`nat.create_waiting`). Test: the client
  config; a slow invoke is not retried by botocore.
- **TODO (owner 2026-12-10) [LOW · alerts] No warning for an OpenSERP task that is still
  starting.** Each Phase 3 start scales OpenSERP from 0 to 1 and polls for its IP; the first poll
  logs `openserp.ip_discovery status=warn reason=no_running_task` ("If this persists, check...")
  although the task is still starting (ready 32 s later on 2026-12-10). That is a warning for a
  normal state (the owner rule: no benign alerts). Warn only when no task is RUNNING after the
  expected start time (e.g. 120 s, configurable), and log the normal wait as INFO
  (`openserp.starting`, waited_s). Code: `ecs_entrypoint._warn_openserp_ip` and its 3 callers
  (~line 1492-1512). Test: a task that is RUNNING on the third poll logs no warning.
- **TODO (owner 2026-12-10) [MED · data integrity] Book manifests must follow every delete, and
  Phase 3 checks them before it downloads.** On 2026-12-10 a manual clean-up deleted 184
  duplicated figure records from `output/images/` but left their names in the DynamoDB manifest
  `book_manifest#USA-E-XChannel#images`; the next Phase 3 tried all 184 and logged 184
  `download.file_missing` errors (one reached Slack). No data was lost (they were the duplicates);
  the names were removed by hand (list in
  `backups/pre-phase3-20261210/manifest_removed_images.txt`). Build: (1) every delete of a manifested
  record, pipeline or operator script, goes through one helper in `src/utils/book_manifest.py`
  that deletes the S3 object and removes the name from the manifest together (no script deletes
  manifested keys directly); (2) Phase 3's scoped download (`ecs_entrypoint`, the
  `phase3.scoped_download` step) first compares each manifest with an S3 listing and sends ONE
  alert per entity type with the count and the first names missing (`book_manifest.stale`, with
  how to fix it), downloading only what exists, instead of one `download.file_missing` per file.
  Tests: a delete through the helper leaves no manifest entry; a stale manifest gives one alert
  and no per-file errors.
- **TODO (owner 2026-12-10) [MED · dedup] A nickname table for people (deterministic).** There is
  one for units (`data/unit_nicknames.yaml`, `src/dedup/unit_key.py`) but none for people, so
  "Bob Smith" and "Robert Smith" are linked only by the surname and fuzzy similarity. Add
  `data/person_nicknames.yaml` (Bob/Robert, Bill/William, Dick/Richard, Ike/Dwight, ...) as a
  scoring signal that raises the pair for review, never an auto-merge by itself; load it the way the
  unit table is loaded (missing or unreadable holds the step loudly).
- **TODO (owner 2026-12-10) [MED · dedup] Use unit evidence over time (deterministic, from
  `units_served` and the sub-event dates Phase 2 already extracted).** Today a shared unit is only a
  small bonus (`_shared_unit_affiliation`), and different units never count against a match. Add:
  the same unit at overlapping dates counts more for a match; different units of the same army at
  the same date counts against it. It must be time-aware, because people change units, so with no
  dates on either side it stays neutral.
- **TODO (owner 2026-12-10) [MED · dedup safety] An alias auto-merge on a common name needs
  corroboration.** After the reviewer merges "Bob Smith" into "Robert J Smith", "Bob Smith" is an
  alias, and `src/dedup/exact_match.auto_merge_rule` (ALIAS) would auto-merge every later
  "Bob Smith" from any book, unless a fact such as nationality conflicts. For a common surname
  (`find_duplicate_people._is_common_surname`), require a corroborating signal (a shared unit at
  overlapping dates, a shared Wikipedia/Grokipedia URL, overlapping events) before an alias
  auto-merge; otherwise send the pair to review.
- **TODO (owner 2026-12-10) [LOW · dedup, after the items above] Grok as an adviser for the pairs
  still ambiguous, never the decider.** Only for pairs left after the deterministic rules, and only
  once the context card exists: send that card (the quotes, units, dates already extracted) in
  batch mode, cache the answer with its request provenance (BookID/RequestID echo,
  `src/utils/request_identity`), and show it in the UI as a recommendation with its reasoning. It
  never merges or excludes by itself. Reuse a cached answer for the same pair and the same evidence;
  ask again only when the evidence changed (D39). Do NOT switch on the dormant
  `find_duplicate_people._verify_ambiguous_matches` as it is: it auto-excludes on a "NO", sends thin
  context (3 positions, 3 event names, nationality) and logs its own failures at debug level only.
  Retire it, or rebuild it to this design.
- **DONE 2026-12-03 (speech-to-text goes through `grok_client.billed_post`: estimated from the WAV's length at `credit_gate.STT_USD_PER_HOUR` $0.10/h, override `api.grok.pricing.stt.usd_per_hour`; released on a non-200). Was: TODO (2026-12-03, owner: "fix video transcription") [MED · cost] Gate the xAI speech-to-text
  call.** `src/ingestion/web_video.py` `GrokSttTranscriber._request` posts the video to `/v1/stt`
  without the credit gate, so it is the one billed xAI call `cost.credit_gating` does not hold. Needs
  the STT price (per audio minute) in `credit_gate.DEFAULT_PRICING` (or `api.grok.pricing`), an
  estimate from the media duration, and `credit_gate.reserve` / `held_stop_class` before the POST
  (release on a non-200).
- **TODO (2026-12-03, owner: "fix validation checks") [MED · data quality] The post-sync Phase 3
  validation checks the whole corpus, not the book.** `scripts/validate_phase3.py` runs on every
  downloaded record, so book A's run can quarantine (or, for a corpus-wide failure such as a dangling
  count, retry and then hold) because of book B's records. Scope the checks to the book's own records
  (the book manifest / the records whose event mentions carry its EventIDs), keep a corpus-wide audit
  as a separate scheduled check, attribute the dangling-reference failures to their records, and
  remove a book's stale needs-review record when a later run passes.
- **TODO (2026-12-03) [LOW · Phase 2] Wikimedia User-Agent contact.** Wikimedia's policy asks for a
  User-Agent with a working contact. `src/utils/wikimedia_client.USER_AGENT` takes it from the env var
  `WIKIMEDIA_CONTACT` (an email or URL) and falls back to the GitHub repo URL, which is no contact if the
  repo is private. Set `WIKIMEDIA_CONTACT` in the ECS task definitions (`cloudformation/compute.yaml`) and
  `.env.example`.
- **TODO (2026-12-02) [LOW · data quality] Place bounding boxes are +-0.9 deg in longitude at every latitude
  (narrower in km away from the equator); widening needs a backfill of existing places.** `geo.bounding_box`
  keeps the old size so the corpus holds ONE box size. Widening it (e.g. 0.9/cos(lat)) without re-deriving the
  boxes of existing places would leave two sizes.

---

## Phase 3 review 2 findings (2026-12-03, HEAD 9b9b29d0; full reports tmp/p3review2/reports/, summary tmp/p3review2/REVIEW.md)

> **Grouped 2026-12-07 (owner accepted the plan):** every open item below is tagged. **[G1]** changes what
> the pipeline extracts, asks Grok, caches, merges or stores: fixed BEFORE the one re-run of
> USA-E-XChannel (90 items). **[G2]** does not change stored data (security, infrastructure,
> observability, performance, scripts, tests): any time (225). **[G3]** can only be judged after
> the re-run (3). Order: G1, re-run once, then G2 while reviewing the results. Classified from
> the item text; a few G1/G2 picks are borderline and may move.
>
> **G1 status (2026-12-07):** 68 fixed ([x]; several were already fixed in the code and got tests),
> 22 partly fixed (what is left is named on the item), the rest open. Review follow-ups not yet
> done: the retrieve-only batch path still maps unechoed kinds by position (the in-task path refuses
> it); a schema-invalid structured answer is evicted and re-asked every batch round with no cap;
> `answers_partly_cached` may be noisy. Owner questions raised: strict licence allow-list (913);
> Q14 (images that are not the person: needs a vision check = new Grok cost); Q18 (Wikimedia 403
> stops the run) lives in `wikimedia_client.py`, not done; Q7 (request-bound geocoding) changes the
> places prompt and cache key, not done.
>
> **Done 2026-12-07 (before the re-run):** Q14 Grok vision check of Wikipedia lead images on people and
> units (`portrait_check`, NO discards); Q7 request-bound geocoding (`place_geocode`, RequestID in
> geocode provenance; no BookID: place coordinates are cross-book); Q18 a Wikimedia 403 stops the run
> and holds the book (EXIT_CONFIG), disambiguation pages skipped in `_wikipedia_common`; item 913 map
> licence derived from the site licence type (`config/map_licences.yaml`) unless the host is
> government or a listed public-domain host; the two review follow-ups (one shared id-alignment rule
> for both batch paths; a schema-invalid structured answer re-asked once). The 129 old image records
> were deleted from dev S3 and `output/images/index.json` emptied (restorable from versions).
> Open: owner rule "no licence text = assumed public domain" (2026-12-04) still applies to maps;
> non-commercial maps are allowed with a "non-commercial use only" reason (no reuse field yet);
> disambiguation is not checked in the people / places / equipment Wikipedia lookups; a 403 on an
> image download (upload.wikimedia.org) does not stop the run.

Second comprehensive review of the Phase 3 import closure (231 files, ~100k lines: `phase3_enrich_data.py`, `openserp_worker.py`, `phase3_enqueue_openserp.py`, the Phase 3 paths of `ecs_entrypoint.py`, the Phase 3 operator scripts, and the shared code they import; Lambda handlers and Phase 0/1/2 are out of scope except imported code). 18 reports: 12 code, 5 security, 1 cross-cut (observability, ULID/schema, DRY). Raw count before dedup: 564 findings per `REVIEW.md` (code 487 = C3/H60/M253/L171, security 77 = H5/M30/L42), plus about 40 cross-cut items that `REVIEW.md` does not total. After dedup: 490 entries (CRITICAL 3, HIGH 70, MEDIUM 241, LOW 176). Defects reported by several reviewers are one entry that cites every location at the highest severity given; a pattern at many sites is one entry (listing the sites, or the count and the report that lists them); false positives and checked-and-fine items are dropped. HIGH grew because the cross-cut systemic findings and several multi-site patterns were added or promoted; LOW entries for silent handlers are grouped per report. A cut line ends with `[full: <report>]`. The credit_gate `reserve` ConditionExpression finding is fixed (2026-12-03). Not run, only read: no reviewer had the MCP graph (callers are grep-based) and nothing was run against AWS or Grok.

### CRITICAL

**Cost / credit gate**

- [X]  FIXED 2026-12-03 (condition `attribute_not_exists(spend_usd) OR spend_usd <= :room`, room computed client-side, a request over the whole budget held before the call, moto test tests/unit/test_credit_gate_dynamo.py). src/utils/credit_gate.py:291-301,311-315 - reserve() ConditionExpression "if_not_exists(spend_usd,:z) + :c <= :b" invalid in DynamoDB (arithmetic/if_not_exists only in UpdateExpression; reproduced with moto "Cannot parse condition"): every reserve() fails, with credit_gating true every Grok call held; reserve_failed note blames DynamoDB access; tests use MagicMock; not deployed yet - ConditionExpression="attribute_not_exists(spend_usd) OR spend_usd <= :room" with :room = budget - cost (Decimal) plus client-side cost > budget hold; add moto/DynamoDB Local test

**Wrong data / licence**

- [X]  FIXED 2026-12-03 (owner: "bibliography is not an inheritable license, each item has to be judged individually"; the footnote pass sets no licence; `copyright_calculator.drop_inherited_licence` resets the old stamp on every record in Phase 3 (`bibliography_resolver._rejudge_inherited_licence`, `supplemental_advanced._enrich_copyright`); for an undated book Open Library's earliest edition can decide IN COPYRIGHT only; a public-domain suggestion from it (US Government publisher, old year) stays `unknown` with the edition cited for a person to confirm, since the match is by title + surname) src/extraction/bibliography.py:319-346,284-324,691-697,299-323,694,src/extraction/copyright_calculator.py:245 - every bibliography record whose note text came from a URL containing "hyperwar" (substring test; second entry makes first redundant) is written license public_domain "US Government work" describing the CITED work, license_origin None so rule_owned never lets term rule correct it - do not derive cited work's license from citing page; let determine_license decide; if rule kept, parse host with urlparse (www.ibiblio.org, /hyperwar/) and require US Government document_type; one-off repair setting ...
- [X]  FIXED 2026-12-03 (owner: "People_groups should be assessed by grok based on the context of the text around it"; prior + post-hook removed; the nationality prompt asks Grok to judge the passage's context and never the book; `enrich_groups.reset_book_prior` drops an existing `source_book_hint` nationality with the enrichment looked up under it and the fields it filled, so the group is re-judged and re-enriched; `_infer_alliance` folded into the one `_promoted` mapping. Merges the wrong USA veto may have allowed are NOT undone) src/extraction/group_source_recheck.py:21-26,53-63,34-52 - book-title prior stamps nationality=USA (conf 0.6) on every group of Cross-Channel Attack / The Ardennes / US Army in WWII whose text states none; German units become USA; nationality is an absolute dedup veto and feeds disambiguation and alliance inference; tests/test_group_source_recheck.py:57 asserts it; book-title keys are display names not slugs; .get on non-dict mention raises; _provenance not in PeopleGroups stub - drop the prior or apply only when the group's own original_text states the force; else null; if kept mark provisional, exclude from dedup veto and _infer_alliance; change test + add German-unit negative; key on slug

### HIGH

**Cost / credit gate**

- [x] [G1]  src/ecs_entrypoint.py:7351-7388,7140-7180,7491-7523 - retrieved paid batch whose answers do not map is marked retrieved (_map_batch_results_by_index drops count_mismatch/failed_ids; _cache_batch_answers returns 0; also when GROK_CACHE_DISABLED); resumed Phase 3 re-asks Grok (double spend, no alert); no test - return MappedResults; observe_error on count_mismatch/populated<submitted/empty submitted; mark retrieved only on success; add test
- [x] [G1]  src/enrichment/openserp_enrichment.py:3282-3314,3278,src/enrichment/unit_patch.py:46-77,148-177,183-186,75,94,99,107,111,137 - unit-patch candidates come from web search (page URLs not images): paid Grok vision call per candidate on HTML pages, almost never yields a patch; failures debug-only - use _search_openserp_images, download first with SSRF-safe fetcher, send base64 of largest first, stop at first confirmed; observe_warn_counted when none decodable
- [x] [G1]  src/extraction/enrich_biographies.py:768-816 - billed Grok failure logged DEBUG, retried with use_cache=False (paid twice), returns None as "no data" - observe_warn_counted; re-pay only after parsed-but-empty answer
- [ ] [G2]  src/extraction/weather_central.py:289-291,394,476,527,338-343,1214 - _lookup_coordinates rebuilds full places index per call (2-3 per mention) plus SequenceMatcher over every name - build once in extract_weather_central and pass down; prefilter fuzzy loop
- [X]  FIXED 2026-12-03 (owner: "why isn't all cost gating going through the src/grok_client.py?"; both probes and the trigger Lambda's sameness question use `grok_client.one_shot_chat`, gated and honouring GROK_API_BASE_URL; guard test tests/unit/test_billed_xai_calls.py fails on a billed endpoint called outside grok_client) src/ecs_entrypoint.py:1773-1790,src/utils/grok_models.py:318-330,319,src/ecs_entrypoint.py:1768-1835 - preflight probes (billed chat/completions POST at every task start; one per configured non-default model) bypass credit_gate and hard-code https://api.x.ai/v1 ignoring GROK_API_BASE_URL; only ungated Grok spend; the probe also runs for every configured model at every task start incl. each batch-retrieve resume, and its final except proceeds on any error with a bare warning - route through credit_gate or use model-list endpoint; honour GROK_API_BASE_URL; add guard test that no other api.x.ai chat/completions caller exists
- [x] [G1]  src/grok_client.py:1348-1352,1546-1549,615-632,src/utils/batch_api.py:485,src/phase3_enrich_data.py:1280 - batch/live-retry answers cached under current_book at SUBMIT time; BatchRequest has no book; submit_batch outside book_scope sends BOOK_CACHE_TYPES answers to global cache while rerun reads books/<book>/: miss, re-queued and re-paid each round - record book on BatchRequest at queue time (_queue_messages :2098) and write inside book_scope(req.book); test
- [ ] [G2]  src/extraction/image_captioner.py:105-110,src/extraction/map_link_source.py:614-621,src/grok_client.py:467-488,src/utils/cache_backend.py:84-105,src/extraction/images.py:720-727 - new GrokClient per caption/map call: each construction does a FULL DynamoDB Scan of Grok cache table (_preload_cache) (also loses the shared rate limiter, credit gate state and batch mode; map_link_source builds one per map even for tier 1/2 maps and swallows constructor failure silently) - memoise client; lazy/optional preload; test constructor count

**Errors recorded as answers**

- [x] [G1]  src/enrichment/bibliography_resolver.py:1737,1753-1802 - _openserp_down process-global set on any exception, never reset; disables OpenSERP for the process, later records tagged backend_down; bare warning - reset in resolve_bibliography_dir or timed circuit breaker; catch RequestException/OSError only; observe_error openserp_down with note

  > I don't complete understand this, but wouldn't grok sort out relevency?
  >
  > **Answer (2026-12-03):** Grok can't help here, because this isn't about relevance. OpenSERP is
  > the search engine we run ourselves to find online copies of a cited document. Grok judges
  > the results only after OpenSERP returns them. The bug is a single on/off switch:
  > `_openserp_down` is set the first time *any* error happens inside the OpenSERP search. That
  > can be a 5-second network blip, OpenSERP scaling up from zero, or a bug in our own query
  > code. Once set, it is never cleared. For the rest of that Phase 3 task, every remaining
  > bibliography record skips OpenSERP and is tagged `backend_down`. Those records then get no
  > online copy that run, and OpenSERP was never asked. The only trace is one plain warning.
  > Fix: catch only network errors; switch it back on after a short cool-down, or count
  > failures before giving up; and raise an actionable alert whe
  >
- [ ] [G2]

  > Fix, but are we caching the queries in DynmoDB so we can retry, even in the event of an extended outage?
  >
  > **Answer (2026-12-03):** The DynamoDB search cache keeps answers: a hit, or a real "no
  > results". It deliberately never caches a failure, so an outage is never stored. Retrying is
  > done by the book, not by a query queue. When a citation's search fails, the citation is left
  > unrecorded, so the book's next run asks again. Cached answers cost nothing on that run.
  > The book is re-run by D37-5 (`src/utils/source_outages.py`, owner 2026-11-29):
  >
  > - If a source is still down when a Phase 3 run ends, the book is deferred (`source_outage`)
  >   and runs again after 24 h, with no retry limit.
  > - It alerts once the source has been down for 3 days.
  >
  > Today that covers NARA, archive.org and Gutenberg only, not OpenSERP, so a long OpenSERP
  > outage is not retried. **Fix (doing now):** report OpenSERP failures through
  > `service_outage`, as the other sources do, and add OpenSERP to `source_outages`, so an
  > extended OpenSERP outage defers and re-runs the book like the others. The process-wide
  > switch becomes a cool-down that turns OpenSERP back on.
  >

> OpenSerp, stop after 30 days.

- [x] [G1]  src/enrichment/_wikipedia_common.py:56-61,104,277,128,src/enrichment/equipment_wikipedia.py:36-45 - lookup_wikipedia_page returns None when url_registry says fetched <90d ago; cached_variant_search negative-caches and enrich_file stamps wikipedia_checked_at: entity permanently loses Wikipedia (also after crash between finalize_searched and record write) - return distinct recently-fetched outcome (TRANSIENT/cached result); finalize_searched only after record write

  > This seems like a mash up if multiple isues.  URL registry is storing incorrect data? it should be fixed.  Yes, record after write
  >
  > **Answer (2026-12-03):** It is two issues. The registry's data is correct; the code that
  > reads it is wrong.
  >
  > 1. **Misread registry (the main bug).** The registry correctly records "this Wikipedia
  >    article URL was fetched on date X". `lookup_wikipedia_page` reads "fetched in the last 90
  >    days" as "there is no article" and returns `None`, the value for a miss. The caller then
  >    caches the entity as having no Wikipedia page and stamps `wikipedia_checked_at`. So when a
  >    second entity shares the article, or the same entity is re-run, it permanently loses
  >    Wikipedia, even though the article exists. Fix: on "recently fetched", return the
  >    article we already have (cached result) or a distinct "already fetched" outcome. Never
  >    return a miss.
  > 2. **Write order.** The URL is marked searched (`finalize_searched`) before the entity
  >    record is written. A crash between the two leaves the URL "searched" with nothing saved.
  >    Fix (as you said): record the URL after the write.
  >
- [x] [G1]  src/enrichment/openserp_enrichment.py:1564-1567,1718,1738-1743,1576 - transient Grok summarize error swallowed at debug, page treated as unsummarizable; process_positive_url caches 90-day URL-wide REJECT; every entity blocked - return retry sentinel, do not cache/finalize as irrelevant; observe_warn_counted

  > fix
  >
- [x] [G1]  src/extraction/batch_parallel.py:1416-1442,1250-1260,1428,1672 - exception escaping one entity task becomes string via _count, no alert, chapter counted processed; event file write result unchecked - observe_error phase2 entity_failed for non-dict results, mark chapter failed; check write_json_with_lock result

  > fix
  >
- [x] [G1]  src/extraction/enrich_biographies.py:193,214-246 - _as_text turns Grokipedia TRANSIENT into None; search_grokipedia never mark_transient; outage stamps person not_found for 90 days - propagate TRANSIENT into _mark_transient_miss

  > Fix, don't we have a gneric grok exception handler?
  >
  > **Answer (2026-12-03):** We have one, but it doesn't cover this. Grokipedia is a website
  > (grokipedia.com) fetched with plain HTTP. It isn't the xAI Grok API, so `GrokClient`'s
  > error handling and run-stop logic never see it. For non-Grok web sources we also have a
  > shared pattern: the `search_cache.TRANSIENT` sentinel with `mark_transient`, plus
  > `service_outage.watch()`. `_grokipedia_query_scan` does return `TRANSIENT` on a 429/5xx.
  > The bug is that `_as_text` (line ~193) turns that `TRANSIENT` into `None`, a miss. The
  > timeout and other-exception branches of `search_grokipedia` also return `None`. The caller
  > then stamps the person `not_found` for 90 days after an outage. Fix: pass `TRANSIENT` through
  > to `_mark_transient_miss` on every one of those paths, using the existing shared mechanism.
  >

  > See response to openserp, aren't we caching the queries for retry?  Outages, even extended outages are always possible.
  >
  > **Answer (2026-12-03):** It works the same way: answers are cached, failures are not, and
  > the retry comes from the record being left unrecorded. Here the bug is that an outage *is*
  > recorded as an answer, `not_found` for 90 days. **Fix (doing now):** on every failure path,
  > leave the person unrecorded so the next enrichment pass asks again, and report Grokipedia
  > failures through `service_outage`. Because nothing is recorded, a long outage loses no data:
  > each run tries again until Grokipedia answers.
  >
  > **Question for you:** Grokipedia is searched during people enrichment (Phase 2). The
  > book-level automatic re-run (`source_outages`) exists only for Phase 3. Should a Phase 2
  > book whose Grokipedia was down also be re-run automatically on a schedule? Without that, the
  > people are re-asked only when the book next runs Phase 2.
  >
- [x] [G1]  src/extraction/openserp_maps.py:609-650,753-803,229-231,802,src/extraction/search_external_maps.py:457-462,553-561,src/extraction/search_history.py:80-90 - Grok vision/licence error read as "rejected" (_verify_map_relevance, _check_license_terms (False,url) on any error); place marked searched 90 days; outage permanently drops maps - tri-state approved/rejected/unknown; VerificationUnavailable so place not marked searched; observe_warn_counted

  > Why would a Grok vision/licence ever reject?
  >
  > **Answer (2026-12-03):** It rejects correctly in two cases.
  >
  > - **Vision check:** an OpenSERP image hit is often not a map of this place at this time. It
  >   may be a photo, a modern tourist map, a map of a different town with the same name, or a
  >   map of the wrong year.
  > - **Licence check:** for a non-government map, Grok reads the site's terms and rejects when
  >   they forbid reuse (for example "all rights reserved" or no non-commercial use).
  >
  > Those rejections are wanted. The bug is that a failure looks exactly like a rejection: a
  > Grok error, a timeout, or a page whose terms couldn't be fetched all return "rejected". The
  > place is then marked searched for 90 days, so an outage silently drops its maps.
  >
  > A related HIGH finding in the security section makes this worse:
  >
  > - `prompts/license_check.yaml` asks Grok for `non_commercial_allowed`, but
  >   `_analyze_license_with_grok` reads `allowed`, which is never present.
  > - So every licence answer reads as "not allowed", and the code also adds the site's domain
  >   to the blacklist.
  > - Every non-government map is probably being rejected on licence today, and each site it
  >   came from is blacklisted.
  >
  > Fix:
  >
  > - Use three outcomes (approved / rejected / unknown).
  > - On unknown, don't mark the place searched.
  > - Read the field the prompt actually returns.
  > - Undo the blacklist entries this caused.
  >

  > Fix
  >
  > **Question (2026-12-03):** `config/domain_blacklist.yaml` has 23 domains marked
  > "(license rejected)". All of them were added automatically by the broken licence check
  > (every answer read as "not allowed"), so none was really judged. Examples: britannica.com,
  > omniatlas.com, geographicus.com, sanderusmaps.com. May I remove those 23 entries so the
  > fixed check judges each site again? That costs one cheap Grok call per site the next time a
  > map from it is found. The rest of the blacklist (ebay, pinterest, social media and so on) I
  > leave alone. I'd also stop the code writing to that file at run time: in a container the
  > change is lost when the task ends, and locally it changes a tracked config file. Instead,
  > each site's verdict (with its reason and the terms URL) would be cached in the shared
  > DynamoDB cache. OK?
  >
- [x] [G1]  src/extraction/source_section.py:244-257,src/extraction/source_section_media.py:184-190,228,139,209 - wikipedia_checked_at/media_checked_at stamped before fetch and kept on transient miss; media write result ignored yet counted and register_image; random ImageID duplicates on re-run - stamp only when lookup answered; check write; deterministic ImageID

  > fix, are we validating JSON writes?
  >
  > **Answer (2026-12-03):** Yes, when the writer goes through `write_json_with_lock` with an
  > `entity`. It validates the record against the entity's JSON schema first, refuses to write
  > an invalid one, logs why, and returns `False` (`src/utils/file_lock.py`). Raw writes that
  > bypass it are counted by the gate's raw-write check (baseline 56). The gap here is the
  > caller: `source_section_media` ignores the `False`. A refused image record is still counted
  > as written and registered (`register_image`), so the book's image index points at a file
  > that doesn't exist. The fix checks the return value; validation itself is in place.
  >

  > Fix
  >
- [x] [G1]  src/extraction/supplemental_advanced.py:107-137,313-330 - Grok error in death-date lookup becomes "UNKNOWN" persisted as copyright_status copyright, never re-asked; plain-text LLM death date can set public_domain with no provenance - return None on error; do not write copyright_status unless answered; store basis_source {request_id,model,asked_at}; use extract_json; LLM-only date

  > Why isn't this a manadatory field and Grok requeryied?  Also can it be attemted to be deterministacally fixed with a call to Open LIbrary/Amazon?
  >
  > **Answer (2026-12-03):**
  >
  > - **Mandatory?** The author's death date only matters for some works, so it shouldn't be
  >   required on every record. A US work published before 1978 is judged by its publication
  >   year alone (95 years). The death date is needed only for life-plus-70 works: US works
  >   from 1978 on, and most non-US works. The real rule should be: when the term rule needs a
  >   death date and doesn't have one, the licence stays `unknown` and the record is re-asked.
  >   Today it is never re-asked. `get_author_death_date` turns a Grok error into the string
  >   `"UNKNOWN"`, which is stored as an answer. `_enrich_copyright` runs only when
  >   `copyright_status` is empty, so once anything is written it never asks again. A
  >   plain-text Grok date can also make a work public domain with no record of where the date
  >   came from.
  > - **Re-query:** yes. An error should leave the field empty, so the next run asks again. Only
  >   a real answer ("unknown" from Grok, or a date) should be stored, with its request ID and
  >   model.
  > - **Open Library:** yes, and it is the better first source. Its author records
  >   (`/authors/OL…A.json`) carry `birth_date` and `death_date`. We already match the cited
  >   work in Open Library by title and author surname (`book_editions.from_open_library`), and
  >   each matched work lists its author keys. So the death date can come from the author of the
  >   work we matched: deterministic, free, and cited by URL. Grok becomes the fallback.
  >   Wikidata (date of death, P570) is a second free deterministic source. Since the match is
  >   by name, a date that would make a work public domain should still need either two sources
  >   that agree or a person's confirmation, as with the Open Library edition rule.
  > - **Amazon:** no. Its listings have no author death dates
  >

  > see this: https://grok.com/c/929f5176-e2b2-4476-aa6f-64c4b730d649?rid=6523be0c-160f-4ecd-8e5b-bad07345d518 write the rules according to it.  Any work published after 1978, should be considered copyrighted.  The usual exceptions of NARA, GPO, Period photos, etc.. apply.
  >
  > **Doing now (independent of the rules):** a Grok error no longer becomes `"UNKNOWN"`. The
  > field is left empty so the next run asks again. `copyright_status` is written only from a
  > real answer, which records where it came from.
  >
  > **Questions before I write the rules:**
  >
  > 1. **The link:** the Grok conversation needs a login, and I get an empty page. Please paste
  >    the rules from it here, or export the conversation to a file in the repo.
  >
  >    > I shared the output as markdown
  >    >
  > 2. **"After 1978":** is the boundary "published on or after 1 Jan 1978"? That is the US
  >    legal boundary, so a 1978 book is copyrighted.
  >
  >    > Correct
  >    >
  > 3. **Non-US works:** does "1978 or later = copyrighted" apply to every country? Example: a
  >    1985 German book whose author died in 1940 would be public domain under life + 70.
  >
  >    > It would depend on if the german author copyrighted the mmaterial in the US.  A German author, writting a book in Germany, who copyrighted the book in Germany, would have German laws applied to it.
  >    >
  > 4. **Before 1978:** I'll keep the current rules. A US work is public domain 95 years after
  >    publication (1930 and earlier, in 2026). A non-US work uses its author's life + the
  >    country's term, so the death date is needed only for non-US works published before
  >    1978. Correct?
  >
  >    Yes.  Does the US copyright office have an API to check on copyright status?
  > 5. **"Period photos":** which photos count? My guess is photos taken 1939–1945 by US
  >    military or government photographers (Signal Corps, Army Air Forces, Navy, Office of War
  >    Information), which are US Government works. Does it also cover press or agency photos,
  >    or enemy photos captured and now held at NARA?
  >
  >    > Your guess is correct.  Most were taken by government entities.
  >    >
  > 6. **"Etc.":** besides NARA records, GPO publications and period photos, which other
  >    exceptions should the rule apply? For example: the CMH green books, other US
  >    military-history office publications, Crown copyright (UK, expires after 50 years).
  >
  >    > I believe government documents from any government are public domain.
  >    >
  >
  > **Follow-up (2026-12-04):**
  >
  > - **Q4, US Copyright Office API:** there's no official live API for checking a work's
  >   status. There is bulk data:
  >
  >   - The Office publishes its registration records from 1 Jan 1978 on as downloadable
  >     datasets (about 22 million records, copyright.gov "USCO datasets").
  >   - For 1923–1977 books, NYPL transcribed the Catalog of Copyright Entries: registrations
  >     plus every renewal, as XML/TSV on GitHub (NYPL/catalog_of_copyright_entries_project),
  >     searchable at cce-search.nypl.org.
  >
  >   This changes the 1931–1963 rule. Those books are public domain unless renewed, and NYPL
  >   counts only about 25% of 1923–1964 registrations as renewed. Today we presume every one
  >   was renewed (copyrighted), so most of those books are probably marked copyrighted wrongly.
  >   We can check deterministically against the downloaded data. Matching is by title, author
  >   and year, so "no renewal found" can be a missed match.
  >   **Question:** load the NYPL renewal data and use "no renewal found" to mark a 1931–1963
  >   US book public domain? It could also be held for a person to confirm, as with the Open
  >   Library rule. Until you decide, I'll presume renewed.
  > - **Q3, foreign works:** understood: the law of the country where it was published and
  >   copyrighted applies (a German book in Germany follows German law). One US point affects
  >   us: since 1996 (the URAA), US copyright was *restored* for foreign works that were still
  >   protected in their home country on 1 Jan 1996. That holds even without US registration.
  >   So a 1940s German book still in copyright in Germany in 1996 is also in copyright in the
  >   US, for 95 years from publication. **Question:** does the site judge copyright by US law
  >   (we serve from the US), or only by the country of origin? I'd judge both and take the
  >   stricter.
  > - **Q6, government documents:** I'll record it as project policy: a work by any government
  >   or its forces is treated as public domain. Legally that's true for US federal works.
  >   Other governments often keep copyright: UK Crown copyright, for example, lasts 50 years
  >   from publication. So most 1940s–60s British official works are public domain now anyway,
  >   but not all. (Open question Q24 at the top of this file.)
  >
  > **Design, from your steering:**
  >
  > - **Other countries** (German, French, Russian, Japanese, Australian works will come): the
  >   rules will be a per-country table in config, giving each country's term and its
  >   exceptions. A country is added by adding a row, not code. A work from a country with no
  >   row gets `unknown` plus one alert naming the country. Today a missing country silently
  >   defaults to the USA. That will stop.
  > - **Copyrighted material is still processed.** The licence decides who may see the
  >   material later, not whether we process it. Each record will carry a deterministic access
  >   level from its `copyright_status` (`copyright` or `unknown` → restricted) for the
  >   front-end.
  >
- [x] [G1]  src/ingestion/translation.py:214-246,src/ingestion/translation.py:226-247,174-186,577,740 - translate_markdown accepts any chat answer (GrokClient.chat_completion never checks finish_reason/empty): empty/truncated/refusal replaces source chunk and is cached; document text is unfenced (see prompt-fencing entry); detect_language accepts any alphabetic first token - reject empty / <25% length / cut off; do not cache; surface finish_reason; observe_error

  > When translating 100% of the document is to be covered, if we need to send it up in chunks, that is the answer.  Aren't we analyzing the document page by page?
  >
  > **Answer (2026-12-03):**
  >
  > - **Coverage:** we do cover 100% of the text. It is first split by page or by language
  >   section (`normalize_pages_to_english` per page; `normalize_to_english` per section). Then
  >   `translate_markdown` cuts each page or section into chunks of up to 12,000 characters at
  >   paragraph breaks, so nothing is left out.
  > - **The bug:** we don't check what comes back for each chunk. `chat_completion` returns any
  >   text, and that text replaces the chunk and is cached. That includes an empty answer, one
  >   cut off at the output limit (`finish_reason: length`), and a refusal ("I can't translate
  >   this"). So part of a page can silently go missing from the English text, while the cache
  >   keeps that bad answer for every later run.
  > - **Fix:** check each chunk's answer: not empty, not cut off, and a plausible length for the
  >   source. If it fails, retry it or split it smaller, never cache it, and alert if it still
  >   fails.
  >

  > fix.
  >

  src/utils/chunked_extract.py:64-69,90-92 - size-1 chunk that still truncates and any non-truncation exception drop item/chunk with logger.error only; returned dict looks complete so event stamped processed with data missing - observe_error with entity and size; return dropped count; caller refuses to stamp when non-zero

  > It's unclear what the issue is here.
  >
  > **Answer (2026-12-03):** Some extractors (casualties, logistics, weather) send a chapter's
  > sub-events to Grok in groups. If Grok's answer is cut off, `extract_with_chunk_halving`
  > splits the group in half and retries, down to one sub-event. That part is good. The issue
  > is in two cases:
  >
  > - a single sub-event whose answer is still cut off;
  > - any other error on a group (for example a malformed answer).
  >
  > In both cases that sub-event or group is skipped with only a log line. The function then
  > returns the results it did get, which look complete. The caller stamps the event as
  > processed for that entity type, so the skipped sub-events' casualties, logistics or weather
  > are never extracted and never retried. Nothing shows the gap.
  > Fix: count what was dropped and raise an actionable alert naming the entity type and size.
  > Tell the caller, so it doesn't mark the event done while anything was dropped. Then the
  > next run retries just those sub-events.
  >

  > Fix
  >

**Errors recorded as answers: status and open questions (2026-12-04)**

> **Owner answers (2026-12-04):**
>
> - Hall of Valor: enable in dev config once fixed: yes.
> - `.edu`: does not skip the licence check; but if no copyright is mentioned, assume public
>   domain.
> - Date-duplicate repair: yes.
> - Retry limits: confirmed: OpenSERP stops after 30 days of outage; a single item goes to
>   `needs-review` after N failed runs.
> - Map blacklist: remove the 23 "(license rejected)" entries: yes.
> - Grokipedia Phase 2 scheduled re-run: yes.
> - Smaller items (breaker settings, 401/403 as outage, translation thresholds, re-ask old
>   `"UNKNOWN"` death dates, `death_date_source` in the schema): confirmed.
> - Foreign works: US protection of foreign works is fine, but only for signatories of the
>   Berne Convention. Question: on a conflict, the shorter or the longer term?
>
> **Answer on the Berne term (2026-12-04):** It depends on which country's law is applied.
>
> - **Berne itself:** each country protects foreign works under its own law. A country may
>   choose to stop at the term of the country of origin, the "rule of the shorter term"
>   (Art. 7(8)).
> - **The US does not use that rule.** A foreign work protected in the US gets the full US
>   term (95 years from publication for pre-1978 works), even when its home term is shorter.
>   For 1940s works, the US test (URAA, 1996) is: was the work still in copyright in its home
>   country on 1 Jan 1996?
>   - Yes: it is in copyright in the US for 95 years from publication (the longer term).
>   - No: it is public domain in the US.
> - **The UK and EU do use the rule of the shorter term** for works from outside the EEA.
>
> **Proposal:** the site is served from the US, so use the US rule. A Berne (or WTO) country's
> work is copyrighted in the US if it was still protected at home on 1 Jan 1996; otherwise it
> is public domain in the US. A work from a non-member country gets `unknown` plus an alert.
> All five countries you named are Berne members: Germany and France since 1887, Japan since
> 1899, Australia since 1928, Russia since 1995 (the USSR was not, but restoration covers
> Russian works).
> **Waiting on you:** confirm "US rule", or say if visitors outside the US must be considered.

Fixed in `87829c71`: every entry above except the copyright *term rules*. **Still open (not
answered yet):**

1. **Retry limits for things that never succeed.** Examples: a page Grok always refuses to
   translate, a sub-event too big to extract, a map host that is gone, a prompt bug. Each is
   re-asked on every run at Grok/web cost. You answered "OpenSerp, stop after 30 days". I read
   that as: after OpenSERP has been down for 30 days in a row, stop re-running books for it
   and send one alert. **Questions:**

   - Is that the right reading?
   - Should the same idea apply to single items: after N failed runs (say 3) an item moves to
     `needs-review` with one alert and isn't re-asked until a person releases it? Book-level
     validation already works this way (`queue.phase3_validation_retries`).
2. **Grokipedia (Phase 2):** should a Phase 2 book whose Grokipedia was down be re-run on a
   schedule, as Phase 3 books are for NARA/archive.org/Gutenberg/OpenSERP?
3. **OpenSERP circuit breaker:** it opens after 3 failures in a row and retries after 5
   minutes. OK? I'd also count a 401/403 from our own OpenSERP as an outage (it means
   OpenSERP is misconfigured), not as "no results". OK?
4. **Translation:**

   - A section under 200 characters whose language can't be named takes its neighbour's
     language.
   - An answer under 25% of the source's length is rejected as too short.
   - A deferred Phase 0 file makes the run exit 1, so the normal retry picks it up.

   OK?
5. **Old death-date records:** records whose death date was stored as `"UNKNOWN"` after a Grok
   error can't be told apart from real unknowns. Clear `copyright_status` on every record with
   `author_death_date == "UNKNOWN"` so they're asked again (one cheap Grok call each)? And may
   I add `death_date_source` to the bibliography schema?
6. **Map blacklist:** may I remove the 23 "(license rejected)" entries? See the question under
   the map licence entry above.

**Wrong data / licence**

- [x] [G1]  src/enrichment/award_hall_of_valor.py:111,129,215-223 - page with no parsable title accepted unverified; same surname + first initial attaches citation verified=True (wrong person) - require parsed page name and full match; [] + observe_warn_counted otherwise; verified only on full match

  > Fix and enable in config so it can be tested.
  >
  > **Note (2026-12-04):** Today the switch is the environment variable
  > `AWARD_CITATIONS_ENABLED`, not a config setting, and it's off. My plan: move it to a config
  > key (`enrichment.award_citations: true` in dev's `config.yaml`; the example config stays
  > off), and fix the matching. Before it can be on safely, one problem has to go: the code says
  > its award-page storage writes aren't safe when people are enriched in parallel
  > (`bio_enrichment_parallel`). I'll make those writes safe rather than turn the parallel
  > enrichment off. Also, it only reaches people enriched after it is switched on; people
  > already enriched would need a one-off backfill run (Grok + web cost, needs your OK).
  > **Question:** OK to switch it on in dev's `config.yaml` once fixed?
  >
- [x] [G1]  src/enrichment/openserp_enrichment.py:2588-2596,2720-2746 - _openserp_recently_searched does time.time()-searched_at with no type guard; people/equipment schemas allow string openserp_searched_at (people_output.py:145, equipment_output.py:343, types.py:112,206): TypeError aborts whole driver - float() with try; observe_warn_counted; make schema one number type in all entities

  > What I read here is that an open search result, verified b grok, isn't isn't put into the human reviewable queue for Phase 0 processing.  Is that correct?
  >
  > **Answer (2026-12-04):** No, it's narrower than that. Review queues aren't involved. Each
  > person or equipment record stores when OpenSERP last searched it (`openserp_searched_at`),
  > so it isn't searched again for 90 days. The code subtracts that stored value from the
  > current time. The people and equipment schemas allow it to be a string as well as a number.
  > If any record holds it as a string, the subtraction raises a `TypeError`, and that stops
  > the whole OpenSERP enrichment pass for every remaining record in the directory, not just
  > that one. Fix: read the value defensively (a bad value counts as "not searched", with an
  > alert) and make the schema a single number type in every entity.
  >
- [x] [G1]  src/extraction/bibliography.py:931-1001,1140-1156 - _merge_bib_records keeps lowest ID (older "Unknown") record, drops citation author/publisher/date/type, license, copyright_status, license_origin, record_group, editions, copy_issues, source_qualification, held_in_corpus; citation.title stays "Unknown" - merge field by field, take whole citation/license/copyright block from furthest _resolution_rank; add _align_citation_title; test

  > Fix
  >
- [x] [G1]  src/extraction/date_resolution.py:62-66,79,105,129,191,src/extraction/dates.py:212-227,300 - month 0/13 raises IllegalMonthError; "1944-02-30" accepted as valid; one bad LLM date aborts date record; also latest applies time_start to end date of a range - validate month/day, return None "unresolved" + observe_warn_counted; use time_end only when date_end absent

  > Can this be fixed deterministially?
  >
  > **Answer (2026-12-04):** Yes, fully. Checking a date is pure calendar arithmetic: month
  > 1–12, and a day that exists in that month (Python's `calendar.monthrange` covers leap years).
  > Today month 0 or 13 crashes the whole date record, and "1944-02-30" is accepted. With the
  > fix, an impossible date is stored as unresolved, with the original text kept and an alert.
  > It is never guessed and never sent back to Grok. The range bug is deterministic too: the end
  > of a range will use the range's own end date, and fall back to the start's time only when
  > there is no end date.
  >
- [x] [G1]  src/extraction/batch_parallel.py:295-307,1894-1898,238-270 - Phase 2 date records never get resolved_earliest/latest, resolution_method, normalized_datetime; weather_central._resolve_date_link and casualties.py:927 link by that interval so links lost - call _stamp_resolved_interval in _make_date_record or share one record builder

  > fix
  >
- [x] [G1]  src/extraction/batch_parallel.py:273-292,src/extraction/dates.py:163-192,238 - two date index-key schemes share dates/index.json ("summer-1942" vs "1942-summer", autumn vs fall): duplicate DateIDs; date_end/time_end in neither key - one key function extended with date_end

  > Can this be fixed deterministically?
  >
  > **Answer (2026-12-04):** Yes. Two pieces of code build the key for the dates index
  > differently. So "summer 1942" can be stored as both `summer-1942` and `1942-summer`, and
  > autumn and fall are treated as different, which gives one date two DateIDs. The fix is one
  > shared key function: a fixed order, synonyms folded ("fall" → "autumn"), and the range end
  > included. That stops new duplicates. Duplicates already stored need a one-off deterministic
  > repair: find the DateIDs whose new keys are equal, keep one, and repoint the events'
  > references. It writes data, so I'll ask before running it.
  >
- [x] [G1]  src/extraction/batch_parallel.py:178-185,227-235,1996-2000,224 - _NOT_A_PERSON matches Fleet/Wing/Staff/Company anywhere: "James Van Fleet", "Maj. Gen. Leonard F. Wing" dropped, DEBUG only, auto_caught never read - match only whole-name designations; observe_warn_counted; list dropped names

  > I've seen numerous instances of this in the dedup process.  Does switching from one type to another fix the JSON schema
  >
  > **Answer (2026-12-04):** It's a different problem from the one you see in dedup. A list of
  > unit words (`_NOT_A_PERSON`: Fleet, Wing, Staff, Company, Task Force…) is matched anywhere in
  > a person's name. So "James Van Fleet" and "Maj. Gen. Leonard F. Wing" are treated as units
  > and silently dropped. They aren't moved to people_groups; no record is written at all. The
  > only trace is a debug log line, and the `auto_caught` list it writes is never read. No type
  > switch happens, so nothing changes in the JSON schema.
  > What you see in dedup (a unit stored as a person, or the reverse) is the misclassification
  > the "reclassify" TODO covers. Fixing this filter stops real people being lost. Moving a
  > record that is the wrong type is the reclassify work, which needs the schema field and
  > version bump described in that TODO.
  >
- [x] [G1]  src/extraction/image_person_link.py:72-90,34-60 - surname fallback fires for multi-token captions ("John Bradley" -> "Omar Bradley"); duplicate same-name records counted as ambiguous - allow fallback only for single-token names; test

  > fix
  >
- [x] [G1]  src/extraction/equipment.py:1417-1433 - numeric-conflict guard ignores roman numerals: Panzer IV/V/VI, Tiger I/II, M4A1/M4A3 merge - compare roman-numeral and letter-suffix tokens; tests

  > fix
  >
- [x] [G1]  src/extraction/enrich_places.py:63-70,365-413 - continent/country from keyword substring tests and category prefix ("Geography of Normandy" -> country Normandy); _merge_hierarchy first-writer-wins so wrong Wikipedia value blocks Grok forever; no hierarchy provenance; Grok prompt sends bare name only|derive continent from country; reject non-country categories; per-field {source,source_url - model}; higher-trust overrides; send geocode_context

  > How can Grok be blocked forever?
  >
  > **Answer (2026-12-04):** `_merge_hierarchy` fills `continent`, `country` and `region` only
  > when they are empty. The first source to write a value wins, and later sources can't change
  > it. The Wikipedia step runs before Grok and guesses these fields from keywords and category
  > names. For example, the category "Geography of Normandy" gives country = "Normandy". Once
  > that wrong value is stored, Grok's correct "France" is skipped, because the field isn't
  > empty, on this run and every later one. Fix: keep each value's source; let a more trusted
  > source replace a less trusted one; never take a category that isn't a real country.
  >
- [x] [G1]  src/extraction/image_place_link.py:35-60,115-215,185-215 - new Place records minted from regex caption fragments after loose cues (up to 1000/run) then billed through geocoding; creation provenance discarded by _usable_place_mention; alias-only match makes duplicate place - require resolvable existing place; drop generic cues; summary alert of created names

  > Geocoding is free, right?  I'm not following what the issue is.
  >
  > **Answer (2026-12-04):** Partly free. Places are geocoded in steps. Nominatim
  > (OpenStreetMap) is first; it's free but limited to one request a second. A name it can't
  > find goes to Grok's geocoder, which is billed. The issue isn't cost alone: the photo linker
  > creates new Place records from words in a caption. For example, "HEDGEROW COUNTRY" or
  > "TERRAIN NEAR THE" can become a "place" after only a loose cue word, up to 1,000 a run.
  > Those fake places then:
  >
  > - pollute the places data and its search index;
  > - fail Nominatim and go on to a billed Grok geocode;
  > - lose the record of how they were created;
  > - when only an alias matches, duplicate a place that already exists.
  >
  > Fix: link a photo only to a place that already exists; drop the generic cue words; send one
  > summary alert listing any names that couldn't be linked.
  >
- [x] [G1]  src/extraction/map_common.py:298-327,338-362 - link_map_entities stamps FIRST place/date/group sharing ANY sub-event as PlaceMentionID/place_name/DateMentionID/PeopleGroupID; re-reads three dirs per map - link only when exactly one candidate (count ambiguous) or use map_mentions/covered_places; one sub-event index per run

  > SO it doesn'r read all map entites?  If so thats a huge issue.
  >
  > **Answer (2026-12-04):** It reads all of them; the problem is which one it picks. For each
  > map, `_resolve_entity_for_subevents` goes through every place (and date and unit) and stops
  > at the first one that shares any of the map's sub-events. A sub-event usually mentions
  > several places, dates and units, so the map is linked to whichever comes first in the index,
  > not the one it shows. So many maps may be linked to the wrong place, date or unit. It also
  > re-reads all three directories for every map, which is slow. Fix: link only when exactly one
  > candidate matches (count the rest as ambiguous), or use the map's own depicted places;
  > build the sub-event index once per run.
  >
- [x] [G1]  src/extraction/title_memberships.py:361-376,233-256,341 - state/party memberships from any "Washington"/"Georgia"/"Virginia"/"democratic" without title, iterate a set (hash-order), written implied_from_title True; \bca\b/ok/ma/pa; "virginia" in "west virginia"; governor/secretary rows have empty group - require title hit; state only from "from <State>"/"(ABBR)"; sorted tuple; drop ca/ok/ma/pa

  > West Viginia Democrat is an issue?  So the person falls into 2 catgories, West Virginia citizen and member of the Democrat Party.  Do I understand the issue correctly?
  >
  > **Answer (2026-12-04):** Not quite. "West Virginia citizen + Democratic Party" would be
  > right, if their title said so. The problems are in how the code reaches that.
  >
  > - **Virginia vs West Virginia.** It checks the states in a random order (Python set
  >   order), and "virginia" also matches inside "west virginia". So the same West Virginian
  >   can come out as Virginia on one run and West Virginia on the next.
  > - **No title needed.** It searches the whole biography, not just the title. "Born in
  >   Washington", "trained in Georgia" or "a democratic government" becomes a state or party
  >   *membership*, marked as implied by the title.
  > - **Short abbreviations.** "ca" (circa), "ok", "ma", "pa" match ordinary words and become
  >   California, Oklahoma, Massachusetts and Pennsylvania.
  >
  > Fix: take a state or party only from a title, or from a clear form like "Senator from West
  > Virginia" or "(D-WV)"; check longer names before shorter ones; drop the risky
  > abbreviations.
  >
- [x] [G1]  src/notes.py:208-216,255-263,176,208-216 - _find_section cuts to first hr/EOF but _parse_section stops at next heading: appendix/next section after notes with no hr deleted from body, not in a note, no alert - end cut at parse stop; keep remainder in body; alert on heading break; test

  > I assume this is an HTML issue.  I want to understand the solution.
  >
  > **Answer (2026-12-04):** It's in our Markdown processing, after HTML has been converted
  > (`src/notes.py`), not HTML itself. To pull a chapter's notes out, two pieces of code each
  > decide where the notes section ends, and they disagree:
  >
  > - the cut (`_section_end`) runs to the next horizontal rule or the end of the text;
  > - the reader (`_parse_section`) stops at the next heading.
  >
  > If the notes section is followed by another heading with no rule between them (an appendix,
  > "Bibliographical Note"), the cut removes that following section from the body, but the
  > reader never read it as notes. That text silently disappears from both, with no alert. Fix:
  > make the cut stop where the reader stopped, so anything after the notes stays in the body;
  > alert when a heading ended the notes; add a test with an appendix after the notes.
  >
- [x] [G1]  src/utils/url_hygiene.py:36-53,254-272,549,563,src/utils/url_registry.py:97-98,455-482,503-520,src/utils/result_dedup.py:414-419,src/utils/url_fetch.py:162,179,206 - clean_url drops every query param outside a 16-name allowlist; result is registry key, result_dedup identity AND the URL fetched (and every redirect hop): viewtopic.php?t=1 and ?t=2 become one URL; one dead/searched verdict shared for 90 days/forever; two results merged (_safe_merge replaces url with longer); wrong page fetched and cited - identity via DENYLIST of tracking params (utm_*, fbclid, gclid, sid, sessionid, phpsessid, jsessionid, ref); fetch the original validated URL and redirect Location as given; test ?t=1 vs ?t=2

  > fix
  >
- [x] [G1]  src/utils/text_utils.py:204-223,src/extraction/people.py:1112,1297,people_groups.py:308,entity_writers.py:204 - normalize_name ASCII-folds with encode("ascii","ignore"): every Cyrillic/Greek/CJK/Arabic name becomes "" and is the index key with no empty-key guard (distinct people/groups merged/overwritten); disagrees with normalize_name_ascii (o vs oe); transliterate() lacks Cyrillic - one normaliser; NFKC-casefold fallback never ""; callers alert and skip empty key; tests Жуков/ジューコフ/Döllmann

  > fix
  >
- [x] [G1]  src/extraction/openserp_maps.py:127,135,prompts/license_check.yaml - licence verdict read from key `allowed` but prompt returns `non_commercial_allowed`: `allowed` always missing so every checked site is "not allowed" and _add_to_blacklist called (good sources blacklisted, repo-config write per check) - read non_commercial_allowed (one shared constant with prompt schema); test feeding the real schema example through _analyze_license_with_grok

  > Fix
  >
- [ ] [G1]  src/extraction/openserp_maps.py:182-196,195,213,31,199-231,157-158,172-173,57,87,641,483-488,src/extraction/openserp_maps.py:157-158,172-173 - licence/copyright decision from attacker-controlled page text (10k chars) pasted raw into Grok prompt ({page_content}) with no fence; "no licence text found" and failed licence-page fetches return allowed=True (fail-open); any .gov/.edu host skips check; Grok licence result discarded (records Unknown, license_url None); up to 9 uncached fetches per candidate; _is_trusted_domain suffix match - fail closed (Unknown -> not allowed, flag review); require deterministic CC/PD allow-list match before accepting LLM "allowed"; fence page text; tri-state; record licence_type/url; cache per domain **PARTLY FIXED 2026-12-07; left: strict licence allow-list (owner question)**

  > If no license is mentioned, then assume public domain.
  >
  > **Noted (2026-12-04):** That's how the code behaves now, and I'll keep it. The fix already
  > committed (`87829c71`) separates two cases:
  >
  > - **No licence stated:** the terms page loads and says nothing about a licence, so it is
  >   assumed public domain, as you say.
  > - **Couldn't check:** the terms page couldn't be fetched (timeout, server error). This was
  >   also treated as public domain; it is now "unknown", and the map is retried next run.
  >
  > Also done in that commit: the page text is fenced as untrusted, and the result is three-way
  > (yes / no / unknown). Still to do from this entry: record the licence type and URL Grok
  > returned (now thrown away), and cache the verdict per site.
  >
  > **Question:** any `.gov` or `.edu` host skips the licence check and is treated as allowed.
  > `.gov` is fine (US Government). Many `.edu` sites host copyrighted material, though, such as
  > university library scans of commercial maps. Should `.edu` go through the check like
  > everyone else?
  >

**Lost writes / concurrency**

- [X]  src/ecs_entrypoint.py:5828-5883 - _final_sync_phase23 deletes merged losers from S3 even when a shared-record upload raised RecordLockTimeout (lock_failed) - skip deletes when lock_failed and observe_error they were deferred

  > I'm wondering if deleting the losing merge is the correct path?  They should be saved by Bucket Version, but is the validation completed before the old version is deleted?  How do we fix bad merges?
  >
  > **Answer (2026-12-05):** Deleting the loser is right. If it stayed, the next run would
  > download it again and the duplicate would come back into every index. Versioning does keep
  > it: old versions under `output/` are kept forever (moved to Glacier IR after 30 days).
  >
  > **Validation before delete.** On the task's disk, yes. `src/dedup/merge.py` writes the
  > merged winner through the schema guard first. Only if that write lands does it back up the
  > loser, store the merge pointer (old ID → winner ID, DynamoDB `id-aliases`), and delete the
  > loser. The gap is on S3, at the end of the task (`_final_sync_phase23`). The uploads run
  > first and the deletes after, but the deletes run even when the winner's upload failed on a
  > lock timeout. S3 then has the old winner without the merged data, no loser, and a pointer
  > from the loser's ID to that winner. The merged data is only on the task's disk, which is
  > thrown away when the task ends. Nothing is gone for good (the loser is an old S3 version),
  > but nothing puts it back either. The fix in this entry: skip the deletes whose winner did not
  > upload, and alert that they were deferred; the next run redoes the merge.
  >
  > **Fixing a bad merge today:**
  >
  > - Merges made in the Dedup Review UI have an Undo (a snapshot is saved before the merge, and
  >   the merge is refused if it can't be).
  > - Merges made by the pipeline have no undo. Their backup goes to `dedup/backups/` on the
  >   task's local disk, which is never uploaded, so it disappears with the task. The only copies
  >   are S3 old versions. The only restore tool is `scripts/phase_snapshot.py`, which rolls the
  >   whole data set back to a named snapshot; that is too blunt for one merge.
  >
  > **Proposal:** a per-merge undo script, given the winner and loser IDs:
  >
  > 1. restore the loser from its last S3 version;
  > 2. restore the winner from its version before the merge (or, if the winner has changed
  >    since, remove only the loser's names and mentions from it);
  > 3. delete the merge pointer and point the event references back at the loser;
  > 4. record a dedup exclusion for the pair so it isn't merged again.
  >
  > It would be a dry run by default and refuse to run while a pipeline task is running, like the
  > S3 repair scripts. The pipeline's merge backups would also go to S3 (`dedup/` keeps old
  > versions forever), so the script has the exact pre-merge copy. **Question:** should I build
  > it?
  >

  > Proposal accepted
  >
- [X]  src/enrichment/bibliography_resolver.py:3098-3202,3138,3163,3147,3172 - _relocate_narrative_note unlinks local record/shards first, S3 archive/delete failure debug-only; note resurrects as bibliography zombie next sync - S3 first, then local unlink; observe_error relocate_s3_failed

  > fix
  >
- [X]  src/extraction/equipment_disambiguation.py:55-98,285-345 - _load_learned turns bad YAML into {} silently and _persist_learned rewrites file from it: all learned identities wiped; local file ephemeral on ECS, non-atomic; failures DEBUG; float(confidence null) raises; _write_suggestion local append lost - raise/observe_error and refuse to persist; atomic write + lock or move to DynamoDB/S3

  > fix,  Do we need a generic mechanism to recover from bucket vversioning?
  >
  > **Answer (2026-12-05):** For this entry, versioning can't help: the learned-alias file
  > (`config/equipment_aliases_learned.yaml`) is never on S3. `.dockerignore` keeps it out of the
  > image, so every ECS task starts with an empty store, and whatever it learns is lost when the
  > task ends. The fix moves the store to S3 (or DynamoDB) with a conditional write, and refuses
  > to save when the stored copy can't be read.
  >
  > **A generic recovery mechanism: yes, I'd add one, and keep it small.**
  > `scripts/restore_s3_versions.py` would take a key or prefix and a time. It would list, for
  > each key, the version that was current at that time, and with `--apply` copy that version
  > back as the current one. Copying means the bad version is kept too. It would reuse
  > `scripts/_s3_repair.py`: dry run by default, refuse while a pipeline task runs, refuse an
  > unversioned bucket. It covers a corrupt index, a wiped store once it lives on S3, a mistaken
  > delete, and it is the base for the merge undo above.
  >
  > Limits:
  >
  > - It only reaches what versioning keeps. `output/`, `contentrepository/`, `dedup/`,
  >   `ocr-output/` and `artifacts/` keep old versions forever. `tmp/`, `cache/` and `scratch/`
  >   keep them 7 days, and `manifests/` and `relocated/` 30 days.
  > - It is recovery after the damage. The code fixes (never save over unreadable data) are
  >   still needed, and their alerts would tell the operator when to run it.
  >
  > **Question:** build it?
  >

  > yes
  >
- [X]  src/extraction/map_link_source.py:460-483,448,src/extraction/map_link_source.py:448,474-483 - corrupt maps/index.json read as {} (or non-dict) and overwritten: all URL links lost, every map recreated with new MapID, paid vision repeated; warning only - read_json on_corrupt RAISE/ALERT or rebuild from maps/*.json; never save over unreadable index; persist_index(base=); check write

  > How can a corrrupt JSON be created?  Isn't every JSON validated for both entity complaince and JSON validity?  Let's assume both are true, but the JSON validity fails, what happens then? If we retrieved the data from grok are we rsubmitting to grok?  Is the grok prompt cached along side the result to fix error conditions?
  >
  > **Answer (2026-12-05):** `output/maps/index.json` is a lookup the code builds (map URL →
  > MapID). It is not an entity, so the entity schema check doesn't apply. It is not a Grok
  > answer either.
  >
  > **How it can go bad.** `write_json_with_lock` is crash-safe: it writes a temp file, fsyncs it
  > and renames it, so a crash can't leave half a file through it. That leaves rarer ways in:
  >
  > - a writer that bypasses it (the gate counts 56 known raw writes);
  > - valid JSON of the wrong shape (a list or `null` instead of an object);
  > - a truncated download or copy;
  > - a hand edit.
  >
  > These are rare, but the result is large, so the code must not trust a bad read.
  >
  > **What happens today when the read fails:**
  >
  > 1. The code logs a warning and treats the index as empty.
  > 2. Every map's URL lookup misses, so each map in the book gets a new Map record with a new
  >    random MapID. The old records stay behind as duplicates.
  > 3. The new maps go through vision analysis again. Grok bills again unless the identical
  >    prompt is still in the answer cache.
  > 4. The index built from empty is saved over the bad one. The bad one survives only as an S3
  >    old version.
  >
  > The fix: alert, rebuild the index from `maps/*.json` (each map record holds its URL), and
  > never save over an index that couldn't be read.
  >
  > **When Grok's own answer isn't valid JSON** (`grok_client`): the client first tries to repair
  > it. If that fails, it removes the answer from the cache, raises a `json_failed` alert, and
  > the request fails. The next run asks Grok again, which is paid. An answer that is valid JSON
  > but fails the entity schema is blocked at write and not kept as a good answer (the "errors
  > recorded as answers" fix).
  >
  > **Is the prompt cached with the result?** No. The cache stores only the answer. Its key is a
  > SHA-256 of the system prompt, prompt, temperature and model. The prompt is rebuilt from the
  > source on every run, so the same request finds the same answer, but the prompt text can't be
  > read back from the cache. If you want answers to be re-checkable later without re-asking
  > Grok, storing the prompt (or its source record IDs) with the answer is a small change. It
  > would add DynamoDB storage, mostly for chapter-length prompts.
  >

  > Index.json sholud be validated after every write.
  >
- [X]  src/extraction/weather_central.py:1242,1247-1252,448 - weather index.json saved once at the end as a full overwrite (people/places merge with persist_index(base=)): an exception in the loop or a concurrent chapter orphans created files, re-run duplicates them with new random WeatherIDs, keys fail forever ("in the index but missing") - persist_index(index_file,index,base=index_base); save the index in a finally or per created file; explicit entity=; deterministic WeatherID

  > fix
  >
- [X]  src/ingestion/av_scan.py:217-238,343-368 - _quarantine copy/delete failure only logger.warning: infected/unscannable upload stays at original key; copy_object cannot move >5 GB - observe_error with key and role fix; retry; use s3.copy multipart

  > retry with bucket versioning?
  >
  > **Answer (2026-12-05):** Retry, yes. Versioning isn't what makes the retry safe, though; the
  > order is. The code copies to `quarantine/` first and deletes the original only after the copy
  > succeeds, so a failure never loses the file. Plan:
  >
  > - retry the copy and delete a few times with backoff;
  > - if they still fail, raise an actionable alert (key, error, the IAM permission to check);
  > - the file stays where it was, so the next 15-minute drain tries again.
  >
  > A file over 5 GB always fails today, because `copy_object` can't copy it in one call, so
  > retrying won't help. It needs the multipart copy (`s3.copy`).
  >
  > Versioning has a side effect here. Deleting a key in a versioned bucket only hides it: the
  > infected bytes stay as an old version under the original key, and under `contentrepository/`
  > old versions are kept forever. **Question:** should the quarantine also permanently delete
  > that old version once the copy in `quarantine/` is confirmed? That delete can't be undone,
  > but `quarantine/` keeps the copy.
  >

  > fix
  >
- [X]  src/utils/referential_integrity.py:359-410,441-445,449-501,504-549,538-549,src/utils/storage.py:113-124 - repair_dangling_subevents rewrites shared records of ALL books with unconditional S3 put_object (no record_lock/If-Match, bypasses shared_record_upload), irreversibly nulls Sub-eventID judged against event files existing at that moment, and after 90 s timeout keeps running as orphan daemon thread - report only, or repair one book's own records via shared_record_upload.upload_record with complete event listing; cancel flag per record; join thread

  > I don't understand this, is the outcome fixing the record?
  >
  > **Answer (2026-12-05):** It is meant to fix the record, but it can also damage records.
  >
  > **What it does.** An entity's `event_mentions` point at an `EventID` and a `Sub-eventID`.
  > When a chapter is re-extracted, its sub-events can get new IDs, and old mentions then point
  > at sub-events that no longer exist. At the end of each phase, `repair_dangling_subevents`
  > finds those and blanks the `Sub-eventID`, keeping the `EventID`. The mention then links to
  > the event as a whole: still valid, less precise.
  >
  > **Why it is a risk:**
  >
  > - **All books.** It runs over every book's places, units, dates, people and equipment, not
  >   just the book being processed.
  > - **Overwrites.** It writes each record straight to S3 with no lock. If another task updated
  >   the same shared record (another book adding a mention to the same place) in the meantime,
  >   that update is lost.
  > - **Judged on a moment.** "Stale" means "not in the event list at this moment". If another
  >   book is mid-re-run (old events deleted, new ones not uploaded yet), or the listing is
  >   incomplete, valid sub-event IDs are blanked. The old ID isn't saved anywhere, so the link
  >   can't be restored, except from S3 old versions.
  > - **Keeps running after the timeout.** The phase waits 90 seconds and moves on, but the
  >   thread keeps writing in the background until the task exits, possibly mid-pass.
  >
  > **Fix:** report only by default. Or repair only the current book's records, through the
  > locked shared-record upload, against a complete event listing, and stop the thread
  > properly on timeout.
  >

- > fix
  >

  [x]  src/extraction/bibliography.py:702-715,775,755,710 - _atomic_write_json (byte-identical copy of file_lock's) rewrites a bibliography ENTITY record with no schema guard, no record lock, no _last_updated; failure debug-only (not counted by raw-write gate) - write_json_with_lock(Path(f),rec,entity="bibliography") and honour False; observe_error title_backfill_failed

  > fix
  >

- [X]  src/enrichment/enrich_groups.py:232-340,src/extraction/enrich_places.py:508-545,src/extraction/enrich_biographies.py:1229-1316,1548-1592,src/extraction/enrich_groups.py:232-340,src/extraction/image_map_vision.py:222-243,src/extraction/image_place_link.py:274-310, ... (+17 more, see reports) - record read (often loaded up front), then a Grok/network call of seconds to hours, then the whole record written back with write_json_with_lock from the stale snapshot (the lock covers only the write): concurrent writers across ECS tasks or threads lose updates (images, mentions, enrichment fields, a paid result); bibliography/people drivers also hold the snapshot in memory - do the final write inside locked_json (re-read, apply only the fields this step owns, save), as append_entity_image and _find_or_create_place do; load lazily per file; test two writers on one record

  > fix
  >
- [X]  src/utils/file_lock.py:798-882,824-831,969-973,686,src/extraction/map_common.py:186,215-216,src/extraction/map_link_source.py:479,611,src/extraction/images.py:855-866,src/extraction/equipment.py:1946-1971,3421,src/extraction/weather_central.py:378,509-515, ... (+17 more, see reports) - write_json_with_lock returns False for a schema-blocked record with only a raw logger.error; most of its 77 call sites ignore the result, so the record is silently lost while the caller indexes it, registers it in a manifest, counts it as written, or stamps the step done (dangling maps/images/equipment/weather references, orphaned downloads; merge infers "blocked" from mtime); only _guarded_save (locked_json) alerts - observe_error("write_json","update_refused",...) inside the block branch of _validate_entity; check the return at every listed call site (do not index/register/count on False; delete the downloaded file); S3Storage.write_json to

  > fix
  >

**Orchestration**

- [X]  src/ecs_entrypoint.py:325-358,448-460 - SIGTERM emergency sync first attempt has no deadline (only retry is bounded); SIGKILL arrives before lock removal/NAT release/alert; _sigterm_running cleared before sys.exit(143) - run attempt 1 in the same deadline thread (EMERGENCY_SYNC_BUDGET_S); remove lock + alert after deadline regardless; do not clear the flag before exit

  > fix
  >
- [X]  src/ecs_entrypoint.py:6519-6572,6575-6586,6588-6628 - SIGTERM handler _remove_lock takes _lock_guard that BackgroundSync._refresh_lock holds across a DynamoDB call; handler blocks inside 30 s window - do DynamoDB call outside the guard or acquire guard with timeout

  > fix
  >
- [X]  src/ingestion/av_scan.py:666-672,743-746,894-907 - AV drain "no verdict" guard dead: ERROR keys appended to quarantined_keys; ClamAV outage keeps launching one Fargate task per chunk (10 min poll each), av.drain_no_verdict never fires; unscanned counted as quarantined; test stubs scan_staged_binaries - separate unscanned_keys; test not (clean or infected); test real scan_staged_binaries with ERROR scanner

> fix

**Observability**

- [X]  scripts/validate_provenance.py:182-203,258-262 - unreadable chapter or duplicate EventID only logged, not in Findings; mentions of that chapter skipped, book reports PASS - add HARD P2-SRC finding per skipped chapter (WARN for byte-identical duplicate); name the file to fix
- [X]  src/enrichment/bibliography_resolver.py:3246-3265,2985-3000,3418-3503,src/phase3_enrich_data.py:1099-1104 - resolver errors (incl. schema-guard RuntimeError = lost resolution), backend_down and 0-of-N anomalies are logger.warning only; caller keeps only resolved count - observe_error resolve_failed with exc_info; observe_error in summary when errors>0; step fails/alerts on errors
- [X]  src/enrichment/fetch_review.py:33-40,43-48,104,154,165 - _resolve_table swallows silently and falls back to empty local JSONL in AWS mode; scan failure debug-only; list_affirmed drops error count so submit_affirmed_batch silently submits nothing - observe_error in _resolve_table and scan; return error count; alert when errors>0
- [X]  src/enrichment/acquisition_fetchers.py:426-428,52-55,417-424,61-68,254-259 - NARA lookup failure and missing nara_api_key debug-only; 401/403 look like "no scans"; second search at info; raw warnings - observe_warn_counted with status and "set nara_api_key" note; alert once per run on missing key
- [X]  src/ (101 files; list in tmp/p3review2/work/obs.json) - 544 hand-built logger.*("OBSERV ...") lines bypass observe(): never escalate, no _safe sanitising (log forging), 306 have no status=. 6 carry status=error and never reach the operator (src/openserp_worker.py:177,224,240,312, src/phase3_enrich_data.py:598,1308); 17 ".anomaly" lines (geocode 0-of-N phase3_enrich_data.py:286-292, openserp_enrichment x6, bibliography_resolver x3, enrich_groups/enrich_places, noaa_weather, fetch_review - add observe_anomaly(scope,kind,note,**counts) via observe_error and observe_info to observe.py; codemod all 544 to observe(); test that fails on logger.*("OBSERV outside observe.py [full: tmp/p3review2/reports/crosscut_obs_ulid_dry.md]
- [X]  src/ecs_entrypoint.py:2271,2188,2223,2420,4814,4841 - batch-config read failure only logger.error then silently runs paid step in-process (cost, no poller enqueue); _batch_explicitly_disabled returns False on config read error (no-batch book runs batch mode); batch requested but routing said no; scoped Phase 1 downloaded 0 files; reclassification/index cleanup logger.exception steps skipped - observe_error; fail closed
- [X]  src/utils/batch_api.py:979,710,717 - result-count mismatch forces retry of WHOLE paid batch with raw logger.error; BatchSubmissionError metric filter fragile (class rename or traceback match) - observe_error with count and batch id; observe_error("batch","submission_error") and filter on OBSERV batch.submission_error
- [X]  src/openserp_worker.py (whole file) - 4 status=error lines and 0 observe calls: misconfigured worker (:312, exit 2) or dead OpenSERP (:177) never alerted; no per-poll-cycle summary - observe_error at those sites; cycle summary

**Provenance**

- [X]  scripts/validate_phase3.py:356-429,scripts/validate_provenance.py:466-480 - Phase 3 provenance gate checks only people/groups/equipment have some URL field; geocodes, weather noaa_observed, OpenSERP web_results/images, bibliography resolution, map features unchecked - add per-entity P3 checks via entity_registry (hard: geocoded place w/o geocode_source; web_results/images w/o url+capture date+license; noaa_observed w/o station+pinned version; resolved bibliography w/o search_source)
- [X]  src/extraction/enrich_biographies.py:743-766,663-696,1476-1506 - direct-title Wikipedia hit accepted without identity/military check; page=None so fact uncitable; fields_sourced lists every key Grok returned; hard-coded confidence 0.8 - require _is_military_relevant + name check; record page title/URL; fields_sourced from merged keys
- [X]  src/extraction/event_provenance.py:99-160 - one failing event write aborts the rglob walk (later events get no SourceSectionID); EventID absent from index skipped uncounted - try/except per event, count unknown_event/unreadable, one observe_error at end
- [X]  src/extraction/weather_central.py:1325-1333,src/extraction/windows.py:279-282,327-329,330 - _describe_unquoted copies model paraphrase into original_text; settle UNQUOTED credits every paragraph of the window, not logged - original_text None + quote_status "unquoted" (relax guard) or drop; observe_warn_counted per entity
- [X]  src/parser.py:1527-1533,1440-1459,src/ingestion/markdown_structure.py:88-101,175,197 - quote_attribution keyed by detector block index but applied by enumerate(doc.paragraphs) (headings/blank blocks dropped): attribution on the wrong paragraph (only with apply_structure_repair) - carry block index through split_into_blocks or locate by text; test heading before quote
- [X]  src/utils/result_dedup.py:475-508,src/utils/file_lock.py:519-525 - _dedup_list first-seen branch calls _observe on every entry on every guarded write: sets checked_at=today and appends history row (cap 20) for URLs never re-checked: false "verified today", record churn, S3 re-upload, merge conflicts; test only asserts length - stamp only when an enricher re-observed (flag) or history absent; at most once per day on duplicate merge; test history/checked_at unchanged by second dedup_entity

**Security**

- [ ] [G2]  src/utils/fetch_provenance.py:382-389,src/enrichment/grokipedia.py:89-100,292-303,src/enrichment/situational_geocode.py:98-110,src/extraction/supplemental_search.py:118,273,src/extraction/enrich_biographies.py:112,270 - recorded_fetch gates only the first URL syntactically (no DNS check, no IP pin), follows redirects unvetted (allow_redirects defaults True; Grokipedia/archive.org/biography callers pass True; a redirect to 169.254.169.254 or a VPC address is followed) and has no body cap; reported by 5 reviewers - allow_redirects=False always (follow manually, re-vet each hop with vet_url_for_fetch) and stream + stream_capped; untrusted=True mode for scraped URLs; test a 302 to http://169.254.169.254/ is not requested
- [ ] [G2]  cloudformation/compute.yaml:2817-2847,2825,cloudformation/network.yaml:177-179,cloudformation/iam.yaml:281-335,cloudformation/iam.yaml:337-585,369-379,430-445,565-606,53-58,52-61,compute.yaml:582 - ECS task roles are over-privileged: the standalone OpenSERP service (headless Chromium on attacker-influenced URLs, the default Phase 3 uses) runs with the FULL ECSTaskRole (S3 write/delete on the whole bucket, Grok/xAI-management/NARA secrets, Lambda invoke, DynamoDB) and OpenSerpSG egress is 0.0.0.0/0; that one role is also shared by Phase 0/1/2/3/dedup/OCR: Phase 3 can write/delete contentrepository/* (original sources), tag - OpenSerpTaskDef TaskRoleArn: !Ref OpenSerpWorkerTaskRoleArn (or zero-grant role); a per-phase-family Phase 3 role: S3 write/delete only output/*, diagnostics/*, manifests/*, Deny contentrepository/*, prompts/*, blocklists/* ... [full: tmp/p3review2/reports/security_AB_ecs_entry.md]
- [x] [G1]  src/utils/url_fetch.py:118-132,113,127-131,105,src/utils/url_fetch.py:205-209 - _read_hop_text (THE Phase 2/3 fetch path) caps decoded bytes only: no wall-clock deadline, no compressed-read cap/raw.tell, quadratic body+=chunk; slow-drip host (1 byte per 19 s) stalls the step and bills Fargate; over-cap truncated used as page - body,why = stream_capped(resp,_MAX_BYTES); treat too_slow/compressed_too_large as failed hop; observe_warn_counted; test slow-drip/gzip bomb
- [ ] [G1]  src/utils/link_safety.py:588-617,603,536 - strip_flagged_links keeps links past _PAGE_MAX=5000 unchecked (fail-open): attacker pads page with 5000 benign links and malicious one last; _LINK_ATTR_RE matches href="..." in text nodes - drop href/src of every link beyond cap (count in page_links_removed) or refuse to keep page; test 5001st link removed **PARTLY FIXED 2026-12-07; left: _LINK_ATTR_RE also matches href= inside text nodes**

**ULID / schema**

- [X]  src/extraction/images.py:275-315,632-633 - PlaceMentionID/DateMentionID filled with PlaceID/DateID; "linked place" is first place in index order mentioning the sub-event - store the matching event mention's MentionID and entity id in PlaceID/contentLocation; link none if several match; one Sub_eventID index per run
- [X]  src/extraction/equipment.py:2721,2673,2683,2717,3377 - "Sub_eventID": sub_event.get("Sub-eventID", new_ulid()) fabricates a Sub_eventID when no sub-event matches (_find_sub_event returns {} or arbitrary sub_events[0]): dangling unprovenanced reference - set None (schema allows nullable) + observe_warn_counted; never mint a reference id
- [X]  src/utils/json_validator.py:96-146,121,142,144,src/extraction/people.py:1186,places.py:276,people_groups.py:451,weather_central.py:1132,supplemental.py:1060,batch_parallel.py:34,src/utils/json_validator.py:35-56,59-84,182-253,228-235 - _fix_invalid_ulids mints random replacement for any key ending ID/_id (PlaceID, DateID, BibliographyID, SourceSectionID, MapID, EquipmentID, PersonID references, non-ULID ids like NARA/rg12-<ULID>/external) except Event/Sub-event ids; debug only; 5 extractors call it; private name imported; sanitize_json_string also closes quotes/brackets wrongly producing valid-looking wrong JSON; validate_and_write_json has no callers and returns - replace only the entity's own primary key (as file_lock._repair_primary_key); others None + observe_warn_counted or drop; make public [full: tmp/p3review2/reports/crosscut_obs_ulid_dry.md]
- [X]  src/schemas/weather_output.py:157,src/schemas/people_output.py,src/extraction/weather_central.py:681,src/extraction/enrich_biographies.py:1711,src/utils/entity_records.py:35,src/extraction/people.py:531 - event_mentions key: Sub-eventID in people and weather schemas but Sub_eventID written and in 5 other entities; mention items no required/additionalProperties false so written key unvalidated - one spelling Sub_eventID in all schemas + version_steps upgrade; registry-driven test of shared mention fields

### MEDIUM

**Cost / credit gate**

- [ ] [G2]  src/ecs_entrypoint.py:3416-3439 - _refresh_validation_corpus re-downloads every _MENTION_REPAIR_ENTITIES dir in full after every book; imports private name - download only changed keys / ETag compare
- [ ] [G2]  src/ecs_entrypoint.py:6148-6167,6104-6145,1519 - _stop_openserp_if_running: scale-to-0 failure only warns (paid Fargate keeps running); check-then-act race with _start_openserp_if_needed; _openserp_demand_present returns True on error - observe_warn_counted with note; re-check demand before update
- [ ] [G2]  src/ecs_entrypoint.py:7498,7515 - every retrieve task downloads all of output/metrics/ - download only batch_<id>_*.json
- [ ] [G2]  src/ecs_entrypoint.py:1038-1060,1768-1775 - Grok key load failure only logger.error; _preflight_credit_check returns silently, task proceeds - treat missing key for a Grok phase as a preflight stop
- [ ] [G2]  src/openserp_worker.py:186-190 - second defer path returns "defer" with no pause or oe.reset_circuit(); worker loops over every queued entity burning the 24 h deferral budget - same pause/reset as ServiceUnreachable branch
- [ ] [G2]  src/enrichment/bibliography_resolver.py:2209-2212,1830 - time.sleep(60) per NARA 429 with no streak cap; time.sleep(5) before every OpenSERP query incl. first - stop NARA after 2-3 consecutive 429s; sleep between queries only; shared limiter
- [ ] [G2]  src/enrichment/bibliography_resolver.py:1210-1230,1703-1737,1860-1900 - BatchModeCollecting raised on first find: N finds need N serial batch rounds - wrap per-find checks in Pending().item()/raise_if_queued() like _with_followed
- [ ] [G2]  src/enrichment/bibliography_resolver.py:579-610,1253-1277 - _apply_result re-queues findings[0] already queued: extra store read, duplicate-enqueue window - skip queueing when caller queued
- [ ] [G2]  src/enrichment/award_sources.py:467-470,420-451 - sourcing_attempts appended every run, never capped; no skip after no_match (comment says so, not implemented) - skip when last attempt no_match and newer than N days; cap list
- [ ] [G2]  src/enrichment/fetch_review.py:72-105,src/enrichment/find_recheck.py:426 - every call scans whole cache table with FilterExpression begins_with fetchevent# - GSI/key-prefix query or index item; aws_clients.scan_any
- [ ] [G2]  src/enrichment/web_photos.py:527-532 - paid vision verdict cached with bare cache_result; if write raises the entity aborts and next run pays again - wrap, observe_warn_counted, return verdict
- [x] [G1]  src/enrichment/web_photos.py:129-172,2078 - find_photos runs text prefilter (Grok) before checking entity budget - return [] when budget.spent()
- [ ] [G2]  src/extraction/batch_parallel.py:1233-1247 - failed chapter advice "rm -rf cache/api/books/{book_name}/events/" makes re-run re-pay Grok; book_name unquoted in shell; duplicate logger.error - drop advice or shlex.quote; remove duplicate
- [ ] [G2]  src/extraction/bibliography.py:1297-1305 - _near_title_candidates all-pairs O(N^2) (~5 min for 13,566 groups) - bucket by first normalized token
- [ ] [G2]  src/extraction/corpus_links.py:343-380 - each book run lists/reads every volumes/citations file and rewrites all links/*.json; concurrent tasks rebuild same files - rebuild only touched volumes or once per run
- [ ] [G2]  src/extraction/bio_enrich_parallel.py:153-172,111-116 - after GrokModelUnavailable queued persons still run (shutdown wait=True); _fetch_one catches BaseException - shutdown(wait=False,cancel_futures=True); catch Exception
- [x] [G1]  src/extraction/events.py:24-52,200-215,713 - _is_footnote_paragraph rescans all paragraphs per paragraph (O(n^2)); isdigit accepts unicode digits then int() raises - compute header index once; isascii()
- [x] [G1]  src/extraction/image_map_vision.py:222-243,98-101 - exception after verdict turns to undecided, record not saved, Grok re-asked; rejected URL returns persist_failed and alerts forever - save verdict; terminal needs_review state; log traceback
- [ ] [G1]  src/extraction/link_relevancy.py:54-85,35-45,100-114 - billed call per link with free-text title in prompt, no BookID/RequestID, Grok errors warning, should_enqueue_link swallows to undecided - add book/request id; observe_warn_counted **PARTLY FIXED 2026-12-07; left: prompt carries no id (one-word answer)**
- [ ] [G1]  src/extraction/enrich_biographies.py:2029-2060,1509-1545,1724-1790,726-741 - _link_people_to_groups O(people x units x groups); _find_group_file swallows to None (duplicate provisional group); _create_provisional_group failure DEBUG; 5 s Wikipedia sleep inside a lock with hasattr-lazy lock race (6 workers act as 1) - index once; observe; proper lock **PARTLY FIXED 2026-12-07; left: 5 s Wikipedia sleep inside the lock; group index read once per person**
- [ ] [G2]  src/extraction/equipment.py:3607-3645,1350-1375 - _load_event_indices reloads all entity files per event file; _best_fuzzy_candidate re-reads every record per name - build once per run
- [x] [G1]  src/extraction/openserp_maps.py:609-650 - free _check_duplicate_map runs after paid vision/licence; parses every JSON per call - move first; reuse downloaded_urls
- [ ] [G3]  src/phase3_enrich_data.py:452-456,src/extraction/openserp_maps.py:806-870 - no spend cap when external_maps.max_places unset (places x 50 results x vision) - default cap + per-run result budget
- [ ] [G2]  src/ingestion/av_scan.py:477-497,259 - _ensure_prefix does head_bucket + .keep PUT before every move (2 extra requests/file, .keep objects); set(binaries) rebuilt per key - drop or once per prefix
- [ ] [G3]  src/grok_client.py:905-924,941-954,1230-1245,1682,912 - reservations are flat estimates (chars/4 in, 2000 out) never trued up against usage; reasoning models up to 131072 tokens under-counted; gate is a throttle not a ledger; int(os.getenv GROK_EST_OUTPUT_TOKENS) raises on typo - release(est-actual) from result["usage"]; model-aware allowance; parse once
- [ ] [G2]  src/grok_client.py:1242-1253,1203 - exception after batch submitted RELEASES reservation though batch billed at xAI; job row written - never release when submitted_id set; hand off or mark failed
- [x] [G1]  src/grok_client.py:1010-1035,1503-1526 - count mismatch forces live retry of EVERY request (force=True skips 20% guard) on top of paid batch - re-fetch results first (free); cap forced retries; alert with count and cost
- [x] [G1]  src/grok_client.py:2210-2250,2212-2250,2358-2376,2232 - _vision_json no single-flight/cache re-check (identical vision requests billed); TOCTOU key in cache then cache[key]; vision cache key ignores system_prompt - route via _single_flight; one lookup; add system_prompt to key
- [x] [G1]  src/grok_client.py:3059-3115,src/extraction/dates.py:370,places.py:266,people.py:1177 - extract_structured in batch mode never consumes batch answer (use_cache=False, private key never written); re-queued and paid each round; ignores system_prompt; ValidationError after paid answer uncaught - delete or make batch-aware; observe_error and evict
- [ ] [G2]  src/utils/cache_backend.py:89-102,134-155 - preload() scans whole api-cache table (batch_stats#, fetchevent#, locks, queue rows) on every task start; __contains__/__getitem__ two get_items without preload - dedicated table/sparse index; skip fetchevent#/batch_stats#; drop _preloaded gate on hit path
- [ ] [G2]  src/utils/fetch_provenance.py:121-137,140-189,153-158 - _table() does load_config() YAML parse + new boto3 resource per fetch event and per event_recorded; every fetch event permanent DynamoDB item (no ttl) - one cached handle; ttl for non-review events
- [ ] [G2]  src/utils/batch_api.py:331 - [i for i in ids if i in set(ours)] O(n^2) (~4x10^8 ops at 20,000 requests) - hoist set
- [ ] [G2]  src/utils/batch_rounds.py:41-50,150-170,225-240 - invalid BATCH_ROUND_START silently becomes 1 (resumed book gets fresh round cap: cost bypass); observe_error then publish_alert = two alerts per event - warn once with value; observe_error(escalate=False)
- [ ] [G2]  src/utils/credit_gate.py:56-66 - model missing from price table priced as grok-4.3 (under-reserves); override without input/output prices at $0 - observe_warn_counted on fallback; require prices
- [ ] [G2]  src/utils/http_pool.py:39-48 - respect_retry_after_header=True with stock Retry: uncapped Retry-After sleep (3600 s x3 holds a thread) - subclass Retry capping sleep_for_retry (60 s)
- [ ] [G2]  src/utils/config.py:56-66,aws_clients.py:101-104,book_manifest.py:207 - load_config() re-parses config.yaml on every call incl. per-record - lru_cache by path+mtime with test reset
- [ ] [G2]  src/utils/job_queue.py:306-309,148 - mark_in_task failure bare warning: row stays in_task, poller adopts after IN_TASK_ADOPT_SECONDS and batch retrieved/processed twice; ttl 0/None treated as expired (relaunch risk of double-paid batch) - observe_error; check ttl presence
- [ ] [G2]  src/utils/nat_lease.py:76-78,94-95,124-126,src/ecs_entrypoint.py:6345-6384,2178 - lease acquire/heartbeat/release failures and "count failed, assuming demand" bare warnings, pragma no cover: lease expires under live task or NAT never removed (cost runaway); live_lease_count raw scan of whole cache table; ecs_entrypoint NAT lease acquire/heartbeat/release failures are - observe_warn_counted with action; ddb_scan.scan_prefix with projection; tests [full: tmp/p3review2/reports/code_G3_utils_i_z.md]

**Errors recorded as answers**

- [X]  src/ecs_entrypoint.py:6196-6213,6330-6342 - _notify_complete sent for held/quarantined books and hard-codes "All entities enriched"; silent without topic - pass outcome into notice or skip it
- [X]  src/enrichment/bibliography_resolver.py:2196-2230 - NARA 401/403/400 INFO only, returned as transient; revoked key gives not_found every run - service_outage.failed("nara","auth") + observe_error naming key
- [X]  src/enrichment/exact_download.py:175-177,734-740,570 - DNS failure (vet_url_for_fetch None) raised as Refused, recorded download_status error, never retried - distinguish unresolved (Unavailable) from unsafe (Refused)
- [X]  src/enrichment/document_link.py:166,359,386,422-429,383-388,541-556 - parse failure (except pass) or archive.org metadata outage cached as "no document" for 90 days; unchecked log INFO - raise _Unchecked in both; observe_warn_counted
- [X]  src/enrichment/nara_pull_list.py:274-282,285-294,307 - corrupt pull# row returns None silently, operator item shown "needed" and set_status overwrites history; apply_statuses N+1 get_item - observe_warn_counted and keep raw row; batch_get_item
- [X]  src/enrichment/nara_vision.py:113-121 - any Grok exception becomes verdict "unsure" (warning) - return unchecked + observe_warn_counted
- [X]  src/enrichment/noaa_weather.py:56-90,110-161,297-303 - non-200 (401/403/5xx) all TRANSIENT, INFO, uncached: bad token = silent retry storm (3 calls per file); weather.anomaly only warning - observe_error and fail step on 401/403; stop after N consecutive
- [X]  src/dedup/unit_key.py:329-345 - _load_nicknames returns {} on missing/corrupt yaml and lru_cache keeps it; CWD-relative path - observe_error once; anchor path; do not cache failures
- [X]  src/ingestion/book_figures.py:597-636 - _read_s3 failure debug-only; read_figure reports AccessDenied/throttle as "missing" and map dropped - observe_warn_counted with error class; distinguish not-found
- [X]  src/utils/fetch_provenance.py:209-211 - event_recorded returns False on any error with DEBUG; find_queue.already_queued then re-pays Grok relevance - observe_warn_counted; treat unknown separately
- [X]  src/utils/html_safety.py:95-98,src/utils/find_pages.py:162-178 - non-zero child exit (nh3 missing) raises PageTooComplex: infrastructure failure classified as page problem, no find keeps a page - distinct SanitizerFailed + observe_error
- [X]  src/utils/wikimedia_client.py:502-503 - non-200 other than 403/429/5xx (400/401/414/404) returns None silent: malformed request becomes 90-day not_found - count and say statuses
- [X]  src/utils/open_blocklists.py:641-646,582-594 - _manifest swallows every exception as "none yet": transient S3 error resets plausibility baseline, poisoned list passes, manifest forgets copies - treat only not-found as none (is_s3_not_found); alert otherwise

**Wrong data / licence**

- [X]  scripts/read_map_features.py:25,62-71 - default --map-id is the ULID-spec example (fake MapID written); schema-invalid result still written, exit 0; GrokClient cache cache/api differs from cache/grok_cache (map paid twice); direct jsonschema.validate - new_ulid() or require flag; exit 1 on invalid; use cache/grok_cache; use schema_contract validator
- [X]  src/enrichment/bibliography_resolver.py:739,1190,1404-1406,246-249,416-418 - setdefault("source_metadata",{}) returns None when stored null (schema allows null): crashes at .update/.get - one _meta(entry) helper used everywhere
- [X]  src/enrichment/award_sources.py:563,award_hall_of_valor.py:115,127 - source results filtered by canonical award then compared with raw award_hint ("DSC","silver star" never match): citation dropped, no_match recorded - canonicalise both sides in one shared function
- [X]  src/enrichment/award_polite_source.py:63-78,183,192 - body truncated at 10 MB cached and preserved as complete; quadratic body += chunk - treat over-cap as failure or mark truncated; bytearray
- [X]  src/enrichment/_wikipedia_common.py:281-330,146,267,150-163 - transient Commons licence failure stored as license "unknown" and positively cached; images stored with only url/license/source (no article URL or retrieval date) - do not cache unresolved licence; add source_page_url and retrieved; locked append
- [X]  src/enrichment/equipment_images.py:106-123,385 - _strip_enrichment deletes images (incl. vision-passed) when scope flips to GENERIC; nothing recorded - log EquipmentID and dropped URLs; alert before stripping vision-verdict images
- [X]  src/enrichment/fetch_review.py:384-421,544-611,609-611,695-699 - find with no kept page submitted as HTML stub (Phase 0-3 cost on no content, unprovenanced); failures logger.warning not escalated - refuse with observe_warn_counted; escalate batch failures
- [X]  src/enrichment/source_retrieval.py:80-86,130 - load_blacklist returns [] on read/parse error (cwd-relative path): licence gate off, rejected domains downloaded - fail closed + observe_error
- [X]  src/enrichment/wayback.py:155-165 - body += chunk O(n^2); cap truncates silently and returns cut HTML as page - bytearray; truncated flag or reject
- [X]  src/enrichment/wayback.py:81-95 - strong block markers match in bodies of any length: long real page rejected as WAF - apply short-body bound to all markers
- [X]  src/enrichment/ghcnd.py:286-305,323-371 - ghcnd _wanted holds every weather record in memory; (stale-snapshot overwrite listed in the read-Grok-overwrite entry); no_data files only counted, not listed; noaa_observed stamps the nearest station at any distance (a 500 km station shown as local weather) - add a distance cap flag; list no_data files
- [X]  src/enrichment/hyperwar_biblio.py:305-398,440-448 - loose-word category regexes assert authoritative holding, first match wins; derived biblio_note_url never checked to exist - mark match_basis keyword, verified False; emit URL only when in map
- [X]  src/extraction/batch_parallel.py:676,686,1519-1520,1551,1554,1579-1581 - JSON null lists/strings (response.get(key,[]), rel.get("from","")) crash _process_batch_response/_process_one_relationship after entities written (orphans) - (x or []) / isinstance; count skips
- [X]  src/extraction/batch_parallel.py:1519-1526,1549-1555 - relationship key name.lower().replace(" ","_") vs index key normalize_name: multi-word place relationships never written, silent - use normalize_name both ends; count unmatched
- [X]  src/extraction/bibliography.py:1239-1256,1056-1070 - _exact_title_collapse_groups merges on normalized title alone ("Report","Diary" of different units collapse) - require equal author key/archive ref or send to merge-review
- [X]  src/extraction/bibliography.py:85-93 - _resolve_opcit falls back to previous work (guess) - return None; count
- [X]  src/extraction/dates.py:198-209,348-438 - _build_normalized_datetime appends Z to source-zone time; legacy extract_dates sends empty prompt to Grok, retries re-pay, swallows BatchModeCollecting, index overwrite; only caller is tests - delete dead path
- [X]  src/extraction/caption_names.py:236-243,193-197 - _TITLE_NAME IGNORECASE makes [A-Z] match lowercase ("General Eisenhower addresses paratroopers" -> 'Eisenhower addresses paratroopers'), feeds image_person_link; cue regex lacks leading \b - (?i:) for titles only; \b
- [X]  src/extraction/copyright_calculator.py:139,109-115,275-300 - missing publication_country treated as USA; foreign work gets home-term only; URAA restoration/France wartime extensions ignored; owner decision needed - add US-term check for foreign works or return unknown
- [X]  src/extraction/events.py:910-930,589-610,506-545,480-503,931-1000 - retry prompt says "paragraphs" but key is paragraph_numbers; _write_processing_summary writes to CWD, unlocked append, IndexError on empty chapter, reads nonexistent "section"; EventID derived from free-text chapter_title; Sub-eventIDs from LLM paragraph range; _auto_split chunk ValidationError - fix key; remove/repair summary; stable ids; alert chunk failures [full: tmp/p3review2/reports/code_E1b_extract_e_l.md]
- [X]  src/extraction/image_person_link.py:151-170,34-60 - _is_people_photo calls caption(None,...) so never calls Grok (vision gate no-op, always True); index errors DEBUG; observe_warn without note - real vision call or remove claim
- [X]  src/extraction/enrich_groups.py:110-145,207-230,232-345,286-300,356-405 - nationality compare on raw strings (GBR vs UK) rejects correct enrichment as ambiguous; ambiguous not gated by should_re_search so re-sent to Grok every run; military_hierarchy dict .strip() raises; unreadable file DEBUG; _load_enrichable_group twice; write results ignored (logs "Enriched"); only - normalise nationality; gate ambiguous; observe [full: tmp/p3review2/reports/code_E1b_extract_e_l.md]
- [X]  src/extraction/equipment.py:1461-1490,1872-1925,935-985 - latest mention overwrites description/subcategory/specifications nondeterministically, description_source_url stale; variants KeyError; alternate_names list(set()) unordered/unhashable raises; generic exception in _enrich_on_identity runs stamp_checked (failure treated as negative); source_text cut - keep first/merge deterministically; no stamp on error [full: tmp/p3review2/reports/code_E1b_extract_e_l.md]
- [X]  src/extraction/map_features.py:392-394,322,334-337 - features past 400 cut silently, dropped counted never read, map then marked read - observe_warn kept/dropped; do not mark read or record features_truncated
- [X]  src/extraction/map_feature_links.py:568-576,1070-1084,216,406,623 - _date_known added before find_or_create_date succeeds (record neither counted nor registered); fill_coordinates write unchecked; unreadable records treated as missing (duplicate place) - add after success; check write; observe
- [X]  src/extraction/map_unit_match.py:16-51 - group_affiliation substring tests ("ss" in "Assault"); "us" in "russian/australian/austrian"; wrong affiliation vetoes right unit; no tests - word-boundary regex / exact sets
- [X]  src/extraction/openserp_maps.py:773-803,896-898,725 - no per-result try/except: malformed result aborts place (poison pill repeating paid verification); open() without encoding - per-result try; count
- [X]  src/extraction/people.py:722-760,655-690 - _merge_bio_lists drops group_affiliations (loser's vanish); _deduplicate_ranks keeps latest date (promotion is earliest) and only rank/date/branch; _deduplicate_awards collapses repeat awards (second Silver Star lost) - merge affiliations; earliest date
- [X]  src/extraction/people.py:1394-1503,1237,823 - registry keyed by event_file.name ("chapter1-event.json") shared across books: second book's chapter1 skipped; failed sub-event still marked processed; extract_people dead sync path - delete dead path or key by resolved path/book
- [X]  src/extraction/people_groups.py:192-203,228-229,463-475,265,68-112,54-60 - invalid group items dropped with warning only; key-coercion failure debug; _save_group None ignored then event marked processed (group lost); _merge_group drops aliases/nationality/group_type/parent_organization/constituent_units; mentions without MentionID dropped; re-minted MentionIDs duplicate - count; do not mark processed on failure; merge fields [full: tmp/p3review2/reports/code_E2_extract_m_z.md]
- [X]  src/extraction/places.py:104-128,469-477,805-814 - places with null current_name/coords dropped debug-only, takes event link along; hard-coded confidence 0.8 precision approximate for LLM coordinates, no geocode_source; 0.0 coordinate falsy - observe_warn_counted mention_dropped; no invented confidence
- [X]  src/extraction/recall_gap.py:189-207 - appends without dedupe (review_queue.json grows); non-list replaced silently; surname-token matching false positives ("Major Offensive") - dedupe; stricter matching
- [X]  src/extraction/source_section_media.py:32,58-65,149,84-99 - _MAP_HINTS substrings "plan","front","_de_" classify Airplane/Frontline as map; Commons attribution stored in description, creditText/copyrightHolder/acquireLicensePage never stored (CC-BY attribution lost) - word-boundary; store credit fields
- [X]  src/extraction/supplemental_advanced.py:66-104,53-63,387-389,269 - ISBN from plain-text LLM answer no checksum, rejects ISBN-10 ending X, no provenance; enrich_bibliography unlocked read-then-write; raw open(...,"w") container file; verify_archive_url catches only RequestException, debug - ISBN checksum; locked_json; write_json_with_lock
- [X]  src/dedup/unit_key.py:188-209,195-209 - letter companies parse as Roman numbers ("Company C"=100, "Company I"=1, "Company L"=50, "civ"=104) - accept Roman only before echelon noun other than company/troop/battery or 2+ letters; tests
- [X]  src/dedup/unit_key.py:21-41,363-407 - key has no nationality ("5th Panzer Army" matches "5th Army"); callers group_resolver.py:59-62, map_unit_match.py:120-126, enrich_biographies.py:1529-1538 call unit_keys_match without affiliation veto - add veto in callers or key
- [X]  src/ingestion/chunk_pages.py:291-309 - split_pages discards separator page index: one lost/doubled separator shifts every later page (table recovery renders wrong PDF page) - compare index to position, observe_warn on mismatch
- [X]  src/parser.py:28-52,40-46 - YAML meta license defaults to "Public Domain" when absent (legacy default ""): missing licence asserted public domain; yaml syntax errors uncaught; series/book/author/source_url None when key null - default ""; catch yaml.YAMLError with observe_error; str(data.get(k) or "")
- [X]  src/parser.py:268-281,427-438,583-593 - three copies of 500_000-char scan cap: content past cap not scanned for images/maps/footnotes, raw warning only - one _cap_scanned helper; chunked scan at paragraph boundaries; observe_warn_counted with chars dropped
- [X]  src/utils/grok_models.py:236-237 - default_model swallows config error, falls back to grok-4.3 - observe_warn_counted

**Wrong data / licence: status and open questions (2026-12-05)** - all items fixed in code (tests
`tests/unit/test_wlG*_*.py`); not yet validated on a run. Notes:

- copyright_calculator: the conservative rule was already in code (missing country -> `unknown`,
  never USA; a foreign work is US-public-domain only when the URAA US term has also expired);
  `status_for` no longer defaults the country to USA. France's wartime extensions are not modelled
  (open question Q19 at the top).
- read_map_features: uses `cache/api`, the cache the map pipeline (`map_link_source`) reads, so the
  script and the pipeline share answers (the TODO assumed `cache/grok_cache`).
- dates: the dead `extract_dates` path is deleted. `normalized_datetime` now ends in `Z` only for a
  Zulu/GMT/UTC source time; stored records keep their old `Z` (mixed until regenerated). (open
  question Q20 at the top).
- events: EventID (from `chapter_title`) and Sub-eventIDs (LLM paragraph range) are NOT re-derived:
  changing them re-keys ingested data (re-key approved 2026-12-06: Q2 at the top).
  `_write_processing_summary` is removed (it wrote `logs/processing_summary.json`, still tracked in
  git: Q21 at the top).
- people: the processed-events registry is shared across books, now keyed `<book>/<file>`
  (`_entity_common.event_registry_key`); legacy bare-name entries are not trusted (each event
  re-processed once, first attempt served from the Grok cache). Follow-up: people_groups and
  weather_central registries use other key schemes.
- maps 2.32 / map_features 2.27: a map cut at MAX_FEATURES is stored with `features_truncated`,
  marked read, one counted alert (no endless paid re-reads).
- Wikipedia images: an unresolved Commons licence keeps the article and omits the image (never
  "unknown"); the image is retried only when the article is looked up again. (open question Q22
  at the top).
- fetch_review: a find with no kept page is refused (counted alert) and stays approved. (open question Q12 at
  the top).
- ghcnd: stations beyond `weather.ghcnd_max_station_km` (default 50) are not used; no-data files are
  listed (sample of 10) each run. The in-memory `_wanted` map is unchanged (bounding it doubles reads).
- unit_key: a single letter is a Roman numeral only before corps/army/fleet; a German-marked unit
  never matches an unmarked army/corps (`unit_keys_match` veto, stored keys unchanged).
- recall_gap: a surname matches as the last token or before a connector (of/de/van/von), so
  "General Patton" does not resolve to "Patton Hall".
- award matching: a cluster/year marker must agree when both sides carry one; one-sided markers still
  match.

**Lost writes / concurrency**

- [X]  src/phase3_enrich_data.py:1187-1191 - .phase_results.json (control file) written with bare write_text; SIGTERM mid-write loses errored_sources/corrupt_records/service_outages - temp + os.replace or write_json_with_lock
- [X]  src/enrichment/bibliography_resolver.py:3229-3280,3239,3277,3118 - re-reads file with raw json.loads outside try; concurrent delete/bad JSON aborts run loop - use data in hand or json_io.read_json
- [X]  src/enrichment/award_source_pages.py:103-136 - one error file per (person,award,day) overwritten; person_id unsanitised in key; failure warning only - safe_path_segment; observe_warn_counted
- [X]  src/enrichment/fetch_review.py:168-186,188-207 - set_review_status get_item+put_item of only {cache_key,response} drops other attributes (TTL), no condition, any transition allowed; local JSONL rewrite non-atomic - update_item SET response with ConditionExpression on previous review_status
- [X]  src/extraction/batch_parallel.py:930-952 - index full overwrite under in-process lock only; result ignored (guard refusal leaves unindexed entities) - persist_index(index_file,index,base=snapshot); alert on False
- [X]  src/extraction/image_place_link.py:243-310,513 - _set_image_content_location scans every image per name (O(n^2)), flips contentLocation between places each run, unlocked; observe_warn without note - stable choice; locked_json
- [X]  src/extraction/equipment.py:3174-3190,3383-3430,2019-2045 - index generation failure raw warning; _autocreate_minimal_equipment outside lock and not in _CREATED_THIS_RUN (duplicate stubs); process-local locks so two ECS tasks duplicate records - lock; cross-task dedup
- [X]  src/extraction/entity_writers.py:55-76,134-160 - _count_creation counts attempt not creation; observe_error (SNS) runs while holding dates index lock - count on success; alert outside lock
- [X]  src/extraction/map_finds.py:233-246,275-289 - refused approved-map write only warning, retried every run; unreadable records skipped so find may import twice - observe_error
- [X]  src/extraction/people.py:1118-1178,956-1000 - network enrichment (~3 min/person) inside locked_json(person_file); Person(**merged) failure inside lock aborts with no alert - enrich a copy, then lock/merge/save
- [X]  src/extraction/map_features.py:105-112,src/extraction/map_common.py:255-285,src/extraction/openserp_maps.py:433 - out.write_bytes(body) non-atomic (truncated image read as map); download_map_image duplicated in openserp _download_map_image - atomic write; one helper
- [X]  src/ingestion/av_scan.py:686-710 - _infected ignores _move_key result: reports dest quarantined, reject/freeze every 15-min drain while file sits in unscanned/ - observe_error once, skip reject/freeze until move succeeds
- [X]  src/dedup/merge.py:509-553,696-701 - after merge update_event_refs rewrites primary on disk but next secondary merged from stale in-memory primary, reverting rebased ids - re-read primary after update_event_refs
- [X]  src/dedup/merge.py:292-300,281 - update_index raw non-atomic write, crashes on corrupt index after primary written; merge_generic never updates index - read_json + write_json_with_lock; observe_error
- [X]  src/ingestion/review_reject.py:109,266 - one marker per (category, book): second reject overwrites first (lost evidence); unnamed books share unknown - include key hash or timestamp in marker name
- [X]  src/utils/cache_backend.py:169-185 - clear() begins_with(cache_key,prefix) without "#" boundary deletes sibling prefixes; local drop disagrees; no caller today - filter prefix + "#"
- [X]  src/utils/artifact_store.py:81-99 - master and manifest non-atomic; same-name artifact overwritten silently; safe_path_segment may merge ids; missing provenance stores {}; plain warning - temp+replace; refuse differing overwrite; require provenance; observe_warn_counted
- [X]  src/utils/record_lock.py:56-122,36-40 - fixed 60 s lock with no heartbeat or lost signal (slow 50 MB merge outlives it); release_failed INFO; RECORD_LOCK_WAIT_SECONDS=nan loops forever - observe_warn when conditional delete fails; validate nan
- [X]  src/utils/record_merge.py:178-191,75-90,116 - _schema_version conflict resolved "ours": stale task downgrades stored version; duplicate identities fallback not re-checked so identical list items collapse silently - take greater schema version; recheck
- [X]  src/utils/search_cache.py:155-186,217-248 - bump_counter read-modify-write (lost counts, once_per_day double); cached_answer records empty answer 90 days when fetcher swallowed an error without service_outage.failed - update_item ADD with condition; enforce contract
- [X]  src/utils/storage.py:132-138,49-59,113-124 - S3Storage.exists treats every ClientError as missing; write_json returns None silently when schema guard blocks; LocalStorage.write_json non-atomic - is_s3_not_found; return bool; atomic
- [X]  src/extraction/equipment_disambiguation.py:339-340 - append to shared JSONL from parallel threads/tasks with no lock; failure debug - locked append; observe_warn_counted
- [X]  src/utils/shared_record_upload.py:126-148,133-148 - key_collision (names from LLM text, attacker-steerable) replaces stored record; not_mergeable (non-object or >50 MB) replaces stored with local: hostile record forces clobber; field conflicts are logged at INFO only so the other task's change is silently discarded; record_merge _schema_version - refuse upload, quarantine local under new name, alert; keep stored copy on not_mergeable [full: tmp/p3review2/reports/security_G_utils.md]

**Lost writes / concurrency (MEDIUM): status and notes (2026-12-05)** - all items fixed in code (tests
`tests/unit/test_lwm*_*.py`); not yet validated on a run. Notes:

- Already fixed by earlier rounds (pinned by tests): batch_parallel index (`persist_index(base=)`),
  storage.py (is_s3_not_found, bool return, atomic local write), people.py enrichment outside the
  lock, equipment_disambiguation locked append, map_finds refused write (observe_error).
- record_lock: lease scales with record size (`shared_record_upload.lease_for`, 60-600 s); the
  forged-row ceiling is fixed (`LEASE_MAX_S`), a lost lock is alerted at release. No heartbeat.
- shared_record_upload: a key collision / unmergeable record no longer replaces the stored copy:
  ours is held under `needs-review/conflicting-shared-records/` (one alert per copy). Operator: IAM
  for that prefix.
- search_cache counters are DynamoDB `ADD` (one write per bump); old `n|date` counters are seeded
  on first bump.
- fetch_review: status changes are conditional `update_item` with a transition table; a find
  rejected after its page was uploaded is alerted once with the S3 key (delete it by hand).
- equipment stubs get a deterministic EquipmentID (`deterministic_ids.equipment_stub_id`); existing
  records keep theirs.
- review markers of event-style categories carry a key hash (no overwrite); state categories
  (metadata, phase3-validation, phase3-records) keep `<book>.json`.
- artifact_store keeps every distinct original (`original/<sha8>-<name>`), manifest `history`.
- dedup now rebases `images` (contentLocation.PlaceID) after a place merge.
- av_scan: a failed quarantine move of an infected file still freezes the submitter (kept: safer).

**Orchestration**

- [X]  src/ecs_entrypoint.py:1496-1557,1215,1218 - OpenSERP start: running service with empty IP returns silently (stale openserp_url); forceNewDeployment can kill another task's deployment; RUNNING treated ready without health probe; IP discovery debug/warning only - fail loudly on empty IP; probe :7001; observe the failure cases
- [X]  src/ecs_entrypoint.py:2323-2352 - _indexed_keys: unreadable entity index only observe_warn; Phase 3 may recreate existing entities - stop the run (observe_error + raise)
- [X]  src/ecs_entrypoint.py:6631-6672 - run_submit_only called directly from _dispatch --submit-only does not call _claim_enrich_attempt (no attempt cap) - claim in run_submit_only when not prepared
- [X]  src/openserp_worker.py:133,120 - heartbeat failure debug-only (visibility lapses, duplicate work, stale delete); 45-min cap plain warning - observe_warn with action; flag checked before delete
- [X]  src/openserp_worker.py:155-185,216-250,266-301 - SQS receive/delete/send unguarded; transient ClientError kills worker with no OBSERV; failed delete after requeue duplicates message - _sqs_call wrapper retry once + observe_error; log requeue_delete_failed
- [X]  src/openserp_worker.py:182 - time.sleep(OUTAGE_PAUSE_S) not interruptible by SIGTERM - _shutdown.wait(OUTAGE_PAUSE_S)
- [X]  src/phase3_enqueue_openserp.py:174-190 - enqueue sent messages but mark_draining fails: returns RUN, Phase 3 and workers duplicate searches - return WAIT when sent>0 or tag messages with run id
- [X]  src/enrichment/exact_download.py:657-698,597,211-212 - NARA record over NARA_MAX_SCANS set gated with no approval enqueued, waits forever, INFO ok; LinkFlagged/other _hop exceptions become Unavailable retried every 12 h - status needs_operator + observe_warn_counted; map LinkFlagged to Refused
- [X]  src/extraction/batch_parallel.py:953,1758-1799,2009-2011,1301-1306 - _enrich_each runs HTTP/Grok enrichment synchronously inside async _batch_extract, blocking loop for hours (heartbeats, other chapters) - run_in_executor with copied context, semaphore
- [X]  src/extraction/intra_corpus.py:116-128,61-75 - _corpus_volumes_present swallows failure at DEBUG and returns partial set: phase3_enrich_data.py:759 reports held volumes as missing; from_SourceSectionID None when book not in book_to_section (keyed on title not slug); observe_warn without note - observe_error; key on slug
- [X]  src/extraction/equipment.py:1555-1600,1930-1985,2019 - _merge_into_existing/_create_new_equipment call _enrich_on_identity (network+Grok) while holding exclusive file lock / process-wide _FIND_OR_CREATE_LOCK - enrich outside the lock
- [X]  src/extraction/places.py:532-544 - _build_new_place_record (Grokipedia+Wikipedia network) inside locked_json(index_file): all place creations wait - build, release lock, re-check, write
- [X]  src/extraction/source_section.py:386-396,407,482-484 - BatchModeCollecting (an Exception) swallowed at 482/386/394 if Phase 2 client in batch mode - except BatchModeCollecting: raise
- [X]  src/ingestion/av_scan.py:781-814 - drain lock non-atomic head+put (two drainers both scan, Fargate cost); lock failure warning only - put_object IfNoneMatch="*" / IfMatch=etag
- [X]  src/dedup/merge.py:534-541,707-714,515-553,748 - inconsistent backup-failure semantics (people returns merged=False; generic repoints and returns True leaving duplicate); records without id not repointed, info only - one semantics; observe_error
- [X]  src/utils/link_safety.py:206-209,215-226,327-331,src/utils/url_fetch.py:207-209,src/utils/url_registry.py:260-265,src/utils/url_hygiene.py:576-578 - ServiceUnreachable/GrokUnreachable (Exception subclasses) swallowed by except Exception: a lasting DynamoDB outage does not defer the book - shared _reraise_stop (from search_cache) first in each handler; test
- [X]  src/utils/url_fetch.py:205-209 - after claim, exception in _do_fetch returns DEFERRED with logger.error and never release(): URL in_progress for 10 min, others defer - release(clean) in handler; observe_warn_counted
- [X]  src/utils/pending_queue.py:388-427,628-630,182-186 - defer() has no condition on existing defer_cause: late funding/connectivity/source_outage deferral replaces an operator hold (failure/config/validation/dedup_review/schema_upgrade) and resets attempts; source_outage_retry_hours swallows config error; remind_held failure bare warning - ConditionExpression on defer_cause; counted warn; observe_warn
- [X]  src/utils/openserp_drain.py:293-302,212-213 - note_backlog claims row drained THEN forget can raise: autoscaler never launches Phase 3 for that book - wrap forget (counted warn); always return claim result

**Orchestration (MEDIUM): status and notes (2026-12-05)** - all items fixed in code (tests
`tests/unit/test_or*_*.py`), not yet validated on a run. Notes:

- OpenSERP start: a running service is used only after its private IP answers on :7001 (up to 12 min);
  `forceNewDeployment` only when no task is running or pending; one alert per failure.
- A stored entity index that can't be read stops the task with exit 83 and holds the book (no retry).
- `--submit-only` claims the attempt (cap) when run directly.
- OpenSERP fill: if the queue row can't be marked draining after 3 tries, Phase 3 runs the searches
  itself (RUN); WAIT only when another run owns the row.
- AV drain lock: S3 conditional writes (`IfNoneMatch`/`IfMatch`); an unexpected lock error now SKIPS
  the drain (was fail-open). Follow-up: the lock key `unscanned/.scan-lock` sits in the upload prefix,
  so a principal with PutObject there can hold the lock (fails closed and loud); moving it needs IAM.
- Dedup merge: backup failure = no change in both merges; an incomplete merge removes its undo record.
- pending_queue: a transient defer never replaces an operator hold.
- url path: GrokUnreachable/ServiceUnreachable are BaseExceptions, so `except Exception` never swallowed
  them (item premise false; pinned by tests). url_fetch releases its claim on any failure.
- batch_parallel enrichment runs in a dedicated thread pool; the people enricher (uses the Grok
  client) runs one at a time because `grok_client.extract_json`'s `_json_*` counters are unlocked.
  Follow-up: lock those counters, then drop the serialisation.
- equipment / places enrichment outside locks was already fixed (9bb7847c); pinned by tests.
- exact_download: a gated record with no approval item alerts (counted) with the release steps; a
  flagged link is Refused (terminal). No `needs_operator` status was added (schema enum).

**Observability**

- [ ] [G2]  src/ecs_entrypoint.py:3590-3598 - _prov_enforce failure is a bare logger.warning; end-of-phase provenance repair silently skipped - observe_warn/observe_error(escalate=False) with note
- [ ] [G2]  src/ecs_entrypoint.py:3382-3413 - _post_sync_referential_enforce reports failed/NOT-MEASURED audit as observe(warn) with no note - add note; observe_warn for unknown/error
- [ ] [G2]  src/ecs_entrypoint.py:7086-7102,7090 - _notify_batch_submitted reads SNS_TOPIC_ARN which is set nowhere (infra sets NOTIFICATION_TOPIC_ARN); notice never sent; tests set the var themselves - use one variable or publish_alert default topic; test with only NOTIFICATION_TOPIC_ARN
- [ ] [G2]  src/ecs_entrypoint.py:3295-3349,6387 - _advance_doc_lifecycle("3")/_offramp_doc_needs_review failures only logger.warning (held book re-dispatched); MULTI_DOC_ENABLED parsed twice - observe_error with manual command; use _multi_doc_enabled()
- [ ] [G2]  src/ecs_entrypoint.py:3184-3230 - manifest-listed key that 404s alerts every run after merges (benign alert) - reconcile manifest on delete or counted warn for deleted keys
- [ ] [G2]  scripts/validate_provenance.py:581-596 - gate_mode() swallows config error / unknown value and returns warn: configured block gate fails open - observe_warn naming the bad value
- [ ] [G2]  src/openserp_worker.py:279,283-286 - undecodable body / missing ReceiptHandle: bare except, no OBSERV, no count; message deleted - catch (ValueError,TypeError); observe_warn_counted; log clean_for_log(body[:80])
- [x] [G1]  src/phase3_enqueue_openserp.py:74-79 - unreadable entity file skipped with logger.debug, bypasses entity_records.load_record (corrupt alert + hold); no isinstance(dict) guard so list JSON aborts the fill - use load_record; count skipped; warn once
- [ ] [G2]  src/phase3_enrich_data.py:30,54,287,1577 - raw exception text logged despite own comment requiring C0 stripping - use collapse_text(e,N); delete dangling comment
- [x] [G1]  src/phase3_enrich_data.py:1167-1180,1096 - NOAA/GHCN-D step skipped silently when output/weather missing; ghcnd/bibliography_resolver imports outside run_step - log/observe the skip; import inside the lambda
- [x] [G1]  src/enrichment/bibliography_resolver.py:436-477,455 - _enrich_from_biblio_note swallows every exception at DEBUG after mutating source_metadata (half-applied) - build changes first, apply atomically, observe_warn_counted
- [x] [G1]  src/enrichment/award_registry.py:43-45,94-100,103-105 - missing registry returns () cached, plain warning (award sourcing silently off); unimplemented adapter skipped at debug; sources_for rebuilds sources per person per award - observe_warn_counted each; cache per (code,storage)
- [x] [G1]  src/enrichment/fetch_review.py:485 - _claim_content_hash non-conflict errors debug and fail open (duplicate ingested) - observe_warn_counted
- [ ] [G1]  src/enrichment/followed_links.py:84-85,123-124,293-294,247-269 - three silent broad excepts (config, HTML parse, find_pages); follow budget per process so batch relaunches reset it - observe_warn_counted; persist budget **PARTLY FIXED 2026-12-07; left: follow budget per process**
- [x] [G1]  src/enrichment/unit_patch.py:243-248 - output_root None returns with debug: every SQS-worker run silently skips patches - observe_warn_counted once per process
- [ ] [G2]  src/extraction/batch_parallel.py:1157-1164,1182-1189 - observe_warn("phase2","slow") has no note - add note
- [x] [G1]  src/extraction/batch_parallel.py:1790-1799,1777 - _enrich_in_place failures logger.warning uncounted; enrichment silently skipped when PHASE2_REFERENCE_LOOKUPS=0 - observe_warn_counted; one-time notice
- [x] [G1]  src/extraction/bibliography.py:269-281 - _store_notes broad except plain warning per note, failure count not alerted - observe_error once per chapter
- [x] [G1]  src/extraction/bibliography.py:1459-1489,1470-1475,1484-1488,1259-1288 - _persist_merged_bib guard refusal raw logger.error; broad except returns -1 with warning (outer observe_error never sees it); except OSError pass leaves shard - observe_error with group and action; count unlink failures
- [ ] [G2]  src/extraction/corpus_links.py:125-145,281,325 - store.list_files errors unguarded despite docstring "said not raised"; abort step, build_ingest_list not run - catch with observe_error + s3:ListBucket note
- [ ] [G2]  src/extraction/_entity_common.py:268-306,26-43 - drain_enrichment_futures failures raw warning uncounted; load_book_metadata raises on malformed JSON despite docstring - observe_warn_counted with failed count; json_io.read_json
- [ ] [G1]  src/extraction/events.py:376-384,427-470,415-424,1042-1070,1397-1412,692-700,749-780 - _marks_from_refs failure swallowed at DEBUG (sub-event loses refs); _sample_norefs function attribute racy; _validate_paragraph_range bare except; _emit_source_section_safe only warning though missing section breaks entity->event->section chain; coverage re-reads via json.load - observe_warn_counted / observe_error with file and fix **PARTLY FIXED 2026-12-07; left: coverage check re-reads the parsed file**
- [x] [G1]  src/extraction/images.py:720-727,819-866 - images.py: captioner init failure only a plain warning (vision captioning silently off for the run); url-less images never deduped (random new_ulid, re-run duplicates them) - observe_error; dedupe by content hash
- [ ] [G1]  src/extraction/image_captioner.py:112-160 - caption failure warning without image id/url; NaN confidence auto-accepted; classification unvalidated; no BookID on vision request - log id; clamp/check NaN; validate enum **PARTLY FIXED 2026-12-07; left: BookID/RequestID on the caption vision request (REQUEST_BOUND kind)**
- [x] [G1]  src/extraction/enrich_places.py:508-545,580-624,490-500,449-460 - ignored write result; anomaly only at 0 enriched raw warning; logger.error "Directory not found" return 0 silent no-op in enrich_all_* - observe_error
- [x] [G1]  src/extraction/enrich_biographies.py:1229-1316,1983-2026,30-70,109-160 - not_found write result ignored; worker failures raw warning with no needed/enriched anomaly for people; Heartbeat.stop not in finally; award citation/title membership logger.warning only; _persist_award_errors/_award_storage DEBUG-only - observe_*; try/finally
- [ ] [G2]  src/extraction/openserp_maps.py:276-348,290-300,351 - search_with_openserp failures logger.warning OBSERV per place (missing ./tools/search_maps = hundreds); dead query work; _get_event_context dead - observe_warn_counted
- [ ] [G2]  src/extraction/search_history.py:76-77,89-90,110-111 - three except pass with no signal: cache outage makes mark_searched local only (Spot replacement repeats paid searches); _save rewrites whole list per mark - observe_warn_counted; batch saves
- [ ] [G2]  src/extraction/starvation_signal.py:462-492,src/extraction/recall_gap.py:243 - starvation alarm and recall-gap notice are plain logger.warning: the loud alarm never reaches Slack/email - observe_warn(_counted)
- [ ] [G2]  src/ingestion/av_scan.py:961-972,948-950 - _poll_av_result swallows every error for 10 min then bare TimeoutError; raw logger.error - retry only not-found; include last error; observe_error
- [ ] [G2]  src/ingestion/review_reject.py:130-159,261-283 - marker write and SNS failures logger.warning (no topic = silent); clear_metadata_gap head_object any error returns silently; pragma no cover hides branches - observe_error; publish_alert; is_s3_not_found
- [ ] [G2]  src/grok_client.py:2870-2897,2882-2896 - _observe_identity observe_error/warn without note (escalated alert with no action); identity_missing per answer not counted; _record_desync_drop escalates once per request (500-request desync = 500 Slack alerts) - add note; observe_warn_counted; one observe_error with count
- [ ] [G2]  src/grok_client.py:2428,2527-2530,2569-2579,1713-1715,2502-2516 - truncation/unparseable vision/short answer raw logger.error for lost paid answer; cache-clear hint has wrong key/backend - observe_error/observe_warn_counted with note; evict via cache.pop
- [ ] [G2]  src/schemas/schema_contract.py:325-340 - say_unusable raw warning for records excluded from merges: no count, no escalation - observe_warn_counted; observe_error for invalid
- [ ] [G2]  src/utils/batch_api.py:1030-1033,978-985,560-565,618-621,689-694 - on_desync failure DEBUG only (the one alert can vanish); count mismatch raw logger.error and fires "0 != 0" for empty submit; two distinct requests sharing a request id second dropped with warning and no counter; billed-or-not decided by "HTTP 429" in str(e) - observe_warn_counted/observe_error with note; counter; typed attribute on XaiUnavailable
- [ ] [G2]  src/utils/grok_balance.py:236-238,214-234,99-113 - monitor thread _run has no try/except: dies silently, low-balance monitoring stops; thresholds_invalid warning each call - wrap check(); observe_error
- [ ] [G2]  src/utils/fargate_prices.py:199-217 - load() returns None silently (absent/unreadable/insane/stale): ladder never upsizes; stale = price_refresh failing - observe_warn_counted with reason
- [ ] [G2]  src/utils/url_hygiene.py:551,576-578,src/utils/url_fetch.py:104-106,130-132 - safe_get returns None for blocked and for ANY network/TLS/LinkFlagged exception with only logger.debug - observe_warn_counted("fetch","failed",key=(host,exc type)); log LinkFlagged separately
- [ ] [G2]  src/utils/source_outages.py:374-391 - alert_window.claim taken before publish_alert; failed publish suppresses the "down N days" alert 24 h; False result unchecked - release claim when not published
- [ ] [G2]  src/utils/referential_integrity.py:156-173,186-189,468,542-548,597,601-622,87-93,401-403 - skipped unreadable record only warning and audit report does not say incomplete; _event_files swallows listing exception (empty PK set makes every ref dangle); status=unknown only warning (advisory at 90 s on S3); alert lists counts with no action - return skipped_records/event_files_unreadable; observe_warn_counted; observe_alert with command
- [ ] [G2]  src/utils/provenance_integrity.py:221-226,331-357,288-295 - except continue drops entity whose schema failed to load (report says none missing); _alert bypasses observe_*, silent without topic, static schema "structural gaps" alert every run (benign) - observe_error schema_unloadable; use observe_alert; drop static alert
- [ ] [G2]  src/utils/yield_observer.py:481-497,549-550,484-497 - starvation/regression verdicts only logger.warning with no action; count_nonempty_fulltext returns 0 on exception (false starvation) - observe_warn/observe_error with event, chapter, command
- [ ] [G2]  src/utils/runtime_tables.py:473-487 - escalated error note says "loaders silently fall back to empty tables" with no action - name the fix (rebuild image, Dockerfile COPY config/ data/)
- [ ] [G2]  src/utils/search_cache.py:255,src/utils/batch_rounds.py:251 - shared cache failures return "not searched"/False/None: paid search or request repeated while cache down - observe_warn_counted
- [ ] [G2]  src/extraction/enrich_places.py:100,127,498,560,enrich_groups.py:340,98,places_grok_geocode.py:215,904,grokipedia.py:159,201,221,fetch_review.py:93,132,155,map_common.py:309,322,openserp_maps.py:57,87,157,172,intra_corpus.py:76,95,106 - silent/debug handlers hiding repeat failures (registry never learns URL searched; known-person set silently empty; licence fetch failure read as no licence; classify_link returns external on error); fetch_review.py:155 observe_warn load_errors without note - observe_warn_counted with note
- [ ] [G2]  src/extraction/people.py:686,enrich_biographies.py:115,462,948,1785,equipment.py:834,2902,events.py:457,bibliography.py:758,people_groups.py:228,enrich_places.py:36,source_recheck.py:146,openserp_enrichment.py:1565,3277,bibliography_resolver.py:476,3201,starvation_signal.py:41,62 - DEBUG-only per-item failures: step tally (_StepLogTally WARNING+ only) reports enriched=0 warnings=0 after 400 failures - one observe_warn_counted per handler
- [ ] [G1]  src/utils/referential_integrity.py:424,186,src/utils/deterministic_ids.py:128,156,src/phase3_enrich_data.py:895,src/extraction/events.py:1059,1351,1410,src/ecs_entrypoint.py:5944,5042,1457,1338,4338, ... (+1 more, see crosscut_obs_ulid_dry) - _repaired_record_is_writable returns True on ANY exception (writes record it could not validate); reconcile_echoed_keys returns keyed unchanged on error; _book_section_index {} silent; event normalisation failures; _dir_all_current False; barrier/NAT control-plane results {} / False - return False + observe_error; observe_error; observe_warn_counted **PARTLY FIXED 2026-12-07; left: deterministic_ids.reconcile_echoed_keys and ecs_entrypoint control-plane results**
- [ ] [G2]  src/ecs_entrypoint.py:136,439,3499,3221,930,src/dedup/merge.py:313,338,425,src/extraction/batch_parallel.py:889,equipment.py:2161,windows.py:210,sub_events.py:65,src/utils/validation_stats.py:159,src/enrichment/exact_download.py:775 - alert notes that do not say what to do (informational at status=error; no remedy) - add action/remedy; escalate=False for benign
- [ ] [G2]  src/enrichment/bibliography_resolver.py:165,fetch_review.py:155,batch_parallel.py:1157,1182,equipment.py:675,686,image_person_link.py:213,image_place_link.py:98,308,515,intra_corpus.py:176,link_assets.py:213,361,map_common.py:213,282,map_feature_links.py:919, ... (+4 more, see crosscut_obs_ulid_dry) - 20 observe_warn without note (18 observe( calls without note; check 6 with status warn/error); people_groups.py:265 create_blocked (schema guard refused new group), map_common.py:213,282 path-escape attempt, runtime_tables.py:71 missing DynamoDB table should be observe_error - add note= to every one; observe_error for those four
- [ ] [G2]  src/ecs_entrypoint.py:1903,4696,src/phase3_enrich_data.py:48,src/utils/validation_stats.py:413,src/ingestion/av_scan.py:203,review_reject.py:145,src/utils/validation_stats.py:384-417 - six direct SNS publishes bypass publish_alert (attempts, failure line, subject cap, no-topic handling); av_scan and review_reject lose "publish failed" line - publish_alert(subject,message)
- [ ] [G2]  src/ecs_entrypoint.py:1051,4814,4841,src/dedup/merge.py:174,179,519,679,535,708,src/extraction/batch_parallel.py:897,1350,1357,equipment.py:2144,2147,3165,weather_central.py:1190,places.py:289,people_groups.py:349,370,supplemental_advanced.py:269,chunked_extract.py:64, ... (+15 more, see crosscut_obs_ulid_dry) - raw logger.error reporting a loss that never escalates (secret load failed, merge write BLOCKED / backup failed, batch extraction failed, event/parsed file unreadable, all N attempts failed, truncated/no response, items dropped, grok wasted spend, validation drop, "Directory not found") - observe_error with note (rate-based for grok_client); one observe_error for missing input dir
- [ ] [G2]  src/phase3_enrich_data.py:180,200,1308,1419 - geocode steps (_geocode_places, _geocode_late_places) not wrapped by run_enrichment_step (no step_start/step/duration); steps gated off by config print nothing; steps return one integer so failed/skipped/not_found invisible (no summary line: bibliography, bibliography_resolve, equipment_images, - wrap both geocode steps; emit phase3.step_skipped reason=config; StepResult(enriched,failed,skipped,not_found); verify set-aside alert fires [full: tmp/p3review2/reports/crosscut_obs_ulid_dry.md]

**Provenance**

- [X]  src/ecs_entrypoint.py:2625-2670 - _download_phase3_provenance_inputs failure alerts but Phase 3 continues, writing records with no SourceSectionID - stop via _alert_phase_stopped + _queue_followup + _exit_before_work
- [X]  src/ecs_entrypoint.py:3442-3455 - unscoped Phase 3 (no BOOK_NAME) skips provenance gate and is never held - validate the corpus or fail closed
- [X]  scripts/pin_ghcnd.py:117-134,95-104 - MANIFEST.json has no source bucket/keys/pinned_at/etag/sha256/pinned_by; ghcnd cannot verify; re-pinning with fewer --years silently narrows CURRENT.json; s3.copy no ChecksumAlgorithm - add fields, verify on first read, warn if years not a superset
- [X]  src/enrichment/bibliography_resolver.py:2610-2650 - _page_verdict fetches page every pass, uncached, no recorded_fetch provenance - cache per run; record the fetch
- [X]  src/enrichment/exact_download.py:463-479,637-642,src/enrichment/acquisition_fetchers.py:69 - NARA PDF built from up to 25 scans; provenance has only catalog URL and PDF hash; no manifest_sha256 check - store scans (url,size,sha256) and manifest_sha256 in provenance and source_metadata.download
- [X]  src/enrichment/award_polite_source.py:187-200,award_source_pages.py:44-70,award_hall_of_valor.py:126 - preserve_page path dropped: award carries no pointer to preserved page; cache hit skips preservation; retrieved_date is run date for earlier-cached page - add preserved_path and true fetch date to AwardCitation and award record
- [X]  src/enrichment/find_recheck.py:173-185,397,86-87,428 - kept page missing/altered (PageUnusable): live page recorded as new baseline silently; corrupt state silent - observe_warn_counted with fetch_event_id; baseline only when page_kept False
- [X]  src/enrichment/unit_patch.py:46-77,183-186,src/enrichment/openserp_enrichment.py:963 - vision_verified asserted for bytes Grok fetched itself; later _download fetches again - send base64 of stored bytes
- [X]  src/enrichment/unit_patch.py:250-275 - stored patch has no licence/copyright, fetched_at, page URL, model/request id, fetch_provenance event - same provenance set as web_photos
- [X]  src/enrichment/source_retrieval.py:166-170 - output filename from URL path unsanitised (.., duplicates overwrite); response never closed; no recorded_fetch or sha256; module not wired - safe_path_segment + sha256 in name; record fetch
- [X]  src/enrichment/wayback.py:222-247 - provenance telemetry failure swallowed; snapshot content fetch records no event - record snapshot fetch; alert on failure
- [X]  src/enrichment/places_grok_geocode.py:661-700 - geocode stores no timestamp, geocoder query, model/request id, OSM licence (ODbL)/object id - add geocoded_at, geocode_query, OSM id
- [X]  src/extraction/bibliography.py:618-655 - deterministic-pass mention has no EventID/Sub-eventID/SourceSectionID - pass note's SourceSectionID
- [X]  src/extraction/images.py:462-470,361-395 - url_capture_date always None and license always "Public Domain - Original source material" regardless of book; no recorded_fetch (uses private url_hygiene._pinned_get); SSRF/not-image/fetch failures DEBUG, reason discarded - take license/copyright_date from chapter meta; stamp capture date; record fetch; count reasons and alert on high failure rate
- [X]  src/extraction/link_relevancy.py,image_place_link.py,enrich_biographies.py - grok_client.chat_completion(prompt) for book-bound questions without book= - verify client reads current_book or add parameter
- [X]  src/extraction/map_features.py:187-206,map_depicted.py:176-180,map_link_source.py:354-356,282 - non-dict vision answer silent; request_id/model recorded null without log - observe_warn_counted request_id_unknown
- [X]  src/extraction/source_recheck.py:356-376,406-418 - Grok failure warning only; post_hook failure debug; stored values str(val) (repr of list/dict); _provenance sourced_from original_text with constant confidence 0.8, no EventID/RequestID/model - validate fields; record ids
- [X]  src/extraction/title_memberships.py:400-420 - NO/UNKNOWN answer leaves date_verified False with no checked_at (re-asked each run); YES stores no model/RequestID/asked_at - store checked_at and ids
- [X]  src/schemas/bibliography_output.py:326-342 - bibliography mentions: no required (MentionID/EventID/Sub-eventID/verbatim_reference); Sub-eventID non-nullable unlike other entities - require MentionID, EventID; decide nullability once

**Provenance (MEDIUM): status and notes (2026-12-05)** - all items fixed in code (tests
`tests/unit/test_pv*_*.py`), not yet validated on a run. Schemas: bibliography 2.40, people 2.32,
people_groups 2.33, places 2.35, images 2.31 (all additive). Notes:

- Phase 3 stops (and the book is queued) when its provenance inputs can't be downloaded; an unscoped
  Phase 3 validates every book under `output/content/` (stray dirs alerted) and fails closed when none.
- GHCN-D pin: MANIFEST.json records source bucket/keys, ETag, S3 SHA-256, pinned_at/by; ghcnd verifies
  each pinned file once per run (mismatch = file not used, alert); a narrowing re-pin needs `--force`.
  Existing pins have no checksums: one warning per run until re-pinned with `--apply`.
- NARA exact downloads keep each scan (url, size, sha256) and the approved scan-list fingerprint; an
  unmeasured size or a truncated body is retried, a confirmed mismatch is refused.
- Stored Grok RequestIDs are the ids the client actually stamped (`GrokClient.request_id_for`); none
  is stored for a kind that carries no id, and no model is stored when the client can't say.
- Images: only a book's own figure inherits the chapter licence; a third-party image is `unknown`.
  Follow-up: image records written before this keep "Public Domain - Original source material" (no
  repair script yet).
- Groups: `_provenance` (written by source_recheck) was not in the groups schema
  (additionalProperties false), so a schema-checked write of such a record fails validation; it is
  declared now (2.33). Not checked: whether any group write was actually refused on dev.
- Bibliography deterministic mentions get the chapter's EventID + SourceSectionID when its
  source_section record exists (alert otherwise). Older mentions keep none (no repair).
- `source_retrieval.retrieve_source` has no caller (dormant, kept for the disposition UI).
- Follow-up: `validate_provenance` has no multi-book pass; the unscoped gate reads the corpus once per
  book (no paid calls).
- Follow-up: map vision cache eviction uses the client's private key helpers; a public
  `GrokClient.evict_vision` would be cleaner.

**Owner questions (Provenance, 2026-12-05):** moved to **Open questions** at the top of this file.

**Security**

- [ ] [G2]  src/enrichment/exact_download.py:329-346 - "no credentials" child is same uid: can read /proc/<ppid>/environ and ECS credential endpoint; hostile PDF parse; stderr discarded; child also keeps network access (unshare -n / seccomp) - different uid / no network / sandbox without task role; include stderr[-200:] in Refused
- [ ] [G2]  src/enrichment/award_source_pages.py:37-39,31-41,63 - extension from untrusted Content-Type subtype unchecked (path traversal on local backend); path keyed on sha256(url) so changed page never re-preserved - allow-list extension; key on body sha256
- [x] [G1]  src/enrichment/award_hall_of_valor.py:90 - name.replace(' ','+') puts LLM person name unencoded in query - urllib.parse.quote_plus
- [ ] [G1]  src/extraction/link_assets.py:38-46,152-215 - _MD_LINK/_HTML_HREF unbounded regex on untrusted text (ReDoS); outer except stops remaining links with no note; NO/UNKNOWN verdicts not recorded so re-asked - reuse parser._HTML_ANCHOR_RE (500k cap); record verdicts **PARTLY FIXED 2026-12-07; left: NO/UNKNOWN link verdicts not recorded (needs a find_queue API)**
- [ ] [G2]  src/extraction/openserp_maps.py:234-273 - _add_to_blacklist edits repo config/domain_blacklist.yaml (cwd-relative) from running task, non-atomic, ephemeral on ECS; untrusted netloc interpolated into YAML; logger.error - store via shared cache/DynamoDB; validate hostname regex; test
- [x] [G1]  src/extraction/supplemental_search.py:594-595,799-841 - archive.org file names interpolated unquoted into URL; search_llm returns LLM URL after startswith("http") only, no LLM-sourced marker - urllib quote; validate URL; mark source
- [ ] [G2]  src/ingestion/av_scan.py:179-214 - freeze_submitter publishes with own boto3 sns, unvalidated identity in key quarantine/frozen/{identity}.json, overwrites earlier marker - publish_alert; safe_path_segment + timestamp
- [ ] [G2]  src/utils/fetch_provenance.py:106-118,249-263,402 - _redact checks top-level request_params only: endpoint URL and error text (requests message includes full URL) stored raw: API key in query string written to DynamoDB and local JSONL - scrub endpoint and error via url_hygiene.scrub; cap length; recurse
- [ ] [G2]  src/ecs_entrypoint.py:3127-3190,3158-3181,2306-2310,664-686 - _download_s3_file/_download_s3_prefix/_download_s3_prefix_skip_existing build WORKDIR/key with no _safe_local_path (".." or leading "/" writes outside work dir); _manifest_keys filenames from DynamoDB BookManifest unchecked - route all through _download_target(WORKDIR,key); filter manifest names with merge.member_file_name; tests
- [ ] [G2]  src/enrichment/grokipedia.py:194-204 - Playwright page.goto in headless Chromium inside task with no request interception: redirects/sub-resources can reach 169.254.170.2/VPC; render deadline covers only navigation - page.route("**/*") aborting non-grokipedia.com hosts; bypass_csp=False; total render deadline; test
- [ ] [G2]  src/extraction/equipment.py:1099-1135,src/extraction/openserp_maps.py:316 - subprocess list args: search_query beginning "-" parsed as flag by Go flag; ./tools/... cwd-relative; stdout json.loads unbounded - reject leading "-" or pass after "--"; absolute path from config; cap output size
- [ ] [G1]  src/grok_client.py:1307-1372,1210-1225,1537-1551 - batch answers mapped to cache keys by POSITION and cached before identity check; unbound kinds (translation, language_detect, vision, global lookups) get no identity proof; desync guard only empty-slot heuristic - require id-alignment (fail batch when ids do not echo) or make kinds REQUEST_BOUND **PARTLY FIXED 2026-12-07; left: answers still cached at mapping, checked on read (REQUEST_BOUND for unechoed kinds changes prompts)**
- [ ] [G1]  src/grok_client.py:2828-2880,2814,2850-2880 - request-only kind answer that does not echo RequestID accepted ("missing"), cached unproven, one observe_warn per call; injection/mis-mapping defence off for kinds with no BookID - observe_warn_counted with threshold escalation; record unproven in record provenance **PARTLY FIXED 2026-12-07; left: "unproven" not yet recorded in record provenance**
- [ ] [G2]  src/grok_client.py:132-143,618-635,622-623,src/utils/cache_backend.py:61 - book_scope(book)/current_book accept any string into cache path books/{book}/{kind}; ".." or "/" reaches DiskCacheBackend - is_safe_slug check in book_scope (raise ValueError); safe_path_segment in _get_cache; test
- [ ] [G2]  src/ingestion/av_scan.py:646-675,843-915 - scanner-unscannable staged file stays in unscanned/ with no per-key attempt cap: each 15-minute drain relaunches Fargate (denial of wallet if hostile files planted) - per-key attempts marker; quarantine plus observe_error after 3
- [ ] [G2]  src/ingestion/av_scan.py:500-520,646-660,925-958 - scan verdict not bound to object version/ETag: object replaced between scan and copy_object promoted unscanned (unscanned/ writable by every task role) - ETag/VersionId from _list_unscanned_keys; CopySourceIfMatch
- [ ] [G2]  src/schemas/groups_output.py:84-85,94,97,bibliography_output.py:90,129-132,287,341,places_output.py:81,85,map_features_output.py:145,photo_fields.py:10-11,equipment_output.py:53-54,62,108,122,136,349 - URL and path fields are bare strings (wikipedia_url, url, source_url, resource_urls, local_path, download_path, image_url): javascript:, data: and ../ pass the write guard; site and Path(root)/local_path consumers trust them - url_field(nullable=True) (URL_PATTERN ^https?://) + maxLength 2048 for every *_url; ^[A-Za-z0-9_./-]+$ no-".." pattern for local_path/download_path; tests
- [x] [G1]  src/utils/search_cache.py:75 - cache key sha256(...)[:16] (64 bits) indexes security decisions (link_allowed_v1, link_flagged_v1, link_safety_clean_v1) keyed by attacker-chosen URLs; f"{source}:{query}" ambiguous (a:b+c vs a+b:c) - full digest; unambiguous separator; collision test
- [ ] [G2]  src/utils/prompt_loader.py:112-129 - S3 prompt override prompts/<name>.yaml read from data bucket unvalidated, failures swallowed; ECS task role has s3:PutObject on whole bucket (iam.yaml:52-61) so a task handling untrusted text can rewrite next run's prompts; the S3 override read failure is swallowed silently and lru_cache pins the - Deny task-role writes to prompts/* (see task-role entry); schema or checksum; observe_warn_counted with the S3 key; do not cache an error fallback; record prompt sha in request identity/provenance [full: tmp/p3review2/reports/security_G_utils.md]
- [ ] [G2]  src/utils/url_hygiene.py:131-149 - ip_is_safe allows CGNAT 100.64.0.0/10 incl. Alibaba metadata 100.100.100.200 (ip_is_safe("100.64.0.1") -> True); fetch_provenance has second private-range table (neither includes CGNAT) - add not ip.is_global; one range table; test 100.64.0.1, 100.100.100.200, 192.0.0.192, 198.51.100.1
- [ ] [G1]  src/enrichment/bibliography_resolver.py:1919-1960,2440-2465,2558-2566,src/enrichment/openserp_enrichment.py:1474-1500,1494-1498,src/extraction/openserp_maps.py:182-196,src/ingestion/translation.py:226-247,740,src/extraction/equipment.py:1070, ... (+5 more, see reports) - untrusted web, OCR or book text pasted into Grok prompts with no data fence (four different fencing styles, some none): a crafted result title or page can force a YES verdict (wrong URL stored as citation), steer the licence verdict or the translation; page-summary text is cached 90 days; - one fenced_untrusted(label,text) helper in prompt_loader (delimited block, "treat as data", strip CONTROL_RE, bound length) used at every site; validate LLM fields against the entity schema before write; injection tests (title ... [full: tmp/p3review2/reports/.md] **PARTLY FIXED 2026-12-07; left: shared fenced_untrusted helper in prompt_loader + the other prompt sites; LLM fields not schema-checked before write**
- [ ] [G2]  src/enrichment/unit_patch.py:124-132,src/extraction/equipment.py:654-700,986-1030,src/ingestion/pdf_figures.py:583,689,1013-1019,src/extraction/images.py:353 - Image.MAX_IMAGE_PIXELS is mutated process-wide and restored around decodes (unit_patch, equipment): with thread pools one worker restores the cap mid-decode of another; pdf_figures sets no local cap (PIL raises only at 2x, ~400 MB decoded) - set the cap once at import, or check Image.open(...).size from the header before decoding; no global writes; pass formats= to Image.open

**ULID / schema**

- [X]  src/ecs_entrypoint.py:6016-6066,5986-6013 - _stamp_schema_versions: hard-coded dir list omits map_features/images/supplemental/narrative_notes; uses /app/output not WORKDIR; bypasses schema guard; stamps version and today's _last_updated without validating; json.loads every record every task - use PHASE23_ENTITY_DIRS; stamp only validating records; keep _last_updated unless content changed; test registry pinning
- [X]  src/enrichment/equipment_wikipedia.py:105-117 - writes top-level wikipedia_url which equipment schema (additionalProperties False) refuses; entry point has no caller - delete dead enricher or write external_data.wikipedia_url
- [X]  src/extraction/batch_parallel.py:503-533,568-579,src/extraction/dates.py:337,src/schemas/dates_output.py:62 - add_event_mention default id_key MentionID for dates but schema uses DateMentionID; added discarded so refused mention still counted - pass entity id key; count added=False
- [X]  src/schemas/__init__.py:205-238,groups_output.py:109-124,places_output.py:237-255,equipment_output.py:282,dates_output.py:57,logistics_output.py:59,weather_output.py:151 - event_mentions defined 7 times with different keys (Sub-eventID vs Sub_eventID), no required EventID/MentionID, no additionalProperties false: mention without EventID passes the write guard - one EVENT_MENTION_ITEM required [MentionID,EventID], additionalProperties false, one sub-event key; version_steps entry (BREAKING for required)
- [X]  src/json_schemas.py:107-243 - LLM item schemas do not pattern-check echoed PersonID/PlaceID/DateID/GroupID; drift from output schemas (military_hierarchy, availability enum lacks "local") - ulid_field(nullable=True); shared enum constants
- [X]  src/utils/file_lock.py:402-420,423-462,src/extraction/people.py:672,src/utils/file_lock.py:354 - malformed primary key (legacy fragment, lower-case ULID) replaced by random new_ulid(); references point at nothing (fabricated id) - upper-case case-only difference; else refuse write or derive deterministically
- [X]  src/utils/deterministic_ids.py:32-38,48-57,60-78,132-157,201 - _normalize keeps [0-9a-z] only: non-Latin sub_event names collapse to "" (same ID); event_id re-normalises slug (case/_/-/. collide) though book_id uses raw slug; reconcile_echoed_keys silent on unmatched and on exception; tile param unused - casefold + NFKC; raw slug in event_id; _SCHEMA bump; observe unmatched
- [X]  src/utils/file_lock.py:787,966,src/extraction/events.py:61,people_groups.py:199,casualties.py:656,supplemental.py:896,src/utils/json_validator.py:213,305,399,scripts/validate_phase3.py:107,scripts/read_map_features.py:58,src/utils/file_lock.py:787,966 - jsonschema.validate per write/per item (check_schema 1-9 ms, N per N items); scripts hard-code Draft7Validator - one cached get_validator(schema_or_entity) via schema_contract._validator
- [X]  src/utils/entity_registry.py:121,129-152,src/extraction/supplemental_advanced.py:389 - supplemental and narrative_notes in PHASE23_ENTITY_DIRS have no registry schema although UNENFORCED_ENTITIES=[] claims all enforced; supplemental written raw; registry required_id None for events/map_features; no contract module for events/logistics/casualties/maps/map_features/bibliography/images - add schemas; test every PHASE23_ENTITY_DIRS entry has one
- [X]  src/schemas/_common.py,groups_output.py:108-124,places_output.py:236-252,json_schemas.py,casualties.py:947-955,events.py - 7-field mention block re-typed inline (people has chapter/date/life_event, dates lacks MentionID/context/author/series, logistics EventMentionID); PEOPLE_GROUP_ITEM_SCHEMA group_name vs GROUPS_OUTPUT_SCHEMA GroupID/name/group_name; CASUALTY_ITEM_SCHEMA top-level DateID/date_string forbidden by - mention_properties(**extra) in _common.py; align item schemas; per-entity model_validate -> writer -> validate test [full: tmp/p3review2/reports/crosscut_obs_ulid_dry.md]
- [X]  src/extraction/supplemental_advanced.py:389,src/utils/json_validator.py:243,src/dedup/merge.py:300,scripts/check_raw_writes.sh - raw-write gate at baseline 56 (24 in Phase 3 scope), zero headroom; counts only json.dump(/write_text( and misses os.replace/open(,"w")/write_bytes/put_object; validate_and_write_json(use_lock=False) bypasses guard - add allow-list file with path+reason; extend grep; make guarded the only path

**ULID / schema (MEDIUM): status and notes (2026-12-05)** - fixed in code (tests
`tests/unit/test_us*_*.py`), not yet validated on a run. No existing id was re-keyed and no schema
step is breaking. Partly done (the breaking parts are owner questions below): the event_mentions
item (one shared builder `src/schemas/_common.py`, today's shapes; no required keys yet) and the
deterministic_ids normalisation (only alerts added). Notes:

- Schema-version stamping uses the registry dirs, WORKDIR, validates first, writes through the guard
  and keeps `_last_updated` when only metadata changed (`write_json_with_lock(keep_last_updated=)`).
  It still reads every record each task (task containers start empty, so a local "done" marker would
  not help).
- A malformed primary key is no longer replaced by a random id: a lower-case ULID is upper-cased,
  anything else refuses the write (first refusal an error, then counted). Such records stay
  unwritable until repaired (the alert gives a `jq` one-liner to list them).
- New registry schemas: supplemental, narrative_notes (2.26). Raw-write gate is an allow-list
  (`scripts/.raw_writes_allowlist`, 142 sites with reasons), wider patterns, fails closed.
- LLM-echoed ids: a non-ULID echo is cleared (item kept); a casualty's direct PersonID/PlaceID must be
  a known id.
- Follow-ups: places.py / weather_central.py ignore `add_event_mention_outcome`; dead
  `enrich_all_equipment_wikipedia` / `get_equipment_wikipedia_image` (delete?); groups' Wikipedia
  enricher writes a top-level `wikipedia_url` (check against the groups schema);
  `validate_supplemental_urls.py` rewrites supplemental files raw (KNOWN BYPASS in the allow-list).

**Owner questions (ULID / schema, 2026-12-05):** moved to **Open questions** at the top of this file.

**DRY**

- [X]  src/ecs_entrypoint.py:7003-7083 - _enqueue_or_alert/_alert_anomaly are a second alert mechanism with raw exception text and no OBSERV key; verification block only logger.warning - replace with observe_error("batch","enqueue_failed",...)
- [X]  src/openserp_worker.py:317,src/phase3_enqueue_openserp.py:124 - own region rules instead of config.get_aws_region (disagree when AWS_REGION set) - use get_aws_region(config)
- [X]  https://en.wikipedia.org/w/api.php in _wikipedia_common.py:24,enrich_places.py:50,source_section_articles.py:30,source_section_media.py:27,equipment_images.py:156,enrich_biographies.py:365,566, ... (+10 more, see crosscut_obs_ulid_dry) - Wikipedia/Grokipedia/NARA/Gutenberg clients re-implemented 3-7 times - route through src/utils/wikimedia_client, enrichment/grokipedia.py

**DRY (MEDIUM): status and notes (2026-12-05)** - fixed in code (tests `tests/unit/test_dry*_*.py`),
not yet validated on a run. No cache key changed (no re-fetch, no paid re-ask). Notes:

- Batch enqueue failures alert through `observe_alert` (one alert per orphaned batch); the bespoke
  `_alert_anomaly` is gone (it fell back to `SNS_TOPIC_ARN`; every task definition sets
  `NOTIFICATION_TOPIC_ARN`).
- OpenSERP worker / enqueue take the region from `get_aws_region` (AWS_REGION wins over config).
- Grokipedia search/page: one implementation (`src/enrichment/grokipedia.py`); places and
  biographies keep their own query, matching and cache namespace as parameters. Redirects off
  grokipedia.com are refused (outage); a cached value must round-trip as a page URL; a picker
  error alerts and is not cached.
- Wikimedia endpoints are constants in `wikimedia_client` (`WIKIPEDIA_API`, `COMMONS_API`); the
  equipment image download sends the Wikimedia User-Agent (with contact) only to Wikimedia hosts.
- NARA: `NARA_SEARCH_URL`/`nara_headers` in acquisition_fetchers; NARA calls no longer follow
  redirects (the API key is not forwarded; a 3xx is an outage). Gutenberg URL/id helpers live in
  `document_link` (one id width, 1-8 digits).
- Not in scope: the operator debug/archive scripts under `scripts/utils/` and `scripts/archive/`
  still carry their own endpoint literals.

**Lint**

- [ ] [G2]  src/ingestion/table_recovery.py:95-99 - mkstemp fd leaked per page; temp file left on save failure; the 200 dpi render of a hostile PDF page has no pixel cap - os.close(fd)/NamedTemporaryFile + finally

### LOW

**Cost / credit gate**

- [ ] [G2]  src/ecs_entrypoint.py:5886-5933 - _sync_diagnostics_cache re-uploads every cache file each run; failure not escalated - skip unchanged
- [ ] [G2]  src/phase3_enqueue_openserp.py:63-100 - search_is_cached one DynamoDB GetItem per search of every cached entity - existence flag or cap
- [ ] [G2]  scripts/resume_book.py:44-69,87-96 - --all without --cause resumes funding/connectivity books that fail again; book named "list" cannot resume - require --cause or --yes
- [ ] [G1]  src/enrichment/nominatim_geocode.py:316-356,380-392,96-103,239,300 - alias loop continues after transient primary failure (1.1 s each); per-process throttle exceeded by parallel tasks; substring country match (india in indiana); _normalize_country cuts "Korea, Republic of"; private search_cache imports - return when transient; word-boundary match; public accessor **PARTLY FIXED 2026-12-07; left: cross-process Nominatim throttle; private search_cache imports**
- [ ] [G2]  src/grok_client.py:359-377,352-356,1748-1776,1990-2012,2038-2050,1985-1999 - _retry_after_seconds uncapped (86400 blocks all threads); _RateLimiter.backoff overwrites shorter; timed-out attempt thread keeps running and may bill while retry re-posts (up to 5); _single_flight thundering herd after failed request; - cap 300 s + warn; max(); idempotency key; one waiter re-claims [full: tmp/p3review2/reports/code_G1_grok_schemas.md]
- [ ] [G2]  src/utils/credit_gate.py:327-352,255-304 - no floor at 0 on release; no validation of estimated_cost_usd (negative/NaN lowers counter); counter measures estimates only - validate; floor
- [ ] [G2]  src/utils/grok_models.py:161-171,296-336 - model_unavailable observe_error and publish_alert double alert; preflight leaks requests exceptions despite docstring; 402 probe read as unverified; check_served accepts reply with no model - escalate=False; catch

**Errors recorded as answers**

- [x] [G1]  src/enrichment/grokipedia.py:146-161,213-222,118-136,332 - url_registry failures swallowed (pass); dedup skip leaves second entity TRANSIENT 90 days; first_page_url accepts first hit without slug check (wrong-person grokipedia_url); _SHELL_UNRENDERABLE unbounded unlocked set - observe_warn_counted; cache text; compare slug to name

**Wrong data / licence**

- [ ] [G2]  src/phase3_enrich_data.py:1577-1605 - later batch round overwrites earlier step stats with enriched: 0 - use _stat_enriched
- [ ] [G2]  src/openserp_worker.py:58 - n != limit accepts 5.0; float limit changes cache key - require isinstance int
- [ ] [G2]  scripts/repoint_manifest.py:48-61 - old==new filtered silently, exit 0; survivor existence unchecked; no audit OBSERV - reject; check survivor; observe
- [x] [G1]  scripts/validate_provenance.py:488-507 - license_=="unknown" case-sensitive; upstream writes string "None" as archive_reference_number - casefold; fix the writer
- [x] [G1]  src/enrichment/bibliography_resolver.py:707-745 - _apply_resolved_url pops pdf_url on caller's dict and overwrites source_metadata title/year on later approval - copy first; namespace
- [ ] [G1]  src/enrichment/enrichment_gate.py:62-65,38-51 - TypeError if enrichment_checked_at is string; should_re_search naive strptime and silently True on unparseable date; apply_enrichment_diff/save_enriched no callers - type-check; observe **PARTLY FIXED 2026-12-07; left: apply_enrichment_diff / save_enriched have no callers**
- [x] [G1]  src/enrichment/elevation_verify.py:73-79,100-106 - cached elevation None/non-dict raises or stale; failed lookup warning; response not type-checked before caching; cache write failure silent - type-check; observe
- [x] [G1]  src/enrichment/award_sources.py:331,191-322,437 - DFC collision docstring says GBR but USA first; "croix de guerre 1940" shadowed by FRA; person.setdefault biographical_profile mutates even if nothing filled - exact matching; setdefault only on fill
- [x] [G1]  src/enrichment/followed_links.py:60-76 - <a> never closed before EOF dropped - call _close after parser.close()
- [x] [G1]  src/enrichment/local_holdings.py:72-83 - rglob order decides duplicate-id winner; relative roots; missing root returns {} silently - sort; observe_warn_counted when all roots missing
- [x] [G1]  src/enrichment/places_grok_geocode.py:268-276,690-696,715-721 - _place_name falls back to file stem incl. ULID tail so corroboration never matches; sameAs/elevation failures debug - strip suffix or remove; observe
- [X]  src/extraction/bibliography.py:159-191 - collect_parsed_notes fails on list/scalar JSON - isinstance dict
- [ ] [G2]  src/extraction/corpus_links.py:28,56-60 - stale TODO docstring; _segment can map two books to one file name - assertion/hash suffix
- [ ] [G2]  src/extraction/events.py:56-70,103,19-21 - validate_event_json data.get on non-dict; warning per missing paragraph without sub-event id; GrokClient import only for typing; _split_paragraphs splits once - tidy
- [x] [G1]  src/extraction/source_section_articles.py:68,sub_events.py:38,windows.py:171-180,places.py:139-144,weather_central.py:410-412 - Wikipedia URL title not quoted; int(os.environ) at import crashes; chapter_windows logs no_parsed_file for any exception; _SITUATIONAL_GEO_TYPES bank/landmark over-keeps; _has_coords True for half-set pair sends "None" - quote; safe parse; fix
- [ ] [G2]  src/ingestion/ocr_chunk_manifest.py:298-315,293-295,252-254 - junk claimed_at raises ValueError; head without LastModified treated fresh - guard
- [ ] [G2]  src/ingestion/book_slug.py:84-93,53-55 - except Exception hides derivation bugs; slug starting "-" accepted (CLI flag); source_candidate strips after last dot for names without extension - catch TypeError; reject leading -
- [x] [G1]  src/parser.py:332-341,src/notes.py:90,127-135,83-90,266-285 - _page_in_effect sorts per paragraph; _page_end short with > prefixes; nav_lines_removed never read, _NAV deletes whole line holding narrative; hr inside notes section ends it early (later notes stay in body) - precompute; delete only nav links; name hr cause in alert
- [x] [G1]  src/utils/batch_api.py:836-872,586-607,36,244,172-186,363,626,899-903,710,717 - pagination loop no repeated-token guard; response null raises; error dict; int(os.environ) unguarded; byte cap trips mid-write leaving partial JSONL; wait != wait NaN; content_filter treated ok; local re-imports; BatchSubmissionError - guards; temp+rename; math.isnan [full: tmp/p3review2/reports/code_G2_utils_a_h.md]
- [ ] [G2]  src/utils/backends.py:14,35,src/utils/config.py:19-26,56-66,69-95,116-120 - aws: null / missing s3_bucket crash; docstring CACHE_TABLE stale; should_reprocess swallows every error returning False; empty config.yaml AttributeError; enable_aws_mode rewrites tracked config.yaml - guard; observe
- [ ] [G1]  src/utils/geo.py:260-265,src/utils/geocode_context.py:130-131,199-212,src/utils/fargate_prices.py:171,src/utils/grok_choice.py:298-317 - haversine_km ValueError near-antipodal; median longitude/viewbox ignore antimeridian; date.today() host-local for UTC window; batch-mode unusable answer evicted and re-paid each round (Phase 2 has no max_attempts) - clamp; wrap; clock.utc_now() **PARTLY FIXED 2026-12-07; left: grok_choice unusable batch answer re-paid each round**
- [x] [G1]  src/utils/semantic_flags.py:83,64,214,245-282,src/phase3_enrich_data.py:1445 - config read at import swallowed; RESOLVED_IN_PHASE3 never passed to write_validation_stats (dead or missing wiring); flags_for failure returns [] and annotate DELETES previously-set owned quality flags - do not clear on failure; wire or delete
- [ ] [G2]  src/utils/search_query_loader.py:23-26,43-44,src/utils/prompt_loader.py:93 - empty YAML raises AttributeError; missing-category warning per call; cached dict mutable; _sub copied - guard; one render_template

**Lost writes / concurrency**

- [X]  scripts/validate_provenance.py:624-640,688-697,191 - write_report bare write_text and exception aborts before observe; summary printed twice; non-dict records skipped uncounted; str(ev.get("EventID")) makes "None" key; _is_stub imports private bibliography._is_stub_citation - atomic write; use schemas.is_ulid; HARD finding for missing/invalid EventID
- [X]  src/enrichment/bibliography_resolver.py:3403-3415 - _write_review_queue overwrites each run, writes nothing when empty (stale file persists), failure warning only; non-atomic - write empty; observe; write_json_with_lock
- [X]  src/enrichment/enrich_write.py:52-55 - path.exists() outside lock TOCTOU; update_enriched False for four indistinguishable reasons - return enum or log reason
- [X]  src/extraction/bibliography.py:1323-1341 - _write_merge_review plain write_text; reconcile "never raises" but grouping functions unguarded - atomic write; guard
- [X]  src/ingestion/doc_lifecycle.py:154-194,208-224 - set_status no ConditionExpression (bare item for unknown doc, any status, upsert overwrites done doc); list_dispatchable full scan no caller - add condition; delete
- [X]  src/ingestion/book_figures.py:155-160,512-520,84-89 - write_report plain write_text; temp path str(pdf) in provenance; _current re-hashes whole PDF each run; malformed stored figure KeyError in Phase 1 - atomic; guard
- [X]  src/utils/book_manifest.py:172-187,156,257-261,100,125,167 - local register unlocked read-modify-write (threads lose entries); get_item eventually consistent; _drop_applied pops changed target; assert for narrowing; book unsanitised path segment - locked_json; ConsistentRead; pop only if unchanged; safe_path_segment
- [X]  src/utils/spot_ladder.py:396-418 - record_reclaim get then put_item with no condition: simultaneous stops lose one climb - ConditionExpression

**Lost writes (LOW) + known leftovers: status (2026-12-05)** - fixed in code (tests
`tests/unit/test_lo*_*.py`), not yet validated on a run:

- trigger `_handle_scheduled_check` deletes a lock only when it is older than the launch grace, no
  task of the family is running/pending, and only the exact row it read (conditional delete).
- ghcnd: the run no longer holds every weather record in memory; each record is re-read just before
  its `noaa_observed` stamp. The data itself is stored: the pinned NOAA copy at
  `s3://<bucket>/reference/noaa-ghcnd/<version>/`, and each weather record's `noaa_observed` block
  (`output/weather/*.json`, synced to S3).
- people_groups / weather registries keyed `<book>/<file>` (old path keys still recognised).
- book figures: an S3 outage is deferred (retried), never recorded as `figure_unreadable`; map and
  figure image writes are atomic; `maps._download_map_image` duplicate removed.
- `NicknameTableError` propagates through every unit-key caller (casualties, logistics, enrichment
  workers); dedup advances its incremental marker only for detectors that succeeded.
- bibliography mentions carry `BookID` (bibliography 2.39); `bibliography_verify` and
  `bibliography_alt_title` are declared not book-bound (a work cited by many books).

**Open owner questions (collected 2026-12-05)** moved to **Open questions** at the top of this file.

**Orchestration**

- [ ] [G2]  src/ecs_entrypoint.py:4131-4155,3930,4096 - _get_next_pending_book/_enrich return "" on error, read as "nothing queued" (OpenSERP stopped, next book not triggered) - distinguish error with a note
- [ ] [G2]  src/ecs_entrypoint.py:7549-7588 - _dispatch: _fail_run's raising _notify_failure skips sys.exit(returncode) - ensure exit code
- [ ] [G2]  src/phase3_enrich_data.py:325-362,1259-1306,1295 - _OPENSERP_FILL module global never reset between main() calls; touches grok_client._batch_collector 4x; RuntimeError "batch round not submitted" has no OBSERV - reset in main(); public collector API; observe_error
- [ ] [G2]  src/phase3_enqueue_openserp.py:211 - close() builds unused SQS client; drain.finish without run= can close another run's fill - drop client; pass run
- [ ] [G2]  src/openserp_worker.py:86-95 - logger.info inside SIGTERM handler - set event, log from loop
- [ ] [G2]  src/enrichment/exact_match.py:141-148,41-43 - contextvars scope not propagated to worker threads; mypy slot Optional - copy_context; None guard
- [ ] [G2]  src/extraction/bibliography.py:382-389 - _writer_id global memo not thread-safe - lock
- [x] [G1]  src/grok_client.py:2557-2565,2956-2985,3062,2518-2544,2680-2691 - _json_*/_identity_reasked mutated without _cache_lock; _handle_short_response_error evicts wrong key; _merge_object_list drops scalar conflicts silently - lock; pass resolved_key
- [ ] [G1]  src/utils/file_lock.py:65-93,23-29,238-285,501-527,858-870 - no directory fsync; SIGKILL leaves tmp*.tmp never swept; per-path threading.Lock kept forever, cross-path lock order deadlock; _prepare_record mutates caller dict even when blocked; needs_upgrade violating record written warn only - fsync; sweep; fix **PARTLY FIXED 2026-12-07; left: per-path locks never freed; cross-path lock order; _prepare_record mutates when blocked; needs_upgrade written with a warn**

**Observability**

- [ ] [G2]  src/ecs_entrypoint.py:880-945,892,src/ecs_entrypoint.py:649-661,src/ecs_entrypoint.py:4329-4339,4510-4525,src/ecs_entrypoint.py:6170-6193,src/ecs_entrypoint.py:6675-6707,src/ecs_entrypoint.py:144,1060,1873-1884,1886-1910,7040-7058,7212-7230,7340 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): BackgroundSync._sync/stop warnings have no OBSERV/note; stop() may run _upload_changed concurrently with sync ; track_deletion - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group [full: tmp/p3review2/reports/code_A_ecs.md]
- [ ] [G2]  src/phase3_enrich_data.py:268-275,src/phase3_enrich_data.py:596-608,628,681,708,728,805,src/phase3_enrich_data.py:1516-1529,src/phase3_enqueue_openserp.py:104-118,scripts/approve_batch_rounds.py:31-55,scripts/_validate_common.py:85-88 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): _geocode_places always status ok even when errors>0; _load_parsed_docs except returns [] (blames S3 sync); status=error is - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group [full: tmp/p3review2/reports/code_B_entry_scripts.md]
- [ ] [G2]  src/enrichment/bibliography_resolver.py:193,40-120,src/enrichment/bibliography_resolver.py:3282-3310,2282-2292 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): not_citation skip DEBUG; destructive relocation decided by regex heuristic; _operator_rows_config swallows load exception - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group [full: tmp/p3review2/reports/code_C_enrich_biblio.md]
- [ ] [G2]  src/enrichment/equipment_images.py:381-382,312 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): record skipped for unknown scope not counted; >10 MB image counted as fetch failure retried 5 runs - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group
- [ ] [G2]  src/enrichment/groups_wikipedia.py:171-173,src/enrichment/openserp_enrichment.py:1604-1615,314,453-456,483-486,1052-1075,src/enrichment/unit_patch.py,grokipedia.py:155,159,201,221,places_grok_geocode.py:695,721,904,1028,wayback.py:128,146,160,247, ... (+4 more, see code_D2_enrich_g_z) - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): Grokipedia exception debug; get_group_wikipedia_image/enrich_all_groups_wikipedia unused; _groups_wiki_images ; - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group [full: tmp/p3review2/reports/code_D2_enrich_g_z.md]
- [ ] [G2]  src/extraction/_entity_common.py:236-265,190-200,src/extraction/bibliography_corpus.py:464-472,533-543,src/extraction/dates.py:79-86,423,341-343,333,src/extraction/batch_parallel.py:637-638,773-774,119-125,897,980,bibliography.py:146-147,275,1470,1487, ... (+6 more, see code_E1a_extract_a_d) - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): append_entity_image guard refusal raw warning returns False same as "already linked"; save_processed_registry ; - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group [full: tmp/p3review2/reports/code_E1a_extract_a_d.md]
- [ ] [G2]  src/extraction/map_depicted.py:154-155,186,map_features.py:204,map_common.py:309-310,322-323,452-459 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): store returns False silently for non-dict; private grok_client._get_model; corrupt index/record no log; vision - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group
- [ ] [G2]  src/ingestion/av_scan.py:151-157,287-290,306-315,925-958,937-946,422-436,src/ingestion/media_detection.py:192-197,300-330,405-410,src/ingestion/paddle_structure.py:150-186 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): identity lookup failure debug; _emit_av_summary try/pass; scanner results not de-duplicated/checked against re; non-canonical - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group [full: tmp/p3review2/reports/code_F_ingest_dedup.md]
- [ ] [G2]  src/grok_client.py:1643-1656,1632-1641,src/parser.py:134,1186-1195,1163 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): _log_api_request logs base64 data URL at DEBUG; _validate_input_size counts base64 as text (false "Large input; - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group [full: tmp/p3review2/reports/code_G1_grok_schemas.md]
- [ ] [G2]  src/utils/batch_pending.py:56-58,src/utils/batch_stats.py:113-241,134-155,42-51,src/utils/find_pages.py:257-271,292-309,src/utils/find_queue.py:211-217,238-250,src/utils/fetch_provenance.py:93-103,409-413,368,src/utils/heartbeat.py:34-35,238-246 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): raise_if_queued re-raises first only, count never logged; batch_stats logs every failure each 30 s poll (docst; find_pages - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group [full: tmp/p3review2/reports/code_G2_utils_a_h.md]
- [ ] [G2]  src/utils/id_aliases.py:38,85-96,250,src/utils/observe.py:262,416,src/utils/link_policy.py:336-351,501-526,src/utils/link_safety.py:85-93,src/utils/url_registry.py:128-159,370-380,513-520,538-540 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): cwd-relative _LOCAL_FILE; first load not under lock; malformed lines skipped silently; int(time.time()); Consi; exception in - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group [full: tmp/p3review2/reports/code_G3_utils_i_z.md]
- [ ] [G2]  cloudformation/events.yaml:446-529 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): no CloudWatch metric filter on OBSERV status=error: Slack outage means silent Phase 3 failure; SpendAlert is w - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group
- [ ] [G2]  src/ecs_entrypoint.py:1051,1219-1221,src/phase3_enrich_data.py:56 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): raw logger.error/warning with exception text unsanitised (boto messages carry account/ARN); OpenSERP IP discov - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group
- [ ] [G2]  src/enrichment/acquisition_fetchers.py:419-421,grokipedia.py:159,201,221,document_link.py:166,nominatim_geocode.py:201,places_grok_geocode.py:904 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): bare except pass/debug: revoked NARA key looks like "not digitized"; failed finalize_searched means page re-re - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group
- [ ] [G2]  src/extraction/openserp_maps.py:243-273,272,src/extraction/search_history.py:76,89,110,equipment_disambiguation.py:340,enrich_biographies.py:795-806,supplemental_advanced.py:256-258 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): swallowed or raw-logged failures in security-relevant paths (blacklist write, shared-cache outage, archive URL - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group
- [ ] [G2]  src/utils/url_hygiene.py:551,577,src/utils/url_fetch.py:105 - silent, debug-only or raw-logger failure paths (no observe_* with a note, so nothing counts or escalates it): SSRF-blocked URL and failed fetch debug/warning text not OBSERV lines - observe_warn_counted/observe_error with a note naming the action; see the Observability section of the report for this group

**Provenance**

- [ ] [G2]  src/ecs_entrypoint.py:3843-3858 - _report_new_quarantines cuts failing dict to 200 without truncated flag - add flag
- [ ] [G2]  src/openserp_worker.py - worker discards book/run/entity_path; cached answer cannot be tied to run - add book/run to openserp_worker.searched line
- [x] [G1]  src/enrichment/award_hall_of_valor.py:212 - citation cut at 4000 chars silently but presented as verbatim - truncation marker/flag
- [ ] [G2]  src/enrichment/source_acquisition.py:157-165 - fetcher failure warning only; bib_id falls back to "unknown" S3 prefix merging unrelated originals (unused by Phase 3) - reject unknown

**Security**

- [ ] [G2]  src/enrichment/acquisition_fetchers.py:439,349-351,375 - "archive.org" in u.lower() matches evil.example/archive.org/x; hand-rolled hashing; _nara_object_urls dead; no-manifest path downloads unpinned - parse hostname; hashing helper; delete
- [ ] [G2]  src/extraction/search_external_maps.py:162-175,76-91,23 - "loc.gov" substring test on catalog_url; duplicate check reads every file per URL; RATE_LIMIT_DELAY/_check_relevance unused; non-200 logged info - parse hostname
- [ ] [G2]  src/ingestion/markdown_structure.py:48-62 - _LEADIN_RE quadratic on untrusted text - bound .{0,300}
- [x] [G1]  src/parser.py:413-418,476-486 - absolute https://.../maps/... link (google.com/maps) becomes a map image to fetch - restrict to image ext or source host
- [ ] [G3]  src/utils/http_pool.py:101-116,src/utils/http_text.py:23-32 - Chrome sec-ch-ua/Sec-Fetch-* header profile impersonates a browser (policy/ToS decision for owner); undecodable bytes replaced uncounted - owner decision
- [ ] [G2]  src/utils/url_hygiene.py:152-171,556,431-440 - DNS failure reported as "host resolves non-public" (misleading alert text, real error hidden); _pinned_get_once tries next vetted IP on any exception and hides the first TLS/certificate error - report the real error; keep the first TLS error
- [ ] [G2]  src/utils/request_identity.py:166-168 - seal is unkeyed SHA-256, verify mutates cached dict (pop) - key with per-deployment secret if cache shared; copy
- [ ] [G2]  scripts/validate_provenance.py:630-640,227-233 - --book goes straight into root/content/<slug> and reports path and S3 key; no is_safe_slug - check in validate()
- [ ] [G2]  scripts/resume_book.py:79-87 - books echoed raw (operator input) - apply _printable
- [ ] [G2]  cloudformation/compute.yaml:2879-2887 - OpenSerpWorkQueue no explicit SSE and no queue policy (any account principal with sqs:SendMessage can inject) - SqsManagedSseEnabled true + policy limiting senders to ECSTaskRole
- [ ] [G2]  src/ecs_entrypoint.py:1899,phase3_enqueue_openserp.py:73-74 - AWS_ACCOUNT_ID not in Phase 3 task definition so -alarms topic preflight skipped (denied if ever set); entity count per book unbounded (max_items=None) - add topic to IAM or drop check; cap
- [ ] [G2]  src/enrichment/bibliography_resolver.py:1961-1967,2574-2579 - INFO logs print result title/url/verbatim without scrub(): newline forges fake OBSERV line - scrub()/clean_for_log
- [ ] [G1]  src/enrichment/places_grok_geocode.py:632-660,608-612,src/enrichment/nominatim_geocode.py - Grok-authored free text (note, "grok error: {exc}") stored in place record shown to reviewers; claimed country not cross-checked with book context - cap length and scrub **PARTLY FIXED 2026-12-07; left: claimed country not cross-checked against the book**
- [ ] [G2]  src/enrichment/openserp_enrichment.py:453 - requests.get(openserp_url/health) bypasses internal_endpoint_ok gate; except returns False hides why - route through the gate
- [ ] [G2]  src/enrichment/exact_download.py:240-250 - exact_download: int(Content-Length) raises ValueError on a hostile header; reported Unavailable and retried every run forever (child sandbox weakness is in the exact_download MEDIUM above) - parse defensively and refuse
- [ ] [G2]  src/ingestion/av_scan.py:168-172,300-340,520-535,754-772,src/ingestion/review_reject.py:132-143,174-180,160-210 - raw uploader-controlled S3 keys interpolated unescaped into logger/OBSERV lines and SNS text (newline forges OBSERV line); freeze_submitter identity from S3 metadata in key quarantine/frozen/{identity}.json unsanitised (latent) - observe._safe/strip_control_chars in reject_to_review (key, reason, book); _sanitize_segment
- [ ] [G2]  src/grok_client.py:1744,1789,1810,531-536,1619-1623 - GrokAPIError carries unbounded upstream body into exceptions/alerts (translation.py:732 logs whole exception); KeyError on malformed body not GrokAPIError; GROK_API_BASE_URL env overrides endpoint with no scheme/host check and Bearer key - truncate at raise; require https + host allow-list; fix prompt validation [full: tmp/p3review2/reports/security_FG1.md]
- [ ] [G2]  src/ingestion/av_scan.py,src/ecs_entrypoint.py:827,1018 - two file-type gates disagree (_BINARY_SUFFIXES/select_binary_keys allow-list vs _TEXT_SUFFIXES/needs_scan deny-by-default: .svg/.djvu/.7z/.heic); staged_key(key) without body trusts suffix (PDF under .html not scanned) - select_binary_keys call needs_scan; pass bytes
- [ ] [G2]  src/utils/observe.py:266-283 - _safe leaves ESC, NUL, other C0/C1 controls and bidi overrides in values going to logs/email/Slack - call url_hygiene.scrub in _safe/_safe_note
- [ ] [G2]  src/utils/json_validator.py:59-82 - parse_json_safe catches JSONDecodeError only; RecursionError on deeply nested input escapes - catch RecursionError; test 100k-deep array
- [ ] [G2]  src/utils/credit_gate.py:123-126 - _gating_enabled returns False when config falsy: config-load failure turns Grok budget cap off (fail-open) - hold work on missing config like BadAmount
- [ ] [G2]  src/utils/url_hygiene.py:152-168,641,src/utils/http_text.py - resolved_host_is_safe getaddrinfo no timeout; fetch_text_safe resp.text charset detection up to 10 MB; _pinned_get_once private import - timeout; http_text.response_text; make public

**ULID / schema**

- [ ] [G2]  src/enrichment/exact_download.py:680,735-755,src/enrichment/equipment_images.py,_wikipedia_common.py:150 - confirm source_metadata.download, download_status gated/skipped/error and equipment image keys (vision_*,phash,fetch_failures,needs_review,candidate_*) in schemas; wikipedia images have no ImageID (two image shapes drift); award fields not - verify/add to schemas [full: tmp/p3review2/reports/code_D1_enrich_a_f.md]
- [ ] [G2]  src/schemas/people_output.py:145,equipment_output.py:343,web_photos.py:57,692,nara_pull_list.py - openserp_searched_at number|string|null vs number|null; web photo copyright_status string vs object elsewhere; photo entries have no ImageID; nara_pull_list verified_by/source constants vs "grok+human" scattered - one type per field; constants in one module
- [ ] [G1]  src/extraction/dates.py:32-71,src/extraction/batch_parallel.py:1878-1890 - batch prompts embed own JSON shapes instead of Pydantic DateOutput; DateMentionID vs MentionID two spellings; date_precision enum not validated in batch path; license_origin None key presence semantics - use schema models; validate enum **PARTLY FIXED 2026-12-07; left: batch prompt still embeds its own JSON shape**
- [ ] [G2]  src/extraction/enrich_groups.py:244,264,303,335,enrich_places.py:542,events.py:960-980 - inject_metadata stamped before write_json_with_lock (redundant, changes guard's incoming version view); EVENT_SCHEMA allows _partial/_chunks_* and consumers unchecked; _provenance on groups untyped - drop redundant stamps; check consumers
- [ ] [G2]  src/extraction/map_common.py:186,215,map_link_source.py:479,611,weather_central.py:378,509,1242,people_groups.py:260,places.py:534,people.py - writers omit entity= and rely on path inference; maps/weather/search-history index files full overwrite with no schema; pydantic Person/PeopleOutput/WeatherOutput/PlaceOutput vs src/schemas vs json_schemas.PEOPLE_GROUP_ITEM_SCHEMA drift - pass entity=; one schema system [full: tmp/p3review2/reports/code_E2_extract_m_z.md]
- [ ] [G2]  src/ingestion/source_metadata.py:98-103,81,432-442 - from_dict drops unknown keys; capture_date never set; source_id not validated as ULID; compute_checksum duplicates hashing - validate; reuse hashing
- [ ] [G1]  src/dedup/merge.py:259-278,19-27,381-397 - non-ULID old id silently skips merge pointer; GroupID->"peoplegroups" schema/disk drift; id_fields lacks MapID/ImageID/BibliographyID/MentionID - fix schema; document **PARTLY FIXED 2026-12-07; left: events_output still declares the unused "groups" key (schema)**
- [ ] [G2]  src/models.py,src/json_schemas.py:42-48,src/schemas/schema_contract.py:31-90,src/schemas/places_output.py:117-123,53-57,src/schemas/groups_output.py:101,places_output.py:99,entity_registry - Paragraph/Map/PageMarker no to_dict; json_schemas orphan comments and deprecated SCHEMA_VERSION; two upgrade mechanisms (register_upgrade dead); places coordinates stored twice, no required; images items bare strings; openserp_searched_at - remove dead; one type [full: tmp/p3review2/reports/code_G1_grok_schemas.md]
- [ ] [G1]  src/utils/entity_index.py:36,222-239,src/utils/entity_records.py:285-293,297-323 - _ULID_SUFFIX accepts 8-26 chars (truncated id as entity id); index.json assigns last-wins vs contents setdefault first-wins; merge_mentions aliasing; private file_lock._resolve_entity_type import - tighten to {26}; consistent **PARTLY FIXED 2026-12-07; left: merge_mentions aliasing; private file_lock import in entity_records**
- [ ] [G1]  src/utils/entity_index.py:36,src/utils/custom_validators.py:15,63,src/utils/file_lock.py:11,src/utils/json_validator.py:32,src/extraction/batch_parallel.py:34 - _ULID_SUFFIX uses $ and 8-26 chars; ULID_REGEX used via .match/.fullmatch/is_ulid inconsistently; aliases _ULID_PATTERN/_ULID_RE; hard-coded character class in message; [:26] BibliographyID log slicing x7 - use is_ulid everywhere; delete aliases; short_id helper [full: tmp/p3review2/reports/crosscut_obs_ulid_dry.md] **PARTLY FIXED 2026-12-07; left: _ULID_RE in file_lock and other .match sites; [:26] BibliographyID sites**
- [ ] [G2]  src/json_schemas.py:10,52,173,238,15-40,src/parser.py:460 - nested Event/Sub-events items lack additionalProperties false; no maxItems/maxLength; version is global max alias; parser.py:460 [^\)"]*#cn\d+ quadratic on long line in notes path (no 500k cap) - add bounds; cap

**DRY**

- [ ] [G2]  src/ecs_entrypoint.py:2171-2276 - two copies of config.yaml read and phase_key expression; _should_use_batch_mode returns False on unreadable config - use _config_or_empty()
- [ ] [G2]  src/ecs_entrypoint.py:5806-5810 - _safe_key_part duplicates text_utils.safe_path_segment - reuse
- [ ] [G2]  src/ecs_entrypoint.py:399,556,723,3127,3158,1853,1940-1970,1049-1105,1512,6126,6159,1203,1898,1445,3276,6084 - raw boto3 clients inline (secretsmanager x4, ecs x4, sns, lambda x2, dynamodb); three list+download loops (_download_keys does not _note_download so files re-uploaded); S3Storage(BUCKET) beside _s3_client(); confirmed-subscription - add generic client factory; one download helper; public accessor [full: tmp/p3review2/reports/code_A_ecs.md]
- [ ] [G2]  src/ecs_entrypoint.py - module-level mutable state shared across main/SIGTERM/BackgroundSync (PLW0603); 7630-line module (C0302) - small state object; split locks/sync/queue/notifications
- [ ] [G2]  src/openserp_worker.py:79,143-146,168,171-189 - uses private oe._paging_limits/_new_trace/_tracing/_metric/_openserp_reachable (W0212) - public API in openserp_enrichment
- [ ] [G2]  scripts/validate_phase3.py:376-394,333-342,433-444 - checks (b)/(c) repeat A1/A2 (double counts); Draft7Validator per record; _entity_schema swallows resolve error; imports private aliases from validate_phase2; _places_with_coords treats 0.0 latitude as none and ignores top-level - drop (b)/(c); cache validator; use entity_records [full: tmp/p3review2/reports/code_B_entry_scripts.md]
- [ ] [G2]  src/phase3_enrich_data.py - _load_parsed_docs re-reads every parsed doc 5x per pass and per round; validate_phase2/3 duplicate check_schema_and_version, has_source_link, url_hygiene parsing - cache per pass; reuse
- [ ] [G1]  src/enrichment/bibliography_finds.py:123,206-215,78-90,133-146,175-187,311-321 - af._nara_naid_from_urls protected access; queue_findings docstring "never raises" wrong; _LOOKED_UP/_VISION not thread-safe, stale in warm process, transient Grok failure memoized as unchecked; _existing clean_url None equals missing - make public; bound memo to run; return None on falsy clean; store rejected event [full: tmp/p3review2/reports/code_C_enrich_biblio.md] **PARTLY FIXED 2026-12-07; left: af._nara_naid_from_urls private access; rejected-find event needs a find_queue API**
- [ ] [G2]  src/enrichment/bibliography_resolver.py - raw json.loads(f.read_text()); _nara_rate_limit re-implements shared limiter; three YES/NO verifiers with different fencing; BatchModeCollecting re-raise boilerplate x6; review_queue atomic write copy; unvalidated source_metadata keys - reuse json_io/limiter; one _ask_match; model keys in schema; split file [full: tmp/p3review2/reports/code_C_enrich_biblio.md]
- [ ] [G2]  src/enrichment/book_editions.py:316,69,src/enrichment/copy_issues.py:89,106,src/enrichment/equipment_images.py:196,340,268,141 - private imports (_answered/_unreachable, _checked_person), int(time.time()), datetime.now instead of clock, own User-Agent, #fragment kept in article title - use public APIs, clock, http_pool.BROWSER_USER_AGENT
- [ ] [G2]  src/enrichment/document_link.py:493,exact_download.py:164,191,award_polite_source.py:77,124,fetch_review.py:38,85,117 - private APIs (url_fetch._follow_live/_session, _pinned_get_once, _USER_AGENT, _pinned_get, fp._table/_KEY_PREFIX/_LOCAL_DIR, resp._content assignment) - public accessors
- [ ] [G2]  src/enrichment/fetch_review.py:367-372,award_source_pages.py:40,87-89,award_sources.py:580,award_source_pages.py:73,document_link.py:335,followed_links.py:51,book_editions.py:88,exact_match.py:82,exact_download.py:183,390,_wikipedia_common.py:150 - _safe_token/slug dupes of safe_path_segment; hand-rolled scan pagination; today_iso wrappers; three anchor extractors and two budgets; two year_of; three normalisers; add_wikipedia_image copies append_entity_image without lock; _safe - reuse shared helpers; move _apply_* into _wikipedia_common [full: tmp/p3review2/reports/code_D1_enrich_a_f.md]
- [ ] [G2]  src/enrichment/web_photos.py:330-341,283,715,openserp_enrichment.py:1012,285,2221,2232,108,unit_patch.py:86,places_geo.py:44,places_grok_geocode.py:98,openserp_enrichment.py:442,hyperwar_biblio.py:46,40-41 - _s3_and_bucket copies aws_clients.s3_and_bucket; datetime.now; _SKIP_FILES x3 (last lacks review_queue.json, related_groups_report.json); openserp_plan calls 12 private helpers; web_photos/openserp_enrichment lazy mutual imports; - reuse; move metrics/verify core to own module [full: tmp/p3review2/reports/code_D2_enrich_g_z.md]
- [ ] [G2]  src/extraction/dates.py,batch_parallel.py,bibliography.py,copyright_calculator.py,_entity_common.py - date key/filename chain/record builder/lookup duplicated (dates vs batch_parallel; _build_date_id_lookup vs weather_central.py:217); dates imports private batch_parallel helpers; _safe_entity_filename copies safe_path_segment; direct json - one owner for date logic; reuse json_io/is_ulid [full: tmp/p3review2/reports/code_E1a_extract_a_d.md]
- [ ] [G2]  src/extraction/link_assets.py:15,src/phase3_enrich_data.py:744,image_place_link.py:343-363,event_provenance.py:44-65,enrich_places.py:497,511,event_provenance.py:72,image_person_link.py:62,enrich_biographies.py:1983-2026,enrich_groups.py:213 - private imports (media_detection._from_extension, intra_corpus._corpus_volumes_present, _build_book_section_index); three copies of _link_failed/_prov_failed; _link_doc_images duplicate in person/place; direct json.loads (list in report); - shared helpers/public accessors [full: tmp/p3review2/reports/code_E1b_extract_e_l.md]
- [ ] [G2]  src/extraction/ (map_common.py:172,308,321,map_depicted.py:143,map_feature_links.py:215,405,622,1074,map_finds.py:282,map_link_source.py:363,466,573,map_unit_match.py:58,openserp_maps.py:374,725,people.py:1136,search_external_maps.py:78,search_history.py:101, ... (+5 more, see code_E2_extract_m_z) - raw json.loads(path.read_text()) (source of corrupt -> {} silently); five "read every record of entity dir" loaders with different skip rules; image download duplicated (ext whitelists differ); request_id/model recovery 3 copies; - json_io.read_json; entity_records.is_record_file; one registry-key helper [full: tmp/p3review2/reports/code_E2_extract_m_z.md]
- [ ] [G2]  src/ingestion/av_scan.py:203,review_reject.py:145,24,ocr_chunk_manifest.py:48,399-401,book_slug.py:42-44,src/utils/content_source.py:37-42,doc_lifecycle.py:208-224,av_scan.py:500-518,217-238,src/dedup/merge.py:247,281-300,420-421,62 - boto3 sns direct vs publish_alert; two region helpers; _CONFLICT vs record_lock.condition_failed; two is_source_segment/_SOURCE_PREFIXES; private _SAFE_SLUG_RE; hand-written scan; two copy-then-delete copies; merge.py imports private - one move_to_quarantine; shared helpers [full: tmp/p3review2/reports/code_F_ingest_dedup.md]
- [ ] [G2]  src/grok_client.py:2442-2500,1307-1328,src/parser.py - _sanitize_json_response copies batch_api.fix_json_escapes; _map_ordered_results duplicates batch_api.map_results_positionally; vision key builders; parser _add x2; hashlib inline x3 - delegate; src/utils/hashing
- [ ] [G2]  src/utils/content_source.py:37-65,src/ingestion/book_figures.py:64 - parse_content_key/is_source_segment second implementation of owner rule (only book_slug.py may derive a book name from a key); parse_content_key unused and returns title with extension; unreachable branch - delete; re-export book_slug.is_source_segment
- [ ] [G2]  src/utils/batch_stats.py:42,credit_gate.py:203,fetch_provenance.py:121,chunked_extract.py:28-38,batch_api.py:18,grok_models.py:32,custom_validators.py,credit_gate._say/file_lock._advisory_failed,file_lock.is_local_artifact,entity_records.is_record_file - _table cache-table handle x9 (nat_lease, round_approval, id_aliases, doc_lifecycle too); ask_all vs Pending; API_BASE defined twice; sanitize duplicate; three counted-warning wrappers; .lock rule x2; import os as _os x4 - aws_clients.cache_table_cached(); Pending.call backs ask_all
- [ ] [G2]  src/utils/ (nat_lease, round_approval, id_aliases, pending_queue.row_key, phase_lock, task_marker, spot_ladder, source_outages, openserp_drain, text_utils, shared_record_upload._CHANGED_CODES) - table resolution x3, hand-built prefix#key schemes with different validation, time.time() vs clock, _CHANGED_CODES vs condition_failed, json_validator alias mint_ulid; dead code (json_validator enable/disable_custom_validators, text_utils - shared helpers; delete [full: tmp/p3review2/reports/code_G3_utils_i_z.md]
- [ ] [G2]  src/utils/observe.py - 48 one-line wrappers around observe_warn/observe_error/observe_warn_counted (_say, _obs, _not_kept, _manifest_error, _link_failed x3 at followed_links.py:272, image_place_link.py:102, link_assets.py:55, _prov_failed, _step_failed, _alert_*) - observe.step_failed(scope,step,e,note) or functools.partial
- [ ] [G2]  award_polite_source.py:143,award_source_pages.py:31,elevation_verify.py:61,exact_download.py:390,nominatim_geocode.py:148,bibliography.py:367,search_cache.py:75,318,request_identity.py:168,grok_client.py:127,686,2290,equipment.py:1291,2274,2585,2647,2665, ... (+4 more, see crosscut_obs_ulid_dry) - ~30 hashlib.sha256(...)[:16] short digests - hashing.sha256_hex + short_hash(data,n=16), migrate site by site keeping stored widths
- [ ] [G2]  bibliography.py:702,config.py:92,search_cache.py:351,shared_record_upload.py:74,bibliography_resolver.py:3410,ecs_entrypoint.py:1738,file_lock.py - seven atomic-write copies (bibliography.py:702 byte-identical to file_lock._atomic_write_json) - file_lock.atomic_write_json
- [ ] [G2]  phase3_enqueue_openserp.py:67,equipment_images.py:196,340,openserp_enrichment.py:1013,web_photos.py:283,715,map_feature_links.py:268,958,source_section_media.py,grok_client.py,file_lock.py,logger.py,open_blocklists.py - 12 datetime.now(timezone.utc) outside clock.py (isoformat +00:00 vs utc_now_iso_z Z: two stored forms) - clock.utc_now_iso() with timespec parameter
- [ ] [G2]  deterministic_ids.py:37,exact_match.py:50,places_grok_geocode.py:196,av_scan.py:422,link_policy.py:142,url_hygiene.py:188,text_utils.CONTROL_RE,observe._safe - text normaliser regex copies; control-char regexes (LINE_CONTROLS superset also strips C1, U+2028/9) - re-point exact_match/places_grok_geocode at deterministic_ids normaliser (keep its behaviour); move superset into text_utils and use in observe._safe
- [ ] [G2]  resume_book.py:29,doc_lifecycle.py:40,batch_stats.py:42,credit_gate.py:203,fetch_provenance.py:121,id_aliases.py:57,nat_lease.py:36,round_approval.py:28,pending_queue.py,ecs_entrypoint.py:4119,1046,1085,1107,1202,1518,6130,6163,1446,3276,6087,openserp_worker.py:329,317, ... (+2 more, see crosscut_obs_ulid_dry) - _table() wrappers in 9 modules (doc_lifecycle, nat_lease, resume_book pure pass-throughs); 20 direct boto3 client constructions; openserp_worker reads AWS_DEFAULT_REGION with hard-coded us-east-1 - delete pass-throughs; aws_clients.get_dynamo_table cache by (name,region,config); aws_clients.get_client(service,**cfg); get_aws_region
- [ ] [G2]  87 json.loads(path.read_text()) in 42 files; find_recheck.py:245,openserp_plan.py:30,link_assets.py:280,map_finds.py:89 (_origin x4); exact_download.py:232,find_recheck.py:91,search_history.py:43,28 (_save/_load); exact_download.py:539,nara_pull_list.py:678, ... (+4 more, see crosscut_obs_ulid_dry) - raw reads where corrupt file must be signalled (25 in try/except returning a default); duplicate helpers - json_io.read_json/entity_records.load_record; find_queue.entity_origin; pending_queue hold; safe_path_segment
- [ ] [G2]  , ... (+1 more, see crosscut_obs_ulid_dry) - twin modules and copied constants - one apply_wikipedia(rec,result); iter_captioned_images(doc); schemas/_common.DRAFT7; GROK_CHAT_URL
- [ ] [G2]  src/ecs_entrypoint.py:1197-1222,1505-1545,6128-6166,src/utils/openserp_client.py:17-110,1042-1051,1099-1112,src/ingestion/book_metadata.py:331,1446,3276 - two implementations of scaling OpenSERP service up/down; boto3 secretsmanager built 3x+1; fixed Lambda function names built at several sites - one owner module; get_secret(name) helper; function_name(role)
- [ ] [G2]  src/enrichment/unit_patch.py,wayback.py,source_retrieval.py,exact_download.py,url_hygiene.py - SSRF handling is a mix of safe_get, fetch_text_safe, vet_url_for_fetch+_pinned_get, _pinned_get_once, resolved_host_is_safe+_pinned_get, recorded_fetch (gate only); body-capping loop copied 4x beside stream_capped; private _pinned_get* - public pinned_stream(url,...) [full: tmp/p3review2/reports/security_CD_enrich.md]
- [ ] [G2]  src/extraction/openserp_maps.py,bibliography.py:703 - licence/page-text fetch helpers duplicate url_hygiene.fetch_text_safe; second atomic writer - reuse

**Tests**

- [ ] [G2]  src/ecs_entrypoint.py - no tests reference _load_retrieved_answers,_indexed_keys,_sync_diagnostics_cache,_final_sync_phase23,_mass_delete_refused,_keys_to_delete,_settle_handed_off,_leave_phase3_for_workers,_upload_provenance_report,_phase3_section; needed tests: - add them [full: tmp/p3review2/reports/code_A_ecs.md]
- [ ] [G2]  src/openserp_worker.py,src/phase3_enqueue_openserp.py,src/phase3_enrich_data.py,scripts/* - no tests: _run_local_end_checks, _write_phase_results early returns, worker heartbeat/SIGTERM/SQS failures/float limit/defer-without-pause, build_messages non-dict JSON, decide mark_draining failure, resume_book - add them [full: tmp/p3review2/reports/code_B_entry_scripts.md]
- [ ] [G2]  src/enrichment/bibliography_resolver.py - no tests: _interpret_nara_response, _archive_s3_bibliography_object/_cleanup_bibliography_shards failure, _run_openserp_queries, _operator_rows_config, _write_review_queue, _nara_rate_limit; need source_metadata None, openserp_down reset, - add them [full: tmp/p3review2/reports/code_C_enrich_biblio.md]
- [ ] [G2]  src/enrichment/ - no tests: award_polite_source, award_source_pages, acquisition_fetchers NARA, enrich_write, elevation_verify, _wikipedia_common direct; needed: should_fetch_content False no stamp, Hall of Valor empty title/initial-only/alias hint, - add them [full: tmp/p3review2/reports/code_D1_enrich_a_f.md]
- [ ] [G2]  src/enrichment/ - few tests: ghcnd, hyperwar_biblio, nara_record_groups, nara_vision, web_photos, openserp_plan, local_holdings; needed: summarize exception not REJECT, unit-patch HTML candidates, string openserp_searched_at, drivers with write False, ghcnd - add them [full: tmp/p3review2/reports/code_D2_enrich_g_z.md]
- [ ] [G2]  src/extraction/ - no tests: _public_domain_fields/rule_owned with license_origin None, merge keeps citation/license/copyright, month 0/13/impossible day/time_start only range, Fleet/Wing/Staff, relationships multi-word/null, extract_all_async entity - add them [full: tmp/p3review2/reports/code_E1a_extract_a_d.md]
- [ ] [G2]  src/extraction/ - gaps: German-unit nationality negative; multi-token surname; guard-blocked image write, PlaceMentionID, url-less idempotence, license/capture date; roman-numeral fuzzy merge, blocked equipment write, lock during enrichment; corrupt learned - add them [full: tmp/p3review2/reports/code_E1b_extract_e_l.md]
- [ ] [G2]  src/extraction/ - no tests: _add_to_blacklist, _lookup_coordinates, _affiliation_of, _load_url_index corruption, refused-write create/append map, source_section_media refused write, settle UNQUOTED, title_memberships determinism/false positives; needed: - add them [full: tmp/p3review2/reports/code_E2_extract_m_z.md]
- [ ] [G2]  src/ingestion/,src/dedup/ - no tests: av_scan real ERROR path, failed _move_key, _quarantine copy failure, >1 result per key, _poll_av_result permanent errors; merge stale primary/unlocked rebase/corrupt index/non-ULID pointer; unit_key Company C/I/L, Panzer vs Army, - add them [full: tmp/p3review2/reports/code_F_ingest_dedup.md]
- [ ] [G2]  src/grok_client.py,src/notes.py,src/parser.py,src/schemas - no tests: live credit gate (_reserve_live/_release_live; over budget -> GrokFundsExhausted no POST; connect error/5xx release), guard test for ungated api.x.ai callers, _RateLimiter, _single_flight, Retry-After cap, vision - add them [full: tmp/p3review2/reports/code_G1_grok_schemas.md]
- [ ] [G2]  src/utils/ - no tests: heartbeat.py at all; credit_gate expression validity vs DynamoDB, NaN/negative, unknown model; cache_backend clear collision and double read; fetch_provenance redirect to private address, query-string secret redaction, per-call - add them [full: tmp/p3review2/reports/code_G2_utils_a_h.md]
- [ ] [G2]  src/utils/ - no tests: json_logging.py, record_quarantine, name_start (indirect); result_dedup history/checked_at unchanged; clean_url ?t=1 vs ?t=2; safe_get observable failure; ServiceUnreachable escaping link_safety/url_fetch/url_registry; - add them [full: tmp/p3review2/reports/code_G3_utils_i_z.md]
- [ ] [G2]  tests/ - no test asserts no logger.*("OBSERV outside observe.py; every PHASE23_ENTITY_DIRS entry has registry schema; mention key spellings agree / writer->schema round trip; _fix_invalid_ulids leaves reference ids; raw-write allow-list; each - add them [full: tmp/p3review2/reports/crosscut_obs_ulid_dry.md]
- [ ] [G2]  tests/unit/test_lambda_roles.py,src/ecs_entrypoint.py - no test: task def with browser uses minimal role / no unused grants on ECSTaskRole; _download_s3_file with ".." or absolute key; BookManifest filenames validated; pin_ghcnd checksum mismatch; openserp_worker bad body counted, heartbeat - add them [full: tmp/p3review2/reports/security_AB_ecs_entry.md]
- [ ] [G2]  tests/ - no test: recorded_fetch 302 to private/metadata address; injection in four bibliography_resolver verify prompts and openserp_enrichment.py:1494 summary prompt; source_retrieval duplicate/".."/over-long name/slow-drip; grokipedia route - add them [full: tmp/p3review2/reports/security_CD_enrich.md]
- [ ] [G2]  tests/ - no test: licence key mismatch, fail-closed licence, blacklist writer concurrency/invalid domain, subprocess arg starting with "-", recorded_fetch allow_redirects=True, prompt-injection page text ("ignore previous instructions - add them [full: tmp/p3review2/reports/security_E_extract.md]
- [ ] [G2]  tests/ - no tests: book_scope unsafe book; batch mapping shuffled/short result for unbound kind; av_scan attempts cap, object replaced between scan and promotion, freeze_submitter identity "/" or "..", staged_key PDF under .html; review_reject two - add them [full: tmp/p3review2/reports/security_FG1.md]
- [ ] [G2]  tests/ - no tests: url_fetch slow-drip/gzip bomb; strip_flagged_links over _PAGE_MAX; ip_is_safe CGNAT/doc ranges; recorded_fetch redirect to private host and header leak on cross-host redirect; _redact with ?appid=SECRET in exception message; - add them [full: tmp/p3review2/reports/security_G_utils.md]

**Lint**

- [ ] [G2]  src/ecs_entrypoint.py:145,238,1051,1409,1815,2271,873-874,1827,2062,3457,4782,5186,5808,1260,6854 - TRY400 logger.error without traceback; mypy self._thread None; W0706 dead try/except-raise (1827); shadowing re-imports (4782 shadows get_dynamo_table); read_text without encoding - logger.exception; Optional[Thread]; remove dead handler; encoding="utf-8"
- [ ] [G2]  src/phase3_enrich_data.py:1665 - builtin exit() - sys.exit
- [ ] [G2]  src/phase3_enrich_data.py:136-141,1337 - f-string logging; non-ASCII glyph in log - lazy %s
- [ ] [G2]  src/phase3_enrich_data.py,src/phase3_enqueue_openserp.py,scripts/validate_provenance.py - radon C: main 14, _run_enrichment_steps 13, run_enrichment_step 12, decide 15, _add_chapter 17; late imports openserp_worker.py:32,143 - split; move imports
- [ ] [G2]  src/enrichment/bibliography_resolver.py:1740-1750,3024-3036,3459-3503 - dead try/except around dict assignment and %d prints - delete the try
- [ ] [G2]  src/enrichment/bibliography_resolver.py:2565-2600,325,1248,760,1986,2315,12-36,129-133,230,381,1823,2201,2299 - dead _verify_match (only tests); unused params; mid-module imports and shadowing local import time - delete; hoist
- [ ] [G2]  src/enrichment/award_hall_of_valor.py:22,25,26,fetch_review.py:27-30,514,award_registry.py:93 - unused imports hashlib/threading/time; E402 and re-import; adapter may be None; dead code (is_us_person, person_nationality, get_equipment_wikipedia_image, enrich_all_equipment_wikipedia, _register_content_hash_if_new, reset_budget x2); - delete / add `or ""` [full: tmp/p3review2/reports/code_D1_enrich_a_f.md]
- [ ] [G2]  src/enrichment/openserp_enrichment.py:2117-2280,103-125,3196-3226 - dead search_academic_sources/search_military_awards (awards cached by name only), unused _validate_before_write with private import; max_results=3 hard coded for groups; place sources search runs all name variants - delete/move to scripts; config value
- [ ] [G2]  src/enrichment/hill_geocode.py:139,places_grok_geocode.py:724,814,nara_record_groups.py:119,noaa_weather.py:152,217,223,grokipedia.py:76,openserp_enrichment.py:2156,2174,2178,2721,2838-2840,2966-2968,3136-3138,3401,places_geo.py:99 - mypy/pyright narrowing gaps, TRANSIENT object sentinel, BatchModeCollecting.geocoded attribute hole, unused params, deprecated no-op; dead code (places_geo._is_out_of_theater/_asdict_report/enrich_places_dir/write_geo_report, - typed sentinel; delete [full: tmp/p3review2/reports/code_D2_enrich_g_z.md]
- [ ] [G2]  src/extraction/bibliography.py:108-156,400-404,551-603,718-777,702-715,759 - dead: materialize_bibliography_to_local, _slugify, _load_index, _find_match, backfill_bib_titles, second atomic writer _atomic_write_json bypassing guard - delete
- [ ] [G2]  src/extraction/copyright_calculator.py:154,204-217,264-270 - type: ignore hides death_year None; broad except per-call warning no count; license-change log INFO - restructure; count
- [ ] [G2]  src/extraction/batch_parallel.py:865,1032,1065,1053 - asyncio.get_event_loop() in coroutines; book_name=None typed str - get_running_loop; Optional
- [ ] [G2]  src/extraction/batch_parallel.py,bibliography.py - C0302 2071/1489 lines; ARG001 dead params (batch_parallel 1343,1447,1731,1874,1902,1929); 19-argument _batch_extract, 16-param _process_entity_obj; PLW0603 globals _book_manifest, _people_exclusion_patterns, _WRITER_ID (also MEDIUM - split; spec dataclass [full: tmp/p3review2/reports/code_E1a_extract_a_d.md]
- [ ] [G2]  src/extraction/images.py:129-135,243,src/extraction/enrich_groups.py:148-160,330-345,src/extraction/enrich_places.py:100-135,src/extraction/enrich_biographies.py:437,663 - dead _safe_image_response, _search_grokipedia_place, get_wikipedia_image; wrong return annotation; _ALLIANCE_MAP lacks AUS/NZL/IND/ZAF/NLD/BEL; promoted fields have no _source; dead except pass; unsorted glob slices nondeterministic; - delete/fix [full: tmp/p3review2/reports/code_E1b_extract_e_l.md]
- [ ] [G2]  src/extraction/equipment.py:1032-1220,2634-2672,2978,3848,1292,src/extraction/entity_writers.py:79 - dead chain _extract_image_urls_from_page/_extract_media_with_openserp/_run_openserp_search (subprocess ./tools/search_media, query may start with "-"), _equipment_cache_key, _process_equipment_item, backfill_stub_mentions; sha256 x6; - delete dead code before re-enabled [full: tmp/p3review2/reports/code_E1b_extract_e_l.md]
- [ ] [G2]  src/extraction/enrich_biographies.py,equipment.py - C0302 2073 and 3945 lines; events.py:418 and enrich_biographies.py:734-740 function-attribute state racy - split equipment.py
- [ ] [G2]  src/extraction/map_common.py:144,19-21,src/extraction/map_link_source.py:28-30,src/extraction/people.py:36,src/extraction/supplemental_search.py:9 - unused import write_json_with_lock, requests; E402 - fix
- [ ] [G2]  src/extraction/map_unit_match.py:80-88,media_classify.py:161,184-186 - _ECHELON_ALIAS identity map dead; _DIAGRAM_WORDS "graph" matches "photograph" (prior only) - word-boundary
- [ ] [G2]  src/extraction/openserp_maps.py:388,446,search_external_maps.py:40,supplemental_advanced.py:295,477,supplemental_search.py:329,weather_central.py:276,map_feature_links.py MAX_NEW_DATES_PER_MAP,people.py backfill_people_identity - dead params (image_timeout unused: configured timeout does nothing); MAX_NEW_DATES_PER_MAP unused (no date cap); dead unsafe backfill_people_identity mints new PersonID; dead extract_places/extract_people_groups sync paths; cwd-relative - remove; wire timeout/cap [full: tmp/p3review2/reports/code_E2_extract_m_z.md]
- [ ] [G2]  src/ingestion/pdf_html_crosscheck.py:999,pdf_figures.py,merge.py,doc_lifecycle.py,source_metadata.py - type: ignore Optional; C0302 1103/1077 lines; dead load_person, list_dispatchable, build_source_metadata, capture_now_iso - delete/narrow
- [ ] [G2]  src/grok_client.py:547-564,512,522,1157-1160,3,1308,423,2134 - CACHE_TYPES unused; BOOK_CACHE_TYPES per instance; load_config x3; fixed batch_requests.jsonl name collides in shared cache_dir; time imported 3 ways; load_dotenv at import; mypy messages typing; C0302 3119 lines - per-batch file name; annotate; split
- [ ] [G2]  src/utils/custom_validators.py:121-170,234-253,117,85 - validate_cross_reference reads every JSON per call, relative Path("output"), no encoding, unreachable warning branch; hard-coded date formats and ID-to-dir map (third validation system); validate_ulid false-positives on keys containing - drop or use entity index [full: tmp/p3review2/reports/code_G2_utils_a_h.md]
- [ ] [G2]  src/utils/batch_api.py,file_lock.py,entity_index.py,content_source.py,credit_gate.py,batch_rounds.py:250,260,cache_backend.py:193-195,entity_records.py:304 - dead build_name_index_s3(+3 helpers), parse_content_key/_SAFE_TOKEN, current_spend_usd, sanitize_json_response, retrieve_results; W0212 private access; C0302 batch_api 1037 / file_lock 1004 lines; cache_backend get_sub_cache opens sqlite - delete; public accessors; split [full: tmp/p3review2/reports/code_G2_utils_a_h.md]
- [ ] [G2]  src/utils/task_marker.py:155,wikimedia_client.py:97-110,round_approval.py:344-345,logger.py:18-23,359,399,job_queue.py:237,open_blocklists.py:212,630-638,473-490 - stale comment (300 vs NOTE_LIMIT 500); re-import os; row_key truncates to 200 chars (collision), phase not validated, approve logs INFO; Logger.trace global monkeypatch, setup_logging clears root handlers (pytest caplog), naive - tidy [full: tmp/p3review2/reports/code_G3_utils_i_z.md]
- [ ] [G2]  src/utils/storage.py:113-124,src/utils/referential_integrity.py:449-451,src/utils/operator_rows.py:68-98 - region default "us-east-1" instead of config.get_aws_region; operator_rows reimplements paginated scan, non-object row uncounted - get_aws_region; scan_prefix

---

## Phase 3 work order (dependency-grouped, 2026-11-17)

The open Phase 3 items, ordered so related fixes can be tested together on the Phase 2 data. Rules:
(1) dependency first: an item another needs comes before it, and a MED or LOW that a HIGH needs moves
into that HIGH's group; (2) Phase 3 processing order next: groups 4-14 follow the step order, because each
step consumes the previous one's output; (3) priority last, inside a group. Entries are moved verbatim;
each keeps its original heading ("####") so its context travels with it.

**UI work is deferred (owner 2026-11-24):** every UI element (review UI, clearing a photo decision,
`needs_review` tooling, showing kept pages) waits until the end, once all UI requirements are known. Code
work proceeds with the HIGH items in this order: Group 8 map files, Group 5 group names, Group 11 outage
marking, Group 9 ibiblio volumes, Group 6 place parents, Group 12 provenance path, Group 0 image rebuild.

**Code audit (2026-11-25):** entries prefixed "FIXED IN CODE, NOT YET VALIDATED" were found fixed in the
current code by a read-only audit; "STALE" ones describe code that no longer exists. Their original text is kept
(owner 2026-11-25): each is closed only after its group's test cycle validates it.

**Test cycle for every group:** `python3 scripts/phase_snapshot.py restore --name phase2-2026-11-17`;
deploy the group's branch (owner approval); run Phase 3 for `USA-E-XChannel` (owner approval for Grok
spend); run `scripts/validate_phase3.py` and `scripts/validate_provenance.py`; compare with the Group 0
baseline (per-step counts, Grok requests and cost, alerts, S3 diff); restore before the next group. Cached
Grok book results last 10 days after last access (D9), so a group tested later than that pays Grok again.

Owner-led review of Phase 3, working down the flow chart in `docs/current/core/PHASE3_MAP.md` §1. Code
flaws found are recorded here (no code is changed during the review); a major Phase 3 refactor is
expected afterwards. Each entry: what is wrong, where (file:line at `main` cbd94d83), effect, how it
was verified. *refactor* = only a redesign fixes it. `EP` = `ecs_entrypoint.py`.

### Owner decisions (2026-11-17)


| #     | Decision                                                                                                                                                                                                                                                                                    |
| ----- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| D1    | Maps store appearance links only ("this unit, place and date appear on this map"); no placement or boundary model.                                                                                                                                                                          |
| D2    | Places get dated containment (`containedInPlace` with valid_from / valid_to).                                                                                                                                                                                                               |
| D3    | A missing region/country is created with the public`_find_or_create_place`.                                                                                                                                                                                                                 |
| D4    | A pending URL find is held in the review queue only, written to no entity JSON until a human approves it.                                                                                                                                                                                   |
| D5    | Unit/person Wikipedia/Grokipedia images: vision only on images the free Commons-metadata pre-check flags.                                                                                                                                                                                   |
| D6    | Vision-undecided images go to a separate image-review queue; its UI is TBD.                                                                                                                                                                                                                 |
| D7    | Equipment images: photographs only, but any photograph of the named model, whatever the setting or date.                                                                                                                                                                                    |
| D8    | Grok unreachable at preflight: retry, then stop with an alert.                                                                                                                                                                                                                              |
| D8b   | No NARA key: leave the archive-path records unresolved for the next run, alert.                                                                                                                                                                                                             |
| D8c   | OpenSERP unavailable at start or mid-run: the whole phase stops, stamps nothing, alerts (D8c-3).                                                                                                                                                                                            |
| D8c-2 | While OpenSERP is down: exit and leave the book queued for the reconcile (retry cap + alert).                                                                                                                                                                                               |
| D8d   | Nominatim unreachable: skip geocoding for the run, stamp nothing, alert.                                                                                                                                                                                                                    |
| D9    | No reprocess purge. Grok book results (`books/<book>/...` only, D9-2) expire 10 days after last access; no TTL refresh on snapshot restore (D9-3).                                                                                                                                          |
| D10   | Release the Phase 3 lock at once on failure.                                                                                                                                                                                                                                                |
| D11   | NARA not-online UI: two use cases (more human online searches; a College Park research visit). A human-found URL is approved directly (D11-2); visit scans come in through normal intake (D11-3).                                                                                           |
| V1    | CONFIRMED 2026-11-17: the xAI Batch API answers vision requests. One-request probe (Map IV, pipeline`BatchRequest` JSONL format, `grok-4.3`, 1.3 MB) completed in about 2.5 h with the right answer (`is_map: true`, the map's title, five places on it); the same request live took 3.7 s. |
| V2    | NARA files are served from`catalog.archives.gov/medialz/` (checked with the catalog API v2, 2026-11-17) and `/medialive/` (seen live 2026-11-22: `digitalObjects[].objectUrl`, HTTP 200, no key, no redirect).                                                                              |
| V3    | No live evidence either way; fix the`pending#enrich#` row lifecycle in G1 regardless.                                                                                                                                                                                                       |

### Group 0 - baseline and test harness

Nothing else can be tested until the deployed code is current and measurable. Deploy current `main`
(the running image is bc3ea342), make every build carry its git SHA, fix the local `.env`, then run
Phase 3 once on the restored Phase 2 data as the baseline every later group is compared with.
**Test:** the baseline run itself.

#### Local environment: `.env` pins a retired Grok model (found 2026-11-17)

- **LOW - local runs and tests ask for a retired model.** The local `.env` (gitignored) sets
  `GROK_MODEL=grok-4.20-0309-reasoning`; `grok_models.default_model` gives `GROK_MODEL` priority over
  `api.grok.model` (`src/utils/grok_models.py:142`), so a local `GrokClient` requests it (seen in the V1
  live vision test, 2026-11-17). `config.yaml:23` records that xAI retired it (May 15 2026) and redirects
  to `grok-4.3`. The tracked `.env.example` says `GROK_MODEL=grok-beta`, also stale. ECS is not affected
  (no `GROK_MODEL` in the task definitions; the model comes from `config.yaml`). Fix: remove
  `GROK_MODEL` from `.env.example` (and tell developers to drop it from `.env`), so `config.yaml` is the one
  place the model is set; or have the preflight model check (`grok_models.preflight`) warn when
  `GROK_MODEL` overrides `api.grok.model`.

#### Older backlog - HIGH list

- **[HIGH · data-quality] Wikipedia rate limits became "not found" for every entity type (FIXED 2026-11-06, not yet deployed).**
  Seen in the XChannel-8 dev E2E: every Wikipedia bio lookup after the first got 429 / Retry-After 60. The shared
  pooled session (fetch-provenance migration `5711c48d`, 2026-10-23) retried each 429 three times at the full
  Retry-After (180 s per lookup), then raised; callers recorded a miss. People were stamped `not_found` (90-day
  suppression), and groups, equipment and places stamped `wikipedia_checked_at` (never re-fetch). FIX: all 11
  Wikimedia call sites go through `src/utils/wikimedia_client.py` (per-host back-off, polite short waits, TRANSIENT on
  429/403/5xx, records left unstamped), guarded by `tests/test_wikimedia_client.py`. REMAINING:
  - After deploy, re-queue this run's casualties: people with `enrichment_status=not_found` and
    `last_enrichment_search=2026-11-06` whose fetch-provenance shows a Wikipedia `RetryError` (Eisenhower, Marshall,
    Montgomery, Ramsay, Bedell Smith, Leigh-Mallory, Tedder, Bradley, Kirk, Dönitz, Rommel, ...).
  - Grokipedia hit + Wikipedia rate limited stamps the person `enriched`, so Wikipedia is never tried again for them.
  - A deterministic parse failure (malformed body, missing key) is now deferred every run instead of negative-cached:
    add a deferral count or backstop. The same applies to a permanent 403.
  - A Commons license fetch that fails transiently is stored and positive-cached as `license="unknown"`.
  - `_extract_media_from_wikipedia` returns no media on TRANSIENT without deferring (pre-existing behaviour).
  - `scripts/utils/debug_searches.py` calls en.wikipedia.org directly (diagnostic only; the guard scans `src/`).
- **[HIGH · deploy/CICD] Merge-to-main does NOT rebuild/redeploy the pipeline image — stale `:latest` ran the E2E.**
  Root-caused during the XChannel-8 E2E (2026-10-28): the run produced 0 of the page's ~11 maps + 0 of its 26
  in-document photos (only 5 Wikipedia enrichment images) because the deployed `wwii-pipeline:latest` was
  pushed 2026-10-27 08:59 EDT — HOURS BEFORE M1 (in-doc map links, #587 @14:04) and M2 (embedded images,
  #588 @14:53) merged, so the running pipeline literally lacked the extraction code. The code was on `main`
  but `main` was never rebuilt/pushed after the afternoon merges. THREE fixes (priority order):
  1. **Deploy-on-merge:** a CI job (or documented post-merge step) that rebuilds + pushes the pipeline
     image and re-registers the ECS phase task defs when `main` changes — close the merge≠deploy gap.
     (CI currently runs lint+test on PRs only; it does NOT build/push the Docker image.)
  2. DONE (2026-11-25) **Pin task defs by image DIGEST, not the mutable `:latest`.**
     `scripts/image_pin.sh` (sourced by `deploy_all.sh` and the CI `deploy.yml`) gives every stack image
     parameter `<repo>@sha256:...` (pipeline, openserp, video, clamav; chandra/paddle in
     `--ocr-standalone`). A build is pushed under a `deploy-<UTC>-<sha12>` tag unique to the run and
     pinned through it, so a concurrent push that moves `:latest` cannot change the pin; an image the run
     did not build is pinned from `:latest` and not tagged (a `deploy-` tag left on a live image by a
     failed run would let the count rule expire it). Right after the stack update,
     `verify_stack_images` hard-stops unless the stack is `*_COMPLETE` and runs every pin, then
     `mark_live` moves `live-<env>` onto each pin and drops its `deploy-` tags. The lifecycle policy the deploy now owns per repo: keep the newest 2
     `deploy-` images (in-flight/failed; chandra is ~17 GB), expire untagged 14 days after push. No rule
     selects `live-<env>`, so a failed deploy or another env cannot expire a live image; a superseded one
     becomes untagged and expires. The CI role gains `ecr:DescribeImages` + `ecr:BatchDeleteImage`
     (not `PutLifecyclePolicy`). Guarded by `tests/test_deploy_image_pin.py`. Rolling back to an older
     task-def revision is not supported (its image may have expired): redeploy the older commit.
     Left: two deploys of one env must not overlap (no deploy lock; the later `mark_live` wins and the
     other image keeps no live tag); the CI path relies on `deploy_all.sh` having set each repo's
     lifecycle policy once, passes an empty `PipelineImageUri` on a `cloudformation-only` run
     (pre-existing), and does not re-pin openserp/video; the CI role's `ecr:BatchDeleteImage` on
     `wwii-*` (no tag-level condition exists) lets a compromised main-branch workflow delete images.
     Narrow: a build byte-identical to the live image, then a failure between its push and
     `pin_image` (e.g. the clamav build), leaves the run's `deploy-` tag on the live image until the
     next successful `mark_live`; two more failed builds in between would let rule 1 expire it
     (hardening: the drop-if-live check right after the push, or an EXIT trap).
  3. DONE (task 0.2, `OBSERV pipeline.version sha=<commit>+cfg-<hash>`, built in via `--build-arg GIT_SHA`)
     **Emit the running git SHA in a startup OBSERV**.
     NOTE: my first diagnosis ("image from Oct 13") was WRONG — I misread the task-def registeredAt as the image
     push time; the image is ~1 day old but predates the M1/M2 afternoon merges.

#### Older backlog - LOW list

- **DONE (task 0.2: `build_scan_push` passes it) [LOW · deploy-provenance] `scripts/deploy_all.sh` doesn't pass `--build-arg GIT_SHA`** so the pipeline image's
  `GIT_SHA` env/label is `unknown` (cosmetic provenance gap; image content is still current main). Pass
  `--build-arg GIT_SHA=$(git rev-parse HEAD)` in `build_scan_push`.

### Group 1 - shared foundations (no new Grok features)

What several HIGH items in later groups depend on; MED/LOW items are here when a HIGH needs them.

1. FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `src/utils/pending_queue` reads every scan page via `ddb_scan.scan_prefix`; EP and the trigger use it; the task deletes its own row only on success) - one paginated `pending#` queue module (the next-book / reconcile readers; the task deletes its own
   row only on success, keeps it on failure for the retry; owner D8c-2, V3);
2. DONE (1.5) deletes reach S3 (the final sync deletes every synced record the phase removed);
3. DONE (1.6) the global content-hash dedup claim is released when the content was not stored;
4. DONE (1.4) non-search steps independent of `use_openserp`; `use_openserp: false` honoured on ECS;
5. FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: preflight/NAT/OpenSERP aborts `_alert_phase_stopped`, `phase3.validation_failed`, `reconcile.failed`, crash alert in `_dispatch`, `phase3.bib_download_shortfall`) - one alert path to `phase2-complete` (preflight aborts, crashed task, validation failure, reconcile
   failure, unreachable OpenSERP, short bibliography download);
6. MOVED to Group 2 (owner 2026-11-18): per-request identity for Phase 3 - Phase 3 runs live today, where an answer cannot be swapped; the 2026-11-11 swap was the positional batch-result mapping (fixed: `batch_api.align_by_request_id`), so the identity check is added when Phase 3 goes onto the Batch API;
7. DONE (1.8, `src/extraction/entity_writers`: `find_or_create_place` / `find_or_create_date` / `find_or_create_group`, each through the Phase 2 writer under the entity's index lock; image_place_link uses it) public find-or-create entity writers (places, dates, people_groups) shared by Phase 2 and 3. Hardened: names/dates from untrusted text are validated, a per-run creation cap alerts, a schema-refused record is never indexed (Phase 2: that place mention is skipped with an alert), and new place/date/group filenames end in the ULID's random tail (the timestamp head let two same-second records share a file). Left: the Phase 2 dates extractor still saves its whole in-memory index at the end of a chapter (last writer wins against a concurrent entry-point creation); `enrich_biographies`' filename fallback cannot find a legacy head-named group missing from its index (warns);
8. DONE (1.9, `src/utils/link_policy`: `trust_basis` (host + path), `link_scope`, `follow_limits`, logged at Phase 3 start; `link_relevancy` now trusts these sources instead of all of ibiblio.org; still to rewire in their groups: `source_material_paths`, the HyperWar recognizer incl. the PDF form, `trust_basis` on queued items and book meta, the follow limits in the OpenSERP-page and footnote-link paths; the fetch path must upgrade trusted `http://` citations to https and fetch the original URL; consolidate the host helpers `url_registry._host_of` / `link_relevancy._host_matches` / `source_retrieval.is_blacklisted` / `link_policy`; cache `follow_limits`' config once it is called per page) config: `trusted_sources` (HyperWar html+pdf; NARA `catalog.archives.gov/id/` + `/medialz/`) and
   `links.follow` (same_domain / external: max_hops 1, max_per_page 20), read in one place;
9. DONE (1.10, 2026-11-18) every Phase 3 write stamps metadata (`entity=`), so change detection works: both shared writers (`write_json_with_lock`, by `entity=` or the record's directory since 2026-11-06, and `locked_json`'s save) stamp `_schema_version` + `_last_updated`; an audit found no Phase 3 code writing an entity record raw (the raw-write ratchet, which only counts sites, is lowered to 70); pinned by `tests/test_phase3_writes_stamp.py`. Left: `bibliography_resolver` writes narrative notes with `entity="narrative_notes"`, which is not a registered entity, so they get the minimum version 2.24 (register it or write unversioned); the places_geo and OOB reconcile reports get the same fallback stamp; `bibliography.backfill_bib_titles` (no production caller) rewrites records raw.

**Test:** restore, run with OpenSERP off: the non-search steps run; force each alert once; a relocated
record disappears from S3; two queued books each run exactly once.

#### Schema upgrades: forward-compatible on the fly, the rest in a release (owner 2026-11-25, D1/D2)

Found while answering D1 (should Phase 3 hold when the bibliography merge fails or times out). Tested on the
`phase2-2026-11-17` bibliography (2,035 records, all at 2.29; current 2.32):

- malformed JSON is silently SKIPPED by the merge (`bibliography._group_bib_files_by_hash`): the file stays an
  unmerged shard every run, no alert;
- valid JSON of the wrong shape (`mentions` a string/dict or with a non-object item, `title` a number/list,
  `citation` a string) makes the WHOLE full-corpus merge raise (`_merge_bib_records` runs outside any per-group
  guard): one record stops every book's merge -> no barrier -> Phase 3 waits 300 s and runs on unmerged shards;
- such a record can reach S3: the write guard validates a record at an OLDER `_schema_version` leniently
  (`file_lock._handle_schema_validation_error`, needs_upgrade), so the type checks are skipped;
- the snapshot itself is clean (0 malformed, 0 wrong shapes) and every record passes the 2.32 schema; the only
  observed D1 event (2026-10-28) was a barrier timeout from missing input (the batch poller was disabled; it is
  enabled now), not a merge failure. A full local merge of the snapshot takes 8 s: the wait is S3 transfer.

DECIDED (owner 2026-11-25):

- **Two kinds of schema change.** (1) Forward-compatible: brought forward on the fly, before a merge or update,
  by one shared library that walks a record from its version to the current one. (2) Not forward-compatible:
  done only in an upgrade release (especially for production), never on the fly.
- **D2-Q1:** non-forward-compatible upgrades go through the same release script on dev too (run by hand), so it
  is tested before production.
- **D2-Q2:** while a non-forward-compatible upgrade is pending, NOTHING runs on the affected data: the work is
  kept on a queue and run after the upgrade is done.
- **D2-Q3:** all entities (the bibliography is the core of the system and the first user).

PLAN (D2):

1. **D2-1** declare every version change once: entity, from -> to, kind (forward / breaking), and for a forward
   step an optional transform (most need none). Today's bibliography steps 2.29 -> 2.30 -> 2.31 -> 2.32 are
   forward with no transform. Extends `src/schemas/schema_contract` (today one exact (from, to) upgrader per
   pair, no kind, and anything without one is processed "best effort" by `read_for_update`).
2. **D2-2** `bring_forward(record, entity)`: chain the steps, apply the forward ones in memory, validate against
   the current schema -> current / brought_forward / needs_release_upgrade / invalid.
3. **D2-3** the bibliography merge (then every merge/update path on `read_for_update`) uses it; brought-forward
   records are merged and written at the current version; an invalid record is kept out of the merge, left
   unchanged on S3 and alerted (one bad record never stops the corpus: D1-R1); structural repairs whose meaning
   is unambiguous (D1-R2: a single mention object -> a list, a numeric title -> text) are forward transforms;
   unparseable JSON is restored from its previous S3 version or quarantined, alerted, never skipped silently.
4. **D2-4** BUILT, NOT YET VALIDATED (2026-11-26, slice D: `scripts/schema_upgrade.py` plan / --apply / check,
   `schema_contract.release_upgrade`, `version_steps.UPGRADES`, `src/schemas/upgrade_state.py`, deploy_all.sh runs
   `check`; tested end to end on a faux test-only entity, `tests/test_schema_upgrade.py`; no real breaking step yet,
   so QA = the first real one: dry run, --apply, check, deploy). Original: release upgrade script for breaking steps: dry-run report first, S3 versioning as the backup,
   idempotent; a deploy check refuses code whose data still needs a breaking upgrade.
5. **D2-5** BUILT, NOT YET VALIDATED (2026-11-26, slice D: `pending_queue` cause `schema_upgrade` (RELEASE_HOLD,
   resumed by the release script via `resume_cause`), `ecs_entrypoint._preflight_schema_upgrade` stops every phase
   before work and alerts `phase.schema_upgrade_pending` with the command; fails closed). Original: the held work: a pending breaking upgrade holds the affected books on the existing book queue
   (`src/utils/pending_queue`, a new cause `schema_upgrade` beside funding / connectivity / failure / config),
   resumed when the release script finishes; the hold alerts once (both channels) with the command to run.
6. **D2-6** FIXED IN CODE, NOT YET VALIDATED (slice A `tests/test_version_steps.py`; slice D adds: every breaking step
   has its release upgrade). Original: a test fails when an entity's schema version is bumped without its D2-1 entry (extends the
   fingerprint test).
7. Separately (to-do): the write guard should still check field TYPES on older-version records (D1-R3).
   Also: retire `schema_contract.register_upgrade` / `_UPGRADES` / `read_for_update`'s best-effort path once
   their readers (file_lock._version_status, the people/places/equipment/dates/weather/groups extractors,
   batch_parallel, enrich_write) move to `bring_forward` (slice A built it, 2026-11-25).
   D1 itself (hold or continue on a merge failure/timeout) is decided after D2: with D2-3 a content problem no
   longer fails the merge, so what is left is an outage (S3 error, task killed).
8. **D2-7** PARTLY FIXED IN CODE, NOT YET VALIDATED (2026-11-25, slice C): the dedup auto-merge
   (`merge.load_for_merge`, a per-group handler in `ecs_entrypoint._auto_merge_group`) and the Dedup Review UI
   merge (`dedup_ui_handler._load_group_for_merge` -> 422) bring every record forward first; a wrongly shaped
   incoming mention list now warns `entity_records.mention_skipped`. STILL OPEN: the Phase 2 person merge
   (`people._merge_person`). QA: run a dedup on dev with one deliberately mis-shaped record and check the group
   stays in the report with a `schema.not_usable` line, and the other groups still merge.
   Original: every merge path uses `bring_forward` on both records before merging; a record that fails is kept out
   of that merge with an alert, the rest continues. Found 2026-11-25 (same wrong shapes, real records):
   - dedup auto-merge (`dedup.merge.merge_generic`, people / units / places / equipment) RAISES when the primary's
     `event_mentions` or `aliases` is not a list or a record file is a JSON list; `ecs_entrypoint ._auto_merge_entity_type` has no handler, so the dedup step stops partway (later entity types unmerged, the
     run timestamp not recorded): add a per-group handler too;
   - the Phase 2 person merge (`people._merge_person`) raises when the existing person's `event_mentions` is
     not a list (the chapter's extraction gets the error; not traced further);
   - the Dedup Review UI merge catches it (the reviewer gets a 500);
   - a wrongly shaped INCOMING `event_mentions` is skipped by `entity_records.merge_mentions`: the merge
     succeeds and that record's mentions are lost silently (alert instead).
     Already listed elsewhere: the manual merge scripts write raw JSON (Group 4 "Merge scripts"), the concurrent
     last-writer-wins writes (gap 28, the dates index), equipment find-or-create not locked across tasks.

#### Dedup review releases books one by one, not a whole-corpus run (owner 2026-11-25, D26) - BUILT 2026-11-30 (see PHASE3_DECISIONS.md)

Today, in serial mode: when duplicate detection (whole corpus, after each book's Phase 2) finds groups, the dedup
gate blocks and the book is NOT queued for Phase 3 (`ecs_entrypoint`, after `_phase3_gate_decision`); "Mark
complete" in the Dedup Review UI (`dedup_ui_handler._mark_complete`) publishes `dedup_complete`, and the trigger
(`trigger_handler._route_topics`) starts ONE Phase 3 task with no book: every book's data, every step, the per-book
provenance validation skipped ("no BOOK_NAME"). Plan:

1. **D26-1** a book stopped by the dedup gate goes on the Phase 3 queue (`pending_queue`), held with a new reason
   `dedup_review`.
2. **D26-2** "Mark complete" releases the `dedup_review` holds; each book runs as its own named Phase 3 run through
   the normal queue. Remove the unscoped launch from `_route_topics` (and the `dedup_gate_handler` path that relays
   it), keeping the trusted-topic check for the release message.
3. **D26-3** a dedup merge repoints the per-book manifests (`src/utils/book_manifest`, DynamoDB `manifest#...`):
   the merged-away file is replaced by the survivor in every book manifest that lists it. Today a book's scoped
   Phase 3 download (`_get_book_entity_files`) lists the deleted file (a `download.file_missing` error) and never
   gets the survivor. Cover the auto-merge, the Review UI merges and the bibliography merge.
   Tests: two books with a cross-book duplicate: review merges it, "Mark complete", each book runs once, each run sees
   the surviving record.

#### Per-book concurrency: one writer per shared record, then switch it on (owner 2026-11-25, D27)

After D26: (1) D27 - a write to a shared record (a person, unit, place, equipment or bibliography record that
several books mention) takes that record's lock across tasks, one writer at a time (today concurrent tasks are
last-writer-wins on S3: gap 28); (2) switch on the multi-doc mode that is built but off (per-book phase locks
`lock#<env>-wwii-<phase>#<book>`, the Step Functions dispatcher, `concurrency.multi_doc` / the `EnableConcurrency`
kill switch); (3) test with two books that share people: both run at once, every shared record has both books'
mentions, no write lost.

#### Phase 0: a book already submitted is held, not run again (owner 2026-11-25, D16)

A book that was already submitted is not processed a second time: the second copy is put on hold for the GUI
(deferred with the UI work) to decide, unless there is a technical reason to re-run it (an improved LLM is the
example). Today intake (`lambda_handlers/trigger_handler.py`) rejects the same work under a new title
(`duplicate`) and a renamed re-upload of an ingested document (`source-renamed`), and RE-PROCESSES a re-upload
under the same slug (the reject message even says "re-upload it as contentrepository/<slug>/... to re-process
it"). Change: every repeat submission (same slug, same work, same checksum) goes to a hold (a `needs-review/`
reason, alerted on both channels), and a re-run needs an explicit technical reason recorded with it (who, why,
which model) for provenance. Within Phase 3, tasks for different books may run concurrently; a write to a
shared record (a unit or place two books mention) takes that record's lock, one writer at a time (D27).

#### Merges: exact only; similar goes to human review (owner 2026-11-25, D3)

DECIDED: an automatic merge needs an EXACT match; a similar one goes to the Dedup Review UI to approve or deny
(extend the UI for it). **What "exact" means (D3-Q1, owner 2026-11-25; keep adding rules as cases come up):**

- exact: the same text ignoring letter case, whitespace and markdown emphasis (`*`, `_`, backticks);
- NOT exact (review): transliteration (Dönitz / Doenitz / Donitz), the canonical unit key (a written-out vs
  abbreviated unit name), any similarity ratio, any abbreviation or synonym ("mtg" / "meeting",
  "furnished" / "supplied");
- new rule log:
  - **R1 transliteration (owner 2026-11-25):** a transliteration match IS merged automatically, and the variant is
    added to the survivor's `aliases`, only when BOTH (a) the FULL name matches after transliteration (given name +
    surname: "Karl Dönitz" = "Karl Doenitz") and (b) nothing in the two records conflicts (nationality, rank,
    service, birth/death dates, unit; a missing fact is not a conflict). A surname-only match ("Dönitz" /
    "Doenitz") or any conflicting fact goes to the Dedup Review UI. Units, places, equipment: the same rule with
    their own facts (a unit's nationality and type, a place's country, equipment's nationality).
  - **R2 aliases (owner 2026-11-25):** an exact match against another record's `aliases` counts as exact; a variant
    is added to `aliases` only by an automatic merge allowed above or by a person's approval in the UI, never on
    its own (it would otherwise make the next run merge without review).

Measured on the `phase2-2026-11-17` bibliography (2,035 records -> 1,472): the same-footnote-text pass folded
555 groups (exact: keep); the near-title pass (`bibliography._fuzzy_collapse_groups`, ratio >= 0.85 + same
start + same identifiers) folded 8, at least 3 of them WRONG: "Seventh Army KTB" with "Seventh Army KTB
Anlagen" (the diary and its annexes), "Memo King and Marshall for President 10 Jul 42" with the same memo "C/S
file Bolero" (another file location: another NARA reference), "below ch III" twice (a cross-reference, not a
work).
PLAN:

1. **D3-1** FIXED IN CODE, NOT YET VALIDATED (2026-11-25, slice B: `bibliography._near_title_candidates` writes
   `output/review/bibliography_merge_review.json`; nothing is merged by similarity; identical normalized titles still
   merge, rule question (a)) bibliography: remove the near-title
   automatic merge; write those pairs to a review list instead.
2. **D3-2** Dedup Review UI: approve / deny a bibliography merge (UI work is deferred with the rest; until then
   the pairs stay separate records, nothing is lost).
3. **D3-3** BIBLIOGRAPHY: NOTHING TO REVIEW (checked 2026-11-25): dev S3 holds 2,035 bibliography records and no
   shards, so the full-corpus bibliography merge has never combined anything on dev. PEOPLE (owner question
   2026-11-25): the owner's Dedup Review UI merges DID happen, e.g. 2026-11-16 23:55 UTC `bernard montgomery.json`
   and `montgomery.json` were deleted and folded into `bernard l montgomery.json` (17 mentions); they left NO merge
   pointer because `dev-wwii-id-aliases` was created 2026-11-23, so the merged-away ids do not resolve (D5
   redirects, D26-3 manifests, old citations).
   C3 BUILT, NOT YET APPLIED (2026-11-26): `scripts/rebuild_merge_pointers.py` rebuilds them from the Review UI's
   own snapshots (`dedup/history/<ms>/`), not from S3 version history (old pre-Phase-0 deletions would be mistaken
   for merges; owner 2026-11-26). Dry run on dev: 237 UI merges 2026-11-16 23:40 - 2026-11-17 00:41 UTC -> 275
   pointers (people 126, units 81, places 53, equipment 15), each with exactly one survivor whose id is unchanged;
   0 for review; 1 snapshot of one record skipped. `--apply` (owner approval) stores them, source `rebuild-c3`.
   NOT COVERED: ECS auto-merges before 2026-11-23 (their backups stayed on the task, never in S3): loudly
   unrecoverable from evidence. The merged-away names are listed as `alias_candidates` in the report, not
   written (owner to decide; the pre-D3 merges were human-approved but some may be worth a second look).
   QA: after `--apply`, `id_aliases.resolve("people", <bernard montgomery id>)` gives the survivor's PersonID.
   Original: TO DO: rebuild pointers for pre-2026-11-23 merges from the S3
   version history (a deleted record's last version holds its id; the survivor is the record written at the same
   moment); and check why the survivor's `aliases` is empty (are the merged names kept elsewhere?). List the merges the
   near-title pass already made (`merged_from` + the `id_aliases` pointers) for review, so a wrong one can be split
   back.
4. **D3-4** FIXED IN CODE, NOT YET VALIDATED (2026-11-25, slice C: `src/dedup/exact_match.auto_merge_rule`, rules
   R1/R2; a bare Combat Command never merges on its name; the unit-key auto-merge is gone; every record brought
   forward first, one group's error never stops the dedup step; merges keep the merged-away names and aliases;
   the Review UI refuses (422) a merge with an unusable or unreadable record and keeps the group, instead of
   dropping it from the report, and a merge cut short by the Lambda time limit returns 202 `partial` (group kept,
   the page keeps the action queued), as does a merged record whose pointer or delete failed; a people merge
   with any unusable record changes nothing (422); a person needs a 2+ word name or alias to match; every PAIR in a
   group must match; members already merged away are dropped from the report group, and after a partial merge or
   an error the group keeps only the records still on disk; `tests/test_dedup_merge_safety.py`, `tests/test_group_auto_merge.py`) dedup auto-merge
   (`ecs_entrypoint._auto_merge_entity_type`): merge only names that are exact by the rule above; a
   transliteration-only match or a unit-key match stays in the duplicate report for the UI.
   QA: the `phase2-2026-11-17` duplicate reports are empty (resolved before the snapshot), so compare old vs new
   auto-merge decisions on the next dedup run; expect unit-key matches ("9th Division" / "Ninth Infantry
   Division") and surname-only transliterations to move to the UI.
5. **Rule questions found while building slice B (for the rule log; owner to decide):** (a) the bibliography
   record key (`_match_keys` -> `_document_key`, used for the record's file name, so two Phase 2 writes of it
   share one record) drops punctuation and, for a journal / KTB / diary, the entry date ("116th Inf S-3 Jnl, 6
   Jun 44" and "..., 7 Jun 44" are one record with a mention per date, by the earlier "one record, many
   citations" rule) - beyond case/whitespace/markdown: keep as an exact rule? (b) `bibliography._find_match`
   (title similarity, then archive ref, then author alone) has no production caller, only tests: delete it?
6. Slice B left: a record that is not readable JSON is alerted and left out, not restored automatically from
   its previous S3 version (the alert says to restore it; the bucket is versioned).
7. **Slice B was committed WITHOUT its checks (owner 2026-11-25: the agent lost command access; "slice B can
   be committed", test in Phase 3 QA).** Phase 3 QA must cover, before this is relied on:
   - run `tests/test_bibliography_reconcile_safety.py`, `tests/test_bibliography_document_identity.py`,
     `tests/test_bibliography_combine.py`, `tests/unit/test_bibliography_match.py`, `tests/test_version_steps.py`,
     `tests/test_entity_record_files.py`; fix any failure;
   - run `scripts/gate.sh` (expect black / radon / basedpyright fixes in `src/extraction/bibliography.py` and the
     new test file) and get the code and security reviews;
   - dry run DONE 2026-11-25 on a copy of the `phase2-2026-11-17` bibliography: 559 merged (555 same footnote + 4
     identical normalized titles), 0 held, 15 s, 8 near-title pairs listed in `output/review/bibliography_merge_review.json`
     (incl. "Seventh Army KTB" / "... KTB Anlagen" and "VII Corps G-3 Journal" / "V Corps G-3 Journal", two
     different corps the old pass would have merged); the targeted tests above passed (133);
   - force each held case once: a truncated JSON file, a record of the wrong shape (string `mentions`, numeric
     `title`), a citation whose merge raises: each alerted (`bib.record_unreadable`, `schema.not_usable`,
     `bib.group_merge_failed`, `reconcile.records_held`), left unchanged on S3, the rest merged;
   - confirm `output/review/bibliography_merge_review.json` reaches S3 with the output sync and is rebuilt each run
     (it is outside the entity dir, so no record reader sees it);
   - Phase 2's per-task reconcile (`phase2_extract._run_core_extraction`) still runs and writes its shards;
   - security review points: the alert fields carry S3-key-derived file names (log injection), and the
     near-title candidate search is O(n^2) over ~2,000 groups (time it).

#### Resilience tasks added 2026-11-18 (owner: "deferred yes, dropped never")

Owner rule: no outage loses a book. After Grok funds, an AZ or AWS networking come back, the work
continues from where it stopped. Order: 1.2b, 1.1b, 1.2c, 1.2e, 1.2d, 1.2f, 1.1c.

- **1.2b - defer, never drop.** Past the attempt cap `pending_queue.claim_attempt` deletes the
  `pending#enrich#<book>` row (task 1.2), so the book is never picked up again. Instead keep the row
  as `deferred` with its cause: `funding` and `connectivity` use no attempt and resume automatically
  when their check passes; `failure` stays capped at `queue.phase3_max_attempts` and resumes with
  `scripts/resume_book.sh <book>` (or all deferred books). Preflight aborts do not count as attempts
  (owner decision 4(b)). The reconcile launches nothing while a funding or connectivity check fails.
- **1.2b follow-ups (from review, 2026-11-18):**

  - DONE (1.2e) - repeated auto-resume is capped: `connectivity` deferrals are counted
    (`connectivity_stops`); past `queue.max_connectivity_deferrals` (24) the book is held
    `failure`; `resume_book.py` resets the count. `funding` is not capped (it stops before spend).
  - DONE (2026-11-19) - a held (`failure`/`config`) book is re-announced once a day
    (`queue.held_reminder`, through `src/utils/alert_window`, the window the credit-hold alert now
    shares).
  - DONE (2026-11-19) - runnable books go never-deferred first, then the oldest `deferred_at`
    (was alphabetical), so a book that keeps renewing the hold goes last.
  - DONE (2026-11-19, `ecs_entrypoint._attempt_counts`) - an ordinary failure, then an outside
    SIGTERM in the same task, gave that attempt back; a failed phase now consumes its claim (and
    marks the task `claimed=False`, so the trigger gives nothing back either).
- **1.2c - the NAT does not fail over.** A NAT gateway is zonal by default; `nat_manager` always
  creates it in `PUBLIC_SUBNET_ID` (PublicSubnet1, `lambda_handlers/nat_manager.py:528`) and both
  private subnets route through it. If that AZ fails, both AZs lose egress and the re-create fails in
  the same subnet. Owner decision (a), 2026-11-18: keep ONE zonal NAT ($0.045/h) and fail over to
  PublicSubnet2; a regional NAT bills per AZ (~$0.09/h for our 2 AZs, VPC pricing page) for a rare
  event. Built in 1.2c: a subnet is marked bad (60 min) when its NAT cannot be created, fails,
  stays pending or never becomes available, or when a task finds no internet through a "ready" NAT
  (two probe hosts; one failover request per task, at most one failover per 10 min); the failover
  is alerted; the primary is used again for the next NAT created after the window (a running NAT
  is not moved back). Only AZ-attributable create errors mark a subnet bad; any other error, or no
  NAT in any AZ, alerts "Networking FAILED". Accepted risk: a task whose own egress is broken can
  trigger one failover (both probe hosts unreachable), at most once per 10 minutes.
- **1.2d - the resume point.** Phase 3 skips already-enriched records, but work since the last S3
  sync (`SYNC_INTERVAL` 120 s) is redone, and `_reset_openserp_searched` runs at every Phase 3 start,
  clearing "searched" on every person/equipment record with no images and no awards, so each resume
  repeats those searches. That reset cannot tell three outcomes apart; owner rules (2026-11-18):

  1. OpenSERP found nothing: log it for later review (entity ID, query), mark searched, move on.
  2. Grok rejected every candidate: log it with the Grok prompt, the candidates, the verdicts, model
     and RequestID (the prompt may need revising), mark searched, move on.
  3. Grok failed: handled by the shared Grok client library and resubmitted; never treated as a NO.
     Then delete `_reset_openserp_searched`; the existing 90-day re-search gate stays. Also check every
     other step's skip logic; test that a run killed midway resumes with no repeated Grok or OpenSERP
     work. Review log: JSONL in S3 (one prefix per book), written through the shared S3 writers.
- **1.2d built (2026-11-18):** each OpenSERP entity search is traced (queries: results / empty
  / error; Grok verdicts with prompt and model); `search_outcome` decides: empty / excluded /
  rejected -> appended to `output/review/openserp_misses/<book>/<date>-<task>.jsonl` (synced to
  S3) and marked searched; OpenSERP unavailable (a query errored) -> NOT marked;
  `_reset_openserp_searched` deleted; people are searched and written one at a time. Phase 3
  resume inventory of the other steps (review 2026-11-18) - fix in each step's group:

  - DONE (2026-11-20, owner: "record empty responses for archive.org, gutenberg, Amazon")
    bibliography_resolve re-asked archive.org / Gutendex the same question every run: every
    candidate search, the archive.org metadata fetch and the OpenSERP Gutenberg search now go
    through `search_cache.cached_answer`, which records the answer - an EMPTY one too - for
    `supplemental_material.search_cache_days` (90) across runs and tasks; an answer given while
    the source was down is never recorded; the older archive.org single-result search keeps
    empty answers for the same window. OpenSERP (a scraped engine: an empty 200 may be
    throttling) uses `openserp_cache_days` (14); archive.org metadata (a fresh upload may still
    gain files) 7 days. AMAZON: no Amazon source
    exists in the code - the same helper is ready for it (see the open question to the owner);
    ~~a NARA exception cached as a permanent miss~~ (DONE 2026-11-20); `review_queue.json` written only at the end (`:2435`);
    DONE (2026-11-20) `max_items` counted skipped records (it now counts records worked on) and
    `review_queue.json` was written only at the end (now as it grows);
  - claim-before-write (lost forever on a kill): in_doc_map_links (`map_link_source.py:219`, ties
    to 1.6), intra_corpus_links (`intra_corpus.py:212`), ~~openserp_external_maps `mark_searched`
    before processing~~ (DONE 2026-11-20);
  - DONE (2026-11-20) failures stored as terminal: hill geocode Grok exception and an
    unparseable geocode reply (both now retriable, `ask_geocode`), a transient page fetch
    (RETRY_LATER 1 h); a NARA exception is no longer negative-cached and a NARA 429/5xx or
    network error is an outage (`backend_down`, never queued as "not found online");
  - DONE (2026-11-20) disk-only state lost with the task: Nominatim answers and the OpenSERP
    map-search history now also live in the shared search cache (an outage is never stored); a
    map search is marked only after its results (`openserp_maps`). In-doc maps written to
    `contentrepository/`: moot, recycling maps is stopped (owner 2026-11-17, Group 8);
  - DONE (2026-11-20) link_asset_review queued a duplicate PENDING item on every re-run: each
    link of a source section now has a deterministic fetch_event_id recorded once
    (`record_fetch_event(once_key=...)`, a conditional put: a reviewed item is never reset);
  - DONE (2026-11-20) maps `index.json` is saved after each document.
  - DONE (2026-11-20) the OpenSERP SQS worker is traced like the directory driver: misses go to
    `review/openserp_misses/<book>/` in S3, and an entity whose searches only errored is no
    longer marked searched (it was) - it is sent again fresh;
  - DONE (2026-11-20) an entity whose queries always error is counted per run in the search
    cache and, at 5 runs, logged `openserp.entity_never_searched` (still retried).
- **1.2e - OpenSERP verification bypasses the shared Grok library** (found 2026-11-18). `GrokClient`
  (`src/grok_client.py`) already retries transport errors (`_call_api`: 5 tries, exponential backoff
  on HTTPError/ConnectionError) and repairs or re-asks a malformed JSON answer (`extract_json`). The
  OpenSERP verifiers call raw `chat_completion` and parse the text themselves
  (`src/enrichment/openserp_enrichment.py` `_verify_result`, `_verify_results_batch`,
  `_parse_batch_verdicts`):

  - a reply that does not start with "YES" becomes NO and is **cached for 90 days**, so a malformed
    reply is a permanent-looking rejection, never resubmitted;
  - in the batch path an unparseable reply gives `[]`, every result becomes NO, and each NO is
    **cached** (the comment says fail-closed and "not cached", but only the exception path skips it);
    the raw malformed reply is also cached by the client under `openserp_verify_batch`;
  - after the client's retries are spent, the error is a NO, and the record is still marked searched
    (`openserp_enrichment.py:1496`), so only the start-of-run reset retries it.
    Fix (DRY): verify through `extract_json` (JSON verdict array: repair, re-ask), cache only real
    verdicts, never cache or mark searched on a failure; a Grok outage follows D8 (retry, then stop
    with an alert) and defers the book `connectivity` (1.2b). Belongs with Group 2 batching of these
    calls. Check the other Phase 3 callers of raw `chat_completion` for the same pattern.
    **Built (2026-11-18):** the shared client now stops the run when its retries are used up on an
    outage (`grok_models.GrokUnreachable`: network, timeout, 5xx, 429) or xAI refuses for credit
    (`GrokFundsExhausted`); both are run-stopping like a missing model, `stop_cause.run_main` maps
    them to exit 81/80 in phase2/phase3, and the wrapper defers the book (1.2b). This fixes the
    outage case for EVERY Grok caller at once. The OpenSERP verifiers use `extract_json` and raise
    `VerifyFailed` on no usable verdict (not cached, entity left unsearched). Optional requests
    (book_metadata) catch the stop and go on; a transient stop expires after 5 min in long-lived
    processes. Still to do, per step group: the other Phase 3 raw `chat_completion` callers parse
    text themselves - check each for a malformed answer being taken as an answer. DONE
    (2026-11-20): one-word verdicts go through `src/utils/grok_choice.ask_choice` (first word must
    be a choice; otherwise the cached reply is evicted - `GrokClient.evict_completion` - and asked
    once more, then the caller's safe default) in image_place_link, link_relevancy, fetch_review
    (exclude scope), title_memberships and the four bibliography verifies (`_ask_yes`); the three
    Grok geocoders share `places_grok_geocode.ask_geocode` (a Grok error is transient, an
    unreadable reply is evicted, re-asked, then left retriable - never `geocode_not_found`, and
    not counted as a geocoder outage). Cache keys are unchanged (no answers re-paid). Was:
    `extraction/image_place_link.py:82`, `extraction/link_relevancy.py:82`,
    `enrichment/fetch_review.py:253`, `enrichment/hill_geocode.py:124`,
    `enrichment/places_grok_geocode.py:529`, `enrichment/situational_geocode.py:338`,
    `enrichment/bibliography_resolver.py:1114,1900,1942,2014`, `extraction/title_memberships.py:238`.
    The OpenSERP SQS worker keeps the message and pauses 5 min on a Grok stop. Mid-run only a 402
    stops for funding (a 403 that merely says "credit" is an ordinary error); funding deferrals are
    capped too (`queue.max_funding_deferrals`, 72). Left for 1.2f (review findings):
  - DONE (2026-11-20) the client's wall-clock deadline raises `requests.Timeout` (shared retries,
    then `GrokUnreachable`); it also really returns at the deadline now (the old `with` pool
    waited for the hung thread on exit). Accepted cost (LOW): a request abandoned at the deadline
    may still be billed, and the retry re-posts it (at most 5 posts; the deadline fires only
    for a connection that trickles past the 600 s read timeout);
  - DONE (owner 2026-11-20: "batches must use shared outage") every xAI Batch API call (upload,
    create, poll, retrieve, the poller's status check) goes through `batch_api.xai_request`: a
    network error / timeout / 429 / 5xx is retried (5 tries; 2 in the poller), then the run stops
    as `GrokUnreachable` (402: `GrokFundsExhausted`); a batch already submitted is kept for the
    poller (its in_task job and credit reservation stay), never marked failed; the poller keeps
    a batch `pending` while xAI is away (no process-wide stop in the Lambda; the rest of that poll
    cycle waits). Creating a batch is never retried after it may have reached xAI (no second
    billed batch; `batch.create_uncertain` says to check the console); an outage after the submit
    hands the batch to the poller (BatchPending); an in-task poll rides out ~4 min of errors.
    Alert notes now keep their spaces (`observe._safe_note`, 500 chars) so commands and S3 keys
    can be pasted; Slack markup in alert text is escaped (`slack_formatter`). Phase 2 stops are
    still told to re-trigger (no Phase 2 deferral);
  - DONE (owner 2026-11-20) Phase 0 and Lambda callers: the markdown repair is optional (a Grok
    stop sends the document to human review); the translation is required - phase0_convert /
    phase0_ocr_crosscheck / phase0_video exit 81/80 (`stop_cause.run_main`) and the alert names
    the upload to repeat (or the OCR re-drive); the OCR merge Lambda frees its claim and alerts
    `ocr_merge.grok_unavailable` with the re-drive command.
- **1.2f - every external service is resumable** (owner 2026-11-18). Grok, NOAA weather,
  geocoding (Nominatim), archive.org, NARA, OpenSERP, HyperWar and any other fetch can fail at the
  service or the network level. For each: one shared retry policy (`src/utils/failure_taxonomy`
  causes: transient -> retry with backoff), then stop with `src/utils/stop_cause.EXIT_CONNECTIVITY`
  (1.2b defers the book, no attempt used, resumes automatically) instead of stamping records as
  done or skipping silently; on resume the step continues from the first record not finished. Grok
  batches: an in-flight batch is adopted on resume; a failed or expired batch is resubmitted whole,
  a partly failed one only for its failed requests (`Policy.RESUBMIT_BOUNDED` / `RECOVER_SUBSET`,
  already defined, check they are wired). Inventory every Phase 3 caller of an external service
  first (OBSERV per service: `<service>.unavailable`), then fix each through the shared libraries;
  D8, D8b, D8c and D8d are cases of this rule.
  **AWS services too** (owner 2026-11-18): SNS, SQS, S3, DynamoDB, Lambda, Secrets Manager, and
  ECS/EC2 failing to launch a task (RunTask capacity or API errors; Spot capacity). Same rule:
  bounded retry through one shared helper, then leave the work queued (never lost) and alert; on
  recovery continue from the first unfinished record. Known cases to check: a failed `RunTask`
  keeps the queue row (task 1.2, verify every launcher); an S3 write that fails must not mark the
  record done (ties to 1.6); an undeliverable SNS alert must still leave a record (1.1b); an SQS
  message that fails processing must return to the queue, not be deleted.
  **Spot** (owner 2026-11-18): a Spot task can be reclaimed at any time (SIGTERM, ~2 min warning,
  or killed). Today that counts as a Phase 3 attempt, so repeated reclaims push a book to the
  `failure` cap. In 1.1b the trigger Lambda reads the STOPPED event's `stopCode`; for
  `SpotInterruption` it gives the attempt back (`pending_queue.give_back`), so only real failures
  count. Work since the last S3 sync (120 s) is the only loss; 1.2d makes the resume skip the rest.
- **1.2f slice 1 built (2026-11-18):** OpenSERP down at start (cannot be started) or failing
  mid-run (5 consecutive failed searches) stops Phase 3 (D8c: `grok_models.ServiceUnreachable`,
  exit 81, book deferred connectivity); a transient page fetch is no longer a 90-day REJECT;
  archive.org not answering is not cached as NOT_FOUND; a Nominatim outage is never replaced by
  an LLM-guessed coordinate and 5 transient places in a row stop geocoding for the run with an
  alert (D8d). Remaining, from the 2026-11-18 inventory:

  - DONE (owner 2026-11-18) - a step that raised no longer finishes the book: Phase 3 exits 82
    (`stop_cause.EXIT_STEP_FAILED`, an ordinary counted failure: the book stays queued and is
    retried, attempt-capped, saved work kept) or 83 when the cause was data corruption
    (`EXIT_DATA_CORRUPT`: loud `phase.data_corrupt` alert, book held `failure` until resumed).
    Definitions: run stop = a required service down (deferred); step failure = the step raised;
    record failure = one record left unmarked, retried next run, does not block the book.
    Corruption is ONLY `stop_cause.RecordCorrupt` (in the error or its cause chain), raised by
    `entity_records.read_record` for the book's own stored records; a parse/schema error on a
    service answer (HTML error page, Grok reply, write guard) is a step failure (82), so
    untrusted content can never hold a book. A held book's corpus stays unrepaired until resumed.
    DONE (1.2f slice 2, 2026-11-18): every Phase 3 record loader (`places_geo._load_place`,
    `noaa_weather`, openserp `_iter`/people/equipment, `groups_wikipedia`, `equipment_wikipedia`,
    `equipment_images`, `places_grok_geocode`, `bibliography_resolver`, `_load_parsed_docs`) now
    reads through `entity_records.load_record`: a corrupt record (not text, not JSON, not an
    object) raises a loud `record.corrupt` alert naming the file, is skipped so the step goes on
    with its other records, and Phase 3 exits 83 at the end (book held; `.phase_results.json`
    `corrupt_records` names the files in the hold alert). A missing file is an OBSERV warning,
    not corruption. Follow-ups DONE (2026-11-19): a step failure keeps its steps on the queue
    row (`last_failed_steps`, cleared by the next allowed start), the attempt-cap hold alert and
    `resume_book.py list` name them, and the failure notice says "attempt n of cap" or, on the
    final retry, "LAST attempt ... held at next start" with the resume command.
  - PART 2 (owner rule 2026-11-18), in each step's group: catch errors PER RECORD so one bad
    record does not stop the step and block every record after it. A record that fails on DATA
    CORRUPTION (unparseable / schema-invalid): error out loudly (alert, set aside for review).
    Any other record failure: leave it unmarked and queued for retry. Use
    `entity_records.read_record` / `stop_cause.is_data_corruption` (DRY). Steps that mark a record done before the work (see
    the 1.2d inventory) must be fixed in the same change.
  - DONE (1.2f slice 3, 2026-11-18, `src/utils/service_outage`): one shared way to report an
    outage. The bibliography search sources (Gutendex, archive.org search/candidates/metadata,
    OpenSERP book and Gutenberg searches) report 429/5xx/no answer as an outage, so a citation
    searched during one is `backend_down` (retried next run, never queued as "not found online");
    a missing NARA key (D8b) is the same for NARA citations and the wrapper alerts
    `nara.key_unavailable` in Phase 3. DynamoDB: URL-registry claims/finalize and the search
    cache count failures; 10 in a row stop the run (exit 81, deferred). Image hosts: a 429/5xx
    or no answer no longer uses an image's vision attempts (`host_unavailable`). S3: the wrapper
    client retries (adaptive, 10 attempts); a failed background upload no longer stops the pass;
    5 failing passes alert `s3.sync_failing` once, and the watchdog does not kill a task whose
    only "stall" is S3; a merged-away record left in S3 is alerted with the `aws s3 rm` command.
    Review hardening: 403/408 from a search host is an outage; an outage-affected citation is not
    reused for a duplicate; image hosts: only a timeout or 429/5xx is an outage (refused/TLS/DNS
    is a dead link), and after 5 such runs the image goes to needs_review (images schema 2.29
    `host_unavailable_runs`); the S3 watchdog bypass ends after the watchdog window; the
    merged-delete alert points to a key manifest (`manifests/merged_delete_left/<task>.json`),
    never a pasteable command. DONE (2026-11-20): the emergency (SIGTERM) sync is retried once
    when it fails fast (`_emergency_sync`); a citation whose search sources were down in
    `BACKEND_DOWN_RUN_CAP` (5) runs in a row is also queued for a human with the reason (count in
    the search cache, 30-day TTL; it keeps being retried). DONE (owner 2026-11-20): `watch()` follows
    work into a thread pool through `service_outage.OutagePool` / `carry` (only the watch scope is
    carried, so cache scoping in existing pools is unchanged).
  - DONE (2026-11-20) `url_hygiene._pinned_get` has the shared retry (429/502/503/504, or a
    network error that failed in under 10 s; not a stall or a TLS failure; 3 tries, Retry-After or
    2 s/4 s, capped 30 s); the local loops in `source_retrieval` and `wayback` were removed (DRY);
    `url_fetch` keeps ONE try (`_pinned_get_once`) because it falls back to Wayback itself;
  - NOAA: moved to its own task, 1.2g (owner 2026-11-18).
  - DONE (2026-11-20) a walled / rate-limited page with no archive is cached `RETRY_LATER` for
    1 h (`openserp_enrichment.RETRY_LATER_HOURS`): not re-fetched or Grok-verified again by other
    entities meanwhile, never REJECT;
  - DONE (2026-11-20) `lambda_handlers/phase3_handler.py` deleted (not deployed, no caller);
  - DONE (2026-11-20, AWS cases): every RunTask launcher checked - the trigger releases its lock
    and re-raises (Phase 3 rows stay; SQS batches redeliver), the batch poller releases its
    retrieve claim, ocr_merge alerts with the re-drive; the trigger queue's visibility timeout
    was 300 s under a 900 s Lambda (now 1800 s) and had no redrive (a failing batch retried
    silently 14 days; now 5 receives -> the alarmed trigger DLQ); the OpenSERP worker re-sends a
    message stopped by a Grok/OpenSERP outage as a fresh delayed message (15 min; at most 96 times,
    24 h, then ordinary counted retries), so an outage no longer pushes the queue into its DLQ. DONE (2026-11-20): the trigger queue reports per-record
    failures (`ReportBatchItemFailures`; a failed batch is retried record by record, only the
    failing ones go back);
  - ACCEPTED (owner 2026-11-18): each start-time OpenSERP stop still brings NAT up and waits up
    to 12 min for OpenSERP before stopping (bounded by the connectivity cap, 24).
- **1.2g - troubleshoot NOAA weather** (owner 2026-11-18, its own task). NOAA 429 sleeps 60 s per
  file and goes on (`noaa_weather.py:~81`); find why NOAA rate-limits or fails, then make it
  resumable like the other services (service_outage, no record stamped on an outage, the step
  continues where it stopped).
- **1.1c - Grok balance thresholds.** DONE (2026-11-18, `src/utils/grok_balance`). The live
  balance is `/postpaid/invoice/preview` credit minus this month's use, NOT `/prepaid/balance`'s
  `total` (a ledger that posts each month's spend on the 11th of the next month: 2026-11-18 ledger
  $192.59, console $62.31). Team ID from the inference key (`GET /v1/api-key`); management key in
  `<env>-wwii-pipeline/xai-management-key` (ECSTaskRole only; Lambda and deploy roles denied).
  Phase 2/3 start: under `api.grok.credit_floor_usd` ($50) stop, alert `phase.grok_credits_low`,
  defer `funding`; unreadable: stop (`config` held / `connectivity` auto-resumes), never guess.
  During the run: every `balance_check_minutes` (15), at or under `credit_warn_usd` ($60) an
  hourly `grok.credits_low` warning, and under the floor the phase stops its Grok work (changed
  2026-12-10; was `credit_alert_usd` $10 / `grok.credits_critical`, the run went on). Owner 2026-11-18: a Phase 0 import whose title-page
  Grok request is on is gated too (deal with it earlier); `api.grok.balance_check: false` switches
  the check off for other deployments (open source); auto top-up is the operator's call.
  `phase0_ingest`'s translation pass has no NAT, so it is not gated. Follow-ups: DONE
  (2026-11-19) the older preflight stops (`grok_credits_depleted`, `grok_key_invalid`, model
  unavailable, Grok unreachable) free the lock and NAT lease at once (`_exit_before_work`, D10);
  DONE (1.1e) a funding retry no longer starts a task and NAT just to read the balance: the
  trigger checks it before the launch and leaves the book queued.
  The balance formula is verified on one answer (2026-11-18); re-check it around the 11th, when
  the month's spend posts to the ledger.
- **1.1e - hold Grok launches while credit is low.** DONE (owner 2026-11-18,
  `src/utils/credit_hold`, `lambda_handlers/credit_check.py`). The trigger Lambda (outside the VPC,
  no NAT) asks the `<env>-wwii-credit-check` Lambda (the only Lambda allowed the management key;
  answer cached 5 min as `credit#balance`) before a Phase 2/3 or Phase 0 import launch. Under the
  floor nothing launches: a Phase 2/3 book stays on its queue (strict write: a failed write
  launches instead), a Phase 0 import becomes an entry of the `credit#holds` item (one id per
  launch, so a redelivered event is one hold), replayed by the hourly check once credit is back
  (claimed, removed only after the launch; a stale claim is retried, so a crash never loses it).
  Only allow-listed holds replay (Phase 0 task defs, CONVERT_KEY/VIDEO_KEY under
  `contentrepository/`); ECSTaskRole is denied writes to the gate's items. One
  `credit.launches_held` alert per 6 h. Unreadable here: launch, the task's preflight decides.
  Follow-ups DONE (owner 2026-11-18, same task): the dispatcher's `enumerate_pending` leaves Phase
  2/3 docs READY while credit is low (Phase 1 still dispatched); the batch poller's direct submit
  invoke starts no task and replies `held` with what to do; unscoped Phase 2/3 runs (manual,
  dedup-complete) are credit holds too (a held `EXPECTED_COUNT` replays only while
  `ALLOW_MANUAL_EXPECTED_COUNT` is on); each task def replays only its own env; holds are spread
  over 16 items (`credit#holds#0..15`, far below 400 KB each); one failing hold no longer stops the
  others; any gate error launches; `.`/`..`/`unknown` holds are rejected; the OCR controller and
  dispatcher roles are denied writes to the gate's items; a snapshot restore keeps holds and the
  balance; the credit-check cache warning names what to check. Left: the deploy role can replace
  the credit-check code (CI trust boundary); no reserved concurrency (fails on accounts with a
  low concurrency quota).

#### Task 1.1 follow-ups (found in review, 2026-11-18)

- **DONE (2026-11-19) MED - an alert from a task that has no network path is lost.** A stop alert
  the task cannot deliver is left on its stop marker (`unsent_event` / `unsent_note`, through the
  DynamoDB gateway endpoint) and the trigger relays it as `phase.task_alert_relayed` when ECS
  reports the stop (1.1b's unreported-stop path covered SIGKILL; this keeps the task's own text). When NAT never becomes ready the
  task has no route to SNS (nat-manager creates interface endpoints for ecr, logs, secretsmanager,
  ecs, ec2, lambda and scheduler, not sns), so the `phase.nat_not_ready` alert most likely never
  arrives; the task logs `OBSERV phase.alert_undeliverable reason=no_nat` as the record. The ECS
  task-failure rule (`cloudformation/compute.yaml:735`) only sends `check_locks`. Fix (DRY): have the
  trigger Lambda, on that STOPPED/non-zero event, publish one alert through the same phase2-complete
  path when the task did not report its own stop (e.g. a `phase.stop_alerted` marker it writes to
  DynamoDB, which the gateway endpoint reaches without NAT). This also covers a SIGKILL'd task.
- **1.1b scope additions (owner 2026-11-18):**
  - Fix the SIGTERM alert text: a Spot-stopped book is relaunched at once by the
    `dev-wwii-spot-recovery` rule (`trigger_handler._handle_task_stopped_event`), not by the
    hourly reconcile. Reuse that path (DRY) for the stop marker and for giving back an attempt when
    a task is killed outright (`stopCode`, SIGKILL).
  - Spot is never benign: the alert carries the book's reclaim count and the next launch (rung).
  - **Fargate Spot price ladder.** Goal: finish the work at the lowest price available at that
    moment; NEVER above the on-demand hourly price of the original task size (critical). On each
    reclaim of a book, relaunch on Fargate Spot at double the vCPU and memory, while the Spot
    hourly price of that size stays at or below the original size's on-demand price; when the next
    rung would exceed it, launch ON-DEMAND at the ORIGINAL size. Per-launch `cpu`/`memory`
    overrides on RunTask (no new task definitions); the rung is stored on the book's queue row; a
    success resets it. Phase 3 example (0.5 vCPU / 1 GB, on-demand ~$0.025/h): Spot 0.5/1 ->
    Spot 1/2 -> on-demand 0.5/1. Prices: the AWS Price List API has Fargate ON-DEMAND rates
    (`USE1-Fargate-vCPU-Hours:perCPU` $0.04048, `USE1-Fargate-GB-Hours` $0.004445, checked
    2026-11-18) but NO Fargate Spot rates. Owner choice (b): the Spot rate actually charged, from
    Cost Explorer (cost / usage of the `SpotUsage-Fargate-*` usage types over 7 days; 2026-11-04..18
    gave $0.014542/vCPU-h and $0.001597/GB-h), refreshed daily ($0.01 a request).
- **1.1b follow-ups (from review, 2026-11-18):**
  - DONE (2026-11-19) - a failed report keeps its facts and is listed in `stopevt#failed` (one
    item, no scan); the next scheduled check (15 min) re-sends it
    (`trigger_handler._sweep_failed_stop_reports`; the invocation no longer fails for it);
    the trigger has a DLQ (`<env>-wwii-trigger-dlq`, alarmed when not empty) and its error alarm
    fires on 1 error. Left (LOW, from review): a FIRST report whose Lambda is hard-killed
    mid-report leaves a `started` row with no facts and is not listed (store the facts and list
    the id at claim); a Spot-reclaimed task's own undelivered alert is not relayed (the reclaim
    alert goes out instead). Was: MED - a stop alert that SNS never accepts is lost after Lambda's 2 async retries: the trigger
    Lambda has no DLQ / on-failure destination, the `stopevt#<task>` row stays `failed` and is
    never swept, and `wwii-trigger-errors` (`cloudformation/events.yaml`) alarms only at 3 errors
    in 5 minutes - through SNS too. Add an on-failure destination (SQS) and a sweep that
    re-reports `failed` rows; alarm on 1 error.
  - DONE (2026-11-19, `iam.yaml` `NoLaunchStateWrites` / `NoSpotLadderClimb`) - ECSTaskRole may
    not write `price#fargate#` or `stopevt#` rows, and may only delete (reset) `spot#` rows.
  - LOW - Spot rates are historical (highest daily rate actually charged in 7 days); a Spot price
    rise since the last Spot day is not seen. Documented; `spot_ladder.max_fraction_of_on_demand`
    is the margin if wanted.
- **DONE (2026-11-20, code + CloudFormation; not deployed) 1.1d - EC2 Spot price ladder for the
  GPU OCR (AWS Batch)** (owner 2026-11-18, its own task). Same rule per instance type: on reclaim,
  move up the instance types while the live Spot price (`describe_spot_price_history`) stays at or
  below the original type's on-demand price (Price List API); then the on-demand queue at the
  original type. Owner steering 2026-11-20: the instance classes are not fixed; any type that can
  handle the workload will do, and the cap is the hourly price of the ORIGINAL on-demand type.
  - Design (`src/utils/gpu_ladder.py`, `lambda_handlers/ocr_spot_controller.py`, `ocr.yaml`): AWS
    Batch is told a queue, never an instance type, so each rung has its own Spot compute
    environment + queue: `<env>-wwii-chandra-gpu` (rung 0 = the original type), `-gpu-r1..r3`, then
    `-gpu-ondemand` (original type only). Rung types are the CloudFormation parameters
    `GpuRung0Type..GpuRung3Type` (defaults g5.xlarge, g6.xlarge, g5.2xlarge, g6.2xlarge), passed to the
    controller as `OCR_GPU_LADDER`. A rung is used only if `describe_instance_types` says it can run
    the job (1 GPU with >= 22000 MiB, 4 vCPU, 15000 MiB) and its live Spot price (highest of the
    latest price per AZ of the private subnets) is at or under the original on-demand price
    (`OCR_MAX_FRACTION`, default and maximum 1.0). An over-limit rung is skipped, not the end of the
    ladder (families are not monotone in price). Unreadable prices, or no rung left, mean on-demand.
  - Reclaim: with the controller deployed the job definition does not retry `Host EC2*` on the same
    queue (`EvaluateOnExit`), other failures keep 2 attempts. An EventBridge rule on Batch FAILED
    events moves the job at once; the hourly run sweeps the last 12 h as a backstop. The rung is the
    queue the job ran on, so no ladder state is stored; `ocrctl#<job>` claims make each move happen
    once (the claim remembers every job it moved, so the hourly sweep never moves an old job again).
    Only a move to on-demand alerts (it costs more; the alert says what to check); a Spot-to-Spot
    move is logged. A RUNNABLE job whose rung's live Spot price rose over the limit moves at once.
  - The merge rule (`events.yaml` `OcrJobSucceededRule`) matches the queues by prefix, and
    `nat_manager` / the trigger's in-flight checks cover every rung.
  - Residual: the cap is checked when a job is moved and while it waits RUNNABLE; a RUNNING job is
    never killed for a later price rise. Batch's own ceiling for a rung is its type's on-demand price
    (`SpotBidPercent`), so a larger type (g5.2xlarge) could in theory run above the original's price.
    Each of the four Spot compute environments has its own `MaxvCpus`, so the Spot ceiling is the sum.
  - Owner 2026-11-20: the default ladder (g5.xlarge original, g6.xlarge, g5.2xlarge, g6.2xlarge) is
    good enough for now; replacing the v5 compute environments and queues on deploy is approved.
    The Group 1 test cycle is NOT yet approved (deploy + Phase 3 run wait for the owner).
  - OPEN: unverified against a live Batch (needs the deploy): that a failure with no matching
    `EvaluateOnExit` rule is retried (AWS docs, from memory). The v5 compute environments and queues
    replace the old ones on deploy.
- **DONE (2026-11-19: the chain invokes the trigger with `{"source": "enrich-next"}`, which runs
  `_reconcile_phase3`; shared `ecs_entrypoint._invoke_trigger`) LOW - the end-of-run chain can pick
  a book that is already running.** Queue rows now stay while
  their book runs (task 1.2), so `_get_next_pending_enrich` may name a running book; its lock is held,
  the trigger re-queues it, and the next free book waits for the hourly reconcile (up to an hour).
  Reuse the reconcile's "try each until one launches" (`trigger_handler._reconcile_phase3`).
- **LOW - Phase 3 batch mode is not attempt-counted.** `run_submit_only` / `run_retrieve_only` do not
  call `_claim_enrich_attempt`; with `batch.phase3` on (Group 2) the retry cap would not apply. Add
  the claim there when Group 2 turns batching on.
- **DONE (2026-11-19) LOW - the NAT teardown signal scans the 26 MB table three times per check.**
  `scan_prefix` takes several prefixes (one scan, OR-ed `begins_with`); the teardown uses one.
- **DONE (2026-11-19) LOW - a standalone Phase 3 re-run can repeat the barrier-timeout alert.**
  Verified: run ids are written unless the run-marker write fails (alerted). In that case the
  timeout is `reconcile.barrier_unproven` and both timeout alerts now say to re-run the Phase 2
  dedup step before Phase 3 (Phase 3 alone waits again). The alerts ask the
  operator to re-run Phase 3; if the reconcile barrier and run marker lack a `run_id`, freshness falls
  back to `completed_at >= task start - 30 s`, so the re-run waits the full 300 s and raises
  `reconcile.barrier_timeout` again with nothing new. Verify run ids are always written; if not, skip
  the wait for an operator re-run (or downgrade the repeat).

#### Step: EP run_phase preflight (PHASE3_MAP §1 "ECS wrapper") (moved here from Group 4)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: credits, key and NAT-never-ready aborts call `_alert_phase_stopped`) - **MED - three of the four preflight aborts send no alert.** Credits depleted, invalid API key
  (`EP:820-829`) and NAT never ready (`EP:715-729`) are a `logger.error` and `sys.exit(1)`. No
  `observe`/`publish_alert`, no CloudWatch metric filter matches them (the filters in
  `cloudformation/events.yaml` are "HOLDING work", "SPEND ALERT", "mentions NOT merged",
  "BatchSubmissionError", "Failed to acquire NAT lease"), and `_notify_failure` is only called when the
  phase subprocess fails (`EP:1062`). The ECS task-failure rule (`cloudformation/compute.yaml:735`) only
  sends the trigger Lambda a `check_locks`, which clears the lock. A model that is gone is the only
  preflight failure that alerts (`grok_models.model_unavailable` -> `publish_alert`). Fix (DRY): route
  the other three through the same alert path (`phase2-complete`, both channels).

#### Step: EP post-sync steps, on success (PHASE3_MAP §1 "ECS wrapper") (moved here from Group 14)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: the `Limit=100` scans are gone; all four readers use the paginated `pending_queue`) - **HIGH - the "next book" lookups miss queued books.** `_get_next_pending_book` and
  `_get_next_pending_enrich` (`EP:2543`, `EP:2564`; `Limit=100` at `EP:2552`, `EP:2573`) `scan` with `Limit=100` and a `FilterExpression`. In
  DynamoDB `Limit` caps the items READ before the filter, and there is no pagination, so only the first
  100 of ~33,500 items in `dev-wwii-api-cache` are examined. A queued `pending#enrich#<book>` is found
  only by chance. Effect: the next book is not triggered (it waits for the hourly reconcile), and
  OpenSERP can be scaled down while books are queued. Fix (DRY): one queue reader with a `begins_with`
  Query on a key designed for it (or paginate), reused by both and by the trigger Lambda. The trigger
  Lambda has the same flaw: `_get_pending_books_for_enrich` (`lambda_handlers/trigger_handler.py:2546`,
  `Limit=100`) and `_get_pending_books` (`:2479`, `Limit=1000`, also unpaginated), so the hourly
  reconcile can miss the same books and a queued book may never run.
- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `observe_error("phase3","validation_failed")` and `validation_not_run`) - **MED - a Phase 3 validation failure sends no alert.** `validate_phase3.run` only prints
  `OBSERV phase3.validation result=FAIL` / `=== PHASE3 VALIDATION FAIL ===`
  (`scripts/validate_phase3.py:233-242`), and the caller logs the exit code at INFO (`EP:2367`). No
  `observe` / `publish_alert`, no metric filter. Alert through `phase2-complete` with the failure list
  (both channels).

#### Step: EP failure path (PHASE3_MAP §1 "ECS wrapper") (moved here from Group 14)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: wrapper exception, SIGTERM and nonzero exit all alert; a hard kill without SIGTERM relies on the trigger's relay, not verified) - **MED - a stopped or crashed task sends no failure notice.** Paths 2, 3 and 4 never call
  `_notify_failure`: a Spot interruption of Phase 3 (path 3, apart from the watchdog, which notifies
  before it signals) or a wrapper exception (path 4) leaves the book unfinished with no alert (the
  task-failure rule only clears locks). Fix (DRY): the task-failure rule, or one `finally` in `run_phase`,
  publishes one actionable alert (book, phase, exit code / stop reason, log link) to `phase2-complete`.
- **MED - a failed Phase 3 is not retried and its partial output is not audited.** The only code that
  deletes a `pending#enrich#<book>` entry is `_consume_pending_enrich` (`EP:2585`), called for the NEXT
  book after a successful Phase 3 triggers it (grep: no other delete). So a book launched that way has
  no entry left when it fails (nothing re-queues it; the operator must re-trigger), while a book
  launched by the trigger's reconcile (`_reconcile_phase3`) keeps its entry, so after success it can be
  picked as its own "next book" and run again. Verify against live logs before fixing. The partial writes are uploaded, but
  the post-sync referential repair, provenance check and validation run only on success (Phase 2 has
  `_audit_failed_phase2`; Phase 3 has nothing), and no record says the book's Phase 3 is incomplete.
  Re-queue on failure (with a retry cap), run the post-sync audit as Phase 2 does, and stamp the book
  `phase3: failed`.

#### Step: EP _download_inputs (PHASE3_MAP §1 "What EP _download_inputs does") (moved here from Group 4)

- **MED - a failed bibliography reconcile is silent, and Phase 3 then runs on unmerged shards.**
  `_reconcile_bibliography_full_corpus` (dedup step at the end of Phase 2, `EP:2883`) catches every
  exception and only `logger.warning`s it (`EP:2935`): no OBSERV event, no SNS alert. It has already
  deleted the barrier and run marker (`EP:2900-2901`), so Phase 3 waits the full
  `RECONCILE_BARRIER_WAIT_SECS` (300 s of idle task) and then proceeds anyway (`EP:1489`, a log line,
  also no alert), reading the per-task `bib_<hash>__<writer>.json` shards un-merged: citations
  mentioned by different tasks are not unioned. Fix: an actionable alert on the reconcile failure
  (publish to `phase2-complete`), and decide whether Phase 3 should hold instead of proceeding.
  Verified in code; no failure observed in live logs.

#### Step: places hierarchy and link_parent_places (PHASE3_MAP §4.2) (moved here from Group 6)

- **DONE (1.10: it stamps by directory since 2026-11-06; now `entity="places"` explicitly, and a refused write is not counted as linked) - LOW - the write does not stamp metadata.** `write_json_with_lock(pf, data)` (`places.py:639`) passes
  no `entity`, so `_last_updated` / `_schema_version` are not refreshed (the geocode writer does both);
  incremental change detection misses the change.

#### Step: intra_corpus_links (PHASE3_MAP §1 step table) (moved here from Group 9)

- **DECISION (owner 2026-11-17): HyperWar volumes and their PDFs are trusted sources.** A cited
  HyperWar volume (HTML or its PDF) is queued for ingestion with no URL Grok check and no human URL
  review; it is the one exception to the "every URL to review" rule. Trust is at the source level only:
  its content goes through the normal pipeline, where Grok classifies everything inside it (events,
  people, units, places, dates, equipment, casualties, maps vs images, charts, footnotes, bibliography),
  and the links inside it to non-HyperWar sites follow the review rule. To do:

  - Define "HyperWar" in config, not code: the `ibiblio.org/hyperwar/` path, not all of `ibiblio.org`
    (`config/domain_blacklist.yaml` already lists `source_material_paths`; reuse it). The current
    `link_relevancy_whitelist: ibiblio.org` is wider than the trust decision.
- **DECISION (owner 2026-11-17): NARA records are trusted the same way, and the trusted list will grow.**
  One config list of trusted sources replaces the per-feature lists (DRY), e.g.:

  ```yaml
  trusted_sources:            # skip URL Grok check + human URL review; content still Grok-classified
    - {name: hyperwar, match: "ibiblio.org/hyperwar/", forms: [html, pdf]}
    - {name: nara, match: ["catalog.archives.gov/id/", "catalog.archives.gov/medialz/"]}
  ```

  Adding a site is a config edit (no code change), logged at run start. NARA's digital objects are served
  from the same host, `catalog.archives.gov/medialz/...` (verified 2026-11-17 with the catalog API v2:
  `digitalObjects[].objectUrl`, HTTP 200, no redirect). Rules for every entry:

  - Trust covers the source, not the match. A cited link to a trusted source is queued directly. A
    trusted record found by a SEARCH (NARA catalog search in `bibliography_resolve`) still needs the
    existing Grok check that it is the cited document (`BR` verified findings); once matched, its
    online copy is queued for ingestion with no human URL review.
  - Content is still classified by Grok in Phases 1-3; links inside it to untrusted sites follow the
    review rule.
  - The queued item and the book meta record `trust_basis: <name>`.
  - `link_relevancy_whitelist`, `source_material_paths` and the hard-coded HyperWar recognizer read this
    list instead of keeping their own.
  - Recognize the PDF form as the same volume: `hyperwar_biblio._HYPERWAR_URL` matches the HTML page
    URLs only; add the PDF URL pattern so a PDF and its HTML volume resolve to one volume key and one
    slug (one ingestion, not two).
  - Record `trust_basis: hyperwar` on the queued item and the resulting book meta, so the exception is
    visible in provenance.

#### Cross-cutting: how Phase 3 results reach the S3 JSON

Every Phase 3 step writes its Grok-confirmed result into the local entity JSON through the one shared
writer `write_json_with_lock` (schema guard + metadata). Examples: geocode `_apply_result` ->
`_write_place` (`src/enrichment/places_grok_geocode.py:633-647`, `:903`: `coordinates`, `latitude`,
`longitude`, `geocode_source`, `enrichment_status`); bibliography `save` (`supplemental_advanced.py:360`)
and `bibliography_resolver.py:2142`; people_groups, equipment, places, source sections in
`openserp_enrichment.py`; images, maps, events, weather. The background sync (`EP:399`, every 120 s, all
of `output/` and `artifacts/` except `-parsed.json`, final flush in `stop()`) and `_final_sync`
(`EP:3470`, entity dirs) then upload each changed file whole. Verified in code. Gaps:

- Concurrency: whole-file PUTs mean last writer wins on shared records; covered by "was gap 28" below.
  Latent today: `MULTI_DOC_ENABLED=false` on the live `dev-wwii-phase3-enrich` task definition, so Phase 3
  runs one task at a time.
- The map-as-source files in `contentrepository/` are outside `output/` and never uploaded; see the
  map-vision step above.
- **DONE (1.5, 2026-11-18: `ecs_entrypoint._removed_downloads` - every entity record this task downloaded or background-uploaded and the phase removed locally is deleted from S3 at the final sync; one that another task rewrote in S3 after this task synced it (ETag from the listing, else LastModified) is kept and alerted; removals are snapshotted before the final uploads, so a SIGTERM sync never deletes a record whose replacement is not uploaded; more than max(50, 5%) removals delete nothing and alert `sync.mass_delete_refused`; S3 versioning keeps deletes restorable) - HIGH - a file Phase 3 deletes locally is never deleted from S3.** `track_deletion` (`EP:209`) is the
  only way to fill `_deleted_keys`, which `_final_sync` deletes from S3 (`EP:3550`), and it has no callers
  (trace_path: 0). Phase 3 case: `bibliography_resolve` moves each `not_citation` record to
  `output/narrative_notes/` and unlinks the bibliography file (`_relocate_narrative_note`,
  `bibliography_resolver.py:2252`). The note is uploaded but the old `bib_<hash>.json` stays in
  `output/bibliography/` on S3 (534 records on the current data), so the site would list narrative
  footnotes as citations and every later Phase 3 downloads and re-classifies them. Same root cause as
  the reconcile entry above ("records the merge folds into another stay in S3"). Fix (DRY): call
  `track_deletion` from each unlink of a synced record (or one shared `delete_record` helper used by
  both), so `_final_sync` removes the key.

#### Carried over from PHASE3_MAP.md §6 (found by the 2026-11-17 documentation review) (moved here from Group 11)

- **DONE (1.2f slice 1, D8c) - HIGH (was gap 1) - An unreachable OpenSERP is silent.** It now stops the phase with an alert. A start timeout or error only logs a
  warning (`EP:781-783`), and every driver then fails the `/health` probe, logs one warning and returns
  0 (`OE:1428-1436`). The steps report `status=ok enriched=0`, no `openserp.anomaly` fires (nothing was
  eligible), and no SNS alert is sent. A run can finish with no OpenSERP enrichment and nobody is told.
  Needs an actionable alert or a `skipped` status.
- **DONE (1.4, 2026-11-18: `phase3_enrich_data._run_document_link_steps`, outside the OpenSERP gate) - HIGH (was gap 3) - Five non-search steps are gated by `use_openserp`.** `image_person_link`,
  `link_asset_review`, `image_place_link`, `intra_corpus_links` and `event_provenance_stamp` sit inside
  `_run_openserp_enrichment` (`P3:351-385`). Setting the flag false, or a failed import or
  `reset_metrics` (`P3:285-292`, returns 0), also skips them and the SourceSectionID stamp. The comment
  on `_run_document_media_steps` says document media must not depend on the OpenSERP flag.
- **DONE (1.4, 2026-11-18: the service is not started when the flag is off; `_patch_openserp_url` writes only the address) - HIGH (was gap 4) - On ECS `use_openserp: false` has no effect when the service starts.** The
  entrypoint starts the service (Fargate and NAT cost) whatever the flag says, and
  `_patch_openserp_url` then forces the flag true (`EP:786-793`). The flag only holds when the start
  fails.
- **LOW (was gap 26)** - No per-request identity: Phase 3 sets no `current_book`, so no Phase 3 Grok
  request is BookID/RequestID stamped (see [GROK_REQUESTS.md](core/GROK_REQUESTS.md) section 1).
  Whether entity-level Phase 3 calls need an equivalent is an owner decision.

#### 2.4 URL-sourced enrichment + dedup (from section 2)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `src/utils/result_dedup.dedup_entity` on the central write path; mention lists excluded by design; a dedup crash is swallowed silently at `file_lock.py:307`) - **[HIGH · data-quality] Centralized JSON result de-duplication.** Add
  `src/utils/result_dedup.py::dedup_entity(data, entity)` at the ONE central write path, driven by a
  per-schema DEDUP_FIELDS declaration: URL arrays dedup on `url_hygiene.clean_url`, mentions on
  MentionID, free-form on canonical hash. First-writer-wins, idempotent, behavior-only.

---

#### LOW: equipment find-or-create not index-locked (PR #707 deferral) (from the end of this file)

equipment.py:2170/3443 find-or-create uses a per-event in-memory index under
ThreadPoolExecutor(max_workers=3), so concurrent events creating the same new equipment can each
mint a separate ULID file. NOT data loss — the downstream dedup pass merges the duplicates
(data-preserving: write-primary-first + backup-before-delete). Converting to the shared
locked_json(index) find-or-create (like places/people_groups) is the correct long-term fix but a
larger change (equipment's index build differs); deferred. Lower value than the entity=/vision/
whitelist fixes shipped in PR #707 since duplicates are recovered, not lost.

### Group 2 - batching (owner rule: every Grok submission is batched)

- **DONE (2026-11-20) 1.7 (moved here, owner 2026-11-18) - answer identity for Phase 3 batch requests.** Every
  Phase 3 JSON-object kind carries a RequestID (BookID too for in-document map vision) and an answer that does
  not echo it is not trusted; one-word kinds rely on the batch's returned id, and Phase 3 refuses positional
  pairing. See GROK_REQUESTS.md "Request identity" and `tests/test_phase3_request_identity.py`. Cost: NONE. A
  request-only kind keeps the cache key of the unstamped request, so answers cached before are still hits (the
  production table holds 3,385 `equipment_source_recheck` and 1,882 `equipment_disambiguation` Phase 2 answers: they
  are read as "no echo", accepted and re-stamped, never re-asked). Open: the real rate at which Grok echoes the
  id is known only from the first run (`OBSERV grok.identity_missing`); a kind it never echoes is accepted
  with one warning per answer, not re-asked.
- **Design drafted 2026-11-20:** [PHASE3_BATCHING_DESIGN.md](core/PHASE3_BATCHING_DESIGN.md) (rounds loop, vision
  in batch mode, identity split, attempt counting, validation script, order of work, four owner questions).
- **Validation pass (owner 2026-11-18, after the Phase 3 list):** cached Phase 2 answers from
  batches before 2026-11-11 may be stored under another request's key; identity-checked kinds are
  caught on read (evicted, re-asked), others are not - check them.
  - DONE (2026-11-20) the tool: `scripts/validate_batch_answers.py` (`src/utils/answer_validation.py`, read-only
    unless `--evict`). `--check echo` (offline) and `--check batches` (re-pairs each old batch's results from xAI
    BY ID and compares them with the cache; needs `GROK_API_KEY`, retrieval spends nothing).
  - RAN `--check echo` on `dev-wwii-api-cache` (2026-11-20): 8,102 identity-kind answers echo their identity, 0 are
    proven wrong (no BookID of another book), 5,621 carry no echo (made before the stamp: unprovable by content,
    mostly `equipment_source_recheck` 3,385 and `equipment_disambiguation` 1,882).
  - OPEN (owner approval: it reads the xAI key): `--check batches --before 2026-11-11`, the only check that can
    prove the 5,621 right or wrong. The `metrics#` rows it needs expire after 90 days.

Every Grok-validation feature in G3 and later must be batched, so this comes before them. Reuse the
existing batch code and the under-50 rule (`batch.min_requests`); Phase 2's multi-round hand-off; vision
requests through the same queue (V1: accepted; the first run confirms).
**Test:** restore, run `--batch`: same verdicts as the baseline, fewer live requests, under-50 answered
live, rounds logged.

#### Step: in_doc_map_links, image_map_vision (PHASE3_MAP §4.4) (moved here from Group 8)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: vision requests queue under `batch_mode`; `_vision_depicted` re-raises `BatchModeCollecting`) - **LOW - the map-as-source vision request is never batched.** `_vision_depicted` (`map_link_source.py:61`)
  makes one live `extract_json_with_image` call per map, up to `max_recycled_per_doc` (50) per document.
  `image_map_vision` and the tier-3 `maybe_vision_classify_map` are also one live request per image.

#### Step: link_asset_review (PHASE3_MAP §1 step table, §4.4) (moved here from Group 9)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `link_relevancy` treats `BatchModeCollecting` as not answered yet) - **LOW - not batched** (`_grok_link_relevant` is one live request per link); covered by the batching
  entry.

#### Step: equipment_images (PHASE3_MAP §4.5) (moved here from Group 13)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `equipment_images`, `image_captioner`, `image_map_vision` handle `BatchModeCollecting`) - Vision requests are one live call per image and are not batched (covered by the batching entry: vision
  calls bypass `batch_mode`). Up to 20 downloads per record, until 3 are verified.

#### Wikipedia / Grokipedia footnote links (owner question 2026-11-17) (moved here from Track P)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: the relevance paths handle `BatchModeCollecting`; OpenSERP verify queues) - **Batching (owner rule): every Grok relevance request on these paths is batched.** The shared
  helper collects candidates (URL, entity ULID, context) across the step and submits them through the
  xAI Batch API path (`src/utils/batch_api.py` `BatchCollector`, as `GrokClient(batch_mode=True)`
  does); results are applied on retrieve, and only positives are enqueued. Today none of these checks
  is batched: `_verify_result` (OpenSERP, one live request per result; `_verify_results_batch`
  `OE:532` puts several results in one prompt but is still a live call), `_grok_link_relevant`
  (`link_relevancy.py:71`), `_validate_url_relevance` (`enrich_biographies.py:940`), and the
  bibliography verifies (owner decision already recorded under bibliography_resolve). Already-cached
  verdicts are filtered out before the batch, so a re-run submits only new pairs. Batch mode with
  OpenSERP is broken today ("was gap 5"): fix that first, and reuse its retrieve path.

#### Cross-cutting: batch every Phase 3 Grok request (owner 2026-11-17)

- STALE (audit 2026-11-25: `_run_batch_rerun` no longer exists; `phase3_enrich_data._run_batch_rounds` loops every step; text below kept for the validation) - **What is and is not covered today with `--batch`** (PHASE3_MAP §5):

  - Re-run against the batch answers: people_groups, places, `link_parent_place_ids`, bibliography,
    bibliography_resolve, equipment_images (`P3:_run_batch_rerun`).
  - Not re-run, so their queued answers are never applied: geocode's Grok fallback, the OpenSERP group
    (and its verify is cached as `REJECT`, "was gap 5"), in_doc_map_links, image_map_vision,
    image_place_link (`_grok_is_terrain`), link_asset_review (`_grok_link_relevant`).
  - **Never batched at all: vision requests.** `extract_json_with_image` and
    `extract_json_with_image_base64` (`src/grok_client.py:1790`, `:1857`) call `_call_api` directly and
    never check `batch_mode`, so map vision, image map/not-map, equipment image vision and caption
    vision stay live even with `--batch`. Fix: route both through the same cache-miss path as text
    (`:1640-1652`) so they queue too, provided the xAI Batch API accepts image inputs (verify first).
- Every step gets the same OBSERV lines Phase 2 has for batch (collected, submitted, answered live
  under the threshold, rounds) and an actionable alert when `max_rounds` is reached.
- **HIGH *refactor* - DECISION: Phase 3 Grok requests are batched by default, through the existing
  batch machinery (DRY) and the existing small-batch rule.** Today `batch.phase3: false`
  (`config.yaml:97`), so every Phase 3 request is live. Reuse, do not rebuild:

  - **Collect:** `GrokClient(batch_mode=True)` queues a cache miss and raises `BatchModeCollecting`
    (`src/grok_client.py:1649`, `:1710-1744`).
  - **Submit and the under-50 rule:** `GrokClient.submit_batch` (`:750`) answers fewer than
    `batch.min_requests` (50, `config.yaml:100`; env `BATCH_MIN_REQUESTS`; `batch_api.batch_min_requests`)
    live through `_answer_small_batch_live` (`:1269`), so a small run is not held up to 24 h. No step may
    add its own threshold.
  - **Rounds:** reuse Phase 2's multi-round hand-off (`batch.max_rounds`, `in_task_wait_minutes`, the
    poller Lambda; `docs/current/features/batch_processing/README.md`) instead of `_run_batch_rerun`'s
    single re-run. Phase 3 has dependent chains (OpenSERP verify -> fetch + summarize -> enqueue; map
    vision -> entity writes), so one round is not enough.
  - **Cache first:** cached answers are filtered out before queueing, so a re-run submits
    only new requests.

#### Carried over from PHASE3_MAP.md §6 (found by the 2026-11-17 documentation review) (moved here from Group 11)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `openserp_enrichment` re-raises `BatchModeCollecting`, releases the URL claim, caches no REJECT) - **HIGH (was gap 5) - Batch mode with OpenSERP is wrong.** In `--batch` the verify calls are queued,
  read as NO, cached as `REJECT` for 90 days, and the entities are stamped searched. `_run_batch_rerun`
  does not re-run OpenSERP or geocoding (PHASE3_MAP.md §5). Latent while `batch.phase3` is false.
- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `prefetch_relevance` -> `_verify_results_batch`, one request per query; search responses cached) - **MED (was gap 18) - Per-result Grok verification is the cost driver.** One request per hit,
  `_verify_results_batch` has no caller, and the insignia and patch queries run twice per group (once
  as `images`, once for the patch) because search results are not cached.

#### Older backlog - HIGH list

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `batch_api.align_by_request_id`; positional pairing refused; `result_unmapped` alerts) - **[HIGH · data-loss · BATCH MODE] Batch places (and likely any entity) silently dropped by the positional result-mapping desync.**
  Overnight batch run (XChannel-8 2026-10-30): places persisted 0 while SYNC mode got 96. EVIDENCE: the cached batch
  places response is VALID JSON with 8 sub-events x 119 place objects (Grok extracted them fine); yet 0 persisted AND
  there is NO `OBSERV xref.seid entity=places` line (dates/groups/people each show exact=8 and persisted) — so
  `_process_batch_response` NEVER ran for places. ROOT CAUSE: xAI batch results carry NO echoed custom_id, so
  grok_client.py:600 maps results to our cache keys PURELY BY POSITION (`zip(submitted, ordered)` + retrieve_results_ordered).
  This run had MULTIPLE sub-batches + several empty `Response: 2 chars` ({}) results interleaved — the positional zip
  desynced, so the places slot received an empty/wrong result while the real 119-place content sat in cache uncorrelated.
  The observability HALF-caught it (`phase2.summary.zero scope=core entity_types=places — probable bug, verify`) but the
  yield gate could NOT (places deterministic baseline=0). IMPACT: batch mode is NOT equivalent to sync — it can silently
  drop an entire entity's extraction. FIX DIRECTIONS: (a) stop relying on position — embed our cache key in the request
  (e.g. as a sentinel in the prompt/content the model echoes, or map via the xAI batch_request_id recorded at submit),
  (b) assert len(ordered)==len(submitted) per sub-batch AND fail LOUD (OBSERV batch.result_unmapped status=error) when an
  entity gets no result, (c) cross-check: every batched entity must emit an xref.seid line or raise. Consider forcing
  places/equipment SYNC even under batch.phase2=true until fixed. Blocks trusting batch-mode output.

#### FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `job_queue.record_in_task` after submit; the poller adopts orphaned in-task jobs; `tests/test_batch_in_task_adoption.py`) - [MED · robustness, owner 2026-11-10] Hand a long-waiting batch to the poller instead of holding a Spot task (from the end of this file)

The Phase 2 task submits its Grok batch and then polls it IN-TASK (`batch_api.poll_batch`, up to
24 h) on Fargate Spot. 2026-11-10: the Cross-Channel Attack chapter 8 re-run's 99-request batch
(submitted 17:01 UTC) was still 65/99 after 4 h when Spot reclaimed the task (exit 143, 21:03). The
task died mid-poll, before `_enqueue_from_metrics`, so the batch had NO `batch_job#` record and NO
metrics file: orphaned (recovered by hand from `diagnostics/cache/<book>/batch_requests.jsonl` + the
`cachekey.submit` log lines). Long waits are pure Spot exposure and idle compute.

- **Hand-off:** past a 90-minute in-task budget (`BATCH_INTASK_MAX_MIN`, default 90 - owner
  2026-11-10: batches often answer in ~61 min, and up/down churn is to be avoided), write the
  metrics file (`submitted_request_ids` in order) and a `pending` `batch_job#`,
  then exit cleanly; the batch-poller launches the `--retrieve-only` task on completion.
- **Register at submit, not after polling:** write the metrics + `batch_job#` (status
  `in_task`, ignored by the poller) right after `submit_batch`, flipped to `retrieved`/`pending` at
  the end - so a task killed at any point leaves a recoverable batch; the poller adopts an `in_task`
  job whose task is gone.
- Done when: a test kills the poll mid-way and the poller recovers the batch with no hand work.

#### [LOW · obs, owner 2026-11-10] Batch timing statistics from the results, not from polling (from the end of this file)

`src/utils/batch_stats` (8449f2c3) records submit at submit time and progress on every change
from the in-task poll and the poller. Simpler and more exact (owner suggestion): keep the submit
write (xAI's batch record has only a DATE `create_time`, so the submit moment must be recorded
live), drop the per-poll progress writes, and at retrieve compute first/last result and per-type
durations from each result's own `created` timestamp (to the second). Live progress stays visible
in the poller logs.

### Group 3 - the shared URL path and the review queue

Owner decisions 2026-11-17: Grok validates every link (pre-validate, then validate; batched) before a
human sees it; a pending find is held in the queue only, written to no entity JSON until approved (D4);
approval submits to Phase 0; trusted sources skip URL review. One judge-then-enqueue helper for every
finder, verdicts keyed on (URL, entity), checksum re-check of approved URLs.
**Test:** restore, run: the queue holds finds (not search calls); no duplicates on a second run; a
rejected item stays rejected; an approved item starts Phase 0.

#### Step: known-malicious links (owner 2026-11-24)

- **DONE (2026-11-24) - links to known-malicious sites are found and eliminated (owner: "use the free version; we'll
  convert when the commercial components are in place").** `src/utils/link_safety.py`, Google Safe Browsing Lookup
  API v4 (free, NON-COMMERCIAL only). Checked: OpenSERP results before any Grok request (`_drop_flagged`, one
  batched request per query; `results_flagged`), every pinned GET (`url_hygiene._pinned_get_once`: `safe_get`,
  `url_fetch` and each redirect hop, image downloads, every `vet_url_for_fetch` caller; `LinkFlagged`), every find
  before a human sees it (`find_queue`), every link/image source in a kept page (`find_pages.keep` ->
  `strip_flagged_links`: links read as a browser does - tab/CR/LF and edge control characters dropped, backslash
  and `https:host` forms, relative and `//host` resolved; a web link that cannot be read safely (userinfo, a host
  `clean_url` refuses) is removed, never kept unchecked; at most 5,000 per page; href/src
  removed, text kept; `page_links_removed` on the find). The URL asked about keeps its query (Safe Browsing lists
  exact URLs); the alert defangs it (`hxxps://host[.]tld`). After an unanswered request the API is left alone 60 s. A
  flagged URL is recorded (`link_flagged_v1`, 10 years: threats, when, where seen, "Advisory provided by Google")
  and alerted once (Slack + email); `scripts/allow_link.py` clears a false positive (an allow record wins over later
  flags). Clean answers kept 30 days (`link_safety.clean_days`); no answer = not blocked, not cached, counted
  warning. Key: secret `<env>-wwii-pipeline/safe-browsing-api-key` (ECS loads it into `SAFE_BROWSING_API_KEY`);
  without it the check is off and says so once per process.
  **OPEN:** create the key (owner); before the paid tiers launch switch `_lookup` to Google Web Risk (commercial;
  first 100,000 lookups/month free); `safe_get` asks about the `clean_url` form (identity query only), so a
  listing that depends on other query parameters is missed there; links inside uploaded
  documents' own text (Phase 0 Markdown) are not cleaned (fetched pages are, before Phase 0 sees them); pages kept
  before a link was flagged keep it (re-checked only when fetched again).
- **BUILT, NOT YET VALIDATED (2026-11-28, D29; see `PHASE3_DECISIONS.md`) - TODO (owner 2026-11-24) - tiered link check: open-source lists first, Google only for what they do not flag.**
  QA after the deploy: the first Phase 3 run logs `open_blocklists.refreshed` (3 lists, about 1 M domains) and
  `link-lists/` holds the lists, `index.txt` and `manifest.json`; a known-listed test host is refused by `safe_get`
  with a `link_safety.flagged provider=openlist:...` alert; a run the next day downloads nothing new.
  Cuts Google requests (quota, and the per-lookup cost once on Web Risk) and keeps most URLs from leaving our
  systems. Design (to confirm when built):
  - **Tier 1 - open-source blocklists, checked locally.** A daily job downloads the lists to the data bucket
    (`link-lists/<source>/<date>`, with each list's source URL, licence and fetch time as provenance) and builds
    one lookup set of normalized hosts and exact URLs (`link_safety.normalize`). Candidates:
    [Phishing.Database](https://github.com/Phishing-Database/Phishing.Database),
    [PhishIndex](https://github.com/PhishIndex/phishindex-blocklist) (MIT, commercial use allowed),
    [HaGeZi threat-intelligence lists](https://github.com/hagezi/dns-blocklists) (check the licence),
    [PhishTank](https://phishtank.com/) (free key), and abuse.ch URLhaus (free key is non-commercial: only until
    the paid tiers). Confirm each licence allows our use before adding it; drop any that do not.
  - **Tier 2 - Google.** Only URLs no tier-1 list flags are sent to Safe Browsing (Web Risk once commercial), in
    the existing batches and with the existing clean cache.
  - **One decision path.** A hit at either tier is handled the same way (not fetched, not queued, removed from
    kept pages, `link_flagged_v1` record, one alert, `scripts/allow_link.py` override). The record names the tier
    and list that flagged it (`provider: openlist:<source>` or `google-safe-browsing-v4`); the alert carries
    Google's attribution only for a Google hit (Safe Browsing terms).
  - **Granularity.** Most open lists are domain-level: a domain hit flags every URL on that host. Hosts that also
    serve legitimate content (shared hosting, URL shorteners, large platforms) need an exclusion list so one bad
    page does not remove a whole site; record the match type (domain / exact URL) on the flag record.
  - **Observability.** Per run: list sizes and age, hits per tier, URLs sent to Google. A list older than 3 days
    (download failing) is an actionable alert; a missing tier 1 falls through to Google (said, never silent).
  - **Cost.** Lists are a few MB; held in memory per process (or a compact set in S3), no per-lookup cost.
  - Built inside `link_safety.flagged` (the one chokepoint), so callers do not change. Tests: tier-1 hit never
    reaches Google, tier-1 miss goes to Google, stale list alert, licence/provenance on the record, domain vs
    exact-URL matching, exclusion list.

#### Step: OpenSERP group (PHASE3_MAP §3)

- **DONE (Group 3 step B, 2026-11-21) - queue routing: `openserp_enrichment.find_page` verifies, fetches and
  summarizes a page, then queues it through `find_queue.enqueue_find` (provider `openserp-find`, origin = the
  entity's ULID via `find_queue.entity_origin`, once per (entity, URL), no Grok request or fetch for a URL
  already queued). The inline writes of `web_results[]` (places, groups), `veterans_associations[]`,
  `primary_sources[]` and web-page `military_awards[]` are gone; Grok-suggested biography URLs go the same
  way (provider `llm-find`) instead of `biography_sources[]`. Metrics `finds_queued` / `finds_already_queued` /
  `finds_failed` are in the summary line, and `finds_failed` raises an anomaly. A record with no ULID is not searched and not marked searched (an error names it; the central write guard mints a missing primary key and production holds none, so this means a writer bypassed the guard: `scripts/check_raw_writes.sh`); a page the queue
  cannot store leaves the entity unsearched (SQS: deferred), so the next run asks again. Records written by earlier
  runs keep their old entries (no migration). DONE 2026-11-24: the people web search is no longer gated on
  `military_awards` (only an award extraction fills it); repeats are bounded by the 90-day `openserp_searched`
  marker, the queue (`already_queued`: no fetch or Grok request for a queued URL) and the paging cursor. People
  with awards are now web-searched too (more OpenSERP queries; Grok only for new URLs). Left:
  `entities_enriched` is not counted in a batch round-2 pass where every page was already queued. DONE 2026-11-24: the checksum re-check (`src/enrichment/find_recheck.py`, below).**
- **DONE (Group 3 step H, 2026-11-23) - the fetched page is kept for Phase 0.** `src/utils/find_pages.py`: the page a
  find was judged on (live, or the Internet Archive copy) is stored once under its checksum
  (`find-pages/pages/<sha256>.html` in the data bucket, write-once; `output/_find_pages/` locally) with a per-URL
  pointer (`find-pages/urls/<sha256 of the clean URL>.json`), so a later entity that reuses the cached summary gets
  the same page. OpenSERP finds (`process_positive_url`) and Grok-suggested biography URLs (`llm-find`) carry
  `page_sha256`, size, fetch time and live/wayback source in the queue item. On approval `_find_content_bytes`
  submits that page after checking its checksum; a missing or altered page is not submitted
  (`OBSERV fetch_review.page_unusable`, error; stays approved). A failed write is retried 3 times, then
  `OBSERV find_pages.write_failed` (error) and `pages_not_kept` in the OpenSERP summary/anomaly; the find is still
  queued, without a page. A find with no kept page (older items, M4 links) is still submitted as the provenance
  stub, logged as `OBSERV fetch_review.submitted_stub` (warn when the page write failed, info for older items). A
  cache hit now carries the page's real fetch time, not "now". The submit no longer reads a local file named by
  the queue item (`quarantine_path` / `retrieved_path`; no writer set them, and a tampered item could have
  published any file the Lambda can read). Pages over 25 MB are not kept (`OBSERV find_pages.oversized`).
  **DONE 2026-11-24 (was OPEN, security review 2026-11-23):** the URL-review UI's single "affirm" path no longer
  takes `quarantine_path` from the queue item. Traced: the `SourceMetadata` it built was discarded by the UI and
  never ingested; `affirm_fetch_find(event)` now only records AFFIRMED and returns the source id
  (`find_source_id`, shared with the submit), or None (UI: 500, `OBSERV fetch_find.affirm_not_stored`) when the
  decision could not be stored - it used to report success either way. The affirmed batch submits the kept page. Left: rejected finds' pages are not deleted (small; no lifecycle rule, since a pending find may wait
  indefinitely); the review UI does not yet show whether a page was kept.
- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `find_queue.enqueue_find`; inline writes stopped; kept page loaded via `find_pages`) - **HIGH *refactor* - DECISION (owner 2026-11-17): a page OpenSERP finds and Grok confirms goes to the
  human URL-review queue; approval submits it to Phase 0.** Today `process_positive_url`
  (`src/enrichment/openserp_enrichment.py:808`) returns `{url, title, summary, fetched_at, source}` (plus
  the Wayback fields), and the callers write it inline on the entity: places `web_results[]` (`OE:2128`),
  people_groups `web_results[]` / veterans associations (`OE:1792`), source sections
  `primary_sources[]` (`OE:1185` -> `OE:1744`), people `military_awards[]` (`OE:1272`). It gets no
  bibliography record and no human review.
  The queue, the UI and the Phase 0 submission already exist (PR #577/#578), so this reuses them:
  - **Queue**: `fetch_provenance.record_fetch_event` with `kind=TEXTUAL, outcome=HIT` sets
    `review_status=pending` for a provider in `_ENQUEUE_PROVIDERS` (`src/utils/fetch_provenance.py:52`).
    OpenSERP is not in that set and `process_positive_url` records no fetch event, so no OpenSERP find
    reaches the queue. The M4 link path already does exactly this (`link_assets._enqueue_one`,
    `src/extraction/link_assets.py:187`); move that function to one shared enqueue helper and call it
    from both.
  - **UI**: the URL-review Lambda `dev-wwii-urlreview-ui` (`lambda_handlers/urlreview_ui_handler.py`,
    `cloudformation/compute.yaml:1221`) is deployed (last modified 2026-11-16). It lists pending finds
    and approves or rejects them (`fetch_review.affirm_fetch_find`, `reject_fetch_find`).
  - **Phase 0**: `fetch_review.submit_affirmed_batch` (`fetch_review.py:562`) uploads each approved
    find to `contentrepository/_system/<title>/fetchfind-<id>.html`. The trigger routes `.html` to the
    Phase 0 convert task (`lambda_handlers/trigger_handler.py:898`), with the global content-hash
    dedup first. The slug is `fetchfind-<id>` (`book_slug`, filename stem), so it is immutable.
    Gaps to close for OpenSERP finds:
  - **The page itself is not kept.** `_find_content_bytes` (`fetch_review.py:397`) submits the file at
    `quarantine_path` / `retrieved_path`; only `source_retrieval` sets one (`source_retrieval.py:193`).
    `url_fetch.fetch` keeps no bytes, so an approved OpenSERP find would submit only the provenance stub
    (URL + summary). Keep the fetched page (or its Wayback copy) and record its path on the event.
  - **The originating entity must be carried.** Put the entity type and ULID (PersonID, PeopleGroupID,
    PlaceID, SourceSectionID) and the search query in `request_params`, as `_enqueue_one` already does
    with `origin_SourceSectionID`, so the new source's events link back to that entity.
  - **The bibliography record comes from intake.** The approved page becomes a source with its own
    BookID; no OpenSERP-specific bibliography writer is needed.
  - **DECIDED (owner 2026-11-17): a pending find is held in the queue only and is not written into
    any entity JSON until a human approves it.** The inline writes stop (`web_results[]`,
    `primary_sources[]`, web-page `military_awards[]`, Grok `source_urls` -> `biography_sources[]`).
    On approval the find goes to Phase 0; the entity link comes from the new source's events and the
    origin entity ULID on the queue item.
  - **Stop the `military_awards` misuse (was gap 7).** `_apply_verified_web` (`OE:1247`) files every confirmed page
    about a person (obituary, unit history, forum post) under `military_awards[]`. With the queue it
    is enqueued like every other find; `military_awards` is written only by an award extraction.
  - Queue volume: every confirmed hit becomes a review item. Keep the per-entity caps, and batch the
    Grok verify as decided for `bibliography_resolve`.

#### OpenSERP: keeping bad URLs out and re-checking good ones (owner question 2026-11-17)

What exists (verified in code; no OpenSERP keys are in DynamoDB yet, Phase 3 has not run on this data):

- Per-URL verdict, 90 days: `process_positive_url` (`OE:808`) checks `openserp_url_verdict` first
  (`_url_verdict_cached`, `OE:763`). `REJECT` (Grok said not relevant, or the page could not be
  fetched/summarized) returns at once; a cached summary is reused without a new request.
- Grok relevance answer cache: `_verify_result` (`OE:417`) caches YES/NO under `openserp_verify`.
- Central URL registry (`src/utils/url_registry.py`): `searched` (90-day TTL), `dead` (never re-fetched,
  after repeated DNS failures and no Wayback copy), per-domain politeness; consulted through
  `url_fetch.fetch` in `_summarize_url_page`.
- Domain filters: `config/domain_blacklist.yaml` (§3.5) and human-excluded domains
  (`url_registry.exclude_domain`, `excludedomain#`, set from the URL-review UI).
- Per entity: `openserp_searched_at` skips the whole search for 90 days (`OE:1407`), but
  `_reset_openserp_searched` clears it every run for entities with no result ("was gap 6").
- OpenSERP search responses themselves are not cached; a re-searched entity sends every query again.

Findings:

- **DONE (Group 3 step I, 2026-11-23; closed 2026-11-24) - HIGH - a page approved for one entity is attached to other entities without being checked.**
  Fixed by the (URL, entity) relevance key below (`test_one_entitys_no_is_not_another_entitys_answer`); a cached
  summary is reused only after this entity's own relevance verdict. Original finding: Both
  verdicts are keyed on the URL alone, but relevance is per (URL, entity): the registry's own design says
  so (`url_registry.py` header, "the relevance verdict is keyed on (url, entity) so one entity's verdict
  is never reused for another"). A cached summary short-circuits before `_verify_result` (`OE:827-836`), so
  any later entity whose search returns the same URL gets it. People and groups have only a title/name
  check first (`_name_initial_matches`, `_group_name_matches`); places (`OE:2117`) and source sections
  (`OE:1180`) have none.
- **DONE (Group 3 step I; closed 2026-11-24) - MED - a page rejected for one entity is skipped for every entity for 90 days.**
  A "no" is now per entity (same key); only an unfetchable page (`REJECT`, page state) is URL-wide. Original: Same cause: `REJECT`
  is URL-global, so a page irrelevant to unit A is never considered for unit B. Fix for both: key the
  relevance verdict on (URL, entity ULID); keep fetch state and the page summary URL-global (reuse the
  page, re-ask only relevance).
- **DONE (Group 3 step I; closed 2026-11-24) - MED - the two caches disagree.** `_verify_key` keys on the full
  URL (a JSON list, no truncation; `test_urls_sharing_a_long_prefix_do_not_share_an_answer`) and both the
  relevance verdict and the URL verdict keep for `_URL_FETCH_RETENTION_DAYS` (90;
  `test_a_verdict_is_kept_for_the_page_retention_window`). Original finding: The `openserp_verify` key truncates the URL to 60 characters
  (`OE:434`, `OE:492`: context[:50] | title[:50] | url[:60]), so different URLs with a common prefix share an
  answer; and it uses `search_cache` TTLs (30 days, `src/utils/search_cache.py:17`) while the URL verdict
  uses 90. Use the full URL hash and one retention constant.
- **DONE (closed 2026-11-24) - MED - the 90-day re-check of a good URL changes nothing.** Finds are no longer
  written onto entity records (they wait in the review queue), so there is no record entry to go stale: a URL
  already queued for an entity costs no fetch and no Grok request
  (`test_a_page_already_in_the_queue_costs_no_fetch_and_no_grok_request`); a cache hit carries the page's real
  fetch time (`_from_cached_summary`, step H); and approved pages are re-checked by checksum with
  `last_checked_at`, `status` and history (`find_recheck`, owner decision 2026-11-24). Original finding: When the summary expires the page is
  fetched and summarized again (a paid Grok request), but every caller skips a URL already on the record
  (`existing_award_urls`, `existing_src_urls`, `seen`), so the new summary is discarded. The record keeps
  the old summary, gets no last-checked date, and a page that has since died stays linked. A cache hit
  also stamps `fetched_at` with the current time (`OE:835`), so the record claims a fetch that did not
  happen. Owner decision: what a re-check should do (liveness check only, cheap; or re-summarize and
  replace), and record `last_checked_at` / `status` on the entry.
- **DONE (Group 3 step I, 2026-11-23) - relevance keyed on (URL, entity); page state per URL.**
  `_verify_key`: an OpenSERP find's Grok relevance verdict is cached under (`<type>#<ULID>`, the entity's context
  text, full URL) via `find_page` -> `process_positive_url(entity_key=...)` (a changed context, e.g. a new alias, is
  asked again); other callers (images, awards, academic) use the full context + title + URL. Keys are a JSON list
  (no field runs into the next); the 60-character URL truncation is gone, also in `_verify_results_batch`, which
  takes the same `entity_key`. Metric `pages_reused` counts a summarized page judged relevant to another entity. Verdicts keep
  for `_URL_FETCH_RETENTION_DAYS` (90; `search_cache.cache_result(positive_days=)`), not the 30-day default.
  `process_positive_url` asks relevance BEFORE reusing a cached summary (a page found for one entity is no longer
  handed to another unchecked), and a relevance NO is cached for that entity only (no URL-wide `REJECT`; `REJECT`
  now means only "could not be fetched/summarized"). A new entity for an already-summarized page costs one Grok
  relevance request and no fetch. The dev cache held no OpenSERP entries of any kind (`search#openserp*`, both
  `openserp_verify` and `openserp_url_verdict`; scan 2026-11-23: 0 of 32,626), so the key change re-asks nothing
  and no URL-wide `REJECT` from an old relevance NO exists. A summary is made once per URL with the first entity's
  context and shared (the reviewer sees the same summary for each entity).
- **DONE (Group 3 step J, 2026-11-23) - the per-entity relevance questions are batched.** `prefetch_relevance`
  asks Grok about a query's results in ONE request (`_verify_results_batch`, at most 10 results) before
  `find_page` looks at them one by one; the verdicts are cached under the same per-entity key, so `find_page`'s
  question is a cache hit. Wired into all four find callers (people web results, places, event sources, group
  textual categories), each with its own filter, and `_would_ask` applies `find_page`'s checks (queueable, not
  already queued, page not unfetchable/retry-later), so only results that would be asked are in the batch. One
  candidate (counting only results with no verdict cached for the entity, once per URL) is asked alone as before.
  A batch answer without a clear verdict for every result falls back to one question per result (metric
  `verify_batch_failed`); a failed single question still leaves the entity unsearched. In Grok batch mode one
  request per query is queued per round instead of one per result. Each result's text is JSON-quoted in the batch
  prompt and marked untrusted (a result cannot forge a line for its neighbours). Metric `verify_batched`; a cached
  re-read is not traced twice in the review log. Open: the batch answer is positional (an index-keyed answer
  would catch a reordered reply). Trade-off: a query's candidates are
  all asked even when the per-entity cap is reached after the first few.
- **DONE (2026-11-23) step 2 of web photos: people, places and groups (owner).** One shared path,
  `openserp_enrichment.find_entity_photos` (image search -> batched text pre-filter -> photo + page downloaded
  -> Grok vision -> decisions recorded; queries consumed lazily), used by equipment
  (`search_equipment_images`), people (`_apply_person_photos`: portrait queries; replaces the web-search +
  title-check path), places (`_enrich_place_images`: WWII-scoped image queries per name variant) and groups
  (`_apply_group_photos`: insignia/photo queries; the `images` category no longer goes through the web search).
  Each fills the record up to `openserp.max_images_per_entity` (a Wikipedia portrait from Phase 2 counts), keys
  its verdicts on `<type>#<ULID>` (no ULID: no photos), and skips award sites and HyperWar pages (HyperWar is
  ingested as a source). A Phase 3 step (`infected_photos`, every run, not gated) removes photos ClamAV found
  infected from all four entity types. Schemas: one shared definition of the web-photo fields
  (`src/schemas/photo_fields.py`); people 2.28, places 2.31, people_groups 2.30 (additive).
  Cost bound: each entity may spend at most `openserp.max_photo_checks_per_entity` (default 10) photo checks
  (download + Grok vision) per run across all its queries, whatever the verdicts; places use their first 3
  name variants. People are photo-searched whenever the record has room (not only when it has no image).
- **DONE (2026-11-23) - web photos: nothing stored for a "no"; decisions recorded instead (owner).** A photo's
  page is held in memory for the caption and stored only when the photo is accepted (before, it was kept
  before Grok decided and stayed after a "no"; in Grok batch mode it was kept while the answer was pending).
  Every decision is a small permanent JSON record (`web_photos._record_decision`, api-cache `photo_decision_v1`,
  10-year TTL): a URL vision said "no"/"unsure" to is never downloaded again for that entity (relevance is per
  entity: another entity is still asked); a URL that is not a usable image (not an image, too large, blocked,
  undecodable) is not downloaded again by anyone for 30 days (it may only be a hotlink/challenge page served to
  us); a fetch timeout or DNS failure rules nothing out. The (bytes, entity)
  verdict is permanent too (was 90 days). `web_photos.retract` / `scripts/retract_photo.py` takes a kept photo
  off a record and rules out its URL and its bytes (a copy elsewhere) for that entity; the stored bytes stay
  (content-addressed, may back another record; no reference index - dev, owner 2026-11-23: no cleanup of what
  is already stored). The text pre-filter's "no" keeps its 90-day cache (title-only evidence). Metrics
  `photos_ruled_out`, `photos_retracted`. An infected photo is deleted by the drain (not quarantined) and the
  next Phase 3 pass drops its record entry and rules its URL out for everyone (`drop_infected`; owner
  2026-11-23; equipment wired, the other entities with step 2). Only files under the fetched prefixes
  (`av_scan.FETCHED_PREFIXES`) are deleted; an upload or a binary derived from one keeps the quarantine path.
  OPEN: clearing a wrong decision is a UI item (see "UI - clear a wrong photo decision"); an infected map image,
  page image (`output/images` `local_copy`) or portrait is deleted but the record naming it is not cleaned up
  (the alert says so) and the writer may fetch and stage it again;
  `--record-only` rules out the URL but not the bytes (the sha is gone with the entry); decision records keep
  raw URLs (a signed query string would persist).
- **DONE (2026-11-23) - ClamAV on for every binary object (owner).** It was already on in dev (ClamAV image in
  ECR, trigger `AV_SCAN_ENABLED=true`), but binaries written by tasks skipped it: source-page images
  (`output/images/files/`), person portraits and award files (`award_source_pages`), unit patches and other
  originals (`artifacts/`) - and the two-minute background sync uploaded even map images straight to production.
  Now `av_scan.staged_key` puts everything under `unscanned/` at all three upload points (final sync,
  background sync, `S3Storage.write_bytes`) - deny by default: only known text suffixes go straight through,
  and a direct write only if its bytes are text (the review found portraits saved under a server-chosen
  `.html`/`.svg`/`.avif` suffix skipping the scan); staged binaries stay out of the Phase 2 manifest; the drain
  runs in its own self-continuing trigger invocations (Phase 2/3 completion and the 15-min schedule; the
  review found an inline drain could outlive the 900 s Lambda and strand the phase chain); the deploy builds the
  ClamAV image if missing and stops rather than deploy with scanning off. OPEN (reviews): a quarantined
  binary is fetched, staged and scanned again on every encounter (no tombstone); `AvImageUri` is still
  optional in CloudFormation (only `deploy_all.sh` enforces it); a persistently unscannable key is retried on
  every drain (no attempt cap). Exempt by design: a book's own figures (cut from an already-scanned PDF) - ask
  the owner whether they should be scanned too. Existing objects already in production are not re-scanned
  (dev; owner 2026-11-23: no cleanup).
- **DONE (2026-11-23) step 1 of web photos: equipment (owner 2026-11-23).** OpenSERP's "photo" searches used the
  WEB search, so every "photo" was a page URL judged on its title; for equipment the later vision step then
  rejected each one (a page is not an image). Now `src/enrichment/web_photos.py`: an OpenSERP IMAGE search
  (`_search_openserp_images`, `/mega/image`: the image URL and the page it is on; cached like the web search) ->
  a batched text pre-filter (one Grok request per query) -> the photo downloaded SSRF-safe (sha256 + perceptual
  hash: the same bytes, or a resized copy, already held = a duplicate; bytes already judged for this entity are
  not judged again, verdict cache (sha256, entity) 90 days) -> the page fetched SSRF-safe and kept WITHOUT its
  JavaScript (`src/utils/html_safety.py`, applied to every kept page: scripts, iframes/objects/embeds, base,
  meta refresh, `on*` handlers, `javascript:`/`vbscript:`/`data:` URLs) and the caption read from it -> Grok
  vision (`prompts/photo_relevance_vision.yaml`, request-bound): relevant yes/no/unsure and `period_photo` ->
  the photo kept under its checksum in the AV staging area `unscanned/output/photos/files/` (the post-Phase-3
  ClamAV drain promotes a clean one to `output/photos/files/`). Every kept photo is vision-confirmed; no usable
  answer raises `VerifyFailed` (entity unsearched, asked again). Entries carry the image URL, page URL, kept
  page, sha256, phash, caption, verdict + reason, `period_photo`, `copyright_status: assumed_public_domain`
  (owner) - equipment schema 2.31 (additive). Equipment is wired (`search_equipment_images`, cap
  `max_images_per_entity`); the equipment vision step treats these as checked. Metrics `photos_*`.
  The page strip (`html_safety`) rebuilds each kept page from an ALLOWLIST with `nh3` (Rust ammonia on
  html5ever, a browser-conformant parser; new pinned dependency `nh3==0.3.8`): text/layout tags only, URLs only
  http/https/mailto, comments dropped, script/style content removed, the `<title>` kept escaped. Two blocklist
  versions were bypassed in the 2026-11-23 security reviews (html.parser: `<!--><script>`, CDATA, duplicate
  `href`, SVG `<style>`; html5lib: `<b></i>` x16,000 = 76 s), so the parse runs in a CHILD PROCESS killed after
  `BUDGET_S` (5 s) on at most 2 MB: no page can stall a worker (`PageTooComplex` -> not kept,
  `page_too_complex` warning); a cleaned page nesting deeper than 256 is refused too, so Phase 0's own html5lib
  parse of an approved page cannot be stalled; the child gets an empty environment (no AWS/Grok keys) and UTF-8.
  Kept pages lose `srcset`/`data-src` and HyperWar's `<a name=...>` page anchors (a HyperWar page approved
  through the queue would convert as a generic page; HyperWar books are ingested directly). 18 XSS payloads are tested by re-parsing the kept page with html5lib as a
  browser would; ~40 ms of process start per kept page. Fetched images are decoded only as
  JPEG/PNG/GIF/TIFF/WEBP/BMP (no EPS -> Ghostscript). A photo that cannot be stored leaves the entity unsearched
  (`FindNotStored`; the cached verdict means no second Grok request).
  Notes / OPEN: a photo waits in `unscanned/` until the next drain (after Phase 2 or 3), so a record's
  `local_path` can name a file not yet in production (a quarantined one never arrives): the site generator must
  check the object exists (or add a scan state). Local runs (no `S3_BUCKET`) write photos straight to `output/photos/files/` (dev only). Phase 0's
  own `text_converters._strip_inline_js` is a weaker, separate strip: move it onto `html_safety` (DRY; changes
  Phase 0 conversion output, so with a conversion regression check). Verdicts are keyed (bytes, entity), not on
  the caption: a hostile caption seen first can fix a photo's verdict for 90 days. Pages kept before this
  change were not stripped (none in production). A Grok side-by-side comparison of near-duplicates is not built
  (the perceptual hash catches resized/re-saved copies; crops are not caught). NEXT: step 2 - people, places,
  groups.
- **DONE (2026-11-23) - OpenSERP search responses are cached.** `_search_openserp` keeps each answer (an empty one
  included) per (query, limit, start) for `supplemental_material.openserp_cache_days` (14) through the shared
  `search_cache.cached_answer` (source `openserp_search_v1`): a batch round, a retry, an SQS redelivery or another
  record asking the same thing sends no query and waits out no rate limit (metric `queries_cached`). A failed
  search (HTTP error, exception) is never kept. The window is far shorter than the 90-day re-search, so a
  re-searched entity's first page is fresh; each result page is its own entry, so paging still reaches new
  results. Excluded domains are dropped after the cache (a new exclusion applies at once).
- **DONE (2026-11-23) - places are capped like people (owner).** `enrich_one_place`: at most
  `openserp.max_web_results_per_entity` (3) new finds per search and `max_images_per_entity` (3) images on the
  record (`_entity_caps`, shared with people); once a cap is reached no further name variant or query is sent, and
  a place that already holds its images is not image-searched. Before, every variant x query x result was
  verified (4 names: 16 queries, up to ~40 photo checks and ~40 page checks). Equipment was already capped at 3
  photos (hard-coded in `search_equipment_images`; it has no web search).
- **DONE (2026-11-23) - `openserp.results_per_query` is read** (it was ignored: every query asked for 5). Default
  5; `config.yaml.example` and the three profile overlays set 5 (their 10/20/30 never took effect), so behaviour
  is unchanged. Deeper results for productive entities come from paging (next).
- **DONE (2026-11-23) - paging: a productive entity's next search goes one result page deeper (owner, option 3).**
  A cursor per entity (`openserp_page`, `<type>#<ULID>`, api-cache, 365 days) sets the OpenSERP `start` offset of
  its FIND queries (people web results, place sources, event sources, group textual categories; image queries are
  never paged). After a search that counts as searched (`commit_paging`, from `_search_entity` and the SQS
  worker): the cap stopped it -> the same page next time (its leftover relevant pages are queued then); it saw a
  relevant page (newly queued, or queued by an earlier search) -> one page deeper, up to
  `openserp.max_result_pages` (3) pages, then the first page again; nothing relevant -> the first page. A failed
  search or an OpenSERP error leaves the cursor. Our OpenSERP (v0.8.12) passes `start` to Google, Bing and
  Yandex; an engine that ignores it returns the first page again (already-queued pages cost nothing). Log
  `OBSERV openserp.page` (entity, start, next, reason) for every decision; metric `pages_deeper`. A stored cursor
  that is not a short ASCII number on a page boundary in range is ignored and said (`bad_page_cursor`); a failed
  cursor write is said and does not fail the search. `reset_metrics` now clears every counter (three used
  counters were never reset and carried between runs in a long-lived worker). The cursor is stored at settle time,
  before the record write: a failed write re-searches from the new page.
- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `_verify_key(context, title, url, entity_key)`; real fetch time carried) - **FIX (owner 2026-11-17) - key relevance on (URL, entity); keep page state per URL.**
  - Store the Grok relevance verdict under (full-URL hash, entity ULID), in one cache, with one
    retention constant (drop the 60-character URL key and the 30-day `search_cache` TTL for it).
  - Keep fetch state, page checksum and summary per URL (registry + `openserp_url_verdict`), so a page
    is fetched and summarized once and only the relevance question is asked again for a new entity.
  - Reuse `_verify_results_batch` (`OE:532`) for the relevance questions, so the per-entity verdicts
    batch (cost).
  - Stop stamping `fetched_at` on a cache hit; carry the real fetch time from the cached entry.
  - Cache OpenSERP search responses per query for the same window, so a re-searched entity does not
    resend every query.
- **DONE (2026-11-24) - re-check of approved finds by checksum (owner "do it", 2026-11-24).**
  `src/enrichment/find_recheck.py`, a Phase 3 step (`find_recheck`, not gated by `use_openserp`; the pipeline task
  has the AWS-mode registry and cache, the trigger Lambda does not). Affirmed and submitted finds whose page is older
  than `find_recheck.interval_days` (180) are fetched again through `url_fetch`, at most `find_recheck.max_per_run`
  (50) per run, oldest first. The TEXT checksum (`find_pages.text_sha256`: active content, markup, whitespace
  dropped) is compared with the kept page's. Unchanged: recorded, no Grok. Changed: the new page is kept and queued
  as a NEW find of the same entity (`recheck_of`, `previous_page_sha256`, `previous_summary`; once per page
  revision, `enqueue_find(revision=)`); the approved find, its page and its Phase 0 source stay (the cited
  version; slugs never change; the URL's page pointer is not moved, so cached summaries keep their page); the
  relevance verdict is carried from the approved find (`relevancy_from`; the review line says "not re-judged"), no
  Grok request. A changed find is not checked again (its new version is, once approved). Dead (gone, archive-only,
  or registry-dead): recorded with the date first seen dead, kept page intact, checked again after the interval.
  Transient: retried in 14 days (state kept), claim released; a change that could not be kept/queued: 1-day
  backoff. The comparison is of text only: a changed link or image with the same text is not a change. Records: `find_recheck_v1` per find id (10
  years) with the last 10 states. `OBSERV find_recheck.summary` per run. Supersedes the plan below (written before
  finds went to the queue: it updated entries on entities, which no longer hold finds).
- **SUPERSEDED (see above) - DECISION (owner 2026-11-17): a good URL is re-checked by checksum, and changed pages are
  updated.** At the re-check date:
  - Fetch the page through `url_fetch.fetch` (registry, politeness, SSRF checks, Wayback fallback) and
    hash the content (reuse `fetch_review._content_sha256`, `src/enrichment/fetch_review.py:464`; one
    helper, DRY).
  - Same checksum: no Grok request; stamp `last_checked_at` and keep the summary.
  - Different checksum: store the new checksum and `content_changed_at`, re-summarize, and update the
    entry on every entity that holds the URL (replace, not append), keeping the previous summary and
    checksum in a `history` list for provenance. Once the URL-review queue is in place, a changed page is
    re-queued for human review instead of being applied directly.
  - Dead or blocked: `url_registry.record_dns_failure` as today; mark the entry `status: dead` with the
    date, and keep the Wayback copy if there is one; never delete the citation silently.
  - Each entry gets `content_sha256`, `last_checked_at`, `status` (`live` | `changed` | `dead`). Normalize
    the HTML before hashing (strip scripts, ads, timestamps) so a page that only rotates its boilerplate
    does not count as changed.
  - OBSERV per run: `checked`, `unchanged`, `changed`, `dead`; an actionable alert only for a
    `changed` page that is cited by a published record.
- **With the URL-review queue decision:** the review status becomes the durable record. A
  human-rejected URL is never re-enqueued (`fetch_review.reject_fetch_find`; `exclude_fetch_find` can
  exclude the whole domain); an approved one is submitted once (global content-hash dedup in
  `submit_affirmed_batch`). The enqueue helper must check the queue for the (URL, entity) pair before
  adding it.

#### Step: link_asset_review (PHASE3_MAP §1 step table, §4.4) (moved here from Group 9)

- **DONE (2026-11-20; once-per-link since 1.2f, now through `src/utils/find_queue.enqueue_find`, tests in
  `tests/test_m4_link_assets.py`, `tests/test_find_queue.py`) HIGH - every Phase 3 run queues the same links again.** Each enqueue is a new event with a new ULID
  (`fetch_provenance.record_fetch_event`, key `fetchevent#<ulid>`); nothing checks for an existing
  pending, approved or rejected event with the same `url_key`. So each run duplicates the queue, and a
  link a human rejected comes back. Fix (DRY, with the shared enqueue helper): look up `url_key` (+
  entity) before enqueueing; a rejected or submitted link is never re-queued.
- **DONE (2026-11-20: `link_relevancy.should_enqueue_link`: Grok judges every link, a trusted source too,
  and only YES is queued; UNKNOWN / unusable / error / no client = `undecided`, not queued) HIGH - links skip Grok
  or are queued "when in doubt".** `link_relevancy_whitelist` is `ibiblio.org`
  (`config/domain_blacklist.yaml:87`), so every HyperWar link is queued with no Grok verdict; a missing
  client, an error or an `UNKNOWN` answer also queues (`link_relevancy.py:71-92`, `:111`, `:121`).
  Owner rule (2026-11-17): Grok validates every link before a human sees it (recorded in the footnote
  entry; the fix goes into `should_enqueue_link`).

#### Wikipedia / Grokipedia footnote links (owner question 2026-11-17) (moved here from Track P)

- **Same rule for every URL finder** (OpenSERP, Archive.org, Gutenberg, Grok LLM
  search, map URLs, footnote links): Grok judges relevance first, a positive verdict goes to the
  URL-review queue, a human approves, approval submits to Phase 0. One shared helper does the
  judge-then-enqueue step. **No link is ever shown to a human without a positive Grok verdict.**

#### Cross-cutting: every URL a Phase 3 step finds goes to human review (owner 2026-11-17)

- **HIGH *refactor* - DECISION: the URL-review queue applies to every find that has a URL, not only
  OpenSERP.** That covers OpenSERP pages, Archive.org and Gutenberg copies found by `bibliography_resolve`,
  Grok LLM-search URLs, and map URLs (NARA records and HyperWar volumes are trusted sources: see
  `trusted_sources` under intra_corpus_links). Approval submits the find to
  Phase 0 through `fetch_review.submit_affirmed_batch`. One shared enqueue helper (the OpenSERP entry
  above) is called by every finder. Current behaviour, verified in code:
  - **DONE (2026-11-20: `fetch_provenance.FIND_PROVIDERS`; `nara`, `archive-org`, `archive-solr` and `gutendex`
    search calls are provenance only; 76 old pending search-call items remain in `dev-wwii-api-cache`: 72
    `archive-solr`, 4 `nara`, to be rejected with the owner's go-ahead).** The queue gets search calls, not finds. `recorded_fetch` (`src/utils/fetch_provenance.py:185`)
    records each request with `outcome=HIT` for any 2xx status (`:256`), and `_initial_review_status`
    (`:64`) makes that `pending` for `nara`, `archive-org`, `archive-solr`, `gutendex` and `wayback`. The
    `endpoint` is the search API (`catalog.archives.gov/api/v2/records/search`, archive.org
    advancedsearch, gutendex), so a reviewer sees one item per successful query, including queries that
    matched nothing, with no link to the BibliographyID and no Grok relevance verdict.
  - **DONE (Group 3 step C, 2026-11-21) - the finds go to the review queue.** `src/enrichment/bibliography_finds.py`:
    every verified copy is queued (providers `nara-find` / `archive-org-find` / `gutenberg-find` / `openserp-find` /
    `llm-find`, origin = the BibliographyID, query = the citation); the record waits as `search_status: pending`
    (skipped while a find awaits a human; an unreadable queue reconciles nothing and searches nothing). On a later run
    an approved find becomes `resource_urls` + a `source_metadata.findings` item with its `fetch_event_id` and
    `verified_by: grok+human`; a record whose finds were all rejected is searched again and never shown a rejected
    URL twice; a find the queue cannot store is an outage (retried). Record-group facts (`archive_reference_number`,
    address) still go on the record at once. A NARA find carries what a download would fetch (`download.naId`,
    `object_count`, a sample of `digitalObjects` URLs, formats; `None` when the lookup failed, never 0); an approved
    NARA record with 0 scans is `availability: archive` (paper only). Owner 2026-11-21: NARA finds are reviewed
    like any find (machine-gathered = untrusted) and a human starts the download. API addresses are never queued.
    The old behaviour, for the record:
  - **The finds bypass review.** `bibliography_resolve` writes each verified Archive.org / Gutenberg /
    NARA URL straight into the record's `resource_urls` and `source_metadata.findings`
    (`BR:330-336`, `BR:677-682`); nothing is submitted to Phase 0.
  - Fix: enqueue the found item URL (with BibliographyID or entity ULID, provider, query, Grok verdict),
    stop `recorded_fetch` from enqueueing search calls (provenance only), and keep `resource_urls` for
    approved finds (or mark the pending ones).

#### Older backlog - LOW list

- STALE (audit 2026-11-25: `fetch_review._find_content_bytes` no longer reads a local file from a queue item; `find_pages.load` checks the checksum) - **[LOW · security-hardening · phase3 review follow-up 2026-11] `fetch_review._find_content_bytes` containment-root
  check** — the read is now 25 MiB-capped (PR #712) and the stored `quarantine_path` is basename-normalized at the write
  side (`source_retrieval.py` uses `Path(urlparse(url).path).name`), so traversal risk is LOW. Defense-in-depth: add a
  `p.resolve()`-under-quarantine-dir assertion in case a future caller stores an unsanitized path into the event.

#### 2.1 OpenSERP redesign (the measured CPU bottleneck — 98.7%) (from section 2)

- **[TODO · owner 2026-11-04 · DESIGN] Web interface to SUBMIT and REVIEW sources - both what
  Phase 3 finds AND new documents / sites (a PDF, a scan, a transcription site, an archive
  collection) that a user or operator brings - the path for expanding the knowledge base WITH
  provenance.** Goal: grow the corpus from Phase 3's discoveries (OpenSERP PDF/EPUB documents,
  Grok-proposed HTML references, NARA/bibliography resolutions) and from directly submitted
  documents and websites, all through ONE review gate, with every accepted item carrying its
  provenance end to end (where found, by what query/resolver and version, who reviewed it and
  when, the decision and reason, source URL + content hash, license/copyright status, and for a
  second copy of an existing work its edition/printing - the newer printing is deferred to,
  especially for people's names). Start from the human ADD / DISCARD(>=90-day) / NEVER gate in
  `docs/current/design/OPENSERP_SCOPE_REDUCTION.md` and the dedup-UI pattern (§1.4); an accepted
  document enters Phase 0 like any upload (scanned PDF -> Chandra; a transcription of a book we
  already hold -> `scripts/crosscheck_pdf_html.py` against it); a submitted SITE needs a
  site-level record too (owner, terms/license, crawl scope, which pages were taken and when).
  Open questions: authentication for
  submitters, static-site hosting vs API Gateway (Phase 2 of the architecture plan), and how
  review decisions are stored (versioned, auditable).

#### 2.2 NARA resolution redesign (correctness) (from section 2)

- **[HIGH · feature] Acquire + process positively-verified source documents (NARA / archive.org /
  OpenSERP).** Download the document, preserve the original under `source/` (existing Glacier-IR
  lifecycle), convert via Phase 0, process via Phase 1→3; the record flips `held_unprocessed` →
  resolved/local. Pluggable fetcher REGISTRY keyed by `search_source`; human-review gate scaled by
  FORMAT+SIZE (NARA page-image sets ≥50 → review; PDFs → review by default; text → auto-process);
  SEPARATE opt-in pass (config-gated); idempotent by naId/item-id; auto-acquire only `public_domain`.
  S3-NATIVE (idempotency = presence of `source/<search_source>/<id>/`, no Dynamo). NARA budget = 10k
  queries/MONTH (bumpable to 150k; downloads quota-free) → persist `digitalObjects` at RESOLVE time so
  acquisition doesn't re-spend a query; add an OBSERV counter.

#### 2.4 URL-sourced enrichment + dedup (from section 2)

- **[HIGH · provenance] URL-sourced enrichment + 90-day URL registry — FINISH wiring.**
  `url_hygiene.py` + `url_registry.py` DONE (SSRF-safe clean_url, DynamoDB `url#{sha256}` 90-day TTL),
  and `enrich_places.py` is PARTIALLY wired (`should_fetch_content` + register). REMAINING: wire the
  other callers (enrich_groups / openserp / grok-cited-wiki) to register/should_examine + require
  Grok-cited URLs + fetch-then-evaluate relevance. OPEN: drop vs flag (`source: grok_unverified`)
  facts with no cited URL.

#### [MED·dedup] NEAR-duplicate content detection (MinHash/LSH) — same text across two domains, not byte-identical (from the end of this file)

We now have (a) GLOBAL EXACT content dedup at submit time: `fetch_review._register_content_hash_if_new`
claims `contenthash#<sha256>` across ALL sources/domains/titles, so byte-identical content submitted
from two different domains (or re-submitted under a host-derived title) is caught and skipped
(`deduped` count). What this does NOT catch: NEAR-identical pages — the common real case where the
same article at domainA vs domainB differs only in boilerplate/ads/whitespace/tracking params, so the
sha256 differs and both pass. The existing lexical tools (SequenceMatcher edit-distance, Jaccard
token-overlap, Grok same/different classifier) run on short strings (names/titles), NOT on document
bodies, and we have NO vector-embedding/cosine or MinHash path.

FIX (b): add a MinHash + LSH near-duplicate gate over document SHINGLES at affirm/submit (and reuse
for book submissions). Sketch: shingle the quarantined body (k-word or char n-grams) -> MinHash
signature -> query an LSH index (keyed in the same DynamoDB cache table, e.g. `contentlsh#<band>`
buckets) for an existing signature with Jaccard >= threshold (~0.8) -> on hit, skip/merge instead of
ingesting a second near-copy; on miss, add the signature and proceed. Keep it FAIL-OPEN (a borderline
score never blocks a legit submit) and pin `datasketch` at an exact version (MinHash/MinHashLSH). An
optional later tier: sentence-embedding cosine for PARAPHRASE-level (semantically-equal but lexically
different) dedup — heavier, only if paraphrase dup becomes a real problem. Ref: the user's text-similarity
survey (Jaccard/Euclidean/Cosine + TF-IDF/Word2Vec/Sentence-Transformers); MinHash/LSH is the scalable
near-dup tool for document bodies, which that survey does not emphasize but is the right fit here.
Ties to: fetch_review.submit_affirmed_batch (where the exact (a) gate already lives).

#### LOW: recorded_fetch redirect-bounce residual (Phase-2 security DiD) (from the end of this file)

recorded_fetch now gates the endpoint host via clean_url (rejects private/metadata/loopback), but a
trusted host that open-redirects could still bounce to an internal address. Flipping
allow_redirects=False globally would break the many callers relying on the implicit True for
legitimate redirects, so deferred: either re-validate each redirect hop's host, or set
allow_redirects=False per-caller where redirects aren't needed.

### Group 4 - Phase 3 wrapper, preflight, download (before step 1)

**Test:** restore, run; barrier wait and stamping logged; preflight retries then stops when Grok is
down (D8).

#### Step: EP run_phase preflight (PHASE3_MAP §1 "ECS wrapper")

Order (`EP:962-1003`, `main` 6dafabcc): NAT lease -> `_ensure_nat_if_needed` (nat-manager, up to 6
tries, abort if never ready) -> `_clear_title_cache_if_reprocess` -> `_load_secrets` (Grok key, NARA key)
-> `_preflight_credit_check` (1-token request; 402/403-credit or 401 aborts) and
`grok_models.preflight` (every configured model listed and served as itself; a missing one aborts) ->
`_preflight_notification_subscriptions` -> `_preflight_runtime_tables` -> `_patch_config` ->
`_start_openserp_if_needed`.

- Not checked at preflight: the NARA key (warning only when missing), OpenSERP (see "was gap 1"),
  Nominatim. These are separate questions with different effects (owner decisions D8b-D8d, top of file): a missing NARA key
  skips NARA for the archive-path records (DECIDED 2026-11-17: leave those records unresolved for the next
  run instead of resolving them through other sources, and alert with the count); an unreachable OpenSERP stamps entities searched ("was gap
  2"; DECIDED 2026-11-17: Phase 3 stops until OpenSERP is available, stamps nothing, alerts, and the
  book stays queued: the task exits, keeps `pending#enrich#<book>`, and the reconcile retries it, with a
  retry cap and an alert at the cap (needs the paginated queue reader first). The same applies when
  OpenSERP fails mid-run (breaker opens): the whole phase stops, nothing is stamped for the entities in
  flight, completed work is uploaded, and the re-run must skip work already done); an unreachable Nominatim sends every place to the paid Grok geocode fallback
  (`places_grok_geocode.cascade_geocoder`, `:792`, tries each geocoder in turn) with no alert. DECIDED
  2026-11-17: skip geocoding for that run (places stay un-geocoded, are not stamped as attempted, and are
  retried next run) with one actionable alert; the Grok fallback is used only for places Nominatim answered
  but could not locate.
- **LOW - "preflight unverified" proceeds even when Grok is unreachable.** Any exception other than the
  ones above is `OBSERV preflight.unverified status=warn` and the phase goes on (`EP:844-852`). Live: Phase 2
  logged it with a connection error to `api.x.ai` on 2026-11-12 and 2026-11-14, right after NAT reported
  ready, so the phase started with no egress. DECIDED (owner 2026-11-17): retry the probe after a short
  wait and stop the phase with an alert if it still fails.
- **LOW - OpenSERP start can hold the task up to 12 minutes before any work.** `_start_openserp_if_needed`
  polls 72 x 10 s for the task IP (`EP:774`) before `_download_inputs`; NAT and the Fargate task are
  billed meanwhile, and OpenSERP is not needed until step 6. Scale it up here and discover the IP just
  before the OpenSERP group.
- **LOW - two copies of the 1-token probe.** `_preflight_credit_check` posts its own request
  (`EP:808`) and `grok_models.preflight` posts the same probe per model (`src/utils/grok_models.py:199`).
  Fold the credit/key checks into `grok_models.preflight` (DRY).
- **MED - `_clear_title_cache_if_reprocess` deletes nothing on ECS, so a reprocess reuses the old Grok
  answers.** Purpose (`EP:546`): on a reprocess (`processing.force_reprocess`, a non-empty
  `processing.reprocess_types`, or `REPROCESS_TITLE` = `BOOK_NAME`) clear this book's cached Grok event
  answers, so a stale or bad cached answer does not fail every re-run. It runs for Phase 2, Phase 3 and
  the OCR cross-check, and deletes the local directory `/app/cache/api/books/<book>/events/`. On ECS the
  answers are not there: `_patch_config` sets `aws.enabled=true`, so `GrokClient` uses
  `DynamoCacheBackend` (`src/grok_client.py:429`), with keys under `books/<book>/events` in
  `dev-wwii-api-cache`; the local directory holds only batch JSONL and rejected answers (`EP:3539`
  comment), and nothing downloads cached answers into it. Effect: the reprocess flag does not refresh the
  event answers it is meant to refresh. Phase 3 also has no book-scoped cache to clear (it sets no
  `current_book`, "was gap 26").
  DECIDED (owner 2026-11-17): a book is normally not reprocessed, and when it is, it is soon after. So drop
  the reprocess purge (remove `_clear_title_cache_if_reprocess`) and give the **Grok book results** -
  the per-book answers under `books/<book>/<type>#...` (events, weather, logistics, casualties,
  supplemental, equipment; `GrokClient.BOOK_CACHE_TYPES`, `src/grok_client.py:499`) - a sliding expiry:
  stamp each entry's last access and delete it 10 days after that (today: `ttl` = created + 90 days,
  `src/utils/cache_backend.py:119`). Refresh `ttl` on a hit at most once a day per key (a hit must not
  become a write each time); preload reads do not count. Other cache rows (global Grok types, `search#`,
  `openserp_url_verdict`, `url#`) keep their current lifetimes. A book re-run after 10 days re-requests
  from Grok (accepted cost); `phase_snapshot.py restore` does not refresh TTLs (owner, D9-3). Rows written
  before the change carry created + 90 days: bring them under the 10-day rule when first touched.
  Value at stake (Phase 2 backup key list, 2026-11-17): `books/USA-E-XChannel/events` holds 53 paid
  event-extraction answers (plus 2,310 other per-book answers: supplemental 745, weather 647, logistics
  636, casualties 282). They let Phase 2 be re-run without paying Grok again; the local directory holds none.

#### Step: EP _download_inputs (PHASE3_MAP §1 "What EP _download_inputs does")

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `_materialize_from_dynamo` is gone; `_download_inputs` downloads unconditionally) - **LOW - remove the dead DynamoDB shortcut (owner request).** `_materialize_from_dynamo()`
  (`EP:1290-1295`) is a deprecated stub that always returns False (the DynamoDB entity store was
  removed; S3 is the only entity store). Callers: `_download_inputs` (`EP:1313`) and
  `_download_dedup_data` (`EP:2849`) (trace_path). In `_download_inputs` the `config.yaml` read for
  `processing.force_reprocess` (`EP:1311-1313`) exists only to skip the stub, so it goes too. Remove
  the function, both calls and that read; the S3 download is then unconditional. Verified: function
  body is `return False`.
- **LOW - the wait timeout equals the reconcile's own run time.** The last reconcile ran 300.1 s
  (`_run.json` started 22:43:58 UTC, barrier `completed_at` 22:48:58 on 2026-11-16) for one book; the
  default wait is 300 s. A Phase 3 that starts while a reconcile is running (concurrent books) will
  time out and read a half-merged bibliography. The reconcile downloads the whole `output/bibliography/`
  prefix, so its time grows with the corpus while the timeout does not.
- **LOW - the per-book barrier is dead code.** Only the full-corpus `_all` barrier is ever published
  (one caller, `EP:2926`). The wait still polls `manifests/reconcile_complete/<BOOK_NAME>.json`, its
  docstring says "a per-book reconcile publishes the book key", and `_clear_reconcile_barrier`'s
  default key is that book key: nothing writes it.
- **LOW - the barrier body names a book.** The `_all` barrier records `"book": "USA-E-XChannel"`
  (`EP:3093` writes `BOOK_NAME` of the dedup task) although it is the cross-book barrier.
- **LOW - `canonical_count` is never compared.** The barrier records how many canonical files the
  reconcile published (`_publish_reconcile_barrier`, "so it is comparable with Phase 3's download
  coverage"), but `_observe_bibliography_download_coverage` (`EP:1629`) compares the S3 listing with
  the local count and never reads it; it is only logged (`EP:1460-1466`).
- FIXED IN CODE, NOT YET VALIDATED (2026-11-25: the disable/re-enable is removed, and so is `lambda:Put/DeleteFunctionConcurrency` from the Lambda and ECS task roles, its only use; `tests/test_schema_stamp_entity.py`) - **MED - schema stamping switches the whole pipeline's trigger off for a local-only job.**
  `_stamp_schema_versions` (`EP:3690`, run by every Phase 3 task right after the download) sets the
  trigger Lambda's reserved concurrency to 0 (`EP:3708`) while it rewrites files on the task's local
  disk, and removes the limit in a `finally` (`EP:3756`). Stamping touches no S3 object (the files
  reach S3 only at the later syncs), so the disable protects nothing. While it lasts, every pipeline
  event (uploads, phase-complete messages) is throttled and depends on the sender's retries; if the
  task is killed during stamping (OOM, SIGKILL) the `finally` never runs and the trigger stays off
  with no alert, so the pipeline silently stops starting anything. Fix: drop the disable/re-enable.
  Verified in code; for the current bibliography it rewrites nothing (all 2,035 records are already
  at 2.29).
- **LOW - stamping hides failures and bypasses the write guard.** `_stamp_file` (`EP:3664`) catches
  every exception and returns 0 with no log, so an unreadable record is skipped silently, and it writes
  with `os.replace` instead of `write_json_with_lock`, so a stamped record is not schema-checked.
- **LOW - a short bibliography download is only a log line.** `_observe_bibliography_download_coverage`
  logs a SHORTFALL warning (`EP:1679`, with a good cause analysis) but sends no alert, and a failure of
  the check itself is logged at debug (`EP:1687`).
- ***refactor* - the barrier exists only because bibliography is written as per-task shards that a
  later corpus-wide pass must merge.** Merging at write time (conditional writes on the canonical
  `bib_<hash>.json`) would remove the reconcile pass, the barrier, the run marker and the wait.

#### Carried over from PHASE3_MAP.md §6 (found by the 2026-11-17 documentation review) (moved here from Group 11)

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `_reset_openserp_searched` is gone; `openserp_worker` honours the recheck window) - **MED (was gap 6) - `_reset_openserp_searched` defeats the 90-day gate.** People and equipment with
  no hit are searched again on every Phase 3 task (`EP:3583`). Grok verdicts are cached but the queries
  are not, so each repeat pays the 5 s sleep per query. It also writes with `write_text`, outside
  `write_json_with_lock` and its schema guard.

#### Older backlog - HIGH list

- **[LOW · verify] Phase-3 reconcile barrier fix (run-id marker) is unverified on AWS.**
  Fixed in code (empty `BOOK_NAME` key; freshness by run_id marker `manifests/reconcile_complete/_run.json`). Confirm on the
  next dev E2E: Phase 3 logs `reconcile.barrier_seen via=run_id` (no 300s `barrier_timeout`). Residual gap: a Phase 3
  launched BEFORE the reconcile clears the previous marker+barrier sees a consistent old pair; fully closing it needs the
  orchestrator (SFN/ECS overrides) to pass a run_id to both tasks.
- **[LOW · cost] Phase 3 downloads/uploads `output/images/files/` bytes** now that `images` is a Phase 2/3 entity dir
  (unscoped runs only; scoped runs pull manifested JSON). Consider syncing only `*.json` and fetching bytes by URL.
- **[MED · design] The real "dedup complete" path launches Phase 3 for ALL books with NO `BOOK_NAME`** (`trigger_handler.py`
  DEDUP_COMPLETE_TOPIC). Everything Phase 3 reads from the source documents (in-doc maps, image->person/place links, link review)
  only worked for book-scoped runs until the unscoped branch started downloading `output/content/` (2026-11-07). Consider
  whether the unscoped whole-corpus run should re-run paid Grok steps (image-person, link review) over every book each time.

#### Merge scripts: review accuracy and schema compliance (owner 2026-11-21)

- **MED - review every merge path and validate it against the current schemas.** In scope: the pipeline merges
  (`src/dedup/merge.py` people + generic, `lambda_handlers/dedup_ui_handler.py`, the bibliography reconcile
  `src/extraction/bibliography.py`) and the manual scripts (`scripts/consolidate_people_groups.py`,
  `scripts/merge_dates.py`, `scripts/merge_equipment.py`, `scripts/resolve_surname_people.py`,
  `scripts/resolve_title_people.py`; and decide whether the `scripts/archive/` merges - `consolidate_places.py`,
  `merge_duplicate_people.py`, `merge_duplicate_places.py`, `merge_equipment_dupes.py`, `merge_related_groups.py` -
  are deleted or kept). For each, check: (1) the merged record validates against its entity schema at the current
  version (the manual scripts write with raw `json.dump`, bypassing the central write guard: no validation, no
  `_schema_version` / `_last_updated` stamp, no primary-key repair - route them through `write_json_with_lock`);
  (2) every field of the absorbed record is kept or deliberately dropped (e.g. `merge_equipment_data` merges
  `mentions` but the equipment schema's mentions field, aliases, images and identity fields are not checked;
  `consolidate_people_groups._merge_into` handles `event_mentions` and members only); (3) references to the
  absorbed id are repointed everywhere they can live (`update_event_refs` covers event sub-events; check entity
  cross-links, the review queue, maps, images); (4) a merge pointer (`src/utils/id_aliases`) is stored before the
  file is deleted, and references are repointed only after it (2026-11-21: the pipeline merges and the three
  manual merge scripts; a file whose pointer fails is kept with its own id, so a re-run can point it; not the
  archive scripts); (5) the survivor is written before anything is deleted (fixed 2026-11-21 in
  `consolidate_people_groups` and `merge_equipment`, which deleted first); (6) S3 and pointers: a local-only script
  leaves the deleted record on S3, and with AWS off its pointers go to the local `output/_id_aliases.jsonl`, not
  the `{env}-wwii-id-aliases` table - say how both are synced (or require AWS mode for a merge); (7) tests: run each on a
  copy of production data and validate every output record. `resolve_*_people.py` only rename (PersonID kept) but
  skip silently when the target file exists.

#### Older backlog - MED list

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `_download_s3_file(optional=...)` emits `download.optional_absent status=ok`; not checked that every tracking key passes it) - **[MED · observability-precision] download.file_missing cries wolf on expected-absent TRACKING files.** On every clean-slate/
  first run, Phase-2 download lists then 404s on index.json / .processed_events.json / manifests/run_scope/<book>.json — all
  TRACKING/index files that legitimately don't exist yet — and each fires OBSERV download.file_missing status=ERROR ->
  Slack. Non-fatal (run proceeds, only the parsed+event files matter) but noisy + indistinguishable from the REAL signal
  the OBSERV was built for: an ENTITY/PARSED file that vanished between list and get (true corpus-shortening data loss).
  FIX (ecs_entrypoint._download_s3_file #15): classify the key — an expected-absent tracking file (basename in
  {index.json, .processed_events.json, not_duplicates.json, not_related.json} or under manifests/run_scope/) -> status=info
  (or debug), NOT error; reserve status=error (loud Slack) for *-parsed.json / *-event.json / entity record keys. Keeps the
  real data-loss alert sharp and stops the clean-slate false alarms.
- **[MED · phase3-race] Phase 3 proceeds past the reconcile barrier on timeout → late bibliography records missed.**
  Found in the XChannel-8 E2E (2026-10-28). Phase 3 logged `OBSERV reconcile.barrier_timeout ... waited=300s — proceeding (Phase 3 may snapshot before reconcile finished; a late bibliography record could be missed this run)`, then the bibliography step ran with `No bibliography files found` / `bib.resolve in=0`. The supplemental
  Phase-2 batch that would have written endnote/bibliography records was offloaded to the (disabled) batch-poller
  and never completed, so Phase 3 timed out waiting and enriched an empty bibliography. FIX: the barrier-timeout
  is currently a WARNING that proceeds silently-ish; make it a loud anomaly AND, when there are KNOWN outstanding
  queued batches for this book, either (a) block/defer the bibliography step rather than snapshot an empty set,
  or (b) mark the book "bibliography-incomplete, re-enrich pending" so a later poller-drained run fills it.
  Ties to the disabled-batch-poller [HIGH] item — a disabled poller turns this race into a guaranteed miss.
  ✅ DONE (PR #604): added canonical OBSERV phase0.converted/skipped/rejected/error + phase1.parsed/
  skipped/summary (fail-safe, +4 tests). ORIGINAL FINDING: Investigated during the XChannel-8 E2E (2026-10-28). Unlike Phase 2/3 (rich `OBSERV <comp>.<event>` +
  summaries), phase0_convert.py has 0 OBSERV lines and phase1_parse.py has 0 OBSERV lines — they rely
  entirely on the generic `ecs_entrypoint` wrapper (`[step] ...` + a success-path `phase_complete` w/
  duration) + (Phase 1 only) a single `OBSERV run_scope.record`. Gaps: (a) phase0 convert OUTCOME is a plain
  `logger.info("Converted %s -> %s (%d chars)")` (line ~174), not `OBSERV phase0.converted`; (b) the convert
  ERROR/abort paths (lines ~103/122 + the book-prefix abort) emit a plain logger.error with NO OBSERV and NO
  phase_complete — so a Phase-0 FAILURE is not greppable as a canonical anomaly (this is exactly why the
  book-derivation abort above was hard to see); (c) phase1 'Saved ...-parsed.json (N paragraphs)' / 'Phase 1
  complete' are readable `root` logs, not `OBSERV phase1.parsed`. FIX: add canonical OBSERV domain events to
  both phases (phase0.converted/skipped/error with book+chars; phase1.parsed with book+chapters+paragraphs)
  + ensure the convert abort emits an observable anomaly line, mirroring Phase 2/3.

#### [LOW·security-hardening] _download_s3_file has no path-traversal containment (ecs_entrypoint) (from the end of this file)

Pre-existing (not introduced by the stale-tree validate fix). ecs_entrypoint._download_s3_file composes
WORKDIR/obj["Key"] from the raw S3 key with no realpath containment check, so a crafted "../" key could
escape /tmp/pipeline. Keys come from the pipeline's OWN trusted bucket (low risk), but defense-in-depth:
assert the resolved local path is within WORKDIR before download_file. Flagged by the dual review of the
phase3-durable-revalidate fix; out of scope there.

# MULTIMODAL INGESTION GAPS — prioritized epic (from XChannel ch8 analysis, 2026-10-27)  ✅ COMPLETE (M1-M8 all merged, PRs #587-#594)

Source analysis: https://www.ibiblio.org/hyperwar/USA/USA-E-XChannel/USA-E-XChannel-8.html — a richly
multimodal HyperWar page used to stress-test every content type. Each item below is a concrete gap with
its code location + page evidence. Ordered by VALUE × TRACTABILITY (do top-down). The map-as-source work
(spec docs/current/design/MAP_AS_SOURCE_DOCUMENT.md, PRs #583/#584/#585) is the TEMPLATE: a non-text asset
becomes a SOURCE, an event/entity is derived, everything flows through the normal pipeline.

CROSS-CUTTING ROOT CAUSES (fixing these knocks out multiple M-items):
RC1. parser.extract_images matches only IMAGE markdown (`![alt](url)`), NOT links (`[text](url)`) and
NOT bare caption text. So linked maps/charts AND caption-only embedded photos are invisible.
RC2. No image->entity linkage model: captions name people/places but nothing records "image depicts
PersonID/PlaceID"; ImageCaptioner returns free-text + a coarse class, no structured entity list.
RC3. In-document asset links are never FOLLOWED as sources. map-as-source added WEB-SEARCH discovery,
but the author already curated the best maps/charts/MoH citations as direct links in the document.
RC4. org chart + MoH citation are unmodeled SOURCE TYPES (each a natural map-as-source analog).

#### [LOW · ops/cost, owner 2026-11-10] Manage the Grok response cache long-term (from the end of this file)

The cache-off validation default (`GrokCacheDisabled='1'`, #648) was reverted to `'0'` on 2026-11-10:
the Cross-Channel Attack run re-paid ~2,700 sync calls + 21 batch event answers with nothing cached,
and its bad chapter 8 events answer could not be inspected afterwards. Caching is now ON; manage it:

- **No poisoned entries.** A cached answer that a later check rejects must be EVICTED, or every
  re-run replays it. The events coverage check (chapter 8, 16% coverage) is the first case: the
  low-coverage answer must be evicted when it is rejected, before the re-ask. Audit the other
  validate-and-resubmit paths (`paragraph_range_invalid`, schema failures) for the same.
- **One write path, one key scheme.** The `--retrieve-only` path (`ecs_entrypoint.py`, batch results
  -> `grok_client._get_cache(...)[id] = ...`) ignores `GROK_CACHE_DISABLED` and never sets
  `current_book`, so its entries land as bare `casualties#<h>` / `weather#<h>` instead of
  `books/<book>/<type>#<h>` (seen 2026-11-10 13:29 from the duplicate retrieve task). Route it
  through the same guarded, book-scoped write as the in-task path.
- **Fresh runs on purpose.** A per-run / per-title "fresh" option (today only `REPROCESS_TITLE`
  clears the local per-title events cache) instead of the stack-wide kill-switch; record in each
  record's provenance whether the answer came from cache.
- **Lifetime and size.** TTL is 90 days (`aws.cache_ttl_days`). DECIDED (owner 2026-11-17): the Grok book
  results (`books/<book>/...`) expire 10 days after last access, sliding; other rows unchanged (see the
  `_clear_title_cache_if_reprocess` entry in the Phase 3 review). `GrokClient` preloads the WHOLE table
  with one Scan per task: watch its size/time as the corpus grows, and scope the preload to the book's
  prefix.
- **Observability.** Cache hit/miss and the Grok spend avoided per run in the run summary / Slack
  completion message, so a silently-off cache is visible.

### Group 5 - step 1, people_groups

**Test:** restore, run; every Grok-filled unit field carries a source.

#### Carried over from PHASE3_MAP.md §6 (found by the 2026-11-17 documentation review) (moved here from Group 11)

- **MED (was gap 16) - Model-memory facts have no citable source.** Group `enrichment_data` carries
  `_source: {type:"grok"}` and no URL; place hierarchy carries no stamp. Under the provenance rule
  these are unsourced.

#### Older backlog - HIGH list

- **DONE (verified 2026-11-24) - [HIGH · extraction/enrichment] Group records have NO `group_name`/`name` field — ALL group enrichment + OpenSERP skipped.**
  Fixed by b047782b (#655: `additionalProperties: False` silently dropped group fields; `_coerce_group_schema_keys`
  strips only unmodeled keys, loudly). Evidence: the local Phase 2 snapshot of 2026-11-17 (`tmp/phase3-review/imgcheck/ people_groups/`, not in git) has `group_name` on 1,113 of 1,113 group records. Regression test
  `tests/test_find_or_create_concurrency.py::test_a_saved_group_keeps_its_name`; a group still found without a name
  is said (`OBSERV groups.enrich_skip_no_name`, and the OpenSERP no-name anomaly from fa8c92f0). Original finding:
  Found in the synchronous XChannel-8 E2E (2026-10-28): Phase 2 wrote people_groups records whose ONLY keys are
  `nationality`, `event_mentions`, `GroupID`, `_schema_version`, `_last_updated` — the unit name (e.g. "1st Division")
  survives ONLY in the filename + `event_mentions[].Sub_event_Name`, never as a top-level field. Group enrichment gates on
  `data.get("group_name")` → empty → `OBSERV groups.enrich_skip_no_name` for all 6 groups → `groups.summary needed=0 enriched=0 skipped=6` → OpenSERP never searches groups (`openserp_groups enriched=0`). FIX: Phase 2 must persist the
  group name (populate `group_name`/`name` from the extracted unit), OR enrichment must derive it from the filename/mention.
  Blocks all group web-enrichment. (Places were fine — satisfied by geocoder, `needed=0`. Link-review empty is correct:
  the source HTML has 0 links/0 footnotes.)

### Group 6 - step 2, places hierarchy, link_parent_places, geocode

Owner: dated containment (D2), create missing region/country (D3), skip geocoding when Nominatim is down
(D8d). Geocoding must run after every place-creating step.
**Test:** restore, run; parents only to coarser types; counts of unresolved / ambiguous / created.

#### Step: places hierarchy and link_parent_places (PHASE3_MAP §4.2)

How it works (`main` 2ddeffcc):

- `enrich_all_places` (`src/extraction/enrich_places.py:576`): for each place without both `continent`
  and `country` (`_needs_enrichment`, `:447`), one Grok request from model memory (`PROMPT`, `:62`:
  continent, WWII-era country, region, historical names). `_merge_hierarchy` (`:406`) only fills empty
  fields. A transient error is left unstamped and retried; a clean miss is stamped `not_found`.
- `link_parent_place_ids` (`src/extraction/places.py:611`): builds a lowercase name -> PlaceID index
  from every place's `current_name` and `aliases`, then for each place without
  `hierarchy.parent_place_id` takes the first of `region`, `country`, `continent` whose name is in the
  index (`_find_parent_id`, `:598`) and writes it.
- Live data after Phase 2 (`output/places/`, 994 records, synced to `tmp/phase3-review/imgcheck/`):
  `hierarchy.continent` on 154, `country` on 41, `region` on 0, `parent_place_id` on 0. Of the 31
  countries named, 10 have a place record.

Findings (nothing enforces the hierarchy beyond a name match):

- **DONE (2026-11-24) - HIGH - a parent is chosen by name alone.** `places.link_parent_place_ids` /
  `_find_parent_id`: a parent must be a container (region/state < country < continent) coarser than the child;
  of the hierarchy field's own type first, else any coarser container the field names (a mislabelled field -
  `country: Devon` for the region Devon - still links, counted `field_mismatch`); every place with a name or
  alias is a candidate (no last-one-wins); several candidates = `ambiguous` (not guessed; warned with the names);
  a link closing a cycle is refused; outcomes counted (`OBSERV places.parent_link linked field_mismatch ambiguous cycle not_found refused`). Dry run on the 2026-11-17 Phase 2 places (994): 123 linked (old: 127), 4 field
  mismatches, 46 not found; the 5 links that changed were wrong before (3 continents under Europe, Yalta under
  the Crimea peninsula, the Meuse under the city of Liege). Tests `tests/test_place_parents.py`. Original finding: No geography-type check (a town can become the parent of
  a region if it shares the region's name: Luxembourg city vs country, Georgia), no disambiguation, and
  the index keeps the last record for a duplicated name or alias (`places.py:589-592`). No cycle check
  beyond self. Fix: the parent must be a coarser `geography_type` (village/town/city < region < country
  < continent), ambiguous names go to review, and a cycle is refused.
- **ON HOLD (owner 2026-11-25): the Group 6 place items below are fixed together with Track P "Places: the
  hierarchy from the Phase 2 Wikipedia/Grokipedia lookup is guessed", in one change.** Creating parents
  from today's hierarchy strings would write wrong records (22 of the 23 missing "countries" are not
  countries; at least 10 of 35 missing-continent links are wrong).
- **MED - a missing level is skipped silently.** With no region record the town is linked straight to
  its country, and with no country record to its continent; most parents do not exist as records (10
  of 31 countries). DECIDED (owner 2026-11-17): create the missing region/country through
  `places._find_or_create_place` (as `image_place_link` already does, DRY), and count what was created.
- **MED - a parent is never corrected.** `if hierarchy.get("parent_place_id"): continue`
  (`places.py:634`): once set, a better parent (a region record created later) is never used. Re-derive
  each run, and record why it changed.
- **MED - two representations of the same edge.** The schema has `containedInPlace` /
  `containsPlace` with PlaceIDs (`src/schemas/places_output.py:111`) and no code writes them; the
  link goes into the untyped `hierarchy` object (`"hierarchy": {"type": ["array","object","null"]}`,
  `:100`), so `parent_place_id` is not validated as a ULID (fake ULIDs happened before:
  `scripts/archive/fix_fake_place_ulids.py`). Pick one (schema.org `containedInPlace`), give it a
  schema, and write the inverse `containsPlace` (DRY: one writer).
- **MED - the hierarchy has no source.** Grok answers from model memory with no citation, and
  `_merge_hierarchy` does not record which source filled each field (Phase 2 Wikipedia categories or
  Phase 3 Grok). Same class as "was gap 16" (unit facts). Record the source and date per field.
- **MED - one country for the whole war.** The prompt asks for "the WWII-era country"; borders changed
  during the war (Alsace, annexed 1940; Sudetenland 1938; the Baltic states). A single value cannot hold
  this. The map boundary model is not needed (owner, 2026-11-17); DECIDED (owner
  2026-11-17): dated containment (`containedInPlace` with `valid_from` / `valid_to`), done with the
  `containedInPlace` item above in one schema bump.
- FIXED IN CODE, NOT YET VALIDATED (2026-11-25: a second geocode pass (`_geocode_places`, stats `geocode_new_places`) runs after the document-link steps, where `image_place_link` creates places; it sends only places never attempted, so it costs nothing when none were created; `tests/test_step_failure.py`, `tests/test_phase3_geocode_wiring.py`) - **MED - places created after step 2 are not geocoded until the next run.** Geocoding runs at step 2
  (`_enrich_places_and_geocode`), but places are also created later: `image_place_link` (step 6,
  `_resolve_or_create_place`) today, and the map-vision entity writes and the missing region/country
  creation (owner decisions D1/D3) after the refactor. Run geocoding after every place-creating step, or
  geocode the places created in this run at the end.
- **LOW - region is asked only once.** `_needs_enrichment` stops at continent + country, so a place
  whose first answer lacked a region is never asked again.
- **LOW - the hierarchy-order sort does nothing.** The name index is built before the loop, so
  processing countries before towns (`places.py:623-627`) changes nothing.
- **LOW - observability.** One `OBSERV places.parent_link linked=<n>`; no count of places with a
  hierarchy but no parent found, ambiguous names, or skipped levels.

#### 2.3 People / places enrichment (from section 2)

- **[HIGH · geocoding] Phase-3 geocode MISS-RECOVERY.** On not-found: (a) native-language toponym
  retry (Farm→Ferme/Hof, Castle→Château/Schloss + Grok translate) → re-query Nominatim; (b) OpenSERP
  location-hint rescue — extract EXISTENCE+LOCATION from snippets (do NOT WWII-relevance-gate); (b2)
  EXIF-GPS from a discovered photo (guard: social media strips EXIF; sanity-check vs country); (c)
  persist the native name + region back with provenance. Bounded (~3% hard-miss, idempotent).

### Group 7 - steps 3 and 4, bibliography and bibliography_resolve

Owner: no NARA key -> leave archive-path records for the next run (D8b); NARA not-online data on the
bibliography JSON; Archive.org / Gutenberg finds through G3.
**Test:** restore, run; non-citations gone from S3; finds in the queue; NARA online copies trusted.

#### Citations lost before Phase 3 (found 2026-11-24; owner: to-do)

Both lose bibliography records silently - a provenance gap for professional historians. Deterministic (no Grok);
they take effect when a book is re-parsed and Phase 2 re-run (a pipeline run: owner approval). First step for
both: count the books and chapters affected (local, read-only).

- **TODO - HIGH - Phase 1 does not recognise some HyperWar notes sections.** In local `XChannel` chapter 6
  (`chapter6k-content.md`) the notes are written `> [[116](<#cn116>)] NEPTUNE, ... cf. [Charles H. Taylor] _[Omaha Beachhead](...#page31)_ ...`; `src/notes._find_section` returns no notes, so they stay body paragraphs
  and the parsed footnotes carry only a self-link (`...USA-E-XChannel-5.html#fn116`) with no text. Phase 2 then
  makes no bibliography record (it builds them from note text), and the citation-link and `held_in_corpus` steps
  cannot see them. Fix in Phase 1, with a test on this format.
- **TODO - HIGH - notes-only chapters never become bibliography records.** Phase 1 writes a chapter titled
  Footnotes/Endnotes only to `*-footnotes.json` / `*-endnotes.json` (`phase1_parse._process_document` ->
  `_save_footnotes_chapter`), no `*-parsed.json`. Phase 2's deterministic bibliography pass reads only
  `*-parsed.json` (`phase2_extract.py`, `rglob("*-parsed.json")`) although `extract_bibliography_deterministic`'s
  docstring says it reads `*-endnotes.json` too. Fix: Phase 2 also reads the notes-only files (or Phase 1 writes
  them in the parsed shape), then Phase 3's citation step reads them as well.

#### Step: EP _download_inputs (PHASE3_MAP §1 "What EP _download_inputs does") (moved here from Group 4)

- **MED - records the merge folds into another stay in S3 as duplicates.** The reconcile's near-title
  pass merges whole canonical records (`bib_<a>.json` into `bib_<b>.json`) and deletes the merged-away
  file locally (`_persist_merged_bib`, `src/extraction/bibliography.py:1039`, unlinks every file of the
  group except the one kept, line 1057). The S3 cleanup `_delete_orphaned_bibliography_shards` (`EP:3119`) only deletes names
  containing `__` (shards, `EP:3131`), so a merged-away canonical record is never removed from S3. Found
  2026-11-17: S3 holds 2,035 records; the 2026-11-16 reconcile kept 2,029 (barrier `canonical_count`
  2,030 includes `review_queue.json`); re-running `reconcile_bibliography_dir` offline on a copy of the
  S3 set folds 8 more, e.g. "V Corps G-3 Journal", "Seventh Army, KTB Anlagen 1.I.-30.VI.44", "AEAf
  Overall Air Plan, 15 Apr 44" (list: `tmp/phase3-review/bib-reconcile-dryrun` vs
  `tmp/phase3-review/bibliography`, not committed). Effect: Phase 3 resolves each duplicate separately
  (paid NARA/OpenSERP/Grok lookups) and the site would show a citation twice, one copy without the
  merged mentions. Fix: delete every S3 key in `output/bibliography/` whose basename the reconciled
  local set no longer has (shards and merged-away records), and repair the 8 now.

#### Step: bibliography_resolve (PHASE3_MAP §4.3)

`BR` = `src/enrichment/bibliography_resolver.py`.

- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `_paper_only` sets `availability=archive` for 0-scan NARA finds; `search_status` still `resolved`, not `reference_identified`) - **MED - a NARA catalog match is recorded as "online" even when nothing is digitized.**
  `_verify_nara_hits` (`BR:1772`) returns the catalog record page `catalog.archives.gov/id/<naId>`
  for the first Grok-verified hit (`BR:1826`) whether or not NARA holds scans; the scan count
  (`_nara_digital_object_count`) is only logged (`OBSERV nara.match online=0|1`). `_apply_resolved_url`
  (`BR:325`) then sets `availability: "online"` and `search_status: "resolved"`. A record that NARA
  only describes (paper at College Park) thus reads as available online. Fix: store the scan count /
  an `online` flag on the finding, and set `availability: online` only when scans exist (else
  `archive` + `reference_identified` with the catalog link as a finding aid).
- **LOW - FIX (owner) - one physical address for every record group, and it overwrites a better one.** `_identify_record_group` (`BR:586`) writes
  "National Archives and Records Administration (NARA), College Park, MD 20740, USA" for any record
  group found. Some groups are held at other NARA buildings (believed, e.g., RG 45 at the National
  Archives Building in Washington; per-group holdings not verified). Worse, when no online copy is
  found it OVERWRITES a better address: `_enrich_from_biblio_note` first sets
  `archive_physical_address` from the source volume's own Bibliographical Note (the authoritative
  holding, `BR:261`), then `_apply_result` applies the record-group result with `entry.update(extra)`
  (`BR:311`), replacing it with the generic College Park text. Fix: a holding location per record
  group in the lookup table, never overwrite a holding taken from the note, and leave the address
  empty when unknown.
- **FIXED IN CODE, NOT YET VALIDATED (2026-11-27, D13 slice a: `bibliography_resolver._search_in_order` / `_SEARCH_ORDER`: archival NARA -> archive.org -> OpenSERP; book and untyped published work archive.org -> Gutenberg (skipped when in copyright) -> OpenSERP; article archive.org -> OpenSERP; Grok last, only when nothing was found; every verified copy kept; each source asked once; Amazon only when no copy was found. QA: compare the sources of finds per kind on the next Phase 3 run.) LOW - owner - search order.** Archive path and generic path (`_search_online_sources`, `BR:606`) run
  NARA, OpenSERP (`BR:630`), Archive.org, Gutenberg, then the Grok LLM search only if nothing was found.
  Wanted (owner, 2026-11-17): record group, NARA, Archive.org, Gutenberg, OpenSERP, Grok. OpenSERP keeps
  running even when an earlier source found a copy: a second location is wanted (no short-circuit).
  All four keep every verified finding; the order decides which one is the primary URL.
- **LOW - findings: several locations fit, but their kind is not recorded or checked.** Checked
  2026-11-17: `resource_urls` is a list of URL strings and `source_metadata.findings` a list of
  `{url, source}` (`_aggregate_findings`, `BR:676`), so any number of locations, several of one source
  type included, fit the schema (`src/schemas/bibliography_output.py`). But `source_metadata` is
  free-form (`additionalProperties: true`), so a finding's shape is not validated, and nothing says what
  a URL is: a digitized copy, a catalog/finding-aid record (NARA without scans), or a bookseller listing.
  The resolver also keeps only the first verified hit of NARA and of OpenSERP (Archive.org, Gutenberg:
  up to 3). Fix: a schema-defined `findings[]` item `{url, source, kind, digital_objects, verified_by}`.
- **FIXED IN CODE, NOT YET VALIDATED (2026-11-27, D14: `_content_checked` fetches each archive.org / Gutenberg / OpenSERP find safely and has Grok check the page against the citation before it is queued; a failed check drops it. NARA finds are their catalog record (title + series check, scan vision check); Grok's own search was already content-checked. Cost: one page fetch + one Grok call per find. QA: count `bib.find_content_rejected` on the next run.) MED - verification strength differs by source.** NARA hits are Grok-checked on the catalog title
  and series context (`_verify_nara_match`); Archive.org, Gutenberg and OpenSERP hits on the archive
  and generic paths are Grok-checked on the result title and URL only (`_verify_openserp_match`,
  `BR:1077`, via `_collect_verified_candidates`, `BR:864`), and accepted UNVERIFIED when there is no
  Grok client. Only the Grok LLM search and the book and article paths fetch the page and check its content
  (`_verify_url_content`). A title-only check can accept a page that merely names the document (a
  catalogue entry, a bookseller listing). Fix: content-verify every positive finding, as the LLM path
  does.
- **MED - owner - verify each citation's candidates in one Grok request.** Each candidate costs its own
  Grok call today (NARA, Archive.org, Gutenberg, OpenSERP, each up to 3-5). Batch all candidates of one
  citation into one verify prompt (one answer per candidate). `_verify_results_batch`
  (`src/enrichment/openserp_enrichment.py`) already does this for OpenSERP enrichment but has no caller.
- **FIXED IN CODE, NOT YET VALIDATED (2026-11-27, D13 slice a: the book path uses the shared finders; the two `/search` callers were deleted.) MED - book path: Gutenberg and OpenSERP never return anything.** `_resolve_book_search`
  (`BR:1833`) calls `search_gutenberg_openserp` and `search_openserp`, which POST to `/search`, a route
  the OpenSERP server does not have (`openserp/core/server.go:207-235`; was gap 12; errors are swallowed
  at debug level). Books are in practice searched on
  Archive.org, then the Grok LLM search. (Where they do return, each hit is content-verified by
  `_verify_match` -> `_verify_url_content`.) Fix with the batch-verify entry above: route books
  through the same multi-source search as the archive path.
- **FIXED IN CODE, NOT YET VALIDATED (2026-11-27, D13 slice a: article order archive.org -> OpenSERP -> Grok.) LOW - owner - article path: add OpenSERP.** `_resolve_article_search` (`BR:1872`) searches
  Archive.org only; many papers are on `.mil` and `.gov` / education sites that OpenSERP would find.
- **DONE (2026-11-20, owner: "Amazon is to be added to the pipeline like archive.org and
  gutenberg; no expectation of a download") Amazon as a bibliography source.** It was in this
  list only as the LOW item below (a listing stored as an online copy) and the two FEATURE items
  (affiliate / BookFinder links); the search itself was never built. Now: books (and untyped
  published works, not archival records) get an Amazon listing search through OpenSERP
  (`site:amazon.com`, template `search_queries/bibliography.yaml` `amazon`; Amazon's pages are
  never fetched), gated on `supplemental_material.search_amazon` (default on) + `use_openserp`;
  candidates must be https product pages on exactly amazon.com / www.amazon.com (no userinfo,
  port, backslash or encoded characters), stored as the canonical `https://www.amazon.com/dp/<ASIN>`
  (a third party's `tag=` is never kept); the title/author put in the query lose quotes and
  operators; the same token-gate + Grok verify as the other sources (no Grok client: no listing);
  the finding is `source_metadata.bookseller` (+ a `kind: bookseller` finding), never in
  `resource_urls`, no change to `search_status`; also for books that already have a copy; the
  search is asked once per window, an empty answer included (`openserp_cache_days`, 14), and a
  found listing is never searched for again, and a search that found none is stamped
  (`source_metadata.bookseller_searched_at`, not stamped during an outage) and not repeated within
  `openserp_cache_days`, so resolved books are not rewritten every run. Schema: bibliography 2.30 models
  `source_metadata.bookseller` (url pattern `^https://www\.amazon\.com/dp/[A-Z0-9]{10}$`),
  `findings[].kind` and `bookseller_searched_at` (additive; versions are soft-coded in
  `ENTITY_SCHEMA_VERSIONS`, the pin, history snapshot and docs are the other steps). Owner
  2026-11-20: the affiliate link, BookFinder link and Open Library ISBN/edition are future
  features, not planned work. UPDATE: Open Library ISBN/edition is now BUILT, NOT YET VALIDATED (owner 2026-11-25,
  D13-Q4 / D13-Q5, 2026-11-27: `src/enrichment/book_editions.py`, bibliography 2.34 `editions`; every edition found -
  held copy, approved online copy, Open Library, Amazon listing - with where it was found; an ISBN only on the edition it
  came from; `cited` = the citation's year; Amazon now runs only when there is no copy AND no edition data. QA: on the
  next Phase 3 run, check the editions of a few known books - e.g. Harrison, Cross-Channel Attack: the 1951 Army
  edition cited, no ISBN on it, the Konecky reprint's ISBN on the reprint). Was: LOW - a bookseller listing can be stored as an "online copy", and no book data is taken from it.
  Nothing in the resolver reads Amazon (or any bookseller) pages for ISBN, publisher or edition, and an
  Amazon listing that passes the title-level Grok check is stored like a digitized copy. Owner
  (2026-11-17): Amazon is wanted (affiliate links, below), so `amazon.com` was REMOVED from
  `config/domain_blacklist.yaml` (that list drops links in link review, `src/extraction/link_relevancy.py`,
  and blocks downloads in `src/enrichment/source_retrieval.py`; the bibliography resolver never read
  it). Fix: record a bookseller listing as a `kind: bookseller` finding, never as an online copy, and
  take ISBN/edition from an open source (Open Library's API is free; Amazon's terms forbid scraping
  its pages). `_enrich_isbn` (`src/extraction/supplemental_advanced.py:282`) exists but `extract_isbn` is off by default (on in the
  `review-all-data` and `performance-optimized` profiles).
- **FEATURE - owner - an Amazon Associates (affiliate) link for books.** Construct the affiliate link
  (ISBN/ASIN + the associate tag, kept in config, not code) for a book citation, for the site.
- **FEATURE - owner - a BookFinder link for books.** Store a constructed
  `https://www.bookfinder.com/` search link (title/author or ISBN) on book citations, so a reader can find
  a copy to buy or borrow.
- **LOW - docstring contradicts the code.** `_identify_record_group` says "Ask Grok to identify NARA
  Record Group"; it calls `_identify_nara_record`, a deterministic table lookup (`BR:1398-1432`) that
  never uses Grok.

#### Cross-cutting: every URL a Phase 3 step finds goes to human review (owner 2026-11-17) (moved here from Group 3)

- **DECISION: a NARA record with no online copy is not queued; its data is appended to the
  bibliography JSON.** Record group, series, holding, physical address and NARA identifiers go on the
  record (`archive_physical_address` etc., `BR:261`), with the source of each value. This is the current
  behaviour apart from the overwrite fix already recorded ("one physical address for every record
  group"); confirm nothing is enqueued for it once the queue change above lands.
- **FEATURE - owner - a UI for sorting out NARA records with no online copy. Requirements (owner
  2026-11-17): two use cases.**
  1. *More human-driven online searches.* A list of bibliography records with a NARA reference but no
     online copy, filterable by record group, series, book and search status. Each row shows the
     verbatim citation, the deterministic record group and series, links that open the NARA catalog
     already filtered to that group, and what was already tried (sources, queries, dates, verdicts) so a
     person does not repeat it. The person can record a found URL (approved directly - no Grok checks, no URL-review queue -
     recorded as human-found with who and when, then submitted to Phase 0; owner 2026-11-17), a corrected record group or
     series, or "not online"; each edit is written to the bibliography JSON with who and when.
  2. *A research visit to NARA in Maryland (College Park, Archives II).* A pull list of the records still
     needed: grouped and sorted by record group, series, entry, container (box) and file unit, with the
     citations each one serves and how many records cite it (to prioritise). Export for the visit (CSV
     and a printable list). Status per item: needed -> requested -> pulled -> copied/scanned -> ingested,
     or unobtainable, with notes. Scans come back in through the normal intake (owner 2026-11-17): uploaded to
     `contentrepository/`, so Phase 0 (AV, OCR) and Phases 1-3 extract them like any source, with page-level
     citations. The UI uploads against a pull-list item and names the file, so the slug (filename stem,
     `src/ingestion/book_slug.py`; immutable) is set before upload, e.g. `NARA-RG407-<entry>-<box>-<folder>`.
     The source is bound to the BibliographyID it fulfils, with provenance (NARA, RG/series/entry/box/file
     unit, scan date, who), `archive_reference_number`, and public-domain license for US government
     records.
     Data this needs on each record (some exists, some is new): record group, series, entry, container, file
     unit, NARA identifier (NAID) when known, physical holding (Archives II), and a search history.
     Not yet decided: users (operator only, or contributors), and whether it is part of the URL-review /
     dedup UIs or a separate app.
     **DONE - data layer and operator script (Group 3 step F, 2026-11-21; owner: data layer and scripts first, UI later;
     statuses in DynamoDB; "locate first" items included).** `src/enrichment/nara_pull_list.py` +
     `scripts/nara_pull_list.py build|status|add-scan`. The list is built on demand from the bibliography records and the
     queued NARA finds: `exact` items (an approved NARA catalog record with 0 scans, one per naId, every citation it
     serves) and `locate_first` items (record group known, no catalog match), sorted by record group, series path,
     title, most-cited; exported as CSV (formula-safe) and a printable Markdown list. Statuses (needed, requested,
     pulled, scanned, ingested, unobtainable; notes, who, when, history) are `pull#<item>` rows in the cache table.
     `add-scan` checks the record (a merged-away id resolves to its survivor) and the file (pdf/tif/jpg/png, <= 2 GB,
     sha256), sets the immutable slug `NARA-RG<N>-<naId>[-p<N>]` before upload, writes the provenance row
     `pullscan#<slug>` first (who, scanned on, sha256, NARA ids, licence only when the person states a U.S. Government
     record), uploads to `contentrepository/nara-scans/<slug>.<ext>` (normal intake), and marks the item scanned. The
     next Phase 3 binds the bibliography record to the scan (`held_unprocessed`, `download_path`, a `verified_by: human`
     finding). Pipeline roles are denied writes to `pull#` / `pullscan#` (`cloudformation/iam.yaml`). NARA finds now
     carry the record's series path (same API reply). Left: the UI; the entry number (not seen in the catalog reply;
     recorded in the item's notes when pulled). Fixed 2026-11-22 (an earlier note here wrongly said the catalog has no box
     numbers): each NARA find keeps, from the same API reply, the record group number and series (`ancestors`), every
     container with its media type and copy status (`physicalOccurrences[].mediaOccurrences[].containerId`, e.g. "Reel
     1-009" or a box), and the reading room (`referenceUnits`); the list shows them and sorts by container; flipping a bound record from `held_unprocessed` to
     `resolved` once its scan's content exists (`output/content/<slug>/`); filling the scan's chapter meta (licence,
     provenance) from its `pullscan#` row when Phase 0 imports it; a multi-file scan is added part by part.
     **DONE (2026-11-22) - NARA scans: captured, checked, and looked at by Grok vision.** Live reply (naId 6076787, 96
     scans): `digitalObjects[]` gives `objectUrl` (direct, `catalog.archives.gov/medialive/...`, HTTP 200, no key),
     `objectFilename`, `objectType`, `objectFileSize`. Now: every scan URL must be a clean https URL on
     `catalog.archives.gov` under `/medialive/` or `/medialz/` (others dropped, `OBSERV nara.scan_urls_refused`;
     `medialive` added to `trusted_sources`); each NARA find keeps a sample of 20 scans with name, type and size, the
     total size, the types and the list's fingerprint (`manifest_sha256`), which goes on the record's finding on approval;
     the download (`acquisition_fetchers._nara_fetcher`) stops with `OBSERV acquisition.nara_scans_changed` when NARA's
     list no longer matches the approved one. Grok vision (`src/enrichment/nara_vision.py`, prompt `nara_scan_vision`,
     request-bound, batch-aware) looks at the first and a middle image page at queue time: `not_match` (every checked page)
     is not queued; `match` / `unsure` / `unchecked` (no image pages, e.g. PDF) are queued with the verdict, the reason
     and the pages for the reviewer. One catalog call per record per process (batch rounds spend no quota again). Live
     check: `tests/integration/test_nara_live.py` (`-m requires_api`, not in CI). Left: the human-started download itself;
     the full scan list is re-read from NARA at download time (fingerprint-checked), not stored; PDF scans are not looked
     at by vision (`unchecked`); a changed scan list (`nara_scans_changed`) and an approval from before fingerprints
     (`OBSERV acquisition.nara_scans_unpinned`, warns and downloads) have no re-approval step yet; the fingerprint covers
     URL + size, not file content; any UI must escape the vision `reason` (Grok text, scrubbed of control characters but
     not HTML-escaped). Scan URLs with a query, fragment, escape, `;`, `..`, backslash, other port or credentials are
     refused (counted). `clean_url` now rejects a port that is not a number instead of raising.

#### Carried over from PHASE3_MAP.md §6 (found by the 2026-11-17 documentation review) (moved here from Group 11)

- FIXED IN CODE, NOT YET VALIDATED (2026-11-25: no client or a Grok error now rejects, with `OBSERV bib.verify_unavailable` / `bib.verify_title_error`; `tests/test_bibliography_verify_fail_closed.py`) - **MED (was gap 20) - Bibliography verifier is fail-open in one place.** `_verify_match` accepts on a
  Grok error or without a client; every other verifier fails closed.

#### Older backlog - MED list

- **FIXED IN CODE, NOT YET VALIDATED (2026-11-27, D10: one term rule in `copyright_calculator.status_for`, used by `determine_license`, `supplemental_advanced` and `book_metadata.license_for`; a term ends at the END of its last year; US works published before 1978: 95 years from publication (the cutoff moves with the year), not life + 70; a publication year alone now decides a US work; `tests/test_copyright_term.py` pins the boundaries. QA: on the next Phase 3 run, count records whose `license` changed and spot-check a 1930 and a 1931 publication.) [MED · provenance/copyright] Copyright date rules have off-by-one and stale-cutoff errors (found 2026-11-06).**
  Not verified by a lawyer; these are code-vs-stated-rule mismatches against `docs/current/core/copyright/`.
  - `src/extraction/copyright_calculator.py`: for a US work with an unknown death date, only `pub_year < 1928` is
    treated as public domain. That hardcoded cutoff has gone stale: works from 1928–1930 have since entered the public
    domain, so they are now reported as `unknown`. Derive the cutoff from the current year instead.
  - Both modules treat life+70 as expired when `current_year >= death_year + 70`. The term runs to the END of
    that year, so a work enters the public domain on Jan 1 of `death_year + 71`. The code over-claims public
    domain by one year, which is the harmful direction for a citation-ready dataset.
  - `supplemental_advanced._determine_usa_copyright` has the same off-by-one for the 95-year term (`pub_year + 95`).
  - Two implementations of one rule: consolidate into `copyright_calculator` and pin it with year-boundary tests.
- **BUILT, NOT YET VALIDATED (2026-11-28, D10-N + D10-IA, bibliography 2.35; see `PHASE3_DECISIONS.md`) [MED · provenance/copyright] Owner licence rules: every record held at NARA is public domain (RG 242, 331, 549 included); an archive.org copy that is fully downloadable is presumed public domain, one that is not is presumed in copyright (owner 2026-11-27).**
  - Built: `copyright_calculator._nara_record` / `_archive_org_presumption`; `supplemental_search.archive_access` (fail closed: any lending marker, private file or DRM copy -> `borrow`); `findings[].access` written / backfilled by `bibliography_resolver._record_finding`; `license_origin: rule` marks a licence the rule may replace (`apply_license` is the one writer); extraction can no longer supply `license_origin` / `record_group` / `record_group_source` / `source_metadata`.
  - Snapshot 2026-11-28: 544 of 2,054 records move unknown -> public_domain (NARA); 0 via archive.org yet (no approved find carries `access` until finds are approved again).
  - QA on the next Phase 3 run: count `OBSERV license.changed` lines and spot-check 5 of each kind (NARA RG, archive.org download, archive.org borrow); confirm no `bib.find_access_unknown` storm; confirm a scanner-stated licence (`nara_pull_list`) is unchanged.
- **BUILT, NOT YET VALIDATED (2026-11-28, D11 status; see `PHASE3_DECISIONS.md`) [MED · bibliography/NARA] A NARA catalog entry with no scanned pages is `reference_identified`, not `resolved` (owner: it may need human intervention).**
  - Built: `bibliography_resolver._apply_approved` (paper-only -> `reference_identified`), `_fully_resolved` (not searched again), `_nothing_to_search` (review decisions before visit scans). The D11 UI use cases (D11-2 a human-found URL approved directly, D11-3 visit scans through intake) are separate.
  - QA on the next Phase 3 run: approve one NARA find with no scans; confirm `reference_identified`, no search on the following run, the record on the NARA pull list; bind a test scan and confirm `held_unprocessed` holds across two runs.
- **BUILT, NOT YET VALIDATED (2026-11-28, D7; see `PHASE3_DECISIONS.md`) [MED · bibliography] A held document beats every other source; a person can note a copy's problems (missing pages, illegible, ...) so copies from other sites can be compared.**
  - Built: `bibliography_resolver._holds_copy` / `_held_here` / `_apply_resolved_url` (held copy stays primary; online copies kept); `nara_pull_list._hold` (a scan holds a record resolved online); `src/enrichment/copy_issues.py` + `scripts/copy_issues.py` (`copynote#` rows -> `copy_issues`, bibliography 2.36); `cloudformation` denies `copynote#*` to every pipeline role (deploy needed).
  - Site requirement (security review 2026-11-28): `copy_issues` fields (`copy`, `note`, `noted_by`, `pages`) are a person's free text - HTML-escape them on the site, and put `copy` in an `href` attribute-escaped; pin it with a test when the site generator exists.
  - QA: after the deploy, note one copy with `scripts/copy_issues.py add --dry-run` then for real; run Phase 3; confirm `copy_issues` on the record and `list` shows it; remove it and confirm it comes off. Confirm a held record that gets an approved online copy keeps `download_path` / `search_source`.
- **BUILT, NOT YET VALIDATED (2026-11-28, D17 for maps; see `PHASE3_DECISIONS.md`) [MED · maps/provenance] Map URLs through human review: human-submitted and Wikipedia maps trusted; OpenSERP maps Grok-validated then human-validated; Grok maps re-checked by Grok vision then human-evaluated.**
  - Built: `src/extraction/map_finds.py` (trust, queue, `apply_approved`); `openserp_maps._process_search_result` / `grok_search_maps._process_search_result` queue instead of writing; `fetch_review.submit_affirmed_batch` skips `RECORD_FINDS`; Phase 3 step `approved_external_maps`; maps 2.28 `found_trust`.
  - Decided (owner 2026-11-28): maps written before 2026-11-28 by OpenSERP are test data - left as they are; the review page showing a map's image from its host is fine (a VPN if needed).
  - QA on the next Phase 3 run (map search on, `balanced` profile): confirm OpenSERP maps appear in the review UI as `map-find` items and no new non-Wikipedia map record is written; approve one, re-run, confirm its record with `found_trust.basis: human_reviewed`; confirm a Wikipedia find is imported with `trusted_host`; confirm nothing map-find was submitted to Phase 0.
- **BUILT, NOT YET VALIDATED (2026-11-29, D20; see `PHASE3_DECISIONS.md`) [MED · finds] Follow the same-site links on a Grok-verified page (Grok checks each link, then the page; a person decides).**
  - Built: `src/enrichment/followed_links.py`; wired in `openserp_enrichment.find_page`, `enrich_biographies._queue_suggested_urls`, `bibliography_resolver._search_in_order` (`_with_followed`); config `links.follow.exclude_sites`.
  - QA on the next Phase 3 batch run: `OBSERV followed_links.page` lines with counts; review items with `followed_from`; no NARA catalog page followed; the round count stays under `batch.max_rounds` (8) - if not, raise it.
- **TODO (owner 2026-11-29) [LOW · data governance] Redact at the book level.**
  Withdraw one book (a rights holder's request, a source found to be unreliable) from everything derived from
  it, by its slug / BookID: its events and Sub-events, the mentions it contributed to shared records (people,
  places, groups, equipment, maps, images, bibliography), its finds in the review queue, its search answers and
  embeddings, and its pages on the site and in the API. Shared records keep what other books say. The slug stays
  reserved (never reassigned, architecture rule) and the redaction is recorded with who, when and why
  (provenance). To decide when built: hide (reversible) or delete, and whether redaction can also cover part of
  a book (a chapter, a page range).
- **TODO (owner 2026-11-29) [MED · finds/provenance] Grok's own web search: queue the source URLs it returns, like OpenSERP finds.**
  Today every Grok call goes to `/v1/chat/completions` with no tools: Grok answers from memory and returns no
  sources (`supplemental_search.search_llm` and the Grok-suggested person URLs are recalled URLs, hence the
  page check before they are accepted). The xAI Responses API (`/v1/responses`) with the server-side
  `web_search` tool (and `x_search`) returns the URLs Grok actually read (`citations`: every source encountered;
  inline `[[N]](url)` citations where it used them; https://docs.x.ai/developers/tools/citations), and works in
  the Batch API (`/v1/responses` lines with `tools`). Owner rule: the source URLs Grok returns go to the SAME
  review queue as OpenSERP finds and are treated the same way (same queue, same human review, same D20 link
  following), WITHOUT a further Grok validation - they came from Grok's own search. Owner 2026-11-29: human
  validation is the same as treating them like OpenSERP links - every find is human-validated in the end.
  To build: `GrokClient` support for `/v1/responses` with `tools` (live and batch); the finding prompts
  (citation copies, person sources, maps) asking with `web_search` (optionally `allowed_domains` /
  `excluded_domains`, max 5 each); every returned citation URL -> `find_queue.enqueue_find` (provider: a Grok
  web-search find, origin: the entity's ULID), with the question, Grok's answer text and the request id as
  provenance; the existing safety gates still apply (`find_queue.is_queueable`, the link check, `already_queued`).
  Cost: search calls are billed per call on top of tokens (about $5 per 1,000 web searches; X search $5 / 1k posts,
  $10 / 1k profiles; check whether the batch discount covers tool calls) - cap calls per run and log them.

#### 2.2 NARA resolution redesign (correctness) (from section 2)

- **[HIGH] STOP using Grok to determine Record Groups — deterministic RG lookup + structured query.**
  Grok's RG determination is poor (fabricated RG/NAID; `archive_reference_number` even stored Grok's
  prose). REDESIGN: (1) RG = deterministic lookup against NARA's Record Group Explorer (static
  alias→RG map: unit records→RG 407, "MS #"/Foreign Military Studies→RG 549, Army operational→RG 338,
  HQ ETO→RG 498, Allied HQ→RG 331, War Dept→RG 165, seized German→RG 242); (2) query via the catalog
  API's STRUCTURED filters (`ancestorNaId=<RG>` + `levelOfDescription=series`) not verbatim-as-`q`;
  (3) Grok SEMANTIC ONLY. Replace `_identify_record_group`/`_identify_nara_record`; parse
  `archive_reference_number` to the bare RG.
- **[MED · owner 2026-11-25] An abbreviated unit in a note does not say which unit it is: resolve it from the
  chapter's units before searching NARA.** Green Book notes cite records by a short unit name, e.g.
  "CCR AAR 23 Dec": CCR (Combat Command Reserve) exists in every armored division, so the note alone cannot
  say whose after-action report it is, and a NARA search (unit records, RG 407) needs the division. The
  division is often not in the few paragraphs around the note marker; finding it may take knowing which
  units the chapter discusses (its order of battle). Same for CCA/CCB, "1st Bn", "Task Force X", "TF
  Hogan", regiment numbers without a division, and German "Kampfgruppe <name>". Approach (deterministic
  first, cost first):

  1. Build a per-chapter unit context from what Phase 2 already extracted: the people_groups records whose
     `event_mentions` point at the chapter's events, with their parent units (`parent_organization`); a
     combat command or battalion takes its division from there. No new Grok request when one candidate fits.
  2. When several divisions fit (two armored divisions in one chapter), use the closest mention before the
     note marker and the note's date against each unit's dates in the chapter; still ambiguous = record
     the candidates and do not guess (same rule as place parents), for human review (UI, deferred).
  3. Only then, if needed, ask Grok once per chapter with the chapter's unit list (not per note), and record
     the answer's source as model-derived.
  4. Store the resolved unit on the bibliography record with how it was resolved (`unit_resolved_by`:
     chapter_context / proximity / grok / unresolved) and the people_groups ID (provenance), and use it in
     the NARA query (`_identify_nara_record`, the structured RG 407 search above).
  5. Count it: OBSERV resolved / ambiguous / unresolved per book.
     Depends on: the Phase 1/2 citation-loss gaps (Group 7 "Citations lost before Phase 3"), which drop some
     of these notes before Phase 3 sees them.
- **[HIGH] Phase-3 bibliography resolution: re-attempt + concurrency.** (1) The resolver SKIPS records
  with a terminal `search_status` so an improved resolver never re-runs on `not_found` — treat
  `not_found` as NON-terminal (re-attempt until genuinely resolved; consider a resolver-version
  stamp). (2) Manual `aws ecs run-task` Phase-3 launches are NOT guarded by `lock#dev-wwii-phase3- enrich`, so overlapping tasks clobber `output/bibliography/*.json` (observed resolved=9 clobbered by
  stale resolved=2). Guard manual launches; run ONE Phase 3 at a time.
- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `_enrich_alt_title` runs from `enrich_bibliography`; `set_alt_title` writes both copies; the write guard blocks a mismatch) - **[HIGH] alt_title expansion not running + duplicated + not schema-enforced.** (1) The expansion
  rule (#421/#425) drives the Phase-2 supplemental BATCH (skipped/cached) and isn't clearly wired to
  UPDATE deterministic records → add alt_title expansion as a direct per-record Grok call in Phase-3
  `_enrich_bib_file` (idempotent). (2) `_build_bib_entry` keeps alt_title at top-level AND inside
  `citation` → can drift; pick a canonical home. (3) `bibliography_output.py` allows both but doesn't
  enforce they match → add a consistency check.
- **[HIGH · schema] A document must support MULTIPLE DISTINCT SOURCE ENTRIES.** Replace
  `resource_urls: [string]` with `sources: [object]`, each with url / source (nara|nara_physical|
  archive_org|hathitrust|...) / format / license+copyright_status (per-copy) / access /
  archive_reference_number / download_status. `source=nara` ONLY from a REAL catalog API hit (never a
  Grok "RG…"). Precedence: local holding → online repos → physical NARA visit LAST (`nara_physical`,
  `access=physical_only`, RG/series/box/folder — a resolved-with-location outcome). Additive + version
  bump + fingerprint re-pin.

### Group 8 - step 5, document media (in_doc_map_links, image_map_vision)

Owner: maps store appearance links only (D1).
**Test:** restore, run; Map records carry `depicted`; new places/units link to the MapID; a second run
sends no map to Grok again.

#### Step: in_doc_map_links, image_map_vision (PHASE3_MAP §4.4)

Code at `main` 17fe5296. Map vision (`prompts/map_vision.yaml`) returns a `depicted` block: `units[]`,
`places[]`, `movements[]`, `front_line_or_sector`, `date_or_window`, `operation`, `description`,
`legibility_confidence`. The only consumer is `map_source_adapter.recycle_map_as_source`
(`src/extraction/map_source_adapter.py:263`), shared by the in-doc path and the OpenSERP maps path
(`openserp_maps.py:607`). It flattens `depicted` to prose and writes `contentrepository/map-<id>/` (a
meta.yaml + content.md pair) so the map re-enters Phase 1 -> 2 -> 3 as a new "book".

- **DONE (2026-11-24) - HIGH - the map-as-source files never reach S3, so all extracted map data is lost.**
  Maps are no longer recycled: what Grok vision says a map shows is stored on its Map record
  (`src/extraction/map_depicted`: `depicted` + `depicted_provenance` - verdict, kind, model, RequestID, checked_at,
  image_url, found_in; maps schema 2.27), which the Phase 3 sync uploads with the other entity records. In-doc maps:
  `map_link_source.read_in_doc_maps`, run after `persist_map_entities` (so the record exists); OpenSERP maps: on the
  record `openserp_maps._process_search_result` writes. A map already read (either verdict) is never sent to vision
  again; no answer records nothing (asked again next run). `map_source_adapter` (the recycle) and the in-doc map
  dedup claims are removed. Original finding: The write goes to
  `/app/contentrepository` -> `WORKDIR/content` on the container. Neither the periodic sync (`EP:401`,
  `output/` and `artifacts/` only) nor the Phase 3 final sync (`EP:3470`, entity dirs + artifacts) uploads
  that directory, so the files vanish when the task exits and no Phase 1 run is ever triggered. The Grok
  vision call is still paid. Verified in code; not observed live (Phase 3 has not run since the
  recycle was enabled).
- **DONE (1.6, 2026-11-18: `fetch_review.claimed_content` / `release_content_hash`, used by fetch-review submits, intra-corpus queueing and in-doc maps; a claim is released only by its own writer) - HIGH - the dedup claim is taken before the write, so a lost map is never retried.** Note: an in-doc map's recycle still writes only to the container's contentrepository/ (the HIGH above), so its claim is kept for content that is then lost at task exit - fixed by the owner's 2026-11-17 decision to stop recycling maps (Group 8). Follow-ups: claims written before 1.6 carry no `source_id` and can never be released (a one-off cleanup of `contenthash#` items whose content is not in S3); intra-corpus digests have no `sha256:` prefix, so its dedup does not meet fetch-review's; a hard kill between claim and write still leaves the claim, so later runs see the content as a duplicate (an owner-keyed re-claim would fix it); a claim is released only by the attempt that won it. `_content_is_new`
  (`map_link_source.py:219`, `:238`) puts `contenthash#<sha of URL>` in DynamoDB before
  `_recycle_as_source` runs. With the files lost (above), or a failed write, every later run skips the map
  as a duplicate. Fix with the upload: claim after the source is durably in S3, or release the claim on
  failure.
- **HIGH *refactor* - DECISION (owner 2026-11-17): write map vision results straight into the entity
  JSON with the existing entity writers; stop recycling maps as prose sources.** PART DONE 2026-11-24: recycling
  stopped and `depicted` + provenance stored on the Map record (entry above). OPEN: link the units, places and
  dates it shows to their entity records (below), behind `map_depicted.is_legible` (the M7 gate, 0.35). OPEN:
  FIXED IN CODE, NOT YET VALIDATED (2026-11-25): OpenSERP maps record no RequestID (`_verify_map_relevance` does not
  return it: return it and record it) - it now returns it, and the in-document path, which read it from the answer (always
  null: the client removes the echoed id after checking it), now records it too, both through
  `GrokClient.vision_request_id` / `map_depicted.request_id_for`; `tests/test_map_depicted.py`. OPEN: a map
  routed from Phase 2 image vision (`map_vision_checked_at`) is asked a second, separate vision question for
  `depicted` (reuse one answer); the config keys `recycle_in_doc_maps` / `max_recycled_per_doc` keep their old
  names (they now gate the vision read). Today `depicted` is
  turned into sentences ("Units depicted on the map: ...") and Phase 2 re-extracts them with Grok: a
  second paid request per map, and the unit-at-place-at-time link is lost. Nothing is stored on the Map
  record, and nothing links the derived entities back to the `MapID` (no Phase 1/2 code reads the
  meta's `source_type: map`, grep). The new flow, reusing what Phase 2 already uses:
  - **Map**: store `depicted` on the Map record (with `vision` provenance: model, RequestID,
    `map_vision_checked_at`) through `map_common.find_or_create_map_by_url` (`map_common.py:127`).
  - **Places** (towns, rivers, hills, roads): `places._find_or_create_place` (`places.py:526`) and
    `places._add_event_mention` (`places.py:686`). Geocoding then runs on them in the normal Phase 3
    step.
  - **Dates** (`date_or_window`): `dates._find_or_create_date` (`dates.py:233`) and
    `dates._add_event_mention` (`dates.py:313`).
  - **PeopleGroups** (units): `people_groups._save_group` (`people_groups.py:294`), which merges
    into an existing group or creates a new one under the index lock.
  - **The map as a citation**: `bibliography.store_bibliography_entry` (`bibliography.py:774`).
  - **Mentions**: key them on a deterministic EventID for the map, `event_id("map-<id>", 1)`, so each
    entity is linked to the map and its `verbatim_reference` is the vision `description`.
    These writers are private and take Phase 2 shapes (a mention dict plus an index), so the refactor
    makes each one a public find-or-create entry point. Phase 2 and the map path then call the same
    function: no second writer. This removes `recycle_map_as_source`'s `contentrepository/map-<id>/` write,
    and with it the two HIGH entries above (files never uploaded, dedup claim never released).
- **DECIDED (owner 2026-11-17): no structured map-observation model.** "This unit, place and date appear
  on this map" (the entity writers above) is sufficient; the rest of `depicted` stays on the Map record as
  vision text with provenance. Original finding: The writers above cover
  "this unit, this place, this date appear on this map". The vision answer has no field for what a map
  adds: unit X at place Y at time T, unit sector boundaries, national borders and phase lines.
  `front_line_or_sector` is one free-text string, `movements[]` are strings, and there is no geometry.
  Decide on a placement record (PeopleGroupID, PlaceID, datetime, boundary/geometry, MapID) and extend
  `prompts/map_vision.yaml` to return it.
- **MED - provenance of the derived data is weak.** The recycled meta has `license: Unknown`, empty
  author and copyright, and `source_url` = the image URL. The originating book, chapter and
  `SourceSectionID` that linked the map are not recorded, so events from `map-<id>` cannot cite where the
  map was found. Per the provenance rule, record the parent source on the meta and the Map.

#### Carried over from PHASE3_MAP.md §6 (found by the 2026-11-17 documentation review) (moved here from Group 11)

- **LOW (from PHASE3_ENRICHMENT.md) - `map_features` has no Phase 3 step.** The map-interior
  extraction and reverse registration (`src/extraction/map_registration.py`) are prototype-level and
  not wired into `phase3_enrich_data.py`.

#### FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: tier-3 vision runs once; `map_depicted.was_read` skips a read map; no zero-calls re-run test yet) - Validate maps are NOT continually resubmitted to Grok in Phase 3 (MED)

With the tiered maps classifier adding a Grok-vision backstop ("is this an image of a map?") for
questionable images, we MUST ensure Phase 3 (enrichment/geocode/re-runs) does NOT re-submit the same
map image to Grok on every run. CHECK: (1) the vision verdict is PERSISTED on the record (e.g.
is_map / map_vision_checked_at) and the backstop SKIPS already-classified images; (2) the classifier
only runs on NEW/unclassified images (incremental, like enrichment_checked_at gating); (3) a Phase-3
re-run over an already-processed book issues ZERO new maps-vision calls (assert via OBSERV count).
A resubmission loop would silently burn cost + rate limit on every re-run. (Raised by owner 2026-11-02;
tie to the tiered-classifier work + the deterministic-first/Grok-backstop design.)

### Group 9 - step 6, document links (link_asset_review + intra_corpus_links merged)

Owner: HyperWar volumes (html + pdf) are trusted: queued whole, once, under the volume slug.
**Test:** restore, run; edges persisted; one queued volume; external links in the queue with their section.

#### Step: link_asset_review (PHASE3_MAP §1 step table, §4.4)

What it is (M4, PR #590): `_review_external_links` (`phase3_enrich_data.py:495`) loads every parsed
document and calls `link_assets.enqueue_doc_links` (`src/extraction/link_assets.py:119`) on its text.
That extracts every markdown and HTML link (`extract_link_assets`; images excluded, relative links
resolved against the document's `_source_url`, media type from the extension, no network), skips
same-page `#anchor` links, drops blacklisted hosts, and asks `link_relevancy.should_enqueue_link`
whether to queue it. A kept link becomes a `fetch_provenance` event with `provider=link-asset`,
`review_status=pending` (`_enqueue_one`, `:187`), which the URL-review UI lists; nothing is fetched until a
human approves, and approval submits it to Phase 0. Gated by `links.review_external` (default on) and,
today, by `use_openserp` ("was gap 3").

Findings:

- **MED - the provenance points at the wrong section.** `_book_section_index` maps each book to ONE
  SourceSectionID, the first one found (`image_place_link._build_book_section_index`, `setdefault`,
  `:392`), so every link in the book is attributed to that section, not to the paragraph it came from.
  Record the section (and paragraph) the link was extracted from.
- **MED - Grok gets almost no context.** `context=book` (`link_assets.py:154`): the relevance question
  sees the link text, the URL and the book slug, not the sentence or footnote around the link. Pass the
  surrounding text (the pre-validate check in the footnote entry).
- FIXED IN CODE, NOT YET VALIDATED (2026-11-25: `enqueue_doc_links` skips every link `intra_corpus.classify_link` places in the corpus, counted `in_corpus` on `link_asset.summary` and the step line; on the 919 local parsed docs that is 5,230 of 14,336 links (5,158 same-volume pages, 72 other volumes) no longer sent to the relevance check. Only an ibiblio.org host can be in-corpus (`intra_corpus._on_ibiblio`): a `/hyperwar/` path on another host, or userinfo/backslash tricks, stays external and reviewed; the late geocode pass is skipped when step 3 had errors; `tests/test_m4_link_assets.py`, `tests/test_m8_intra_corpus.py`) - **MED - overlap with `intra_corpus_links`.** Links to other ibiblio volumes are also handled by
  `intra_corpus_links` (`src/extraction/intra_corpus.py:102`, queued as another batch), so the same
  link can land in both queues. Owner decision: in-corpus links go only to `intra_corpus_links`.

#### Step: intra_corpus_links (PHASE3_MAP §1 step table)

What it is (M8): `_process_intra_corpus_links` (`phase3_enrich_data.py:551`) loads every parsed
document and calls `intra_corpus.process_doc_links` (`src/extraction/intra_corpus.py:102`). It
extracts every link with the same `extract_link_assets` and classifies each against the document's
`_source_url` with the HyperWar volume recognizer (`hyperwar_biblio._parse_volume`):
`same_volume_anchor` (a `#page329` or another page of the same volume), `in_corpus_doc` (a different
HyperWar volume, e.g. "Utah Beach to Cherbourg"), or `external` (ignored). For each non-external link it
builds a corpus-graph edge `{from_SourceSectionID, to_url, to_volume, kind}`. For an `in_corpus_doc`
whose volume is not yet in the corpus (`_corpus_volumes_present`, from the source_section records) and
not queued this run, it fetches the linked page (`url_hygiene.fetch_text_safe`) and uploads it to
`contentrepository/_system/<volume>/intracorpus-<volume>-<sha12>.html` (`_upload_batch_item`, `:192`),
which starts Phase 0 like an uploaded book. Gated by `links.intra_corpus` (default on) and `use_openserp`
("was gap 3").

Findings:

- **DONE (2026-11-24, owner "yes and go") - HIGH - it ingests one page, not the volume, under a hash slug.**
  History: the owner's M8 entry (2026-10-27, 6bd08a9d, LOW "polish") asked only to mark citations of other
  volumes as internal links; the implementation (bb4ac30b, PR #594) added the one-page upload citing an owner
  directive to queue cited documents that is recorded nowhere else (no TODO, design doc, steering or saved agent
  log). Owner 2026-11-24: every volume will be ingested in the end, under its own name, in approved batches.
  Done: the upload is removed (no fetch, no `contentrepository/` write, no Phase 1->3 spend); a book whose source
  URL is its volume's `index.html` is now recognised as that volume (`intra_corpus._volume_of`; before, its own
  pages counted as citations of another volume and would have been re-uploaded: 2,469 XChannel, 800 Lorraine and
  646 Ardennes links in the local corpus); the citation index `src/extraction/corpus_links.py` (data bucket
  `corpus-links/`, per book: `volumes/<book>.json` = the volume a book is, `citations/<volume>/<book>.json` = each
  citation's SourceSectionID, chapter, URL and page; `ingest-list.json` = every cited volume, pending (most cited
  first, with its index URL) or held (`held_as`: the books that are it, matched by volume key, never slug). Dry
  run on the local corpus: 9 cited volumes pending (USA-E-Supreme 16 links, USA-A-Omaha 10, USA-A-Utah 6, ...).
  Citations are keyed on Phase 1's `chapter_number` (titles repeat); a book with an unreadable document keeps its
  last index (`corpus_links.book_skipped`); `volume_index_url` is only ever an https ibiblio URL (a future importer
  fetches it). OPEN: `ingest-list.json` is last-writer-wins between parallel Phase 3 tasks (rebuilt each run, so
  eventually consistent).
  DONE (2026-11-24, owner rule: "the PDF is the defining doc; ibiblio supports it; reference the edition and
  chapter; HTML only: determine the chapter and call it a day"): `corpus_links.write_links` connects each citation of
  a HELD volume to its defining copy (`defining_copy`: a PDF first, then another upload, then HTML; then edition
  recorded; then first slug) -> `links/<citing book>.json`: the cited BookID, format, edition, copyright date and
  chapter (found from the page the citing book printed, against the copy's chapter page ranges), `page_as_cited`
  (a pointer, not a claim about the copy), `match` (`chapter` | `volume`: never guessed), the supporting copies.
  A regenerable layer, rebuilt each run; the original records are not touched. The edition reaches it through the
  book: Phase 1 now carries the chapter meta's `edition`, `copyright_date` and `source_key` into each parsed
  document (`parser.Metadata`, `phase1_parse._doc_to_dict`); documents parsed before have none until reparsed (the
  link then says edition null / format by source URL). A PDF book whose slug is its volume key (`USA-E-XChannel`)
  counts as holding it. Data fix: `CrossChannelAttack`'s chapter metas said copyright 1950 (an import typo; the book
  prints "First Printed 1951"); corrected to 1951. `XChannel` and `CrossChannelAttack` are the same transcription
  (21 byte-identical chapters): supporting copies of the PDF book. A page two chapters share is not guessed
  (`match: volume`, `candidate_chapters`); a book counts as holding a volume by its source URL, or - only with no
  source URL - by a `<country>-<letter>-<volume>` slug (`volume_basis: slug`); a copy whose format is unknown (parsed
  before Phase 1 carried `source_key`/`source_format`) never defines a volume. The format is never inferred from a
  source URL (a PDF of a HyperWar volume has an ibiblio URL too): the uploaded object's extension (`source_key`),
  else the meta's declared `source_format` - `scripts/import_hyperwar_html.py` now writes `source_format: html`, and
  the 8 local HyperWar imports (196 chapter metas: ArdennesIbiblioTest, BreakoutAndPursuit, CrossChannelAttack,
  RoerDams, TheArdennesBattleOfTheBulge, TheLorraineCampaign, TheSiegfriedLineCampaign, XChannel) were marked;
  their S3 copies are not (re-sync or re-import before relying on it in AWS). OPEN (security review): once contributor uploads
  exist, accept a slug claim only for operator uploads (a contributor could name a PDF after a volume); whatever
  renders `links/` / `volumes/` (static site, API) must HTML-escape edition and titles and allow only http(s) URLs.
  DONE (2026-11-24): the cited bibliography record is marked (`src/extraction/bibliography_corpus.mark_held`,
  bibliography schema 2.32 `held_in_corpus`: the defining copy's BookID, book, volume, format, edition, copyright
  date, linked_at, and the notes whose links matched). Citations from a note now carry its number and parsed
  chapter (`phase3_enrich_data._doc_citation_edges`: links read from each note's own text), matched exactly to the
  record Phase 2 made from that note (book folder, chapter, reference_number); a note citing several works is split
  exactly as Phase 2 splits it (`_expand_multidoc_notes`: 3, 3b ...) so each link carries its part's number; a note
  in several records, or a record whose notes link two volumes, is not guessed; unchanged marks are not rewritten;
  a mark that no longer holds is cleared (only after a run that read every citation record). Checked: the Phase 2
  merge (`_merge_bib_fields`) updates the surviving record in place, so its mark stays; a mark only on a merged-away
  record is dropped and rebuilt by the next Phase 3 run. Two upstream gaps limit it (Group 7, "Citations lost
  before Phase 3"): unrecognised HyperWar notes sections, and notes-only chapters.
  OPEN: a non-interactive volume import (`scripts/import_hyperwar_html.py`
  prompts for metadata) for the owner-approved batches. Original finding: The linked page (often one chapter)
  becomes its own book, slug `intracorpus-<volume>-<sha12>` (`book_slug` = filename stem). The slug is
  immutable, so a later proper ingestion of the whole volume under its real name duplicates it, and
  each other cited page of the same volume becomes another one-page book. `_should_queue` dedups by
  volume within a run only (`:168`). Queue the volume (its table of contents) once, under its volume
  slug.
- **PART DONE (2026-11-24) - MED - the corpus-graph edges are thrown away.** Cross-volume edges are kept in the
  citation index (`corpus_links`); same-volume page anchors are still only counted. Original: `process_doc_links` returns them and the caller only
  counts them (`phase3_enrich_data.py:579`); nothing writes them. Persist them on the source section
  (or a link record), with the citing paragraph.
- **DONE (2026-11-24: the upload is removed) - MED - the dedup claim is taken before the upload.** `_register_content_hash_if_new` runs before
  `put_object` (`:212`, `:222`); a failed upload is never retried (same flaw as the map-as-source entry).
- **DONE (2026-11-24: nothing is fetched any more) - LOW - the fetch bypasses `url_fetch`** (registry, politeness, Wayback).
- Same wrong-section attribution as `link_asset_review` (one SourceSectionID per book).

#### Consolidate link_asset_review and intra_corpus_links into one document-links step (owner question 2026-11-17)

- **MED *refactor* - they can and should be one step.** Both load the same parsed documents
  (`_load_parsed_docs`), build the same link text (`_doc_link_content`, paragraphs + footnotes), run the
  same extractor (`extract_link_assets`), use the same book -> SourceSectionID index, and run back to back
  in `_run_openserp_enrichment`. They differ only in what they do per link, and they overlap: an ibiblio
  link to another HyperWar volume is queued for human review by `link_asset_review` (ibiblio is on
  `link_relevancy_whitelist`) and ingested directly by `intra_corpus_links`. Proposed single step:
  1. Extract each document's links once, recording the section and paragraph each came from.
  2. Classify each link once: `same_volume_anchor` | `in_corpus_doc` | `external`, and same domain vs
     external (the `links.follow` decision), with `link_scope` recorded.
  3. `same_volume_anchor`: persist the corpus-graph edge; no review, no fetch.
  4. `in_corpus_doc` (HyperWar volume, HTML or PDF): persist the edge; if the volume is not in the
     corpus, queue it for ingestion directly (trusted, owner decision above; no URL review), once,
     under its volume slug. Its content is then classified by Grok in Phases 1-3 like any book.
  5. `external`: the shared path: Grok pre-validate (URL + link text + surrounding sentence), fetch
     through `url_fetch.fetch`, Grok validate (batched, under-50 rule, cache first), positive -> the
     shared enqueue helper (dedup by `url_key` + entity; a rejected link is never re-queued) -> human
     approval -> Phase 0.
     The same shared path also serves OpenSERP page links and Wikipedia/Grokipedia footnote links, so the
     three link sources stop having three implementations. One config block (`links.review_external`,
     `links.intra_corpus`, `links.follow`), one OBSERV summary per run, independent of `use_openserp`.

### Group 10 - step 6, photos (image_person_link, image_place_link)

**Test:** restore, run; each linked Image record names its PersonID / PlaceID.

#### Step: photos from Phase 2 (image_map_vision, image_person_link, image_place_link)

How Phase 3 handles document photos today (verified in code at `main` 96703bca):

- `image_map_vision` (always runs): images Phase 2 marked `map_check=pending_vision` get a Grok vision
  map-or-not verdict; a map becomes a Map entity (PHASE3_MAP §4.4).
- `image_person_link` (`src/extraction/image_person_link.py`): parses names from each parsed image's
  caption, resolves them to PersonIDs through the people index (full name, then unambiguous surname) and
  appends `{url, title=caption, source="document:<book>"}` to that person's `images[]`.
- `image_place_link` (`src/extraction/image_place_link.py`): classifies terrain/aerial photos from the
  caption (keywords, then a Grok text question, `:71`), resolves or creates the Place through
  `places._find_or_create_place` (`:154`), appends the photo to `places.images[]` and sets
  `contentLocation {PlaceID, name}` on the Image record (`:227`).
- Both linkers read the parsed documents, not `output/images/`, and both run only when `use_openserp` is
  true (the "was gap 3" entry below).

Findings:

- **MED - a person photo is linked on one side only.** `image_person_link` writes `people.images[]` but
  never updates the Image record in `output/images/`, so an Image has no link to the people it shows,
  and the person entry carries no ImageID (URL only). `image_place_link` writes both sides
  (`contentLocation`). Fix (DRY): one shared "link image to entity" helper that writes the entity's
  `images[]` entry (with ImageID) and the Image record's field (`about` / `contentLocation`), used by
  both linkers.
- **LOW - the people-photo vision gate never looks at the photo.** `_is_people_photo`
  (`image_person_link.py:152`) calls `ImageCaptioner.caption(None, ...)`; with no bytes `caption`
  returns `classification="unknown"`, `method="context-only"` (`image_captioner.py:114-123`), so the gate
  always passes. Fix (DRY): read the Phase 2 `vision_classification` already stored on the Image record,
  and drop the dead call.

### Group 11 - step 6, OpenSERP group

Owner: OpenSERP down at start or mid-run stops the whole phase, stamps nothing, alerts, the book stays
queued for the reconcile (D8c, D8c-2, D8c-3). Page links followed one hop, two Grok checks.
**Test:** restore, run with OpenSERP on; queue items per entity; an outage stamps nothing.

#### OpenSERP: links on a Grok-verified page (owner question 2026-11-17)

Are the links on a page OpenSERP found and Grok verified followed and judged for WWII relevance? No.
`_summarize_url_page` (`OE:696`) fetches the page through `url_fetch.fetch`, and `_grok_summarize_html`
strips every tag with a regex (`OE:675`, `re.sub(r"<[^>]+>", " ", html)`) and sends the first 6,000
characters for a summary. The links are discarded; nothing in `openserp_enrichment.py` extracts them.

- **MED *feature* - DECISION (owner 2026-11-17): follow the links of a Grok-verified OpenSERP page,
  have Grok judge each for WWII relevance to the entity, and send the positives to the URL-review UI
  for a human to confirm.** Same mechanism as the footnote links above (DRY):
  - Extract the links from the HTML already fetched (`result.content`), before the tags are stripped,
    with `link_assets.extract_link_assets` (relative links resolved against the page URL, media type,
    dedup). Drop navigation, same-page anchors, ads and social links (blacklist), and links already
    judged for this entity.
  - **Two Grok checks (owner 2026-11-17): pre-validate, then validate.**

    1. *Pre-validate, before any fetch:* Grok judges the link from the URL, its anchor text and the
       surrounding sentence, against the entity in WWII. Negative -> recorded for (URL, entity), not
       fetched. This is the same step OpenSERP already does for search results (`_verify_result` on
       title + snippet + URL before `_summarize_url_page`), so reuse it.
    2. *Validate, after the fetch:* Grok judges the fetched page content (the summarize step already
       reads it). Negative -> recorded, not queued.
       Both checks are batched (under-50 rule, cache first). Only a link that passes both is enqueued, with
       provenance: parent page URL, the anchor text, the entity ULID, the original search query, and both
       verdicts.
  - **Loop guard: one hop for now, configurable (owner 2026-11-17).** A followed link's own links are
    not followed (like the map-source loop guard `book.startswith("map-")`). The hop count is a config
    item, default 1, read in one place and shared by the OpenSERP-page and footnote-link paths:

    ```yaml
    links:
      follow:
        same_domain: {max_hops: 1, max_per_page: 20}
        external:    {max_hops: 1, max_per_page: 20}
    ```

    Defaults (owner 2026-11-17): 1 hop and 20 links per page for each scope, all four values set in
    `config.yaml` (no code change to adjust them), and logged at the start of each run.
  - **Same domain vs different domain (owner 2026-11-17): classify every link and treat the two
    separately.** Compare the link's host with the parent page's host (reuse `url_registry._host_of`,
    which strips `www.`; a subdomain of the parent's host counts as the same domain, as in
    `link_relevancy._host_matches`).

    - *Same domain:* mostly site navigation, other pages of the same archive or collection. Drop
      navigation (menus, headers, footers, pagination, search, login) before Grok sees them; the parent
      page's provenance and license carry over as a starting point; fetches share the parent's
      per-domain politeness window.
    - *External:* a different publisher. Apply the domain blacklist and human domain exclusions first;
      license and provenance are judged on their own; the URL registry checks run as for any new URL.
    - Each scope has its own hop count and per-page cap (above), its own OBSERV counts (found, judged,
      positive, enqueued), and every queued item records `link_scope: same_domain | external` so the
      reviewer can filter on it.
    - Both scopes get both Grok checks; neither skips review.
  - Cost cap per page per scope (`max_per_page` above), with an OBSERV line when hit.
  - The parent page itself goes to the queue as well (OpenSERP entry above), so the reviewer sees the
    page and its relevant links together.

#### Carried over from PHASE3_MAP.md §6 (found by the 2026-11-17 documentation review)

Not yet re-reviewed step by step; each keeps its old number ("was gap N"), which `PHASE3_MAP.md`
still uses in its text. `EP` = `ecs_entrypoint.py`, `OE` = `src/enrichment/openserp_enrichment.py`,
`P3` = `phase3_enrich_data.py`.

- **DONE (1.2d/1.2f; verified 2026-11-24) - HIGH (was gap 2) - An outage or open breaker marks entities as searched for 90 days.**
  Every driver goes through `_search_entity` -> `_settle`: an entity whose queries errored with none answering is
  `unavailable` (`search_outcome`) and is NOT marked (`entities_unavailable`); an open breaker stops the phase
  (`_stop_openserp_down` -> `ServiceUnreachable`, owner D8c) before anything is stamped; the SQS worker
  (`openserp_worker.py`) resets the breaker after its pause and defers, without marking, an unavailable entity.
  Tests: `test_openserp_review_log.py::test_openserp_unavailable_is_not_a_search` (driver path),
  `test_openserp_driver_prelude.py` and `test_openserp_search_cache.py` (breaker -> `ServiceUnreachable`); the
  worker's reset and no-mark branch have no test yet. Original finding: Every driver
  stamps the entity after trying, even when every query returned `[]` (`OE:1418`, called
  unconditionally). Only people and equipment without results are rescued, by the reset in the entry that was gap 6.
  Groups, places and source sections lose their window. The SQS worker is worse: it never resets its
  breaker (`openserp_worker.py`), so after five failures it marks every later entity searched without
  searching, until it exits.
- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: search maps `image.url` and `source.page_url`; existing equipment records may still hold page URLs, see the equipment_images MED) - **MED (was gap 8) - Image results are page URLs.** `images[]` items are search-result pages, not
  images, and nothing resolves them (no `og:image`, no Wikimedia File resolution). Later downloads fail
  with `OBSERV vision.image_blocked reason=not_an_image` (`images.py:77`). Yield for groups and places
  is near zero.
- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: a 200 answer resets the streak; a failing streak is checked against OpenSERP health) - **MED (was gap 9) - The breaker counts empty results as failures.** Five consecutive legitimate
  no-hit queries open it and skip the rest of that driver's searches (`OE:385-413`).
- **MED (was gap 10) - The SQS path is unwired and defective.** No producer runs; `source_section`
  enqueues nothing; the worker searches generic equipment, lacks a reachability probe and loses its
  metrics; the autoscaler starts workers for any message although the pool size is 0 (PHASE3_MAP.md
  §3.12).
- FIXED IN CODE, NOT YET VALIDATED (2026-11-25: OpenSERP's tasks are found with `list_tasks(serviceName=...)`, all pages; `tests/unit/test_openserp_manager_tasks.py`) - **MED (was gap 11) - `openserp_manager` cannot tell OpenSERP's task from pipeline work.** It matches
  "openserp" in task ARNs (`openserp_manager.py:31,81`), which never contain it, so the idle monitor
  never tears down while OpenSERP runs. After a failed Phase 3 (no scale-down at `EP:1053-1069`, lock
  held up to 2 h) only the hourly reaper remains, and it also requires no held lock.
- FIXED IN CODE, NOT YET VALIDATED (2026-11-25: a failed search (tool missing, error, timeout, bad output) returns None and logs `OBSERV openserp_maps.search_failed`; the place is not marked searched. The tool is still not in the image: the feature stays off; `tests/test_openserp_maps_failure_not_answer.py`) - **MED (was gap 13) - External maps cannot work on ECS.** `search_with_openserp` runs
  `./tools/search_maps`, which is not copied into the image (`Dockerfile` has no `tools/` line), and
  only logs the `/mega/search` URL. The failure returns `[]`, and the place is still marked searched in
  the search history (`openserp_maps.py:718`). Off by default (`external_maps.enabled: false`).
- FIXED IN CODE, NOT YET VALIDATED (2026-11-25: the equipment, groups, places and source-section drivers cap the entities searched (`_at_max_items`); `tests/test_openserp_max_items_bounds_searches.py`) - **MED (was gap 14) - `--max-items` does not bound OpenSERP searches** for equipment, groups, places
  and source sections. The cap tests the enriched count, so records that yield nothing keep being
  searched. Only people limit the candidates collected.
- FIXED IN CODE, NOT YET VALIDATED (2026-11-25: places now pass the name gate and count `entities_eligible`; image hits were already counted in `items_added`, and `results_per_query` is used; one search per name variant stays by design) - **MED (was gap 15) - Places OpenSERP is under-instrumented and uncapped.** No `_record_eligible`, no
  name gate, no result cap, once per name variant, and image hits are not counted in `items_added`.
  `openserp.results_per_query` is unused (limit fixed at 5).
- **MED (was gap 19) - OpenSERP image items lack provenance beyond the URL.** No query, engine or
  verdict, no link to the fetch event; the verdict cache key is truncated and people image verdicts
  omit snippet and URL (PHASE3_MAP.md §3.6).

#### Older backlog - HIGH list

- **[MED · quality] Phase 3 degradation seen 2026-11-07:** OpenSERP circuit breaker opened 4x (5 consecutive empty/failed
  searches) so bibliography resolve had `backend_down=2`; 88/264 places have no coordinates (`geo_missing_coords` 33%). Check the
  OpenSERP service health on the Phase 3 NAT path and the geocoder fallbacks.

#### Older backlog - LOW list

- **[LOW · investigate] Is `config/domain_blacklist.yaml` blacklist still HONORED by OpenSERP?**
- **[LOW · observability · phase3 review follow-up 2026-11] people/people_groups/places OpenSERP write-paths
  count-iff-persisted but emit NO `write_failed` OBSERV on a failed write** (silent non-count). PR #711 added the loud
  `write_failed`=error + `records_unreadable` metrics to equipment + source_section only; extend the same
  loud-on-failed-write treatment to the people/people_groups/places paths for full write-loss observability parity.

#### 2.1 OpenSERP redesign (the measured CPU bottleneck — 98.7%) (from section 2)

- **[DESIGN · operator-directed] OpenSERP scope reduction — PDF/EPUB source discovery + HTML
  references via Grok + human-gated acquisition.** DOC:
  `docs/current/design/OPENSERP_SCOPE_REDUCTION.md`. OpenSERP finds acquirable PDF/EPUB **documents**;
  Grok proposes authoritative **HTML reference** links; both flow into a human **ADD /
  DISCARD(≥90-day) / NEVER(permanent url/host block)** gate (UI renders a clickable link; no
  snapshot). KEY FIX: `_openserp_fetcher` must RESOLVE item/landing pages to the document
  (archive.org/HathiTrust item pages), not reject on a bare-suffix rule. Reuses Grok-verify, SSRF
  guard (#453), dedup-UI pattern, acquisition fetchers. Open Q: are place/person IMAGES user-facing
  today? measure before dropping image search. (Supersedes the A00 "Grok-proposes + liveness + human
  audit" framing — same intent, now fully specced in the doc.)

#### FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: same as gap 8: real image URLs from search, verified by `web_photos`) - [LOW·yield] OpenSERP group-image search returns HTML page URLs, not direct images (clean rerun 96c86bef) (evidence for "was gap 8"; from the end of this file)

During Phase-3 OpenSERP group enrichment, 28 image candidate URLs were vision.image_blocked
(reason=ssrf_or_invalid) and 0 images added — because OpenSERP returned SEARCH-RESULT PAGE URLs
(wikipedia.org/wiki/..., commons/wiki/Category:..., army.mil/*.aspx, ebay/itm, militaria product
pages), NOT direct image files. The image-fetch guard CORRECTLY rejects non-image content (not a bug —
SSRF/content-type guard working). But group-image yield is ~0. Follow-up (quality, not correctness):
tune the group image-search query templates / result parsing to prefer direct image URLs (e.g. target
commons File: / upload.wikimedia.org thumb URLs, or add an image-extraction step that resolves a page
URL to its og:image). Low priority.

### Group 12 - step 6, event_provenance_stamp

**Test:** restore, run; every event and sub-event, notes events included, carries SourceSectionID.

#### Step: event_provenance_stamp (PHASE3_MAP §1 step table)

What it is: `stamp_event_source_sections` (`src/extraction/event_provenance.py`) inverts the
source_section records (each carries `SourceSectionID` + `EventID`) into an EventID -> SourceSectionID
index and writes `SourceSectionID` onto each content event and every one of its sub-events, through
`write_json_with_lock(entity="events")`. It closes the entity -> event -> section ID chain the
referential-integrity check resolves. Deterministic, no Grok. Live data (`output/content/USA-E-XChannel/`,
synced to `tmp/phase3-review/imgcheck/content/`): 31 source sections, one per event (21 chapter events +
10 notes events), and no event or sub-event carries `SourceSectionID` yet.

- FIXED IN CODE, NOT YET VALIDATED (2026-11-25: the skip is removed; dry run on the Phase 2 snapshot stamped all 31 events, the 10 notes events included, through the schema guard; `tests/test_provenance_hardening.py`) - **MED - notes events are never stamped.** The walk skips `*-notes-event.json` (`event_provenance.py`,
  `stamp_event_source_sections`), but those events have source sections too (10 of 31) and carry
  sub-events (e.g. `chapter2full-notes-event.json`, 42 sub-events) from which entities are extracted
  (`supplemental.py:1243`). Their entities' chain stops at the event. Stamp them as well, unless there
  is a reason they are excluded (none in the code).
- **LOW - one section per event is assumed.** `index.setdefault` keeps the first section for an EventID,
  and every sub-event gets the event's section. True today (31 sections, 31 EventIDs); if a chapter is
  ever split into several sections, sub-events would point at the wrong one. Stamp sub-events from their
  own paragraph range when that happens.
- **LOW - the stamped events reach S3 only through the background sync.** `output/content/` is not in
  `_PHASE23_ENTITY_DIRS`, so `_final_sync` skips it; the background sync uploads it, but its final flush
  skips files modified in the last 2 s (`EP:434`) and nothing covers those. Harmless at this step's
  position in the run; a general gap for late writes under `output/content/`.

#### Older backlog - HIGH list

- **DONE (merged; verified 2026-11-24) - [HIGH · provenance] event_provenance stamp read the WRONG source_section path.**
  `event_provenance._build_event_section_index` reads every section through `source_sections.iter_section_files`
  (the nested `content/<book>/source_section/` layout and the old top-level one); tests
  `test_provenance_hardening.py` (nested path) and `test_source_section_enrich_in_place.py`. Original finding:
  Found same E2E: `OBSERV event_provenance.stamp resolved=0 reason=no_source_sections` even though 2 source_section records
  existed — they live at `content/<book>/source_section/*.json`, but `_build_event_section_index` read top-level
  `output/source_section/`. Fixed locally to glob BOTH (nested + top-level) + a regression test; verified against the real
  run data (index resolves, event + 6 sub-events stamped). Needs gate→PR→review→merge→redeploy.

### Group 13 - step 7, equipment_images

Owner: undecided images go to a separate image-review queue, UI TBD (D6); photographs only, any
photograph of the named model (D7).
**Test:** restore, run; verdict counts at least the baseline; no page URLs fetched.

#### Step: equipment_images (PHASE3_MAP §4.5)

What it is (`src/enrichment/equipment_images.py`, owner rules 2026-11-07): for every equipment record,

- **Scope:** `record_scope` (Phase 2 stamp, else deterministic rule, else alias table, else the cached
  Grok resolver). GENERIC records ("rifle", "trench") have their enrichment stripped (`images`,
  `wikipedia_extract`, ... `_ENRICHMENT_FIELDS`); UNRESOLVED and unknown are left alone.
- **Candidates (SPECIFIC only):** images already on the record (Phase 2 legacy, OpenSERP) are queued as
  `vision_check: pending` unless a recorded vision check exists; plus up to 20 images from the record's
  Wikipedia article (all article images, not only the lead; icon/logo filter; Commons license), but only
  if the article text places the subject in WWII (`wikipedia_wwii_relevant` / `mentions_wwii`). Stamped
  once (`image_candidates_checked_at`).
- **Vision:** each pending image is downloaded (`url_hygiene.safe_get`, 10 MB cap, held in memory),
  exact-duplicate checked by hash, then Grok vision (`prompts/equipment_vision.yaml`: a photograph, of
  this specific model, WWII era or a preserved/museum example; "if unclear, reject"), until
  `equipment.images_per_record` (3) are verified. Verdict, reason and UTC time are stamped on the image.
  No verdict 3 times, or the download failing 5 runs, sets `needs_review`.
- One OBSERV summary and an actionable alert per cause. Live data: 689 equipment records (613 generic,
  61 specific, 15 unresolved), 22 specific records with a WWII-qualified article, no images yet.

Findings:

- **MED - `needs_review` has no review tool.** The alert says "open each and set vision_check to verified
  or rejected", i.e. edit the JSON by hand. DECIDED (owner 2026-11-17): a separate image-review queue,
  not the URL-review queue; its UI is to be designed. Reuse the review-status pattern of
  `fetch_provenance` (pending / approved / rejected) for the queue (DRY). Applies to every vision-undecided
  image (equipment, unit and person images, image map-or-not).
- **MED - OpenSERP image candidates are page URLs, so they fail.** `_queue_existing` queues OpenSERP
  images, which are mostly HTML page URLs ("was gap 8"); the download returns HTML, counts as a fetch
  failure, and after 5 runs lands in `needs_review`. Five wasted fetches each and noise for the reviewer.
  Resolve the page to its image (og:image / Commons file) before queueing, or drop page URLs.
- **LOW - a preparation failure is recorded as a vision rejection.** `_verify_media_with_vision` returns
  `(False, problem)` when the image cannot be prepared (format, too many pixels), and `_record_verdict`
  stamps `vision_check: rejected` and `vision_checked_at` although no vision request ran. Record it as
  `unusable` with the reason, not as a verdict.
- **LOW - rejected images stay on the record.** They are kept in `images[]` with `vision_check: rejected`
  (good for provenance); the site and any export must filter on `verified`. Note in the site spec.
- **DECIDED (owner 2026-11-17) - photographs only, but any photograph of the named model.** No drawings or
  illustrations. A photograph counts whatever its setting or date, as long as it shows the specific model
  (e.g. a Sherman sitting in a field). Today's prompt (`prompts/equipment_vision.yaml`) asks for "the WWII
  era or a preserved/museum example" and says "if unclear, err on the side of rejection", which can reject
  such a photo. Change: rule 3 becomes "any photograph of this model (wartime, preserved, museum, monument,
  derelict, in a field)"; "if unclear, reject" applies only to doubt about the model's identity. Re-run
  the vision check on records rejected for setting or era (`vision_reason`).

#### Cross-cutting: every URL a Phase 3 step finds goes to human review (owner 2026-11-17) (moved here from Group 3)

- **FEATURE - owner - an image-review UI for the separate image-review queue (2026-11-17). Design TBD.**

### Group 14 - step 8 to the end: NOAA, post-sync, failure path, cleanup

**D25-N - observed weather from a pinned GHCN-Daily copy (owner 2026-11-27, PHASE3_DECISIONS.md).** TO DO:
a script copies `s3://noaa-ghcn-pds` Parquet (by year, the years to cover; owner to confirm 1939-1945 or
wider) plus `ghcnd-stations.txt` / `ghcnd-inventory.txt` to `reference/noaa-ghcnd/<version>/`, idempotent,
version recorded; the lookup picks the CLOSEST station that recorded each element that year (no distance
cap; name + distance + compass heading from the place to the station published, degrees and 16-point name), reads values with DuckDB, writes station / distance / flags / version /
NOAA DOI on the weather record; the API is the fallback outside the copy; replaces `find_nearest_station`
(it picked Beltsville over DC). QA: DC 1 Dec 1944, Brussels/Aachen 16 Dec 1944 match the API probe values.

Owner: release the Phase 3 lock at once on failure (D10).
**Test:** restore, run; kill the task once (SIGTERM) and fail a step once: both alert, the book is
re-queued once, the partial output is audited.

#### Step: EP post-sync steps, on success (PHASE3_MAP §1 "ECS wrapper")

Order after the Phase 3 subprocess exits 0 (`EP:1083-1087`, `_post_process` `EP:2373`, Phase 3 branch
from `EP:2493`): `BackgroundSync.stop()` (final flush) -> `_final_sync` -> `_remove_lock` ->
`_phase3_durable_referential_fix` (`EP:2329`: `_post_sync_referential_enforce` repairs and re-audits
dangling references directly on S3; `provenance_integrity.run_for_phase`; `_refresh_validation_corpus`
re-downloads the corpus; `scripts/validate_phase3.run`) -> `_notify_url_review_pending` (email with the
count of pending URL finds and the review UI link) -> `_provenance_gate("3")` (mode
`provenance_validation.gate`, default `warn`; `block` holds the book for review) -> doc lifecycle to
done (multi-doc only) -> `_get_next_pending_enrich` and trigger the next Phase 3 -> scale OpenSERP to 0
if neither queue has work and `_openserp_demand_present` is false -> `_notify_complete` (email).

- **MED - the post-sync check downloads the whole corpus every run.** `_refresh_validation_corpus` is
  called without a book (`EP:2362`), so it pulls all of `output/content/` and re-downloads every
  `_MENTION_REPAIR_ENTITIES` dir with overwrite. Cost and time grow with the corpus, not the book. Pass
  the book and download only the records the repair changed.
- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: `_remove_lock` now runs in a `finally` after the repair and provenance gate) - **LOW - the lock is released before the S3 repair.** `_remove_lock` runs first (`EP:2495`), so
  another task can start and download S3 while `_post_sync_referential_enforce` is rewriting records.
  Remove the lock after the repair and gate.

#### Step: EP failure path (PHASE3_MAP §1 "ECS wrapper")

Four ways a Phase 3 task ends badly:

1. **The Phase 3 script exits non-zero** (`EP:1047-1068`): `_notify_failure` (SNS to
   `NOTIFICATION_TOPIC_ARN` = `dev-wwii-phase2-complete`, so email + Slack; "<phase> failed with exit
   code N" and a log-tail command), `_final_sync_failed_phase` (uploads what changed; a sync error is
   `observe_error`), NAT lease released, `sys.exit(code)`. The Phase 3 lock is kept
   (`if "phase3" not in phase_script`); the ECS task-failure rule (`cloudformation/compute.yaml:735`)
   sends `check_locks`, which deletes it because no task is running, else the 2 h TTL. OpenSERP stays
   up until the teardown Lambdas find no demand.
2. **A preflight or NAT abort** before the script starts: `sys.exit(1)`, no notification (preflight
   entry above).
3. **SIGTERM** (Spot interruption, ECS stop, the watchdog; `_handle_sigterm`, `EP:120`): within the
   30 s `StopTimeout` (`compute.yaml:231`) it runs `_final_sync`, removes the lock, releases the NAT
   lease, re-queues an interrupted batch resume, exits 143.
4. **An exception in the wrapper itself** (e.g. inside `_download_inputs`): Python exits 1 with a
   traceback; only the `atexit` NAT-lease release runs.

Findings:

- **LOW - the failure message is generic.** No book name, a fixed `--since 30m` and the `dev` log group
  hard-coded (`_notify_failure`). The Slack formatter adds a log link; the email has none. Include the
  book, the task ID and the log stream.
- **LOW - the SIGTERM sync may not fit in 30 s.** `_final_sync` walks every entity dir; on a large
  corpus it can exceed the `StopTimeout`, and the lock and NAT lease are released only after it. Release
  the lock and lease first, or raise `StopTimeout` for Phase 3.
- FIXED IN CODE, NOT YET VALIDATED (audit 2026-11-25: the lock is removed in a `finally` for every phase) - **LOW - DECIDED (owner 2026-11-17): release the Phase 3 lock at once on failure.** The task-failure rule
  deletes it at once anyway, so keeping it changes nothing. Remove the `if "phase3" not in phase_script`
  exception (`EP:1065`, there since the first commit f13984bc with no stated reason) and document it;
  retries go through the reconcile with the retry cap and alert (D8c-2).

#### Cross-cutting: how Phase 3 results reach the S3 JSON (moved here from Group 1)

- **LOW - each changed file is uploaded twice.** `_final_sync` skips only files unchanged since download
  (`_unchanged_downloads`, `EP:262`); it does not know that `BackgroundSync.stop()` (called at `EP:1045`
  before `_final_sync` at `EP:1087`) has just uploaded the same file. One extra S3 PUT per changed
  record. Fix: share the background sync's `_uploaded_mtimes` with `_final_sync`.

#### Carried over from PHASE3_MAP.md §6 (found by the 2026-11-17 documentation review) (moved here from Group 11)

- **MED (was gap 17) - NOAA never runs and its validation warning is benign.** The token is empty and
  nothing supplies it, yet `validate_phase3` warns on every run. Weather records created before their
  place was geocoded may never get coordinates, so they would get neither Open-Meteo nor NOAA data
  (UNVERIFIED: no Phase 3 step backfills weather coordinates, but the creation order was not traced).
- **MED (was gap 28) - Concurrent Phase 3 tasks can overwrite each other's change to a shared record.** FIXED 2026-12-01 for people, people_groups, places, equipment and bibliography records (D27, `shared_record_upload`); maps and supplemental are still exposed.
  Each task edits its local copy of a shared map, bibliography or supplemental record and uploads the
  whole file, so when two book tasks change the same record, the later upload wins and the earlier
  task's change (for example a map reference it appended) is lost. Uploading only changed files (was
  gap 27) narrows this to records both tasks actually changed. The same exposure exists for
  bibliography. Not fixed: needs a conditional write (S3 `If-Match` on the ETag read at download) or
  serialising shared-record writes.
- **LOW (was gap 21)** - The completion email text (`EP:4016-4026`) lists "People (biographical data)"
  and "OpenSERP (images, academic papers)", omits geocoding, maps and equipment images, and says "All
  entities enriched".
- **LOW (was gap 22)** - Step labels and lock status text do not match the step list (PHASE3_MAP.md
  §1).
- **LOW (was gap 23)** - Dead or unwired code: `enrich_with_advanced_features`,
  `search_academic_sources`, `_verify_results_batch`, `_prefilter_verify_cache`,
  `_parse_batch_verdicts`, ~~`search_person_images`~~ (deleted 2026-11-24) and `search_military_awards` (used only by
  `scripts/utils/debug_searches.py`), `equipment._extract_media_with_openserp` chain,
  `situational_geocode`, `url_content_verdict.evaluate`, ~~`phase3_retry.py`~~ (deleted; retry is the pending queue), ~~`lambda_handlers/phase3_handler.py`~~ (deleted 2026-11-20), `--no-references`,
  `enrich_all_people`.
- **LOW (was gap 24)** - `compute.yaml` labels `OpenSerpService` "Internal ALB for OpenSERP" and
  `openserp_manager`'s docstring mentions an ALB, but no load balancer exists. `_get_openserp_alb_dns`
  returns an IP.
- **LOW (was gap 25)** - `.phase_results.json` does not embed the OpenSERP metrics snapshot.
- **DOC** - `search_queries/*.yaml` format and the query-sharpening rules (`_person_query_terms`,
  `_equipment_query_terms`) are described only here and in code.

#### Older backlog - HIGH list

- **[MED · test] Simulated Spot-instance-loss test (automated recovery verification).** The XChannel-8 2026-10-29 Spot
  interruption was a real-world test that EXPOSED the recovery gaps (grace-vs-liveness skip + disabled stale-lock sweep).
  Build a repeatable test that INJECTS a Spot interruption and asserts the pipeline self-heals: (a) unit/integration —
  simulate the ECS Task State Change STOPPED event ('stoppedReason: Your Spot Task was interrupted') into the trigger
  handler and assert _handle_task_stopped_event -> reconciliation relaunches the phase (PR #630); (b) optional live/staging —
  stop-task a running Spot phase mid-run and assert a replacement task launches within the stale-lock-check window and the
  phase resumes from pending# without data loss or double-launch. Covers both the event-driven fast path and the 15-min
  sweep backstop. Guards against the recovery logic silently regressing.
  **SEQUENCING (owner 2026-10-29): do this AFTER the entity-level resume-manifest design (§3) is implemented** — only then
  can the test assert TRUE mid-event resume (picks up the remaining entities, no re-work, no duplicates). Until the manifest
  exists, a simulated-loss test could only verify lock reclaim + whole-event restart, not the resume behavior we want to lock in.

#### LOW: referential_integrity residual observability (PR #696 follow-up) (from the end of this file)

Two non-blocking gaps noted during PR #696 review, out of its scope (swallow sites + audit result):

- U1: _repaired_record_is_writable fails OPEN (returns True on guard error); a repair write that
  the guard then blocks is not counted/OBSERV'd. Count non-persisted repairs + emit
  OBSERV referential.subevent_repair_write_failed status=warn.
- U3: _alert send failure logs a plain warning, not a canonical OBSERV — a failed operator alert on
  a dangling corpus is a silent escalation gap. Emit OBSERV referential.alert_send_failed status=warn.

#### DONE 2026-12-01 (D24, deleted): supplemental_info_pipeline chain was dead/unwired (PR #704 finding). Follow-up: `dates.extract_dates` now has only an integration-test caller (retire it or keep it as the per-event API)

extract_from_supplemental_info / process_supplemental_information / _route_entity_extraction /
_create_pseudo_event have ZERO production callers (only each other + 2 tests). The temp *-event.json
it materializes writes NO -parsed.json sibling, so the PR-704 people_groups fail-loud WOULD raise on
that path IF it ran — but it doesn't (dead code). Also it never carried book/author/series (same
Unknown-provenance gap, pre-existing). Decide: wire it (thread book metadata + write the sibling) or
retire it. Not a live regression (dead path).

### Group 15 - after the Phase 3 refactor: failover tests (owner 2026-11-18)

Run once the refactor (Groups 1-14) is complete, in dev, with owner approval for the deploy and the
Grok spend. Each test checks the outcome the owner asked for: downtime is acceptable, a lost book or
repeated paid work is not. For each: the alert arrives on Slack and email, the book is deferred (never
dropped), and after recovery the run continues from where it stopped (compare Grok request counts and
per-step counts against an uninterrupted run).

- **Task killed mid-Phase 3** (stop the ECS task; also a SIGKILL-equivalent): relaunched, resumes.
- **AZ loss:** block AZ1 (e.g. NACL deny on PublicSubnet1/PrivateSubnet1): the NAT comes back in the
  other AZ (1.2c), a new task runs in PrivateSubnet2, the book resumes.
- **NAT / networking loss mid-run:** delete the NAT or blackhole the default route: `connectivity`
  deferral, automatic resume when NAT is back.
- **Grok funds:** under $50 at start (stops before spend); $10 alert mid-run; xAI credit refusal
  mid-run (simulate with an invalid-credit response or a test key): `funding` deferral, resume after
  top-up.
- **OpenSERP / Nominatim / NARA unavailable:** behave as D8b-D8d, and resume.
- **Every external service** in the 1.2f inventory (Grok, NOAA weather, geocoding, archive.org,
  HyperWar, ...): service down and network down, at start and mid-step; a Grok batch failed,
  expired or partly failed (resubmitted whole or only the failed requests).
- **AWS services:** SNS publish fails, SQS delivery fails, S3 put/get fails, DynamoDB throttles,
  RunTask fails (no capacity), Secrets Manager unreachable: nothing is lost, the work stays queued,
  an alert or a record exists, and the run resumes.
- **Spot reclaim:** stop a Spot task mid-step (SIGTERM) and kill one outright: the attempt is given
  back, the book resumes from its last synced state.
  Owner rule: simulate ALL of these failure cases (2026-11-18). Each case also gets a unit or moto
  test while it is built; this group is the live end-to-end check.

### Track P - Phase 2 changes (needs a new Phase 2 run and a new snapshot)

These change Phase 2's output, so they cannot be tested against `phase2-2026-11-17`. After the Phase 3
groups: run Phase 2 once, take a new snapshot (`scripts/phase_snapshot.py backup`), re-run Phase 3 on
it. Owner: unit/person images checked by the Commons pre-check, vision on flagged ones (D5). The rest of
Phase 2's open work stays in "1. PHASE 2 - OPEN" below.

#### Step: bibliography_resolve (PHASE3_MAP §4.3) (moved here from Group 7)

- **DONE (Group 3 step D, 2026-11-21) - records citing the same footnote are combined (owner 2026-11-21: "combined,
  while maintaining provenance for both"; if one is approved the other is).** Phase 2 writes one footnote as several
  records (the deterministic pass titles it "Unknown", the Grok pass gives it a real title), so the title-based
  reconcile never grouped them: 348 such groups in production. `bibliography.reconcile_bibliography_dir` now folds
  groups sharing `citation_key` (the verbatim text, moved here from the resolver: one definition), never a back-reference
  (`Ibid.`, `*Ibid.*`, `op. cit.`), a cross-reference (`See below, ch. III.`), a bare date or a text under 12 characters.
  The lowest BibliographyID survives; it lists the absorbed ids in `merged_from` (schema 2.31); every citing source
  keeps its mention. Finds queued under an absorbed id belong to the survivor (`bibliography_finds.finds_for`).
  Offline run on the production set (2026-11-21): 2,035 -> 1,472 records (563 combined, all within one book).
  Also fixed: the full-corpus reconcile deleted only per-writer shard files on S3, so a record folded into
  another (the fuzzy pass did this before) came back on the next download; it now deletes exactly the files reconcile
  removed (`ecs_entrypoint._delete_merged_bibliography_records`, an error names any it could not delete).
  Nothing outside the bibliography refers to a BibliographyID in production (scanned 2026-11-21: people
  `biography_sources[].BibliographyID`, supplemental notes and loader mentions are all unset).
- **DONE (Group 3 step E, 2026-11-21) - merge pointers; the DynamoDB entity path retired (owner 2026-11-21: "we are
  not full JSON in DynamoDB, creating a new table to handle pointers is OK").** New table `{env}-wwii-id-aliases`
  (`cloudformation/storage.yaml`, pointers only: `alias_key = <entity>#<old id>` -> `survivor_id`, source, time) and
  `src/utils/id_aliases` (`record`, `resolve` following chains, cycles said). A pointer is stored BEFORE a merged-away
  record is deleted, else the record is kept and the merge retried: the bibliography full-corpus reconcile
  (`bibliography.record_merge_pointers`, then the S3 delete), the dedup merge (`dedup.merge._pointer_stored`, people
  and generic) and the dedup UI's generic merge. Retired (nothing wrote or read them): the ten empty per-entity JSON
  tables (removed from the template; deleted while empty), the `{env}-wwii-import` task, `import_to_dynamodb.py`,
  `lambda_handlers/import_handler.py`, and the no-op hooks `_materialize_from_dynamo`, `_dynamo_merge_sync`,
  `_sync_entity_to_dynamo`. Needs a deploy (the new table) before the next full-corpus reconcile or dedup: until
  then a merge keeps its merged-away records (no loss; retried).
- ***refactor* - FIX IN PHASE 2 (owner) - a quarter of Phase 2's "bibliography" is not citations,
  found only in Phase 3.**
  Of the 2,035 records, 534 fail `_looks_like_citation` (narrative footnotes, e.g. "An American heavy
  tank did not reach the theater until 1945") and are only moved to `output/narrative_notes/` by the
  Phase 3 resolver (`_relocate_narrative_note`). The test is deterministic, so Phase 2 could route them
  at write time; until then they pass through the dedup review and bibliography reconcile as citations.
  Counted 2026-11-17 by running the resolver's routing functions offline on the downloaded set.

#### Step: event_provenance_stamp (PHASE3_MAP §1 step table) (moved here from Group 12)

- **MED - it runs in the wrong phase.** It needs only Phase 2 output, but runs in Phase 3 inside the
  OpenSERP group ("was gap 3"), so after Phase 2 no event has a SourceSectionID and Phase 2's own
  provenance validation cannot check the event -> section edge. Move it to Phase 2, right after the
  source_section records are written; keep a Phase 3 re-check only if needed.

#### Step: equipment_images (PHASE3_MAP §4.5) (moved here from Group 13)

- Wikipedia/Grokipedia images on units and people should reuse this module (entry "Wikipedia /
  Grokipedia images on people and units").

#### Step: photos from Phase 2 (image_map_vision, image_person_link, image_place_link) (moved here from Group 10)

- **Owner question (open, Q13 at the top) - do photo URLs found in Phase 2 go to the URL-review queue?** Photos from the source
  document are part of an approved source, so they are not new finds. Wikipedia and Grokipedia images
  that Phase 2 attaches to people, groups and equipment are web URLs; the 2026-11-17 decision says
  every URL find goes to review. Decide whether those count.

#### Wikipedia / Grokipedia images on people and units (owner question 2026-11-17)

Owner rule: Wikipedia and Grokipedia images are trusted as a rule (no URL-review queue). Open
question (Q14 at the top): what happens when the image is not the person, or shows the unit in another war. Verified
in code and on live S3 data (`output/people/`, 531 records; `output/people_groups/`, 1,116 records,
synced to `tmp/phase3-review/imgcheck/`, not committed):

- Only the article's lead image is taken (`prop=pageimages`), never images from the article body.
  Grokipedia supplies no images (`src/enrichment/grokipedia.py`).
- Nothing checks the image. Units: `_add_wikipedia_image` (`src/enrichment/groups_wikipedia.py:242`)
  inserts the lead image as `images[0]`. The only gate is that the article text mentions WWII
  (`_in_wwii`, `:56`); the image itself is never judged. Equipment is the exception: Phase 3
  `equipment_images` confirms each image with Grok vision (pending/verified/rejected, attempt cap,
  needs_review).

Findings:

- **HIGH - unit images from the wrong era or the wrong subject are on live records.** Of 52 unit
  images, examples: "IX Bomber Command" -> `KC-135A_refuels_B-52D_during_Vietnam_War.jpg` (the lookup
  landed on the 19th Air Division article); "Tank Destroyer" -> an Italian Centauro at exercise
  "Scorpion Legacy 2025"; "Ninth Air Force" -> `Emblem (Cold War).png`; "Germans" -> a Reichstag panorama;
  "Rundstedt" (a person extracted as a unit) -> his portrait. Fix (DRY): generalize
  `src/enrichment/equipment_images.py` into one entity-image verifier (same states, attempt cap,
  needs_review and alert) used for equipment, units and people, with the prompt per entity type
  (unit: insignia or the unit in 1939-1945; person: a photo of this person). Cost control first: a
  deterministic pre-check on the Commons file metadata already fetched for the license
  (`_wikipedia_common.fetch_commons_license`, `extmetadata`: `DateTimeOriginal`, file title words such
  as "Vietnam", "Korea", "Cold War", a year after 1945), and vision only for what it cannot decide.
  DECIDED (owner 2026-11-17): vision only on the images the pre-check flags; switch to every image if
  the pre-check misses cases (count what it passes and spot-check).
- **HIGH - a person's Wikipedia portrait never reaches the person JSON.** `_store_wikipedia_image`
  (`src/extraction/enrich_biographies.py:450`) saves the photo under `person_photos/` (69 files in S3)
  and an in-memory cache; the only reader, `search_wikipedia` (`:686`), assigns it to an unused
  variable (`grok_info`). No live person record has `images` or a portrait link. When this is fixed, the
  same verifier applies: a lead image can be a signature, a grave, a ship or a map, and a non-person
  image must not be shown as the portrait.
- **MED - the article match itself can be wrong.** "IX Bomber Command" matched the 19th Air Division
  article and still passed `_in_wwii` because that article mentions WWII. A redirect to a different unit
  should be detected (requested title vs resolved title) and the match sent to review.
- **LOW - a person extracted as a unit.** "Rundstedt" is a `people_groups` record; belongs with the
  Phase 2 entity-type checks.

#### Wikipedia / Grokipedia footnote links (owner question 2026-11-17)

Are the citation (footnote) links of a Wikipedia or Grokipedia article followed and judged for WWII
relevance? No. Verified in code:

- Wikipedia: every lookup asks only for the lead section as plain text (`prop=extracts|pageimages`,
  `exintro`, `explaintext`; people `enrich_biographies._build_wikipedia_request`, units
  `groups_wikipedia._lookup_group`, equipment `equipment_wikipedia`). The reference list and its links
  are never requested (no `extlinks`, `references` or `cite_note` use anywhere in `src/`).
- Grokipedia: `_article_text_from_html` (`src/enrichment/grokipedia.py:259`) keeps the article text
  and drops every `href`, so its citation links are lost.
- People only: the biography prompt asks Grok for `source_urls` (`prompts/biography.yaml:45`), i.e.
  URLs it reads in the text or proposes itself. `validate_source_urls` (`enrich_biographies.py:968`)
  fetches each (`url_hygiene.fetch_text_safe`, Wayback fallback), asks Grok whether the page is about
  "the WWII-era person" (`:940`), and writes the relevant ones straight into
  `biography_sources[]`, with no human review. This fetch bypasses the central `url_fetch` / URL
  registry, so the same URL is fetched again for each person and each run.
- `references` in the same prompt are entity NAMES (units, people), followed by name lookups on
  Grokipedia/Wikipedia (`search_references`, max 3), not links.
- **MED *feature* - DECISION (owner 2026-11-17): follow the citation links of Wikipedia and Grokipedia
  articles, judge their WWII relevance, and send the relevant ones to the URL-review queue for a human
  to confirm.** Reuse, no new mechanism:

  - Extract links with the M4 link extractor (`link_assets.extract_link_assets`: media type, relative
    links, dedup) on the article HTML: Wikipedia `action=parse&prop=externallinks` (or the rendered
    references section), Grokipedia's already-fetched HTML before `_article_text_from_html` strips it.
  - **Same two Grok checks as the OpenSERP page links below (pre-validate from URL + footnote text
    before fetching, then validate the fetched page).**
  - **Order (owner 2026-11-17): Grok judges first; only a positive verdict reaches the human.** Grok
    is asked whether the linked page is relevant to this entity in WWII (title, snippet, footnote text,
    and the fetched page when available). Positive -> URL-review queue. Negative -> recorded (per
    URL, entity) and not queued. Reuse `link_relevancy.should_enqueue_link`
    (`src/extraction/link_relevancy.py:93`), batched, but it does not meet this rule today: a
    whitelisted host is enqueued with no Grok verdict (`:109`), and no client or any error enqueues
    "when in doubt" (`:111`, `:121`). For this path: blacklist still drops first; whitelist and errors
    do not skip Grok; a Grok error or missing client leaves the link pending for the next run (with
    an OBSERV count), never queued unjudged. **The in-document link review (M4, `link_asset_review`)
    follows the same rule (owner 2026-11-17)**: change `should_enqueue_link` itself, so every caller
    gets it.
  - Enqueue through the shared enqueue helper (OpenSERP entry above) with the article URL, the entity
    ULID and the footnote text as provenance; the human approves in the URL-review UI; approval submits
    to Phase 0.
  - Apply the (URL, entity) verdict keying and the checksum re-check from the OpenSERP section.
  - The same `links.follow` settings (hops, per-page cap per scope, same-domain vs external) as the
    OpenSERP page links below; an OBSERV line when a cap is hit.
- **MED - Grok-proposed `source_urls` skip review and the central fetch.** Keep the existing Grok
  relevance check (`_validate_url_relevance`), and send only the positive ones to the URL-review
  queue instead of writing them to `biography_sources[]`; route the fetch through `url_fetch.fetch`.
  Until a human approves, a URL is not written as a source.

#### Code defects found by the 2026-11-17 documentation review (each verified in code)

- **Person -> group membership is not wired**: nothing in Phase 2 or 3 fills `members[]`
  (`_link_person_to_groups` is reachable only from the CLI/test `enrich_all_people`). Owner decision.
- **`validate_phase2` does not trace `source_section` or `images` mentions** (`_MENTION_ENTITIES`,
  `validate_phase2.py:112-119`).

LOW

- Award sources: only the `hall_of_valor` adapter is built; the other registry rows are skipped.

#### People: surname-only names are enriched from a Wikipedia disambiguation page (HIGH)

Found 2026-11-16 (USA-E-XChannel, owner report; Grok request cache key
`19bc247c3421978c86fdd8a007251c8d65453cc9c94ef2176d2a10368fb8709b`, type `api`). The book names
"Maj. Gen. Eugene M. Landrum" once (record `eugene m landrum.json`, enriched correctly 2026-11-15)
and then "Landrum" alone (chapter 10, 90th Division drive west) - extracted as a SECOND person,
`landrum.json`. Its Phase-2 enrichment (`enrich_biographies.enrich_person_from_sources`):

- Grokipedia: `NOT_FOUND`. Wikipedia `search_wikipedia("Landrum")` returned the DISAMBIGUATION page
  ("Landrum can refer to: Bill Landrum ... Eugene M. Landrum (1891-1967), major general ... Phil
  Landrum ...").
- `extract_biographical_data` then sent that list to Grok (`prompts/biography.yaml`) with only the
  name "Landrum" - no rank, unit, date or book context - asking for one person's biography. A wasted
  request at best, a wrong person at worst. It was one of the 3 round-9 requests behind the
  2026-11-16 `batch.rounds_over_cap` alert.
- No follow-up: nothing fetches the chosen person's OWN Wikipedia / Grokipedia page after Grok
  answers; whatever Grok extracts from the snippet becomes the biography.
  OPEN: when the batch answers, record whom Grok picked for "Landrum" (expected: Eugene M. Landrum,
  the 90th Division's commander from 13 June 1944).
  ACTION (deterministic first, cost first):

1. Resolve a surname-only person to a full-name person of the SAME book before enrichment
   (same surname, a full-name mention earlier in the book / same chapter or unit); attach the
   mentions to that record (ties to the 504 surname-merge suggestions) and skip its enrichment.
2. Never send a disambiguation page to Grok: detect "can refer to" / "may refer to" / list-only
   pages (Wikipedia `pageprops.disambiguation`) and treat as not found - or pick the entry using
   the book's context (rank, unit, date, nationality), then FETCH that entry's own page.
3. Pass the book context (rank, unit, date, the citing sentence) into the biography prompt, and
   require the answer to echo which article it used, so a wrong-person answer is detectable.
4. Count it: OBSERV `enrich.disambiguation_page` / `enrich.surname_only_skipped`.

#### Places: the hierarchy from the Phase 2 Wikipedia/Grokipedia lookup is guessed (HIGH, owner 2026-11-25)

Found 2026-11-25 while scoping the Group 6 MED item "create the missing region/country" on the
`phase2-2026-11-17` places (995). The parent names Phase 3 links by come from Phase 2's place lookup
(`places._build_new_place_record` -> `enrich_places.enrich_place_from_wikipedia` -> `_parse_wiki_page`),
which guesses:

- **Continent = the first keyword in the intro + categories** (`_CONTINENT_KEYWORDS`; "United States"
  anywhere means North America). At least 10 of the 35 places whose continent has no record are wrong:
  Utah Beach, Omaha Beachhead, Pointe du Hoc, both Orne River records, Poole, the Persian Corridor and
  the Mediterranean Theater -> North America; Okinawa -> Oceania; the Pacific -> Asia.
- **Country = whatever follows "Towns in " / "Populated places in " / "Geography of "**
  (`_extract_country_from_cats`). Of the 23 `country` values with no place record only Kiribati is a
  country; the rest are states, provinces, departments, counties, districts and two cities (Louisiana,
  Ontario, Bavaria, Manche, Calvados (department), South Hams, Bruges, Buffalo, ...). Devon and
  Brittany (Salcombe, Woolacombe, Rennes) and the Pacific's `country: Asia` come the same way.
- **Seas and oceans get a continent** (Atlantic, Mediterranean, North Sea, English Channel -> Europe);
  a body of water has no containing place.
- **Wrong pages are accepted:** a disambiguation page (`Orne_(disambiguation)`), a look-alike article
  (Les Moulins -> a Quebec municipality, northern zone -> `North_Zone`), and loose Grokipedia matches
  (`_matching_place_page` substring test: Atlantic -> "Atlantic U-boat campaign of World War I", Pacific
  -> "Lost Battalion (Pacific, World War II)", Mediterranean -> a U-boat campaign page).
- No source is recorded per hierarchy field (also Group 6 MED "the hierarchy has no source").

ACTION (free lookups, no Grok):

1. Take the hierarchy from Wikidata: the Wikipedia fetch already returns the QID (`pageprops.wikibase_item`,
   folded into `sameAs`). One free request per place gives instance of (P31: ocean, sea, town, region...),
   located in the administrative entity (P131, a chain with QIDs), country (P17) and continent (P30). Store
   them with the QID, property and fetch date (provenance). An ocean/sea gets no parent. Keep the keyword and
   category guesses out of the hierarchy (at most a hint marked as such).
2. Treat a disambiguation page (`pageprops.disambiguation`) as not found, and require a Grokipedia page
   title to match the place name, not contain it (same class as "People: surname-only names are enriched
   from a Wikipedia disambiguation page" above).
3. Backfill the existing places with a script that re-runs only this free lookup (the
   `wikipedia_checked_at` gate means a Phase 2 re-run would not re-fetch them); no Phase 2 or Grok run.
4. Count it: OBSERV lines for the hierarchy source used, disambiguation pages refused and Grokipedia
   pages refused.

**PHASE 3 OVERLAP - fix together, in one change (owner 2026-11-25).** These Group 6 items consume this
hierarchy and must be done with it, not before:

- "a missing level is skipped silently" (MED, create the missing region/country): create parents from the
  Wikidata facts (name, type, QID), not from today's `country` / `continent` strings, which would mint
  Bruges as a country and link Utah Beach under North America;
- "a parent is chosen by name alone" (DONE 2026-11-24): switch the match to the Wikidata QID, which also
  removes the ambiguous-name case; the coarser-type rule stays;
- "a parent is never corrected", "two representations of the same edge" (`containedInPlace`), "the
  hierarchy has no source", "one country for the whole war" (dated containment: Wikidata P17 is the modern
  country, the WWII-era country stays a Phase 3 enhancement) and "region is asked only once";
- Phase 3's Grok hierarchy step (`enrich_all_places`) asks from model memory with no citation: run it only
  for places Wikidata cannot place, and mark its answers as unsourced;
- the UI review screen for place parents ("UI - review place parents the pipeline will not guess"), whose
  field-mismatch cases (Salcombe -> Devon, Pacific -> Asia) come from this lookup.

#### Phase 2 re-runs: image / map / source-section records de-duplicate against LOCAL disk (MED)

Found 2026-11-16 with the weather/casualty duplicates (fixed: `ecs_entrypoint.REHYDRATED_ENTITY_DIRS`
now restores weather, logistics and casualties). Still exposed when a fresh container re-runs them:
`images.extract_images` (local `images/index.json` + `_load_existing_urls`),
`external_maps._check_duplicate` (globs the local maps dir), `source_section` (scans local section
dirs). Each runs once per normal run today, so a first run is clean; a later Phase 2 re-run would
write duplicates. ACTION: rehydrate their RECORD files (not `images/files/` binaries) or dedup
against S3, with a test like `tests/unit/test_phase2_resume_rehydrate.py`.

#### Older backlog - HIGH list

- **[MED · data loss] A schema-blocked weather mention leaves an empty shell record, and the event is marked processed (2026-11-07).**
  `weather_central._find_or_create_weather` writes the new record (`extracted_data: null`, `event_mentions: []`) BEFORE
  `_add_event_mention` merges the statement; if that merge is refused by the write guard (`locked_json.blocked_schema_invalid`),
  the shell stays and `extract_weather_central` still marks the event processed, so the statement is never retried. Build the
  full record (statement + mention) and write it once, and do not mark the event processed when a merge was blocked; add a test.
- **[HIGH · data loss] Entity filenames use the ULID TIMESTAMP prefix (`id[:8]` / `[:12]`) (found 2026-11-07).**
  Two records with the same name created in the same millisecond get the same filename and the second write overwrites the
  first. Equipment and weather are fixed (random tail `id[-8:]`; both locate records only via their index). Still affected:
  `src/extraction/people.py` (`person_id[:12]`), `places.py`, `dates.py`, `logistics.py`,
  `batch_parallel.py` (shared helper). Before switching each, confirm nothing recomputes the filename from the ID to find an
  existing record, then add a same-ms collision test per writer.
- **[MED · quality] Equipment records written before schema 2.29 keep ungrounded Grok text (2026-11-07).**
  The old Phase 2 gap-filled `description` / `specifications` / `alternate_names` / `variants` from an UNGROUNDED Grok
  call, for generic AND specific records, with no marker telling it apart from narrative text. Phase 3 `equipment_images`
  strips the sourced enrichment from generic records but cannot identify these fields. The planned full reset + rerun
  regenerates every record under the grounded rule; if any pre-2.29 equipment record must be kept instead, re-extract it.
- **[LOW · completeness] Unresolved named vessels are not re-resolved automatically (2026-11-07).**
  A vessel left `identity_scope: unresolved` (Wikipedia unreachable -> `identity_resolution.transient: true`, or no
  date-consistent candidate) keeps its `"<name> (unresolved vessel, <year>)"` record until an operator sets
  `canonical_name` (the `equipment.vessel_unresolved` alert says so). Add a Phase 3 pass that re-runs
  `equipment_identity.resolve_vessel` on transient ones and, when resolved, merges the record into the ship's record
  (dedup gate) - with a test that two years' mentions resolve to their two ships.
- **[MED · provenance] People marked `enriched` with no source link (P3-A5, 4 people: J. M. Stagg, M. D. Taylor, G. C. Marshall,
  D. D. Eisenhower; found 2026-11-07).** `validate_phase3` FAIL: `enrichment_status=enriched but no source link (top-level/biographical_profile/external_data)`. Find which enrichment path sets `enriched` without writing a source URL.
- **DONE 2026-12-08 (`already_enriched` is now its own counter; `skipped` keeps the rest) — was [LOW · observability] `enrich.summary` label `skipped_already` is misleading** (`src/extraction/people.py:893`). The
  `skipped` counter also counts "attempted, not enriched" (e.g. Wikipedia rate-limit deferral), so 59 of 62 people read as
  "already enriched" when they were deferred. Split into `skipped_already` vs `deferred`.
- **[MED · enrichment] Deferred Wikipedia lookups have no automatic retry.** XChannel-8: 194 transient (28 `rate_limited`,
  166 `backoff_active`), people enriched 3/62; Phase 3 does not retry, so records stay unstamped until Phase 2 is re-run.
  Repeated same-day dev runs share one NAT egress IP, which likely kept it rate-limited. Decide: scheduled re-enrich pass for
  records with no `wikipedia_checked_at`, or accept and document.
- **[HIGH · provenance/design] Stop trusting Grok to TRANSCRIBE paragraph numbers — resolve fulltext DETERMINISTICALLY (owner 2026-10-30).**
  Today the events extractor feeds Grok `Paragraph_1..Paragraph_N` and asks it to echo back the paragraph_numbers per
  sub-event; we then LOOK UP fulltext by those numbers. Asking an LLM to copy identifiers we already own is a mechanical
  transcription task it does badly (hallucinated sequential 264..1700 ranges -> no_resolved_paragraphs -> every entity
  extractor starves; the recurring paragraph_numbers fingerprint). This VIOLATES the codebase's own 'never trust the LLM
  for an identifier/key' rule that we already apply to PersonID/GroupID (minted server-side). PROPER FIX: the LLM returns
  only the SEMANTIC grouping (e.g. a short verbatim quote / first+last sentence of each sub-event span); the CODE maps that
  quote back to paragraph absolute_numbers deterministically (substring match against parsed text). The LLM never owns a
  provenance key. Eliminates the starvation class entirely (not just detects it). INTERIM (shipped): _validate_paragraph_range
  rejects+resubmits an events response whose paragraph_numbers are mostly out of [1..N] (band-aid; keep as defense-in-depth).
- **[HIGH · data-loss] OPTIONAL-entity persistence bugs — DIFFERENTIATED root causes (XChannel-8 overnight 2026-10-30).**
  Investigation split the earlier conflated 'count->persist=0' into distinct bugs (places is SEPARATE — see the batch
  positional-mapping bug above):

  - **supplemental (write crash): ✅ FIXED (PR #635)** — mkdir(parents=True) the bibliography dir before the review_queue write.
  - **logistics (100% schema-drop):** Grok returned items but ALL dropped at validation
    (`logistics.items_dropped dropped=4 received=4 kept=0`, `chunk.summary items_in=8 results_out=0`, yield.logistics
    regression). Same CLASS as the groups/equipment field-mismatch (#634): investigate the logistics item schema vs
    the prompt's emitted fields; likely a required-field/field-name mismatch rejecting every item.
  - **equipment:** genuine Grok-returned-0 this run (the #634 common_name coercion is correct but wasn't exercised);
    recall-vs-truth still unverifiable (equipment deterministic baseline=0). Not a bug this run.
  - **maps:** ran, found 0 — likely legitimate for a fetched-HTML chapter (maps need in-doc figure links). Low priority.
- **[HIGH · throughput] Synchronous Phase-2 per-person bio enrichment is ~3 min/person, serial.** XChannel-8 (2026-10-29)
  took 2h40m (9613s) because enrich_biographies runs Grokipedia+Wikipedia search + photo fetch INLINE per person for ~17+
  people serially ('Searching Wikipedia...' ~3 min each). FIX candidates: (a) parallelize/bound per-person enrichment, (b)
  move bio enrichment OUT of the synchronous Phase-2 critical path (it's enrichment, not extraction), (c) a hard per-person
  wall-clock. Batch mode hides this (defers); synchronous mode exposed it.

#### Older backlog - MED list

- **[HIGH · data quality · 2026-11-11] Extraction defects found by the provenance validation
  (USA-E-XChannel, 20 chapters; report `output/reports/provenance/USA-E-XChannel-phase2.json`).**
  **PARTLY ✅ DONE (code check 2026-11-16):** (b) mention-in-wrong-sub-event and (a)/(d) paragraph numbers: all discovery now runs over 3-paragraph raw windows and each item is settled against the window text and attributed to the sub-event holding its quote, with its paragraphs taken from where the quote is (`windows.settle_item` / `attribute_found`; `_PARAGRAPH_KEYS` = `paragraph_numbers`, `paragraphs`). (c) an unsupported quote is repaired to the source sentence or the item is dropped (`quote_unsupported`). (e) bibliography note locators: `supplemental.locate_notes` sets `reference_number` / `verbatim_reference` deterministically. Re-validate on the next E2E before closing.
  (a) logistics `paragraph_numbers` are NOT chapter paragraph numbers: the prompt gives the model the
  sub-event text with no paragraph numbers (`logistics._get_sub_event_text` joins the fulltext), so it
  numbers them itself (41 of 61 cited numbers fit a 1-based count within the sub-event; 67 fail).
  Fix: number the paragraphs in the prompt, or resolve them from `original_text` (anchor_resolve).
  (b) 183 entity mentions quote text that is in ANOTHER sub-event of the chapter (places 50, equipment
  55, dates 38, people_groups 23, people 16): the mention is linked to the wrong sub-event. (c) 66
  `original_text` values are not in the book (paraphrases, e.g. "after 1940 defeat"; chapter
  headings). (d) 11 equipment paragraph numbers exceed the chapter. (e) all 854 bibliography mentions
  of the book have no note locator (no `reference_number`, empty `verbatim_reference`).
  (f) Phase-3 run (2026-11-11, pre-Phase-3 data): 7 enriched records name no source (people
  georges bidault, frank m andrews; 5 equipment incl. V-1) - P3-A1; every cited note of the 10
  footnoted chapters has no bibliography entry (follows from (e)) - P3-C1.
  (g) SILENT places shortfall, chapter 8 (rerun 2026-11-11): places extracted for sub-events 1-2
  only (10 refs; 0 in sub-events 3-12 although the text names Colleville 25x, St. Laurent 25x,
  Carentan 24x, Merderet 18x, Vierville 14x). Task log: `chapter8full-parsed.json: places=10`, no
  warning, and the yield gate did not fire. ROOT CAUSE (2026-11-12): the places request asked the
  model for coordinates (a geographic lookup, not reading); the same request without them answered
  12/12 twice. FIXED: Phase 2 places carry no coordinates; Phase 3 geocodes the 215 places that held
  Phase-2 guesses. OPEN: a per-sub-event coverage check on entity answers (re-ask the sub-events an
  answer leaves out), and repair chapter 8 (re-ask its places).
  (h) Recall varied run to run when a whole chapter was asked at once: chapter 8 places 42 / 118 /
  89, people 55-84 mentions. CAUSE: one request per chapter (~37k tokens, 12 sub-events) - the
  model decides how much is enough (one answer: a flat 3-4 places per sub-event). FIXED for
  places (2026-11-12): one request per sub-event (`batch_parallel._per_sub_event`); three runs gave
  227 / 226 / 226 mentions, near-identical per sub-event, and the provenance check passes them.
  FIXED for dates (2026-11-12): chapter-wide 74 mentions; per sub-event 91 / 98 / 99, all 12
  sub-events covered, 0 provenance gaps (the one chapter-wide-only date was "July 1944" stored as
  exact 1944-07-01). Places and dates for a sub-event share its text as the cached first message.
  Note: per-sub-event requests have new cache keys, so re-running an already-extracted chapter
  pays again for its places/dates/people.
  FIXED for people (2026-11-12): chapter-wide 78 mentions (10/12 sub-events; 2 name nobody);
  per sub-event 105 / 103 / 102, 0 provenance gaps. Per sub-event the model names people as the
  passage does ("Gerow", "Jodl", "Sperrle"); chapter-wide it filled in full names from background
  knowledge, and once named a person the text never mentions ("Eugen König"). Surname-only and
  split records ("Bradley" / "Omar Bradley") are for entity resolution (the OOB spine), not the
  extraction prompt.
  OPEN: move the optional extractors to `_per_sub_event` too (each with a 3-run check).
  FIXED for people_groups (2026-11-12): chapter-wide 54 mentions; per sub-event with the old
  prompt 78 / 69 / 84 - the prompt's 'division|corps|army' left the model to decide per run
  whether regiments, battalions, army groups and British units counted. With every echelon and
  nationality named, full designations asked for and ships left out (they are equipment):
  258 / 267 / 266, 11/12 sub-events, 0 provenance gaps. All four core entity types now share each
  sub-event's text as one cached first message.
  OPEN (review 2026-11-12): group enrichment (`enrich_groups.enrich_all_groups`, not wired today)
  has no specificity gate - with ~4x more, finer groups ("Group under Lt. X", "SHAEF staff",
  companies) each would cost a Grok call. Gate it on a derivable unit_key before wiring it in.
  FIXED for equipment BROAD (run 1) (2026-11-12): chapter-wide 99 items (95% of quotes verbatim);
  per sub-event 358 / 331 / 317 (97-98% verbatim), 336 through the shipped code. Shared code:
  `src/extraction/sub_events.py` (views, failure alert, stop rule, `run_sync` for synchronous
  extractors) now serves all five. Items are pinned to their sub-event's paragraphs, and the run
  cache key carries the Sub-eventID (EventID alone would have served every sub-event the first
  one's answer). Run 2 (REFINE) is one call per item, ~3.4x more per chapter (chapter 8: ~100 ->
  ~340). Concurrency: 3 event workers x 8 workers = up to 24 requests in flight per process, all
  on the shared rate limiter. Old chapter-wide "broad" cache entries are orphaned: re-running an
  extracted chapter pays again.
  FIXED (2026-11-12, step 1 of 4): every equipment Grok call is batchable, ONE batch round per
  dependent stage (`sub_events.run_all`): broad -> refine -> identity -> source re-check ->
  (persist: vessel disambiguation, enrichment). Refine and prepare run concurrently; nothing is
  written before the requests a record depends on are answered; identity resolution, source
  re-check and stub creation no longer swallow the batch signal (they wrote unresolved records
  without their re-checked fields); a failed item leaves the chapter unmarked for a retry;
  enrichment's cache key is the record + source URLs, not the fetched text.
  BATCH ORCHESTRATION (owner design 2026-11-12) - remaining steps:
  (2) Phase 2 driver: loop collect -> submit -> re-run until nothing is queued (all of Phase 2,
  core + every optional extractor), with a round cap; over the cap -> ALERT plus automated
  diagnostics (queued request counts by cache_type/stage, keys queued in consecutive rounds =
  submit/lookup key divergence, sample prompts), extendable as new cases appear.
  DONE 2026-11-12 (`phase2_extract._run_batch_rounds`, `src/utils/batch_rounds.py`,
  `batch.max_rounds`: 8): a cap stop alerts, writes `.phase_results.json` `incomplete` and
  exits 1. Steps 4-5 (maps, images, source sections, analysis, stats) now run once after
  the rounds. Source-section enrichment is not batch-aware yet (runs live after the rounds)
  - audit it and the other optional extractors for swallowed BatchModeCollecting.
    (3) ECS: the container waits up to 90 min PER BATCH ROUND for Grok (goal: prevent container
    churn); a round not back in 90 min -> enqueue + exit, the Lambda poller resumes it, and the
    resumed container follows the same rule for further rounds. The retrieve re-run must keep
    batch mode for the next round (today `_retrieve_rerun_env` strips it: equipment runs live).
    The shutdown wait is configurable (shorter for testing).
    FOUND 2026-11-12: (a) `run_submit_only` monkey-patches `poll_batch` in the PARENT process but
    runs Phase 2 as a subprocess, so the patch never applies: the child already waits in-task,
    up to 24 h (`poll_batch` `max_hours=24`); (b) on that timeout a partial result is a count
    mismatch, which forces a LIVE retry of every request (`_retry_failed_batch(force=True)`);
    (c) after a round-cap stop (exit 1) the last round's batch is still enqueued, so the poller
    can launch a retrieve-only re-run that finishes the book LIVE and triggers Phase 3 - skip
    the enqueue (or refuse the retrieve) when `.phase_results.json` has `incomplete`.
    DONE 2026-11-12: each round waits `batch.in_task_wait_minutes` (90; env
    BATCH_IN_TASK_WAIT_MINUTES); a round not answered by then is HANDED OFF - metrics with the
    submitted ids saved, no live retry, credit reservation kept, Phase 2 exits 75 with
    `pending_batch`; the task enqueues exactly that batch (`_settle_phase2_task`). The
    retrieve task resumes Phase 2 IN BATCH MODE from the next round (`BATCH_ROUND_START`, the
    round is in the batch name, now kept in the metrics/job). Exit 0 -> post-process; any other
    exit (incl. the cap) -> nothing enqueued. The ineffective poll stub in `run_submit_only`
    still serves Phase 3's path (it never reaches the child either).
    (4) One container per book/resource; one book at a time for now (parallel later). A second
    book submitted while one is batched must never co-mingle with it (per-book jobs, batches,
    locks). A book split across several batches keeps provenance, one consolidated dedup and
    one consolidated Phase 3.
    CHAPTER SCOPE (2026-11-12): re-submitting one chapter now runs Phase 2 on that chapter only
    (`PHASE2_CHAPTERS` from the Phase 1 manifest; carried on the batch job to a resumed run).
    OPEN: the manifest is consumed on read (`_read_manifest` deletes `pending#parsed#<book>`), so a
    retry/reconcile after a task died before its first batch job falls back to the whole book (as
    before) - persist the scope (e.g. a `scope#<book>` row) if one-chapter retries matter.
    LOW (review): `_build_mention` falls back to a random Sub_eventID when a sub-event has none
    (merge_mentions then cannot dedup across rounds); `enrich_groups._maybe_source_recheck`
    swallows BatchModeCollecting (groups enrichment is not wired today).
    OPEN (pre-existing, review 2026-11-12): person enrichment (Grokipedia/Wikipedia fetches) runs
    synchronously inside the people index lock (`_batch_extract` -> `enrich_record`), so it blocks
    the event loop and serializes sub-events / chapters. Move it after the index write.
- **[MED · entity-resolution] Resolve `people_groups` against the ETO Order of Battle (the authoritative unit spine).**
  Moved from the steering "known gaps" list (2026-11-04). Name-level resolution exists (`find_duplicate_groups`,
  `src/dedup/unit_key.py`, `data/unit_nicknames.yaml`), but nothing resolves groups TO the OOB: the OOB crosswalk
  (`src/ingestion/oob_markdown/crosswalk.py`, `entity_emit.emit_crosswalk_to_people`) links command staff -> people only.
  Open: map each per-mention group to an OOB unit, and add the time-bounded `org_attachments[]` on `people_groups`
  (see the schema.org item under HIGH).
- **[MED · provenance] Derive endnote vs footnote `reference_type` from the SOURCE, not Grok.**
  From the retired `messages/TODO_fetch_endnote_content.md`. Endnote text is now fetched and passed to the supplemental
  prompt, but `reference_type` is still the model's call: `supplemental._build_ref_context` only adds a type hint when NO
  text was found, and `_separate_by_type` routes on whatever the model returned. Symptom seen before: Breakout and Pursuit
  (endnote-only) produced `*-footnotes.json`. Fix: set the type deterministically from the source structure (marker style /
  where the definition lives) during parse, carry it in the parsed `footnotes` entries, and override the model's value.
  See `docs/current/features/supplemental/ENDNOTE_HANDLING.md`.

#### Older backlog - LOW list

- **[LOW · observability · DRY review follow-up 2026-11] `src/extraction/logistics.py:390` swallows a whole-chunk
  loss.** `except Exception: logger.error("Batch logistics extraction failed: %s"); return {}` drops the entire
  chunk's logistics on any error with only a bare `logger.error` (no canonical OBSERV, so it never escalates). Convert
  to `observe_error("logistics", "batch_failed", ...)` (anti-swallow; surfaced during P1.4 but out of that PR's scope).
- **[LOW · data-hygiene · DRY review follow-up 2026-11] wikipedia image-URL query-strip inconsistency.**
  `equipment_wikipedia._extract_equipment_page` strips `?query`/`#fragment` from the image URL before the Commons
  license lookup; `groups_wikipedia._extract_group_page` does NOT, so a group image URL with tracking params yields a
  dirty `File:` title and a missed/incorrect license. Make groups strip the same way (surfaced during P1.9).

#### 2.2 NARA resolution redesign (correctness) (from section 2)

- **[HIGH] Back-reference / multi-document citation — two sub-items remain.** Within-chapter DONE.
  OPEN: (a) MULTI-DOC NOTE ("A; B; C" stored as ONE record — LLM overlay's semantic job); (b)
  CROSS-CHAPTER DOCUMENT IDENTITY (ch3 "Irwin Diary" == ch5 — dedup's job).
- **[HIGH] 3 footnote CLASSES — hybrid SPLIT is the gap.** CITATIONAL → bibliography, PROSE →
  ✅ DONE (code check 2026-11-16): `content_class` already carries citation / prose / hybrid with a per-entry `prose_content` (`src/json_schemas.py` supplemental schema; `supplemental._route_one_material` routes hybrid to BOTH). The "OPEN" text below is the original gap.
  notes-event, HYBRID → BOTH. The 3-way split is the Phase-2 supplemental LLM's job. OPEN: add
  per-entry `prose_content` + widen `content_class` to {citation, prose, hybrid}; prompt the LLM to
  SEPARATE prose from citation(s); route prose → `{chapter}-notes-event.json`, each citation →
  `store_bibliography_entry`; regex detector becomes a non-decisional backstop.
- **[HIGH] Capture the actual Bibliography section + abbreviations decoder.** CMH green books have a
  "Bibliographical Note" (full citations) + an "Abbreviations" list (decodes footnote shorthand). Add
  a parser back-matter detector; emit `*-bibliography.json`/`*-abbreviations.json`; prefer
  bibliography-section entries + apply the abbreviations map to footnote verbatims before NARA.

#### 2.3 People / places enrichment (from section 2)

- **[HIGH] People `biographical_profile` (bio TEXT) — confirm Phase configuration.** 0/59 on the
  Phase-2 clean run; likely EXPECTED (bio enrichment moved out of the standard Phase-2 path). Verify
  whether/where it is intended to populate; `enrich.persisted entity=person enriched_now/has_bio/ sources` (#465) will show the truth on a re-run.
- **[FOLLOW-UP] People bio + group enrichment attribution + back-fill.** Group `_source` stamped
  (#462). Remaining: (a) verify/stamp people `biographical_profile` attribution once bios repopulate;
  (b) pre-fix 0/74 unsourced group records only back-fill on a forced re-enrich — add a one-time
  backfill if needed.
- **[HIGH] Phase 2 should capture place HISTORICAL NAMES / ALIASES from Grokipedia/Wikipedia.**
  `enrich_place_from_wikipedia` writes only url+image+hierarchy; pull infobox/native/former names
  (Wikidata P1448/P1705) + Grokipedia body into `historical_names[]` tagged by source. Feeds Phase-3
  name-variant geocoding.
- **[HIGH] Capture CO-REFERENCED place aliases from surrounding text.** `PlaceMention.historical_name`
  is SINGULAR → Grok keeps one. "Bogeyman Hill (Hill 697, the Schwarzer Mann)" names one place three
  ways; we keep the ungeocodable nickname. Change the extraction model to an ALIAS ARRAY (+ prompt)
  tagged by type+language. Geocode recovery (cheapest tier): on a miss, re-read the place's own
  `original_text` for aliases before web/translate tiers.
- **[HIGH] Wire SourceRechecker into People enrichment** (source-first gap-fill of `nationality` etc.
  in `enrich_person_biography`, mirroring people_groups). Minor residuals: Grokipedia fetch real
  `/page/<slug>` not search-results HTML; OpenSERP stamps `openserp_searched` on empty search;
  `time.sleep(1)` on cache hits; HallOfValor name-match recall.

#### [MED] source_section derive failed for 2 sections (clean rerun e4b22d9) (from the end of this file)

"[phase2 step 1/5] Core extraction complete: 4 processed, 2 failed" + source_section.enrich errors=2:
"source_section derive failed for 0GDW2A077AXSFWX53MGV5VTT6G: <hash>" and 7EQS9MD8QY861A2VB8B0NZEYKX.
The error payload is an opaque hash (looks like a cache key / exception fingerprint, not a message) —
investigate what source_section derive raises for those 2 sections. Also benign: "Status server
failed to bind 10.0.22.19:8077 (Address already in use) — continuing" (port reuse, non-fatal).

#### [MED·dedup-false-positive] place dedup is string-only at the Phase-2 gate (no coords) — Roscheid/Schmidt (deferred fix #2) (from the end of this file)

Clean RoerDams rerun flagged Roscheid vs Schmidt as a duplicate ("name similarity 67%") and gated
Phase 3 on it. It is NOT a duplicate — difflib.SequenceMatcher("roscheid","schmidt")=0.667 clears the

> =0.65 threshold by over-crediting scattered shared runs (sch, d). INHERENTLY string-ambiguous: the
> SAME 0.667 is scored by the REAL variant pair "St. Vith"/"Saint Vith" (and St Lô/Saint-Lô is a real
> dup at 0.43) — so NO string threshold/metric separates the false positive from real variants
> (verified: bigram-Jaccard veto and threshold-raise each kill real dups too). ROOT CAUSE: the one
> disambiguating signal — COORDINATES (Roscheid and Schmidt are ~40km apart; St.Vith/Saint-Vith are the
> same point) — does not exist at the Phase-2 dedup gate because geocoding runs in Phase 3 (13/18 places
> had geo_missing_coords). DURABLE FIX OPTIONS (pick when we tackle it): (a) run/augment place dedup
> AFTER Phase-3 geocoding so the haversine distance check can confirm/veto; (b) add an LLM adjudication
> step for name-only matches that lack coordinates (ask Grok "same place?", mirroring the group
> enrichment disambiguation); (c) partial cheap: raise threshold to ~0.72 + add 'st./saint' to the
> geo-prefix strip (still misses St Lô/Saint-Lô). Interim (done 2026-10-26): rejected in the dedup UI as
> not-a-duplicate to unblock Phase 3. Two prior heuristic attempts were REVERTED (each introduced false
> negatives) — do NOT re-attempt a string-only fix; use coords or LLM.

#### MED: same-code consolidation (Phase-2 review, deferred to own PR) (from the end of this file)

- Grokipedia resolution forked 3x: shared src/enrichment/grokipedia.resolve_grokipedia_url exists
  (equipment uses it), but enrich_biographies._grokipedia_query_scan + enrich_places._search_grokipedia_place
  roll their own grokipedia.com/search scrape. Wikipedia API call likewise reimplemented in
  enrich_biographies (x3) + enrich_places. Route all through the shared lib (triples maintenance +
  SSRF surface + drifts behavior, e.g. transient-vs-negative cache conflation enrich_places:329).
- Conservative place-name matcher (exact -> whole-word-longest -> SequenceMatcher>=0.88)
  reimplemented in weather_central._match_place_id, equipment._resolve_place_id, and places. Extract
  one shared helper.
  Larger refactor with semantic-diff risk; own PR, not bundled with the PR6 correctness/security fixes.

---

## Other open items (moved out of the Phase 3 review section; not in a Phase 3 test group)

### Owner questions moved out of the Phase 3 decision list (2026-11-25; not Phase 3)

- **Merge scripts (was D6-Q):** delete the five archived merge scripts (`scripts/archive/`)? Decided already (D6):
  merge scripts must work against S3 (merge pointers, backups); a local mode only where it is easy. See Group 4
  "Merge scripts: review accuracy and schema compliance".
- **`map_features` (was D23, open: Q25 at the top):** retire it? It is a GeoJSON model of what is drawn inside a map (unit positions,
  lines) plus a reverse registration of entities onto a map by place and date (`src/extraction/map_registration`);
  no step runs it. The 2026-11-17 decision D1 says maps keep appearance links only, with no placement model.
  Suggested: retire.
- **`supplemental_info_pipeline` (was D24): DELETED 2026-12-01 (owner).** Was: retire it? It turns supplemental (non-cited) material into
  pseudo-events and runs the entity extractors on them; only `scripts/archive/process_supplemental_info.py` calls
  it, and Phase 2's `supplemental` extraction does that job now. Suggested: retire.

### Site database (PostgreSQL, not built yet): removed records and old ids (owner 2026-11-21; moved out of Phase 3 2026-11-25, was D4/D5)

- **MED - the loader never deletes, so a removed record keeps its row.** `src/loader/load.py` only inserts or
  replaces (`INSERT OR REPLACE` / `ON CONFLICT DO UPDATE`). Pointed at a database that already holds data, any record
  removed from S3 (a merged bibliography record, a deduped person or place, a purged chapter) stays. Fix when the
  loader is built. Options (was Phase 3 decision D4, owner 2026-11-25: "not a Phase 3 issue, PostgreSQL hasn't been
  built"): (a) each load rebuilds into a fresh schema and swaps; (b) each load stamps the rows it writes with its
  load id and deletes the rows it did not touch, a load that did not finish deleting nothing (incremental, fits
  "never reprocess unchanged content"; suggested).
- **MED - old ids must still resolve on the site and in the API.** Load the merge pointers
  (`{env}-wwii-id-aliases`, `src/utils/id_aliases`) into an alias table, so a link, saved search or citation holding
  a merged-away id reaches the surviving record (redirect, not 404). DECIDED (owner 2026-11-25, was D5): leave a
  redirect placeholder to the survivor.

### Code defects found by the 2026-11-17 documentation review (each verified in code)

Phase 3 defects (OpenSERP service, 90-day marker, breaker, batch mode, external maps, NOAA, ...)
are listed once, in the "Phase 3 review" section above; not repeated here. The rest:

HIGH

- **A parse-track upload with no safe slug runs Phase 1 over ALL books.** When no pending key
  yields a slug, `_resolve_pending_launch_book` returns `""` (`trigger_handler.py:2433-2437`), which
  means "all books"; the `unnamed-upload` off-ramp covers only OCR, convert and video uploads. Breaks
  the slug rule (an unnamed upload must go to `needs-review/unnamed-upload/`). Fix: route `.md`/`.txt`
  keys with no slug through `_unnamed_upload`, and never launch on an all-unsafe set.
- **Phase 1 resets the dedup review status for the whole corpus.** `_prepare_phase1`
  (`ecs_entrypoint.py:1092-1103`) writes `{"complete": false}` to `dedup/review_status.json` on every
  Phase 1 task, so parsing one new book discards a pending or finished review of the others.
- **Monitoring that can never fire.** The `{env}-wwii-pipeline` dashboard, the `phase2-duration`
  alarm and the `dlq-messages` alarm (`cloudformation/events.yaml`) watch Lambdas and queues no
  template creates (`phase1-parse`, `phase2-extract`, `phase1-dlq`, `phase2-dlq`). Delete or repoint.

MED

- **Skipped people groups come back.** The people detector never reads `reviewed#` rows; only
  Exclude is permanent for people (places, groups, equipment honour Skip). `docs/current/core/DEDUP_REVIEW_GATE.md`.
- **Dedup Undo restores the snapshot files only**: not the reference rebase, `index.json` or the
  report group (`dedup_ui_handler` undo path).
- **The ECS dedup detection passes no Grok client**, so ambiguous people matches get no Grok check.
- **`doc#` rows can be stuck**: the dispatcher's `DocFailed` state leaves a failed doc at `running`;
  `needs-review` has no exit (`human_gate` is deployed but never invoked). `docs/current/core/DOC_LIFECYCLE.md`.
- **`_seed_docs`** uses `parts[1]` as the book (the namespace for `_system`/`user-` uploads) and is a
  no-op on chapter-parsed events (`output/content/` keys).
- **Intake suffix mismatch**: `.htm`, `.xhtml`, `.webp`, `.bmp` are in the track suffix sets but not
  in `_CONTENT_SUFFIXES` (`trigger_handler.py:687`), so they are rejected as `unrecognized-type`.
- **8-character ULID filename suffixes** (`batch_parallel.py:322`, `people_groups.py:47`): the first
  10 ULID characters are the timestamp, so 8 characters separate ids only ~1 s apart - two same-named
  records minted in the same second would collide. Use 12 like `people.py`.
- **Dead config**: `api.grok.timeout` (60) and `api.grok.max_retries` are not read (the client uses a
  600 s read timeout and 5 attempts, `grok_client.py:479,1477`); also `maps.*`, several
  `external_maps.*`, `aws.*`, `weather.*` and `processing.*` keys. List: `docs/current/core/CONFIGURATION.md`.
- **"VII Corps" and "7th Corps" are never surfaced as duplicates**: `derive_unit_key` unifies them
  but `_numbers_match` (`find_duplicate_groups.py:262-289`) keeps `r7` and `7` apart.
- Unwired code: `src/utils/failure_taxonomy.py`, `src/utils/url_content_verdict.py`,
  `ecs_entrypoint._acquire_lock` / `_clear_all_locks`, `dedup_gate_handler` (deployed, never invoked),
  `consolidate_people`, `ingest_affirmed_chart`, `generate_date_summary`; the standalone
  `python -m src.extraction.external_maps` CLI is broken (`main()` passes `events_dir`).

### Tooling: widen ruff beyond `--select B` (LOW/MED)

`scripts/gate.sh` runs `ruff check src/ lambda_handlers/ --select B` (flake8-bugbear ONLY); there is
NO `[tool.ruff]` config in pyproject. Running ruff with DEFAULT rules reports ~83 findings (55 auto-
fixable — unused imports, etc.) the gate never sees. ruff "never fails" because the rule set is too
narrow, NOT because the code is clean. ACTION: widen `--select` incrementally (start `B,F` → undefined
names/unused; then `I` import-order), clear the resulting backlog per family, pin a `[tool.ruff.lint]`
config. Do it family-by-family so the gate doesn't drown. (Raised 2026-11-01.)

### Refactor: evaluate running entity extractors in PARALLEL (MED)

Observed 2026-11-01 (chapter-8 sync run): biography/Wikipedia enrichment ran SERIALLY and stalled the
whole Phase-2 for 10+ minutes (per-person live Wikipedia/Grokipedia calls — Jodl, von Rundstedt),
blocking equipment extraction (which runs AFTER core/optional entities) from even starting. The
entity extractors (people/groups/places/dates/equipment/casualties/logistics + enrichment) are
largely INDEPENDENT per chapter. ACTION: evaluate fanning them out concurrently (async/thread/process
pool, or at least decoupling slow network-bound enrichment from the critical extraction path so a
hung Wikipedia lookup can't block equipment/casualties). Consider: bounded concurrency, per-entity
timeouts, enrichment as a deferred/parallel stage. Must preserve ordering invariants (places persist
before equipment resolves place_name->PlaceID) + never-drop/observability. (Raised by owner.)

### Older backlog - HIGH list

- **[HIGH · observability] Silent "fall back to empty" loaders hide omissions (root cause of the config/ + data/ gap).**
  FIXED 2026-11-06 (branch `refactor/pr1-dedup-into-src`, not yet deployed): the ECS image had no `config/` or
  `data/` for weeks (the deployed 2026-11-03 `wwii-pipeline:latest` loaded 0 of 97 equipment aliases, 0 of 6 surname
  priors, no domain blacklist). 14 days of `/ecs/dev-wwii-pipeline` logs held no warning about any of it.
  The Dockerfile now COPYs both dirs. `src/utils/runtime_tables.check_runtime_tables` runs at every phase start
  and emits `OBSERV runtime.tables status=error tables=...` (Slack + email) when a required table is missing or
  empty. `tests/test_dockerfile_runtime_files.py` fails if code reads a table that is unregistered or not copied.
  WHY IT WAS MISSED: observability here is event-driven, and an absent file produces no event. Each loader treats
  "missing" as a legitimate empty table (`except Exception: return {}`, `if not p.is_file(): return {}`), so
  an omission looks exactly like an empty table. No metric tracked how many aliases or priors a run actually used.
  REMAINING:

  - Audit every `return {}` / `return []` fallback in `src/` loaders and make each one say whether the input was
    absent, unreadable or genuinely empty (`observe_warn`). Same class as PATTERN-8, applied to inputs.
  - Consider a per-run "inputs used" rollup (alias count, prior count, blacklist size) so a sudden zero is visible
    even when a file is present but wrong.
  - Learned equipment aliases written in ECS are lost when the task ends (pre-existing; now dockerignored).
- **[MED · data-quality] Follow-ups from the schema-stamp and basedpyright reviews (2026-11-06).**

  - Writes into an UNREGISTERED directory skip schema validation (fail-safe allow) and get the minimum-version stamp.
    Emit one counted, actionable warning when a record is written to a directory that is not a registered entity
    (catches typos and LLM-derived directory names). Callers: 13 of `_resolve_entity_type`, e.g. `batch_parallel`.
  - `locked_json` logs a failed schema stamp at DEBUG only: raise it to a counted warning (alerts must be actionable).
  - Existing `index.json` files written before the fix carry `_schema_version`/`_last_updated` entries. Dev was reset;
    before any prod run, either clean them once or make the index loaders skip keys starting with `_`.
  - basedpyright baseline (`.basedpyright/baseline.json`, 147 findings) was generated on Python 3.14 with
    `pythonVersion = "3.12"`. If the first CI run (3.12 + resolved deps) differs, regenerate it from a 3.12 env.
    Shrink it by fixing findings (77 `reportAttributeAccessIssue`, 37 `reportArgumentType`), never to hide a new one.
  - `grok_client._log_api_response`: the debug "Log preview" block is indented inside the model-deprecation branch, so
    it logs only on a redirect. It was probably meant to sit under the `choices` branch.
  - `nodejs-wheel-binaries` (transitive, unpinned range) comes with basedpyright in CI only; pin it or use hashes.
- **[MED · provenance] Stop shipping HTML/EPUB/DOCX/video books with EMPTY metadata (P2-C1 "slug+meta half"; found 2026-11-06).**
  `phase0_convert` / `phase0_video` / `ocr_merge_handler` write `chapter1-meta.yaml` with `author`, `series`, `chapter_title`,
  `license`, `copyright_date` all `''` and `source_url: "converted from <key>"` (not a URL). The pipeline continues, so every
  record cites an empty author and copyright status is unknown. (Until 2026-11-07 weather also lost EVERY record to it -
  `Missing required book metadata`; fixed: an empty author now alerts once per book and extraction continues.)
  The alert is now actionable (names the fields, the consequence and the S3 file to edit), but an alert on EVERY upload is still
  manual toil. Derive what is deterministic: HTML `<title>` (e.g. "HyperWar: US Army in WWII: Cross Channel Invasion [Chapter 8]"
  gives series + chapter), the upload's `x-amz-meta-source-url` (set by the operator) for `source_url`, and the known licence of
  the source host (ibiblio HyperWar = US Army CMH public domain). Leave `author` empty ONLY when it cannot be derived, and alert
  only for what is still missing.
  (The images/maps=0 consequence is FIXED in code: real `source_url` from S3 metadata / HyperWar derivation, parser
  guard, shared map-vs-image classifier, Phase 3 map vision; verify on the next dev E2E. This item now covers only the
  remaining empty author/series/license/copyright fields.)
- **[MED · cost/IAM] Task role cannot tag consumed sources for cold archive (found 2026-11-07 E2E).**
  Every Phase 0 logs `archive_tag.degraded ... AccessDenied PutObjectTagging`: `cloudformation/iam.yaml` ECSTaskRole
  `S3Access` allows Get/Put/List/Delete but not `s3:PutObjectTagging`, so no source ever gets `archive=cold` and all
  stay on STANDARD. Add `s3:PutObjectTagging` (and Get) to that statement, deploy the IAM stack, confirm the next
  Phase 0 logs `Tagged source ... (cold archive)`.
- **[MED · latency] Phase 1 waits ~9 min for the scheduled backstop after Phase 0 (found 2026-11-07 E2E).**
  Trigger logged `Pipeline busy (phase0-convert active), Phase 1 will run after completion` at 02:38:44; Phase 0 sent its
  completion notification at 02:38:59 while its ECS task was still stopping (stopped 02:39:22), so the trigger still saw
  it active and parked again; only `reconcile-scheduled-backstop` launched Phase 1 at 02:47:39. Fix: the trigger should
  not count the notifying phase's own task as busy on a `phase-complete` event (or the task should notify after it
  has exited / the trigger should retry shortly).
- **[MED · data-loss class] More readers still hard-code `output/source_section/` (found 2026-11-07 E2E; the main bug is FIXED).**
  The event pass writes `output/content/<book>/source_section/`. Phase 2 step 4b, Phase 3 OpenSERP source-section enrichment,
  image->place links, intra-corpus dedup and event provenance now share `src/utils/source_sections.py`. STILL on the old path:
  (`phase3_enqueue_openserp.py` and `openserp_worker.py` FIXED by D22 2026-11-29: the fill reads
  `source_sections.iter_section_files` and the worker reads no file); the schema registry `output_glob` consumers `scripts/validate_phase2.py`,
  `src/utils/provenance_integrity.py:236`, `src/utils/referential_integrity.py:130`. Route them through the helper (the
  worker needs a strict `content/<safe-book>/source_section/<ulid>.json` allowance) and add a test per reader.
- **[MED · quality] Other `resp.text` reads may mojibake UTF-8 pages served without a charset (2026-11-07).**
  `requests` decodes such `text/*` responses as ISO-8859-1; Grokipedia did, so no accented name matched (fixed with
  `src/utils/http_text.response_text`). Confirm each site's server charset behaviour, then adopt `response_text`:
  `src/utils/url_hygiene.py` (`fetch_html_text`), `src/enrichment/wayback.py`, `src/extraction/openserp_maps.py`,
  `src/extraction/search_external_maps.py`, `src/url_extractor.py`, `src/enrichment/award_polite_source.py`.
- **[MED · provenance] Carry Phase 1 note provenance into the entity records (schema bumps, do together; 2026-11-07).**
  Phase 1 (src/notes.py) now records each note's `kind` + citing `paragraph_number`, and `Image.note_number` for an image
  linked only from a note (XChannel-8 note 23 "naval command chart"). Downstream drops them: (a) bibliography mentions need
  `paragraph_number` (+ `reference_type` from `kind` in the Grok supplemental path) - bibliography schema bump; (b) the image
  entity needs a `note_number`/cited-in-note field (`src/extraction/images.py`, `images_output.py` is
  `additionalProperties: False`) - images schema bump. Each bump: history snapshot, fingerprint pin, SCHEMA_VERSIONING entry.
- **[MED · security] Scanner baseline (security-scanner MCP + CLI, 2026-11-06). Nothing found in this branch's changes.**
  Branch vs `origin/main` by Checkov CLI: 141 -> 138 failed, 0 new (fixed: both `CKV_AWS_111` scoped-IAM findings and
  `CKV_AWS_79` IMDSv1). Bandit `src/` 73 LOW (B110/B112 swallowed exceptions) + 8 in `lambda_handlers/`, 0 MEDIUM/HIGH. ASH on
  `src/`: 8 HIGH, all false positives (word list flagged as "secret", `secrets.choice` alphabet, SHA-1 with
  `usedforsecurity=False`, static-registry `import_module`, `http://` adapter mount prefix, "token" in log text).
  OPEN, all pre-existing:

  - Grype: the Go tool binaries `tools/search_maps` and `tools/search_media` (tracked in git, built with go1.26.0) carry 3
    Critical / ~40 High stdlib CVEs. They are not copied by any Dockerfile, so local-only; rebuild with a patched Go or stop
    tracking binaries. The `openserp` submodule's Go modules (`brotli` Critical, `x/net`, `klauspost/compress` High) ship in the
    OpenSERP image: bump the submodule (`scripts/check_component_versions.sh`).
  - ~73 swallowed exceptions (B110/B112) conflict with the actionable-alerts rule; fold into the PATTERN-8 audit.
  - cdk-nag/Checkov CloudFormation baseline (~138): Lambda DLQ / VPC / concurrency / env-var KMS, DynamoDB PITR + CMK, SNS/SQS
    encryption, log-group KMS, API Gateway logging/tracing/authorization (`AwsSolutions-APIG4`).
  - Semgrep standalone is not installed on the dev machine (the MCP `scan_directory_with_semgrep` fails); the MCP Checkov scan
    returned a STALE copy of `ocr.yaml`. Use the Checkov CLI as the source of truth.
- **[HIGH · release] Push the local commits and open PR 1 (owner decision pending, 2026-11-06).**
  `main` has 6 unpushed local commits (`12ee5159`..`7e45750b`: pre-deploy fixes, scripts/ reorg, steering, aws/ and
  agent-history removal, endnote doc, separation plan). Branch `refactor/pr1-dedup-into-src` has 4 more on top
  (`f8db5a56` golden test, `9f9e6703` scripts/utils root fix, `27f3fd18` dedup move, `7ac6593d` reclassify fixes).
  Decide: push `main` first and open PR 1 against it (smaller PR diff), or open one PR carrying all 10. Then let CI run
  (it has not run on any of these), and after deploying do the end-to-end check in SRC_SCRIPTS_SEPARATION.md §6.
- **[POLICY · provenance] Provenance-completeness stays NON-FATAL (owner 2026-10-30): escalate LOUD to Slack, do NOT
  fail_stop.** Rationale: many provenance misses are NON-DETERMINISTIC (LLM ULID variance) and a RE-RUN fixes them; a
  fail_stop would halt a book a retry would heal. Reserve hard failure for DETERMINISTIC causes (prompt/code bugs like the
  one above). Action: provenance_integrity enforcement -> wire the SNS/Slack alert (provenance.alert already emits; ensure
  it reaches the notify topic) + a runbook: on a provenance alert, first RE-RUN; if it persists across runs, it's
  deterministic -> hunt the prompt/code bug.
  **STATUS 2026-10-30: Slack escalation is ALREADY LIVE** — provenance_integrity._alert publishes to
  NOTIFICATION_TOPIC_ARN; verified forwarded ('Forwarded to Slack: :warning: DATA QUALITY — provenance anomalies' at
  22:51/23:24/00:19/08:05). Non-fatal confirmed. Remaining: write the operator runbook doc.
- **[MED · observability] Long-running phase has NO mid-phase progress notification to Slack.** Phase-2/3 only notify
  at start + complete/fail (_notify_complete/_notify_failure). During the ~2.5h serial bio-enrichment window NOTHING
  reaches Slack (the heartbeat monitor only logs locally, src/utils/heartbeat.py:54 — no SNS/Slack path), so a
  legitimately-slow phase is indistinguishable from a hung one in the operator's inbox (observed XChannel-8 2026-10-29,
  'last Slack msg was extract-started'). FIX: emit a periodic progress notification (e.g. enrich N/total every K min, or
  route the heartbeat through observe()/NOTIFICATION_TOPIC_ARN). Pairs with the heartbeat-false-alarm fix below.
- **[MED · observability] Phase-2 heartbeat FALSE-ALARM.** 'no progress for N minutes' counts up to 99 min while the
  per-person enrichment loop IS progressing — the heartbeat only resets on Step-level progress, not per-entity. Fix: reset
  the heartbeat on per-person enrich.persisted (or any OBSERV progress), so a real stall is distinguishable from slow work.
- **[P1 Phase-0 security DONE (PR #618)]** AV default-on+non-dev hard-fail, docx/epub ZIP spoof detection, convert_key crash off-ramp, prestage decompression-bomb cap, book_slug key validation+safe_dump meta, book-derivation convergence. FOLLOW-UPS: (a) av_scan.py:131 still has its own _book_from_key copy — converge onto book_slug; (b) epub non-canonical-mimetype soft-accept (intentional, revisit if strict). Remaining Phase-0 Tier-1 P2 (PHASE0_REVIEW_consolidated.md): real author/title/series extraction (P2-C1 big half), fitz pixmap/page cap (P2-S1), pandoc output-size/memory cap (P2-S2), AV scan-tag binding on convert/video path (P2-S3/P2-S2.3), S3 download size cap + ffmpeg -t (P2-S4), Grok-fallback payload cap (P2-S5), translation chunk cap (P2-S6), uuid4 AV run_id (P2-S7), reject-marker per-source-hash key (P2-C2), _patch_config setdefault aws (P2-C3).
- **[HIGH · data-quality] Deterministic-vs-Grok YIELD-RATIO quality signal (design, owner-aligned 2026-10-28).** Cumulative,
  self-calibrating data-quality assessment: a DETERMINISTIC high-recall scan of the source text produces an expected-yield
  FLOOR per entity type; Grok's extracted count is measured against it; `ratio = produced / deterministic`. grok≈det (25 vs
  25-28) = good; grok≪det (25 vs 0-5) = data-quality ALARM (the starvation signature). SEVERITY LADDER (owner 2026-10-28 — a
  deterministic shortfall may JEOPARDIZE AN ENTIRE BOOK, so worst case must STOP THE JOB until root cause is determined):
  • ratio≈1 -> INFO, proceed (healthy).
  • one entity moderately low (ratio ~0.3-0.5, modest baseline) -> WARN + recall-gap review, proceed (isolated dip).
  • BOOK-JEOPARDIZING signature -> **FAIL-STOP**: produced==0 while deterministic>=floor on a single entity, OR shortfall
  across >=2 entity types simultaneously (the paragraph_numbers fingerprint: upstream fault starves ALL passes). Emit loud
  `OBSERV yield.fail_stop` + `raise SystemExit(nonzero)` at END of Phase 2 so ecs_entrypoint (subprocess returncode!=0 ->
  _notify_failure + sys.exit, lines 816-841) HALTS the chain (Phase 3 never triggers), fires a failure notification, and
  PRESERVES partial output for diagnosis. Check runs per-event/early so a 20-chapter book aborts at chapter 1, not after
  burning spend on a corrupt corpus. Threshold (floor, min-baseline, single-vs-multi-entity) tunable in config.
  (no hand-maintained golden list); ratios accrue over many books into a WEIGHTED assessment. Reuses existing assets:
  people_group_aliases/equipment_aliases/place_aliases.yaml, data/unit_nicknames.yaml, military_equipment.yaml, unit-designator
  regex (`N(st|d|th) Division/Corps/Army`, `Force [A-Z]`, RAF, OB WEST). Alarm only when baseline >= min (e.g. 5) & ratio <
  floor (e.g. 0.5), tunable in config. Append each (book,chapter,entity,deterministic,produced,ratio) to
  output/metrics/yield_quality.json. Wire into observe_yield (PR-A).
  **PEOPLE need special handling (owner):** count DISTINCT person-CLUSTERS, not mentions — "General Cota"/"Norman Cota"/"Cota"
  = 1 (reuse batch_parallel._strip_rank + caption_names detect + src/dedup/surname_report distinct-people clustering + its
  rare→very_common frequency bands). TWO signals, not one ratio:
  (A) QUALITY RATIO on the HIGH-CONFIDENCE band only (rank+distinctive surname, or First Last, or repeated First M. Last) — can alarm.
  (B) RECALL-GAP REVIEW for the AMBIGUOUS band ("Private Smith" = low-rank + common surname): deterministically detected but
  NOT resolved to an extracted person -> emit a HUMAN FOLLOW-UP item (new `recall-gap` review category, reuse the
  needs-review path), NEVER silently dropped and NEVER fails the run. RATIONALE (owner): "Private Smith may be a Medal of
  Honor awardee" — ambiguity != unimportance; the asymmetric cost means ambiguous-and-unextracted must err toward
  SURFACING for verification. GENERALIZES to all entities: any deterministic-found-but-extraction-missed item -> recall-gap
  follow-up (unit the regex caught but Grok dropped, gazetteer place Grok missed). Over time, how often recall-gap items
  prove real/notable also feeds the weighted assessment.
- **[HIGH · observability] Observability SWALLOWS ITS OWN ALERTS — systemic, ~40 sites across 7 patterns** (audit 2026-10-28,
  full report `OBSERVABILITY_SWALLOWED_ALERTS_consolidated.md`). The `paragraph_numbers` fulltext bug (fixed PR #608) was ONE
  instance; the CLASS is open. Patterns: (1) silent except/except-pass (~15 sites); (2) anomaly logged at DEBUG (~10) — incl
  the EXACT same empty-fulltext-skip still live at **places.py:239, people.py:569, dates.py:139, weather_central.py:683**
  (#608 only fixed events.py); (3) zero/empty yield logged status=ok (~8: equipment.py:3027, places.py:415, people.py:1296,
  dates.py:536, phase2 optional extractors); (4) degraded fallback w/o warning (~5: openserp breaker elif, reconcile barrier,
  referential_integrity timeout reads clean); (5) NO expected-yield baseline (~6: openserp searched 1-of-14 unflagged,
  skip-no-name, validation count>=10 gate misses small batches); (6) NO cross-metric correlation (~5: rich sub_events vs 0
  entities never correlated); (7) size-masks-empty-content (events fallback FIXED). ROOT: no `observe_yield(entity, sub_events, fulltext_nonempty, produced)` helper — produced=0 is indistinguishable from eligible=0. FIX PLAN (5 PRs): PR-A observe_yield
  helper+baseline (enabler, would have caught the original by design); PR-B extraction starvation (#1,2,8,9,10); PR-C
  enrichment starvation (#4,5,6); PR-D integrity gates (#3,7 + provenance SNS parity + Phase-3 reconcile gate); PR-E
  debug→warn sweep + untraced-except counters. TOP-10 P1 list in the report.

  - **TEST-SUITE MIRROR GAP:** the existing OBSERV tests (test_phase3_comprehensive_observability, test_enrichment_observability)
    DO assert anomaly correctness (groups.anomaly 0-of-N, openserp 0-of-4, places.anomaly), not mere presence — but ONLY for
    the ENRICHMENT layer where an anomaly signal existed. The EXTRACTION layer had no anomaly concept, so there was nothing to
    test (can't test an alarm that doesn't exist); and NO test asserts the cross-stage contradiction (rich sub_events + 0
    downstream entities). Worse, the gates the tests validate ask the wrong question (groups.anomaly keys on `needed`, which was
    itself corrupted upstream — test passes, gate fires correctly, bug still ships). FIX: every observability PR must add the
    cross-stage yield-correlation test alongside the signal. PR-A (observe_yield) adds the first such test
    (sub_events>0 & fulltext_nonempty=0 -> starvation) — the one that would have caught the original incident.
- **[HIGH · schema-design] schema.org entity enhancements** — ✅ LARGELY DONE (2026-10-27/28).
  Proposal `docs/current/design/SCHEMA_ORG_REVIEW.md`; ADOPTED + POPULATED: places 2.30 (sameAs/
  containedInPlace/containsPlace/geo/additionalProperty/elevation_m, PR #596) + images 2.27 (14 ImageObject
  fields, #597); Tier-1 deterministic population (image dims/encodingFormat #598; images.contentLocation +
  places.sameAs from wiki/grok urls #599); Tier-2 (Wikidata QID #600; OSM/Wikidata via Nominatim #601;
  opt-in elevation_m from DEM #602). REMAINING (backlog, owner-decide): sameAs+identifier rollout to
  people/people_groups/bibliography; people_groups time-bounded `org_attachments[]` (OOB, M6-populated);
  GeoNames gazetteer id (needs a free username); a prompt/schema subset-consistency guard (§11); source-only
  image fields (licensing/dateCreated/caption) via prompt IF wanted. See SCHEMA_ORG_TIER2_SCOPE.md.
- **[HIGH · ingestion-bug] Book-name derivation mismatch: title-folder vs filename-stem aborts Phase 0.**
  Found in the XChannel-8 cloud E2E (2026-10-28). Uploading `contentrepository/{TITLE}/{file}.html` where
  TITLE != the file stem fails Phase 0 convert: `trigger_handler._book_from_key` derives the book from the
  TITLE FOLDER (e.g. `USA-E-XChannel`), but the launched phase0-convert task used the FILENAME STEM
  (`USA-E-XChannel-8`) as the book-scoped download prefix -> `contentrepository/USA-E-XChannel-8/` had 0
  files -> ERROR "Book-scoped Phase 1 downloaded 0 files ... aborting (would parse an empty book)". The two
  code paths (Lambda trigger book-derivation vs the convert task's BOOK_NAME/prefix) DISAGREE. Workaround
  used: upload with folder==stem (`contentrepository/USA-E-XChannel-8/USA-E-XChannel-8.html`). FIX: make the
  convert/phase task derive its book-scoped prefix from the SAME `_book_from_key`/title the trigger computed
  (pass the derived book to the task, or have the task reuse the identical derivation), + a test for the
  TITLE!=stem shape. Evidence: ECS log `/ecs/dev-wwii-pipeline` ~2026-10-28T12:52:46Z.

### Older backlog - MED list

- **[MED · owner 2026-11-11] Books submitted together are processed as separate books.** When more than
  one book is uploaded at the same time, each one gets its own runs (its own Phase 0-3 tasks, Grok
  batches, locks, stats and alerts). Runs are never combined across books. One book's failure, retry,
  purge or rerun must not hold up or touch another book. Check where runs are grouped today (the
  trigger's per-wave key batching, the multi-doc task pool, Grok batch submission) and split them
  per book.
- **[MED · owner 2026-11-11] Provenance validation run for a book - Phase 2 + Phase 3 DONE.**
  `scripts/validate_provenance.py` (matcher: `src/utils/quote_match.py`) runs per book at the end of
  Phase 2 (`ecs_entrypoint._provenance_gate`): quotes in the cited paragraphs / sub-event, sub-event
  links, paragraph locators, note quotes. At the end of Phase 3 - after every merge (dedup
  auto-merge, bibliography reconcile, Dedup Review UI) - it re-runs those and adds P3-B1 (no stub
  bibliography entries), P3-R1 (license / copyright_status / NARA archive reference), P3-A1
  (enriched records name their source) and P3-C1 (every cited note has a bibliography entry).
  Gate mode `provenance_validation.gate` / `PROVENANCE_GATE`: `warn` now; `block` holds Phase 3
  (end of Phase 2) or keeps the book from "done" (end of Phase 3, multi-doc: needs-review).
  Switch to `block` once the extraction defects below are fixed. LIMIT: in serial mode a held
  Phase-3 book is alerted only (there is no doc lifecycle to hold). A Dedup Review UI merge made
  after the book's Phase 3 is validated only by the book's next Phase-3 run.
  Merge review (2026-11-11, fixed): all merges now union mentions by ONE rule
  (`entity_records.merge_mentions`: one mention per sub-event); bibliography no longer collapses
  unnumbered notes (`citation_identity`); the UI merge writes the primary before deleting.
  Still open: the UI people merge repoints only event sub-event refs, not PersonID/PlaceID/GroupID
  held in other records (referential_integrity catches it); a dropped same-sub-event mention's
  alternate quote is not kept, and its MentionID is not redirected (only `maps.PeopleGroupMentionID`
  references a mention id; dates keep their own key `(Sub_eventID, original_text)` with a
  `DateMentionID` redirect in `scripts/merge_dates.py`).
- **[MED · DESIGN · owner 2026-11-08] Book naming: a WORK key + an EDITION key, so duplicate
  titles and editions of one work are told apart.** CONSTRAINT (owner 2026-11-11): slugs are
  IMMUTABLE (`.kiro/steering/architecture-decisions.md`, "Book identity") - this scheme applies to
  NEW uploads only; every existing slug (and so its BookID and EventIDs) is grandfathered, never
  re-keyed. Today the name is the upload folder / file
  stem (`src/ingestion/book_slug.py`); a different work under a taken name is rejected with an
  opaque `{title}-{6 random chars}` suggestion, and another edition of the SAME work (different
  checksum) is treated as a different work. Target: `{work}/{edition}` (e.g.
  `Cross-Channel_Attack/CMH-1993`, `Cross-Channel_Attack/HyperWar-1951`) so editions link (the
  newer is the source of record, others cross-check it - `scripts/crosscheck_pdf_html.py`) and
  every phase's "book" key, S3 layout, figures (`_figures/` belongs to an edition) and locks carry
  both. OWNER RULE for the edition: assume the FIRST edition, unless more than one copyright /
  printing date, or a book plate, shows the copy is a later printing - then the edition is the
  printing that evidence names (e.g. Cross-Channel Attack PDF: "First Printed 1951 - CMH Pub
  7-4-1", "Washington, D.C., 1993" -> the 1993 CMH printing). Suggested names for a true title
  collision should be meaningful (`{title}__{issuer}_{year}`), random only as a last resort.
  Also OPEN: names derived outside intake (`ocr_merge_handler` from an OCR job's input filename)
  bypass the title check.

  - DONE 2026-11-08: duplicate titles are compared NORMALISED (case, punctuation, accents, a
    leading article ignored; `title_uniqueness.normalised_title`); legacy exact-key registry
    entries still honoured.
- **[MED · DESIGN · owner 2026-11-08] A human-review QUEUE of possible duplicates (overlapping
  titles), with copyright dates and author shown.** Today a taken name + different content is
  rejected with a random-suffix rename, and a SERIES-prefixed title is not matched at all
  ("The European Theater of Operations CROSS-CHANNEL ATTACK" normalises to
  `european_theater_of_operations_cross_channel_attack`, "CROSS-CHANNEL ATTACK" to
  `cross_channel_attack`: both would ingest as separate books; a full "United States Army in
  World War II: ...: Cross-Channel Attack" filename is even rejected as `unknown` for its
  colons). Target: route (a) an exact normalised match with different content and (b) a
  containment match (one title's words a whole-word prefix/suffix of the other's, or a known
  series prefix - "United States Army in World War II", "The European Theater of Operations",
  "The Mediterranean Theater of Operations", ...) to a review queue instead of a rename. Each
  entry shows side by side: both titles, AUTHOR(S), COPYRIGHT / PRINTING DATES (highlighted;
  extracted deterministically from the front matter, with page provenance), publisher /
  series, checksums, sizes, page counts - the reviewer decides SAME work (link as editions of
  one work, per the work/edition item), DIFFERENT work (meaningful name), or REPEAT. Same author

  + same earliest copyright date = strong same-work signal. OWNER RULE: when BOTH the copyright
    date AND the author differ, the works are DIFFERENT - decided without a reviewer (name them
    meaningfully). Only the remaining overlaps go to the queue. At SUBMISSION through the web
    interface, show the possible matches (same signals) up front so the submitter can
    disallow / withdraw a duplicate before it is ingested. Alerts to `phase2-complete` (both
    channels). Fits the planned submit/review web interface (§2).
- **[LOW · security · 2026-11-08] Deny writes to `contentrepository/**/_figures/*` for every
  principal but the pipeline role** (IAM / bucket policy). The trigger exempts the system
  namespace's `_figures/` from intake (no AV / OCR: it is pipeline output); contributor
  namespaces are never exempt, but an operator credential could still write there. Any future
  reader (site, CDN) must treat `_figures/` as trusted only because of that deny.
- **[MED · DESIGN · owner 2026-11-08] Maps of a scanned-PDF book: take them from the PDF (its
  numbering is definitive), link them to the text that cites them, Grok later.** Owner rules: maps
  need NO OCR; they must be associated with the text that refers to them; eventual Grok
  submission (Phase 3 analysis, `docs/current/design/maps-target-architecture.md`); where a copy
  exists in more than one source the HIGHER RESOLUTION wins; the PDF's edition rules - its map
  numbering, and whether a printing had extra maps (some green-book printings carried National
  Geographic / Rand McNally maps: the 1951 Cross-Channel Attack's Map I was a Rand McNally world
  map, absent from the 1993 CMH PDF, so HyperWar's map numbers are one higher).
  Measured (Cross-Channel Attack): PDF fold-out plates (PDF pp. 539-562, 24 maps) are embedded at
  150 dpi, 1793x1411 to 2894x1389 px colour; HyperWar's copies are 800-1200 px wide. PDF in-text
  maps 1-6 are 300 dpi bilevel (JBIG2, ~1990x2930 px) vs HyperWar 800 px greyscale -> the PDF wins
  every map here; HyperWar is the fallback where a book has no PDF (record both candidates'
  pixel size and keep the larger, per map). Steps: (1) extract the embedded map images from the
  PDF (no OCR, no Chandra description) with page, PDF map number and title/legend from the plate;
  (2) find each map's references in the corrected text ("Map VII", "See Map 3", with paragraph
  numbers + Sub-eventID per OI3) and write the Phase-1 stub Map JSON + reference footprint; (3)
  Phase 3 (Grok vision) analyses and links them. Chandra's text for the map pages is NOT the
  book's: on 10 of the 24 plates it wrote model-made descriptions ("The map illustrates ...",
  "Key features include", up to 35k chars a page) as plain paragraphs - Phase 0 must not feed
  those to Phase 1/2 as narrative (affects every map-heavy scanned book).
  STATUS 2026-11-08: BUILT as a standalone tool - `src/ingestion/pdf_figures.py` +
  `scripts/extract_pdf_figures.py` (tests: tests/test_pdf_figures.py). Cross-Channel Attack: 124
  figures, all 96 list entries placed (24 plates by printed title, 30 maps, 4 charts, 62
  illustrations + 27 further photos of listed entries), 48 citations attached, 3 HyperWar wins
  (single aerials with more pixels; HyperWar's combined images of multi-photo entries never win).
  Measured correction to the above: photos on ~70 text pages are stored as ONE 150 dpi grey
  full-page image (not 300 dpi), so each picture is cut from the stored image where Chandra's
  crop matches (Pillow template search). OPEN: (a) wire into Phase 0 after Chandra; (b) the
  images must NOT be written under `contentrepository/` - its S3 notification has no suffix
  filter and `trigger_handler` sends every image there to Chandra OCR (cost + loop); use a
  separate prefix (e.g. `figures/{book}/`) and point the promoted markdown's image links at it;
  (c) Phase-1 stub Map JSON from figures.json (+ paragraph numbers / Sub-eventID per OI3);
  (d) Phase 3 Grok submission.
- **[MED · bug · found 2026-11-08 · noisy] `ocr_merge_handler` false "ocr-empty" alerts for Chandra jobs that
  write OUTSIDE `ocr-output/`.** `_book_from_event` derives the book from the job's INPUT path,
  then `merge_ocr_output` always lists `ocr-output/{book}/`; it never reads the job's OUTPUT
  argument. A cross-check / scratch OCR run (`scripts/submit_ocr_job.py`-style job writing to
  `scratch/...`) therefore rejects to `needs-review/ocr-empty/{book}.json` and alerts Slack+email
  once per job - pretty noisy: one Slack + one email per finished chunk (seen: ch. VIII xcheck job, then the 14 per-chapter jobs of the Cross-Channel
  Attack full-book cross-check). FIX: take the output prefix from the container command (the
  second `s3://` argument); if it is not under `ocr-output/`, log `OBSERV ocr_merge.skip reason=output_outside_ocr_output` and return without merging or alerting; test both paths.
- **[MED · architecture/gate-coverage] Move pipeline code out of `scripts/` into `src/` (plan: `design/SRC_SCRIPTS_SEPARATION.md`).**
  The pipeline imports 11 modules from `scripts/` (dedup detectors, validators, metadata completion, the metrics Lambda
  handler), and two `src/dedup` modules import `scripts/` themselves. The gate lints only `src/` and `lambda_handlers/`,
  so ~4,700 lines of pipeline code get only black + tests. That gap hides a real bypass:
  `reclassify_military_units` writes `people_groups` entity records with a raw `write_text`, skipping the write guard.
  Plan: 4 PRs (dedup family; validators + metadata + metrics Lambda; an import-direction guard; retire duplicates after
  salvaging their useful logic). Decisions made 2026-11-06: oob_markdown is the canonical Order of Battle parser,
  `pdf_to_markdown.py` keeps its new-book scaffolding under a clearer name with its conversion replaced, generic HTML goes through `text_converters` (+ `web_video` for video pages), and the
  20 complexity-C functions are grandfathered behind a golden-output test, then refactored file by file.
  PROGRESS: PR 1 (dedup family -> `src/dedup/`) on branch `refactor/pr1-dedup-into-src`. Follow-ups it created:

  - Refactor the 18 grandfathered C blocks in `src/dedup/` (D4; `scripts/.radon_inherent` "moved unrefactored"),
    starting with `find_duplicate_people.py` (10). `tests/unit/test_dedup_golden.py` must stay green; remove each
    allowlist entry as its block drops below C.
  - `find_duplicate_places_v2._filter_excluded` and `find_duplicate_groups._filter_excluded` are byte-identical
    (same AST hash): extract one shared helper.
  - Dead code: `find_duplicate_people._check_proximity` has no callers; it and the helpers only it calls
    (`_names_within_distance`, `_get_person_titles`) can be deleted (drop the allowlist entry too).
  - Questionable pinned dedup decisions (golden records them as current behaviour): John Smith grouped with
    Walter Bedell Smith; bare "Marshall" grouped with George Marshall; Panzer Lehr clustered with 2nd Panzer.
  - PR 2: the `metrics` Lambda handler is `scripts.view_metrics.handler`, but `scripts/update_lambdas.sh` never
    packaged `scripts/view_metrics.py` (CI's deploy.yml copies all of `scripts/`, so it works only after a CI deploy).
- **[MED · verify-on-next-run] Confirm four former "known data-quality gaps" are closed in the DATA, not just the code.**
  Code now covers each, but the dev environment was empty on 2026-11-04 (data bucket had 0 objects; the entity
  DynamoDB tables are empty by design), so none could be checked against real records. After the next full run verify:

  - Places: no record left with null/`0.0` lat/lon or empty `country` (geocoding: `places_grok_geocode`, `nominatim_geocode`,
    wired in `phase3_enrich_data._enrich_places_and_geocode`).
  - Images: `description` is populated. Vision captioning (`images._apply_vision_caption`) is opt-in; check its config default.
  - Bibliography: no stub records (`ibid`, bare numbers like `1`/`26`) persisted (`bibliography._is_stub_citation` skips them
    at extraction; it does not clean records already stored).
    Then refresh `DATA_QUALITY_STATUS.md` (dated 2026-10-05; still lists "Places missing coordinates" as open).
- **[MED · storage/cache] Move the external search-result cache from DynamoDB to S3.**
  Owner direction (2026-11-04): DynamoDB is for queues only; caching is fine but belongs in S3. `src/utils/search_cache.py`
  (`_DynamoBackend`, keys `search#<source>#<hash>`) is the target, written from 17 live sites across 14 sources (nara,
  openserp_archive, openserp_verify, openserp_awards, wikipedia, wikipedia_equipment, wikipedia_group, wikipedia_situational,
  grokipedia, grokipedia_url, grokipedia_place, noaa_station, noaa_data, archive_org). The Grok response cache stays in
  DynamoDB (owner decision); this item does not touch it. Design notes for the move:

  - Layout: one object per entry, e.g. `cache/search/<source>/<hash>.json`, with the QUERY stored in the body (today only
    a one-way hash is kept, so entries cannot be audited by name).
  - TTLs differ (30d hit / 7d `NOT_FOUND`): use two prefixes with S3 lifecycle rules, or keep `ttl` in the object and check
    on read. Keep the `TRANSIENT` rule: never persist a transient failure as a negative.
  - Fix two defects while moving: (1) source `grokipedia_place` is written with a URL by `enrich_places._search_grokipedia_place`
    and with page text by `situational_geocode.grokipedia_context`, so the same string collides and returns the wrong payload
    shape: give the extract its own source name; (2) the `grokipedia` source caches the raw search-results HTML
    (`response.text`) with no size cap, and DynamoDB's 400 KB item limit makes oversized writes fail silently (caught, debug log):
    S3 removes the limit, but still decide whether to cache raw HTML at all.
  - Dev reset: a dedicated S3 prefix lets `e2e_reset` clear the cache. Today `search#` items are not part of its sweep (per
    `scripts/README.md`), so a "clean" dev run can see stale `NOT_FOUND` results.
  - Not in this item: `fetch_provenance` (`fetchevent#`) and `url_registry` (`url#`, `excludedomain#`) were judged acceptable
    in DynamoDB but can give unpredictable results in Dev; revisit with the reset behaviour above.
- **[MED · notification] Dedup "notify on zero duplicates" reaches no inbox — silent on a clean run.**
  Found in the XChannel-8 E2E (2026-10-28). `_notify_dedup_gate` (ecs_entrypoint) ALREADY notifies on BOTH
  outcomes — subject "dedup auto-proceed" for zero-dup clean runs, "dedup review needed" when blocked — and
  the run logged `Dedup gate: auto_proceed — zero duplicate groups across 16 entities`. But no email arrived
  because it publishes to `NOTIFICATION_TOPIC_ARN`, which has NO confirmed email endpoint (config
  `aws.notification_email` is empty; the confirmed email sub is on `dev-wwii-phase2-complete`, a different
  topic). So the SNS publish "succeeds" into a topic nobody receives. FIX (code): make `_notify_dedup_gate`
  (and the sibling `_notify_url_review_pending`) emit a greppable OBSERV with the outcome + whether the topic
  has a confirmed subscriber (so a no-inbox publish is visible, not a silent success). FIX (operational, not
  code): set `aws.notification_email` / subscribe the operator email to `NOTIFICATION_TOPIC_ARN`.
- Phase-2 re-review follow-ups (WARNING/NIT) still open in **§1.0d/§1.0c**: ocr_merge_handler run_task
  guard, ecs retrieve-path count-mismatch, search_cache transient-miss, wayback DNS-rebind pin-gap,
  credit-reservation leak, non-idempotent OCR resubmit, ingestion/Phase-0 zip-bomb/AV-bypass, + the NIT batch.
- Standing open sections: **§2** Phase-3/enrichment (OpenSERP redesign 98.7% CPU, NARA, people/places),
  **§3** architecture, **§4** infra/security/cost, **§5** data-quality detective.
- **[MED · observability] Pattern-8 remediation — P2 sweep (PRs F/G/H) + P3 sweep.** The 72-finding anti-swallow
  audit (`/home/dchristian/Downloads/OBSERVABILITY_PATTERN8_AUDIT.md`) is P1-COMPLETE (findings 1-16 shipped as PRs
  A-E #624/#626/#625/#628/#627 + the batch_error #622; all LIVE in the deployed image 2026-10-29 17:15 UTC). REMAINING:
  P2 findings 17-44 (PR-F schema/validation fail-open hardening #5/#27/#35/#38/#42/#59; PR-G dedup/merge durability
  #29/#30/#31/#32/#33/#34 — note #30/#34 already done in PR-E; PR-H phase2/3 extractor+loader point-of-loss OBSERV
  #17-28/#37/#39/#40/#41) — mostly convention-conformance, route each failure path through `observe()/observe_error`.
  Then P3 findings 45-72 (promote debug→warn, canonicalize labels, all-zero anomalies, pre-harden the unwired
  phase1/2/3/import Lambda handler twins #67-70 so they're not P1-on-wiring). Plus a cross-cutting CI greppability-lint:
  any `return None/[]/{}`/`except: pass`/`continue` in a failure branch must carry an `OBSERV ... status=error|warn`
  within N lines or an explicit `# OBSERV-EXEMPT: <reason>`.

### Older backlog - LOW list

- **[LOW · test-hygiene] Tests write into the tracked `logs/processing_summary.json` (found 2026-11-06).**
  `src/extraction/events._write_processing_summary` appends to the cwd-relative `logs/processing_summary.json`, and
  event-extraction tests (for example `tests/test_events_paragraph_range.py`) run it from the repo root, adding
  `{"book": "B", "chapter": "C", ...}` lines on every test run. Fix: an autouse fixture that redirects the summary
  path (or chdirs to tmp_path), plus a gate check that `git status` is clean after pytest.
- **[LOW · sec-hygiene] Upgrade Trivy 0.71.0 -> 0.76.1** on the deploy host — the image scanner engine is 5 minor versions
  behind (DB auto-updates, engine/detection does not). deploy_all.sh now CHECKS this (loud current-vs-latest; hard-fail
  under STRICT_TRIVY_VERSION=1); remaining action = bump the installed binary on the deploy host.
- **[LOW · sec-hygiene] pylint CVE-2026-114608: FIXED by bumping requirements-ci.txt pylint 4.0.5 -> 4.0.9** (the only
  waived CVE; CI-tooling-only, NOT in the runtime image — Trivy on the image = 0 findings). Clears the pip-audit waiver.
- **[LOW · observability PR-D-L3] Lambda handlers' PRE-EXISTING inline `logger.error` lines interpolate book/key/batch_id**
  (latent log-forgery vector, not widened by PR-D) — route those diagnostics through the `observe()` sink (sanitized) or
  newline-strip. (From the PR-D security review 2026-10-29.)
- **[LOW · observability PR-E-L1] `ExclusionLoadError` uncaught at the dedup drivers** (`find_duplicate_people.py:996`,
  `find_duplicate_groups.py:120`) — a persistent exclusions read-failure now fails CLOSED (correct) but exits with a raw
  traceback instead of surfacing the clean `OBSERV dedup.exclusions_load_error` as the primary signal. Add a top-level
  handler that logs the OBSERV and exits nonzero cleanly.
- **[LOW · observability PR-E-L2] `dedup_ui_handler` `add_by_name` returns HTTP 200 "excluded" even when the pair was NOT
  persisted** (curated-file read-fail path). Operator truth is the Slack/OBSERV alert; UX gap only — surface the non-persist
  in the HTTP response.

### SECURITY: AV / content-sanitization policy (owner 2026-11-02) (HIGH)

Full contract:

1. EXEMPT from AV: text, CSV, markdown (no practical virus risk; av_scan.select_binary_keys already
   excludes txt/csv/md/html — verified).
2. HTML: STRIP JAVASCRIPT on save. Current _strip_html_boilerplate removes <script>/<noscript>
   (done) but inline event handlers (onclick/onerror/onload...) + `javascript:` URLs SURVIVE (gap,
   verified). FIX: strip on*= attributes + javascript:/vbscript: hrefs in _strip_html_boilerplate
   (BeautifulSoup). pandoc runs --sandbox already.
3. BINARIES (images, Word .docx, Excel .xlsx, PowerPoint .pptx, PDF): QUARANTINE -> AV scan. A
   POSITIVE finding (or unscannable, fail-closed) STAYS IN QUARANTINE — do NOT auto-delete; decide
   disposition later. (Phase-0 scan_and_gate already quarantines-not-deletes.)
4. POSITIVE finding -> THROW AN ALERT (actionable operator alert; consistent with the existing
   av_scan freeze-submitter hook + OBSERV av.summary status=anomaly; route through the phase2-
   complete SNS -> Slack+email operator path).
5. SCOPE EXTENSION (the actual gap): apply #3+#4 to the PHASE-2/3 DOWNLOAD PATH (map/image bytes via
   fetch_image_bytes/download_map_image) — today AV runs ONLY at Phase-0 S3 ingestion, so downloaded
   binaries bypass quarantine/scan/alert. Now urgent: Step 5b writes image bytes to disk + 5c-ii
   forwards them to Grok vision. Route downloaded binary bytes through quarantine->scan->alert
   before persist/forward.

### TEST: simulate a virus file end-to-end through the AV gate (EICAR) (MED)

Validate the download-path AV flow with the STANDARD EICAR test string (the safe, industry-standard
68-byte test "virus" that every AV incl. ClamAV flags as Eicar-Test-Signature, harmless). Stage an
EICAR file into unscanned/output/maps/files/ and run drain_unscanned -> assert: (1) ClamAV returns
INFECTED; (2) it is MOVED to quarantine/output/maps/files/ (NOT promoted to prod, NOT left in
unscanned/); (3) reject_to_review + freeze fire; (4) OBSERV av.verdict result=infected status=error +
av.phase3_drain quarantined>=1. Also a clean image -> promoted to prod, and (ideally) a truncated/
unscannable -> stays unscanned. Proves the three zones + alert work against a real detection, not
just mocks. (Owner 2026-11-02.)

---

## 1. PHASE 2 — OPEN (current priority)

### 1.0d Phase-2 THIRD RE-REVIEW findings (2026-10-21d) — full doc: docs/archive/2026-11-16/PHASE2_REREVIEW_2026-10-21d.md

A THIRD independent 14-agent review (7 slices × code+security) after §1.0b/§1.0c (#475–#513), tasked
to find what both prior rounds MISSED + regressions + bugs in the largely-unreviewed areas (ingestion/
Phase-0, schemas, DEDUP, concurrency/orchestration, lambda handlers). The biggest new surface is DEDUP
reference-rebase (unreviewed before) + sibling lambda handlers that never got trigger_handler's topic-trust/
safe-book hardening. Fix order (CRITICAL → HIGH → WARNING → NIT); each via branch→gate→concurrent code+
security reviews (both PASS)→CI→merge→sync→move to §7. bandit still 0H/0M.

- **[CRITICAL] ✅ DONE (PR #514) — dedup merge deletes the secondary entity file but fails to REBASE its references:**
  all 3 paths fixed — (1) people_groups now resolves the real PK GroupID (not the PeopleGroupID alias) via
  _record_id/_ENTITY_DIR_PK + ecs passes GroupID; (2) merge_generic now maps the PK field to the real ON-DISK
  sub-event ref key (group array is "peoplegroups" per batch_parallel key_map, not "groups") + repoints every
  occurrence + OBSERV on noid/unknown/zero; (3) the Lambda dedup-UI generic + people merges now rebase the event
  corpus via storage (correct output/content listing, rebase-before-delete). Equipment handled as no-sub-event-array
  (still rebases cross-entity EquipmentID). Tests: test_dedup_rebase_subevent_refs.py (6) + test_dedup_ui_rebase_refs.py
  (3). Gate PASS 2536 tests; concurrent code+security reviews both PASS. Moved to §7.
  Follow-ups surfaced by the review (pre-existing, NOT regressions from #514):
  - **[WARNING] UI equipment merge does not rebase cross-entity EquipmentID refs** held in OTHER entity records
    (logistics/casualties/weather) — the ECS/merge.py path does (entity-dir scan), the dedup_ui storage path does
    not. Give the UI path a cross-entity scan.
  - **[NIT] update_event_refs entity-dir scan omits the `places/` dir** — a merge won't rebase cross-refs stored
    inside places/*.json. Add "places" to the scanned subdirs.
  - **[NIT] UI event-write goes through the schema write-guard** (S3Storage/LocalStorage.write_json → _validate_entity
    classifies *-event.json as "events" and silently drops a schema-invalid rebased write + logs), whereas the local
    merge.py path uses raw json.dump. Low risk (a ULID swap won't change validity) — note the inconsistency.
- **[HIGH] mdreview_ui_handler path traversal → arbitrary S3 write / Phase-1 content injection** — _save_snippet/
- **[HIGH] ✅ DONE (PR #522) — mdreview_ui_handler path traversal → arbitrary S3 write / Phase-1 content
  injection** — _save_snippet/_get_page used an unvalidated `book` in the S3 key. Fixed: added _safe_book()
  (mirrors run_scope._safe_book / trigger_handler _SAFE_TITLE_RE: fullmatch [A-Za-z0-9._-], reject empty/../ / \\)
  applied in BOTH entrypoints before any key build, 400 + OBSERV on reject; +10 regression tests. Gate PASS,
  concurrent code+security reviews both PASS. Moved to §7.
- **[HIGH] ✅ DONE (PR #523) — dedup_gate_handler trusts SNS Message with no topic-ARN check → human-review-gate
  bypass** — added _is_trusted_dedup_topic() (structured ARN match vs DEDUP_COMPLETE_TOPIC_ARN) gating the Phase-3
  fan-out; CFN wires the ARN onto DedupGateFunction; +10 tests. Gate PASS, both reviewers PASS. Moved to §7.
- **[HIGH] ✅ DONE (PR #524) — unit_patch._download + source_retrieval._download_to_quarantine DNS-rebind SSRF** — both now pin the fetch to a vetted IP via url_hygiene._pinned_get (capture IPs from resolved_host_is_safe, keep Host+SNI=host, refuse redirects). +tests. Gate PASS, both reviewers PASS. Moved to §7.
- **[HIGH] ✅ DONE (PR #525) — supplemental enrichment stored UNVERIFIED urls** — _enrich_material now routes the sequential_search hit through _supplemental_url_verified -> bibliography_resolver._verify_match (SSRF-safe content fetch + Grok match) before storing resource_urls; non-matching hit DROPPED +OBSERV. +4 tests. Gate PASS, both reviewers PASS. Moved to §7.
- **[HIGH] ✅ DONE (PR #526) — locked_json atomic-write broke the cross-process flock + create-path truncate-before-lock** — now flocks a STABLE sidecar <path>.lock (never renamed) across the read-modify-write so the lock survives os.replace; reads the data file read-only after the lock (no truncating open). +2 cross-process regression tests (fail against main, pass with fix). Gate PASS, both reviewers PASS. Moved to §7.
- **[HIGH] ✅ DONE (PR #527) — ecs.run_task placement failures unchecked + retrieve-only crash/SIGTERM stalls** — all 3 run_task callers now detect {tasks:[],failures:[...]} (FARGATE_SPOT placement failure, run_task doesn't raise): trigger raises+releases lock, poller submit returns error, _trigger_retrieve releases the retrieve-claim + returns False (not counted complete); run_retrieve_only sets _current_phase_script so SIGTERM sync+lock-release fire. +3 tests. Gate PASS, both reviewers PASS. Moved to §7.
  - **[WARNING follow-up] ocr_merge_handler._route_to_oob has the same unguarded run_task pattern** (lower risk: FARGATE not SPOT, no lock/claim) — add the same failures[]/empty-tasks check.
- **[WARNING] ✅ DONE (PR #529) — grok_client batch count-mismatch discards 100% with zero retry** — _map_ordered_results returns (failed_ids, count_mismatch); _retry_failed_batch gains force=True that bypasses the 20%-systemic guard on a count mismatch (envelope problem, not model failure) so a dropped results page no longer zeros the batch. +3 tests. Both reviewers PASS.
  - **[WARNING follow-up] ecs_entrypoint._map_batch_results_by_index (AWS --retrieve-only path) has the SAME count-mismatch-zeros-batch class** (returns {} on mismatch, re-run with SKIP_RETRY=1 -> no retry) — carry count_mismatch through the ECS retrieve path. (both reviewers)
- **[WARNING] search_cache._DynamoBackend.get treats a transient Dynamo error as a MISS** → read blip → 7d
  negative suppression (symmetric to the #1.0c TRANSIENT fix, on the read side).
- **[WARNING] wayback _get_with_courtesy re-resolving GET (DNS-rebind pin missing)** — same pin-gap family as
  unit_patch/source_retrieval; route through _pinned_get.
- **[WARNING] credit reservation leaked on batch failure** (poller never releases on _mark_failed/stuck) →
  credit#spend saturates → silent halt when gating is on.
- **[WARNING] ✅ DONE (PR #528) — dedup merge not crash-atomic** — do_merge/merge_generic now write+validate the primary BEFORE deleting each secondary (deepcopy-candidate for people, snapshot/rollback of the shared mention/alias state for generic), so a blocked/crashed write keeps the secondary intact with no mention loss or cross-iteration double-count. +4 tests. Both reviewers PASS.
- **[WARNING] non-idempotent OCR chunk submission** → partial-failure retry resubmits ALL chunks (duplicate GPU
  jobs). + failed phase3 leaks its lock; run_phase terminal cleanup not in finally.
- **[WARNING] batch_poller unvalidated `book` + no event-source auth**; EcsClamavScanner AV run-id uses builtin
  hash() (per-process-salted) → result-key collision.
- **[WARNING] _write_entity_guarded infers 'blocked' from mtime** instead of the bool return (spurious blocks).
- **[WARNING] merges dedup mentions by Sub_eventID only** → distinct per-sub-event mentions collapsed (junction loss).
- **[WARNING] dedup exclusions Dynamo key '#'-delimited but names not '#'-sanitized** → a '#' name silently drops
  the not-duplicate decision → re-merge. + people._save_person_file omits entity="people" (latent downgrade).
- **[WARNING] ingestion/Phase-0:** STATISTICS merge drops rows by metric-alone vs (category,metric) upsert key →
  silent row loss; campaigns table rowspan misread → campaign dropped; detect_scanned front-matter sampling bias;
  zip/rar member extracted with NO decompression cap (zip-bomb OOM) + extracted members BYPASS the AV gate +
  basename-collision silent overwrite.
- **[WARNING, gone: module deleted 2026-12-01, D24] supplemental_info_pipeline.process_supplemental_information iterates a dict as a list** (crashes on
  the phase1 endnotes/footnotes shape). + equipment merge hard-indexes event_mentions/variant_name on legacy data
  (silent mention drop). + equipment/grok_search_maps mutate the PROCESS-GLOBAL Image.MAX_IMAGE_PIXELS under
  ThreadPool(3) → bomb cap weakened mid-decode (concurrency).
- **[NIT batch]** events retry-cache orphaned key + paragraphs[0] IndexError; people_groups enrichment dropped on
  merge; grok_client _validate_prompt content-DoS (raises on {token} in rendered prompt) + quadratic-ReDoS +
  weaker detector regex; json_validator/custom_validators ID-heuristic disagreement + _fix_invalid_ulids silent
  randomization (latent); search_cache 64-bit key; result_dedup keep-first vs documented union; bibliography
  _aggregate_findings double-append primary url; supplemental mentioned-people/orgs unbounded substring;
  images.py offline-illustration re-run duplicates; maps.py marks processed before extracting; groups_output
  event_mentions additionalProperties:false; nat_manager concurrent-create loser returns 'ready' unverified;
  award_source_pages Content-Type ext (backstopped); HTML sniff leading-whitespace/BOM; pandoc output no size
  cap; dead code (_acquire_lock, external_maps.main arg order).

### 1.0c Phase-2 FRESH RE-REVIEW findings (2026-10-20b) — full doc: docs/archive/2026-11-16/PHASE2_REREVIEW_2026-10-20b.md

A SECOND independent 12-agent re-review (6 slices × code+security) of the merged state after the 1.0b
campaign + PRs #487–#496. NEW/missed gaps (analyzer-invisible; bandit still 0H/0M). OPEN items below in
priority order; fix each via branch→gate→concurrent code+security reviews (both PASS)→CI→merge→sync.
(The DNS-rebinding CRITICAL is DONE — #497 — and archived in `docs/archive/2026-11-17/TODO_COMPLETED.md`.) Ranked:

### 1.1 Data-quality from the clean XChannel run

- **[FIX MERGED · PR #472 — VERIFY on next re-run] equipment extraction persisted 0.** Root cause
  (confirmed by security review): equipment embeds the full event_data in its cached prompt, and
  `_stamp_schema_versions` REWRITES `*-event.json` between the batch COLLECT and RETRIEVE passes
  (injects `_schema_version`/`_metadata`) → the retrieve prompt differs → `_make_cache_key` differs
  → retrieve cache-MISS → empty equipment_list → 0 persisted (supplemental #399/#401 class). Wiring +
  the #461 collect-raise were confirmed CORRECT (not the bug). FIX: (a) `sort_keys=True` canonical
  serialization (equipment.py + people_groups.py); (b) a STABLE content-independent `cache_key` =
  sha256(`equipment:v1:{model}:0.1:{EventID}`) keyed on the deterministic EventID (immune to ADDED
  keys, not just ordering) + a defensive `_get_model` fallback. 4 regression tests incl. the decisive
  added-keys case. VERIFY on the next E2E: equipment persists >0 + `OBSERV cachekey.submit==lookup`
  for equipment (the run's api-cache wasn't synced to S3, so it couldn't be confirmed offline).
- **[MED · verify on re-run] maps/images coverage.** The capture/caption/download fixes
  (#469/#470/#471) only take effect on a NEW image build + re-run. Verify: maps persist (was 0; real
  maps under `/maps/`), images capture all per page (was 1/page), captions populate
  `image_title`/`description`, local_copy is relative, bytes download under `output/` (S3-synced).
- **[MED · verify on re-run] bibliography.** The footnote-text import fix (#467) was offline-proven
  (0 → 1,387 stored); a full E2E re-run should confirm bibliography populates + titles derive (#460)
  on the live pipeline.

### 1.2 Phase-2 run-scope + chaining

- **[✅ DONE · PR #473 — VERIFY on next re-run] Source-vs-actual reconciliation replaced the
  magic-50-only ceiling + fixed the Phase 1→2 chaining bug.** Phase 1 now records the authoritative
  per-book section count it PRODUCED (`output/manifests/run_scope/<book>.json`, S3-native,
  independent — not a re-glob of Phase 2's input); `enforce_scope` fails loud only on FAN-OUT
  (actual > recorded — never legitimate to process more than Phase 1 produced), while a full run
  (== recorded) OR an incremental resume (< recorded) passes. The recorded count AUTHORIZES a >50
  run, so the chained Phase 2 no longer aborts at the handoff with EXIT_UNDECLARED_LARGE_RUN — the
  hand-carried expected_count is no longer required. ecs_entrypoint downloads the manifest so it
  survives the AWS handoff; magic-50 remains the FALLBACK when nothing was recorded. Rule chosen
  per operator guidance ("don't exceed") over the initial exact-match design (which would have
  false-positived on AWS incremental resumes). Accepted residual: a tamper-UP recorded count is
  inherent to any declared-expectation model (trust boundary = output-bucket write access). 13+7
  tests. VERIFY on the next clean E2E that the chained Phase 2 proceeds without a manual
  expected_count and OBSERV `run_scope.record`/`run_scope.reconciled` appear.

### 1.3 Phase-2 observability

- **[OBSERVABILITY] Per-document CORRELATION id on every OBSERV line (deferred, cross-cutting).** The
  `OBSERV <stage>.<event> key=val` convention + the Phase-2 P1/P2/P3 roll-ups + `phase2.summary`
  end-of-run line are DONE (#464/#465/#466). Remaining: add a per-document correlation/trace id so one
  CloudWatch Insights query reconstructs a single document's full journey (Phase 0 → 1 → each Phase-2
  extractor → dedup → each Phase-3 enricher). Build incrementally.
- **[INFRA · CORRECTED 2026-10-20] CloudWatch retention is fine (14 days); the real gap is offline
  replay.** `/ecs/dev-wwii-pipeline` (all phase OBSERV) = 14-day retention — ample. The earlier
  "OBSERV aged out overnight" note was WRONG: it was a flaky stream-list query, not expiry; the
  lines were retained. The genuine diagnosability gap is that the Grok **api-cache is not synced to
  S3** (see §1.3), so batch RESPONSES can't be replayed offline after a run — that, not log
  retention, forced the code-level repro. INVERSE issue for the cost pass: ~12 Lambda log groups
  (incl. phase2-extract ~11MB, s3-validation-backstop ~14MB) have NEVER-EXPIRE retention
  (unbounded growth) + containerinsights perf = 1 day — set sane retention in the §4 CloudWatch
  reduction pass.
- **[✅ DONE · PR #474] Sync the Grok api-cache to S3 for offline replay.** Phase 2/3 _final_sync
  now uploads /app/cache/api -> s3://.../diagnostics/cache/<book>/ (the whole cache: batch_requests

  + the per-type cached request/RESPONSE entries). scripts/replay_cache.py downloads a book's cache
    for offline GrokClient replay (no Grok calls). Makes a run diagnosable post-hoc — e.g. the
    equipment=0 class could now be replayed offline instead of code-level repro. OBSERV cache.synced.

### 1.4 Dedup-UI (surfaced during XChannel dedup)

- **[HIGH · dedup UX] Add a real "edit canonical name" tool to the dedup UI.** "Fix name"
  (`_rename_to_match_content`) only syncs the FILENAME to the record's existing `name` — it CANNOT set
  a new canonical name (e.g. "Bernard Montgomery" → "Bernard L. Montgomery" returns "Filename already
  matches content"). Add an action that writes `name`/`current_name`, re-derives the filename, updates
  `index.json` + duplicate_report refs, behind the basic-auth authorizer. Supporting bug:
  `new_filename = name.lower().replace(" ", " ")` (~L489) replaces a space WITH a space (likely meant
  `" " → "_"`). (Dedup API stage is `app` not `dev`; authorizer needs WILDCARD `apiId/app/*/*` — fixed
  live + in CFN.)
- **[MED · dedup UX] Show the mention TEXT in the duplicate-group detail view.** People resolution is
  increasingly an educated guess (no service number in book mentions). Surface each mention's
  `original_text`/`verbatim_reference` (mentions junction → `*-parsed.json`) so a reviewer can judge
  "same Smith?" against real context.
- **[MED · dedup, owner 2026-11-10] Externalize the duplication factors into a config file.** Every
  weight, threshold and word list the dedup detectors score with should live in one config file
  (e.g. `config/dedup.yaml`, or the `dedup:` block of `config.yaml`), with the code holding only
  defaults, so tuning needs no code change or deploy of Python.

  - **People: the existing config is dead.** `config.yaml` `dedup.people.weights`
    (`shared_external_url`, `same_last_name`, `event_overlap_*`, `shared_biographical`,
    `middle_initial_subset`) is loaded into `DedupConfig.weights`, but `find_duplicate_people.py`
    never calls `cfg.weight(...)`: every check returns a literal (name similarity `> 0.7` and
    `× 0.5`, same surname 0.4, shared bio 0.5, shared positions 0.3, substring 0.5, single-name
    0.4/0.6 with `last_sim >= 0.85`, unicode/German variant 0.6, middle-initial 0.5, event overlap
    0.8/1.5 at 0.3/0.5 ratios, title alias 2.0, shared URL 3.0). Editing the YAML changes nothing
    today. Only proximity, rank-proximity, frequency/commonness, surname rarity, shared unit, the
    conflicting-middle veto and the different-surname veto are actually config-driven.
  - Word lists too: the rank/title and suffix sets in `_core_name_tokens`, `_TITLE_ALIASES`.
  - **Equipment** (`find_duplicate_equipment.py`): no config at all (~12 literal thresholds).
    **Places** (`find_duplicate_places_v2.py`): mostly literals. **Groups**: largely configured
    (`_GROUP_DEFAULTS`).
  - Done when: each factor is read from config with a default, the defaults reproduce today's
    scores (a test diffing the duplicate report of a fixture corpus before/after), an invalid
    value falls back to its default with a warning, and the config is documented beside each key.

### 1.5 Phase-2 ingestion polish

- **[LOW · ingestion] `chapterN-meta.yaml` sidecars rejected by the Phase-0 type-gate** → 21
  needs-review markers on the XChannel import. Non-blocking (the `.md` parses, the parser reads meta
  directly), but the type-gate should recognize `.yaml` meta sidecars.

---

## 2. PHASE 3 / ENRICHMENT — OPEN

Phase 3 items of this section moved into the "Phase 3 work order" at the top (2026-11-17);
what is left here is not part of a Phase 3 test group.

### 2.1 OpenSERP redesign (the measured CPU bottleneck — 98.7%)

- **[TODO · UI · owner 2026-11-08] What the site may SHOW depends on the source's copyright
  status (the UI has not been started - remember this when it is).** Copyrighted material will
  be processed too; the difference is only in what a visitor can see of the ORIGINAL:
  PUBLIC DOMAIN and EXPIRED copyright -> the entire body (full text, page images, figures);
  CURRENT copyright -> only a relevant, brief extract around what the visitor is looking at
  (the passage supporting a fact / citation), never the whole work, never full page images.
  Extracted data (events, people, places, citations, provenance) is shown for all. Needs: a
  per-source (and per-figure: a photo can differ from its book, e.g. "Captured German Photos"
  vs "U.S. Army Photos" credits from `figures.json`) `copyright_status` the renderer enforces
  (the records already carry `license` / `copyright_status`); an extract-length rule; and a
  default of "current copyright" (brief extract only) when the status is unknown.
- **[TODO · owner 2026-11-04] OCR-correction rules are per LANGUAGE (and script) - today's are
  English-only.** `src/ingestion/pdf_html_crosscheck` + `pdf_text_corrections` assume an English
  book in Latin script: the homoglyph rule maps Cyrillic/Greek look-alikes ("УТАН") to Latin, the
  confusion table (rn/m, vv/w, l/1, O/0 ...) and the frequency/spacing thresholds are tuned on
  Cross-Channel Attack. A Russian document is Cyrillic by right (the homoglyph rule must NOT run;
  its confusions are Cyrillic ones, e.g. ш/щ, и/й, е/ё), French needs its accents and elisions
  (l', d', qu') kept and its own hyphenation, German its umlauts/ß (and ae/oe/ue transliterations
  such as "Kanalkueste"), compound nouns and suspended hyphens ("Atlantik- und"). Dutch keeps the
  "ij" digraph (an OCR "y"/"ij" confusion is common), its diaeresis (ë, ï), name particles
  ("van", "de", "ter" - part of a person's name, never merged or dropped) and apostrophe forms
  ("'s-Hertogenbosch", "'t"). Japanese has no spaces between words, so the word tokenizer
  (`_WORD`) itself is wrong for it: it needs segmentation (e.g. a morphological analyser),
  kana/kanji look-alike confusions (ロ/口, カ/力, エ/工, ー/一), full-width digits and Latin, and
  possibly vertical text; spacing rules do not apply at all. Needed: a
  document language (from metadata or detected), a per-language rule set (scripts allowed,
  confusion table, accent policy, compound/hyphen rules, tokenizer and segmentation, apostrophes),
  and refusing to auto-correct when the language has no rule set (review only). Mixed-language
  books (English narrative with German quotations/notes, as here) need the rule chosen per
  paragraph or span. ENGLISH is not one rule set either: an American document (the CMH green
  books) and a British one (War Office / Cabinet Office histories, British unit war diaries)
  differ in spelling ("defense"/"defence", "armor"/"armour", "-ize"/"-ise", "center"/"centre",
  "maneuver"/"manoeuvre"), and period usage differs from today's ("co-ordinated", "to-day") - so
  the variety is part of the document's metadata, and a transcription in the OTHER variety must
  never "correct" the original's spelling (today's book-vocabulary rule already prefers the
  book's own forms; a cross-variety transcription would show up as html_error / book_form, not
  be applied). ITALIAN also needs its own rules: accented finals ("città", "perché" - accent
  direction matters), elisions with apostrophes ("dell'", "un'", "l'"), and its double consonants
  as an OCR confusion site.

### 2.2 NARA resolution redesign (correctness)

(All items moved into the Phase 3 work order at the top, 2026-11-17.)

### 2.3 People / places enrichment

(All items moved into the Phase 3 work order at the top, 2026-11-17.)

### 2.4 URL-sourced enrichment + dedup

(All items moved into the Phase 3 work order at the top, 2026-11-17.)

## 3. ARCHITECTURE & DESIGN

- **[HIGH · resilience/design] Entity-level Phase-2 resume via a worklist MANIFEST + S3 diff (replace/upgrade the per-event `.processed_events.json`).**
  PROBLEM (XChannel-8 2026-10-29): Phase-2 resume granularity is PER-EVENT — `_update_processed_registry` marks an event
  done only AFTER the whole event finishes. Hyperwar chapters are ONE giant event each (`Step 1 batch 1: 1 chapters`, 50+
  people, ~2.5h serial enrichment), so a Spot interruption mid-event leaves the event UNmarked → on restart the entire event
  re-processes from the top (re-runs extraction Grok calls). The per-person `last_enrichment_search`/`_is_already_enriched`
  gate saves the expensive enrichment re-work (done people are skipped), but the event scaffolding + any in-flight unpersisted
  person are lost, and there is no event-internal checkpoint.
  PROPOSAL (owner 2026-10-29): at Phase-2 start, write the FULL set of entities INTENDED to be enriched (the "to-do manifest")
  to disk/S3 right after EXTRACTION (fast, pre-enrichment). On any (re)invocation, Phase 2 diffs the manifest against the
  entity JSONs already in S3 and processes only the remainder → stateless, self-correcting, resumes at the individual-entity
  level after a crash at any instant. Preferred over an in-memory "last processed index N" cursor (fragile to ordering).
  THREE CORRECTNESS SUBTLETIES (must be in the design):

  1. "written to S3" != "done". A person file is written at CREATION (post-extract, pre-enrich) AND updated post-enrich.
     The diff must compare against a TERMINAL enrichment signal on the written record (`enrichment_status ∈ {enriched, not_found}`), NOT mere file existence — else a resume marks extracted-but-unenriched people as done.
  2. Key on the NATURAL/name key, NOT the entity id. PersonID is minted fresh server-side each run (`ulid.new()` in
     _process_person), so a manifest keyed on PersonID would re-create DUPLICATES on resume. Use `_normalize_name` (people)
     / the group key / etc. — the same stable keys the index already uses.
  3. Write the manifest BEFORE the crash window and sync it immediately (durable version of the in-memory extracted_* list),
     so even an early Spot kill leaves a valid to-do list. Cost: one S3 LIST + compare at startup (trivial).
     Generalizes to all per-event entities (people/groups/dates/places + optional casualties/equipment/logistics/supplemental).
     Non-trivial change to the extraction/enrichment flow (new manifest write + startup reconciliation pass) — design + gate +
     test carefully; pairs with the serial-enrichment throughput + spot-retry work.
- **[DOCS/SCHEMA] Schema version CHANGELOG + drift-proof current-schema doc.** Two gaps found while
  auditing the schema-stamping bug: (1) there is NO per-entity schema version HISTORY anywhere except git
  — `ENTITY_SCHEMA_VERSIONS` (src/schemas/__init__.py) gives the CURRENT number per entity but nothing
  records what changed at 2.24→2.25→2.26→2.27→2.28, when, or why. The `_schema_version`/`needs_migration`/
  write-guard ("old=lenient, current=strict") machinery is a migration system with no changelog. Add a
  lightweight `docs/current/SCHEMA_CHANGELOG.md`: per entity, per version, a one-line "what changed +
  migration note" (e.g. "places 2.27: added `historical_names[]`; back-compat, nullable"). Most valuable
  BEFORE the RAG/embedding layer (a silent field-semantics change would poison embeddings). (2)
  `docs/current/SCHEMA_REFERENCE.md` is hand-maintained + DRIFTING (dated 2026-10-06; quotes stale version
  numbers inline) — it already punts to ENTITY_SCHEMA_VERSIONS as source-of-truth but has no single
  rendered "entity → current version" table. Auto-GENERATE that table (and ideally field lists) from
  `ENTITY_SCHEMA_VERSIONS` + `src/schemas/*_output.py`, and add a gate check that fails if the rendered
  table ≠ code, so the doc can never go stale again.
- **[ARCH/PERF] Phase-2 container split — fix submit-only subprocess gap first.** DOC:
  `docs/archive/2026-11-16/design/PHASE2_CONTAINER_SPLIT.md`. The "submit-only" decoupling is DEFEATED by the
  subprocess boundary: `run_submit_only` monkey-patches `poll_batch`, but `phase2_extract.py` runs as
  a `subprocess.run` child that doesn't inherit it → the container BLOCKS the whole batch wait and
  `batch_job#` is never enqueued (poller path dead for Phase 2). STEP 1 (cheap, high value): pass
  `BATCH_SUBMIT_ONLY=1` into the subprocess so it returns after submit + the parent enqueues →
  releases Fargate during the wait + activates the poller. Then the full Step-Functions split (Stage A
  collect+submit exits → poller → Stage B retrieve → Stage C enrich/dedup fan-out), preserving the
  #452 reconcile barrier + dedup gate + scope guard + phase2.summary invariants per-stage.
- **[PERF DATA] Phase-2 is over-provisioned — right-size.** 48h Container Insights: CPU peak 30% / avg
  1.2%, mem peak 10.2% (~208 MB) on a 1 vCPU / 2 GB reservation. Right-size to ~512 MB / 0.25–0.5 vCPU
  — cuts idle-wait Fargate cost ~4×. Bottleneck is wall-clock (batch wait), not compute.
- **[DIRECTION] DynamoDB deprecated for JSON/entity storage; KEPT for queue/coordination.** REMOVE the
  JSON role (DynamoEntityStore entity/bibliography paths, materialize bridge, `_skip_bib_download`);
  KEEP coordination (locks/pending/nat-lease/batch_job#/dedup-run/reaper/manifest). PREREQUISITES
  before flipping entity_backend off: (1) concurrency-safe S3 bibliography writes (per-record
  immutable hash-keyed files + rebuilt index), (2) scoped reads. Phased cutover, each a gated PR.
  Forward-compatible (entity_backend defaults to filesystem).
- **[MED · security/architecture] Centralize + make secrets dynamic.** Keys load statically at startup
  into `os.environ` across 7 sites → a rotated key isn't picked up until rebuild (rotation-unsafe
  mid-run). DIRECTION: one `secrets.get(name)` accessor with short-TTL cache + rotation-awareness, out
  of ambient env, replacing all 7 loads.
- **[MED] Write guard vs BREAKING schema migrations.** The guard validates against the CURRENT schema
  and doesn't consult the upgrade registry → a breaking migration could block an in-flight re-write.
  Mitigated today (additive-only norm). Future: defer to `register_upgrade` / validate against the
  record's declared `_schema_version`.
- **[PRIORITY — NAT architecture] Consolidate ALL NAT lifecycle into ONE Lambda.** Phase code must
  only emit "I need a NAT"; the Lambda owns up-on-demand + 4-hour demand-check teardown. Removes the
  recurring NAT flapping + the orphaned-lock deadlock + poller-wedge (§4).

---

## 4. INFRA / SECURITY / COST

- **[MED · notes, owner 2026-11-09] Endnotes in OCR'd books.** `chandra_markdown` handles notes printed at the foot
  of each page (`<sup>N</sup>` paragraphs, gathered into one `### Footnotes` section; kind "footnote"). A book that
  collects its notes at the end of each chapter or of the book (a "Notes" / "Endnotes" section in Chandra's output,
  with the numbers restarting or running on) is NOT handled or tested: the section would stay narrative text and
  its markers unmatched. Needs: detect the section, parse its definitions (kind "endnote", the book's own heading as
  the label), match markers across chapters when the numbers run on, and a fixture from a real endnote book. The
  PDF is the defining document for notes: the repeated-number case (first definition kept, the repeat only in
  `postprocess.json`) was accepted as is.
- **[MED · ocr-resilience, found in the 2026-11-09 pre-commit review] OCR merge hardening still open.**
  (a) A Batch job of an EARLIER submission that finishes AFTER a re-OCR's manifest was written produces output
  newer than the manifest and is taken for the new submission's: write chunk output under
  `ocr-output/{book}/{submission}/chunk-…/` so staleness never depends on time. (b) DONE (2026-11-09): a cross-check task that dies hard (OOM, the NAT/credit pre-flight `sys.exit`, a failure to
  start) is relaunched once with 4 GiB by the `CrosscheckStoppedRule` EventBridge rule -> OCR merge Lambda
  (`handle_crosscheck_stopped`), and alerts (`ocr_merge.crosscheck_died`) only if the retry dies too. The
  `claim_stale` warning and the forced re-drive (`ocr_chunk_manifest.redrive_command`) remain the manual path.
  (c) A book OCR'd with no manifest (operator CLI) still merges whatever chunks exist: give
  `scripts/submit_ocr_job.py` the same manifest. (d) `chandra_markdown`: a hyphen at a break is removed when
  the book never prints the compound ("anti-"/"aircraft"); the HyperWar text, when there is a validation URL,
  could settle it.
- **[DONE in template, deploy pending · cost, owner 2026-11-08] Noncurrent-version expiry scoped to
  high-churn prefixes.** The bucket-wide 30-day `ExpireOldVersions` rule is removed from
  `cloudformation/storage.yaml`; old versions now expire only under `tmp/`, `cache/`, `scratch/` (7d),
  `av-test/` (1d), `relocated/`, `manifests/` (30d). Kept forever: `contentrepository/`, `output/`,
  `ocr-output/`, `source/`, `artifacts/`, `dedup/`, `needs-review/`, `person_photos/`. After deploy,
  check noncurrent bytes (S3 Storage Lens / inventory) after a month — `output/` is rewritten every
  run, so its retained versions are the item to watch.
- **[TRIVIAL · housekeeping, found 2026-10-20 in #486 review] Stale `concurrent.py` string literals
  in scripts/archive/qa/.** Dead archived one-off QA scripts reference the now-deleted module; never
  imported/CI'd. Optional cleanup in a future housekeeping pass.
- **[LOW · PATTERN-concurrency #3, found 2026-10-20] Write-guard tripwire blind spots.** The
  raw-write gate (scripts/check_raw_writes.sh, baseline 65) matches only `json.dump(` / `.write_text(`
  and VERIFIES 0 raw writes target an entity-record path today — so the opt-in bypass is governed. But
  it misses equivalent sinks: `f.write(json.dumps(rec))`, `open(path,'w').write(...)`,
  `path.write_bytes(json.dumps(rec).encode())`. A future per-entity write via those idioms would slip
  through. FIX (separate audit): extend the detector to the file-write forms (excluding boto
  Payload/Body=...encode() which are not file writes) + classify the ~14 current matches. The 4
  concurrency/crash-safety MEDs #1/#2/#4 are fixed; #3 is this tripwire-hardening follow-up.
- **[LOW · found 2026-10-20, out of trigger-hardening scope] _submit_ocr derives pdf_name with a
  raw rsplit.** It feeds a DynamoDB claim key (ocr#{pdf_name}), S3 keys (ocr-output/{pdf_name}/...),
  and Batch job commands. PRE-EXISTING; low blast radius (flat S3 keys, not a filesystem-rmtree/--book
  sink). Route through _safe_stem_from_key for consistency with the trigger-Lambda hardening (PR #482).
- **[MED · latent, found 2026-10-20 during PATTERN 3] Entity filename id-suffix `[:8]` is
  timestamp-only → same-ms collisions.** Entity writers compose `{name}_{ULID[:8]}.json`, but a
  ULID's first 8 chars are the millisecond timestamp — two entities minted in the same ms share the
  suffix and (if names also match/truncate) can collide to one file. Pervasive: batch_parallel:267,
  dates, equipment, logistics. The full ULID inside the record is the real PK, so this is a filename
  disambiguation weakness, not an identity bug. PATTERN 3 bumped only the NEW fallback paths to
  `[:12]` (adds random bits); the main composed names still use `[:8]`. FIX: standardize on
  `[:12]`+ (or a short random token) for the filename suffix across all entity writers.
- **[DEPS · prod-install hygiene, 2026-10-20] Sync + pin the remaining dependency surfaces.** The
  top-level `requirements.txt` was hardened (pillow 12.3.0→13.0.0 PR #478; certifi pinned 2026.10.19 +
  urllib3 declared 2.8.0 + full-env pip-audit PR #479). STILL OUT OF SYNC / loose:

  - `requirements-lambda.txt` — REAL deploy surface (scripts/update_lambdas.sh + .github/workflows/
    deploy.yml package Lambdas from it; gate.sh + lint.yml audit it). Uses `requests>=2.32.0` (range)
    + UNPINNED `diskcache` → non-reproducible Lambda builds + can resolve a vulnerable transitive
      certifi/urllib3. FIX: hard-pin to match requirements.txt (requests==2.33.1, certifi==2026.10.19,
      urllib3==2.8.0, diskcache==5.6.3) or switch to pip-compile.
  - `Dockerfile.paddle:44` installs `pillow>=12.3.0` (range) — bump to `==13.0.0` to match the CVE fix
    + the standardized pin (12.3.0 has the 8 CVEs #478 fixed).
  - Confirmed FINE: main Dockerfile + Dockerfile.video install from requirements.txt (inherit fixes);
    requirements-ci.txt (type stubs only) + requirements-test.txt (no runtime deps) need nothing;
    Dockerfile.chandra/.clamav carry no own pillow/pip-from-reqs.
  - The one accepted ignore is documented in gate.sh: PYSEC-2026-2447 (diskcache pickle RCE, NO fix
    exists, low exposure); remove + bump when a fix ships.
- **[DEPS · openserp submodule upgrade, 2026-10-20] Bump the vendored openserp Go submodule.** User
  received an upstream upgrade notice. `openserp/` is a git SUBMODULE (github.com/karust/openserp, a Go
  search service we run at :7001 — NOT in our Python import graph), so this is a `git submodule update --remote openserp` + rebuild of its container, SEPARATE from the Python deps above. Check the
  upstream release notes for breaking API/flag changes to the `/mega/search` endpoint our enrichment
  calls before bumping. (openserp/examples/*/requirements.txt are the upstream author's samples — NOT
  our surface, do not edit.)

  (and `src/utils/url_fetch.py`) validate the resolved IP then let `requests.get` RE-RESOLVE DNS and
  connect — a hostile resolver can answer public at check, private/metadata at connect. Mitigated (no
  redirects; literal-IP + metadata blocked; needs authoritative DNS + a race) → WARNING, accepted
  house pattern. Proper fix is shared: resolve once + PIN to a vetted IP across ALL fetchers. Cleanup:
  `maps._determine_map_extension` is dead; `timeout` params on the map downloaders are ignored.
  config.yaml is gitignored but baked via Dockerfile COPY — generate from the tracked example in CI or
  assert download flags + output/-rooted paths at startup.
- **[HIGH · infra reliability] NAT-manager orphaned-lock deadlock.** `lock#nat-manager` uses only
  `attribute_not_exists` (no stale-takeover); a crashed holder orphans it → "Another instance running"
  forever → no NAT. FIX: stale-lock takeover on acquire.
- **[HIGH · infra reliability] Batch-poller retrieve-claim wedge.** `_trigger_retrieve` claims
  `retrieve#<id>` THEN waits for NAT; a Lambda timeout leaves the claim held with no task launched →
  the batch is permanently wedged at `ready`. FIX: TTL/release-on-failure on the claim; claim AFTER a
  successful `run_task`, or drop the long synchronous `_wait_for_nat()`.
- **[HIGH · security] CloudFormation review follow-ups** (`docs/archive/2026-11-16/CFN_SECURITY_REVIEW_2026-10-11.md`).
  Remaining HIGH: GitHub-deploy-role `iam:PassRole` lacks `PassedToService`. (The shared
  LambdaExecutionRole is unused, to be deleted in the next release: each Lambda has its own least-privilege role in `compute.yaml`,
  see `docs/current/LAMBDA_IAM_MATRIX.md`, and the three dispatcher Lambdas have one each.) Open:
  trigger, batch-poller and ocr-merge hold `ecs:RunTask` + `iam:PassRole` on the ECS task role, and
  RunTask lets the caller override the container command, so each of those roles can act as the
  task role; reclassify in the Dedup Review refuses any record that events reference (moving the
  refs between entity arrays is not built). MED: entity-table PITR,
  deploy-role GetSecretValue, TriggerQueue SSE+DLQ, OcrSpotController `batch:*` on `*`, public
  dedup/metrics APIs, constant-time auth compare.
- **[ACTION REQUIRED · deploy] Activate the `relocated/` 60-day lifecycle (#451).** `storage.yaml`
  changed (ExpireRelocatedArchive); until a StorageStack deploy, archived objects won't auto-expire
  (harmless, recoverable). Deploy the storage stack.
- **[HIGH · deploy] OCR markdown-review UI** — built + tested, not deployed. Deploy + smoke-test the
  `/mdreview` route (async-human-gate NAT pattern like dedup). Clear the ComputeStack
  UPDATE_ROLLBACK_COMPLETE path first (change-set/dry-run; pass `--pipeline-image`/`--openserp-image`).
  Covers the layout-miss task-org table review surface (same UI).
- **[HIGH · cost] AWS budget reset + CloudWatch reduction pass.** Reset the stale $75 limit (S3 alone
  exceeds it; Sept $471 was mostly a one-time $135 domain + $85 CloudWatch + $78 S3 — not a runaway).
  Trim CloudWatch retention/ingestion; reconsider container-insights.
- **[HIGH · deploy] Idle-infra teardown backstop reaper** — code-complete, NOT deployed. Deploy via
  `deploy_all.sh` + `update_lambdas.sh`.
- **[HIGH · sourcing] Source qualification** — derived qualifier on the bibliography record
  (source_type/proximity/evidentiary_support + method/basis/confidence). Additive schema bump; no
  reprocess; read-through `event→mentions[].BibliographyID→bibliography`. See
  `dataquality/SOURCE_QUALIFICATION_DESIGN.md`; pending owner sign-off on DCMI direct-vs-derivation.

---

## 5. DATA-QUALITY REMEDIATION / DETECTIVE (open layers)

The PREVENTIVE write guard + DETECTION catcher are DONE (§7). Remaining:

- **(a) Remediate pre-existing invalid S3 records.** Version-less fragments missing PK+name carry
  UNIQUE cross-ref mentions — do NOT delete. QUARANTINE to `_quarantine/` → targeted reprocess from
  provenance → purge only after mentions land in canonical records.
- **(b2) Corrective reprocessor (NO human gate — code).** On a systematic-cluster alert (the catcher
  is the signal; humans fix CODE, never adjudicate records): auto-classify + quarantine, then AUTOMATED
  dedup-aware reprocess from provenance with an idempotency/loop-guard. CRITERIA: only Tier-3 content;
  re-run the RELEVANT extractors for the whole SOURCE UNIT (not one schema); MUST resolve-before-write
  (merge into the canonical record, never duplicate — deterministic). Highest-risk (first to MUTATE
  the live corpus) — design-first + review.
- **(b) Detective backstop + bypass prevention.** (1) S3-event Lambda running the SAME `_validate_entity`
  primitive (add a drift check to `check_component_versions.sh` hashing `src/schemas` +
  `file_lock.py` + `validation_stats.py` repo-HEAD vs deployed bundle); quarantine = tag-in-place +
  bucket-policy DENY. (2) grep gate forbidding new raw `json.dump`/`write_text` to `output/` entity
  dirs. (3) periodic corpus-level audit (guard + referential-integrity + ID-uniqueness +
  dangling-mention + dedup-consistency).
- **[MED] data-quality follow-ups** — validation_stats time-series + regression alert (per
  entity×validator×BOOK); fail-open-allow counter; persisted corpus_quality_report dashboard; dedup
  precision/recall vs a labelled set; catcher per-book dimension; incremental referential-integrity
  audit (persist PK index + `_source_hash`, re-read only changed records).
- **[HIGH · data loss] supplemental prompt↔schema drift + silent drop** (found by the 2026-10-24
  PARTLY ✅ DONE (code check 2026-11-16): drift (1) keyed-by-Sub-eventID shape is unwrapped (`supplemental._unwrap_keyed_supplemental`, PR #576); drift (2) `reference_number` is now assigned by `supplemental.locate_notes` rather than asked of the model; the drop is counted (`OBSERV supplemental.extract ... dropped=` in `_observe_supplemental_extract`). Drift (3) `classification` vs `content_class` not re-checked.
  RoerDams Phase-1+2 validation run). `extract_supplemental` validates each LLM response against
  the single-shape `SUPPLEMENTAL_SCHEMA`; on a `ValidationError` it logs ERROR, `break`s, and
  returns nothing → the sub-event's supplemental/bibliography is SILENTLY DROPPED (no OBSERV
  count of dropped sub-events — same blind-spot class as the enrichment no-op). Three drifts seen:
  (1) some responses are keyed-by-Sub-eventID (`{"<ULID>": {...}}`) but the schema is the flat
  `{Event_Name,EventID,Sub-event_Name,Sub-eventID,Supplemental_Material}` with
  `additionalProperties:false` → ULID keys rejected as "do not match '^_'"; (2) schema REQUIRES
  `Supplemental_Material[].reference_number` but the `supplemental.yaml` prompt example never emits
  it → "reference_number is a required property"; (3) prompt emits `classification` while the schema
  enum field is `content_class` (reconciled downstream, but still drift). Fix: reconcile prompt↔
  schema (align required fields + the keyed/flat shape + classification/content_class), and add a
  `supplemental.dropped` OBSERV counter so a drop is LOUD. Caught live; captured not fixed (run was
  in flight).

---

- **[LOW · alert noise] `*-meta.yaml` sidecars rejected-to-review on every upload.** The trigger's
  content-type split treats per-chapter `chapter*-meta.yaml` as "unrecognized type" -> writes a
  `needs-review/unrecognized-type/<book>.json` marker + sends an alert EMAIL every run (observed on
  the RoerDams runs). Harmless to extraction (the `.md` content parses; Phase 1 completes), but it
  spams the operator. Fix: recognize `*-meta.yaml` as a known metadata sidecar in the trigger and
  skip it QUIETLY (no needs-review marker, no alert).

## 6. LOWER-PRIORITY / FUTURE

- **[MED] Promote `source_section` article endnote refs → `bibliography`, deduped by URL.** One
  operation spans ~15 chapters → ~2,000 duplicated reference entries; URL-keyed records collapse that
  (sections keep lightweight reference-ID pointers). Related: canonical `operation` entity holding
  article+refs+media once (measure fan-out first).
- **[MED] Archive.org metadata enrichment** (publisher/ISBN/date/creator/rights from the SAME
  `/metadata/{id}` call; OpenLibrary/Crossref) + bibliography human-disposition UI
  (`review_queue.json`) + Amazon metadata for confirmed books.
- **[LOW] external_maps license config exposure; code-quality refactors (ecs_entrypoint→ecs_modules,
  consolidate find_duplicate_*.py, phase3 main complexity); mypy --strict on new files; atomic
  `_update_manifest`; s3 skip-existing for book-scoped Phase 1; `.gitignore` trailing newline.**
- **[LOW] data-quality tail:** cross-source corroboration flags across the 3 overlapping ETO books;
  corpus-wide queryable `confidence` field; doc-hygiene (ULID-repair scope warning, audit invariant
  defs).
- **[REGRESSION PROTECTION]** smoke-test CI (Phase 1→2→3 on chapter99); 50-thread stress test;
  prompt-schema contract tests across all 27 YAMLs; phase-coordination integration test; merge-output
  golden tests; enforce mypy --strict on new files.
- **[FUTURE]** Postgres/pgvector + RAG (must expose `bibliography.source_qualification` as a queryable
  facet); DynamoDB-removal completion; true multi-job concurrency (`CONCURRENCY_AND_NAT_SPEC.md`);
  Step Functions orchestration; Postgres dialect adapter for `src/loader`; new entity types
  (Economic/Policy); UK National Archives; model routing (grok-3-mini for simple extractors);
  reprocess already-imported data after Phase-0 routing; OCR render-DPI 192→300 + augmenting Chandra;
  SHAEF OB map corpus gaps (NARA acquisition, not code).

---

---

### Prompt / schema quality follow-ups (from the 2026-10-22 prompt review)

- **[ENHANCEMENT] Biography provenance linkage** — people `biography_sources` ties only to a
  free-text book title: no `Sub_eventID`/`MentionID` link to the event/mention it was extracted
  from, and no `BibliographyID` when the source is a footnote/endnote (footnotes→bibliography DO
  carry a `BibliographyID` ULID). Add those refs so bio claims join the event + bibliography graph.
  Also tighten the shared `EVENT_MENTIONS_SCHEMA` + `units_served` — they're under-specified vs what
  the prompt emits (extra fields pass only because there's no `additionalProperties:false`).
  Requires a `people` schema version bump + migration. (steer: biography provenance)
- **[WARNING] Wire situational_geocode into the Phase-3 cascade** — `src/enrichment/situational_geocode.py`
  exists (handles "Aachen Gap"/ridge/bridgehead relative features) but is NOT in the
  nominatim→hill→grok cascade; situational places currently resolve via the generic Grok fallback.
- **[NIT] Bump black → 26.10.1** (CVE-2026-114134) in requirements-ci.txt; review any reformatting.
- **[NIT] Add a general yaml-lint step to gate.sh** — the gate validates CFN (cfn-lint) + JSON
  (json-lint) but NOT general YAML; prompt/config/search_queries YAML is only safe_load-checked at
  deploy + in tests, so a malformed prompt YAML (e.g. a colon-in-list-item) passes the gate's lint
  phase. Add safe_load over prompts/*.yaml + search_queries/*.yaml + config*.yaml.
- **[NIT] places.yaml / source_section.yaml task-line** still say "WWII text" after the system
  prompt was de-scoped to any-theater — drop the residual era label for full consistency.

## 7. COMPLETED

Moved to `docs/archive/2026-11-17/TODO_COMPLETED.md` (2026-11-17), with the M1-M8 multimodal epic,
the "Recently CLOSED" headline list and other done items.

## [LOW·data-hygiene] people index/duplicate_report count drift (observed 2026-10-24, overlapping-rerun artifact)

On the clean RoerDams rerun, output/people/ had **6 real person files** (Hodges, Brooks, Gerow,
Keppler, Cota, Wegelein — all distinct individuals), but `duplicate_report.json.total_people=7` and
`index.json` listed **8** entries. The dedup DECISION (0 duplicate_groups) is CORRECT — no two files
share an identity; cross-chapter recurrences were already merged at write time by
`_find_or_create`/`_merge_person`. The 6/7/8 drift is stale index/report entries left by the two
OVERLAPPING reruns (a record written by run-1 was merged/removed by run-2's write-time merge but its
index entry wasn't pruned). NOT a dedup bug. Follow-up: (a) confirm on a SINGLE clean run the counts
reconcile (6/6/6); (b) if index can outlive its file generally, add an index-prune or a
validate_phaseN check that `index entries == existing files` (B-level warn). Low priority — cosmetic
count only; no data loss, no false merge.

## [LOW·ci-flake] test_validation_performance perf tests use absolute wall-clock thresholds

test_hook_overhead_single_validation asserts `overhead < 1.0` (ms/validation) — an ABSOLUTE
wall-clock threshold that spuriously fails on a loaded/slow CI runner (observed 2.15ms in CI run
40245487333 while passing 3/3 locally at ~0.2s). Unrelated to any logic. Fix: make these perf
asserts RELATIVE (vs a measured baseline, like test_hook_overhead_batch's `batch < individual*1.5`)
or mark them @pytest.mark.perf / skip-in-CI, so CI isn't red on timing noise. Several asserts in
that file share the pattern (lines ~201, plus the elapsed-based ones).

## [LOW·dep-advisory] pylint 4.0.5 -> 4.0.9 (CVE-2026-114608), pip-audit (2026-10-27)

Freshly-published advisory on the CI-pinned pylint (requirements-ci.txt: pylint==4.0.5; fix 4.0.9).
Dev-only tool (not shipped in the pipeline image / lambdas). CI (lint.yml) does NOT run pip-audit so
it's not blocking merges; the LOCAL gate.sh pip-audit trips on it. Fix: bump requirements-ci.txt to
pylint==4.0.9 as a standalone dep-maintenance change (not bundled into a feature PR). Unrelated to the
map-as-source work that surfaced it.

## LOW: gate.sh pytest step flakes (64 errors) — pre-existing, env-only

`scripts/gate.sh`'s pytest step reports `1 failed, 64 errors` (tests/unit RuntimeError
cascade) that is NOT reproducible running the identical command directly
(`pytest tests/ -m "not slow and not requires_api" -q --tb=short` → 3394 passed, 0 errors).
Confirmed PRE-EXISTING: reproduces on clean main with all local changes stashed. Likely a
gate-script subshell/env artifact (stale /tmp/gate_tests, config swap, or resource state),
not a real test failure. CI's own test job is the authoritative run. Fix: isolate the gate
pytest step (fresh env, unique tmp, or run via the same invocation CI uses).

## LOW: explicit path-containment assertion at the write-guard sink (defense-in-depth)

Security review of PR #695 noted write_json_with_lock / write_parsed_with_guard rely on callers
passing a safe final path segment (e.g. discovery's [a-z]+ section_id capture) rather than asserting
containment at the sink. Traversal is not currently reachable anywhere, but a future caller deriving
a path segment from untrusted input would escape silently. Harden: assert the resolved target is
under its intended root inside the guard (pipeline-wide, not one site).

## LOW: UI - order bibliographical records by mention count, high to low (owner 2026-11-21)

Eventually add a UI option to sort bibliography records by their number of mentions (the entries in
a record's `mentions` / `event_mentions`), highest first. Applies to the bibliography listing in the
site/review UIs. Count from the stored mentions, not a new field that could drift.

## UI - clear a wrong photo decision (owner 2026-11-23)

Add to the review UI: list the web-photo decisions (`web_photos` decision records, api-cache
`photo_decision_v1`: verdict, entity, image URL, page URL, Grok's reason, date) and let a person clear
one that was wrong - a "no"/"unsure" for an entity, an "unusable" for everyone, a retraction - so the
URL is looked at again. Clearing must also clear the (bytes, entity) verdict (`photo_vision_v1`) when it
says "no", or the same bytes are refused again. Keep a record of who cleared what and why
(provenance). Today a wrong decision can only be removed by deleting the DynamoDB item by hand.

## UI - review place parents the pipeline will not guess (owner 2026-11-24)

Phase 3's parent step (`places.link_parent_place_ids`) never guesses: it links a place to a parent
only when the named parent is one record of a coarser rank, and logs every case it can't settle. Add a
review screen listing those cases so a person can confirm, fix or reject each one, with a record of who
decided what and why (provenance). Store each decision so a re-extraction or rerun can't undo it
silently.

Cases, and the OBSERV line each comes from:

- **Field mismatch** (`places.parent_link_field_mismatch`): the parent was linked, but it was named in
  a field that doesn't match its type (a region in `country`, say). Usually right, sometimes not.
  Seen in the Phase 2 snapshot: Salcombe → Devon, Woolacombe → Devon, Rennes → Brittany (likely
  right); Pacific → Asia (likely wrong: a sea/ocean should have no parent). Screen: confirm or unlink.
- **Ambiguous parent name** (`places.parent_link_unresolved` `ambiguous=`/`names=`): the name matches
  more than one record. Screen: pick one or none.
- **Cycle** (`places.parent_link_unresolved` `cycle=`/`cycle_places=`): linking would make a place its own
  ancestor. Screen: choose which link to drop.
- **Named parent has no record** (`not_found=` on the `places.parent_link` summary line; the names are
  not logged today, so the screen must list them from the records): 46 in the snapshot,
  mostly regions/countries the MED item will auto-create (North America ×22, Oceania, Louisiana,
  Ontario, Calvados). Show only those still missing after auto-creation.
- **Refused write** (`places.parent_link_refused`): the schema guard rejected the record. Show the
  place and the guard's reason.

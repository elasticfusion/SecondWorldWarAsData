# Phase 3 batching: design (Group 2, drafted 2026-11-20)

Status: DESIGN, no code yet. Owner rule: every Grok submission is batched (batches are cheaper), with
`batch.min_requests` (50) as the only exception: fewer requests are answered live. Reads
[PHASE3_MAP.md §5](PHASE3_MAP.md), [GROK_REQUESTS.md §5](GROK_REQUESTS.md) and
`src/grok_client.py`, `src/utils/batch_api.py`, `ecs_entrypoint.run_submit_only/run_retrieve_only`.

## 1. What exists

- Text requests are batch-aware: `GrokClient(batch_mode=True)` queues a cache miss as a `BatchRequest`
  (`request_id` = cache key) and raises `BatchModeCollecting`. `submit_batch` sends them; fewer than 50 are
  answered live (`_answer_small_batch_live`). Results are aligned by request id (`align_by_request_id`),
  with `desync_possible` as a guard.
- Phase 2 hands a submitted batch to a poller (`run_submit_only`, the job queue, `run_retrieve_only`), so
  no ECS task waits hours for xAI. Both are generic over `phase_script`.
- Phase 3 `--batch` does one collect pass, one submit, then `_run_batch_rerun` over six enrichers
  (PHASE3_MAP §5). Nothing in production uses it (`batch.phase3: false`).

## 2. What is missing (verified in code)

| # | Gap | Where |
|---|---|---|
| a | The three vision methods are never batch-aware: they fetch the image and call the API live. | `grok_client.extract_json_with_image` (URL), `extract_json_with_image_base64`; callers `map_link_source._vision_depicted`, `media_classify.vision_is_map` (via `ImageCaptioner.caption`), `unit_patch._vision_is_patch`, `equipment._verify_media_with_vision`, `search_external_maps._verify_single_image` |
| b | One re-run round only. Cascades need several: `bibliography_resolve` asks NARA verify, then OpenSERP verify, then URL content verify, then LLM search, each depending on the previous answer. | `_run_batch_rerun` |
| c | The re-run skips geocode, OpenSERP, document media and NOAA, and `_verify_result` caches `REJECT` for 90 days when it only caught `BatchModeCollecting` (TODO gap 5). | PHASE3_MAP §5 |
| d | Live-only text calls with no collect path: `link_relevancy._grok_link_relevant`, `image_place_link._grok_is_terrain`, `hill_geocode._grok_locate`, `places_grok_geocode.geocode_place`. They may already queue; each must be checked for the "collecting is not a verdict" rule. | step table |
| e | `run_submit_only` / `run_retrieve_only` do not call `_claim_enrich_attempt`, so the Phase 3 retry cap would not apply. | `ecs_entrypoint.py:5413, 6030` |
| f | 1.7 identity: Phase 3 requests carry no RequestID (and no BookID where about one document). | `request_identity.BOOK_BOUND` |

## 3. Design

### 3.1 Rounds (fixes b, c, d)

Phase 3 under `--batch` is a loop of passes over the SAME step list:

1. Pass N runs every step. A cache miss queues and raises `BatchModeCollecting`.
2. **Rule for every step:** `BatchModeCollecting` means "not answered yet". The step must not stamp the
   record, must not cache a negative, and must not count the item as done. A shared helper
   (`phase3_rounds.pending(...)`) is the one place that catches it, so no step keeps its own `except`.
> **Superseded in part (owner 2026-12-14):** requests are no longer held until the end of the pass. Each
> step's batch is fired when the step ends, without waiting, and the cap is `batch.phase3_max_rounds`
> (default 100). See `docs/current/core/PHASE3_MAP.md` (batch rounds) and `phase3_enrich_data.StepBatches`.

3. At the end of the pass: 0 queued means done. Fewer than `batch.min_requests` are answered live and the
   next pass starts at once. Otherwise submit, hand the batch to the poller (`run_submit_only`), exit. The
   poller launches `run_retrieve_only`, which loads the answers into the cache and starts pass N+1.
4. **Soft round cap** (owner 2026-11-20: a runaway must be contained; a human can approve more).
   `batch.phase3_soft_max_rounds`, default 8 (the deepest answer chain in the code is the bibliography
   cascade, 4 questions, so a healthy run needs about 5). A run normally ends earlier, when a pass queues
   nothing. At the cap the run does NOT submit another batch: it stops with its state saved (the queued
   requests stay uncached, nothing is stamped wrongly) and one alert says how many requests are queued per
   step, what each round answered, and the command to approve more:
   `python3 scripts/approve_phase3_rounds.py --run <id> --extra N` (writes the approval row
   `phase3rounds#<id>`; the next trigger of the run reads it and raises the cap by N). No approval, no
   more rounds, no spend.
   A second limit contains a run that is not making progress even below the cap: each request id is counted
   each time it is submitted without an answer (failed, empty, truncated, unalignable). At
   `batch.max_request_attempts` (default 3) that request is set aside: its step leaves the record
   unstamped, the run goes on without it, and one alert names the request, its step and the last failure.
   Money is bounded separately by the credit preflight and the funding stop, as for any run. A ROUND is one
   pass over all steps plus one batch submit-and-retrieve cycle; each logs
   `OBSERV phase3.round round=N queued=M answered=K set_aside=J by_kind=...`.

All steps are already stamp-driven and idempotent, so repeating the whole list is safe and no step list
needs to be maintained per round (the current six-enricher list is what drifts).

### 3.2 Vision (fixes a)

- DONE (step 1): no `kind` field was needed. A batch stores the answer as TEXT under the request id, which is
  the vision cache key, and the vision method parses a cached string on read (`_vision_read`; a live answer is
  still cached parsed). Both retrieval paths (in-task and retrieve-only) are unchanged.
- In batch mode a vision method, on a cache miss, fetches the image (same SSRF-safe
  `fetch_image_bytes_with_reason`), builds the same messages, queues the request, raises
  `BatchModeCollecting`. A fetch failure is NOT queued (it is the same error as live).
- V1 (owner 2026-11-17) confirmed xAI Batch answers vision requests (1.3 MB image, about 2.5 h).
- Images are sent at full size (owner 2026-11-20: no downscaling).
- **Splitting (owner 2026-11-20).** Whether xAI limits a batch's request count or file size is NOT verified
  (a search found no xAI figure; the V1 probe was one 1.3 MB request; our own guard is
  `BATCH_MAX_REQUESTS`, 20000, `batch_api.py:530`). Rule, applied to every batch (text and vision):
  if a batch exceeds our limits (request count, or total bytes: `batch.max_bytes`, to be set after the
  first measurement) or xAI rejects the create/upload as too large, halve the request list, and halve each
  half again, until every part fits; submit all parts; the round waits for all of them. A size rejection
  is a definite refusal (nothing was created), so splitting is safe; an UNCERTAIN create (timeout after
  the request may have reached xAI) is never re-split or retried, as today (no second billed batch). A
  part is not split below `batch.min_requests` (50) unless forced; a leftover part under 50 is answered
  live. The job queue tracks several batch ids per round.

### 3.3 Identity and provenance, task 1.7 (fixes f)

Guarantee (owner condition 2026-11-20: provenance must be guaranteed). An answer is attached to a request
only when xAI returns that request's own id with it. Verified 2026-11-11: results carry our `custom_id`
(as `batch_request_id`), not in submission order, and `align_by_request_id` pairs by it. Phase 3 requires
that and nothing weaker:

- every result id is ours, once each: aligned. A request with no result is retried.
- ids mixed or repeated: every request retried (`batch.align status=error`), as today.
- NO result carries our id: today the code falls back to positional mapping. For Phase 3 that fallback is
  refused (retry, alert), because a one-word answer cannot prove which request it answers.
- each stored batch answer records its provenance: batch id, request id, model, served model
  (`verify_served_models`), submitted-at. Today only the cache value is kept; the cache entry gains these
  fields, and the Phase 3 result carries the batch id into the stamped record where the answer is used.

On top of that, the in-answer echo (BookID + RequestID) for kinds whose answer is a JSON object:

- document-bound JSON kinds get the full stamp: `in_doc_map_vision`, `people_group_source_recheck`
  (they join `BOOK_BOUND`).
- other JSON kinds (`group_enrichment`, `place_enrichment`, ...): RequestID only.
- one-word answers (`openserp_verify`, link relevance, terrain gate, map-or-photo) are not changed to
  JSON: id alignment above is their proof.
- Cost: each cached answer of a changed kind is asked once more. The production cache table
  (`dev-wwii-api-cache`, 33,428 rows on 2026-11-20) holds NO Phase 3 kinds now (restored to the Phase 2
  snapshot), so the count comes from the Group 0 baseline run.

### 3.4 Attempt counting (fixes e)

`run_submit_only` and `run_retrieve_only` call `_claim_enrich_attempt` once per round-trip, so the retry cap
applies to batch runs. `batch.phase3_max_rounds` bounds the rounds inside one attempt.

### 3.5 Validation pass (owner 2026-11-18)

A script, `scripts/validate_batch_answers.py`: for every Phase 2 cached answer written before 2026-11-11,
re-derive the request id from the stored prompt and compare with the key. Identity-checked kinds are caught
on read already; the script reports the others by kind and count and can evict the mismatches. Read only
unless `--evict` is given. It needs the production cache, so it runs after you approve access (a table scan
of about 33k rows costs a fraction of a cent).

## 4. Order of work (each commit gated and reviewed)

Open decision (owner): a book whose request is set aside exits EXIT_STEP_FAILED, so it is RETRIED up to
`queue.phase3_max_attempts` (3) and then held; each retry can resubmit the same stuck request (its attempt count
is per process) and wait up to 24 h per round. The alerts now name the step. A stuck request is usually
deterministic, so holding at once (a human looks first) is cheaper; say which you want.

Progress 2026-11-20: step 1 (vision) DONE; step 2a DONE (rounds loop in `phase3_enrich_data`, soft cap +
approval, set-aside, `pending` step status, entrypoint settles Phase 3 from its exit status). 2b DONE (every step audited by three
independent read-only reviews; about 30 handlers fixed; one test per fix). 2c DONE (hand-off, resume, no relaunch while a batch
is live, in-task records for Phase 3). 1.7 DONE (identity + strict alignment + trace script). 3.5 DONE (script + the offline check run on prod; the batch re-pairing check awaits approval). Still open: the Phase 2 deferral queue and the first real run (needs your approval).


1. 3.2 vision in batch mode (client + retrieve) and the `kind` field, with tests on a fake xAI.
2. 3.1 the rounds loop and the `BatchModeCollecting` helper, then move every step onto it (c, d), including
   the `REJECT` cache fix.
3. 3.4 attempt counting.
4. 3.3 identity (after the count exists).
5. 3.5 the validation script.

**Test (from the TODO):** restore, run `--batch`: same verdicts as the baseline, fewer live requests,
under-50 answered live, rounds logged. Needs your approval to deploy and for the Grok spend.

## 5. Owner answers (2026-11-20) and what is still open

1. Rounds: a soft cap (default 8) stops the run and alerts; a human approves more rounds with `approve_phase3_rounds.py`. A request that fails 3 times is set aside with an alert (3.1).
2. Too-large batches: halve until each part fits, submit all (3.2). Limits to be verified.
3. Identity split agreed IF provenance is guaranteed: 3.3.
4. No downscaling; split instead.

Open: the `batch.max_bytes` value and whether xAI has a request-count limit. Both are measured on the first
real batch (a deliberate size probe is a Grok spend: needs your approval).

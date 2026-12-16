# Photos: one store, one record per file, provenance both ways

Every photo the pipeline keeps is a file in **`output/photos/files/<sha256>.<ext>`** (content
addressed, write-once, staged in `unscanned/` until ClamAV passes it) with **one record in
`output/photos/records/<sha256>.json`** and an **`images[]` entry on every entity it depicts**.
`person_photos/` is retired (nothing writes there; existing files stay AV-scanned).

| Source | Producer | `candidate_source` | Bytes |
|---|---|---|---|
| Image search (OpenSERP) | `src/enrichment/web_photos.py` | `openserp` | `photos/files` |
| Wikipedia lead image | `src/extraction/biography_photo.py` | `wikipedia` | `photos/files` |
| Figure printed in an ingested book | `src/extraction/image_person_link.py` | `document:<book>` entry | stays in `output/images/files/<ImageID>.<ext>` (linked by `ImageID` + `local_path`: no second copy) |

## The photo record (`src/utils/photo_records.py`, schema `photo_fields.PHOTO_RECORD_SCHEMA`)

`PhotoID` (deterministic ULID of the checksum), `sha256`, `local_path`, `url`, `source_page_url`,
`page_sha256` (the kept page), `caption`, `phash`, `licence_evidence`, `copyright_status`, the vision
verdict (`vision_check/verified/reason/checked_at`), `period_photo`, `needs_review` / `review_reason`
and **`depicts: [{PersonID | GroupID | PlaceID | EquipmentID, name_as_captioned, position}]`**.
A second entity that finds the same bytes adds a `depicts` item and its page to **`sources`**
(`[{url, source_page_url, source, caption, page_sha256, found_at, licence_evidence}]`: every page the
photo was found on); the first finder's top-level provenance is kept, except a licence evidence of
basis `unknown` / `wikimedia_unstated`, which a later finder's stronger evidence replaces. The
schema is closed (`additionalProperties: false`, `_schema_version`, `local_path` must be
`output/photos/files/<64 hex>.<ext>`). Every read-modify-write runs under a thread lock and, on S3,
the shared `record_lock` row `reclock#output/photos/records/<sha>.json`. Only the phase (ECS) tasks
write records and take these locks; the dedup UI Lambda has no `reclock#` access (D27, see "Pending
photo moves"). The record is validated before it is written (it lives outside the entity directories, so the
write guard passes it through). The entity's entry points back with `sha256`, `local_path`,
`PhotoID`. Book figures carry `depicts` on their **images record** instead (`images` schema 2.34),
with `unmatched_names` for captioned people that matched no record.

## What a web photo must pass

1. **Real page.** The search result's page URL; a result whose page is missing or is the image itself
   is skipped (counted warning `web_photos.no_source_page`), except a Wikimedia upload, whose Commons
   file page is derived. 147 stored photos had `source_page_url == url` (and a kept "page" that was
   the image bytes); `scripts/repair_photo_records.py` clears or derives them and flags them.
2. **Identity (person subjects).** The caption, page title or result title must contain the person's
   **surname** (`web_photos.names_person`); a first name or initials never identify anyone. Refused
   before vision (no Grok cost) and recorded as a decision for that URL and person. The vision prompt
   says the same.
3. **Period.** Vision's `period_photo` **no** is a "no" (decision recorded). **unsure** is kept with
   `needs_review: true` (a portrait's era often cannot be told from the picture, so refusing every
   unsure would discard most real portraits); **yes** is kept plainly. Previously only `relevant`
   was checked, so 46 stored photos had `period_photo: no`.
4. **Licence evidence** (`src/enrichment/photo_licence.py`). Owner rule 2026-11-23 stays: web photos
   are `copyright_status: assumed_public_domain`. `licence_evidence` {basis, source_domain,
   licence_text?} records what supports it: `us_government` (`.mil`, `.gov`, DVIDS),
   `us_archive` (archives.gov, loc.gov: "likely public domain, check rights"), `wikimedia` (with the
   licence the file page states) or `wikimedia_unstated` (none stated), `book`, else `unknown`. A Wikipedia
   lead image's `copyright_status` is the licence its Commons page states.

## Book figures (`image_person_link`)

Captions are parsed to names with titles stripped (President, Prime Minister, Marshal, Air Chief
Marshal ...); "Left to right:" gives each name its 1-based `position`. Every name that matches one
person record is linked: the person's `images[]` entry carries `ImageID`, `local_path`, the book's
licence (`copyright_status`, `copyright_date`, `licence_evidence.basis = book`) and
`vision_check: pending` (**no vision call is made**: the book's caption names the people; a Grok call
per figure per person is not cheap and a face check of a 1944 print is weak evidence, so the honest
state is "pending"). One `image_person.unmatched_names` warning per run lists captioned names with no
record (sample + count).

## Orphans: why files have no record, and the fix

825 of 1,156 files were held by no entity. Causes found in code:

1. **Duplicate merges dropped photos.** `_merge_person` / `merge_generic` merged mentions and aliases
   only, then deleted the secondary file: its `images[]` (and the only record of its photos) went
   with it. A merge now unions `images[]` (`entity_records.merge_images`) and repoints the photo
   records' `depicts` (`photo_records.repoint`).
2. **A step that raised after a photo was stored** (a later query's `VerifyFailed`, a queue write
   `FindNotStored`, a batch collection) leaves the entity unwritten and unsearched: the file and its
   record exist until the next run re-accepts the photo (its verdicts are cached, so no new Grok
   call) and the entity holds it. Transient, self-healing; not changed.
3. **Entities regenerated by a re-run** (dev) keep the content-addressed files of the previous run.
4. A `retract`ed photo keeps its bytes by design (another record may use them).

Every photo is now stored only when accepted and its record written in the same step, so a file
without a record is a file stored before this change. **`scripts/photo_orphans.py`** reports orphans
with any provenance found (photo record, `--decisions` for the recorded decisions) and deletes
nothing; deleting needs the owner's approval (TODO).

## Duplicate merges and photos

A merge (pipeline or review UI, people / places / people_groups / equipment) unions the merged-away
record's `images[]` into the survivor's (`entity_records.merge_images`: a duplicate keeps the
survivor's entry and takes the fields it lacks). The merged-away entity's `depicts` items in the photo
records are repointed to the survivor only **after** the merge is real. The pipeline merge (ECS,
`src/dedup/merge.py`) applies the move directly (`merge.apply_photo_moves`, under the record lock). A
repoint that fails is an error (`dedup.photo_repoint_failed`, `photo_records.lock_failed`) and never
undoes the merge; the merge or `scripts/repair_photo_records.py` finishes it.

### Pending photo moves (review UI)

Owner invariant D27: the record locks are taken by the phase tasks only; no Lambda can forge, hold or
delete one. The dedup UI Lambda therefore never writes a photo record. After a UI merge is real
(people: after `_upload_merged`; places / groups / equipment: after the secondary is retired) it
**queues** each move as `output/photos/pending_moves/<ulid>.json`
(`{entity, old_id, new_id, images, queued_at, source: "dedup_ui"}`, `src/utils/photo_pending.queue_moves`;
the role has `s3:PutObject` on that prefix only). The Phase 3 step `photo_pending_moves`
(`photo_pending.drain`) applies each move through `photo_records` under the record lock and deletes the
queue object only after every record write succeeded. Applying is idempotent. A move whose record
write failed stays queued (`photo_records.*` error, counted in `photo_pending.drained`). The queue is
writable by the internet-facing Lambda, so it is untrusted:

- An object that is not a valid move is **deleted** (`photo_pending.invalid_dropped`, one warning per run):
  a name that is not a ULID is only ignored, but a body that is over 1 MiB, does not parse (JSON, UTF-8,
  nesting), or whose `images[]` has an entry without a `sha256:<64 hex>` (the `photo_records.record_name`
  form) is dropped. The read is capped (`Storage.read_json_capped`, `IfMatch` on S3); only an I/O error
  keeps an object (`unreadable`).
- A move whose survivor is not in this run's output is another book's (`other_book`, info). Age comes from
  the store's LastModified (else the ULID time), never from the item's own `queued_at`;
  `photo_pending.stuck` raises the alert after `photos.pending_moves_max_age_days` (default 7; a value that
  is not a finite number >= 0 is said once as `photo_pending.bad_max_age` and replaced).
- A move that does not match a real merge is deleted (`photo_pending.rejected`) only when it is over 10
  minutes old and a strongly consistent re-read of the merge pointers still says so; younger is
  `pending_pointer` (info). A merge whose old entity file is still on disk is `old_present` (info), never
  deleted.
- At most 500 objects are handled per run, starting at a window that rotates each second so kept moves
  cannot starve later ones. A delete is conditional on the ETag that was read (S3 `DeleteObject IfMatch`;
  an older client falls back to a HEAD compare, leaving a small window; a move lost in it is recovered by
  `scripts/repair_photo_records.py`).

A move that could not be queued is `photo_pending.queue_failed`; `scripts/repair_photo_records.py`
finishes it. Local runs use the same objects under `output/photos/pending_moves/`.

**Accepted residual risk.** The dedup UI Lambda can write both the merge pointer and the queue object, so
a compromised Lambda could forge a move that passes the real-merge check. It can already `PutObject` entity
records under `output/people|places|people_groups|equipment/` directly. The queue adds one power it does
not otherwise have: repointing `depicts` on photo records (under `output/photos/records/`, which it cannot
write) for the shas a forged move names. The impact is bounded to those `depicts` fields, i.e. which entity
a photo is said to show; no other field or record can be changed through the queue.

## Untrusted text

All stored text (licence text, `LicenseShortName`, captions, page titles) comes from web pages and is
untrusted. It is stored as plain text (`photo_licence.plain_text`: entities decoded, tags stripped) and
**must be escaped by every renderer**.

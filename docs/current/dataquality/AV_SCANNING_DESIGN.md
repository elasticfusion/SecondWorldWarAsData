# Malicious-Document / AV Scanning — Design

Status: **BUILT and deployed** (designed 2026-10-01; reviewed against the code 2026-11-16). Scopes antivirus / malicious-input
scanning at the ingestion front door, as part of ingestion management
(companion: `INGESTION_PATHS.md`).

---

## Submitter accountability: freeze-on-infection (requirement + hook)

An infected upload is not just a bad file — it is a signal about the **submitter**.
Requirement: **a file found infected freezes the submitting user / API-key owner
pending human review** (block further submissions from that principal until an
operator clears them).

**Today there is NO submitter identity.** Uploads arrive via **S3 events** with no
principal attached; the only "API key" in the system is *our outbound Grok key*,
not a submitter credential. So freeze cannot be enforced yet. Therefore:

- **Now (this build):** implement the freeze as a **hook** — on infection, call a
  `freeze_submitter(identity)` seam that records the intent (structured log +
  alert + a `quarantine/frozen/{identity}.json` marker) and is a **no-op when no
  identity is present** (the S3-event case). Fail-safe: never blocks ingestion
  machinery, never raises.
- **Identity-provenance requirement (capture now so freeze is wireable later):**
  when the API/UI submission path is built, it MUST stamp submitter identity onto
  the upload — S3 object metadata `x-amz-meta-submitter` / `x-amz-meta-api-key-id`
  (and/or a DynamoDB upload record). The AV seam already reads this metadata; the
  day identity exists, `freeze_submitter` flips from record-intent to
  enforce (disable the API key / set an account `frozen` flag) with no redesign.
- **Enforcement point (future):** API Gateway usage-plan key disable + an
  `account.frozen` check at the submission Lambda; until then the recorded
  freeze-intent markers are the audit trail an operator acts on manually.

---

## Why (threat model)

Every uploaded file is attacker-controllable and is handed to a binary parser:
pandoc (epub/docx), **PyMuPDF/`fitz`** (PDF text + image rendering), **ffmpeg**
(video), **Chandra/torch** (OCR on images). Each is non-trivial native/parsing
attack surface with a CVE history. The threat is NOT only "a document carries a
macro" — it is "a crafted file exploits the parser that opens it," which can
happen on a file that otherwise converts/OCRs/transcribes **successfully**.

### Does pandoc strip macros? (common assumption — analyzed)

**Mostly yes, but incidentally and narrowly — do not treat it as the defense.**
- A `.docx` is a ZIP of XML parts; VBA macros live in a separate binary part
  (`word/vbaProject.bin`), outside the document text. Pandoc reads only the
  content parts and emits plain markdown, so macros / OLE objects / embedded
  executables simply don't survive into the output. The classic Office-macro
  vector is effectively neutralized **on the convert track**.
- Caveats that mean it is NOT our AV:
  1. **Incidental, not a security contract** — pandoc converts, it does not
     sanitize; behavior can change by format/version.
  2. **Pandoc itself is attack surface** — crafted input has yielded pandoc CVEs
     (e.g. SSRF / local-file disclosure); the *parse* can be the exploit, before
     any markdown exists.
  3. **Convert track only** — it does nothing for the PDF (fitz), video (ffmpeg),
     or image (torch) parsers, which are the higher-value targets.

Conclusion: scanning must happen **before any parser runs**, for **all** tracks —
not gated on conversion-failure (a cleanly-converting file can still be the
payload).

## Scope: which file types actually need scanning

AV is **not uniform across types** — scan the binaries whose parsers are attack
surface; skip inert text.

| Type | Carrier risk in OUR pipeline | Scan? |
|---|---|---|
| `.txt`, `.md` | **None.** Inert data; we parse it / send it to Grok as text — never render in a browser or execute it. (Counterfactual where it *would* matter: markdown rendered to HTML in a browser that runs embedded `<script>`, or a byte-polyglot fed to another interpreter — neither occurs here. A giant text "bomb" is a DoS/resource concern, bounded by size/near-empty checks, not malware.) | **No** |
| `.html` | **Low.** `<script>`/handlers/data-URIs are dangerous only when rendered in a browser or fetched by a tool; we send HTML to pandoc/parser, not a browser, so active content is inert. Residual risk is pandoc/parser-side (crafted HTML → SSRF/file-read in the parser), not "infection." | Optional / parser-hardening, not AV |
| `.pdf` | **Yes** — PyMuPDF/`fitz` renders pages/images; historic malware vector. | **Yes** |
| images (`.jpg/.png/.tif/...`) | **Yes** — decoded by torch/Chandra; crafted-image parser exploits. | **Yes** |
| video (`.mp4/.mkv/...`) | **Yes** — ffmpeg; many CVEs. | **Yes** |
| Office (`.docx/.xlsx/.pptx/...`) | **Yes** at the door, though conversion-to-text neutralizes macros (below). | **Yes** |

Conclusion: **scan binaries (PDF/image/video/Office); skip `.txt`/`.md`; HTML is
parser-hardening, not AV.** This also shrinks AV cost/latency — the common
small-text uploads bypass the scanner entirely.

## Office formats: convert-to-safe-text is the primary neutralization

Same mechanic as docx macros (above): extracting to text/CSV/images drops the
executable payload. These are **convert-track** additions (not yet built):

- **Excel `.xlsx`/`.xlsm` → CSV** (openpyxl/pandas): extracts cell **values**,
  dropping VBA (`xl/vbaProject.bin`), OLE objects, DDE. Feeds the **structured/OOB
  track** (tabular). Note: a cell literally containing `=cmd|...` survives *as
  text* into CSV — harmless here (we never open the CSV in Excel) but sanitize a
  leading `= + - @` if a CSV is ever re-exported for a human.
- **PowerPoint `.pptx` → text + images** (python-pptx): slide text → narrative
  markdown; slide images → the **vision captioner**. Macros/OLE dropped by
  extraction.

AV remains the backstop for the *parse step itself* and for any Office file that
fails/short-circuits conversion.

## Where to scan — demand-launched, binary-only

AV runs **only when a binary is in the upload batch**, and the scanner is
**demand-launched** (never a standing service — same pattern as OCR/convert/video,
which launch per-upload). Text-only batches (`.txt`/`.md`/`.html`) **skip AV
entirely** and never spin the container → zero AV cost for the common case.

```
upload → _content_keys → _split_by_media
   ├─ any binary key present (pdf/image/video/office)?
   │     → demand-launch ClamAV scan task (Fargate) over the binary keys
   │         ├─ clean    → proceed to OCR / convert / video
   │         └─ infected → QUARANTINE + alert (never processed)
   └─ text/md/html only → straight to parse (no AV)
```

Gate: launch the scan iff `ocr_keys ∪ convert_keys ∪ video_keys` is non-empty.
Scanning happens **before** those tracks' processors (fitz/ffmpeg/torch/pandoc)
touch the bytes.

## Infected handling: QUARANTINE, not delete

Move the file to a `quarantine/` prefix (outside `contentrepository/`, so it never
re-triggers), reject-to-review + alert (reuse `review_reject`), and let a human
decide. Rationale:
- **Preserves evidence/provenance** (matches the project ethos — even failed
  videos are retained).
- **Survives false positives** (AV engines do flag benign files).
- Hard auto-delete is irreversible and destroys the audit trail. (A later retention
  policy can purge confirmed-malicious quarantine items on a timer.)

## Engine: ClamAV — can it run on Lambda?

**Yes, with constraints** (AWS has a published ClamAV-on-Lambda reference), but
our file sizes force a placement decision.

- **Signature DB (~1 GB+, daily-updated)** can't be bundled fresh. Standard
  pattern: a **scheduled `freshclam` Lambda** writes signatures to **S3**; the
  scan function **syncs S3 → `/tmp`** (or mounts **EFS**) at cold start.
- **Cold start + memory**: loading the DB needs seconds + ~1–2 GB RAM; container-
  image Lambda (bundle ClamAV, up to 10 GB) is the cleanest packaging.
- **File-size cliff (the deciding factor)**: Lambda `/tmp`/memory bound the
  scannable size. Our corpus has **40–90 MB PDFs** (fine) but **~2.4 GB videos**
  (do NOT fit a modest Lambda `/tmp`). Large video needs **EFS-on-Lambda** or a
  **Fargate** scan.

| Placement | Fit |
|---|---|
| ClamAV container-image Lambda + S3 signatures | ✅ docs/images/epub/docx (clean, cheap, fast-reject before any task launch) |
| …same Lambda for 2.4 GB video | ⚠️ needs EFS mount or won't fit |
| **ClamAV in a Fargate task** (reuse our ECS pattern) | ✅ any size, no `/tmp` ceiling; cost = a task launch per scan |

## Recommendation (decided)

**Demand-launched, binary-only ClamAV scan on Fargate.** Settled per operator
decision 2026-10-01:
- Launch the scan task **only when the upload batch contains a binary** (never a
  standing service; text/md/html skip AV) — matches the OCR/convert/video
  demand-launch pattern.
- **Fargate** (not Lambda) so any size scans uniformly — avoids the ~2.4 GB video
  `/tmp`/memory cliff and reuses the ECS launch machinery we already run.
- A hybrid (Lambda for small files, Fargate for video) remains a later latency/cost
  optimization if needed, but adds moving parts; start uniform-Fargate.
- Shared regardless: the `quarantine/` seam + the `freshclam` signature-update job.


## As built (2026-11-16)

- **Gate:** `trigger_handler._av_gate` -> `_av_scan_and_filter` -> `src/ingestion/av_scan.scan_and_gate`.
  The gate scans what `av_scan.needs_scan` says (one rule, deny by default; see "Hardening" below):
  the OCR, convert and video lists, and the text-named keys (`_av_gate_text`) whose bytes are not
  really text. Clean keys proceed; infected or unscannable keys are quarantined and
  alerted; any gate exception fails closed (binaries held in S3, nothing advances).
- **Engine:** ClamAV in its own container (`Dockerfile.clamav`, `scripts/av_entrypoint.py`), run as a
  demand-launched Fargate task (`{env}-wwii-av-scan`, `cloudformation/compute.yaml`) via
  `av_scan.EcsClamavScanner`, which passes `AV_KEYS` and reads the verdict JSON from
  `av-scan/results/<run>.json`. A key missing from the verdict JSON, or missing/empty signatures, is
  `ERROR` (fail-closed). Signatures come from `s3://<bucket>/clamav-sigs/`, refreshed by the
  `{env}-wwii-av-freshclam` task on a `rate(1 day)` EventBridge rule.
- **Startup guard:** `trigger_handler._enforce_av_gate_policy` raises at import if `AV_SCAN_ENABLED`
  resolves false outside dev/local/test (`OBSERV av.gate_enabled` / `av.gate_disabled`).
- **Quarantine:** `av_scan._quarantine` moves the key to `quarantine/<key>` and rejects to review;
  `freeze_submitter` writes `quarantine/frozen/<identity>.json` when a submitter identity exists
  (still none for S3-event uploads) and is otherwise a no-op.
- **Second entry point (not in the original design): every binary a task writes (owner
  2026-11-23: ClamAV on for all binary objects).** `av_scan.staged_key` maps every key to
  `unscanned/<key>` - DENY BY DEFAULT: only a key with a known text suffix (`_TEXT_SUFFIXES`: json,
  md, html, ...) goes straight to its key, and for a direct write only when its WHOLE body is really
  text (UTF-8, no control bytes, no binary file signature; a server's bytes saved under a
  Content-Type-derived `.html` are staged); `diagnostics/cache/` (the pipeline's own cache copy) is
  exempt. It is applied at the three places a task uploads:
  the final sync (`ecs_entrypoint.s3_sync_up`), the two-minute background sync
  (`BackgroundSync._sync_changed`; it used to upload map images and `artifacts/` straight to
  production) and direct storage writes (`S3Storage.write_bytes`: portraits, award files, web
  photos). Staged binaries are left out of the Phase 2 manifest. `av_scan.drain_unscanned` scans
  them in its OWN asynchronous trigger invocation (`_start_av_drain` -> `{"source": "av-drain"}`),
  started when Phase 2 or Phase 3 completes and by the 15-minute schedule: each invocation starts a
  chunk only while a whole one (launch + 600 s poll) still fits before the Lambda's timeout, then
  re-invokes itself for the rest (`OBSERV av.phase_drain ... more=`) - only while it decides
  something; phase chaining never waits on it. The first chunk always runs, each drain starts at a
  random key (an undecidable chunk cannot starve the rest), and a chunk ClamAV returns no verdict for
  stops the drain with `OBSERV av.drain_no_verdict` (error; the schedule retries in 15 min). An
  infected file the PIPELINE fetched from the web (`av_scan.FETCHED_PREFIXES`: photos, map and page
  images, portraits, award files, downloaded originals) is DELETED, not kept in `quarantine/` (owner
  2026-11-23): the drain writes a marker `av-scan/infected/<key>.json` first, then deletes, and
  alerts (Slack + email); the next Phase 3 pass removes the
  record's entry and rules the URL out for everyone (`web_photos.drop_infected`, in the equipment
  step). Anything else - an upload, or a binary derived from one - keeps the quarantine + review +
  submitter-freeze path. An empty queue launches no scan task: clean -> production path, infected ->
  `quarantine/`, unscannable -> stays in `unscanned/` and is retried. A single-drainer lock
  (`_acquire_drain_lock`) serialises drains. `scripts/deploy_all.sh` builds the ClamAV image when it
  is missing and refuses to deploy without it, and the template itself requires `AvImageUri`
  (non-empty; no `HasAvImage` condition: the scan and signature-update resources always exist and
  `AV_SCAN_ENABLED` is always `true`). Exempt by design: a book's own figures
  (`contentrepository/.../_figures/`), cut by the pipeline from an already-scanned PDF.
- **Not built:** Excel/PowerPoint to text converters (the Office section above). `.xlsx`/`.pptx`
  are scanned as binaries but `src/ingestion` has no converter for them.

## Hardening (deep-av-lock review: M1, M2, M5, M6; minors m2, m3, m4)

**One file classifier (M6, m12).** `av_scan._BINARY_SUFFIXES` / `select_binary_keys` (an allow-list
that let `.svg .heic .7z .exe .jar .ogg`, suffix-less keys and any binary renamed `.txt/.md/.html`
through unscanned) are gone. `needs_scan(key, body=None)` is the only rule: a key needs a scan unless
its suffix is a text suffix AND its whole body is text. Callers that hold the bytes pass them
(`S3Storage.write_bytes`). A text-suffix key with no body is taken as text; the only caller with
keys alone is the upload gate, which reads the object itself (`_gate_needs_scan`: HEAD, then GET up
to 16 MiB; unreadable or larger = scanned). `_looks_like_text` needs the WHOLE body (a binary may follow
a long text lead-in), so a ranged read of the first KiB would not do and the 16 MiB cap stays. The
sniffs of one gate pass run in a bounded pool (`_SNIFF_WORKERS` = 8) inside a time budget
(`AV_SNIFF_BUDGET_S`, default 120 s): a key not reached in time is scanned instead (the safe direction;
`av.sniff_budget_exhausted`, counted). The trigger sends the text keys of a batch through the
gate too (`_av_gate_text`), so a PDF named `.txt` is scanned. **Policy (SEC L3):** valid UTF-8 text
named as text - HTML and JS included (`.html`/`.htm`; a `.js` is not a text suffix, so it IS scanned) -
is NOT sent to ClamAV: nothing in the pipeline renders or executes it (parsers read it as data), and a
scan per text upload would launch a Fargate task for nothing. If an HTML file is ever served to a
browser from this bucket, remove `.html`/`.htm` from `_TEXT_SUFFIXES`.

**The verdict is bound to the scanned bytes (M1, m2).** The scan task downloads each key with ONE
`GetObject` and records that response's `etag`, `version_id` and `size`. Result JSON:
`{"db": {"built_at", "version", "files"}, "results": {key: {verdict, signature, detail, etag,
version_id, size}}}`. `ScanResult` carries them. Before anything is promoted, cleared, deleted or
quarantined on a verdict, `_bind_results` HEADs the object: another ETag (or none in the result, or
the object gone) turns the result into `ERROR` (counted `av.scan_not_bound`, naming the file). The
object is "the same" only when everything the scanner recorded agrees (`_binding_mismatch`): its ETag
(a multipart ETag is not a content hash), its `VersionId` (when the scan saw one: the HEAD's current
version must be it, so an identical re-upload is a new version and is scanned again) and its
`ChecksumSHA256` (the scan task GETs with `ChecksumMode=ENABLED`, the check HEADs with it; an upload
without a checksum falls back to VersionId + ETag; a checksum the scan recorded but S3 no longer holds
is a change). A HEAD that fails for any other reason than "not found" is `binding_unchecked`: held, not
quarantined (a transient S3 error is no property of the file). In
the drain the file stays in `unscanned/` and the next drain scans it again; at the upload gate it is
held in place (not cleared, not quarantined: the new object's own S3 event goes through the gate).
The copy then uses `CopySourceIfMatch` (and the scanned `VersionId` in the copy source), so a swap in
the window between the check and the copy still fails, and the delete of the original uses
`IfMatch` on the ETag that was copied: an upload that replaced the file after the copy is never
deleted (`av.source_replaced`, warn). **Residual window - ACCEPTED RISK (owner, 2026-12-17):** at the gate a CLEAN file is not copied,
and the OCR / convert / video tasks read the key MINUTES after the check (a task launch, not a function
call), as do text-suffix keys. An overwrite of the key in that window is processed unscanned. The
uploaders are authenticated (an overwrite needs write access to `contentrepository/`), which bounds who
can do it; it does not close it. The owner accepted this risk rather than build a pinned processing copy
or pass the cleared `VersionId` to every consumer. Revisit if upload access widens (public or
third-party contributors), or if any parser in the OCR / convert / video tasks is found exploitable.

**Conditional deletes need a new enough boto3 and both permissions (B1).** `delete_object(IfMatch=...)`
(the move's delete of the original, the drain lock) is S3's conditional delete for general-purpose
buckets (2025-09). The Lambda runtime's bundled boto3 may not know the parameter, so
`requirements-lambda.txt` pins `boto3>=1.42` and `botocore>=1.42`; both build paths
(`scripts/update_lambdas.sh`, `.github/workflows/deploy.yml`) `pip install -r` it into the package, and
`tests/test_av_review_round1.py` checks the installed botocore's `DeleteObject` shape has `IfMatch`.
A conditional delete needs `s3:DeleteObject` AND `s3:GetObject` on the key: the trigger role has both on
every prefix it deletes in (pinned by `tests/unit/test_lambda_roles.py`). The bucket is versioned, so
each delete leaves a noncurrent version (an infected file's too): `storage.yaml`
`ExpireUnscannedVersions` expires the noncurrent versions under `unscanned/` after 3 days (and the
expired delete markers). `contentrepository/` keeps its noncurrent versions (owner rule: source text is
kept), so a quarantined upload's old version stays there.

**Result shape, deploy order and duplicates (m3, m4, B2).** The scan task writes a SUPERSET: the flat
`{<key>: entry, ...}` of the previous release AND `"db"` and `"results"` (`av_entrypoint._put_result`),
so a Lambda of either release reads it (`tests/test_av_shared_scanner.py` reads the new JSON with the
old reader's `verdicts.get(key)`). **Deploy order: the ClamAV image first, then the Lambda.** The new
`EcsClamavScanner.scan` reads `db`/`results` only: a flat-only result (an old image still answering) is
`RESULT_MALFORMED` for every key - HELD in place at the gate (kept, not advanced, not quarantined), one
`av.result_malformed` alert per hour naming the fix. The flat keys go in the next release (TODO.md,
"AV result JSON: drop the flat keys"). An entry that is not an object, has another verdict word, or a
`clean` without an ETag is `ERROR` (`RESULT_MALFORMED`). Results for keys that were not requested are
ignored (`av.unrequested_result`, counted), duplicate results for one key collapse to the worst verdict
(infected > error > clean), and a key the scanner did not report on is `ERROR` (`RESULT_MALFORMED`).

**Not a property of the file = HELD, not quarantined (M4).** `DB_STALE` (signature database missing,
undated, in the future, older than `AV_DB_MAX_AGE_DAYS`, or an incomplete signature set), `RESULT_MALFORMED`,
`SCAN_BUDGET` (the scan task ran out of its time budget), `BIND_UNCHECKED` and `OBJECT_CHANGED` are
`_HOLD_DETAILS`. At the upload gate such a key is kept at its key, not advanced and not quarantined.
Retry path (the simplest that guarantees one): its upload event is spent, so `hold_for_retry` writes
`av-scan/held/<key>.json` (the ETag, the reason); the 15-minute drain (`_run_av_drain` ->
`_retry_held_uploads`, while a gate pass still fits in the invocation, at most 25 keys) takes the live
markers (`take_held`: the object is there with the same ETag; a gone or replaced one is dropped, a
replacement has its own event) and sends them through `_handle_content_topic`, i.e. the blocked check,
the gate and routing, again. `scan_and_gate` drops the markers of the keys it settles (`settle_holds`,
one listing per pass). A gate that RAISES (the scanner task will not launch: `_av_gate_failed`) alerts `av.gate_failed`
(count, capped key list) and re-raises, so the SQS record is not acked: `_handle_sqs_batch` returns
only the failing records, they are retried and after 5 receives land in the alarmed trigger DLQ
(`<env>-wwii-trigger-dlq-not-empty`). The upload is never quarantined, moved or marked for a gate
failure; nothing is dropped silently. Staged files (`unscanned/`) simply stay
and are rescanned by the next drain. Quarantine stays for what IS the file's: infected, and
`limits_exceeded` / `unscannable_encrypted` / `unscannable_broken`.

**Holds that are not about the file never quarantine it (round 5).** `SCAN_NO_TIME` (`scan_no_time`) is a
hold detail (in `_HOLD_DETAILS`) for a chunk never launched because less than `_AV_MIN_WAVE_S` (180 s: a
Fargate task start of ~60-90 s plus one chunk's scan and a poll cycle) was left before the caller's end less
its margin, and for a poll the CALLER's end cut short. This applies to the first wave too (it used to need
only one 15 s poll cycle, so a late single binary was launched with no time to finish). `SCAN_DEADLINE` is
now only a full `_AV_POLL_WINDOW_S` with no answer. The marker field `deadline_attempts` counts only those
(`attempts` still counts every hold, for the alert and the age): a singleton is quarantined at
`deadline_attempts >= 4`, and is retried alone from `deadline_attempts >= 2`. A marker written before the
field existed counts none. Quarantined poison files get the needs-review category `av-unscannable`, not
`av-infected`.

**Held retries (round 5).** The held retry runs BEFORE `_after_av_drain` starts a continue-drain, so the next
invocation does not retry the same keys. Each key is claimed first (`claim_held_keys`: a conditional put,
`IfNoneMatch="*"`, of `av-scan/held-claim/<key>.json`; a claim older than `HELD_CLAIM_TTL_S`, 20 min, is a
crashed invocation's and is taken over with `IfMatch`; released after the pass), so two invocations never
retry one key. `hold_for_retry` and the once-a-day mark write the marker with `IfMatch` on its ETag and
re-read on a lost race (`_update_marker`), so no `attempts` increment is lost; the mark writes only
`alerted`. `av.held_too_long` goes through `observe_alert(dedup_key=key)` and `alerted` is written only when
it was delivered. The quarantine move tolerates an object that is already gone (nothing is blocked in
place). The drain's scanner stops `_AV_HELD_RESERVE_S` (300 s) before the Lambda's end and the FIRST held
unit always runs, so a drain backlog cannot starve the held uploads.

**Operator release (round 5).** `scripts/av_release.py` (RUNBOOK "Release a file the AV gate keeps out"):
(a) `quarantine <key>` returns a file quarantined as unscannable to its production key after the operator
scanned it offline: audit record first, then a copy with `IfNoneMatch="*"` and `CopySourceIfMatch`, a read-back,
and only then the removal of the quarantine copy; (b) `held <key>` releases a large clean file held forever
by `SCAN_BUDGET` (or raise `AV_SCAN_BUDGET_S` below the poll window and let the drain scan it). The audit
record `av-scan/released/<key>.json` (who, when, why, ETags; `history` keeps earlier releases; never deleted)
is honored by the gate (`operator_released`, one listing per gate pass): exactly those bytes are passed
without a scan, and a replacement upload (another ETag) is scanned. Dry run unless `--apply`; one
`av.released` alert. Files over 5 GiB cannot use the conditional copy: copy by hand, then use `held`.

**Per-key cap on holds (round 4).** A held marker also carries `first_at` and `attempts` (+1 per hold of the
same object; a replaced object starts over). `take_held` raises `av.held_too_long` (key, reason, attempts,
age; once a day, the day is kept in the marker) from the 3rd hold or after 24 h. A key held for
`scan_deadline` twice is retried ALONE (one scan task per key); a singleton that still runs into the deadline
at its 4th hold is quarantined (round 5: counted by `deadline_attempts`, see above) (moved, never deleted; `av.held_quarantined`). `db_stale`, `binding_unchecked`
and `scan_budget` holds only alert: they are not a property of the file. The held retry runs only in the
invocation that held the drain lock. A marker under `av-scan/held/` that does not name a `contentrepository/`
key is alerted (`av.held_marker_foreign`) and deleted. Phase 1 reports `partial parse, N held` (result field
`partial`, counted warning `phase1.partial_parse`) when files were skipped. The scan stops 90 s before the
Lambda's end, and no wave is launched with less than `_AV_MIN_WAVE_S` left.

**clamscan fails open on its limits (M2).** Verified against the real binary (Debian bookworm
`clamav` package, ClamAV 1.4.6, 2026-12; `clamscan --help` and runs against a custom signature):
`--max-filesize` "files larger than this will be skipped and assumed clean" (default 25 MB),
`--max-scansize` default 100 MB, `--max-scantime` "skipped and assumed clean" (default 120 s). With
`--alert-exceeds-max=yes` a hit is reported as `Heuristics.Limits.Exceeded.MaxFileSize|MaxScanSize|
MaxScanTime FOUND` (exit 1) for scan size and scan time and for most top-level files; but a file
inside a zip over `--max-filesize` was still reported `OK` (observed), and a random 30 MB file over a
25 MB limit as well. So the scan task: (1) always passes `--alert-exceeds-max=yes`; (2) raises
`--max-filesize` to `4000M` (ClamAV's maximum is under 4 GB) and `--max-scansize` to `3900M`, just BELOW
it (SEC M7: the scan-size alert is the reliable one, so a file between the two is stopped by it rather
than skipped silently by the unreliable file-size one; `_scansize()` clamps any override below
`--max-filesize`); (3) checks the object's size itself and
reports a larger one as `limits_exceeded` without downloading it; (4) sets `--max-scantime` to
540000 ms, under the trigger's 600 s poll of a chunk, so a slow scan is reported instead of timing
out the whole chunk; (5) maps every `Heuristics.Limits.Exceeded*` detection to verdict `error` /
detail `limits_exceeded`: never clean, never infected.

**Encrypted and broken files (SEC M5).** The task also passes `--alert-encrypted-archive=yes
--alert-encrypted-doc=yes --alert-broken=yes`. Verified with clamscan 1.4.6 (podman, `debian:bookworm-slim`
+ `apt-get install clamav`, a custom `.ndb` signature, no freshclam): all three flags are listed by
`clamscan --help` ("--alert-broken: Alert on broken executable files (PE & ELF)"), a password-protected
zip is `OK` without the flag and `Heuristics.Encrypted.Zip FOUND` (exit 1) with it, and a truncated PE is
`OK` without it and `Heuristics.Broken.Executable FOUND` with it. `Heuristics.Encrypted.*` maps to `error` /
`unscannable_encrypted`, `Heuristics.Broken.*` to `unscannable_broken` (never infected, never clean);
`Heuristics.Encrypted.PDF` / `.OLE2` follow ClamAV's documented naming and were not run. A corrupt
archive that is not an executable (random bytes behind a `PK` header) was reported `OK` by 1.4.6: the
flag does not cover it. These are properties of the file: quarantined at the gate, held in `unscanned/`
by the drain, with ONE alert per (key, ETag) like an oversize file (`av.file_unscannable`; the gate's
alert says the file was quarantined, the drain's says it is held and how to release it).

**Scan time budget and memory (SEC M6).** The trigger polls a result for 600 s from the task launch, task
start and signature sync take 1-2 min of it. The scan task therefore has a total budget
(`AV_SCAN_BUDGET_S`, default 420 s, set in AvScanTaskDef): files are scanned smallest first (the largest
last), each clamscan gets `--max-scantime` = min(540000 ms, the time left), a file not reached - or one
still running when the budget ends - is `error` / `scan_budget` (held, retried), and a watchdog (budget
+ 30 s) writes the partial result even if a download hangs. A clamscan that hits the REST of the budget
is `scan_budget`; one that hits its own 540 s limit is `limits_exceeded`. Capacity for a 4000M file:
the task has 8 GiB RAM (the signature DB is ~1.5 GiB) and the default 20 GiB Fargate ephemeral disk:
the file (4000M) + an archive unpacked up to the scan size (3900M) + the signatures (~0.3 GiB) is about
8 GiB, one file on disk at a time, so the limit stays 4000M. Env knobs: `AV_MAX_FILESIZE`,
`AV_MAX_SCANSIZE`, `AV_MAX_SCANTIME_MS`. A file that exceeds them stays unscanned (fail-closed) and
raises ONE `av.file_too_large_to_scan` alert (key, size, the action: raise the limits, scan offline
and move it by hand, or delete it); the marker `av-scan/oversize/<key>.<etag>.json` keeps every
later drain quiet about the same bytes, a replaced file alerts again.

**A file that was alerted is held, not rescanned.** Before launching the scanner each drain lists
`av-scan/oversize/` ONCE (one prefix listing, cheaper than a HEAD per file) and compares each
`unscanned/` key and its CURRENT ETag (from the `unscanned/` listing) with the markers. A key with a
marker for that exact ETag is *held*: it is left out of the scan, stays in `unscanned/` (never
promoted, still blocked), and costs no Fargate task. A replaced file (another ETag) has no marker
and is scanned again. When every queued file is held the drain launches no scanner at all. The
`av.drain_summary` line carries `held_oversize=<n>` (info, no alert). If the marker listing fails the
drain says so (`av.oversize_marker_list_failed`) and scans everything, as before. The stuck-files
backstop (`av_totals.alert_if_stuck`) counts held files apart (`Waiting.held`) and never treats them
as stuck, so a held file does not re-alert every day; the run's AV line mentions them without
raising an action. The one alert tells the operator how to release the file (raise the limits, then
delete the marker `av-scan/oversize/<key>.<etag>.json` so the next drain scans it; or scan offline
and move it by hand) or remove it (delete the file and its marker).

**The signature database must be fresh and complete (M2, SEC M4).** The scan task reads the `.cvd/.cld`
headers and reports the newest `daily` database's build time (`db.built_at`). `EcsClamavScanner` clears
nothing (`clean` -> `ERROR` / `db_stale`; an `infected` verdict stands) when the date is missing, more
than 1 hour in the future (an unreadable date), or older than `AV_DB_MAX_AGE_DAYS` (default 3; one
`av.db_stale` alert per hour). `_sync_signatures_from_s3` needs the COMPLETE set (`main`, `daily`,
`bytecode`, each a readable `.cvd` or `.cld` whose header counts signatures; `.cld` is accepted because
freshclam writes it after an incremental update): a partial set raises `SignatureSetIncomplete` and
every key is reported `db_stale` (held), never scanned with fewer signatures. Writes to `clamav-sigs/`
are limited to the freshclam task role (below). The daily freshclam task alerts
on failure (refresh, upload or timeout) with `observe_error` -> `publish_alert` -> the
`{env}-wwii-phase2-complete` topic (email + Slack): the image therefore carries `observe.py`,
`text_controls.py`, `config.py` and PyYAML, and the task definition has `NOTIFICATION_TOPIC_ARN`
(`tests/test_av_entrypoint.py` runs the alert from exactly the image's file layout: without
`config.py` the alert was silently lost).

**A failed quarantine of an upload blocks it (M5, review round 1: marker, no tag).** When the gate cannot
move an infected or unscannable upload to `quarantine/` (the move alerts once, hourly-windowed), the file
stays at its production key and `_block_in_place` writes `av-scan/blocked/<key>.json` with the ETag of
the blocked object (the scanned one). There is no object tag: `PutObjectTagging` replaces the whole tag
set and wiped the tags other writers set (`archive=cold`). Every reader of `contentrepository/` makes the
SAME check (`av_scan.blocked_keys` / `refuse_blocked`): a key is refused while a marker exists AND names
its CURRENT ETag (a marker without an ETag blocks whatever the key holds); a replacement upload has
another ETag, is not refused and goes through the gate on its own event. One marker-prefix listing per
batch (empty almost always), the ETag from the caller's own listing when it has one. The readers: the
trigger (`_handle_content_topic` -> `_av_refuse_blocked`), the phase tasks' downloads
(`ecs_entrypoint._UploadGuard` in `s3_sync_down` and `_download_keys`: the book-scoped, full and
manifest-driven Phase 1 syncs) and the legacy `phase1_handler._download_book`;
`tests/test_av_review_round1.py::test_no_other_code_lists_or_downloads_contentrepository_directly` pins
the list of modules that read objects under that prefix. A marker that cannot be read RAISES
`BlockedCheckFailed` after the `av.blocked_check_failed` alert (`alert_blocked_check_failed`; its text says
what retries and which permission to fix): the trigger's SQS record goes back to the queue (it is not
acked as "nothing to do"), Phase 1 (`phase1_handler._download_book`) and the phase tasks fail rather than
parse zero files or what they cannot tell from a blocked upload. Nothing is dropped, so no re-upload is
needed: fix the permission. The 15-minute drain retries each marker
(`retry_blocked_uploads`, copy conditional on the marker's ETag): quarantine and drop the marker; or drop
it when the file is gone or was replaced. A move that fails because the object changed (`ObjectChanged`)
blocks nothing. A retry that fails again is logged, not re-alerted (`av.blocked_retry`). If the marker
cannot be written, `av.upload_block_marker_failed` says the file is NOT blocked and must be removed by
hand. IAM: the TriggerRole's `av-scan/*` Get/Put/Delete (already there) cover the marker; its
`s3:GetObjectTagging` / `PutObjectTagging` grants are removed.

**The verdicts and signatures have their own writers (SEC M3).** The scan task and the freshclam task run
under their own roles (`AvScanTaskRole`, `AvFreshclamTaskRole`, `compute.yaml`; the trigger may pass the
first). `AvScanTaskRole`: `s3:GetObject` on `contentrepository/*`, `unscanned/*`, `clamav-sigs/*`,
`s3:ListBucket`, `s3:PutObject` on `av-scan/results/*` only. `AvFreshclamTaskRole`: `s3:PutObject` +
`AbortMultipartUpload` on `clamav-sigs/*` and `sns:Publish` to the alert topic. The data bucket policy
(`storage.yaml`) DENIES `PutObject` / `DeleteObject` / `DeleteObjectVersion` on `av-scan/results/*` to every
principal but the scan role and on `clamav-sigs/*` to every principal but the freshclam role (matched by
their fixed role names; lifecycle expiry is not a principal). The scan result JSON and the signatures
therefore cannot be forged by the ECS task role, the trigger or a stolen operator credential without a
bucket-policy change. (Not changed here, and worth checking: the `AvFreshclamSchedule` EventBridge rule names the shared ECS
task role as its rule role, whose trust policy allows only `ecs-tasks.amazonaws.com`, so EventBridge
cannot assume it. Confirm the daily refresh really runs; if it does not, the rule needs a role EventBridge
can assume with `ecs:RunTask` and `iam:PassRole` on `AvFreshclamTaskRole` and the execution role.)

**Held unscannable files are reminded weekly (SEC L1).** A file ClamAV cannot scan completely (over its
limits, encrypted, broken) is alerted ONCE, then held by the drain and silent. `av_totals.remind_held`
(called by every drain, claimed through `alert_window` for 7 days) sends ONE alert a week listing the held
keys (at most 20, the rest counted) and what to do.

## Build checklist (original; status 2026-11-16)

Built: ClamAV container (Fargate), `freshclam` job, pluggable `Scanner` seam, `quarantine/` +
reject-to-review + alert, fail-closed outage handling, tests. The Lambda-placement and size-routing
items were superseded by the uniform-Fargate decision above. Original list:


- [ ] ClamAV packaging (container image: Lambda or Fargate per decision).
- [ ] `freshclam` signature-update job (scheduled) → S3; scanner syncs/mounts.
- [ ] Scan seam at the door (before `_split_by_media`); pluggable so the engine
      can be swapped/mocked (tests must not need a real engine).
- [ ] `quarantine/` disposition + `reject_to_review(category="av-infected")` + alert.
- [ ] Size routing: large video → size-capable scanner.
- [ ] Fail-closed vs fail-open decision for a scanner *outage* (recommend
      fail-closed → quarantine-for-review, so an unscanned file never auto-advances).
- [ ] Tests: clean passes, infected quarantined + alerted, scanner-down path.

## Interim mitigation already in place

The **media-type mismatch** check (`detect_media_mismatch`) rejects a file whose
bytes contradict its extension (a `.pdf` that is really an executable/script/zip)
to needs-review before processing. This is a *type* check, not malware detection,
but it already blocks a class of disguised-payload uploads today.

## Deploy order (AV round 2)

Deploy the **compute** stack (the new task definitions `AvScanTaskDef` / `AvSignatureUpdateTaskDef`,
`AvScanTaskRole`, `AvFreshclamTaskRole` and `AvFreshclamScheduleRole`) **before or together with** the
**storage** stack's bucket-policy change (`DenyAvResultsPutExceptScanTask`,
`DenyAvSignatureWritesExceptFreshclam`). The policy denies every principal but those two task roles
writing `av-scan/results/` and `clamav-sigs/`: a scan task still running under the old task definition
(the shared ECS task role) would be denied writing its result and the gate would hold its uploads.
Registering a task definition revision does not touch a running task, so deploying compute first
changes nothing for live jobs. Then deploy the ClamAV image, then the Lambda (see "Deploy order" above).

## `_figures/` keys are scanned like any other binary (owner 2026-12-17, "ok scan")

`contentrepository/[_system/]<TITLE>/_figures/...` (a book's derived figures: Phase 1 writes ~100+ per
book) is never OCR'd or parsed (`_content_keys` drops it from routing), but every object there is
**scanned like any other binary**. There is no exemption by name, no "promoted" stamp and no
`av-scanned` / `av-etag` metadata: the earlier design exempted a figure the AV drain had promoted, which
needed a metadata-replacing copy (`MetadataDirective=REPLACE`) and a HEAD per figure, and the owner chose
to scan everything instead. Why: anyone who can write that prefix could otherwise place an unscanned
binary in the bucket, and a name-based or stamp-based exemption is one more rule that has to hold.

* Promotion is the plain copy again (`_copy_verified`: `CopySourceIfMatch`, size/ETag read-back, no
  `MetadataDirective`), so ContentType, ContentDisposition, ContentEncoding, CacheControl and user
  metadata are kept (`tests/test_av_figures_gate.py::test_a_promoted_object_keeps_its_content_type_and_headers`).
* The trigger (`_handle_content_topic`) collects the batch's figure keys (`_figure_keys`) and gates them
  in the SAME `scan_and_gate` pass as the batch's other binaries (`_av_gate(..., figures)`): one gate
  pass, never one per figure. `figures.json` is text: sniffed, not scanned. A figure is never routed
  to OCR, convert, video or parse, whatever its verdict. An infected figure is quarantined, an
  unscannable one too (fail-closed); a gate failure alerts `av.gate_failed` and raises (SQS retry).
* **Launches.** The trigger Lambda batches up to 100 SQS records per 60 s window and handles them as ONE
  `_process_records` call, so the figures Phase 1 writes in that window are one gate pass. ECS caps a
  RunTask's container overrides at 8192 characters and `AV_KEYS` rides in them, so
  `EcsClamavScanner.scan` splits the keys with `chunk_keys` (<= 6000 escaped characters, about 85 keys of
  this length) and launches up to `av.max_parallel_scans` chunks (default 4) BEFORE polling any, so
  those chunks scan in parallel (see "Round 3" below for the waves and the shared deadline). **A
  120-figure book is 2 scanner launches** if its figures arrive in one batch window; a 60-figure book is
  1. Figures spread over several windows cost one launch (or two) per window, so the worst case is
  about one launch per minute while Phase 1 is writing. A chunk whose launch or poll fails is ERROR for
  its own keys only (held).
* **Time budget.** The scan task stops starting files at `AV_SCAN_BUDGET_S` (420 s, `AvScanTaskDef`) and
  reports the rest `error / scan_budget`. Those keys are HELD, not quarantined and not dropped:
  `hold_for_retry` writes `av-scan/held/<key>.json` (key + ETag), `av.scan_budget` alerts once an hour,
  and the 15-minute drain re-runs the gate over up to 25 held keys per pass (`_retry_held_uploads`,
  `take_held`), one scan launch per pass, until each is judged (a replaced or deleted key drops its
  marker). A 120-figure book that hit the budget after 100 figures leaves 20 held, which one drain pass
  clears; a larger backlog takes one 15-minute pass per 25 keys.
* **Cost.** A scan task is one Fargate task (2 vCPU / 8 GiB, ~1-2 min of start and signature sync, then
  seconds per figure): a 120-figure book costs 2 task launches (roughly $0.01 to $0.03 at Fargate
  on-demand prices), a book's
  `_figures/` is scanned once per object (a re-extraction that writes the same bytes is a new object
  and is scanned again; `ensure` rebuilds only when the PDF or OCR changed).
* The bucket policy (`DenyFiguresWritesExceptPipeline`, storage.yaml) stays as defence in depth: it
  denies `s3:PutObject` there for every principal except the ECS task role (Phase 1 writes a book's
  figures) and the trigger role (the drain's promotion copy).

## Round 3 (2026-12): shared scan deadline, parallel cap, held uploads are not read

**One shared deadline (`EcsClamavScanner.scan`).** Polling the chunks one after another gave each dead
chunk its own 600 s (40 x 15 s), so two dead chunks outran the 900 s trigger Lambda. Now every wave of
chunk tasks is polled against ONE deadline: `_AV_POLL_WINDOW_S` (600 s) after the wave's last launch,
and never later than the caller's own end less `_AV_CALLER_MARGIN_S` (60 s). The trigger records its
Lambda's end on every invocation (`trigger_handler._note_lambda_deadline`, for the upload gate, the
drain and the held retry) and passes it to the scanner. Each `_poll_av_result` gets
`attempts = max(1, remaining // 15)`, so a chunk polled after the deadline is still read once (its
result may already be there). A chunk with no result by then is ERROR / `scan_deadline`, which is
in `_HOLD_DETAILS`: its keys are HELD (kept in place, not quarantined, retried by the drain), and one
`av.scan_deadline` alert an hour says how many files and what to check. (A poll timeout used to be a
plain ERROR, i.e. quarantine; a dead task is not a property of the file.) The drain's
`_AV_CHUNK_BUDGET_S = 700` assumed one poll per chunk: a drain chunk (25 keys) is one task, i.e. one
wave, so the deadline keeps that assumption true even when the task is dead.

**Parallel cap (`av.max_parallel_scans`, default 4, `AV_MAX_PARALLEL_SCANS`).** Scan tasks are Fargate
tasks (2 vCPU each) that share the account's Fargate vCPU quota with the phase tasks (Phase 1 to 3,
OCR convert, OpenSERP). An uncapped launch of one task per ~85 keys could take the quota from a running
phase. The scan launches at most 4 chunks, polls them, and launches the next wave only while at least
`_AV_MIN_WAVE_S` (180 s) is left before the caller's end less its margin. Chunks not reached are ERROR /
`scan_no_time` for their keys: HELD and retried by the drain (a held key is never dropped). The first
wave needs the same `_AV_MIN_WAVE_S` (round 5). Config: `av.max_parallel_scans` in `config.yaml` (a value that is not a whole number
>= 1 means the default).

**A held upload is not read.** An `av-scan/held/<key>.json` marker means the scan could not judge the
object, so it is not known clean. `av_scan.refuse_blocked` (the ONE check: the trigger, Phase 1's
`_download_book`) and `ecs_entrypoint._UploadGuard` (`s3_sync_down`) now refuse a key with a live held
marker (same ETag, or no ETag in the marker) as they refuse a blocked one: one listing per prefix per
call (per guard in the task), a marker read only for a key that has one. A replaced object is not
refused (its own upload event scans it). The drain's own retry of held uploads
(`_retry_held_uploads`) passes `refuse_held=False`, since it exists to send them through the gate again.
A marker that cannot be listed or read raises `BlockedCheckFailed` (alerted, fail-closed).
`take_held` also (1) deletes the marker of a deleted object even when the marker itself is unreadable
and (2) ignores, with a counted `av.held_marker_foreign` warning, a marker whose key is not under
`contentrepository/`.

**Double scan of a promoted binary.** A binary staged in `unscanned/` is scanned by the drain, then
promoted by a copy to its production key. That copy fires the S3 `ObjectCreated` event on the production
key, so the trigger's gate scans the promoted object again (a figure under `_figures/` too: no
exemption). The cost is one more scan task per ~85 binaries of a book (roughly $0.01 to $0.03 per book
at Fargate on-demand prices), accepted for having no "already scanned" stamp to trust.

**Compatibility.** Chunking and waves change only how many tasks the trigger starts and when it reads
them: each task still receives `AV_KEYS` and `AV_RESULT_KEY` and writes the same `{db, results}` JSON, so
the chunked scanner works with an old scan task image, and an old trigger with the new image is
unaffected (the image reads the same two variables and writes the same result). Nothing here changes a
running ECS job: the change is in the trigger Lambda, `ecs_entrypoint` takes effect for new tasks only.

## Round 6 (2026-12): scanner outage, release records bound to a VersionId, locked-down AV state

**A scanner outage never quarantines files (`av_scan.scanner_alive_at`, `_deadline_counts`).** A
single file that ran into the scan deadline of a FULL poll window used to count toward
`deadline_attempts` (four of them quarantine it) whether or not the scanner was working: a ClamAV
outage (task will not start, image pull, Fargate quota) would have quarantined every held file in an
hour. Now every real verdict (clean or infected, even one not trusted for a stale database) that the
trigger reads in `EcsClamavScanner._results` records its time in `av-scan/last_verdict.json`. A
`scan_deadline` hold counts only when the key was held before AND that time is newer than the key's
previous hold (the scanner answered something while this file timed out); `_poison_singleton` applies
the same test before it quarantines. So a first deadline never counts, and an outage that follows one
verdict counts at most one deadline per key. Otherwise the key is held, its `attempts` still go up, and
`take_held_detailed` raises ONE `av.scanner_silent` alert per drain ("the scanner produced no verdicts
since <time> ...: check the ClamAV task, the Fargate vCPU quota and the image pull"; it carries the
usual log link). Design choice: the verdict time is compared with the key's PREVIOUS hold, not its
first (a verdict from before an outage must not keep counting for hours). A poison file therefore needs
other scans to complete between its holds (any upload or drain does that on a live system); one that
never sees another verdict stays held and is reported by `av.held_too_long`.

**Hold counters.** `SCAN_NO_TIME` holds no longer increase `attempts` (no invocation had time to launch
a scan: nothing about the file); the `held_too_long` alert for such a key (by age) has its own note.
`take_held_detailed` sends ONE `av.held_too_long` alert per drain naming every key (first 20, plus the
count), and writes the once-a-day `alerted` mark into a marker only when the alert was delivered and the
marker still names the bytes that were alerted. It lists the markers oldest-hold-first (the marker's
LastModified; a re-held key goes to the back), reads only as many as `limit` live keys need, and
`_held_units` runs the keys held for a scan deadline ALONE first, then the rest together, with at most
`av.held_retry_max_tasks` (default 8) scan tasks per drain (one is kept for the together unit; the rest
waits for the next drain, longest-held first). After `claim_held_keys` wins a key, its held marker is
read again (the ETag `take_held_detailed` saw): a key retried or settled by another invocation meanwhile
is dropped and its claim released.

**Conditional marker writes.** `_update_marker` (and `av_release._write_record`, which uses it) treats a
404/`NoSuchKey` answer to an `IfMatch` put (the marker was deleted between the read and the put) as a
lost race: it re-reads, finds none and creates it with `IfNoneMatch="*"`.

**Release records are bound to a VersionId (S-M1, S-M2, S-L4).** The data bucket is versioned
(`storage.yaml` DataBucket `VersioningConfiguration: Enabled`). `scripts/av_release.py` prints the
object's ETag, VersionId and size on a dry run and `--apply` needs `--version-id` (refused if the
object is another version now: replaced since the dry run). The quarantine copy is made from exactly
that version (`CopySource.VersionId`), and the record stores the released VersionId(s) and ETag(s) of
the PRODUCTION object. `av_scan.operator_released` lets an object through only when its current
VersionId and ETag are both in the record, so an identical re-upload (same ETag, new version) is
scanned, and a record needs no expiry (nothing is ever deleted from it). `who` is the
`sts:GetCallerIdentity` ARN (also in the `av.released` alert); the CLI's `--who` is kept as `who_note`.
A record that cannot be read or parsed releases nothing and warns with how to rewrite it
(`av.released_record_unreadable`). `_clean_key` accepts only `contentrepository/` keys without control
characters. Known window: the production VersionId exists only after the copy, so the record that
releases it is written right after the verified copy (a first record, written before the copy, releases
nothing); an upload event of the copy that the gate handles in that second would scan it. If the removal
of the quarantine copy fails after the verified copy, the command says exactly what is left
(`av.release_incomplete`) and the same command run again finishes (it recognises the recorded copy by
the record's `scanned_version_id`, its size and ETag).

**Who may write the AV state (S-H1, `storage.yaml` bucket policy, `compute.yaml` TriggerRole).** A
release record lets an object bypass the scan, so it must not be forgeable by a pipeline role:
`DenyAvReleasePutExceptOperators` (round 8: split in a put and a delete half) denies Put/Delete/DeleteObjectVersion on `av-scan/released/*` to
every principal except the ARNs in the new parameter `AvReleaseOperatorArns` (CommaDelimitedList,
default empty = nobody can write one; the trigger, ECS task and scan task roles must never be listed).
`DenyAvStatePutExceptTrigger` (round 8: now all of `av-scan/*`) does the same for `av-scan/held/*`, `av-scan/held-claim/*`,
`av-scan/oversize/*` and `av-scan/last_verdict.json`, except for the trigger role (the only writer:
`av_scan.py` runs in the trigger Lambda; grep of `ecs_entrypoint.py`, `src/`, `scripts/` and the other
handlers finds no other writer) and the operators (who clear an oversize or held marker by hand). The
ECS task role writes none of these prefixes, so denying it breaks no running task; `blocked/` and
`infected/` were not locked in round 6 (locked in round 7, below). The trigger role's `av-scan/*` Put grant is
narrowed to `blocked/ held/ held-claim/ oversize/ infected/` and `last_verdict.json`, and its Delete
grant to `blocked/ held/ held-claim/` (it still reads all of `av-scan/*`). Pinned by
`tests/unit/test_lambda_roles.py`. Deploy: the `AvReleaseOperatorArns` parameter must be set in the
storage stack before an operator can release anything (RUNBOOK).

**Cost.** One `last_verdict.json` PUT per scan task result, and one GET per held-retry drain; held
retries are bounded by `av.held_retry_max_tasks`. No new AWS resource.

## Round 7 (2026-12): scanner liveness without uploads, release hardening

**Scanner liveness canary (C-M1).** Round 6 counted a scan deadline against a held file only while some
real verdict had been read since its previous hold. On an idle system a lone poison file therefore never
reached quarantine (nothing else proved the scanner alive), and a stale `av.scanner_silent` text blamed an
outage. Now every scan task (`scripts/av_entrypoint.py`) also scans the EICAR test string, assembled in
memory at run time (never in S3, never whole in the file or image layer), and writes the verdict as the
top-level `canary` of its result (`{"verdict", "signature", "ok"}`; `ok` = infected with an EICAR
signature). The trigger (`EcsClamavScanner._canary_state`): a correct canary counts as liveness
(`record_verdict_seen`) even with no file verdict; a wrong one is a scanner fault: nothing of that task
counts (so no deadline is counted against files) and `av.canary_failed` alerts once a day; no canary
(older image, task without signatures) is neither proof nor fault. When a held key's deadline is newer than
the last proof, the drain runs ONE probe (`EcsClamavScanner.probe`: a scan task with `AV_KEYS=[]`, polled up
to 240 s, skipped when under 120 s remain) before alerting. `av.scanner_silent` fires only when the probe
ran and returned nothing (or there is no scanner to probe with), at most once per UTC day (kept in
`last_verdict.json`, rewritten by the next proof so the next outage alerts again) and reads "no scan task
has returned a canary or file verdict since <t>". Cost: one extra Fargate task (~1.5 min) per drain only
while a deadline-held file waits and no proof is newer than it; none when idle with nothing held.
Open point: a task whose canary failed still returns its file verdicts as before (they are not proof of
life). The scan path does not turn a "clean" from such a task into a hold (see the report).

**Held-marker ETag (C-M2).** `_mark_alerted` rewrites the held marker, which changes its ETag, and
`claim_held_keys` drops a key whose marker ETag differs from the one it was listed with, so the day an
alert was sent the key was not retried. `_update_marker_etag` returns the new ETag and
`take_held_detailed` refreshes `HeldKey.marker_etag`.

**Minors.** `av.held_retry_max_tasks` is raised to a minimum of 2 (one task is always kept for the keys
retried together). The first, partial release record (`phase: pending`) is no longer pushed into `history`
and carries `copy_started_at`; a rerun whose second record write failed accepts a production object with
the source's size, written at or after that stamp, as the copy it made (a multipart copy has an ETag of its
own; when the record already names ETags one must match). `storage.yaml` `ExpireAvHeartbeatVersions`
expires noncurrent versions of `av-scan/last_verdict.json` (the heartbeat, overwritten by every scan
result) after 3 days; no other `av-scan/` key is covered, and no record is deleted. Before `release_quarantined`
removes `quarantine/<key>` it reads production again: the object must still be the copy (VersionId) and the
release record must name that VersionId; otherwise the quarantine copy stays, `av.release_unconfirmed`
alerts and the command says to check and run it again.

**Security (S-H1, S-M1, S-M2, S-L1, S-L5, S-L6).**
- `DenyAvStatePutExceptTrigger` (then `...WritesExceptTrigger`) now also covers `av-scan/blocked/*` and `av-scan/infected/*` (grep
  2026-12: only `av_scan.py`, run by the trigger Lambda, writes them; `ecs_entrypoint.py`,
  `phase1_handler.py` and `web_photos.py` only read them; the trigger's `compute.yaml` grants are
  unchanged).
- `AvReleaseOperatorArns` is a parameter of `main.yaml` too and is passed to the storage nested stack, so
  it is set at the root. `scripts/deploy_aws.py deploy --av-release-operators <arns>` sets it; omitted, the
  live value is kept (`UsePreviousValue`). `.github/workflows/deploy.yml` never names it, and
  `aws cloudformation deploy` sends `UsePreviousValue` for every parameter not in `--parameter-overrides`,
  so a pipeline deploy keeps it (pinned by `tests/test_av_review_round7.py`). Do not deploy `storage.yaml`
  directly: the nested stack would be changed behind the root's back.
- `AllowedPattern` of a CommaDelimitedList is checked against EACH element, so the pattern matches ONE
  role/user ARN (empty allowed), no `*`/`?`, and not a pipeline role name (trigger, ecs-task,
  av-scan-task, av-freshclam-task; a CFN Rule cannot build the role ARN from the environment name).
- `release_quarantined` reads the key's needs-review marker (`review_reject.review_marker_key`, the one
  rule `reject_to_review` writes with) and refuses unless it is `av-unscannable`; an `av-infected` file, or
  one with no marker, needs `--i-know-infected`, which is kept in the release record
  (`i_know_infected`) and named in the `av.released` alert.
- The shared Slack formatter (`lambda_handlers/slack_formatter.py::_escape`) escapes `&`, `<`, `>` and
  replaces a backtick, for the title and body, so an uploaded file name cannot open a link, mention
  or code span. Its own View-logs links are built after the escape. `|` is left as is: inert without `<>`.
- S3 conditional copy (`CopyObject IfNoneMatch`): botocore added it in 1.35.x (2024-11). Pins:
  `requirements.txt` boto3 1.42.91 (its botocore is 1.42.91) and `requirements-lambda.txt`
  `boto3/botocore>=1.42`; the installed botocore 1.42.97 has `IfNoneMatch` in the CopyObject input
  shape (`tests/test_av_review_round7.py`).

## Round 8 (2026-12): a failed canary discards clean verdicts, a reason record the pipeline cannot forge, protected-by-default `av-scan/`

**Code.**
- C-M1 `av_scan._results` reads the task's canary BEFORE it builds the results. With a failed canary
  (`CANARY_BAD`) every `clean` entry becomes ERROR `canary_failed` (`CANARY_FAILED`, returned by
  `_not_clean_reason` after a stale database, which keeps its own reason). It is in `_HOLD_DETAILS`: held in
  place, retried by the drain, never promoted, quarantined or counted against the file. `infected` entries
  stay INFECTED (a finding needs no working scanner to be real); a missing canary (an older image) is
  unchanged. The `av.canary_failed` alert says the clean verdicts were discarded and what to check.
- C-m1 `av_release._stamp_fits` accepts a copy written within `[copy_started_at - 60 s, + 1 h]` only. The
  record write after the copy is tried 3 times. When S3 REFUSES the copy (`CopyRefused`: a `ClientError` of
  `copy_object` itself; a timeout is not one, the copy may exist) the pending record is rewritten
  `phase="copy_failed"` without `copy_started_at` (an update; nothing is deleted; not counted as a release in
  `history`), so a later object at the key cannot be mistaken for this attempt's copy. If that rewrite fails,
  `av.release_stamp_not_cleared` alerts.
- C-m2 a canary probe is attempted at most every 45 min (`last_probe_at` in `last_verdict.json`, set when
  attempted, so a failing launch is not repeated every drain) and not with less than
  `_AV_PROBE_MIN_S + _AV_MIN_WAVE_S` of Lambda time left. An unreadable/unwritable mark probes anyway and
  says so (`av.probe_mark_failed`).
- C-m4 `record_verdict_seen` merges `at` through `_update_marker`, so `silent_alerted`, `canary_alerted` and
  `last_probe_at` survive (a day's alert mark is therefore no longer reset by a verdict: one alert a day).
- C-m5 the `scanner_silent` note names freshclam / `clamav-sigs/` (no signatures loaded).

**Security.**
- S-M1 the trigger writes `av-scan/quarantine-reason/<key>.json` (`reason`, `category`, `version_id`,
  `etag`, `at`) after a SUCCESSFUL quarantine move (a record for a failed move could mislabel an earlier
  quarantine copy; a crash in between leaves none, which is the refusing direction). `av_release` reads the
  category there, not from `needs-review/` (writable by pipeline roles; the marker stays the human queue).
  No record, an unknown category, or a record of other bytes (both ETags single-part and different) is
  refused; `--i-know-infected` overrides, recorded. A failed record write alerts
  (`av.quarantine_reason_write_failed`) and the file is quarantined regardless. Covers S-L3 (the scanned
  `version_id` is in the record).
- S-M2 one Deny on `av-scan/*` for everyone except the trigger, the operators and the scan task, so a new
  prefix is protected without a policy change. `results/*` (scan task only) and `released/*` (operators only)
  keep their statements; `DenyAvScanTaskWritesOutsideResults` (`NotResource: av-scan/results/*`, scan task
  role only) keeps the scan task to `results/`. Result: scan task writes only `results/`; trigger everything
  but `results/` and `released/`; operators everything but `results/`. The scan task has no other bucket
  write (`av_entrypoint._put_result`; its signature sync only reads), freshclam is a separate role. A test
  greps every `av-scan/<sub>` in the code, requires each to be classified, and evaluates the template for
  exactly the intended writers (and a prefix that does not exist yet).
- Owner rule, administrators (`AvAdminArns`, default empty): exempt from every `av-scan/` Deny for
  `DeleteObject`/`DeleteObjectVersion` ONLY. Each Deny is therefore two statements (put, delete). IAM Identity
  Center role ARNs carry a path (`role/aws-reserved/sso.amazonaws.com/...`); the pattern accepts it (RUNBOOK
  says how to find it). Passed through `main.yaml` and `deploy_aws.py --av-admins` (`UsePreviousValue`).
- S-L1 a CFN Rule cannot pin `AvReleaseOperatorArns` (or `AvAdminArns`) to `AWS::AccountId`: Rules take no
  `Fn::Sub`/`Join`, only comparisons of literals and Refs, so no ARN prefix can be built. Documented
  (RUNBOOK: check the account in the deploy command). The pattern now excludes every `<env>-wwii-*` role in
  the templates (test pins the list to the `RoleName`s).
- S-L2 `ExpireAvHeartbeatVersions` keeps noncurrent `last_verdict.json` versions 14 days (was 3).

## Round 9 (2026-12): a reason record is bound to the object, probe and heartbeat races, checksum-checked copies

- **M1 stale quarantine-reason record (`scripts/av_release.py` `_record_is_of` / `_quarantine_category`).**
  The ETag comparison was skipped for any multipart ETag and for an empty recorded ETag, and nothing tied the
  record to the quarantined object, so a record of an EARLIER quarantine of the key could release an infected
  multipart file without `--i-know-infected`. Now a record is usable only when it names a non-empty ETag
  (equal to `quarantine/<key>`'s when both are single-part) AND its `at` is not more than 60 s before that
  object's LastModified (the trigger writes the record right after the move; a stale one is older). A record
  with no `at` counts as written at 0, so it is stale whenever S3 reports a LastModified. VersionId is not
  compared: the record's `version_id` is the upload's, not the quarantine copy's. (Superseded by the security
  review at the end of this section: the record now names the quarantine copy's own VersionId.)
  `av_scan._write_quarantine_reason`: when the write fails, the old record is best-effort OVERWRITTEN (not
  deleted) with category `unknown` and an empty ETag, so a later release refuses it. The
  `quarantine_reason_write_failed` alert says whether the overwrite worked or the old record may still stand.
- **m2 `_probe_due`.** The conditional update re-checks `last_probe_at` on the record it writes against; if
  another drain probed in the meantime it returns None (no write) and `_probe_due` returns False.
- **m3 `record_verdict_seen`.** `at = max(existing at, now)`: a drain with an older clock reading never moves
  the scanner-alive time back.
- **m4 checksums.** `av_release._head` asks for `ChecksumMode=ENABLED`; `_identity` carries `checksum_sha256`
  when S3 gives one. `_prod_is_released_copy` / `_stamp_fits` require the production object's checksum to equal
  the source's when BOTH have one (single-part copies still also compare ETags); otherwise the earlier window
  rule decides. A mismatch is conservative: the object is not taken for the release's own copy, the release
  refuses ("already exists") and an operator looks.
- **m5 RUNBOOK.** A one-time change-set check that a two-ARN `AvReleaseOperatorArns` is accepted and one with a
  pipeline role is rejected (per-element `AllowedPattern`). Not run (no AWS in this round): the result line in
  the RUNBOOK is still blank.
- **m6 `tests/unit/test_lambda_roles.py`.** `_av_denied` now evaluates each Deny's Condition against the
  template: the `HasAvReleaseOperators` / `HasAvAdmins` Conditions are resolved for the four empty/non-empty
  combinations, `!If` branches are picked, and a missing `aws:PrincipalArn` is modelled (ArnNotEquals true,
  ArnEquals false). Added the empty-list cases for released put/delete, state put/delete and results delete.
- Tests: `tests/test_av_review_round9.py`; `VBucket` in `tests/test_av_release.py` now writes the reason record
  with the object's ETag, as the trigger does.

### Round 9 security review (2026-12): the record names the exact quarantine copy

- **M1(a) the reason record is bound to the quarantine copy's VersionId.** The pipeline role could PUT a
  forged infected `quarantine/<key>` and the release then paired it with the trigger's `av-unscannable`
  record: for a multipart file only a one-sided 60 s window bound them. `av_scan._copy_verified` /
  `_move_object` now return the VersionId of the copy they made (`copy_object`'s answer; the managed copy of
  an object over 5 GiB answers none, so the read-back of `dest` supplies it; the read-back is of that very
  version, so a forged put between copy and read-back is not read as the copy). `_quarantine` and
  `_infected` store it as `quarantine_version_id` in the reason record. `_move_object` /
  `_move_infected` return `str | None` (None = failed; `""` = moved in an unversioned bucket: test
  `is None`, never truthiness). `av_release._record_is_of` requires `quarantine_version_id` to equal the
  VersionId of the current `quarantine/<key>` (the HEAD `release_quarantined` already makes). A record
  without the field (written before round 9, or in an unversioned bucket) binds nothing: no usable record,
  refused, `--i-know-infected` overrides as before. The ETag comparison stays as an extra.
  **The time window is kept as a secondary check** (it also catches a record rewritten later by the trigger
  itself for a newer quarantine whose copy then disappeared) and is now two-sided (L1): the record's `at`
  must be within `modified_at - 60 s` and `modified_at + 300 s` of the quarantine copy's LastModified (the
  move's delete retries and the record write follow the copy by seconds). A record outside it, or with no
  `at`, is unusable when S3 gives a LastModified.
- **M1(b) bucket policy.** `storage.yaml` `DenyQuarantinePutExceptTriggerAndOperators` denies `s3:PutObject`
  on `quarantine/*` to everyone except the trigger role and `AvReleaseOperatorArns` (an administrator may not
  put); `DenyQuarantineDeleteExceptOperatorsAndAdmins` denies `DeleteObject` / `DeleteObjectVersion` there to
  everyone except the operators and `AvAdminArns` (the trigger's IAM has no delete on `quarantine/`; the
  operator's `av_release` removes the copy it released). Writer map and tests: LAMBDA_IAM_MATRIX.md.
- **M2 the staged infected path writes a reason record.** `av_scan._infected` (the drain's unscanned/ ->
  `quarantine/` move) wrote none, so an older `av-unscannable` record of the key could stand next to an
  infected copy. After a successful move it now calls `_write_quarantine_reason` with category `av-infected`
  and the copy's VersionId (replaces the earlier record; a failed move leaves it alone; a fetched binary,
  which is deleted, writes none).
- **L2 checksums are only an extra.** `ChecksumSHA256` is often absent: S3 defaults to CRC checksums for new
  uploads, and a copy keeps the source's algorithm. `_checksum_agrees` therefore only strengthens the
  comparison when BOTH objects have a SHA-256; it is not what binds a release.
- Tests: `tests/test_av_review_round9_security.py`, `tests/unit/test_wdL6_av_quarantine_move.py` (R9 M1
  section), `tests/unit/test_lambda_roles.py` (quarantine/ evaluator tests). Not deployed.

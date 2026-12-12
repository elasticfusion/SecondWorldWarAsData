# Phase 3 decisions (as of 2026-11-25)

One designation per question, kept stable so each can be answered on its own. Details and evidence for
each are in `docs/current/TODO.md` (search for the designation or the topic). Suggested order: the data
decisions first (D6-D9: they shape the schema), then the bibliography/NARA ones
(D10-D16: the bibliography is the core of the system).

## Decided

- **D1** - Should Phase 3 hold or continue when the bibliography merge fails or times out?
  PARKED until D2 is built: with D2 a content problem no longer fails the merge, so only an outage (S3
  error, task killed) is left to decide. Options: D1-a alert and continue (today); D1-b hold only the
  bibliography steps, book stays queued. Observed once (2026-10-28): a timeout from missing input (the
  batch poller was disabled; it is enabled now), not a merge failure.
- **D2** - Schema upgrades (owner 2026-11-25). Forward-compatible changes are brought forward on the fly
  by one shared library before a merge or update; non-forward-compatible changes only in an upgrade
  release. D2-Q1: the release script is used on dev too (run by hand). D2-Q2: while a breaking upgrade is
  pending nothing runs on the affected data; the work is queued and run after the upgrade. D2-Q3: all
  entities. D2-7: every merge path brings both records forward first and keeps a failing record out
  of the merge with an alert. (TODO: "Schema upgrades: forward-compatible on the fly ...")
- **D3** - Merges are exact only; anything similar goes to the Dedup Review UI to approve or deny (owner
  2026-11-25). D3-Q1, "exact": the same text ignoring case, whitespace and markdown emphasis.
  Transliteration, the canonical unit key, similarity ratios, abbreviations and synonyms are NOT exact.
  Add new rules to the rule log as cases come up. (TODO: "Merges: exact only ...")

- **D38** - Entity links through shared sub-events; `MentionID` removed (owner 2026-12-06: "This is
  what I've been aiming for since the beginning of the project"). Every entity must be linkable to
  every other entity when the text puts them together. Example: "It was raining so hard in Paris
  that Eisenhower had to drive to Belgium on October 5 1944" links Eisenhower to Paris, Belgium, the
  rain (weather) and 5 Oct 1944, and links Paris to that day's weather, through the sub-event (and
  Event) that says it. Owner answers (2026-12-06):
  - D38-1 granularity: the **sub-event**. Two entities are linked when they are mentioned in the
    same sub-event (`EventID` + `Sub_eventID` on each mention). No sentence-level id.
  - D38-2 the Event record may be written: each sub-event lists the ids of every entity linked to it.
    "As appropriate" is defined by the content of the text (what the extractors find in it).
  - D38-3 links are entity ids (`PlaceID`, `DateID`, ...), never mention ids: `MentionID` and the
    `PlaceMentionID` / `DateMentionID` / `EventMentionID` / `WeatherMentionID` /
    `PeopleGroupMentionID` fields go, so a geocoded place links to an event and to the other
    entities directly.
  - D38-4 JSON only; PostgreSQL is not a consideration until the owner says so.
  - D38-5 no repair or migration of the dev data: future code does not write `MentionID`; the book
    is re-run. Stored mentions that still carry the old keys stay valid (mention items stay open).

- **D39** - The Grok cache serves only the exact request it answered (owner 2026-12-08). "A request
  for checking the data is the same thing, its an improved request to grok, invalidating the old
  cache." Any change to what is sent (prompt text, the identity block, the system prompt, the
  model, the temperature) is a new request: the old cached answer is not used for it, and the new
  request is asked. Improvements do not invalidate data already accepted: records stay as they are,
  and only requests that run again pay.
  - D39-1 the cache's one job is not paying twice for the same request. It is not the record of what
    was produced (the data on S3 is), so the 90-day expiry stays.
  - D39-2 provenance belongs on the record: model, a hash of the prompt and the date it was asked.
  - D39-3 two places break the rule today and are to be fixed: request-only kinds
    (`request_identity.REQUEST_BOUND`) are keyed on the prompt WITHOUT the identity block
    (`GrokClient.extract_json`), and six callers pass their own keys without the prompt
    (equipment disambiguation / broad / refine / enrichment, casualties, fetch review).
  - D39-4 the old cached equipment disambiguation answers are left alone (not re-asked now); under
    this rule they are re-asked when next needed.
  (TODO: "Grok cache: key on the request as sent (D39)")

## Answered 2026-11-25 (owner comments kept below, under each question)

- **D4 / D5** - NOT Phase 3 (owner 2026-11-25): the site database (PostgreSQL) has not been built. Moved to the
  TODO, "Site database (PostgreSQL, not built yet)". D5 decided there: a merged-away id gets a redirect placeholder.
- **D6** - merge scripts must work against S3 (the authoritative store: merge pointers, backups); a local mode
  is optional, kept only where it is easy.
- **D7** - a held document beats every other source. Add a way to note a copy's problems (missing pages,
  illegible, ...) so copies from other sites can be compared.
  Built 2026-11-28. Held = `download_path` (a local holding or a NARA visit scan, its only writers): it is the
  record's copy whatever else is found or approved - an approved online copy is kept beside it in
  `resource_urls` and `findings` (`OBSERV bib.held_copy_kept`), a visit scan holds a record resolved online, and
  a copy we came to hold replaces an online resolution on the next run. Copy notes: `scripts/copy_issues.py`
  (add / list / remove; the copy must be one the record knows) writes a `copynote#<note_id>` row (operator
  only: every pipeline role is denied `copynote#*`, like `pullscan#*`); Phase 3 puts the record's notes (and
  those of ids it absorbed) on `copy_issues` (bibliography 2.36). Unreadable rows leave the records as they are.
  Held = a real held path (`local_holdings.is_held_path`: under `contentrepository/`, `output/content/` or
  `unprocesseddocs/`, no `..` / `//` / `/./`). Dedup reuse never copies another record's resolution onto a held
  record, nor a held record's onto another. Only notes on a copy the record knows are applied (URLs compared as
  `clean_url` gives them), at most 100 per record (the schema's cap; the rest are said). The scan rows and the
  notes are read in one scan of the cache table.
- **D8 / D9** - every fact carries a **sourcing classification** (the schema label; it says where a fact came
  from, not whether it is accurate: a primary document can be wrong). Needs a schema revision.

  | Label | Meaning |
  | --- | --- |
  | Primary | Original document or contemporary record |
  | Secondary, cited | Secondary account that provides footnotes or citations to its sources |
  | Secondary, uncited | Secondary account with no footnotes or source citations |
  | Unsourced | Assertion or data presented with no indication of origin |
  | Unlocatable | A specific source is named or referenced, but the document itself cannot be found |

  Unsourced facts are kept, classified Unsourced. When Grok cites a source, fetch it and evaluate it (prompts
  engineered to ask Grok for its sources). `people_groups` (units) first.
  - **How the labels are assigned (owner 2026-12-06):** primary vs secondary is decided by when and by whom
    the document was made, never by its citations; cited vs uncited splits secondary works only.
    - A source is classified once (at intake / bibliography resolution); each fact takes its source's label.
      Secondary sources: the fact's sub-event footnotes decide cited vs uncited; a footnote resolved to a
      primary document gives the fact that document's label.
    - **Primary:** made as part of the events or **within 3 years** of them (contemporary): AARs, unit
      journals, war diaries / KTBs, orders, message logs, morning reports, returns, the 1944-45 combat
      interviews, unit histories written by the unit within 3 years.
    - **Late memoirs count as primary.** Accuracy is not a metric: the label says where a fact came from
      and the consumer judges it.
    - **Built 2026-12-06** (`config/source_labels.yaml`, `src/utils/source_labels.py`,
      `src/extraction/source_label_step.py`; events 2.28, bibliography 2.42): bibliography records get
      `source_label`; each Event gets its book's label; each sub-event gets `source_label` and
      `cited_sources` (the sources it cites, with their labels); Grok unit enrichment with no source URL is
      `unsourced`. Sources no rule covers are left for a person (one alert, sample).
    - **Deviation, owner to confirm:** a cited primary source is LISTED on the sub-event, not taken over as
      the sub-event's label. Footnotes are known per paragraph, so a sub-event's citation supports some of
      its statements, not all; promoting the whole sub-event to "primary" would over-claim.
    - The 3-year window is two-sided (a work made long BEFORE the events is not contemporary either) and is
      measured from the median year of the dated events a source is cited for (one stray late date must not
      move it); a book states its own span (`events_through`). A manual label on an Event or a bibliography
      record survives every rewrite and bibliography merges; sub-event labels are always derived.
    - Trust: `citation.document_type` and dates come from the citation text (Grok-assisted extraction); a
      label's `basis` names the rule that applied.
    - Not built: fetching and evaluating a source Grok names (D8); prompts asking Grok for sources.
- **D10** - fix the copyright rule (cutoff moves with the current year; the "death + 70" off-by-one); no
  further confirmation needed.
- **D10-N (owner 2026-11-27)** - every record held at the National Archives is public domain: U.S. federal
  records (17 U.S.C. 105), joint-command records with U.S. participation (RG 331, SHAEF / AFHQ), the interviews and
  studies made by U.S. Army officers (RG 549, Foreign Military Studies), and captured records of a defeated enemy
  (RG 242: outside U.S. copyright). Applied to an archival record (not a published work) whose record group is cited,
  or inferred by the record-group patterns when extraction classified the citation as a record (a book title with
  "Corps" in it is not a NARA record). The basis names the group and how it was found. Snapshot 2026-11-28: 544 of
  2,054 bibliography records move from unknown to public domain this way.
- **D10-IA (owner 2026-11-27)** - an approved Internet Archive copy anyone can download in full (a public PDF,
  page images, film or sound file) is presumed public domain; one that is not downloadable is presumed in copyright.
  `download` must be shown: no lending marker (`access-restricted-item` set to anything but false; a collection
  `inlibrary`, `printdisabled` or `lendinglibrary`; an odd collection value), no private file of any kind and no
  lending DRM copy (`_encrypted`, `_lcp`, `.lcpdf`) - a public item has none - and a public PDF / EPUB / DjVu, film
  or sound file, or an original image (a scanned book's public PDF is usually a derivative of its raw page images,
  so a derivative counts; OCR text or a derivative image alone does not). Any other answered item is `borrow`,
  including one with more files than are checked (5,000). Real file shapes checked 2026-11-28: lending items
  `crosschannelatta0000harr_n8z4`, `bwb_P8-AFH-258`; public `CMHPub761TheLorraineCampaign`, `DTIC_ADA211668`,
  `51sthighlanddivi00farr`, `55230680R.nlm.nih.gov`, `williamenglishma00hamiiala`. Recorded per find as
  `findings[].access` (bibliography 2.35); a find without it (queued or recorded earlier) gets it from the item's
  cached metadata when it is approved. Order: the facts (U.S. Government publisher, Gutenberg, NARA record) and a
  term that has ended win; the presumption comes before the term rule's "copyright". The rule may replace a licence
  it wrote itself (`license_origin: rule`, or a record from before the marker whose licence and notes are exactly
  the term rule's), never one decided elsewhere (a person, the title pages, extraction, a scanner's statement in
  `nara_pull_list`); a change of a decided licence is logged (`OBSERV license.changed`). Facts that decide a licence
  (`license_origin`, `record_group`, `record_group_source`, `source_metadata`) are never taken from extraction
  output. No answer from archive.org (an outage, a deleted item) sets no `access` and no presumption: the term rule
  stands until a download is actually identified (owner 2026-11-28). Only public files are offered for download. Snapshot 2026-11-28: no record changes yet (no approved find
  carries `access` until finds are approved again).
- **D11** - a NARA entry with no scanned pages gets a status of its own (`reference_identified`), for human
  follow-up. Built 2026-11-28: an approved NARA find with no scans (and no other approved copy) sets
  `reference_identified` + `availability: archive` (was `resolved`); it is not searched again (no OpenSERP / Grok
  spend each run), stays on the NARA pull list, and is never planned for download. Each run applies the review
  decisions before the visit scans, so a College Park scan makes it `held_unprocessed` and keeps it so (a
  `resolved` paper-only record used to ignore its scan); the scanner's stated licence replaces the rule's, and a
  stable held record is not rewritten each run. A NARA item whose scans were all refused (off NARA's media paths)
  is an unknown scan count, never 0. `OBSERV bib.paper_only_identified` says when a record becomes one; a run whose
  records all have nothing left to do (skipped) is no longer a `resolve_anomaly`. Known limit: an approval a person
  reverses later keeps the record skipped (its finding stays); the reviewer sets it back by hand. Snapshot
  2026-11-28: no record is paper-only yet.
- **D13** - one search order per kind of citation (cheap/free sources first; each searched once; Grok's own web
  search last and only when nothing was found):
  archival record: record-group lookup -> NARA -> archive.org -> OpenSERP -> Grok;
  book: held in our corpus -> archive.org -> Gutenberg (public domain only) -> OpenSERP -> Grok, then book data
  from Open Library (D13-Q4, free API: ISBN, publisher, date, editions), Amazon only when all else fails
  (D13-Q3: today Amazon runs for every book and stores only the listing link);
  article: archive.org -> OpenSERP -> Grok.
  Fixes on the way: the book path's Gutenberg/OpenSERP searches call an OpenSERP address that does not exist.
  **D13-Q5 editions:** every edition discovered (a held copy, an online copy, Open Library, Amazon) is logged on
  the bibliographic record with where it was found; a citation of the record names the edition when known.
  Extend the schema for it. Most cited works predate ISBNs (1970): a reprint's ISBN belongs to the reprint's
  edition entry, never to the cited edition.
- **D14** - yes: every positive find is checked against its page content.
- **D16 / D27** - one writer at a time per shared record, enforced (record lock); tasks for different books
  may run concurrently. A book already submitted is not run again: a second copy is put on hold for the GUI to
  decide, unless there is a technical reason to re-run it (e.g. an improved LLM). That is a Phase 0 task
  (intake): today Phase 0 rejects the same work under a new title (`duplicate`) and a renamed re-upload
  (`source-renamed`), and re-processes a re-upload under the same slug.
- **D17** - human-submitted and Wikipedia finds are trusted; an OpenSERP find is Grok-validated, then
  human-validated; a Grok find is re-checked by Grok as a separate job, then human-evaluated.
  Built for maps 2026-11-28 (`src/extraction/map_finds`): the curated `external_maps.yaml` (a person's) is
  imported as it is; an OpenSERP find on a trusted host (`external_maps.trusted_hosts`, default Wikipedia and
  Wikimedia, https and subdomains) is imported once Grok's vision relevance and licence checks pass; any other
  OpenSERP find, and every Grok-search find (re-checked by a separate Grok vision request on the image), is
  queued as a `map-find` review item carrying the record it becomes, and is never judged by Grok again. Phase 3
  turns an approved item into its record (step `approved_external_maps`, before the search; one review-queue
  scan per run when map search is on). Approved map finds are not submitted to Phase 0 as documents
  (`fetch_provenance.RECORD_FINDS`). Every map record carries `found_trust` (maps 2.28). Wikipedia trust is
  map-scoped: `trusted_sources` (documents ingested with no review) is unchanged. Until now OpenSERP maps were
  written with Grok's check alone; existing ones carry no `found_trust`. A trusted page whose image is on another
  host goes to a person. Before any Grok request the find must be queueable (the place has an id, the URL fits a
  review item, not queued already). The image Grok looked at is pinned (`image_sha256`): on approval the download
  must match or the map is not imported (said). A record's paths are its own, never the draft's. The review UI
  shows a map item's image (https, no referrer), place, date and what Grok says it shows; approved maps are not
  counted for the Phase 1 batch and are not re-checked as pages (`find_recheck`). A queue write that fails leaves
  the place unsearched (`FindNotStored`). The review page sends a CSP (images over https only, data from its own
  origin), `Referrer-Policy: no-referrer` and `nosniff`. Accepted for now: showing a map's image lets its host see
  the reviewer's IP, and the host could show the reviewer a different image than the pinned one (the import still
  refuses a mismatch). Owner 2026-11-28: fine as is (a VPN if needed). Maps written before 2026-11-28 without
  review are test data: left as they are (owner 2026-11-28).
- **D20** - yes: follow the links on a Grok-verified page.
  Built 2026-11-29 (`src/enrichment/followed_links.py`; owner 2026-11-29: right after Grok verifies the page,
  same-site links only, every kind of find including bibliography copies, sites excluded by config, Grok in
  batches). On a page Grok just verified - an OpenSERP entity page (`openserp_enrichment.find_page`), a page Grok
  suggested for a person (`enrich_biographies`), an online copy of a cited work (`bibliography_resolver`) - the
  links to the same site (`link_policy.link_scope`; not `links.follow.exclude_sites`, default `archives.gov`; at
  most `links.follow.same_domain.max_per_page`, 20) are each put to Grok (check 1, `link_relevancy`: is it about
  the entity / the work?); a yes gets the caller's own page check (check 2) and is queued for a person with
  `followed_from` (the parent page) as provenance. One hop. The links are followed BEFORE the parent is queued,
  so a check still waiting in a batch round leaves the parent unqueued and the next pass (answers cached)
  carries on; an unanswered round goes to the batch poller, which brings the NAT up and relaunches the task. The
  page is read from its kept copy (or the fetched copy cleaned the same way) with the standard library's linear
  HTML parser. On a shared platform or archive.org only the page's own host is followed (their subdomains are
  other sites; `web.archive.org` is excluded by default); followed links are checked against the link check
  first; at most `links.follow.max_per_run` (2000) links a run (said when spent); an error on one link is said and
  never stops the page itself being queued; a followed link whose check cannot run is skipped (the record's own
  finds stand). Every page's checks of one record go in the same batch round. Bibliography: the finds whose page
  is content-checked (archive.org, Gutenberg, OpenSERP copies, Grok's search) are followed; NARA finds are not
  (catalog records, checked on their metadata). Found with it: a person page's relevance check took a queued
  batch request as "not relevant" (now raised: the next round asks again); and (D29 gap) a kept page's links
  were checked against the open blocklists only when the Google key existed - now always.
- **D21** - the OpenSERP scope reduction is REJECTED: OpenSERP stays broad (images, unit histories, web pages,
  documents); Grok is added as a second finder of reference links; every find goes through Grok validation, then
  human review, nothing is added automatically; the landing-page -> document resolution (design doc section 5a)
  is kept because it widens what OpenSERP finds; the review UI is deferred.
- **D28** - keep the 300 s wait.
- **D29** - yes: confirm each open blocklist's licence first.
  Built 2026-11-28 (`src/utils/open_blocklists.py`, tier 1 inside `link_safety.flagged`). Licences checked
  2026-11-28: Phishing.Database (MIT), PhishIndex (MIT, commercial use stated; it repackages PhishTank,
  Destroylist and URLAbuse CC BY 4.0, whose terms apply if flagged domains are ever published) and HaGeZi TIF
  medium (GPL-3.0: obligations only on redistribution; checked internally, copies private) are used, with the
  Public Suffix List (MPL-2.0); PhishTank directly is dropped (terms not confirmed) and abuse.ch URLhaus is
  dropped (free only for not-for-profit use). Phase 3 step `link_lists` downloads each at most once a day into
  `link-lists/` (the bytes as served, with URL, licence, fetch time, sha256, entry count; 30 days kept); a
  download that fails, is truncated, or changes size by more than half keeps the last copy (said). The index
  (1.03 M domains; 19.7 MB file; 9.8 MB in memory, 2 s to load once per process, 14 us a lookup) is rebuilt only
  when a list's content changed, written under its own sha256-named file that the manifest (written last) names,
  and verified on load (sha256, order); threads wait for the first load rather than go unchecked. A listed domain covers its
  subdomains; a listed entry that is a public suffix (`netlify.app`, `co.uk`, one EC2 host) matches only that
  host; above a URL shortener's or shared platform's root nothing matches; the sites the project relies on are
  never flagged by a list (`link_safety.list_exclusions` adds more). A hit is flagged like a Google hit, naming
  the lists and the list copies (provenance), but holds only while a list still names it (the record is kept
  30 days, Google's 10 years) and is alerted once per listed domain a day; the alert says how to clear a whole
  domain (`list_exclusions`). Google is asked only about the rest, and not at all until its key exists (no cache
  reads either). An operator-allowed URL on a listed domain is not sent to Google. A list not refreshed for 3
  days, a missing or invalid index, and failed downloads are said. The Phishing.Database exact-URL list (66 MB)
  is not used. Open: `link-lists/` is writable by the pipeline roles (the index is verified against the
  manifest, but both are written by the same roles).
- **D37 (owner 2026-11-29) - documents behind finds, exact matches, outages:**
  - D37-1 (D21 section 5a, all find kinds): a found page that leads to a document is resolved to it, without
    Grok: site-specific (archive.org item metadata, Gutenberg ebook files), then the page's metadata
    (`citation_pdf_url`, `<link rel="alternate" type="application/pdf">`), then `.pdf`/`.epub` links on the
    page, then the URL itself; the document is checked reachable (one SSRF-safe request, headers only) and
    attached to the find (`document`: URL, format, size, how found, when checked) beside the page. A page with
    no reachable document is still a find. D20 does not follow the link that is the page's document.
    BUILT 2026-11-29: `src/enrichment/document_link.py` (OpenSERP finds via `process_positive_url`, bibliography
    finds via `_queue_with_details`; NARA finds excluded: their scans are the document); the review page shows it.
  - D37-2 exact match: a NARA (with scans), archive.org or Gutenberg candidate whose title is the citation's
    (case, punctuation and a leading article ignored; a citation giving only the main title matches the
    source's title before the colon), with the cited author's surname in its creator when an author is cited,
    the cited year when one is cited, and (NARA) the cited record group or series when one is cited, needs no
    Grok check and no human review. A close match keeps the Grok checks and human review.
  - D37-3 once we have the book (an exact match downloaded, an approved copy, a held copy) no other source is
    searched for it. A close match waiting for review is not "having it". Edition lookups (D13-Q4/Q5) are
    metadata, not a search for a copy.
    D37-2/3 BUILT 2026-11-29: `src/enrichment/exact_match.py` (the rule; one scope per citation, the first exact
    candidate wins); archive.org (downloadable items only) and Gutenberg candidates now carry creator and year
    (`search_*_records`, caches v2); a NARA hit with scans and the cited record group; `_search_in_order` stops at
    the first exact match and resolves the record (`source_metadata.findings`: `verified_by: exact_match`, the
    matched fields, when; a NARA one its scans). Gutendex gives no publication year, so a Gutenberg copy of a
    citation that gives a year is a close match (Grok and a person); a NARA record has no author, so a cited
    author makes it close too. Two guards from review (2026-11-29): a title alone is never exact (an author, year
    or record group must be cited and match; the title needs 4+ letters), and a NARA record needs its record
    group known (the record's, or the deterministic lookup's). An exact NARA match is not checked by Grok
    vision either (its finding has no `vision_check` verdict). Owner 2026-11-29: archive.org exact matches are NOT limited to trusted collections
    (any uploader's item qualifies; the corroborating author/year rule and `verified_by: exact_match` stand).
  - D37-4 an exact match is downloaded automatically and its original stored with provenance. It is ingested
    automatically when it is 25 pages or fewer, or for a text format about the same amount of text (12,500
    words / 75,000 characters); anything larger is held for the operator's approval. Most NARA items are not
    digitized: those stay paper-only finds (D11, the pull list).
  - D37-5 when NARA, archive.org or Gutenberg does not answer, the book is queued again for Phase 3 after
    24 h, with no retry limit (Gutenberg has been down a week, 503 on 2026-11-29, and is expected back); a
    service down for 3 days alerts (once a day). Only the citations still not found are searched again.
    BUILT 2026-11-29: `service_outage.this_run`, cause `source_outage` in `pending_queue` (this book only,
    never held), `src/utils/source_outages.py` (`source_outage#<service>` rows, the 3-day alert), the wrapper
    defers the finished book's row (`ecs_entrypoint._wait_for_sources`). A source is down for a run when it
    failed twice in a row at the run's end or never answered (one bad query among answers is not an outage);
    NARA without its API key is configuration, not an outage (not retried for; the wrapper alerts that the key
    did not load). A book's attempts start again on each such deferral; a book held for review is not re-run
    for its sources. The task role writes the `source_outage#` rows (residual: a compromised task could forge
    or silence them, as it can other api-cache rows).
  - D37-4 BUILT 2026-11-29: `src/enrichment/exact_download.py`, Phase 3 step `exact_downloads` after
    `bibliography_resolve`. The original is kept at `source/exact/<source>/<BibliographyID>/<sha256>.<ext>` with
    `provenance.json` (URL, redirect, time, sha256, bytes, the exact match); archive.org: the item's public EPUB
    else PDF; Gutenberg: its EPUB; NARA: the page scans built into one PDF (more than 25 scans: held without
    downloading). Every hop https, on the source's own hosts, SSRF-checked, at most 500 MB; the bytes must be a
    PDF / an EPUB; the size is measured in a child process (PDF pages, EPUB characters). 25 pages / 75,000
    characters or fewer: copied to `contentrepository/org-exact-downloads/<slug>.<ext>` (a source segment: each file is its own book by its
    stem; normal intake and malware scan) and the record holds it (`download_path`, D7: no other source is searched). Larger: `download_status:
    gated` and a `download-approval` item on the URL review page; approving copies the kept original to the same
    intake key. Names (owner 2026-11-29: an upload's file name often says nothing): the slug is
    `<Title>_<Surname>_<Year>_<source id>` from the citation, e.g. `The_Battle_of_the_Bulge_Cole_1965_ia-x2`,
    and the approval item names it. An outage leaves the record to the next run (D37-5); a refused file is
    `download_status: error` with the reason, is not downloaded again, and alerts once a run. Limits from review:
    hosts are the source's own (not web.archive.org; NARA's S3 bucket path only; port 443), 10 minutes and 500 MB
    a file (a NARA scan 50 MB, JPEG/PNG/TIFF/PDF by its bytes), 20 downloads a run, the measuring child has no
    credentials and limited memory/CPU, an EPUB's mimetype is never inflated beyond 64 bytes.
    Also: a record with no file to take (most NARA records are not digitized; a borrow-only item) is
    `download_status: skipped`, looked at again after 90 days, with no alert; a source that did not answer is
    asked again after 12 h; a copy the record already holds (D7) is never replaced; a replaced exact match starts
    again; an S3 or other error in one record is said (`exact_download.failed`) and does not stop the others; the
    intake name ends in 6 hex of the source URL's hash (long ids are cut, so names cannot collide). Open: what
    Phase 0 does with the intake file after conversion (the record keeps `download_path` to it; the kept
    original under `source/exact/` stays either way) - check on the first real run.
- **D30-D36** - after the rest of the fixes.
- **Waiting items** - keep waiting until Phase 3 is fully QA'd.

## Answered 2026-11-25, second round

- **D12** - add a separate `record_group` number field; `archive_reference_number` keeps the full reference (the
  entry/box/file a microfiche pull needs).
- **D13-Q2** - books and articles keep searching after the first copy: links to several copies are fine; each
  copy's edition is reviewed and the JSON record points to each copy and its edition (new schema field, with
  D13-Q5).
- **D15** - the record-group lookup moves out of the code (`bibliography_resolver._RG_LOOKUP`, 49 patterns) into a
  config file (`config/nara_record_groups.yaml`), built from NARA's Record Group Explorer
  (https://www.archives.gov/findingaid/record-group-explorer), with each group's holding location (this replaces
  the per-group address table question).
- **D18** - store the links between chapters of the same HyperWar volume (e.g. "see page 329").
  DROPPED FOR NOW (owner 2026-11-29). Measured on S3 2026-11-29 (one book, USA-E-XChannel, 21 chapters, from a
  PDF): no hyperlinks at all; the stale local HTML copies' same-volume links were all footnote jumps within a
  page. The real case is plain-text pointers ("See below, pp. 112-14", "see Chapter IV": 11 + 40 in that book),
  for any source type; if revived, store them as JSON links between ULIDs (citing Sub-eventID -> target
  EventID / Sub-eventID, found through the paragraphs' page numbers), the page text kept as evidence.
- **D19** - one link step: read each chapter's links once and route each to its handler (removes the duplicated
  reading in `link_asset_review` + `intra_corpus_links`; same behaviour). Deferred with D18 (owner 2026-11-29):
  neither step has work on the current data (the one book has no links).
- **D22** - multiple OpenSERP workers: wire up the SQS path (`phase3_enqueue_openserp.py`, `openserp_worker.py`,
  the autoscaler). BUILT 2026-11-29 (owner: OpenSERP finds are validated by Grok as a batch job, Grok-sourced links
  need no Grok check, both go to the one review queue a person validates; the queue is picked up when it is empty,
  by the autoscaler on its cron, option 1):
  1. A batch Phase 3 run (`openserp.workers_enabled`, default false, true in `config.yaml.example`) sends one SQS
     message per entity carrying the searches that entity's OpenSERP steps will send
     (`src/enrichment/openserp_plan.py`, built from the same query builders and gates; a test pins the plan to what
     each `enrich_one_*` sends); an entity whose every answer is already cached is not sent. It records the fill in
     `openserp_drain#<book>` (filling -> draining; the book on the `openserp_drain_active` list), skips its five
     OpenSERP entity steps and hands off (exit 75, `pending_drain`: attempt given back, lock and NAT lease freed).
  2. The workers only search: each answer lands in the search cache (`openserp_search_v1`/`openserp_image_v1`, 14 days).
     No Grok key, no S3, no record written, no paging cursor moved; their own task role (`OpenSerpWorkerTaskRole`:
     the queue, the search-answer and fetch-provenance keys, the alert topic). The worker switches its config to the
     shared table itself (`config.enable_aws_mode`), and the searches and limits it accepts are the deployment's own.
     All searches failing with OpenSERP down defers the message; with OpenSERP up Phase 3 sends them itself.
  3. The autoscaler (EventBridge, every few minutes) reads the active list (no table scan), claims a fill drained
     once the queue (visible + in flight + delayed) has been empty for 10 minutes (a conditional update: once), then
     invokes the trigger (`openserp-drained`) to launch that book. Until then the trigger does not relaunch the book
     (`_phase3_waits_for_workers`).
  4. The relaunched run's OpenSERP steps read every planned search from the cache; Grok judges the results in the
     batched rounds; finds go to the review queue (and D20 follows). The run's clean end closes the fill (done); a
     drained fill serves the resumed run and its batch rounds for up to 3 days.
  5. A fill whose queue got no shorter for 6 h alerts once a day (phase2-complete topic: email + Slack, at most 3
     books a tick) and stops holding the book: its next launch sends the searches itself. A long fill that keeps
     draining is never stale. A fill whose send failed is closed at once (alert).
  Found while building it: since #708 (2026-11-03) `recorded_fetch` refused every OpenSERP search on AWS (the
  OpenSERP task's private IP, and the worker's `localhost` sidecar, failed the SSRF host gate). Fixed: an
  `internal=True` fetch (only the three OpenSERP callers, URL from config/env) accepts loopback/private hosts; the
  cloud metadata and other link-local addresses stay refused.
  The plan lists every query, where the enrichment stops at an entity's caps: a worker may send a few searches
  Phase 3 would not have needed (self-hosted OpenSERP, no paid request). The record lock (D16) is not needed: the
  workers write no record.
- **D25** - the NOAA key goes into the existing Secrets Manager secret (read from there on AWS, from `.env`
  locally). BUILT 2026-11-30: like the NARA and Safe Browsing keys, a plain-string secret
  `<env>-wwii-pipeline/noaa-api-key` (`NOAA_SECRET_ID` overrides) is loaded by `ecs_entrypoint._load_secrets`
  (one helper, `_load_optional_secret`, for all three) into `NOAA_API_KEY`, which `config.py` maps to
  `api.noaa_api_token` (locally `NOAA_API_KEY` from `.env`, exported into the shell). A miss is a Phase 3
  warning (`noaa.key_unavailable`, naming the secret and the permission), never a stop; without a key the step
  logs `phase3.noaa_skipped`. The key stays needed after D25-N as the fallback outside the pinned GHCN copy.
  **To do (owner, AWS write): create the secret** (AWS_DEPLOYMENT.md, step 1). The
  task role already reads `<env>-wwii-*` secrets.
- **D25-N (owner 2026-11-27)** - observed weather comes from a pinned copy of NOAA's GHCN-Daily in our own
  S3, not from the NOAA API per mention. Read NOAA Open Data (`s3://noaa-ghcn-pds`, Parquet by year and
  element; 1944 for the whole world is 44 MB) and copy it with the station and inventory tables to
  `s3://<bucket>/reference/noaa-ghcnd/<GHCND version>/`. The version is part of every value's provenance.
  Look up with DuckDB/pyarrow against our copy. No maximum distance: use the closest station that recorded
  the element in that year, and publish its name, distance and direction (compass heading from the place
  to the station, degrees and a 16-point name, e.g. 52 deg NE; owner 2026-11-27); the reader judges validity (other
  narrative data may support it). The NOAA API stays as a fallback outside the copy. Not DynamoDB (a
  $20-60 load for no gain; lookups are batched at enrichment). **BUILT 2026-11-30**
  (`src/enrichment/ghcnd.py`, `scripts/pin_ghcnd.py`; weather schema 2.26). The copy is the by-year `csv.gz`
  files (1940-1945 by default), parsed with the standard library: Parquet needs DuckDB/pyarrow, which the
  project does not install. Phase 3 streams each pinned year once, keeps the rows for the dates the weather
  files need, and takes each element from the closest station that recorded it. `noaa_observed` carries
  `ghcnd_version`, `pinned_key`, the nearest station's name, distance and direction, and `element_stations`
  (station, distance and direction for every element). Records an earlier API run (or an older GHCND version) stamped are redone for pinned
  years; years not pinned still use the API when a key exists. A day with no station data is not stamped.
  The pipeline roles cannot write `reference/noaa-ghcnd/*` (IAM deny). **To do (owner, AWS write):**
  `AWS_PROFILE=wwii S3_BUCKET=<bucket> python3 scripts/pin_ghcnd.py --apply` (dry run without `--apply`;
  about 0.5 GB of server-side copy, no download). Probe 2026-11-27: PHL works (about a
  4-day lag), DC on 1 Dec 1944 has two stations, Europe 1943-45 has 1,589 stations (661 with temperature;
  `tmp/noaa_europe_stations_1943_1945.csv`). Today's `find_nearest_station` picked Beltsville, MD over two
  DC stations: replaced by the distance-ranked choice.
- **D26** - "Mark complete" in the Dedup Review UI no longer starts a whole-corpus Phase 3 run:
  D26-1 a book the dedup block stops is put on the Phase 3 queue, held with a new reason `dedup_review` (today it
  is not queued at all); D26-2 "Mark complete" releases the held books, each runs as its own named Phase 3 run
  through the normal queue (per-book provenance, validation and failure handling; shared records are enriched once,
  by whichever book runs first); D26-3 a merge repoints the per-book manifests (the merged-away file replaced by the
  survivor in every manifest that listed it): today a book's Phase 3 downloads only the files its manifest lists,
  so after a cross-book merge the other book would miss the surviving record.
  **BUILT 2026-11-30.** D26-1 `ecs_entrypoint._hold_book_for_dedup_review` (serial mode, dedup holds the book)
  writes the queue row held with cause `dedup_review` (`pending_queue.hold_for_review`; it is not reminded daily,
  the dedup alert and the UI carry it). D26-2 `trigger_handler._release_dedup_review_books` resumes every
  `dedup_review` row on the dedup-complete message and launches what can run; the others start as each finishes
  (`enrich-next`). The unscoped Phase 3 launch, the "stop running Phase 2 tasks" step and the dedup-gate Lambda's
  corpus fan-out are removed. D26-3 the merge sites (`src/dedup/merge`, the Review UI's generic merge) note
  (old file, survivor) and `book_manifest.flush_moves` applies them with one scan of the table at the end of the
  dedup step / each Review merge. Bibliography is not repointed: Phase 3 downloads it in full, so its manifest is not
  read. Multi-doc mode (built, off) is not changed here: its held documents are released by its own human gate.
  Release needs `dedup/review_status.json` `complete` (a message alone releases nothing). A book that also failed the
  provenance gate is not held (Mark complete must not release it). **Not covered (follow-ups):** the manual
  `scripts/merge_dates.py` / `merge_equipment.py` and `reclassify_military_units` (a place becomes a people group)
  do not repoint manifests; the Review UI's undo restores files but not manifest entries; a released book's Phase 3
  can now overlap another book's Phase 2/dedup (D27's per-record lock is the answer). A failed repoint names the pairs
  and `scripts/repoint_manifest.py` applies one.

- **D3 rules (owner 2026-11-25):** R1 a transliteration match merges automatically (and the variant becomes an
  alias) only with the full name matching and no conflicting fact; a surname-only match or a conflict goes to the
  UI. R2 an exact match against another record's aliases is exact; aliases grow only through an allowed merge.
- **D27 + concurrency (owner 2026-11-25):** after D26, build the per-record write lock, then switch on per-book
  concurrency (built, off) and test it with two books that share people.
  **Record lock BUILT 2026-12-01** (`src/utils/shared_record_upload`, `record_lock`, `record_merge`; wired in
  `ecs_entrypoint._upload_file`, used by the final sync and the background sync). A shared record (`output/` people,
  people_groups, places, equipment, bibliography records and each directory's `index.json`) is uploaded under a
  `reclock#<key>` row in the api-cache table (conditional put, expires by itself after 60 s, 30 s wait, 2 s in the
  SIGTERM sync; a row claiming to expire more than 120 s ahead is taken over). The upload is conditional on the ETag
  it read (`If-Match`; `If-None-Match` for a new record), so a lock that expired mid-write or a writer that takes no
  lock is caught and the merge redone (3 tries). If the stored copy still has the ETag this task downloaded or
  uploaded it is a plain upload; otherwise a THREE-WAY merge of the stored copy, the base (this task's copy as of its
  last download or upload, kept in `WORKDIR/.bases`) and this task's file: a field only one side changed takes that
  side's value (a stale copy never reverts the other task), objects and lists merge inside (mentions by the one mention
  identity, objects by their own id else content, strings as sets), a field both changed differently is ours and
  reported (`record_lock.conflict`), a removal holds unless the other task changed the item. Two records with
  different primary ids on one file name are not merged (error alert, the local one replaces the stored one; S3
  versioning restores it). A lock timeout alerts, does not stop the other records or directories, and the final sync
  stops the phase after its other steps; the background sync retries at the next pass. The pipeline's Lambda role
  cannot write `reclock#*` rows (IAM deny). Not covered: the Dedup Review UI Lambda's merges (`storage.write_json`),
  the merged-away deletes, `maps` / `supplemental`.
  **Still to do, needs the owner:** switch on `concurrency.multi_doc` / `EnableConcurrency` (a deploy and config
  change), then run two books that share people on dev and check every shared record holds both books' mentions.
  `tests/test_shared_record_upload.py` runs that case against moto (six simultaneous writers lose nothing).

Nothing else is open for Phase 3: D1 is parked until D2 is built; D30-D36 wait until the rest of the fixes are done.

## Open (the original questions, with owner comments)

### Data and schema
- **D4** - The database loader never deletes a removed record: rebuild into a fresh schema and swap, or
  mark the rows each load touched and delete the rest?

> Which database?  DynamoDB should only be used for queues.  This has been decided previously.

- **D5** - Old ids on the site and API: a merged-away id redirects to the record it was merged into,
  shows as an alias, or returns "gone"?

> You can leave a placeholder to redirect.

- **D6** - Hand-run merge scripts: keep or delete the five archived ones; may the active ones run on S3
  or only on local files?

> S3 is critical.  

- **D7** - Several sources per document (held PDF, NARA copy, archive.org): a `sources` list per
  bibliography record, and the rule for which source wins.

> held document beats other sources.  We may want to update the bibliographical to allow for noting documents with issues (missing pages, illegible copy, etc..) so we can compare documents from other sites.

- **D8** - Unit facts Grok gives from model memory (no source): keep them flagged unsourced, or drop
  them?

> I assume 'unit' = 'people_groups', unsourced records should be kept, however in the past we discussed the idea of a rated source.  Primary, secondary with footnotes, secondary without footnotes, unsourced data.  The data grok outputs, if unsourced, should be treated that way.  If Grok has sourced it, then we should follow up grab that link and evaluate it.  Prompts should be engineered for this outcome.

- **D9** - Facts from a URL that cannot be cited: drop them, or keep them flagged?

> I'd add 6th category to D8, unavailable.

### Bibliography and NARA
- **D10** - Copyright rule: move the cutoff year with the current year; fix the off-by-one in "death +
  70 years". Confirm the rule before the change.

No, you don't have to confirm 

- **D11** - A NARA catalog entry with no scanned pages: still "resolved", or a new status
  (`reference_identified`)?

> Yes, it may need human intervention

- **D12** - Store `archive_reference_number` as the bare record-group number? (Changes stored data.)

> We will use that to physically retrieve data from NARA microfiche.  How would it change anything? 

- **D13** - Search order record group -> NARA -> archive.org -> Gutenberg -> OpenSERP -> Grok (your
  order; more OpenSERP and Grok calls).

> This seems NARA focused.  Gutenberg will certainly not have it.  why would Openserp and Grok be repeated?

- **D14** - Check every positive find against the page content (one more page fetch + one Grok call per
  find)?

Yes.

- **D15** - NARA holding address per record group: a table only you can supply, or leave it empty?

> I don't understand this.  I've provided a record group index, you can search against likely criteria.

- **D16** - A Phase 3 run launched by hand while another holds the lock: wait, refuse, or take over?

> Wait, but concurrent would be better.

### Links and maps
- **D17** - Map URLs through human review: what a map review item contains; which map hosts are trusted.

> Anything human submitted it trusted, wikipedia is trusted.  Anything found via OpenSerp should be Grok validated, then human validated.  Anything found throug grok should be resubmitted to grok as a separate job, then human evaluated.

- **D18** - Store the links between pages of the same volume (today only counted)?

>  yes, I think, but I thought we stopped breaking into individual pages?

- **D19** - Merge the two document-link steps into one?

> I don't understand this.

- **D20** - Follow the links on a Grok-verified page? (New feature; two Grok checks per link.)

> yes.

- **D21** - The OpenSERP scope reduction design (`docs/current/design/OPENSERP_SCOPE_REDUCTION.md`).

See comments in the doc. 

### Wire up or retire
- **D22** - The SQS OpenSERP path (nothing calls it). BUILT 2026-11-29: see Decided.

> OpenSerp finds a Document, webpage image, it submits it to a queue for grok validation (then human validation)

- **D23** - The `map_features` step (no Phase 3 step).

> I'm assuming this is the submot to grok vision step.


  **DECIDED 2026-12-01 (owner): links plus geometry; implement it.** Grok vision output on a map is linked to
  people_groups, places and dates, and the map's interior is kept as geometry (GeoJSON, `map_features` schema:
  points, lines, areas anchored on named places). This overrides the 2026-11-17 decision D1 (appearance links only,
  no placement model). Build plan (owner agreed 2026-12-01, with: re-read every existing map on dev):
  (1) schemas, `map_mentions` on places / people_groups / dates, `features_provenance` on maps, map_features 2.25;
  (2) `src/extraction/map_features`: for each relevant, legible map without `features_provenance`, Grok
  vision (a legend call, then 1 call for a small image or a 2x2 tile grid for a large one, through the batch
  queue), merge to GeoJSON, find-or-create places / units / dates through `entity_writers`, add `map_mentions`,
  write `output/map_features/<MapID>.json`; (3) a coordinate pass after `_geocode_late_places` that builds points
  and lines from the geocoded places. Places a map shows are geocoded by the normal cascade; a feature whose place
  has no coordinates keeps a null geometry (D33 covers the misses). **BUILT 2026-12-01** (all three; see
  `docs/current/features/maps/MAP_FEATURES_SCHEMA.md` for what a map links, with the 502 PIR at Bastogne example).
  Owner 2026-12-01: every entity a map names is found or created and updated (a new unit or date is created, an
  existing one gets the mention); a unit's movement is recorded on each place along it, in order. **Not run:** the
  dev re-read of every map (vision spend) waits for the owner's go.

- **D24** - `supplemental_info_pipeline` (nothing calls it).

> Not sure what this is, 

  **DECIDED 2026-12-01 (owner): delete it.** Done: `supplemental_info_pipeline`, its tests (the URL-validator tests moved to `tests/unit/test_validate_supplemental_urls.py`) and the archived script are removed (Phase 2's `supplemental` extraction does the job).

- **D25** - NOAA weather: supply a token, or retire the step?

> .env now has NOAA_API_KEY

### Pipeline and runs
- **D26** - The "dedup complete" event starts Phase 3 for every book with no book named: should it re-run
  paid steps over the whole corpus?

> How could this happen if everything is being validated?

- **D27** - Two tasks overwriting the same shared records: conditional S3 writes, or one writer at a time?

One at a time, enforced

- **D28** - How long Phase 3 waits for the bibliography merge (300 s today)?

> leave that value.

- **D29** - Tiered link-safety check: confirm each open blocklist's licence first.

> Yes

### Spend or access approvals

> let address this after working therought the rest of fixes.

- **D30** - The Group 0 baseline run, then a test run per group (Grok spend).
- **D31** - Turn on Grok batching for Phase 3 after a validation run (changes spend; adds per-request
  identity checks).
- **D32** - Re-run equipment vision under the "any photograph of the model" rule (Grok spend).
- **D33** - Geocode miss-recovery: native-name retry, OpenSERP rescue, photo GPS (spend).
- **D34** - Re-check the 5,621 older cached Grok answers (reads the xAI key; retrieval is free).
- **D35** - Spot-loss and failover tests on dev (deploy + spend).
- **D36** - A GitHub OIDC role for deploy-on-merge.

## Waiting on other work

> continue to wait until Phase 3 has been fully QA'd

- The Group 6 place-hierarchy items (incl. Pacific -> Asia): wait on the Phase 2 Wikidata fix (Track P,
  "Places: the hierarchy from the Phase 2 Wikipedia/Grokipedia lookup is guessed").
- All UI work: deferred to the end (owner 2026-11-24).

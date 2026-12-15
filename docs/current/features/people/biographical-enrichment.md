# Biographical Enrichment (Phase 2)

**Status:** Production Ready. Moved from Phase 3 to Phase 2.  
**Last Updated:** 2026-11-17

---

## Overview

Enriches person biographies by searching external sources (Grokipedia, Wikipedia),
capturing the person's **portrait photo**, sourcing **authoritative award citations**,
following references, and validating source URLs.

**Where it runs.** Phase 2, inside the people extractor: `people._enrich_person_phase2` and
`people._enrich_person_batch_apply` call `enrich_biographies.enrich_person_from_sources`, which
enriches the person dict in place before the extractor saves it (no file I/O of its own). Phase 3
no longer enriches people from Grokipedia/Wikipedia (see the note above
`enrich_groups_data` in `phase3_enrich_data.py`); it only runs the OpenSERP people pass (step 5/6),
which prefers the portrait captured here. The file-based `enrich_all_people` /
`enrich_person_biography` flow (the numbered pipeline below) is kept for the module CLI and tests:

```bash
python3 -m src.extraction.enrich_biographies --max-people 10 [--no-references]
```

---

## Pipeline

For each person (the file-based flow below; the Phase-2 path runs steps 1-8 on the in-memory record and leaves 9-10 to the extractor):

1. **Search Grokipedia** — HTTP GET `https://grokipedia.com/search?q={name}`, extract page text
2. **Search Wikipedia** — Wikipedia API (`prop=extracts|pageimages`, `piprop=original`), extract intro section **and the lead portrait**
3. **Capture portrait photo** — when a relevant page has a lead image, record its URL + license AND **download the photo itself**, preserving the bytes to storage (local/S3) under `person_photos/<person>/<hash>.<ext>` (see [Photo capture](#portrait-photo-capture))
4. **Grok AI extraction** — Submit source text to Grok, get structured JSON (birth/death, ranks, units, awards, education, family, source_urls)
5. **Merge** — Add new data to `biographical_profile` (simple fields only if empty, lists deduplicated)
6. **Follow references** — Up to 3 referenced entities searched via the same Grokipedia→Wikipedia strategy
7. **Validate source URLs** — Fetch each URL Grok returned, submit page content to Grok to verify relevance
8. **Source authoritative award citations** — for people in an award context whose nationality/serving-country is indicated (see [Award citations](#authoritative-award-citations))
9. **Pydantic validation** — Validate against the Person model before saving
10. **Save** — Update person JSON file in-place

---

## Portrait photo capture

When a Wikipedia biography page is found and judged military-relevant, the lead
image is captured as a **retained source record** (same principle as award pages):

- The image **URL** and **license** (via the Commons `imageinfo` API) are recorded.
- The **photo bytes** are downloaded (polite browser headers) and preserved to the
  configured storage backend under `person_photos/<person-slug>/<sha256-16>.<ext>`
  (`.jpg/.png/.gif/.webp/.svg` by content type). Idempotent; fail-safe (a
  download/preserve failure never affects text enrichment).
- `get_wikipedia_image(name)` returns `{url, license, preserved_path}`. The OpenSERP
  people pass prefers this portrait and only search-engine-image-searches as a fallback.

Code: `_store_wikipedia_image()` / `_preserve_person_photo()` in
`src/extraction/enrich_biographies.py`; preservation via
`src/enrichment/award_source_pages.preserve_page(prefix="person_photos")`.

---

## Authoritative award citations

For a person **in an award context** whose **nationality OR serving country is
indicated**, verbatim citation text + provenance are sourced from authoritative
direct sources (not search engines). Opt-in via `AWARD_CITATIONS_ENABLED=true`.

- **Registry-driven:** `config/award_sources.yaml` maps each country to its
  source(s); only `enabled` sources with an implemented adapter run.
- **Routing by awarding power, confined to indicated countries:** each award routes
  to the record system of the power that issued it (e.g. an Iron Cross → German
  sources) — **only when the person indicates that country** (citizenship or
  `nationality_served`); never broadened by award name alone.
- **Polite + preserved:** every fetch honors a per-host crawl-delay, is cached, and
  the fetched page is preserved as a source record (`award_sources/<id>/...`).
- **Translation:** non-English citations are translated to English; the verbatim
  original + language are kept (`citation_text_original`, `citation_language`).
- **Attempts + errors:** each source attempt is recorded on the award
  (`sourcing_attempts`: source/outcome/error-with-URL/date); errored attempts are
  persisted durably (`award_sourcing_errors/...`, `status=needs_retry`) for later
  retry / UI intervention.
- **WWII-only + recipient match:** citations are accepted only when the recipient
  matches and the citation is WWII-era (non-WWII same-name recipients are excluded).

Enabled live sources today: US (Hall of Valor), UK (London Gazette, Victoria Cross
Online), France (Ordre de la Libération), Canada (DHH), Italy (Quirinale), USSR
(Podvig Naroda). Many other countries are registered as name-rolls / offline
placeholders (`enabled: false`) with "where to search" archival pointers. See
[Award Sourcing](../../dataquality/AWARD_SOURCING.md).

Code: `_source_award_citations()` (enrich_biographies) → `award_registry` selector →
`enrich_person_awards()` (award_sources). Schema version 2.5.

---

## URL Validation

When Grok returns `source_urls` in its extraction response:

1. **Fetch** — HTTP GET each URL (15s timeout)
2. **Verify** — Submit first 3000 chars of page content to Grok: "Is this page about {person_name}? Does it contain relevant biographical/military data?"
3. **Store** — Validated URLs added to `biography_sources` with confidence 0.9
4. **Discard** — Broken URLs (non-200) and irrelevant pages are dropped

Up to 5 URLs validated per person.

---

## Merging Logic

Owner 2026-12-15: "We should capture all data in Grokipedia and Wikipedia. If there are
disagreements, we leave that to the user ... DO NOT RESOLVE CONFLICTS, simply record the data"
(`src/extraction/biography_sources.py`).

**Every source is recorded.** Each source that answers has one `biography_sources` entry (asked
again: the entry for the same source and page is replaced):
```json
{
  "source": "Wikipedia",
  "page": "https://en.wikipedia.org/w/index.php?title=Albert_Speer&oldid=1389607229",
  "confidence": 0.9,
  "confidence_basis": "exact title match; military-relevant extract",
  "fields_sourced": ["birth_date", "birth_place", "death_date", "group_affiliations"],
  "fields_set": ["birth_place", "group_affiliations"],
  "values": {"birth_date": "1905-03-19", "...": "the source's whole answer"},
  "differs_from": {"birth_date": "Grokipedia", "death_date": "Grokipedia"}
}
```
`values` holds only the fields the prompt asks for (Grok's JSON comes from untrusted page text);
`fields_set` are the top-level fields this source was first to set; `differs_from` names, per
field, the source whose first-recorded top-level value this one disagrees with (`record` = the
book's own text or a record from before `fields_set`). A date and its year are not a difference.

**Top-level fields** keep the first value recorded (never overwritten): simple fields
(`BIO_SIMPLE_FIELDS`) are filled when empty; list fields (`ranks`, `units_served`, `education`,
`military_awards`, `aliases`) are the union; family adds a missing spouse and new children.

**Group affiliations** a source states (party, armed service, government body, paramilitary,
organisation; `prompts/biography.yaml`) are added only with the source's own sentence (`evidence`),
the `source` and its `source_page`, and are merged with `people._merge_group_affiliations`. When
people are linked to groups, an affiliation finds its group under its name, native name or an
abbreviation; a stated one with no group creates a provisional one (`_create_provisional_group`,
the unit path's creator; group type from `group_kind`, the sentence and page in its description,
the other names as aliases). A title-implied membership never creates a group.

**Each source is asked on its own** (`biographical_profile.biography_lookups`: per source
`asked_at`, `result` found / not_found / failed, `page`). A source that answered is not asked again;
a miss is asked again after `enrichment.re_search_after_days` (`enrichment_gate.should_re_search`);
a failure (outage) next run, and it never stamps `not_found`. A record from before per-source
lookups counts a source listed in `biography_sources` as answered, so a person found by one source
is asked of the other (Andrew B. Cunningham).

**Text read.** Wikipedia is fetched as the whole article (not the lead section; cached as
`wikipedia_article`, up to 200,000 characters); the extraction reads the first
`enrichment.biography_text_chars` (default 30,000) of each source.

**Award citations** run for every person with an award after the lookups, whatever they found.

---

## Error Handling

- **HTTP failures** — Returns None, continues with next source
- **403 Forbidden** — Logged at warning level, no retry, continues
- **Grok extraction failures** — 2 retries (first uses cache, retry bypasses cache)
- **URL validation failures** — Broken/irrelevant URLs silently discarded
- **File errors** — Logged at error level, continues with next person
- **Pydantic validation failure** — Logged, save skipped

---

## Performance

Per person: ~2-7 API calls (1-2 HTTP searches, 1-2 Grok extractions, 0-3 reference searches, 0-5 URL validations). All Grok responses cached via diskcache. ~5-10 seconds per person.

---

## Code Reference

**Pipeline entry point:** `people._enrich_person_phase2` → `enrich_biographies.enrich_person_from_sources()`  
**CLI/test entry point:** `enrich_biographies.enrich_all_people()` (not called by `phase3_enrich_data.py`)  
**Core module:** `src/extraction/enrich_biographies.py`

Key functions:
- `search_grokipedia()` / `search_wikipedia()` — Source search
- `extract_biographical_data()` — Grok AI structured extraction
- `search_references()` — Follow referenced entities
- `validate_source_urls()` — Fetch + Grok relevance check
- `enrich_person_biography()` — Orchestrates full enrichment for one person

---

## Related

- [People Extraction](README.md)
- [Deduplication](deduplication.md)
- [Workflow Diagrams](../../core/WORKFLOW_DIAGRAMS.md) — Phase 3 diagram
- [Error Handling (archived 2026-03 spec)](../../../archive/contextmanagement/Specs/error_handling.md)

---

## Title-implied civilian group memberships (date-unverified until validated)

A civilian title implies (often multiple, concurrent) group memberships —
"Representative John Smith from NJ, a Republican" → **House of Representatives + New
Jersey + Republican Party**. These are derived in `enrich_person_from_sources` (Phase 2) from the person's
title/aliases (`_derive_and_validate_title_memberships`) into `biographical_profile.group_affiliations` (schema v2.6).

**Correctness guard — honorifics are point-in-time.** A later honorific does NOT prove
the person held that role in the source's timeframe. Every title-derived membership is
therefore **born `implied_from_title=true`, `date_verified=false`, `as_of_source_date=
<source year>`** and is **never asserted as fact** until confirmed.

**Deliberate temporal validation.** Opt-in via `TITLE_MEMBERSHIP_VALIDATE=true`: for
each unverified membership, Grok is asked *"was <person> a member of <group> in
<source year>?"* — YES flips `date_verified=true`; NO/UNKNOWN leaves it false (not
asserted). See `src/extraction/title_memberships.py`.

**Dedup impact.** Shared civilian memberships are **weak** corroborators, size-scaled
(a shared state/party is near-noise; a shared chamber is weak), and a **date-unverified
membership is discounted hard** (`_shared_group_affiliation`) — it never acts as strong
same-person evidence until temporally validated.

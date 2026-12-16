# Feature Documentation

**Last Updated:** 2026-11-16  
**Status:** Comprehensive feature documentation based on code analysis

---

## Overview

This directory contains comprehensive documentation for all extraction features in the WWII data pipeline. Each feature is documented based on actual code implementation.

### How Phase 2 extracts entities (current)

- **Events:** one request per chapter produces an Event with Sub-events (`events.py`).
- **Every other entity** (people, groups/units, places, dates, equipment, weather, logistics, casualties) is
  discovered over fixed 3-paragraph windows of the raw parsed text (`windows.py`, `batch_parallel.py:prefetch_windows`),
  never over the events' summaries. Each answer item is attributed to the sub-event its quote sits in
  (`windows.settle`); an item whose quote is not in the source is dropped with `quote_unsupported`.
- **Batch mode (default):** requests are collected per round and sent through the xAI batch API
  ([batch_processing/README.md](batch_processing/README.md)).
- **Photos** (one store, one record per file, provenance both ways): [photos.md](photos.md).
- **Schema versions are per entity** (`src/schemas/__init__.py` `ENTITY_SCHEMA_VERSIONS`).

### Current Entity Counts (across all processed books)

Entity counts drift with every pipeline run, so they are **not duplicated here**.
See [DATA_QUALITY_STATUS.md](../DATA_QUALITY_STATUS.md) for the canonical, dated
snapshot of file counts and enrichment rates.

The table below lists only the **maturity status** of each entity type (stable):

| Entity Type | Status |
|-------------|--------|
| Events | Production |
| People | Production |
| People Groups | Production |
| Places | Production |
| Dates | Production |
| Equipment | Experimental |
| Weather | Optional |
| Casualties | Experimental |
| Logistics | Experimental |
| Bibliography | Production |
| Maps | Production |
| Source Section | New |

---

## Core Extraction Features

### Events (`events.py`)
**Status:** Production  
**Documentation:** [events/README.md](events/README.md)

Hierarchical event extraction with sub-events, participants, and temporal/spatial context.

**Key Features:**
- Hierarchical event structure (events → sub-events)
- One Event per source section, deterministic EventID / Sub-eventIDs
- Sub-events grouped by paragraph number, with summary, exact paragraph text and note references
- Structured output with ULIDs

---

### Dates (`dates.py`)
**Status:** Production  
**Documentation:** [dates/README.md](dates/README.md)

Temporal entity extraction with central repository management.

**Key Features:**
- ISO 8601 date formatting
- Precision levels (exact, approximate, range)
- Central repository (one file per distinct date, or date + time, key)
- Resolved ISO interval (`resolved_earliest` / `resolved_latest`) derived from the stated precision
- Event linkage via DateMentionID
- Deduplication by normalized date key

---

### Places (`places.py`)
**Status:** Production  
**Documentation:** [places/README.md](places/README.md)

Geographic entity extraction with coordinates and central repository.

**Key Features:**
- GPS coordinates (latitude/longitude): Phase 3 geocoding, not Phase 2
- Hierarchy (continent/country/region): Phase 3 enrichment
- Place types (city, region, country, etc.)
- Central repository (one file per place)
- Deduplication by name
- Map URL integration

---

### People (`people.py`)
**Status:** Production  
**Documentation:** [people/README.md](people/README.md)

Individual person extraction with biographical profiles.

**Key Features:**
- File-per-person storage
- Biographical profiles (rank, nationality, dates)
- Event mention tracking
- Deduplication system
- Source tracking
- Biographical enrichment (Wikipedia/Grokipedia)

---

### People Groups (`people_groups.py`)
**Status:** Production  
**Documentation:** [people_groups/groups.md](people_groups/groups.md)

Military units and organizations extraction.

**Key Features:**
- File-per-group storage
- Hierarchical relationships (parent/child units)
- Alternate names and aliases
- Country of origin
- Event mention tracking
- Deduplication system

---

### Source Section (`source_section.py`)
**Status:** New  
**Documentation:** [source_section/README.md](source_section/README.md)

One coarse record per top-level source section (chapter, article, report), anchored 1:1 to the Event, with a short summary, the derived operation/campaign and Wikipedia/Grokipedia reference articles.

---

## Supplemental Features

### Equipment (`equipment.py`)
**Status:** Experimental  
**Documentation:** [equipment/](equipment/)

Military equipment extraction with specifications and media.

**Key Features:**
- Equipment specifications
- Media integration (images, diagrams)
- Entity linking (people, places, events)
- Deduplication
- Wikipedia/Grokipedia enrichment
- Vision API verification

---

### Casualties (`casualties.py`)
**Status:** Experimental
**Documentation:** [casualties/README.md](casualties/README.md)

Casualty (personnel-loss) extraction from events.

**Key Features:**
- Casualty counts by type (killed, wounded, missing, captured)
- `cause` dimension (combat / weather_exposure / disease / accident / other)
- Side attribution (Allied, Axis, Civilian)
- Resolution of impacted people / units / places to entity IDs + direct PersonID/PlaceID anchors
- Event linkage; structured output
- Batched extraction (1 API call per chapter via `_batch_extract_casualties`)

---

### Logistics (`logistics.py`)
**Status:** Experimental  
**Documentation:** [logistics/README.md](logistics/README.md)

Supply chain and logistics extraction.

**Key Features:**
- Supply tracking, delivery classification, quantity analysis
- Impact tracking (organizations, people, places, equipment)
- Batched extraction (1 API call per chapter via `_batch_extract_logistics`)

**Key Features:**
- Supply types and quantities
- Transport methods
- Routes and destinations
- Delays and issues
- Event linkage

---

### Weather (`weather_central.py`)
**Status:** Optional  
**Documentation:** [weather/README.md](weather/README.md)

Weather conditions extraction with API integration.

**Key Features:**
- Historical weather data (Open-Meteo API)
- Temperature, precipitation, conditions
- Central repository
- Date and place linkage
- API response caching
- Batched extraction (1 API call per chapter via `_batch_extract_weather`)

---

## Maps Features

### Source Maps (parser + `map_link_source.py`)
**Status:** Production  
**Documentation:** [maps/README.md](maps/README.md)

Maps in source documents. Phase 1 finds them (`src/parser.py:extract_maps`, plus the book's own figures for OCR'd PDFs);
Phase 3 downloads, classifies and links them (`map_link_source.py`). The Phase-2 in-document map step (`maps.py:extract_maps`) was removed (#687);
`maps.py` now only holds helpers. (Phase 3 detail: for the Phase 3 docs pass.)

**Key Features:**
- Map metadata extraction
- Image download from source URLs
- S3 storage support
- Map classification (tactical, strategic, logistical)
- Date and place linkage

---

### Map-Interior Extraction (Phase 3 step `map_features`, D23)
**Status:** Wired: Phase 3 steps `map_features` and `map_feature_coordinates` (off until `map_features.enabled`)
**Documentation:** [maps/MAP_FEATURES_SCHEMA.md](maps/MAP_FEATURES_SCHEMA.md)

Extracts the *interior* of an operational map (places, units+affiliation/echelon,
fortifications, dated movement) into a GeoJSON FeatureCollection, resolved to the entity
graph (PlaceID/GroupID/DateID). Enforced schema: `src/schemas/map_features_output.py`.

**Key Features:**
- Grok-vision Tier-1 (inventory) + Tier-2 (dated movement) extraction; legend-first + tiling
- Unit resolution via the shared `unit_key` with APP-6 symbology constraints
- Reverse registration (`src/extraction/map_registration.py`): narrative entities link onto
  a map by `(PlaceID, DateID)` coverage — the map-as-backdrop direction
- Coordinates come from resolved PlaceID (geocode cascade), never map pixels

---

### External Maps (`external_maps.py`, `search_external_maps.py`)
**Status:** Optional  
**Documentation:** [external-maps/](external-maps/)

Third-party map search and verification.

**Key Features:**
- Multi-source search (OpenSERP, Grok)
- Vision API verification
- License compliance
- Domain blacklist/whitelist
- Search history tracking
- Image processing and storage

---

## Supplemental Materials

### Supplemental Extraction (`supplemental.py`)
**Status:** Production  
**Documentation:** [supplemental/](supplemental/)

Bibliography and reference extraction with split architecture.

**Key Features:**
- Real endnote/footnote text passed to the model, with "cited in n. X" cross-references resolved and multi-work notes split ([supplemental/ENDNOTE_HANDLING.md](supplemental/ENDNOTE_HANDLING.md))
- Split routing: document references → `output/bibliography/`, factual content → notes-event files
- Deduplicated bibliography with fuzzy title matching (`bibliography.py`)
- `alt_title` for expanded abbreviations (e.g., "OB WEST KTB" → "Oberbefehlshaber West Kriegstagebuch")
- `content_class` classification (document_reference / factual_content / ambiguous)
- Citation parsing (books, articles, archives)
- Anachronistic citation filtering
- ULID fixing for Grok responses
- JSON schema validation
- Ambiguous items queued for human review

---

## Advanced Features

### Batch Processing (`batch_parallel.py`)
**Status:** Production  
**Documentation:** [batch_processing/README.md](batch_processing/README.md)

Parallel and batch extraction for performance.

**Key Features:**
- Async/await parallelization
- Batch API calls
- Configurable concurrency limits
- Error handling per file
- Progress tracking

---

### Biographical Enrichment (`enrich_biographies.py`)
**Status:** Production  
**Documentation:** [people/biographical-enrichment.md](people/biographical-enrichment.md)

Wikipedia and Grokipedia integration for people. Runs in Phase 2 (`enrich_person_from_sources`, called from the people extractor).

**Key Features:**
- Wikipedia search and extraction
- Grokipedia fallback
- Birth/death dates
- Biographical summaries
- Caching
- Error handling (403, timeouts)

---

## Utility Modules

### Copyright Calculator (`copyright_calculator.py`)
**Status:** Production  
**Documentation:** [supplemental/SUPPLEMENTAL_COMPLETE.md](supplemental/SUPPLEMENTAL_COMPLETE.md)

Copyright status determination for supplemental materials.

**Key Features:**
- USA copyright law (pre-1928, 1928-1977, post-1977)
- EU/UK copyright law (life + 70 years)
- Government works handling
- Author death date lookup

---

### Search History (`search_history.py`)
**Status:** Production  
**Documentation:** [external-maps/search-history.md](external-maps/search-history.md)

Tracks external map searches to prevent duplicates.

**Key Features:**
- Per-place search tracking
- URL deduplication
- Search metadata (timestamp, source)
- JSON persistence

---

### URL Validation (`validate_supplemental_urls.py`)
**Status:** Production  
**Documentation:** [supplemental/SUPPLEMENTAL_VALIDATION.md](supplemental/SUPPLEMENTAL_VALIDATION.md)

Archive URL verification for supplemental materials.

**Key Features:**
- HEAD request verification
- Timeout handling
- Verification date tracking
- Batch processing

---

## Configuration

All features are configured via `config.yaml`. See [core/CONFIGURATION.md](../core/CONFIGURATION.md) for details.

---

## Feature Status Legend

- **Production:** Stable, actively used, well-tested
- **Experimental:** Working but may change, use with caution
- **Optional:** Disabled by default, enable in config

---

## Adding New Features

See [core/DEVELOPMENT.md](../core/DEVELOPMENT.md) for guidelines on adding new extraction features.

---

## Feature Dependencies

```
events.py (core)
├── dates.py
├── places.py
├── people.py
├── people_groups.py
├── equipment.py (optional)
├── casualties.py (optional)
├── logistics.py (optional)
└── weather_central.py (optional)

maps.py (independent)
external_maps.py (independent)
supplemental.py (independent)
```

---

## Performance Considerations

- **Parallel Processing:** `batch_parallel.py` processes chapters concurrently with batched API calls (default)
- **Caching:** All API responses cached in `cache/api/`
- **Auto-Recovery:** Corrupted cache entries cleared automatically on retry

---

## Error Handling

All extraction modules implement:
- Retry logic with exponential backoff
- JSON sanitization
- Input size validation
- File-specific error messages
- Cache clearing suggestions

See [error-handling spec (archived 2026-03)](../../archive/contextmanagement/Specs/error_handling.md) for details.

# Code Architecture

**Last Updated:** 2026-11-16

## Overview

The codebase is organized into:
- **Main scripts** - Pipeline entry points and utilities
- **src/** - Core library modules
- **Extraction modules** - Entity-specific extraction logic
- **Utilities** - Configuration, logging, caching

## Main Scripts

### Pipeline Scripts

#### `phase1_parse.py`
Discovers and parses markdown content into structured JSON.

**Key functions:**
- Discovers books and chapters in `contentrepository/`
- Parses markdown with absolute paragraph numbering
- Extracts inline entities (images, maps, footnotes, page markers)
- Reads metadata from YAML files
- Outputs to `output/content/{Book}/chapter*-parsed.json` (+ `-footnotes.json` / `-endnotes.json`); chapters over 400K chars are split into 50-paragraph chunks (`chapter20c00-parsed.json`, ...) that overlap by 3 paragraphs
- Builds an OCR'd PDF book's own figures once (`src/ingestion/book_figures.ensure` -> `contentrepository/<book>/_figures/figures.json`) and attaches each picture/map to its chapter(s) (`book_figures.attach_book`)
- **Source hash skip:** Computes content hash and skips writing/uploading if unchanged
- **Lock scoping:** Only clears its own Phase 1 lock (not Phase 2/3 locks)
- **Full-sync scoped by `BOOK_NAME`** env var in AWS mode

**Usage:**
```bash
python3 phase1_parse.py
```

#### `phase2_extract.py`
Main extraction pipeline using Grok AI.

**Workflow (`[phase2 step N/5]` log markers):**
0. Metadata completion
1. Parallel core extraction (`batch_parallel.process_chapters_parallel`) — one events request per chapter, then dates, places, people_groups and people discovered over fixed 3-paragraph windows of the raw parsed text (`windows.py`), each item attributed to its real sub-event by its quote
2. Retry missing events
3. Deterministic bibliography pass, then optional entity extraction — weather, equipment, logistics, casualties, supplemental (per event file, also windowed), then external maps and images
4. Source-section enrichment (`4b`)
5. Analysis — duplicate people report + related groups report

**Key features:**
- Parallel chapter processing via `batch_parallel.py`
- xAI Batch API rounds (`src/utils/batch_rounds.py`, cap `batch.max_rounds` = 8): collect requests, submit, wait in-task up to `batch.in_task_wait_minutes`, else hand to the batch poller Lambda, repeat until a pass queues nothing
- Targeted per-entry cache clearing on failure
- Caching of all API responses
- Incremental extraction (people/groups accumulate)
- Provenance validation at the end (`scripts/validate_provenance.py`)

**Usage:**
```bash
python3 phase2_extract.py [--log-level LEVEL] [--batch] [--book BOOK] [--expected-count N]
```

`--batch` uses xAI Batch API for 50% cost reduction (async processing via `src/utils/batch_api.py`); in AWS `batch.phase2: true` makes the ECS entrypoint submit batches by default.

#### `phase3_enrich_data.py`
Enriches extracted entities with external data.

**What it enriches** (everything except Grokipedia/Wikipedia, which Phase 2 owns; step order and per-entity detail in [PHASE3_MAP.md](PHASE3_MAP.md)):
- People groups — structured organizational facts (`enrich_groups_data`)
- Places — hierarchy and names, then the geocoding cascade
- Bibliography — citation metadata (`enrich_bibliography`) and source resolution (`resolve_bibliography_dir`)
- Document media — in-document map links and map vision
- OpenSERP group (people, equipment, groups, places, source_section) when `supplemental_material.use_openserp` is true
- Equipment images (Grok vision) and NOAA weather (when `api.noaa_api_token` is set)

**Options:**
- `--max-items N` — limit items per entity type
- `--people-only` — skips every remaining step (people enrichment moved to Phase 2, so the flag now leaves nothing to run)
- `--no-references` — skip reference following (faster)

**Usage:**
```bash
python3 phase3_enrich_data.py [--people-only] [--max-items 50]
```

#### `phase2_retry.py`
Automatic retry wrapper for Phase 2. (`phase3_retry.py` was retired: Phase 3 retry is the pending queue, `src/utils/pending_queue.py`, with exit codes in `src/utils/stop_cause.py`; re-queue a held book with `scripts/resume_book.py`.)

**Features:**
- Runs the underlying phase script multiple times
- Counts remaining work after each attempt
- Stops early when all files are processed
- Default: 3 attempts

**Usage:**
```bash
python3 phase2_retry.py [--max-attempts 5]
```

### Dedup detectors (`src/dedup/`, CLI wrappers in `scripts/`)

#### `find_duplicate_people.py`
Detects potential duplicate people using 8 heuristics.

**Detection methods:**
1. Name similarity (70%+ threshold)
2. ASCII/Unicode variants (Dönitz ↔ Donitz)
3. Substring matching (Eisenhower ↔ D. Eisenhower)
4. Shared biographical data
5. Shared positions
6. Shared event mentions
7. Name component overlap
8. Exclusion list checking

**Output:** `output/people/duplicate_report.json`

**Usage:**
```bash
python3 scripts/find_duplicate_people.py
```

#### Merging duplicates
`scripts/merge_duplicate_people.py` no longer exists. Merging is done in the Dedup Review UI (`lambda_handlers/dedup_ui_handler.py`) using `src/dedup/merge.py`; exact duplicates are auto-merged at the end of Phase 2 (`ecs_entrypoint._auto_merge_exact_duplicates`). "Not duplicates" decisions are stored via `src/dedup/exclusions.py`. `scripts/merge_dates.py` and `scripts/merge_equipment.py` remain for those entities.

### People Groups (`src/dedup/`, CLI wrapper in `scripts/`)

#### `find_related_groups.py`
Detects related people groups using 8 heuristics.

**Detection methods:**
1. Name similarity
2. Substring matching
3. Shared members
4. Hierarchical relationships
5. Temporal subdivisions
6. Alias variations
7. Type consistency
8. Exclusion list checking

**Output:** `output/people_groups/related_groups_report.json`

**Usage:**
```bash
python3 scripts/find_related_groups.py
```

#### `suggest_group_aliases.py`
Grok-powered alias suggestions for people groups.

**Features:**
- AI-powered alias detection
- Interactive review (y/n/skip/edit)
- Updates `config/people_group_aliases.yaml`
- Handles hierarchies and temporal subdivisions

**Usage:**
```bash
python3 scripts/suggest_group_aliases.py
```

**Interactive options:**
- `y` - Accept suggestion
- `n` - Reject suggestion
- `skip` - Skip this suggestion
- `edit` - Manually specify canonical group

#### `consolidate_people_groups.py`
Applies aliases and merges people groups.

**Features:**
- Reads `config/people_group_aliases.yaml`
- Merges groups based on aliases
- Preserves temporal subdivisions
- Updates index and deletes duplicates

**Usage:**
```bash
python3 scripts/consolidate_people_groups.py
```

### Metadata Scripts

#### `generate_missing_metadata.py`
Creates YAML metadata files with smart defaults.

**Features:**
- Detects missing metadata files
- Extracts book/series from directory structure
- Creates templates with placeholders
- Skips existing files

**Usage:**
```bash
python3 scripts/generate_missing_metadata.py
```

#### `complete_metadata_with_grok.py`
Grok-powered metadata extraction from content.

**Features:**
- Extracts chapter_number and chapter_title
- Reads content markdown files
- Updates YAML metadata files
- Handles Roman numerals and special formats

**Usage:**
```bash
python3 scripts/complete_metadata_with_grok.py
```

#### `standardize_metadata.py`
Converts old `.md` metadata to YAML format.

**Features:**
- Migrates from markdown to YAML
- Preserves all metadata fields
- Extracts copyright dates
- Creates backup of old files

**Usage:**
```bash
python3 scripts/standardize_metadata.py
```

### Utility Scripts

#### `extract_url.py`
Extracts content from web URLs.

**Features:**
- Fetches HTML content
- Converts to markdown
- Splits into chapters
- Saves to contentrepository

**Usage:**
```bash
python3 scripts/extract_url.py <url>
```

#### `pdf_to_markdown.py`
Converts PDF files to markdown format.

**Features:**
- Extracts text from PDF pages
- Creates proper directory structure
- Generates metadata template
- Adds page markers

**Usage:**
```bash
python3 scripts/pdf_to_markdown.py document.pdf "BookName"
```

**Requirements:**
```bash
pip install pymupdf
```

#### `review_cache.py`
Inspects API cache contents.

**Features:**
- Lists cached API calls
- Shows cache statistics
- Displays sample responses

**Usage:**
```bash
python3 scripts/utils/review_cache.py
```

#### `validate_output.py`
Validates all output JSON files across every entity type.

**Checks per file:** required fields, correct types, valid ULID format on ID fields, valid ULIDs in event_mentions and sub-events.

**Entity types:** event, notes-event, date, place, person, people_group, equipment, casualty, weather, logistics, map, bibliography, supplemental.

**Usage:**
```bash
python3 scripts/utils/validate_output.py
```

## Core Library (`src/`)

### Models (`src/models.py`)

Data models for parsed content:

```python
class Metadata:
    series: str
    book: str
    author: str
    chapter_title: str
    license: str
    copyright_date: str
    source_url: str

class Paragraph:
    absolute_number: int
    text: str
    page_number: Optional[int]
    translated_from: Optional[str]   # Phase 0 translation provenance, set by the parser (Footnote has it too)
    page_end: Optional[int]
    page_numbers: Optional[List[int]]  # every page a rejoined paragraph spans (paragraph_join)
    section_id: str
    source_file: str
    is_quote: bool
    quote_attribution: Optional[str]

class MarkdownDocument:
    book: str
    chapter_number: int
    chapter_title: str
    section_id: str
    author: str
    series: str
    license: str
    source_url: str
    paragraphs: List[Paragraph]
    images: List[Image]
    maps: List[Map]
    footnotes: List[Footnote]
    page_markers: List[PageMarker]
    table_hints: List[dict]
```

### Schemas (`src/schemas/`)

`src/schemas/` is a package: `__init__.py` holds the per-entity schema versions (`ENTITY_SCHEMA_VERSIONS`, `entity_version()`; each entity is versioned independently, e.g. places 2.30, people 2.27, events 2.25), and one `*_output.py` module per entity defines its JSON Schema. The older Pydantic module `src/schemas.py` is shadowed by this package (Python imports the package) and its models (`EventOutput`, `PeopleOutput`, ...) are not imported anywhere; the live Pydantic models used for Grok answers sit in the extractors (e.g. `people.PeopleOutput`). The list below describes that legacy module:

**Event schemas:**
- `EventOutput` - Top-level event extraction
- `Event` - Individual event
- `SubEvent` - Sub-event with fulltext

**Entity schemas:**
- `DateOutput` / `DateMention` - Temporal entities
- `PlaceOutput` / `PlaceMention` - Geographic entities
- `PeopleOutput` / `Person` - People with biographical profiles
- `PeopleGroupOutput` / `PeopleGroup` - Organizations/units

**Supporting schemas:**
- `BiographicalProfile` - Person details
- `PersonEventMention` - Person-event links
- `PeopleGroupEventMention` - Group-event links

### Grok Client (`src/grok_client.py`)

API client with caching:

```python
class GrokClient:
    def __init__(cache_dir, api_key=None, batch_mode=False)
        # cache_dir: a Path (disk, or DynamoDB when aws.enabled) or a CacheBackend

    def extract_json(prompt, system_prompt=None, temperature=0.1, use_cache=True,
                     cache_type="default", cache_key=None, book=None)
        # JSON answer; a book-bound kind carries BookID + RequestID and must echo both

    def extract_structured(prompt, schema, system_prompt=None, use_cache=True, cache_type="default")
        # JSON validated against a Pydantic schema

    def chat_completion(prompt, system_prompt=None, temperature=0.1, use_cache=True,
                        cache_type="default", cache_key=None)
        # Raw text completion

    def extract_json_with_image(...) / extract_json_with_image_base64(...)
        # Vision requests

    def submit_batch(...)          # submit the collected batch requests (batch_mode=True)
    def clear_cache_entry(prompt, cache_type="default", temperature=0.1, system_prompt=None, book=None)
    def cache_key_for(...) / store_json_answer(...)
```

**Cache structure:** one sub-cache per `cache_type` (`events`, `dates`, `places`, `people`, `people_groups`, `equipment_broad`, `equipment_refine`, ...), scoped by book (`books/<book>/<kind>`). Local mode keeps them under `cache/api/`; AWS mode uses the DynamoDB cache table.

### JSON Schemas (`src/json_schemas.py`)

Four extraction-time JSON schemas that validate the LLM's answer before records are built:
`EVENT_SCHEMA`, `SUPPLEMENTAL_SCHEMA`, `CASUALTY_ITEM_SCHEMA`, `PEOPLE_GROUP_ITEM_SCHEMA`. The schemas of the stored
entity records (the write guard's contract) are the `src/schemas/*_output.py` modules via
`src/schemas/entity_registry`. The older per-entity schemas (`DATE_SCHEMA`, `PLACE_SCHEMA`, ...) were deleted; the
generic validator tests keep fixtures in `tests/legacy_json_schemas.py`.

### Types (`src/types.py`)

Shared type definitions and type aliases used across the codebase.

### URL Extractor (`src/url_extractor.py`)

Extracts and normalizes URLs from text content.

### Parser (`src/parser.py`)

Markdown parsing with entity extraction:

```python
def parse_chapter(chapter_group: ChapterGroup, *, apply_structure_repair: bool = False) -> List[MarkdownDocument]
    # Main parsing entry point

def parse_content_file(file_path: Path, section_id: str, start_paragraph_num: int,
                       metadata: Metadata, *, apply_structure_repair: bool = False) -> MarkdownDocument
    # Parse single content file

def parse_metadata(meta_file: Path) -> Metadata
    # Read YAML metadata (falls back to .md)

def split_into_paragraphs(text: str) -> List[str]
    # Split on double newlines

def extract_footnotes(text: str) -> List[Tuple[int, str, str]]  # (number, url, citation_text)
    # Extract [^1]: footnotes (chapter-level note handling lives in src/notes.py)

def extract_maps(text: str) -> List[Tuple[str, str]]
    # Extract [MAP: ...] markers

def extract_images(text: str) -> List[Tuple[str, str, str, str]]
    # Extract ![alt](url "caption") images

def extract_page_markers(text: str) -> List[Tuple[int, int, str]]
    # Extract [p. 123] markers
```

### Discovery (`src/discovery.py`)

Content structure discovery:

```python
def discover_content_structure(content_root: Path) -> Dict[str, List[ChapterGroup]]
    # Discovers books and chapters
    # Returns: {book_name: [ChapterGroup, ...]}
```

### Ingestion — Phase 0 (`src/ingestion/`)

Format-agnostic ingestion front-end that runs ahead of Phase 1 (media detection,
per-page disposition classification, region→Markdown conversion, Chandra OCR
chunking / merge / promotion into chapters) plus the OOB scanned-table parsers.
Upload routing is in `lambda_handlers/trigger_handler.py`; the OCR merge is
`lambda_handlers/ocr_merge_handler.py` -> `ocr_promote.promote`; the structured-reference
track runs as **Phase 0** (`phase0_ingest.py` locally, `ecs_entrypoint.py` in AWS). Other
Phase 0 entry points: `phase0_convert.py` (EPUB/DOCX/HTML via pandoc), `phase0_video.py`,
`phase0_ocr_crosscheck.py`. A book's slug (`book_slug.py`) never changes after intake. See
[../dataquality/INGESTION_FRONT_END.md](../dataquality/INGESTION_FRONT_END.md)
and [../dataquality/STRUCTURED_DATA_ROUTING.md](../dataquality/STRUCTURED_DATA_ROUTING.md).

```
src/ingestion/
├── source_metadata.py        # recorded-original record + checksum + capture_date
├── media_detection.py        # detect PDF/HTML/image/moving-image; flag unsupported
├── disposition.py            # Disposition types + PageSignals/DispositionResult
├── disposition_classifier.py # per-page structured/unstructured/image/map (scanned-aware)
├── book_slug.py              # immutable book identity: book_slug (source stem), content_slug (chapter folder)
├── chunk_pages.py, ocr_chunk_manifest.py  # split a scan into page chunks for Chandra; the manifest
├── ocr_sanitise.py, ocr_chapters.py, ocr_promote.py, ocr_publish.py
│                             # merged OCR -> sanitise, translate, split chapters, publish chapterN/
├── ocr_crosscheck.py         # cross-check OCR text against a validation URL
├── chandra_markdown.py       # normalise Chandra output; removes picture paragraphs, records figures
├── book_figures.py, pdf_figures.py  # the book's own figures (_figures/figures.json) for Phase 1
├── book_metadata.py, chapter_meta.py  # book metadata found by Grok (with evidence quotes); chapterN-meta.yaml
├── translation.py            # per-page language detection + translation to English
├── av_scan.py                # ClamAV scan of binary uploads
├── routing_manifest.py       # coalesce regions → manifest for conversion
├── region_converter.py       # per-disposition region → Markdown + image/map asset extraction
├── pdf_pipeline.py           # PDF→Markdown routing seam: digital-text in-process;
│                             #   scanned → needs_ocr hand-off to Chandra (no garbled md)
├── markdown_structure.py     # repair Chandra blind spots: re-mark block quotes;
│                             #   detect_flattened_tables (2-D task-org) → review hints
├── text_converters.py        # docx/epub (pandoc) + txt → Markdown contract
├── web_video.py              # web-page-with-video: page capture + timecoded transcript
│                             #   (GrokTranscriber → xAI /v1/stt; NullTranscriber default)
├── paddle_structure.py       # PP-StructureV3 runner (optional dep, lazy import, is_available)
├── table_recovery.py         # bridge: flattened-table detect → PP-StructureV3 recover
├── table_merge_back.py       # splice recovered <table> back into markdown (non-destructive)
└── oob_markdown/             # scanned OOB tables → structured rows
    ├── _common.py            # division/section tracking, cleanup, verification, inference
    ├── command_staff.py, campaigns.py, command_posts.py, statistics.py,
    │   organic_units.py, attachments.py, higher_units.py   # section parsers
    ├── models.py             # row models (carry division_source + review flags)
    ├── name_resolver.py      # exact + fuzzy (surname-gated) name matching
    ├── crosswalk.py          # non-destructive name→PersonID crosswalk
    ├── entity_emit.py        # converge crosswalk into people entity space (opt-in)
    ├── reconcile.py          # cross-file date-plausibility + division reconciliation
    ├── persist.py            # write rows → output/oob/<section>/
    └── run.py                # orchestrate the OOB parser track
```

**Table recovery (Chandra + PP-StructureV3).** Chandra flattens complex 2-D
task-org tables; `markdown_structure.detect_flattened_tables` recognizes the
flattened signature, `table_recovery` pre-emptively routes only those pages to
the PP-StructureV3 GPU worker (`paddle_structure` / `scripts/paddle_recover_page.py`),
and `table_merge_back` splices the recovered `<table>` back in — keeping both
engines' output side-by-side (ensemble-as-verification). Operations:
[../OCR_OPERATIONS.md](../OCR_OPERATIONS.md) "Table Recovery (PP-StructureV3)".

## Extraction Modules (`src/extraction/`)

### Events (`src/extraction/events.py`)

```python
def extract_events(parsed_file: Path, grok_client: GrokClient, output_dir: Path, max_retries: int = 3) -> Optional[Path]
    # Extracts the chapter's Event with Sub-events from parsed JSON (orphan paragraphs are claimed
    # by the nearest earlier sub-event); returns the event_file path

def create_event_prompt(parsed_data: Dict) -> str
    # Creates extraction prompt from parsed content
```

### Supplemental (`src/extraction/supplemental.py`)

Split architecture: classifies each endnote/footnote as `document_reference`, `factual_content`, or `ambiguous`, then routes accordingly.

```python
def extract_supplemental(event_file: Path, grok_client: GrokClient, output_root: Path, enrich: bool = True) -> Optional[Path]
    # Classifies and routes supplemental material
    # document_reference → output/bibliography/ (via bibliography.py)
    # factual_content → output/{Book}/{chapter}-notes-event.json
    # ambiguous → output/bibliography/review_queue.json
```

**Output paths:**
- `output/bibliography/{title_slug}_{ULID}.json` — deduplicated document references
- `output/{Book}/{chapter}-notes-event.json` — factual content as event-like JSON
- `output/bibliography/review_queue.json` — ambiguous items for human review

### Bibliography (`src/extraction/bibliography.py`)

Deduplicated document storage with fuzzy title matching.

```python
def store_bibliography_entry(bib_dir: Path, material: Dict, book: str, chapter: str) -> Optional[str]
    # Merge-or-create bibliography entry
    # Returns: BibliographyID (a deterministic pass, extract_bibliography_deterministic,
    # writes one record per parsed footnote/endnote without an LLM)
```

**Key features:**
- One JSON file per unique document
- Fuzzy title matching for deduplication
- Cross-book mention tracking
- `alt_title` for expanded abbreviations

### Dates (`src/extraction/dates.py`)

```python
def extract_dates(event_file: Path, grok_client: GrokClient, dates_dir: Path,
                  parsed_file: Optional[Path] = None, max_retries: int = 3) -> Optional[Path]
    # Extracts temporal entities (over paragraph windows of parsed_file)

def create_date_prompt(sub_event: Dict, event_id: str, event_name: str) -> str
    # Creates extraction prompt for sub-event
```

### Places (`src/extraction/places.py`)

```python
def extract_places(event_file: Path, grok_client: GrokClient, places_dir: Path,
                   parsed_file: Optional[Path] = None, max_retries: int = 3) -> Optional[Path]
    # Extracts geographic entities (over paragraph windows of parsed_file)

def create_place_prompt(sub_event: Dict, event_id: str, event_name: str) -> str
    # Creates extraction prompt for sub-event
```

### People (`src/extraction/people.py`)

File-per-person architecture:

```python
def extract_people(event_file: Path, grok_client: GrokClient, output_dir: Path, max_retries: int = 3) -> Optional[Path]
    # Extracts people to individual files

def create_people_prompt(sub_event: Dict, event_id: str, event_name: str) -> str
    # Creates extraction prompt for sub-event
```

**Key features:**
- Individual JSON files per person
- Central index for lookups
- Automatic deduplication by PersonID
- Merges event mentions across books
- Preserves biographical data

**File structure:**
```
output/people/
├── index.json                           # {name: filename}
├── Dwight_D_Eisenhower_01ABC.json      # Individual person
├── George_S_Patton_01DEF.json
└── duplicate_report.json                # Auto-generated
```

### People Groups (`src/extraction/people_groups.py`)

File-per-group architecture:

```python
def extract_people_groups(event_file: Path, grok_client: GrokClient, output_dir: Path) -> Optional[Path]
    # Extracts groups to individual files
```

**Key features:**
- Individual JSON files per group
- Central index for lookups
- Members field linking to people
- Automatic deduplication by GroupID
- Merges event mentions across books

**File structure:**
```
output/people_groups/
├── index.json                           # {name: filename}
├── Wehrmacht_01ABC.json                 # Individual group
├── Allied_Forces_01DEF.json
└── related_groups_report.json           # Auto-generated
```

### Images (`src/extraction/images.py`)

Extracts and processes image references from parsed content.

### Maps (`src/extraction/maps.py`, `search_external_maps.py`, `openserp_maps.py`, `external_maps.py`)

Source maps and external maps (via OpenSERP). `combined_map_search.py` no longer exists.

### Windows (`src/extraction/windows.py`)

Fixed 3-paragraph windows over the raw parsed text for all entity discovery (`window_event`, `regroup`, `settle`): each answer item is attributed to the real sub-event by where its quote is found; unsupported quotes are dropped (`quote_unsupported`).

### Supplemental Advanced (`src/extraction/supplemental_advanced.py`)

Advanced supplemental material extraction with enhanced classification and routing.

### Copyright Calculator (`src/extraction/copyright_calculator.py`)

Calculates copyright status and public domain eligibility for source documents.

## Enrichment Modules (`src/enrichment/`)

Enrichment logic that adds external data to already-extracted entities. Most modules run in Phase 3; the Wikipedia/Grokipedia ones run inside the Phase 2 extractors.

### External-data enrichers

| Module | Responsibility |
|--------|----------------|
| `bibliography_resolver.py` | Resolve citations to real sources (NARA Record Group → OpenSERP → Archive.org / Gutenberg), with Grok URL content verification |
| `openserp_enrichment.py` | OpenSERP-backed media/source search (portraits, papers, oral histories, photos) with Grok verification + circuit breaker |
| `groups_wikipedia.py` | Wikipedia/Grokipedia text and images for groups (called by the Phase 2 groups extractor, not a Phase 3 step) |
| `equipment_wikipedia.py` | Wikipedia/Grokipedia text and images for equipment (called by the Phase 2 equipment extractor, not a Phase 3 step) |
| `noaa_weather.py` | Observed historical weather from the NOAA CDO API (supplements Open-Meteo reanalysis) |

### Place geocoding cascade (2026-09)

Backfills the placeholder `latitude/longitude = 0.0` gap. A cascade of geocoders
is tried in order of cost/confidence, with terrain verification; the posture is
**"verification, not correction"** — out-of-theater or implausible results are
*flagged* for review, never silently moved.

| Module | Responsibility |
|--------|----------------|
| `places_geo.py` | Orchestrates the cascade; recomputes derived fields (`bounding_box`, `map_urls`) offline; builds a targeted work-queue of un-geocoded names; flags out-of-theater coordinates |
| `nominatim_geocode.py` | OSM/Nominatim gazetteer lookup (free, first choice) |
| `hill_geocode.py` | Resolves numbered hills / terrain features (e.g. "Hill 314") |
| `situational_geocode.py` | Context-aware geocoding using surrounding event/place signals |
| `places_grok_geocode.py` | Grok-based geocoding fallback for names the gazetteers miss |
| `elevation_verify.py` | Elevation/terrain cross-check to catch geocoding errors before acceptance |

## Relational Loader (`src/loader/`)

Loads the file-per-entity `output/` corpus into a relational schema — the first
step toward the PostgreSQL + pgvector platform (see architecture-decisions
steering doc and `docs/SCHEMA_DESIGN.md`).

| Module | Responsibility |
|--------|----------------|
| `transform.py` | **DB-agnostic** transform: `output/` JSON → relational rows (sources hub, events, sub_events, entities, mentions), with citation-correct source rows |
| `load.py` | Thin PEP-249 loader that creates the schema and inserts rows in referential order (sources → events → sub_events → entities → mentions); idempotent via INSERT-OR-REPLACE on primary keys |
| `schema.sql` | Portable core schema (events hub, entities, mentions) |

**Dialect status:** SQLite today (tests + local exploration). `transform.py` is
already DB-agnostic; `load.py` emits SQLite-dialect SQL (`executescript`,
`INSERT OR REPLACE`, `?` placeholders) and **rejects non-sqlite connections via
`_require_sqlite`** rather than mis-emitting SQL. The Postgres/Aurora adapter
(`ON CONFLICT DO UPDATE`, `%s` params, per-statement DDL) plus a
`schema_pg_extras.sql` for pgvector/PostGIS/HNSW are pending — tracked in
[../TODO.md](../TODO.md).

## Utilities (`src/utils/`)

### Configuration (`src/utils/config.py`)

```python
def load_config(config_path: Optional[Path] = None) -> Dict[str, Any]
    # Loads config.yaml

def get_paths(config: Dict, base_dir: Optional[Path] = None) -> Dict[str, Path]
    # Resolves paths from config
```

### Logging (`src/utils/logger.py`)

```python
def setup_logging(level: str = "INFO", log_file: Optional[str] = None, console: bool = True)
    # Configures logging with custom TRACE level
```

### Heartbeat (`src/utils/heartbeat.py`)

Progress monitoring that warns if no pipeline activity is detected for a configurable interval. Logs per-chapter heartbeat progress counter during Phase 2 and Phase 3.

### Batch API (`src/utils/batch_api.py`)

Client for xAI Batch API supporting async batch submission and result retrieval for 50% cost reduction.

### Job Queue (`src/utils/job_queue.py`)

DynamoDB-backed job queue for tracking batch submissions. Manages `batch_job#{batch_id}` entries with status tracking (`pending` -> `ready` -> `retrieved`, or `failed`) and TTL auto-cleanup. Batch rounds are capped by `src/utils/batch_rounds.py`.

### HTTP Pool (`src/utils/http_pool.py`)

Connection pooling and retry logic for HTTP requests. Maintains persistent sessions (connection pool fix — sessions are not destroyed per API call).

### File Lock (`src/utils/file_lock.py`)

File-based locking for safe concurrent access to shared output files. Uses **dual-layer locking**: per-file `threading.Lock` (prevents in-process races from parallel chapter processing) + `fcntl.flock` (prevents cross-process races). The `locked_json()` context manager holds both locks across the full read-modify-write cycle. `write_json_with_lock()` provides atomic writes via temp file + `os.replace()` for crash safety.

### Schema Registry (`src/utils/schema_registry.py`)

Central registry of Pydantic schemas for entity validation and serialization.

### Validation Reports (`src/utils/validation_reports.py`)

Generates validation reports and dashboards for extracted data quality.

## Configuration Files

### `config.yaml`
Main configuration:
```yaml
paths:
  content_root: contentrepository
  output_root: output
  cache_root: cache

api:
  grok:
    model: "grok-4.3"

logging:
  level: INFO
  console: true
  file: "logs/pipeline.log"
```

`config.yaml.example` holds the shipped defaults (copy it to `config.yaml`); every key is documented in [CONFIGURATION.md](CONFIGURATION.md).

### `config/people_group_aliases.yaml`
Group alias definitions:
```yaml
aliases:
  canonical_name:
    - alias1
    - alias2

hierarchies:
  parent:
    - child1
    - child2

merge_rules:
  - groups: [group1, group2]
    canonical: group1

exclusions:
  - [group1, group2]  # Never merge

temporal_context:
  France:
    subdivisions:
      - Vichy France
      - Free France
```

### Dedup exclusions (`src/dedup/exclusions.py`)
Pairs a human marked "not duplicates" persist across runs. In AWS mode each pair is a DynamoDB row `exclusion#<entity_type>#<file1>#<file2>` (name-based pairs use `name_exclusion#...`). Locally they are `not_duplicates.json` (groups: `not_related.json`) in the entity directory:
```json
{"exclusions": [{"person1": "file1.json", "person2": "file2.json"}]}
```
A read error raises `ExclusionLoadError` (fail-closed) instead of returning an empty set.

## Data Flow

```
upload -> contentrepository/                   Phase 0 (trigger Lambda: OCR / pandoc / video / OOB)
  └── {slug}/chapter*/
      ├── chapter*-meta.yaml      → Phase 1 → output/content/{slug}/
      └── chapter*-content.md                  ├── chapter*-parsed.json (+ -footnotes / -endnotes.json)
                                               │
                                    Phase 2 ↓  │
                                               ├── chapter*-event.json
                                               ├── chapter*-notes-event.json  (factual endnotes)

output/                                         (entity directories are siblings of content/)
  ├── dates/ places/ weather/ equipment/ logistics/ casualties/ maps/ images/
  ├── people/
  │   ├── {Name}_{ID}.json
  │   └── index.json
  ├── people_groups/
  │   ├── {Group}_{ID}.json
  │   └── index.json
  ├── bibliography/
  │   ├── {title_slug}_{ID}.json
  │   ├── index.json
  │   └── review_queue.json
  └── reports/provenance/{slug}-phase2.json
```

## Key Design Patterns

### File-per-Entity
People and groups use individual files for:
- Scalability (thousands of entities)
- Incremental updates
- Easy merging across books
- Simple deduplication

### Caching Strategy
All Grok responses are cached by a hash of the system prompt, prompt, temperature and model, per cache type (events, dates, places, ...; book-bound kinds are scoped `books/<book>/<kind>`). Local mode uses `cache/api/`; AWS mode uses the DynamoDB cache table. In batch mode the cache is also how batch answers come back to the next round.

### Skip Logic
Finished work is not repeated: cached answers are reused, people extraction records handled events in `.processed_events.json`, Phase 1 skips chapters whose source hash is unchanged, and Phase 3 uses `enrichment_gate` staleness (`enrichment.re_search_after_days`). `processing.force_reprocess` bypasses the skips.

### ULID Identifiers
All entities use 26-character ULID-format ids for unique identification and cross-referencing. EventID, Sub-eventID and BookID are derived deterministically (`src/utils/deterministic_ids.py`) so a re-run keeps the same ids; other ids are random (`ulid.new()`). See [ULID_IMPLEMENTATION.md](ULID_IMPLEMENTATION.md).

### Structured Outputs
Each entity has a JSON Schema in `src/schemas/<entity>_output.py` (versioned per entity in `ENTITY_SCHEMA_VERSIONS`) and Pydantic models in the extractors validate Grok's answers: type safety, validation, consistent structure.

# Weather Extraction

**Module:** `src/extraction/weather_central.py`  
**Status:** Optional, enabled in `config.yaml` (`weather.enabled: true`)  
**Last Updated:** 2026-12-16

---

## Overview

Weather extraction analyzes the chapter's raw parsed text (3-paragraph windows) for weather mentions.
Phase 3 then asks EVERY historical weather provider about each observed record and stores each answer
separately in `observations` (the pinned NOAA GHCN-Daily copy, the NOAA API, the Open-Meteo archive):
nothing is merged and no provider is chosen over another. Data is stored in a central repository with
links to dates and places, and each place and date lists the weather that mentions it.

**Key Features:**
- Extracts weather mentions from text into an `extracted_data` object
- Phase 3 `observations[]`: one item per provider (see [Providers](#providers-observations-schema-231));
  `api_data` / `noaa_observed` are the earlier single-provider blocks (no longer written, still readable)
- `date` and `DateID` are REQUIRED (schema 2.31) with a `date_basis`; see [Dates](#dates-and-places-from-the-context-schema-231)
- Central repository (one file per date+place combination)
- `DateID` resolved from the dates directory (not LLM-provided); never the model's own
- `location` with `PlaceID` + coordinates, resolved via the places **alias-aware** index
  with bounded matching; `null` coordinates when ungeocoded (no `0.0` placeholder)
- `observation_type` (`observed` default, `forecast`, `planning_requirement`): a forecast or a
  requirement ("a low tide at dawn was needed") is never stored as observed weather
- Condition fields (schema 2.25): `wind_text`, `wind_speed_low/high/unit`, `wind_direction`,
  `sea_state_text`, `visibility_text`, `cloud_text`, `tide_text`, `light_text`
- `source_type`: `extracted`, `api_only`, or `hybrid`
- `temperature_unit` normalized to the schema enum `C`/`F`
- Operational impact tracking

**Status:** Optional feature, switched by `weather.enabled` (currently `true` in `config.yaml`)

---

## Dates and places from the context (schema 2.31)

`date` (non-empty) and `DateID` are required: a weather record is never written without them. The date
is the statement's own (`date_basis: stated`, linked to the Date entity of that day), else found in the
sub-event it was quoted from (`src/extraction/weather_context.py`, the first that answers wins):

| `date_basis` | meaning |
|---|---|
| `stated` | the statement's own exact date, linked to the Date entity that starts on that day |
| `interval_match` | the statement's own date, linked to a Date entity that only COVERS that day (the narrowest resolved interval; ties: lowest DateID) |
| `same_sentence` | a Date entity was extracted from the same sentence |
| `same_paragraph` | ... from the same paragraph |
| `nearby_text` | ... from the nearest dated paragraph (at most 10 paragraphs away) |
| `sub_event_range` | earliest..latest date of the sub-event (`date` .. `date_end`) |
| `event_range` | earliest..latest date of the event (chapter) |

`date_source_text` is the verbatim text of the Date entity used. A forecast's `date` is when it was MADE;
the day it is a forecast FOR stays in `forecast_for` (the prompt asks for both). For a forecast, a Date
entity in its own sentence or paragraph is the TARGET day: it fills `forecast_for` when that is empty and
is never the `date`. The made-date comes only from `nearby_text` / `sub_event_range` / `event_range`,
over the Date entities that are neither on the target day nor in the target's paragraph, so `date`
never equals `forecast_for` with a context basis. A forecast aimed at a day before it was made is parked
(`forecast_before_made`). A `planning_requirement` takes the date of the planning statement from the
context. A stored forecast from before 2.31 (no `date_basis`) has its old date moved to `forecast_for`;
when the context has no other date, `date` stays equal to `forecast_for` with `date_basis` null (counted
`forecast_no_context` in `weather.repairs`, said in its note). A stored record with a date but no
DateID is linked to the Date entity of its OWN date first (`stated`, or `interval_match`), never to the
context's.

Providers (`weather_observations`) are asked only for a record whose `date_basis` is `stated`,
`same_sentence`, `same_paragraph` or `nearby_text`; the others are an expected skip (counted in the info
`weather.observations_skipped`). Each item's `query` records the `date_basis`.

A statement that cannot be dated even from its event's dates (or whose stated day has no Date entity) is
NOT written as a record and NOT dropped: Phase 2 parks it in `output/weather/.needs_date.json`
(`reason`, ids, the whole statement), Phase 3 lists stored records it cannot date there too (left
untouched), and ONE warning per run (`weather.needs_date`) names the file and the action (fix the dates
step for that chapter, then re-run Phase 2 weather). Entries are keyed on a hash of the whole statement
(sub-event, type, place, `forecast_for`, quote), so two distinct statements never collapse. An entry is
pruned once its record exists (Phase 2 wrote the statement, or the repair pass dated the record), and
the warning counts the entries live in the file (none: no warning). An entry parked by the repair pass
has no `statement` because its record file still exists: it carries the `WeatherID` instead. TODO: after `fix/logistics` and
`fix/images-date-place` merge, switch `weather_context` to the shared `date_context` module.

`location.PlaceID` / `place_name` of a statement that names no place come from its sub-event the same
way (`place_basis`: `stated`, `quote` = a place of the sub-event the quote names, `sub_event_only`); two
candidate places and no name in the quote leave the place empty. `location.latitude/longitude` are copied
from the place by Phase 3 after geocoding (Phase 2 runs before geocoding, so they were all null).

## Clock, wind, temperature, altitude (schema 2.31)

All read from the statement's own words (`src/extraction/weather_text.py`, deterministic; the prompt
asks the model for the text, code reads the numbers; a value the model gave is kept):

- `time_source` is set ONLY when the quote states whose clock ("German time" -> German, "Double British
  Summer Time" -> Allied, "Zulu" / "0200Z" -> Zulu, "local time" -> Local), with `time_source_basis:
  stated` and the words in `time_source_text`; else the side of the source document (series / book slug:
  "UNITED STATES ARMY ..." -> Allied) with `time_source_basis: inferred_from_source`; else null. It is
  NEVER copied from a Date record (that labelled another sentence: a US-written RAF forecast read
  "German") and never guessed German. TODO: an author-nationality field in the book metadata.
- `wind_speed_low/high/unit` from "fifteen to twenty knots", "25 to 31 knots", "20 miles an hour",
  "force 5" (beaufort); "up to 24 knots" / "did not exceed fifteen knots" state only a high; a number
  with no unit ("winds of 25 to") is no speed. `wind_direction` as written ("from the northeast").
- `temperature_text` is the temperature as written ("bitterly cold", "below freezing", "40 degrees");
  `temperature` / `temperature_unit` are filled from it only when it states a number AND a unit
  ("40 degrees Fahrenheit"; a bare "40 degrees" stays text).
- `wind_text`, `sea_state_text`, `visibility_text`, `cloud_text`, `tide_text`, `light_text`: the prompt
  says to ALWAYS fill each when the sentence mentions it.
- `altitude {value, value_high, unit, basis, text}`: a ground (Army) or sea observation is at ground
  level (`basis: ground_level_assumed`, 0 feet); an AIR observation (a linked unit that is an air force /
  bomber / fighter / squadron, or aircraft, bombers, "feet over", altitude, ceiling in the quote) takes a
  height ONLY from the text (`basis: stated`, the words in `text`, a range in `value`..`value_high`) and
  is null when none is stated, never assumed. Anti-aircraft and "air support" do not make an air
  observation.

## Providers (observations schema, 2.31)

`observations[]` items, one per provider and version, never merged or chosen between:

| `provider` | dataset | notes |
|---|---|---|
| `ghcnd_pinned` | GHCN-Daily, our pinned copy in S3 (PRIMARY: cheapest, no API call) | each element from the closest station that recorded it (`element_stations`); `version` is the pin |
| `noaa_cdo` | NOAA CDO API (GHCND) | needs `api.noaa_api_token`; breaker after 5 failures in a row |
| `open_meteo_archive` | ERA5 reanalysis via the Open-Meteo historical archive (1940+, free, no key) | `grid_point` is the model point the values are for |

Every item names `date`, `fetched_at`, `url`, `query` (PlaceID, coordinates, day) and `status` (`ok` /
`no_data` with `reason`; an outage records nothing and is asked again). Station answers carry `station`
(id, name, coordinates, distance, bearing) and `far_station` (farther than `ghcnd_max_station_km`).
`scripts/pin_ghcnd.py` reads NOAA's `ghcnd-version.txt` (now prose; the first
`<n>.<n>-upd|por-<yyyymmddhh>` token is the version).

Not implemented (docs/current/TODO.md): NOAA 20th Century Reanalysis; UK Met Office Daily Weather Reports
(scans, not an API); "actual weather for comparison" on forecasts.

## Back-links

`places` and `dates` carry `weather_mentions[]` ({WeatherID, EventID, Sub_eventID, observation_type,
date}), derived by `weather_repairs.link_weather` from the weather records (idempotent; removed when no
longer true; a target that has no record is counted `dangling` and warned once). Sub-events already
list their weather ids (`sub_event_links`).

---

## Known gaps / follow-ups

_None currently open._

### Resolved
- **Single weather prompt file** — the dead `prompts/weather.yaml` (which carried a
  legacy nested-object temperature shape, `{"value":15,"unit":"celsius"}`, contradicting the
  enforced flat `temperature` + `temperature_unit: C/F`) has been removed. The live batch
  path now uses `prompts/weather_batch.yaml` for BOTH the user template and the system
  prompt (previously it mixed `weather_batch.yaml`'s template with `weather.yaml`'s system
  prompt).
- **Date linking is interval-aware** — weather links a date by exact `date_start` OR by
  overlap with a date record's resolved interval (`resolved_earliest/latest`), and carries
  the date's `time_source` onto the weather record.
- **Dedup is PlaceID-first** — the weather dedup key is the canonical `PlaceID`
  (`{date}_pid_{PlaceID}`), so place aliases/spellings collapse to one file per place+date;
  falls back to the normalized name when unresolved (legacy name keys still match).
- **Place linking reuses the places library** — `_build_place_name_index` (alias-aware) +
  bounded matching; coordinates come from the resolved place record (weather never
  geocodes).

---

## Architecture

### Data Flow

```
Event File (JSON)
    ↓
Parsed chapter text → 3-paragraph windows (src/extraction/windows.py)
One Grok request per window (raw text only, no summary, no places list)
    ↓
Response: {window id: [mentions], ...}
    ↓
windows.attribute_found: settle each quote against the window text,
assign the real Sub-eventID (unsupported quote → dropped)
    ↓
For each mention:
    ↓
Normalize (_normalize_weather_mentions: drop a mention with no descriptive text at all)
    ↓
Find or Create Weather File (_find_or_create_weather):
   _settle_date first: the statement's exact date + its Date entity (stated), else the context
   (weather_context.choose_date); none -> parked in .needs_date.json, never written undated
   dedup key: {date}[_to_{date_end}]_pid_{PlaceID} (else normalized name), + _ev_{EventID} when the
   statement names no place, + _{observation_type} when not "observed"
   new file: DateID/date_basis, place (+ coordinates when already geocoded); NO provider call
   (Phase 3 asks every provider)
    ↓
Add Event Mention
    ↓
Update Index
```

**DateID Resolution:** DateID is resolved by matching the date string against the dates directory, not trusting LLM-provided IDs.

**Windows:** `_ask_weather` builds the chapter's windows from the parsed file (`windows.chapter_windows`; size from `WINDOW_PARAGRAPHS` / `extraction.window_paragraphs`, default 3) and sends one window per request (`_batch_extract_weather(..., chunk_size=1)`). Each statement is attributed to the real sub-event that holds its quote. A statement with no quote keeps its description as `original_text` (`_describe_unquoted`). Without a parsed file the sub-events are asked as before. Post-processing (coordinate lookup, API fetch, file creation) remains per-mention. A chapter with failed windows is not marked processed, so the failed windows are retried on the next run.

### Central Repository Structure

```
output/weather/
├── index.json                           # Weather lookup index
├── 19440606_Normandy_01KHYP2M.json     # D-Day weather
├── 19440701_Paris_01KHYP3N.json        # July 1 weather
└── ...
```

**Filename Format:** `{YYYYMMDD or undated}_{PlaceName}_{last 8 chars of WeatherID}.json`
(sanitized; a pure-`{WeatherID}.json` name if containment blocks it). Records are located only
through `index.json`, never by recomputing the name. `.processed_events.json` in the same directory
marks event files already extracted.

---

## Data Structure

### Weather File Schema

```json
{
  "WeatherID": "01ULID...",
  "date": "1944-06-06",
  "DateID": "01ULID...",
  "location": {
    "place_name": "Normandy",
    "PlaceID": "01ULID...",
    "latitude": 49.35,
    "longitude": -0.50
  },
  "source_type": "hybrid",
  "extracted_data": {
    "description": "Heavy overcast with rain",
    "temperature": null,
    "temperature_unit": null,
    "measurement_system": null,
    "precipitation_text": "light rain",
    "precipitation_amount": null,
    "precipitation_unit": null,
    "precipitation_type": "rain",
    "notable_impact": "Delayed air support",
    "original_text": "The weather on 6 June was overcast with light rain",
    "book": "Cross-Channel Attack",
    "author": "Gordon A. Harrison"
  },
  "observations": [
    {
      "provider": "ghcnd_pinned",
      "status": "ok",
      "data_type": "observed",
      "dataset": "GHCN-Daily",
      "version": "3.35-upd-2026121518",
      "date": "1944-06-06",
      "fetched_at": "2026-12-16T20:00:00+00:00",
      "url": "s3://<bucket>/reference/noaa-ghcnd/3.35-upd-2026121518/csv.gz/by_year/1944.csv.gz",
      "query": {"PlaceID": "01ULID...", "latitude": 49.37, "longitude": -0.88, "date": "1944-06-06"},
      "station": {"id": "UK000003740", "name": "SOUTHAMPTON", "distance_km": 118.2, "direction": "N"},
      "far_station": false,
      "values": {"temperature_high_c": 16.1, "precipitation_mm": 4.8},
      "raw": {"TMAX": 161, "PRCP": 48}
    },
    {
      "provider": "open_meteo_archive",
      "status": "ok",
      "data_type": "reanalysis",
      "dataset": "ERA5 via Open-Meteo historical archive",
      "date": "1944-06-06",
      "url": "https://archive-api.open-meteo.com/v1/archive?...",
      "grid_point": {"latitude": 49.38, "longitude": -0.93, "elevation": 0.0},
      "values": {"temperature_max_c": 16.2, "temperature_min_c": 12.8, "precipitation_mm": 4.8,
                 "windspeed_max_kmh": 23.2, "cloud_cover_percent": 91}
    }
  ],
  "event_mentions": [
    {
      "MentionID": "01ULID...",
      "Event_Name": "Operation Overlord",
      "EventID": "01ULID...",
      "Sub_event_Name": "D-Day landings",
      "Sub_eventID": "01ULID...",
      "book": "Cross-Channel Attack",
      "author": "Gordon A. Harrison",
      "series": "United States Army in World War II"
    }
  ]
}
```

**`source_type` values** (schema enum):
- `extracted` — narrative weather description only (no API data)
- `api_only` — provider data only (no narrative extraction; none written today)
- `hybrid` — both narrative description and provider data (set when an `observations` item is `ok`)

**Provenance layers:** `extracted_data` (narrative, with `original_text`/book),
`observations[]` (every provider's own answer, Phase 3; earlier records may carry `api_data` /
`noaa_observed`). A record may carry any combination; `temperature_unit` is normalized to the schema enum
`C`/`F` (`null` if unknown).

**Narrative vs. scientific measurements (both kept, non-redundant).** A quantity like
snowfall is captured in BOTH layers when available, and they are NEVER merged:
- *Narrative* (`extracted_data`): what the source document SAYS — `precipitation_text`
  (verbatim, e.g. "3 inches of snow") + parsed `precipitation_amount`/`precipitation_unit`
  (in/cm/mm)/`precipitation_type` ONLY when the source states a number (else text only;
  never fabricated).
- *Scientific* (`observations[]`, e.g. the `ghcnd_pinned` item's `values`): the station-OBSERVED measurement (e.g.
  `snowfall_mm: 81.3`) with full station provenance — `station.id` (GHCND code),
  `station.name` + coordinates (the resolved station place), `station.distance_km` (how far the
  station is from the requested place), `far_station`, `dataset`/`version` and `url`.
"3 inches of snow (narrative, Green Book)" and "81.3 mm observed (NOAA station X)" are
different claims from different authorities about the same event — both preserved and
attributable.

**NOAA is the unbiased quantitative baseline.** Combat narrative mentions weather only when
it is a *problem* (mud, grounding fog, frozen crossings) and is silent when weather is not a
factor — a clear 72 °F day goes unrecorded. Narrative silence therefore does NOT mean "no
weather"; it means "weather was not an obstacle." NOAA GHCND records every day's actual
conditions regardless of tactical relevance, so it (a) supplies the benign days the
narrative omits and (b) puts narrative claims in quantitative context. An
`observations` item can validly exist with no narrative weather mention. The full standard GHCND daily
element set is captured: `temperature_high/low/avg_c`, `precipitation_mm`, `snowfall_mm`,
`snow_depth_mm`, `wind_speed_ms`, `wind_gust_fastest2min/5sec_ms`,
`wind_dir_fastest2min/5sec_deg` (whichever the station reported that day; others `null`).

**All NOAA data is absorbed — nothing is dropped.** The request does not restrict
`datatypeid`, so NOAA returns every element the station reported. Common/queryable elements
are promoted to the named canonical fields above; **every** element (including ones not
pre-mapped — weather-type flags `WT**`, `WESD`, `PGTM`, soil/evaporation elements, etc.) is
also preserved verbatim in the item's `raw`, keyed by its raw GHCND datatype
code. New GHCND elements are captured automatically without a schema change.

**Station provenance — the GHCND code AND the resolved place are both preserved.** The
nearest station is often not the requested place (e.g. a St. Vith record may be sourced from
an Antwerp station ~140 km away). The record keeps the opaque `station_id`
(`GHCND:BE000006447`) **and** the station resolved to a readable place — `station_name`
(e.g. `ANTWERPEN/DEURNE, BE`) + `station_latitude`/`station_longitude` — plus
`station.distance_km`, the straight-line distance from the requested place to the station,
so a reader can judge how representative the observation is. Distance uses the shared
great-circle helper `src/utils/geo.haversine_km` (one implementation, also used by place
deduplication).

**Cross-references:**
- `DateID` → top-level `DateID` in `output/dates/*.json`
- `location.PlaceID` → top-level `PlaceID` in `output/places/*.json` (resolved via the
  places alias-aware index; `null` + `null` coordinates when unresolved/ungeocoded — geo
  is owned by the places subsystem, not fabricated here)

---

## Features

### 1. Central Repository

**One file per date+place combination:**
- Prevents duplication
- Enables cross-referencing
- Supports weather-based queries

### 2. Open-Meteo API Integration

**Historical Weather Data:**
- Temperature (max/min, °C)
- Precipitation (mm)
- Wind speed (km/h)
- Cloud cover (%)

**API Details:**
- Service: Open-Meteo Archive API
- URL: `https://archive-api.open-meteo.com/v1/archive`
- Free tier: No API key required
- Rate limit: Reasonable for batch processing
- Data availability: 1940-present

**Example API Call:**
```
GET https://archive-api.open-meteo.com/v1/archive
  ?latitude=49.18
  &longitude=-0.37
  &start_date=1944-06-06
  &end_date=1944-06-06
  &daily=temperature_2m_max,temperature_2m_min,precipitation_sum,windspeed_10m_max,cloud_cover_mean
```

### 3. Exact Dates Only for the API

`_exact_date` accepts only `YYYY-MM-DD`. A mention with an approximate, seasonal or missing date
is **kept as an undated record** (`date: ""`, one record per event, so statements of different events
never share a file), not dropped. Only exact-date records get an Open-Meteo fetch, a DateID and a
NOAA lookup, because the archive APIs need a day.
(`_filter_invalid_weather` / `_is_valid_weather_mention`, which rejected such mentions, remain in
the module but nothing calls them.)

### 4. Place Coordinate Lookup

**Automatic coordinate resolution** (`_lookup_coordinates`): the place name is matched against the
places alias-aware index (exact, whole-word containment, `SequenceMatcher >= 0.88`); the LLM-provided
`PlaceMentionID` is not used as an ID. Coordinates come from the matched place record; a `0.0/0.0`
placeholder counts as not geocoded.

**Fallback:** if the place is not found, `PlaceID` and coordinates are null, the Open-Meteo fetch is
skipped, and the mention is still saved.

### 5. Operational Impact Tracking

**Notable impacts extracted:**
- Visibility effects
- Mobility restrictions
- Operational delays
- Equipment performance

**Examples:**
- "Poor visibility delayed airborne operations"
- "Heavy rain made roads impassable"
- "Fog prevented air support"

### 6. Temperature Unit Handling

**Supports both systems:**
- Celsius (metric)
- Fahrenheit (imperial)

**Conversion:** API returns Celsius, original text may use Fahrenheit

---

## Configuration

### Enable Weather Extraction

```yaml
# config.yaml
weather:
  enabled: true                    # Enable weather extraction
  fetch_api_data: true            # Phase 3 also asks the Open-Meteo archive (ERA5, free, no key)
  ghcnd_max_station_km: 150       # a station farther than this is recorded with far_station true
  api_provider: "open-meteo"       # API provider
  cache_responses: true            # Cache API responses
  only_precise_dates: true         # Skip approximate dates
  timeout: 30                      # API timeout (seconds)
```

### Configuration Options

| Option | `config.yaml` | Description |
|--------|---------------|-------------|
| `weather.enabled` | `true` | Enable weather extraction (`phase2_extract._extract_weather`) |
| `weather.fetch_api_data` | `true` (unset: `false`) | Phase 3: also ask the Open-Meteo historical archive (the pinned GHCN-Daily copy and the NOAA API are asked regardless). When config omits the key the default is `false` (`phase3_enrich_data.FETCH_API_DATA_DEFAULT`) |
| `weather.ghcnd_accept_unverified_pin` | `false` | Use a pin whose MANIFEST has no SHA-256 (made before checksums existed; only a version dated on or before 2026-12-16). Default: such a pin is refused |
| `weather.noaa_max_calls_per_run` | `5000` | NOAA CDO calls per run (quota: 10,000 a day); the step stops before it |
| `weather.ghcnd_max_station_km` | `150` | A station farther than this from the place is recorded with `far_station: true` (never shown as local weather). Stations beyond `ghcnd.MAX_SEARCH_KM` (1000 km) are not recorded at all |
| `api.noaa_api_token` | `""` | NOAA CDO API key; without one the API provider is skipped (an expected skip, not an alert) |

`api_provider`, `cache_responses`, `only_precise_dates` and `timeout` appear in `config.yaml` but no
code reads them. Phase 2 no longer calls any weather API: the Phase 2 coordinate-less fetch it used to
make never ran (places are geocoded in Phase 3), and Phase 3 is the one owner of every provider call.


---

## Usage

### Run Phase 2

```bash
python3 phase2_extract.py
```

Weather runs first among the optional entity extractors (`_extract_optional_entities`: weather, equipment, logistics, casualties, supplemental), once per event file; an event already in `output/weather/.processed_events.json` is skipped unless `should_reprocess("weather")`.

### Programmatic

```python
from pathlib import Path
from src.grok_client import GrokClient
from src.extraction.weather_central import extract_weather_central

grok_client = GrokClient(cache_dir=Path("cache/api"))

extract_weather_central(
    event_file=Path("output/BreakoutAndPursuit/chapter1-event.json"),
    weather_dir=Path("output/weather"),
    grok_client=grok_client,
    places_dir=Path("output/places"),   # output/dates is read from places_dir.parent
    parsed_file=Path("output/BreakoutAndPursuit/chapter1-parsed.json"),
)
```

---

## Output Files

### Weather Files

**Location:** `output/weather/{YYYYMMDD}_{Place}_{ID}.json`

**Examples:**
- `19440606_Normandy_01KHYP2M.json`
- `19440701_Paris_01KHYP3N.json`

### Index File

**Location:** `output/weather/index.json`

Maps date+place keys to filenames.

---

## Integration

### With Events
- Reads event files for the real Sub-events
- Extracts weather from the raw paragraph windows and attributes each to a sub-event
- Links via EventID and Sub-eventID

### With Dates
- Links to DateID
- Requires exact dates
- Filters approximate dates

### With Places
- Links to PlaceID
- Uses coordinates for API calls
- Requires place in repository

---

## Error Handling

### Mention filtering

`_normalize_weather_mentions` drops a mention with no descriptive text in any content field
(`weather_description`, `description`, `condition`, `original_text`, `notable_impact`, precipitation,
wind, sea-state, visibility, cloud, tide or light text) and copies the first one found into
`weather_description`. Date problems do not drop a mention (see "Exact Dates Only"). A chapter
needs book and author provenance (`require_book_provenance`); without it the event raises.

### API Failures

**Graceful degradation:**
- API failure doesn't stop extraction
- Mention saved without API data
- Logged as warning
- Can be retried later

**Common failures:**
- Network timeout
- Invalid coordinates
- Date out of range (pre-1940)
- Rate limit exceeded

### Failed windows

Failed window calls are counted; the answered windows are saved and the event is NOT marked processed.
The function then raises `WeatherCallFailed`, so the failed windows are retried on the next run (a
re-run de-duplicates the answered ones by statement).

---

## Performance

### Caching

**Grok responses** are cached by `GrokClient` under cache type `weather`. Each provider's answer is
stored in the record's `observations` and is not asked again (idempotency key: provider + version);
NOAA API answers are also cached on disk per (station, day).

### API use

Open-Meteo needs no key: one request per observed record with a single day (1940+) and coordinates;
date+place deduplication keeps that count down. The pinned GHCN-Daily copy makes no API call (each year
file is streamed once for all the days wanted in it).

---

## Examples

### Example: D-Day Weather

**Input Text:**
```
"The weather on 6 June was overcast with light rain and strong winds. 
Visibility was poor, delaying airborne operations."
```

**Output (weather file):**
```json
{
  "WeatherID": "01ULID...",
  "date": "1944-06-06",
  "DateID": "01ULID...",
  "location": {
    "place_name": "Normandy",
    "PlaceID": "01ULID...",
    "latitude": 49.35,
    "longitude": -0.50
  },
  "source_type": "hybrid",
  "extracted_data": {
    "description": "overcast with light rain and strong winds",
    "temperature": null,
    "temperature_unit": null,
    "measurement_system": null,
    "precipitation_text": "light rain",
    "precipitation_amount": null,
    "precipitation_unit": null,
    "precipitation_type": "rain",
    "notable_impact": "Poor visibility delayed airborne operations",
    "original_text": "The weather on 6 June was overcast with light rain and strong winds",
    "book": "Cross-Channel Attack",
    "author": "Gordon A. Harrison"
  },
  "observations": [
    {
      "provider": "ghcnd_pinned",
      "status": "ok",
      "data_type": "observed",
      "dataset": "GHCN-Daily",
      "version": "3.35-upd-2026121518",
      "date": "1944-06-06",
      "fetched_at": "2026-12-16T20:00:00+00:00",
      "url": "s3://<bucket>/reference/noaa-ghcnd/3.35-upd-2026121518/csv.gz/by_year/1944.csv.gz",
      "query": {"PlaceID": "01ULID...", "latitude": 49.37, "longitude": -0.88, "date": "1944-06-06"},
      "station": {"id": "UK000003740", "name": "SOUTHAMPTON", "distance_km": 118.2, "direction": "N"},
      "far_station": false,
      "values": {"temperature_high_c": 16.1, "precipitation_mm": 4.8},
      "raw": {"TMAX": 161, "PRCP": 48}
    },
    {
      "provider": "open_meteo_archive",
      "status": "ok",
      "data_type": "reanalysis",
      "dataset": "ERA5 via Open-Meteo historical archive",
      "date": "1944-06-06",
      "url": "https://archive-api.open-meteo.com/v1/archive?...",
      "grid_point": {"latitude": 49.38, "longitude": -0.93, "elevation": 0.0},
      "values": {"temperature_max_c": 16.2, "temperature_min_c": 12.8, "precipitation_mm": 4.8,
                 "windspeed_max_kmh": 23.2, "cloud_cover_percent": 91}
    }
  ],
  "event_mentions": [
    {
      "MentionID": "01ULID...",
      "Event_Name": "Operation Overlord",
      "EventID": "01ULID...",
      "Sub_event_Name": "D-Day landings",
      "Sub_eventID": "01ULID...",
      "book": "Cross-Channel Attack",
      "author": "Gordon A. Harrison",
      "series": "United States Army in World War II"
    }
  ]
}
```

---

## API Reference

### `extract_weather_central()`

Extract weather from an event file and add to the central repository (one Grok request per
3-paragraph window). **This is the live entry point** (the older per-sub-event
`extract_weather` was removed).

**Signature:**
```python
def extract_weather_central(
    event_file: Path,
    weather_dir: Path,
    grok_client: GrokClient,
    places_dir: Path,
    parsed_file: Optional[Path] = None,
    max_retries: int = 3,
) -> Optional[Path]
```

Returns `weather_dir` when at least one mention was written, else `None`.

**Parameters:**
- `event_file` (Path): `*-event.json` file.
- `weather_dir` (Path): central weather directory (`output/weather/`).
- `grok_client` (GrokClient): initialized client.
- `places_dir` (Path): places repo for alias-aware PlaceID + coordinate lookup; `output/dates` is taken as `places_dir.parent / "dates"`.
- `parsed_file` (Path, optional): parsed file for book metadata.
- `max_retries` (int): retries per batch call.

### Phase 3 weather step — `enrich_weather_observations()`

`src/enrichment/weather_observations.py`, wired in `phase3_enrich_data._weather_steps`, AFTER geocoding.
Order: `weather_repairs` (`src/extraction/weather_repairs.repair_weather`: coordinates from the PlaceID,
the statement's words, clock, altitude, date/place from the context), `noaa_weather` (this function:
every provider), `weather_links` (`link_weather`: back-links on places and dates).

Only OBSERVED records with a single day and real coordinates are asked (a zero or missing latitude /
longitude is an un-geocoded placeholder). Forecasts and planning requirements are not observations: no
provider data is attached to them (decision 2026-12-16; a forecast's "actual weather for comparison" at
`forecast_for` is a TODO). Skips that are expected (forecast / planning / range) are one `observe_info`;
records with no coordinates are ONE warning per run with the action. Each provider has its own
idempotency key (`provider`, `version`), so a re-run asks nobody again and a newer GHCN-Daily pin ADDS
an item beside the older one.

---

---

## Troubleshooting

### No weather being extracted

**Check:**
1. Weather enabled in config: `weather.enabled: true`
2. Event file has weather mentions in text
3. Dates are exact (YYYY-MM-DD format)
4. API key not required for Open-Meteo

### No `observations` on a record

**Check (the Phase 3 summary line `OBSERV weather.observations` counts each provider):**
1. The record is `observed` (not a forecast / planning requirement), has a single `date` (no `date_end`)
   and coordinates (`weather.observations_no_coordinates` names the first few that have none: geocode
   their place, or fix `location.PlaceID`)
2. `ghcnd.not_pinned` was warned: run `scripts/pin_ghcnd.py --apply` once (an S3 write the owner
   approves); the other providers still ran
3. `weather.fetch_api_data: true` for Open-Meteo; `api.noaa_api_token` for the NOAA API
4. `weather.open_meteo_halted` / `noaa.halted`: five failed calls in a row stopped that provider for
   the run (nothing is recorded for an outage; the next run asks again)

### Approximate dates

An approximate or missing date is no longer an undated record: the date comes from the context (see
below), so every record has a `date` and a `DateID`. Only a record with a single day (no `date_end`) is
sent to the providers; a range-dated record (`sub_event_range` / `event_range`) is not.

---

## Related Documentation

- [Events Extraction](../events/README.md)
- [Dates Extraction](../dates/README.md)
- [Places Extraction](../places/README.md)
- [Configuration](../../core/CONFIGURATION.md)
- [Error Handling (archived 2026-03 spec)](../../../archive/contextmanagement/Specs/error_handling.md)

## Phase 3 Enrichment

**Step 6/6 (runs when `output/weather/` exists; the NOAA API part only with a non-empty
`api.noaa_api_token`, the pinned-copy part only when the copy is pinned).** The providers' answers are
recorded in `observations` (above); `enrich_weather_with_noaa` and the per-file stamping of
`noaa_observed` were removed. See [Phase 3 Enrichment](../../core/PHASE3_ENRICHMENT.md).


## Provider politeness and integrity (review fixes)

- **Open-Meteo**: at most one request a second (`weather_observations.OPEN_METEO_MIN_INTERVAL`, shared
  `MinIntervalLimiter`), the project's descriptive User-Agent (`wikimedia_client.USER_AGENT`, which names
  a contact), `Retry-After` honoured on HTTP 429 (a wait over 120 s leaves Open-Meteo for the run), the
  request pins `models=era5` and `timezone=GMT` (both in the item's `query`), a 400 / 404 is recorded as
  `no_data` with its reason so it is not asked again. The free tier is non-commercial: see TODO.md.
- **NOAA CDO**: the token header never follows a redirect (3xx is an outage); calls are counted against
  the per-run cap; a 400 is recorded as `no_data`; it is not asked before 1940 nor when the pinned copy
  already answered from a station within `ghcnd_max_station_km`; `source_url` is URL-encoded.
- **Provider bodies**: read through `fetch_provenance.capped_json` (at most 2 MB); a body that is not a
  JSON object is an outage; every value is a finite number or null.
- **Pinned GHCN-Daily**: an object with no SHA-256 in `MANIFEST.json` is refused (fail closed, see
  `weather.ghcnd_accept_unverified_pin`); reads are pinned to the verified ETag (`IfMatch`).
  `scripts/pin_ghcnd.py` trusts S3's checksum on first use (NOAA publishes none), compares the source's
  ETag and size before and after each copy (aborts on change), and never overwrites a pinned version
  without `--force` (`MANIFEST.json` is written with `If-None-Match: *`).
- **Text readings**: wind speeds are read from the quote only when the model supplied a `wind_text`;
  "Task Force 34" and "making 15 knots" are not winds; an altitude needs an altitude / ceiling /
  "feet over" word, or "at N feet" in a sentence with a flying verb; a temperature range is not one value.

# Map Features Schema (design — for review)

**Status:** ENFORCED and WIRED (D23, 2026-12-01) — `src/schemas/map_features_output.py` (strict,
`additionalProperties: False`, 2.25), validated by `tests/test_map_features_schema.py`.
**Pipeline:** Phase 3 step `map_features` (`src/extraction/map_features`) reads every map that
`map_link_source` judged relevant and legible and has no `features_provenance`: a legend call
(`prompts/map_features_legend.yaml`), then one call for a small image or a 2x2 tile grid
(`prompts/map_features_tile.yaml`), through the batch queue. `src/extraction/map_feature_links`
finds or creates the places, units (people_groups) and dates the labels name through the shared
writers (`entity_writers`; a new place or unit gets the same Grokipedia / Wikipedia lookup as any
other, a new place is geocoded by the Phase 3 cascade), adds a `map_mentions` entry to each, writes
`output/map_features/<MapID>.json`, and marks the Map record (`features_provenance`). Step
`map_feature_coordinates` (after the late geocode pass) builds the geometry from the places'
coordinates. `scripts/read_map_features.py` reads one local image (asks before spending; links
nothing). `src/extraction/map_unit_match` is the symbology-narrowed unit matcher.

**What a map links.** Each feature's `map_mentions` entry ties its unit, places and days together on
every record it names. Example: "502 PIR" drawn at Bastogne, "19-23 Dec", with an arrow Bastogne ->
Longchamps -> Champs on 24-25 Dec:
- the 502 PIR group gets a `unit_position` mention (`PlaceIDs`: [Bastogne], `DateIDs`: the five days)
  and a `movement` mention (`PlaceIDs`: the path in order, `DateIDs`: 24 and 25 Dec);
- Bastogne gets the position (`GroupID`, `DateIDs`) and the movement (`GroupID`, `sequence` 0);
  Longchamps and Champs get the movement (`sequence` 1 and 2);
- each day 19-25 Dec gets the mention (`GroupID`, `PlaceIDs`): a day record that existed is
  updated, a missing one created (date records are one per day).
A unit, line or area is dated by its own printed date, else its legend symbol's, else the map's own
date; a place, river or road only by its own printed date. A unit's side ("friend" / "hostile") is
kept on the feature only: it is relative to the map's maker. A label names a unit when it has a
number ("18 VG") or a word of three or more letters that is not a Roman numeral ("VII Corps"); a
bare tick or numeral ("XX", "VII") does not.

**Once, and complete.** A map is marked read (`features_provenance`) only when its features file was
stored and every record it names was made and names the map; otherwise the next run redoes it from
the cached vision answers (no new spend; the same FeatureIDs, a mention never written twice) and
`map_features.incomplete` alerts. One map may create at most 60 new places, units and dates each
(`map_features.too_many_new_records` alerts past it). A book-scoped Phase 3 run downloads all places,
units and dates while a map is due (`ecs_entrypoint._download_map_link_targets`), so an existing record
of another book is updated, not made again; a record a map makes is registered in the map's book
manifest. The step is off until `map_features.enabled` is set (paid vision).

**Where a map's places are (2026-12-02).** A printed name is matched against the map's own context
first: the places the passages citing the map name (a Green Book chapter's `references`), the
place a web map was found for, and the map's places already geocoded. From those comes the map's
area (`src/utils/geocode_context`: a centre, a radius that ignores strays, the most common country,
and the map's title / sector / operation text). The area is seeded by the context; a place the map names joins it
only when it is inside that context area, so a same-name place elsewhere cannot pull it away (with no
context, the map's matched places make it and strays outside are dropped). The area's centre, radius
and the places it came from are logged on `map_features.read`. A same-name place far outside that
area is not linked (counted as `far_matches`); a new place is named "Champs, Belgium" when the plain name is
taken by that other place, and carries `geocode_context`. The geocoder uses it: Nominatim prefers
results inside the area (`viewbox`, `bounded=0`: a bias, never a restriction), the Grok geocoder is
told the area, and a result far outside it from any geocoder is demoted below the confidence
threshold (the next geocoder is tried; if none does better the place is flagged low confidence,
never given the wrong coordinates).

**Dates.** A printed day or span links every day: "16-19 DEC", "30 Nov-2 Dec", "Nov 30 - Dec 2,
1944", "28 Dec 44 - 2 Jan 45", "5 and 6 Dec" (a year written on either end is used; a year known only from
the map or its legend is the start's, so "28 Dec - 2 Jan" on a 1944 map runs into 1945). A year is
written as 1930-1949 or '39-'45; a time ("1200 hrs") is not a year, and a month is only a real
month name ("5 Marching" is no date). One map creates at most 400 new day records (alerted). A span longer than a year
is alerted (`map_features.span_too_long`) and not linked; an impossible or backwards span links
nothing. A span is never cut to its ends.

**Book figures.** A map that is the book's own figure (`contentrepository/<book>/_figures/...`) is
read from our copy (base64), with the same map_vision prompt and provenance as a web map
(`depicted_provenance.image_url` then holds the figure's storage key, not a web URL); only a figure
of the map's own book is read.

**Merges and limits.** A dedup merge repoints `map_features` files
and `map_mentions` like any other reference (`dedup.merge.update_event_refs`); the Review UI's merge
leaves them to the merge pointers (`id_aliases`), as for other entities. Legend text read from the
map is sent to the tile calls fenced as data. Images over 40 M pixels are not decoded.

**Purpose:** Hold the *interior* of a historical map (units, places, boundaries, routes,
fortifications) extracted by Grok vision, as a **unified, deduplicated** feature set that
(a) links to our entity graph (PlaceID / GroupID / DateID), (b) carries provenance +
confidence, and (c) renders directly on an OpenStreetMap/Leaflet/Mapbox client.

---

## Design basis: adapt, don't invent

We base this on three existing standards and extend them to our needs:

- **GeoJSON** (RFC 7946) — the container. `FeatureCollection` of `Feature`s with
  `geometry` (`Point` / `LineString` / `Polygon`). Any GIS/OSM client reads it as-is.
- **TacticalJSON** (spatialillusions) — GeoJSON profile for military overlays; property
  names mirror **MIL-STD-2525D / NATO APP-6**. Its spec explicitly says *"any other
  properties can be added"* — so our extensions stay spec-compliant and remain renderable
  by `milsymbol` / `orbat-mapper`.
- **2525/APP-6 text modifiers** — canonical field names reused verbatim where they fit:
  `sidc`, `uniqueDesignation`, `higherFormation`, `additionalInformation`, `dtg`.

What is **novel** (not in any precedent) is extracting this from a *raster map image*; the
schema is the well-trodden part.

---

## The honest coordinate model (load-bearing)

Grok vision reads **printed labels**, not pixel-georeferenced geometry. Therefore:

- Coordinates come from the **resolved PlaceID's gazetteer location** (OSM Nominatim →
  Grok cascade), NEVER from measuring the symbol's pixels.
- Point features (towns, named features) geolocate precisely. Unit positions / arrows /
  boundaries inherit coordinates from their **named anchors** (approximate, by design).
- Every geometry records `coordinate_source` ∈
  `{placeid_gazetteer, anchor_place, none}` — **never** `map_pixels`.
- `coordinates` are `null` until the anchor Place is geocoded. Null over fake. (Mirrors the
  weather `null`-coord convention.)

---
## Foreign-language maps (translation)

Captured foreign-language maps (e.g. German *Lage Ost* / *Feindlage West* operational
sheets) are **not** run through the document ingestion translator (`src/ingestion/
translation.py`) — that path is for OCR'd text documents. Instead the vision pass itself
translates, with `scripts/proto_map_vision.py --translate`:

- Every label is returned **verbatim + English/modern equivalent**: the FeatureCollection
  gains `title_en`, each legend item gains `meaning_en`, and each place feature carries its
  English/modern name in `properties.additionalInformation`.
- **Place resolution falls back to the English/modern name** when the verbatim foreign label
  misses — this is what makes resolution work for exonyms (`Lüttich`→Liège, `Köln`→Cologne,
  `Straßburg`→Strasbourg, `Antwerpen`→Antwerp).
- On a *Feindlage* (enemy-situation) map the plotted units are the **German assessment of
  Allied forces** — the prompt is told this, and the resulting `source: map` claims are kept
  distinct from (and may legitimately conflict with) Allied/Green Book ground truth.

**Measured** on a German *Feindlage West* (7 Dec 1944) Western-Front sheet: labels/legend
translated correctly; **10/21 places resolved** to the Western-ETO corpus via the
English-name fallback (vs ~0 for an Eastern-Front sheet); units 6/38 (German-notation labels
for Allied formations are a harder match). Schema fields `title_en` / legend `meaning_en` are
enforced in `map_features_output.py`.


## Shape

```json
{
  "type": "FeatureCollection",
  "MapID": "01ULID...",
  "map_number": "MAP III",
  "map_title": "The Ardennes: German Penetration, 16-19 December 1944",
  "legend": [
    {
      "symbol_description": "solid red line",
      "meaning": "front line, end of 16 December",
      "DateID": "01ULID...",
      "confidence": 0.8
    }
  ],
  "scale_text": "SCALE 1:... / verbatim scale-bar text if printed",
  "features": [
    {
      "type": "Feature",
      "geometry": { "type": "Point", "coordinates": [6.33, 50.25] },
      "properties": {
        "feature_kind": "unit_position",

        /* --- provenance (source-is-authority) --- */
        "original_label": "1 SS Pz",
        "source": "map",
        "MapID": "01ULID...",
        "confidence": 0.62,
        "legend_key": "solid red line",
        "tile_id": "q2",
        "coordinate_source": "anchor_place",

        /* --- entity-graph links (null if unresolved; never guessed) --- */
        "PlaceID": "01ULID...",
        "GroupID": "01ULID...",
        "PersonID": null,
        "DateID": "01ULID...",

        /* --- 2525/APP-6 text modifiers (verbatim reuse) --- */
        "sidc": "SHGPUCAA-------",
        "uniqueDesignation": "1 SS Pz",
        "higherFormation": "I SS Pz Corps",
        "additionalInformation": null,
        "dtg": "1944-12-16",

        /* --- derived tactical semantics (2525/APP-6 aligned) --- */
        "affiliation": "hostile",
        "echelon": "division",
        "posture": "attack"
      }
    }
  ]
}
```

### `feature_kind` enum
`place | unit_position | unit_boundary | route | fortification | river | road | railroad |
elevation | front_line`

- `place` → `Point` → resolves to **PlaceID** (Tier-1).
- `unit_position` → `Point` → **GroupID** + anchor **PlaceID** + posture/affiliation/echelon.
- `unit_boundary` / `front_line` → `LineString` → anchored by a sequence of named places.
- `route` → `LineString` → **GroupID**, ordered named-place anchors, `dtg`/DateID (Tier-2).
- `fortification` (West Wall) / `river` / `road` / `railroad` → `Point`/`LineString`.

Top-level fields in the enforced schema that the sketch above omits: `title_en`, `elevation_scale`,
`distance_scale`, `covered_places` (PlaceIDs), `date_range` (`earliest`/`latest`), `resolution_report`
(prototype diagnostics), and legend `date_text` / `meaning_en`. `geometry` may be null.

### Field groups
| Group | Fields | Notes |
|---|---|---|
| Provenance | `original_label`, `source="map"`, `MapID`, `confidence`, `legend_key`, `tile_id`, `coordinate_source` | source is authority; verbatim label always kept |
| Entity links | `PlaceID`, `GroupID`, `PersonID`, `DateID` | resolved via shared libs; `null` when below confidence floor |
| 2525/APP-6 modifiers | `sidc`, `uniqueDesignation`, `higherFormation`, `additionalInformation`, `dtg` | names reused verbatim from the standard |
| Tactical semantics | `affiliation` (friend/hostile/neutral/unknown), `echelon`, `branch`, `posture` (attack/defend/axis) | 2525/APP-6 aligned enums; `posture` is Tier-2 |

---

## Why this satisfies the requirements

- **Unified result set** — tiles are an internal recall mechanism; cross-tile duplicates
  collapse on the resolved entity (PlaceID/GroupID) with `tile_id` + position as tiebreaker
  for same-name/different-location (the multi-"Roth" case). Output is one FeatureCollection.
- **places + people_groups integration** — every feature resolves to PlaceID/GroupID as a
  map-sourced *mention* on the shared graph; the Roth-16-Dec cross-source join is a
  (PlaceID, DateID) lookup.
- **OSM overlay** — it already *is* GeoJSON; coordinates come from the resolved Place via
  the existing OSM-Nominatim/Grok geocode cascade. No pixel georeferencing.
- **Interoperable** — valid GeoJSON + TacticalJSON ⇒ consumable by `milsymbol`,
  `orbat-mapper`, QGIS, Leaflet/Mapbox without translation.
- **Provenance / non-redundancy** — `source:"map"` + `original_text`-equivalent
  (`original_label`) keep map facts distinct from text facts (same discipline as the
  weather narrative-vs-NOAA split).

---

## Open questions (as of the enforced schema; question 3 is still open)

1. Confirm the `feature_kind` enum covers the Green Book series (anything to add/drop?).
2. Confidence floor for auto-resolving PlaceID/GroupID (suggest reuse the weather/equipment
   matcher thresholds — ~0.88 name match) before falling back to `null` + verbatim label.
3. Do we store the FeatureCollection on the existing map record (new `map_features` key) or
   as a sibling `output/map_features/<MapID>.json`? (`map_features` is registered as a flat entity dir
   in `src/utils/schema_registry.py:33` and `map_registration.load_map_extents` reads a sibling dir; no
   writer exists yet. Leaning sibling — keeps the catalog
   record small and lets the overlay layer be regenerated independently.)

---

## Measured results — live Tier-1 run on Map III (`scripts/proto_map_vision.py`)

Global legend pass + 2x2 overlapping tiles + merge + resolve-then-dedup, against the live
corpus (3457 places, ~4035 people_groups name-forms):

| Layer | Result |
|---|---|
| map_number / title / legend | 100% — "MAP III", full title, all 5 dated legend entries |
| places extracted | 72 (deduped from 83 across tiles) |
| **places resolved → PlaceID** | **47/72 (65%)**; 25 null (verbatim kept, not guessed) |
| units extracted | 28 (deduped), affiliation ~100% correct, echelon mostly correct |
| **units resolved → GroupID** | **0/28** — see finding below |

**Key finding — unit nomenclature mismatch (not a logic bug).** The entities exist, but the
map uses tactical abbreviations while people_groups uses doctrinal/narrative names:

| Map label | people_groups entity |
|---|---|
| `18 VG` | `18th Volksgrenadier Division` |
| `423 INF` | `423d Infantry` / `423d Regiment` |
| `7 AD` | `7th Armored` |
| `CCA 7` | `CC-A, 7th Armored Division` |
| `106` | `106th Inf Div` |

An exact lookup can't bridge these. **Units need a map-abbreviation expander**
(`VG→Volksgrenadier Division`, `AD→Armored Division`, `CC→Combat Command`, `INF→Infantry`,
ordinal `106→106th`), directly analogous to the existing `equipment_disambiguation` curated
+ learned alias stores. Places integrate well today; units are blocked on this translation
layer. This is the primary thing the prototype surfaced.

**Other rough edges:** dense-cluster OCR noise on a few labels (`106 XX 28`, `II30 560.VG`)
— the division symbol (`XX`) bleeding into text; a cleanup/normalization pass + resolution
confidence floor handle these.

---

## Tier-2 probe — dated movement layer (one tile, live)

Given the dated legend, Grok extracted MOVEMENT as structured `unit × from→to × date ×
posture` relations and dated front lines:

- **10 movements** on one tile, e.g.
  - `18 VG | hostile | attack | Ormont → Roth | 16-19 DEC`
  - `14 CAV | friend | defend | Roth → Kobscheid`
  - `1 SS | hostile | attack | Hallschlag → Losheim | 16-19 DEC`
  - `422 INF | friend | axis | Schonberg → Oberlascheid | 18-19 DEC`
- **3 dated front lines** with the named places each passes near (US positions 15 Dec vs 19
  Dec; West Wall anchored at Bleialf/Grosslangenfeld/Ormont).

**The `18 VG → Roth, 16-19 Dec` + `14 CAV defend Roth` lines are the flagship Roth-16-Dec
cross-source use-case answered directly from the map.** Tier-2 is substantially reachable;
gated mainly on (a) the unit-nomenclature expander (same blocker as Tier-1 units) and (b)
tile-seam merging for arrows whose origin is off-tile. Minor OCR artifacts (Hallschlag,
Weckerath) as expected.

**Conclusion:** Green Book maps yield Tier-1 strongly today and Tier-2 (dated operational
movement) with the unit-expander + seam-merge. Tier-3 (survey geometry) stays out by design
(coordinates via resolved PlaceID, never pixels).

---

## Reverse registration — map as a backdrop (`archive/src/extraction/map_registration.py`)

The complement to forward extraction: a map advertises a coverage **extent** =
`covered_places` (resolved PlaceIDs) × `date_range` (from the dated legend). Any narrative
entity (person, casualty, logistics, equipment) resolved to a `(PlaceID, DateID)` INSIDE
that extent gets a back-link `maps:[{MapID, association: spatial_temporal_coverage}]` — even
though the map never names it. The join is the entity graph, so it is immune to map-OCR
fuzziness and needs no unit-nomenclature resolution.

- Extent is derived by `proto_map_vision.derive_extent` (Map III → 49 covered places,
  1944-12-15 .. 1944-12-19).
- `register_entity_to_maps(record, extents, dateid_to_iso)` tests place membership + date
  range; place-only maps (no range) match on place alone; a dated map requires an in-range
  date (null date → no link). Never mutates files (report mode).

**Measured (honest):** the mechanism is proven on the user's flagship example — "Sgt Smith,
DSC, St. Vith, 16 Dec 1944" registers to Map III; a 22-Dec date or an off-map place both
correctly produce no link. BUT running it against the current `output/` corpus yields **0
real registrations**: the ingested narrative (e.g. casualties around Le Mans / 9 Aug) is
from a different sector than Map III's Ardennes extent — there is simply no entity at those
places+dates yet. The pass will light up once Bulge-sector narrative is ingested. Validated
by 5 deterministic tests in `archive/tests/test_map_registration.py`.

---

## Chandra vs. Grok (measured on the identical Map III) — recommendation

Both tools were run on the SAME Map III: Grok via the prototype, Chandra via the deployed
GPU pipeline (`wwii-chandra`, DPI 300, on-demand).

| | Chandra (GPU OCR) | Grok vision |
|---|---|---|
| Title + legend text | ✓ | ✓ |
| Elevation + distance scales | ✓ | ✓ *(after prompt fix — see below)* |
| Places | ~3, in prose | **74 enumerated** (47 → PlaceID) |
| Units | ~4, in prose | **27** with affiliation + echelon |
| Affiliation / dated movement | prose only ("red arrows = German attacks") | **structured** (`18 VG → Roth 16-19 Dec`) |
| Output form | caption/alt-text + webp crops | typed GeoJSON features |
| Infra cost | GPU Batch: NAT + 7 VPC endpoints + GPU instance (~10 min/page), mandatory teardown | one HTTPS call (key only) |

**The only thing Chandra captured that Grok initially missed — the elevation/distance
scales — was a prompt omission, not a capability gap.** After adding scales to the legend
prompt, Grok returns them verbatim:
`elevation_scale: "ELEVATIONS IN METERS 0 400 500 600 AND ABOVE"`,
`distance_scale: "0 1 2 3 MILES / 0 1 2 3 KILOMETERS"` — matching Chandra.

**Recommendation: Grok alone for the map interior.**
- Chandra adds no structured/relational data (architectural: it captions, it does not
  enumerate/relate), and its one incremental read (scales) is replicable in Grok for free.
- The tandem roughly doubles the moving parts (GPU pipeline + teardown) per map for a
  marginal, replicable gain.
- **Reserve Chandra for its real job** — prose pages and tables (Paddle/PP-StructureV3 for
  2-D tables), where it is the deployed, correct tool.
- **Revisit the tandem only for degraded/hand-drawn maps** where Grok's label OCR
  measurably fails (the prototype's "106 XX 28" noise is the signal). On clean Green Book
  maps that bottleneck did not appear. Tandem value scales with source degradation.


## Live check — The la Fière Bridgehead, 9 June 1944 (2026-12-02)

One Green Book figure (1055x1330, one tile; 2 vision calls a read, grok-4.20-0309-reasoning from a
local `.env` override, not the config's model), read three times while the tile prompt was fixed:

| | read 1 (first prompt) | read 3 (current prompt) |
|---|---|---|
| legend | 3 items, "Positions, evening 9 June" | same |
| places | 16 (Merderet also as a place) | 15; "Haute-Gueutteville" misread "Haute-Gueuville" (fuzzy match 0.91 to the chapter's place) |
| units | 12, incl. "Col Millett" as a unit and 505/507 as positions | 9; commanders Millett, Timmes, Shanley attached to their units |
| boundaries | none | 505\|507 and 325\|508 |
| movements | none | 4, each with its unit and places in order |
| still wrong | | 1/508 placed at la Fière (it holds near Haute-Gueutteville); the 3/325 arrow reversed (it attacks west, la Fière -> Cauquigny); these vary between reads |

The prompt now explains how these maps draw boundaries ("505 / III / 507"), arrows, commanders
and "TO <place>" road labels; a unit whose label is one side of a boundary and that sits on it or
nowhere is that boundary's label (dropped, logged as `map_features.boundary_labels`).

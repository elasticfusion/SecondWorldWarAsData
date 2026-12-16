"""Strict output schema for weather files (output/weather/*.json)."""

from src.schemas._common import event_mentions_field
from src.schemas import (
    METADATA_PROPERTIES,
    date_field,
    entity_version,
    enum_field,
    make_nullable,
    ulid_field,
)

WIND_SPEED_UNITS = ["knots", "mph", "kmh", "ms", "beaufort"]
# 2.31: how the record's date was found (src/extraction/weather_context): ``stated`` = the
# statement's own date; the others come from the sub-event / event context. ``interval_match``:
# the statement's own date, linked to a Date entity that only COVERS that day (a resolved interval),
# not one that starts on it.
DATE_BASES = [
    "stated",
    "interval_match",
    "same_sentence",
    "same_paragraph",
    "nearby_text",
    "sub_event_range",
    "event_range",
]
# 2.31: every provider's answer for the place and day, one item each, never merged or chosen
# between (``src/enrichment/weather_observations``).
OBSERVATION_PROVIDERS = ["ghcnd_pinned", "noaa_cdo", "open_meteo_archive"]
_OBSERVATION_ITEM = {
    "type": "object",
    "required": ["provider", "status", "date", "fetched_at", "query"],
    "additionalProperties": False,
    "properties": {
        "provider": enum_field(OBSERVATION_PROVIDERS),
        "status": enum_field(["ok", "no_data"]),
        "data_type": enum_field(["observed", "reanalysis"], nullable=True),
        # the dataset and its version (GHCN-Daily pin version; ERA5 via Open-Meteo)
        "dataset": make_nullable("string"),
        "version": make_nullable("string"),
        "date": {"type": "string"},
        "fetched_at": {"type": "string"},
        "url": make_nullable("string"),
        # what was asked: the place's PlaceID, the coordinates used and the day
        "query": {"type": "object"},
        # GHCN / NOAA: the station that answered (id, name, coordinates, distance from the place,
        # bearing, 16-point direction); ``far_station`` = farther than weather.ghcnd_max_station_km:
        # recorded, never shown as the place's own weather
        "station": {"type": ["object", "null"]},
        "far_station": {"type": ["boolean", "null"]},
        "element_stations": {"type": ["object", "null"]},
        # reanalysis: the model grid point the values are for
        "grid_point": {"type": ["object", "null"]},
        "values": {"type": ["object", "null"]},
        "raw": {"type": ["object", "null"]},
        "reason": make_nullable("string"),
    },
}
ALTITUDE_UNITS = ["feet", "meters"]
ALTITUDE_BASES = ["ground_level_assumed", "stated"]
TIME_SOURCE_BASES = ["stated", "inferred_from_source"]

# Text-as-written condition fields (+ stated wind numbers), shared by extracted_data and each
# event mention so every mention keeps its OWN evidence.
# 2.x: an observation the source gives no verbatim quote for keeps original_text null and says so;
# ``window`` = the paragraph range it was found in (asked about), not a paragraph that states it.
_QUOTE_PROVENANCE = {
    "quote_status": enum_field(["unquoted"], nullable=True),
    "window": {
        "type": ["object", "null"],
        "additionalProperties": False,
        "properties": {"start": {"type": "integer"}, "end": {"type": "integer"}},
    },
}

_CONDITION_FIELDS = {
    "wind_text": make_nullable("string"),
    "wind_speed_low": make_nullable("number"),
    "wind_speed_high": make_nullable("number"),
    "wind_speed_unit": enum_field(WIND_SPEED_UNITS, nullable=True),
    "wind_direction": make_nullable("string"),
    "sea_state_text": make_nullable("string"),
    "visibility_text": make_nullable("string"),
    "cloud_text": make_nullable("string"),
    "tide_text": make_nullable("string"),
    "light_text": make_nullable("string"),
}

WEATHER_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "version": entity_version("weather"),
    "title": "Weather Output File",
    "type": "object",
    "required": ["WeatherID", "date", "DateID", "location", "source_type"],
    "additionalProperties": False,
    "properties": {
        **METADATA_PROPERTIES,
        "WeatherID": ulid_field(),
        # 2.31: REQUIRED. YYYY-MM-DD (or YYYY-MM): never empty. A range (sub_event_range /
        # event_range basis) is ``date`` .. ``date_end``.
        "date": {"type": "string", "minLength": 4},
        "date_end": make_nullable("string"),
        # 2.31: REQUIRED. The Date entity ``date`` belongs to; ``date_basis`` says how it was found
        # and ``date_source_text`` is the verbatim text of that Date entity (null: the statement's
        # own date, or a range).
        "DateID": ulid_field(),
        "date_basis": enum_field(DATE_BASES, nullable=True),
        "date_source_text": make_nullable("string"),
        # 2.31: a forecast's TARGET date, when the text states it (``date`` is when it was made)
        "forecast_for": make_nullable("string"),
        # 2.31: whose clock the times are in (German / Allied / Zulu / Local). Set ONLY from the
        # statement's own words (basis "stated", the words in ``time_source_text``) or, failing
        # that, the side of the source document (basis "inferred_from_source"); never copied from
        # a date record and never guessed.
        "time_source": make_nullable("string"),
        "time_source_basis": enum_field(TIME_SOURCE_BASES, nullable=True),
        "time_source_text": make_nullable("string"),
        # 2.31: height of the observation. Ground / sea: ground level assumed (basis
        # "ground_level_assumed"); an AIR observation: only a height the text states (basis
        # "stated", the words in ``text``), else null (never assumed).
        "altitude": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "value": make_nullable("number"),
                # the upper end of a stated range ("10,000 to 12,000 feet"); null otherwise
                "value_high": make_nullable("number"),
                "unit": enum_field(ALTITUDE_UNITS, nullable=True),
                "basis": enum_field(ALTITUDE_BASES),
                "text": make_nullable("string"),
            },
        },
        "location": {
            "type": "object",
            "required": ["place_name"],
            "additionalProperties": False,
            "properties": {
                "place_name": {"type": "string"},
                "PlaceID": {"type": ["string", "null"]},
                # 2.31: how the place was found: ``stated`` (the statement's name resolved to a
                # place), ``quote`` (a place of its sub-event the quote names) or ``sub_event_only``
                "place_basis": enum_field(
                    ["stated", "quote", "sub_event_only"], nullable=True
                ),
                # null = not yet geocoded (honest) rather than a fake 0.0 sentinel.
                # Coordinates are owned/populated by the places geocoding subsystem.
                "latitude": {"type": ["number", "null"]},
                "longitude": {"type": ["number", "null"]},
            },
        },
        "source_type": enum_field(["extracted", "api_only", "hybrid"]),
        "extracted_data": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "description": make_nullable("string"),
                "temperature": make_nullable("number"),
                "temperature_unit": {
                    "type": ["string", "null"],
                    "enum": ["C", "F", None],
                },
                # 2.31: the temperature as the text states it ("bitterly cold", "below
                # freezing", "40 degrees"); ``temperature`` / ``temperature_unit`` are read from it
                # only when it states a number and a unit
                "temperature_text": make_nullable("string"),
                "measurement_system": make_nullable("string"),
                # NARRATIVE precipitation as the SOURCE states it (distinct from the
                # scientific noaa_observed measurement — both are kept, non-redundant).
                # precipitation_text is the verbatim phrase ("3 inches of snow"); the parsed
                # amount/unit/type are populated ONLY when the source gives a number
                # (null otherwise — vague narrative is preserved, never fabricated).
                "precipitation_text": make_nullable("string"),
                "precipitation_amount": make_nullable("number"),
                "precipitation_unit": enum_field(["in", "cm", "mm"], nullable=True),
                "precipitation_type": enum_field(
                    ["snow", "rain", "sleet", "hail", "mixed"], nullable=True
                ),
                "notable_impact": make_nullable("string"),
                "original_text": make_nullable("string"),
                "book": make_nullable("string"),
                "author": make_nullable("string"),
                # 2.25: what KIND of statement this is - a forecast or a planning requirement
                # ("a low tide at dawn was needed") is never stored as observed weather.
                "observation_type": enum_field(
                    ["observed", "forecast", "planning_requirement"], nullable=True
                ),
                # 2.25: sea / air conditions as the SOURCE states them (amphibious and naval
                # narratives describe weather mostly as wind, sea state and tide). Numbers only
                # when the text gives them.
                **_CONDITION_FIELDS,
                **_QUOTE_PROVENANCE,
            },
        },
        "api_data": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "provider": enum_field(["open-meteo"]),
                "data_type": enum_field(["reanalysis"]),
                "retrieved_at": {"type": "string"},
                "temperature_max_c": make_nullable("number"),
                "temperature_min_c": make_nullable("number"),
                "precipitation_mm": make_nullable("number"),
                "windspeed_max_kmh": make_nullable("number"),
                "cloud_cover_percent": make_nullable("integer"),
                "raw_response": make_nullable("object"),
            },
        },
        "noaa_observed": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                "temperature_high_c": make_nullable("number"),
                "temperature_low_c": make_nullable("number"),
                "temperature_avg_c": make_nullable("number"),
                "precipitation_mm": make_nullable("number"),
                "snowfall_mm": make_nullable("number"),
                "snow_depth_mm": make_nullable("number"),
                "wind_speed_ms": make_nullable("number"),
                "wind_gust_fastest2min_ms": make_nullable("number"),
                "wind_gust_fastest5sec_ms": make_nullable("number"),
                "wind_dir_fastest2min_deg": make_nullable("number"),
                "wind_dir_fastest5sec_deg": make_nullable("number"),
                # Passthrough: EVERY raw GHCND element NOAA returned, keyed by its
                # datatype code (e.g. WT01, WESD, PGTM). Nothing is dropped; elements
                # not promoted to a named field above are preserved here verbatim.
                "raw_elements": {"type": ["object", "null"]},
                "station_id": {"type": "string"},
                "station_name": make_nullable("string"),
                "station_latitude": make_nullable("number"),
                "station_longitude": make_nullable("number"),
                "station_distance_km": make_nullable("number"),
                # 2.26 (D25-N): from the pinned GHCN-Daily copy, each element comes from the
                # CLOSEST station that recorded it that day. The station fields above are the
                # nearest of those; ``element_stations`` names the station of every element
                # (id, name, coordinates, distance, bearing and 16-point direction FROM the
                # place TO the station: the reader judges validity); ``ghcnd_version`` is the
                # data's version (part of every value's provenance).
                "station_bearing_deg": make_nullable("number"),
                "station_direction": make_nullable("string"),
                "ghcnd_version": make_nullable("string"),
                "element_stations": {"type": ["object", "null"]},
                "source": enum_field(["noaa_cdo", "noaa_ghcnd_pinned"]),
                "source_url": {"type": "string"},
                "pinned_key": make_nullable("string"),
                "data_type": enum_field(["observed"]),
            },
        },
        # 2.31: what each provider answered for this place and day (observed records only; see
        # ``OBSERVATION_PROVIDERS``). ``api_data`` / ``noaa_observed`` above are the earlier
        # single-provider blocks: no longer written, kept readable.
        "observations": {"type": ["array", "null"], "items": _OBSERVATION_ITEM},
        "event_mentions": event_mentions_field(
            "EventID",
            # ONE spelling across entities (weather 2.29; was ``Sub-eventID``, which the
            # writer never used, so the written key went unvalidated).
            "Sub_eventID",
            "Event_Name",
            "Sub_event_Name",
            "book",
            "author",
            "series",
            "original_text",
            # 2.25: each mention keeps its own statement (the record's extracted_data
            # holds the first one; later mentions' text was lost before).
            weather_description=make_nullable("string"),
            observation_type=enum_field(
                ["observed", "forecast", "planning_requirement"], nullable=True
            ),
            temperature_text=make_nullable("string"),
            **_CONDITION_FIELDS,
            **_QUOTE_PROVENANCE,
        ),
        "enrichment_status": enum_field(["enriched", "not_found"], nullable=True),
        "last_enrichment_search": date_field(nullable=True),
    },
}

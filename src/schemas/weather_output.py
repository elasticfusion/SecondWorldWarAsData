"""Strict output schema for weather files (output/weather/*.json)."""

from src.schemas import (
    METADATA_PROPERTIES,
    date_field,
    entity_version,
    enum_field,
    make_nullable,
    ulid_field,
)

WIND_SPEED_UNITS = ["knots", "mph", "kmh", "ms", "beaufort"]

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
    "required": ["WeatherID", "date", "location", "source_type"],
    "additionalProperties": False,
    "properties": {
        **METADATA_PROPERTIES,
        "WeatherID": ulid_field(),
        "date": {"type": "string"},  # Allows YYYY-MM-DD, YYYY-MM, and date ranges
        "DateID": ulid_field(nullable=True),
        # Carried from the linked date record (German/Allied/Zulu/Local); the weather date
        # is interpreted in this zone.
        "time_source": make_nullable("string"),
        "location": {
            "type": "object",
            "required": ["place_name"],
            "additionalProperties": False,
            "properties": {
                "place_name": {"type": "string"},
                "PlaceID": {"type": ["string", "null"]},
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
        "event_mentions": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "properties": {
                    "MentionID": ulid_field(nullable=True),
                    "EventID": ulid_field(),
                    # ONE spelling across entities (weather 2.29; was ``Sub-eventID``, which the
                    # writer never used, so the written key went unvalidated).
                    "Sub_eventID": ulid_field(nullable=True),
                    "Event_Name": make_nullable("string"),
                    "Sub_event_Name": make_nullable("string"),
                    "book": make_nullable("string"),
                    "author": make_nullable("string"),
                    "series": make_nullable("string"),
                    # 2.25: each mention keeps its own statement (the record's extracted_data
                    # holds the first one; later mentions' text was lost before).
                    "weather_description": make_nullable("string"),
                    "original_text": make_nullable("string"),
                    "observation_type": enum_field(
                        ["observed", "forecast", "planning_requirement"], nullable=True
                    ),
                    **_CONDITION_FIELDS,
                    **_QUOTE_PROVENANCE,
                },
            },
        },
        "enrichment_status": enum_field(["enriched", "not_found"], nullable=True),
        "last_enrichment_search": date_field(nullable=True),
    },
}

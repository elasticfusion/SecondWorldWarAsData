"""P9: a stored geocode carries when/what/who (timestamp, query, OSM id + ODbL, Grok model + id)."""

import json

from unittest.mock import MagicMock

from src.enrichment import places_grok_geocode as g
from src.schemas.places_output import PLACES_OUTPUT_SCHEMA


def _osm(**kw):
    base = dict(
        found=True,
        latitude=50.7,
        longitude=6.0,
        confidence=0.9,
        source="osm",
        external_ids=[
            "https://www.openstreetmap.org/relation/62644",
            "https://www.wikidata.org/wiki/Q1017",
        ],
        query="Aachen",
    )
    base.update(kw)
    return g.GeocodeResult(**base)


def test_osm_hit_records_licence_object_and_time():
    place = {"name": "Aachen"}
    assert g._apply_result(place, _osm()) == "geocoded"
    assert place["geocode_license"] == "ODbL"
    assert "OpenStreetMap" in place["geocode_attribution"]
    assert place["geocode_osm_type"] == "relation"
    assert place["geocode_osm_id"] == 62644
    assert place["geocode_query"] == "Aachen"
    assert place["geocoded_at"].endswith("+00:00")
    assert "geocode_model" not in place and "geocode_request_id" not in place


def test_osm_without_object_url_stores_no_invented_id():
    place = {}
    g._apply_result(place, _osm(external_ids=[]))
    assert place["geocode_license"] == "ODbL"
    assert "geocode_osm_id" not in place and "geocode_osm_type" not in place


def test_grok_hit_records_model_and_request_id():
    client = MagicMock()
    client._get_model.return_value = "grok-x"
    client.extract_json.return_value = json.loads(
        '{"found": true, "latitude": 50.7, "longitude": 6.0, "confidence": 0.9}'
    )
    result = g.geocode_place("Aachen", {}, client)
    place = {}
    g._apply_result(place, result)
    assert place["geocode_model"] == "grok-x"
    assert (
        "geocode_request_id" not in place
    )  # MagicMock id is not a string: none stored
    assert place["geocode_query"] == "Aachen"
    assert "geocode_license" not in place and "geocode_osm_id" not in place


def test_non_string_model_is_not_stored():
    client = MagicMock()  # _get_model returns a MagicMock, not a real model name
    client.extract_json.return_value = json.loads(
        '{"found": true, "latitude": 1.0, "longitude": 2.0, "confidence": 0.9}'
    )
    place = {}
    g._apply_result(place, g.geocode_place("X", {}, client))
    assert "geocode_model" not in place


def test_regeocode_clears_previous_osm_values():
    place = {}
    g._apply_result(place, _osm())
    g._apply_result(
        place, _osm(source="grok", external_ids=[], model="m", request_id="r")
    )
    assert "geocode_license" not in place and "geocode_osm_id" not in place
    assert place["geocode_model"] == "m"


def test_cascade_fills_query_for_geocoder_that_gave_none():
    hit = _osm(query=None)
    out = g.cascade_geocoder(lambda n, p, c: hit)("Aachen", {}, None)
    assert out.query == "Aachen"


def test_schema_accepts_new_optional_properties():
    props = (
        PLACES_OUTPUT_SCHEMA["properties"]
        if "properties" in PLACES_OUTPUT_SCHEMA
        else {}
    )
    for k in (
        "geocoded_at",
        "geocode_query",
        "geocode_model",
        "geocode_request_id",
        "geocode_osm_type",
        "geocode_osm_id",
        "geocode_license",
        "geocode_attribution",
    ):
        assert k in props


def test_grok_request_id_stored_only_when_the_client_has_one():
    client = MagicMock()
    client._get_model.return_value = "grok-x"
    client.request_id_for.return_value = "RID1"
    client.extract_json.return_value = json.loads(
        '{"found": true, "latitude": 50.7, "longitude": 6.0, "confidence": 0.9}'
    )
    place = {}
    g._apply_result(place, g.geocode_place("Aachen", {}, client))
    assert place["geocode_request_id"] == "RID1"
    client.request_id_for.return_value = None
    place = {}
    g._apply_result(place, g.geocode_place("Aachen", {}, client))
    assert "geocode_request_id" not in place


def test_default_model_name_is_not_stored():
    client = MagicMock()
    client._get_model.return_value = "default"
    client.extract_json.return_value = json.loads(
        '{"found": true, "latitude": 1.0, "longitude": 2.0, "confidence": 0.9}'
    )
    place = {}
    g._apply_result(place, g.geocode_place("X", {}, client))
    assert "geocode_model" not in place


def test_non_geocoded_outcomes_clear_stale_provenance():
    stale = {
        "geocoded_at": "2020-01-01T00:00:00+00:00",
        "geocode_query": "old",
        "geocode_license": "ODbL",
        "geocode_model": "m",
        "geocode_request_id": "r",
    }
    outcomes = [
        g.GeocodeResult(found=False),
        g.GeocodeResult(found=True, latitude=1.0, longitude=2.0, confidence=0.0),
        g.GeocodeResult(found=False, transient=True),
        g.GeocodeResult(found=True, latitude=999.0, longitude=2.0, confidence=0.9),
    ]
    for result in outcomes:
        place = dict(stale)
        g._apply_result(place, result)
        assert not set(stale) & set(place), result


def test_provenance_kept_when_the_place_keeps_its_coordinates():
    place = {
        "coordinates": {"latitude": 5.0, "longitude": 6.0},
        "geocode_source": "osm",
        "geocode_license": "ODbL",
    }
    g._clear_geocode_provenance(place)
    assert place["geocode_license"] == "ODbL"

"""PR3 guard: the weather providers are never asked about a MISSING coordinate or the (0, 0)
placeholder of an un-geocoded place. A half-set pair is missing; a lone 0.0 on one axis is a real
coordinate (the equator, the prime meridian). The record is counted (``no_coordinates``) and named
in the one warning.
"""

import json

import pytest

from src.enrichment import weather_observations as wo
from tests.weather_fixtures import weather_record


def _wf(tmp_path, loc):
    rec = weather_record(location={"place_name": "x", "PlaceID": None, **loc})
    f = tmp_path / "w.json"
    f.write_text(json.dumps(rec), encoding="utf-8")
    return f


@pytest.mark.parametrize(
    "loc",
    [
        {"longitude": 6.08},
        {"latitude": 50.0},
        {"latitude": 0.0, "longitude": 0.0},
        {"latitude": None, "longitude": None},
    ],
)
def test_a_missing_or_zero_coordinate_is_skipped_and_counted(tmp_path, loc):
    _wf(tmp_path, loc)
    wanted, skips, sample = wo.select_wanted(tmp_path)
    assert wanted == [] and skips["no_coordinates"] == 1 and sample == ["w.json"]


def test_real_coords_are_wanted(tmp_path):
    _wf(tmp_path, {"latitude": 50.78, "longitude": 6.08})
    (w,) = wo.select_wanted(tmp_path)[0]
    assert (w.lat, w.lon, w.date) == (50.78, 6.08, "1944-06-06")


@pytest.mark.parametrize(
    "loc", [{"latitude": 0.0, "longitude": 6.08}, {"latitude": 50.0, "longitude": 0.0}]
)
def test_a_zero_on_one_axis_is_a_real_coordinate(tmp_path, loc):
    _wf(tmp_path, loc)
    (w,) = wo.select_wanted(tmp_path)[0]
    assert (w.lat, w.lon) == (loc["latitude"], loc["longitude"])

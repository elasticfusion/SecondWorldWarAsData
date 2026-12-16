"""Deterministic readings of a weather statement's own words (owner 2026-12-16): wind speed and
direction, temperature, whose clock, altitude; and the producer (``weather_central``) that fills
what the model left empty."""

import pytest

from src.extraction import weather_central as wc
from src.extraction import weather_text as wt


@pytest.mark.parametrize(
    "text,low,high,unit",
    [
        ("a gusty wind of fifteen to twenty knots", 15, 20, "knots"),
        ("winds of 25 to 31 knots", 25, 31, "knots"),
        ("a wind of 20 miles an hour", 20, 20, "mph"),
        ("wind 30 km/h", 30, 30, "kmh"),
        ("wind force 5 to 6", 5, 6, "beaufort"),
        ("Beaufort force 4 wind", 4, 4, "beaufort"),
        ("winds of twenty-five knots", 25, 25, "knots"),
        ("wind 12 m/s", 12, 12, "ms"),
        ("a wind of 31 knots velocity", 31, 31, "knots"),
    ],
)
def test_wind_speed_from_the_words(text, low, high, unit):
    got = wt.parse_wind(text, None)
    assert (got["wind_speed_low"], got["wind_speed_high"], got["wind_speed_unit"]) == (
        low,
        high,
        unit,
    )


def test_up_to_and_at_least_state_one_end_only():
    up = wt.parse_wind("wind force up to 24 knots", None)
    assert (up["wind_speed_low"], up["wind_speed_high"]) == (None, 24)
    cap = wt.parse_wind("the wind did not exceed fifteen knots", None)
    assert (cap["wind_speed_low"], cap["wind_speed_high"]) == (None, 15)
    floor = wt.parse_wind("winds of at least 30 knots", None)
    assert (floor["wind_speed_low"], floor["wind_speed_high"]) == (30, None)


def test_a_number_without_a_unit_is_not_a_wind_speed():
    assert wt.parse_wind("Winds then of 25 to", None) == {}
    assert wt.parse_wind(None, "The wind blew hard. 25 men landed.") == {}


@pytest.mark.parametrize(
    "text,direction",
    [
        ("a wind from the northeast", "from the northeast"),
        ("gusty wind blowing from the west at fifteen knots", "from the west"),
        ("a northwest wind", "northwest"),
        (
            "northerly gales",
            None,
        ),  # a gale with no 'wind' word: the phrase is kept as written
    ],
)
def test_wind_direction_as_stated(text, direction):
    got = wt.parse_wind(text, None).get("wind_direction")
    assert got == direction or (direction is None and got in (None, "northerly"))


QUOTE_WIND = "It rained. The wind blew at fifteen to twenty knots from the northeast."


def test_the_quote_is_read_only_when_the_model_found_a_wind_text():
    got = wt.parse_wind("strong winds", QUOTE_WIND)
    assert (got["wind_speed_low"], got["wind_speed_high"]) == (15, 20)
    assert got["wind_direction"] == "from the northeast"
    assert (
        wt.parse_wind(None, QUOTE_WIND) == {}
    )  # no wind_text: no guess from the quote


@pytest.mark.parametrize(
    "quote",
    [
        "Task Force 34 ran into a gale.",
        "Ships making 15 knots in a rising gale.",
        "The convoy was steaming at a speed of 12 knots into a gale.",
        "Naval Force 5 sailed in a gale.",
        "Light winds; the fleet made good 15 knots.",
    ],
)
def test_ships_and_task_forces_are_not_the_wind(quote):
    assert wt.parse_wind("gale", quote).get("wind_speed_unit") is None


def test_a_beaufort_force_is_only_zero_to_twelve_and_a_speed_must_be_near_a_wind_word():
    assert wt.parse_wind("force 7 gale", None)["wind_speed_low"] == 7
    assert wt.parse_wind("force 34", None) == {}
    far = "Gale warnings were out. The destroyers were refuelled by noon and sailed at 15 knots."
    assert wt.parse_wind("gale", far) == {}
    assert (
        wt.parse_wind("gale", "A gale of 40 knots hit the beaches.")["wind_speed_high"]
        == 40
    )


@pytest.mark.parametrize(
    "text,expected",
    [
        ("40 degrees Fahrenheit", (40, "F")),
        ("40°F", (40, "F")),
        ("minus 5 degrees centigrade", (-5, "C")),
        ("10 degrees below zero F", (-10, "F")),
        ("temperatures near 32 degrees Celsius", (32, "C")),
        ("40 degrees", None),  # a number with no stated unit
        ("5 to 10 degrees F", None),  # a range is not one temperature
        ("between 5 and 10 degrees Fahrenheit", None),
        ("5-10 degrees F", None),
        ("bitterly cold", None),
        ("below freezing", None),
    ],
)
def test_temperature_needs_a_number_and_a_unit(text, expected):
    assert wt.parse_temperature(text) == expected


def test_fill_text_fields_fills_only_what_is_empty():
    stmt = {
        "original_text": "The wind blew at 15 to 20 knots from the northwest.",
        "wind_text": "strong wind",
        "wind_speed_low": None,
        "wind_speed_high": None,
        "wind_speed_unit": None,
        "wind_direction": "NW",  # the model's value is kept
        "temperature": None,
        "temperature_text": "40 degrees Fahrenheit",
    }
    filled = wt.fill_text_fields(stmt)
    assert (stmt["wind_speed_low"], stmt["wind_speed_high"]) == (15, 20)
    assert stmt["wind_speed_unit"] == "knots" and stmt["wind_text"] == "strong wind"
    assert stmt["wind_direction"] == "NW"
    assert (stmt["temperature"], stmt["temperature_unit"]) == (40, "F")
    assert "wind_direction" not in filled
    assert wt.fill_text_fields(stmt) == []  # idempotent


def test_a_stated_temperature_is_not_overwritten():
    stmt = {
        "original_text": "x",
        "temperature": 3.0,
        "temperature_unit": "C",
        "temperature_text": "40 degrees Fahrenheit",
    }
    wt.fill_text_fields(stmt)
    assert (stmt["temperature"], stmt["temperature_unit"]) == (3.0, "C")


# ---- whose clock ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "quote,label,words",
    [
        ("At 0600 German time the first wave landed.", "German", "German time"),
        (
            "H-Hour was 0630 Double British Summer Time.",
            "Allied",
            "Double British Summer Time",
        ),
        ("The drop was set for 0200Z.", "Zulu", "0200Z"),
        ("Zulu time was used throughout.", "Zulu", "Zulu"),
        ("They crossed at 0500 local time.", "Local", "0500 local"),
    ],
)
def test_the_clock_is_set_only_from_the_words(quote, label, words):
    got = wt.time_source_for(quote, "UNITED STATES ARMY IN WORLD WAR II")
    assert got == {
        "time_source": label,
        "time_source_basis": "stated",
        "time_source_text": words,
    }


def test_no_stated_clock_takes_the_side_of_the_source_never_german_by_guess():
    stagg = "Group Captain Stagg of the RAF reported a marked change in the weather at Southwick."
    got = wt.time_source_for(
        stagg, "UNITED STATES ARMY IN WORLD WAR II", "USA-E-XChannel"
    )
    assert got == {
        "time_source": "Allied",
        "time_source_basis": "inferred_from_source",
        "time_source_text": None,
    }
    # a German record in an Allied book is not labelled German: nothing in the words says so
    assert (
        wt.time_source_for("German agents picked up signals.", "USA-E-X")["time_source"]
        == "Allied"
    )


def test_an_unknown_source_side_leaves_time_source_empty():
    assert wt.time_source_for("It rained.", "", None) == {
        "time_source": None,
        "time_source_basis": None,
        "time_source_text": None,
    }
    assert wt.infer_source_side("GER-Kriegstagebuch-OKW") == "German"
    assert wt.infer_source_side("Some Local History Society") is None


# ---- altitude -------------------------------------------------------------------------------------


def test_ground_observations_assume_ground_level():
    alt = wt.altitude_for(
        "Heavy seas swamped the DD tanks.",
        wt.is_air_operation("Heavy seas swamped the DD tanks."),
    )
    assert alt == {
        "value": 0,
        "value_high": None,
        "unit": "feet",
        "basis": "ground_level_assumed",
        "text": None,
    }


@pytest.mark.parametrize(
    "quote",
    [
        "The waves of six feet swamped the landing craft.",
        "The cloud base at 800 feet kept the bombers on the ground.",
        "Visibility of 500 feet in the haze delayed the bombing.",
    ],
)
def test_a_height_that_is_not_an_aircrafts_altitude_is_not_read(quote):
    assert wt.altitude_for(quote, True) is None


def test_altitude_words_anchor_the_height():
    assert wt.altitude_for("Altitude of 9,000 feet.", True)["value"] == 9000
    assert wt.altitude_for("Bombers at 8,000 feet over Caen.", True)["value"] == 8000
    assert wt.altitude_for("Fighters flew at 3,000 feet.", True)["value"] == 3000


def test_air_observations_take_a_stated_height_only():
    q = "Bombers flew at 10,000 feet over Paris in thick haze."
    assert wt.is_air_operation(q)
    alt = wt.altitude_for(q, True)
    assert (alt["value"], alt["unit"], alt["basis"]) == (10000, "feet", "stated")
    assert "10,000 feet" in alt["text"]
    assert (
        wt.altitude_for("The bombers were delayed by fog.", True) is None
    )  # never assumed


def test_a_stated_range_keeps_both_ends():
    alt = wt.altitude_for(
        "Visibility was eight miles with ceiling at 10,000 to 12,000 feet.", True
    )
    assert (alt["value"], alt["value_high"]) == (10000, 12000)


def test_air_is_decided_by_the_unit_or_the_quote():
    assert wt.is_air_operation("It rained.", "IX Bomber Command")
    assert wt.is_air_operation("The Luftwaffe fighters were grounded.")
    assert not wt.is_air_operation("anti-aircraft personnel left the breakwater")
    assert not wt.is_air_operation("Air support was prevented by bad weather.")
    assert not wt.is_air_operation(
        "The 101st Airborne Division jumped.", "101st Airborne Division"
    )


def test_record_fields_combines_clock_and_height():
    got = wt.record_fields(
        "Bombers at 8,000 feet over Caen.", ("UNITED STATES ARMY", "b", "a")
    )
    assert got["time_source"] == "Allied" and got["altitude"]["value"] == 8000


# ---- the producer ---------------------------------------------------------------------------------


def test_the_producer_fills_wind_and_temperature_the_model_left_empty():
    m = wc._normalize_weather_mention(
        {
            "place_name": "Channel",
            "weather_description": "rough",
            "original_text": "A gusty wind of fifteen to twenty knots from the northeast; 40 degrees Fahrenheit.",
            "wind_text": "gusty wind",
            "temperature_text": "40 degrees Fahrenheit",
        }
    )
    ed = wc._extracted_data(m, "B", "A")
    assert (ed["wind_speed_low"], ed["wind_speed_high"], ed["wind_speed_unit"]) == (
        15,
        20,
        "knots",
    )
    assert ed["wind_direction"] == "from the northeast"
    assert (ed["temperature"], ed["temperature_unit"], ed["temperature_text"]) == (
        40,
        "F",
        "40 degrees Fahrenheit",
    )
    assert wc._mention_statement(m)["temperature_text"] == "40 degrees Fahrenheit"


def test_the_prompt_states_the_rules():
    from src.utils.prompt_loader import load_prompt

    text = str(load_prompt("weather_batch"))
    for needle in (
        "temperature_text",
        "ALWAYS fill it when the sentence mentions wind",
        "forecast_for",
        "Do NOT label a time zone or an altitude yourself",
        "A number with no unit",
    ):
        assert needle in text, needle


@pytest.mark.parametrize(
    "text",
    [
        "wind speed of 20 knots",
        "winds at a speed of 20 knots",
        "a wind speed of 20 kts",
    ],
)
def test_a_wind_word_before_speed_of_keeps_it_a_wind(text):
    got = wt.parse_wind(text, None)
    assert (got["wind_speed_low"], got["wind_speed_unit"]) == (20, "knots")


@pytest.mark.parametrize(
    "text",
    [
        "Ships making 15 knots in a rising gale",
        "the convoy's speed of 8 knots in the wind",
        "The wind dropped, the fleet's speed of 8 knots held",
    ],
)
def test_a_ships_speed_with_no_wind_word_directly_before_it_is_not_a_wind(text):
    assert wt.parse_wind("wind", text).get("wind_speed_unit") is None


@pytest.mark.parametrize(
    "text,force",
    [
        ("force 6 winds", 6),
        ("wind force 6", 6),
        ("a force 8 gale", 8),
        ("force 5 to 6 breeze", 5),
    ],
)
def test_a_bare_force_counts_only_beside_a_wind_word(text, force):
    got = wt._beaufort(text)
    assert got is not None and got[0] == force and got[2] == "beaufort"


def test_a_force_that_is_a_unit_is_not_a_beaufort_force():
    text = "the assault force three miles out ... wind rising"
    assert wt._beaufort(text) is None
    assert wt.parse_wind("wind rising", text) == {}
    assert wt._beaufort("the assault force 4 of the division") is None

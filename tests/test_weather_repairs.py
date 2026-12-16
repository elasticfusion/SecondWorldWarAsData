"""Phase 3 weather repairs and back-links (deterministic, no Grok, no network): coordinates from the
PlaceID, a date + DateID from the context, whose clock / how high, a forecast's two dates, a record
that cannot be dated is listed (never refused into data loss), places and dates list their weather.
"""

import json
from pathlib import Path

import pytest

from src.extraction import weather_context as wctx
from src.extraction import weather_repairs as wr
from tests.weather_fixtures import DATE_ID, DATE_ID_2, weather_record

EVENT = "01M6W8ZCHP9A3NYBQSXBHDN9G4"
SUB1 = "01M6W8ZCHP9A3NYBQSXBHDN9G3"
SUB2 = "01M6W8ZCHP9A3NYBQSXBHDN9G5"
PLACE = "01M6W8ZCHP9A3NYBQSXBHDN9GD"
PLACE2 = "01M6W8ZCHP9A3NYBQSXBHDN9GE"
WID = "01M6W8ZCHP9A3NYBQSXBHDN9GC"
WID2 = "01M6W8ZCHP9A3NYBQSXBHDN9GF"

P1 = "On 6 June the assault began at Omaha Beach."
P2 = "The wind blew at fifteen to twenty knots from the northeast."
P3 = "Heavy seas swamped the DD tanks."


def _w(path: Path, rec: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec), encoding="utf-8")
    return path


def _rd(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _book(out: Path, dated_quote: str = P1, date: str = "1944-06-06") -> None:
    """One chapter: sub-event 1 has three paragraphs, one dated; sub-event 2 is undated."""
    _w(
        out / "content" / "B" / "c-event.json",
        {
            "Chapter": "C",
            "Event": {
                "EventID": EVENT,
                "Sub-events": [
                    {
                        "Sub-eventID": SUB1,
                        "Sub-event_fulltext": {
                            "Paragraph_001": dated_quote,
                            "Paragraph_002": P2,
                            "Paragraph_003": P3,
                        },
                    },
                    {
                        "Sub-eventID": SUB2,
                        "Sub-event_fulltext": {"Paragraph_004": "Nothing."},
                    },
                ],
            },
        },
    )
    _w(
        out / "dates" / f"{DATE_ID}.json",
        {
            "DateID": DATE_ID,
            "date_start": date,
            "event_mentions": [
                {"EventID": EVENT, "Sub_eventID": SUB1, "original_text": dated_quote}
            ],
        },
    )
    _w(
        out / "places" / f"{PLACE}.json",
        {
            "PlaceID": PLACE,
            "current_name": "Omaha Beach",
            "coordinates": {"latitude": 49.37, "longitude": -0.88},
            "event_mentions": [{"EventID": EVENT, "Sub_eventID": SUB1}],
        },
    )


def _mention(sub: str, quote: str, **extra) -> dict:
    return {
        "EventID": EVENT,
        "Sub_eventID": sub,
        "Event_Name": "E",
        "Sub_event_Name": "S",
        "book": "B",
        "author": "A",
        "series": "UNITED STATES ARMY IN WORLD WAR II",
        "original_text": quote,
        **extra,
    }


def _rec(out: Path, quote: str, sub: str = SUB1, **over) -> Path:
    base = {
        "date": "",
        "DateID": None,
        "date_basis": None,
        "location": {
            "place_name": "",
            "PlaceID": None,
            "latitude": None,
            "longitude": None,
        },
        "extracted_data": {
            "description": quote,
            "original_text": quote,
            "observation_type": "observed",
            "book": "B",
            "author": "A",
        },
        "event_mentions": [_mention(sub, quote)],
    }
    base.update(over)
    return _w(out / "weather" / f"{WID}.json", weather_record(**base))


# ---- the date -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "quote,basis",
    [
        (P1, "same_sentence"),  # the Date entity was extracted from this very sentence
        (P2, "nearby_text"),  # paragraph 2 is next to the dated paragraph 1
    ],
)
def test_an_undated_record_takes_its_date_and_dateid_from_the_context(
    tmp_path, quote, basis
):
    _book(tmp_path)
    f = _rec(tmp_path, quote)
    counts = wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert (rec["date"], rec["DateID"], rec["date_basis"]) == (
        "1944-06-06",
        DATE_ID,
        basis,
    )
    assert counts["date_from_context"] == 1 and counts["needs_date"] == 0


def test_same_paragraph_beats_nearby_text(tmp_path):
    two = P1 + " " + P2  # the date quote is the first sentence of the paragraph
    _book(tmp_path, dated_quote=P1)
    _w(
        tmp_path / "content" / "B" / "c-event.json",
        {
            "Chapter": "C",
            "Event": {
                "EventID": EVENT,
                "Sub-events": [
                    {"Sub-eventID": SUB1, "Sub-event_fulltext": {"Paragraph_001": two}}
                ],
            },
        },
    )
    f = _rec(tmp_path, P2)
    wr.repair_weather(tmp_path)
    assert _rd(f)["date_basis"] == "same_paragraph"


def test_a_sub_event_without_dates_takes_its_events_range(tmp_path):
    _book(tmp_path)
    _w(
        tmp_path / "dates" / f"{DATE_ID_2}.json",
        {
            "DateID": DATE_ID_2,
            "date_start": "1944-06-07",
            "date_end": "1944-06-09",
            "event_mentions": [
                {"EventID": EVENT, "Sub_eventID": SUB1, "original_text": "x"}
            ],
        },
    )
    f = _rec(tmp_path, "Nothing.", sub=SUB2)
    wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert rec["date_basis"] == "event_range"
    assert (rec["date"], rec["date_end"]) == ("1944-06-06", "1944-06-09")
    assert rec["DateID"] == DATE_ID  # the earliest Date entity


def test_no_date_anywhere_lists_the_record_and_leaves_it_alone(tmp_path, monkeypatch):
    from src.utils import observe as ob

    _book(tmp_path)
    (tmp_path / "dates" / f"{DATE_ID}.json").unlink()
    f = _rec(tmp_path, P2)
    before = f.read_text()
    warned = []
    monkeypatch.setattr(
        ob, "observe_warn", lambda s, e, **k: warned.append((e, k["note"]))
    )
    ob._counts.clear()
    counts = wr.repair_weather(tmp_path)
    assert (
        counts["needs_date"] == 1 and f.read_text() == before
    )  # never refused, never lost
    review = _rd(tmp_path / "weather" / wctx.NEEDS_DATE_FILE)["review"]
    assert review[0]["WeatherID"] == WID and review[0]["reason"] == "no_date_in_event"
    event, note = warned[0]
    assert event == "needs_date" and "Phase 2 weather" in note
    wr.repair_weather(tmp_path)  # a second pass: listed once, said once
    assert len(_rd(tmp_path / "weather" / wctx.NEEDS_DATE_FILE)["review"]) == 1
    assert len(warned) == 1


def _date_entity(out: Path, date_id: str, **fields) -> None:
    _w(out / "dates" / f"{date_id}.json", {"DateID": date_id, **fields})


def test_a_stored_date_keeps_its_value_and_gets_the_stated_basis(tmp_path):
    _book(tmp_path)
    _date_entity(tmp_path, DATE_ID_2, date_start="1944-06-05")
    f = _rec(tmp_path, P2, date="1944-06-05", DateID=DATE_ID_2)
    wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert (rec["date"], rec["DateID"], rec["date_basis"]) == (
        "1944-06-05",
        DATE_ID_2,
        "stated",
    )


DATE_ID_3 = "01M6W8ZCHP9A3NYBQSXBHDN9GH"
_FORECAST = {
    "description": P1,
    "original_text": P1,
    "observation_type": "forecast",
}


def test_an_old_forecast_whose_only_context_date_is_its_target_keeps_it_with_no_basis(
    tmp_path,
):
    """The real Stagg case: the sentence's Date entity IS the day it is for, so the made-date is
    unknown: date == forecast_for, date_basis null (never a context basis), counted."""
    _book(tmp_path)
    f = _rec(tmp_path, P1, date="1944-06-06", DateID=DATE_ID, extracted_data=_FORECAST)
    counts = wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert (rec["date"], rec["forecast_for"], rec["date_basis"]) == (
        "1944-06-06",
        "1944-06-06",
        None,
    )
    assert counts["forecast_no_context"] == 1 and counts["forecast_moved"] == 0
    before = f.read_text()
    again = wr.repair_weather(tmp_path)
    assert again["changed"] == 0 and f.read_text() == before  # still null, not "stated"


def test_an_old_forecast_takes_its_made_date_from_another_dated_paragraph(tmp_path):
    _book(tmp_path)
    _w(
        tmp_path / "dates" / f"{DATE_ID_3}.json",
        {
            "DateID": DATE_ID_3,
            "date_start": "1944-06-03",
            "event_mentions": [
                {"EventID": EVENT, "Sub_eventID": SUB1, "original_text": P2}
            ],
        },
    )
    f = _rec(tmp_path, P1, date="1944-06-06", DateID=DATE_ID, extracted_data=_FORECAST)
    counts = wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert rec["forecast_for"] == "1944-06-06"  # the old date: the day it is FOR
    assert (rec["date"], rec["DateID"], rec["date_basis"]) == (
        "1944-06-03",
        DATE_ID_3,
        "nearby_text",
    )
    assert rec["date"] != rec["forecast_for"] and counts["forecast_moved"] == 1
    before = f.read_text()
    assert wr.repair_weather(tmp_path)["changed"] == 0 and f.read_text() == before


def test_an_undated_forecast_gets_its_target_from_the_sentence_and_its_made_date_elsewhere(
    tmp_path,
):
    _book(tmp_path)
    _w(
        tmp_path / "dates" / f"{DATE_ID_3}.json",
        {
            "DateID": DATE_ID_3,
            "date_start": "1944-06-03",
            "event_mentions": [
                {"EventID": EVENT, "Sub_eventID": SUB1, "original_text": P2}
            ],
        },
    )
    f = _rec(tmp_path, P1, extracted_data=_FORECAST)
    wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert (rec["date"], rec["forecast_for"], rec["date_basis"]) == (
        "1944-06-03",
        "1944-06-06",
        "nearby_text",
    )


def test_a_stored_date_without_its_dateid_is_linked_to_its_own_date_entity(tmp_path):
    _book(tmp_path)
    f = _rec(tmp_path, P2, date="1944-06-06", DateID=None)
    counts = wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert (rec["date"], rec["DateID"], rec["date_basis"]) == (
        "1944-06-06",
        DATE_ID,
        "stated",
    )  # its OWN date, not the context's: the sentence date would also be 06-06 here
    assert counts["date_id_linked"] == 1 and counts["date_from_context"] == 0


def test_a_stored_date_is_not_replaced_by_a_context_date(tmp_path):
    _book(tmp_path)  # the context says 6 June ...
    _w(
        tmp_path / "dates" / f"{DATE_ID_2}.json",
        {"DateID": DATE_ID_2, "date_start": "1944-06-01"},
    )
    f = _rec(tmp_path, P2, date="1944-06-01", DateID=None)
    wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert (rec["date"], rec["DateID"]) == ("1944-06-01", DATE_ID_2)


def test_a_stored_date_with_no_date_entity_is_parked_with_its_reason(tmp_path):
    _book(tmp_path)
    f = _rec(tmp_path, P2, date="1944-05-01", DateID=None)
    before = f.read_text()
    counts = wr.repair_weather(tmp_path)
    assert counts["needs_date"] == 1 and f.read_text() == before
    review = _rd(tmp_path / "weather" / wctx.NEEDS_DATE_FILE)["review"]
    assert review[0]["reason"] == "no_date_entity"


def test_a_dateid_found_only_by_interval_is_not_called_stated(tmp_path):
    _book(tmp_path)
    _w(
        tmp_path / "dates" / f"{DATE_ID_2}.json",
        {
            "DateID": DATE_ID_2,
            "date_start": "1944-06",
            "resolved_earliest": "1944-06-01T00:00:00",
            "resolved_latest": "1944-06-30T23:59:59",
        },
    )
    unlinked = _rec(tmp_path, P2, date="1944-06-12", DateID=None)
    wr.repair_weather(tmp_path)
    rec = _rd(unlinked)
    assert (rec["DateID"], rec["date_basis"]) == (DATE_ID_2, "interval_match")


def test_a_parked_record_is_pruned_from_the_review_once_it_has_a_date(
    tmp_path, monkeypatch
):
    from src.utils import observe as ob

    warned = []
    monkeypatch.setattr(ob, "observe_warn", lambda s, e, **k: warned.append(e))
    ob._counts.clear()
    _book(tmp_path)
    date_file = tmp_path / "dates" / f"{DATE_ID}.json"
    saved = date_file.read_text()
    date_file.unlink()
    _rec(tmp_path, P2)
    wr.repair_weather(tmp_path)
    review_file = tmp_path / "weather" / wctx.NEEDS_DATE_FILE
    assert len(_rd(review_file)["review"]) == 1 and warned == ["needs_date"]
    date_file.write_text(saved)  # the dates step now has it
    ob._counts.clear()
    wr.repair_weather(tmp_path)
    assert _rd(review_file)["review"] == [] and warned == ["needs_date"]  # no new alert


def test_the_review_keeps_distinct_parked_records_apart(tmp_path):
    _book(tmp_path)
    (tmp_path / "dates" / f"{DATE_ID}.json").unlink()
    _rec(tmp_path, P2)
    _w(
        tmp_path / "weather" / f"{WID2}.json",
        weather_record(
            WeatherID=WID2,
            date="",
            DateID=None,
            date_basis=None,
            location={"place_name": "", "PlaceID": None},
            extracted_data={
                "description": P2,
                "original_text": P2,
                "observation_type": "forecast",
            },
            event_mentions=[_mention(SUB1, P2)],
        ),
    )
    wr.repair_weather(tmp_path)
    review = _rd(tmp_path / "weather" / wctx.NEEDS_DATE_FILE)["review"]
    assert len(review) == 2 and len({r["key"] for r in review}) == 2


def test_mentions_that_disagree_leave_the_record_level_height_and_clock_null(
    tmp_path,
):
    _book(tmp_path)
    air = "Bombers flew at 8,000 feet over Caen, 0600 German time."
    sea = "Heavy seas swamped the DD tanks, 0700 Zulu."
    f = _rec(
        tmp_path,
        air,
        date="1944-06-06",
        DateID=DATE_ID,
        date_basis="stated",
        time_source="German",
        event_mentions=[_mention(SUB1, air), _mention(SUB1, sea)],
    )
    counts = wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert rec.get("altitude") is None and rec.get("time_source") is None
    assert counts["time_source_cleared"] == 1
    assert wr.repair_weather(tmp_path)["time_source_cleared"] == 0


def test_mentions_that_agree_keep_their_common_value(tmp_path):
    _book(tmp_path)
    a, b = "Heavy seas, 0600 German time.", "Rough surf, 0700 German time."
    f = _rec(
        tmp_path,
        a,
        date="1944-06-06",
        DateID=DATE_ID,
        date_basis="stated",
        event_mentions=[_mention(SUB1, a), _mention(SUB1, b)],
    )
    wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert rec["time_source"] == "German" and rec["altitude"]["value"] == 0


# ---- places and coordinates -----------------------------------------------------------------------


def test_coordinates_come_from_the_places_geocode(tmp_path):
    _book(tmp_path)
    f = _rec(
        tmp_path,
        P1,
        date="1944-06-06",
        DateID=DATE_ID,
        date_basis="stated",
        location={
            "place_name": "Omaha Beach",
            "PlaceID": PLACE,
            "latitude": None,
            "longitude": None,
        },
    )
    assert wr.repair_weather(tmp_path)["coordinates"] == 1
    loc = _rd(f)["location"]
    assert (loc["latitude"], loc["longitude"]) == (49.37, -0.88)


def test_a_named_place_is_linked_and_a_nameless_one_takes_the_quotes_place(tmp_path):
    _book(tmp_path)
    f = _rec(
        tmp_path,
        P1,
        date="1944-06-06",
        DateID=DATE_ID,
        date_basis="stated",
        location={"place_name": "omaha beach", "PlaceID": None},
    )
    wr.repair_weather(tmp_path)
    loc = _rd(f)["location"]
    assert (loc["PlaceID"], loc["place_basis"]) == (PLACE, "stated")
    f2 = _rec(
        tmp_path, P1, date="1944-06-06", DateID=DATE_ID, date_basis="stated"
    )  # no name
    wr.repair_weather(tmp_path)
    loc = _rd(f2)["location"]
    assert (loc["PlaceID"], loc["place_name"], loc["place_basis"]) == (
        PLACE,
        "Omaha Beach",
        "quote",
    )


def test_the_only_place_of_the_sub_event_is_used_but_two_are_ambiguous(tmp_path):
    _book(tmp_path)
    f = _rec(tmp_path, P3, date="1944-06-06", DateID=DATE_ID, date_basis="stated")
    wr.repair_weather(tmp_path)
    assert _rd(f)["location"]["place_basis"] == "sub_event_only"
    _w(
        tmp_path / "places" / f"{PLACE2}.json",
        {
            "PlaceID": PLACE2,
            "current_name": "Utah Beach",
            "event_mentions": [{"EventID": EVENT, "Sub_eventID": SUB1}],
        },
    )
    f = _rec(tmp_path, P3, date="1944-06-06", DateID=DATE_ID, date_basis="stated")
    wr.repair_weather(tmp_path)
    assert (
        _rd(f)["location"]["PlaceID"] is None
    )  # two candidates, the quote names neither


# ---- clock and height -----------------------------------------------------------------------------


def test_time_source_and_altitude_are_derived_and_a_copied_label_is_replaced(tmp_path):
    _book(tmp_path)
    f = _rec(
        tmp_path,
        P2,
        date="1944-06-06",
        DateID=DATE_ID,
        date_basis="stated",
        time_source="German",
    )  # copied from an unrelated date record by the earlier code
    wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert (rec["time_source"], rec["time_source_basis"]) == (
        "Allied",
        "inferred_from_source",
    )
    assert rec["altitude"]["basis"] == "ground_level_assumed"


def test_a_stated_clock_and_an_air_unit_are_read(tmp_path):
    _book(tmp_path)
    quote = "At 0600 German time bombers flew at 9,000 feet over Caen."
    f = _rec(tmp_path, quote, date="1944-06-06", DateID=DATE_ID, date_basis="stated")
    wr.repair_weather(tmp_path)
    rec = _rd(f)
    assert (rec["time_source"], rec["time_source_basis"], rec["time_source_text"]) == (
        "German",
        "stated",
        "German time",
    )
    assert (rec["altitude"]["value"], rec["altitude"]["basis"]) == (9000, "stated")


def test_a_linked_air_unit_makes_the_observation_an_air_one_with_no_assumed_height(
    tmp_path,
):
    _book(tmp_path)
    _w(
        tmp_path / "people_groups" / "g.json",
        {
            "GroupID": "01M6W8ZCHP9A3NYBQSXBHDN9GG",
            "group_name": "9th Air Force",
            "event_mentions": [{"EventID": EVENT, "Sub_eventID": SUB1}],
        },
    )
    f = _rec(tmp_path, P3, date="1944-06-06", DateID=DATE_ID, date_basis="stated")
    wr.repair_weather(tmp_path)
    assert _rd(f).get("altitude") is None  # air, no height stated: never assumed


def test_the_wind_words_of_a_stored_record_are_read(tmp_path):
    _book(tmp_path)
    f = _rec(
        tmp_path,
        P2,
        date="1944-06-06",
        DateID=DATE_ID,
        date_basis="stated",
        event_mentions=[_mention(SUB1, P2, wind_text="winds from the northeast")],
        extracted_data={
            "description": P2,
            "original_text": P2,
            "observation_type": "observed",
            "book": "B",
            "author": "A",
            "wind_text": "winds from the northeast",
        },
    )
    wr.repair_weather(tmp_path)
    ed = _rd(f)["extracted_data"]
    assert (ed["wind_speed_low"], ed["wind_speed_high"], ed["wind_speed_unit"]) == (
        15,
        20,
        "knots",
    )
    assert ed["wind_direction"] == "from the northeast"
    assert _rd(f)["event_mentions"][0]["wind_speed_unit"] == "knots"


def test_a_second_run_changes_nothing(tmp_path):
    _book(tmp_path)
    f = _rec(tmp_path, P2)
    wr.repair_weather(tmp_path)
    wr.link_weather(tmp_path)
    snap = {p: p.read_text() for p in tmp_path.rglob("*.json")}
    counts = wr.repair_weather(tmp_path)
    assert counts["changed"] == 0 and wr.link_weather(tmp_path)["linked"] == 0
    assert snap == {p: p.read_text() for p in tmp_path.rglob("*.json")}
    assert f.exists()


# ---- back-links -----------------------------------------------------------------------------------


def test_places_and_dates_list_the_weather_that_mentions_them(tmp_path):
    _book(tmp_path)
    _rec(
        tmp_path,
        P1,
        date="1944-06-06",
        DateID=DATE_ID,
        date_basis="stated",
        location={"place_name": "Omaha Beach", "PlaceID": PLACE},
    )
    _w(
        tmp_path / "weather" / f"{WID2}.json",
        weather_record(
            WeatherID=WID2,
            DateID=DATE_ID,
            location={"place_name": "Omaha Beach", "PlaceID": PLACE},
            event_mentions=[_mention(SUB1, P2), _mention(SUB2, P3)],
        ),
    )
    counts = wr.link_weather(tmp_path)
    assert counts["linked"] == 2 and counts["dangling"] == 0
    for target in (
        tmp_path / "places" / f"{PLACE}.json",
        tmp_path / "dates" / f"{DATE_ID}.json",
    ):
        links = _rd(target)["weather_mentions"]
        assert {(m["WeatherID"], m["Sub_eventID"]) for m in links} == {
            (WID, SUB1),
            (WID2, SUB1),
            (WID2, SUB2),
        }
    assert wr.link_weather(tmp_path)["linked"] == 0  # idempotent


def test_a_weather_record_without_mentions_is_still_listed_on_its_place_and_warned(
    tmp_path, monkeypatch
):
    from src.utils import observe as ob

    _book(tmp_path)
    _w(
        tmp_path / "weather" / f"{WID}.json",
        weather_record(
            location={"place_name": "x", "PlaceID": PLACE}, event_mentions=[]
        ),
    )
    warned = []
    monkeypatch.setattr(
        ob, "observe_warn", lambda s, e, **k: warned.append((e, k["note"]))
    )
    ob._counts.clear()
    wr.repair_weather(tmp_path)
    wr.link_weather(tmp_path)
    (link,) = _rd(tmp_path / "places" / f"{PLACE}.json")["weather_mentions"]
    assert link["WeatherID"] == WID and link["Sub_eventID"] is None
    assert [w for w in warned if w[0] == "records_without_mentions"]


def test_a_link_that_is_no_longer_true_is_removed(tmp_path):
    _book(tmp_path)
    f = _rec(
        tmp_path,
        P1,
        date="1944-06-06",
        DateID=DATE_ID,
        date_basis="stated",
        location={"place_name": "Omaha Beach", "PlaceID": PLACE},
    )
    wr.link_weather(tmp_path)
    f.unlink()
    wr.link_weather(tmp_path)
    assert "weather_mentions" not in _rd(tmp_path / "places" / f"{PLACE}.json")


def test_a_target_that_does_not_exist_is_counted_dangling(tmp_path, monkeypatch):
    from src.utils import observe as ob

    _book(tmp_path)
    _rec(
        tmp_path,
        P1,
        date="1944-06-06",
        DateID=DATE_ID,
        date_basis="stated",
        location={"place_name": "x", "PlaceID": PLACE2},
    )  # no such place record
    warned = []
    monkeypatch.setattr(ob, "observe_warn", lambda s, e, **k: warned.append(e))
    ob._counts.clear()
    assert wr.link_weather(tmp_path)["dangling"] == 1
    assert warned == ["links_incomplete"]

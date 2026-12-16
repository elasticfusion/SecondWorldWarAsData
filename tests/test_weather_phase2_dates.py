"""Phase 2 weather: date + DateID are settled before a record is made (stated, else the context);
a forecast's date is when it was made and its target stays in ``forecast_for``; the clock and the
height come from the statement's words, never copied from a date record; a statement that cannot
be dated is parked, never written and never dropped."""

import json

from src.extraction import weather_central as wc
from src.extraction import weather_context as ctx
from tests.weather_fixtures import DATE_ID, DATE_ID_2

EVENT = "01M6W8ZCHP9A3NYBQSXBHDN9G4"
SUB = "01M6W8ZCHP9A3NYBQSXBHDN9G3"
PLACE = "01M6W8ZCHP9A3NYBQSXBHDN9GD"
QUOTE = "On 29 May Group Captain Stagg drew a forecast for the first week of June."


def _ctx(dates=True):
    c = ctx.Context()
    c.event_of[SUB] = EVENT
    c.paragraphs[SUB] = {1: ctx.norm(QUOTE)}
    if dates:
        c.dates[SUB] = [
            ctx.DateMention(DATE_ID, "1944-05-29", None, QUOTE, ctx.norm(QUOTE), 1)
        ]
    c.places[SUB] = {PLACE}
    c.place_names[PLACE] = ["southwick house"]
    c.place_display[PLACE] = "Southwick House"
    return c


LOOKUP = {"1944-06-01": {"DateID": DATE_ID_2, "time_source": "German"}}


def test_a_stated_date_links_its_date_entity_and_never_copies_its_clock():
    m = {"date": "1944-06-01", "original_text": "x", "observation_type": "observed"}
    assert wc._settle_date(m, _ctx(), LOOKUP, (EVENT, SUB)) is None
    assert (m["date"], m["DateID"], m["date_basis"]) == (
        "1944-06-01",
        DATE_ID_2,
        "stated",
    )
    assert "time_source" not in m  # the date record's "German" labels another sentence


def test_a_forecast_is_dated_by_when_it_was_made_and_keeps_its_target_day():
    m = {
        "date": None,
        "forecast_for": "1944-06-05",
        "observation_type": "forecast",
        "original_text": QUOTE,
    }
    assert wc._settle_date(m, _ctx(), LOOKUP, (EVENT, SUB)) is None
    assert (m["date"], m["date_basis"], m["DateID"]) == (
        "1944-05-29",
        "nearby_text",
        DATE_ID,
    )
    assert m["forecast_for"] == "1944-06-05" and m["date_source_text"] == QUOTE


def test_forecast_for_is_only_for_forecasts_and_only_a_day():
    m = {
        "date": "1944-06-01",
        "forecast_for": "next week",
        "observation_type": "forecast",
    }
    wc._settle_date(m, _ctx(), LOOKUP, (EVENT, SUB))
    assert m["forecast_for"] is None
    o = {
        "date": "1944-06-01",
        "forecast_for": "1944-06-02",
        "observation_type": "observed",
    }
    wc._settle_date(o, _ctx(), LOOKUP, (EVENT, SUB))
    assert o["forecast_for"] is None


def test_a_planning_requirement_takes_the_date_of_its_statement_from_the_context():
    m = {
        "date": None,
        "observation_type": "planning_requirement",
        "original_text": QUOTE,
    }
    assert wc._settle_date(m, _ctx(), {}, (EVENT, SUB)) is None
    assert m["date_basis"] == "same_sentence"


def test_no_date_anywhere_is_a_reason_not_a_record():
    m = {"date": None, "original_text": "Rain."}
    assert wc._settle_date(m, _ctx(dates=False), {}, (EVENT, SUB)) == "no_date_in_event"
    s = {"date": "1944-06-01", "original_text": "Rain."}
    assert wc._settle_date(s, _ctx(), {}, (EVENT, SUB)) == "no_date_entity"


def test_a_mention_naming_no_place_takes_the_sub_events_only_place():
    m = {"place_name": "", "original_text": "Rain at Southwick House."}
    wc._settle_place(m, _ctx(), SUB)
    assert (m["place_name"], m["place_basis"]) == ("Southwick House", "quote")
    only = {"place_name": None, "original_text": "Rain."}
    wc._settle_place(only, _ctx(), SUB)
    assert only["place_basis"] == "sub_event_only"
    named = {"place_name": "the harbors", "original_text": "Rain."}
    wc._settle_place(named, _ctx(), SUB)
    assert named["place_name"] == "the harbors" and "place_basis" not in named


def test_the_first_statement_sets_the_clock_and_the_height_from_its_words(tmp_path):
    f = tmp_path / "w.json"
    mention = {
        "date": "1944-06-06",
        "DateID": DATE_ID,
        "place_name": "Channel",
        "weather_description": "haze",
        "original_text": "Bombers flew at 9,000 feet in haze, by Double British Summer Time.",
    }
    path = wc._find_or_create_weather(mention, tmp_path, {}, tmp_path / "places")
    wc._add_event_mention(
        path,
        mention,
        "E",
        EVENT,
        "S",
        SUB,
        "B",
        "A",
        "UNITED STATES ARMY IN WORLD WAR II",
    )
    rec = json.loads(path.read_text())
    assert (rec["time_source"], rec["time_source_basis"]) == ("Allied", "stated")
    assert rec["time_source_text"] == "Double British Summer Time"
    assert (rec["altitude"]["value"], rec["altitude"]["basis"]) == (9000, "stated")


def test_parked_statements_are_listed_once_and_said_once(tmp_path, monkeypatch):
    from src.utils import observe as ob

    warned = []
    monkeypatch.setattr(
        ob, "observe_warn", lambda s, e, **k: warned.append((e, k["note"]))
    )
    ob._counts.clear()
    entry = {
        "reason": "no_date_in_event",
        "EventID": EVENT,
        "Sub_eventID": SUB,
        "original_text": "Rain.",
    }
    for _ in range(2):
        ctx.write_review(tmp_path, [dict(entry)])
        ctx.alert_needs_date(tmp_path)
    assert len(json.loads((tmp_path / ctx.NEEDS_DATE_FILE).read_text())["review"]) == 1
    assert len(warned) == 1 and "re-run Phase 2 weather" in warned[0][1]


STAGG = "Stagg forecast heavy cloud and a rising gale for 5 June over the Channel."
MADE = "At the 3 June conference the meteorologists still disagreed about the weather."


def _stagg_ctx(dates):
    c = ctx.Context()
    c.event_of[SUB] = EVENT
    c.paragraphs[SUB] = {1: ctx.norm(STAGG), 2: ctx.norm(MADE)}
    c.dates[SUB] = [
        ctx.DateMention(DATE_ID, d, None, q, ctx.norm(q), n) for d, q, n in dates
    ]
    return c


def _forecast(**over):
    m = {"date": None, "observation_type": "forecast", "original_text": STAGG}
    m.update(over)
    return m


def test_a_same_sentence_date_of_a_forecast_is_its_target_not_the_day_it_was_made():
    """The real Stagg case: the Date entity of the sentence is 5 June, the day the forecast is FOR."""
    c = _stagg_ctx([("1944-06-05", STAGG, 1), ("1944-06-03", MADE, 2)])
    m = _forecast()
    assert wc._settle_date(m, c, {}, (EVENT, SUB)) is None
    assert m["forecast_for"] == "1944-06-05"
    assert (m["date"], m["date_basis"]) == ("1944-06-03", "nearby_text")
    assert m["date"] != m["forecast_for"]


def test_a_forecast_whose_only_date_is_its_target_is_parked_not_dated_by_it():
    c = _stagg_ctx([("1944-06-05", STAGG, 1)])
    m = _forecast()
    assert wc._settle_date(m, c, {}, (EVENT, SUB)) == "no_date_in_event"
    assert m["forecast_for"] == "1944-06-05" and not m["date"]


def test_the_made_date_never_comes_from_the_targets_paragraph_or_day():
    other = "Later that day the gale rose."
    c = _stagg_ctx([("1944-06-05", STAGG, 1), ("1944-06-07", other, 1)])
    m = _forecast()  # the 7 June mention is in the target's paragraph: not a made-date
    assert wc._settle_date(m, c, {}, (EVENT, SUB)) == "no_date_in_event"


def test_a_forecast_for_a_day_before_it_was_made_is_parked():
    c = _stagg_ctx([("1944-06-08", MADE, 2)])
    m = _forecast(forecast_for="1944-06-05")
    assert wc._settle_date(m, c, {}, (EVENT, SUB)) == "forecast_before_made"
    s = _forecast(date="1944-06-08", forecast_for="1944-06-05")
    lookup = {"1944-06-08": {"DateID": DATE_ID_2, "time_source": None}}
    assert wc._settle_date(s, c, lookup, (EVENT, SUB)) == "forecast_before_made"


def test_a_stated_forecast_takes_its_target_from_the_sentence_when_empty():
    c = _stagg_ctx([("1944-06-05", STAGG, 1)])
    lookup = {"1944-06-03": {"DateID": DATE_ID_2, "time_source": None}}
    m = _forecast(date="1944-06-03")
    assert wc._settle_date(m, c, lookup, (EVENT, SUB)) is None
    assert (m["date"], m["date_basis"], m["forecast_for"]) == (
        "1944-06-03",
        "stated",
        "1944-06-05",
    )


def test_a_date_matched_only_by_an_interval_is_not_called_stated():
    wide = {
        "DateID": DATE_ID_2,
        "resolved_earliest": "1944-06-01T00:00:00",
        "resolved_latest": "1944-06-30T23:59:59",
        "time_source": None,
    }
    m = {"date": "1944-06-10", "original_text": "x", "observation_type": "observed"}
    assert wc._settle_date(m, _ctx(), {"1944-06": wide}, (EVENT, SUB)) is None
    assert (m["DateID"], m["date_basis"]) == (DATE_ID_2, "interval_match")


def test_the_narrowest_interval_wins_whatever_the_file_order():
    def iv(date_id, lo, hi):
        return {"DateID": date_id, "resolved_earliest": lo, "resolved_latest": hi}

    wide = iv("W", "1944-06-01T00:00:00", "1944-06-30T00:00:00")
    narrow = iv("N", "1944-06-09T00:00:00", "1944-06-11T00:00:00")
    for order in ({"a": wide, "b": narrow}, {"b": narrow, "a": wide}):
        assert wc.resolve_date_match("1944-06-10", order) == ("N", None, False)
    assert wc.resolve_date_match("1945-01-01", {"a": wide}) == (None, None, False)
    assert wc.resolve_date_match("1944-06-01", {"1944-06-01": {"DateID": "X"}}) == (
        "X",
        None,
        True,
    )


def _entry(text, **over):
    return {
        "reason": "no_date_in_event",
        "EventID": EVENT,
        "Sub_eventID": SUB,
        "observation_type": "observed",
        "place_name": "Omaha",
        "forecast_for": None,
        "original_text": text,
        **over,
    }


def _review(tmp_path):
    return json.loads((tmp_path / ctx.NEEDS_DATE_FILE).read_text())["review"]


def test_distinct_statements_with_the_same_quote_never_collapse(tmp_path):
    same = [
        _entry("Rain."),
        _entry("Rain.", observation_type="forecast"),
        _entry("Rain.", place_name="Utah"),
        _entry("Rain.", observation_type="forecast", forecast_for="1944-06-05"),
    ]
    ctx.write_review(tmp_path, same + [dict(same[0])])
    assert len(_review(tmp_path)) == 4
    assert len({r["key"] for r in _review(tmp_path)}) == 4


def test_stale_entries_are_pruned_when_their_record_exists(tmp_path):
    ctx.write_review(
        tmp_path,
        [
            _entry("Rain."),
            _entry("Fog."),
            {**_entry("Snow."), "WeatherID": "W1"},
            {**_entry("Hail."), "WeatherID": "W2"},
        ],
    )
    gone = ctx.prune_review(
        tmp_path,
        {"W1"},
        {
            ctx.statement_key(_entry("Rain.")),
            ctx.statement_key(_entry("Fog.", observation_type="forecast")),
        },
    )
    assert gone == 2
    assert sorted(r["original_text"] for r in _review(tmp_path)) == ["Fog.", "Hail."]
    assert ctx.prune_review(tmp_path / "nowhere", {"W1"}) == 0


def test_dating_one_of_two_statements_that_differ_only_by_place_prunes_only_it(
    tmp_path,
):
    omaha, utah = _entry("Rain."), _entry("Rain.", place_name="Utah")
    ctx.write_review(tmp_path, [omaha, utah])
    assert ctx.prune_review(tmp_path, statements={ctx.statement_key(utah)}) == 1
    assert [r["place_name"] for r in _review(tmp_path)] == ["Omaha"]


def test_a_corrupt_needs_date_file_is_reported_and_the_repair_continues(
    tmp_path, monkeypatch
):
    from src.utils import json_io

    (tmp_path / ctx.NEEDS_DATE_FILE).write_text("{not json")
    errors = []
    monkeypatch.setattr(
        "src.utils.observe.observe_error",
        lambda scope, event, **k: errors.append((scope, event, k)),
    )
    ctx.alert_needs_date(tmp_path)  # does not raise
    assert len(errors) == 1 and errors[0][0] == "weather"
    note = errors[0][2]["note"]
    assert str(tmp_path / ctx.NEEDS_DATE_FILE) in note
    assert "delete it" in note and "weather repair" in note
    assert json_io.ALERT == "alert"


def test_no_alert_when_nothing_waits(tmp_path, monkeypatch):
    from src.utils import observe as ob

    warned = []
    monkeypatch.setattr(ob, "observe_warn", lambda s, e, **k: warned.append(e))
    ob._counts.clear()
    ctx.write_review(tmp_path, [_entry("Rain.")])
    ctx.prune_review(tmp_path, statements={ctx.statement_key(_entry("Rain."))})
    ctx.alert_needs_date(tmp_path)
    ctx.alert_needs_date(tmp_path / "missing")
    assert warned == []


def test_phase_2_forgets_a_parked_statement_once_it_is_written(tmp_path):
    weather = tmp_path / "weather"
    weather.mkdir()
    ctx.write_review(weather, [_entry("Rain at Omaha.")])
    assert len(_review(weather)) == 1
    assert (
        ctx.prune_review(
            weather, statements={ctx.statement_key(_entry("Rain at Omaha."))}
        )
        == 1
    )
    assert _review(weather) == []


def test_process_parks_a_statement_then_forgets_it_once_it_is_written(
    tmp_path, monkeypatch
):
    """Phase 2 end to end (no Grok): an undated statement is parked and alerted; after the dates step
    adds the Date entity and the chapter is re-run, the record exists and the entry is gone.
    """
    from src.utils import observe as ob

    warned = []
    monkeypatch.setattr(ob, "observe_warn", lambda s, e, **k: warned.append(e))
    ob._counts.clear()
    weather = tmp_path / "weather"
    places = tmp_path / "places"
    weather.mkdir()
    places.mkdir()
    sub_events = [{"Sub-eventID": SUB, "Sub-event_summary": "s"}]
    meta = ("Chapter", EVENT, "Book", "Author", "Series")
    mention = {
        "original_text": QUOTE,
        "observation_type": "observed",
        "weather_description": "rain",
        "place_name": "",
        "date": None,
    }

    def run(context):
        return wc._process_weather_mentions(
            sub_events,
            {SUB: [dict(mention)]},
            weather,
            {},
            places,
            {},
            context,
            meta,
        )

    assert run(_ctx(dates=False)) == 0
    assert len(_review(weather)) == 1 and warned == ["needs_date"]
    ob._counts.clear()
    assert run(_ctx()) == 1  # now dated (same sentence)
    assert _review(weather) == []
    assert warned == ["needs_date"]  # no second alert: nothing waits
    records = [
        f for f in weather.glob("*.json") if f.name != "index.json" and f.name[0] != "."
    ]
    assert len(records) == 1  # the record (the control file is a dotfile)

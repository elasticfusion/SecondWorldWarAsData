"""Every provider's answer for an observed weather record, stored separately (owner 2026-12-16):
the pinned GHCN-Daily copy, the NOAA API, the Open-Meteo archive. All HTTP / S3 is mocked.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

import src.enrichment.noaa_weather as nw
from src.enrichment import weather_observations as wo
from src.schemas.weather_output import WEATHER_OUTPUT_SCHEMA as SCHEMA
from src.utils.min_interval import MinIntervalLimiter
from tests.test_ghcnd_pinned import FakeS3, _pinned_objects
from tests.weather_fixtures import weather_record

BASTOGNE = (50.0, 5.7)
OM_BODY = {
    "latitude": 50.01,
    "longitude": 5.69,
    "elevation": 480.0,
    "daily_units": {"temperature_2m_max": "°C"},
    "daily": {
        "time": ["1944-12-16"],
        "temperature_2m_max": [-2.1],
        "temperature_2m_min": [-6.0],
        "precipitation_sum": [3.2],
        "wind_speed_10m_max": [31.5],
        "cloud_cover_mean": [88],
    },
}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    import src.utils.search_cache as sc
    from src.utils import observe as ob

    monkeypatch.setitem(sc._backend, "b", sc._LocalBackend(tmp_path / "cache"))
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (None, ""))
    monkeypatch.setattr(nw, "_rate_limit", lambda: None)
    monkeypatch.setattr(wo, "_limiter", MinIntervalLimiter(0))
    nw.reset_run_state()
    wo.reset_open_meteo()
    ob._counts.clear()
    yield
    nw.reset_run_state()


def _record(tmp_path, name="a.json", date="1944-12-16", **over):
    d = tmp_path / "weather"
    d.mkdir(exist_ok=True)
    over.setdefault(
        "location",
        {
            "place_name": "Bastogne",
            "PlaceID": "01M6W8ZCHP9A3NYBQSXBHDN9GD",
            "latitude": BASTOGNE[0],
            "longitude": BASTOGNE[1],
        },
    )
    rec = weather_record(date=date, **over)
    (d / name).write_text(json.dumps(rec))
    return d / name


def _om(monkeypatch, body=OM_BODY, status=200, calls=None):
    def fake(service, url, **kw):
        if calls is not None:
            calls.append((url, kw.get("params")))
        return SimpleNamespace(
            status_code=status,
            json=lambda: body,
            url=url + "?q",
            raise_for_status=lambda: (
                None
                if status < 400
                else (_ for _ in ()).throw(
                    __import__("requests").HTTPError(str(status))
                )
            ),
        )

    monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", fake)


def _obs(f):
    return json.loads(f.read_text()).get("observations") or []


# ---- Open-Meteo -----------------------------------------------------------------------------------


def test_open_meteo_answer_is_recorded_with_its_grid_point_and_query(
    tmp_path, monkeypatch
):
    f = _record(tmp_path)
    calls = []
    _om(monkeypatch, calls=calls)
    assert wo.enrich_weather_observations(tmp_path / "weather", "", 0, True) == 1
    (item,) = _obs(f)
    assert (
        item["provider"] == "open_meteo_archive" and item["data_type"] == "reanalysis"
    )
    assert item["grid_point"] == {
        "latitude": 50.01,
        "longitude": 5.69,
        "elevation": 480.0,
    }
    assert (
        item["values"]["temperature_max_c"] == -2.1
        and item["values"]["windspeed_max_kmh"] == 31.5
    )
    assert item["query"] == {
        "PlaceID": "01M6W8ZCHP9A3NYBQSXBHDN9GD",
        "latitude": 50.0,
        "longitude": 5.7,
        "date": "1944-12-16",
        "date_basis": "stated",
        "models": "era5",
        "timezone": "GMT",
    }
    assert item["dataset"].startswith("ERA5") and item["url"] and item["fetched_at"]
    # the HISTORICAL archive endpoint, for the one day
    url, params = calls[0]
    assert url == "https://archive-api.open-meteo.com/v1/archive"
    assert params["start_date"] == params["end_date"] == "1944-12-16"
    assert params["models"] == "era5" and params["timezone"] == "GMT"
    rec = json.loads(f.read_text())
    assert rec["source_type"] == "hybrid"
    jsonschema.validate(rec, SCHEMA)


def test_a_second_run_asks_nobody_again(tmp_path, monkeypatch):
    f = _record(tmp_path)
    calls = []
    _om(monkeypatch, calls=calls)
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    assert wo.enrich_weather_observations(tmp_path / "weather", "", 0, True) == 0
    assert len(calls) == 1 and len(_obs(f)) == 1


def test_an_open_meteo_outage_records_nothing_and_stops_after_five(
    tmp_path, monkeypatch
):
    for n in range(8):
        _record(tmp_path, f"{n}.json")
    errors = []
    monkeypatch.setattr(wo, "observe_error", lambda s, e, **k: errors.append(e))
    calls = []
    _om(monkeypatch, status=503, calls=calls)
    assert wo.enrich_weather_observations(tmp_path / "weather", "", 0, True) == 0
    assert len(calls) == wo.OPEN_METEO_BREAKER_AFTER and errors == ["open_meteo_halted"]
    assert not any(_obs(f) for f in (tmp_path / "weather").glob("*.json"))


def test_a_day_the_archive_has_no_values_for_is_recorded_as_no_data(
    tmp_path, monkeypatch
):
    f = _record(tmp_path)
    _om(
        monkeypatch,
        body={"daily": {"time": ["1944-12-16"], "temperature_2m_max": [None]}},
    )
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    (item,) = _obs(f)
    assert item["status"] == "no_data" and item["reason"]
    assert (
        json.loads(f.read_text())["source_type"] == "extracted"
    )  # nothing to add to the narrative


def test_before_1940_the_reanalysis_is_not_asked(tmp_path, monkeypatch):
    f = _record(tmp_path, date="1939-08-31")
    calls = []
    _om(monkeypatch, calls=calls)
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    assert calls == [] and _obs(f) == []


def test_open_meteo_can_be_switched_off_in_config(tmp_path, monkeypatch):
    f = _record(tmp_path)
    calls = []
    _om(monkeypatch, calls=calls)
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, False)
    assert calls == [] and _obs(f) == []


# ---- all providers, side by side ------------------------------------------------------------------


def test_every_provider_answers_and_none_is_merged_or_chosen(tmp_path, monkeypatch):
    f = _record(tmp_path)
    monkeypatch.setattr(
        "src.utils.aws_clients.s3_and_bucket", lambda: (FakeS3(_pinned_objects()), "b")
    )
    monkeypatch.setattr(
        "src.enrichment.ghcnd.PinnedCopy.verify", lambda self, key: None
    )

    def noaa_get(endpoint, token, params):
        if endpoint == "stations":
            return {
                "results": [
                    {
                        "id": "GHCND:X",
                        "name": "BASTOGNE",
                        "latitude": 50.1,
                        "longitude": 5.7,
                    }
                ]
            }
        return {"results": [{"datatype": "TMAX", "value": -3.0}]}

    monkeypatch.setattr(nw, "_get", noaa_get)
    _om(monkeypatch)
    assert wo.enrich_weather_observations(tmp_path / "weather", "tok", 0, True) == 1
    by = {i["provider"]: i for i in _obs(f)}
    assert set(by) == {"ghcnd_pinned", "noaa_cdo", "open_meteo_archive"}
    assert (
        by["ghcnd_pinned"]["values"]["temperature_high_c"] == -2.5
    )  # GHCN's own value...
    assert (
        by["noaa_cdo"]["values"]["temperature_high_c"] == -3.0
    )  # ...NOAA API's own...
    assert (
        by["open_meteo_archive"]["values"]["temperature_max_c"] == -2.1
    )  # ...and the model's
    assert (
        by["ghcnd_pinned"]["version"] == "3.35-test"
        and by["ghcnd_pinned"]["station"]["id"]
    )
    assert by["noaa_cdo"]["station"]["name"] == "BASTOGNE"
    assert (
        by["ghcnd_pinned"]["far_station"] is True
    )  # PRCP comes from a station >150 km away
    assert by["noaa_cdo"]["far_station"] is False
    jsonschema.validate(json.loads(f.read_text()), SCHEMA)


def test_noaa_api_without_a_token_is_an_expected_skip_not_a_warning(
    tmp_path, monkeypatch
):
    _record(tmp_path)
    _om(monkeypatch)
    infos, warns = [], []
    monkeypatch.setattr(wo, "observe_info", lambda s, e, **k: infos.append(e))
    monkeypatch.setattr(wo, "observe_warn_counted", lambda s, e, **k: warns.append(e))
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    assert "noaa_api_skipped" in infos and warns == ["not_pinned"]  # the pin one, once


def test_a_noaa_miss_is_recorded_but_an_outage_is_not(tmp_path, monkeypatch):
    f = _record(tmp_path, "miss.json")
    monkeypatch.setattr(nw, "_get", lambda e, t, p: {"results": []})
    wo.enrich_weather_observations(tmp_path / "weather", "tok", 0, False)
    (item,) = _obs(f)
    assert item["provider"] == "noaa_cdo" and item["status"] == "no_data"

    g = _record(  # another place: the miss above is cached for the first one
        tmp_path,
        "out.json",
        date="1944-12-17",
        location={
            "place_name": "x",
            "PlaceID": None,
            "latitude": 48.0,
            "longitude": 3.0,
        },
    )
    from src.utils.search_cache import TRANSIENT

    monkeypatch.setattr(
        nw, "_get", lambda e, t, p: nw._note_transient("http_503") or TRANSIENT
    )
    wo.enrich_weather_observations(tmp_path / "weather", "tok", 0, False)
    assert _obs(g) == []  # asked again next run


# ---- selection ------------------------------------------------------------------------------------


def test_only_observed_single_day_records_with_coordinates_are_asked(tmp_path):
    ok = _record(tmp_path, "ok.json")
    _record(
        tmp_path,
        "fc.json",
        extracted_data={"description": "x", "observation_type": "forecast"},
    )
    _record(
        tmp_path,
        "pl.json",
        extracted_data={"description": "x", "observation_type": "planning_requirement"},
    )
    _record(tmp_path, "rng.json", date_end="1944-12-18")
    _record(tmp_path, "noxy.json", location={"place_name": "x", "PlaceID": None})
    wanted, skips, sample = wo.select_wanted(tmp_path / "weather")
    assert [w.file for w in wanted] == [ok]
    assert skips["not_observed"] == 2 and skips["not_single_day"] == 1
    assert skips["no_coordinates"] == 1 and sample == ["noxy.json"]


def test_records_without_coordinates_are_said_once_with_the_action(
    tmp_path, monkeypatch
):
    for n in range(3):
        _record(tmp_path, f"{n}.json", location={"place_name": "x", "PlaceID": None})
    warned = []
    monkeypatch.setattr(
        wo, "observe_warn_counted", lambda s, e, **k: warned.append((e, k["note"]))
    )
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, False)
    ((event, note),) = [w for w in warned if w[0] == "observations_no_coordinates"]
    assert (
        "3 observed weather record(s) have no coordinates" in note and "geocode" in note
    )


def test_a_stored_pinned_answer_for_another_version_is_added_not_replaced(
    tmp_path, monkeypatch
):
    old = {
        "provider": "ghcnd_pinned",
        "version": "older",
        "status": "ok",
        "date": "1944-12-16",
        "fetched_at": "t",
        "query": {},
        "dataset": "GHCN-Daily",
        "url": "u",
        "station": {"id": "S"},
    }
    f = _record(tmp_path, observations=[old])
    monkeypatch.setattr(
        "src.utils.aws_clients.s3_and_bucket", lambda: (FakeS3(_pinned_objects()), "b")
    )
    monkeypatch.setattr(
        "src.enrichment.ghcnd.PinnedCopy.verify", lambda self, key: None
    )
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, False)
    assert [i["version"] for i in _obs(f)] == ["older", "3.35-test"]


# ---- the schema -----------------------------------------------------------------------------------


def test_the_weather_schema_requires_a_date_and_its_dateid():
    rec = weather_record()
    jsonschema.validate(rec, SCHEMA)
    for key in ("date", "DateID"):
        bad = {k: v for k, v in rec.items() if k != key}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, SCHEMA)
    for bad_value in ({"date": ""}, {"DateID": None}):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**rec, **bad_value}, SCHEMA)


def test_the_new_weather_fields_validate():
    rec = weather_record(
        date_end="1944-06-07",
        date_basis="event_range",
        date_source_text=None,
        forecast_for="1944-06-06",
        time_source="Allied",
        time_source_basis="inferred_from_source",
        time_source_text=None,
        altitude={
            "value": 10000,
            "value_high": 12000,
            "unit": "feet",
            "basis": "stated",
            "text": "t",
        },
    )
    rec["extracted_data"]["temperature_text"] = "bitterly cold"
    jsonschema.validate(rec, SCHEMA)
    for bad in (
        {"date_basis": "guessed"},
        {"time_source_basis": "guessed"},
        {"altitude": {"value": 0, "unit": "feet", "basis": "assumed", "text": None}},
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**rec, **bad}, SCHEMA)


def test_places_and_dates_accept_the_weather_back_link():
    from src.schemas.dates_output import DATES_OUTPUT_SCHEMA
    from src.schemas.places_output import PLACES_OUTPUT_SCHEMA

    link = [
        {
            "WeatherID": "01M6W8ZCHP9A3NYBQSXBHDN9GC",
            "EventID": None,
            "Sub_eventID": None,
            "observation_type": "observed",
            "date": "1944-06-06",
        }
    ]
    jsonschema.validate(
        {"PlaceID": "01M6W8ZCHP9A3NYBQSXBHDN9GD", "weather_mentions": link},
        PLACES_OUTPUT_SCHEMA,
    )
    jsonschema.validate(
        {
            "DateID": "01M6W8ZCHP9A3NYBQSXBHDN9GA",
            "date_start": "1944-06-06",
            "weather_mentions": link,
        },
        DATES_OUTPUT_SCHEMA,
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            {"PlaceID": "01M6W8ZCHP9A3NYBQSXBHDN9GD", "weather_mentions": [{"x": 1}]},
            PLACES_OUTPUT_SCHEMA,
        )


def test_the_provenance_gate_checks_every_observation():
    from scripts import validate_provenance as vp

    good = {
        "provider": "open_meteo_archive",
        "status": "ok",
        "date": "d",
        "fetched_at": "t",
        "query": {"a": 1},
        "dataset": "ERA5",
        "url": "u",
    }
    assert vp.noaa_gaps({"observations": [good]}) == []
    gaps = vp.noaa_gaps(
        {"observations": [{**good, "url": None}, {**good, "provider": "ghcnd_pinned"}]}
    )
    assert len(gaps) == 2 and "url" in gaps[0].reason and "station" in gaps[1].reason


def test_phase3_runs_repairs_then_providers_then_links_after_geocoding():
    text = (Path(__file__).resolve().parents[1] / "phase3_enrich_data.py").read_text()
    helper = text[
        text.index("def _weather_steps(") : text.index("def _run_enrichment_steps(")
    ]
    steps = [
        helper.index(f'"{n}"')
        for n in ("weather_repairs", "noaa_weather", "weather_links")
    ]
    assert steps == sorted(steps)
    body = text[text.index("def _run_enrichment_steps(") :]
    order = [
        body.index(s)
        for s in (
            '"geocode_new_places"',
            "_weather_steps(args, config, _run_step)",
            '"sub_event_links"',
        )
    ]
    assert order == sorted(order)


# ---- which records are asked (date_basis, bad values) --------------------------------------------


@pytest.mark.parametrize(
    "basis", [None, "interval_match", "sub_event_range", "event_range"]
)
def test_a_date_found_only_loosely_is_not_asked_and_is_counted_as_expected(
    tmp_path, basis
):
    _record(tmp_path, date_basis=basis)
    wanted, skips, _ = wo.select_wanted(tmp_path / "weather")
    assert wanted == [] and skips["date_basis"] == 1


@pytest.mark.parametrize(
    "basis", ["stated", "same_sentence", "same_paragraph", "nearby_text"]
)
def test_a_precise_date_is_asked_and_its_basis_is_in_the_query(tmp_path, basis):
    _record(tmp_path, date_basis=basis)
    (w,) = wo.select_wanted(tmp_path / "weather")[0]
    assert w.date_basis == basis and wo._query(w)["date_basis"] == basis


def test_loose_date_skips_are_info_not_warnings(tmp_path, monkeypatch):
    _record(tmp_path, date_basis="event_range")
    infos, warns = [], []
    monkeypatch.setattr(wo, "observe_info", lambda s, e, **k: infos.append((e, k)))
    monkeypatch.setattr(wo, "observe_warn_counted", lambda s, e, **k: warns.append(e))
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    skipped = dict(infos)["observations_skipped"]
    assert skipped["date_basis"] == 1 and "date_basis" not in warns


@pytest.mark.parametrize(
    "over",
    [
        {"date": "1944-02-31"},
        {"date": "1944/12/16"},
        {"date": "٢٠٢٠-٠١-٠١"},
        {"location": {"latitude": float("nan"), "longitude": 5.0}},
        {"location": {"latitude": 91.0, "longitude": 5.0}},
        {"location": {"latitude": 50.0, "longitude": -181.0}},
        {"location": {"latitude": "north", "longitude": 5.0}},
        {"location": {"latitude": True, "longitude": 5.0}},
        {"location": {"latitude": float("inf"), "longitude": 5.0}},
        {"observations": "garbage", "location": {"latitude": 50.0, "longitude": 5.0}},
    ],
)
def test_a_bad_value_is_skipped_counted_and_never_raises(tmp_path, monkeypatch, over):
    warned = []
    monkeypatch.setattr(
        wo, "observe_warn_counted", lambda s, e, **k: warned.append((e, k))
    )
    d = tmp_path / "weather"
    d.mkdir()
    rec = weather_record(WeatherID="01M6W8ZCHP9A3NYBQSXBHDN9GC", **over)
    if "observations" not in over:
        rec["date"] = over.get("date", rec["date"])
    (d / "bad.json").write_text(json.dumps(rec, allow_nan=True))
    wanted, skips, _ = wo.select_wanted(d)
    if (
        "observations" in over
    ):  # a list-less value reads as "nothing stored", not a crash
        assert len(wanted) == 1
        return
    assert wanted == [] and skips["bad_record"] == 1
    event, fields = [w for w in warned if w[0] == "observation_bad_record"][0]
    assert "01M6W8ZCHP9A3NYBQSXBHDN9GC" in fields["weather_ids"]
    assert "correct those fields" in fields["note"]


def test_every_provider_is_not_asked_about_a_bad_record_in_a_mixed_run(
    tmp_path, monkeypatch
):
    _record(tmp_path, "bad.json", date="1944-02-31")
    good = _record(tmp_path, "good.json")
    _om(monkeypatch)
    assert wo.enrich_weather_observations(tmp_path / "weather", "", 0, True) == 1
    assert len(_obs(good)) == 1


# ---- NOAA: quota, redirects, permanent answers, duplicates of the pinned copy ---------------------


def _ghcnd_ok(far):
    return {
        "provider": "ghcnd_pinned",
        "status": "ok",
        "far_station": far,
        "version": "3.35-test",
        "date": "1944-12-16",
        "fetched_at": "x",
        "query": {},
    }


def test_noaa_is_not_called_when_the_pinned_copy_has_a_near_station_answer(
    tmp_path, monkeypatch
):
    near = _record(tmp_path, "near.json", observations=[_ghcnd_ok(False)])
    far = _record(tmp_path, "far.json", observations=[_ghcnd_ok(True)])
    asked = []
    monkeypatch.setattr(
        nw, "_get", lambda e, t, p: asked.append(p.get("extent")) or {"results": []}
    )
    wanted, _s, _ = wo.select_wanted(tmp_path / "weather")
    out: dict = {}
    counts = wo.run_noaa(wanted, "tok", out)
    assert counts["skipped_pinned"] == 1 and near not in out and far in out
    assert len(set(asked)) == 2  # the far record only (two station boxes)


def test_noaa_is_not_called_for_a_record_the_pinned_copy_answered_this_run(
    tmp_path, monkeypatch
):
    f = _record(tmp_path, "a.json")
    monkeypatch.setattr(nw, "_get", lambda e, t, p: pytest.fail("NOAA was called"))
    (w,) = wo.select_wanted(tmp_path / "weather")[0]
    out = {f: [_ghcnd_ok(False)]}
    assert wo.run_noaa([w], "tok", out)["skipped_pinned"] == 1


def test_noaa_is_not_asked_before_1940(tmp_path, monkeypatch):
    _record(tmp_path, "old.json", date="1939-08-31")
    monkeypatch.setattr(nw, "_get", lambda e, t, p: pytest.fail("NOAA was called"))
    wanted, _s, _ = wo.select_wanted(tmp_path / "weather")
    assert wo.run_noaa(wanted, "tok", {})["before_1940"] == 1


def test_the_noaa_step_stops_before_its_per_run_call_cap(tmp_path, monkeypatch):
    for n in range(3):
        _record(tmp_path, f"{n}.json", date=f"1944-12-{10 + n}")
    infos = []
    monkeypatch.setattr(wo, "observe_info", lambda s, e, **k: infos.append((e, k)))
    monkeypatch.setattr(
        nw, "max_calls_per_run", lambda: 4
    )  # room for one record (3 calls)
    seen = []

    def get(endpoint, token, params):
        nw._calls += 1  # what the real _get counts
        seen.append(endpoint)
        return {"results": []}

    monkeypatch.setattr(nw, "_get", get)
    wanted, _s, _ = wo.select_wanted(tmp_path / "weather")
    out: dict = {}
    counts = wo.run_noaa(wanted, "tok", out)
    assert counts["quota_stop"] == 1 and len(out) == 1 and len(seen) == 2
    event, fields = [i for i in infos if i[0] == "call_cap_reached"][0]
    assert "weather.noaa_max_calls_per_run" in fields["note"]
    assert fields["calls"] == 2


def test_the_real_get_counts_calls_and_refuses_past_the_cap(monkeypatch):
    monkeypatch.setattr(nw, "max_calls_per_run", lambda: 2)
    nw.reset_run_state()
    fetched = []

    def fake(provider, url, **kw):
        fetched.append(kw)
        return SimpleNamespace(status_code=200, json=lambda: {"results": []})

    monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", fake)
    assert nw._get("data", "tok", {}) == {"results": []}
    assert nw._get("data", "tok", {}) == {"results": []}
    before = nw.transient_failures()
    assert nw._get("data", "tok", {}) is not None and len(fetched) == 2
    assert nw.calls_this_run() == 2 and nw.transient_failures() == before + 1


def test_a_bad_call_cap_in_config_alerts_and_uses_the_default(monkeypatch):
    warned = []
    monkeypatch.setattr(nw, "observe_warn_counted", lambda s, e, **k: warned.append(e))
    monkeypatch.setattr(
        "src.utils.config.load_config",
        lambda: {"weather": {"noaa_max_calls_per_run": 20000}},
    )
    assert nw.max_calls_per_run() == nw.DEFAULT_MAX_CALLS_PER_RUN
    assert warned == ["bad_max_calls"]
    monkeypatch.setattr(
        "src.utils.config.load_config",
        lambda: {"weather": {"noaa_max_calls_per_run": 100}},
    )
    assert nw.max_calls_per_run() == 100


def test_the_noaa_token_never_follows_a_redirect(monkeypatch):
    seen = {}

    def fake(provider, url, **kw):
        seen.update(kw)
        return SimpleNamespace(
            status_code=302, headers={"Location": "https://evil.example"}
        )

    monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", fake)
    nw.reset_run_state()
    before = nw.transient_failures()
    from src.utils.search_cache import TRANSIENT

    assert nw._get("stations", "SECRET", {}) is TRANSIENT
    assert seen["allow_redirects"] is False and seen["headers"] == {"token": "SECRET"}
    assert nw.transient_failures() == before + 1  # an outage, never an answer


def test_recorded_fetch_does_not_follow_redirects_when_told_not_to(monkeypatch):
    from src.utils import fetch_provenance as fp

    kwargs = {}

    class Session:
        def request(self, method, url, params=None, **kw):
            kwargs.update(kw)
            return SimpleNamespace(status_code=302)

    monkeypatch.setattr(fp, "record_fetch_event", lambda **k: None)
    fp.recorded_fetch(
        "noaa",
        "https://www.ncei.noaa.gov/x",
        kind=fp.STRUCTURED,
        session=Session(),
        allow_redirects=False,
    )
    assert kwargs["allow_redirects"] is False
    kwargs.clear()
    fp.recorded_fetch(
        "noaa", "https://www.ncei.noaa.gov/x", kind=fp.STRUCTURED, session=Session()
    )
    assert "allow_redirects" not in kwargs  # the default is unchanged


def test_a_noaa_400_is_recorded_as_no_data_with_its_reason(tmp_path, monkeypatch):
    f = _record(tmp_path)
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch",
        lambda p, u, **kw: SimpleNamespace(status_code=400, json=lambda: {}),
    )
    wanted, _s, _ = wo.select_wanted(tmp_path / "weather")
    out: dict = {}
    assert wo.run_noaa(wanted, "tok", out)["no_data"] == 1
    (item,) = out[f]
    assert item["status"] == "no_data" and "HTTP 400" in item["reason"]
    assert "not asked again" in item["reason"]


def test_the_noaa_source_url_is_url_encoded():
    import urllib.parse as up

    nw.reset_run_state()
    # exercise the real builder through fetch_noaa_weather with a stubbed _get
    original = nw._get
    nw._get = lambda e, t, p: {"results": [{"datatype": "TMAX", "value": 1}]}
    try:
        got = nw.fetch_noaa_weather(
            {"id": "GHCND:A&B=1 2", "name": "x", "latitude": 1.0, "longitude": 1.0},
            "1944-12-16",
            "tok",
            1.0,
            1.0,
        )
    finally:
        nw._get = original
    query = up.parse_qs(up.urlsplit(got["source_url"]).query)
    assert (
        query["stationid"] == ["GHCND:A&B=1 2"] and "A&B=1 2" not in got["source_url"]
    )


def test_noaa_values_are_numbers_or_none():
    got = nw._parse_noaa_observations(
        [
            {"datatype": "TMAX", "value": "12.5"},
            {"datatype": "TMIN", "value": "hot"},
            {"datatype": "PRCP", "value": float("nan")},
            {"datatype": "SNOW", "value": True},
            "not a dict",
            None,
        ]
    )
    assert got["temperature_high_c"] == 12.5 and got["temperature_low_c"] is None
    assert got["precipitation_mm"] is None and got["snowfall_mm"] is None
    assert got["raw_elements"]["TMIN"] is None
    assert nw._station_from_results({"results": ["x"]}) is None
    assert nw._station_from_results(["x"]) is None


# ---- Open-Meteo: politeness and hostile bodies ---------------------------------------------------


def _om_resp(status=200, body=None, headers=None):
    return SimpleNamespace(
        status_code=status,
        json=lambda: body,
        url="https://archive-api.open-meteo.com/v1/archive?q",
        headers=headers or {},
        raise_for_status=lambda: (
            None
            if status < 400
            else (_ for _ in ()).throw(__import__("requests").HTTPError(str(status)))
        ),
    )


def _om_fake(monkeypatch, resp, kws=None):
    def fake(provider, url, **kw):
        if kws is not None:
            kws.append(kw)
        return resp

    monkeypatch.setattr("src.utils.fetch_provenance.recorded_fetch", fake)


def test_open_meteo_is_called_with_a_descriptive_user_agent_and_streamed(
    tmp_path, monkeypatch
):
    _record(tmp_path)
    kws = []
    _om_fake(monkeypatch, _om_resp(body=OM_BODY), kws)
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    ua = kws[0]["headers"]["User-Agent"]
    assert ua.startswith("SecondWorldWarAsData/") and "github.com" in ua
    assert kws[0]["stream"] is True


def test_the_limiter_allows_one_request_per_interval_and_honours_a_deferral(
    monkeypatch,
):
    clock = [100.0]
    slept = []
    monkeypatch.setattr("src.utils.min_interval.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "src.utils.min_interval.time.sleep",
        lambda s: (slept.append(round(s, 3)), clock.__setitem__(0, clock[0] + s)),
    )
    lim = MinIntervalLimiter(1.0)
    assert lim.wait() == 0  # the first request goes at once
    assert lim.wait() == 1.0  # the second waits the interval
    lim.defer(30)
    assert lim.wait() == pytest.approx(29.0, abs=1.01)
    assert slept[0] == 1.0 and slept[1] >= 28.0


def test_open_meteo_waits_the_interval_between_records(tmp_path, monkeypatch):
    for n in range(3):
        _record(tmp_path, f"{n}.json", date=f"1944-12-{10 + n}")
    waits = []
    monkeypatch.setattr(
        wo,
        "_limiter",
        SimpleNamespace(wait=lambda: waits.append(1), defer=lambda s: None),
    )
    _om(monkeypatch)
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    assert len(waits) == 3  # one limiter slot per request
    assert wo.OPEN_METEO_MIN_INTERVAL >= 1.0  # at most one request a second


def test_a_429_with_retry_after_defers_the_next_request(tmp_path, monkeypatch):
    _record(tmp_path)
    deferred = []
    monkeypatch.setattr(
        wo, "_limiter", SimpleNamespace(wait=lambda: None, defer=deferred.append)
    )
    _om_fake(monkeypatch, _om_resp(429, headers={"retry-after": "45"}))
    assert wo.enrich_weather_observations(tmp_path / "weather", "", 0, True) == 0
    assert deferred == [45]


def test_a_retry_after_longer_than_we_wait_leaves_open_meteo_for_the_run(
    tmp_path, monkeypatch
):
    for n in range(3):
        _record(tmp_path, f"{n}.json", date=f"1944-12-{10 + n}")
    errors, calls = [], []
    monkeypatch.setattr(
        wo, "observe_error", lambda s, e, **k: errors.append((e, k["note"]))
    )
    _om_fake(monkeypatch, _om_resp(429, headers={"retry-after": "3600"}))
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch",
        lambda p, u, **kw: calls.append(1)
        or _om_resp(429, headers={"retry-after": "3600"}),
    )
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    assert len(calls) == 1 and errors[0][0] == "open_meteo_halted"
    assert "3600" in errors[0][1] and "next run" in errors[0][1]


@pytest.mark.parametrize("body", [["a", "list"], "text", 5, None])
def test_a_body_that_is_not_an_object_is_an_outage_not_an_answer(
    tmp_path, monkeypatch, body
):
    f = _record(tmp_path)
    _om(monkeypatch, body=body)
    assert wo.enrich_weather_observations(tmp_path / "weather", "", 0, True) == 0
    assert _obs(f) == []  # asked again next run


@pytest.mark.parametrize("daily", ["x", ["a"], 7, None])
def test_a_daily_that_is_not_an_object_is_no_data(tmp_path, monkeypatch, daily):
    f = _record(tmp_path)
    _om(monkeypatch, body={"latitude": 1, "daily": daily})
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    (item,) = _obs(f)
    assert item["status"] == "no_data" and item["reason"]


def test_values_are_numbers_or_none_whatever_the_archive_sends(tmp_path, monkeypatch):
    f = _record(tmp_path)
    body = {
        "latitude": "far",
        "longitude": 5.7,
        "daily": {
            "temperature_2m_max": ["hot"],
            "temperature_2m_min": [None],
            "precipitation_sum": "3.2",
            "wind_speed_10m_max": [{"a": 1}],
            "cloud_cover_mean": ["88"],
        },
        "daily_units": ["not", "a", "dict"],
    }
    _om(monkeypatch, body=body)
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    (item,) = _obs(f)
    assert item["status"] == "ok"
    assert item["values"] == {
        "temperature_max_c": None,
        "temperature_min_c": None,
        "precipitation_mm": None,
        "windspeed_max_kmh": None,
        "cloud_cover_percent": 88.0,
    }
    assert item["grid_point"]["latitude"] is None and item["raw"]["daily_units"] is None
    jsonschema.validate(json.loads(f.read_text()), SCHEMA)


def test_an_oversized_body_is_refused():
    from src.utils.fetch_provenance import capped_json

    declared = SimpleNamespace(headers={"Content-Length": str(3 * 1024 * 1024)})
    with pytest.raises(ValueError, match="too_large"):
        capped_json(declared)
    chunks = SimpleNamespace(
        headers={},
        iter_content=lambda n: iter([b"x" * 65536] * 40),
        close=lambda: None,
    )
    with pytest.raises(ValueError, match="too_large"):
        capped_json(chunks)
    ok = SimpleNamespace(headers={}, iter_content=lambda n: iter([b'{"a":', b" 1}"]))
    assert capped_json(ok) == {"a": 1}


def test_an_oversized_open_meteo_body_is_an_outage(tmp_path, monkeypatch):
    f = _record(tmp_path)
    big = SimpleNamespace(
        status_code=200,
        url="u",
        headers={"Content-Length": str(10 * 1024 * 1024)},
        raise_for_status=lambda: None,
        json=lambda: pytest.fail("a huge body must not be parsed"),
        iter_content=lambda n: pytest.fail("a huge body must not be read"),
    )
    _om_fake(monkeypatch, big)
    assert wo.enrich_weather_observations(tmp_path / "weather", "", 0, True) == 0
    assert _obs(f) == []


@pytest.mark.parametrize("status", [400, 404])
def test_a_permanent_open_meteo_refusal_is_recorded_so_it_is_not_asked_again(
    tmp_path, monkeypatch, status
):
    f = _record(tmp_path)
    calls = []
    _om(monkeypatch, status=status, calls=calls)
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    (item,) = _obs(f)
    assert item["status"] == "no_data" and f"HTTP {status}" in item["reason"]
    assert item["query"]["models"] == "era5"
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    assert len(calls) == 1  # not asked again
    jsonschema.validate(json.loads(f.read_text()), SCHEMA)


# ---- Phase 3 default for the Open-Meteo switch ----------------------------------------------------


@pytest.mark.parametrize(
    "weather_cfg,expected",
    [({}, False), ({"fetch_api_data": True}, True), ({"fetch_api_data": False}, False)],
)
def test_phase3_asks_open_meteo_only_when_config_says_so(
    tmp_path, monkeypatch, weather_cfg, expected
):
    import phase3_enrich_data as p3

    (tmp_path / "weather").mkdir()
    seen = []
    monkeypatch.setattr(
        wo,
        "enrich_weather_observations",
        lambda d, token, max_items, fetch: seen.append(fetch) or 0,
    )
    monkeypatch.setattr(p3, "_repair_weather", lambda out: 0)
    monkeypatch.setattr(p3, "_link_weather", lambda out: 0)
    monkeypatch.setattr(p3, "_update_lock_status", lambda msg: None)
    args = SimpleNamespace(output_dir=tmp_path, max_items=0)
    config = {"weather": weather_cfg} if weather_cfg else {}
    p3._weather_steps(args, config, lambda name, fn: fn())
    assert p3.FETCH_API_DATA_DEFAULT is False and seen == [expected]

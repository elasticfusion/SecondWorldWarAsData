"""TODO review group t3: noaa_weather_skipped observe (C2), geocode step via the cascade (G),
sameAs / elevation failures said (D)."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("S3_BUCKET", "test-bucket")

import pytest  # noqa: E402

import phase3_enrich_data as P  # noqa: E402
import src.enrichment.places_grok_geocode as G  # noqa: E402
from src.enrichment.places_grok_geocode import GeocodeResult  # noqa: E402
from src.utils import observe as obs  # noqa: E402
from src.utils.ids import new_ulid  # noqa: E402


# --- C2: noaa_weather_skipped -----------------------------------------------------------------
@pytest.fixture
def steps(monkeypatch, tmp_path):
    """Run _run_enrichment_steps with every step body stubbed: only the step names are recorded."""
    ran: list = []
    infos: list = []
    monkeypatch.setattr(
        P, "run_enrichment_step", lambda stats, name, fn: ran.append(name) or 0
    )
    monkeypatch.setattr(P, "_geocode_places", lambda *a, **k: 0)
    monkeypatch.setattr(P, "_geocode_late_places", lambda *a, **k: 0)
    monkeypatch.setattr(P, "_update_lock_status", lambda *a, **k: None)
    monkeypatch.setattr(P, "enrich_all_places", lambda *a, **k: 0)
    monkeypatch.setattr(P, "observe_info", lambda *a, **k: infos.append((a, k)))

    def go(people_only=False):
        args = SimpleNamespace(
            output_dir=tmp_path / "out",
            cache_dir=tmp_path / "cache",
            max_items=0,
            people_only=people_only,
            batch=False,
        )
        P._run_enrichment_steps(args, {}, object(), {}, 1)
        return args

    go.ran, go.infos = ran, infos
    return go


def test_no_weather_dir_skips_noaa_step_and_says_why(steps, tmp_path):
    args = steps()
    assert "noaa_weather" not in steps.ran
    skipped = [i for i in steps.infos if i[0][:2] == ("phase3", "noaa_weather_skipped")]
    assert len(skipped) == 1
    fields = skipped[0][1]
    assert "no output/weather directory" in fields["note"]
    assert fields["weather_dir"] == str(args.output_dir / "weather")


def test_weather_dir_present_runs_noaa_step_without_skip_note(steps, tmp_path):
    (tmp_path / "out" / "weather").mkdir(parents=True)
    steps()
    assert "noaa_weather" in steps.ran
    assert not [
        i for i in steps.infos if i[0][:2] == ("phase3", "noaa_weather_skipped")
    ]


def test_people_only_neither_runs_nor_skips_noaa(steps):
    steps(people_only=True)
    assert "noaa_weather" not in steps.ran
    assert not [
        i for i in steps.infos if i[0][:2] == ("phase3", "noaa_weather_skipped")
    ]


# --- G: _enrich_places_and_geocode through the real cascade, fake geocoders ------------------
def _write_place(d: Path, fname: str, name: str) -> None:
    (d / fname).write_text(
        json.dumps(
            {
                "PlaceID": new_ulid(),
                "current_name": name,
            }
        ),
        encoding="utf-8",
    )


def _read(d: Path, fname: str) -> dict:
    return json.loads((d / fname).read_text(encoding="utf-8"))


@pytest.fixture
def geo(monkeypatch, tmp_path):
    import src.enrichment.hill_geocode as H
    import src.enrichment.nominatim_geocode as N

    calls = {"nominatim": [], "hill": [], "grok": []}
    towns = {
        "Aachen": GeocodeResult(
            found=True,
            latitude=50.78,
            longitude=6.08,
            country="Germany",
            confidence=0.9,
            source="osm",
        )
    }

    def nominatim(name, place, client):
        calls["nominatim"].append(name)
        return towns.get(name, GeocodeResult(found=False))

    def hill(name, place, client):
        calls["hill"].append(name)
        if name == "Hill 400":
            return GeocodeResult(
                found=True, latitude=50.7, longitude=6.4, confidence=0.8, source="hill"
            )
        return GeocodeResult(found=False, note="not a height feature")

    def grok(name, place, client):
        calls["grok"].append(name)
        if name == "Bastogne Woods":
            return GeocodeResult(
                found=True,
                latitude=50.0,
                longitude=5.7,
                country="Belgium",
                confidence=0.7,
                source="grok",
            )
        return GeocodeResult(found=False)

    monkeypatch.setattr(N, "make_nominatim_geocoder", lambda cache: nominatim)
    monkeypatch.setattr(H, "make_hill_geocoder", lambda cache: hill)
    monkeypatch.setattr(G, "geocode_place", grok)
    monkeypatch.setattr(P, "load_config", lambda *a, **k: {})
    monkeypatch.setattr(P, "enrich_all_places", lambda *a, **k: 0)
    monkeypatch.setattr(P, "link_parent_place_ids", lambda *a, **k: 0)
    monkeypatch.setattr(P, "_update_lock_status", lambda *a, **k: None)
    monkeypatch.setattr(G, "_known_person_names", lambda d: set())
    places = tmp_path / "out" / "places"
    places.mkdir(parents=True)
    args = SimpleNamespace(
        output_dir=tmp_path / "out", cache_dir=tmp_path / "cache", max_items=0
    )

    def run_step(name, fn):
        return fn()

    return SimpleNamespace(calls=calls, places=places, args=args, run_step=run_step)


def test_step_gives_places_coordinates_from_the_cascade(geo):
    _write_place(geo.places, "aachen.json", "Aachen")
    _write_place(geo.places, "hill400.json", "Hill 400")
    _write_place(geo.places, "woods.json", "Bastogne Woods")
    _write_place(geo.places, "nowhere.json", "Nowhere")
    stats: dict = {}

    n = P._enrich_places_and_geocode(geo.args, object(), 1, geo.run_step, stats)

    assert n == 3
    a = _read(geo.places, "aachen.json")
    assert (a["latitude"], a["longitude"], a["country"]) == (50.78, 6.08, "Germany")
    assert a["geocode_source"] == "osm" and a["enrichment_status"] == "geocoded"
    assert _read(geo.places, "hill400.json")["geocode_source"] == "hill"
    w = _read(geo.places, "woods.json")
    assert (w["coordinates"]["latitude"], w["geocode_source"]) == (50.0, "grok")
    nowhere = _read(geo.places, "nowhere.json")
    assert "coordinates" not in nowhere and nowhere["enrichment_status"] != "geocoded"
    # a hit stops the cascade: Aachen never reached the hill or Grok geocoder
    assert "Aachen" in geo.calls["nominatim"]
    assert "Aachen" not in geo.calls["hill"] + geo.calls["grok"]
    assert stats["geocode"]["status"] == "ok"
    assert stats["geocode"]["enriched"] == 3
    assert stats["geocode"]["attempted"] == 4 and stats["geocode"]["not_found"] == 1


def test_late_pass_geocodes_only_places_created_after_step_3(geo):
    _write_place(geo.places, "aachen.json", "Aachen")
    stats: dict = {}
    P._enrich_places_and_geocode(geo.args, object(), 1, geo.run_step, stats)
    first_calls = len(geo.calls["nominatim"])

    # image_place_link creates a place after step 3
    _write_place(geo.places, "woods.json", "Bastogne Woods")
    late = P._geocode_late_places(geo.args, object(), stats)

    assert late == 1
    assert _read(geo.places, "woods.json")["coordinates"]["longitude"] == 5.7
    assert geo.calls["nominatim"][first_calls:] == [
        "Bastogne Woods"
    ]  # Aachen not retried
    assert stats["geocode_new_places"]["status"] == "ok"
    assert stats["geocode_new_places"]["enriched"] == 1


def test_late_pass_is_skipped_and_said_when_step_3_had_errors(geo, monkeypatch):
    said: list = []
    monkeypatch.setattr(P, "observe", lambda *a, **k: said.append((a, k)))
    stats = {"geocode": {"status": "ok", "errors": 2}}
    _write_place(geo.places, "woods.json", "Bastogne Woods")

    assert P._geocode_late_places(geo.args, object(), stats) == 0

    assert geo.calls["nominatim"] == []
    assert said[0][0][:2] == ("geocode", "late_pass_skipped")
    assert said[0][1]["step3_errors"] == 2
    assert "next run" in said[0][1]["note"]
    assert "geocode_new_places" not in stats
    assert "coordinates" not in _read(geo.places, "woods.json")


def test_zero_geocoded_raises_an_anomaly(geo, monkeypatch):
    anomalies: list = []
    monkeypatch.setattr(P, "observe_anomaly", lambda *a, **k: anomalies.append((a, k)))
    _write_place(geo.places, "nowhere.json", "Nowhere")
    P._geocode_places(geo.args, object(), {}, "geocode")
    assert anomalies and anomalies[0][0][:2] == ("geocode", "zero_geocoded")
    assert "re-run phase 3" in anomalies[0][1]["note"]


# --- D: sameAs / elevation failures are said, never silent -------------------------------------
@pytest.fixture
def warned(monkeypatch):
    obs.reset_counted_warnings()
    seen: list = []
    monkeypatch.setattr(
        obs, "observe_warn", lambda scope, event, **k: seen.append((scope, event, k))
    )
    yield seen
    obs.reset_counted_warnings()
    G.configure_elevation(False, None)


def _hit(**kw):
    return GeocodeResult(
        found=True,
        latitude=49.11,
        longitude=-1.09,
        country="France",
        confidence=0.9,
        source="osm",
        **kw,
    )


def test_sameas_failure_is_said_and_the_geocode_is_kept(warned, monkeypatch):
    import src.extraction.enrich_places as EP

    def boom(*a, **k):
        raise ValueError("bad sameAs")

    monkeypatch.setattr(EP, "_add_place_sameas", boom)
    place: dict = {"PlaceID": "x"}
    status = G._apply_result(
        place, _hit(external_ids=["https://www.openstreetmap.org/node/1"])
    )

    assert status == "geocoded" and place["latitude"] == 49.11
    assert len(warned) == 1
    scope, event, fields = warned[0]
    assert (scope, event) == ("geocode", "sameas_fold_failed")
    assert fields["err"] == "ValueError"
    assert "fix it and re-run" in fields["note"]


def test_elevation_failure_is_said_and_the_geocode_is_kept(
    warned, monkeypatch, tmp_path
):
    def boom(*a, **k):
        raise RuntimeError("DEM down")

    monkeypatch.setattr("src.enrichment.elevation_verify.terrain_elevation", boom)
    G.configure_elevation(True, tmp_path / "elev")
    place: dict = {"PlaceID": "x"}
    G._apply_result(place, _hit())

    assert place["latitude"] == 49.11 and "elevation_m" not in place
    assert len(warned) == 1
    scope, event, fields = warned[0]
    assert (scope, event) == ("geocode", "elevation_capture_failed")
    assert fields["err"] == "RuntimeError"
    assert "elevation" in fields["note"]


def test_repeated_elevation_failures_are_counted_not_flooded(
    warned, monkeypatch, tmp_path
):
    def boom(*a, **k):
        raise RuntimeError("DEM down")

    monkeypatch.setattr("src.enrichment.elevation_verify.terrain_elevation", boom)
    G.configure_elevation(True, tmp_path / "elev")
    for _ in range(3):
        G._apply_result({"PlaceID": "x"}, _hit())
    assert len(warned) == 1  # said at count 1; repeats are counted
    assert obs.counted_warning_totals("geocode", "elevation_capture_failed") == {
        ("RuntimeError",): 3
    }

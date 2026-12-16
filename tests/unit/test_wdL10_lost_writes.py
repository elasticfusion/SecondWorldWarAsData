"""Group L10: an enrichment step must write only ITS changes onto the record's current content
(a concurrent writer's update survives), and a refused write must not mark the entity done.
"""

import json
from pathlib import Path
from unittest import mock

import pytest

from src.enrichment import openserp_enrichment as oe
from src.utils import record_delta as rd

PID = "01HX7YZABCDEFGHJKMNPQRSTVW"
IMG_A = {"url": "https://i.example/a.png"}
IMG_B = {"url": "https://i.example/b.png"}
IMG_C = {"url": "https://i.example/c.png"}


def _person(tmp_path, **extra):
    d = tmp_path / "output" / "people"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "p.json"
    f.write_text(json.dumps({"PersonID": PID, "name": "Able", **extra}))
    return f


def _read(f):
    return json.loads(Path(f).read_text())


@pytest.fixture
def driver(monkeypatch):
    monkeypatch.setattr(oe, "_reset_and_check_reachable", lambda url: True)
    monkeypatch.setattr(oe, "_openserp_recently_searched", lambda d: False)
    monkeypatch.setattr(oe, "_collect_person_candidates", lambda f, n, d, u: {})
    oe.reset_metrics()


def test_the_people_driver_keeps_a_write_made_during_the_search(
    tmp_path, driver, monkeypatch
):
    f = _person(tmp_path, images=[IMG_A])

    def verify_and_apply(cands, data, name, grok, max_images, max_web):
        data["images"].append(IMG_B)
        other = _read(f)  # a concurrent task writes while the (slow) search runs
        other["aliases"] = ["Abe"]
        f.write_text(json.dumps(other))
        return True

    monkeypatch.setattr(oe, "_verify_and_apply", verify_and_apply)
    assert oe.enrich_people_with_openserp(f.parent, "http://serp", object()) == 1
    now = _read(f)
    assert now["aliases"] == ["Abe"]
    assert [i["url"] for i in now["images"]] == [IMG_A["url"], IMG_B["url"]]
    assert (
        now["openserp_searched"] is True and oe.get_metrics()["entities_searched"] == 1
    )


def test_a_refused_write_does_not_mark_the_person_searched(
    tmp_path, driver, monkeypatch
):
    f = _person(tmp_path)

    def verify_and_apply(cands, data, name, grok, max_images, max_web):
        data["not_in_the_schema"] = 1  # the guard refuses the record
        return True

    monkeypatch.setattr(oe, "_verify_and_apply", verify_and_apply)
    assert oe.enrich_people_with_openserp(f.parent, "http://serp", object()) == 0
    m = oe.get_metrics()
    assert m["entities_searched"] == 0 and m["entities_enriched"] == 0
    assert m["write_failed"] == 1
    assert "openserp_searched" not in _read(f)  # searched again next run


def test_people_are_loaded_lazily_one_at_a_time(tmp_path, monkeypatch):
    f1 = _person(tmp_path)
    f2 = f1.parent / "q.json"
    f2.write_text(json.dumps({"PersonID": PID[:-1] + "X", "name": "Baker"}))
    monkeypatch.setattr(oe, "_openserp_recently_searched", lambda d: False)
    it = oe._collect_people_candidates(f1.parent, "http://serp", None)
    first = next(it)
    # the second record changes after the first was handed out: it is read only when reached
    f2.write_text(
        json.dumps({"PersonID": PID[:-1] + "X", "name": "Baker", "aliases": ["B"]})
    )
    second = next(it)
    assert first["name"] == "Able" and second["data"]["aliases"] == ["B"]


def test_a_refused_write_does_not_mark_a_place_searched(tmp_path, driver, monkeypatch):
    d = tmp_path / "output" / "places"
    d.mkdir(parents=True)
    f = d / "pl.json"
    f.write_text(json.dumps({"PlaceID": PID, "name": "Bastogne"}))
    monkeypatch.setattr(oe, "place_name_variants", lambda data: ["Bastogne"])
    monkeypatch.setattr(oe, "_usable_entity_name", lambda *a, **k: True)

    def enrich_one(data, url, grok, *a, **k):
        data["not_in_the_schema"] = 1
        return True

    monkeypatch.setattr(oe, "enrich_one_place", enrich_one)
    assert oe.enrich_places_with_openserp(d, "http://serp", object()) == 0
    assert "openserp_searched" not in _read(f)
    assert oe.get_metrics()["entities_searched"] == 0


def test_exact_download_keeps_a_concurrent_write_and_not_counts_a_refused_one(
    tmp_path, monkeypatch
):
    from src.enrichment import exact_download as ed

    d = tmp_path / "output" / "bibliography"
    d.mkdir(parents=True)
    f = d / "b.json"
    f.write_text(json.dumps({"BibliographyID": PID, "title": "T"}))
    monkeypatch.setattr(ed, "_bucket", lambda: (object(), "data"))
    monkeypatch.setattr(ed, "exact_finding", lambda e: {"source": "archive_org"})
    monkeypatch.setattr(ed, "_needs_download", lambda e: True)

    def attempt(entry, config, s3, bucket):
        entry["download_status"] = "skipped"
        other = _read(f)
        other["alt_title"] = "kept"
        f.write_text(json.dumps(other))
        return "none"

    monkeypatch.setattr(ed, "_attempt", attempt)
    ed.run(d, {})
    now = _read(f)
    assert now["alt_title"] == "kept" and now["download_status"] == "skipped"

    def refused(entry, config, s3, bucket):
        entry["not_in_the_schema"] = 1
        return "ingested"

    monkeypatch.setattr(ed, "_attempt", refused)
    with mock.patch("src.utils.observe.observe_error") as err:
        assert ed.run(d, {}) == 0  # not counted as ingested
    assert ("exact_download", "write_failed") in [
        c.args[:2] for c in err.call_args_list
    ]


def test_drop_infected_photos_keeps_a_photo_added_meanwhile(tmp_path, monkeypatch):
    from src.enrichment import web_photos as wp

    bad = {
        "url": "https://i.example/bad.png",
        "local_path": "output/photos/files/bad.png",
    }
    ok = {"url": "https://i.example/ok.png", "local_path": "output/photos/files/ok.png"}
    new = {
        "url": "https://i.example/new.png",
        "local_path": "output/photos/files/new.png",
    }
    root = tmp_path / "output"
    f = _person(tmp_path, images=[bad, ok])
    monkeypatch.setattr(wp, "_s3_and_bucket", lambda: (object(), "b"))

    def drop(images):
        images.remove(bad)  # what drop_infected does
        other = _read(f)  # a concurrent writer appends a photo meanwhile
        other["images"].append(new)
        f.write_text(json.dumps(other))
        return 1

    monkeypatch.setattr(wp, "drop_infected", drop)
    assert wp.drop_infected_photos(root) == 1
    assert [i["url"] for i in _read(f)["images"]] == [ok["url"], new["url"]]


def test_a_refused_infected_sweep_write_says_what_to_do(tmp_path, monkeypatch):
    from src.enrichment import web_photos as wp
    from src.utils.observe import reset_counted_warnings

    bad = {
        "url": "https://i.example/bad.png",
        "local_path": "output/photos/files/bad.png",
    }
    f = _person(tmp_path, images=[bad])
    monkeypatch.setattr(wp, "_s3_and_bucket", lambda: (object(), "b"))

    def drop(images):
        images.remove(bad)
        return 1

    monkeypatch.setattr(wp, "drop_infected", drop)
    monkeypatch.setattr(rd, "persist_delta", lambda *a, **k: False)
    reset_counted_warnings()
    with mock.patch("src.enrichment.web_photos.observe_warn_counted") as warn:
        assert wp.drop_infected_photos(tmp_path / "output") == 0
    assert warn.call_args.args[:2] == ("web_photos", "infected_write_blocked")
    assert "rerun Phase 3" in warn.call_args.kwargs["note"]
    assert _read(f)["images"] == [bad]


def test_places_geo_writes_only_derived_fields_and_counts_a_refusal(tmp_path):
    from src.enrichment import places_geo as pg

    d = tmp_path / "output" / "places"
    d.mkdir(parents=True)
    f = d / "pl.json"
    f.write_text(
        json.dumps(
            {
                "PlaceID": PID,
                "name": "Bastogne",
                "coordinates": {"latitude": 50.0, "longitude": 5.7},
            }
        )
    )
    orig = pg._load_place

    def load_then_other_writer(path):
        rec = orig(path)
        other = json.loads(path.read_text())
        other["aliases"] = ["Bastenaken"]  # written after the load
        path.write_text(json.dumps(other))
        return rec

    with mock.patch.object(pg, "_load_place", load_then_other_writer):
        report = pg.enrich_places_dir(d, write=True)
    now = _read(f)
    assert report.derived_fields_added == 1 and now["bounding_box"]
    assert now["aliases"] == ["Bastenaken"]

    with mock.patch.object(pg, "_write_place", return_value=False):
        f.write_text(
            json.dumps(
                {
                    "PlaceID": PID,
                    "name": "X",
                    "coordinates": {"latitude": 50.0, "longitude": 5.7},
                }
            )
        )
        report = pg.enrich_places_dir(d, write=True)
    assert report.derived_fields_added == 0 and report.write_failed == 1


def test_geo_report_refused_write_returns_none(tmp_path):
    from src.enrichment import places_geo as pg

    with mock.patch("src.utils.file_lock.write_json_with_lock", return_value=False):
        assert pg.write_geo_report(tmp_path, pg.PlaceGeoReport()) is None


def test_geocode_refused_write_is_not_counted_geocoded(tmp_path):
    from src.enrichment import places_grok_geocode as g

    d = tmp_path / "output" / "places"
    d.mkdir(parents=True)
    f = d / "pl.json"
    f.write_text(json.dumps({"PlaceID": PID, "name": "Bastogne"}))
    report = g.GeocodeRunReport()
    result = g.GeocodeResult(found=True, latitude=50.0, longitude=5.7, confidence=0.9)
    with (
        mock.patch.object(g, "_write_place", return_value=False),
        mock.patch.object(g, "is_geocodable_name", return_value=True),
    ):
        g._geocode_one_file(f, object(), True, False, report, lambda *a: result)
    assert report.geocoded == 0 and report.errors == 1
    assert "coordinates" not in _read(f)


def test_observation_write_adds_only_the_observations(tmp_path):
    from src.enrichment import weather_observations as wo
    from tests.weather_fixtures import weather_record

    d = tmp_path / "output" / "weather"
    d.mkdir(parents=True)
    f = d / "w.json"
    rec = weather_record()
    f.write_text(json.dumps(rec))
    other = dict(rec, location={"place_name": "x", "latitude": 50.0, "longitude": 5.7})
    seen = {}

    def fake_delta(path, before, after, scope):
        seen["delta_keys"] = {k for k in after if before.get(k) != after[k]}
        f.write_text(json.dumps(other))  # whatever lands, the delta is these fields
        return True

    item = {
        "provider": "noaa_cdo",
        "status": "ok",
        "date": "1944-06-06",
        "fetched_at": "t",
        "query": {},
    }
    with mock.patch("src.utils.record_delta.persist_delta", fake_delta):
        assert wo._write(f, [item]) is True
    assert seen["delta_keys"] == {"observations", "source_type"}


def test_an_unreadable_record_in_the_infected_sweep_is_alerted(tmp_path):
    from src.enrichment import web_photos as wp

    f = tmp_path / "r.json"
    f.write_text('{"images": [{"local_path": "x"}] oops')
    with mock.patch("src.enrichment.web_photos.observe_warn_counted") as warn:
        assert wp._with_stored_photos(f) is None
    assert warn.call_args.args[:2] == ("web_photos", "sweep_record_unreadable")
    assert "rerun Phase 3" in warn.call_args.kwargs["note"]

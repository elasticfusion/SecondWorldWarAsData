"""weather_observations: ``select_wanted`` holds no record bodies; ``_write`` re-reads the record
and adds only ``observations`` (and hybrid) to the fresh copy."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import src.enrichment.weather_observations as wo  # noqa: E402
from tests.weather_fixtures import weather_record  # noqa: E402

BASTOGNE = (50.0, 5.7)


def _weather_file(tmp_path, name, **over):
    d = tmp_path / "weather"
    d.mkdir(exist_ok=True)
    rec = weather_record(
        location={
            "place_name": "Bastogne",
            "PlaceID": None,
            "latitude": BASTOGNE[0],
            "longitude": BASTOGNE[1],
        },
        **over,
    )
    (d / name).write_text(json.dumps(rec))
    return d / name


def _item(provider="ghcnd_pinned", version="3.35-test", status="ok"):
    return {
        "provider": provider,
        "version": version,
        "status": status,
        "date": "1944-06-06",
        "fetched_at": "2026-12-16T00:00:00+00:00",
        "query": {},
    }


def _rd(f):
    return json.loads(f.read_text())


def test_wanted_items_carry_no_record_body(tmp_path):
    _weather_file(tmp_path, "a.json")
    (w,), _skips, _ = wo.select_wanted(tmp_path / "weather")
    assert (w.file.name, w.lat, w.lon, w.date) == ("a.json", *BASTOGNE, "1944-06-06")
    assert not any(isinstance(x, dict) for x in (w.file, w.lat, w.lon, w.date, w.have))


def test_edit_between_selection_and_write_is_kept(tmp_path):
    f = _weather_file(tmp_path, "a.json")
    wo.select_wanted(tmp_path / "weather")
    rec = _rd(f)
    rec["time_source"] = "edited by another writer"
    f.write_text(json.dumps(rec))
    assert wo._write(f, [_item()]) is True
    out = _rd(f)
    assert out["time_source"] == "edited by another writer"
    assert [i["provider"] for i in out["observations"]] == ["ghcnd_pinned"]
    assert out["source_type"] == "hybrid"  # narrative + a provider's data


def test_deleted_record_is_skipped_and_alerted(tmp_path, monkeypatch):
    f = _weather_file(tmp_path, "a.json")
    warned = []
    monkeypatch.setattr(
        wo,
        "observe_warn_counted",
        lambda *a, **k: warned.append((a[1], k["note"])),
    )
    f.unlink()  # gone after selection
    assert wo._write(f, [_item()]) is False
    assert not f.exists()  # never re-created
    assert warned[0][0] == "observation_record_gone" and "Re-run" in warned[0][1]


def test_an_answer_another_writer_already_recorded_is_not_duplicated(tmp_path):
    f = _weather_file(tmp_path, "a.json", observations=[_item()])
    assert wo._write(f, [_item()]) is True
    assert len(_rd(f)["observations"]) == 1


def test_a_no_data_answer_does_not_make_the_record_hybrid(tmp_path):
    f = _weather_file(tmp_path, "a.json")
    assert wo._write(f, [_item(status="no_data")]) is True
    assert _rd(f)["source_type"] == "extracted"


@pytest.mark.parametrize("kind", ["forecast", "planning_requirement"])
def test_forecasts_and_planning_requirements_are_never_asked(tmp_path, kind):
    _weather_file(
        tmp_path,
        "a.json",
        extracted_data={"description": "x", "observation_type": kind},
    )
    wanted, skips, _ = wo.select_wanted(tmp_path / "weather")
    assert wanted == [] and skips["not_observed"] == 1

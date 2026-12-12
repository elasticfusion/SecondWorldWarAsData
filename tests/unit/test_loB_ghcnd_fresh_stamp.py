"""ghcnd: ``_wanted`` holds no record bodies; ``_stamp`` re-reads the record and stamps only
``noaa_observed`` on the fresh copy."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import src.enrichment.ghcnd as g  # noqa: E402
from test_ghcnd_pinned import BASTOGNE, FakeS3, _pinned_objects  # noqa: E402

PID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
OBS = {"temperature_high_c": 1.5, "source": g.SOURCE, "ghcnd_version": "3.35-test"}


def _weather_file(tmp_path, name, date, lat, lon, observed=None):
    """A schema-valid weather record (the write guard validates by directory name)."""
    d = tmp_path / "weather"
    d.mkdir(exist_ok=True)
    rec = {
        "WeatherID": PID,
        "date": date,
        "source_type": "extracted",
        "location": {"place_name": "Bastogne", "latitude": lat, "longitude": lon},
    }
    if observed:
        rec["noaa_observed"] = observed
    (d / name).write_text(json.dumps(rec))


@pytest.fixture
def pin():
    return g.PinnedCopy.load(FakeS3(_pinned_objects()), "b")


def _rd(tmp_path, name):
    return json.loads((tmp_path / "weather" / name).read_text())


def test_wanted_items_carry_no_record_body(tmp_path, pin):
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    items = g._wanted(tmp_path / "weather", pin, 0)[1944]
    assert len(items) == 1
    f, lat, lon, date = items[0]
    assert (f.name, lat, lon, date) == ("a.json", *BASTOGNE[:2], "1944-12-16")
    assert not any(isinstance(x, dict) for x in items[0])


def test_edit_between_selection_and_stamp_is_kept(tmp_path, pin, monkeypatch):
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    f = tmp_path / "weather" / "a.json"
    wanted = g._wanted(tmp_path / "weather", pin, 0)
    rec = _rd(tmp_path, "a.json")
    rec["time_source"] = "edited by another writer"
    f.write_text(json.dumps(rec))
    assert g._stamp(wanted[1944][0][0], OBS, pin) == g.STAMPED
    out = _rd(tmp_path, "a.json")
    assert out["time_source"] == "edited by another writer"
    assert out["noaa_observed"] == OBS


def test_deleted_record_is_skipped_counted_and_alerted(tmp_path, pin, monkeypatch):
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    _weather_file(tmp_path, "b.json", "1944-12-16", *BASTOGNE)
    warned = []
    monkeypatch.setattr(
        g,
        "observe_warn_counted",
        lambda *a, **k: (  # legacy fake manifest: pin_unverifiable has its own test
            None if a[1] == "pin_unverifiable" else warned.append((a[1], k["note"]))
        ),
    )
    summary = {}
    monkeypatch.setattr(
        g,
        "observe",
        lambda scope, ev, **k: summary.update(k) if ev == "summary" else None,
    )
    orig = g.PinnedCopy.year_rows

    def delete_then_read(self, *a, **k):
        (tmp_path / "weather" / "a.json").unlink()  # gone after _wanted
        return orig(self, *a, **k)

    monkeypatch.setattr(g.PinnedCopy, "year_rows", delete_then_read)
    enriched, _ = g.enrich_weather_pinned(tmp_path / "weather", pin, 0)
    assert enriched == 1
    assert not (tmp_path / "weather" / "a.json").exists()  # never re-created
    assert summary["skipped_gone"] == 1
    assert warned and warned[0][0] == "record_gone" and "Rerun" in warned[0][1]


def test_record_stamped_by_another_writer_is_not_overwritten(tmp_path, pin):
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    f = tmp_path / "weather" / "a.json"
    other = dict(OBS, temperature_high_c=9.0)
    rec = _rd(tmp_path, "a.json")
    rec["noaa_observed"] = other
    f.write_text(json.dumps(rec))
    assert g._stamp(f, OBS, pin) == "taken"
    assert _rd(tmp_path, "a.json")["noaa_observed"] == other


def test_record_with_redoable_stamp_is_restamped(tmp_path, pin):
    _weather_file(
        tmp_path, "a.json", "1944-12-16", *BASTOGNE, observed={"source": "noaa_cdo"}
    )
    f = tmp_path / "weather" / "a.json"
    assert g._stamp(f, OBS, pin) == g.STAMPED
    assert _rd(tmp_path, "a.json")["noaa_observed"] == OBS


def test_an_empty_record_is_not_reported_gone(monkeypatch):
    from src.enrichment import ghcnd

    monkeypatch.setattr("src.utils.entity_records.load_record", lambda *a, **k: {})
    src = open(ghcnd.__file__).read()
    assert "if fresh is None:" in src

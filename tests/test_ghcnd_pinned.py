"""D25-N: observed weather from the pinned GHCN-Daily copy."""

import gzip
import io
import json
from pathlib import Path

import jsonschema
import pytest

import src.enrichment.ghcnd as g
from src.schemas.weather_output import WEATHER_OUTPUT_SCHEMA as SCHEMA
from src.utils.geo import bearing_deg, compass16

BASTOGNE = (50.0, 5.7)


def _station_line(sid, lat, lon, name):
    return f"{sid:<11} {lat:8.4f} {lon:9.4f} {100.0:6.1f} {'':2} {name:<30}\n"


STATIONS_TXT = (
    _station_line("NEAR0000001", 50.1, 5.7, "NEAR NORTH")
    + _station_line("FAR00000001", 51.5, 4.4, "FAR WEST")
    + _station_line("BAD00000001", 0.0, 0.0, "X")[:20]  # malformed, skipped
)


def _csv_gz(rows):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as fh:
        fh.write("".join(",".join(r) + "\n" for r in rows).encode())
    return buf.getvalue()


ROWS = [
    ("NEAR0000001", "19441216", "TMAX", "-25", "", "", "S", ""),
    ("FAR00000001", "19441216", "TMAX", "50", "", "", "S", ""),
    ("FAR00000001", "19441216", "PRCP", "30", "", "", "S", ""),
    ("NEAR0000001", "19441216", "SNOW", "80", "", "", "S", ""),
    ("NEAR0000001", "19441216", "TMIN", "-90", "", "G", "S", ""),  # flagged: dropped
    ("NEAR0000001", "19441216", "WT01", "1", "", "", "S", ""),  # unmapped: dropped
    ("NEAR0000001", "19441217", "TMAX", "10", "", "", "S", ""),  # other date: dropped
]


class _Body:
    def __init__(self, data):
        self._b = io.BytesIO(data)

    def close(self):
        pass

    def read(self, n=-1):
        return self._b.read(n)


class FakeS3:
    def __init__(self, objects):
        self.objects = objects

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            err = Exception("missing")
            err.response = {"Error": {"Code": "NoSuchKey"}}  # type: ignore[attr-defined]
            raise err
        return {"Body": _Body(self.objects[Key])}


def _pinned_objects(years=(1944,)):
    cur = {"version": "3.35-test", "years": list(years)}
    return {
        f"{g.PIN_PREFIX}/CURRENT.json": json.dumps(cur).encode(),
        f"{g.PIN_PREFIX}/3.35-test/ghcnd-stations.txt": STATIONS_TXT.encode(),
        g.year_key("3.35-test", 1944): _csv_gz(ROWS),
    }


def test_parse_stations_skips_malformed():
    st = g.parse_stations(STATIONS_TXT)
    assert set(st) == {"NEAR0000001", "FAR00000001"}
    assert st["NEAR0000001"] == (50.1, 5.7, "NEAR NORTH")


def test_year_rows_filters_date_element_and_quality():
    rows = g.read_year_rows(io.BytesIO(_csv_gz(ROWS)), {"19441216"})
    assert set(rows) == {"19441216"}
    assert set(rows["19441216"]) == {"TMAX", "PRCP", "SNOW"}


def test_observed_uses_closest_station_per_element_with_units():
    stations = g.parse_stations(STATIONS_TXT)
    rows = g.read_year_rows(io.BytesIO(_csv_gz(ROWS)), {"19441216"})
    obs = g.build_observed(
        rows["19441216"], stations, *BASTOGNE, "1944-12-16", "v1", 500.0
    )
    assert obs is not None
    assert obs["temperature_high_c"] == -2.5  # the NEAR station, tenths -> degrees
    assert obs["precipitation_mm"] == 3.0  # only FAR recorded it, so FAR is used
    assert obs["snowfall_mm"] == 80  # mm, not tenths
    assert obs["station_id"] == "NEAR0000001"  # nearest contributing station
    assert obs["station_direction"] == "N"
    assert obs["element_stations"]["PRCP"]["station_id"] == "FAR00000001"
    assert obs["element_stations"]["PRCP"]["distance_km"] > 100
    assert obs["ghcnd_version"] == "v1"
    assert obs["source"] == "noaa_ghcnd_pinned"
    assert obs["pinned_key"] == g.year_key("v1", 1944)
    assert obs["source_url"].endswith("/1944.csv.gz")
    assert "temperature_low_c" not in obs  # the flagged value never reached it
    assert obs["raw_elements"]["TMAX"] == -25  # as GHCN-Daily states it (tenths)
    jsonschema.validate(
        {"noaa_observed": obs},
        {
            "type": "object",
            "properties": {"noaa_observed": SCHEMA["properties"]["noaa_observed"]},
        },
    )


def test_no_station_data_is_not_stamped():
    stations = g.parse_stations(STATIONS_TXT)
    assert g.build_observed({}, stations, *BASTOGNE, "1944-12-16", "v1") is None
    unknown = {"TMAX": [("NOCOORDS", 10.0)]}
    assert g.build_observed(unknown, stations, *BASTOGNE, "1944-12-16", "v1") is None


def test_bearing_and_compass():
    assert compass16(bearing_deg(50.0, 5.0, 51.0, 5.0)) == "N"
    assert compass16(bearing_deg(50.0, 5.0, 50.0, 6.0)) == "E"
    assert compass16(bearing_deg(50.0, 5.0, 49.0, 4.0)) in {"SSW", "SW"}


def test_pin_load_absent_corrupt_and_present(monkeypatch):
    warned = []
    monkeypatch.setattr(g, "observe_warn", lambda *a, **k: warned.append(a[1]))
    assert g.PinnedCopy.load(FakeS3({}), "b") is None
    assert warned == []  # not pinned is normal, not an alert
    bad = FakeS3({f"{g.PIN_PREFIX}/CURRENT.json": b'{"version": "x"}'})
    assert g.PinnedCopy.load(bad, "b") is None
    assert warned == ["pin_corrupt"]
    pin = g.PinnedCopy.load(FakeS3(_pinned_objects()), "b")
    assert pin and pin.version == "3.35-test" and pin.years == {1944}


def _weather_file(tmp_path, name, date, lat, lon, observed=None):
    d = tmp_path / "weather"
    d.mkdir(exist_ok=True)
    rec = {"date": date, "location": {"latitude": lat, "longitude": lon}}
    if observed:
        rec["noaa_observed"] = observed
    f = d / name
    f.write_text(json.dumps(rec))
    return f


@pytest.fixture
def stamped(monkeypatch):
    out = {}

    def fake_write(f, before, after, scope):
        out[f.name] = after["noaa_observed"]
        return True

    import src.utils.record_delta as rd

    monkeypatch.setattr(rd, "persist_delta", fake_write)
    monkeypatch.setattr(
        "src.utils.entity_records.load_record",
        lambda f, *_a, **_k: json.loads(f.read_text()),
    )
    return out


def test_enrich_pinned_stamps_redoes_api_and_skips_unpinned(tmp_path, stamped):
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    _weather_file(
        tmp_path, "b.json", "1944-12-16", *BASTOGNE, observed={"source": "noaa_cdo"}
    )
    _weather_file(
        tmp_path,
        "c.json",
        "1944-12-16",
        *BASTOGNE,
        observed={"source": "noaa_ghcnd_pinned", "ghcnd_version": "3.35-test"},
    )
    _weather_file(tmp_path, "d.json", "1943-01-01", *BASTOGNE)  # year not pinned
    _weather_file(tmp_path, "e.json", "1944-12-18", *BASTOGNE)  # no rows that day
    pin = g.PinnedCopy.load(FakeS3(_pinned_objects()), "b")
    enriched, no_data = g.enrich_weather_pinned(tmp_path / "weather", pin, 0)
    assert (enriched, no_data) == (2, 1)
    assert set(stamped) == {"a.json", "b.json"}


def test_unreadable_year_alerts_and_continues(tmp_path, stamped, monkeypatch):
    warned = []
    monkeypatch.setattr(g, "observe_warn", lambda *a, **k: warned.append(a[1]))
    objs = _pinned_objects(years=(1944, 1945))  # 1945 listed but missing
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    _weather_file(tmp_path, "z.json", "1945-01-02", *BASTOGNE)
    pin = g.PinnedCopy.load(FakeS3(objs), "b")
    assert g.enrich_weather_pinned(tmp_path / "weather", pin, 0)[0] == 1
    assert warned == ["year_unreadable"]


def test_observed_without_pin_or_key_skips(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "_bucket_client", lambda: (None, ""))
    seen = []
    monkeypatch.setattr(g, "observe", lambda *a, **k: seen.append(a[:2]))
    assert g.enrich_weather_observed(tmp_path, "", 0) == 0
    assert seen == [("phase3", "noaa_skipped")]


def test_observed_with_key_and_no_pin_warns_then_uses_api(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "_bucket_client", lambda: (FakeS3({}), "b"))
    warned = []
    monkeypatch.setattr(g, "observe_warn", lambda *a, **k: warned.append(a[1]))
    calls = []
    import src.enrichment.noaa_weather as nw

    def fake_api(d, t, n, skip_years=frozenset()):
        calls.append(skip_years)
        return 4

    monkeypatch.setattr(nw, "enrich_weather_with_noaa", fake_api)
    assert g.enrich_weather_observed(tmp_path, "tok", 0) == 4
    assert warned == ["not_pinned"] and calls == [frozenset()]


def test_pinned_years_are_skipped_by_the_api_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "_bucket_client", lambda: (FakeS3(_pinned_objects()), "b"))
    monkeypatch.setattr(g, "enrich_weather_pinned", lambda *a: (3, 0))
    import src.enrichment.noaa_weather as nw

    seen = {}
    monkeypatch.setattr(
        nw,
        "enrich_weather_with_noaa",
        lambda d, t, n, skip_years=frozenset(): seen.update(skip=skip_years, n=n) or 1,
    )
    assert g.enrich_weather_observed(tmp_path, "tok", 5) == 4
    assert seen == {"skip": frozenset({"1944"}), "n": 2}


def test_pin_script_plan_and_years():
    import scripts.pin_ghcnd as p

    assert p.parse_years("1943-1945") == [1943, 1944, 1945]
    assert p.parse_years("1943,1945") == [1943, 1945]
    with pytest.raises(ValueError):
        p.parse_years("1-5")
    items = dict(p.plan("v9", [1944]))
    assert items["csv.gz/by_year/1944.csv.gz"] == g.year_key("v9", 1944)
    assert items["ghcnd-stations.txt"] == f"{g.PIN_PREFIX}/v9/ghcnd-stations.txt"


def _no_such_key():
    err = Exception("no such key")
    err.response = {"Error": {"Code": "NoSuchKey"}}
    return err


def test_pin_script_dry_run_copies_nothing(monkeypatch, capsys):
    import scripts.pin_ghcnd as p

    monkeypatch.setenv("S3_BUCKET", "bkt")
    calls = []

    class C:
        def get_object(self, **k):
            if k["Key"].endswith("CURRENT.json"):
                raise _no_such_key()
            return {"Body": _Body(b"3.35-x\n")}

        def copy(self, *a, **k):
            calls.append("copy")

        def head_object(self, **k):
            return {"ContentLength": 7}

        def put_object(self, **k):
            calls.append("put")

    import boto3

    monkeypatch.setattr(boto3, "client", lambda *a, **k: C())
    assert p.main(["--years", "1944"]) == 0
    assert calls == []
    assert p.main(["--years", "1944", "--apply"]) == 0
    assert calls.count("copy") == 4 and calls[-2:] == ["put", "put"]


def test_read_version_rejects_path_tricks():
    import scripts.pin_ghcnd as p

    class C:
        def get_object(self, **k):
            return {"Body": _Body(b"../evil")}

    with pytest.raises(ValueError):
        p.read_version(C())


def test_year_rows_counts_flagged_and_missing():
    rows = [
        ("A", "19441216", "TMAX", "-9999", "", "", "S", ""),
        ("A", "19441216", "TMAX", "x", "", "", "S", ""),
        ("A", "19441216", "TMIN", "5", "", "G", "S", ""),
        ("A", "19441216", "TMAX", "5", "", "", "S", ""),
    ]
    stats = {}
    out = g.read_year_rows(io.BytesIO(_csv_gz(rows)), {"19441216"}, stats)
    assert stats == {"bad": 2, "flagged": 1, "kept": 1}
    assert out["19441216"]["TMAX"] == [("A", 5.0)]


def test_pin_rejects_unsafe_version_and_years():
    assert g.valid_version("3.35-upd-2026112718")
    for bad in ("../x", "a/b", "a b", "", "x" * 65, "a\nb"):
        assert not g.valid_version(bad)
    tampered = FakeS3(
        {
            f"{g.PIN_PREFIX}/CURRENT.json": b'{"version": "../../output", "years": [1944]}'
        }
    )
    assert g.PinnedCopy.load(tampered, "b") is None
    wild = FakeS3({f"{g.PIN_PREFIX}/CURRENT.json": b'{"version": "v", "years": [3]}'})
    assert g.PinnedCopy.load(wild, "b") is None


def test_older_pinned_version_is_redone_but_current_is_not(tmp_path, stamped):
    _weather_file(
        tmp_path,
        "old.json",
        "1944-12-16",
        *BASTOGNE,
        observed={"source": "noaa_ghcnd_pinned", "ghcnd_version": "older"},
    )
    _weather_file(
        tmp_path,
        "cur.json",
        "1944-12-16",
        *BASTOGNE,
        observed={"source": "noaa_ghcnd_pinned", "ghcnd_version": "3.35-test"},
    )
    pin = g.PinnedCopy.load(FakeS3(_pinned_objects()), "b")
    assert g.enrich_weather_pinned(tmp_path / "weather", pin, 0) == (1, 0)
    assert set(stamped) == {"old.json"}


def test_max_items_caps_the_pinned_pass(tmp_path, stamped):
    for n in "abc":
        _weather_file(tmp_path, f"{n}.json", "1944-12-16", *BASTOGNE)
    pin = g.PinnedCopy.load(FakeS3(_pinned_objects()), "b")
    assert g.enrich_weather_pinned(tmp_path / "weather", pin, 2)[0] == 2


def test_stations_table_unreadable_alerts_once(tmp_path, stamped, monkeypatch):
    warned = []
    monkeypatch.setattr(g, "observe_warn", lambda *a, **k: warned.append(a[1]))
    objs = _pinned_objects()
    del objs[f"{g.PIN_PREFIX}/3.35-test/ghcnd-stations.txt"]
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    pin = g.PinnedCopy.load(FakeS3(objs), "b")
    assert g.enrich_weather_pinned(tmp_path / "weather", pin, 0) == (0, 0)
    assert warned == ["stations_unreadable"]


def test_current_unreadable_alerts(monkeypatch):
    warned = []
    monkeypatch.setattr(g, "observe_warn", lambda *a, **k: warned.append(a[1]))

    class Denied:
        def get_object(self, **k):
            err = Exception("denied")
            err.response = {"Error": {"Code": "AccessDenied"}}
            raise err

    assert g.PinnedCopy.load(Denied(), "b") is None
    assert warned == ["pin_unreadable"]


def test_pin_script_aborts_when_version_changes_mid_copy(monkeypatch):
    import boto3
    import scripts.pin_ghcnd as p

    monkeypatch.setenv("S3_BUCKET", "bkt")
    versions = iter([b"v1", b"v2"])
    puts = []

    class C:
        def get_object(self, **k):
            if k["Key"].endswith("CURRENT.json"):
                raise _no_such_key()
            return {"Body": _Body(next(versions))}

        def copy(self, *a, **k):
            pass

        def put_object(self, **k):
            puts.append(k["Key"])

    monkeypatch.setattr(boto3, "client", lambda *a, **k: C())
    assert p.main(["--years", "1944", "--apply"]) == 1
    assert puts == []  # CURRENT.json not written


def test_iam_denies_pinned_prefix_writes_on_every_role_that_can_write_the_bucket():
    root = Path(__file__).resolve().parents[1] / "cloudformation"
    iam = (root / "iam.yaml").read_text()
    # the ECS task role + the unused LambdaExecutionRole (kept one release, then removed)
    assert iam.count("Sid: NoPinnedWeatherWrites") == 2
    assert iam.count("reference/noaa-ghcnd/*") == 2
    # the Lambda roles that write the data bucket (trigger, ocr-merge, dedup/mdreview/urlreview UI)
    compute = (root / "compute.yaml").read_text()
    assert compute.count("Sid: NoPinnedWeatherWrites") == 5
    assert compute.count("reference/noaa-ghcnd/*") == 5


def test_streaming_reader_handles_small_chunks():
    class Small(_Body):
        def read(self, n=-1):
            return super().read(min(n, 7) if n and n > 0 else n)

    raw = _csv_gz(ROWS)
    rows = g.read_year_rows(io.BufferedReader(g._Raw(Small(raw))), {"19441216"})
    assert "TMAX" in rows["19441216"]

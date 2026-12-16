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


def _etag(data):
    import hashlib

    return '"' + hashlib.md5(data).hexdigest() + '"'  # noqa: S324 - a test ETag


def _sha256_b64(data):
    import base64
    import hashlib

    return base64.b64encode(hashlib.sha256(data).digest()).decode()


class FakeS3:
    def __init__(self, objects):
        self.objects = objects

    def _missing(self):
        err = Exception("missing")
        err.response = {"Error": {"Code": "NoSuchKey"}}  # type: ignore[attr-defined]
        return err

    def get_object(self, Bucket, Key, IfMatch=None):
        if Key not in self.objects:
            raise self._missing()
        if IfMatch and IfMatch != _etag(self.objects[Key]):
            err = Exception("changed")
            err.response = {"Error": {"Code": "PreconditionFailed"}}  # type: ignore[attr-defined]
            raise err
        return {"Body": _Body(self.objects[Key])}

    def head_object(self, Bucket, Key, ChecksumMode=None):
        if Key not in self.objects:
            raise self._missing()
        data = self.objects[Key]
        return {
            "ContentLength": len(data),
            "ChecksumSHA256": _sha256_b64(data),
            "ETag": _etag(data),
        }


def manifest_for(version, objects, with_checksum=True):
    """MANIFEST.json bytes for the pinned ``objects`` of ``version`` (as scripts/pin_ghcnd.py)."""
    prefix = f"{g.PIN_PREFIX}/{version}/"
    entries = []
    for key, data in sorted(objects.items()):
        if key.startswith(prefix) and not key.endswith("MANIFEST.json"):
            entry = {"key": key, "bytes": len(data), "etag": _etag(data)}
            if with_checksum:
                entry["checksum_sha256"] = _sha256_b64(data)
            entries.append(entry)
    return json.dumps({"version": version, "objects": entries}).encode()


def _pinned_objects(years=(1944,), version="3.35-test", manifest=True):
    """A pinned copy (with a verifiable MANIFEST.json unless ``manifest`` is False)."""
    cur = {"version": version, "years": list(years)}
    objects = {
        f"{g.PIN_PREFIX}/CURRENT.json": json.dumps(cur).encode(),
        f"{g.PIN_PREFIX}/{version}/ghcnd-stations.txt": STATIONS_TXT.encode(),
        g.year_key(version, 1944): _csv_gz(ROWS),
    }
    if manifest:
        objects[f"{g.PIN_PREFIX}/{version}/MANIFEST.json"] = manifest_for(
            version, objects
        )
    return objects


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
    # the nearest element's station is local at 500 km; PRCP's (>100 km) is far at a 50 km cap
    assert obs["far_station"] is False
    far = g.build_observed(
        rows["19441216"], stations, *BASTOGNE, "1944-12-16", "v1", 50.0
    )
    assert far["far_station"] is True
    assert far["element_stations"]["PRCP"]["far_station"] is True
    assert far["element_stations"]["TMAX"]["far_station"] is False
    # recorded as the weather record's provider item, which validates against the schema
    from src.enrichment import weather_observations as wo

    want = wo.Want(Path("w.json"), *BASTOGNE, "1944-12-16", None, frozenset())
    item = wo._ghcnd_item(far, want, "v1")
    assert item["far_station"] is True and item["station"]["id"] == "NEAR0000001"
    assert item["values"]["temperature_high_c"] == -2.5 and item["raw"]["TMAX"] == -25
    jsonschema.validate(
        {"observations": [item]},
        {
            "type": "object",
            "properties": {"observations": SCHEMA["properties"]["observations"]},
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


def _weather_file(tmp_path, name, date, lat, lon, observations=None):
    from tests.weather_fixtures import weather_record

    d = tmp_path / "weather"
    d.mkdir(exist_ok=True)
    rec = weather_record(
        date=date,
        location={
            "place_name": "x",
            "PlaceID": None,
            "latitude": lat,
            "longitude": lon,
        },
    )
    if observations:
        rec["observations"] = observations
    f = d / name
    f.write_text(json.dumps(rec))
    return f


def _have(provider, version):
    return {
        "provider": provider,
        "version": version,
        "status": "ok",
        "date": "1944-12-16",
        "fetched_at": "2026-12-16T00:00:00+00:00",
        "query": {},
    }


def _run(tmp_path, pin, max_items=0):
    from src.enrichment import weather_observations as wo

    wanted, _skips, _ = wo.select_wanted(tmp_path / "weather", max_items)
    out: dict = {}
    return wo.run_ghcnd(wanted, pin, out), out


def test_run_ghcnd_records_each_answer_skips_done_and_unpinned(tmp_path):
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    _weather_file(
        tmp_path,
        "c.json",
        "1944-12-16",
        *BASTOGNE,
        observations=[_have("ghcnd_pinned", "3.35-test")],
    )
    _weather_file(tmp_path, "d.json", "1943-01-01", *BASTOGNE)  # year not pinned
    _weather_file(tmp_path, "e.json", "1944-12-18", *BASTOGNE)  # no rows that day
    pin = g.PinnedCopy.load(FakeS3(_pinned_objects()), "b")
    counts, out = _run(tmp_path, pin)
    assert counts == {"ok": 1, "no_data": 1, "year_not_pinned": 1, "skipped_done": 1}
    by = {p.name: items[0] for p, items in out.items()}
    assert by["a.json"]["status"] == "ok" and by["a.json"]["version"] == "3.35-test"
    # the day nobody recorded is RECORDED as an answer (so it is not asked again), with why
    assert (
        by["e.json"]["status"] == "no_data"
        and "no pinned station" in by["e.json"]["reason"]
    )


def test_an_older_pinned_version_is_asked_again_and_both_are_kept(tmp_path):
    _weather_file(
        tmp_path,
        "old.json",
        "1944-12-16",
        *BASTOGNE,
        observations=[_have("ghcnd_pinned", "older")],
    )
    pin = g.PinnedCopy.load(FakeS3(_pinned_objects()), "b")
    counts, out = _run(tmp_path, pin)
    assert counts["ok"] == 1 and counts["skipped_done"] == 0
    from src.enrichment import weather_observations as wo

    assert wo._write(
        tmp_path / "weather" / "old.json", out[tmp_path / "weather" / "old.json"]
    )
    versions = [
        i["version"]
        for i in json.loads((tmp_path / "weather" / "old.json").read_text())[
            "observations"
        ]
    ]
    assert versions == ["older", "3.35-test"]  # never replaced, never merged


def test_unreadable_year_alerts_and_continues(tmp_path, monkeypatch):
    warned = []
    import src.enrichment.weather_observations as wo

    monkeypatch.setattr(wo, "observe_warn", lambda *a, **k: warned.append(a[1]))
    objs = _pinned_objects(years=(1944, 1945))  # 1945 listed but missing
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    _weather_file(tmp_path, "z.json", "1945-01-02", *BASTOGNE)
    pin = g.PinnedCopy.load(FakeS3(objs), "b")
    counts, _out = _run(tmp_path, pin)
    assert counts["ok"] == 1
    assert warned == ["year_unreadable"]


def test_no_pin_warns_once_with_the_action_and_the_other_providers_still_run(
    tmp_path, monkeypatch
):
    import src.enrichment.weather_observations as wo
    from src.utils import observe as ob

    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    monkeypatch.setattr(
        "src.utils.aws_clients.s3_and_bucket", lambda: (FakeS3({}), "b")
    )
    warned = []
    monkeypatch.setattr(
        ob, "observe_warn", lambda scope, event, **k: warned.append((event, k["note"]))
    )
    ob._counts.clear()
    seen = {}
    monkeypatch.setattr(
        wo,
        "run_open_meteo",
        lambda wanted, out: seen.setdefault("om", len(wanted)) and {},
    )
    for _ in range(2):  # a second pass in the same run: still ONE warning
        wo.enrich_weather_observations(tmp_path / "weather", "", 0, True)
    not_pinned = [w for w in warned if w[0] == "not_pinned"]
    assert len(not_pinned) == 1 and "pin_ghcnd.py --apply" in not_pinned[0][1]
    assert seen == {"om": 1}  # Open-Meteo ran although the pin is missing


def test_no_bucket_says_to_set_it(tmp_path, monkeypatch):
    import src.enrichment.weather_observations as wo
    from src.utils import observe as ob

    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (None, ""))
    warned = []
    monkeypatch.setattr(
        ob, "observe_warn", lambda scope, event, **k: warned.append((event, k["note"]))
    )
    ob._counts.clear()
    wo.enrich_weather_observations(tmp_path / "weather", "", 0, False)
    assert [w for w in warned if w[0] == "not_pinned" and "S3_BUCKET" in w[1]]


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

        def copy(self, src, bucket, key, **k):
            calls.append("copy")
            self.have.add(key)

        have: set = set()

        def head_object(self, **k):
            if k["Key"].endswith("MANIFEST.json") or (
                k["Key"].startswith("reference/")
                and k["Key"] not in self.have
                and "ChecksumMode" not in k
            ):
                raise _no_such_key()
            return {"ContentLength": 7}

        def put_object(self, **k):
            calls.append("put")

    import boto3

    monkeypatch.setattr(boto3, "client", lambda *a, **k: C())
    assert p.main(["--years", "1944"]) == 0
    assert calls == []
    assert p.main(["--years", "1944", "--apply"]) == 0
    assert calls.count("copy") == 4 and calls[-2:] == ["put", "put"]


def test_pin_copies_only_absent_data_objects_unless_forced():
    import scripts.pin_ghcnd as p

    class S3:
        def __init__(self, have):
            self.have, self.copied = set(have), []

        def head_object(self, **k):
            if k["Key"] not in self.have and "ChecksumMode" not in k:
                raise _no_such_key()
            return {"ContentLength": 7, "ETag": "e"}

        def copy(self, src, bucket, key, **k):
            self.copied.append(key)

    kept = S3({"dst"})  # a concurrent pin already wrote it
    entry = p.copy_one(kept, "bkt", "src", "dst", None, False)
    assert kept.copied == [] and entry["key"] == "dst" and entry["bytes"] == 7
    fresh = S3(set())
    p.copy_one(fresh, "bkt", "src", "dst", None, False)
    assert fresh.copied == ["dst"]
    forced = S3({"dst"})
    p.copy_one(forced, "bkt", "src", "dst", None, True)
    assert forced.copied == ["dst"]


def test_an_already_pinned_version_is_refused_before_any_data_object_is_copied(
    monkeypatch,
):
    import boto3

    import scripts.pin_ghcnd as p

    monkeypatch.setenv("S3_BUCKET", "bkt")
    calls = []

    class C:
        def get_object(self, **k):
            if k["Key"].endswith("CURRENT.json"):
                raise _no_such_key()
            return {"Body": _Body(b"3.35-x\n")}

        def head_object(self, **k):
            return {"ContentLength": 7}  # everything exists, MANIFEST.json included

        def copy(self, *a, **k):
            calls.append("copy")

        def put_object(self, **k):
            calls.append("put")

    monkeypatch.setattr(boto3, "client", lambda *a, **k: C())
    assert p.main(["--years", "1944", "--apply"]) == 4
    assert calls == []


PROSE = (
    "The current version of GHCN Daily is 3.35-upd-2026121518 (i.e, an update that started at "
    "2026121518 [yyyymmddhh] UTC; ...), created by appending recently available data updates to "
    "the last fully reprocessed version: 3.35-por-2026120423."
)


def test_read_version_takes_the_first_token_of_noaas_prose_and_the_old_bare_form():
    import scripts.pin_ghcnd as p

    class C:
        def __init__(self, body):
            self.body = body

        def get_object(self, **k):
            return {"Body": _Body(self.body)}

    assert p.read_version(C(PROSE.encode())) == "3.35-upd-2026121518"
    assert p.read_version(C(b"3.35-upd-2026112718\n")) == "3.35-upd-2026112718"
    assert p.read_version(C(b"v1")) == "v1"  # the old bare form: any valid version
    with pytest.raises(ValueError, match="unusable GHCND version"):
        p.read_version(C(b"No version here, sorry."))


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


def test_max_items_caps_the_records_asked(tmp_path):
    for n in "abc":
        _weather_file(tmp_path, f"{n}.json", "1944-12-16", *BASTOGNE)
    pin = g.PinnedCopy.load(FakeS3(_pinned_objects()), "b")
    counts, _out = _run(tmp_path, pin, max_items=2)
    assert counts["ok"] == 2


def test_stations_table_unreadable_alerts_once(tmp_path, monkeypatch):
    import src.enrichment.weather_observations as wo

    warned = []
    monkeypatch.setattr(wo, "observe_warn", lambda *a, **k: warned.append(a[1]))
    objs = _pinned_objects()
    del objs[f"{g.PIN_PREFIX}/3.35-test/ghcnd-stations.txt"]
    _weather_file(tmp_path, "a.json", "1944-12-16", *BASTOGNE)
    pin = g.PinnedCopy.load(FakeS3(objs), "b")
    counts, out = _run(tmp_path, pin)
    assert counts["ok"] == 0 and out == {}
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


# ---- the pin's integrity fails closed -----------------------------------------------------------


def _errors(monkeypatch):
    seen = []
    monkeypatch.setattr(
        g, "observe_error", lambda s, e, **k: seen.append((e, k["note"]))
    )
    return seen


def _used(objs, version="3.35-test"):
    """(stations read, errors) for a pin over ``objs``."""
    pin = g.PinnedCopy.load(FakeS3(objs), "b")
    try:
        return len(pin.stations), None
    except g.PinVerifyError as exc:
        return None, exc


def test_a_pin_without_a_manifest_checksum_is_refused(monkeypatch):
    seen = _errors(monkeypatch)
    no_manifest = _pinned_objects(manifest=False)
    stations, err = _used(no_manifest)
    assert stations is None and err is not None
    assert (
        seen[0][0] == "pin_unverified_refused" and "pin_ghcnd.py --apply" in seen[0][1]
    )
    objs = _pinned_objects()
    key = f"{g.PIN_PREFIX}/3.35-test/MANIFEST.json"
    objs[key] = manifest_for("3.35-test", objs, with_checksum=False)  # etag only
    assert _used(objs)[0] is None


def test_the_legacy_path_needs_the_flag_and_a_version_from_before_the_cutoff(
    monkeypatch,
):
    seen = _errors(monkeypatch)
    old = "3.35-upd-2026120104"
    objs = _pinned_objects(version=old, manifest=False)
    assert _used(objs)[0] is None  # no flag: refused
    monkeypatch.setattr(g, "_weather_setting", lambda name: True)
    assert _used(objs)[0] == 2  # explicit opt-in: a pre-checksum pin is used
    newer = "3.36-upd-2027010104"
    assert _used(_pinned_objects(version=newer, manifest=False))[0] is None
    assert _used(_pinned_objects(manifest=False))[0] is None  # no date in "3.35-test"
    assert [e for e, _ in seen].count("pin_unverified_refused") == 3


def test_a_flag_that_is_not_true_does_not_open_the_legacy_path(monkeypatch):
    monkeypatch.setattr(g, "_weather_setting", lambda name: "yes")
    assert g.allow_unverified_pin() is False
    monkeypatch.setattr(g, "_weather_setting", lambda name: None)
    assert g.allow_unverified_pin() is False
    assert g.version_date("3.35-upd-2026121518") == "2026-12-15"
    assert g.version_date("3.35-test") is None


def test_a_manifest_with_only_the_checksum_pins_the_read_to_the_etag(monkeypatch):
    objs = _pinned_objects()
    prefix = f"{g.PIN_PREFIX}/3.35-test/"
    entries = [
        {"key": k, "bytes": len(v), "checksum_sha256": _sha256_b64(v)}
        for k, v in objs.items()
        if k.startswith(prefix)
    ]
    objs[prefix + "MANIFEST.json"] = json.dumps({"objects": entries}).encode()
    fake = FakeS3(objs)
    pin = g.PinnedCopy.load(fake, "b")
    assert len(pin.stations) == 2
    key = prefix + "ghcnd-stations.txt"
    assert pin._etags[key] == _etag(objs[key])  # the ETag seen at verification
    seen = _errors(monkeypatch)
    objs[key] = b"swapped after verification"  # the read is refused (412), not used
    pin._stations = None
    with pytest.raises(g.PinVerifyError):
        pin.stations
    assert seen[-1][0] == "pin_mismatch"


def test_a_checksum_that_differs_is_refused(monkeypatch):
    seen = _errors(monkeypatch)
    objs = _pinned_objects()
    key = f"{g.PIN_PREFIX}/3.35-test/ghcnd-stations.txt"
    objs[key] = b"tampered"
    assert _used(objs)[0] is None and seen[0][0] == "pin_mismatch"


# ---- the pin script never overwrites a pinned version, and watches its source ----------------------


class _PinClient:
    """One client for the public bucket and ours (as in the tests above)."""

    def __init__(self, pinned=False, drift=False):
        self.pinned, self.drift, self.calls, self.puts, self.heads = (
            pinned,
            drift,
            [],
            [],
            0,
        )

    def get_object(self, **k):
        if k["Key"].endswith("CURRENT.json"):
            raise _no_such_key()
        return {"Body": _Body(b"3.35-x\n")}

    def head_object(self, **k):
        if k["Key"].endswith("MANIFEST.json"):
            if self.pinned:
                return {"ContentLength": 1}
            raise _no_such_key()
        if k["Bucket"] == "noaa-ghcn-pds":
            self.heads += 1
            etag = '"b"' if self.drift and self.heads % 2 == 0 else '"a"'
            return {"ETag": etag, "ContentLength": 7}
        return {"ContentLength": 7, "ETag": '"c"', "ChecksumSHA256": "x"}

    def copy(self, *a, **k):
        self.calls.append("copy")

    def put_object(self, **k):
        self.puts.append(k)


def _pin(monkeypatch, client, argv):
    import boto3
    import scripts.pin_ghcnd as p

    monkeypatch.setenv("S3_BUCKET", "bkt")
    monkeypatch.setattr(boto3, "client", lambda *a, **k: client)
    return p.main(argv)


def test_an_already_pinned_version_is_not_overwritten_without_force(monkeypatch):
    c = _PinClient(pinned=True)
    assert _pin(monkeypatch, c, ["--years", "1944", "--apply"]) == 4
    assert c.calls == [] and c.puts == []
    assert _pin(monkeypatch, c, ["--years", "1944", "--apply", "--force"]) == 0
    manifest = [x for x in c.puts if x["Key"].endswith("MANIFEST.json")][0]
    assert "IfNoneMatch" not in manifest  # --force overwrites on purpose


def test_a_new_manifest_is_written_only_if_none_exists(monkeypatch):
    c = _PinClient()
    assert _pin(monkeypatch, c, ["--years", "1944", "--apply"]) == 0
    manifest = [x for x in c.puts if x["Key"].endswith("MANIFEST.json")][0]
    assert manifest["IfNoneMatch"] == "*"
    current = [x for x in c.puts if x["Key"].endswith("CURRENT.json")][0]
    assert "IfNoneMatch" not in current  # CURRENT.json moves on purpose
    assert json.loads(manifest["Body"])["objects"][0]["source_etag"] == '"a"'


def test_a_source_that_changes_during_the_copy_aborts_the_pin(monkeypatch):
    c = _PinClient(drift=True)
    assert _pin(monkeypatch, c, ["--years", "1944", "--apply"]) == 1
    assert c.puts == []  # nothing activated

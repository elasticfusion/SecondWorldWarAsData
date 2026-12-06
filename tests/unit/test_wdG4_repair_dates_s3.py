"""G4: scripts/repair_date_duplicates.py repairs the date duplicates on S3 (moto)."""

import importlib.util
import json
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from src.extraction.dates import _normalize_date_key as K
from src.utils import observe
from src.utils.storage import S3Storage

ROOT = Path(__file__).resolve().parents[2]
BUCKET = "dev-wwii-data-pipeline"
A, B = "01ARZ3NDEKTSV4RRFFQ69G5FAV", "01BRZ3NDEKTSV4RRFFQ69G5FAV"
MA, MB = "01CRZ3NDEKTSV4RRFFQ69G5FAV", "01DRZ3NDEKTSV4RRFFQ69G5FAV"
EV, SUB = "01GRZ3NDEKTSV4RRFFQ69G5FAV", "01HRZ3NDEKTSV4RRFFQ69G5FAV"
OTHER = "01ERZ3NDEKTSV4RRFFQ69G5FAV"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location(
        "repair_date_duplicates", ROOT / "scripts" / "repair_date_duplicates.py"
    )
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("AWS_PROFILE", "CACHE_TABLE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    observe.reset_counted_warnings()
    K.cache_clear()


@pytest.fixture
def s3():
    with mock_aws():
        c = boto3.client("s3", region_name="us-east-1")
        c.create_bucket(Bucket=BUCKET)
        yield c


@pytest.fixture
def storage(s3):
    return S3Storage(BUCKET)


@pytest.fixture
def pointers(mod, monkeypatch):
    got = []
    monkeypatch.setattr(
        mod.dedup_merge, "store_merge_pointer", lambda *a: got.append(a) or True
    )
    return got


def _date(did, ds, mid, end=None):
    return {
        "DateID": did,
        "date_start": ds,
        "date_end": end,
        "original_text": "t",
        "event_mentions": [
            {
                "DateMentionID": mid,
                "EventID": EV,
                "Sub_eventID": SUB,
                "original_text": "t",
            }
        ],
    }


def _put(s3, key, doc):
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(doc).encode())


def _get(s3, key):
    return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())


def _keys(s3, prefix):
    r = s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix)
    return sorted(o["Key"] for o in r.get("Contents", []))


def _event(dates):
    return {
        "Event": {"EventID": EV, "Sub-events": [{"Sub-eventID": SUB, "dates": dates}]}
    }


def _weather(did):
    return {
        "WeatherID": "01JRZ3NDEKTSV4RRFFQ69G5FAV",
        "date": "1942-07",
        "location": {"place_name": "x"},
        "source_type": "extracted",
        "DateID": did,
    }


def _seed(s3):
    _put(s3, "output/dates/a.json", _date(B, "summer-1942", MB))
    _put(s3, "output/dates/b.json", _date(A, "1942-summer", MA))
    _put(
        s3,
        "output/dates/c.json",
        _date(OTHER, "1942-07-01", "01FRZ3NDEKTSV4RRFFQ69G5FAV"),
    )
    _put(s3, "output/content/BookOne/ch1-event.json", _event([B, "keep"]))
    _put(s3, "output/content/BookTwo/sub/ch2-event.json", _event([B, A]))
    _put(s3, "output/content/BookTwo/ch3-event.json", _event([OTHER]))
    _put(s3, "output/weather/w.json", _weather(B))


def _snapshot(s3):
    return {
        k: s3.get_object(Bucket=BUCKET, Key=k)["Body"].read()
        for k in _keys(s3, "output/")
    }


def test_dry_run_reports_and_writes_nothing(mod, s3, storage, pointers):
    _seed(s3)
    before = _snapshot(s3)
    s = mod.repair(storage)
    assert s["applied"] is False and s["groups"] == 1 and s["duplicates"] == 1
    assert s["plan"][0]["survivor"] == A and s["plan"][0]["merged"] == [B]
    assert s["index_keys_changing"] == 2  # no index yet: two distinct current keys
    r = s["repoint"]
    assert r["events"] == {
        "BookOne": {"files": 1, "refs": 1},
        "BookTwo": {"files": 1, "refs": 1},
    }
    assert r["entities"] == {"weather": 1}
    assert _snapshot(s3) == before and pointers == []


def test_apply_merges_repoints_events_and_entities_and_deletes(
    mod, s3, storage, pointers
):
    _seed(s3)
    s = mod.repair(storage, apply=True)
    assert s["ok"] and s["removed"] == 1 and s["failed"] == 0
    assert pointers == [("dates", B, A, "repair_dates")]
    assert _get(s3, "output/content/BookOne/ch1-event.json")["Event"]["Sub-events"][0][
        "dates"
    ] == [A, "keep"]
    assert _get(s3, "output/content/BookTwo/sub/ch2-event.json")["Event"]["Sub-events"][
        0
    ]["dates"] == [A, A]
    assert _get(s3, "output/weather/w.json")["DateID"] == A
    assert _keys(s3, "output/dates/") == [
        "output/dates/b.json",
        "output/dates/c.json",
        "output/dates/index.json",
    ]
    surv = _get(s3, "output/dates/b.json")
    assert surv["DateID"] == A and surv["resolved_earliest"].startswith("1942-06-01")
    assert len(surv["event_mentions"]) == 1  # the identical mention is dropped
    idx = _get(s3, "output/dates/index.json")
    assert idx["1942-summer"] == "b.json" and len(idx) == 2


def test_identical_mentions_merge_without_mention_ids_and_date_ids_are_repointed(mod):
    surv, dup = _date(A, "1942-summer", MA), _date(B, "summer-1942", MB)
    assert (
        mod.merge_into_survivor(surv, [dup]) is None
    )  # no mention-id redirect any more
    assert len(surv["event_mentions"]) == 1  # the identical mention is dropped
    ref = {"places": [{"event_mentions": [{"DateID": B}]}]}
    assert mod._remap_id_fields(ref, {B: A})
    assert ref["places"][0]["event_mentions"][0] == {"DateID": A}


def test_apply_without_duplicates_still_rebuilds_index(mod, s3, storage, pointers):
    rng = _date(A, "1944-06-01", MA, end="1944-06-05")
    _put(s3, "output/dates/r.json", rng)
    _put(s3, "output/dates/index.json", {"1944-06-01": "r.json", "1944-fall": "r.json"})
    dry = mod.repair(storage)
    assert dry["groups"] == 0 and dry["index_keys_changing"] == 3
    assert (
        _get(s3, "output/dates/index.json")["1944-06-01"] == "r.json"
    )  # dry: untouched
    s = mod.repair(storage, apply=True)
    assert s["ok"] and s["removed"] == 0 and pointers == []
    assert _get(s3, "output/dates/index.json") == {"1944-06-01..1944-06-05": "r.json"}


def test_repoint_is_one_pass_over_each_event(mod, s3, storage, pointers, monkeypatch):
    _seed(s3)
    _put(
        s3,
        "output/dates/d.json",
        _date("01KRZ3NDEKTSV4RRFFQ69G5FAV", "summer-1943", MB[:-1] + "1"),
    )
    _put(
        s3,
        "output/dates/e.json",
        _date("01MRZ3NDEKTSV4RRFFQ69G5FAV", "1943-summer", MA[:-1] + "1"),
    )
    reads = []
    real = storage.read_json
    monkeypatch.setattr(storage, "read_json", lambda k: reads.append(k) or real(k))
    mod.repair(storage, apply=True)
    # one repoint read + one read-back of the write + one sweep read; never one per duplicate
    # (two groups here)
    assert reads.count("output/content/BookOne/ch1-event.json") == 3


def test_busy_pipeline_refuses_apply_before_any_read_or_write(
    mod, s3, storage, pointers, monkeypatch
):
    from scripts import phase_snapshot, schema_upgrade

    _seed(s3)
    before = _snapshot(s3)
    s3.put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
    )
    monkeypatch.setattr(
        phase_snapshot, "pipeline_tasks", lambda *a, **k: ["arn:task/1"]
    )
    aws = {"env": "dev", "bucket": BUCKET, "s3": s3, "ecs": object()}
    with pytest.raises(Exception, match="pipeline task"):
        mod.repair(
            storage, apply=True, safety=lambda: schema_upgrade._refuse_unsafe(aws)
        )
    # the dry run needs no safety check
    assert mod.repair(storage, safety=lambda: 1 / 0)["groups"] == 1
    assert _snapshot(s3) == before and pointers == []


def test_unversioned_bucket_refuses_apply(mod, s3, storage, pointers, monkeypatch):
    from scripts import phase_snapshot, schema_upgrade

    _seed(s3)
    monkeypatch.setattr(phase_snapshot, "pipeline_tasks", lambda *a, **k: [])
    aws = {"env": "dev", "bucket": BUCKET, "s3": s3, "ecs": object()}
    with pytest.raises(SystemExit, match="not versioned"):
        mod.repair(
            storage, apply=True, safety=lambda: schema_upgrade._refuse_unsafe(aws)
        )
    s3.put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
    )
    assert mod.repair(
        storage, apply=True, safety=lambda: schema_upgrade._refuse_unsafe(aws)
    )["ok"]


def test_failed_repoint_keeps_duplicates_and_exits_nonzero(
    mod, s3, storage, pointers, monkeypatch
):
    _seed(s3)
    real = mod.put_verified

    def flaky(st, key, doc):
        return False if key.endswith("ch1-event.json") else real(st, key, doc)

    monkeypatch.setattr(mod, "put_verified", flaky)
    s = mod.repair(storage, apply=True)
    assert s["ok"] is False and s["failed"] == 1 and s["removed"] == 0
    assert "output/dates/a.json" in _keys(s3, "output/dates/")  # duplicate kept
    assert _get(s3, "output/dates/index.json")["1942-summer"] == "b.json"
    monkeypatch.setattr(mod, "put_verified", real)
    again = mod.repair(storage, apply=True)  # idempotent re-run completes
    assert again["ok"] and again["removed"] == 1
    assert "output/dates/a.json" not in _keys(s3, "output/dates/")


def test_failed_pointer_keeps_that_duplicate(mod, s3, storage, monkeypatch):
    _seed(s3)
    monkeypatch.setattr(mod.dedup_merge, "store_merge_pointer", lambda *a: False)
    s = mod.repair(storage, apply=True)
    assert s["ok"] is False and s["removed"] == 0
    assert "output/dates/a.json" in _keys(s3, "output/dates/")
    assert _get(s3, "output/content/BookOne/ch1-event.json")["Event"]["Sub-events"][0][
        "dates"
    ] == [
        B,
        "keep",
    ]  # not repointed to a survivor with no pointer


def test_unreadable_date_refuses_apply(mod, s3, storage, pointers):
    _seed(s3)
    s3.put_object(Bucket=BUCKET, Key="output/dates/bad.json", Body=b"{not json")
    before = _snapshot(s3)
    s = mod.repair(storage, apply=True)
    assert s["ok"] is False and s["unreadable"] == ["bad.json"]
    assert _snapshot(s3) == before


def test_pointer_is_stored_in_the_alias_table(mod, s3, storage, monkeypatch):
    from src.utils import id_aliases

    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName="dev-wwii-id-aliases",
            KeySchema=[{"AttributeName": "alias_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "alias_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setattr(id_aliases, "_table", lambda: table)
        c = boto3.client("s3", region_name="us-east-1")
        c.create_bucket(Bucket=BUCKET)
        _seed(c)
        assert mod.repair(S3Storage(BUCKET), apply=True)["ok"]
        row = table.get_item(Key={"alias_key": f"dates#{B}"})["Item"]
        assert row["survivor_id"] == A and row["source"] == "repair_dates"


def test_book_manifest_moves_to_survivor(mod, s3, storage, pointers):
    _seed(s3)
    moved = []

    class M:
        def repoint(self, entity, moves):
            moved.append((entity, moves))

    mod.repair(storage, apply=True, manifest=M())
    assert moved == [("dates", {"a.json": "b.json"})]


def test_local_mode_works(mod, tmp_path, pointers):
    from src.utils.storage import LocalStorage

    d = tmp_path / "output" / "dates"
    d.mkdir(parents=True)
    (d / "a.json").write_text(json.dumps(_date(B, "summer-1942", MB)))
    (d / "b.json").write_text(json.dumps(_date(A, "1942-summer", MA)))
    s = mod.repair(LocalStorage(tmp_path), apply=True)
    assert s["ok"] and not (d / "a.json").exists() and (d / "index.json").exists()


def test_main_refuses_bucket_not_matching_env(mod, monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "prod-wwii-data-pipeline")
    with mock_aws(), pytest.raises(SystemExit, match="not dev-wwii-data-pipeline"):
        mod.main(["--env", "dev"])
    monkeypatch.delenv("S3_BUCKET")
    with pytest.raises(SystemExit, match="S3_BUCKET"):
        mod.main(["--env", "dev"])


# --- review fixes: complete reference coverage, protected history, sweep, failures, report -------
PG, CAS, LOG = (
    "01JRZ3NDEKTSV4RRFFQ69G5FAV",
    "01KRZ3NDEKTSV4RRFFQ69G5FAV",
    "01MRZ3NDEKTSV4RRFFQ69G5FAV",
)


def _mm(*date_ids):
    return [{"MapID": OTHER, "MapFeatureID": PG, "DateIDs": list(date_ids)}]


def _seed_refs(s3):
    _seed(s3)
    _put(
        s3,
        "output/casualties/c.json",
        {"CasualtyID": CAS, "type": "KIA", "date": {"DateID": B, "date_string": "x"}},
    )
    _put(
        s3,
        "output/logistics/l.json",
        {
            "LogisticsID": LOG,
            "logistics_type": "supply",
            "temporal": {"DateID_start": B, "DateID_end": A},
        },
    )
    _put(
        s3,
        "output/people_groups/g.json",
        {
            "GroupID": PG,
            "map_mentions": _mm(B, OTHER),
        },
    )
    d = _date(OTHER, "1942-07-01", "01FRZ3NDEKTSV4RRFFQ69G5FAV")
    d["map_mentions"] = _mm(B)
    _put(s3, "output/dates/c.json", d)


def test_schema_derived_scan_covers_every_date_reference_kind(mod):
    dirs, keys = mod.date_ref_scan()
    assert {"casualties", "logistics", "people_groups", "dates", "people"} <= set(dirs)
    assert {"DateID", "DateIDs", "DateID_start", "DateID_end"} <= keys
    assert "DateMentionID" not in keys


def test_dry_run_counts_casualty_logistics_group_and_date_refs(
    mod, s3, storage, pointers
):
    _seed_refs(s3)
    before = _snapshot(s3)
    r = mod.repair(storage)["repoint"]
    for sub in ("casualties", "logistics", "people_groups", "dates", "weather"):
        assert r["entities"][sub] == 1
    assert _snapshot(s3) == before


def test_apply_repoints_all_kinds_and_leaves_merge_history(mod, s3, storage, pointers):
    _seed_refs(s3)
    s = mod.repair(storage, apply=True)
    assert s["ok"] and s["removed"] == 1 and s["sweep"]["files"] == 0
    assert _get(s3, "output/casualties/c.json")["date"]["DateID"] == A
    assert _get(s3, "output/logistics/l.json")["temporal"] == {
        "DateID_start": A,
        "DateID_end": A,
    }
    g = _get(s3, "output/people_groups/g.json")
    assert g["map_mentions"][0]["DateIDs"] == [A, OTHER]
    assert _get(s3, "output/dates/c.json")["map_mentions"][0]["DateIDs"] == [A]


def test_remap_only_touches_known_keys(mod):
    doc = {
        "merged_from": [B],
        "aliases": [B],
        "other": [B],
        "DateIDs": [B],
        "x": {"DateID": B},
    }
    assert mod._remap_id_fields(doc, {B: A}) == 2
    assert doc == {
        "merged_from": [B],
        "aliases": [B],
        "other": [B],
        "DateIDs": [A],
        "x": {"DateID": A},
    }


def test_sweep_blocks_deletion_when_an_old_id_remains(mod, s3, storage, pointers):
    _seed(s3)
    ev = _event([OTHER])
    ev["Event"]["stray_ref"] = B  # a reference kind the repoint does not know
    _put(s3, "output/content/BookThree/ch9-event.json", ev)
    s = mod.repair(storage, apply=True)
    assert s["ok"] is False and s["removed"] == 0
    assert s["sweep"]["files"] == 1
    assert s["sweep"]["examples"] == ["output/content/BookThree/ch9-event.json"]
    assert "output/dates/a.json" in _keys(s3, "output/dates/")  # duplicate kept
    assert _get(s3, "output/dates/index.json")["1942-summer"] == "b.json"


def test_delete_failure_is_reported_and_index_points_at_survivors(
    mod, s3, storage, pointers, monkeypatch
):
    _seed(s3)
    seen = []
    real_delete = storage.delete

    def boom(path):
        seen.append(
            _get(s3, "output/dates/index.json")
        )  # index written BEFORE the delete
        raise OSError("s3 down")

    monkeypatch.setattr(storage, "delete", boom)
    s = mod.repair(storage, apply=True, manifest=None)
    assert s["ok"] is False and s["removed"] == 0 and s["failed"] == 1
    assert s["delete_failed"] == ["a.json"]
    assert seen and seen[0]["1942-summer"] == "b.json"
    assert _get(s3, "output/dates/index.json")["1942-summer"] == "b.json"
    monkeypatch.setattr(storage, "delete", real_delete)
    assert mod.repair(storage, apply=True)["ok"]  # idempotent re-run


def test_manifest_failure_is_a_failure(mod, s3, storage, pointers):
    _seed(s3)

    class M:
        def repoint(self, entity, moves):
            raise RuntimeError("ddb")

    s = mod.repair(storage, apply=True, manifest=M())
    assert s["ok"] is False and s["manifest_failed"] is True and s["removed"] == 1


def test_plans_keep_only_ids_not_documents(mod, s3, storage, pointers):
    _seed(s3)
    entries, _ = mod.scan_dates(storage)
    plan, doc = mod.plan_group(storage, mod.find_groups(entries)[0])
    assert "doc" not in plan and doc["DateID"] == A
    s = mod.repair(storage, apply=True)
    assert all("doc" not in p for p in s["plan"]) and s["ok"]


def _local_seed(root):
    d = root / "output" / "dates"
    d.mkdir(parents=True)
    (d / "a.json").write_text(json.dumps(_date(B, "summer-1942", MB)))
    (d / "b.json").write_text(json.dumps(_date(A, "1942-summer", MA)))
    ch = root / "output" / "content" / "Book" / "chapter1"
    ch.mkdir(parents=True)
    (ch / "x-event.json").write_text(json.dumps(_event([B])))
    return ch / "x-event.json"


def test_local_listing_is_recursive_and_report_always_written(
    mod, tmp_path, pointers, monkeypatch
):
    ev = _local_seed(tmp_path / "data")
    report = tmp_path / "r" / "report.json"
    rc = mod.main(
        ["--local", str(tmp_path / "data"), "--apply", "--report", str(report)]
    )
    assert rc == 0 and json.loads(report.read_text())["ok"] is True
    assert json.loads(ev.read_text())["Event"]["Sub-events"][0]["dates"] == [A]


def test_report_written_even_when_repair_crashes(mod, tmp_path, monkeypatch):
    report = tmp_path / "report.json"
    monkeypatch.setattr(mod, "repair", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        mod.main(["--local", str(tmp_path), "--report", str(report)])
    r = json.loads(report.read_text())
    assert r["ok"] is False and r["error"] == "ZeroDivisionError"


def test_a_duplicates_map_mentions_are_kept_on_the_survivor():
    import importlib

    mod = importlib.import_module("scripts.repair_date_duplicates")
    survivor = {"DateID": "A", "event_mentions": [], "map_mentions": [{"MapID": "m1"}]}
    dup = {"DateID": "B", "event_mentions": [], "map_mentions": [{"MapID": "m2"}]}
    mod.merge_into_survivor(survivor, [dup])
    assert {m["MapID"] for m in survivor["map_mentions"]} == {"m1", "m2"}

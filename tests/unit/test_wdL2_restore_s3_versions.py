"""L2: scripts/restore_s3_versions.py and the version helpers of scripts/_s3_repair.py (moto)."""

import importlib.util
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from scripts import _s3_repair as rep
from src.utils import observe

ROOT = Path(__file__).resolve().parents[2]
BUCKET = "dev-wwii-data-pipeline"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location(
        "restore_s3_versions", ROOT / "scripts" / "restore_s3_versions.py"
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


@pytest.fixture
def s3():
    with mock_aws():
        c = boto3.client("s3", region_name="us-east-1")
        c.create_bucket(Bucket=BUCKET)
        c.put_bucket_versioning(
            Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        yield c


def _put(s3, key, body):
    s3.put_object(Bucket=BUCKET, Key=key, Body=body)
    time.sleep(1.1)  # S3 LastModified has one-second resolution in the listing


def _body(s3, key):
    return s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()


def _mid(s3, key, index):
    """A time at which version ``index`` (0 = oldest) was current."""
    vs = sorted(
        rep.list_key_versions(s3, BUCKET, key, exact=True)[key],
        key=lambda v: v["last_modified"],
    )
    return vs[index]["last_modified"] + timedelta(milliseconds=500)


def _run(mod, s3, **kw):
    kw.setdefault("keys", [])
    kw.setdefault("prefixes", [])
    return mod.run(s3, BUCKET, **kw)


def test_restore_copies_old_version_back_and_keeps_the_bad_one(mod, s3):
    key = "output/maps/index.json"
    _put(s3, key, b"good")
    _put(s3, key, b"bad")
    at = _mid(s3, key, 0)
    dry = _run(mod, s3, keys=[key], at=at)
    assert dry["counts"]["restore"] == 1 and not dry["applied"]
    assert _body(s3, key) == b"bad"  # a dry run writes nothing
    rpt = _run(mod, s3, keys=[key], at=at, apply=True)
    assert rpt["ok"] and _body(s3, key) == b"good"
    bodies = {
        s3.get_object(Bucket=BUCKET, Key=key, VersionId=v["version_id"])["Body"].read()
        for v in rep.list_key_versions(s3, BUCKET, key, exact=True)[key]
    }
    assert bodies == {
        b"good",
        b"bad",
    }  # a copy: the bad version is still an old version
    again = _run(mod, s3, keys=[key], at=at, apply=True)
    assert again["counts"] == {"unchanged": 1}  # idempotent (same ETag)


def test_restore_undeletes_a_key_whose_current_is_a_delete_marker(mod, s3):
    key = "output/people/a.json"
    _put(s3, key, b"v1")
    s3.delete_object(Bucket=BUCKET, Key=key)
    time.sleep(1.1)
    at = _mid(s3, key, 0)
    assert _run(mod, s3, keys=[key], at=at, apply=True)["ok"]
    assert _body(s3, key) == b"v1"


def test_delete_needs_allow_delete(mod, s3):
    _put(s3, "output/people/old.json", b"1")
    at = datetime.now(timezone.utc)
    time.sleep(1.1)  # LastModified is floored to the second
    _put(s3, "output/people/new.json", b"2")
    new = "output/people/new.json"
    rpt = _run(mod, s3, prefixes=["output/people/"], at=at, apply=True)
    assert rpt["counts"].get("skipped") == 1 and rpt["ok"]
    assert _body(s3, new) == b"2"
    rpt = _run(
        mod, s3, prefixes=["output/people/"], at=at, apply=True, allow_delete=True
    )
    assert rpt["counts"].get("delete") == 1
    with pytest.raises(s3.exceptions.NoSuchKey):
        _body(s3, new)
    assert s3.list_object_versions(Bucket=BUCKET, Prefix=new)["Versions"]  # recoverable


def test_exact_key_does_not_match_longer_keys(mod, s3):
    _put(s3, "output/a.json", b"1")
    _put(s3, "output/a.json.bak", b"1")
    plan = mod.build_plan(
        s3, BUCKET, ["output/a.json"], [], datetime.now(timezone.utc), False
    )
    assert list(plan) == ["output/a.json"]


def test_refusals(mod, s3):
    now = datetime.now(timezone.utc)
    with pytest.raises(SystemExit, match="not under"):
        _run(mod, s3, keys=["config/secret.yaml"], at=now)
    with pytest.raises(SystemExit, match="not under"):
        _run(mod, s3, prefixes=["output/../config/"], at=now)
    with pytest.raises(SystemExit, match="future"):
        rep.parse_at((now + timedelta(days=1)).isoformat())
    with pytest.raises(SystemExit, match="ISO-8601"):
        rep.parse_at("yesterday")
    assert rep.parse_at("2026-01-01T00:00:00Z").tzinfo is not None
    assert rep.parse_at("2026-01-01T00:00:00").utcoffset() == timedelta(0)


def test_mass_plan_refused_until_max_raised(mod, s3):
    for i in range(3):
        s3.put_object(Bucket=BUCKET, Key=f"output/x/{i}.json", Body=b"1")
    time.sleep(1.1)
    at = datetime.now(timezone.utc)
    time.sleep(1.1)
    for i in range(3):
        s3.put_object(Bucket=BUCKET, Key=f"output/x/{i}.json", Body=b"2")
    with pytest.raises(SystemExit, match="--max"):
        _run(mod, s3, prefixes=["output/x/"], at=at, max_keys=2)
    assert (
        _run(mod, s3, prefixes=["output/x/"], at=at, max_keys=3)["counts"]["restore"]
        == 3
    )


def test_safety_runs_only_on_apply_and_its_refusal_stops_everything(mod, s3):
    key = "output/maps/index.json"
    _put(s3, key, b"good")
    _put(s3, key, b"bad")

    def busy():
        raise SystemExit("refused: tasks running")

    at = _mid(s3, key, 0)
    assert _run(mod, s3, keys=[key], at=at, safety=busy)["ok"]  # dry run: no safety
    with pytest.raises(SystemExit, match="tasks running"):
        _run(mod, s3, keys=[key], at=at, apply=True, safety=busy)
    assert _body(s3, key) == b"bad"


def test_failed_key_is_counted_alerted_and_not_ok(mod, s3, monkeypatch):
    key = "output/maps/index.json"
    _put(s3, key, b"good")
    _put(s3, key, b"bad")
    seen = []
    monkeypatch.setattr(mod, "restore_version", lambda *a: 1 / 0)
    monkeypatch.setattr(
        mod, "observe_warn_counted", lambda *a, **k: seen.append((a, k))
    )
    rpt = _run(mod, s3, keys=[key], at=_mid(s3, key, 0), apply=True)
    assert not rpt["ok"] and rpt["failed"] == {key: "ZeroDivisionError"}
    assert seen and "re-run" in seen[0][1]["note"]


def test_large_object_uses_the_managed_copy(s3):
    calls = []

    class Fake:
        def copy(self, *a, **k):
            calls.append(("copy", a))

        def copy_object(self, **k):
            calls.append(("copy_object", k))

    rep.restore_version(Fake(), "b", "output/k", "v1", size=rep.COPY_LIMIT + 1)
    rep.restore_version(Fake(), "b", "output/k", "v1", size=10)
    assert [c[0] for c in calls] == ["copy", "copy_object"]
    assert calls[0][1][0]["VersionId"] == "v1"


def test_version_at_rules():
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def v(i, minutes, dm=False, latest=False):
        return {
            "version_id": f"v{i}",
            "last_modified": t + timedelta(minutes=minutes),
            "is_latest": latest,
            "delete_marker": dm,
            "etag": f"e{i}",
            "size": 1,
        }

    vs = [v(3, 30, latest=True), v(2, 20, dm=True), v(1, 10)]
    assert rep.version_at(vs, t + timedelta(minutes=15))["version_id"] == "v1"
    assert (
        rep.version_at(vs, t + timedelta(minutes=25)) is None
    )  # delete marker current
    assert rep.version_at(vs, t + timedelta(minutes=5)) is None  # not yet created
    assert rep.version_at(vs, t + timedelta(minutes=10))["version_id"] == "v1"  # <=
    assert rep.plan_key(vs, t + timedelta(minutes=25), False)["action"] == "skipped"
    assert rep.plan_key(vs, t + timedelta(minutes=25), True)["action"] == "delete"
    assert rep.plan_key(vs, t + timedelta(minutes=15), False)["action"] == "restore"
    assert rep.plan_key(vs, t + timedelta(minutes=35), False)["action"] == "unchanged"


def test_log_text_is_sanitised():
    assert "\n" not in rep.safe_text("output/a\nFAKE LOG LINE")

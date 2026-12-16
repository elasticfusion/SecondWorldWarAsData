"""pin_ghcnd writes a verifiable manifest; ghcnd verifies pinned files; re-pin never narrows."""

import gzip
import json
import sys
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import pin_ghcnd as pin  # noqa: E402
import src.enrichment.ghcnd as g  # noqa: E402

DST, SRC = "dst-bucket", pin.SOURCE_BUCKET
VERSION = "3.99-test"
CSV = gzip.compress(b"ID1,19440101,TMAX,100,,,S,\n")
STATIONS = (
    f"{'ID1':<11} {50.0:8.4f} {5.0:9.4f} {1.0:6.1f} BE {'BASTOGNE':<30}\n"
).encode()


@pytest.fixture
def aws(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("S3_BUCKET", DST)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=SRC)
        s3.create_bucket(Bucket=DST)
        s3.put_object(Bucket=SRC, Key="ghcnd-version.txt", Body=VERSION.encode())
        s3.put_object(Bucket=SRC, Key="ghcnd-stations.txt", Body=STATIONS)
        s3.put_object(Bucket=SRC, Key="ghcnd-inventory.txt", Body=b"inv")
        for y in range(1940, 1946):
            s3.put_object(Bucket=SRC, Key=f"csv.gz/by_year/{y}.csv.gz", Body=CSV)
        monkeypatch.setattr(pin, "boto3", boto3, raising=False)
        monkeypatch.setattr(pin, "get_s3", lambda: s3)
        monkeypatch.setattr(pin, "identity", lambda: "arn:test:operator")
        yield s3


def _run(s3, *argv):
    # the public (unsigned) client is the same moto client
    orig = boto3.client
    boto3.client = lambda *a, **k: s3 if a and a[0] == "s3" else orig(*a, **k)
    try:
        return pin.main(list(argv))
    finally:
        boto3.client = orig


def _manifest(s3):
    return json.loads(
        s3.get_object(Bucket=DST, Key=f"{pin.PIN_PREFIX}/{VERSION}/MANIFEST.json")[
            "Body"
        ].read()
    )


def test_manifest_has_provenance_fields(aws):
    assert _run(aws, "--apply", "--years", "1943-1944") == 0
    m = _manifest(aws)
    assert m["source_bucket"] == SRC and m["pinned_by"] == "arn:test:operator"
    assert m["pinned_at"] and m["years"] == [1943, 1944]
    o = {x["key"]: x for x in m["objects"]}
    e = o[g.year_key(VERSION, 1943)]
    assert e["source_bucket"] == SRC and e["source_key"] == "csv.gz/by_year/1943.csv.gz"
    assert e["bytes"] == len(CSV) and e["etag"] and e["checksum_sha256"]


def test_pinned_copy_verifies_ok_and_detects_tamper(aws, monkeypatch):
    assert _run(aws, "--apply", "--years", "1944") == 0
    errors = []
    monkeypatch.setattr(g, "observe_error", lambda *a, **k: errors.append((a, k)))
    p = g.PinnedCopy.load(aws, DST)
    assert "ID1" in p.stations
    assert p.year_rows(1944, {"19440101"})["19440101"]["TMAX"]
    assert not errors
    other = gzip.compress(b"ID1,19440101,TMAX,999,,,S,\n")
    aws.put_object(Bucket=DST, Key=g.year_key(VERSION, 1944), Body=other)
    p2 = g.PinnedCopy.load(aws, DST)
    with pytest.raises(g.PinVerifyError):
        p2.year_rows(1944, {"19440101"})
    assert errors and errors[0][0][1] == "pin_mismatch"


LEGACY_VERSION = "3.35-upd-2026121500"  # on/before g.LEGACY_PIN_CUTOFF


def _put_legacy_pin(s3, version):
    """A pin made before checksums existed: its MANIFEST entry has no ``checksum_sha256``."""
    key = g.year_key(version, 1944)
    s3.put_object(Bucket=DST, Key=key, Body=CSV)
    s3.put_object(
        Bucket=DST, Key=f"{g.PIN_PREFIX}/{version}/ghcnd-stations.txt", Body=STATIONS
    )
    s3.put_object(
        Bucket=DST,
        Key=f"{g.PIN_PREFIX}/{version}/MANIFEST.json",
        Body=json.dumps({"objects": [{"key": key, "bytes": len(CSV)}]}).encode(),
    )
    s3.put_object(
        Bucket=DST,
        Key=f"{g.PIN_PREFIX}/CURRENT.json",
        Body=json.dumps({"version": version, "years": [1944]}).encode(),
    )


def test_legacy_manifest_accepted_with_one_counted_warning(aws, monkeypatch):
    _put_legacy_pin(aws, LEGACY_VERSION)
    monkeypatch.setattr(g, "allow_unverified_pin", lambda: True)
    calls = []
    monkeypatch.setattr(
        g, "observe_warn_counted", lambda *a, **k: calls.append(k["key"])
    )
    p = g.PinnedCopy.load(aws, DST)
    p.year_rows(1944, {"19440101"})
    p.year_rows(1944, {"19440101"})
    assert p.stations
    assert calls == [(LEGACY_VERSION,)]  # one warning per pinned copy, not per file


def test_unverified_pin_refused_without_opt_in(aws, monkeypatch):
    _put_legacy_pin(aws, LEGACY_VERSION)
    monkeypatch.setattr(g, "allow_unverified_pin", lambda: False)
    errors = []
    monkeypatch.setattr(g, "observe_error", lambda *a, **k: errors.append(a[1]))
    p = g.PinnedCopy.load(aws, DST)
    with pytest.raises(g.PinVerifyError):
        p.year_rows(1944, {"19440101"})
    assert errors == ["pin_unverified_refused"]


def test_unverified_pin_newer_than_cutoff_refused_even_with_opt_in(aws, monkeypatch):
    _put_legacy_pin(aws, "3.36-upd-2027010100")
    monkeypatch.setattr(g, "allow_unverified_pin", lambda: True)
    errors = []
    monkeypatch.setattr(g, "observe_error", lambda *a, **k: errors.append(a[1]))
    p = g.PinnedCopy.load(aws, DST)
    with pytest.raises(g.PinVerifyError):
        p.year_rows(1944, {"19440101"})
    assert errors == ["pin_unverified_refused"]


def test_repin_of_existing_version_refused_without_force(aws, caplog):
    assert _run(aws, "--apply", "--years", "1942-1944") == 0
    caplog.clear()
    assert _run(aws, "--apply", "--years", "1940-1945") == 4
    assert "already pinned" in caplog.text


def test_repin_with_fewer_years_refused_without_force(aws):
    assert _run(aws, "--apply", "--years", "1942-1944") == 0
    # same version again: --force is what lets the narrowing re-pin through
    cur = json.loads(
        aws.get_object(Bucket=DST, Key=f"{pin.PIN_PREFIX}/CURRENT.json")["Body"].read()
    )
    assert cur["years"] == [1942, 1943, 1944]
    assert _run(aws, "--apply", "--years", "1944", "--force") == 0
    cur = json.loads(
        aws.get_object(Bucket=DST, Key=f"{pin.PIN_PREFIX}/CURRENT.json")["Body"].read()
    )
    assert cur["years"] == [1944]
    assert _run(aws, "--apply", "--years", "1940-1945", "--force") == 0  # superset


def test_narrowing_guard_blocks_apply_without_force(aws):
    import argparse

    assert _run(aws, "--apply", "--years", "1942-1944") == 0
    ns = argparse.Namespace(apply=True, force=False, years="1944")
    assert pin._blocked_by_narrowing(aws, DST, [1944], ns) is True
    ns.force = True
    assert pin._blocked_by_narrowing(aws, DST, [1944], ns) is False


def test_narrowing_helper():
    assert pin.narrowing([1940, 1941], [1941, 1942]) == [1940]
    assert pin.narrowing([], [1940]) == []


class _Denied:
    def get_object(self, **kw):
        from botocore.exceptions import ClientError

        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")


def test_current_years_not_found_is_empty_but_denied_raises(aws):
    assert pin.current_years(aws, DST) == []  # no CURRENT.json yet
    with pytest.raises(pin.CurrentUnreadable):
        pin.current_years(_Denied(), DST)


def test_unreadable_current_refuses_apply(aws, monkeypatch):
    import argparse

    monkeypatch.setattr(pin, "current_years", lambda *a: _raise())
    ns = argparse.Namespace(apply=True, force=True, years="1944")
    assert pin._blocked_by_narrowing(aws, DST, [1944], ns) is True
    ns.apply = False
    assert pin._blocked_by_narrowing(aws, DST, [1944], ns) is False


def _raise():
    raise pin.CurrentUnreadable("AccessDenied")


def test_malformed_manifest_is_not_legacy(aws, monkeypatch):
    assert _run(aws, "--apply", "--years", "1944") == 0
    aws.put_object(
        Bucket=DST, Key=f"{g.PIN_PREFIX}/{VERSION}/MANIFEST.json", Body=b"{nope"
    )
    errors = []
    monkeypatch.setattr(g, "observe_error", lambda *a, **k: errors.append(a[1]))
    p = g.PinnedCopy.load(aws, DST)
    for _ in range(2):
        with pytest.raises(g.PinVerifyError):
            p.year_rows(1944, {"19440101"})
    assert errors == ["pin_manifest_malformed"]  # alerted once, refused every time


def test_object_swapped_after_verify_is_refused(aws, monkeypatch):
    assert _run(aws, "--apply", "--years", "1944") == 0
    errors = []
    monkeypatch.setattr(g, "observe_error", lambda *a, **k: errors.append(a[1]))
    p = g.PinnedCopy.load(aws, DST)
    key = g.year_key(VERSION, 1944)
    p.verify(key)
    aws.put_object(
        Bucket=DST, Key=key, Body=gzip.compress(b"ID1,19440101,TMAX,9,,,S,\n")
    )
    with pytest.raises(g.PinVerifyError):
        p.year_rows(1944, {"19440101"})
    assert errors == ["pin_mismatch"]

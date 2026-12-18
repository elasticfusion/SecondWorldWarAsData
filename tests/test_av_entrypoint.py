"""scripts/av_entrypoint.py: the ClamAV container's scan and freshclam commands (no ClamAV runs;
clamscan/freshclam/S3 are faked). The result JSON carries, per key, the ETag/version/size of the
object whose bytes were scanned and the signature database's date; clamscan's fail-open limits
are closed (flags, size pre-check, limits mapped to ``error``)."""

import io
import json
import pathlib
import subprocess
from unittest import mock

import pytest

from scripts import av_entrypoint as ep


class _Body:
    def __init__(self, data):
        self._io = io.BytesIO(data)
        self.closed = False

    def iter_chunks(self, n):
        while chunk := self._io.read(n):
            yield chunk

    def close(self):
        self.closed = True


class S3:
    def __init__(self, objs, version="v1", checksum="sum="):
        self.objs, self.version, self.checksum = objs, version, checksum
        self.puts = {}
        self.gets = []
        self.bodies = []

    def get_object(self, Bucket, Key, **kw):
        self.gets.append(Key)
        self.get_kw = kw
        data = self.objs[Key]
        body = _Body(data)
        self.bodies.append(body)
        resp = {
            "Body": body,
            "ETag": '"etag-%s"' % Key,
            "VersionId": self.version,
            "ContentLength": len(data),
        }
        if self.checksum and kw.get("ChecksumMode") == "ENABLED":
            resp["ChecksumSHA256"] = self.checksum
        return resp

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.objs[Key])}

    def put_object(self, Bucket, Key, Body):
        self.puts[Key] = json.loads(Body)


def _proc(rc, out="", err=""):
    return subprocess.CompletedProcess([], rc, stdout=out, stderr=err)


# --- the clamscan command: fail-closed flags ----------------------------------------------------


def test_clamscan_runs_with_the_alert_and_raised_limits():
    cmd = ep._clamscan_cmd("/t/f0")
    assert "--alert-exceeds-max=yes" in cmd
    assert "--max-filesize=4000M" in cmd and "--max-scansize=3900M" in cmd
    for flag in (
        "--alert-encrypted-archive=yes",
        "--alert-encrypted-doc=yes",
        "--alert-broken=yes",
    ):
        assert flag in cmd  # verified against clamscan 1.4.6 (podman, debian:bookworm)
    assert "--max-scantime=540000" in cmd
    assert cmd[-1] == "/t/f0" and cmd[:2] == ["clamscan", "--no-summary"]
    assert ["--database", ep.SIG_DIR] == cmd[2:4]


@pytest.mark.parametrize(
    "text, size",
    [
        ("4000M", 4000 * 1024**2),
        ("500K", 500 * 1024),
        ("123", 123),
        ("2m", 2 * 1024**2),
    ],
)
def test_size_syntax(text, size):
    assert ep._size_bytes(text) == size


def test_the_largest_limit_is_under_clamavs_4gb_maximum():
    assert ep._size_bytes(ep.MAX_FILESIZE) < 4 * 1024**3
    assert ep._size_bytes(ep.MAX_SCANSIZE) < 4 * 1024**3


def test_the_scan_size_is_below_the_file_size_so_the_reliable_alert_fires_first():
    assert ep._size_bytes(ep.MAX_SCANSIZE) < ep._size_bytes(ep.MAX_FILESIZE)
    assert "--max-scansize=3900M" in ep._clamscan_cmd("f")


def test_a_scan_size_not_below_the_file_size_is_clamped_below_it(monkeypatch):
    monkeypatch.setattr(ep, "MAX_FILESIZE", "4000M")
    monkeypatch.setattr(ep, "MAX_SCANSIZE", "4000M")  # an operator override
    assert ep._scansize() == "3900M"
    monkeypatch.setattr(ep, "MAX_SCANSIZE", "5000M")
    assert ep._size_bytes(ep._scansize()) < ep._size_bytes(ep.MAX_FILESIZE)
    monkeypatch.setattr(ep, "MAX_SCANSIZE", "3000M")
    assert ep._scansize() == "3000M"  # an honest override is kept


def test_the_dockerfile_installs_the_clamav_the_flags_were_verified_with():
    from pathlib import Path

    docker = Path(ep.__file__).resolve().parent.parent / "Dockerfile.clamav"
    text = docker.read_text()
    assert "FROM debian:bookworm-slim" in text and " clamav " in text


# --- exit code -> verdict ----------------------------------------------------------------------


def test_clean_infected_and_error_exit_codes():
    assert ep._verdict_entry(0, "f: OK\n", "") == {"verdict": "clean", "signature": ""}
    assert ep._verdict_entry(1, "/t/f0: Win.Test.EICAR_HDB-1 FOUND\n", "") == {
        "verdict": "infected",
        "signature": "Win.Test.EICAR_HDB-1",
    }
    err = ep._verdict_entry(2, "", "ERROR: Can't open file\n")
    assert (
        err["verdict"] == "error"
        and "rc=2" in err["detail"]
        and "Can't open" in err["detail"]
    )


@pytest.mark.parametrize(
    "sig",
    [
        "Heuristics.Limits.Exceeded",
        "Heuristics.Limits.Exceeded.MaxFileSize",
        "Heuristics.Limits.Exceeded.MaxScanSize",
        "Heuristics.Limits.Exceeded.MaxScanTime",
    ],
)
def test_limits_exceeded_is_error_never_infected_never_clean(sig):
    """Observed with clamscan 1.4.6 + --alert-exceeds-max=yes: ``f: <sig> FOUND``, exit 1."""
    entry = ep._verdict_entry(1, f"/t/f0: {sig} FOUND\n", "")
    assert entry == {"verdict": "error", "signature": "", "detail": ep.LIMITS_EXCEEDED}


def test_the_detail_matches_the_triggers_constant():
    from src.ingestion import av_scan

    assert ep.LIMITS_EXCEEDED == av_scan.LIMITS_EXCEEDED
    assert ep.UNSCANNABLE_ENCRYPTED == av_scan.UNSCANNABLE_ENCRYPTED
    assert ep.UNSCANNABLE_BROKEN == av_scan.UNSCANNABLE_BROKEN
    assert ep.SCAN_BUDGET == av_scan.SCAN_BUDGET
    assert ep.DB_STALE == av_scan.DB_STALE


@pytest.mark.parametrize(
    "sig, detail",
    [
        (
            "Heuristics.Encrypted.Zip",
            "unscannable_encrypted",
        ),  # observed, clamscan 1.4.6
        ("Heuristics.Encrypted.PDF", "unscannable_encrypted"),
        ("Heuristics.Encrypted.OLE2", "unscannable_encrypted"),
        (
            "Heuristics.Broken.Executable",
            "unscannable_broken",
        ),  # observed, clamscan 1.4.6
    ],
)
def test_encrypted_and_broken_detections_are_error_never_infected(sig, detail):
    entry = ep._verdict_entry(1, f"/t/f0: {sig} FOUND\n", "")
    assert entry == {"verdict": "error", "signature": "", "detail": detail}


def test_a_real_signature_is_still_infected():
    entry = ep._verdict_entry(1, "/t/f0: Win.Trojan.X-1 FOUND\n", "")
    assert entry["verdict"] == "infected" and entry["signature"] == "Win.Trojan.X-1"


def test_a_limit_hit_that_is_the_rest_of_the_budget_is_scan_budget_not_the_files_limit():
    sig = "Heuristics.Limits.Exceeded.MaxScanTime"
    line = f"/t/f0: {sig} FOUND\n"
    assert ep._verdict_entry(1, line, "", budget_hit=True)["detail"] == ep.SCAN_BUDGET
    assert ep._verdict_entry(1, line, "")["detail"] == ep.LIMITS_EXCEEDED
    size = (
        "Heuristics.Limits.Exceeded.MaxScanSize"  # a size limit is the file's, always
    )
    assert (
        ep._verdict_entry(1, f"/t/f0: {size} FOUND\n", "", True)["detail"]
        == ep.LIMITS_EXCEEDED
    )


# --- scanning one key: identity of the scanned bytes --------------------------------------------


def test_the_entry_carries_the_etag_version_and_size_of_the_bytes_scanned(
    tmp_path, monkeypatch
):
    s3 = S3({"k": b"abcdef"})
    scanned = {}

    def run(cmd, **kw):
        scanned["bytes"] = open(cmd[-1], "rb").read()
        return _proc(0)

    monkeypatch.setattr(ep.subprocess, "run", run)
    entry = ep._scan_one(s3, "b", "k", str(tmp_path / "f0"))
    assert (
        scanned["bytes"] == b"abcdef"
    )  # the file scanned is the one GetObject returned
    assert entry == {
        "etag": '"etag-k"',
        "version_id": "v1",
        "size": 6,
        "checksum_sha256": "sum=",
        "verdict": "clean",
        "signature": "",
    }
    assert s3.get_kw == {"ChecksumMode": "ENABLED"}  # the SHA-256 S3 holds is recorded


def test_an_unversioned_bucket_gives_an_empty_version(tmp_path, monkeypatch):
    s3 = S3({"k": b"x"}, version=None)
    monkeypatch.setattr(ep.subprocess, "run", lambda *a, **k: _proc(0))
    assert ep._scan_one(s3, "b", "k", str(tmp_path / "f0"))["version_id"] == ""


def test_an_upload_without_a_checksum_has_an_empty_one(tmp_path, monkeypatch):
    s3 = S3({"k": b"x"}, checksum=None)
    monkeypatch.setattr(ep.subprocess, "run", lambda *a, **k: _proc(0))
    assert ep._scan_one(s3, "b", "k", str(tmp_path / "f0"))["checksum_sha256"] == ""


def test_an_object_over_the_size_limit_is_not_downloaded_or_scanned(
    tmp_path, monkeypatch
):
    s3 = S3({"big": b"x" * 100})
    monkeypatch.setattr(ep, "MAX_FILESIZE", "50")
    run = mock.Mock()
    monkeypatch.setattr(ep.subprocess, "run", run)
    local = tmp_path / "f0"
    entry = ep._scan_one(s3, "b", "big", str(local))
    run.assert_not_called()
    assert not local.exists() and s3.bodies[0].closed
    assert entry["verdict"] == "error" and entry["detail"] == ep.LIMITS_EXCEEDED
    assert entry["size"] == 100 and entry["etag"] == '"etag-big"'


def test_a_clamscan_timeout_or_failure_is_an_error_entry_not_an_omitted_key(
    tmp_path, monkeypatch
):
    s3 = S3({"k": b"x"})

    def run(*a, **k):
        raise subprocess.TimeoutExpired("clamscan", 1800)

    monkeypatch.setattr(ep.subprocess, "run", run)
    entry = ep._scan_one(s3, "b", "k", str(tmp_path / "f0"))
    assert entry["verdict"] == "error" and "timed out" in entry["detail"]
    assert entry["etag"] == '"etag-k"'

    def boom(*a, **k):
        raise RuntimeError("clamscan vanished")

    monkeypatch.setattr(ep.subprocess, "run", boom)
    entry = ep._scan_one(s3, "b", "k", str(tmp_path / "f0"))
    assert entry["verdict"] == "error" and "RuntimeError" in entry["detail"]


def test_a_short_download_is_an_error(tmp_path, monkeypatch):
    s3 = S3({"k": b"abcdef"})
    real = s3.get_object

    def short(Bucket, Key, **kw):
        resp = real(Bucket, Key, **kw)
        resp["ContentLength"] += 5
        return resp

    s3.get_object = short
    monkeypatch.setattr(ep.subprocess, "run", mock.Mock())
    entry = ep._scan_one(s3, "b", "k", str(tmp_path / "f0"))
    assert entry["verdict"] == "error" and "short download" in entry["detail"]


# --- the signature database's date --------------------------------------------------------------


def _cvd(path, build="09 Jan 2025 10-12 +0000", version=27500, stime="1736417520"):
    head = f"ClamAV-VDB:{build}:{version}:2000000:90:md5:dsig:builder:{stime}"
    path.write_bytes(head.encode().ljust(512, b" ") + b"payload")


def test_db_meta_is_the_newest_daily_database(tmp_path):
    _cvd(tmp_path / "main.cvd", version=62, stime="1000")
    _cvd(tmp_path / "daily.cvd", version=27000, stime="2000")
    _cvd(tmp_path / "daily.cld", version=27500, stime="3000")
    meta = ep._db_meta(str(tmp_path))
    assert (meta["built_at"], meta["version"]) == (3000, 27500)
    assert set(meta["files"]) == {"main.cvd", "daily.cvd", "daily.cld"}


def test_a_header_without_stime_uses_the_build_time_text(tmp_path):
    _cvd(tmp_path / "daily.cvd", stime="")
    meta = ep._db_meta(str(tmp_path))
    assert meta["built_at"] == 1736417520  # 09 Jan 2025 10:12 UTC


def test_no_daily_database_or_an_unreadable_one_gives_no_date(tmp_path, capsys):
    _cvd(tmp_path / "main.cvd")
    assert ep._db_meta(str(tmp_path)) == {}
    (tmp_path / "daily.cvd").write_bytes(b"not a database" * 50)
    assert ep._db_meta(str(tmp_path)) == {}
    assert "unreadable signature database daily.cvd" in capsys.readouterr().err


# --- the scan command ---------------------------------------------------------------------------


def _scan_env(monkeypatch, s3, keys, tmp_path, have_sigs=True, db=None):
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setenv("AV_KEYS", json.dumps(keys))
    monkeypatch.setenv("AV_RESULT_KEY", "av-scan/results/r.json")
    monkeypatch.setattr(ep, "_S3", s3)
    monkeypatch.setattr(ep, "_sync_signatures_from_s3", lambda *a: have_sigs)
    # the liveness canary is tested on its own (it also runs clamscan, which these tests count)
    monkeypatch.setattr(
        ep,
        "_canary",
        lambda d: {"verdict": "infected", "signature": "Eicar", "ok": True},
    )
    monkeypatch.setattr(
        ep,
        "_db_meta",
        lambda *a: db if db is not None else {"built_at": 5, "version": 1},
    )


def test_the_scan_writes_db_and_results_and_the_flat_layout_beside_them(
    tmp_path, monkeypatch
):
    s3 = S3({"a": b"1", "b": b"22"})
    _scan_env(monkeypatch, s3, ["a", "b"], tmp_path)
    monkeypatch.setattr(
        ep.subprocess,
        "run",
        lambda cmd, **k: (
            _proc(1, f"{cmd[-1]}: Eicar FOUND\n")
            if cmd[-1].endswith("f1")
            else _proc(0)
        ),
    )
    ep._scan()
    out = s3.puts["av-scan/results/r.json"]
    assert out["db"] == {"built_at": 5, "version": 1}
    assert (
        out["results"]["a"]["verdict"] == "clean"
        and out["results"]["a"]["etag"] == '"etag-a"'
    )
    assert (
        out["results"]["b"]["verdict"] == "infected"
        and out["results"]["b"]["size"] == 2
    )
    # the previous release's flat layout is written too (deploy-order safe)
    assert out["a"] == out["results"]["a"] and out["b"] == out["results"]["b"]


def test_without_signatures_every_key_is_db_stale_so_the_gate_holds_it(
    tmp_path, monkeypatch
):
    s3 = S3({"a": b"1"})
    _scan_env(monkeypatch, s3, ["a", "b"], tmp_path, have_sigs=False)
    ep._scan()
    out = s3.puts["av-scan/results/r.json"]
    stale = {"verdict": "error", "signature": "", "detail": ep.DB_STALE}
    assert out["db"] == {} and out["results"] == {"a": stale, "b": stale}
    assert out["a"] == stale  # flat copy for the old reader
    assert s3.gets == []  # nothing was even read


def test_an_incomplete_signature_set_is_db_stale_for_every_key(tmp_path, monkeypatch):
    s3 = S3({"a": b"1"})
    _scan_env(monkeypatch, s3, ["a"], tmp_path)

    def partial(*a):
        raise ep.SignatureSetIncomplete("no usable main (.cvd/.cld)")

    monkeypatch.setattr(ep, "_sync_signatures_from_s3", partial)
    ep._scan()
    out = s3.puts["av-scan/results/r.json"]
    assert out["results"]["a"]["detail"] == ep.DB_STALE and s3.gets == []


# --- the signature set: the full expected files or fail ------------------------------------------


class _SigS3:
    def __init__(self, names, tmp_path):
        self.names, self.tmp = names, tmp_path

    def get_paginator(self, name):
        names = self.names

        class P:
            def paginate(self, Bucket, Prefix):
                yield {"Contents": [{"Key": f"clamav-sigs/{n}"} for n in names]}

        return P()

    def download_file(self, bucket, key, dest):
        _cvd(pathlib.Path(dest), version=1, stime="1000")


def _sync(monkeypatch, tmp_path, names):
    monkeypatch.setattr(ep, "SIG_DIR", str(tmp_path))
    return ep._sync_signatures_from_s3(_SigS3(names, tmp_path), "b")


def test_the_full_signature_set_is_accepted_cvd_or_cld(tmp_path, monkeypatch):
    names = [
        "main.cvd",
        "daily.cld",
        "bytecode.cvd",
    ]  # freshclam leaves .cld after an update
    assert _sync(monkeypatch, tmp_path, names) is True


@pytest.mark.parametrize("missing", ["main", "daily", "bytecode"])
def test_a_partial_signature_set_is_an_error(tmp_path, monkeypatch, missing):
    names = [f"{b}.cvd" for b in ep.REQUIRED_SIGNATURES if b != missing]
    with pytest.raises(ep.SignatureSetIncomplete, match=missing):
        _sync(monkeypatch, tmp_path, names)


def test_no_signature_files_at_all_is_false_not_an_error(tmp_path, monkeypatch):
    assert _sync(monkeypatch, tmp_path, []) is False


def test_an_unreadable_or_empty_signature_file_does_not_count(tmp_path, monkeypatch):
    for name in ("main.cvd", "daily.cvd", "bytecode.cvd"):
        _cvd(tmp_path / name)
    (tmp_path / "daily.cvd").write_bytes(b"garbage" * 100)
    with pytest.raises(ep.SignatureSetIncomplete, match="daily"):
        ep._require_complete_signatures(str(tmp_path))
    _cvd(tmp_path / "daily.cvd")
    _cvd_zero = tmp_path / "bytecode.cvd"
    _cvd_zero.write_bytes(
        b"ClamAV-VDB:09 Jan 2025 10-12 +0000:1:0:90:md5:dsig:b:1000".ljust(512)
    )  # 0 signatures
    with pytest.raises(ep.SignatureSetIncomplete, match="bytecode"):
        ep._require_complete_signatures(str(tmp_path))


# --- the scan's time budget: partial results, largest last ---------------------------------------


def test_the_files_are_scanned_smallest_first_and_the_largest_last(
    tmp_path, monkeypatch
):
    s3 = S3({"big": b"x" * 50, "small": b"x", "mid": b"x" * 10})
    assert ep._smallest_first(s3, "b", ["big", "small", "mid"]) == [
        "small",
        "mid",
        "big",
    ]
    assert ep._smallest_first(s3, "b", ["missing", "small"])[0] == "missing"  # 0 bytes


def test_files_not_reached_before_the_budget_ends_are_scan_budget_errors(
    tmp_path, monkeypatch
):
    s3 = S3({"a": b"1", "b": b"22", "c": b"333"})
    _scan_env(monkeypatch, s3, ["a", "b", "c"], tmp_path)
    clock = {"t": 1000.0}
    monkeypatch.setattr(ep.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(ep, "SCAN_BUDGET_S", 100.0)

    def run(cmd, **k):
        clock["t"] += 60  # each file takes 60 s: only the first fits in the budget
        return _proc(0)

    monkeypatch.setattr(ep.subprocess, "run", run)
    ep._scan()
    out = s3.puts["av-scan/results/r.json"]["results"]
    assert out["a"]["verdict"] == "clean"
    assert out["b"]["verdict"] == "clean"  # started with 40 s of the budget left
    assert out["c"] == {"verdict": "error", "signature": "", "detail": ep.SCAN_BUDGET}
    assert set(out) == {"a", "b", "c"}  # EVERY key has an entry (nothing omitted)


def test_a_file_started_after_the_deadline_is_not_even_downloaded(
    tmp_path, monkeypatch
):
    s3 = S3({"k": b"x"})
    monkeypatch.setattr(ep.time, "monotonic", lambda: 500.0)
    entry = ep._scan_one(s3, "b", "k", str(tmp_path / "f0"), deadline=400.0)
    assert entry == {"verdict": "error", "signature": "", "detail": ep.SCAN_BUDGET}
    assert s3.gets == []


def test_clamscan_gets_the_time_left_never_more_than_its_own_limit(
    tmp_path, monkeypatch
):
    s3 = S3({"k": b"x"})
    seen = []
    monkeypatch.setattr(ep.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(
        ep.subprocess, "run", lambda cmd, **k: seen.append((cmd, k)) or _proc(0)
    )
    ep._scan_one(s3, "b", "k", str(tmp_path / "f0"), deadline=130.0)  # 30 s left
    cmd, kw = seen[0]
    assert "--max-scantime=30000" in cmd and kw["timeout"] <= 40
    ep._scan_one(s3, "b", "k", str(tmp_path / "f1"), deadline=100_000.0)
    assert f"--max-scantime={ep.MAX_SCANTIME_MS}" in seen[1][0]


def test_a_clamscan_that_runs_into_the_budget_is_scan_budget_not_the_files_fault(
    tmp_path, monkeypatch
):
    s3 = S3({"k": b"x"})
    monkeypatch.setattr(ep.time, "monotonic", lambda: 100.0)

    def run(*a, **k):
        raise subprocess.TimeoutExpired("clamscan", 40)

    monkeypatch.setattr(ep.subprocess, "run", run)
    entry = ep._scan_one(s3, "b", "k", str(tmp_path / "f0"), deadline=130.0)
    assert entry["detail"] == ep.SCAN_BUDGET and entry["etag"] == '"etag-k"'


def test_a_stuck_step_is_abandoned_and_the_partial_result_is_still_written(
    tmp_path, monkeypatch
):
    """The worker hangs; the main thread writes what exists once budget + grace has passed."""
    import threading

    s3 = S3({"a": b"1", "b": b"2"})
    _scan_env(monkeypatch, s3, ["a", "b"], tmp_path)
    monkeypatch.setattr(ep, "SCAN_BUDGET_S", 0.05)
    monkeypatch.setattr(ep, "_BUDGET_GRACE_S", 0.05)
    release = threading.Event()

    def scan_all(s3_, bucket, keys, results, deadline):
        results["a"] = {"verdict": "clean", "signature": "", "etag": '"e"'}
        release.wait(5)  # "b" never finishes

    monkeypatch.setattr(ep, "_scan_all", scan_all)
    try:
        ep._scan()
    finally:
        release.set()
    out = s3.puts["av-scan/results/r.json"]["results"]
    assert out["a"]["verdict"] == "clean"
    assert out["b"]["detail"] == ep.SCAN_BUDGET


def test_the_budget_ends_before_the_triggers_600_s_poll():
    assert (
        ep.SCAN_BUDGET_S + ep._BUDGET_GRACE_S < 600 - 60
    )  # the task start + sync fit too


def test_a_result_the_trigger_accepts_round_trips():
    """The exact JSON the entrypoint writes is what EcsClamavScanner parses."""
    from src.ingestion.av_scan import EcsClamavScanner, Verdict
    import time

    class Bucket:
        def __init__(self, payload):
            self.payload = payload

        def get_object(self, Bucket, Key):
            return {"Body": io.BytesIO(json.dumps(self.payload).encode())}

    s3 = S3({"a": b"1"})
    s3.puts.clear()
    results = {
        "a": {
            "etag": '"etag-a"',
            "version_id": "",
            "size": 1,
            "verdict": "clean",
            "signature": "",
        }
    }
    payload = {"db": {"built_at": time.time() - 60, "version": 3}, "results": results}
    res = EcsClamavScanner(lambda *a, **k: None, Bucket(payload), "x").scan("b", ["a"])
    assert res[0].verdict is Verdict.CLEAN and res[0].etag == '"etag-a"'


# --- the freshclam command: a failure alerts through observe_error and exits non-zero ----------


@pytest.fixture
def alerts(monkeypatch):
    seen = []
    monkeypatch.setattr(
        ep, "observe_error", lambda scope, event, **k: seen.append((scope, event, k))
    )
    return seen


def _freshclam_env(monkeypatch, tmp_path, rc=0, files=("daily.cld",), s3=None):
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setattr(ep, "SIG_DIR", str(tmp_path))
    for f in files:
        (tmp_path / f).write_bytes(b"x")
    monkeypatch.setattr(ep, "_S3", s3 or mock.Mock())
    monkeypatch.setattr(ep.subprocess, "run", lambda *a, **k: _proc(rc))


def test_a_good_refresh_uploads_the_databases_and_does_not_alert(
    tmp_path, monkeypatch, alerts
):
    s3 = mock.Mock()
    _freshclam_env(
        monkeypatch, tmp_path, files=("daily.cld", "main.cvd", "notes.txt"), s3=s3
    )
    ep._freshclam()
    assert s3.upload_file.call_count == 2 and alerts == []


def test_a_failed_refresh_alerts_actionably_and_exits_nonzero(
    tmp_path, monkeypatch, alerts
):
    s3 = mock.Mock()
    _freshclam_env(monkeypatch, tmp_path, rc=2, s3=s3)
    with pytest.raises(SystemExit) as e:
        ep._freshclam()
    assert "rc=2" in str(e.value)
    s3.upload_file.assert_not_called()  # stale files are not re-published as fresh
    ((scope, event, kw),) = alerts
    assert (scope, event) == ("av", "freshclam_failed")
    for must in (
        "AvSignatureUpdateTaskDef",
        "AV_DB_MAX_AGE_DAYS",
        "clamav-sigs/",
        "run the task once by hand",
    ):
        assert must in kw["note"]


def test_a_freshclam_timeout_alerts(tmp_path, monkeypatch, alerts):
    _freshclam_env(monkeypatch, tmp_path)

    def run(*a, **k):
        raise subprocess.TimeoutExpired("freshclam", 1800)

    monkeypatch.setattr(ep.subprocess, "run", run)
    with pytest.raises(SystemExit):
        ep._freshclam()
    assert "timed out" in alerts[0][2]["reason"]


def test_an_upload_failure_alerts(tmp_path, monkeypatch, alerts):
    s3 = mock.Mock()
    s3.upload_file.side_effect = RuntimeError("denied")
    _freshclam_env(monkeypatch, tmp_path, s3=s3)
    with pytest.raises(SystemExit):
        ep._freshclam()
    assert "upload" in alerts[0][2]["reason"]


def test_a_refresh_with_no_database_files_alerts(tmp_path, monkeypatch, alerts):
    _freshclam_env(monkeypatch, tmp_path, files=("notes.txt",))
    with pytest.raises(SystemExit):
        ep._freshclam()
    assert "no .cvd/.cld" in alerts[0][2]["reason"]


def test_an_alert_is_delivered_from_the_minimal_image_layout(tmp_path):
    """Dockerfile.clamav copies only a few modules: from exactly that layout (and nothing else of the
    repo on the path) observe_error must reach SNS - a missing module would make publish_alert log
    'alert.publish_failed' and the freshclam alert would reach nobody."""
    import os
    import re
    import shutil
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    docker = (root / "Dockerfile.clamav").read_text()
    copied = re.search(
        r"^COPY (src/utils/\S+(?: src/utils/\S+)*) /app/src/utils/$", docker, re.M
    )
    assert copied, "Dockerfile.clamav no longer copies src/utils modules"
    (tmp_path / "src/utils").mkdir(parents=True)
    (tmp_path / "src/__init__.py").touch()
    (tmp_path / "src/utils/__init__.py").touch()
    for rel in copied.group(1).split():
        shutil.copy(root / rel, tmp_path / rel)
    shutil.copy(root / "scripts/av_entrypoint.py", tmp_path / "av_entrypoint.py")
    code = (
        "import json, av_entrypoint as ep, src.utils.observe as o\n"
        "calls = []\n"
        "class C:\n"
        "    def publish(self, **kw): calls.append(kw)\n"
        "o._sns_client = lambda region, attempts: C()\n"
        "try:\n"
        "    ep._freshclam_fail('rc=2')\n"
        "except SystemExit:\n"
        "    pass\n"
        "print(json.dumps(calls))\n"
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "NOTIFICATION_TOPIC_ARN": "arn:aws:sns:us-east-1:1:dev-wwii-phase2-complete",
        "AWS_DEFAULT_REGION": "us-east-1",
    }
    proc = subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, '.')\n" + code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    calls = json.loads(proc.stdout.strip().splitlines()[-1])
    assert len(calls) == 1
    assert calls[0]["TopicArn"].endswith("dev-wwii-phase2-complete")
    assert "freshclam_failed" in calls[0]["Subject"] and "rc=2" in calls[0]["Message"]

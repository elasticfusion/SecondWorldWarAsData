"""NARA exact download: the scans (url, size, sha256) and the manifest are kept; a changed list or a
scan of the wrong size is alerted and never built into a PDF."""

import hashlib
from pathlib import Path

import pytest

from src.enrichment import acquisition_fetchers as af
from src.enrichment import exact_download as ed

URL = "https://s3.amazonaws.com/NARAprodstorage/lz/a/%s.jpg"
JPEG = b"\xff\xd8\xff" + b"x" * 20


def _found(sizes):
    scans = [{"url": URL % i, "size": s} for i, s in enumerate(sizes)]
    return {
        "object_urls": [s["url"] for s in scans],
        "scans": scans,
        "manifest_sha256": af.scan_manifest_sha256(scans),
    }


@pytest.fixture
def env(monkeypatch):
    alerts = []
    monkeypatch.setattr(ed, "observe_error", lambda *a, **k: alerts.append((a, k)))

    def fake_fetch(url, source, dest, max_bytes=0):
        Path(dest).write_bytes(JPEG)
        return {"bytes": len(JPEG), "sha256": hashlib.sha256(JPEG).hexdigest()}

    monkeypatch.setattr(ed, "fetch", fake_fetch)

    def child(script, out, *paths):
        Path(out).write_bytes(b"%PDF-1")

    monkeypatch.setattr(ed, "_child", child)
    return alerts


def _run(monkeypatch, tmp_path, found, finding):
    monkeypatch.setattr(af, "nara_digital_objects", lambda n, k: found)
    finding = {"naId": "123", "url": "https://catalog.archives.gov/id/123", **finding}
    return ed.nara_pdf(finding, {"nara_api_key": "k"}, tmp_path)


def test_scans_and_manifest_are_returned(env, monkeypatch, tmp_path):
    found = _found([len(JPEG)] * 2)
    out, url, extra = _run(
        monkeypatch, tmp_path, found, {"manifest_sha256": found["manifest_sha256"]}
    )
    assert extra["manifest_sha256"] == found["manifest_sha256"]
    assert extra["scans"] == [
        {"url": URL % i, "size": len(JPEG), "sha256": hashlib.sha256(JPEG).hexdigest()}
        for i in range(2)
    ]
    assert not env


def test_changed_manifest_is_alerted_and_refused(env, monkeypatch, tmp_path):
    with pytest.raises(ed.Refused):
        _run(monkeypatch, tmp_path, _found([len(JPEG)]), {"manifest_sha256": "0" * 64})
    assert env[0][0][1] == "manifest_changed" and env[0][1]["note"]
    assert not (tmp_path / "nara.pdf").exists()


def test_scan_size_mismatch_is_alerted_and_refused(env, monkeypatch, tmp_path):
    with pytest.raises(ed.Refused):
        _run(monkeypatch, tmp_path, _found([len(JPEG) + 1]), {})
    assert env[0][0][1] == "scan_size_mismatch"
    assert not (tmp_path / "nara.pdf").exists()


def test_unknown_declared_size_is_not_a_mismatch(env, monkeypatch, tmp_path):
    _, _, extra = _run(monkeypatch, tmp_path, _found([None]), {})
    assert extra["scans"][0]["size"] == len(JPEG)


def test_fetched_puts_scans_into_download_meta(env, monkeypatch, tmp_path):
    found = _found([len(JPEG)])
    monkeypatch.setattr(af, "nara_digital_objects", lambda n, k: found)
    finding = {"source": "nara_catalog", "naId": "123", "url": "u"}
    path, url, fmt, got = ed._fetched(finding, {"nara_api_key": "k"}, tmp_path)
    assert got["scans"][0]["url"] == URL % 0
    assert got["manifest_sha256"] == found["manifest_sha256"]
    assert got["sha256"] == ed.sha256_file(path)


def test_declared_size_zero_is_unmeasured(env, monkeypatch, tmp_path):
    _, _, extra = _run(monkeypatch, tmp_path, _found([0, len(JPEG)]), {})
    assert [s["size"] for s in extra["scans"]] == [len(JPEG)] * 2
    assert not env


def test_mismatch_then_refetch_matching_is_accepted(env, monkeypatch, tmp_path):
    calls = []

    def fetch(url, source, dest, max_bytes=0):
        calls.append(url)
        body = JPEG + b"y" if len(calls) == 1 else JPEG
        Path(dest).write_bytes(body)
        return {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}

    monkeypatch.setattr(ed, "fetch", fetch)
    _, _, extra = _run(monkeypatch, tmp_path, _found([len(JPEG)]), {})
    assert len(calls) == 2 and extra["scans"][0]["size"] == len(JPEG)
    assert not env


def test_mismatch_twice_is_refused(env, monkeypatch, tmp_path):
    with pytest.raises(ed.Refused):
        _run(monkeypatch, tmp_path, _found([len(JPEG) + 1]), {})
    assert env[0][0][1] == "scan_size_mismatch"


def test_refetch_failure_is_unavailable(env, monkeypatch, tmp_path):
    calls = []

    def fetch(url, source, dest, max_bytes=0):
        calls.append(url)
        if len(calls) > 1:
            raise ed.Unavailable("http 503")
        Path(dest).write_bytes(JPEG + b"y")
        return {"bytes": len(JPEG) + 1, "sha256": "0" * 64}

    monkeypatch.setattr(ed, "fetch", fetch)
    with pytest.raises(ed.Unavailable):
        _run(monkeypatch, tmp_path, _found([len(JPEG)]), {})
    assert not env


def test_truncated_body_is_unavailable(tmp_path):
    from unittest import mock

    r = mock.Mock(status_code=200, headers={"Content-Length": "10"})
    r.iter_content = lambda n: iter([b"abc"])
    with pytest.raises(ed.Unavailable):
        ed._save(r, "https://x/y", tmp_path / "f", 100, float("inf"))


def test_manifest_changed_with_missing_size_is_unavailable(env, monkeypatch, tmp_path):
    with pytest.raises(ed.Unavailable):
        _run(
            monkeypatch,
            tmp_path,
            _found([None]),
            {"manifest_sha256": "0" * 64},
        )
    assert not env


def test_no_approved_fingerprint_never_refuses_manifest(env, monkeypatch, tmp_path):
    _run(monkeypatch, tmp_path, _found([None]), {"manifest_sha256": ""})
    assert not env


def test_fetcher_lookup_with_missing_size_warns_not_changed(monkeypatch):
    errs, warns = [], []
    monkeypatch.setattr(af, "observe_error", lambda *a, **k: errs.append(a))
    monkeypatch.setattr(af, "observe_warn_counted", lambda *a, **k: warns.append(a))
    assert af._manifest_moved("1", "a" * 64, _found([None])) is True
    assert not errs and warns[0][1] == "nara_scans_size_missing"
    assert af._manifest_moved("1", "a" * 64, _found([5])) is True
    assert errs[0][1] == "nara_scans_changed"

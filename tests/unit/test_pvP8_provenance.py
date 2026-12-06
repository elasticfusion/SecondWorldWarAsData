"""P8: source_retrieval name safety/sha256/close/record; wayback snapshot fetch provenance."""

import hashlib
from unittest.mock import MagicMock

import src.enrichment.source_retrieval as sr
import src.enrichment.wayback as wb
import src.utils.fetch_provenance as fp
import src.utils.url_hygiene as uh

BL: list = []


def _resp(body=b"DATA", status=200):
    r = MagicMock()
    r.status_code = status
    r.iter_content = lambda **_k: [body]
    return r


def _setup(monkeypatch, resp):
    monkeypatch.setattr(uh, "resolved_host_is_safe", lambda h: ["93.184.216.34"])
    monkeypatch.setattr(uh, "_pinned_get", lambda *a, **k: resp)
    events = []
    monkeypatch.setattr(sr, "record_fetch_event", lambda **k: events.append(k))
    monkeypatch.setattr(sr._PACER, "wait", lambda h: None)
    return events


def test_name_sanitised_sha_suffixed_closed_recorded(tmp_path, monkeypatch):
    resp = _resp(b"hello")
    events = _setup(monkeypatch, resp)
    entry = {"resource_urls": ["https://archive.org/a/..%2F..%2Fevil.pdf"]}
    res = sr.retrieve_source(entry, tmp_path, blacklist=BL)
    sha = hashlib.sha256(b"hello").hexdigest()
    out = tmp_path / res["path"].split("/")[-1]
    assert res["sha256"] == sha and entry["retrieved_sha256"] == sha
    assert out.parent == tmp_path and sha[:16] in out.name and out.exists()
    assert "/" not in out.name and out.name not in ("..", ".")
    resp.close.assert_called()
    assert (
        events and events[0]["outcome"] == fp.HIT and sha in events[0]["result_summary"]
    )
    assert [p.name for p in tmp_path.iterdir()] == [out.name]  # no .part leftover


def test_same_name_different_content_does_not_overwrite(tmp_path, monkeypatch):
    names = []
    for body in (b"one", b"two"):
        _setup(monkeypatch, _resp(body))
        r = sr.retrieve_source(
            {"resource_urls": ["https://archive.org/x/book.pdf"]},
            tmp_path,
            blacklist=BL,
        )
        names.append(r["path"])
    assert names[0] != names[1] and len(list(tmp_path.iterdir())) == 2


def test_dotdot_name_and_error_paths_close_and_record(tmp_path, monkeypatch):
    assert ".." not in sr._quarantine_name("https://a.org/..", "ab" * 32)
    resp = _resp(status=404)
    events = _setup(monkeypatch, resp)
    r = sr.retrieve_source(
        {"resource_urls": ["https://archive.org/x.pdf"]}, tmp_path, blacklist=BL
    )
    assert r["status"] == "error" and events[0]["outcome"] == fp.ERROR
    resp.close.assert_called()
    big = _resp(b"x" * 500)
    _setup(monkeypatch, big)
    r = sr.retrieve_source(
        {"resource_urls": ["https://archive.org/y.pdf"]},
        tmp_path,
        blacklist=BL,
        max_bytes=10,
    )
    assert r["status"] == "too_large" and not any(tmp_path.iterdir())
    big.close.assert_called()


def test_record_failure_alerts_and_download_succeeds(tmp_path, monkeypatch):
    _setup(monkeypatch, _resp())
    monkeypatch.setattr(
        sr, "record_fetch_event", MagicMock(side_effect=RuntimeError("x"))
    )
    warns = []
    monkeypatch.setattr(
        sr, "observe_warn_counted", lambda *a, **k: warns.append((a, k))
    )
    r = sr.retrieve_source(
        {"resource_urls": ["https://archive.org/z.pdf"]}, tmp_path, blacklist=BL
    )
    assert r["status"] == "retrieved_pending_review"
    assert warns and warns[0][1]["note"]


def test_wayback_snapshot_fetch_recorded(monkeypatch):
    monkeypatch.setattr(
        wb, "find_snapshot", lambda u, timeout=0: ("https://web.archive.org/x", "2020")
    )
    resp = MagicMock(status_code=200, text="<html>real page</html>", content=b"abc")
    monkeypatch.setattr(wb, "_get_with_courtesy", lambda *a, **k: resp)
    events = []
    monkeypatch.setattr(fp, "record_fetch_event", lambda **k: events.append(k))
    assert wb.fetch_archived("https://e.org/p")[1] == "https://web.archive.org/x"
    assert events[0]["endpoint"] == "https://web.archive.org/x"
    assert hashlib.sha256(b"abc").hexdigest() in events[0]["result_summary"]
    events.clear()
    monkeypatch.setattr(wb, "_get_with_courtesy", lambda *a, **k: None)
    assert wb.fetch_archived("https://e.org/p") is None
    assert events[0]["outcome"] == fp.ERROR


def test_wayback_telemetry_failure_is_alerted(monkeypatch):
    monkeypatch.setattr(
        fp, "record_fetch_event", MagicMock(side_effect=RuntimeError("down"))
    )
    import src.utils.observe as obs

    warns = []
    monkeypatch.setattr(
        obs, "observe_warn_counted", lambda *a, **k: warns.append((a, k))
    )
    wb._record_wayback_fetch("https://e.org", None, None)
    wb._record_snapshot_fetch("https://a.org", None, "1")
    assert len(warns) == 2 and all(w[1]["note"] for w in warns)


def test_record_download_endpoint_is_redacted(monkeypatch):
    events = []
    monkeypatch.setattr(sr, "record_fetch_event", lambda **k: events.append(k))
    sr._record_download("https://a.org/f.pdf?api_key=SECRET123", 200, fp.HIT, 0.0)
    assert "SECRET123" not in events[0]["endpoint"]
    assert events[0]["endpoint"].startswith("https://a.org/f.pdf")

"""find_pages.load: only a malformed checksum, a bytes mismatch or a not-found read is PageUnusable;
any other read error (S3 throttle, timeout) is the transient PageReadFailed, which find_recheck
retries instead of flagging the kept page lost."""

import logging

import pytest

from src.enrichment import find_recheck as fr
from src.utils import find_pages
from src.utils.observe import reset_counted_warnings

SHA = "sha256:" + "a" * 64
NOW = 2_000_000_000.0
LATER = NOW + 180 * 86400
HTML = "<html><body><p>The 3rd Armored at Mons.</p></body></html>"


class _Store:
    def __init__(self, exc):
        self.exc = exc

    def read_bytes(self, path):
        raise self.exc


class _ClientError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


def _use(monkeypatch, exc):
    monkeypatch.setattr(find_pages, "_storage", lambda *a, **k: _Store(exc))


@pytest.mark.parametrize(
    "exc", [_ClientError("SlowDown"), TimeoutError("t"), _ClientError("AccessDenied")]
)
def test_other_read_errors_are_transient(monkeypatch, exc):
    _use(monkeypatch, exc)
    with pytest.raises(find_pages.PageReadFailed) as ei:
        find_pages.load({"page_sha256": SHA})
    assert isinstance(ei.value, find_pages.PageUnusable)  # old callers still catch it
    assert ei.value.__cause__ is exc


@pytest.mark.parametrize(
    "exc", [_ClientError("NoSuchKey"), _ClientError("404"), FileNotFoundError("x")]
)
def test_not_found_is_unusable_not_transient(monkeypatch, exc):
    _use(monkeypatch, exc)
    with pytest.raises(find_pages.PageUnusable) as ei:
        find_pages.load({"page_sha256": SHA})
    assert not isinstance(ei.value, find_pages.PageReadFailed)


def test_recheck_retries_a_throttled_read_and_does_not_flag(monkeypatch, caplog):
    reset_counted_warnings()
    saved = {}
    monkeypatch.setattr(fr, "_save", lambda fid, rec: saved.__setitem__(fid, rec))
    _use(monkeypatch, _ClientError("SlowDown"))
    event = {
        "fetch_event_id": "01HFETCHEVENT",
        "endpoint": "https://example.org/x",
        "provider": "openserp-find",
        "request_params": {"page_kept": True, "page_sha256": SHA},
    }
    with caplog.at_level(logging.WARNING):
        out = fr._compare(event, None, HTML, NOW, LATER)
    rec = saved["01HFETCHEVENT"]
    assert out == fr.RETRY
    assert "needs_review" not in rec and not rec.get("text_sha256")
    assert rec["next_check_at"] < LATER
    assert "find_recheck.kept_page_read_failed" in caplog.text
    assert "kept_page_unusable" not in caplog.text


def test_kept_text_sha_does_not_map_transient_to_lost(monkeypatch):
    _use(monkeypatch, TimeoutError("t"))
    with pytest.raises(find_pages.PageReadFailed):
        fr._kept_text_sha({"request_params": {"page_sha256": SHA}}, None)

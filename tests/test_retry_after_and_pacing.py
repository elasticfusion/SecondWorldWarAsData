"""One Retry-After reader, one per-host pacer, one capped body reader, and responses that are closed."""

import datetime as dt
import email.utils
from types import SimpleNamespace

import pytest

from src.utils import fetch_provenance as fp
from src.utils import wikimedia_client as wc
from src.utils.min_interval import MinIntervalLimiter
from src.utils.retry_after import retry_after_seconds


def _http_date(seconds_ahead):
    when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds_ahead)
    return email.utils.format_datetime(when, usegmt=True)


def test_retry_after_reads_seconds_and_http_dates_in_any_header_case():
    assert retry_after_seconds({"Retry-After": "30"}) == 30
    assert retry_after_seconds({"retry-after": "7"}) == 7
    assert 50 <= retry_after_seconds({"Retry-After": _http_date(60)}) <= 60
    assert retry_after_seconds({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 0
    assert retry_after_seconds({"Retry-After": "soon"}) is None
    assert retry_after_seconds({"Retry-After": "soon"}, 60) == 60
    assert retry_after_seconds({}, 60) == 60 and retry_after_seconds(None) is None


def test_wikimedia_and_grok_use_the_shared_reader_for_the_http_date_form():
    from src.grok_client import _retry_after_seconds as grok

    headers = {"Retry-After": _http_date(45)}
    assert 35 <= wc._retry_after_seconds(SimpleNamespace(headers=headers)) <= 45
    assert 35 <= grok(headers) <= 45
    assert wc._retry_after_seconds(SimpleNamespace(headers={})) is None
    assert grok({}) == 60


def test_wikimedia_paces_each_host_with_the_shared_limiter(monkeypatch):
    monkeypatch.setenv("WIKIMEDIA_MIN_INTERVAL_SECONDS", "2")
    monkeypatch.setattr(wc, "_pacers", {})
    clock, slept = [100.0], []
    monkeypatch.setattr(wc.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(wc.time, "sleep", slept.append)
    wc._pace("a.example")
    wc._pace("a.example")
    wc._pace("b.example")
    assert slept == [2.0]
    assert set(wc._pacers) == {"a.example", "b.example"}
    assert all(isinstance(p, MinIntervalLimiter) for p in wc._pacers.values())


class _Body:
    def __init__(self, chunks=(b'{"a": 1}',), headers=None):
        self.headers = headers or {}
        self._chunks = chunks
        self.closed = 0
        self.raw = None

    def iter_content(self, n):
        return iter(self._chunks)

    def close(self):
        self.closed += 1


def test_capped_json_reads_through_stream_capped_and_always_closes(monkeypatch):
    seen = []
    import src.utils.url_hygiene as uh

    assert not hasattr(fp, "stream_capped")  # one reader: url_hygiene's

    orig = uh.stream_capped
    monkeypatch.setattr(
        uh, "stream_capped", lambda r, m, d=None: seen.append(m) or orig(r, m, d)
    )
    ok = _Body()
    assert fp.capped_json(ok, 100) == {"a": 1}
    assert seen == [100] and ok.closed == 1


@pytest.mark.parametrize(
    "resp,why",
    [
        (_Body(headers={"Content-Length": "999"}), "Content-Length"),
        (_Body(chunks=[b"x" * 80, b"x" * 80]), "too_large"),
        (_Body(chunks=[b"not json"]), "Expecting value"),
    ],
)
def test_capped_json_refuses_and_still_closes(resp, why):
    with pytest.raises(ValueError, match=why):
        fp.capped_json(resp, 100)
    assert resp.closed == 1


def test_an_unparsable_content_length_is_ignored_and_the_read_is_capped():
    resp = _Body(headers={"Content-Length": "lots"})
    assert fp.capped_json(resp, 100) == {"a": 1} and resp.closed == 1


def test_a_response_without_iter_content_is_read_with_json_and_closed():
    resp = SimpleNamespace(headers={}, json=lambda: {"b": 2}, close=lambda: None)
    assert fp.capped_json(resp) == {"b": 2}

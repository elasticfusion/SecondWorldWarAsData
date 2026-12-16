"""Round-3 review: a NOAA body that fails while streamed is an outage (never aborts the step);
deep JSON is not an answer; a 429 honours Retry-After up to a cap; Retry-After parsing is bounded;
a review file that is valid JSON but not an object never raises."""

import json

import pytest
import requests

from src.enrichment import noaa_weather as nw
from src.utils import fetch_provenance as fp
from src.utils.retry_after import retry_after_seconds
from src.utils.search_cache import TRANSIENT


class _Resp:
    def __init__(self, chunks=None, exc=None, status=200, headers=None):
        self._chunks, self._exc = chunks or [], exc
        self.status_code, self.headers, self.closed = status, headers or {}, False

    def iter_content(self, chunk_size=65536):
        yield from self._chunks
        if self._exc:
            raise self._exc

    def close(self):
        self.closed = True


def test_a_connection_dropped_mid_body_is_a_transient_outage(monkeypatch):
    noted = []
    monkeypatch.setattr(nw, "_note_transient", lambda why, **k: noted.append(why))
    resp = _Resp([b'{"res'], exc=requests.exceptions.ChunkedEncodingError("reset"))
    assert nw._answer_body(resp, "data") is TRANSIENT
    assert noted == ["bad_body"] and resp.closed


def test_deeply_nested_json_is_not_an_answer():
    body = ("[" * 100000 + "]" * 100000).encode()
    with pytest.raises(ValueError):
        fp.capped_json(_Resp([body]))


def test_a_noaa_429_waits_the_stated_retry_after_up_to_the_cap(monkeypatch):
    slept = []
    monkeypatch.setattr(nw.time, "sleep", lambda s: slept.append(s))
    monkeypatch.setattr(nw, "_note_transient", lambda *a, **k: None)
    nw._answer_for_status(_Resp(status=429, headers={"Retry-After": "30"}), "data")
    nw._answer_for_status(_Resp(status=429, headers={"Retry-After": "86400"}), "data")
    nw._answer_for_status(_Resp(status=429), "data")
    assert slept == [30, nw.MAX_429_WAIT, 60]


@pytest.mark.parametrize("value", ["\u00b2", "9" * 5000])
def test_retry_after_rejects_unusable_numbers(value):
    assert retry_after_seconds({"Retry-After": value}, 7) == 7


def test_a_review_file_that_is_not_an_object_is_rebuilt(tmp_path):
    from src.extraction import weather_context as wc

    (tmp_path / wc.NEEDS_DATE_FILE).write_text(json.dumps([1, 2]))
    assert wc.prune_review(tmp_path, weather_ids=["X"]) == 0
    wc.write_review(tmp_path, [{"Sub_eventID": "S", "original_text": "q"}])
    data = json.loads((tmp_path / wc.NEEDS_DATE_FILE).read_text())
    assert isinstance(data, dict) and len(data["review"]) == 1

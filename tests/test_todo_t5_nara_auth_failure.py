"""TODO 1910: a NARA 401/403 is SAID (counted warning naming the key, an outage for the tracker) and
is never read as "this record has no scans" nor remembered as a lookup answer; the next run asks
again."""

import pytest

from src.enrichment import acquisition_fetchers as af
from src.enrichment import bibliography_finds as bf
from src.utils import fetch_provenance as fp
from src.utils import service_outage

NAID = "403177795"
RECORD = {
    "naId": 403177795,
    "title": "XIV Corps: 1-009",
    "levelOfDescription": "fileUnit",
    "digitalObjects": [],
}


class Resp:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self._body


@pytest.fixture
def warns(monkeypatch):
    seen = []
    monkeypatch.setattr(
        af,
        "observe_warn_counted",
        lambda scope, event, **kw: seen.append((scope, event, kw)),
    )
    service_outage.reset()
    bf.reset_memo()
    yield seen
    service_outage.reset()
    bf.reset_memo()


def _answers(monkeypatch, *responses):
    seq = list(responses)
    calls = []

    def fake(*a, **k):
        calls.append(a)
        return seq.pop(0)

    monkeypatch.setattr(fp, "recorded_fetch", fake)
    return calls


@pytest.mark.parametrize("code", [401, 403])
def test_an_auth_refusal_says_the_key_was_refused(monkeypatch, warns, code):
    _answers(monkeypatch, Resp(code))
    with service_outage.watch() as seen:
        assert af.nara_digital_objects(NAID, "k") is None
    assert seen == ["nara"]
    scope, event, kw = warns[-1]
    assert (scope, event) == ("acquisition", "nara_lookup_failed")
    assert kw["http_status"] == code
    assert "refused our API key" in kw["note"] and "nara_api_key" in kw["note"]
    assert "NOT looked up" in kw["note"]


@pytest.mark.parametrize("code", [401, 403])
def test_a_refusal_is_not_cached_and_not_reported_as_no_scans(monkeypatch, warns, code):
    calls = _answers(monkeypatch, Resp(code), Resp(code))
    for _ in range(2):  # asked twice: nothing remembered the failure as an answer
        details = bf.nara_download_details(
            f"https://catalog.archives.gov/id/{NAID}", "k"
        )
        assert details["object_count"] is None  # unknown, never 0 ("no scans")
    assert len(calls) == 2
    assert bf._LOOKED_UP == {}


def test_after_a_refusal_the_next_lookup_asks_again_and_succeeds(monkeypatch, warns):
    calls = _answers(monkeypatch, Resp(403), Resp(200, {"record": RECORD}))
    url = f"https://catalog.archives.gov/id/{NAID}"
    assert bf.nara_download_details(url, "k")["object_count"] is None
    again = bf.nara_download_details(url, "k")
    assert again["object_count"] == 0  # a real answer now: the record has no scans
    assert len(calls) == 2
    assert NAID in bf._LOOKED_UP  # only the real answer is remembered


@pytest.mark.parametrize("code", [401, 403])
def test_the_download_pass_gets_no_target_on_a_refusal(monkeypatch, warns, code):
    _answers(monkeypatch, Resp(code))
    entry = {"resource_urls": [f"https://catalog.archives.gov/id/{NAID}"]}
    assert af._nara_fetcher(entry, {"nara_api_key": "k"}) is None


def test_a_plain_404_is_not_an_auth_refusal(monkeypatch, warns):
    _answers(monkeypatch, Resp(404), Resp(404))
    with service_outage.watch() as seen:
        assert af._fetch_nara_record(NAID, "k") is None
    assert seen == []
    assert "refused our API key" not in warns[-1][2]["note"]

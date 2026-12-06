"""P11: image records take the chapter's licence, stamp the fetch time, fetch through the public
safe_get (which records the fetch), count failure reasons and alert on a high failure rate.
"""

from collections import Counter
from unittest import mock

import pytest

import src.extraction.images as IM
from src.utils import observe as obs


@pytest.fixture(autouse=True)
def _fresh_counts():
    obs.reset_counted_warnings()
    yield
    obs.reset_counted_warnings()


FIG = "contentrepository/BookX/_figures/files/a.jpg"


def _rec(meta=None, capture=None, url=FIG):
    return IM._create_image_record(
        {"url": url, "alt_text": "x"},
        "01" * 13,
        None,
        None,
        None,
        None,
        None,
        "images/files/a.jpg",
        "BookX",
        meta,
        capture,
    )


def test_licence_comes_from_the_chapter_meta():
    rec = _rec(
        {"license": "in_copyright", "copyright_date": "1951"}, "2026-01-01T00:00:00Z"
    )
    assert rec["license"] == "in_copyright"
    assert rec["copyright_date"] == "1951"
    assert (
        rec["url_capture_date"] is None
    )  # a book figure is read from storage, not fetched


def test_third_party_image_does_not_inherit_the_citing_books_licence():
    rec = _rec(
        {"license": "public_domain", "copyright_date": "1944"},
        "2026-01-01T00:00:00Z",
        url="https://e.org/a.jpg",
    )
    assert rec["license"] == "unknown"
    assert rec["copyright_date"] is None
    assert rec["url_capture_date"] == "2026-01-01T00:00:00Z"


@pytest.mark.parametrize("meta", [None, {}, {"license": ""}, {"license": "  "}])
def test_unknown_licence_stays_unknown_never_public_domain(meta):
    rec = _rec(meta)
    assert rec["license"] == "unknown"
    assert rec["copyright_date"] is None
    assert rec["url_capture_date"] is None


def test_record_with_chapter_fields_passes_the_images_schema():
    import jsonschema

    from src.schemas.images_output import IMAGES_OUTPUT_SCHEMA as schema

    rec = _rec(
        {"license": "public_domain", "copyright_date": "1944"}, "2026-01-01T00:00:00Z"
    )
    jsonschema.validate(rec, schema)


class _Resp:
    status_code = 200
    headers = {"content-type": "image/png"}

    def __init__(self, body=b"\x89PNG\r\n\x1a\n" + b"x" * 2000):
        self._body = body
        self.raw = None

    def iter_content(self, n):
        return [self._body]


def test_fetch_goes_through_the_public_safe_get(monkeypatch):
    import src.utils.url_hygiene as uh

    monkeypatch.setattr(uh, "fetch_refusal", lambda u: "ok")
    seen = {}

    def fake_safe_get(url, **kw):
        seen.update(kw, url=url)
        return _Resp(), "ok"

    monkeypatch.setattr(uh, "safe_get_with_reason", fake_safe_get)
    monkeypatch.setattr(uh, "clean_url", lambda u: u)
    body, ext, reason = IM.fetch_image_bytes_with_reason("https://e.org/a.png")
    assert reason == "ok" and ext == "png" and body
    assert seen["max_bytes"] == IM._MAX_IMAGE_BYTES + 1
    assert not hasattr(IM, "_pinned_get")


def test_safe_get_really_records_the_fetch(monkeypatch):
    """No private getter: the public safe_get -> pinned GET writes a fetch-provenance event."""
    import src.utils.fetch_provenance as fp
    import src.utils.url_hygiene as uh

    monkeypatch.setattr(uh, "resolve_host", lambda h: (["93.184.216.34"], "ok"))
    resp = mock.Mock(status_code=200)
    resp.iter_content = lambda n: [b"abc"]
    resp.raw = None
    events = []
    monkeypatch.setattr(
        fp, "record_fetch_event", lambda **kw: events.append(kw) or "id"
    )
    with mock.patch("requests.Session.get", return_value=resp):
        got, why = IM._safe_image_response_with_reason("https://e.org/a.png")
    assert why == "ok" and got is resp
    assert events and events[0]["endpoint"].startswith("https://e.org/a.png")
    assert events[0]["http_status"] == 200


@pytest.mark.parametrize(
    "refusal,reason", [("blocked", "ssrf_blocked"), ("transient", "fetch_timeout")]
)
def test_refusal_reasons(monkeypatch, refusal, reason):
    import src.utils.url_hygiene as uh

    monkeypatch.setattr(uh, "fetch_refusal", lambda u: refusal)
    assert IM._safe_image_response_with_reason("https://e.org/a.png") == (None, reason)


@pytest.mark.parametrize(
    "recheck,reason",
    [
        ("blocked", "ssrf_blocked"),
        ("ok", "ssrf_blocked"),
        ("transient", "fetch_timeout"),
    ],
)
def test_own_vetting_block_maps_by_cause(monkeypatch, recheck, reason):
    import src.utils.url_hygiene as uh

    calls = iter(["ok", recheck])
    monkeypatch.setattr(uh, "fetch_refusal", lambda u: next(calls))
    monkeypatch.setattr(uh, "safe_get_with_reason", lambda u, **k: (None, "blocked"))
    assert IM._safe_image_response_with_reason("https://e.org/a.png") == (None, reason)


def test_failed_fetch_reason_is_counted_and_alerted(monkeypatch, tmp_path):
    monkeypatch.setattr(
        IM, "fetch_image_bytes_with_reason", lambda u: (None, None, "not_an_image")
    )
    warned = []
    monkeypatch.setattr(obs, "observe_warn", lambda *a, **k: warned.append((a, k)))
    tally: Counter = Counter()
    for _ in range(3):
        assert (
            IM._download_image("https://e.org/a", "i", tmp_path, tally=tally)
            == (None,) * 5
        )
    assert tally["attempts"] == 3 and tally["failed"] == 3
    assert tally["reason:not_an_image"] == 3
    assert obs.counted_warning_totals("images", "fetch_failed") == {
        ("not_an_image",): 3
    }
    assert len(warned) == 1  # one alert, repeats summarised
    assert warned[0][1]["reason"] == "not_an_image" and warned[0][1]["note"]


def test_success_is_counted_but_not_alerted(monkeypatch, tmp_path):
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 3)).save(buf, "PNG")
    monkeypatch.setattr(
        IM, "fetch_image_bytes_with_reason", lambda u: (buf.getvalue(), "png", "ok")
    )
    tally: Counter = Counter()
    out = IM._download_image("https://e.org/a.png", "i", tmp_path, tally=tally)
    assert out[0] and tally == Counter(attempts=1)
    assert obs.counted_warning_totals("images", "fetch_failed") == {}


def test_high_failure_rate_alerts(monkeypatch):
    errors = []
    monkeypatch.setattr(obs, "observe_error", lambda *a, **k: errors.append((a, k)))
    tally = Counter(attempts=6, failed=4)
    tally["reason:fetch_error"] = 4
    assert IM.report_fetch_failure_rate("BookX", "chapter1", tally) is True
    (scope, event), fields = errors[0][0][:2], errors[0][1]
    assert (scope, event) == ("images", "fetch_failure_rate")
    assert fields["reasons"] == {"fetch_error": 4} and fields["note"]


@pytest.mark.parametrize(
    "tally", [Counter(attempts=4, failed=4), Counter(attempts=10, failed=5), Counter()]
)
def test_low_volume_or_low_rate_does_not_alert(monkeypatch, tally):
    errors = []
    monkeypatch.setattr(obs, "observe_error", lambda *a, **k: errors.append(1))
    assert IM.report_fetch_failure_rate("B", "c", tally) is False and not errors


def test_extract_images_end_to_end_stamps_licence_and_capture(monkeypatch, tmp_path):
    import json

    out = tmp_path / "output"
    (out / "content").mkdir(parents=True)
    parsed = {
        "book": "BookX",
        "license": "in_copyright",
        "copyright_date": "1951",
        "images": [{"url": "https://e.org/a.png", "alt_text": "a photo of troops"}],
    }
    (out / "content" / "chapter1-parsed.json").write_text(json.dumps(parsed))
    monkeypatch.setattr(
        IM,
        "_download_image",
        lambda *a, **k: ("images/files/x.png", "png", 4, 3, "image/png"),
    )
    monkeypatch.setattr(IM, "_load_event_data", lambda p: None)
    n = IM.extract_images(out, out / "places", out / "dates")
    assert n == 1
    files = [f for f in (out / "images").glob("*.json") if f.name != "index.json"]
    rec = json.loads(files[0].read_text())
    assert rec["license"] == "unknown" and rec["copyright_date"] is None  # third party
    assert rec["url_capture_date"].endswith("Z")

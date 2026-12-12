"""P7: a unit patch is vision-verified on the bytes that are stored (downloaded once) and carries
the web_photos provenance set + a fetch event."""

import base64
import io
from unittest.mock import MagicMock

import pytest
from PIL import Image

from src.enrichment import unit_patch as up
from src.grok_client import BatchModeCollecting
from src.schemas.groups_output import GROUPS_OUTPUT_SCHEMA


def _png(size=(20, 10)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 10, 10)).save(buf, "PNG")
    return buf.getvalue()


def _client(answer=None):
    c = MagicMock()
    c.extract_json_with_image_base64.return_value = (
        {"is_patch": True} if answer is None else answer
    )
    c.vision_base64_request_id.return_value = "abcd1234abcd1234"
    c._get_model.return_value = "grok-vision-x"
    return c


def test_vision_sees_the_downloaded_bytes_and_url_is_fetched_once(monkeypatch):
    data = _png()
    downloads = []
    monkeypatch.setattr(up, "_safe_url", lambda u: u)
    monkeypatch.setattr(up, "_download", lambda u: downloads.append(u) or data)
    c = _client()
    got = up._evaluate_patch_candidate(
        {"url": "https://e.org/p.png", "title": "t", "page_url": "https://e.org/pg"},
        "1st ID",
        "US",
        c,
        set(),
    )
    assert downloads == ["https://e.org/p.png"]
    c.extract_json_with_image.assert_not_called()  # never by URL
    sent = c.extract_json_with_image_base64.call_args.kwargs["image_base64"]
    assert Image.open(io.BytesIO(base64.b64decode(sent))).size == (20, 10)
    assert got["data"] == data and got["page_url"] == "https://e.org/pg"
    assert got["vision"]["model"] == "grok-vision-x"
    assert got["vision"]["request_id"] == "abcd1234abcd1234"
    assert got["vision"]["checked_at"]
    assert got["fetched_at"]


def test_no_vision_call_for_bytes_that_are_not_an_image(monkeypatch):
    monkeypatch.setattr(up, "_safe_url", lambda u: u)
    monkeypatch.setattr(up, "_download", lambda u: b"<html>not an image</html>")
    c = _client()
    assert (
        up._evaluate_patch_candidate({"url": "https://e.org/x"}, "u", "US", c, set())
        is None
    )
    c.extract_json_with_image_base64.assert_not_called()


def test_vision_no_rejects_and_error_is_not_a_yes(monkeypatch):
    data = _png()
    assert up._vision_is_patch(data, "u", "US", _client({"is_patch": False})) is None
    bad = _client()
    bad.extract_json_with_image_base64.side_effect = RuntimeError("down")
    alerts = []
    monkeypatch.setattr(up, "observe_warn_counted", lambda *a, **k: alerts.append(k))
    assert up._vision_is_patch(data, "u", "US", bad) is None
    assert alerts and alerts[0]["note"]


def test_batch_collecting_propagates():
    c = _client()
    c.extract_json_with_image_base64.side_effect = BatchModeCollecting("k")
    with pytest.raises(BatchModeCollecting):
        up._vision_is_patch(_png(), "u", "US", c)


def test_stored_patch_has_provenance_set_and_validates_against_schema(
    monkeypatch, tmp_path
):
    data = _png()
    monkeypatch.setattr(up, "_safe_url", lambda u: u)
    monkeypatch.setattr(up, "_download", lambda u: data)
    events = []
    from src.utils import fetch_provenance as fp

    monkeypatch.setattr(
        fp, "record_fetch_event", lambda **k: events.append(k) or "01EVENT"
    )
    patch = up.acquire_unit_patch(
        [
            {
                "url": "https://e.org/p.png",
                "title": "cap",
                "page_url": "https://e.org/pg",
            }
        ],
        group_id="01GROUP",
        unit_name="1st ID",
        nationality="US",
        grok_client=_client(),
        output_root=tmp_path,
    )
    assert patch["source_page_url"] == "https://e.org/pg"
    assert patch["copyright_status"] == "assumed_public_domain"
    assert patch["vision_model"] == "grok-vision-x"
    assert patch["vision_request_id"] == "abcd1234abcd1234"
    assert patch["fetched_at"] and patch["vision_checked_at"] >= patch["fetched_at"]
    assert patch["fetch_event_id"] == "01EVENT"
    assert patch["vision_verified"] is True and patch["sha256"]
    (ev,) = events
    assert ev["provider"] == "unit-patch" and ev["endpoint"] == "https://e.org/p.png"
    assert (
        ev["queried_at"] == patch["fetched_at"]
        and patch["sha256"] in ev["result_summary"]
    )
    # the schema accepts every stored field
    props = GROUPS_OUTPUT_SCHEMA["properties"]["unit_patch"]["properties"]
    assert set(patch) <= set(props)


def test_call_site_passes_the_page_url(monkeypatch):
    from src.enrichment import openserp_enrichment as oe

    seen = {}
    monkeypatch.setattr(
        oe,
        "_search_openserp_images",
        lambda q, u: [
            {"url": "https://e.org/p.png", "title": "t", "page_url": "https://e.org/pg"}
        ],
    )
    monkeypatch.setattr(
        up, "acquire_unit_patch", lambda cands, **k: seen.setdefault("c", cands)
    )
    oe._acquire_group_unit_patch("1st ID", "US", "01G", "http://x", object(), None)
    assert seen["c"][0]["page_url"] == "https://e.org/pg"


def test_vision_checked_at_is_the_vision_call_time_and_input_is_marked(
    monkeypatch, tmp_path
):
    data = _png()
    clock = iter(["T-download", "T-vision"])
    monkeypatch.setattr(up, "utc_now_iso", lambda: next(clock))
    monkeypatch.setattr(up, "_safe_url", lambda u: u)
    monkeypatch.setattr(up, "_download", lambda u: data)
    from src.utils import fetch_provenance as fp

    monkeypatch.setattr(fp, "record_fetch_event", lambda **k: "01E")
    patch = up.acquire_unit_patch(
        [{"url": "https://e.org/p.png"}],
        group_id="01G",
        unit_name="u",
        nationality="US",
        grok_client=_client(),
        output_root=tmp_path,
    )
    assert patch["fetched_at"] == "T-download"
    assert patch["vision_checked_at"] == "T-vision"
    assert patch["vision_input"] == "prepared_from_stored"
    props = GROUPS_OUTPUT_SCHEMA["properties"]["unit_patch"]["properties"]
    assert set(patch) <= set(props)


def test_candidates_downloaded_are_bounded(monkeypatch):
    downloads = []
    monkeypatch.setattr(up, "_safe_url", lambda u: u)
    monkeypatch.setattr(up, "_download", lambda u: downloads.append(u) or None)
    cands = [{"url": f"https://e.org/{i}.png"} for i in range(up._MAX_CANDIDATES + 5)]
    assert up._select_best_patch(cands, "u", "US", _client()) is None
    assert len(downloads) == up._MAX_CANDIDATES


def test_fetch_event_endpoint_is_redacted(monkeypatch):
    from src.utils import fetch_provenance as fp

    events = []
    monkeypatch.setattr(fp, "record_fetch_event", lambda **k: events.append(k) or "x")
    up._record_fetch(
        {
            "url": "https://e.org/p.png?token=SECRET123",
            "page_url": None,
            "width": 1,
            "height": 1,
            "fetched_at": "t",
        },
        "01G",
        "abc",
    )
    assert "SECRET123" not in events[0]["endpoint"]


@pytest.mark.parametrize(
    "page,ok",
    [
        ("javascript:alert(1)", False),
        ("file:///etc/passwd", False),
        ("data:text/html,x", False),
        (None, False),
        ("https://e.org/pg?utm_source=x", True),
    ],
)
def test_page_url_only_http_and_cleaned(page, ok):
    got = up._clean_page_url(page)
    assert (got is not None) is ok
    if ok:
        assert "utm_source" not in got


def test_download_closes_response_on_every_path(monkeypatch):
    import src.utils.url_hygiene as uh

    monkeypatch.setattr(uh, "resolved_host_is_safe", lambda h: ["1.2.3.4"])
    for status, chunks in (
        (404, []),
        (200, [b"x" * 10]),
        (200, [b"x" * (up._MAX_BYTES + 1)]),
    ):
        resp = MagicMock(status_code=status)
        resp.iter_content.return_value = iter(chunks)
        monkeypatch.setattr(uh, "_pinned_get", lambda *a, _r=resp, **k: _r)
        up._download("https://e.org/p.png?token=SECRET")
        resp.close.assert_called_once()
    boom = MagicMock(status_code=200)
    boom.iter_content.side_effect = OSError("reset")
    monkeypatch.setattr(uh, "_pinned_get", lambda *a, **k: boom)
    assert up._download("https://e.org/p.png") is None
    boom.close.assert_called_once()


def test_download_log_redacts_url(monkeypatch, caplog):
    import logging

    import src.utils.url_hygiene as uh

    monkeypatch.setattr(uh, "resolved_host_is_safe", lambda h: ["1.2.3.4"])
    monkeypatch.setattr(uh, "_pinned_get", lambda *a, **k: MagicMock(status_code=500))
    with caplog.at_level(logging.DEBUG, logger=up.logger.name):
        up._download("https://e.org/p.png?token=SECRET123")
    assert "SECRET123" not in caplog.text

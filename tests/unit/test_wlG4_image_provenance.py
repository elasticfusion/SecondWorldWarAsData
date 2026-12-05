"""WL G4: image licence/provenance fixes (wikipedia common, source_section_media, equipment_images)."""

from unittest.mock import patch

from src.enrichment import _wikipedia_common as wc
from src.enrichment import equipment_images as ei
from src.extraction import source_section_media as ssm
from src.utils.search_cache import TRANSIENT

PAGE = {
    "title": "Tiger I",
    "extract": "A tank",
    "original": {"source": "https://upload.wikimedia.org/x/Tiger.jpg?utm_source=a"},
}


def test_unresolved_license_omits_image_keeps_article():
    got = wc.page_result(PAGE, "Tiger I", lambda f: None)
    assert got is not TRANSIENT
    assert got["extract"] == "A tank" and got["wikipedia_url"].endswith("/Tiger_I")
    assert got["image"] == "" and got[wc.IMAGE_PENDING] is True
    rec = {}
    wc.add_wikipedia_image(rec, got)
    assert "images" not in rec  # no image, and never a licence "unknown" entry


def test_pending_image_article_not_cached_but_returned(monkeypatch):
    kept = []
    monkeypatch.setattr(wc, "_cached_article", lambda s, t: None)
    monkeypatch.setattr(wc, "_remember_article", lambda *a: kept.append(a))
    data = {"query": {"pages": {"1": PAGE}}}
    with patch(
        "src.utils.wikimedia_client.wikimedia_json_or_transient", return_value=data
    ):
        out = wc.lookup_wikipedia_page(
            "Tiger I",
            subject="equipment",
            accept_page=lambda p, t: wc.page_result(p, t, lambda f: None),
        )
    assert out["extract"] == "A tank" and wc.IMAGE_PENDING not in out
    assert not kept


def test_resolved_article_is_cached(monkeypatch):
    kept = []
    monkeypatch.setattr(wc, "_cached_article", lambda s, t: None)
    monkeypatch.setattr(wc, "_remember_article", lambda *a: kept.append(a))
    data = {"query": {"pages": {"1": PAGE}}}
    with patch(
        "src.utils.wikimedia_client.wikimedia_json_or_transient", return_value=data
    ):
        wc.lookup_wikipedia_page(
            "Tiger I",
            subject="equipment",
            accept_page=lambda p, t: wc.page_result(p, t, lambda f: "CC0"),
        )
    assert len(kept) == 1


def test_commons_meta_unescaped_capped_and_scrubbed():
    ii = {
        "url": "u",
        "extmetadata": {
            "Artist": {"value": '<a href="x">Smith &amp; Sons</a>\x00\u202e'},
            "Credit": {"value": "<" * 100000},
            "LicenseShortName": {"value": "CC BY 4.0"},
        },
    }
    rec = ssm._commons_record(ii)
    assert rec["attribution"] == "Smith & Sons"
    assert rec["license"] == "CC BY 4.0"
    assert rec["credit"] is None or len(rec["credit"]) <= 2048


def test_resolved_license_has_retrieved_and_url():
    got = wc.page_result(PAGE, "Tiger I", lambda f: "CC BY-SA 4.0")
    assert got["license"] == "CC BY-SA 4.0"
    assert got["retrieved"]
    assert got["wikipedia_url"].endswith("/Tiger_I")


def test_no_image_needs_no_license_lookup():
    got = wc.page_result({"title": "T", "extract": "x"}, "T", lambda f: None)
    assert got["license"] == "unknown" and got["image"] == ""


def test_transient_result_never_kept(monkeypatch):
    kept = []
    monkeypatch.setattr(wc, "_cached_article", lambda s, t: None)
    monkeypatch.setattr(wc, "_remember_article", lambda *a: kept.append(a))
    data = {"query": {"pages": {"1": PAGE}}}
    with patch(
        "src.utils.wikimedia_client.wikimedia_json_or_transient", return_value=data
    ):
        out = wc.lookup_wikipedia_page(
            "Tiger I", subject="equipment", accept_page=lambda p, t: TRANSIENT
        )
    assert out is TRANSIENT and not kept


def test_add_image_records_provenance():
    rec = {}
    wc.add_wikipedia_image(
        rec,
        {
            "image": "u",
            "license": "PD",
            "wikipedia_url": "https://en.wikipedia.org/wiki/X",
            "retrieved": "2026-01-02",
        },
    )
    img = rec["images"][0]
    assert img["source_page_url"] == "https://en.wikipedia.org/wiki/X"
    assert img["candidate_added_at"] == "2026-01-02"
    assert img["candidate_source"] == "wikipedia"


def test_add_image_old_cached_result_has_no_invented_date():
    rec = {}
    wc.add_wikipedia_image(rec, {"image": "u", "wikipedia_url": "w"})
    assert "candidate_added_at" not in rec["images"][0]


def _commons_resp(status, body=None):
    class R:
        status_code = status

        def json(self):
            return body or {}

    return R()


def test_commons_non_200_is_unresolved_and_alerted():
    with (
        patch(
            "src.utils.wikimedia_client.wikimedia_get", return_value=_commons_resp(503)
        ),
        patch("src.utils.observe.observe_warn_counted") as warn,
    ):
        assert wc.fetch_commons_license("a.jpg") is None
    assert warn.call_args.args[:2] == ("wikipedia", "license_unresolved")


def test_commons_no_such_file_is_genuine_unknown():
    body = {"query": {"pages": {"-1": {"missing": ""}}}}
    with patch(
        "src.utils.wikimedia_client.wikimedia_get",
        return_value=_commons_resp(200, body),
    ):
        assert wc.fetch_commons_license("a.jpg") == "unknown"


def test_commons_transient_is_unresolved():
    with patch("src.utils.wikimedia_client.wikimedia_get", return_value=TRANSIENT):
        assert wc.fetch_commons_license("a.jpg") is None


def test_map_hints_are_whole_words():
    assert ssm._classify("File:Airplane_over_field.jpg") == "photo"
    assert ssm._classify("File:Frontline_troops.jpg") == "photo"
    assert ssm._classify("File:Planet_view.jpg") == "photo"
    assert ssm._classify("File:Operation_Market_Garden_map.png") == "map"
    assert ssm._classify("File:Western_Front_1944.png") == "map"
    assert ssm._classify("File:Carte_de_Normandie.svg") == "map"
    assert ssm._classify("File:Karte_Ardennen.jpg") == "map"


def test_commons_credit_fields_stored():
    ii = {
        "url": "https://upload.wikimedia.org/a.jpg",
        "descriptionurl": "https://commons.wikimedia.org/wiki/File:a.jpg",
        "extmetadata": {
            "LicenseShortName": {"value": "CC BY 4.0"},
            "Artist": {"value": '<a href="x">Jane Doe</a>'},
            "Credit": {"value": "<b>Own work</b>"},
        },
    }
    resolved = ssm._commons_record(ii)
    rec = ssm._build_image_record(
        source_section_id=None,
        event_id=None,
        file_title="File:a.jpg",
        kind="photo",
        resolved=resolved,
        local_copy=None,
    )
    assert rec["creditText"] == "Own work"
    assert rec["copyrightHolder"] == "Jane Doe"
    assert rec["acquireLicensePage"] == "https://commons.wikimedia.org/wiki/File:a.jpg"
    assert rec["license"] == "CC BY 4.0"
    assert rec.get("description") is None


def test_generic_strip_logs_and_alerts_for_verified(caplog):
    rec = {
        "EquipmentID": "E1",
        "images": [
            {"url": "http://a", "vision_check": "verified"},
            {"url": "http://b", "vision_check": "pending"},
        ],
    }
    with (
        patch("src.utils.observe.observe_warn_counted") as warn,
        caplog.at_level("INFO", logger=ei.logger.name),
    ):
        assert ei._strip_enrichment(rec) is True
    assert "images" not in rec
    assert (
        "E1" in caplog.text and "http://a" in caplog.text and "http://b" in caplog.text
    )
    f = warn.call_args.kwargs
    assert f["equipment_id"] == "E1" and f["dropped_urls"] == ["http://a"]


def test_generic_strip_without_verified_images_no_alert():
    rec = {"EquipmentID": "E1", "images": [{"url": "u", "vision_check": "pending"}]}
    with patch("src.utils.observe.observe_warn_counted") as warn:
        ei._strip_enrichment(rec)
    warn.assert_not_called()

"""Tests for validate_supplemental_urls.py."""

# pylint: disable=missing-function-docstring

from unittest.mock import Mock, patch

from src.extraction.validate_supplemental_urls import (
    validate_material_urls,
    validate_url,
)


class TestValidateUrl:
    @patch("src.utils.url_hygiene.safe_get")
    def test_valid_url(self, mock_get):
        mock_get.return_value = Mock(status_code=200)
        status, error = validate_url("http://example.com")
        assert status == "validated"
        assert error is None

    @patch("src.utils.url_hygiene.safe_get")
    def test_broken_url(self, mock_get):
        mock_get.return_value = Mock(status_code=404)
        status, error = validate_url("http://example.com/missing")
        assert status == "broken"
        assert "404" in error

    @patch("src.utils.url_hygiene.safe_get")
    def test_timeout(self, mock_get):
        # safe_get swallows network errors (incl. timeout) and returns None (fail-closed);
        # validate_url maps an unreachable/blocked URL to "invalid".
        mock_get.return_value = None
        status, error = validate_url("http://slow.example.com")
        assert status == "invalid"

    @patch("src.utils.url_hygiene.safe_get")
    def test_connection_error(self, mock_get):
        mock_get.return_value = None
        status, error = validate_url("http://down.example.com")
        assert status == "invalid"


class TestValidateMaterialUrls:
    @patch("src.extraction.validate_supplemental_urls.validate_url")
    def test_all_valid(self, mock_validate):
        mock_validate.return_value = ("validated", None)
        material = {"resource_urls": ["http://a.com", "http://b.com"]}
        validate_material_urls(material)
        assert material["url_validation_status"] == "validated"
        assert "url_validation_date" in material

    @patch("src.extraction.validate_supplemental_urls.validate_url")
    def test_partial(self, mock_validate):
        mock_validate.side_effect = [("validated", None), ("broken", "404")]
        material = {"resource_urls": ["http://a.com", "http://b.com"]}
        validate_material_urls(material)
        assert material["url_validation_status"] == "partial"

    @patch("src.extraction.validate_supplemental_urls.validate_url")
    def test_all_broken(self, mock_validate):
        mock_validate.return_value = ("broken", "404")
        material = {"resource_urls": ["http://a.com"]}
        validate_material_urls(material)
        assert material["url_validation_status"] == "broken"

    def test_no_urls(self):
        material = {"resource_urls": []}
        validate_material_urls(material)
        assert material["url_validation_status"] == "no_urls"

    def test_missing_urls_key(self):
        material = {}
        validate_material_urls(material)
        assert material["url_validation_status"] == "no_urls"


def test_stored_validation_timestamps_are_utc(monkeypatch):
    import re

    from src.utils import clock, validation_reports

    monkeypatch.setattr(clock, "utc_now_iso", lambda: "2026-01-02T03:04:05+00:00")
    monkeypatch.setattr(validation_reports, "utc_now_iso", clock.utc_now_iso)
    report = validation_reports.generate_validation_report(
        {"total": 0, "valid": 0, "invalid": 0, "errors": [], "warnings": []},
        "s",
        __import__("pathlib").Path("."),
    )
    assert "2026-01-02T03:04:05+00:00" in report
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", clock.utc_today_iso())

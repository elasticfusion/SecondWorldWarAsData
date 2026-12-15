from src.enrichment import acquisition_fetchers as af
from src.enrichment import document_link as dl
from src.enrichment.exact_download import file_url
from src.extraction.supplemental_search import _append_gutenberg_candidate


def test_nara_constants():
    assert af.NARA_SEARCH_URL == "https://catalog.archives.gov/api/v2/records/search"
    assert (
        af.nara_record_url("123") == "https://catalog.archives.gov/api/v2/records/123"
    )
    assert af.nara_headers("k") == {"x-api-key": "k", "Accept": "application/json"}


def test_gutenberg_helpers():
    assert dl.gutenberg_ebook_url(12) == "https://www.gutenberg.org/ebooks/12"
    assert dl.gutenberg_epub_url(12).endswith("/ebooks/12.epub3.images")
    assert (
        dl.gutenberg_ebook_id("https://www.gutenberg.org/ebooks/12345678") == "12345678"
    )
    assert dl.gutenberg_ebook_id("https://www.gutenberg.org/ebooks/12/") == ""
    assert dl.gutenberg_ebook_id("https://evil.org/ebooks/12") == ""
    assert dl.is_gutenberg_id(5) and not dl.is_gutenberg_id(True)
    assert not dl.is_gutenberg_id("12a") and not dl.is_gutenberg_id(None)


def test_exact_download_file_url():
    f = {"source": "gutenberg", "url": "https://www.gutenberg.org/ebooks/77"}
    assert file_url(f) == ("https://www.gutenberg.org/ebooks/77.epub3.images", "epub")
    f["url"] = "https://www.gutenberg.org/ebooks/x"
    assert file_url(f) == ("", "")


def test_supplemental_candidate():
    out: list = []
    _append_gutenberg_candidate({"id": 77, "title": "T", "authors": []}, out)
    _append_gutenberg_candidate({"id": "bad"}, out)
    assert [o["url"] for o in out] == ["https://www.gutenberg.org/ebooks/77"]


def test_gutenberg_one_width_everywhere():
    url = "https://www.gutenberg.org/ebooks/1234567"  # 7 digits
    assert dl._GUTENBERG_EBOOK.fullmatch(url)
    assert dl.gutenberg_ebook_id(url) == "1234567"
    assert dl.is_gutenberg_id("1234567")
    nine = "https://www.gutenberg.org/ebooks/123456789"
    assert not dl._GUTENBERG_EBOOK.fullmatch(nine)
    assert dl.gutenberg_ebook_id(nine) == "" and not dl.is_gutenberg_id("123456789")


class _Resp:
    def __init__(self, status, headers=None):
        self.status_code = status
        self.headers = headers or {"Content-Type": "application/json"}

    def json(self):
        return {}


def test_nara_record_requests_do_not_follow_redirects():
    from unittest.mock import patch

    calls = []

    def fake(*a, **kw):
        calls.append(kw)
        return _Resp(302)

    with (
        patch("src.utils.fetch_provenance.recorded_fetch", side_effect=fake),
        patch("src.utils.service_outage.failed") as failed,
        patch.object(af, "observe_warn_counted") as warn,
    ):
        assert af._fetch_nara_record("123", "k") is None
    assert len(calls) == 2 and all(c["allow_redirects"] is False for c in calls)
    failed.assert_called_once()  # outage (deferred), not "no scans"
    assert warn.call_args.args[:2] == ("acquisition", "nara_lookup_failed")


def test_nara_search_no_redirect_and_3xx_is_outage_not_not_found():
    from unittest.mock import patch

    from src.enrichment import bibliography_resolver as br

    with (
        patch(
            "src.utils.fetch_provenance.recorded_fetch", return_value=_Resp(301)
        ) as rf,
        patch.object(br, "get_session"),
        patch("src.utils.service_outage.failed") as failed,
        patch.object(br, "observe_warn_counted") as warn,
    ):
        out = br._execute_nara_query(
            "Some Query", "k", None, "verbatim", None, "Some Query"
        )
    assert out == (None, True)  # transient: never negative-cached
    assert rf.call_args.kwargs["allow_redirects"] is False
    assert failed.call_args.args[:2] == ("nara", "search")
    assert warn.call_args.args[:2] == ("nara", "redirect_refused")

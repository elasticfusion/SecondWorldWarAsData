from types import SimpleNamespace
from unittest.mock import patch

from src.enrichment import award_polite_source as aps
from src.enrichment import wayback
from src.enrichment.award_sources import (
    AwardCitation,
    _scan_source_results,
    canonical_award,
)


class _Resp:
    def __init__(self, chunks):
        self._chunks = chunks
        self.raw = None
        self._content = None

    def iter_content(self, n):
        yield from self._chunks


def test_canonical_award_aliases():
    assert canonical_award("DSC") == "Distinguished Service Cross"
    assert canonical_award("silver star") == "Silver Star"
    assert canonical_award("Silver Star (1st Oak Leaf Cluster)") == "Silver Star"
    assert canonical_award("") == ""


def test_scan_matches_alias_both_sides():
    c = AwardCitation.__new__(AwardCitation)
    fields = dict(verified=True, award="Distinguished Service Cross")
    for k, v in fields.items():
        object.__setattr__(c, k, v)
    m, rec = _scan_source_results(SimpleNamespace(), "s", [c], "DSC")
    assert m is c and rec["outcome"] == "match"
    m, rec = _scan_source_results(SimpleNamespace(), "s", [c], "Silver Star")
    assert m is None and rec["outcome"] == "no_match"


def test_polite_cap_over_cap_is_failure():
    with patch.object(aps, "_CAP_MAX_BYTES", 10):
        r = _Resp([b"x" * 8, b"y" * 8])
        assert aps._cap_body(r, "src", "http://e/x") is False
        ok = _Resp([b"abc"])
        assert aps._cap_body(ok, "src", "http://e/x") is True
        assert ok._content == b"abc"


def test_wayback_over_cap_returns_none():
    r = _Resp([b"x" * 8, b"y" * 8])
    r.status_code = 200
    r.close = lambda: None
    with (
        patch.object(wayback, "_MAX_BODY_BYTES", 10),
        patch.object(wayback, "_vet_url", return_value=("http://a/", "a", [])),
        patch.object(wayback, "_throttle"),
        patch("src.utils.url_hygiene._pinned_get", return_value=r),
    ):
        assert wayback._get_with_courtesy("http://a/", 5) is None


def test_block_markers_bounded_by_length():
    assert wayback.is_block_page("<html>Incident ID: 123</html>")
    long_page = "<p>real article</p>" * 12000 + " incident id "
    assert not wayback.is_block_page(long_page)
    assert wayback.is_block_page(long_page, 403)


def test_strong_marker_in_6kb_challenge_page_blocked():
    page = "<html><body><script>" + "var a=1;" * 750 + "cf-chl</script></body></html>"
    assert 6000 <= len(page) < 65536
    assert wayback.is_block_page(page)


def test_strong_marker_deep_in_long_article_not_blocked():
    article = (
        "<html><title>News</title><p>" + "word " * 40000 + "verifying you are human</p>"
    )
    assert len(article) > 190_000
    assert not wayback.is_block_page(article)


def test_strong_marker_in_title_of_long_page_blocked():
    page = "<html><title>verifying you are human</title>" + "x" * 100_000
    assert wayback.is_block_page(page)


def _cit(award):
    return AwardCitation("t", "s", "u", "2024-01-01", award=award, verified=True)


def test_first_silver_star_does_not_verify_second():
    c = _cit("Silver Star")
    m, _ = _scan_source_results(
        SimpleNamespace(), "s", [c], "Silver Star (1st Oak Leaf Cluster)"
    )
    assert m is c  # one side without a marker stays lenient
    c1 = _cit("Silver Star (1st Oak Leaf Cluster)")
    m, _ = _scan_source_results(
        SimpleNamespace(), "s", [c1], "Silver Star (2nd Oak Leaf Cluster)"
    )
    assert m is None
    m, _ = _scan_source_results(
        SimpleNamespace(), "s", [c1], "Silver Star (First Oak Leaf Cluster)"
    )
    assert m is c1
    d = _cit("Silver Star (1944)")
    m, _ = _scan_source_results(SimpleNamespace(), "s", [d], "Silver Star (1945)")
    assert m is None
    m, _ = _scan_source_results(
        SimpleNamespace(),
        "s",
        [_cit("Silver Star (Posthumously)")],
        "Silver Star (1945)",
    )
    assert m is not None

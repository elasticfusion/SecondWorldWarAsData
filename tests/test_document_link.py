"""D37-1 (D21 section 5a): the document behind a found page, without Grok."""

from types import SimpleNamespace
from unittest import mock

import pytest

from src.enrichment import document_link as dl


class _Backend:
    def __init__(self):
        self.store = {}

    def get(self, k):
        return self.store.get(k)

    def put(self, k, v, ttl_days=30):
        self.store[k] = v


@pytest.fixture(autouse=True)
def _budget():
    dl.reset_budget()
    yield
    dl.reset_budget()


@pytest.fixture
def cache(monkeypatch):
    backend = _Backend()
    monkeypatch.setattr("src.utils.search_cache._get_backend", lambda: backend)
    return backend


def _answer(
    ctype="application/pdf", code=200, outcome="ok", disposition="", size="1234"
):
    headers = {"Content-Type": ctype, "Content-Length": size}
    if disposition:
        headers["Content-Disposition"] = disposition
    return SimpleNamespace(headers=headers), None, outcome, code


@pytest.fixture
def web(monkeypatch):
    """url -> what the headers-only check answers; every check is recorded."""
    answers, asked = {}, []

    def follow(session, url, timeout, read_body=True):
        assert read_body is False  # a document is never downloaded to be checked
        asked.append(url)
        return answers.get(url, _answer("text/html"))

    monkeypatch.setattr("src.utils.url_fetch._follow_live", follow)
    return answers, asked


PAGE = "https://example.org/catalogue/item/42"
HTML = """<html><head>
<meta name="citation_pdf_url" content="https://example.org/files/report.pdf">
<link rel="alternate" type="application/epub+zip" href="/files/report.epub">
</head><body>
<a href="https://other.example.com/x.pdf">elsewhere</a>
<a href="/files/annex.PDF#page=2">annex</a>
<a href="javascript:alert(1)">bad</a>
<a href="http://localhost/secret.pdf">local</a>
<a href="/about">about</a>
</body></html>"""


def test_candidates_come_best_first_cleaned_and_once():
    got = [(u, how) for u, how, _ in dl.candidates(PAGE, HTML)]
    assert got == [
        ("https://example.org/files/report.pdf", "page_metadata"),
        ("https://example.org/files/report.epub", "page_metadata"),
        ("https://example.org/files/annex.PDF", "page_link"),
    ]  # another site's link, javascript:, localhost and non-documents are never checked


def test_a_pages_metadata_pointing_elsewhere_is_not_checked():
    html = '<meta name="citation_pdf_url" content="https://victim.example.net/a.pdf">'
    assert dl.candidates(PAGE, html) == []


def test_a_page_read_without_its_html_is_not_kept(web, cache):
    _, asked = web
    assert dl.find("https://example.org/landing", "") is None
    assert cache.store == {} and asked == []  # a later find brings the page


def test_a_document_url_is_its_own_document():
    url = "https://example.org/a/b.epub"
    assert dl.candidates(url, "") == [(url, "direct", None)]


def test_an_archive_org_item_gives_its_public_files(monkeypatch):
    meta = {
        "archive_org_access": "download",
        "pdf_url": "https://archive.org/download/abc/abc.pdf",
        "epub_url": "https://archive.org/download/abc/abc.epub",
        "archive_org_pages": "212",
    }
    monkeypatch.setattr(
        "src.extraction.supplemental_search.fetch_archive_org_metadata",
        lambda ident: meta if ident == "abc" else None,
    )
    got = dl.candidates("https://archive.org/details/abc", "")
    assert [(u, how, pages) for u, how, pages in got] == [
        ("https://archive.org/download/abc/abc.pdf", "archive_org_metadata", 212),
        ("https://archive.org/download/abc/abc.epub", "archive_org_metadata", 212),
    ]
    meta["archive_org_access"] = "borrow"  # the lending library: no public file
    own_link = '<a href="https://archive.org/download/abc/abc_encrypted.pdf">x</a>'
    assert dl.candidates("https://archive.org/details/abc", own_link) == []


def test_a_gutenberg_ebook_gives_its_epub():
    [(url, how, _)] = dl.candidates("https://www.gutenberg.org/ebooks/1400", "")
    assert url == "https://www.gutenberg.org/ebooks/1400.epub3.images"
    assert how == "gutenberg_ebook"


@pytest.mark.parametrize(
    "ctype,disposition,url,fmt",
    [
        ("application/pdf", "", "https://e.org/x", "pdf"),
        ("application/epub+zip; charset=binary", "", "https://e.org/x", "epub"),
        (
            "application/octet-stream",
            'attachment; filename="book.epub"',
            "https://e.org/d?id=1",
            "epub",
        ),
        ("application/octet-stream", "", "https://e.org/y.pdf", "pdf"),
        (
            "application/force-download",
            "attachment; filename=b.pdf ",
            "https://e.org/d",
            "pdf",
        ),
        ("", "", "https://e.org/y.pdf", "pdf"),
        ("text/html", "", "https://e.org/y.pdf", None),  # a page posing as a .pdf
        ("image/jpeg", "", "https://e.org/y.pdf", None),
    ],
)
def test_the_check_reads_the_headers(web, ctype, disposition, url, fmt):
    answers, _ = web
    answers[url] = _answer(ctype, disposition=disposition)
    doc = dl.check(url)
    assert (doc or {}).get("format") == fmt
    if doc:
        assert doc["bytes"] == 1234 and doc["url"] == url


def test_a_gone_document_is_no_document_and_a_down_host_is_unchecked(web):
    answers, _ = web
    answers["https://e.org/gone.pdf"] = _answer(outcome="gone", code=404)
    assert dl.check("https://e.org/gone.pdf") is None
    answers["https://e.org/down.pdf"] = _answer(outcome="rate_limited", code=503)
    with pytest.raises(dl._Unchecked):
        dl.check("https://e.org/down.pdf")
    for code in (204, 301, 401, 403, 408, 429, 451, 500, 502):  # not an answer about it
        answers["https://e.org/err.pdf"] = _answer(code=code)
        with pytest.raises(dl._Unchecked):
            dl.check("https://e.org/err.pdf")


def test_a_large_documents_size_is_kept_and_a_redirect_is_noted(web):
    answers, _ = web
    headers = {"Content-Type": "application/pdf", "Content-Length": "52428800"}
    answers["https://e.org/big.pdf"] = (
        SimpleNamespace(headers=headers),
        "https://mirror.e.org/big.pdf",
        "ok",
        200,
    )
    doc = dl.check("https://e.org/big.pdf")
    assert doc["bytes"] == 52_428_800 and doc["url"] == "https://e.org/big.pdf"
    assert doc["resolved_url"] == "https://mirror.e.org/big.pdf"
    assert dl.urls_of(doc) == {"https://e.org/big.pdf", "https://mirror.e.org/big.pdf"}


def test_find_takes_the_first_reachable_document_and_keeps_the_answer(web, cache):
    answers, asked = web
    answers["https://example.org/files/report.pdf"] = _answer(outcome="gone", code=404)
    answers["https://example.org/files/report.epub"] = _answer("application/epub+zip")
    doc = dl.find(PAGE, HTML)
    assert doc["url"] == "https://example.org/files/report.epub"
    assert doc["same_site"] is True
    assert (doc["format"], doc["found_by"], doc["found_on"]) == (
        "epub",
        "page_metadata",
        PAGE,
    )
    assert doc["checked_at"]
    n = len(asked)
    html = mock.Mock(side_effect=AssertionError("not read again"))
    assert dl.find(PAGE, html) == doc  # kept: no page read, no request
    assert len(asked) == n


def test_a_page_without_a_document_is_kept_as_none(web, cache):
    _, asked = web
    assert dl.find("https://example.org/plain", "<p>no links</p>") is None
    assert dl.find("https://example.org/plain", "<a href='/x.pdf'>x</a>") is None
    assert asked == []  # nothing to check, and the empty answer is kept


def test_a_down_host_is_not_kept_and_is_checked_again(web, cache):
    answers, asked = web
    url = "https://www.gutenberg.org/ebooks/7"
    epub = "https://www.gutenberg.org/ebooks/7.epub3.images"
    answers[epub] = _answer(
        outcome="rate_limited", code=503
    )  # Gutenberg down, 2026-11-29
    assert dl.find(url) is None
    answers[epub] = _answer("application/epub+zip")
    assert dl.find(url)["url"] == epub
    assert asked == [epub, epub]


def test_at_most_three_checks_a_page_and_a_budget_a_run(web, cache, monkeypatch):
    _, asked = web
    html = "".join(f'<a href="/d{i}.pdf">d</a>' for i in range(10))
    assert dl.find("https://example.org/list", html) is None
    assert len(asked) == dl._MAX_CHECKS
    monkeypatch.setattr(dl, "MAX_CHECKS_PER_RUN", len(asked))
    assert dl.find("https://example.org/list2", html) is None  # budget spent: not kept
    assert len(asked) == dl._MAX_CHECKS
    dl.reset_budget()
    assert dl.find("https://example.org/list2", html) is None
    assert len(asked) == 2 * dl._MAX_CHECKS


def test_a_spent_budget_is_said_once(web, cache, monkeypatch, caplog):
    monkeypatch.setattr(dl, "MAX_CHECKS_PER_RUN", 0)
    for i in range(3):
        dl.find(f"https://example.org/p{i}", '<a href="/d.pdf">d</a>')
    assert caplog.text.count("OBSERV document_link.budget_spent") == 1


def test_find_never_raises(monkeypatch, cache, caplog):
    monkeypatch.setattr(dl, "_resolve", mock.Mock(side_effect=RuntimeError("x")))
    assert dl.find(PAGE, HTML) is None
    assert "OBSERV document_link.failed" in caplog.text


# ---------------- on the finds ----------------


def test_an_openserp_find_carries_its_document(monkeypatch):
    import src.enrichment.openserp_enrichment as oe

    doc = {"url": "https://e.org/a.pdf", "format": "pdf"}
    monkeypatch.setattr(dl, "find", lambda url, html: doc)
    result = oe._with_document({"url": "https://e.org/page", "title": "t"}, "<html/>")
    assert result["document"] == doc
    assert oe._find_params(result, None)["document"] == doc
    monkeypatch.setattr(dl, "find", lambda url, html: None)
    assert "document" not in oe._with_document({"url": "https://e.org/p"}, "")


def test_a_followed_link_that_is_the_pages_document_is_not_followed(monkeypatch):
    import src.enrichment.openserp_enrichment as oe
    from src.enrichment import followed_links

    seen = {}

    def follow(url, html, *, context, grok_client, handle, skip):
        seen["skip"] = skip
        return {}

    monkeypatch.setattr(followed_links, "follow", follow)
    monkeypatch.setattr(followed_links, "kept_html", lambda url: "")
    monkeypatch.setattr(oe.find_queue, "queued_state", lambda *a: oe.fp.NOT_RECORDED)
    doc = {"url": "https://e.org/a.pdf", "resolved_url": "https://cdn.e.org/a.pdf"}
    oe._follow_links("https://e.org/p", "t", "c", object(), object(), None, doc)
    assert seen["skip"]("https://e.org/a.pdf") and seen["skip"](
        "https://cdn.e.org/a.pdf"
    )
    assert not seen["skip"]("https://e.org/b")


def test_a_bibliography_find_carries_its_document_but_a_nara_find_does_not(monkeypatch):
    from src.enrichment import bibliography_resolver as br

    doc = {"url": "https://e.org/a.pdf", "format": "pdf"}
    monkeypatch.setattr(dl, "find", lambda url, html: doc)
    assert br._find_details("https://e.org/p", "openserp_archive", {}, {}) == {
        "document": doc
    }
    assert (
        br._find_details("https://catalog.archives.gov/id/1", "nara_catalog", {}, {})
        is None
    )
    got = br._find_details(
        "https://e.org/q", "gutenberg", {"https://e.org/q": "https://e.org/p"}, {}
    )
    assert got == {"followed_from": "https://e.org/p", "document": doc}


def test_the_document_sits_beside_the_bibliography_finds_metadata(monkeypatch):
    from src.enrichment import bibliography_finds as bf

    sent = {}
    monkeypatch.setattr(bf, "_provider_for", lambda s, u: "openserp-find")
    monkeypatch.setattr(bf, "_earlier", lambda *a: None)
    monkeypatch.setattr(
        bf.find_queue,
        "enqueue_find",
        lambda **kw: sent.update(kw) or bf.find_queue.ENQUEUED,
    )
    origin = SimpleNamespace(entity_id="01HX7YZABCDEFGHJKMNPQRSTVW", query="q")
    details = {"archive_org_title": "T", "document": {"url": "https://e.org/a.pdf"}}
    bf._queue_one(
        {}, origin, "https://e.org/p", "openserp", None, {}, details, [], bf.Queued()
    )
    assert sent["params"]["document"] == {"url": "https://e.org/a.pdf"}
    assert sent["params"]["source_metadata"] == {"archive_org_title": "T"}
    assert "document" in details  # the caller's details are not changed


def test_the_reviewer_sees_the_document_link():
    from lambda_handlers import urlreview_ui_handler as ui

    doc = {
        "url": "https://e.org/a.pdf",
        "format": "pdf",
        "bytes": 2048,
        "pages": 12,
        "found_by": "page_link",
        "same_site": False,
    }
    find = {"request_params": {"document": doc}}
    assert ui._document_view(find)["document"] == {**doc, "host": "e.org"}
    doc["resolved_url"] = (
        "https://ia800.us.archive.org/a.pdf"  # where the file really is
    )
    doc["bytes"], doc["pages"] = True, 10**9  # not counts
    view = ui._document_view(find)["document"]
    assert view["host"] == "ia800.us.archive.org"
    assert view["bytes"] is None and view["pages"] is None
    doc.pop("resolved_url")
    find["request_params"]["document"]["url"] = "javascript:alert(1)"
    assert ui._document_view(find) == {}
    assert ui._document_view({"request_params": {}}) == {}

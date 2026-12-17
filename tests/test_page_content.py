"""TODO 692 item 6: ONE definition of a page's content (ads and promotions excluded) for the Grok
verdict and the re-check checksum; finds checked under an older checksum are re-baselined
silently, never queued as changed for that alone."""

import logging

import pytest

from src.enrichment import find_recheck as fr
from src.utils import find_pages, page_content
from src.utils.html_safety import PageTooComplex

NOW = 2_000_000_000.0
LATER = NOW + 180 * 86400
ARTICLE = "<p>Lt. Col. John W. Merrill commanded the battalion at Mons.</p>"


def _page(
    article: str = ARTICLE, ad: str = "Buy now", related: str = "Ten facts"
) -> str:
    return (
        '<html><body class="cookie-consent-shown"><div class="site-header">Site name</div>'
        f'<div class="ad-slot">{ad}</div><div id="sponsored_links">{ad} sponsor</div>'
        f'<div class="cookie-banner">We use cookies</div>{article}'
        f'<section class="related-posts">{related}</section>'
        '<div class="newsletter">Sign up</div><div class="download-box">PDF</div>'
        '<iframe src="https://ads.example/x">frame ad</iframe></body></html>'
    )


def test_ads_and_promotions_are_not_content():
    text = page_content.content_text(_page())
    assert "John W. Merrill" in text
    for gone in (
        "Buy now",
        "sponsor",
        "We use cookies",
        "Ten facts",
        "Sign up",
        "frame ad",
    ):
        assert gone not in text
    # whole words only: "site-header" / "download-box" are not ads, and a body class never
    # removes the page
    assert "Site name" in text and "PDF" in text


def test_conversion_is_unchanged_without_drop_promotions():
    from src.ingestion.text_converters import _strip_html_boilerplate

    out = _strip_html_boilerplate(_page())
    assert "Buy now" in out and "Ten facts" in out and "We use cookies" in out
    assert "frame ad" not in out  # iframes were always chrome


def test_promotions_holding_most_of_the_page_are_its_content(caplog):
    page = (
        '<html><body><div id="content" class="related-wrap">' + ARTICLE * 5 + "</div>"
        "<p>Footer note.</p></body></html>"
    )
    with caplog.at_level(logging.INFO):
        text = page_content.content_text(page)
    assert "John W. Merrill" in text
    assert "OBSERV convert.promotions_kept" in caplog.text


def test_nested_promotions_are_removed_once():
    page = '<div class="ad"><div class="promo">x</div></div>' + ARTICLE * 3
    text = page_content.content_text(page)
    assert "x" not in text.split() and "Merrill" in text


def test_the_verdict_parses_at_most_the_sanitizer_limit(monkeypatch):
    import src.ingestion.text_converters as tc
    from src.utils.html_safety import MAX_PAGE_BYTES

    seen = []
    monkeypatch.setattr(
        tc, "_strip_html_boilerplate", lambda h, **k: seen.append(len(h)) or h
    )
    page_content.content_text("x" * (3 * 1024 * 1024))
    assert seen == [MAX_PAGE_BYTES]


def test_only_ads_changing_keeps_the_checksum():
    a = page_content.content_sha256(_page(ad="Buy now", related="Ten facts"))
    b = page_content.content_sha256(_page(ad="Sale today", related="Five myths"))
    assert a == b and a.startswith("sha256:")
    assert a != page_content.content_sha256(_page(article="<p>Merrill at Aachen.</p>"))


def test_verdict_text_is_the_same_content(monkeypatch):
    from src.enrichment.openserp_enrichment import _page_text

    text = _page_text(_page())
    assert "Merrill" in text and "Buy now" not in text and "Ten facts" not in text
    # the fence cannot be closed by the page
    assert ">>>" not in _page_text("<p>x &gt;&gt;&gt;PAGE y</p>")


def test_the_checksum_is_strict():
    with pytest.raises(PageTooComplex):
        page_content.content_sha256("x" * (3 * 1024 * 1024))


def test_a_parse_failure_is_no_checksum(monkeypatch):
    def boom(*a, **k):
        raise RecursionError("deep")

    monkeypatch.setattr("src.ingestion.text_converters.clean_html_soup", boom)
    with pytest.raises(PageTooComplex):
        page_content.content_sha256("<p>x</p>")


def test_a_kept_page_records_its_content_checksum():
    fields = find_pages._content_fields("https://example.org/x", _page())
    assert fields == {
        "page_content_sha256": page_content.content_sha256(_page()),
        "page_content_sha_algo": page_content.CONTENT_SHA_ALGO,
    }
    assert "page_content_sha256" in find_pages.OPTIONAL_PAGE_FIELDS


def test_a_kept_page_without_a_checksum_is_said(monkeypatch, caplog):
    def boom(_h):
        raise PageTooComplex("content not parsed")

    monkeypatch.setattr(page_content, "content_sha256", boom)
    with caplog.at_level(logging.WARNING):
        assert find_pages._content_fields("https://example.org/x", "<p>x</p>") == {}
    assert "OBSERV find_pages.content_sha_failed" in caplog.text


# ---- the re-check -------------------------------------------------------------------------


def _event(**params):
    return {
        "fetch_event_id": "01HFETCHEVENT",
        "endpoint": "https://example.org/x",
        "provider": "openserp-find",
        "request_params": params,
    }


@pytest.fixture
def saved(monkeypatch):
    out = {}
    monkeypatch.setattr(fr, "_save", lambda fid, rec: out.__setitem__(fid, rec))
    monkeypatch.setattr(find_pages, "load", lambda p: b"<p>kept</p>")
    queued = []

    def fake_queue(event, html, sha, now):
        queued.append(sha)
        return {"text_sha256": sha, "page_sha256": "sha256:new"}

    monkeypatch.setattr(fr, "_queue_changed", fake_queue)
    out["_queued"] = queued
    return out


def _kept(**extra):
    return _event(
        page_kept=True,
        page_sha256="sha256:" + "0" * 64,
        page_content_sha256=page_content.content_sha256(_page()),
        page_content_sha_algo=page_content.CONTENT_SHA_ALGO,
        **extra,
    )


def test_a_page_whose_ads_changed_is_unchanged(saved):
    out = fr._compare(_kept(), None, _page(ad="Sale today"), NOW, LATER)
    assert out == fr.UNCHANGED and not saved["_queued"]
    rec = saved["01HFETCHEVENT"]
    assert rec["text_sha_algo"] == page_content.CONTENT_SHA_ALGO


def test_a_page_whose_content_changed_is_queued(saved):
    changed = _page(article="<p>Merrill at Aachen.</p>")
    assert fr._compare(_kept(), None, changed, NOW, LATER) == fr.CHANGED
    assert saved["_queued"] == [page_content.content_sha256(changed)]
    assert saved["01HFETCHEVENT"]["text_sha_algo"] == page_content.CONTENT_SHA_ALGO


def test_an_old_checksum_is_rebaselined_silently(saved, caplog):
    state = {
        "status": fr.UNCHANGED,
        "text_sha256": "sha256:old-definition",
        "history": [],
    }
    with caplog.at_level(logging.INFO):
        out = fr._compare(_kept(), state, _page(article="<p>Different</p>"), NOW, LATER)
    assert out == fr.BASELINE and not saved["_queued"]
    rec = saved["01HFETCHEVENT"]
    assert rec["text_sha256"] == page_content.content_sha256(
        _page(article="<p>Different</p>")
    )
    assert rec["text_sha_algo"] == page_content.CONTENT_SHA_ALGO
    assert rec["history"][-1]["text_sha256"] == "sha256:old-definition"
    assert "OBSERV find_recheck.rebaselined" in caplog.text


def test_a_page_kept_before_the_checksum_is_rebaselined(saved, caplog):
    event = _event(page_kept=True, page_sha256="sha256:" + "0" * 64)
    with caplog.at_level(logging.INFO):
        assert fr._compare(event, None, _page(), NOW, LATER) == fr.BASELINE
    assert not saved["_queued"] and "OBSERV find_recheck.rebaselined" in caplog.text


def test_a_lost_kept_page_is_still_flagged(saved, monkeypatch):
    monkeypatch.setattr(
        find_pages,
        "load",
        lambda p: (_ for _ in ()).throw(find_pages.PageUnusable("gone")),
    )
    assert fr._compare(_kept(), None, _page(), NOW, LATER) == fr.PAGE_UNUSABLE
    assert not saved["_queued"]


def test_the_current_checksum_is_compared_next_time(saved):
    fr._compare(_kept(), None, _page(), NOW, LATER)
    state = saved["01HFETCHEVENT"]
    out = fr._compare(_kept(), state, _page(ad="Another ad"), NOW + 1, LATER + 1)
    assert out == fr.UNCHANGED


def test_text_fingerprint_ignores_whitespace_not_edits_and_does_not_parse_html():
    from src.utils.page_content import text_fingerprint

    base = text_fingerprint("The M4  Sherman\n\nwas a tank.")
    assert base.startswith("sha256:") and len(base) == 71
    assert text_fingerprint(" The M4 Sherman was a tank. ") == base
    assert (
        text_fingerprint("The M4\u00a0Sherman was a tank.") == base
    )  # NFKC: nbsp is a space
    assert text_fingerprint("The M4 Sherman was a medium tank.") != base
    # plain text, not HTML: markup is part of the text
    assert text_fingerprint("<nav>menu</nav><p>The M4 Sherman was a tank.</p>") != base

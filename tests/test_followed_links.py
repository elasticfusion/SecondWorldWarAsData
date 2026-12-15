"""D20 (owner 2026-11-29): the same-site links on a page Grok verified are followed - Grok checks
each link, then the page like a search result, then a person decides. One hop; batch rounds.
"""

import pytest

from src.enrichment import followed_links as fl

PAGE = "https://www.unit-history.example/36th/index.html"
HTML = """<html><body>
<a href="/36th/roster.html">Company roster 1944</a>
<a href="https://www.unit-history.example/36th/aar.html#top">After action report</a>
<a href="aar.html">AAR again</a>
<a href="#notes">notes</a>
<a href="index.html">this page</a>
<a href="https://other-site.example/x">elsewhere</a>
<a href="https://sub.unit-history.example/photos">photos</a>
<a href="https://catalog.archives.gov/id/1234">NARA record</a>
<a href="mailto:x@y.example">mail</a>
<a href="javascript:alert(1)">js</a>
</body></html>"""


def test_only_same_site_links_each_once_and_not_the_page_itself():
    got = fl.candidates(PAGE, HTML, {})
    assert got == [
        ("https://www.unit-history.example/36th/roster.html", "Company roster 1944"),
        ("https://www.unit-history.example/36th/aar.html", "After action report"),
        ("https://sub.unit-history.example/photos", "photos"),
    ]


def test_excluded_sites_are_never_followed():
    nara = "https://catalog.archives.gov/id/1"
    html = '<a href="/id/2">a record</a><a href="/id/3">another</a>'
    assert fl.candidates(nara, html, {}) == []  # NARA by default
    cfg = {"links": {"follow": {"exclude_sites": ["unit-history.example"]}}}
    assert fl.candidates(PAGE, HTML, cfg) == []
    assert fl.candidates(nara, html, {"links": {"follow": {"exclude_sites": []}}})


def test_at_most_the_configured_links_per_page():
    html = "".join(f'<a href="/p{i}.html">p{i}</a>' for i in range(50))
    assert len(fl.candidates(PAGE, html, {})) == 20
    cfg = {"links": {"follow": {"same_domain": {"max_per_page": 3}}}}
    assert len(fl.candidates(PAGE, html, cfg)) == 3


@pytest.mark.parametrize("unit", ["<a href='/x'>", "<a "])
def test_a_hostile_page_is_read_in_bounded_time(unit):
    """The work is bounded by the page cap (followed_links._MAX_HTML_CHARS), not by the page: a
    hostile page far over the cap is read in about the time of one at the cap (~0.25 s locally;
    the 5 s bound leaves 20x for parallel test workers - a fixed 3 s limit, then a timing ratio of
    millisecond runs, failed under -n 4 / -n 8)."""
    import time

    page = unit * (3 * fl._MAX_HTML_CHARS // len(unit))  # 3x the cap
    t = time.perf_counter()
    fl.candidates(PAGE, page, {})
    assert time.perf_counter() - t < 5


def test_a_page_over_the_cap_is_cut_to_it(monkeypatch):
    fed = []
    import html.parser as hp

    real_feed = hp.HTMLParser.feed

    def feed(self, data):
        fed.append(len(data))
        return real_feed(self, data)

    monkeypatch.setattr(hp.HTMLParser, "feed", feed)
    fl.candidates(PAGE, "x" * (fl._MAX_HTML_CHARS + 10), {})
    assert fed and max(fed) <= fl._MAX_HTML_CHARS


@pytest.fixture
def grok(monkeypatch):
    """Grok check 1 says yes to the roster and the AAR only."""
    asked = []

    def verdict(url, text, **k):
        asked.append(url)
        return (("roster" in url or "aar" in url), "relevant")

    monkeypatch.setattr("src.extraction.link_relevancy.should_enqueue_link", verdict)
    return asked


def test_a_yes_goes_to_the_callers_page_check_a_no_does_not(grok):
    handled = []
    counts = fl.follow(
        PAGE, HTML, context="36th Infantry Division", grok_client=object(),
        handle=lambda u, t: handled.append(u) or True, config={},
    )  # fmt: skip
    assert handled == [
        "https://www.unit-history.example/36th/roster.html",
        "https://www.unit-history.example/36th/aar.html",
    ]
    assert counts == {
        "links": 3,
        "known": 0,
        "irrelevant": 1,
        "relevant": 2,
        "queued": 2,
    }


def test_a_link_the_caller_has_costs_no_grok_request(grok):
    fl.follow(
        PAGE, HTML, context="x", grok_client=object(), handle=lambda u, t: True,
        skip=lambda u: "roster" in u, config={},
    )  # fmt: skip
    assert "https://www.unit-history.example/36th/roster.html" not in grok


def test_every_check_of_a_page_goes_in_the_same_batch_round(monkeypatch):
    from src.grok_client import BatchModeCollecting

    asked = []

    def queued(url, text, **k):
        asked.append(url)
        raise BatchModeCollecting("queued")

    monkeypatch.setattr("src.extraction.link_relevancy.should_enqueue_link", queued)
    with pytest.raises(BatchModeCollecting):
        fl.follow(
            PAGE,
            HTML,
            context="x",
            grok_client=object(),
            handle=lambda u, t: True,
            config={},
        )
    assert len(asked) == 3  # all asked before the round ends, not one per round


def test_a_page_that_cannot_be_stored_stops_at_once(grok):
    from src.utils.find_queue import FindNotStored

    def handle(u, t):
        raise FindNotStored(u)

    with pytest.raises(FindNotStored):
        fl.follow(
            PAGE, HTML, context="x", grok_client=object(), handle=handle, config={}
        )


# --- the callers ---------------------------------------------------------------------------------


def test_an_openserp_find_follows_its_links_before_it_is_queued_one_hop(monkeypatch):
    from src.enrichment import openserp_enrichment as oe
    from src.utils import find_queue

    order, followed = [], []
    monkeypatch.setattr(find_queue, "is_queueable", lambda u: True)
    monkeypatch.setattr(find_queue, "already_queued", lambda *a, **k: False)
    monkeypatch.setattr(
        oe, "process_positive_url", lambda u, *a, **k: {"url": u, "title": "t"}
    )
    monkeypatch.setattr(
        fl, "kept_html", lambda u: HTML if u == PAGE else "<a href='/deeper'>d</a>"
    )

    def follow(url, html, **k):
        followed.append(url)
        for u, t in fl.candidates(url, html, {}):
            if "roster" in u:
                k["handle"](u, t)
        return {}

    monkeypatch.setattr(fl, "follow", follow)
    monkeypatch.setattr(
        find_queue,
        "enqueue_find",
        lambda **kw: order.append((kw["url"], kw["params"].get("followed_from")))
        or find_queue.ENQUEUED,
    )
    origin = find_queue.Origin(
        entity_type="people_group", entity_id="01HX7YZABCDEFGHJKMNPQRSTVW"
    )
    oe.find_page(PAGE, "36th", "s", "36th Infantry Division", object(), origin)
    roster = "https://www.unit-history.example/36th/roster.html"
    assert order == [
        (roster, PAGE),
        (PAGE, None),
    ]  # its link first, then the page itself
    assert followed == [PAGE]  # the followed page is not followed (one hop)


def test_a_bibliography_copy_follows_its_links_and_they_carry_where_they_were_found(
    monkeypatch,
):
    from src.enrichment import bibliography_resolver as br

    item = "https://archive.org/details/lorrainecampaign00cole"
    part = "https://archive.org/details/lorrainecampaign00cole_vol2"
    monkeypatch.setattr(
        br, "_page_verdict",
        lambda u, q, g, pages=None: (pages.__setitem__(u, f'<a href="{part}">volume 2</a>')
                                    if pages is not None else None) or True,
    )  # fmt: skip
    monkeypatch.setattr(
        "src.extraction.link_relevancy.should_enqueue_link",
        lambda *a, **k: (True, "relevant"),
    )
    monkeypatch.setattr(
        br,
        "_find_in_archive_org",
        lambda *a, **k: [(item, "archive_org")],
        raising=False,
    )
    queued = []
    monkeypatch.setattr(br, "_archive_meta", lambda u: {})
    monkeypatch.setattr(
        br,
        "_queue_found",
        lambda e, f, q, g, c, details=None: queued.append((f, details)),
    )
    pages = {}
    found = br._content_checked({}, [(item, "archive_org")], "q", object(), pages)
    found, followed = br._with_followed({}, found, pages, "q", object())
    assert found == [(item, "archive_org"), (part, "archive_org")]
    assert followed == {part: item}
    br._queue_with_details({}, found, "q", object(), {}, followed)
    assert queued[1] == ([(part, "archive_org")], {"followed_from": item})


def test_a_followed_link_whose_check_could_not_run_is_skipped(
    monkeypatch,
):
    from src.enrichment import bibliography_resolver as br

    item = "https://archive.org/details/x"
    verdicts = {item: True}
    monkeypatch.setattr(
        br, "_page_verdict", lambda u, q, g, pages=None: verdicts.get(u)
    )
    monkeypatch.setattr(
        "src.extraction.link_relevancy.should_enqueue_link",
        lambda *a, **k: (True, "relevant"),
    )
    entry: dict = {}
    found, followed = br._with_followed(
        entry,
        [(item, "archive_org")],
        {item: '<a href="/details/y">y</a>'},
        "q",
        object(),
    )
    assert found == [(item, "archive_org")] and followed == {}
    assert not entry.get(
        "_backend_down"
    )  # the record's own find stands: not searched again


def test_without_a_google_key_kept_pages_still_lose_listed_links(monkeypatch):
    """D29 gap found here: kept pages were only cleaned when the Google key existed."""
    from src.utils import link_safety as ls

    monkeypatch.setattr(ls, "_config", lambda: {})
    monkeypatch.delenv(ls.KEY_ENV, raising=False)
    monkeypatch.setattr(
        ls, "flagged", lambda urls, seen_in="": {u: {} for u in urls if "bad" in u}
    )
    page, removed = ls.strip_flagged_links(
        '<a href="https://bad.example/x">x</a>', "https://a.example/"
    )
    assert removed == 1 and "bad.example" not in page


# --- review round 1 -----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_budget():
    fl.reset_budget()
    yield
    fl.reset_budget()


def test_on_archive_org_or_a_shared_platform_only_the_same_host_is_followed():
    item = "https://archive.org/details/lorrainecampaign00cole"
    html = (
        '<a href="/details/lorrainecampaign00cole_v2">vol 2</a>'
        '<a href="https://web.archive.org/web/2001/http://any-site.example/">wayback</a>'
        '<a href="https://ia800.us.archive.org/x.pdf">a file</a>'
    )
    assert [u for u, _ in fl.candidates(item, html, {})] == [
        "https://archive.org/details/lorrainecampaign00cole_v2"
    ]
    blog = "https://unit.blogspot.com/2010/history.html"
    html = (
        '<a href="/2010/roster.html">r</a><a href="https://other.blogspot.com/x">o</a>'
    )
    assert [u for u, _ in fl.candidates(blog, html, {})] == [
        "https://unit.blogspot.com/2010/roster.html"
    ]


def test_a_link_the_check_flags_is_never_followed(monkeypatch):
    monkeypatch.setattr(
        "src.utils.link_safety.flagged",
        lambda urls, seen_in="": {u: {} for u in urls if "roster" in u},
    )
    assert "https://www.unit-history.example/36th/roster.html" not in dict(
        fl.candidates(PAGE, HTML, {})
    )


def test_an_error_on_one_link_is_said_and_the_rest_go_on(grok, caplog):
    def handle(u, t):
        if "roster" in u:
            raise RuntimeError("boom")
        return True

    with caplog.at_level("WARNING"):
        counts = fl.follow(
            PAGE, HTML, context="x", grok_client=object(), handle=handle, config={}
        )
    assert counts["queued"] == 1 and "followed_links.link_failed" in caplog.text


def test_the_run_budget_stops_following_and_is_said_once(grok, caplog):
    cfg = {"links": {"follow": {"max_per_run": 1}}}
    other = HTML.replace("roster", "roster2").replace("aar", "aar2")
    with caplog.at_level("WARNING"):
        a = fl.follow(
            PAGE,
            HTML,
            context="x",
            grok_client=object(),
            handle=lambda u, t: True,
            config=cfg,
        )
        b = fl.follow(
            PAGE,
            other,
            context="x",
            grok_client=object(),
            handle=lambda u, t: True,
            config=cfg,
        )
    assert a["relevant"] == 1 and b["relevant"] == 0  # a new link: over the budget
    assert caplog.text.count("followed_links.budget_spent") == 1


def test_a_person_page_waits_for_its_followed_links_in_batch_rounds(monkeypatch):
    """A followed page's check 2 still waiting is not taken as 'not relevant': it is raised, the
    parent is not queued, and the next pass carries on (review: it used to be swallowed).
    """
    from src.extraction import enrich_biographies as eb
    from src.grok_client import BatchModeCollecting
    from src.utils import find_pages, find_queue

    roster = "https://www.unit-history.example/36th/roster.html"
    monkeypatch.setattr(fl, "cleaned_html", lambda u, raw: HTML)
    monkeypatch.setattr("src.extraction.link_relevancy.should_enqueue_link",
                        lambda u, *a, **k: ("roster" in u, "relevant"))  # fmt: skip
    monkeypatch.setattr(find_queue, "already_queued", lambda *a, **k: False)
    monkeypatch.setattr(find_pages, "keep", lambda *a, **k: {"page_kept": False})
    monkeypatch.setattr(
        eb, "_fetch_url_content", lambda url, provenance=None: "<p>roster</p>"
    )

    def batch(*a, **k):
        raise BatchModeCollecting("queued")

    monkeypatch.setattr(eb.GrokClient, "extract_json", batch, raising=False)
    queued = []
    monkeypatch.setattr(
        find_queue, "enqueue_find", lambda **kw: queued.append(kw["url"])
    )

    class Grok:
        extract_json = staticmethod(batch)

    origin = find_queue.Origin(
        entity_type="person", entity_id="01HX7YZABCDEFGHJKMNPQRSTVW"
    )
    parent = {"url": PAGE, "status": "validated", "relevant": True, "page": HTML}
    with pytest.raises(BatchModeCollecting):
        eb._follow_and_queue(parent, origin, "John Smith", Grok())
    assert queued == []  # neither the parent nor the followed page: next round
    assert roster


def test_a_person_page_queues_its_followed_link_then_itself(monkeypatch):
    from src.extraction import enrich_biographies as eb
    from src.utils import find_pages, find_queue

    roster = "https://www.unit-history.example/36th/roster.html"
    monkeypatch.setattr(fl, "cleaned_html", lambda u, raw: HTML)
    monkeypatch.setattr("src.extraction.link_relevancy.should_enqueue_link",
                        lambda u, *a, **k: ("roster" in u, "relevant"))  # fmt: skip
    monkeypatch.setattr(find_queue, "already_queued", lambda *a, **k: False)
    monkeypatch.setattr(find_pages, "keep", lambda *a, **k: {"page_kept": False})
    monkeypatch.setattr(
        eb, "validate_source_urls",
        lambda urls, *a, **k: [{"url": urls[0], "status": "validated", "relevant": True, "page": "<p/>"}],
    )  # fmt: skip
    queued = []
    monkeypatch.setattr(
        find_queue, "enqueue_find",
        lambda **kw: queued.append((kw["url"], kw["params"].get("followed_from"))) or find_queue.ENQUEUED,
    )  # fmt: skip
    origin = find_queue.Origin(
        entity_type="person", entity_id="01HX7YZABCDEFGHJKMNPQRSTVW"
    )
    parent = {"url": PAGE, "status": "validated", "relevant": True, "page": HTML}
    assert eb._follow_and_queue(parent, origin, "John Smith", object()) == 1
    assert queued == [(roster, PAGE), (PAGE, None)]


def test_every_bibliography_copy_s_link_checks_go_in_one_round(monkeypatch):
    from src.enrichment import bibliography_resolver as br
    from src.grok_client import BatchModeCollecting

    asked = []

    def queued(url, *a, **k):
        asked.append(url)
        raise BatchModeCollecting("queued")

    monkeypatch.setattr("src.extraction.link_relevancy.should_enqueue_link", queued)
    a, b = "https://archive.org/details/a", "https://www.gutenberg.org/ebooks/1"
    pages = {a: '<a href="/details/a2">x</a>', b: '<a href="/ebooks/2">y</a>'}
    with pytest.raises(BatchModeCollecting):
        br._with_followed(
            {}, [(a, "archive_org"), (b, "gutenberg")], pages, "q", object()
        )
    assert asked == [
        "https://archive.org/details/a2",
        "https://www.gutenberg.org/ebooks/2",
    ]


def test_a_link_asked_again_in_a_later_pass_is_not_counted_again(grok):
    cfg = {"links": {"follow": {"max_per_run": 2}}}
    for _ in range(3):  # three batch passes over the same page
        c = fl.follow(
            PAGE,
            HTML,
            context="x",
            grok_client=object(),
            handle=lambda u, t: True,
            config=cfg,
        )
    assert c["relevant"] + c["irrelevant"] == 2  # the same two links, never more


def test_every_suggested_url_s_check_goes_in_the_same_round(monkeypatch):
    from src.extraction import enrich_biographies as eb
    from src.grok_client import BatchModeCollecting

    asked = []
    monkeypatch.setattr(eb, "_fetch_url_content", lambda url, provenance=None: "<p/>")

    def check(url, *a):
        asked.append(url)
        raise BatchModeCollecting("queued")

    monkeypatch.setattr(eb, "_validate_url_relevance", check)
    with pytest.raises(BatchModeCollecting):
        eb.validate_source_urls(
            ["https://a.example/1", "https://b.example/2"], "John Smith", object()
        )
    assert asked == ["https://a.example/1", "https://b.example/2"]

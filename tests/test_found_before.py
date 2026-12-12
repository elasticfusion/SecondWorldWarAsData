"""A page found before is not found again (owner 2026-12-11).

Owner: "we wouldn't want to duplicate any of those findings if we found them before" and "same
rule as wikipedia, reject if we've looked at that page in the last 90 days". A search result is
skipped - no fetch, no Grok request, no queue entry - when the entity's record already cites it,
the URL registry looked at it within 90 days, or any finder already queued it for the entity.
"""

from types import SimpleNamespace
from unittest import mock

import pytest

from src.enrichment import openserp_enrichment as oe
from src.utils import fetch_provenance as fp
from src.utils import find_queue, page_identity

# a Phase 2 person record cites its Wikipedia biography by revision permalink
RECORD = {
    "biographical_profile": {
        "biography_sources": [
            {
                "page": "https://en.wikipedia.org/w/index.php?title=Anthony_McAuliffe&oldid=1387643931"
            },
            {"page": "https://grokipedia.com/page/Anthony_McAuliffe"},
        ],
        "military_awards": [
            {"source_url": "https://valor.militarytimes.com/recipient/recipient-23110/"}
        ],
    },
    "images": [
        {"source_page_url": "https://armyhistory.org/general-anthony-c-mcauliffe"}
    ],
}
ORIGIN = SimpleNamespace(key="person#01ABC", entity_type="person", entity_id="01ABC")


@pytest.mark.parametrize(
    "a, b",
    [
        (
            "https://en.wikipedia.org/wiki/Anthony_McAuliffe",
            "https://en.wikipedia.org/w/index.php?title=Anthony_McAuliffe&oldid=1387643931",
        ),
        (
            "https://en.m.wikipedia.org/wiki/Anthony_McAuliffe",
            "https://en.wikipedia.org/wiki/Anthony%20McAuliffe",
        ),
        (
            "https://en.wikipedia.org/wiki/anthony_McAuliffe",  # first letter: case-insensitive
            "https://en.wikipedia.org/wiki/Anthony_McAuliffe",
        ),
        (
            "https://en.wikipedia.org/wiki/Anthony_McAuliffe#Bastogne",
            "https://en.wikipedia.org/wiki/Anthony_McAuliffe",
        ),
    ],
)
def test_a_wikipedia_article_is_one_page_whatever_its_url(a, b):
    assert page_identity.page_key(a) == page_identity.page_key(b)


@pytest.mark.parametrize(
    "a, b",
    [
        (
            "https://de.wikipedia.org/wiki/Anthony_McAuliffe",  # another language: another page
            "https://en.wikipedia.org/wiki/Anthony_McAuliffe",
        ),
        (
            "https://en.wikipedia.org/wiki/Anthony_mcAuliffe",  # the rest of the title counts
            "https://en.wikipedia.org/wiki/Anthony_McAuliffe",
        ),
    ],
)
def test_different_articles_stay_different(a, b):
    assert page_identity.page_key(a) != page_identity.page_key(b)


def test_every_url_the_record_cites_is_known():
    known = page_identity.record_pages(RECORD)
    for url in (
        "https://en.wikipedia.org/wiki/Anthony_McAuliffe",
        "https://valor.militarytimes.com/recipient/recipient-23110/",
        "https://armyhistory.org/general-anthony-c-mcauliffe",
    ):
        assert page_identity.on_record(url, known), url
    assert not page_identity.on_record("https://www.nps.gov/people/x.htm", known)
    assert not page_identity.on_record("not a url", known)


def test_a_record_too_deep_or_too_big_is_read_safely_and_said(caplog):
    deep: dict = {"PersonID": "01DEEP"}
    node = deep
    for _ in range(50):
        node["x"] = {}
        node = node["x"]
    node["u"] = "https://example.org/deep"
    assert page_identity.record_pages(deep) == frozenset()
    assert "page_identity.record_capped" in caplog.text and "cap=depth" in caplog.text
    wide = {"u": [f"https://example.org/{i}" for i in range(5000)]}
    assert len(page_identity.record_pages(wide)) == page_identity._MAX_URLS
    assert "cap=urls" in caplog.text


def test_a_records_own_citations_are_read_before_its_long_lists():
    """Shallowest first: a capped walk still sees the record's top-level sources."""
    record = {
        "mentions": [{"u": f"https://example.org/m{i}"} for i in range(5000)],
        "wikipedia_url": "https://en.wikipedia.org/wiki/Omar_Bradley",
    }
    assert page_identity.on_record(
        "https://en.wikipedia.org/wiki/Omar_Bradley", page_identity.record_pages(record)
    )


def test_an_ordinary_record_is_read_without_a_warning(caplog):
    page_identity.record_pages(RECORD)
    deep_but_empty: dict = {}
    node = deep_but_empty
    for _ in range(page_identity._MAX_DEPTH):
        node["x"] = {}
        node = node["x"]
    page_identity.record_pages(
        deep_but_empty
    )  # an empty {} at the limit: nothing unread
    assert "record_capped" not in caplog.text


def test_an_origin_without_a_key_shares_no_remembered_answer(lookups):
    keyless = SimpleNamespace(entity_type="person")
    url = "https://www.nps.gov/people/x.htm"
    oe._remember_queued(url, keyless)
    lookups["queued"] = set()
    assert oe._find_known(url, keyless) == ""
    assert oe._find_known(url, SimpleNamespace(entity_type="place")) == ""


# --- the rule, checked before anything is spent ----------------------------------------------


@pytest.fixture
def lookups(monkeypatch):
    """No registry entry and nothing queued unless a test says so."""
    seen = {"registry": None, "queued": set()}
    monkeypatch.setattr("src.utils.url_registry.lookup", lambda url: seen["registry"])
    monkeypatch.setattr(
        find_queue,
        "queued_state",
        lambda provider, url, origin, *a: (
            fp.RECORDED if provider in seen["queued"] else fp.NOT_RECORDED
        ),
    )
    return seen


def test_a_page_the_record_cites_is_never_found_again(lookups):
    known = page_identity.record_pages(RECORD)
    assert (
        oe._find_known("https://en.wikipedia.org/wiki/Anthony_McAuliffe", ORIGIN, known)
        == "on_record"
    )


def test_a_page_looked_at_in_the_last_90_days_is_rejected(lookups):
    lookups["registry"] = (
        object()
    )  # url_registry.lookup: a live (< RETENTION_DAYS) record
    assert oe._find_known("https://www.nps.gov/people/x.htm", ORIGIN) == "looked_at"


@pytest.mark.parametrize("provider", sorted(fp.FIND_PROVIDERS))
def test_a_page_any_finder_queued_for_the_entity_is_not_queued_again(lookups, provider):
    lookups["queued"] = {provider}
    assert oe._find_known("https://www.nps.gov/people/x.htm", ORIGIN) == "queued"


def test_a_new_page_is_new(lookups):
    assert oe._find_known("https://www.nps.gov/people/x.htm", ORIGIN, frozenset()) == ""


def test_an_unreadable_registry_is_said_and_the_queue_still_checked(
    lookups, monkeypatch, caplog
):
    monkeypatch.setattr(
        "src.utils.url_registry.lookup", mock.Mock(side_effect=RuntimeError("ddb"))
    )
    lookups["queued"] = {"openserp-find"}
    assert oe._find_known("https://www.nps.gov/people/x.htm", ORIGIN) == "queued"
    assert "openserp.registry_unreadable" in caplog.text


def test_an_unreadable_queue_leaves_the_entity_unsearched(monkeypatch):
    monkeypatch.setattr("src.utils.url_registry.lookup", lambda url: None)
    monkeypatch.setattr(find_queue, "queued_state", lambda *a: fp.UNKNOWN)
    with pytest.raises(find_queue.FindStateUnknown):
        oe._find_known("https://www.nps.gov/people/x.htm", ORIGIN)


def test_a_page_found_before_costs_no_grok_request_and_no_fetch(lookups):
    known = page_identity.record_pages(RECORD)
    with mock.patch.object(
        oe, "process_positive_url", side_effect=AssertionError("judged")
    ):
        assert (
            oe.find_page(
                "https://en.wikipedia.org/wiki/Anthony_McAuliffe",
                "Anthony McAuliffe - Wikipedia",
                "",
                "ctx",
                object(),
                ORIGIN,
                known=known,
            )
            is None
        )


def test_the_batched_relevance_request_leaves_out_pages_found_before(lookups):
    known = page_identity.record_pages(RECORD)
    r = {"url": "https://en.wikipedia.org/wiki/Anthony_McAuliffe", "title": "t"}
    assert oe._would_ask(r, ORIGIN, None, "ctx", known) is False


def test_the_stored_answer_is_read_once_per_entity_and_page(monkeypatch):
    """The batched relevance check and find_page share one set of DynamoDB reads."""
    reads = []
    monkeypatch.setattr("src.utils.url_registry.lookup", lambda u: reads.append("r"))
    monkeypatch.setattr(
        find_queue,
        "queued_state",
        lambda *a: reads.append("q") or fp.NOT_RECORDED,
    )
    url = "https://www.nps.gov/people/x.htm"
    assert oe._find_known(url, ORIGIN) == oe._find_known(url, ORIGIN) == ""
    assert reads.count("r") == 1 and reads.count("q") == len(fp.FIND_PROVIDERS)
    other = SimpleNamespace(key="person#01OTHER")
    oe._find_known(url, other)  # another entity: its own answer
    assert reads.count("r") == 2


def test_a_page_queued_this_run_is_queued_for_the_rest_of_it(lookups):
    url = "https://www.nps.gov/people/x.htm"
    assert oe._find_known(url, ORIGIN) == ""
    oe._remember_queued(url, ORIGIN)
    assert oe._find_known(url, ORIGIN) == "queued"


def test_an_unreadable_registry_answer_is_not_remembered(lookups, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "src.utils.url_registry.lookup",
        lambda u: calls.append(1) or (_ for _ in ()).throw(RuntimeError("ddb")),
    )
    url = "https://www.nps.gov/people/x.htm"
    oe._find_known(url, ORIGIN)
    oe._find_known(url, ORIGIN)
    assert len(calls) == 2  # asked again: the registry may be back


def test_a_new_run_forgets_the_remembered_answers(lookups):
    url = "https://www.nps.gov/people/x.htm"
    oe._remember_queued(url, ORIGIN)
    oe.reset_metrics()  # a run starts
    assert oe._find_known(url, ORIGIN) == ""


def test_old_web_results_on_a_record_count_as_found_before(lookups):
    """A page an older release wrote into the record (web_results[]) was found before: it is not
    judged or queued again (owner: "if we found them before")."""
    data = {"web_results": [{"url": "https://www.nps.gov/people/x.htm"}]}
    known = page_identity.record_pages(data)
    assert (
        oe._find_known("https://www.nps.gov/people/x.htm", ORIGIN, known) == "on_record"
    )


def test_a_followed_link_found_before_is_skipped(lookups):
    lookups["registry"] = object()
    skips = []

    def follow(url, html, *, context, grok_client, handle, skip):
        skips.append(skip("https://www.nps.gov/people/x.htm"))

    with (
        mock.patch("src.enrichment.followed_links.follow", side_effect=follow),
        mock.patch("src.enrichment.followed_links.kept_html", return_value="<a/>"),
    ):
        oe._follow_links("https://p.example/", "t", "ctx", object(), ORIGIN, None, None)
    assert skips == [True]


def test_the_person_search_passes_its_record(lookups):
    """End to end through the person path: the record's Wikipedia page is not judged."""
    candidate = {
        "web_results": [
            {
                "url": "https://en.wikipedia.org/wiki/Anthony_McAuliffe",
                "title": "Anthony McAuliffe - Wikipedia",
                "description": "",
            }
        ]
    }
    data = {**RECORD, "PersonID": "01ABC", "name": "Anthony McAuliffe"}
    with (
        mock.patch.object(find_queue, "entity_origin", return_value=ORIGIN),
        mock.patch.object(oe, "process_positive_url", side_effect=AssertionError),
        mock.patch.object(
            oe, "prefetch_relevance", wraps=oe.prefetch_relevance
        ) as prefetch,
    ):
        assert (
            oe._apply_verified_web(candidate, data, "Anthony McAuliffe", object(), 3)
            is False
        )
    assert prefetch.call_args.kwargs["known"] == page_identity.record_pages(data)


def test_the_place_and_group_searches_pass_their_records(lookups):
    data = {
        "PlaceID": "01PLACE",
        "sources": ["https://en.wikipedia.org/wiki/Carentan"],
    }
    seen = []
    with (
        mock.patch.object(find_queue, "entity_origin", return_value=ORIGIN),
        mock.patch.object(
            oe,
            "_place_results",
            return_value=[[{"url": "https://en.wikipedia.org/wiki/Carentan"}]],
        ),
        mock.patch.object(oe, "_page_start", return_value=0),
        mock.patch.object(oe, "prefetch_relevance"),
        mock.patch.object(
            oe, "find_page", side_effect=lambda *a, **k: seen.append(k["known"])
        ),
    ):
        oe._enrich_place_sources(data, ["Carentan"], "Carentan", "u", object(), 3)
    with (
        mock.patch.object(find_queue, "entity_origin", return_value=ORIGIN),
        mock.patch.object(oe, "_apply_group_photos", return_value=False),
        mock.patch.object(
            oe,
            "_group_openserp_category",
            side_effect=lambda *a, **k: seen.append(k["known"]) or [],
        ),
    ):
        oe._apply_group_categories(data, "101st", "US", "u", object())
    assert all(k == page_identity.record_pages(data) for k in seen) and len(seen) == 3


# --- a vision failure says where it happened (2026-12-11) ---------------------------------------


def test_an_error_names_its_file_line_function_and_message():
    from src.utils.observe import error_site

    def deep():
        raise TypeError("expected string or bytes-like object, got 'NoneType'")

    try:
        deep()
    except TypeError as e:
        site = error_site(e)
    assert site.startswith("test_found_before.py:") and " deep: expected string" in site


def test_an_error_never_raised_still_gives_its_message():
    from src.utils.observe import error_site

    assert error_site(ValueError("x" * 500)) == "x" * 120


def test_the_map_vision_warning_carries_the_site(caplog):
    from types import SimpleNamespace

    from src.extraction import map_link_source as mls

    grok = SimpleNamespace(
        extract_json_with_image_base64=mock.Mock(side_effect=TypeError("bad"))
    )
    how = SimpleNamespace(
        grok_client=grok, context={}, allowed_hosts=(), image_timeout=1
    )
    summary = {"skipped": 0, "deferred": 0}
    with (
        mock.patch(
            "src.ingestion.book_figures.read_figure_tri_state",
            return_value=(b"x", ".png"),
        ),
        mock.patch(
            "src.extraction.map_features.image_from_bytes", return_value=object()
        ),
        mock.patch("src.extraction.map_features.to_base64", return_value="AA=="),
        mock.patch.object(mls, "_vision_prompt", return_value="p"),
    ):
        mls._read_figure_vision("k.png", "t", how, None, "B", summary)
    assert "map_link.vision_error" in caplog.text and "at=" in caplog.text
    assert summary["skipped"] == 1

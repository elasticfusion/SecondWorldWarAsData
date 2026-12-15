"""Every edition of a cited book, logged on its bibliography record (owner 2026-11-25, D13-Q4/Q5).

Real Open Library answers for Harrison, Cross-Channel Attack (tests/fixtures/open_library): the 1951
Army edition has no ISBN; the ISBNs belong to the Konecky & Konecky reprints, and stay on them.
"""

import json
from pathlib import Path

import pytest

from src.enrichment import bibliography_resolver as br
from src.enrichment import book_editions as be

FIX = Path("tests/fixtures/open_library")
SEARCH = json.loads((FIX / "search_cross_channel_attack.json").read_text())
EDITIONS = json.loads((FIX / "editions_OL3416245W.json").read_text())
HARRISON = {
    "BibliographyID": "01M00000000000000000000001",
    "title": "Cross-Channel Attack",
    "citation": {
        "title": "Cross-Channel Attack",
        "author": ["Harrison, Gordon A."],
        "publication_date": "1951",
        "document_type": "book",
    },
}


@pytest.fixture
def ol(monkeypatch):
    """Open Library on, answered from the fixtures (no network); records the requests."""
    monkeypatch.setenv("OPEN_LIBRARY_LOOKUPS", "1")
    asked = []

    def get(path, params, op):
        asked.append(path)
        if path == "/search.json":
            return SEARCH
        return (
            EDITIONS if path == "/works/OL3416245W/editions.json" else {"entries": []}
        )

    monkeypatch.setattr(be, "_ol_get", get)
    monkeypatch.setattr(
        "src.utils.search_cache.cached_answer",
        lambda src, q, fetch, ttl_days=None: fetch(),
    )
    return asked


def _rec(**citation):
    rec = json.loads(json.dumps(HARRISON))
    rec["citation"].update(citation)
    return rec


def test_open_library_editions_are_logged_with_where_they_were_found(ol):
    rec = _rec()
    assert be.from_open_library(rec) == 5
    eds = rec["editions"]
    assert all(e["found_in"] == "open_library" for e in eds)
    assert all(
        e["source_url"].startswith("https://openlibrary.org/books/OL") for e in eds
    )
    assert {"/search.json", "/works/OL3416245W/editions.json"} <= set(ol)


def test_an_isbn_stays_on_the_reprint_and_the_1951_edition_is_cited(ol):
    rec = _rec()
    be.from_open_library(rec)
    be.mark_cited(rec)
    reprint = next(
        e for e in rec["editions"] if "9781568523798" in (e.get("isbn_13") or [])
    )
    assert "Konecky" in reprint["publisher"] and reprint["year"] == 2003
    assert reprint["cited"] is False
    cited = [e for e in rec["editions"] if e.get("cited")]
    assert cited and all(e["year"] == 1951 for e in cited)
    # the original 1951 Army editions carry no ISBN of their own
    army = [
        e for e in cited if "Chief of Military History" in (e.get("publisher") or "")
    ]
    assert army and not any(e.get("isbn_10") or e.get("isbn_13") for e in army)


def test_no_year_in_the_citation_marks_nothing_cited(ol):
    rec = _rec(publication_date=None)
    be.from_open_library(rec)
    be.mark_cited(rec)
    assert all(e["cited"] is None for e in rec["editions"])  # unknown, not "not cited"


@pytest.mark.parametrize(
    "citation",
    [
        {"author": None},  # no author: generic titles would match the wrong book
        {"author": ["Pogue, Forrest C."]},  # another author: no work matches
        {"title": "Cross-Channel Attack Revisited"},  # another title
    ],
)
def test_only_a_work_with_the_same_title_and_author_is_read(ol, citation):
    rec = _rec(**citation)
    assert be.from_open_library(rec) == 0
    assert "/works/OL3416245W/editions.json" not in ol


def test_the_same_edition_is_logged_once(ol):
    rec = _rec()
    be.from_open_library(rec)
    assert be.from_open_library(rec) == 0
    assert len(rec["editions"]) == 5


def test_a_lookup_switched_off_asks_nothing(ol, monkeypatch):
    monkeypatch.setenv("OPEN_LIBRARY_LOOKUPS", "0")
    assert be.from_open_library(_rec()) == 0 and ol == []


def test_the_surname_is_read_from_either_name_order():
    assert be._surname(["Harrison, Gordon A."]) == "harrison"
    assert be._surname(["Gordon A. Harrison"]) == "harrison"
    assert be._surname("Forrest C. Pogue") == "pogue"
    assert be._surname(None) == ""


def test_bad_isbns_and_page_counts_are_dropped():
    assert be._isbns(["1568523793", "978-1-56852-379-8", "bad", 12]) == [
        "1568523793",
        "9781568523798",
    ]
    assert be._pages(0) is None and be._pages(519) == 519 and be._pages("519") is None


def test_the_held_copy_and_an_online_copy_and_a_listing_are_editions_too():
    rec = _rec()
    rec["held_in_corpus"] = {
        "BookID": "01M00000000000000000000002",
        "book": "Cross_Channel_Attack",
        "volume": "Cross-Channel Attack",
        "format": "PDF",
        "edition": "CMH Pub 7-4-1",
        "copyright_date": "1951",
        "linked_at": "2026-11-24",
    }
    be.from_held(rec)
    be.from_online_copy(
        rec,
        "https://archive.org/details/x",
        {"title": "Cross-channel attack", "year": "1951"},
    )
    be.from_online_copy(
        rec, "https://archive.org/details/y", {}
    )  # no metadata: nothing
    be.from_listing(rec, "https://www.amazon.com/dp/1568523793")
    be.mark_cited(rec)
    by = {e["found_in"]: e for e in rec["editions"]}
    assert set(by) == {"held", "online", "amazon"}
    assert by["held"]["edition_name"] == "CMH Pub 7-4-1" and by["held"]["cited"] is True
    assert by["online"]["year"] == 1951 and by["online"]["cited"] is True
    assert by["amazon"]["cited"] is False  # a listing is never the cited edition


def test_the_editions_written_are_schema_valid(ol):
    from src.schemas.schema_contract import bring_forward

    rec = _rec()
    be.from_open_library(rec)
    be.from_listing(rec, "https://www.amazon.com/dp/1568523793")
    be.mark_cited(rec)
    rec["_schema_version"] = "2.34"
    out = bring_forward(rec, "bibliography")
    assert out.usable, out.detail


# --- the resolver: when book data is looked up, and Amazon only when all else failed ----------


CFG = {"search_amazon": True, "use_openserp": True, "search_open_library": True}


def test_a_book_with_a_copy_still_gets_its_editions_but_no_listing(ol, monkeypatch):
    monkeypatch.setattr(
        br, "_find_bookseller", lambda *a, **k: pytest.fail("searched Amazon")
    )
    rec = _rec()
    rec["resource_urls"] = ["https://archive.org/details/x"]
    out = br.resolve_bibliography_entry(rec, object(), CFG)
    assert len(out["editions"]) == 5
    assert out["source_metadata"]["open_library_searched_at"] > 0
    assert br._fully_resolved(out, CFG)  # looked up: nothing left to do this window


def test_open_library_data_means_no_amazon_search(ol, monkeypatch):
    monkeypatch.setattr(br, "_resolve_book", lambda *a: None)  # no copy anywhere
    monkeypatch.setattr(
        br, "_find_bookseller", lambda *a, **k: pytest.fail("searched Amazon")
    )
    out = br.resolve_bibliography_entry(_rec(), object(), CFG)
    assert out["search_status"] == "not_found" and out["editions"]


def test_amazon_runs_when_no_copy_and_no_edition_was_found(ol, monkeypatch):
    monkeypatch.setattr(br, "_resolve_book", lambda *a: None)
    seen = []
    monkeypatch.setattr(br, "_find_bookseller", lambda e, g, c: seen.append(1))
    br.resolve_bibliography_entry(_rec(author=["Nobody, A."]), object(), CFG)
    assert seen == [1]


def test_a_resolved_book_not_yet_looked_up_is_not_skipped(ol):
    rec = _rec()
    rec.update(
        search_status="resolved", resource_urls=["https://archive.org/details/x"]
    )
    assert not br._fully_resolved(rec, CFG)  # editions still to look up
    assert br._fully_resolved(rec, {**CFG, "search_open_library": False})


def test_an_archival_record_gets_no_edition_lookup(ol):
    rec = {
        "citation": {"title": "VII Corps G-3 Journal", "document_type": "journal"},
        "verbatim_reference": "VII Corps G-3 Jnl, 12 Jun 44",
    }
    br._book_editions(rec, "journal", True, CFG)
    assert ol == [] and "editions" not in rec


def test_an_outage_is_not_stamped_as_looked_up(ol, monkeypatch):
    from src.utils import service_outage

    def down(path, params, op):
        service_outage.failed("open_library", "search", "http 503")
        return None

    monkeypatch.setattr(be, "_ol_get", down)
    rec = _rec()
    br._book_editions(rec, "book", False, CFG)
    assert "open_library_searched_at" not in (rec.get("source_metadata") or {})


def test_an_error_in_the_lookup_keeps_the_resolution(ol, monkeypatch, caplog):
    def boom(entry):
        raise RuntimeError("x")

    monkeypatch.setattr(be, "from_open_library", boom)
    rec = _rec()
    br._book_editions(rec, "book", False, CFG)
    assert "editions_failed" in caplog.text


def test_an_approved_online_copy_logs_its_edition(monkeypatch):
    event = {
        "endpoint": "https://archive.org/details/crosschannelatta0000harr_n8z4",
        "request_params": {"search_source": "archive_org"},
    }
    monkeypatch.setattr(
        br.bibliography_finds,
        "approved_details",
        lambda e: {"title": "Cross-channel attack", "year": "1951"},
    )
    monkeypatch.setattr(br, "_apply_resolved_url", lambda *a: None)
    monkeypatch.setattr(br, "_record_finding", lambda *a: None)
    monkeypatch.setattr(br, "_refresh_license", lambda *a: None)
    rec = _rec()
    br._apply_approved(rec, [event])
    assert rec["editions"][0]["found_in"] == "online"
    assert rec["editions"][0]["year"] == 1951


# --- review fixes: third-party values, duplicates, held copies ---------------------------------


def test_odd_or_hostile_open_library_values_never_break_the_record():
    e = be._from_ol(
        {
            "key": "/books/OL1M",
            "title": {"type": "/type/text", "value": "x"},  # a dict
            "edition_name": ["a", "b"],  # a list
            "physical_format": "Hard\x00cover\u202e",  # control + bidi override
            "publishers": ["P" * 500, 7, "  Konecky \n & Konecky "],
            "publish_date": "January 1, 2003",
            "number_of_pages": True,  # a bool is not an int here
            "isbn_13": ["\u0669" * 13, "9781568523798"],  # Arabic-Indic digits
        }
    )
    assert "title" not in e and "edition_name" not in e and "pages" not in e
    assert e["physical_format"] == "Hard cover"
    assert e["publisher"].endswith("Konecky & Konecky") and len(e["publisher"]) <= 300
    assert e["isbn_13"] == ["9781568523798"] and e["year"] == 2003


@pytest.mark.parametrize("key", ["/works/OL\u0661W", "/works/OL1W/../x", "/books/OL1M"])
def test_only_a_plain_work_key_is_requested(key):
    doc = {
        "key": key,
        "title": "Cross-channel attack",
        "author_name": ["Gordon A. Harrison"],
    }
    assert be._work_key(doc, "cross channel attack", "harrison") == ""


def test_a_non_edition_entry_is_skipped():
    assert be._from_ol("x") is None and be._from_ol({"key": "/authors/OL1A"}) is None


def test_a_source_url_longer_than_the_schema_allows_is_not_kept():
    assert be._edition(be.ONLINE, "https://a/" + "x" * 600)["source_url"] is None


def test_a_broken_json_answer_is_an_outage_not_an_empty_answer(monkeypatch):
    from src.utils import service_outage

    class Resp:
        status_code = 200

        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr(be.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch", lambda *a, **k: Resp()
    )
    with service_outage.watch() as seen:
        assert be._ol_get("/search.json", {}, "search") is None
    assert seen == ["open_library"]


def test_a_full_editions_list_is_said(caplog):
    rec = {
        "editions": [{"found_in": "online", "source_url": f"u{i}"} for i in range(60)]
    }
    assert be.add(rec, {"found_in": "online", "source_url": "new"}) is False
    assert "bib.editions_full" in caplog.text


def test_a_duplicate_citation_logs_its_own_editions(ol, monkeypatch):
    """It reused the first record's resolution and stamp, but never got its editions."""
    monkeypatch.setattr(
        br, "_resolve_book", lambda *a: None
    )  # no copy search (no network)
    monkeypatch.setattr(br, "_find_bookseller", lambda *a, **k: None)
    first, second = _rec(), _rec()
    second["BibliographyID"] = "01M00000000000000000000009"
    key = br._citation_key(first)
    assert key
    resolved = {}
    br._resolve_or_reuse(first, object(), CFG, resolved)
    br._resolve_or_reuse(second, object(), CFG, resolved)
    assert len(second["editions"]) == len(first["editions"]) == 5
    assert (
        second["source_metadata"] is not first["source_metadata"]
    )  # copies, not shared


def test_a_book_we_hold_logs_its_held_edition(ol, monkeypatch):
    rec = _rec()
    rec["held_in_corpus"] = {
        "BookID": "01M00000000000000000000002",
        "book": "Cross_Channel_Attack",
        "volume": "Cross-Channel Attack",
        "edition": "CMH Pub 7-4-1",
        "copyright_date": "1951",
        "linked_at": "2026-11-24",
    }
    monkeypatch.setattr(br, "find_local_holding", lambda e, h: ("x.pdf", "processed"))
    out = br.resolve_bibliography_entry(
        rec, object(), {**CFG, "holdings_index": {"x": 1}}
    )
    assert out["search_source"] == "local_holding"
    held = [e for e in out["editions"] if e["found_in"] == "held"]
    assert held and held[0]["cited"] is True


@pytest.mark.parametrize("publishers", ["Penguin", 7, {"a": 1}, None])
def test_a_publisher_field_that_is_not_a_list_is_ignored(publishers):
    assert be._publishers(publishers) is None
    assert "publisher" not in be._from_ol(
        {"key": "/books/OL1M", "publishers": publishers}
    )


@pytest.mark.parametrize("answer", [{"docs": 7}, {"docs": "x"}, [], "x", None])
def test_an_odd_search_answer_finds_no_work(monkeypatch, answer):
    monkeypatch.setattr(
        "src.utils.search_cache.cached_answer",
        lambda src, q, fetch, ttl_days=None: answer,
    )
    assert be._matching_works("cross channel attack", "harrison") == []


@pytest.mark.parametrize("answer", [{"entries": 7}, {"entries": "x"}, [], None])
def test_an_odd_editions_answer_gives_no_edition(monkeypatch, answer):
    monkeypatch.setattr(
        "src.utils.search_cache.cached_answer",
        lambda src, q, fetch, ttl_days=None: answer,
    )
    assert be._work_editions("/works/OL1W") == []


def test_a_reused_duplicate_gets_the_online_copy_and_listing_editions(ol, monkeypatch):
    monkeypatch.setattr(br, "_resolve_book", lambda *a: None)
    monkeypatch.setattr(br, "_find_bookseller", lambda *a, **k: None)
    first = _rec()
    first["editions"] = [
        {
            "found_in": "online",
            "source_url": "https://archive.org/details/x",
            "found_at": 1,
        },
        {
            "found_in": "amazon",
            "source_url": "https://www.amazon.com/dp/1568523793",
            "found_at": 1,
        },
        {"found_in": "held", "title": "first's own held copy", "found_at": 1},
    ]
    first["search_status"] = "not_found"
    second = _rec()
    br._reuse_cached_resolution(second, first)
    kinds = sorted(e["found_in"] for e in second["editions"])
    assert kinds == ["amazon", "online"]  # not the other record's held copy
    assert second["editions"][0] is not first["editions"][0]

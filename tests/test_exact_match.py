"""D37-2 / D37-3: an exact match needs no Grok check and no human review; once we have the book no
other source is searched."""

from unittest import mock

import pytest

from src.enrichment import bibliography_resolver as br
from src.enrichment import exact_match as em

CITED = {"title": "The Battle of the Bulge", "author": "Hugh M. Cole", "year": "1965"}


@pytest.mark.parametrize(
    "candidate,ok",
    [
        ("Battle of the Bulge", True),  # the leading article
        ("THE BATTLE OF THE BULGE!", True),  # case, punctuation
        ("The Battle of the Bulge: The Ardennes Campaign", True),  # main title cited
        ("Battle of the Bulge, The", False),
        ("The Battle of the Bulge 1944", False),
        ("Bulge", False),
    ],
)
def test_the_title_must_be_the_citations(candidate, ok):
    assert em.title_matches(CITED["title"], candidate) is ok


def test_accents_are_ignored_and_an_unknown_title_never_matches():
    assert em.title_matches(
        "Les Américains à Saint-Vith", "Les Americains a Saint Vith"
    )
    assert not em.title_matches("Unknown", "Unknown")
    assert not em.title_matches("", "")


def test_author_and_year_must_match_when_cited():
    exact = {"title": "Battle of the Bulge", "creator": "Cole, Hugh M.", "year": "1965"}
    assert em.match(CITED, exact) == {
        "title": "Battle of the Bulge",
        "author": "cole",
        "year": "1965",
    }
    assert em.match(CITED, {**exact, "creator": "Colee, H."}) is None
    assert em.match(CITED, {**exact, "year": "1966"}) is None
    assert em.match(CITED, {**exact, "year": ""}) is None  # no year: not exact
    no_year = {"title": CITED["title"], "author": "Hugh M. Cole", "year": ""}
    assert em.match(no_year, {**exact, "year": ""})  # the author corroborates


@pytest.mark.parametrize(
    "cited",
    [
        {"title": "The Battle of the Bulge", "author": "", "year": ""},  # a title alone
        {"title": "War", "author": "Cole", "year": ""},  # too few letters
        {
            "title": "Война 1941",
            "author": "Cole",
            "year": "",
        },  # letters lost to normalising
    ],
)
def test_a_title_alone_or_a_too_short_title_is_never_exact(cited):
    cand = {"title": cited["title"], "creator": "Cole", "year": "1965"}
    assert em.match(cited, cand) is None


@pytest.mark.parametrize(
    "author,creator,ok",
    [
        ("John Smith Jr.", "Smith, John", True),
        ("Smith, John, III", "John Smith", True),
        ("John Smith Jr.", "Jr, Adam", False),
        ("Stafford, Jean", "Jean Stafford", True),
    ],
)
def test_surname_suffixes_are_ignored(author, creator, ok):
    cited = {"title": "A Long Enough Title", "author": author, "year": ""}
    cand = {"title": "A Long Enough Title", "creator": creator}
    assert (em.match(cited, cand) is not None) is ok


def test_a_corporate_author_and_a_record_group():
    cited = {
        "title": "Unit Journal",
        "author": "War Department",
        "year": "",
        "record_group": 407,
    }
    cand = {"title": "Unit journal", "creator": "", "record_group": 407}
    assert em.match(cited, {**cand, "creator": "United States. War Department"})
    assert em.match(cited, cand) is None  # the author is cited: it must be there
    cited["author"] = ""
    assert em.match(cited, cand)["record_group"] == 407
    assert em.match(cited, {**cand, "record_group": 338}) is None
    assert em.match(cited, {**cand, "record_group": None}) is None
    cited["record_group"] = None  # a NARA record needs the cited group known
    assert em.match(cited, cand) is None


def test_cited_fields_use_the_citations_own_title():
    entry = {
        "citation": {
            "title": "Cross-Channel Attack",
            "alt_title": "Grok's longer title",
            "author": ["Gordon A. Harrison"],
            "publication_date": "Washington, 1951",
        },
        "record_group": None,
    }
    assert em.cited_fields(entry) == {
        "title": "Cross-Channel Attack",
        "author": "Gordon A. Harrison",
        "year": "1951",
        "record_group": None,
    }


def test_the_first_exact_offer_wins_and_none_outside_a_scope():
    cand = {"title": "Battle of the Bulge", "creator": "Hugh Cole", "year": "1965"}
    assert not em.offer("https://a/1", "archive_org", cand)
    with em.watching(CITED) as slot:
        assert not em.offer("https://a/0", "archive_org", {"title": "Other"})
        assert em.offer("https://a/1", "archive_org", cand)
        assert not em.offer("https://a/2", "gutenberg", cand)
        assert slot["found"]["url"] == "https://a/1"
        assert slot["found"]["source"] == "archive_org"
        assert not em.matches(cand)  # found already


# ---------------- in the resolver ----------------

RECORDS = [
    {
        "url": "https://archive.org/details/x1",
        "title": "Bulge diary",
        "creator": "",
        "year": "",
    },
    {
        "url": "https://archive.org/details/x2",
        "title": "The Battle of the Bulge",
        "creator": "Cole, Hugh M",
        "year": "1965",
    },
]


def _native(monkeypatch, access="download"):
    monkeypatch.setattr(br, "_archive_meta", lambda url: {"archive_org_access": access})
    grok = mock.Mock()
    verified = mock.Mock(return_value=["https://archive.org/details/x1"])
    monkeypatch.setattr(br, "_collect_verified_candidates", verified)
    with em.watching(CITED) as slot:
        got = br._find_in_native_source(
            {}, "q", "t", "Cole", grok, {}, flag="f",
            search_candidates=lambda t, a: list(RECORDS), label="archive_org",
        )  # fmt: skip
    return got, slot, verified


def test_an_exact_archive_org_copy_is_the_only_find_and_asks_no_grok(monkeypatch):
    got, slot, verified = _native(monkeypatch)
    assert got == [("https://archive.org/details/x2", "archive_org")]
    assert slot["found"]["matched"]["year"] == "1965"
    verified.assert_not_called()


def test_a_borrow_only_item_is_never_an_exact_match(monkeypatch):
    got, slot, verified = _native(monkeypatch, access="borrow")
    assert slot["found"] is None
    assert got == [
        ("https://archive.org/details/x1", "archive_org")
    ]  # the usual checks
    assert verified.call_args.args[1] == [(r["url"], r["title"]) for r in RECORDS]


def test_an_exact_match_resolves_the_record_and_stops_the_search(monkeypatch):
    entry = {
        "BibliographyID": "01HX7YZABCDEFGHJKMNPQRSTVW",
        "citation": {
            "title": "The Battle of the Bulge",
            "author": "Hugh M. Cole",
            "publication_date": "1965",
        },
    }
    later = mock.Mock(side_effect=AssertionError("searched after the book was found"))

    def archive(s):
        em.offer("https://archive.org/details/x2", "archive_org", RECORDS[1])
        return [("https://archive.org/details/x2", "archive_org")]

    monkeypatch.setitem(br._SEARCH_ORDER, br.BOOK, (archive, later, later))
    monkeypatch.setattr(
        br,
        "_archive_meta",
        lambda url: {"pdf_url": "https://archive.org/download/x2/x2.pdf"},
    )
    monkeypatch.setattr(br, "_queue_found", later)
    monkeypatch.setattr(br, "_find_in_llm", later)
    monkeypatch.setattr(br, "_log_editions", lambda e, c: None)
    monkeypatch.setattr(br, "_refresh_license", lambda e: None)
    found = br._search_in_order(entry, br.BOOK, "v", "v", "t", mock.Mock(), {})
    assert found == ("", "archive_org")  # nothing to queue
    assert (
        entry["search_status"] == "resolved" and entry["search_source"] == "archive_org"
    )
    assert entry["resource_urls"] == [
        "https://archive.org/details/x2",
        "https://archive.org/download/x2/x2.pdf",
    ]
    [finding] = entry["source_metadata"]["findings"]
    assert finding["verified_by"] == "exact_match" and finding["access"] == "download"
    assert finding["matched"] == {
        "title": "The Battle of the Bulge",
        "author": "cole",
        "year": "1965",
    }
    br._apply_result(entry, (found[0], found[1], None))  # the resolver's next step
    assert entry["search_status"] == "resolved"


def _nara_hit(scans=2, rg=407, title="Unit Journal"):
    record = {
        "title": title,
        "ancestors": [{"levelOfDescription": "recordGroup", "recordGroupNumber": rg}],
        "digitalObjects": [
            {"objectUrl": f"https://catalog.archives.gov/medialive/{i}.jpg"}
            for i in range(scans)
        ],
    }
    return {"_source": {"record": record}, "_id": "123"}


def test_an_exact_nara_record_with_scans_asks_no_grok(monkeypatch):
    monkeypatch.setattr(br, "_extract_na_id", lambda hit: "123")
    grok = mock.Mock()
    monkeypatch.setattr(br, "_verify_nara_match", mock.Mock(side_effect=AssertionError))
    cited = {"title": "Unit Journal", "author": "", "year": "", "record_group": 407}
    with em.watching(cited) as slot:
        url, transient = br._verify_nara_hits(
            [_nara_hit()], "q", "unit journal", "q", grok
        )
    assert url == "https://catalog.archives.gov/id/123" and not transient
    assert slot["found"]["source"] == "nara_catalog"


@pytest.mark.parametrize("hit", [_nara_hit(scans=0), _nara_hit(rg=338)])
def test_a_nara_record_without_scans_or_in_another_group_is_checked_as_before(
    monkeypatch, hit
):
    monkeypatch.setattr(br, "_extract_na_id", lambda h: "123")
    verify = mock.Mock(return_value=False)
    monkeypatch.setattr(br, "_verify_nara_match", verify)
    cited = {"title": "Unit Journal", "author": "", "year": "", "record_group": 407}
    with em.watching(cited) as slot:
        br._verify_nara_hits([hit], "q", "unit journal", "q", mock.Mock())
    assert slot["found"] is None and verify.called


# ---------------- the candidate records ----------------


def test_archive_and_gutendex_candidates_carry_creator_and_year():
    from src.extraction import supplemental_search as ss

    out = []
    ss._append_archive_candidate(
        {
            "identifier": "abc",
            "title": ["T"],
            "creator": ["Cole, Hugh", "Other"],
            "date": "1965-01-01",
        },
        out,
    )
    ss._append_archive_candidate({"identifier": "bad id/.."}, out)
    assert out == [
        {
            "url": "https://archive.org/details/abc",
            "title": "T",
            "creator": "Cole, Hugh; Other",
            "year": "1965-01-01",
        }
    ]
    book = []
    ss._append_gutenberg_candidate(
        {"id": 7, "title": "G", "authors": [{"name": "Twain, Mark"}, "junk"]}, book
    )
    assert book == [
        {
            "url": "https://www.gutenberg.org/ebooks/7",
            "title": "G",
            "creator": "Twain, Mark",
            "year": "",
        }
    ]
    assert ss._as_records([["old", "pair"], {"url": "u", "title": 5}, "x"]) == [
        {"url": "u", "title": "5", "creator": "", "year": ""}
    ]
    assert ss._pairs(out) == [("https://archive.org/details/abc", "T")]


def test_a_gutenberg_candidate_needs_a_numeric_id():
    from src.extraction import supplemental_search as ss

    out = []
    for gid in ("1/../x", "@evil.com", True, None, 12.5):
        ss._append_gutenberg_candidate(
            {"id": gid, "title": "T", "formats": {"text/html": "http://evil/"}}, out
        )
    assert out == []


def test_an_exact_match_only_resolves_to_its_sources_own_url_shape(monkeypatch):
    monkeypatch.setattr(
        br, "_archive_meta", lambda url: {"archive_org_access": "download"}
    )
    rec = dict(RECORDS[1])
    with em.watching(CITED) as slot:
        for url in (
            "https://archive.org/details/x2/../../y",
            "https://evil.example/details/x2",
            "http://archive.org/details/x2",
        ):
            assert not br._offer_exact({**rec, "url": url}, "archive_org")
        assert not br._offer_exact(rec, "gutenberg")  # not a Gutenberg URL
        assert br._offer_exact(rec, "archive_org")
    assert slot["found"]["url"] == rec["url"]


def test_a_record_resolved_exactly_does_not_wait_for_older_finds(monkeypatch):
    entry = {
        "search_status": "resolved",
        "resource_urls": ["https://archive.org/details/x2"],
        "source_metadata": {"findings": [{"verified_by": "exact_match"}]},
    }
    monkeypatch.setattr(br.bibliography_finds, "approved_finds", lambda f: [])
    monkeypatch.setattr(br.bibliography_finds, "still_waiting", lambda f: True)
    br._reconcile_finds(entry, [{"x": 1}])
    assert entry["search_status"] == "resolved"
    entry["source_metadata"]["findings"] = []
    br._reconcile_finds(entry, [{"x": 1}])
    assert entry["search_status"] == "pending"


def test_an_exact_nara_resolution_keeps_its_scan_details(monkeypatch):
    monkeypatch.setattr(
        br.bibliography_finds,
        "nara_download_details",
        lambda url, key, q, grok: {"naId": "123", "object_count": 2},
    )
    monkeypatch.setattr(br, "_log_editions", lambda e, c: None)
    monkeypatch.setattr(br, "_refresh_license", lambda e: None)
    entry = {"_finds_pending": True, "citation": {"title": "Unit Journal"}}
    found = {
        "url": "https://catalog.archives.gov/id/123",
        "source": "nara_catalog",
        "matched": {"title": "Unit Journal", "record_group": 407},
    }
    assert br._apply_exact(entry, found, {"nara_api_key": "k"}) == ("", "nara_catalog")
    assert "_finds_pending" not in entry
    [item] = entry["source_metadata"]["findings"]
    assert (item["naId"], item["digital_objects"]) == ("123", 2)
    assert entry["search_status"] == "resolved"


def test_the_nara_group_comes_from_the_deterministic_lookup(monkeypatch):
    monkeypatch.setattr(br, "_lookup_record_group", lambda text: ("RG 407", 407))
    assert br._cited({"citation": {"title": "T"}}, "AG 319.1")["record_group"] == 407
    monkeypatch.setattr(br, "_lookup_record_group", lambda text: None)
    assert br._cited({"citation": {"title": "T"}}, "x")["record_group"] is None

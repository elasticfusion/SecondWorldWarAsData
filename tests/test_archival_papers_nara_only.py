"""Unpublished archival papers are looked up in NARA only (owner 2026-12-11).

Cross-Channel Attack's bibliography_resolve ran 11.3 h and found 0 of 1,479 citations: CCS/JCS/COS
papers, staff letters, minutes and war diaries are not on the web, yet each was searched through
OpenSERP and archive.org and every result sent to Grok to verify (about 2,776 calls). A citation
with an archival signal and no published-work one now goes to NARA alone: no web search, no
archive.org, no LLM search. A letter quoted in a published book (a page number) is still searched.
"""

import pytest

from src.enrichment import bibliography_resolver as br

PAPERS = [
    "CCS 126th Mtg, 5 Nov 43.",
    "COS (44) 273 (O), Attacks on Rail Targets in Enemy Occupied Territory, 19 Mar 44.",
    "Tenth Monthly Report to SHAEF from SFHQ, London, June 1944, 10 Jul 44. SHAEF SGS file 319.1/10.",
    "*Seekriegsleitung/1.Abtl., KTB 1.-30.VI.44*, 21 Jun 44.",
    "Ltr, Hodges to Gerow, 11 Sep 44, FUSA G-3 file.",
    "2d Plenary Mtg at Cairo, 24 Nov 43. OPD files, Min of SEXTANT Conf.",
]
PUBLISHED = [
    "V Corps Operations in the ETO, p. 256.",
    "Ltr, Eisenhower to Marshall, 10 Jan 44, quoted in Pogue, The Supreme Command, p. 45.",
    "Harrison, Cross-Channel Attack.",
    "",
]


@pytest.mark.parametrize("text", PAPERS)
def test_an_unpublished_archival_paper_is_recognised(text):
    assert br._is_archival_paper(text) is True


@pytest.mark.parametrize("text", PUBLISHED)
def test_a_published_work_or_nothing_is_not_a_paper(text):
    assert br._is_archival_paper(text) is False


@pytest.fixture
def finders(monkeypatch):
    """Record which sources a citation was searched in (none finds anything)."""
    called = []

    def finder(name):
        def find(*a, **k):
            called.append(name)
            return []

        return find

    monkeypatch.setattr(br, "_find_in_nara", finder("nara"))
    monkeypatch.setattr(br, "_find_in_archive_org", finder("archive_org"))
    monkeypatch.setattr(br, "_find_in_openserp", finder("openserp"))
    monkeypatch.setattr(br, "_find_in_gutenberg", finder("gutenberg"), raising=False)
    monkeypatch.setattr(br, "_find_in_llm", finder("llm"))
    return called


def _search(verbatim, kind):
    entry = {"mentions": [{"verbatim_reference": verbatim}], "citation": {}}
    return br._search_in_order(entry, kind, verbatim, verbatim, "", None, {})


@pytest.mark.parametrize("kind", [br.ARCHIVAL, br.BOOK])
def test_a_paper_is_searched_in_nara_only_whatever_its_route(finders, kind):
    assert _search("CCS 126th Mtg, 5 Nov 43.", kind) is None
    assert finders == ["nara"]  # no web search, archive.org or LLM search


def test_a_published_archival_record_keeps_the_full_order(finders):
    _search("V Corps Operations in the ETO, p. 256.", br.ARCHIVAL)
    assert finders[:3] == ["nara", "archive_org", "openserp"]
    assert "llm" in finders  # nothing found: the LLM search is the last resort


def test_the_search_line_says_which_order_was_used(finders, caplog):
    _search("CCS 126th Mtg, 5 Nov 43.", br.ARCHIVAL)
    assert "kind=archival_paper" in caplog.text


@pytest.mark.parametrize("answer", ["YES", "NO", "no.", " Yes "])
def test_a_one_word_verdict_is_not_a_suspiciously_short_answer(answer, caplog):
    from src.grok_client import GrokClient

    GrokClient._log_response_warnings(answer, "stop")
    assert "very short response" not in caplog.text


def test_any_other_short_non_json_answer_is_still_warned(caplog):
    from src.grok_client import GrokClient

    GrokClient._log_response_warnings("I cannot", "stop")
    assert "very short response" in caplog.text


# --- review 2026-12-11 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "FRUS, Conferences at Cairo and Tehran, Conf. 12",
        "Hansard, 5th ser., Ltr of the Prime Minister, Mtg 4",
        "MS # B-441 (Generalleutnant Edgar Feuchtinger, CG *21st Panzer Division*).",
        "Memo, Marshall to King, 3 Mar 43, in United States Army in World War II.",
        "SHAEF G-1 file 704/6, 21 A Gp Casualty Rpts, Vol. II.",
        "OPD files, ch. IV.",
    ],
)
def test_online_collections_and_published_signals_keep_the_full_search(text):
    assert br._is_archival_paper(text) is False


def test_a_paper_typed_as_a_book_gets_no_editions_or_bookseller_search():
    entry = {"mentions": [{"verbatim_reference": "CCS 126th Mtg, 5 Nov 43."}]}
    assert br._is_published_work(entry, "book", False) is False


def test_a_paper_typed_as_a_book_is_resolved_as_an_archive_record():
    entry = {"mentions": [{"verbatim_reference": "CCS 126th Mtg, 5 Nov 43."}]}
    assert br._resolver_for(entry, "book", "", False) is br._resolve_archive
    book = {"mentions": [{"verbatim_reference": "Harrison, Cross-Channel Attack."}]}
    assert br._resolver_for(book, "book", "", False) is br._resolve_book


def test_the_manuscript_pattern_is_linear_on_a_long_run_of_spaces():
    import time

    t = time.perf_counter()
    br._verbatim_looks_citational("MS" + " " * 50000)
    br._is_archival_paper("MS" + " " * 50000)
    assert time.perf_counter() - t < 1.0

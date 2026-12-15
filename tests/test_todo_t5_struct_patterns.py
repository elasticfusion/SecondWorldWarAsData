"""TODO 929: each new archival series pattern in ``_STRUCT_PATTERNS`` matches its example, makes the
text a citation (not "not_citation"), and routes it to NARA only. The same letters in prose do not.
"""

import re

import pytest

from src.enrichment import bibliography_resolver as br

# (pattern index in _ARCHIVAL_PAPER_PATTERNS is looked up by the example it must match)
SERIES = [
    "CCS 151/2, Memo by the US Chiefs",
    "JCS 438/1, 12 Jan 44",
    "COSSAC (44) 9",
    "OPD 381 Security, Sec 3",
    "JIC-12",
    "COS (44) 273 (O)",
    "WP (43) 12",
    "JB 355, Jan 44",
    "ABC-1 Conversations",
    "ABC 337, Argentia",
    "SHAEF-3",
    "OPD files, Min of Conf.",
    "Hist Div files, 12 A Gp.",
    "Cabinet Office files, 1944.",
    "Min of Mtg, 5 Nov 43",
    "Mins of the Mtg, 5 Nov 43",
    "Mins 12, Nov 43",
    "KTB 1.-30.VI.44",
    "Seekriegsleitung KTB's",
    "Conf, 5 Nov 43",
    "Dir 12, Jan 44",
    "Minutes of the Plenary Meeting",
]
PROSE = [
    "SHAEF 1944 planners met in the spring.",
    "the OPD 2 officers",
    "Allied files were captured in the town.",
    "He read the JCS 1944 report.",
    "The ABC 1944 network aired.",
]


def _matching(text):
    return [p for p in br._ARCHIVAL_PAPER_PATTERNS if re.search(p, text)]


@pytest.mark.parametrize("text", SERIES)
def test_each_series_example_matches_a_pattern_and_is_a_citation(text):
    assert _matching(text), text
    assert any(re.search(p, text) for p in br._STRUCT_PATTERNS)
    assert br._verbatim_looks_citational(text) is True
    assert br._looks_like_citation({"mentions": [{"verbatim_reference": text}]})


@pytest.mark.parametrize("text", SERIES)
def test_each_series_example_routes_to_nara_only(text):
    assert br._is_archival_paper(text) is True
    assert br._search_kind(br.BOOK, text) == br.ARCHIVAL_PAPER
    assert br._search_kind(br.ARCHIVAL, text) == br.ARCHIVAL_PAPER


@pytest.mark.parametrize("text", PROSE)
def test_the_same_letters_in_prose_are_not_a_series_citation(text):
    assert _matching(text) == [], text
    assert br._is_archival_paper(text) is False
    assert br._search_kind(br.BOOK, text) == br.BOOK


def test_a_series_paper_with_a_page_number_is_searched_as_the_published_book():
    text = "CCS 151/2, quoted in Pogue, The Supreme Command, p. 45."
    assert br._is_archival_paper(text) is False


def test_the_series_make_an_entry_a_citation_so_it_is_not_not_citation(monkeypatch):
    monkeypatch.setattr(br, "_find_in_nara", lambda *a, **k: [])
    entry = {"mentions": [{"verbatim_reference": "CCS 126th Mtg, 5 Nov 43."}]}
    assert br._looks_like_citation(entry) is True

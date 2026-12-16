"""TODO "Biography provenance" items 7, 8, 12c (owner 2026-12-15): rank is a duplicate signal of
its own; a bare surname's tied best matches are never broken silently; initials match a full name;
a merged record keeps the most complete name and a status that follows its data; one branch
spelling. Cases from the S3 records: General Arnold, Capt. Edgar L. Arnold, Lt. Gen. Henry H.
Arnold; R. D. Rae / Robert D. Rae; Barton / Raymond O. Barton."""

import logging

from src.dedup import find_duplicate_people as f
from src.dedup import merge as M
from src.dedup.rank_grades import grade_gap, grades_of_rank, person_grades


def _p(name, rank="", nationality="USA", mention_rank=None):
    return {
        "name": name,
        "rank": rank,
        "nationality": nationality,
        "event_mentions": [{"rank": mention_rank or rank, "Sub_eventID": name}],
    }


ARNOLD = _p("Arnold", "General")
EDGAR = _p("Edgar L. Arnold", "Capt.")
HENRY = _p("Henry H. Arnold", "Lt. Gen.")


# ---- rank -----------------------------------------------------------------------------------


def test_grades_come_from_the_record_its_mentions_and_profile():
    assert grades_of_rank("Capt.") == {9} and grades_of_rank("Lt. Gen.") == {15}
    assert grades_of_rank("General") == {13, 14, 15, 16}  # any general officer
    assert grades_of_rank("Acting Colonel") == {12}
    assert grades_of_rank("Commissar") == set()
    p = {"rank": "", "event_mentions": [{"rank": "Major"}]}
    p["biographical_profile"] = {"ranks": [{"rank": "Lieutenant Colonel"}]}
    assert person_grades(p) == {10, 11}


def test_a_navy_captain_is_a_colonels_grade():
    navy = {
        "rank": "Captain",
        "biographical_profile": {"ranks": [{"rank": "x", "branch": "U.S. Navy"}]},
    }
    assert person_grades(navy) == {12}


def test_the_general_is_far_from_the_captain_and_close_to_the_lieutenant_general():
    assert grade_gap(ARNOLD, EDGAR) == 4
    assert grade_gap(ARNOLD, HENRY) == 0
    assert grade_gap(ARNOLD, _p("Somebody")) is None  # unknown says nothing


def test_rank_decides_the_arnold_pair():
    """Before: both pairs scored 1.30 and the first file alphabetically (Edgar) won."""
    f.build_surname_stats([ARNOLD, EDGAR, HENRY])
    edgar_r, edgar = f._score_pair(ARNOLD, EDGAR, {})
    henry_r, henry = f._score_pair(ARNOLD, HENRY, {})
    assert any("Rank conflict" in r for r in edgar_r)
    assert "Compatible rank" in henry_r
    assert henry > edgar
    from src.dedup.config import default_dedup_config

    assert edgar < default_dedup_config().candidate_threshold  # not even a candidate


# ---- ties -----------------------------------------------------------------------------------


def test_a_tie_is_kept_for_review_and_said(caplog):
    people = [_p("Arnold"), _p("Edgar L. Arnold"), _p("Henry H. Arnold")]
    pairs = [(0, 1, ["x"], 1.30), (0, 2, ["y"], 1.30)]
    with caplog.at_level(logging.WARNING):
        out = f._limit_single_name_matches(pairs, people)
    assert {(i, j) for i, j, _r, _c in out} == {(0, 1), (0, 2)}
    assert all(f.TIE_REASON in r for _i, _j, r, _c in out)
    assert "OBSERV dedup.surname_tie" in caplog.text


def test_a_clear_best_is_still_the_only_link():
    people = [_p("Arnold"), _p("Edgar L. Arnold"), _p("Henry H. Arnold")]
    pairs = [(0, 1, ["x"], 0.2), (0, 2, ["y"], 1.6)]
    out = f._limit_single_name_matches(pairs, people)
    assert [(i, j) for i, j, _r, _c in out] == [(0, 2)]


def test_tied_candidates_that_are_one_person_are_not_a_tie():
    people = [_p("Marshall"), _p("George Marshall"), _p("George C. Marshall")]
    pairs = [(0, 1, ["x"], 1.3), (0, 2, ["y"], 1.3), (1, 2, ["z"], 2.0)]
    out = f._limit_single_name_matches(pairs, people)
    assert not any(f.TIE_REASON in r for _i, _j, r, _c in out)


# ---- initials -------------------------------------------------------------------------------


def test_initials_match_the_full_name():
    assert f._check_initials("R. D. Rae", "Robert D. Rae", "rae", "rae")[0] == [
        "Initials match"
    ]
    assert f._check_initials("Capt. R. D. Rae", "Robert D. Rae", "rae", "rae")[0]
    assert not f._check_initials("R. D. Rae", "John D. Rae", "rae", "rae")[0]
    assert not f._check_initials("R. D. Rae", "R. D. Rae", "rae", "rae")[
        0
    ]  # nothing to add
    assert not f._check_initials("R. D. Rae", "Robert D. Ray", "rae", "ray")[0]


def test_the_rae_records_now_pair():
    r_d, robert = _p("R. D. Rae", "Captain"), _p("Robert D. Rae", "Capt.")
    f.build_surname_stats([r_d, robert])
    reasons, score = f._score_pair(r_d, robert, {})
    assert "Initials match" in reasons and "Compatible rank" in reasons
    from src.dedup.config import default_dedup_config

    assert score >= default_dedup_config().candidate_threshold


# ---- merges ---------------------------------------------------------------------------------


def test_the_merged_record_takes_the_more_complete_name(caplog):
    assert M.fuller_name("Barton", "Raymond O. Barton") == "Raymond O. Barton"
    assert M.fuller_name("General Arnold", "Henry H. Arnold") == "Henry H. Arnold"
    assert M.fuller_name("Raymond O. Barton", "Barton") == "Raymond O. Barton"
    assert M.fuller_name("Barton", "Raymond O. Burton") == "Barton"  # another surname
    assert (
        M.fuller_name("John Smith", "Walter Bedell Smith") == "John Smith"
    )  # not a subset
    person = {"name": "Barton", "aliases": ["Raymond O. Barton"]}
    with caplog.at_level(logging.INFO):
        M._take_fuller_name(person, "Raymond O. Barton")
    assert person["name"] == "Raymond O. Barton" and person["aliases"] == ["Barton"]
    assert "OBSERV dedup.name_completed" in caplog.text


def test_the_merged_status_follows_the_data():
    barton = {
        "enrichment_status": "not_found",
        "biographical_profile": {
            "birth_date": "1889-08-22",
            "biography_sources": [{"source": "Wikipedia", "page": "p"}],
        },
    }
    M._settle_status(barton)
    assert barton["enrichment_status"] == "enriched"
    empty = {"enrichment_status": "not_found", "biographical_profile": {}}
    M._settle_status(empty)
    assert empty["enrichment_status"] == "not_found"


def test_one_branch_spelling():
    from src.extraction.people import _deduplicate_ranks

    ranks = [
        {"rank": "Major General", "branch": "U.S. Army", "date": None},
        {"rank": "Major General", "branch": "United States Army", "date": None},
    ]
    assert _deduplicate_ranks(ranks) == [
        {"rank": "Major General", "branch": "U.S. Army", "date": None}
    ]


# ---- review (2026-12-15) --------------------------------------------------------------------


def test_a_promotion_across_full_names_is_not_a_conflict():
    lt_col = _p("Dwight D. Eisenhower", "Lt. Col.")
    general = _p("Dwight D. Eisenhower", "General of the Army")
    f.build_surname_stats([lt_col, general])
    reasons, _ = f._score_pair(lt_col, general, {})
    assert not any("Rank conflict" in r for r in reasons)


def test_rank_words_and_joined_initials():
    assert f._given_tokens("Brig. Gen. R. D. Rae") == ["r", "d"]
    assert f._given_tokens("H.H. Arnold") == ["h", "h"]
    assert f._given_tokens("Major Major") == []  # the surname is never a rank word
    assert f._check_initials("Brig. Gen. R. D. Rae", "Robert D. Rae", "rae", "rae")[0]
    assert f._check_initials("H.H. Arnold", "Henry Harley Arnold", "arnold", "arnold")[
        0
    ]


def test_the_adopted_name_carries_no_rank():
    assert (
        M.fuller_name("Henry Arnold", "Lt. Gen. Henry H. Arnold") == "Henry H. Arnold"
    )
    assert M.fuller_name("Major", "John Major") == "John Major"  # a surname, not a rank


def test_a_source_less_birth_date_does_not_make_a_merge_enriched():
    book_only = {
        "enrichment_status": "not_found",
        "biographical_profile": {"birth_date": "1889-08-22"},
    }
    M._settle_status(book_only)
    assert book_only["enrichment_status"] == "not_found"
    sourced = {
        "enrichment_status": "not_found",
        "biographical_profile": {
            "biography_sources": [{"source": "Wikipedia", "page": "p"}]
        },
    }
    M._settle_status(sourced)
    assert sourced["enrichment_status"] == "enriched"


def test_the_tie_margin_comes_from_the_config(monkeypatch):
    from src.dedup.config import default_dedup_config

    cfg = default_dedup_config()
    cfg.tie_margin = 0.5
    seen = {}
    real = f._limit_single_name_matches

    def spy(pairs, data, margin=0.1):
        seen["margin"] = margin
        return real(pairs, data, margin)

    monkeypatch.setattr(f, "_limit_single_name_matches", spy)
    people = [_p("Arnold", "General"), _p("Henry H. Arnold", "Lt. Gen.")]
    for i, p in enumerate(people):
        p["_filename"] = f"{i}.json"
    f._build_pairwise_matches(people, set(), {}, None, None, cfg=cfg)
    assert seen["margin"] == 0.5


def test_a_missing_branch_is_safe():
    from src.extraction.people import _normalize_branch

    assert _normalize_branch(" United States Army ") == "U.S. Army"
    assert _normalize_branch(None) is None


# ---- second review: multi-word ranks (2026-12-15) ------------------------------------------


def test_multi_word_ranks_come_off_names():
    assert M.fuller_name("Eisenhower", "General of the Army Dwight D. Eisenhower") == (
        "Dwight D. Eisenhower"
    )
    assert (
        M.fuller_name("Nimitz", "Fleet Admiral Chester W. Nimitz")
        == "Chester W. Nimitz"
    )
    assert M.fuller_name("Rundstedt", "Generaloberst Gerd von Rundstedt") == (
        "Gerd von Rundstedt"
    )
    assert M.fuller_name("Henry Arnold", "Henry H. Arnold Jr.") == "Henry H. Arnold Jr."


def test_a_multi_word_rank_is_not_a_given_name():
    assert f._given_tokens("Gen. of the Army Dwight D. Eisenhower") == ["dwight", "d"]
    assert f._given_tokens("Fleet Admiral Chester Nimitz") == ["chester"]
    assert not f._namesake_risk("Fleet Admiral Chester Nimitz", "Chester W. Nimitz")
    assert f._namesake_risk("John Smith", "Walter Bedell Smith")


def test_award_entries_skip_multi_word_ranks():
    from src.extraction import award_lists as al

    assert al._first_given_initial("Lt. Col. William L. (P)") == "w"
    assert al._first_given_initial("Brig. Gen. Robert D.") == "r"


def test_hyphenated_and_unspaced_ranks_come_off_names():
    # British sources write "Lieutenant-General", "Air Vice-Marshal"; the name keeps no rank
    assert M.fuller_name("Montgomery", "Lieutenant-General Bernard Montgomery") == (
        "Bernard Montgomery"
    )
    assert M.fuller_name("Park", "Air Vice-Marshal Keith Park") == "Keith Park"
    assert M.fuller_name("Arnold", "Lt.Gen. Henry H. Arnold") == "Henry H. Arnold"
    assert grades_of_rank("Lieutenant-General") == grades_of_rank("Lieutenant General")
    assert f._given_tokens("Lieutenant-General Bernard Montgomery") == ["bernard"]
    assert not f._namesake_risk(
        "B. Montgomery", "Lieutenant-General Bernard Montgomery"
    )


def test_a_hyphenated_surname_is_not_a_rank():
    assert (
        M.fuller_name("Smith-Dorrien", "Horace Smith-Dorrien") == "Horace Smith-Dorrien"
    )


def test_a_merge_spells_out_initials():
    # R. D. Rae (la Fiere causeway) merged with Robert D. Rae (Appendix I) keeps the full name
    person = {"name": "R. D. Rae", "aliases": []}
    M._take_fuller_name(person, "Capt. Robert D. Rae")
    assert person["name"] == "Robert D. Rae" and person["aliases"] == ["R. D. Rae"]

"""People-group pairs that are certainly different are settled before Grok (2026-12-09: Phase 2
asked Grok live about "Company G vs Company K", "1 Corps vs V Corps", "101st Airborne Division
vs airborne division"...). The rules only ever say DIFFERENT; they never merge."""

import pytest

from src.dedup import find_related_groups as fr


def _g(name, country=None):
    return {"group_name": name, "country_of_origin": country, "GroupID": name}


@pytest.mark.parametrize(
    "a,b",
    [
        ("Company G", "Company K"),
        (
            "Company G, 2d Battalion, 16th Infantry",
            "Company H, 2d Battalion, 16th Infantry",
        ),
        ("Task Force O", "Task Force U"),
        ("1 Corps", "V Corps"),  # Arabic and Roman compared as numbers
        ("I SS Panzer Corps", "II SS Panzer Corps"),
        ("I SS Panzer Corps", "XLVII Panzer Corps"),
        ("101st Airborne Division", "airborne division"),  # one unit vs a kind of unit
        ("1 Corps", "corps"),
        ("Company G", "company"),
        ("506th Parachute Regiment", "parachute regiments"),
    ],
)
def test_certainly_different_pairs_never_reach_grok(a, b):
    assert fr._should_skip_pair(_g(a), _g(b), a, b)


@pytest.mark.parametrize(
    "a,b",
    [
        ("I Corps", "1 Corps"),  # the same number written two ways
        ("British Second Army", "2nd British Army"),
        ("Third U.S. Army", "Third Army"),
        ("Army Air Force", "Army Air Forces"),  # two generic names: never ruled on
        ("British division", "British divisions"),
        ("Panzer Lehr Division", "130th Panzer Lehr Division"),  # "Lehr" names one unit
        (
            "Company A",
            "A Company",
        ),  # review 2026-12-09: the article "a" is not a generic word
        ("Battery A", "A Battery"),
        (
            "2nd Armored Division",
            "2nd Armored Division (1944)",
        ),  # a year is not a unit id
        (
            "Company G, 2nd Battalion, 16th Infantry",
            "Company G, 16th Infantry",
        ),  # ids nest
        ("CIVIC Corps", "V Corps"),  # "CIVIC" is not a Roman numeral
    ],
)
def test_possible_duplicates_are_left_for_grok(a, b):
    assert not fr._should_skip_pair(_g(a), _g(b), a, b)


def test_the_same_number_in_two_armies_is_never_taken_for_one_unit():
    """Owner 2026-12-09: "be cautious about nationality - 2nd division (us) vs 2nd division (fr)".
    Equal numbers are never a rule for SAME: with both countries known and the names alike, the
    pair goes to Grok with both countries in its prompt; nothing here merges it."""
    us, fr_ = _g("2nd Division", "USA"), _g("2nd Division", "FRA")
    assert not fr._should_skip_pair(us, fr_, "2nd Division", "2nd Division")
    assert not fr._different_unit_identifiers("2nd Division", "2nd Division")


def test_a_missing_country_is_not_the_same_country():
    """Only two KNOWN, different countries rule a pair out: the same names are ruled out with
    USA/DEU and left for Grok when one country is missing."""
    a, b = "Seventh Army", "Seventh Armee Oberkommando"
    assert fr._similarity_ratio(a, b) < 0.90
    assert fr._should_skip_pair(_g(a, "USA"), _g(b, "DEU"), a, b)
    assert not fr._should_skip_pair(_g(a, "USA"), _g(b), a, b)


@pytest.mark.parametrize(
    "numeral,value", [("I", 1), ("V", 5), ("XIX", 19), ("XLVII", 47), ("LXXXIV", 84)]
)
def test_roman_numerals(numeral, value):
    assert fr._VALID_ROMAN.fullmatch(numeral) and fr._roman_value(numeral) == value


@pytest.mark.parametrize("word", ["CIVIC", "IIII", "IL", "VX"])
def test_words_that_are_not_roman_numerals(word):
    assert not fr._VALID_ROMAN.fullmatch(word)


def test_a_pair_the_rules_cannot_settle_is_asked_and_counted(
    tmp_path, monkeypatch, caplog
):
    import json
    import logging

    for i, name in enumerate(["British Second Army", "2nd British Army"]):
        (tmp_path / f"g{i}.json").write_text(
            json.dumps({"GroupID": f"G{i}", "group_name": name, "group_type": "army"})
        )
    asked = []
    monkeypatch.setattr(
        fr,
        "_verify_duplicate_with_llm",
        lambda *a: asked.append(a)
        or {"relationship": "TRUE_DUPLICATE", "confidence": 0.9},
    )
    monkeypatch.setattr(fr, "GrokClient", lambda **k: object())
    with caplog.at_level(logging.INFO):
        fr.find_related_groups(tmp_path, use_llm_verification=True)
    assert len(asked) == 1 and "asked_grok=1" in caplog.text


def test_the_pre_filter_reports_how_many_pairs_went_to_grok(
    tmp_path, monkeypatch, caplog
):
    import json
    import logging

    for i, name in enumerate(["Company G", "Company K", "company"]):
        (tmp_path / f"g{i}.json").write_text(
            json.dumps(
                {"GroupID": f"G{i}", "group_name": name, "group_type": "company"}
            )
        )
    asked = []
    monkeypatch.setattr(
        fr,
        "_verify_duplicate_with_llm",
        lambda *a: asked.append(a) or {"relationship": "PARALLEL"},
    )
    monkeypatch.setattr(fr, "GrokClient", lambda **k: object())
    with caplog.at_level(logging.INFO):
        fr.find_related_groups(tmp_path, use_llm_verification=True)
    assert not asked  # every pair here is settled by the rules
    assert "OBSERV dedup.related_groups_prefilter status=ok" in caplog.text
    assert "asked_grok=0" in caplog.text


def test_a_company_written_letter_first_is_the_same_letter():
    assert (
        fr._unit_ids("A Company")[1] == fr._unit_ids("Company A")[1] == frozenset("a")
    )
    assert fr._unit_ids("a company")[1] == frozenset()  # the article, not a designator
    assert fr._should_skip_pair(
        _g("A Company"), _g("B Company"), "A Company", "B Company"
    )

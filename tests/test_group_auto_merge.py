"""Which duplicate groups merge without a person (src/dedup/exact_match; owner 2026-11-25, D3).

Before: units auto-merged on the canonical unit key ("9th Division" = "Ninth Infantry Division",
"Screaming Eagles" = "101st Airborne Division") and any group whose names matched after
transliteration merged (a surname alone included). Now only exact names, an exact alias, or a
full-name transliteration with no conflicting fact merge; everything else goes to the Dedup Review UI.
"""

import pytest

from src.dedup import exact_match as X


def _g(name, **facts):
    return {"name": name, **facts}


@pytest.mark.parametrize(
    "names",
    [
        ["9th Division", "Ninth Infantry Division"],
        ["Screaming Eagles", "101st Airborne Division"],
        ["VII Corps", "7th Corps"],
        ["9th Armored Division", "9th Infantry Division"],
    ],
)
def test_a_unit_key_match_is_left_for_review(names):
    rule, why = X.auto_merge_rule([_g(n) for n in names], "people_groups")
    assert rule is None and "not an exact" in why


def test_exact_names_merge():
    assert X.auto_merge_rule(
        [_g("2nd Armored Division"), _g("2nd  armored *Division*")], "people_groups"
    ) == (X.EXACT, "")


def test_a_conflicting_nationality_is_left_for_review():
    rule, why = X.auto_merge_rule(
        [
            _g("2nd Armored Division", nationality="USA"),
            _g("2nd Armored Division", nationality="Germany"),
        ],
        "people_groups",
    )
    assert rule is None and why == "conflicting nationality"


def test_a_bare_combat_command_is_never_merged_on_its_name():
    """Every armored division has a CCB: the name alone does not say which."""
    rule, why = X.auto_merge_rule(
        [_g("Combat Command B"), _g("Combat Command B")], "people_groups"
    )
    assert rule is None and "underspecified" in why


def test_an_exact_alias_merges():
    rule, _ = X.auto_merge_rule(
        [
            _g("101st Airborne Division", aliases=["Screaming Eagles"]),
            _g("Screaming Eagles"),
        ],
        "people_groups",
    )
    assert rule == X.ALIAS


# --- people: R1 transliteration ------------------------------------------------------------


def _p(name, **facts):
    return {"name": name, **facts}


def test_a_full_name_transliteration_merges():
    rule, _ = X.auto_merge_rule([_p("Karl Dönitz"), _p("Karl Doenitz")], "people")
    assert rule == X.TRANSLITERATION


def test_a_surname_only_transliteration_is_left_for_review():
    rule, why = X.auto_merge_rule([_p("Dönitz"), _p("Doenitz")], "people")
    assert rule is None and "not an exact" in why


@pytest.mark.parametrize(
    "a,b,fact",
    [
        ({"nationality": "German"}, {"nationality": "Austrian"}, "nationality"),
        ({"side": "axis"}, {"side": "allied"}, "side"),
        (
            {"biographical_profile": {"birth_date": "1891-09-16"}},
            {"biographical_profile": {"birth_date": "1901-01-01"}},
            "biographical_profile.birth_date",
        ),
    ],
)
def test_a_conflicting_fact_stops_a_transliteration_merge(a, b, fact):
    rule, why = X.auto_merge_rule(
        [_p("Karl Dönitz", **a), _p("Karl Doenitz", **b)], "people"
    )
    assert rule is None and why == f"conflicting {fact}"


def test_a_missing_fact_is_not_a_conflict():
    rule, _ = X.auto_merge_rule(
        [_p("Karl Dönitz", nationality="German"), _p("Karl Doenitz")], "people"
    )
    assert rule == X.TRANSLITERATION


def test_every_member_must_link_to_the_first():
    rule, _ = X.auto_merge_rule(
        [_p("Karl Dönitz"), _p("Karl Doenitz"), _p("Erich Raeder")], "people"
    )
    assert rule is None


def test_places_and_equipment_use_their_own_facts():
    assert X.auto_merge_rule(
        [
            {"current_name": "Saint-Lô", "country": "France"},
            {"current_name": "Saint-Lo", "country": "France"},
        ],
        "places",
    ) == (X.TRANSLITERATION, "")
    rule, why = X.auto_merge_rule(
        [
            {"canonical_name": "Panther", "country_of_origin": "Germany"},
            {"canonical_name": "Panther", "country_of_origin": "USA"},
        ],
        "equipment",
    )
    assert rule is None and why == "conflicting country_of_origin"

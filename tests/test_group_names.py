"""Name rules of the people_groups review (owner 2026-12-16): hyphens, chart residue, place,
operation, title and commander-force names (src/extraction/group_names)."""

import pytest

from src.extraction import group_names as gn

VOCAB = gn.text_vocab(
    "the commanding admiral and the naval commanders; the Kanalkueste coast"
)


@pytest.mark.parametrize(
    "before, after",
    [
        ("COM-MANDING ADMIRAL. ATLANTIC COAST", "COMMANDING ADMIRAL. ATLANTIC COAST"),
        (
            "naval com-manders brittany loire gascony",
            "naval commanders brittany loire gascony",
        ),
        (
            "NAVAL COM-MANDERS PAS-DE-CALAIS SOMME-SEINE",
            "NAVAL COMMANDERS PAS-DE-CALAIS SOMME-SEINE",
        ),
    ],
)
def test_a_line_break_hyphen_is_closed_up(before, after):
    assert gn.rejoin_linebreak_hyphens(before, VOCAB) == after


@pytest.mark.parametrize(
    "real",
    [
        "U-Boats",
        "S-Boote",
        "Leigh-Mallory",
        "Anglo-Canadian",
        "Commander-in-Chief",
        "inter-allied staff",
        "G-2",
    ],
)
def test_a_real_hyphen_stays(real):
    assert gn.rejoin_linebreak_hyphens(real, VOCAB) == real


def test_a_compound_of_two_words_the_book_prints_stays_while_the_broken_word_is_closed():
    vocab = gn.text_vocab("kanal kueste kanalkueste commanding")
    assert (
        gn.rejoin_linebreak_hyphens("COM-MANDING ADMIRAL. KANAL-KUESTE", vocab)
        == "COMMANDING ADMIRAL. KANAL-KUESTE"
    )


def test_a_word_the_book_prints_unbroken_is_rejoined_without_a_known_list():
    assert (
        gn.rejoin_linebreak_hyphens("the regi-mental staff", {"regimental"})
        == "the regimental staff"
    )
    assert (
        gn.rejoin_linebreak_hyphens("the regi-mental staff", set())
        == "the regi-mental staff"
    )


def test_a_name_without_a_hyphen_or_not_text_is_returned_as_is():
    assert gn.rejoin_linebreak_hyphens("XV Corps", VOCAB) == "XV Corps"
    assert gn.rejoin_linebreak_hyphens(None, VOCAB) is None  # type: ignore[arg-type]


def test_chart_residue_is_the_name_plus_dot_leaders_only():
    assert gn.is_chart_residue("Coast Artillery . . . . .", "Coast Artillery")
    assert gn.is_chart_residue("Infantry ......... 12", "Infantry")
    assert not gn.is_chart_residue(
        "Coast Artillery", "Coast Artillery"
    )  # a bare name has no leaders
    assert not gn.is_chart_residue("The Coast Artillery... held", "Coast Artillery")
    assert not gn.is_chart_residue(None, "Coast Artillery")


@pytest.mark.parametrize(
    "name", ["Colleville strong point", "WN 62", "Fort du Roule", "bunker 4"]
)
def test_a_fortified_place_name(name):
    assert gn.is_place_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "garrison of Fort du Roule",
        "Fortress Battalion",
        "4th Division strongpoint",
        "XV Corps",
    ],
)
def test_a_unit_that_names_a_place_is_not_a_place(name):
    assert not gn.is_place_name(name)


@pytest.mark.parametrize("name", ["Operation Cobra", "OVERLORD plan", "Op. Torch"])
def test_an_operation_name(name):
    assert gn.is_operation_name(name)


@pytest.mark.parametrize("name", ["OVERLORD", "NEPTUNE", "BOLERO", "Greif", "Torch"])
def test_a_bare_code_name_is_an_operation_only_with_operation_context(name):
    assert not gn.is_operation_name(name)
    assert not gn.is_operation_name(name, "the ship sailed home")
    for quote in (
        f"Operation {name} began",
        f"the {name} plan",
        f"{name} forces crossed",
        f"The {name} landings",
    ):
        assert gn.is_operation_name(name, quote), quote


@pytest.mark.parametrize(
    "name",
    [
        "OVERLORD command",
        "BOLERO Combined Committees",
        "Operations Division",
        "Market",
        "Operation Group",
    ],
)
def test_a_body_named_after_an_operation_is_not_an_operation(name):
    assert not gn.is_operation_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "Supreme Commander",
        "Supreme Allied Commander",
        "Commander-in-Chief, AEAF",
        "Commander in Chief in the West",
        "CMDR. U-BOATS WEST",
        "C IN C U-BOATS",
        "Chief of the Imperial General Staff",
        "chief of staff to an unnamed supreme commander",
        "COMMANDING ADMIRAL. ATLANTIC COAST",
        "Third Army Commander",
    ],
)
def test_a_title_is_a_title(name):
    assert gn.is_title_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "Combined Commanders",
        "Joint Chiefs of Staff",
        "Office of the Chief of Staff",
        "Chiefs of Staff Committee",
        "Supreme Headquarters",
        "Supreme Headquarters Allied Expeditionary Force",
        "COM-MANDING ADMIRAL. ATLANTIC COAST",  # broken: closed up first (the caller's order)
    ],
)
def test_a_body_is_not_a_title(name):
    assert not gn.is_title_name(name)


def test_the_command_a_title_heads():
    assert gn.title_command_name("Commander-in-Chief, AEAF") == "AEAF"
    assert gn.title_command_name("C IN C U-BOATS") == "U-BOATS"
    assert gn.title_command_name("Supreme Commander") is None


def test_a_force_named_after_its_commander():
    cf = gn.parse_commander_force("Col. George V. Millett's group")
    assert cf == {
        "rank": "Col",
        "given": ["george", "v"],
        "surname": "Millett",
        "noun": "group",
    }
    assert gn.parse_commander_force("Colonel Timmes' force")["surname"] == "Timmes"
    assert gn.parse_commander_force("Shanley's force")["rank"] is None
    assert gn.parse_commander_force("Admiral Krancke's forces")["noun"] == "forces"


@pytest.mark.parametrize(
    "name",
    ["2d Battalion's men", "Leigh-Mallory's tactical air forces", "XV Corps", None],
)
def test_not_a_commander_force(name):
    assert gn.parse_commander_force(name) is None


# ---- review fixes: M3 places, W2 commander forces, S4 leaders ------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "Fort Garry Horse",
        "Fort Benning Infantry School",
        "Bunker Hill Rifles",
        "Casemate Battery",
        "Fort Sill Artillery Depot",
        "Fort Dix Detachment",
    ],
)
def test_a_unit_with_a_place_word_is_not_a_place_and_not_flagged(name):
    assert gn.place_verdict(name) is None and not gn.is_place_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "Colleville strong point",
        "Fort Bragg",
        "WN 62",
        "Fort du Roule",
        "Bunker Hill",
        "STRONG POINT COLLEVILLE",
        "Widerstandsnest 62",
        "Merville battery position",
    ],
)
def test_a_place_word_with_just_a_proper_noun_is_a_place(name):
    assert gn.place_verdict(name) == "place"


def test_a_place_word_with_other_words_is_uncertain_not_a_place():
    assert gn.place_verdict("Pointe du Hoc concrete bunkers area") == "uncertain"
    assert not gn.is_place_name("Pointe du Hoc concrete bunkers area")
    assert gn.place_verdict("XV Corps") is None and gn.place_verdict(None) is None


@pytest.mark.parametrize(
    "name", ["Germany's forces", "Wehrmacht's men", "Rangers' force", "German's force"]
)
def test_a_nation_or_organisation_or_plural_unit_has_no_commander(name):
    assert gn.parse_commander_force(name) is None


def test_a_person_still_has_a_commander_force():
    assert gn.parse_commander_force("Colonel Millett's force")["surname"] == "Millett"


def test_leaders_are_anchored_on_the_leader_character_and_a_long_quote_is_not_scanned():
    assert gn.is_chart_residue("Infantry . . . . . 12", "Infantry")
    assert gn.is_chart_residue("Infantry.....12", "Infantry")
    long_quote = "Infantry " + ". " * 2000
    assert not gn.is_chart_residue(long_quote, "Infantry")  # over the cap: not scanned
    import time

    t = time.time()
    gn.is_chart_residue("Infantry" + " " * 1900 + "x", "Infantry")
    assert time.time() - t < 0.5  # no quadratic backtracking on whitespace

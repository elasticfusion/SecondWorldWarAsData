"""Map unit labels are military notation (owner 2026-12-16): the unit's name, the part of it shown
and its commander are taken apart, and what does not read cleanly names no unit."""

import pytest

from src.extraction.map_unit_label import (
    commander_in,
    creatable,
    ordinal,
    parse_unit_label,
)

# (label, echelon, branch) -> (designation, sub_unit, person)
CASES = [
    # the owner's examples (S3 review 2026-12-16)
    (
        ("Elms 507th Col Millett", "battalion", "airborne"),
        ("507th", "elements", "Col Millett"),
    ),
    (("XX 4", "division", "infantry"), ("4th Division", None, None)),
    (("XX 82", "division", "airborne"), ("82d Airborne Division", None, None)),
    (("XX 101", "division", "airborne"), ("101st Airborne Division", None, None)),
    (("XXX 8", "division", None), ("VIII Corps", None, None)),
    (("XXX 30", None, None), ("XXX Corps", None, None)),
    (("K 116", "company", "infantry"), ("116th Infantry", "Company K", None)),
    (("G/327", "battalion", "airborne"), ("327th", "Company G", None)),
    (("I 175", "regiment", "infantry"), ("175th Infantry", "Company I", None)),
    (
        ("TF 175th Inf", "task_force", "infantry"),
        ("175th Infantry", "task force", None),
    ),
    (("TF/175", None, "infantry"), ("175th Infantry", "task force", None)),
    (("505 Prcht", "regiment", "airborne"), ("505th Parachute Infantry", None, None)),
    (("II Prcht", "corps", "airborne"), ("II Parachute Corps", None, None)),
    (("XXX II Prcht", "corps", "airborne"), ("II Parachute Corps", None, None)),
    (("Lehr (-)", "division", "armored"), ("Panzer Lehr", "minus detachments", None)),
    (("LEHR", "division", "armored"), ("Panzer Lehr", None, None)),
    (("XX LEHR", "division", "armored"), ("Panzer Lehr", None, None)),
    (
        ("Remnants 352d Inf Div", "division", "infantry"),
        ("352d Infantry Division", "remnants", None),
    ),
    (("Lt Col Strayer", "battalion", "airborne"), (None, None, "Lt Col Strayer")),
    (("Col. Millett", "battalion", "airborne"), (None, None, "Col Millett")),
    (("Gen. Gavin", "division", "airborne"), (None, None, "Gen Gavin")),
    (("V U.S. CORPS", "corps", None), ("V Corps", None, None)),
    (("VII U.S. CORPS", "corps", None), ("VII Corps", None, None)),
    (("SECOND Br.", "army", None), ("Second British Army", None, None)),
    (("SECOND Br. XXXX", "army", None), ("Second British Army", None, None)),
    (("FIRST U.S.", "army", None), ("First U.S. Army", None, None)),
    # battalions, commanders beside a battalion, qualifiers
    (("2/507", "battalion", "airborne"), ("507th", "2d Battalion", None)),
    (
        ("2/507 (Lt Col Timmes)", "battalion", "airborne"),
        ("507th", "2d Battalion", "Lt Col Timmes"),
    ),
    (
        ("Lt Col Cassidy 1/502", "battalion", "airborne"),
        ("502d", "1st Battalion", "Lt Col Cassidy"),
    ),
    (
        ("3/501 Prcht", "battalion", "airborne"),
        ("501st Parachute Infantry", "3d Battalion", None),
    ),
    (
        ("G 116 (-)", "company", "infantry"),
        ("116th Infantry", "Company G, minus detachments", None),
    ),
    (("A/70", "company", "artillery"), ("70th Artillery", "Battery A", None)),
    (
        ("Fwd Elms KG Heintz", None, None),
        ("Kampfgruppe Heintz", "forward elements", None),
    ),
    (("Elms 916th Inf", "regiment", "infantry"), ("916th Infantry", "elements", None)),
    (("1st Bn", "battalion", "airborne"), (None, "1st Battalion", None)),
    # abbreviations
    (
        ("101st Abn Div (-)", "division", "airborne"),
        ("101st Airborne Division", "minus detachments", None),
    ),
    (
        ("6th Br. Abn. Div (-)", "division", "airborne"),
        ("6th British Airborne Division", "minus detachments", None),
    ),
    (("327 Gli", "regiment", "airborne"), ("327th Glider Infantry", None, None)),
    (("3d Cdn. Div", "division", "infantry"), ("3d Canadian Division", None, None)),
    (("1 SS Pz", "division", "armored"), ("1st SS Panzer Division", None, None)),
    (("30 Br. CORPS", "corps", None), ("XXX British Corps", None, None)),
    (("4TH INF DIV", "division", "infantry"), ("4th Infantry Division", None, None)),
    (
        ("22nd", "regiment", "infantry"),
        ("22nd Infantry", None, None),
    ),  # the label's own form
    (("22d Inf.", "regiment", "infantry"), ("22d Infantry", None, None)),
    # ordinary names pass through unchanged
    (("Kampfgruppe Heintz", None, None), ("Kampfgruppe Heintz", None, None)),
    (("KAMPFGRUPPE HEINTZ", None, None), ("Kampfgruppe Heintz", None, None)),
    (
        ("505th Parachute Infantry", "regiment", "airborne"),
        ("505th Parachute Infantry", None, None),
    ),
    (
        ("4th Infantry Division", "division", "infantry"),
        ("4th Infantry Division", None, None),
    ),
    (("502 PIR", "regiment", "airborne"), ("502 PIR", None, None)),
    (("VII Corps", "corps", None), ("VII Corps", None, None)),
    # nothing safe to name: no designation
    (("116", "regiment", "infantry"), (None, None, None)),  # a bare number names a size
    (("1(+)", "division", "infantry"), (None, "reinforced", None)),
    (("2 XX 1", "division", "infantry"), (None, None, None)),  # two numbers
    (
        ("1st and 2d Bns 501st Prcht Inf, 3d Bn 506th Prcht Inf", "battalion", None),
        (None, None, None),
    ),
    (("2/505, 2/8", "battalion", "airborne"), (None, None, None)),
    (("A 2 Rn", "company", "infantry"), (None, None, None)),  # an unknown abbreviation
    (("Gruppe Elms", None, None), (None, "elements", None)),  # one plain word
    (("TF A", None, None), (None, "task force", None)),
    (("5 Rgt(+)", "regiment", None), (None, "reinforced", None)),  # a size, not a unit
    (("", None, None), (None, None, None)),
    ((None, None, None), (None, None, None)),
]


@pytest.mark.parametrize("args,want", CASES, ids=[str(c[0][0]) for c in CASES])
def test_a_label_is_read_as_notation(args, want):
    got = parse_unit_label(*args)
    assert (got.designation, got.sub_unit, got.person) == want
    assert got.raw == (args[0] or "")


@pytest.mark.parametrize(
    "n,want",
    [
        (1, "1st"),
        (2, "2d"),
        (3, "3d"),
        (4, "4th"),
        (11, "11th"),
        (12, "12th"),
        (13, "13th"),
        (22, "22d"),
        (82, "82d"),
        (101, "101st"),
        (111, "111th"),
        (352, "352d"),
    ],
)
def test_ordinals(n, want):
    assert ordinal(n) == want


def test_a_corps_symbol_beside_a_roman_numeral_is_the_numeral():
    # "XX Corps" is the 20th Corps, not a division symbol before the word Corps
    assert parse_unit_label("XX Corps", "corps").designation == "XX Corps"
    assert parse_unit_label("XXX Corps", "corps").designation == "XXX Corps"


def test_the_symbol_echelon_wins_over_the_vision_echelon():
    # the vision said "division" for XXX 8; the notation says corps
    assert parse_unit_label("XXX 8", "division", None).designation == "VIII Corps"


def test_a_person_in_the_label_is_never_a_group():
    got = parse_unit_label("Lt Col Strayer", "battalion", "airborne")
    assert got.designation is None and got.person == "Lt Col Strayer"


@pytest.mark.parametrize(
    "text,want",
    [
        ("commander: Col Millett", "Col Millett"),
        ("Commander - Brig. Gen. Gavin", "Brig Gen Gavin"),
        ("Col Millett", None),  # only text that says "commander" is read
        ("commander: unknown", None),
        (None, None),
    ],
)
def test_the_commander_in_additional_information(text, want):
    assert commander_in(text) == want


@pytest.mark.parametrize(
    "name,ok",
    [
        ("507th", False),
        ("XX", False),
        ("4th Division", True),
        ("VII Corps", True),
        ("502 PIR", True),
        ("18 VG", True),
        ("Kampfgruppe Heintz", True),
        ("", False),
        (None, False),
    ],
)
def test_which_designations_a_group_may_be_made_from(name, ok):
    assert creatable(name) is ok

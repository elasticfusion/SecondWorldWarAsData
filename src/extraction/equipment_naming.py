"""Deterministic reading of an equipment NAME (owner 2026-12-16, equipment review).

A review of ``output/equipment`` found one weapon recorded several times under spellings the
string matcher could not join ("57-mm. AT guns" / "57-mm. antitank gun", "88-mm" / "88-mm gun",
"105-mm." / "105-mm. gun"), different weapons that share a caliber ("105-mm howitzer", the American
"105-mm self-propelled howitzer", "105-mm high explosive" ammunition), and generic records
("artillery") that merged both sides' mentions under one country. Owner rules:

* the CALIBER, combined with the COUNTRY OF ORIGIN, identifies a weapon type: calibers overlap
  between nations, and a nation may use another's captured guns (the operator is per mention, the
  origin is the design);
* AMMUNITION is a component of the weapon designed to fire it, not an item of its own;
* a GENERIC item ("artillery", "mines") is identified by its operator, taken from the context.

This module only READS names: it never guesses a country or a weapon the name does not state.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional

# Abbreviations are upper case in the sources ("AT guns", "HE", "SP"); the English word "at" is not.
_UPPER_ABBREVIATIONS = {
    "AT": "antitank",
    "AA": "antiaircraft",
    "HE": "highexplosive",
    "AP": "armorpiercing",
    "SP": "selfpropelled",
}
_PHRASES = (
    (re.compile(r"anti[\s-]+tank"), "antitank"),
    (re.compile(r"anti[\s-]+aircraft"), "antiaircraft"),
    (re.compile(r"\bflak\b"), "antiaircraft"),  # German Fliegerabwehrkanone
    (re.compile(r"self[\s-]+propelled"), "selfpropelled"),
    (re.compile(r"high[\s-]+explosive"), "highexplosive"),
    (re.compile(r"armou?r[\s-]+piercing"), "armorpiercing"),
)
_CALIBER = re.compile(r"(?<!\d)(\d{1,4}(?:\.\d{1,3})?)\s*-?\s*(mm|cm)\b")
_SINGULAR = {
    "guns": "gun",
    "howitzers": "howitzer",
    "mortars": "mortar",
    "cannons": "cannon",
    "pieces": "piece",
    "shells": "shell",
    "rounds": "round",
    "rifles": "rifle",
    "launchers": "launcher",
    "tanks": "tank",
    "batteries": "battery",
}
AMMUNITION_WORDS = frozenset(
    {
        "shell",
        "round",
        "ammunition",
        "ammo",
        "highexplosive",
        "armorpiercing",
        "canister",
        "projectile",
        "cartridge",
    }
)
# the weapon bases a name can state; "cannon" and "piece" read as a gun
_BASES = (
    ("antitank", "antitank_gun"),
    ("antiaircraft", "antiaircraft_gun"),
    ("howitzer", "howitzer"),
    ("mortar", "mortar"),
    ("gun", "gun"),
    ("cannon", "gun"),
    ("piece", "gun"),
)
# kinds that make a weapon a different design at the same caliber and class: a "coastal gun" is not
# the field gun, an "infantry howitzer" is not the divisional one
_DISTINGUISHING = frozenset(
    {"coastal", "infantry", "railway", "naval", "heavy", "light"}
)
# a gun of these kinds is still "a gun": a bare "gun" at the same caliber may be any of them
_GUN_KINDS = frozenset({"gun", "antitank_gun", "antiaircraft_gun"})


def expand_abbreviations(name: str) -> str:
    """The name lower-cased with the upper-case abbreviations (AT, AA, HE, AP, SP) and the
    "anti-tank" / "self propelled" spellings written as one word each."""
    text = str(name or "")[:200].strip()  # a name, not a document: bounded regex work
    words = [_UPPER_ABBREVIATIONS.get(w.strip(".,;"), w) for w in text.split()]
    text = " ".join(words).lower()
    for pattern, repl in _PHRASES:
        text = pattern.sub(repl, text)
    return text


def normalize_name(name: str) -> str:
    """The name in one spelling: upper-case abbreviations expanded, hyphen / period / plural
    differences gone, the caliber as ``<n>mm`` (7.5-cm = 75mm)."""
    text = expand_abbreviations(name)
    text = _CALIBER.sub(_caliber_text, text)
    text = re.sub(r"[.,;:]", " ", text)
    text = re.sub(r"[-_/]+", " ", text)
    return " ".join(_SINGULAR.get(t, t) for t in text.split())


def _caliber_text(m: "re.Match[str]") -> str:
    return f"{_caliber_mm(m.group(1), m.group(2)):g}mm"


def _caliber_mm(value: str, unit: str) -> float:
    return float(value) * (10 if unit == "cm" else 1)


@dataclass(frozen=True)
class Parsed:
    """What a name states: caliber in mm, the weapon base, self-propelled, ammunition, and the
    other words (qualifiers such as "infantry" or "coastal")."""

    normalized: str
    caliber_mm: Optional[float]
    base: Optional[str]
    self_propelled: bool
    ammunition: bool
    qualifiers: frozenset


def _is_self_propelled(tokens: List[str]) -> bool:
    return any(t in tokens for t in ("selfpropelled", "chassis", "assault"))


def parse(name: str) -> Parsed:
    norm = normalize_name(name)
    cal = _CALIBER.search(norm)
    tokens = norm.split()
    base = next((b for word, b in _BASES if word in tokens), None)
    ammo = any(t in AMMUNITION_WORDS for t in tokens)
    # an assault gun / a gun "on a Mark IV chassis" is a vehicle, not the towed piece
    sp = _is_self_propelled(tokens)
    known = set(AMMUNITION_WORDS) | {w for w, _ in _BASES} | {"selfpropelled"}
    quals = frozenset(t for t in tokens if t not in known and not _CALIBER.fullmatch(t))
    return Parsed(
        normalized=norm,
        caliber_mm=_caliber_mm(cal.group(1), cal.group(2)) if cal else None,
        base=base,
        self_propelled=sp,
        ammunition=ammo,
        qualifiers=quals,
    )


# ---- are two names one weapon type? ------------------------------------------------------------

SAME_TYPE = "same_type"  # caliber, class and origin agree
LOOSE_CLASS = (
    "loose_class"  # same caliber, "gun" vs "howitzer": the sources use both loosely
)
INCOMPATIBLE = "incompatible"


def _class_verdict(a: Parsed, b: Parsed) -> str:
    if a.ammunition != b.ammunition or a.self_propelled != b.self_propelled:
        return INCOMPATIBLE  # a round is not the gun; a self-propelled piece is not the towed one
    if (a.qualifiers & _DISTINGUISHING) != (b.qualifiers & _DISTINGUISHING):
        return LOOSE_CLASS  # same caliber, but one is a coastal / infantry / ... design: review
    if a.base is None or b.base is None or a.base == b.base:
        return SAME_TYPE  # a bare caliber ("88-mm") may be any class
    if a.base in _GUN_KINDS and b.base in _GUN_KINDS:
        return SAME_TYPE  # "75-mm gun" and "75-mm antitank gun" at one caliber
    if {a.base, b.base} == {"gun", "howitzer"}:
        return LOOSE_CLASS
    return INCOMPATIBLE


def same_type(name_a: str, name_b: str) -> Optional[str]:
    """For two names that both state a caliber: ``SAME_TYPE`` / ``LOOSE_CLASS`` /
    ``INCOMPATIBLE``. None when either states no caliber (the caller falls back to the name
    similarity). Origin is NOT read here: the caller vetoes two known, different origins.
    """
    a, b = parse(name_a), parse(name_b)
    if a.caliber_mm is None or b.caliber_mm is None:
        return None
    if is_conjunction(name_a) or is_conjunction(name_b):
        return INCOMPATIBLE  # two items in one name: split first, never matched as one type
    if a.caliber_mm != b.caliber_mm:
        return INCOMPATIBLE
    return _class_verdict(a, b)


def fits_ammunition(ammo_name: str, weapon_name: str) -> bool:
    """The weapon of this name can fire this ammunition: the same caliber and a compatible class
    (a round is neither towed nor self-propelled, so that does not count), the weapon not itself
    ammunition or a two-item name."""
    a, w = parse(ammo_name), parse(weapon_name)
    if a.caliber_mm is None or a.caliber_mm != w.caliber_mm or w.ammunition:
        return False
    if is_conjunction(weapon_name):
        return False
    return (
        a.base is None
        or w.base is None
        or a.base == w.base
        or (a.base in _GUN_KINDS and w.base in _GUN_KINDS)
    )


# ---- ammunition and conjunction names -----------------------------------------------------------


def is_ammunition(name: str) -> bool:
    """A name that states a round, shell or ammunition ("105-mm. high explosive", "88-mm. shells")."""
    return parse(name).ammunition


def is_conjunction(name: str) -> bool:
    """Two equipment items in one name ("105-mm howitzer / 150-mm howitzer", "tank or assault gun"
    with two calibers): each is its own item."""
    text = str(name or "")
    if len(_CALIBER.findall(text.lower())) >= 2:
        return True
    return bool(re.search(r"\s/\s|\s+or\s+", text)) and bool(re.search(r"\d", text))


# ---- generic items are the operator's -------------------------------------------------------------

_ADJECTIVES = {
    "DEU": "German",
    "USA": "American",
    "GBR": "British",
    "FRA": "French",
    "SUN": "Soviet",
    "ITA": "Italian",
    "JPN": "Japanese",
    "CAN": "Canadian",
    "POL": "Polish",
    "NLD": "Dutch",
    "BEL": "Belgian",
}
# a name that already says whose it is is left alone (words are looked up with ".," stripped, so
# "U.S." is "u.s")
_OWNER_WORDS = frozenset(
    {a.lower() for a in _ADJECTIVES.values()}
    | {"u.s", "us", "allied", "russian", "english", "enemy", "friendly", "axis"}
)


# the nation an owner word names (synonyms are one nation); allied / enemy / friendly / axis name
# a side, not a nation
_NATION_OF_WORD = {a.lower(): code for code, a in _ADJECTIVES.items()}
_NATION_OF_WORD.update({"u.s": "USA", "us": "USA", "russian": "SUN", "english": "GBR"})


def nation_of_word(token: str) -> Optional[str]:
    """The nation an owner word names ("american", "u.s." -> USA), None for a side or a word."""
    return _NATION_OF_WORD.get(token.strip(".,").lower())


def owner_word(token: str) -> bool:
    """A word that only says whose the item is ("german", "american", "u.s."): not evidence that a
    quote names the item."""
    return token.strip(".,").lower() in _OWNER_WORDS


def operator_known(operator: Optional[str]) -> bool:
    """The operator is a nation a generic item can be qualified by ("DEU" -> "German")."""
    return str(operator or "").upper() in _ADJECTIVES


def qualify_generic(name: str, operator: Optional[str]) -> str:
    """A generic item named by a class word only ("artillery", "mines", "aircraft") has no design
    origin: whose it is comes from the CONTEXT (owner 2026-12-16). Its name says so - "German
    artillery", "American artillery" - so the two sides are two records. A name that carries a
    digit (a caliber or designation), already names its owner, or an operator that is not one of
    the nations above is returned unchanged."""
    adjective = _ADJECTIVES.get(str(operator or "").upper())
    words = str(name or "").lower().split()
    if not adjective or not words or any(c.isdigit() for c in name):
        return name
    if any(w.strip(".,") in _OWNER_WORDS for w in words):
        return name
    return f"{adjective} {name}"


def bare_caliber(name: str) -> Optional[str]:
    """``88-mm`` for an ammunition name ("88-mm. shells"): the weapon is not stated, so the item is
    a component of the weapon of that caliber, named by the caliber alone."""
    cal = parse(name).caliber_mm
    return None if cal is None else f"{cal:g}-mm"

"""Read a unit label as MILITARY MAP NOTATION, not as a name (owner 2026-12-16, map review).

A map prints "XX 4", "G/327", "Elms 507th Col Millett", "TF 175th Inf", "Lehr (-)", "XXX 8": the
echelon symbol, a company letter, "elements of", a task force, "minus detachments" and the
commander's name are all notation around the unit. The unit matcher got the raw label, failed,
and the linker then made a NEW people_group named by the raw label (101 on S3, none with an event
mention). This module takes the notation apart so that the unit resolver and creator get the
unit's NAME ("507th", "4th Division", "VIII Corps", "Panzer Lehr", "Second British Army"), and the
rest is kept as its own facts (``sub_unit``, ``person``).

Nothing is guessed. A label that does not read cleanly (two numbers that are not a battalion
fraction, an abbreviation we do not know, a list "1st and 2d Bns ...") has NO designation: it is
still tried by its raw label, but no group is ever created from it. A bare number ("116") is the
same: it names a size, and the unit matcher resolves it by the symbol's echelon as before.
Ordinary names ("Kampfgruppe Heintz", "505th Parachute Infantry") pass through unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

# --- vocabulary ---------------------------------------------------------------------------------

_ABBREVIATIONS = {
    "inf": "Infantry",
    "div": "Division",
    "abn": "Airborne",
    "armd": "Armored",
    "br": "British",
    "prcht": "Parachute",
    "gli": "Glider",
    "regt": "Regiment",
    "rgt": "Regiment",
    "bn": "Battalion",
    "pz": "Panzer",
    "cdn": "Canadian",
    "kg": "Kampfgruppe",
    "us": "U.S.",
    "u.s": "U.S.",
}
_ALIASES = {"lehr": ["Panzer", "Lehr"]}  # a name the maps print by one word
_SHORT_OK = {"ss": "SS", "vg": "VG", "lw": "Lw"}  # short words that are part of a name
_WORD_ORDINALS = {
    w: i
    for i, w in enumerate(
        ("first second third fourth fifth sixth seventh eighth ninth tenth".split()),
        1,
    )
}
_ECHELON_WORDS = {
    "division",
    "corps",
    "army",
    "regiment",
    "battalion",
    "brigade",
    "infantry",
    "company",
}
_SIZE_WORDS = {"Regiment", "Battalion", "Company", "Brigade"}
_SYMBOLS = {"X": "brigade", "XX": "division", "XXX": "corps", "XXXX": "army"}
_BRANCH_WORD = {
    "infantry": "Infantry",
    "armored": "Armored",
    "artillery": "Artillery",
    "cavalry": "Cavalry",
}  # "airborne" names no arm: a regiment's number alone ("507th")
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
_ROMAN = re.compile(r"^[IVXLC]+$")
_ORDINAL = re.compile(r"^(\d{1,4})(st|d|nd|rd|th)?$", re.I)
_RANKS = (
    r"Brig(?:adier)?\.?\s+Gen\.?|Maj(?:or)?\.?\s+Gen\.?|Lt\.?\s+Col\.?|Gen\.?|Col\.?|"
    r"Maj\.?|Capt\.?|Lt\.?"
)
_PERSON = re.compile(
    rf"(?<![A-Za-z])((?i:{_RANKS}))\s+([A-Z][A-Za-z'\u2019\-]+)(?![A-Za-z/])"
)
# words of unit notation that read like a capitalised surname after a rank ("Col Inf", "Maj Div")
_NOT_SURNAMES = frozenset(
    {*_ABBREVIATIONS, *_ALIASES, *_ECHELON_WORDS, *_SHORT_OK, *_BRANCH_WORD}
    | {"airborne", "parachute", "glider", "panzer", "armor", "engr", "recon", "fwd"}
    | {"elms", "elements", "remnants", "tf", "bns", "bde", "co", "hq", "arty", "cav"}
    | {"kampfgruppe", "gruppe", "force", "command", "group", "battery", "squadron"}
)
MAX_LABEL = (
    200  # characters of a label read: a longer one is a runaway answer, not a label
)
MAX_NAME_WORDS, MAX_NAME_CHARS = 8, 80  # the longest designation a group is made from
_PARENS = re.compile(r"\(([^)]*)\)")
_SFX = r"(?:st|d|nd|rd|th)?"
_COMPANY = re.compile(rf"^([A-M])\s*[/ ]\s*(\d{{2,4}}{_SFX})\s*(.*)$")
_BATTALION = re.compile(rf"^([1-9])\s*/\s*(\d{{1,4}}{_SFX})\s*(.*)$")
_ROMAN_BATTALION = re.compile(rf"^(II|III|IV)\s+(\d{{1,4}}{_SFX})\s*(.*)$")
_BARE_BATTALION = re.compile(r"^(\d)(?:st|d|nd|rd|th)?\s+Bns?\.?$", re.I)
_TASK_FORCE = re.compile(r"^TF(?:\s*/\s*|\s+)(?=\S)", re.I)
_FORWARD_ELEMENTS = re.compile(r"^Fwd\s+(?:Elms|Elements)\b\s*", re.I)
_ELEMENTS = re.compile(r"(?<![A-Za-z])(?:Elms|Elements)(?![A-Za-z])\s*", re.I)
_REMNANTS = re.compile(r"(?<![A-Za-z])Remnants(?![A-Za-z])\s*", re.I)
_PAREN_QUALIFIERS = {
    "-": "minus detachments",
    "+": "reinforced",
    "remnants": "remnants",
}


@dataclass(frozen=True)
class UnitLabel:
    """A unit label taken apart. ``designation`` is the unit's name for the resolver and creator
    (None: nothing safe to name or create); ``sub_unit`` the part of it shown; ``person`` the
    commander's rank and surname as printed."""

    designation: Optional[str]
    sub_unit: Optional[str]
    person: Optional[str]
    raw: str


# --- numbers ------------------------------------------------------------------------------------


def ordinal(n: int) -> str:
    """1st, 2d, 3d, 4th ... 11th, 12th, 22d, 82d, 101st (the Green Books write 2d / 3d)."""
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'd', 3: 'd'}.get(n % 10, 'th') }"


def _from_roman(token: str) -> Optional[int]:
    total = 0
    values = [_ROMAN_VALUES.get(c, 0) for c in token]
    for i, v in enumerate(values):
        total += -v if i + 1 < len(values) and v < values[i + 1] else v
    return total or None


def _to_roman(n: int) -> str:
    out = ""
    for value, sym in ((100, "C"), (90, "XC"), (50, "L"), (40, "XL"), (10, "X")):
        while n >= value:
            out, n = out + sym, n - value
    for value, sym in ((9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= value:
            out, n = out + sym, n - value
    return out


# --- taking the notation apart ------------------------------------------------------------------


def _take_person(text: str) -> Tuple[str, Optional[str]]:
    """(text without the commander, "Col Millett"): a rank and one capitalised surname."""
    text = " ".join(text.split())  # non-breaking and doubled spaces too
    m = next(
        (m for m in _PERSON.finditer(text) if m.group(2).lower() not in _NOT_SURNAMES),
        None,
    )
    if not m:
        return text, None
    rank = " ".join(w.capitalize() for w in m.group(1).replace(".", " ").split())
    rest = text[: m.start()] + " " + text[m.end() :]
    return " ".join(rest.split()), f"{rank} {m.group(2)}"


def _take_parens(text: str) -> Tuple[str, List[str]]:
    """The notes in parentheses: (-) minus detachments, (+) reinforced, (Remnants); an unknown
    note is dropped (the raw label keeps it)."""
    notes = [
        _PAREN_QUALIFIERS.get(m.group(1).strip().lower())
        for m in _PARENS.finditer(text)
    ]
    return " ".join(_PARENS.sub(" ", text).split()), [n for n in notes if n]


def _take_qualifiers(text: str) -> Tuple[str, List[str]]:
    """Strip "Fwd Elms" / "Elms" / "Remnants" / "TF": the unit is the rest."""
    found: List[str] = []
    for rx, note in (
        (_FORWARD_ELEMENTS, "forward elements"),
        (_TASK_FORCE, "task force"),
        (_ELEMENTS, "elements"),
        (_REMNANTS, "remnants"),
    ):
        text, n = rx.subn("", text)
        found += [note] * bool(n)
    return " ".join(text.split()), found


def _take_symbol(text: str) -> Tuple[str, Optional[str]]:
    """(text without the echelon symbol, its echelon): X brigade, XX division, XXX corps, XXXX
    army. A lone "XX", or "XX Corps", is a Roman numeral, not a symbol."""
    tokens = text.split()
    others = {t.lower() for t in tokens}
    if len(tokens) < 2 or others & {"corps", "army"}:
        return text, None
    for i, t in enumerate(tokens):
        if t.upper() in _SYMBOLS:
            return " ".join(tokens[:i] + tokens[i + 1 :]), _SYMBOLS[t.upper()]
    return text, None


# --- words ---------------------------------------------------------------------------------------


def _expand_token(token: str) -> Optional[str]:
    """One word of a name, in full: "Inf" -> Infantry, "CORPS" -> Corps; None when it cannot be
    trusted (a stray letter, an unknown short abbreviation, mixed digits and letters).
    """
    low = token.lower().rstrip(".,")
    for table in (_ABBREVIATIONS, _SHORT_OK):
        if low in table:
            return table[low]
    if _ROMAN.match(token) or _ORDINAL.match(token):
        return token.lower() if _ORDINAL.match(token) else token
    if low in _WORD_ORDINALS:
        return low.capitalize()
    if re.fullmatch(
        r"[A-Z]{2,3}", token
    ):  # SS, VG, PIR: a printed abbreviation, kept as is
        return token
    if re.fullmatch(r"[A-Za-z\u00c0-\u017f'\-]{4,}\.?", token):
        return token.capitalize() if token.isupper() else token.rstrip(".")
    return None


def _expand(tokens: List[str]) -> Optional[List[str]]:
    """The words in full, or None when any word is not understood."""
    out: List[str] = []
    for t in tokens:
        w = _ALIASES.get(t.lower()) or _expand_token(t)
        if not w:
            return None
        out += w if isinstance(w, list) else [w]
    return out


def _is_abbreviation(token: str) -> bool:
    low = token.lower().rstrip(".,")
    return low in _ABBREVIATIONS or low in _ALIASES


def _numeric(word: str) -> bool:
    return bool(
        _ORDINAL.match(word) or _ROMAN.match(word) or word.lower() in _WORD_ORDINALS
    )


def _number_words(words: List[str], echelon: Optional[str], suffix: bool) -> List[str]:
    """Numbers as the echelon writes them: a corps in Roman ("VIII Corps"), a division in arabic
    ("4th Division"). A number the label printed bare keeps its form ("502 PIR"), unless the label
    was read through abbreviations or a symbol: then it gets its ordinal ("505th Parachute
    Infantry")."""
    out = []
    for w in words:
        if w.isdigit() and echelon == "corps":
            w = _to_roman(int(w))
        elif w.isdigit() and suffix:
            w = ordinal(int(w))
        elif _ROMAN.match(w) and echelon in ("division", "brigade"):
            w = ordinal(_from_roman(w) or 0)
        out.append(w)
    return out


_ARM_WORDS = {"Parachute", "Glider", "Airborne", "Panzer", "Armored"}


def _with_echelon(
    words: List[str], echelon: Optional[str], branch: Optional[str] = None
) -> List[str]:
    """Add the echelon word a numbered corps / army / division lacks ("II Parachute" + corps);
    an airborne or armored division also gets its arm ("82d Airborne Division")."""
    named = {w.lower() for w in words} & _ECHELON_WORDS
    wanted = echelon in ("division", "corps", "army", "brigade")
    if not (wanted and not named and any(_numeric(w) for w in words)):
        return words
    arm = {"airborne": "Airborne", "armored": "Armored"}.get(branch or "")
    if arm and echelon == "division" and not _ARM_WORDS & set(words):
        words = [*words, arm]
    return [*words, str(echelon).capitalize()]


def _parachute_arm(words: List[str], echelon: Optional[str]) -> List[str]:
    """ "505 Prcht" is a regiment: Parachute Infantry (a division or corps keeps its own word)."""
    arm = bool({"Parachute", "Glider"} & set(words))
    named = {w.lower() for w in words} & _ECHELON_WORDS
    if arm and not named and echelon not in ("division", "corps", "army", "brigade"):
        return [*words, "Infantry"]
    return words


def _drop_us_from_numbered_corps(words: List[str]) -> List[str]:
    """ "V U.S. Corps" -> "V Corps": the unit key reads a Roman numeral only beside its echelon."""
    if "U.S." in words and any(_ROMAN.match(w) for w in words):
        return [w for w in words if w != "U.S."]
    return words


def _split_numbers(words: List[str]) -> Tuple[List[str], set]:
    return [w for w in words if _numeric(w)], {w for w in words if not _numeric(w)}


def _only_a_size(numbers: List[str], names: set) -> bool:
    return bool(numbers) and bool(names) and names <= _SIZE_WORDS


def _names_a_unit(
    words: List[str], symbol: Optional[str], echelon: Optional[str]
) -> bool:
    """Whether the words are more than a bare number: a name, or a number with its echelon."""
    numbers, names = _split_numbers(words)
    if len(numbers) > 1 or _only_a_size(numbers, names):
        return False  # two numbers, or "5th Regiment": a size, not a unit
    if numbers and numbers[0].lower() in _WORD_ORDINALS:
        return (symbol or echelon) in ("army", "corps")  # "First U.S.": an army / corps
    if len(words) > 1:
        return True
    return _lone_number_names_a_unit(words[0], bool(numbers), symbol, echelon)


def _lone_number_names_a_unit(
    word: str, is_number: bool, symbol: Optional[str], echelon: Optional[str]
) -> bool:
    """One word: a unit only with an echelon symbol, a Roman numeral on a corps symbol, or a
    number on an army ("XX 4", "VIII" on a corps, "SEVENTH" on an army); "Gruppe" is no unit.
    """
    if symbol:
        return True
    if not is_number:
        return False
    return (bool(_ROMAN.match(word)) and echelon == "corps") or echelon == "army"


def _generic(
    text: str, symbol: Optional[str], echelon: Optional[str], branch: Optional[str]
) -> Optional[str]:
    """A name read word by word: at most one number, no list, no unknown abbreviation."""
    if not text or "," in text or re.search(r"(?i)\band\b|[/+&]", text):
        return None
    words = _expand(text.split())
    if not words or not _names_a_unit(words, symbol, echelon):
        return None
    eff = symbol or echelon
    read = bool(symbol) or any(_is_abbreviation(t) for t in text.split())
    words = _number_words(words, eff, read)
    words = _drop_us_from_numbered_corps(_parachute_arm(words, eff))
    return " ".join(_with_echelon(words, eff, branch))


# --- a unit's number: company, battalion, elements ------------------------------------------------


def _unit_number(
    number: str, tail: str, branch: Optional[str], echelon: Optional[str] = None
) -> Optional[str]:
    """ "507th" + the words the label gives after it, else the branch word when known. The label's
    own ordinal form is kept ("22nd"); a bare number gets one ("116" -> "116th")."""
    m = _ORDINAL.match(number)
    words = _unit_tail(tail, branch, echelon) if m else None
    if not m or words is None:
        return None
    first = number.lower() if m.group(2) else ordinal(int(m.group(1)))
    return " ".join(w for w in (first, *words) if w)


def _unit_tail(
    tail: str, branch: Optional[str], echelon: Optional[str]
) -> Optional[List[str]]:
    """The words after a unit's number: the label's own, else its branch (and a division's
    echelon); None when a word is not understood."""
    if tail:
        words = _expand(tail.split())
        return None if words is None else _parachute_arm(words, None)
    if echelon == "division":
        return [w for w in (_ARM_BY_BRANCH.get(branch or ""), "Division") if w]
    return [_arm_word(branch)]


_ARM_BY_BRANCH = {**_BRANCH_WORD, "airborne": "Airborne"}


def _arm_word(branch: Optional[str]) -> str:
    return _BRANCH_WORD.get(branch or "", "")


def _sub_unit_form(
    text: str, branch: Optional[str]
) -> Optional[Tuple[Optional[str], str]]:
    """A company ("K 116", "G/327"), a battalion ("2/507", "II 15") or a battalion alone ("1st
    Bn"): (the unit's designation or None, the part shown)."""
    bare = _BARE_BATTALION.match(text)
    if bare:
        return None, f"{ordinal(int(bare.group(1)))} Battalion"
    m = _COMPANY.match(text)
    if m:
        kind = "Battery" if branch == "artillery" else "Company"
        part = f"{kind} {m.group(1)}"
    else:
        m = _BATTALION.match(text) or _ROMAN_BATTALION.match(text)
        if not m:
            return None
        first = m.group(1)
        part = f"{ordinal(int(first) if first.isdigit() else _from_roman(first) or 0)} Battalion"
    if re.search(r"[,/+&]", m.group(3)):
        return None
    return _unit_number(m.group(2), m.group(3), branch), part


def _designation(
    text: str,
    quals: List[str],
    symbol: Optional[str],
    echelon: Optional[str],
    branch: Optional[str],
) -> Tuple[Optional[str], List[str]]:
    """(designation, sub_unit parts) of the notation left after the person and qualifiers."""
    form = _sub_unit_form(text, branch)
    if form:
        return (form[0], [form[1]]) if form[0] else (None, [form[1]])
    bare = _ORDINAL.match(text)
    # "Elms 507th", "TF/175", "12th", "327th": the number is a unit's, so it gets its branch word
    if bare and not symbol and (quals or bare.group(2)):
        whole = None if quals else echelon  # a division's number is the division's
        return _unit_number(text, "", branch, whole), []
    return _generic(text, symbol, echelon, branch), []


def parse_unit_label(
    label: Optional[str], echelon: Optional[str] = None, branch: Optional[str] = None
) -> UnitLabel:
    """Take a map unit label apart (see the module docstring). ``echelon`` and ``branch`` are the
    symbol's, used only to complete a numbered name ("II Parachute" + corps -> "II Parachute
    Corps"), never to invent a unit from a bare number."""
    raw = (label or "")[:MAX_LABEL]
    text = " ".join(raw.split())
    if not text:
        return UnitLabel(None, None, None, raw)
    text, person = _take_person(text)
    text, notes = _take_parens(text)
    text, quals = _take_qualifiers(text)
    text, symbol = _take_symbol(text)
    designation, sub = _designation(text, quals, symbol, echelon, branch)
    parts = [*quals, *sub, *notes]
    return UnitLabel(designation, ", ".join(parts) or None, person, raw)


def commander_in(text: Any) -> Optional[str]:
    """The commander a feature's additionalInformation names ("commander: Col Millett" ->
    "Col Millett"), else None: only text that says "commander" is read."""
    m = re.search(r"(?i)\bcommander\b\W*(.*)", str(text or "")[:MAX_LABEL])
    return _take_person(m.group(1))[1] if m else None


def creatable(designation: Optional[str]) -> bool:
    """A designation a group may be created from: besides its number it has a word ("18 VG",
    "VII Corps", "Kampfgruppe Peiper"). "507th" alone is a number, "XX" a Roman numeral. A
    designation of more than 8 words or 80 characters is a sentence, not a name.
    """
    if (
        len((designation or "").split()) > MAX_NAME_WORDS
        or len(designation or "") > MAX_NAME_CHARS
    ):
        return False
    for token in (designation or "").split():
        if _ORDINAL.match(token) or _ROMAN.match(token):
            continue
        if re.search(r"[^\W\d_]{2,}", token):
            return True
    return False

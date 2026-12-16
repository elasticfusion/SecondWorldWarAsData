"""What a people_groups NAME and its quotes say about the record (owner 2026-12-16, people_groups
review; pure functions, no I/O, no Grok).

The review of 1,129 stored groups found records that are not groups:

* a line-break hyphen from a chart kept in the name ("COM-MANDING ADMIRAL");
* a chart / table fragment quoted as the name plus dot leaders ("Coast Artillery . . . . .");
* a fortified PLACE filed as a group ("Colleville strong point");
* an OPERATION filed as a group (OVERLORD; the operation entity is a separate branch);
* a TITLE used instead of a person ("Supreme Commander": the title is a person);
* an ad-hoc force named after its commander ("Col. George V. Millett's group").

Each rule is a conservative name rule: a name it does not recognise stays a group. The callers
(``group_triage`` at extraction, ``group_repairs`` for stored records) decide what to do with a hit.
"""

from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, Iterable, Optional, Set

# ---- 1. line-break hyphens -----------------------------------------------------------------------

# the word after a hyphen that makes it a real compound, never a broken word ("Commander-in-Chief")
_JOINING_WORDS = frozenset(
    {"in", "of", "to", "on", "the", "by", "at", "de", "la", "du", "des", "von", "van"}
)
# words a chart's line break splits; the joined word is accepted without the corpus saying so
_BREAKABLE = frozenset(
    "command commands commander commanders commanding commandant headquarters division "
    "divisions battalion battalions regiment regiments brigade brigades artillery infantry "
    "airborne armored armoured antiaircraft reconnaissance engineer engineers transportation "
    "communications communication operations operational organization organisation "
    "administration replacement reinforcement reinforcements fortress security coastal defense "
    "defence expeditionary intelligence supply maintenance ordnance quartermaster chemical "
    "medical signal cavalry destroyer destroyers flotilla flotillas squadron squadrons admiral "
    "general marshal colonel lieutenant commissioner combined composite provisional "
    "independent mechanized mechanised amphibious".split()
)
_HYPHENATED = re.compile(r"(?<![\w-])([A-Za-z]{2,})-([A-Za-z]{2,})(?![\w-])")
_WORD = re.compile(r"[a-z]{4,}")


def text_vocab(*texts: Any) -> Set[str]:
    """The lower-case words (4+ letters) of the texts: what the book itself prints unbroken."""
    out: Set[str] = set()
    for t in texts:
        if isinstance(t, str):
            out.update(_WORD.findall(t.lower()))
    return out


def _rejoin(m: "re.Match[str]", vocab: Iterable[str]) -> str:
    a, b = m.group(1), m.group(2)
    if b.lower() in _JOINING_WORDS:
        return m.group(0)
    # a fragment is lower-case ("com-manders"), or the whole name is capitals ("COM-MANDING")
    if not (b.islower() or (a.isupper() and b.isupper())):
        return m.group(0)
    joined = (a + b).lower()
    if a.lower() in vocab and b.lower() in vocab:
        return m.group(
            0
        )  # both halves are words the book prints: a real compound (Kanal-Kueste)
    if joined in _BREAKABLE or joined in vocab:
        return a + b
    return m.group(0)


def rejoin_linebreak_hyphens(text: str, vocab: Iterable[str] = ()) -> str:
    """``text`` with a hyphen that breaks a word closed up: "COM-MANDING ADMIRAL" ->
    "COMMANDING ADMIRAL". Only when the joined word is one the book prints unbroken (``vocab``,
    from ``text_vocab``) or a known breakable word; real hyphens stay ("Kanal-Kueste", "U-Boats",
    "Leigh-Mallory", "Anglo-Canadian", "Commander-in-Chief")."""
    if not isinstance(text, str) or "-" not in text:
        return text
    v = vocab if isinstance(vocab, (set, frozenset)) else set(vocab)
    return _HYPHENATED.sub(lambda m: _rejoin(m, v), text)


# ---- 2. chart / table residue --------------------------------------------------------------------

_LEADERS = re.compile(r"(?:[.·•…_]\s*){3,}|…")
_QUOTE_CAP = 2000  # a longer quote is narrative, not a chart row: not scanned
_ONLY_RESIDUE = re.compile(r"^[\s.·•…_,;:\-–—|/\d()]*$")


def is_chart_residue(quote: Any, name: Any) -> bool:
    """The quote is only the name plus dot leaders / table residue (a table of military symbols,
    a chart legend): not a narrative mention. A bare name with no leaders is a real quote.
    """
    if not isinstance(quote, str) or not isinstance(name, str) or not name.strip():
        return False
    if len(quote) > _QUOTE_CAP:
        return False
    if not _LEADERS.search(quote):
        return False
    rest = re.sub(re.escape(name.strip()), " ", quote, flags=re.I)
    rest = _LEADERS.sub(" ", rest)
    return bool(_ONLY_RESIDUE.match(rest))


# ---- 3. a place, not a group ---------------------------------------------------------------------

_PLACE = re.compile(
    r"(\bstrong\s?points?\b|\bresistance\s+nests?\b|\bwiderstandsnest\w*|\bbunkers?\b|"
    r"\bcasemates?\b|\bblockhouses?\b|\bpillbox(?:es)?\b|\bfort\b|"
    r"\bbattery\s+positions?\b)",
    re.I,
)
_WN = re.compile(r"^WN[\s-]?\d+[A-Za-z]?$")
# a name that says WHO is there, not the place: a unit (or a body)
_UNIT_WORD = re.compile(
    r"\b(garrison|troops|defenders|personnel|crew|division|regiment|battalion|brigade|corps|"
    r"army|company|platoon|squadron|command|staff|headquarters|forces?|commander|group|"
    r"engineers?|horse|rifles?|fusiliers|guards?|hussars|lancers|dragoons|infantry|artillery|"
    r"armou?red|tank|battery|school|depot|detachment|unit|units|cavalry|rangers|marines|"
    r"signals?|artillerymen)\b",
    re.I,
)
# words that join a place name's parts ("Fort du Roule")
_NAME_JOINERS = frozenset("de du des la le les von van der den sur of".split())
_MAX_PLACE_WORDS = 4


def place_verdict(name: Any) -> Optional[str]:
    """``place`` / ``uncertain`` / None. A place word counts only when the name is JUST the place:
    the place word plus a proper noun and nothing else ("Colleville strong point", "Fort Bragg",
    "WN 62"). A unit word makes it a unit ("Fort Garry Horse", "Fort Benning Infantry School",
    "Bunker Hill Rifles", "Casemate Battery": None). A place word with other words that are
    neither ("Pointe du Hoc concrete bunkers area") is ``uncertain``: the caller keeps the group
    and flags it; nothing is dropped on a doubt."""
    if not isinstance(name, str):
        return None
    text = name.strip()
    if _WN.match(text):
        return "place"
    m = _PLACE.search(text)
    if not m or _UNIT_WORD.search(text.replace(m.group(0), " ")):
        return None
    rest = f"{text[: m.start()]} {text[m.end():]}".split()
    return "place" if _is_proper_rest(rest) else "uncertain"


def _is_proper_rest(rest: list) -> bool:
    """The words besides the place word are a proper noun (capitalised or numbered, joined by
    "de" / "du"...) and nothing else."""
    proper = [w for w in rest if w[:1].isupper() or w[:1].isdigit()]
    others = [w for w in rest if w not in proper and w.lower() not in _NAME_JOINERS]
    return bool(proper) and not others and len(rest) <= _MAX_PLACE_WORDS


def is_place_name(name: Any) -> bool:
    """A fortified place ("Colleville strong point", "WN 62", "Fort du Roule"), not a unit."""
    return place_verdict(name) == "place"


# ---- 4. an operation, not a group ----------------------------------------------------------------

OPERATION_CODENAMES: FrozenSet[str] = frozenset(
    {
        "overlord", "neptune", "bolero", "cobra", "anvil", "dragoon", "husky", "avalanche",
        "torch", "sledgehammer", "roundup", "gymnast", "market garden", "goodwood",
        "charnwood", "epsom", "totalize", "tractable", "fortitude", "quicksilver",
        "bodyguard", "jubilee", "shingle", "diadem", "varsity", "plunder", "veritable",
        "grenade", "lumberjack", "nordwind", "wacht am rhein", "greif", "undertone",
        "market", "garden", "roundhammer", "tidalwave", "chastise", "pointblank",
    }
)  # fmt: skip
_AMBIGUOUS_CODENAMES = frozenset({"market", "garden"})  # only with the word "Operation"
_OPERATION = re.compile(
    r"^(?:the\s+)?(?:(operation|op\.?)\s+)?([A-Za-z]+(?:\s+[A-Za-z]+)?)(?:\s+plan)?$",
    re.I,
)


def is_operation_name(name: Any, quote: Any = None) -> bool:
    """An operation's code name. "Operation COBRA" / "Operation Neptune" / "OVERLORD plan" say so
    themselves; a BARE code name (OVERLORD, Greif, Torch: also a word, a ship, a unit) is one only
    when the quote has operation context ("Operation X", "X plan", "X forces"...). A body named
    after one ("OVERLORD command", "BOLERO Combined Committees") is not matched.
    """
    if not isinstance(name, str):
        return False
    text = name.strip()
    plan = bool(re.search(r"\s+plans?$", text, re.I))
    m = _OPERATION.match(re.sub(r"\s+plans?$", "", text, flags=re.I) if plan else text)
    if not m:
        return False
    word = m.group(2).lower()
    if m.group(1):
        return bool(word) and not (set(word.split()) & _UNIT_NOUN_WORDS)
    if word not in OPERATION_CODENAMES or word in _AMBIGUOUS_CODENAMES:
        return False
    return plan or operation_context(quote, word)  # "OVERLORD plan" says so itself


def operation_context(quote: Any, word: str) -> bool:
    """The quote uses ``word`` as an operation: "Operation X", "X plan", "X forces", "X landings"..."""
    if not isinstance(quote, str) or not word:
        return False
    w = re.escape(word)
    return bool(
        re.search(rf"\b(?:operation|op\.?|code\s?name[d]?)\s+{w}\b", quote, re.I)
        or re.search(
            rf"\b{w}\s+(?:plans?|operations?|forces?|landings?|assault|area|planning|"
            rf"directive|code\s?name)\b",
            quote,
            re.I,
        )
    )


_UNIT_NOUN_WORDS = frozenset(
    {"division", "group", "branch", "section", "staff", "command", "office"}
)

# ---- 5. a title, not a group ---------------------------------------------------------------------

_TITLE = re.compile(
    r"(\bcommander[-\s]in[-\s]chief\b|\bc[-\s]in[-\s]c\b|\bcmdr\b\.?|\bcommander\b|"
    r"\bcommanding\s+(?:general|admiral|officer)\b|"
    r"\bchief\s+of\s+(?:the\s+)?(?:\w+\s+){0,2}staff\b|\bchief\s+of\s+army\s+equipment\b|"
    r"\bsupreme\s+(?:allied\s+)?commander\b)",
    re.I,
)
# a name that is a body (an office, a committee, a headquarters), whatever words it contains
_BODY = re.compile(
    r"\b(office|headquarters|hq|committee|section|branch|department|division|planners|"
    r"officers|organization|organisation)\b",
    re.I,
)


def is_title_name(name: Any) -> bool:
    """A post named instead of its holder ("Supreme Commander", "Commander-in-Chief, AEAF",
    "CMDR. U-BOATS WEST", "Chief of the Imperial General Staff"): a person, not a group. The
    plural ("Combined Commanders", "Chiefs of Staff") and any body ("Office of the Chief of
    Staff") are groups."""
    if not isinstance(name, str):
        return False
    return bool(_TITLE.search(name)) and not _BODY.search(name)


_TITLE_REMAINDER_HEAD = re.compile(
    r"^(?:the\s+)?(?:(?:supreme|deputy|allied|naval|german|british|american|canadian|"
    r"assistant|acting)\s+)*"
    r"(?:commander[-\s]in[-\s]chief|c[-\s]in[-\s]c|cmdr\.?|commander|"
    r"commanding\s+(?:general|admiral|officer)|chief\s+of\s+(?:the\s+)?(?:\w+\s+){0,2}staff)"
    r"[\s,.:]*(?:(?:of|in|at|for|to)\s+)?(?:the\s+)?",
    re.I,
)


def title_command_name(name: str) -> Optional[str]:
    """The command a title names after the post ("Commander-in-Chief, AEAF" -> "AEAF"; "C IN C
    U-BOATS" -> "U-BOATS"), or None."""
    if not isinstance(name, str):
        return None
    m = _TITLE_REMAINDER_HEAD.match(name.strip())
    rest = name.strip()[m.end() :].strip(" ,.;:") if m else ""
    return rest or None


# ---- 6. a force named after its commander --------------------------------------------------------

_RANK_WORDS = frozenset(
    "gen general lt lieutenant maj major brig brigadier col colonel capt captain adm admiral "
    "vice rear cmdr commander cdr sgt sergeant field marshal fm the maréchal marshal "
    "generalleutnant generalmajor oberst".split()
)
_FORCE = re.compile(
    r"^(?P<body>.+?)['’]s?\s+(?P<noun>group|force|forces|column|men|task\s+force|team|"
    r"detachment|party)$",
    re.I,
)


def _split_rank(words: list) -> "tuple[list, list]":
    """(rank words, the rest) of a name's leading words."""
    i = 0
    while i < len(words) and words[i].strip(".").lower() in _RANK_WORDS:
        i += 1
    return words[:i], words[i:]


def parse_commander_force(name: Any) -> Optional[Dict[str, Any]]:
    """``{"rank", "given", "surname", "noun"}`` for "<rank> <name>'s group|force|column|men", else
    None (``rank`` may be None: "Shanley's force"). The surname is the last word before the 's.
    """
    m = _FORCE.match(name.strip()) if isinstance(name, str) else None
    if not m:
        return None
    rank, words = _split_rank(m.group("body").split())
    if not _could_be_a_person(words):
        return None
    return {
        "rank": " ".join(rank).strip(".") or None,
        "given": [w.strip(".").lower() for w in words[:-1]],
        "surname": words[-1].strip("."),
        "noun": m.group("noun").lower(),
    }


def _could_be_a_person(words: list) -> bool:
    """The words before the 's name one person: a surname, at most four words, no unit word
    ("2d Battalion's men") and no nation / organisation / plural unit ("Germany's forces",
    "Wehrmacht's men", "Rangers' force")."""
    if not words or not words[-1][:1].isupper() or len(words) > 4:
        return False
    return not any(
        w.lower() in _UNIT_WORD_SET or w.strip(".").lower() in _NOT_A_PERSON
        for w in words
    )


_UNIT_WORD_SET = frozenset(
    "division regiment battalion brigade corps army company platoon squadron group force "
    "forces command staff".split()
)
# the owner of a "<X>'s forces" that is no one person: a nation, an organisation, a plural unit
_NOT_A_PERSON = frozenset(
    "germany german germans britain british england english america american americans canada "
    "canadian canadians france french italy italian italians russia russian russians soviet "
    "soviets poland polish poles japan japanese china chinese allied allies axis nazi nazis "
    "reich wehrmacht heer luftwaffe kriegsmarine waffen ss navy marines marine rangers ranger "
    "engineers paratroopers paratroops commandos partisans guerrillas airborne infantry "
    "artillery armor cavalry tanks troops men enemy enemys rebels".split()
)

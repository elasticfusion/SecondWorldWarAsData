"""Rank as a duplicate signal of its own (owner 2026-12-15, TODO "Biography provenance" item 7).

"Arnold" (General) scored the same against "Edgar L. Arnold" (Capt.) and "Henry H. Arnold"
(Lt. Gen.): rank was read only from ``biographical_profile.ranks`` and only inside proximity
scoring, so the general was merged with the captain. A person's ranks now come from the record,
its mentions and its profile, each mapped to a GRADE (1 private ... 17 field marshal; a bare
"General" may be any general officer). Two people whose closest grades are far apart are very
likely two people; close grades are a small positive. A war-time promotion can span several
grades (Eisenhower, Lt. Col. 1941 to General 1943), so a wide gap is a strong negative, never a
veto.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Set

# normalised rank text -> grades (a set: "general" alone may be any general officer)
_GRADES: Dict[str, Set[int]] = {
    "private": {1},
    "pvt": {1},
    "pfc": {2},
    "private first class": {2},
    "corporal": {3},
    "cpl": {3},
    "t/5": {3},
    "tec 5": {3},
    "sergeant": {4},
    "sgt": {4},
    "t/4": {4},
    "staff sergeant": {5},
    "s/sgt": {5},
    "technical sergeant": {5},
    "t/sgt": {5},
    "master sergeant": {5},
    "m/sgt": {5},
    "first sergeant": {5},
    "1st sgt": {5},
    "warrant officer": {6},
    "wo": {6},
    "cwo": {6},
    "flight officer": {6},
    "second lieutenant": {7},
    "2d lt": {7},
    "2nd lt": {7},
    "ensign": {7},
    "leutnant": {7},
    "first lieutenant": {8},
    "1st lt": {8},
    "oberleutnant": {8},
    "lieutenant": {7, 8, 9},
    "lt": {7, 8, 9},  # army or navy: any of them
    "captain": {9},
    "capt": {9},  # a NAVY captain is a colonel's grade: person_grades
    "hauptmann": {9},
    "hptm": {9},
    "major": {10},
    "maj": {10},
    "lieutenant commander": {10},
    "lt comdr": {10},
    "lieutenant colonel": {11},
    "lt col": {11},
    "ltc": {11},
    "commander": {11},
    "comdr": {11},
    "oberstleutnant": {11},
    "wing commander": {11},
    "colonel": {12},
    "col": {12},
    "oberst": {12},
    "group captain": {12},
    "brigadier general": {13},
    "brig gen": {13},
    "brigadier": {13},
    "commodore": {13},
    "air commodore": {13},
    "rear admiral": {13, 14},
    "generalmajor": {14},
    "major general": {14},
    "maj gen": {14},
    "air vice marshal": {14},
    "lieutenant general": {15},
    "lt gen": {15},
    "vice admiral": {15},
    "generalleutnant": {15},
    "air marshal": {15},
    "general": {13, 14, 15, 16},
    "gen": {13, 14, 15, 16},  # any general officer
    "admiral": {13, 14, 15, 16},
    "generaloberst": {16},
    "air chief marshal": {16},
    "field marshal": {17},
    "generalfeldmarschall": {17},
    "general of the army": {17},
    "fleet admiral": {17},
    "admiral of the fleet": {17},
    "marshal": {17},
    "reichsmarschall": {17},
    "marshal of the royal air force": {17},
}
# single words that are (part of) a rank title - the one list for "is this word a rank, not a
# name?" (dedup name words, merged names, award-list entries). A record's SURNAME is never
# treated as one (a person named Major or Marshal keeps it): callers apply it to given names.
RANK_WORDS = frozenset(
    """pvt pfc pv2 cpl sgt ssgt s/sgt tsgt t/sgt msgt m/sgt 1st 2d 2nd 3d lt lieut lieutenant
    capt captain maj major col colonel brig brigadier gen general adm admiral cdr comdr cmdr ens
    ensign rear vice wo cwo flight officer sp tec tech t/3 t/4 t/5 private corporal sergeant
    staff master first technical chief hptm hauptmann oblt oberst fw uffz ltc sp4 sp5 mr dr rev
    field marshal commodore commander squadron leader wing group air pte bdr lcpl sir mrs ms
    prof""".split()
)
_GRADES.update(
    {
        "gen of the army": {17},
        "feldmarschall": {17},
        "grossadmiral": {17},
    }
)
_WIDE_GAP = 4  # grades apart: very likely two people
_CLOSE_GAP = 1  # grades apart: compatible


def _norm(rank: Any) -> str:
    text = re.sub(r"[.,-]", " ", str(rank or "")).casefold()
    return " ".join(text.split())


def grades_of_rank(rank: Any) -> Set[int]:
    """The grades a rank's text stands for (empty when it is not known)."""
    text = _norm(rank)
    if text in _GRADES:
        return _GRADES[text]
    for prefix in ("acting ", "temporary ", "brevet "):
        if text.startswith(prefix) and text[len(prefix) :] in _GRADES:
            return _GRADES[text[len(prefix) :]]
    return set()


def _rank_texts(person: Dict[str, Any]) -> list:
    """The rank texts a record shows: its rank, its mentions' ranks, its profile's ranks."""
    texts = [person.get("rank")]
    texts += [
        m.get("rank") for m in person.get("event_mentions") or [] if isinstance(m, dict)
    ]
    bio = person.get("biographical_profile")
    for r in (bio.get("ranks") or []) if isinstance(bio, dict) else []:
        texts.append(r.get("rank") if isinstance(r, dict) else r)
    return texts


def person_grades(person: Dict[str, Any]) -> Set[int]:
    """Every grade the record shows for the person (a navy captain is a colonel's grade)."""
    navy = _is_navy(person)
    out: Set[int] = set()
    for t in _rank_texts(person):
        out |= {12} if navy and _norm(t) in ("captain", "capt") else grades_of_rank(t)
    return out


def _is_navy(person: Dict[str, Any]) -> bool:
    """The person's ranks name a navy (a navy captain is a colonel's grade)."""
    bio = person.get("biographical_profile")
    ranks = (bio.get("ranks") or []) if isinstance(bio, dict) else []
    return any(
        isinstance(r, dict) and "navy" in str(r.get("branch") or "").casefold()
        for r in ranks
    )


def grade_gap(p1: Dict[str, Any], p2: Dict[str, Any]) -> Optional[int]:
    """The least distance between the two people's grades, or None when either is unknown."""
    g1, g2 = person_grades(p1), person_grades(p2)
    if not g1 or not g2:
        return None
    return min(abs(a - b) for a in g1 for b in g2)


def is_rank_word(word: str) -> bool:
    w = word.strip(".,").casefold()
    return w in RANK_WORDS or w in _GRADES


_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv"})


def _rank_pieces(word: str) -> list:
    """A word joining rank words ("Lieutenant-General", "Vice-Marshal", "Lt.Gen.") as its
    pieces, else the word itself - a hyphenated surname (Smith-Dorrien) stays whole."""
    pieces = [x for x in re.split(r"-|(?<=\.)(?=\w)", str(word)) if x.strip(".,")]
    if len(pieces) > 1 and all(is_rank_word(x) for x in pieces):
        return pieces
    return [word]


def strip_rank(words: list) -> list:
    """The words with their leading rank phrase taken off - the longest one the grade table
    knows ("General of the Army", "Fleet Admiral", "Lt. Col."), else single rank words - the
    last word (the surname) always kept: "General of the Army Dwight D. Eisenhower" -> "Dwight D.
    Eisenhower"."""
    out = [piece for w in words for piece in _rank_pieces(w)]
    while len(out) > 1:
        for n in range(min(5, len(out) - 1), 0, -1):
            if _norm(" ".join(out[:n])) in _GRADES:
                out = out[n:]
                break
        else:
            if not is_rank_word(out[0]):
                break
            out = out[1:]
    return out


def name_tokens(name: Any) -> list:
    """A name's words as written (dots and commas off): its leading rank or title phrase and a
    trailing suffix ("Jr.") taken off, the surname last ("Lt. Col. Robert G. Cole, Jr." ->
    ["Robert", "G", "Cole"]; "Capt. Rae" -> ["Rae"]). The ONE rank/title stripper of the dedup
    detectors."""
    words = [w.strip(".,") for w in str(name or "").split() if w.strip(".,")]
    while len(words) > 1 and words[-1].casefold() in _SUFFIXES:
        words = words[:-1]
    return strip_rank(words)


def name_words(name: Any) -> list:
    """``name_tokens`` case-folded: a name's words as compared."""
    return [w.casefold() for w in name_tokens(name)]


def rank_signal(
    p1: Dict[str, Any], p2: Dict[str, Any], cfg: Any, bare: bool = True
) -> "tuple[list, float]":
    """(reasons, score delta): a wide grade gap is a strong negative - only when ``bare`` (one
    name is a bare surname, where a namesake is the risk: two full names that match across a
    promotion, Lt. Col. to General, are not penalised) - and a close one a small positive;
    unknown ranks say nothing."""
    gap = grade_gap(p1, p2)
    if gap is None:
        return [], 0.0
    weights = getattr(cfg, "rank_signal", None) or {}
    if gap >= int(weights.get("wide_gap", _WIDE_GAP)):
        if not bare:
            return [], 0.0
        penalty = float(weights.get("wide_penalty", -1.5))
        return [f"Rank conflict ({gap} grades apart)"], penalty
    if gap <= int(weights.get("close_gap", _CLOSE_GAP)):
        return ["Compatible rank"], float(weights.get("close_bonus", 0.3))
    return [], 0.0


def without_rank(name: str) -> str:
    """The name with its leading rank phrase taken off ("Lt. Gen. Henry H. Arnold" -> "Henry H.
    Arnold"; "General of the Army Dwight D. Eisenhower" -> "Dwight D. Eisenhower"): a rank is
    point-in-time, not part of the name."""
    return " ".join(strip_rank(name.split()))


def fuller_name(current: Any, other: Any) -> str:
    """``other`` (its rank taken off) when it names the same person more completely ("Raymond
    O. Barton" for "Barton", "Henry H. Arnold" for "General Arnold", "Robert D. Rae" for "R. D.
    Rae"): the same surname, ``current``'s given words found in ``other``'s in order (an initial
    stands for a word it begins), and more words or an initial spelled out. Else ``current``.
    """
    have, more = name_words(current), name_words(other)
    if have and more and have[-1] == more[-1] and _more_complete(have[:-1], more[:-1]):
        return without_rank(str(other).strip())
    return str(current or "")


def _more_complete(have: list, more: list) -> bool:
    """``have``'s given words are ``more``'s, in order (an initial matching a word it begins),
    the FIRST ones matching each other ("D. Rae" is not "Robert D. Rae"; "J. Smith" not "Mary
    Jane Smith"), and ``more`` says more: an extra word or a spelled-out initial."""
    if have and not (more and _same_given(have[0], more[0])):
        return False
    rest = iter(more)
    spelled = False
    for h in have:
        for m in rest:
            if _same_given(h, m):
                spelled = spelled or m != h
                break
        else:
            return False
    return len(more) > len(have) or spelled


def _same_given(h: str, m: str) -> bool:
    """``h`` is the given word ``m``, or its initial."""
    return m == h or (len(h) == 1 and m.startswith(h))


def fullest_name(name: Any, others: Any) -> str:
    """The most complete of ``name`` and ``others`` (its aliases) that names the same person
    (``fuller_name``, folded): "R. D. Rae" with alias "Capt. Robert D. Rae" -> "Robert D. Rae".
    """
    best = str(name or "")
    for other in others or []:
        if isinstance(other, str):
            best = fuller_name(best, other)
    return best

"""Parse depicted person names from a figure caption (M3, multimodal epic).

HyperWar figure captions name the people in a photo using a few stable conventions, e.g.:
  "ALLIED INVASION CHIEFS. Left to right: General Bradley, Admiral Ramsay, Air Chief Marshal
   Tedder, General Eisenhower, General Montgomery, Air Chief Marshal Leigh-Mallory, General Smith."
  "GERMAN FIELD COMMANDERS. Upper left, General von Schlieben; upper right, General Marcks;
   lower left, General Geyr von Schweppenburg; lower right, General Dollmann."
  "General Eisenhower addresses paratroopers."

This module extracts the candidate person-name strings CONSERVATIVELY (only from an explicit
positional cue list, or clear military-title + name patterns) so prose captions don't yield false
positives. It is PURE (no I/O) — resolution to a PersonID happens in image_person_link.
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

# Positional cues that introduce a name LIST in a figure caption.
_POSITIONAL_CUE = re.compile(
    r"\b(left to right|right to left|upper left|upper right|lower left|lower right|"
    r"top to bottom|front row|back row|standing|seated|l to r)\s*[:,]?\s*",
    re.IGNORECASE,
)

# Military / honorific titles that reliably precede a person name in these captions.
_TITLES = (
    "general",
    "lt. general",
    "lieutenant general",
    "maj. gen.",
    "major general",
    "brig. gen.",
    "brigadier general",
    "gen.",
    "lt. col.",
    "lieutenant colonel",
    "colonel",
    "col.",
    "major",
    "maj.",
    "captain",
    "capt.",
    "admiral",
    "adm.",
    "air chief marshal",
    "air marshal",
    "air vice marshal",
    "field marshal",
    "marshal",
    "generalleutnant",
    "generalmajor",
    "generaloberst",
    "konteradmiral",
    "s/sgt.",
    "sgt.",
    "lt.",
    "lieutenant",
    "pvt.",
    "cpl.",
    # heads of state / government and further ranks (the Tehran Conference caption: "Marshal
    # Stalin, President Roosevelt, and Prime Minister Churchill")
    "president",
    "prime minister",
    "premier",
    "generalissimo",
    "general of the army",
    "reichsmarschall",
    "generalfeldmarschall",
    "feldmarschall",
    "grossadmiral",
    "fleet admiral",
    "vice admiral",
    "rear admiral",
    "air commodore",
    "commodore",
    "lt. gen.",
    "lieutenant-general",
    "major-general",
    "brigadier",
    "sergeant",
    "corporal",
    "private",
    "sir",
    "dr.",
    "mr.",
)
_TITLES_LONGEST_FIRST = tuple(sorted(_TITLES, key=len, reverse=True))
# Title + Name: a title token(s) followed by 1-4 Capitalized name tokens (incl. "von"/"de").
_TITLE_NAME = re.compile(
    r"\b((?i:"  # case-insensitive for the TITLE only; the name tokens stay case-sensitive
    + "|".join(re.escape(t) for t in sorted(_TITLES, key=len, reverse=True))
    + r"))\s+"
    r"((?:(?:von|van|de|der|den|du|le|la)\s+)?[A-Z][a-zA-Z.'-]+(?:\s+(?:von|van|de|der|den)\s+)?"
    r"(?:\s+[A-Z][a-zA-Z.'-]+){0,3})"
)

_MAX_NAMES = 20  # a figure caption never names more than a handful; cap defensively.


def parse_caption_depicted(caption: str) -> List[Tuple[str, Optional[int]]]:
    """The depicted names of a figure caption with each one's 1-based position from the LEFT when
    the caption says so ("Left to right: ..."; "Right to left: ..." is reversed), else None. The
    position counts every name of the list, matched to a record or not. Pure; never raises.
    """
    names = parse_caption_person_names(caption)
    if not names:
        return []
    order = _left_to_right_order(caption, names)
    return [(n, order.get(n.lower())) for n in names]


_LTR = re.compile(r"\b(left to right|l to r)\b", re.IGNORECASE)
_RTL = re.compile(r"\bright to left\b", re.IGNORECASE)


def _left_to_right_order(caption: str, names: List[str]) -> dict:
    """lower-cased name -> its position from the left, for the names the positional list gave."""
    cue = _POSITIONAL_CUE.search(caption)
    if not cue or not (_LTR.match(cue.group(0)) or _RTL.match(cue.group(0))):
        return {}
    listed: List[str] = []
    seen: set = set()
    _positional_pass(caption, listed, seen)
    n = len(listed)
    if _RTL.match(cue.group(0)):
        return {name.lower(): n - i for i, name in enumerate(listed)}
    return {name.lower(): i + 1 for i, name in enumerate(listed)}


def parse_caption_person_names(caption: str) -> List[str]:
    """Return depicted person names parsed from a figure caption (deduped, order-preserving).

    Strategy: (1) if a positional cue is present, take the name LIST after it, split on separators,
    and strip leading titles; (2) ALSO capture any explicit Title+Name occurrences anywhere. Both
    are conservative so a prose caption yields nothing. Pure; never raises.
    """
    if not caption or not isinstance(caption, str):
        return []
    names: List[str] = []
    seen: set = set()
    _positional_pass(caption, names, seen)
    _title_name_pass(caption, names, seen)
    return names


def _accumulate(raw: str, names: List[str], seen: set) -> None:
    """Clean a raw name chunk and append if new (order-preserving, capped)."""
    n = _clean_name(raw)
    if n and n.lower() not in seen and len(names) < _MAX_NAMES:
        names.append(n)
        seen.add(n.lower())


def _positional_pass(caption: str, names: List[str], seen: set) -> None:
    """(1) A positional cue ('Left to right:' etc.) introduces a name LIST — split + add each."""
    cue = _POSITIONAL_CUE.search(caption)
    if not cue:
        return
    for chunk in re.split(r"[;,]|\band\b", caption[cue.end() :]):
        chunk = chunk.strip().rstrip(".")
        if not chunk:
            continue
        # Trim trailing prose on the LAST list item ("Smith. This photograph was ...").
        chunk = _trim_prose(chunk)
        if len(chunk.split()) > 6:  # a long clause = we've left the name list
            break
        _accumulate(chunk, names, seen)


_SENTENCE_END = re.compile(r"(\w+)\.\s+[A-Z]")
# a full stop after these ends no sentence ("Mr. Hopkins", "Gen. Smith")
_ABBREVIATIONS = frozenset(t.rstrip(".") for t in _TITLES if t.endswith(".")) | {
    "mr",
    "mrs",
    "ms",
    "dr",
    "st",
}


def _trim_prose(chunk: str) -> str:
    """The chunk up to the first full stop that ends a sentence (the last list item may run on into
    prose: "Smith. This photograph ..."); a stop after a title abbreviation is not one.
    """
    for m in _SENTENCE_END.finditer(chunk):
        if m.group(1).lower() not in _ABBREVIATIONS:
            return chunk[: m.start() + len(m.group(1))].strip()
    return chunk.strip()


def _title_name_pass(caption: str, names: List[str], seen: set) -> None:
    """(2) Explicit Title+Name anywhere (single-subject captions). Skip positional-pass overlaps."""
    for m in _TITLE_NAME.finditer(caption):
        cand = _clean_name(m.group(2))
        if not cand:
            continue
        cl = cand.lower()
        if any(cl in n or n in cl for n in seen):
            continue
        _accumulate(cand, names, seen)


def _clean_name(raw: str) -> str:
    """Strip a leading military/honorific title + surrounding punctuation from a name chunk; keep
    the proper-name portion. Returns "" if nothing name-like remains."""
    s = raw.strip().strip(".,;:").strip()
    if not s:
        return ""
    # strip every leading title ("Prime Minister Churchill", "General of the Army Marshall")
    stripped = True
    while stripped:
        stripped = False
        low = s.lower()
        for t in _TITLES_LONGEST_FIRST:
            if low.startswith(t + " "):
                s = s[len(t) :].strip()
                stripped = True
                break
    # Require at least one Capitalized token (a real name), reject stray lowercase fragments.
    if not re.search(r"[A-Z][a-zA-Z]", s):
        return ""
    # Reject obviously-non-name trailing verbs/prose (a name chunk is short).
    if len(s.split()) > 4:
        return ""
    return s

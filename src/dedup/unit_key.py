"""Canonical unit key for people-group (unit) deduplication.

A unit's identity is (number-set, branch, echelon) derived from its name, NOT raw
string similarity. This makes "Ninth Division" / "9th Division" / "9th Infantry
Division" all match, while keeping genuinely different units apart.

Match rule (owner-confirmed):
  • numbers MUST match (same number-set);
  • branch: ABSENT -> defaults to 'infantry'; branch MISMATCH -> VETO
    (so "9th Armored" vs "9th Division"[=infantry default] do NOT match);
  • echelon: ABSENT -> unknown/permissive (no veto); PRESENT on both and DIFFERENT
    -> VETO (so "9th Division" vs "9th Regiment" do NOT match).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional, Set

# Echelon lexicon (size tier). Order independent; matched as whole words.
_ECHELON_TERMS = {
    "squad": "squad",
    "section": "section",
    "platoon": "platoon",
    "company": "company",
    "battery": "battery",
    "troop": "troop",
    "battalion": "battalion",
    "regiment": "regiment",
    "brigade": "brigade",
    "division": "division",
    "corps": "corps",
    "army": "army",
    "group": "group",
    "squadron": "squadron",
    "wing": "wing",
    "fleet": "fleet",
    "flotilla": "flotilla",
    "command": "command",
}

# SERVICE lexicon — the armed SERVICE (branch of service). A mismatch is an ABSOLUTE
# veto, same tier as nationality: 1st Marine Division != 1st Infantry Division (Army).
# Default is ARMY when no service marker (most WWII ground units; the infantry
# combat-arm default below only applies under Army).
_SERVICE_TERMS = {
    "marine": "USMC",
    "marines": "USMC",
    "usmc": "USMC",
    "navy": "USN",
    "naval": "USN",
    "usn": "USN",
    "fleet": "USN",
    "coast guard": "USCG",
    "uscg": "USCG",
    "air force": "USAAF",
    "air forces": "USAAF",
    "army air": "USAAF",
    "army air force": "USAAF",
    "army air forces": "USAAF",
    "air corps": "USAAF",
    "usaaf": "USAAF",
    "raf": "RAF",
    "royal air force": "RAF",
    "royal navy": "RN",
}

# COMBAT ARM lexicon — the arm WITHIN a service (primarily Army). Mismatch -> veto.
# Infantry is the default ONLY when the service is Army (see derive_unit_key).
_ARM_TERMS = {
    "infantry": "infantry",
    "armored": "armored",
    "armoured": "armored",
    "armor": "armored",
    "tank": "armored",
    "panzer": "armored",
    "cavalry": "cavalry",
    "volksgrenadier": "volksgrenadier",
    "volks grenadier": "volksgrenadier",
    "grenadier": "volksgrenadier",
    "airborne": "airborne",
    "parachute": "airborne",
    "glider": "airborne",
    "parachute infantry": "airborne",
    "artillery": "artillery",
    "field artillery": "artillery",
    "engineer": "engineer",
    "engineers": "engineer",
    "signal": "signal",
    "mountain": "mountain",
    "ranger": "ranger",
    "commando": "commando",
}

# Abbreviation expansions applied to the name before term extraction. Order matters
# (longer/compound first). Maps common unit abbreviations to spelled-out words so the
# echelon/branch terms are found. e.g. "502 PIR" -> parachute infantry regiment.
_ABBREVIATIONS = [
    (r"\bpir\b", "parachute infantry regiment"),
    (r"\bgir\b", "glider infantry regiment"),
    (r"\binf\s*div\b", "infantry division"),
    (r"\barmd?\s*div\b", "armored division"),
    (r"\bcav\s*div\b", "cavalry division"),
    (r"\bpz\s*div\b", "panzer division"),
    (r"\bvg\s*div\b", "volksgrenadier division"),
    (r"\bvg\b", "volksgrenadier"),
    (r"\babn\b", "airborne"),
    (r"\binf\b", "infantry"),
    (r"\barmd\b", "armored"),
    (r"\bad\b", "armored division"),
    (r"\bcav\b", "cavalry"),
    (r"\bpz\b", "panzer"),
    (r"\barty\b", "artillery"),
    (r"\bfa\b", "field artillery"),
    (r"\bengr?\b", "engineer"),
    (r"\bbn\b", "battalion"),
    (r"\bregt?\b", "regiment"),
    (r"\bdiv\b", "division"),
    (r"\bbde\b", "brigade"),
    (r"\bco\b", "company"),
    (r"\bbtry\b", "battery"),
    (r"\bsqdn\b", "squadron"),
]

_ORDINAL_WORDS = {
    "first": "1",
    "second": "2",
    "third": "3",
    "fourth": "4",
    "fifth": "5",
    "sixth": "6",
    "seventh": "7",
    "eighth": "8",
    "ninth": "9",
    "tenth": "10",
    "eleventh": "11",
    "twelfth": "12",
    "thirteenth": "13",
    "fourteenth": "14",
    "fifteenth": "15",
    "sixteenth": "16",
    "seventeenth": "17",
    "eighteenth": "18",
    "nineteenth": "19",
    "twentieth": "20",
}

_ROMAN = {
    "i": "1",
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "v": "5",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "x": "10",
    "xi": "11",
    "xii": "12",
    "xiii": "13",
    "xiv": "14",
    "xv": "15",
    "xvi": "16",
    "xvii": "17",
    "xviii": "18",
    "xix": "19",
    "xx": "20",
}


@dataclass(frozen=True)
class UnitKey:
    numbers: frozenset
    service: str  # armed service (ARMY default); absolute-veto on mismatch
    arm: Optional[str]  # combat arm within the service (infantry default under ARMY)
    echelon: Optional[str]  # None = unknown/permissive
    # Nationality of the formation (german/british/...), None = not stated. Outside equality and
    # the hash (compare=False) so key grouping and the numbers/service/arm/echelon identity are
    # exactly as before; it is read only by the shared veto in unit_keys_match.
    nation: Optional[str] = field(default=None, compare=False)


def _expand(name: str) -> str:
    s = name.lower()
    for pat, repl in _ABBREVIATIONS:
        s = re.sub(pat, repl, s)
    return s


# Single-letter roman tokens ("c", "i", "l") are also company/battery letters. They count as a
# number only when the next echelon noun is not a company-level one ("I Armored Corps").
_LETTER_UNITS = {"company", "co", "troop", "trp", "battery", "btry", "bty"}
_ROMAN_ECHELON_NOUNS = frozenset(_ECHELON_TERMS) | {"squadrons", "regiments"}


def _roman_value(tok: str) -> Optional[str]:
    value = _ROMAN.get(tok)
    if value is not None:
        return value
    parsed = _parse_roman(tok)
    return None if parsed is None else str(parsed)


def _echelon_follows(tokens: list) -> bool:
    """True when the first echelon noun within three words is not a company-level one."""
    for nxt in tokens[:3]:
        if nxt in _LETTER_UNITS or any(c.isdigit() for c in nxt):
            return False
        if nxt in _ROMAN_ECHELON_NOUNS:
            return True
    return False


# Echelons where a single-letter Roman numeral is a real designation ("I Corps", "V Armored
# Corps"); before squadron/battalion/flight/company the letter is a sub-unit letter.
_SINGLE_LETTER_ROMAN_NOUNS = frozenset({"corps", "army", "armies", "fleet"})
_SINGLE_LETTER_ROMAN_MODIFIERS = frozenset(
    {"armored", "armoured", "airborne", "amphibious", "air"}
)


def _single_letter_numeral_ok(following: list) -> bool:
    """True when a corps/army-level noun follows, optionally after one modifier ("armored")."""
    if following[0] in _SINGLE_LETTER_ROMAN_MODIFIERS:
        following = following[1:2]
    return bool(following) and following[0] in _SINGLE_LETTER_ROMAN_NOUNS


def _roman_number(tokens: list, i: int) -> Optional[str]:
    """The arabic number of the roman-numeral token at ``i``, or None when it is not a number.

    Numerals of 2+ letters without c/d/m (VII, XXXIV, LXVI) are accepted as before. A SINGLE
    letter (I, V, X, L, C, D, M) is a company/battery letter ("Company C", "Battery L"), and a
    word that happens to be a numeral over 99 ("civ" = 104) is a word: both count only when an
    echelon noun other than company/troop/battery follows within three words ("I Corps",
    "V Armored Corps", "CII Corps")."""
    tok = tokens[i]
    value = _roman_value(tok)
    if value is None or (len(tok) > 1 and not set(tok) & set("cdm")):
        return value
    if i > 0 and tokens[i - 1] in _LETTER_UNITS:
        return None
    if len(tok) == 1 and not (
        i + 1 < len(tokens) and _single_letter_numeral_ok(tokens[i + 1 :])
    ):
        return None
    return value if _echelon_follows(tokens[i + 1 :]) else None


def _numbers(name: str) -> Set[str]:
    low = name.lower()
    nums: Set[str] = set()
    for m in re.finditer(r"(\d+)(?:st|nd|rd|th|d)\b", low):
        nums.add(m.group(1))
    for m in re.finditer(r"\b(\d+)\b", low):
        nums.add(m.group(1))
    tokens = [t for t in re.split(r"[^a-z0-9]+", low) if t]
    for i, w in enumerate(tokens):
        if w in _ORDINAL_WORDS:
            nums.add(_ORDINAL_WORDS[w])
        else:
            # Roman numerals (used for corps) unify with arabic: 'VII Corps' == '7th Corps'
            # (owner-confirmed), including the higher numerals (LXVI, LVIII, XLVII) from the
            # canonical-numeral parser, so real words ("div", "mix") are never misread.
            roman = _roman_number(tokens, i)
            if roman is not None:
                nums.add(roman)
    return nums


def _parse_roman(token: str) -> Optional[int]:
    """Parse a lowercase token as a canonical Roman numeral (1-399), else None.

    Validates by round-trip (int->roman==token) so only genuine numerals match —
    'div'/'mix'/'did' are rejected. Used for WWII corps designations above XX
    (e.g. 'lxvi' -> 66, 'lviii' -> 58, 'xlvii' -> 47)."""
    if not token or any(c not in "ivxlcdm" for c in token):
        return None
    vals = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
    total, prev = 0, 0
    for c in reversed(token):
        v = vals[c]
        total += -v if v < prev else v
        prev = max(prev, v)
    if total <= 0 or total > 399:
        return None
    return total if _to_roman(total) == token else None


def _to_roman(n: int) -> str:
    """Canonical lowercase roman for 1..399 (enough for corps numerals)."""
    table = [
        (100, "c"),
        (90, "xc"),
        (50, "l"),
        (40, "xl"),
        (10, "x"),
        (9, "ix"),
        (5, "v"),
        (4, "iv"),
        (1, "i"),
    ]
    out = []
    for val, sym in table:
        while n >= val:
            out.append(sym)
            n -= val
    return "".join(out)


# Echelon nouns that occupy the 'size' slot; a word just before one of these that is
# NOT a known arm is treated as an (unrecognized) branch modifier.
_ECHELON_NOUNS = (
    r"(?:division|regiment|brigade|battalion|corps|army|squadron|wing|group|command)"
)
# Words in the branch slot that are structural, not a branch (skip them).
_SLOT_SKIP = {
    "us",
    "u",
    "s",
    "british",
    "french",
    "german",
    "italian",
    "polish",
    "canadian",
    "soviet",
    "russian",
    "the",
    "ss",
    "panzer",
}

# Non-US nationality/formation markers: when present, the US infantry-default convention
# does NOT apply (a German/British/Soviet/SS/Panzer/Volksgrenadier bare division is not
# infantry-by-default). The infantry default is purely a US Army designation.
_NON_US_SIGNAL = re.compile(
    r"\b(panzer|volksgrenadier|volks\s*grenadier|vg|waffen|wehrmacht|ss|german|germany|"
    r"british|britain|english|soviet|russian|russia|japanese|japan|italian|italy|"
    r"french|france|polish|poland|canadian|canada|grenadier)\b"
)


_NATION_MARKERS = {
    "german": r"panzer|volksgrenadier|volks\s*grenadier|waffen|wehrmacht|ss|german|germany|luftwaffe",
    "british": r"british|britain|english",
    "soviet": r"soviet|russian|russia",
    "japanese": r"japanese|japan",
    "italian": r"italian|italy",
    "french": r"french|france",
    "polish": r"polish|poland",
    "canadian": r"canadian|canada",
    "us": r"us|u\.s\.?|american|united\s+states",
}
_NATION_RES = {
    n: re.compile(rf"(?<![\w.])(?:{p})(?![\w])") for n, p in _NATION_MARKERS.items()
}


def detect_nation(expanded: str) -> Optional[str]:
    """The ONE nationality a (lower-cased, abbreviation-expanded) unit name states, else None
    (no marker, or markers of several nations: ambiguous is never a veto)."""
    found = {n for n, rx in _NATION_RES.items() if rx.search(expanded)}
    return next(iter(found)) if len(found) == 1 else None


def group_name_nation(name: str) -> Optional[str]:
    """Nationality stated by a raw unit/group name (see ``detect_nation``)."""
    return detect_nation(_expand(name or ""))


def _non_us_signal(expanded: str) -> bool:
    """True if the name carries a non-US nationality/formation marker (so the US-only
    infantry default must NOT fire)."""
    return bool(_NON_US_SIGNAL.search(expanded))


def _branch_modifier(expanded: str) -> Optional[str]:
    """Return an unrecognized branch-like adjective in the 'branch slot' right before the
    echelon noun ('fighter division', 'alpini division', 'volksgrenadier division'), or
    None. Signals a NON-infantry arm — captured as a distinct arm value so it vetoes
    against 'infantry'. Known arms and structural words return None (handled elsewhere).
    """
    m = re.search(rf"\b([a-z]+)\s+{_ECHELON_NOUNS}\b", expanded)
    if not m:
        return None
    word = m.group(1)
    if word in _SLOT_SKIP:
        return None
    # service words (marine/naval/air/…) and known arms are not 'unknown' arms
    if word in _SERVICE_TERMS or word in _ARM_TERMS:
        return None
    # a service-mapped token (e.g. "marine"->USMC) is a service, not an arm
    if any(word == k for k in _SERVICE_TERMS):
        return None
    if re.fullmatch(r"\d+(?:st|nd|rd|th|d)?", word):
        return None
    # ordinal words in the slot ("ninth division") are the NUMBER, not a branch
    if word in _ORDINAL_WORDS or word in _ROMAN:
        return None
    return word


def _first_term(expanded: str, lexicon: dict) -> Optional[str]:
    # match multi-word terms first (e.g. "field artillery", "parachute infantry")
    for term in sorted(lexicon, key=lambda t: -len(t)):
        if re.search(rf"\b{re.escape(term)}\b", expanded):
            return lexicon[term]
    return None


import os
import threading
from functools import lru_cache
from pathlib import Path

#: The curated table, anchored to the repo (not the CWD): a required runtime table
#: (src/utils/runtime_tables).
NICKNAMES_PATH = Path(__file__).resolve().parents[2] / "data" / "unit_nicknames.yaml"


class NicknameTableError(RuntimeError):
    """The unit nickname table is missing or unreadable. Dedup must not run without it (it would
    silently stop merging nicknamed units), so this holds the step instead of returning {}.
    """


_alerted_paths: set = (
    set()
)  # tables whose failure was already alerted (once per process)
_alert_lock = threading.Lock()


def reset_nickname_state() -> None:
    """Forget the loaded tables and the alert latch (a new run, or tests)."""
    _load_nicknames.cache_clear()
    with _alert_lock:
        _alerted_paths.clear()


def _alert_unreadable_once(path: str, e: Exception) -> None:
    """The one actionable alert for an unreadable table: lru_cache never caches an exception, so
    every call re-reads the file and raises again, but only the first failure per path alerts.
    """
    from src.utils.observe import observe_error

    with _alert_lock:
        if path in _alerted_paths:
            return
        _alerted_paths.add(path)
    observe_error(
        "unit_key",
        "nicknames_unreadable",
        path=path,
        err=f"{type(e).__name__}: {str(e)[:80]}",
        note="data/unit_nicknames.yaml is missing or corrupt, so unit dedup is held (it would "
        "otherwise run without nickname merging). Restore the file (git checkout "
        "data/unit_nicknames.yaml) or fix UNIT_NICKNAMES_PATH, then re-run",
    )


@lru_cache(maxsize=2)
def _load_nicknames(path: str) -> dict:
    """Load the curated nickname -> canonical-name map. A missing/corrupt table raises
    NicknameTableError on EVERY call (the step holds) but alerts once per process and path;
    lru_cache never caches an exception, so a fixed file is picked up on the next call.
    """

    try:
        import yaml

        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(path)
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        table = {
            str(k).strip().lower(): str(v)
            for k, v in (data.get("nicknames", {}) or {}).items()
        }
        with _alert_lock:
            _alerted_paths.discard(
                path
            )  # readable again: a later failure alerts afresh
        return table
    except Exception as e:
        _alert_unreadable_once(path, e)
        raise NicknameTableError(f"unit nickname table unreadable: {path}") from e


def resolve_nickname(name: str) -> Optional[str]:
    """If ``name`` (or a cleaned form) is a known unit nickname, return the canonical
    unit name; else None. Tolerates a leading 'the' and surrounding punctuation."""
    if not name:
        return None
    path = os.getenv("UNIT_NICKNAMES_PATH") or str(NICKNAMES_PATH)
    table = _load_nicknames(path)
    key = name.strip().lower().strip("\"'.,")
    if key in table:
        return table[key]
    if key.startswith("the ") and key[4:] in table:
        return table[key[4:]]
    return None


def derive_unit_key(name: str, *, infantry_default: bool = True) -> UnitKey:
    """Derive (numbers, service, arm, echelon) from a unit name.

    A known NICKNAME ("Screaming Eagles") is resolved to its canonical name first.
    service defaults to ARMY when no service marker is present. echelon stays None when
    absent. arm (combat arm) defaults to 'infantry' ONLY at the DIVISION or REGIMENT
    echelon under Army — WWII bare numbered divisions/regiments are infantry by default,
    but a bare 'battalion'/'company' is NOT reliably infantry, so arm stays unknown below
    regiment. Combat Commands (CCA/CCB/CCR) are the armored-division brigade-equivalent
    combined-arms formations: recognized as echelon 'combat_command', arm 'armored',
    with the command letter captured so CCA/CCB/CCR stay distinct.
    """
    canonical = resolve_nickname(name)
    source = canonical if canonical else (name or "")
    expanded = _expand(source)

    cc = re.search(r"\bcc[\s\-]*([abr])\b", expanded) or re.search(
        r"\bcombat command\s+([abr])\b", expanded
    )
    numbers = set(_numbers(source))
    service = _first_term(expanded, _SERVICE_TERMS) or "ARMY"
    arm = _first_term(expanded, _ARM_TERMS)
    echelon = _first_term(expanded, _ECHELON_TERMS)

    if cc:
        # CC letter is the discriminating designator; a CC is an armored combined-arms
        # formation of an armored division.
        numbers.add(f"cc{cc.group(1)}")
        echelon = "combat_command"

    # Exclusion modifier ("3d Armored Division (less CCB)", "... minus CCA", "(-)"):
    # a task-tailored formation MINUS a component is NOT the whole formation, and NOT the
    # excluded component. Stamp a distinguishing token so its key differs from both (rides
    # the number-set veto in unit_keys_match). The excluded component (if named) is folded
    # in so "less CCA" and "less CCB" stay distinct too.
    m_excl = re.search(r"\b(?:less|minus)\s+([a-z0-9]+)\b", expanded)
    if m_excl:
        numbers.add(f"less-{m_excl.group(1)}")
    elif re.search(r"\(\s*-\s*\)", expanded):
        numbers.add("less-x")

    arm = _resolve_arm(arm, expanded, service, echelon, bool(cc), infantry_default)
    return UnitKey(
        numbers=frozenset(numbers),
        service=service,
        arm=arm,
        echelon=echelon,
        nation=detect_nation(expanded),
    )


def _resolve_arm(arm, expanded, service, echelon, is_cc, infantry_default):
    """Resolve the combat arm: a CC is armored; an explicit-but-unknown branch modifier
    is captured (so it vetoes vs infantry); otherwise apply the US-only infantry default
    at division/regiment when no non-US signal is present."""
    if arm:
        return arm
    if is_cc:
        return "armored"
    unknown_mod = _branch_modifier(expanded)
    if unknown_mod:
        return unknown_mod
    # Infantry default is PURELY a US Army designation (bare "9th Division" = infantry),
    # only at division/regiment, and only without a non-US nationality/formation signal.
    if (
        service == "ARMY"
        and infantry_default
        and echelon in ("division", "regiment")
        and not _non_us_signal(expanded)
    ):
        return "infantry"
    return None


# Echelons where an unmarked bare number ("5th Army") is an Allied formation: a German record
# always names its nationality or arm ("5th Panzer Army"), so one-sided German there is a veto.
_UNMARKED_ALLIED_ECHELONS = ("army", "corps")


def _nation_mismatch(k1: UnitKey, k2: UnitKey) -> Optional[str]:
    """Nationality veto: two stated nations that differ, or a German-marked side against an
    unmarked army/corps (bare "5th Army" is not "5th Panzer Army")."""
    n1, n2 = k1.nation, k2.nation
    if n1 and n2:
        return f"nationality mismatch ({n1} vs {n2})" if n1 != n2 else None
    stated = n1 or n2
    other = k2 if n1 else k1
    if stated == "german" and other.echelon in _UNMARKED_ALLIED_ECHELONS:
        return f"nationality mismatch ({stated} vs unstated {other.echelon})"
    return None


def _unit_key_attr_mismatch(k1: UnitKey, k2: UnitKey) -> Optional[str]:
    """Return an arm/echelon mismatch reason (both sides specified + differing), else None."""
    if k1.arm and k2.arm and k1.arm != k2.arm:
        return f"arm mismatch ({k1.arm} vs {k2.arm})"
    if k1.echelon and k2.echelon and k1.echelon != k2.echelon:
        return f"echelon mismatch ({k1.echelon} vs {k2.echelon})"
    return None


def _unit_key_mismatch_reason(k1: UnitKey, k2: UnitKey) -> Optional[str]:
    """Return the first disqualifying reason (in priority order), or None if the keys match.

    Order is significant: earlier checks short-circuit later ones (identity semantics).
    """
    if k1.numbers != k2.numbers:
        return "number mismatch"
    if not k1.numbers:
        return "no unit number"
    # A bare Combat Command (letter, no parent division) is underspecified — can't match.
    if _is_bare_combat_command(k1.numbers):
        return "combat command without parent division (underspecified)"
    if k1.service != k2.service:
        return f"service mismatch ({k1.service} vs {k2.service})"
    return _nation_mismatch(k1, k2) or _unit_key_attr_mismatch(k1, k2)


def unit_keys_match(k1: UnitKey, k2: UnitKey) -> tuple[bool, str]:
    """Apply the match rule. Returns (match, reason)."""
    reason = _unit_key_mismatch_reason(k1, k2)
    if reason is not None:
        return False, reason
    arm = k1.arm or k2.arm or "unspecified"
    ech = k1.echelon or k2.echelon or "unspecified"
    return (
        True,
        f"canonical unit key match (#{sorted(k1.numbers)} {k1.service} {arm} {ech})",
    )


def defaulted_arm_review_reason(name1: str, name2: str) -> Optional[str]:
    """Review-candidate reason when two names fail the strict key match ONLY because one side's
    arm is the infantry DEFAULT (no arm stated) and the other states a non-infantry arm, with
    number/service/echelon otherwise compatible — e.g. "82d Division" vs "82d Airborne Division"
    (WWII histories routinely drop "Airborne"). The strict veto is kept for linking; this only
    surfaces the pair for HUMAN review (never an auto-merge). Explicit-vs-explicit arm mismatches
    ("9th Infantry Division" vs "9th Armored Division") and service/nationality vetoes stay vetoes.
    """
    k1, k2 = derive_unit_key(name1), derive_unit_key(name2)
    if not (k1.numbers and k2.numbers) or unit_keys_match(k1, k2)[0]:
        return None
    raw1 = derive_unit_key(name1, infantry_default=False)
    raw2 = derive_unit_key(name2, infantry_default=False)
    if (raw1.arm is None) == (raw2.arm is None):
        return (
            None  # both explicit (a real veto) or both absent (strict match handled it)
        )
    if not unit_keys_match(raw1, raw2)[0]:
        return None
    explicit = raw1.arm or raw2.arm
    return f"arm unstated on one side (defaulted infantry) vs {explicit} — review"


def is_bare_combat_command(name: str) -> bool:
    """True for a unit name that is a Combat Command with no parent division ("Combat Command B",
    "CCR"): it names a different formation in every armored division (public: dedup rules use it).
    """
    return _is_bare_combat_command(derive_unit_key(name).numbers)


def _is_bare_combat_command(numbers) -> bool:
    """True if the number-set has a CC letter but NO parent-division number — a bare
    Combat Command is underspecified (composition is task-organized; letter+division is
    the only reliable identity)."""
    nums = [str(n) for n in numbers]
    has_cc = any(n.startswith("cc") for n in nums)
    has_division_number = any(not n.startswith("cc") for n in nums)
    return has_cc and not has_division_number

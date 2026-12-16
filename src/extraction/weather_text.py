"""Deterministic readings of a weather statement's own words (no Grok, no network).

The model quotes the text; these functions read the numbers and labels OUT of what was quoted, so a
value is always backed by words the record carries (owner 2026-12-16):

* wind: ``wind_speed_low/high/unit`` and ``wind_direction`` from "fifteen to twenty knots from the
  northeast", "25 to 31 knots", "Force 5", "20 miles an hour";
* temperature: ``temperature`` + ``temperature_unit`` from ``temperature_text`` ("40 degrees
  Fahrenheit", "minus 5 degrees centigrade"); a number with no stated unit stays unset;
* clock: ``time_source`` ONLY when the text states whose clock ("German time", "Double British
  Summer Time", "Zulu", "local time"), with the words; otherwise the side of the source document
  (``infer_source_side``) with basis ``inferred_from_source``; never guessed;
* altitude: an air observation takes it ONLY from the text (basis ``stated``, the words); a ground
  (or sea) observation is assumed at ground level (basis ``ground_level_assumed``).

Every function is pure and idempotent; a value the statement already carries is never replaced
(``fill_text_fields`` only fills what is empty).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

_ONES = {
    w: i
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {
    w: (i + 2) * 10
    for i, w in enumerate(
        "twenty thirty forty fifty sixty seventy eighty ninety".split()
    )
}
_WORD_NUM = (
    r"(?:(?:"
    + "|".join(_TENS)
    + r")(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?|"
    + "|".join(sorted(_ONES, key=len, reverse=True))
    + r"|(?:a|one) hundred)"
)
NUMBER = rf"(?:\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?|\d+(?:\.\d+)?|{_WORD_NUM})"
_SEP = r"\s*(?:to|-|–|—|and|or)\s*"


def number_value(token: str) -> Optional[float]:
    """A number written in digits or words ("25", "1,200", "twenty-five", "a hundred")."""
    t = token.strip().lower().replace(",", "")
    try:
        return float(t)
    except ValueError:
        pass
    if t in ("a hundred", "one hundred"):
        return 100.0
    if t in _ONES:
        return float(_ONES[t])
    parts = re.split(r"[- ]", t)
    if parts and parts[0] in _TENS:
        extra = _ONES.get(parts[1], 0) if len(parts) > 1 else 0
        return float(_TENS[parts[0]] + extra)
    return None


# ---- wind -----------------------------------------------------------------------------------------

_WIND_UNIT_WORDS = (
    (r"knots?|kts?", "knots"),
    (r"mph|m\.p\.h\.?|miles?\s+(?:an|per)\s+hour", "mph"),
    (r"km/h|kph|kilomet(?:er|re)s?\s+(?:an|per)\s+hour", "kmh"),
    (r"m/s|met(?:er|re)s?\s+(?:a|per)\s+second", "ms"),
)
_WIND_SPEED = re.compile(
    rf"(?P<lo>{NUMBER})(?:{_SEP}(?P<hi>{NUMBER}))?\s*"
    r"(?P<unit>" + "|".join(f"(?:{w})" for w, _ in _WIND_UNIT_WORDS) + r")\b",
    re.I,
)
_BEAUFORT = re.compile(
    rf"\b(?:beaufort\s+(?:scale\s+|force\s+)?|(?P<bare>force)\s+)(?P<lo>{NUMBER})(?:{_SEP}(?P<hi>{NUMBER}))?\b",
    re.I,
)
_COMPASS = (
    r"(?:north|south)(?:[- ]?(?:east|west))?|east|west|"
    r"(?:north|south)[- ]?(?:east|west)?erly|easterly|westerly"
)
_WIND_FROM = re.compile(rf"\bfrom\s+the\s+(?:{_COMPASS})\b", re.I)
_WIND_ADJ = re.compile(rf"\b(?:{_COMPASS})\s+winds?\b", re.I)
_WIND_WORD = re.compile(r"\b(?:wind|winds|gale|gales|breeze|gusts?|gusty)\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?;])\s+")


def _unit_name(raw: str) -> str:
    for pattern, name in _WIND_UNIT_WORDS:
        if re.fullmatch(pattern, raw.strip(), re.I):
            return name
    return ""


def _wind_sentences(
    wind_text: Optional[str], quote: Optional[str]
) -> List[Tuple[str, bool]]:
    """``(sentence, from_quote)`` to read: the model's ``wind_text``, then the quote's sentences
    that name a wind. The quote is read ONLY when there is a ``wind_text`` (the model found wind in
    the statement): scanning every quote for numbers read ships' speeds as winds."""
    if not (wind_text and wind_text.strip()):
        return []
    return [(wind_text, False)] + [
        (s, True) for s in _SENTENCE.split(quote or "") if _WIND_WORD.search(s)
    ]


_CEILING = re.compile(
    r"(?:up to|not exceed|no more than|at most|as much as|maximum of|not more than)\s*$",
    re.I,
)
_FLOOR = re.compile(r"(?:at least|more than|over|exceeding|minimum of|above)\s*$", re.I)


Speed = Tuple[Optional[float], Optional[float], str, str]  # low, high, unit, span


def _bounds(
    sentence: str, m: "re.Match[str]", lo: float, hi: float
) -> Tuple[Optional[float], Optional[float]]:
    """(low, high) of one match: "up to 24 knots" / "did not exceed fifteen knots" state only a
    high, "at least 30 knots" only a low."""
    before = sentence[max(0, m.start() - 24) : m.start()]
    if not m.group("hi") and _CEILING.search(before):
        return None, lo
    if not m.group("hi") and _FLOOR.search(before):
        return lo, None
    return min(lo, hi), max(lo, hi)


_NOT_WIND_SCALE = re.compile(r"(?:task|striking|naval|air|battle)\s+$", re.I)
_NOT_WIND_SPEED = re.compile(
    r"(?:making|speed(?:\s+of)?|steaming|steamed|cruising|proceeding\s+at|at\s+a\s+speed\s+of)\s+$",
    re.I,
)
_WIND_WORD_LAST = re.compile(r"\b(?:wind|winds|gale|gales|breeze|gusts?)\s*$", re.I)
_CLAUSE_END = re.compile(r"[,;:.]")
_NEAR_WORDS = (
    6  # a speed counts as the wind's only within this many words of a wind word
)


def _ship_speed_before(before: str) -> bool:
    """True when the text before a number ends in a ship's-speed phrase ("making", "steaming",
    "speed of", "at a speed of") that no wind word directly precedes in its clause: "wind speed of
    20 knots" and "winds at a speed of 20 knots" are winds, "the convoy's speed of 8 knots" is not.
    """
    found = _NOT_WIND_SPEED.search(before)
    if not found:
        return False
    clause = _CLAUSE_END.split(before[: found.start()])[-1]
    return not _WIND_WORD_LAST.search(clause)


_WIND_BEFORE_FORCE = re.compile(r"\b(?:wind|winds)\s+$", re.I)
_WIND_SOON_AFTER = re.compile(
    r"^(?:\s+\w+){0,2}?\s+(?:wind|winds|gale|gales|breeze)\b", re.I
)


def _force_is_wind(sentence: str, m: "re.Match[str]") -> bool:
    """A bare "force N" is a Beaufort force only beside a wind word: "wind force 6", "force 6
    winds", "a force 8 gale"; "the assault force three miles out" is a unit."""
    if _WIND_BEFORE_FORCE.search(sentence[: m.start()]):
        return True
    return bool(_WIND_SOON_AFTER.match(sentence[m.end() :]))


def _beaufort(sentence: str) -> Optional[Speed]:
    """A Beaufort force (0-12) written "Beaufort 5" / "force 5 to 6"; "Task Force 34" is a fleet."""
    for m in _BEAUFORT.finditer(sentence):
        if _NOT_WIND_SCALE.search(sentence[: m.start()]):
            continue
        if m.group("bare") and not _force_is_wind(sentence, m):
            continue
        lo = number_value(m.group("lo"))
        hi = number_value(m.group("hi")) if m.group("hi") else lo
        if lo is None or hi is None or not (0 <= min(lo, hi) and max(lo, hi) <= 12):
            continue
        return min(lo, hi), max(lo, hi), "beaufort", m.group(0)
    return None


def _near_wind(sentence: str, m: "re.Match[str]") -> bool:
    """True when a wind word stands within a few words of the match."""
    before = " ".join(sentence[: m.start()].split()[-_NEAR_WORDS:])
    after = " ".join(sentence[m.end() :].split()[:_NEAR_WORDS])
    return bool(_WIND_WORD.search(before) or _WIND_WORD.search(after))


def _speed_of(sentence: str, from_quote: bool = False) -> Optional[Speed]:
    """(low, high, unit, span) of the first stated wind speed in ``sentence``. A speed read from
    the quote must stand near a wind word; a ship's "making 15 knots" is never the wind.
    """
    for m in _WIND_SPEED.finditer(sentence):
        lo = number_value(m.group("lo"))
        hi = number_value(m.group("hi")) if m.group("hi") else lo
        unit = _unit_name(m.group("unit"))
        if lo is None or hi is None or not unit:
            continue
        if _ship_speed_before(sentence[: m.start()]):
            continue
        if from_quote and not _near_wind(sentence, m):
            continue
        low, high = _bounds(sentence, m, lo, hi)
        return low, high, unit, m.group(0)
    return _beaufort(sentence)


def parse_wind(wind_text: Optional[str], quote: Optional[str]) -> Dict[str, Any]:
    """``wind_speed_low/high/unit`` and ``wind_direction`` the words state ({} keys absent when
    not stated). Reads ``wind_text``, then the wind sentences of the quote; with no ``wind_text``
    nothing is read.
    """
    out: Dict[str, Any] = {}
    for sentence, from_quote in _wind_sentences(wind_text, quote):
        if "wind_speed_unit" not in out:
            speed = _speed_of(sentence, from_quote)
            if speed:
                out.update(
                    wind_speed_low=speed[0],
                    wind_speed_high=speed[1],
                    wind_speed_unit=speed[2],
                    _span=speed[3],
                )
        if "wind_direction" not in out:
            d = _WIND_FROM.search(sentence) or _WIND_ADJ.search(sentence)
            if d:
                phrase = re.sub(r"\s+winds?$", "", d.group(0), flags=re.I)
                out["wind_direction"] = phrase
    return out


# ---- temperature ----------------------------------------------------------------------------------

_TEMP = re.compile(
    rf"(?P<neg>minus\s+)?(?P<n>-?{NUMBER})\s*(?:degrees?|°|º)(?:\s*(?P<unit>(?:fahrenheit|centigrade|celsius|F|C)(?![a-z])))?"
    r"(?:(?P<below>\s+below\s+zero)(?:\s*(?P<unit2>fahrenheit|centigrade|celsius|F|C)(?![a-z]))?)?",
    re.I,
)
_TEMP_UNITS = {"fahrenheit": "F", "f": "F", "centigrade": "C", "celsius": "C", "c": "C"}


_RANGE_BEFORE = re.compile(rf"{NUMBER}\s*(?:to|and|or|-|–|—)?\s*$", re.I)


def parse_temperature(text: Optional[str]) -> Optional[Tuple[float, str]]:
    """(value, "C" | "F") when ``text`` states ONE number AND a unit ("40 degrees Fahrenheit",
    "40°F", "minus 5 degrees centigrade"), else None: a bare "40 degrees" has no stated unit, and
    a range ("5 to 10 degrees F") is not one temperature (the record has no field for a range).
    """
    body = text or ""
    for m in _TEMP.finditer(body):
        unit = _TEMP_UNITS.get((m.group("unit") or m.group("unit2") or "").lower())
        value = number_value(m.group("n").lstrip("-"))
        if unit is None or value is None or _range_start(body, m):
            continue
        return (-value if _is_negative(m) else value), unit
    return None


def _is_negative(m: "re.Match[str]") -> bool:
    return bool(m.group("neg") or m.group("n").startswith("-") or m.group("below"))


def _range_start(body: str, m: "re.Match[str]") -> bool:
    """True when the temperature match is the first number of a range ("5 to 10 degrees", "5-10
    degrees")."""
    before = body[: m.start()]
    return bool(_RANGE_BEFORE.search(before)) and (
        m.group("n").startswith("-")
        or bool(re.search(r"(?:to|and|or|-|–|—)\s*$", before, re.I))
    )


# ---- whose clock ----------------------------------------------------------------------------------

_CLOCKS: Tuple[Tuple[str, str], ...] = (
    (
        r"\bgerman (?:summer |daylight )?time\b|\bberlin time\b|\bcentral european (?:summer )?time\b",
        "German",
    ),
    (
        r"\b(?:double )?british (?:double )?summer time\b|\bBDST\b|\ballied time\b",
        "Allied",
    ),
    (
        r"\bzulu\b|\bgmt\b|\bgreenwich (?:mean )?time\b|\butc\b|\b\d{4}\s?z\b",
        "Zulu",
    ),
    (
        r"\blocal time\b|\b\d{3,4}\s*(?:hours\s*)?local\b|\bby the local clock\b",
        "Local",
    ),
)
_CLOCK_RES = tuple((re.compile(p, re.I), label) for p, label in _CLOCKS)


def detect_clock(quote: Optional[str]) -> Optional[Tuple[str, str]]:
    """(label, the words) when the text states whose clock it uses (the earliest statement)."""
    best: Optional[Tuple[int, str, str]] = None
    for rx, label in _CLOCK_RES:
        m = rx.search(quote or "")
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), label, m.group(0))
    return (best[1], best[2]) if best else None


# the side of a source document, from its series / slug (no author nationality exists in book
# metadata yet: TODO). A side is a label for the document, never for a statement's own clock.
_SIDE_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (
        re.compile(
            r"kriegstagebuch|wehrmacht|oberkommando|\bOKW\b|\bOKH\b|^(?:GER|DE)[-_]",
            re.I,
        ),
        "German",
    ),
    (
        re.compile(
            r"united states army|u\.?s\.? (?:army|navy|air)|^USA[-_]|\bHMSO\b|royal|british|"
            r"canadian|australian|^(?:UK|CAN|AUS|GBR)[-_]",
            re.I,
        ),
        "Allied",
    ),
)


def infer_source_side(*identity: Any) -> Optional[str]:
    """The side of the source document ("Allied" | "German") from its series / book slug / source
    key, or None when the metadata does not say."""
    for text in identity:
        value = str(text or "").strip()
        if not value:
            continue
        for rx, side in _SIDE_PATTERNS:
            if rx.search(value):
                return side
    return None


def time_source_for(quote: Optional[str], *identity: Any) -> Dict[str, Any]:
    """The record's ``time_source`` / ``time_source_basis`` / ``time_source_text``: what the
    quote states (basis ``stated``, with the words), else the source's side (basis
    ``inferred_from_source``), else all null."""
    stated = detect_clock(quote)
    if stated:
        return {
            "time_source": stated[0],
            "time_source_basis": "stated",
            "time_source_text": stated[1],
        }
    side = infer_source_side(*identity)
    if side:
        return {
            "time_source": side,
            "time_source_basis": "inferred_from_source",
            "time_source_text": None,
        }
    return {"time_source": None, "time_source_basis": None, "time_source_text": None}


# ---- altitude -------------------------------------------------------------------------------------

_AIR_UNIT = re.compile(
    r"\b(?:air force|bomb(?:er|ardment|ing)|fighter|squadron|luftwaffe|royal air force|"
    r"\bRAF\b|usaaf|air (?:division|wing|group|corps|fleet)|bomb group|pursuit)\b",
    re.I,
)
_AIR_QUOTE = re.compile(
    r"\b(?:(?<!anti-)(?<!anti )aircraft|bombers?|fighters?|planes?|airplanes?|pilots?|sorties|"
    r"flew|flying|altitude|ceiling|feet over|feet above|above the clouds|gliders?|"
    r"reconnaissance flights?)\b",
    re.I,
)
_HEIGHT = rf"(?P<@T@>{NUMBER})(?:{_SEP}(?P<@T@2>{NUMBER}))?\s*(?P<u@T@>feet|foot|ft|met(?:er|re)s)\b"
# A height counts as an aircraft's altitude only when the words say so: "altitude of N feet",
# "ceiling at N feet", "N feet over / above / altitude", or "at N feet" in a sentence that has a
# flying verb. "waves of six feet", "cloud base at 800 feet" and "visibility of 500 feet" are not.
_FLYING = re.compile(
    r"\b(?:flew|flown|fly|flying|bombed|bombing|released|cruis\w+|climb\w+|dived?|diving|"
    r"descend\w+|approach\w+|strafed|strafing|formations?|sorties)\b",
    re.I,
)
_ALTITUDE = re.compile(
    r"(?:\b(?:altitude|ceiling)(?:\s+(?:of|at))?\s+"
    + _HEIGHT.replace("@T@", "a")
    + r"(?:\s+(?:over|above|altitude))?|"
    + _HEIGHT.replace("@T@", "d")
    + r"\s+(?:over|above|altitude)|"
    + r"\bat\s+"
    + _HEIGHT.replace("@T@", "e")
    + r"(?P<etail>\s+(?:over|above|altitude))?)",
    re.I,
)
_ALT_UNITS = {"feet": "feet", "foot": "feet", "ft": "feet"}


def is_air_operation(quote: Optional[str], *unit_names: Any) -> bool:
    """True when the linked unit (name / type words) or the quote says it is an AIR observation
    (aircraft, bombers, fighters, "feet over", altitude, ceiling); airborne ground troops are not.
    """
    if any(_AIR_UNIT.search(str(n or "")) for n in unit_names):
        return True
    return bool(_AIR_QUOTE.search(quote or ""))


def altitude_for(quote: Optional[str], air: bool) -> Optional[Dict[str, Any]]:
    """The record's ``altitude``: air -> ONLY a stated one ({value, value_high for a range, unit,
    basis "stated", text}), None when the text gives none (never assumed); ground / sea ->
    ground level assumed."""
    if not air:
        return {
            "value": 0,
            "value_high": None,
            "unit": "feet",
            "basis": "ground_level_assumed",
            "text": None,
        }
    text = quote or ""
    for m in _ALTITUDE.finditer(text):
        found = _stated_altitude(m, text)
        if found:
            return found
    return None


def _stated_altitude(m: "re.Match[str]", text: str) -> Optional[Dict[str, Any]]:
    """The altitude dict for one ``_ALTITUDE`` match, None when it is not a flying altitude."""
    tag = next(t for t in "ade" if m.group(t))
    if tag == "e" and not (m.group("etail") or _FLYING.search(text)):
        return (
            None  # "at 800 feet" with no aircraft in the sentence: a cloud base, a wave
        )
    low = number_value(m.group(tag))
    if low is None:
        return None
    high = number_value(m.group(f"{tag}2")) if m.group(f"{tag}2") else None
    if high is not None and high < low:
        low, high = high, low
    return {
        "value": low,
        "value_high": high,
        "unit": _ALT_UNITS.get(m.group(f"u{tag}").lower(), "meters"),
        "basis": "stated",
        "text": m.group(0).strip(),
    }


# ---- filling a statement --------------------------------------------------------------------------


def _fill_wind(stmt: Dict[str, Any]) -> List[str]:
    wind = parse_wind(stmt.get("wind_text"), stmt.get("original_text"))
    span = wind.pop("_span", None)
    filled: List[str] = []
    no_numbers = (
        stmt.get("wind_speed_low") is None and stmt.get("wind_speed_high") is None
    )
    if wind.get("wind_speed_unit") and no_numbers:  # a unit alone is not a speed
        for key in ("wind_speed_low", "wind_speed_high", "wind_speed_unit"):
            stmt[key] = wind[key]
            filled.append(key)
        if not stmt.get("wind_text") and span:
            stmt["wind_text"] = span
            filled.append("wind_text")
    if wind.get("wind_direction") and not stmt.get("wind_direction"):
        stmt["wind_direction"] = wind["wind_direction"]
        filled.append("wind_direction")
    return filled


def _fill_temperature(stmt: Dict[str, Any]) -> List[str]:
    temp = (
        parse_temperature(stmt["temperature_text"])
        if stmt.get("temperature") is None and stmt.get("temperature_text")
        else None
    )
    if not temp:
        return []
    stmt["temperature"], stmt["temperature_unit"] = temp
    return ["temperature", "temperature_unit"]


def fill_text_fields(stmt: Dict[str, Any]) -> List[str]:
    """Fill, in place, the wind and temperature fields of a statement dict (a Phase 2 mention, a
    stored ``extracted_data`` or an ``event_mentions`` item) from its own words. Only EMPTY fields
    are filled. Returns the names filled."""
    return _fill_wind(stmt) + _fill_temperature(stmt)


def record_fields(
    quote: Optional[str], identity: Tuple[Any, ...], unit_names: Tuple[Any, ...] = ()
) -> Dict[str, Any]:
    """The record-level ``time_source*`` and ``altitude`` of a weather record, from its (first)
    quote, the source document's identity (series / book slug) and the names of the units linked
    to its sub-events. The ONE derivation Phase 2 (creation) and the Phase 3 repair share.
    """
    out = time_source_for(quote, *identity)
    out["altitude"] = altitude_for(quote, is_air_operation(quote, *unit_names))
    return out

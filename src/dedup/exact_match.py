"""Which duplicates may merge WITHOUT a person: exact matches only (owner 2026-11-25, D3).

* exact: the same name ignoring letter case, whitespace and markdown emphasis (``*``, ``_``, backticks);
* R2 aliases: a name that is exactly one of the other record's ``aliases`` counts as exact;
* R1 transliteration: the same name after transliteration ("Karl Dönitz" = "Karl Doenitz") merges only
  when the FULL name matches (a person: given name + surname, at least two words) AND no known fact
  conflicts (people: nationality, side, rank, birth / death dates; units: nationality, country, type;
  places: country; equipment: country of origin; a missing fact is not a conflict).
Anything else - a surname-only match, a canonical unit key ("9th Division" / "Ninth Infantry Division"),
an abbreviation, a nickname - stays in the duplicate report for the Dedup Review UI. A conflicting
known fact keeps ANY group for review, an exact or alias match included (``auto_merge_rule``).
New rules go to the rule log in docs/current/TODO.md ("Merges: exact only").
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

EXACT = "exact"
ALIAS = "alias"
TRANSLITERATION = "transliteration"

_NAME_FIELDS = {
    "people": ("name",),
    "people_groups": ("group_name", "name", "common_name"),
    "places": ("current_name", "name", "place_name"),
    "equipment": ("canonical_name", "common_name", "name"),
}
# facts that must not differ for any auto-merge (dotted = nested)
_FACTS = {
    "people": (
        "nationality",
        "side",
        "rank",
        "biographical_profile.birth_date",
        "biographical_profile.death_date",
    ),
    "people_groups": ("nationality", "country_of_origin", "group_type"),
    "places": ("country",),
    "equipment": ("country_of_origin",),
}
_MARKDOWN = re.compile(r"[*_`]+")


def exact_key(text: Any) -> str:
    """The text compared for an exact match: case, whitespace and markdown emphasis ignored."""
    return " ".join(_MARKDOWN.sub("", str(text or "")).lower().split())


def record_name(record: Dict[str, Any], entity: str) -> str:
    """The record's own name (the first name field it has)."""
    for field in _NAME_FIELDS.get(entity, ("name",)):
        value = record.get(field)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _alias_keys(record: Dict[str, Any], entity: str) -> set:
    """The record's aliases as exact keys, keeping only those that can name it on their own
    (``_names_one``): a one-word alias of a person ("Smith") never makes an exact match.
    """
    aliases = record.get("aliases")
    if not isinstance(aliases, list):
        return set()
    keys = {exact_key(a) for a in aliases if isinstance(a, str)}
    return {k for k in keys if _names_one(k, entity)}


def _names_one(key: str, entity: str) -> bool:
    """Whether a name (an exact key) can identify one record by itself: not empty (``***`` reduces
    to nothing) and, for a person, a full name - at least two words ("Smith" alone names many).
    """
    if not key:
        return False
    return entity != "people" or len(key.split()) >= 2


def _fact(record: Dict[str, Any], dotted: str) -> str:
    value: Any = record
    for part in dotted.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return exact_key(value) if isinstance(value, (str, int, float)) else ""


def conflicting_fact(
    a: Dict[str, Any], b: Dict[str, Any], entity: str
) -> Optional[str]:
    """The first known fact the two records state differently, or None."""
    for fact in _FACTS.get(entity, ()):
        fa, fb = _fact(a, fact), _fact(b, fact)
        if fa and fb and fa != fb:
            return fact
    return None


def _transliterated(name: str) -> str:
    from src.utils.text_utils import normalize_name_ascii

    return exact_key(normalize_name_ascii(name))


def link(a: Dict[str, Any], b: Dict[str, Any], entity: str) -> Optional[str]:
    """How two records are the same without a person (EXACT / ALIAS / TRANSLITERATION), or None.
    Every rule needs a name that can identify one record by itself (``_names_one``)."""
    na, nb = record_name(a, entity), record_name(b, entity)
    ka, kb = exact_key(na), exact_key(nb)
    if not (_names_one(ka, entity) and _names_one(kb, entity)):
        return None
    if ka == kb:
        return EXACT
    if ka in _alias_keys(b, entity) or kb in _alias_keys(a, entity):
        return ALIAS
    if _transliterated(na) == _transliterated(nb):
        if conflicting_fact(a, b, entity) is None:
            return TRANSLITERATION
    return None


def _underspecified(record: Dict[str, Any], entity: str) -> bool:
    """A unit name that names a different unit in every division (a bare Combat Command: "Combat
    Command B", "CCR"): an exact name does not make two such records the same unit (owner
    2026-11-25: "CCR can refer to a formation in any Armored Division")."""
    if entity != "people_groups":
        return False
    from src.dedup.unit_key import is_bare_combat_command

    return is_bare_combat_command(record_name(record, entity))


MAX_AUTO_GROUP = 50  # a bigger group is left for review (pairwise checks, and too big to be one entity)


def auto_merge_rule(
    records: List[Dict[str, Any]], entity: str
) -> Tuple[Optional[str], str]:
    """(rule, why): the weakest rule linking EVERY PAIR of records with no conflict between any two,
    or (None, why not) - the group then stays for the Dedup Review UI. Pairwise, not each record
    against the first: two records that only share an alias with a third are not linked to each
    other by that."""
    why = _why_not_auto(records, entity)
    if why:
        return None, why
    rules = []
    for a, b in _pairs(records):
        rule = link(a, b, entity)
        if rule is None:
            return None, "not an exact, alias or full-name transliteration match"
        rules.append(rule)
    order = (EXACT, ALIAS, TRANSLITERATION)
    return max(rules, key=order.index), ""


def _pairs(records: List[Dict[str, Any]]):
    for i, a in enumerate(records):
        for b in records[i + 1 :]:
            yield a, b


def _why_not_auto(records: List[Dict[str, Any]], entity: str) -> str:
    """Why the group cannot merge whatever its names say ("" when nothing stops it)."""
    if len(records) < 2:
        return "fewer than two records"
    if len(records) > MAX_AUTO_GROUP:
        return f"more than {MAX_AUTO_GROUP} records"
    if any(_underspecified(r, entity) for r in records):
        return "underspecified unit name (needs its parent unit)"
    for a, b in _pairs(records):  # a conflict is the reason, whatever the names say
        fact = conflicting_fact(a, b, entity)
        if fact:
            return f"conflicting {fact}"
    return ""

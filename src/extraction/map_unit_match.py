"""Match a unit label read off a map to a people_group record (D23).

The shared ``unit_key`` decides whether two unit names are one unit; here the map's own SYMBOLOGY
narrows the candidates: a hostile (German) symbol cannot be a friendly unit, a corps tick cannot
be a regiment, and the icon's branch breaks a tie. Ported from the Tier-1 prototype
(``scripts/proto_map_vision.py``, now ``scripts/read_map_features.py``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import AbstractSet, Any, List, Optional, Tuple

_FRIEND_NATIONALITY = re.compile(
    r"(?<![a-z])(?:us|u\.s\.?|usa|united\s+states|american|british|allied)(?![a-z])"
)
_HOSTILE_NATIONALITY = re.compile(r"(?<![a-z])(?:german|germany)(?![a-z])")


def group_affiliation(name: str) -> str:
    """Infer friend/hostile from a group name's nationality signal (coarse, for the symbology
    veto). A German-family marker (German/SS/Volksgrenadier/Panzer/Waffen/Wehrmacht, matched as
    whole words by the shared ``unit_key``) -> hostile; anything else, or a name that states
    several nations, -> unknown."""
    from src.dedup.unit_key import group_name_nation

    return "hostile" if group_name_nation(name) == "german" else "unknown"


def affiliation_of_nationality(nationality: Any) -> str:
    """friend / hostile / unknown from a nationality text. Whole-word matches only ("us" is not in
    "russian" or "australian")."""
    nat = str(nationality or "").lower()
    if _HOSTILE_NATIONALITY.search(nat):
        return "hostile"
    if _FRIEND_NATIONALITY.search(nat):
        return "friend"
    return "unknown"


def _affiliation_of(d: dict, name: str) -> str:
    """friend / hostile / unknown: the nationality field when present, else the name's signal."""
    by_nationality = affiliation_of_nationality(
        d.get("nationality") or d.get("country_of_origin")
    )
    return by_nationality if by_nationality != "unknown" else group_affiliation(name)


def index_entry(gf: Path) -> Optional[Tuple[str, str, Any, str]]:
    from src.dedup.unit_key import derive_unit_key

    try:
        d = json.loads(gf.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(d, dict) or not d.get("GroupID"):
        return None
    name = d.get("name") or d.get("common_name") or d.get("group_name") or ""
    if not name:
        return None
    return (d["GroupID"], name, derive_unit_key(name), _affiliation_of(d, name))


def load_group_index(
    groups_dir: Path, skip: AbstractSet[str] = frozenset()
) -> List[Tuple[str, str, Any, str]]:
    """[(GroupID, name, UnitKey, affiliation)] over all people_groups records, for
    symbology-constrained matching via the SHARED unit_key (but the ``skip`` ids). A
    missing/corrupt nickname table raises NicknameTableError here (never an empty index -> every
    label a new group)."""
    from src.extraction.group_resolver import require_nickname_table

    require_nickname_table()
    if not groups_dir.exists():
        return []
    entries = (
        index_entry(gf) for gf in groups_dir.glob("*.json") if "index" not in gf.name
    )
    return [e for e in entries if e and e[0] not in skip]


_ECHELON_ALIAS = {
    "combat_command": "combat_command",
    "division": "division",
    "regiment": "regiment",
    "corps": "corps",
    "battalion": "battalion",
    "brigade": "brigade",
    "army": "army",
}


def _across_sides(cand: list) -> bool:
    """The same number on both sides ("4th Division", US and German) with no symbol to say which."""
    return {"friend", "hostile"} <= {c[2] for c in cand}


def _vetoed(cand: list, affiliation, echelon) -> list:
    """Drop the candidates the symbol rules out: the other side, or another echelon."""
    if affiliation in ("friend", "hostile"):
        cand = [c for c in cand if c[2] in (affiliation, "unknown")]
    elif _across_sides(cand):
        return []  # no symbol to say which side's unit
    if echelon in _ECHELON_ALIAS:
        want = _ECHELON_ALIAS[echelon]
        cand = [c for c in cand if c[3].echelon is None or c[3].echelon == want]
    return cand


def _pick(cand: list, branch) -> Optional[str]:
    """One GroupID among several candidates, or None when they are genuinely different units."""
    gids = {c[0] for c in cand}
    if len(gids) == 1:
        return next(iter(gids))
    if not gids:
        return None
    # all one canonical unit key: unmerged duplicates of ONE real unit - any is right (lowest id)
    if len({c[3] for c in cand}) == 1:
        return sorted(gids)[0]
    # genuinely distinct units: branch is a SOFT tiebreaker (doctrinal names diverge from icons)
    narrowed = {c[0] for c in cand if branch and c[3].arm == branch}
    return next(iter(narrowed)) if len(narrowed) == 1 else None


def resolve_unit(label: str, affiliation, echelon, group_index, branch=None):
    """Resolve a map unit label -> GroupID using the shared unit_key, constrained by the
    symbology-derived affiliation + echelon (veto cross-side / cross-echelon matches).
    Returns (GroupID or None, n_candidates_before_constraint)."""
    from src.dedup.unit_key import derive_unit_key, unit_keys_match

    k = derive_unit_key(label)
    raw = [
        (gid, nm, aff, gk)
        for (gid, nm, gk, aff) in group_index
        if unit_keys_match(k, gk)[0]
    ]
    before = len({c[0] for c in raw})
    return _pick(_vetoed(raw, affiliation, echelon), branch), before


def _echelon_for(parsed, echelon):
    """The symbol's echelon vetoes a candidate only for a label that names the whole unit. A
    part of a unit ("elements", a company, a battalion) is drawn with the PART's symbol, and a
    designation that carries its own echelon word ("4th Division") is already specific.
    """
    from src.dedup.unit_key import derive_unit_key

    if parsed.sub_unit or not parsed.designation:
        return None if parsed.sub_unit else echelon
    return None if derive_unit_key(parsed.designation).echelon else echelon


def resolve_parsed(
    parsed, affiliation, echelon, group_index, branch=None, names=None
) -> Optional[str]:
    """The GroupID of a parsed map label (``map_unit_label.UnitLabel``): its designation first
    (numbered units by the shared unit key, unnumbered ones by exact name), else the raw label as
    it was printed. A label that names only a commander has no unit (None, never guessed).
    """
    from src.extraction.group_resolver import resolve_group_by_name

    if parsed.person and not parsed.designation:
        return None
    if parsed.designation:
        ech = _echelon_for(parsed, echelon)
        gid, _n = resolve_unit(
            parsed.designation, affiliation, ech, group_index, branch
        )
        if gid:
            return gid
        by_name = resolve_group_by_name(parsed.designation, names or {})
        if by_name:
            return by_name
    if parsed.raw and parsed.raw != parsed.designation:
        return resolve_unit(parsed.raw, affiliation, echelon, group_index, branch)[0]
    return None

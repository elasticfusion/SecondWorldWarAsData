"""Match a unit label read off a map to a people_group record (D23).

The shared ``unit_key`` decides whether two unit names are one unit; here the map's own SYMBOLOGY
narrows the candidates: a hostile (German) symbol cannot be a friendly unit, a corps tick cannot
be a regiment, and the icon's branch breaks a tie. Ported from the Tier-1 prototype
(``scripts/proto_map_vision.py``, now ``scripts/read_map_features.py``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, List, Optional, Tuple


def group_affiliation(name: str) -> str:
    """Infer friend/hostile from a group name's nationality signal (coarse, for the
    symbology veto). German/SS/Volksgrenadier/Panzer -> hostile; else unknown."""
    from src.dedup.unit_key import _NON_US_SIGNAL

    n = (name or "").lower()
    if _NON_US_SIGNAL.search(n) and not any(
        a in n for a in ("british", "canadian", "french", "polish", "soviet", "us ")
    ):
        # _NON_US_SIGNAL also catches british/soviet/etc; restrict "hostile" to the
        # German-family markers that actually appear as the enemy on ETO maps.
        if any(
            g in n
            for g in (
                "german",
                "ss",
                "volksgrenadier",
                "volks grenadier",
                "panzer",
                "vg",
                "wehrmacht",
                "waffen",
            )
        ):
            return "hostile"
    return "unknown"


def _affiliation_of(d: dict, name: str) -> str:
    """friend / hostile / unknown: the nationality field when present, else the name's signal."""
    nat = (d.get("nationality") or d.get("country_of_origin") or "").lower()
    if any(g in nat for g in ("german", "germany")):
        return "hostile"
    if any(a in nat for a in ("us", "united states", "american", "british", "allied")):
        return "friend"
    return group_affiliation(name)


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


def load_group_index(groups_dir: Path) -> List[Tuple[str, str, Any, str]]:
    """[(GroupID, name, UnitKey, affiliation)] over all people_groups records, for
    symbology-constrained matching via the SHARED unit_key."""
    if not groups_dir.exists():
        return []
    entries = (
        index_entry(gf) for gf in groups_dir.glob("*.json") if "index" not in gf.name
    )
    return [e for e in entries if e]


_ECHELON_ALIAS = {
    "combat_command": "combat_command",
    "division": "division",
    "regiment": "regiment",
    "corps": "corps",
    "battalion": "battalion",
    "brigade": "brigade",
    "army": "army",
}


def _vetoed(cand: list, affiliation, echelon) -> list:
    """Drop the candidates the symbol rules out: the other side, or another echelon."""
    if affiliation in ("friend", "hostile"):
        cand = [c for c in cand if c[2] in (affiliation, "unknown")]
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

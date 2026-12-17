"""Shared unit/group resolution: a unit designation -> GroupID via the canonical
`src/dedup/unit_key`. One implementation reused by casualties cross-referencing, map
unit resolution, and any feature that must link a unit name to a people_groups record.

Resolution is structural (number-set + service + arm + echelon), not string similarity, so
"358th Infantry" matches "358th Inf" / "358th Infantry Regiment" while vetoing genuine
differences. Unresolved -> None (never guessed). When several people_groups records share one
canonical key (unmerged duplicates), resolves to one deterministically; genuinely distinct
units remaining -> None.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Optional, Set, Tuple

from src.dedup.unit_key import (
    UnitKey,
    derive_unit_key,
    resolve_nickname,
    unit_keys_match,
)


def require_nickname_table() -> None:
    """Fail fast (NicknameTableError, alerted once by unit_key) when the nickname table is
    unreadable. Index builders call it BEFORE any per-name work so the error surfaces at the
    index build, outside the per-item ``except Exception`` handlers of the callers (casualties,
    logistics), which would otherwise turn it into 'no match' -> wrong or missing links. The
    table load is cached, so the check costs one dict lookup once it has loaded."""
    resolve_nickname("unit")


def build_group_unitkey_index(groups_dir: Path) -> List[Tuple[str, str, UnitKey]]:
    """[(GroupID, name, UnitKey)] over all people_groups records."""
    require_nickname_table()
    idx: List[Tuple[str, str, UnitKey]] = []
    if not groups_dir.exists():
        return idx
    for gf in groups_dir.glob("*.json"):
        if gf.name in ("index.json", "duplicate_report.json", "not_duplicates.json"):
            continue
        try:
            d = json.loads(gf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        gid = d.get("GroupID")
        if not gid:
            continue
        name = d.get("name") or d.get("common_name") or d.get("group_name") or ""
        if name:
            idx.append((gid, name, derive_unit_key(name)))
    return idx


def resolve_group_id(name: str, index: List[Tuple[str, str, UnitKey]]) -> Optional[str]:
    """Resolve a unit designation to a GroupID via the canonical unit key, or None.

    Resolution order:
    1. all matching candidates collapse to one GroupID -> that id;
    2. all share one canonical key (unmerged dup records) -> lowest id deterministically;
    3. a fully-specified query whose OWN key EXACTLY matches candidates that collapse to one
       GroupID -> that id (so '2nd Infantry Division' wins over permissive None-arm noise
       like 'SHAEF G-2' that merely shares the number);
    4. otherwise genuinely ambiguous -> None (never guessed).
    Unnumbered/underspecified queries -> None.
    """
    # RADON-INHERENT (C19): an ordered disambiguation ladder (collapse -> same-key -> exact-key
    # preference -> ambiguous) whose arms all read the same cand/gids/keys/k locals. Extracting a
    # tier would just pass that whole state bundle back and forth and scatter the single decision.
    if not name:
        return None
    k = derive_unit_key(name)
    if not k.numbers:  # unnumbered/underspecified -> don't guess
        return None
    cand = [(gid, gk) for (gid, _nm, gk) in index if unit_keys_match(k, gk)[0]]
    gids = {gid for gid, _gk in cand}
    if len(gids) == 1:
        return next(iter(gids))
    if not gids:
        return None
    keys = {gk for _gid, gk in cand}
    if len(keys) == 1:  # all candidates are the SAME unit (dup records) -> pick one
        return sorted(gids)[0]
    # Exact-key preference: if the query is fully specified (has an arm or echelon) and
    # candidates whose key EXACTLY equals the query's key collapse to one unit, take it —
    # permissive None-arm/echelon noise sharing only the number must not block a clean match.
    if k.arm or k.echelon:
        exact_gids = {gid for gid, gk in cand if gk == k}
        if len(exact_gids) == 1:
            return next(iter(exact_gids))
        if exact_gids and len({gk for _g, gk in cand if gk == k}) == 1:
            return sorted(exact_gids)[0]
    return None  # genuinely distinct units remain -> ambiguous, don't guess


# ---- an UNNUMBERED group by its exact name (owner 2026-12-16, logistics review) -----------------
# The unit key above resolves numbered units only ("unnumbered -> don't guess"), so OB WEST,
# COSSAC, SHAEF and Organization Todt, all present as people_groups records, were never linked.
# A name or alias that is EXACTLY one record's (accents and case folded) is that record; a name
# several records carry is ambiguous (None).

GroupNames = Dict[str, Set[str]]


def _fold(text: Any) -> str:
    import unicodedata

    raw = unicodedata.normalize("NFKD", str(text or ""))
    return " ".join(
        "".join(c for c in raw if not unicodedata.combining(c)).lower().split()
    )


def add_group_name(names: GroupNames, name: str, group_id: str) -> None:
    """A record made after the index was built: its name resolves to it from now on."""
    if _fold(name):
        names.setdefault(_fold(name), set()).add(group_id)


def _record_names(d: Dict[str, Any]) -> List[str]:
    """Every name a group record answers to: its name fields and its aliases."""
    aliases = d.get("aliases")
    names = [d.get("group_name"), d.get("name"), d.get("common_name")]
    names += list(aliases) if isinstance(aliases, list) else []
    return [n for n in names if isinstance(n, str)]


def build_group_name_index(
    groups_dir: Path, skip: AbstractSet[str] = frozenset()
) -> GroupNames:
    """{folded name or alias: {GroupID}} over all people_groups records (but the ``skip`` ids)."""
    from src.utils.entity_records import is_record_file, load_record

    idx: GroupNames = {}
    for gf in sorted(groups_dir.glob("*.json")) if groups_dir.is_dir() else []:
        d = load_record(gf, "group_resolver") if is_record_file(gf) else None
        if not isinstance(d, dict) or d.get("GroupID") in skip or not d.get("GroupID"):
            continue
        for n in _record_names(d):
            add_group_name(idx, n, d["GroupID"])
    return idx


def resolve_group_by_name(name: str, names: GroupNames) -> Optional[str]:
    """The GroupID of the one record named exactly ``name``; None for none or several."""
    gids = names.get(_fold(name)) or set()
    return next(iter(gids)) if len(gids) == 1 else None


def resolve_group(
    name: str, index: List[Tuple[str, str, UnitKey]], names: GroupNames
) -> Optional[str]:
    """The unit key first (numbered units), then the exact name (unnumbered groups)."""
    return resolve_group_id(name, index) or resolve_group_by_name(name, names)

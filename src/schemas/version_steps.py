"""Every schema version change, declared once per entity: from -> to, and its kind (owner 2026-11-25, D2).

* ``FORWARD`` - forward-compatible (a new optional field, a widened type): an older record is brought
  forward on the fly, before a merge or update (``schema_contract.bring_forward``), by the step's
  transform when it has one (most need none) and then checked against the current schema.
* ``BREAKING`` - not forward-compatible (a new required field, a removed/renamed field, a tightened
  type): done only by the upgrade release script, never on the fly; until then the affected work is
  held (D2-Q2).

Bump an entity in ``ENTITY_SCHEMA_VERSIONS`` -> add its step here (tests/test_version_steps.py fails
otherwise). History: per-entity versions began at 2.24 for every entity; every step since then was
additive (the compatibility rule in ``src/schemas/__init__``; no upgrader was ever registered), so all
are FORWARD. A record that still fails the current schema after its steps is reported ``invalid`` by
``bring_forward``, whatever its steps were declared as.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Tuple

FORWARD = "forward"
BREAKING = "breaking"
FIRST_VERSION = (
    "2.24"  # the first per-entity version: an older record needs a release upgrade
)

# entity -> the versions it has had, oldest first; each consecutive pair is one FORWARD step unless
# listed in _BREAKING. Taken from the git history of ENTITY_SCHEMA_VERSIONS (2026-11-25).
_HISTORY: Dict[str, List[str]] = {
    "events": ["2.24", "2.25", "2.26"],
    "dates": ["2.24", "2.25", "2.26", "2.27"],
    "places": [
        "2.24",
        "2.25",
        "2.26",
        "2.27",
        "2.28",
        "2.29",
        "2.30",
        "2.31",
        "2.32",
        "2.33",
        "2.34",
        "2.35",
    ],
    "people": ["2.24", "2.25", "2.26", "2.27", "2.28", "2.29", "2.30", "2.31", "2.32"],
    "people_groups": [
        "2.24",
        "2.25",
        "2.26",
        "2.27",
        "2.28",
        "2.29",
        "2.30",
        "2.31",
        "2.32",
        "2.33",
    ],
    "equipment": ["2.24", "2.25", "2.26", "2.27", "2.28", "2.30", "2.31", "2.32"],
    "weather": ["2.24", "2.25", "2.26", "2.27", "2.28", "2.29"],
    "logistics": ["2.24", "2.25", "2.26"],
    "casualties": ["2.24", "2.25", "2.26", "2.27", "2.28"],
    "maps": ["2.24", "2.25", "2.26", "2.27", "2.28", "2.29", "2.30", "2.31", "2.32"],
    "map_features": ["2.24", "2.25", "2.26", "2.27"],
    "bibliography": [
        "2.24",
        "2.25",
        "2.26",
        "2.27",
        "2.28",
        "2.29",
        "2.30",
        "2.31",
        "2.32",
        "2.33",
        "2.34",
        "2.35",
        "2.36",
        "2.37",
        "2.38",
        "2.39",
        "2.40",
    ],
    "images": ["2.24", "2.25", "2.26", "2.27", "2.28", "2.29", "2.30", "2.31"],
    "source_section": ["2.24", "2.25", "2.26", "2.27"],
    "supplemental": ["2.24", "2.25", "2.26"],
    "narrative_notes": ["2.24", "2.25", "2.26"],
}

# (entity, from, to) of the steps that are NOT forward-compatible. None so far.
_BREAKING: frozenset = frozenset()


def rename_mention_sub_event(record: Dict[str, Any]) -> Dict[str, Any]:
    """people 2.31 / weather 2.29: a stored event mention's ``Sub-eventID`` becomes ``Sub_eventID``
    (the one spelling of every entity). Only the key moves, its value is untouched; when a mention
    already has a (truthy) ``Sub_eventID`` it is kept and the old key is dropped only if it says the same
    (two different values are both kept: nothing is lost or invented)."""
    for m in record.get("event_mentions") or []:
        if not isinstance(m, dict) or "Sub-eventID" not in m:
            continue
        if not m.get("Sub_eventID"):  # absent or falsy (None/""): promote the old value
            m["Sub_eventID"] = m.pop("Sub-eventID")
        elif m["Sub_eventID"] == m["Sub-eventID"]:
            del m["Sub-eventID"]
    return record


# (entity, from, to) -> transform for a FORWARD step that must reshape the record (most need none).
# A transform takes a copy of the record and returns it; it never invents content.
TRANSFORMS: Dict[Tuple[str, str, str], Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    ("people", "2.30", "2.31"): rename_mention_sub_event,
    ("weather", "2.28", "2.29"): rename_mention_sub_event,
}

# (entity, from, to) -> the upgrade of a BREAKING step, run ONLY by the upgrade release
# (scripts/schema_upgrade.py, via schema_contract.release_upgrade). Every breaking step needs one
# (tests/test_version_steps.py). Same contract as a transform: a copy in, the record out, no
# invented content (a value it cannot derive from the record is a reason to fail, not to guess).
UPGRADES: Dict[Tuple[str, str, str], Callable[[Dict[str, Any]], Dict[str, Any]]] = {}


def history(entity: str) -> List[str]:
    """The versions ``entity`` has had, oldest first ([] for an unknown entity)."""
    return list(_HISTORY.get(entity, []))


def breaking_steps() -> List[Tuple[str, str, str]]:
    """Every ``(entity, from, to)`` breaking step, sorted."""
    return sorted(_BREAKING)


def steps(entity: str) -> List[Tuple[str, str, str]]:
    """``(from, to, kind)`` for each version change of ``entity``, oldest first."""
    versions = _HISTORY.get(entity, [])
    return [
        (a, b, BREAKING if (entity, a, b) in _BREAKING else FORWARD)
        for a, b in zip(versions, versions[1:])
    ]

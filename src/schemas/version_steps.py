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
    "events": ["2.24", "2.25", "2.26", "2.27", "2.28"],
    "dates": ["2.24", "2.25", "2.26", "2.27", "2.28"],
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
        "2.36",
        "2.37",
        "2.38",
    ],
    "people": [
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
    ],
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
        "2.34",
        "2.35",
        "2.36",
        "2.37",
    ],
    "equipment": [
        "2.24",
        "2.25",
        "2.26",
        "2.27",
        "2.28",
        "2.30",
        "2.31",
        "2.32",
        "2.33",
    ],
    "weather": ["2.24", "2.25", "2.26", "2.27", "2.28", "2.29", "2.30"],
    "logistics": ["2.24", "2.25", "2.26", "2.27", "2.28"],
    "casualties": ["2.24", "2.25", "2.26", "2.27", "2.28"],
    "maps": [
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
        "2.41",
        "2.42",
    ],
    "images": [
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
    ],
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


# The mention-id fields owner decision D38 removed: a mention is identified by where it is
# (EventID + Sub_eventID) and what it says, and records link by ENTITY ids (PlaceID, DateID, ...).
LEGACY_MENTION_ID_KEYS = (
    "MentionID",
    "PlaceMentionID",
    "DateMentionID",
    "EventMentionID",
    "WeatherMentionID",
    "PeopleGroupMentionID",
)
# the lists of mention items a record can carry (bibliography ``mentions``, the others'
# ``event_mentions``, ``map_mentions``)
_MENTION_LISTS = ("event_mentions", "mentions", "map_mentions")


def drop_mention_ids(record: Dict[str, Any]) -> Dict[str, Any]:
    """The D38 step of every entity that carried a mention id: pops the legacy mention-id keys
    (``LEGACY_MENTION_ID_KEYS``) from the record's top level (images, maps) and from every item of
    its mention lists. Only the keys go; no value is moved or invented (an old id was not an entity
    id, so it has nothing to become). Needed where the schema is closed (bibliography ``mentions``
    items, the images top level); harmless where it is open."""
    for key in LEGACY_MENTION_ID_KEYS:
        record.pop(key, None)
    for name in _MENTION_LISTS:
        items = record.get(name)
        if not isinstance(items, list):
            continue
        for m in items:
            if isinstance(m, dict):
                for key in LEGACY_MENTION_ID_KEYS:
                    m.pop(key, None)
    return record


# The entities whose record no longer carries ``source_language`` (people 2.37, people_groups 2.35):
# it was a constant "English" (the extraction examples), whatever the book's language; a mention
# has its own language now (``_common.MENTION_LANGUAGE``). A place keeps its own: the TOPONYM's.
NO_RECORD_LANGUAGE = frozenset({"people", "people_groups"})


def drop_source_language(record: Dict[str, Any]) -> Dict[str, Any]:
    """Pop the record's ``source_language`` (TODO "Biography provenance" item 9). Nothing is moved
    or invented: the value was a constant, not something the text said."""
    record.pop("source_language", None)
    return record


# (entity, from, to) -> transform for a FORWARD step that must reshape the record (most need none).
# A transform takes a copy of the record and returns it; it never invents content.
TRANSFORMS: Dict[Tuple[str, str, str], Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    ("people", "2.30", "2.31"): rename_mention_sub_event,
    ("weather", "2.28", "2.29"): rename_mention_sub_event,
    # D38: the mention ids are gone (2026-12-06)
    ("dates", "2.27", "2.28"): drop_mention_ids,
    ("places", "2.35", "2.36"): drop_mention_ids,
    ("people", "2.32", "2.33"): drop_mention_ids,
    ("people_groups", "2.33", "2.34"): drop_mention_ids,
    ("equipment", "2.32", "2.33"): drop_mention_ids,
    ("weather", "2.29", "2.30"): drop_mention_ids,
    ("logistics", "2.26", "2.27"): drop_mention_ids,
    ("bibliography", "2.40", "2.41"): drop_mention_ids,
    ("images", "2.31", "2.32"): drop_mention_ids,
    ("maps", "2.32", "2.33"): drop_mention_ids,
    # item 9: the record's constant source_language is gone (2026-12-16)
    ("people", "2.36", "2.37"): drop_source_language,
    ("people_groups", "2.34", "2.35"): drop_source_language,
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

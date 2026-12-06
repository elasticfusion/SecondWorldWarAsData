"""Shared building blocks of the entity output schemas: the ONE definition of an ``event_mentions``
item's common fields, and a cached validator for the LLM item schemas.

Every entity (people, people_groups, places, equipment, dates, logistics, weather) declares its
``event_mentions`` through :func:`event_mentions_field` / :func:`event_mention_item`, which pick the
common fields BY NAME from one catalogue and add the entity's own through ``**extra``. Each entity
keeps EXACTLY its stored shape (the per-entity schema fingerprints pin it): this module removes the
seven hand-typed copies, it does not change what any entity accepts.

OWNER QUESTION (BREAKING, not done here): the mentions of every entity share ``required`` /
``additionalProperties`` gaps (no required EventID/MentionID, items open). Tightening them is a
``version_steps`` breaking step (an owner decision; see the round report).
"""

from typing import Any, Dict, Iterable, Tuple

from src.schemas import make_nullable, ulid_field

# name -> (kind, nullable-by-default). "ulid" fields use ulid_field; "string" use make_nullable.
_MENTION_FIELDS: Dict[str, Tuple[str, bool]] = {
    "MentionID": ("ulid", False),
    "EventID": ("ulid", False),
    "Sub_eventID": ("ulid", True),
    "DateMentionID": ("ulid", True),
    "DateID": ("ulid", True),
    "PlaceID": ("ulid", True),
    "Event_Name": ("string", True),
    "Sub_event_Name": ("string", True),
    "book": ("string", True),
    "chapter": ("string", True),
    "author": ("string", True),
    "series": ("string", True),
    "context": ("string", True),
    "original_text": ("string", True),
    "role_in_event": ("string", True),
    "date_context": ("string", True),
    "nationality": ("string", True),
}


def _mention_field(name: str, nullable: bool) -> Dict[str, Any]:
    kind, default_nullable = _MENTION_FIELDS[name]
    is_null = default_nullable or nullable
    if kind == "ulid":
        return ulid_field(nullable=is_null)
    return make_nullable("string")


def mention_properties(
    *names: str, nullable: Iterable[str] = (), **extra: Any
) -> Dict[str, Any]:
    """The ``properties`` of an event mention: the named common fields (one definition each, in
    the order given) plus the entity's own ``extra`` (an extra of the same name overrides the
    common one). ``nullable`` makes a normally non-null id (``MentionID``, ``EventID``) nullable
    for an entity that stores it so. An unknown name is a programming error (KeyError).
    """
    make_null = set(nullable)
    props = {n: _mention_field(n, n in make_null) for n in names}
    props.update(extra)
    return props


def event_mention_item(
    *names: str, nullable: Iterable[str] = (), **extra: Any
) -> Dict[str, Any]:
    """One ``event_mentions`` array item (an open object, as every entity stores it today)."""
    return {
        "type": "object",
        "properties": mention_properties(*names, nullable=nullable, **extra),
    }


def event_mentions_field(
    *names: str, nullable: Iterable[str] = (), **extra: Any
) -> Dict[str, Any]:
    """An entity's ``event_mentions`` property: a nullable array of :func:`event_mention_item`."""
    return {
        "type": ["array", "null"],
        "items": event_mention_item(*names, nullable=nullable, **extra),
    }


# The people mention (shared name kept for existing importers). Its DateMentionID is a plain
# string (people link to a date by name today), so it overrides the ULID common field.
EVENT_MENTIONS_SCHEMA = event_mentions_field(
    "EventID",
    "Sub_eventID",
    "book",
    "chapter",
    "author",
    "series",
    "Event_Name",
    "original_text",
    MentionID=ulid_field(nullable=True),
    **{
        "Sub-event_Name": make_nullable("string"),
        "Sub_event_Name": make_nullable("string"),
        "date": make_nullable("string"),
        "DateMentionID": make_nullable("string"),
        "position_at_event": make_nullable("string"),
        "life_event": make_nullable("string"),
    },
)


# --- cached validator for the LLM item schemas (src/json_schemas.py) -----------------------------
# ``jsonschema.validate(instance, schema)`` re-checks the schema and rebuilds a validator on EVERY
# call; the extractors call it once per item. The ONE cache lives in schema_contract.get_validator.
def item_validator(schema: Dict[str, Any]) -> Any:
    """The (cached) validator for an item ``schema`` object (``schema_contract.get_validator``)."""
    from src.schemas.schema_contract import get_validator

    return get_validator(schema)


def validate_item(instance: Any, schema: Dict[str, Any]) -> None:
    """``jsonschema.validate`` with a cached validator: raises the same best-match
    ``ValidationError`` for an invalid ``instance``, returns None for a valid one."""
    from jsonschema.exceptions import best_match

    error = best_match(item_validator(schema).iter_errors(instance))
    if error is not None:
        raise error

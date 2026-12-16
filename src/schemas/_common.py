"""Shared building blocks of the entity output schemas: the ONE definition of an ``event_mentions``
item's common fields, and a cached validator for the LLM item schemas.

Every entity (people, people_groups, places, equipment, dates, logistics, weather) declares its
``event_mentions`` through :func:`event_mentions_field` / :func:`event_mention_item`, which pick the
common fields BY NAME from one catalogue and add the entity's own through ``**extra``. Each entity
keeps EXACTLY its stored shape (the per-entity schema fingerprints pin it): this module removes the
seven hand-typed copies, it does not change what any entity accepts.

OWNER QUESTION (BREAKING, not done here): the mentions of every entity share ``required`` /
``additionalProperties`` gaps (no required EventID, items open). Tightening them is a
``version_steps`` breaking step (an owner decision; see the round report).
"""

from typing import Any, Dict, Iterable, Tuple

from src.schemas import enum_field, make_nullable, ulid_field

# name -> (kind, nullable-by-default). "ulid" fields use ulid_field; "string" use make_nullable.
_MENTION_FIELDS: Dict[str, Tuple[str, bool]] = {
    "EventID": ("ulid", False),
    "Sub_eventID": ("ulid", True),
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
    common one). ``nullable`` makes a normally non-null id (``EventID``) nullable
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


# A mention's language (TODO "Biography provenance" item 9, owner: "A german book could easily
# mention any american general"): the language of the text the mention's quote is in - its
# chapter's paragraph (English, or the language a translated paragraph came from) - and whether
# that paragraph is a translation. Filled by src/extraction/mention_repairs (no Grok). The entity
# record itself carries no language.
MENTION_LANGUAGE: Dict[str, Any] = {
    "language": make_nullable("string"),
    "translated": {"type": ["boolean", "null"]},
}


# how a title was matched to a person (people 2.38): shared by the record and its mentions
IDENTIFIED_BY = {
    "type": ["object", "null"],
    "additionalProperties": False,
    "properties": {
        "basis": make_nullable("string"),
        "quote": make_nullable("string"),
        # what the quote shows of the holder: the title only, the surname only, or both
        "quote_shows": enum_field(
            ["title", "surname_only", "title_and_surname"], nullable=True
        ),
        "request_id": make_nullable("string"),
        "candidate_name": make_nullable("string"),
        "title": make_nullable("string"),
        "side": make_nullable("string"),
        "date": make_nullable("string"),
        "PersonID": ulid_field(nullable=True),
        "resolved_at": make_nullable("string"),
    },
}

# The people mention (shared name kept for existing importers). It links a date through ``DateID``
# (an entity id; no mention carries an id of its own, owner D38).
EVENT_MENTIONS_SCHEMA = event_mentions_field(
    "EventID",
    "Sub_eventID",
    "book",
    "chapter",
    "author",
    "series",
    "Event_Name",
    "original_text",
    "DateID",
    **{
        "Sub-event_Name": make_nullable("string"),
        "Sub_event_Name": make_nullable("string"),
        "date": make_nullable("string"),
        "position_at_event": make_nullable("string"),
        "life_event": make_nullable("string"),
        **MENTION_LANGUAGE,  # people 2.37
        # people 2.38: the words a title was written as here ("Supreme Commander") and how its
        # holder was found (a mention of a named person that stood for a title)
        "title": make_nullable("string"),
        "identified_by": IDENTIFIED_BY,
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


# --- sourcing classification (D8/D9, src/utils/source_labels) ------------------------------------
# The five labels a fact can carry; a book's own label may also be "secondary" (its sub-events are
# then split cited / uncited).
SOURCE_LABELS = (
    "primary",
    "secondary_cited",
    "secondary_uncited",
    "unsourced",
    "unlocatable",
)
SOURCE_LABEL_VALUE = enum_field([*SOURCE_LABELS], nullable=True)


# A stored label: the value (null = a person must classify it), the rule that gave it, and how
# (derived by a rule, or set by a person - never overwritten).
def source_label_object(*extra_values: str) -> Dict[str, Any]:
    """A stored label object; ``extra_values`` widens the label enum (a book may be
    "secondary")."""
    return {
        "type": ["object", "null"],
        "additionalProperties": False,
        "properties": {
            "label": enum_field([*SOURCE_LABELS, *extra_values], nullable=True),
            "basis": {"type": ["string", "null"], "maxLength": 64},
            "method": enum_field(["derived", "manual"], nullable=True),
        },
    }


SOURCE_LABEL_OBJECT = source_label_object()  # a cited source (bibliography)
BOOK_LABEL_OBJECT = source_label_object("secondary")  # a narrative book (Event)

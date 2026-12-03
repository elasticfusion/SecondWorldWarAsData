"""ULID minting: the one place that mints a new ULID string (PersonID, PlaceID, MentionID, ...)."""

import ulid


def new_ulid() -> str:
    """A new 26-character ULID string."""
    return str(ulid.new())

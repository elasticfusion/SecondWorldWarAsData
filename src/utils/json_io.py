"""The one JSON file reader, with ONE explicit policy for a file that exists but cannot be read.

Callers choose what an unreadable file means for them:

* ``on_corrupt="raise"``: the original error propagates (``ValueError`` for bad JSON/UTF-8,
  ``OSError`` for a disk problem). Use it for an index the writers extend: starting such an index
  empty would create every existing entity again as a duplicate with a new ULID.
* ``on_corrupt="alert"``: an ``observe_error`` alert names the file and the repair, and ``default``
  is returned. Use it where the caller can safely carry on without the data but the loss must be
  seen (a search history: an empty one repeats paid searches).

A missing file is never corruption: it returns ``default`` under both policies.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

RAISE = "raise"
ALERT = "alert"


def read_json(
    path: Path,
    *,
    default: Any,
    on_corrupt: str = RAISE,
    scope: str = "json_io",
    note: Optional[str] = None,
) -> Any:
    """The JSON in ``path``, or ``default`` when the file does not exist. An unreadable file
    (not text, not JSON, a disk error) follows ``on_corrupt`` (see the module docstring).
    """
    if on_corrupt not in (RAISE, ALERT):
        raise ValueError(f"on_corrupt must be 'raise' or 'alert', not {on_corrupt!r}")
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except (OSError, UnicodeDecodeError) as e:
        return _unreadable(p, e, on_corrupt, default, scope, note)
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as e:
        return _unreadable(p, e, on_corrupt, default, scope, note)


def _unreadable(
    path: Path,
    error: BaseException,
    on_corrupt: str,
    default: Any,
    scope: str,
    note: Optional[str],
) -> Any:
    if on_corrupt == RAISE:
        raise error
    from src.utils.observe import observe_error

    observe_error(
        scope,
        "unreadable",
        note=note
        or f"{path.name} cannot be read, so it was treated as {default!r}; restore it from S3 "
        "(versioned bucket) or a backup, or delete it so it is rebuilt, then re-run the step",
        file=path.name,
        directory=path.parent.name,
        err=type(error).__name__,
    )
    return default

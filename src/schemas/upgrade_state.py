"""Which breaking schema steps the stored data has had (owner 2026-11-25, D2-4 / D2-5).

A BREAKING step (src/schemas/version_steps) is applied only by the upgrade release
(scripts/schema_upgrade.py). When it has upgraded every record of an entity, it records here how far
that entity's data has been upgraded:

    s3://<bucket>/manifests/schema_upgrade/state.json
    {"entities": {"<entity>": {"through": "<version>", "at": "<iso time>", "git_sha": "<sha>"}}}

``pending`` compares the breaking steps of the RUNNING code with that record. Three readers:
* the deploy check (``scripts/schema_upgrade.py check``, run by deploy_all.sh): refuses to deploy code
  whose breaking steps the data has not had;
* every phase task's preflight (ecs_entrypoint): holds the book (pending_queue cause
  ``schema_upgrade``) and alerts instead of working on data the code cannot use;
* the release script itself (what it has to upgrade).
An entity missing from the record has had no breaking step: every breaking step of it is pending.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

STATE_KEY = "manifests/schema_upgrade/state.json"
UPGRADE_COMMAND = "python3 scripts/schema_upgrade.py"


def _tuple(version: str) -> tuple:
    from src.schemas import _version_tuple

    return _version_tuple(version)


def _absent(e: Exception) -> bool:
    """True only for "no such object" (a never-written state); anything else (access denied,
    throttling, a network error) is an unreadable state."""
    if isinstance(e, (FileNotFoundError, KeyError)):
        return True
    code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")
    return code in ("NoSuchKey", "404")


def read_state(storage: Any) -> Dict[str, Any]:
    """The recorded state ({} when none was written yet), every entry checked (``_check``).
    Raises when it cannot be read or is not a valid record: a caller that cannot tell must not
    assume the data is upgraded."""
    try:
        state = storage.read_json(STATE_KEY)
    except (
        Exception
    ) as e:  # noqa: BLE001 - only a missing object means "nothing recorded"
        if _absent(e):
            return {}
        raise
    _check(state)
    return state


def _check(state: Any) -> None:
    """Refuse a state that could pass a step the data has not had: every entry must name a known
    entity and a version that entity has really had, no newer than this code's (a forged "999" or
    a number would otherwise compare past every step)."""
    from src.schemas import ENTITY_SCHEMA_VERSIONS, version_steps

    entities = state.get("entities") if isinstance(state, dict) else None
    if not isinstance(entities, dict):
        raise ValueError(f"{STATE_KEY} is not a state record")
    for entity, entry in entities.items():
        through = entry.get("through") if isinstance(entry, dict) else None
        if entity not in ENTITY_SCHEMA_VERSIONS:
            raise ValueError(f"{STATE_KEY}: unknown entity {str(entity)[:40]!r}")
        if not isinstance(through, str) or through not in version_steps.history(entity):
            raise ValueError(
                f"{STATE_KEY}: {entity} 'through' is not a version {entity} has had"
            )


def pending(state: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    """The breaking steps ``(entity, from, to)`` of this code that the data has not had, sorted."""
    from src.schemas import version_steps

    if state:
        _check(state)
    done = state.get("entities", {}) if isinstance(state, dict) else {}
    out = []
    for entity, frm, to in version_steps.breaking_steps():
        through = (done.get(entity) or {}).get("through") or version_steps.FIRST_VERSION
        if _tuple(to) > _tuple(str(through)):
            out.append((entity, frm, to))
    return out


def describe(steps: List[Tuple[str, str, str]]) -> str:
    """'people 2.28 -> 2.29, ...' (at most 5 named)."""
    shown = ", ".join(f"{e} {a} -> {b}" for e, a, b in steps[:5])
    return shown + (f" (+{len(steps) - 5} more)" if len(steps) > 5 else "")


def recorded(
    state: Dict[str, Any], entities: Dict[str, str], git_sha: str
) -> Dict[str, Any]:
    """A copy of ``state`` with each entity marked upgraded through its version."""
    now = datetime.now(timezone.utc).isoformat()
    done = dict(state.get("entities", {}))
    for entity, through in entities.items():
        done[entity] = {"through": through, "at": now, "git_sha": git_sha[:40]}
    return {**state, "entities": done}

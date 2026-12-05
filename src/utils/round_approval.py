"""Human approval to run more batch rounds than the soft cap (owner 2026-11-20).

A run that keeps queueing requests past ``batch.max_rounds`` is stopped (``batch_rounds``): a runaway
must be contained. A human who has looked at the alert can allow more:
``python3 scripts/approve_batch_rounds.py --phase phase3 --scope <scope> --extra N``. That writes the
row read here; every run of that phase and scope gets ``cap + N`` rounds until the row expires (7
days), so an old approval cannot quietly raise a later run's limit. Only an operator may write the
row: the task, Lambda and dispatcher roles are denied ``rounds#*`` writes (cloudformation/iam.yaml).
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Optional

from src.utils.aws_clients import cache_table_or_none, get_dynamo_table
from src.utils.observe import observe, observe_error

logger = logging.getLogger(__name__)

APPROVAL_TTL_S = 7 * 86400
MAX_EXTRA = 100


def _table() -> Optional[Any]:
    """The cache table, or None for a local run (no AWS table: no approvals). An operator running
    scripts/approve_batch_rounds.py names the table with CACHE_TABLE: that explicit choice is
    honoured from a terminal too (unlike the pipeline's aws_mode, which a stray CACHE_TABLE must
    not switch on)."""
    name = os.environ.get("CACHE_TABLE", "").strip()
    if name:
        return get_dynamo_table(name)
    return cache_table_or_none()


SCOPE_RE = re.compile(r"^[A-Za-z0-9._,-]{1,150}$")


def row_key(phase: str, scope: str) -> str:
    return f"rounds#{phase}#{scope}"[:200]


def approved_extra(phase: str, scope: str) -> int:
    """Extra rounds a human approved for this phase and scope (0: none, expired, or unreadable)."""
    try:
        table = _table()
        if table is None:
            return 0
        item = table.get_item(Key={"cache_key": row_key(phase, scope)}).get("Item")
        if not item or int(item.get("expires", 0)) < time.time():
            return 0
        return max(0, min(int(item.get("extra", 0)), MAX_EXTRA))
    except (
        Exception
    ) as e:  # noqa: BLE001 - an unreadable approval is "none", said loudly
        observe_error(
            "batch",
            "approval_unreadable",
            phase=phase,
            approval_scope=scope,
            err=type(e).__name__,
            note="the round cap cannot be raised until the approval row can be read (check the "
            "table and dynamodb:GetItem)",
        )
        return 0


def approve(phase: str, scope: str, extra: int, who: str = "") -> int:
    """Record the approval (replacing an earlier one). Returns the extra rounds written."""
    if not SCOPE_RE.fullmatch(scope or ""):
        raise ValueError(
            f"scope {scope!r} is not a book name (letters, digits . _ , -)"
        )
    extra = max(1, min(int(extra), MAX_EXTRA))
    table = _table()
    if table is None:
        raise RuntimeError("CACHE_TABLE is not set: no table to record the approval in")
    now = int(time.time())
    table.put_item(
        Item={
            "cache_key": row_key(phase, scope),
            "extra": extra,
            "approved_at": now,
            "approved_by": who[:100],
            "expires": now + APPROVAL_TTL_S,
            "ttl": now + 2 * APPROVAL_TTL_S,
        }
    )
    observe(
        "batch",
        "rounds_approved",
        status="ok",
        phase=phase,
        scope_=scope,
        extra=extra,
        by=who,
    )
    return extra

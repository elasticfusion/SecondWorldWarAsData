"""Per-document lifecycle state (M1 / CONCURRENCY_AND_NAT_SPEC §8).

Each source document tracked as a DynamoDB record `doc#{doc_id}` carrying its
lifecycle status. The dispatcher's enumerate_pending reads these; the pre-stage
and phase tasks advance them. States (forward-only except retry):

    held_unprocessed -> expanding -> routed -> ocr -> parsed
                     -> extracted -> deduped -> enriched -> done
    (or failed / needs-review as terminal-ish off-ramps)

`enumerate_pending` dispatches only docs that are neither terminal (done/failed/
needs-review) nor already in-flight — idempotent across restarts (§8).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from src.utils.observe import observe_error, observe_info
from src.utils.record_lock import condition_failed

logger = logging.getLogger(__name__)

# Canonical state ordering (index = progress). Off-ramps live outside the list.
STATES: List[str] = [
    "held_unprocessed",
    "expanding",
    "routed",
    "ocr",
    "parsed",
    "extracted",
    "deduped",
    "enriched",
    "done",
]
DONE = "done"
TERMINAL = {DONE, "failed", "needs-review"}
# In-flight = anything past routed and not terminal (a task is actively working it).
IN_FLIGHT = {"expanding", "ocr", "parsed", "extracted", "deduped", "enriched"}
# ``running`` is the dispatcher's claim (lambda_handlers/dispatcher_handlers._RUNNING).
CLAIMED = "running"
# An upsert (a re-seed) never overwrites a doc that is finished or being worked: a reset would
# dispatch it a second time.
_PROTECTED = sorted(IN_FLIGHT | {DONE, CLAIMED})


# Every status a record may hold: the lifecycle, its off-ramps, and the dispatcher's claim
# (lambda_handlers/dispatcher_handlers._RUNNING).
VOCABULARY = frozenset(STATES) | TERMINAL | {CLAIMED}


def _checked_status(status: str) -> str:
    if status not in VOCABULARY:
        raise ValueError(f"unknown doc status {status!r}; one of {sorted(VOCABULARY)}")
    return status


def _table():
    from src.utils.aws_clients import get_dynamo_table

    return get_dynamo_table()


def _key(doc_id: str) -> str:
    return f"doc#{doc_id}"


def upsert(
    doc_id: str,
    *,
    status: str = "held_unprocessed",
    book: str = "",
    media_type: str = "",
    track: str = "",
    next_phase: str = "phase1",
    source_path: str = "",
) -> bool:
    """Create or reset a doc lifecycle record. Idempotent. A ``done``, ``running`` or in-flight
    doc is never overwritten (a reset would send finished or running work through the pipeline
    again): returns False for it, True when written. The refusal is logged here; the caller
    decides whether it needs an alert (a re-seed of a running doc is routine, of a done doc is not).
    """
    status = _checked_status(status)
    names = {f":p{i}": st for i, st in enumerate(_PROTECTED)}
    try:
        _table().put_item(
            Item={
                "cache_key": _key(doc_id),
                "doc_id": doc_id,
                "status": status,
                "book": book,
                "media_type": media_type,
                "track": track,
                "next_phase": next_phase,
                "source_path": source_path,
                "updated_at": int(time.time()),
            },
            ConditionExpression="attribute_not_exists(cache_key) OR NOT (#s IN ("
            + ", ".join(names)
            + "))",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=names,
        )
    except Exception as e:
        if not condition_failed(e):
            raise
        logger.info(
            "doc %s is done or in progress; upsert to %s skipped", doc_id, status
        )
        return False
    logger.info("doc %s -> %s (track=%s)", doc_id, status, track)
    return True


def set_status(doc_id: str, status: str, *, next_phase: Optional[str] = None) -> bool:
    """Advance (or off-ramp) an EXISTING doc's status; ``next_phase`` optionally updated.

    One conditional write: the doc must exist (no bare item for an unknown doc) and must not be
    ``done`` (a finished doc stays finished; ``done`` -> ``done`` is an idempotent re-mark).
    ``failed`` / ``needs-review`` may move on (a retry / an operator decision). An unknown
    ``status`` raises ValueError. Returns False when the write is refused: an unknown doc is an
    error alert; a done doc is an info no-op (see ``_refused``).
    """
    status = _checked_status(status)
    expr = "SET #s = :s, updated_at = :t"
    vals: Dict[str, Any] = {":s": status, ":t": int(time.time())}
    cond = "attribute_exists(cache_key)"
    if status != DONE:
        cond += " AND #s <> :done"
        vals[":done"] = DONE
    if next_phase is not None:
        expr += ", next_phase = :p"
        vals[":p"] = next_phase
    try:
        _table().update_item(
            Key={"cache_key": _key(doc_id)},
            UpdateExpression=expr,
            ConditionExpression=cond,
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=vals,
        )
    except Exception as e:
        if not condition_failed(e):
            raise
        return _refused(doc_id, status)
    logger.info("doc %s -> %s", doc_id, status)
    return True


def _refused(doc_id: str, status: str) -> bool:
    """Report a refused set_status; always False. A ``done`` doc is a legitimate operator re-run
    of a phase task (the dispatcher never claims a terminal doc, so a dispatched task cannot find
    its doc done): an info no-op, the record is untouched. Any other refusal means the doc was
    never seeded under this id: an error alert."""
    record = get(doc_id)
    if record and record.get("status") == DONE:
        observe_info(
            "doc_lifecycle",
            "rerun_of_done_doc",
            doc_id=doc_id,
            to_status=status,
            note="doc is already done, so its status is unchanged (a manual phase re-run). To "
            "reprocess it on purpose, reset its doc# record to held_unprocessed",
        )
        return False
    observe_error(
        "doc_lifecycle",
        "set_status_refused",
        doc_id=doc_id,
        to_status=status,
        note="no doc# record exists under this id, so its status was not changed. Check that "
        "the doc was seeded (trigger _seed_docs) under the BOOK_NAME slug",
    )
    return False


def get(doc_id: str) -> Optional[Dict[str, Any]]:
    resp = _table().get_item(Key={"cache_key": _key(doc_id)})
    return resp.get("Item")


def is_dispatchable(record: Dict[str, Any]) -> bool:
    """True if a doc should be dispatched: not terminal and not in-flight (§8)."""
    status = record.get("status", "")
    return status not in TERMINAL and status not in IN_FLIGHT

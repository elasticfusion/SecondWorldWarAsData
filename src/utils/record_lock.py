"""A short lock on one shared S3 record, held in the api-cache table (D27).

Tasks for different books run at once and each uploads the records it changed. A record several
books mention (a person, unit, place, equipment or bibliography record) is read, merged and
written under this lock, so there is one writer at a time (``shared_record_upload``).

``reclock#<s3 key>`` rows are taken with a conditional put and expire on their own
(``LOCK_SECONDS``), so a task killed while holding one blocks the record for at most that long.
"""

import math
import os
import random
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from src.utils.observe import observe_error, observe_warn

LOCK_PREFIX = "reclock#"
LOCK_SECONDS = (
    60  # a held lock expires on its own: an upload of one JSON record takes seconds
)
LEASE_MAX_S = (
    600  # the longest lease any caller may ask for (shared_record_upload.lease_for)
)
WAIT_SECONDS = 30  # how long to wait for another writer before giving up
# the emergency sync (a SIGTERM leaves 30 s) sets this to a few seconds
WAIT_ENV = "RECORD_LOCK_WAIT_SECONDS"


_CONDITION_FAILED = "ConditionalCheckFailedException"


class RecordLockTimeout(RuntimeError):
    """Another writer held the record's lock for the whole wait."""


def _wait_seconds() -> float:
    """The wait from the environment; a missing, non-numeric, nan, inf or negative value falls
    back to ``WAIT_SECONDS`` (nan/inf would loop forever) with an alert."""
    raw = os.environ.get(WAIT_ENV)
    if not raw:
        return float(WAIT_SECONDS)
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if math.isfinite(value) and value >= 0:
        return value
    observe_warn(
        "record_lock",
        "bad_wait_env",
        note=f"{WAIT_ENV}={raw!r} is not a finite number >= 0; using {WAIT_SECONDS}s. "
        "Fix the environment variable",
    )
    return float(WAIT_SECONDS)


def condition_failed(e: BaseException) -> bool:
    """True for a DynamoDB conditional-check failure (the lock/record is held). Exact: the
    error code ``ConditionalCheckFailedException`` (a ClientError) or the exception class of
    that name (a boto3 table's ``exceptions`` class or a test double). The message is never
    searched, so an unrelated error that merely mentions the name does not match."""
    response = getattr(e, "response", None)
    if isinstance(response, dict):
        error = response.get("Error")
        if isinstance(error, dict) and error.get("Code") == _CONDITION_FAILED:
            return True
    return type(e).__name__ == _CONDITION_FAILED


@contextmanager
def record_lock(
    table: Any,
    key: str,
    wait_s: Optional[float] = None,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    lease_s: int = LOCK_SECONDS,
) -> Iterator[None]:
    """Hold ``key``'s lock for the ``with`` body. Raises ``RecordLockTimeout`` (after an error
    alert) when it is not free within ``wait_s``; any other error from the table propagates.
    ``lease_s`` is how long the lock lives before another task may take it over: a caller with
    a slow body (a large record) passes a longer one. There is no heartbeat; a lost lock is
    reported when it is released.
    """
    wait_s = _wait_seconds() if wait_s is None else wait_s
    if not (math.isfinite(wait_s) and wait_s >= 0):
        raise ValueError(
            f"record_lock wait_s must be a finite number >= 0, got {wait_s!r}"
        )
    if not 0 < lease_s <= LEASE_MAX_S:
        raise ValueError(
            f"record_lock lease_s must be in (0, {LEASE_MAX_S}], got {lease_s!r}"
        )
    owner = uuid.uuid4().hex
    row = f"{LOCK_PREFIX}{key}"
    deadline = clock() + wait_s
    while True:
        now = int(clock())
        try:
            table.put_item(
                Item={
                    "cache_key": row,
                    "owner": owner,
                    "expires_at": now + lease_s,
                    "ttl": now + 10 * lease_s,
                },
                # free, expired, or expiring implausibly far ahead (a forged row): taken over. The
                # ceiling is the largest lease anyone may use, not this caller's, so a legitimate
                # long lease is never mistaken for a forged one by a short-lease caller
                ConditionExpression=(
                    "attribute_not_exists(cache_key) OR attribute_not_exists(expires_at) "
                    "OR expires_at < :now OR expires_at > :far"
                ),
                ExpressionAttributeValues={":now": now, ":far": now + 2 * LEASE_MAX_S},
            )
            break
        except Exception as e:  # noqa: BLE001 - only the held-lock case is waited out
            if not condition_failed(e):
                raise
            if clock() >= deadline:
                observe_error(
                    "record_lock",
                    "timeout",
                    note=f"another task held the lock on this shared record for {wait_s:.0f}s, so "
                    "this task's change to it was not uploaded; it is retried at the next sync, "
                    "and the final sync stops the phase if it still cannot. A lock left by a "
                    f"stopped task expires by itself after {lease_s}s",
                    record=key,
                )
                raise RecordLockTimeout(key) from e
            sleep(random.uniform(0.2, 1.0))
    started = clock()
    try:
        yield
    finally:
        _release(table, row, owner, key, lease_s, clock() - started)


def _release(
    table: Any, row: str, owner: str, key: str, lease_s: int, held_s: float
) -> None:
    try:
        table.delete_item(
            Key={"cache_key": row},
            ConditionExpression="#o = :o",
            ExpressionAttributeNames={"#o": "owner"},
            ExpressionAttributeValues={":o": owner},
        )
    except Exception as e:  # noqa: BLE001 - never mask the body's own outcome
        if condition_failed(e):
            observe_warn(
                "record_lock",
                "lock_lost",
                note=f"the lock on this shared record was no longer ours after {held_s:.0f}s "
                f"(lease {lease_s}s): another task may have taken it and written the record "
                "meanwhile, so this task's write may have overwritten theirs. Re-run the "
                "upload for this record and pass a longer lease_s for large records",
                record=key,
            )
        else:
            observe_warn(
                "record_lock",
                "release_failed",
                note=f"the lock could not be released and blocks this record for up to "
                f"{lease_s}s; check DynamoDB access (the lock expires by itself)",
                record=key,
                error=type(e).__name__,
            )

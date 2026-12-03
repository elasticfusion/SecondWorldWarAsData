"""A short lock on one shared S3 record, held in the api-cache table (D27).

Tasks for different books run at once and each uploads the records it changed. A record several
books mention (a person, unit, place, equipment or bibliography record) is read, merged and
written under this lock, so there is one writer at a time (``shared_record_upload``).

``reclock#<s3 key>`` rows are taken with a conditional put and expire on their own
(``LOCK_SECONDS``), so a task killed while holding one blocks the record for at most that long.
"""

import os
import random
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from src.utils.observe import observe, observe_error

LOCK_PREFIX = "reclock#"
LOCK_SECONDS = (
    60  # a held lock expires on its own: an upload of one JSON record takes seconds
)
WAIT_SECONDS = 30  # how long to wait for another writer before giving up
# the emergency sync (a SIGTERM leaves 30 s) sets this to a few seconds
WAIT_ENV = "RECORD_LOCK_WAIT_SECONDS"


_CONDITION_FAILED = "ConditionalCheckFailedException"


class RecordLockTimeout(RuntimeError):
    """Another writer held the record's lock for the whole wait."""


def _wait_seconds() -> float:
    try:
        return float(os.environ.get(WAIT_ENV) or WAIT_SECONDS)
    except ValueError:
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
) -> Iterator[None]:
    """Hold ``key``'s lock for the ``with`` body. Raises ``RecordLockTimeout`` (after an error
    alert) when it is not free within ``wait_s``; any other error from the table propagates.
    """
    wait_s = _wait_seconds() if wait_s is None else wait_s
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
                    "expires_at": now + LOCK_SECONDS,
                    "ttl": now + 10 * LOCK_SECONDS,
                },
                # free, expired, or expiring implausibly far ahead (a forged row): taken over
                ConditionExpression=(
                    "attribute_not_exists(cache_key) OR attribute_not_exists(expires_at) "
                    "OR expires_at < :now OR expires_at > :far"
                ),
                ExpressionAttributeValues={":now": now, ":far": now + 2 * LOCK_SECONDS},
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
                    f"stopped task expires by itself after {LOCK_SECONDS}s",
                    record=key,
                )
                raise RecordLockTimeout(key) from e
            sleep(random.uniform(0.2, 1.0))
    try:
        yield
    finally:
        try:
            table.delete_item(
                Key={"cache_key": row},
                ConditionExpression="#o = :o",
                ExpressionAttributeNames={"#o": "owner"},
                ExpressionAttributeValues={":o": owner},
            )
        except Exception as e:  # noqa: BLE001 - it expires by itself
            observe(
                "record_lock",
                "release_failed",
                note=f"the lock expires by itself in {LOCK_SECONDS}s",
                record=key,
                error=type(e).__name__,
            )

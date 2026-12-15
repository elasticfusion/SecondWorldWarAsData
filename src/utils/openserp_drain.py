"""D22: one book's "fill" of the OpenSERP work queue, from Phase 3 to the drained queue and back.

One row per book in the api-cache table, ``openserp_drain#<book>``::

    filling   Phase 3 is sending the book's search messages (written BEFORE the first send, so the
              autoscaler never sees an empty queue for a fill that has not started)
    draining  every message is sent (``msg_count``); the workers search, Phase 3 has handed off
    drained   the autoscaler saw the queue empty (visible + in flight + delayed) for
              ``CONFIRM_SECONDS`` and claimed the row (a conditional update: once); it then asks
              the trigger to launch the book
    done      the run that used it finished (``finish``); the next run fills again

The books with a fill in progress are listed in ONE row, ``ACTIVE_KEY`` (a string set), so the
autoscaler reads two or three items a tick instead of scanning the shared table. A book is added
BEFORE its row is written and removed once its fill is drained or closed; an entry whose row is
gone, filling or closed is dropped by the autoscaler.

A book is WAITING (``waiting``) while its row is filling (``FILL_STALE_SECONDS``) or draining with
progress: the queue got shorter within ``STALE_SECONDS`` (the whole queue: a second book filling
faster than the workers drain looks like no progress for the first). Then the trigger does not launch it and
Phase 3 skips its OpenSERP entity steps. A long fill that keeps draining is not stale however long
it takes. Without progress the fill is stale: the autoscaler alerts once a day, and Phase 3 sends
the searches itself (slower, nothing lost). All books share one queue: a book's fill is drained
when the whole queue is empty.

Written by the Phase 3 task (fill, finish) and the autoscaler Lambda (progress, drained). A forged
row can only hold a book while it looks like progress, or make Phase 3 search for itself.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Iterator, List, Optional

from src.utils.observe import observe, observe_warn_counted
from src.utils.record_lock import condition_failed

logger = logging.getLogger(__name__)

PREFIX = "openserp_drain#"
ACTIVE_KEY = "openserp_drain_active"
FILLING, DRAINING, DRAINED, DONE = "filling", "draining", "drained", "done"
CONFIRM_SECONDS = 600  # the queue stays empty this long (several autoscaler ticks)
STALE_SECONDS = (
    6 * 3600
)  # a draining fill whose queue did not get shorter for this long
FILL_STALE_SECONDS = 900  # sending a fill takes a minute or two
DRAINED_USE_SECONDS = (
    3 * 86400
)  # a resumed run (and its batch rounds) uses the drained fill
# a drained fill whose cache still lacks searches (an answer the engines degraded is never cached)
# is topped up through the workers this many times; then Phase 3 goes on without them - never
# searching from the NAT (owner 2026-12-15: the searches go through the workers' own IPs)
MAX_TOPUPS = 2
_SKEW_S = 300
_ROW_TTL_S = 30 * 86400
_NAMES = {"#s": "status", "#r": "run"}  # reserved words in DynamoDB expressions


def key(book: str) -> str:
    return f"{PREFIX}{book or 'all'}"


def read(table: Any, book: str) -> Optional[Dict[str, Any]]:
    return table.get_item(Key={"cache_key": key(book)}, ConsistentRead=True).get("Item")


def _num(row: Optional[Dict[str, Any]], name: str) -> float:
    try:
        return float((row or {}).get(name) or 0)
    except (TypeError, ValueError):
        return 0.0


def _age(row: Optional[Dict[str, Any]], now: float, *names: str) -> float:
    return now - max(_num(row, n) for n in names)


def _young(age: float, limit: float) -> bool:
    # a time in the future (beyond clock skew) is not trusted: it would hold the book forever
    return -_SKEW_S <= age < limit


def waiting(row: Optional[Dict[str, Any]], now: Optional[float] = None) -> bool:
    """True while the book's fill is being sent (``FILL_STALE_SECONDS`` at most: a task that died
    mid-send is not waited for) or searched with progress (draining, ``STALE_SECONDS`` since the last).
    """
    now = time.time() if now is None else now
    status = (row or {}).get("status")
    if status == FILLING:
        return _young(_age(row, now, "updated_at"), FILL_STALE_SECONDS)
    if status == DRAINING:
        return _young(_age(row, now, "updated_at", "progress_at"), STALE_SECONDS)
    return False


def stale_drain(row: Optional[Dict[str, Any]], now: Optional[float] = None) -> bool:
    """A draining fill whose queue made no progress for ``STALE_SECONDS``."""
    return bool(row) and row.get("status") == DRAINING and not waiting(row, now)


def usable_drained(row: Optional[Dict[str, Any]], now: Optional[float] = None) -> bool:
    """A fill drained recently enough for the resumed run (and the batch rounds that follow it):
    its OpenSERP steps run on the cached answers. Older, the next run fills again (only what the
    cache does not hold)."""
    now = time.time() if now is None else now
    return (
        bool(row)
        and row.get("status") == DRAINED
        and _young(_age(row, now, "drained_at"), DRAINED_USE_SECONDS)
    )


def _conditional(call: Any, **kwargs: Any) -> bool:
    """A conditional write: False when the condition did not hold; other errors raise."""
    try:
        call(**kwargs)
        return True
    except Exception as e:  # noqa: BLE001 - only a failed condition is expected here
        if condition_failed(e):
            return False
        raise


def topups(row: Optional[Dict[str, Any]]) -> int:
    """How many times the book's current fill was topped up (0 for a first fill)."""
    return int(_num(row, "topups"))


def begin_fill(
    table: Any,
    book: str,
    run: str,
    seen: Optional[Dict[str, Any]],
    now: float,
    topup: bool = False,
) -> bool:
    """Write the ``filling`` row, unless another writer changed it since ``seen`` was read
    (optimistic on the row's run and time: True when this run owns the fill). The book is put on
    the active list first, so a fill is never left unwatched. ``topup``: the searches a drained
    fill's cache still lacks; the row counts it (``topups``) and keeps the first fill's start.
    """
    _activate(table, book)
    item = {
        "cache_key": key(book),
        "book": book or "all",
        "status": FILLING,
        "run": run,
        "created_at": int(_num(seen, "created_at") or now) if topup else int(now),
        "updated_at": int(now),
        "ttl": int(now + _ROW_TTL_S),
        "topups": topups(seen) + 1 if topup else 0,
    }
    if seen is None:
        cond: Dict[str, Any] = {
            "ConditionExpression": "attribute_not_exists(cache_key)"
        }
    else:
        cond = {
            "ConditionExpression": "updated_at = :seen AND #r = :run",
            "ExpressionAttributeNames": {"#r": "run"},
            "ExpressionAttributeValues": {
                ":seen": seen.get("updated_at"),
                ":run": seen.get("run"),
            },
        }
    return _conditional(table.put_item, Item=item, **cond)


def _update(
    table: Any, book: str, expr: str, cond: str, values: Dict[str, Any]
) -> bool:
    """A conditional update of the book's row: False when the condition did not hold."""
    return _conditional(
        table.update_item,
        Key={"cache_key": key(book)},
        UpdateExpression=expr,
        ConditionExpression=cond,
        # DynamoDB refuses a name the expressions do not use
        ExpressionAttributeNames={k: v for k, v in _NAMES.items() if k in expr + cond},
        ExpressionAttributeValues=values,
    )


def mark_draining(table: Any, book: str, run: str, count: int, now: float) -> bool:
    """Every message of this run's fill is sent: the autoscaler may now watch the queue. The book
    is put on the active list again: a tick that read the OLD row between ``begin_fill``'s two
    writes may have dropped it."""
    marked = _update(
        table,
        book,
        "SET #s = :d, msg_count = :n, updated_at = :t, draining_at = :t",
        "#s = :f AND #r = :run",
        {":d": DRAINING, ":f": FILLING, ":n": int(count), ":t": int(now), ":run": run},
    )
    if marked:
        try:
            _activate(table, book)
        except Exception as e:  # noqa: BLE001 - begin_fill listed it; the fill stands
            observe(
                "openserp_drain",
                "activate_failed",
                status="warn",
                book=book,
                err=type(e).__name__,
                note="if a tick dropped it meanwhile, its fill goes stale after "
                f"{STALE_SECONDS // 3600} h and Phase 3 searches itself",
            )
    return marked


def finish(
    table: Any, book: str, now: Optional[float] = None, run: Optional[str] = None
) -> bool:
    """Close the book's fill: the run that used it finished (drained), took over a stale one, or
    could not send its own (``run``: only that run's fill is closed). The next run fills again.
    """
    now = time.time() if now is None else now
    cond = "#s IN (:f, :d, :dr)"
    values: Dict[str, Any] = {
        ":done": DONE,
        ":f": FILLING,
        ":d": DRAINING,
        ":dr": DRAINED,
        ":t": int(now),
    }
    if run is not None:
        cond += " AND #r = :run"
        values[":run"] = run
    closed = _update(table, book, "SET #s = :done, updated_at = :t", cond, values)
    if closed:
        forget(table, book)
    return closed


def _activate(table: Any, book: str) -> None:
    table.update_item(
        Key={"cache_key": ACTIVE_KEY},
        UpdateExpression="ADD books :b",
        ExpressionAttributeValues={":b": {book or "all"}},
    )


def forget(table: Any, book: str) -> None:
    """Take the book off the active list."""
    table.update_item(
        Key={"cache_key": ACTIVE_KEY},
        UpdateExpression="DELETE books :b",
        ExpressionAttributeValues={":b": {book or "all"}},
    )


def active_books(table: Any) -> List[str]:
    item = table.get_item(Key={"cache_key": ACTIVE_KEY}).get("Item") or {}
    return sorted(str(b) for b in (item.get("books") or ()))


def draining_rows(table: Any) -> Iterator[Dict[str, Any]]:
    """The draining rows of the active books; an entry whose fill is over is dropped."""
    for book in active_books(table):
        row = read(table, book)
        status = (row or {}).get("status")
        if status == DRAINING:
            yield row  # type: ignore[misc]
        elif status != FILLING or not waiting(row):  # gone, over, or a send that died
            forget(table, book)


def book_of(row: Dict[str, Any]) -> str:
    """The row's book, from its key (the ``book`` attribute is not trusted for a write)."""
    return str(row.get("cache_key", ""))[len(PREFIX) :]


def _note_busy(table: Any, row: Dict[str, Any], backlog: int, now: float) -> None:
    """The queue is not empty: record its length, and progress when it got shorter."""
    last = row.get("last_backlog")
    # the first look is no progress: until the queue gets shorter, the fill's start counts
    progressed = last is not None and backlog < _num(row, "last_backlog")
    if not (last is None or progressed or backlog != _num(row, "last_backlog")) and (
        "empty_since" not in row
    ):
        return  # nothing new to record: no write
    expr = "SET last_backlog = :b" + (", progress_at = :t" if progressed else "")
    values: Dict[str, Any] = {":d": DRAINING, ":b": int(backlog)}
    if progressed:
        values[":t"] = int(now)
    if "empty_since" in row:
        expr += " REMOVE empty_since"
    _update(table, book_of(row), expr, "#s = :d", values)


def note_backlog(table: Any, row: Dict[str, Any], backlog: int, now: float) -> bool:
    """One autoscaler look at the queue for a draining row: progress (the queue got shorter) is
    recorded, and the empty wait. True when THIS call claimed it drained (the queue has been empty
    for ``CONFIRM_SECONDS``); the caller then launches Phase 3."""
    book = book_of(row)
    if backlog > 0:
        _note_busy(table, row, backlog, now)
        return False
    since = row.get("empty_since")
    if since is None:
        _update(
            table,
            book,
            "SET empty_since = :t, progress_at = :t, last_backlog = :z",
            "#s = :d AND attribute_not_exists(empty_since)",
            {":d": DRAINING, ":t": int(now), ":z": 0},
        )
        return False
    if now - _num(row, "empty_since") < CONFIRM_SECONDS:
        return False
    claimed = _update(
        table,
        book,
        "SET #s = :dr, drained_at = :t, updated_at = :t",
        "#s = :d AND empty_since = :since",
        {":dr": DRAINED, ":d": DRAINING, ":t": int(now), ":since": since},
    )
    if claimed:
        try:
            forget(table, book)
        except (
            Exception
        ) as e:  # noqa: BLE001 - the claim stands: Phase 3 must still launch
            observe_warn_counted(
                "openserp_drain",
                "forget_failed",
                key=(type(e).__name__,),
                note="the drained book stays on the active list (a later tick drops it); "
                "check the task role's dynamodb:UpdateItem on the cache table",
                book=book,
                err=type(e).__name__,
            )
    return claimed

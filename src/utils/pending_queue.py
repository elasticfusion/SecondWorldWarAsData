"""The per-book phase queues in the api-cache table: ``pending#parsed#<book>`` (waiting for
Phase 2) and ``pending#enrich#<book>`` (waiting for Phase 3). Task 1.2, 2026-11-18.

ONE implementation for the trigger Lambda and the ECS wrapper (both read and write these rows).

Phase 3 row lifecycle (owner decisions D8c-2, D10; finding V3):
  * queued   - the trigger found the Phase 3 lock held: ``queue_enrich`` writes the row;
  * started  - the task counts the attempt FIRST (``claim_attempt``, creating the row if the book
               was launched without one). Counting at the start bounds EVERY way a run can end -
               a crash, a preflight abort, a SIGTERM, a gate failure - with no exit-path hooks;
               past ``max_attempts`` the task does not run, removes the row and alerts;
  * success  - the task deletes ITS OWN row (``finish``);
  * anything else - the row stays, so the hourly reconcile retries the book.

Deferral (task 1.2b, owner 2026-11-18: "deferred yes, dropped never"). A row is never deleted
except on success. ``defer`` marks it with a cause:
  * ``funding`` / ``connectivity`` (AUTO_RESUME) - nothing wrong with the book: Grok credits, NAT,
    an AZ or the network. These are cluster-wide, so while one is recent NO book is runnable (no
    task is launched just to fail the same way); after ``queue.defer_retry_minutes`` the next
    reconcile tries again. The attempt is given back (``give_back``).
  * ``failure`` (past the attempt cap) / ``config`` (bad API key, unavailable model) - held until
    an operator runs ``scripts/resume_book.py`` (``resume``).
  * ``source_outage`` (WAIT_ONE_BOOK, owner 2026-11-29 D37-5) - the book finished, but NARA,
    archive.org or Gutenberg did not answer for some of its citations: only THIS book waits
    ``queue.source_outage_retry_hours`` (24) and runs again, with no limit (a source can be down
    for a week); the attempt is given back. Its run searches only what is still not found.
  * ``schema_upgrade`` (RELEASE_HOLD, owner 2026-11-25 D2-5) - the stored data still needs a
    breaking schema step this code has (src/schemas/upgrade_state): held until the upgrade release
    (scripts/schema_upgrade.py --apply) has run; that script resumes every such book itself.
  * ``dedup_review`` (RELEASE_HOLD, owner 2026-11-25 D26) - the dedup gate stopped the book after
    Phase 2, so a person reviews the duplicate groups first. ``hold_for_review`` queues the row
    held; "Mark complete" in the Dedup Review UI resumes every such book, and each runs as its own
    named Phase 3 run through this queue.
Before: the row was deleted when the NEXT book was triggered, so a failed book was never retried
and a book launched by the reconcile could be picked as its own "next book" and run twice.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from src.utils.ddb_scan import scan_prefix
from src.utils.record_lock import condition_failed as _condition_failed
from src.utils.observe import observe, observe_error, observe_warn_counted
from src.utils.text_controls import mask_secrets, scrub

logger = logging.getLogger(__name__)

KINDS = ("parsed", "enrich")
DEFAULT_MAX_ATTEMPTS = 3

AUTO_RESUME = ("funding", "connectivity")
# held for the operator: past the attempt cap / bad data, a bad key or model, or Phase 3 output
# that failed its post-sync validation (quarantined: needs-review/phase3-validation/<book>.json)
VALIDATION_HOLD = "validation"
MANUAL_RESUME = ("failure", "config", VALIDATION_HOLD)
# held until a release: the upgrade script resumes schema_upgrade; "Mark complete" in the Dedup
# Review UI (the trigger, on the dedup-complete message) resumes dedup_review
REVIEW_HOLD = "dedup_review"
RELEASE_HOLD = ("schema_upgrade", REVIEW_HOLD)
WAIT_ONE_BOOK = ("source_outage",)  # this book only, retried after a wait, never held
HELD = MANUAL_RESUME + RELEASE_HOLD
CAUSES = AUTO_RESUME + HELD + WAIT_ONE_BOOK
DEFAULT_SOURCE_OUTAGE_RETRY_HOURS = 24
DEFAULT_SEARCH_BLOCK_RETRY_HOURS = 6
# connectivity / funding stops since the last resume before a book is held for the operator
DEFAULT_MAX_CONNECTIVITY_DEFERRALS = 24  # ~a day of hourly retries
DEFAULT_MAX_FUNDING_DEFERRALS = 72  # ~3 days waiting for a top-up
DEFAULT_DEFER_RETRY_MINUTES = 50  # under the hourly reconcile, so its next run retries
RESUME_COMMAND = "python3 scripts/resume_book.py"


def _prefix(kind: str) -> str:
    if kind not in KINDS:
        raise ValueError(f"unknown queue kind {kind!r}")
    return f"pending#{kind}#"


def row_key(kind: str, book: str) -> str:
    """``pending#<kind>#<book>``. The book must be a safe slug (no '#', so it cannot address
    another row family; src/ingestion/book_slug.py)."""
    if not book or "#" in book or book.strip() != book:
        raise ValueError(f"not a safe book name for a queue row: {book!r}")
    return _prefix(kind) + book


def pending_books(table: Any, kind: str) -> List[str]:
    """Every book queued for ``kind``, sorted (all scan pages)."""
    prefix = _prefix(kind)
    books = {
        str(item["cache_key"])[len(prefix) :]
        for item in scan_prefix(table, prefix, projection="cache_key")
    }
    return sorted(b for b in books if b)


def _rows(table: Any, kind: str) -> List[dict]:
    """Every row of ``kind`` with its deferral fields (all scan pages)."""
    return list(
        scan_prefix(
            table,
            _prefix(kind),
            projection="#k, #d, #a, #r, #n, #s",
            names={
                "#k": "cache_key",
                "#d": "defer_cause",
                "#a": "deferred_at",
                "#r": "defer_reason",
                "#n": "attempts",
                "#s": "last_failed_steps",
            },
        )
    )


def _waiting_alone(cause: Any, at: int, now: float, wait_s: float) -> bool:
    return cause in WAIT_ONE_BOOK and now - at < wait_s


def _operator_held(book: str, cause: Any) -> List[str]:
    """[book] when only the operator can release it. A review hold has its own alert and the Dedup
    Review UI releases it, so it is not listed or reminded."""
    return [] if cause == REVIEW_HOLD else [book]


def _run_order(cause: Any, at: int) -> int:
    """Never-deferred books sort first (0), then by the time of their automatic deferral."""
    return at if cause in AUTO_RESUME else 0


def _newer_auto(newest: Dict[str, int], cause: Any, at: int, reason: Any) -> bool:
    """Update ``newest`` ("auto": the newest automatic deferral, "block": the newest search
    block) with one row; True when it is the newest automatic deferral so far."""
    if is_search_block(cause, reason) and at > newest["block"]:
        newest["block"] = at
    if cause in AUTO_RESUME and at > newest["auto"]:
        newest["auto"] = at
        return True
    return False


def _split_rows(
    table: Any, kind: str, now: float = 0.0, wait_s: float = 0.0
) -> Tuple[List[str], List[str], int, str, int]:
    """(runnable, held, newest auto-deferral time, its cause, newest search-block deferral time)
    over every row of ``kind``. A book waiting out its own ``source_outage`` (younger than
    ``wait_s``) is neither. The search block is tracked apart: a later Grok stop of another book
    must not cut the block's longer wait short."""
    prefix = _prefix(kind)
    runnable: List[Tuple[int, str]] = []
    held: List[str] = []
    newest = {"auto": 0, "block": 0}
    auto_cause = ""
    for item in _rows(table, kind):
        book = str(item["cache_key"])[len(prefix) :]
        cause = item.get("defer_cause")
        at = int(item.get("deferred_at") or 0)
        if not book or _waiting_alone(cause, at, now, wait_s):
            continue  # a book waiting out its own source outage is runnable later
        if cause in HELD:
            held.extend(_operator_held(book, cause))
            continue
        if _newer_auto(newest, cause, at, item.get("defer_reason")):
            auto_cause = str(cause)
        # never-deferred books first, then the OLDEST deferral: a book that keeps renewing the
        # cluster-wide hold goes last instead of starving the others (it was alphabetical)
        runnable.append((_run_order(cause, at), book))
    return (
        [b for _, b in sorted(runnable)],
        sorted(held),
        newest["auto"],
        auto_cause,
        newest["block"],
    )


def runnable_books(
    table: Any,
    kind: str,
    retry_minutes: int = DEFAULT_DEFER_RETRY_MINUTES,
    now: Optional[float] = None,
) -> List[str]:
    """Queued books that may be launched now, sorted. A ``failure``/``config`` deferral is held for
    the operator. A ``funding``/``connectivity`` deferral is cluster-wide: while the newest one is
    younger than ``retry_minutes`` nothing is runnable; after that every book is."""
    now = time.time() if now is None else now
    runnable, held, newest_auto, auto_cause, newest_block = _split_rows(
        table, kind, now, source_outage_retry_hours() * 3600
    )
    if held:
        observe(
            "queue",
            "deferred_held",
            status="ok",
            kind=kind,
            books=",".join(held),
            note=f"resume each with `{RESUME_COMMAND} <book>`",
        )
        remind_held(table, kind, held, now)
    wait = int(retry_minutes * 60 - (now - newest_auto)) if newest_auto else 0
    if newest_block:
        # the engines blocked the NAT's IP: an hourly retry walks straight back into the block
        block_wait = int(search_block_retry_hours() * 3600 - (now - newest_block))
        if block_wait > wait:
            wait, auto_cause = block_wait, "connectivity (search engines blocked)"
    if wait > 0 and runnable:
        observe(
            "queue",
            "hold",
            status="ok",
            kind=kind,
            cause=auto_cause,
            books=len(runnable),
            retry_in_s=wait,
            note="every book waits; the next reconcile after that retries",
        )
        return []
    return runnable


def _utc_minute(ts: Any) -> str:
    """``ts`` (epoch seconds) as 'YYYY-MM-DD HH:MMZ' UTC, or 'an unknown time'."""
    try:
        return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(int(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "an unknown time"


def _held_details(table: Any, kind: str) -> Dict[str, dict]:
    """{book: deferred row} for the reminder (one scan a day, only when it is sent). {} when the
    rows cannot be read: the reminder still names the books."""
    try:
        return {r["book"]: r for r in deferred_rows(table, kind)}
    except Exception as e:  # noqa: BLE001 - the reminder goes out without the details
        observe_warn_counted(
            "queue",
            "held_details_unreadable",
            key=(kind, type(e).__name__),
            kind=kind,
            err=type(e).__name__,
            note="the held-book reminder lacks each hold's reason: "
            f"`{RESUME_COMMAND} list` shows them. Check the task role's DynamoDB scan access",
        )
        return {}


def _held_line(book: str, row: Optional[dict]) -> str:
    """One held book in the reminder: since when, cause, attempts and why."""
    if not row:
        return book
    why = " ".join(str(row.get("reason", "")).split())[:100]
    return (
        f"{book} (held since {_utc_minute(row.get('deferred_at'))}, cause "
        f"{row.get('cause')}, {row.get('attempts', 0)} attempt(s)"
        + (f": {why}" if why else "")
        + ")"
    )


def _held_note(
    held: List[str], info: Dict[str, dict], limit: Optional[int] = None
) -> str:
    """The reminder's text within ``observe.NOTE_LIMIT`` (a longer note is cut at its end): the
    next step first, then one line per held book while it fits (a book whose line does not fit
    is named alone), then "(+N more)" for the rest (`resume_book.py list` shows them).
    """
    from src.utils.observe import NOTE_LIMIT

    limit = NOTE_LIMIT if limit is None else limit
    head = (
        f"{len(held)} book(s) are still held for you and will not run until resumed. After the "
        f"fix run `{RESUME_COMMAND} <book>` (`{RESUME_COMMAND} list` shows every hold). Held: "
    )
    shown: List[str] = []
    for book in held:
        left = len(held) - len(shown) - 1
        room = limit - len(head) - len("; ".join(shown)) - (2 if shown else 0)
        room -= len(f" (+{left} more)") if left else 0
        line = next(
            (x for x in (_held_line(book, info.get(book)), book) if len(x) <= room), ""
        )
        if not line:
            break
        shown.append(line)
    more = len(held) - len(shown)
    return head + "; ".join(shown) + (f" (+{more} more)" if more else "")


def book_state(table: Any, book: str) -> Dict[str, Any]:
    """The book's Phase 3 queue row as {exists, attempts, cause, reason, deferred_at}. Raises on a
    DynamoDB error: the caller decides what an unreadable state means."""
    item = (
        table.get_item(
            Key={"cache_key": row_key("enrich", book)}, ConsistentRead=True
        ).get("Item")
        or {}
    )
    return {
        "exists": bool(item),
        "attempts": int(item.get("attempts") or 0),
        "cause": str(item.get("defer_cause") or ""),
        "reason": str(item.get("defer_reason") or ""),
        "deferred_at": int(item.get("deferred_at") or 0),
    }


def state_text(state: Dict[str, Any], cap: int) -> str:
    """The book's queue state in one phrase (held / deferred / queued, with attempts)."""
    if not state.get("exists"):
        return "no Phase 3 queue row"
    cause, n = state.get("cause"), state.get("attempts", 0)
    if cause in HELD:
        return (
            f"HELD ({cause} since {_utc_minute(state.get('deferred_at'))}, "
            f"{n} of {cap} attempts used)"
        )
    if cause:
        return f"deferred ({cause}), retried automatically"
    return f"queued ({n} of {cap} attempts used)"


def next_step_text(book: str, state: Dict[str, Any], cap: int) -> str:
    """What happens to the book next, for a stop alert: the resume command when held."""
    if not state.get("exists"):
        return "The book has no Phase 3 queue row, so re-trigger the phase for it"
    if state.get("cause"):
        return deferred_next_step(book, state["cause"], state["cause"], state["reason"])
    if state.get("attempts", 0) >= cap:
        return (
            f"This was the LAST attempt ({state['attempts']} of {cap}): the book is held at its "
            f"next start. Fix the cause, then run `{RESUME_COMMAND} {book}`"
        )
    return "The book stays queued and relaunches on its own; nothing to run"


def deferred_next_step(book: str, cause: str, deferred: str, reason: str = "") -> str:
    """The alert's next step for a deferred (or, after repeats, held) Phase 3 book. ``deferred``:
    the cause the row was actually deferred with (differs from ``cause`` when held instead).
    """
    if deferred != cause:  # repeated connectivity stops: held for the operator now
        return (
            f"It stopped for {cause} too many times since the last resume, so it is held: "
            f"after the fix run `{RESUME_COMMAND} {book}`"
        )
    if cause in AUTO_RESUME and is_search_block(cause, reason):
        hours = search_block_retry_hours()
        return (
            f"OpenSERP's search engines stopped answering (see /ecs/<env>-wwii-openserp for "
            f"CAPTCHA / blocked); the book is deferred and retried in {hours:g} h, nothing to "
            "re-trigger. Repeats: slow the searches (openserp.rate_limit_seconds) or add egress"
        )
    if cause in AUTO_RESUME:
        return (
            f"The book is deferred ({cause}); Phase 3 is held and the hourly reconcile "
            "retries on its own, nothing to re-trigger"
        )
    if cause in RELEASE_HOLD:
        return (
            "The book is held; it resumes when the upgrade release finishes, or when the "
            "Dedup Review is marked complete (a dedup hold)"
        )
    return f"After the fix run `{RESUME_COMMAND} {book}` (deferred: {cause})"


def alert_held(
    book: str, cause: str, reason: str, attempts: int = 0, at: Optional[float] = None
) -> bool:
    """ONE alert when a book becomes held for the operator: why (reason, cause), the attempts used
    and the next step (the resume command; an upgrade or dedup-review hold releases itself).
    Per hold: a later hold of the same book is its own alert. Returns whether it was published.
    Never raises.

    THE RULE: a hold whose caller already sends an alert says ``alert=False`` (the failure notice,
    ``queue.enrich_deferred`` and the quarantine alert all name the cause and the next step); a
    caller with none leaves the default, so a hold is never silent and never announced twice.
    """
    from src.utils.observe import observe_alert

    at = time.time() if at is None else at
    why = " ".join(str(reason).split())[:200] or "no reason recorded"
    until = (
        "until the hold is released" if cause in RELEASE_HOLD else "until you resume it"
    )
    try:
        return bool(
            observe_alert(
                "queue",
                "held",
                note=(
                    f"{book} is HELD since {_utc_minute(at)} (cause {cause}, "
                    f"{attempts} attempt(s) used) and will not run {until}. Why: {why}. "
                    + deferred_next_step(book, cause, cause, reason)
                ),
                dedup_key=f"{book}.{int(at)}",
                book=book,
                cause=cause,
                attempts=attempts,
            )
        )
    except Exception:  # noqa: BLE001 - an alert must never break the queue write
        logger.warning("held alert for %s failed", book, exc_info=True)
        return False


HELD_REMINDER_HOURS = 24


def remind_held(
    table: Any, kind: str, held: List[str], now: Optional[float] = None
) -> bool:
    """Once a day (across Lambda invocations), remind the operator that books are held for them:
    after the one alert when each was held, a held book was only logged by every reconcile.
    Returns whether the reminder was sent. Never raises."""
    from src.utils import alert_window
    from src.utils.observe import observe_alert

    now = time.time() if now is None else now
    key = f"queue#held_reminded#{kind}"
    try:
        if not alert_window.claim(table, key, HELD_REMINDER_HOURS * 3600, now):
            return False
        sent = observe_alert(
            "queue",
            "held_reminder",
            note=_held_note(held, _held_details(table, kind)),
            dedup_key=f"{kind}.{int(now // 86400)}",
            kind=kind,
            count=len(held),
        )
        if not sent:  # not delivered: the next reconcile tries again
            alert_window.release(table, key)
        return bool(sent)
    except Exception as e:  # noqa: BLE001 - a reminder must never stop the reconcile
        observe_warn_counted(
            "queue",
            "held_reminder_failed",
            key=(kind, type(e).__name__),
            kind=kind,
            err=type(e).__name__,
            count_held=len(held),
            note=f"{len(held)} held book(s) were NOT reminded about ({_err_text(e)}); the held books "
            "still wait for you. Check the task role's DynamoDB access to the api-cache table "
            f"(alert_window row {key}) and run `{RESUME_COMMAND} list`",
        )
        return False


def record_failed_steps(table: Any, book: str, steps: List[str]) -> None:
    """Keep the Phase 3 steps that failed in the book's last run on its queue row, so the
    attempt-cap hold and ``resume_book.py --list`` can name them (task 1.2f follow-up).
    """
    clean = [str(s)[:60] for s in steps if s][:10]
    table.update_item(
        Key={"cache_key": row_key("enrich", book)},
        UpdateExpression="SET last_failed_steps = :s",
        ConditionExpression="attribute_exists(cache_key)",
        ExpressionAttributeValues={":s": clean},
    )


def record_failed_run(table: Any, book: str, returncode: int) -> bool:
    """Stamp the book's queue row with its last failed Phase 3 run (``last_failed_at``,
    ``last_failed_rc``): the record that says its Phase 3 is incomplete. A finished book (no row)
    is not stamped: False."""
    try:
        table.update_item(
            Key={"cache_key": row_key("enrich", book)},
            UpdateExpression="SET last_failed_at = :t, last_failed_rc = :rc",
            ConditionExpression="attribute_exists(cache_key)",
            ExpressionAttributeValues={":t": int(time.time()), ":rc": int(returncode)},
        )
    except Exception as e:  # noqa: BLE001 - only "no row" is expected here
        if _condition_failed(e):
            return False
        raise
    return True


def failed_steps(table: Any, book: str) -> List[str]:
    """The steps that failed in the book's last run ([] if none recorded)."""
    item = table.get_item(Key={"cache_key": row_key("enrich", book)}).get("Item") or {}
    steps = item.get("last_failed_steps")
    return [str(s) for s in steps] if isinstance(steps, list) else []


def deferred_rows(table: Any, kind: str = "enrich") -> List[dict]:
    """Deferred rows as {book, cause, reason, deferred_at, attempts}, sorted by book."""
    prefix = _prefix(kind)
    out = [
        {
            "book": str(i["cache_key"])[len(prefix) :],
            "cause": i["defer_cause"],
            "reason": i.get("defer_reason", ""),
            "deferred_at": int(i.get("deferred_at") or 0),
            "attempts": int(i.get("attempts") or 0),
            "last_failed_steps": [str(x) for x in (i.get("last_failed_steps") or [])],
        }
        for i in _rows(table, kind)
        if i.get("defer_cause")
    ]
    return sorted(out, key=lambda r: r["book"])


def next_book(
    table: Any,
    kind: str,
    exclude: str = "",
    retry_minutes: int = DEFAULT_DEFER_RETRY_MINUTES,
) -> str:
    """The first runnable book other than ``exclude`` (the running book), or ''."""
    for book in runnable_books(table, kind, retry_minutes):
        if book != exclude:
            return book
    return ""


def queue_enrich(table: Any, book: str) -> None:
    """Queue ``book`` for Phase 3. Idempotent; keeps an existing attempt count."""
    table.update_item(
        Key={"cache_key": row_key("enrich", book)},
        UpdateExpression="SET book = :b, queued_at = if_not_exists(queued_at, :t)",
        ExpressionAttributeValues={":b": book, ":t": int(time.time())},
    )


def hold_for_review(table: Any, book: str, reason: str = "") -> bool:
    """Queue ``book`` for Phase 3, held (cause ``dedup_review``) until the Dedup Review is marked
    complete. Idempotent. A row already deferred for another cause (an operator hold, a funding or
    connectivity wait) is left as it is: False. A running book's claim is kept."""
    reason = " ".join(str(reason).split())[:500]
    try:
        table.update_item(
            Key={"cache_key": row_key("enrich", book)},
            UpdateExpression=(
                "SET book = :b, queued_at = if_not_exists(queued_at, :t), defer_cause = :c, "
                "deferred_at = :t, defer_reason = :r"
            ),
            ConditionExpression="attribute_not_exists(defer_cause) OR defer_cause = :c",
            ExpressionAttributeValues={
                ":b": book,
                ":t": int(time.time()),
                ":c": REVIEW_HOLD,
                ":r": reason,
            },
        )
    except Exception as e:  # noqa: BLE001 - re-raised unless it is the guard
        if _condition_failed(e):
            return False
        raise
    return True


def finish(table: Any, kind: str, book: str) -> None:
    """The book's phase succeeded: remove its own row (absent is fine)."""
    table.delete_item(Key={"cache_key": row_key(kind, book)})


# a queued book the reconcile has launched this many times and whose row is still there: said once
RELAUNCH_ALERT_AFTER = 5


def count_relaunch(
    table: Any, kind: str, book: str, alert_after: int = RELAUNCH_ALERT_AFTER
) -> int:
    """The reconcile launched ``kind``'s task for ``book`` again: count it on the book's row
    (atomic ADD; a row that is gone is NOT created) and, at ``alert_after`` launches, say it ONCE
    (``relaunch_alerted`` on the row). A run that settles removes the row (or its keys), so the
    count is only ever high for a book whose row is never cleared: the loop this exists to catch.
    Returns the count (0: no row, or the write failed: said). Never raises."""
    key = {"cache_key": row_key(kind, book)}
    try:
        resp = table.update_item(
            Key=key,
            UpdateExpression="ADD launches :one",
            ConditionExpression="attribute_exists(cache_key)",
            ExpressionAttributeValues={":one": 1},
            ReturnValues="UPDATED_NEW",
        )
        count = int((resp.get("Attributes") or {}).get("launches", 0))
        if count >= alert_after:
            _alert_relaunching(table, key, kind, book, count)
        return count
    except Exception as e:  # noqa: BLE001 - counted: the launch itself must go on
        if not _condition_failed(e):
            observe_warn_counted(
                "queue",
                "relaunch_count_failed",
                key=(kind, type(e).__name__),
                kind=kind,
                err=type(e).__name__,
                note="a reconcile launch could not be counted on its queue row, so a book that "
                "is relaunched for ever would go unnoticed: check the trigger role's "
                "dynamodb:UpdateItem on pending#*",
            )
        return 0


def _alert_relaunching(table: Any, key: dict, kind: str, book: str, count: int) -> None:
    try:
        table.update_item(
            Key=key,
            UpdateExpression="SET relaunch_alerted = :t",
            ConditionExpression="attribute_exists(cache_key) AND attribute_not_exists(relaunch_alerted)",
            ExpressionAttributeValues={":t": int(time.time())},
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - already said (condition), or said next launch
        if not _condition_failed(e):
            logger.warning("relaunch marker for %s not written: %s", book, e)
        return
    observe_error(
        "queue",
        "relaunching",
        kind=kind,
        book=book,
        launches=count,
        note=f"{book}'s {kind} task has been launched {count} times by the reconcile and its "
        f"queue row (pending#{kind}#{book}) is still there, so it keeps being launched. Read "
        f"the last {kind} run's log: it does not settle its keys. If the row is a leftover "
        f"marker, delete it (nothing is lost: the book's files stay in S3)",
    )


PRUNE_ATTEMPTS = 6


class PruneConflict(RuntimeError):
    """The row kept changing under ``prune_keys``: nothing was removed (the keys stay queued)."""


def prune_keys(
    table: Any,
    row: str,
    *,
    consumed: Sequence[str] = (),
    match: Optional[Callable[[str], bool]] = None,
    attempts: int = PRUNE_ATTEMPTS,
) -> int:
    """Remove processed keys from the ``keys`` list of queue row ``row`` (a full ``cache_key``,
    e.g. ``pending#parsed#<book>`` or ``pending#content``) WITHOUT losing keys appended meanwhile.

    The trigger appends with ``list_append`` at any time, so a read, filter and unconditional
    write (or a delete) drops a key appended in between. Here every write is conditional on the
    list that was read (``keys = :observed``); on a conflict the row is read again and the same
    removal re-applied to the new list, so a concurrently appended key always stays. Removes one
    occurrence per entry of ``consumed`` (a key re-appended after it was read stays queued) and
    every key ``match`` accepts. A row left with no keys is deleted (same condition), unless it
    carries a marker attribute (``book``): then only ``keys`` is removed and the marker stays
    (see ``_write_pruned``). Returns how many keys were removed (0: the row or the keys are
    already gone). Raises ``PruneConflict`` after ``attempts`` conflicts, and
    any DynamoDB error that is not the condition: the caller says it (the keys stay queued).
    """
    key = {"cache_key": row}
    for _ in range(max(1, attempts)):
        item = table.get_item(Key=key, ConsistentRead=True).get("Item") or {}
        observed = list(item.get("keys") or [])
        remaining = _keys_left(observed, consumed, match)
        removed = len(observed) - len(remaining)
        if not removed:
            return 0
        try:
            _write_pruned(table, key, observed, remaining, _has_marker(item))
            return removed
        except Exception as e:  # noqa: BLE001 - only the condition is retried
            if not _condition_failed(e):
                raise
    raise PruneConflict(f"{row} changed under {attempts} attempts")


def _keys_left(
    observed: List[str],
    consumed: Sequence[str],
    match: Optional[Callable[[str], bool]],
) -> List[str]:
    """``observed`` without one occurrence per ``consumed`` entry and every key ``match`` accepts."""
    owed = Counter(consumed)
    left: List[str] = []
    for k in observed:
        if owed.get(k, 0) > 0:
            owed[k] -= 1
        elif not (match and match(k)):
            left.append(k)
    return left


_ROW_BASE_ATTRS = frozenset(
    {"cache_key", "keys", "ttl", "launches", "relaunch_alerted"}  # + count_relaunch
)


def _has_marker(item: dict) -> bool:
    """True when the queue row carries an attribute besides its key list (e.g. the ``book`` marker
    ``_queue_pending_parsed_book`` sets): pruning must not delete such a row."""
    return any(a not in _ROW_BASE_ATTRS for a in item)


def _write_pruned(
    table: Any,
    key: dict,
    observed: List[str],
    remaining: List[str],
    marker: bool = False,
) -> None:
    """Write ``remaining`` only if the list is still ``observed``. An emptied row is deleted
    (same condition), unless it carries a marker attribute: then only ``keys`` is removed and the
    keys-less row stays, as the marker it is (``_read_manifest`` reads no keys from it and the
    run scans S3 for the book's unprocessed files; ``pending_books`` still lists the book).
    """
    guard = {
        "ConditionExpression": "#k = :old",
        "ExpressionAttributeNames": {"#k": "keys"},
    }
    if remaining:
        table.update_item(
            Key=key,
            UpdateExpression="SET #k = :new",
            ExpressionAttributeValues={":new": remaining, ":old": observed},
            **guard,
        )
    elif marker:
        table.update_item(
            Key=key,
            UpdateExpression="REMOVE #k",
            ExpressionAttributeValues={":old": observed},
            **guard,
        )
    else:
        table.delete_item(
            Key=key, ExpressionAttributeValues={":old": observed}, **guard
        )


def now_ms() -> int:
    """The clock of a Phase 2 marker row's ``queued_at`` and of a run's ``read_at`` (milliseconds,
    so a marker queued just after a read in the same second is not mistaken for a served one).
    """
    return int(time.time() * 1000)


# ``queued_at`` is the trigger Lambda's clock, ``read_at`` the ECS task's. The two can differ by a
# little, so a marker queued just after a read could look as if it was queued before it and be
# dropped unserved. ``drop_served_marker`` therefore trusts only markers queued this much BEFORE
# the read; one queued within it survives and costs one extra (idempotent) run.
CLOCK_SKEW_ALLOWANCE_MS = 2000

MARKER_UPDATE = "SET book = if_not_exists(book, :b), queued_at = :now"


def marker_values(book: str) -> dict:
    """``ExpressionAttributeValues`` of ``MARKER_UPDATE``: the trigger's keys-less request for a
    book's Phase 2, stamped so ``drop_served_marker`` can tell a request made during a run.
    """
    return {":b": book, ":now": now_ms()}


def drop_served_marker(table: Any, row: str, read_at: int) -> bool:
    """Delete the keys-less marker row ``row`` once the run that read it at ``read_at`` is done:
    only when it holds no keys and was queued no later than the read less ``CLOCK_SKEW_ALLOWANCE_MS``
    (a marker queued while the run worked, or keys appended meanwhile, survive for the next run). Without this a served
    marker stays for ever and the hourly reconcile relaunches the book's Phase 2 each time.
    Returns True when the row was deleted; a failed condition is the normal "not served" case.
    """
    try:
        table.delete_item(
            Key={"cache_key": row},
            ConditionExpression=(
                "attribute_not_exists(#k) AND "
                "(attribute_not_exists(queued_at) OR queued_at <= :read_at)"
            ),
            ExpressionAttributeNames={"#k": "keys"},
            ExpressionAttributeValues={":read_at": read_at - CLOCK_SKEW_ALLOWANCE_MS},
        )
        return True
    except Exception as e:  # noqa: BLE001 - only the condition is expected here
        if _condition_failed(e):
            return False
        raise


def claim_attempt(
    table: Any, book: str, max_attempts: int = DEFAULT_MAX_ATTEMPTS, task_id: str = ""
) -> Tuple[int, bool]:
    """A Phase 3 task for ``book`` is starting: count the attempt on its row (atomic ADD; the row
    is created if absent, so a failed run is retried) and clear any deferral (this run is the
    retry). Returns (attempts, allowed). Past ``max_attempts`` the row is deferred ``failure``
    (kept, never dropped) and allowed is False: the caller must not run, and alerts.
    """
    key = {"cache_key": row_key("enrich", book)}
    values: dict = {":b": book, ":t": int(time.time()), ":one": 1}
    claimed_by = ""
    if task_id:  # only this task may give this attempt back (give_back)
        values[":task"] = task_id
        claimed_by = ", claimed_by = :task"
    resp = table.update_item(
        Key=key,
        UpdateExpression=(
            "SET book = :b, queued_at = if_not_exists(queued_at, :t), started_at = :t"
            f"{claimed_by} ADD attempts :one"
        ),
        ExpressionAttributeValues=values,
        ReturnValues="UPDATED_NEW",
    )
    attempts = int((resp.get("Attributes") or {}).get("attempts", 1))
    cap = max(1, int(max_attempts))
    if attempts > cap:
        try:
            # alert=False: the refused task's own alert (queue.enrich_deferred) names the cause
            # and the resume command
            defer(table, book, "failure", f"Phase 3 failed {cap} times", alert=False)
        except (
            Exception
        ) as e:  # noqa: BLE001 - fail closed: past the cap the run never starts
            observe_error(
                "queue",
                "defer_failed",
                book=book,
                err=type(e).__name__,
                note="past the cap, not run; the row keeps its count, so the next start is "
                f"refused again. Check the task role's DynamoDB access, then `{RESUME_COMMAND} {book}`",
            )
        return attempts, False
    # only now clear a deferral (this run is the retry): clearing it in the counting update
    # would make a capped row look runnable until the re-defer above. The last run's failed
    # steps go too: a refused (capped) start keeps them, so its hold alert names them
    try:
        table.update_item(
            Key=key,
            UpdateExpression="REMOVE defer_cause, deferred_at, defer_reason, last_failed_steps",
            ConditionExpression="attribute_exists(cache_key)",
        )
    except Exception as e:  # noqa: BLE001 - the attempt IS counted; run it
        observe_error(
            "queue",
            "defer_clear_failed",
            book=book,
            err=type(e).__name__,
            note="the attempt is counted, but an old deferral may remain on the row; "
            f"`{RESUME_COMMAND} {book}` clears it",
        )
    return attempts, True


def _err_text(e: BaseException) -> str:
    """An exception's text for an alert note: credentials masked, control characters scrubbed,
    capped at 200 characters."""
    return scrub(mask_secrets(e))[:200]


def defer(
    table: Any,
    book: str,
    cause: str,
    reason: str = "",
    max_connectivity: int = DEFAULT_MAX_CONNECTIVITY_DEFERRALS,
    max_funding: int = DEFAULT_MAX_FUNDING_DEFERRALS,
    alert: bool = True,
) -> str:
    """Mark ``book``'s existing Phase 3 row deferred for ``cause``: kept, never dropped. Returns
    the cause it was deferred with, or '' if the book has no row (it finished, or was never
    queued): a finished book is never re-queued. ``reason`` is stored one-line and capped.

    An automatic deferral (funding / connectivity / source_outage) never replaces a row already
    held (``HELD``): the write is refused by a ConditionExpression, nothing on the row changes
    (``attempts`` included), a counted warn says so, and the HOLD's cause is returned (it differs
    from ``cause``, so a caller does not report the book as deferred). An operator hold
    (``failure`` / ``config`` / ...) may replace a transient deferral.

    ``connectivity`` and ``funding`` stops give the attempt back and resume on their own, so a
    book that keeps stopping that way (a bug, one book's own request, a mid-run 402 after paid
    work) would retry forever. They are counted since the last resume; past ``max_connectivity``
    (``max_funding``) the book is deferred ``failure`` instead (held for the operator).

    A book that becomes HELD (an operator hold, an upgrade hold, or the cap above) raises ONE alert
    (``alert_held``). ``alert=False``: the caller's own alert already says why and how to resume.
    A dedup-review hold has its own alert (``hold_for_review``) and never gets this one.
    """
    if cause not in CAUSES:
        raise ValueError(f"unknown deferral cause {cause!r}")
    reason = " ".join(str(reason).split())[:500]
    field = f"{cause}_stops"
    counted = cause in AUTO_RESUME
    resp = _write_defer(table, book, cause, reason, field, counted)
    if isinstance(resp, str):  # '' no row, or the cause of the hold that was kept
        return resp
    stops = int((resp.get("Attributes") or {}).get(field, 0))
    cap = max_connectivity if cause == "connectivity" else max_funding
    if counted and stops > max(1, int(cap)):
        return _hold(table, book, cause, stops, reason, alert)
    if alert and cause in HELD and cause != REVIEW_HOLD:
        alert_held(book, cause, reason, _attempts_of(resp))
    return cause


def _write_defer(
    table: Any, book: str, cause: str, reason: str, field: str, counted: bool
) -> Any:
    """The conditional deferral write. Its response, or a str when it was refused: '' (no row) or
    the kept hold's cause (``_kept_hold``). One retry if a resume raced the refusal."""
    expr, values = _defer_update(cause, field, counted)
    condition, cond_values = _defer_condition(cause)
    for _ in range(2):
        try:
            return table.update_item(
                Key={"cache_key": row_key("enrich", book)},
                UpdateExpression=expr,
                ConditionExpression=condition,
                ExpressionAttributeValues={
                    ":t": int(time.time()),
                    ":c": cause,
                    ":r": reason,
                    **values,
                    **cond_values,
                },
                ReturnValues="ALL_NEW",
            )
        except Exception as e:  # noqa: BLE001 - re-raised unless it is the guard
            if not _condition_failed(e):
                raise
            kept = _kept_hold(table, book, cause, reason)
            if kept is not None:
                return kept
    raise RuntimeError(f"deferral of {book!r} for {cause} was refused twice")


def _defer_condition(cause: str) -> Tuple[str, dict]:
    """The deferral's ConditionExpression and values. The row must exist. An AUTOMATIC deferral
    (funding / connectivity / source_outage: nothing wrong with the book) must never replace a hold
    the operator or a release has to clear (``HELD``): a late stop would otherwise erase the hold,
    reset ``attempts`` (source_outage) and let the book run. An operator hold may replace a
    transient deferral."""
    if cause in HELD:
        return "attribute_exists(cache_key)", {}
    names = {f":held{i}": c for i, c in enumerate(HELD)}
    return (
        "attribute_exists(cache_key) AND (attribute_not_exists(defer_cause) "
        f"OR NOT (defer_cause IN ({', '.join(names)})))",
        names,
    )


def _kept_hold(table: Any, book: str, cause: str, reason: str) -> Optional[str]:
    """A deferral write was refused. '' when the book has no row (it finished). The hold's cause
    when a hold was kept (counted warn: the late stop was not recorded). None when the row is no
    longer held (a resume raced the write): the caller retries."""
    item = (
        table.get_item(
            Key={"cache_key": row_key("enrich", book)}, ConsistentRead=True
        ).get("Item")
        or {}
    )
    if not item:
        return ""
    held = item.get("defer_cause")
    if held not in HELD:
        return None
    observe_warn_counted(
        "queue",
        "defer_kept_hold",
        key=(cause, str(held)),
        book=book,
        cause=cause,
        held_cause=str(held),
        reason=reason,
        note=f"{book} is held ({held}) for the operator; a later {cause} stop was not recorded "
        f"and the hold was kept (attempts untouched). Nothing to do for the {cause} stop; "
        f"release the hold with `{RESUME_COMMAND} {book}` once its own cause is fixed",
    )
    return str(held)


def _defer_update(cause: str, field: str, counted: bool) -> Tuple[str, dict]:
    """The deferral's update expression and its extra values. An automatic stop is counted; a
    source outage is never the book's fault and has no limit, so its attempts start again (a lost
    give-back must not turn daily retries into a hold after phase3_max_attempts)."""
    expr = "SET defer_cause = :c, deferred_at = :t, defer_reason = :r"
    values: dict = {}
    if counted:
        expr += f", {field} = if_not_exists({field}, :z) + :one"
        values.update({":z": 0, ":one": 1})
    if cause in WAIT_ONE_BOOK:
        expr += ", attempts = :zero REMOVE claimed_by"
        values[":zero"] = 0
    return expr, values


def _hold(
    table: Any, book: str, cause: str, stops: int, reason: str, alert: bool = True
) -> str:
    """Too many automatic stops: hold the book for the operator ('failure'); '' if it finished."""
    held = hold_for_operator(
        table,
        book,
        "failure",
        f"stopped for {cause} {stops} times since the last resume: {reason}",
        alert=alert,
    )
    return "failure" if held else ""


def count_validation_failure(table: Any, book: str) -> int:
    """One more post-sync validation failure of ``book``'s Phase 3 output: the new count (0 when
    the book has no row). The count is kept on the row, so it goes when the book finishes and a
    resume (``resume``) starts it again."""
    try:
        resp = table.update_item(
            Key={"cache_key": row_key("enrich", book)},
            UpdateExpression="ADD validation_failures :one",
            ConditionExpression="attribute_exists(cache_key)",
            ExpressionAttributeValues={":one": 1},
            ReturnValues="UPDATED_NEW",
        )
    except Exception as e:  # noqa: BLE001 - re-raised unless the book has no row
        if _condition_failed(e):
            return 0
        raise
    return int((resp.get("Attributes") or {}).get("validation_failures") or 0)


def clear_validation_failures(table: Any, book: str) -> None:
    """The book's output validated: drop its failure count (absent row or count is fine)."""
    try:
        table.update_item(
            Key={"cache_key": row_key("enrich", book)},
            UpdateExpression="REMOVE validation_failures",
            ConditionExpression="attribute_exists(cache_key)",
        )
    except Exception as e:  # noqa: BLE001 - re-raised unless the book has no row
        if not _condition_failed(e):
            raise


def validation_retries(config: Optional[dict] = None) -> int:
    """``queue.phase3_validation_retries`` (default 1, owner 2026-12-03: a book whose output
    fails its post-sync validation is retried once; the second failure quarantines it).
    """
    return _int_setting(config, "phase3_validation_retries", 1, minimum=0)


def hold_for_operator(
    table: Any, book: str, cause: str, reason: str, alert: bool = True
) -> bool:
    """Hold the book's Phase 3 row for the operator (``cause`` in MANUAL_RESUME): the reconcile
    skips it and reminds the operator daily; ``scripts/resume_book.py <book>`` releases it.
    False when the book has no row (it finished). ``alert``: send the hold alert (``alert_held``);
    False only for a caller whose own alert already says why and how to resume."""
    if cause not in MANUAL_RESUME:
        raise ValueError(f"not an operator hold: {cause!r}")
    reason = " ".join(str(reason).split())[:500]
    try:
        resp = table.update_item(
            Key={"cache_key": row_key("enrich", book)},
            UpdateExpression="SET defer_cause = :c, defer_reason = :r, deferred_at = :t",
            ConditionExpression="attribute_exists(cache_key)",
            ExpressionAttributeValues={
                ":c": cause,
                ":r": reason,
                ":t": int(time.time()),
            },
            ReturnValues="ALL_NEW",
        )
    except Exception as e:  # noqa: BLE001 - re-raised unless the book just finished
        if _condition_failed(e):
            return False
        raise
    if alert:
        alert_held(book, cause, reason, _attempts_of(resp))
    return True


def _attempts_of(resp: Any) -> int:
    """The ``attempts`` of an update's ALL_NEW response (0 when it has none)."""
    try:
        return int(((resp or {}).get("Attributes") or {}).get("attempts") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def give_back(table: Any, book: str, task_id: str = "") -> bool:
    """Undo an attempt (the stop was not the book's fault). Only on an existing row with
    attempts > 0, so a finished book's row is never re-created. With ``task_id``, only the attempt
    THAT task claimed (``claimed_by``), once: the task and the trigger Lambda can both try, and a
    later run's attempt is never undone. Returns True if given back."""
    cond = "attribute_exists(cache_key) AND attempts > :zero"
    update = "ADD attempts :minus"
    values: dict = {":minus": -1, ":zero": 0}
    if task_id:
        cond += " AND claimed_by = :task"
        update += " REMOVE claimed_by"
        values[":task"] = task_id
    try:
        table.update_item(
            Key={"cache_key": row_key("enrich", book)},
            UpdateExpression=update,
            ConditionExpression=cond,
            ExpressionAttributeValues=values,
        )
        return True
    except Exception as e:  # noqa: BLE001 - re-raised unless it is the guard
        if _condition_failed(e):
            return False
        raise


def resume(table: Any, book: str, cause: str = "") -> bool:
    """Operator resume: clear the deferral and the attempt count on an existing row, so the next
    reconcile runs the book. Returns False if the book has no row, or (with ``cause``) the row is
    no longer deferred for that cause (it changed since it was read)."""
    values: dict = {":zero": 0}
    cond = "attribute_exists(cache_key)"
    if cause:
        cond += " AND defer_cause = :cause"
        values[":cause"] = cause
    try:
        table.update_item(
            Key={"cache_key": row_key("enrich", book)},
            UpdateExpression=(
                "SET attempts = :zero REMOVE defer_cause, deferred_at, defer_reason, "
                "connectivity_stops, funding_stops, validation_failures"
            ),
            ConditionExpression=cond,
            ExpressionAttributeValues=values,
        )
        return True
    except Exception as e:  # noqa: BLE001 - re-raised unless it is the guard
        if _condition_failed(e):
            return False
        raise


def resume_cause(table: Any, cause: str, kind: str = "enrich") -> List[str]:
    """Resume every book held for ``cause`` (the upgrade release resumes its ``schema_upgrade``
    holds; "Mark complete" in the Dedup Review its ``dedup_review`` holds). Returns the books resumed.
    """
    if cause not in HELD:
        raise ValueError(f"not a held cause: {cause!r}")
    prefix = _prefix(kind)
    books = [
        str(item["cache_key"])[len(prefix) :]
        for item in _rows(table, kind)
        if item.get("defer_cause") == cause
    ]
    return [b for b in books if b and resume(table, b, cause)]


def _int_setting(
    config: Optional[dict], key: str, default: int, minimum: int = 1
) -> int:
    """``queue.<key>`` as an int, or ``default`` when it is missing, not a number or below
    ``minimum``."""
    try:
        value = int(((config or {}).get("queue") or {}).get(key, default))
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def max_connectivity_deferrals(config: Optional[dict] = None) -> int:
    """``queue.max_connectivity_deferrals`` (default 24)."""
    return _int_setting(
        config, "max_connectivity_deferrals", DEFAULT_MAX_CONNECTIVITY_DEFERRALS
    )


def max_funding_deferrals(config: Optional[dict] = None) -> int:
    """``queue.max_funding_deferrals`` (default 72)."""
    return _int_setting(config, "max_funding_deferrals", DEFAULT_MAX_FUNDING_DEFERRALS)


def defer_retry_minutes(config: Optional[dict] = None) -> int:
    """``queue.defer_retry_minutes`` (default 50)."""
    return _int_setting(config, "defer_retry_minutes", DEFAULT_DEFER_RETRY_MINUTES)


def source_outage_retry_hours(config: Optional[dict] = None) -> float:
    """``queue.source_outage_retry_hours`` (default 24): how long a book waits after its sources
    (NARA, archive.org, Gutenberg) did not answer."""
    return _queue_hours(
        config, "source_outage_retry_hours", DEFAULT_SOURCE_OUTAGE_RETRY_HOURS
    )


def search_block_retry_hours(config: Optional[dict] = None) -> float:
    """``queue.search_block_retry_hours`` (default 6): how long every book waits after a Phase 3
    run stopped because OpenSERP's search engines blocked the NAT's IP (2026-12-13: Google
    CAPTCHA and Ecosia "blocked" after ~80 min of searching; the hourly retry walked straight back
    into the block, paying the map step's Grok calls again each time)."""
    return _queue_hours(
        config, "search_block_retry_hours", DEFAULT_SEARCH_BLOCK_RETRY_HOURS
    )


def is_search_block(cause: Any, reason: Any) -> bool:
    """A connectivity deferral whose reason names OpenSERP (``stop_cause.is_search_block``)."""
    from src.utils.stop_cause import is_search_block as _blocked

    return cause == "connectivity" and _blocked(str(reason or ""))


def _queue_hours(config: Optional[dict], key: str, default: float) -> float:
    """``queue.<key>`` as a positive, finite number of hours; anything else is said and
    ``default`` used."""
    if config is None:
        try:
            from src.utils.config import load_config

            config = load_config()
        except Exception as e:  # noqa: BLE001 - the default, loudly
            observe_warn_counted(
                "queue",
                f"{key}_config_unreadable",
                key=(type(e).__name__,),
                err=type(e).__name__,
                note=f"the config could not be loaded ({_err_text(e)}), so queue.{key} uses its "
                f"default {default}h. Fix config.yaml / its loader",
            )
            config = {}
    raw = ((config or {}).get("queue") or {}).get(key, default)
    try:
        hours = float(raw)
    except (TypeError, ValueError):
        hours = 0.0
    if not hours > 0 or hours == float("inf"):  # also nan / inf / zero / negative
        observe_warn_counted(
            "queue",
            f"bad_{key}",
            key=(str(raw),),
            value=str(raw)[:50],
            note=f"queue.{key}={raw!r} is not a positive finite number of hours; using the "
            f"default {default}h. Fix it in config.yaml",
        )
        return float(default)
    return hours


def max_attempts(config: Optional[dict] = None) -> int:
    """``queue.phase3_max_attempts`` (default 3), at least one more than
    ``phase3_validation_retries``: a book retried for its validation must get the run that
    quarantines it, not be refused at the attempt cap first."""
    return max(
        _int_setting(config, "phase3_max_attempts", DEFAULT_MAX_ATTEMPTS),
        validation_retries(config) + 1,
    )

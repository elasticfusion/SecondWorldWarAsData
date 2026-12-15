#!/usr/bin/env python3
"""Phase-3 OpenSERP fill (D22): hand a book's OpenSERP searches to the SQS workers.

Phase 3 calls ``decide`` at its OpenSERP step group. For every entity its OpenSERP steps would
search, ONE message carries the searches that entity will send (``openserp_plan.plan``). The
workers (``openserp_worker.py``) only search, so each answer lands in the shared search cache; no
Grok request is made there. While the queue drains, Phase 3 skips its OpenSERP entity steps and
hands off; when the autoscaler sees the queue empty it launches the book again, and the OpenSERP
steps then find every planned search in the cache and Grok judges the results in batched rounds.

A message (schema 2)::

    {"schema": 2, "entity_type": "people", "entity_path": "people/bruce c clarke.json",
     "book": "<book>", "run": "<run>", "enqueued_at": "<iso>",
     "searches": [["<query>", false, 0, 5], ...]}       # query, image search?, start, limit

The book's progress is one row (``src/utils/openserp_drain``). The CLI counts a fill
(``--dry-run``) or sends one by hand.
"""

import argparse
import datetime as _dt
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from src.utils.observe import observe, observe_warn

logger = logging.getLogger("phase3_enqueue_openserp")

# the entity directories the OpenSERP steps search (source sections live under content/)
ENTITY_DIRS = ("people", "equipment", "people_groups", "places")

# WAIT: the workers search this book. RUN: the steps run now. USED: they run on a drained (or a
# stale, taken-over) fill, which the run's clean end closes (``close``).
WAIT, RUN, USED = "wait", "run", "used"
TOPUP = "topup"  # internal to ``decide``: a drained fill whose cache lacks searches


def workers_enabled(config: Dict[str, Any]) -> bool:
    """``openserp.workers_enabled`` (default false: Phase 3 searches by itself)."""
    return bool((config.get("openserp") or {}).get("workers_enabled", False))


def _records(output_root: Path) -> Iterator[Tuple[str, Path]]:
    for etype in ENTITY_DIRS:
        for f in sorted((output_root / etype).glob("*.json")):
            yield etype, f
    from src.utils.source_sections import iter_section_files

    for f in iter_section_files(output_root):
        yield "source_section", Path(f)


def build_messages(
    output_root: Path, book: str, run: str, max_items: Optional[int] = None
) -> List[dict]:
    """One message per entity that has searches to send and not every answer in the cache
    already (a new entity, or one whose earlier searches failed; the cached ones replay free). A
    file that does not parse is skipped here: the OpenSERP step itself reads it and raises the
    corrupt-record alert."""
    from src.enrichment import openserp_enrichment as oe
    from src.enrichment.openserp_plan import MAX_SEARCHES, plan
    from src.utils.entity_records import is_record_file, load_record
    from src.utils.config import load_config

    limit = oe._results_per_query(load_config().get("openserp", {}))
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    messages: List[dict] = []
    per_type: Dict[str, int] = {}
    skipped = 0
    for etype, f in _records(output_root):
        if f.name in oe.SKIP_FILES:
            continue
        if max_items and per_type.get(etype, 0) >= max_items:
            continue
        if not is_record_file(f):
            continue  # an index / report / dotfile: not an entity
        data = load_record(
            f, "phase3_enqueue_openserp"
        )  # corrupt -> alert + hold, not a skip
        if data is None:
            skipped += 1
            continue
        searches = plan(etype, data, limit)
        if not searches or all(oe.search_is_cached(*s) for s in searches):
            continue  # nothing to search, or every answer is held already
        per_type[etype] = per_type.get(etype, 0) + 1
        messages.append(
            {
                "schema": 2,
                "entity_type": etype,
                "entity_path": f.relative_to(output_root).as_posix(),
                "book": book,
                "run": run,
                "enqueued_at": now,
                "searches": [list(s) for s in searches[:MAX_SEARCHES]],
            }
        )
    if skipped:
        observe_warn(
            "phase3",
            "openserp_fill_records_skipped",
            skipped=skipped,
            note="Entity files that could not be loaded were left out of the OpenSERP fill; a "
            "corrupt one was alerted by name (record.corrupt) and holds the book. Fix or restore "
            "those files, then re-run",
        )
    return messages


def enqueue(sqs_client: Any, queue_url: str, messages: List[dict]) -> int:
    """Send messages to SQS in batches of 10 (SendMessageBatch). Returns count sent."""
    sent = 0
    for i in range(0, len(messages), 10):
        chunk = messages[i : i + 10]
        entries = [
            {"Id": str(j), "MessageBody": json.dumps(m)} for j, m in enumerate(chunk)
        ]
        try:
            resp = sqs_client.send_message_batch(QueueUrl=queue_url, Entries=entries)
        except (
            Exception
        ) as e:  # noqa: BLE001 - counted below; Phase 3 searches the rest
            logger.warning("SQS enqueue batch failed: %s", type(e).__name__)
            continue
        sent += len(resp.get("Successful", []))
        for fail in resp.get("Failed", []):
            logger.warning("SQS enqueue failed: %s", fail)
    return sent


def _clients(config: Dict[str, Any]) -> Tuple[Any, Any]:
    import boto3

    from src.utils.aws_clients import get_dynamo_table
    from src.utils.config import get_aws_region

    return get_dynamo_table(), boto3.client("sqs", region_name=get_aws_region(config))


def _fill_failed(table: Any, book: str, run: str, sent: int, planned: int) -> str:
    """Nothing reached the queue: close this run's fill; Phase 3 searches itself."""
    from src.utils import openserp_drain as drain
    from src.utils.observe import observe_error

    drain.finish(table, book, run=run)  # this run's fill only
    observe_error(
        "phase3",
        "openserp_fill_failed",
        book=book,
        sent=sent,
        planned=planned,
        note="the search messages could not be handed to the workers; Phase 3 sends the "
        "searches itself (a top-up: it uses the cached answers instead, never the NAT). "
        "Check the task role's sqs:SendMessage on the openserp-work queue",
    )
    return RUN


_MARK_TRIES = 3
_MARK_BACKOFF_S = 0.5


def _mark_draining(
    drain: Any, table: Any, book: str, run: str, sent: int
) -> Optional[bool]:
    """``drain.mark_draining`` with up to ``_MARK_TRIES`` tries on an error. True: marked. False:
    the condition failed cleanly (another run owns the row). None: DynamoDB kept raising.
    """
    for attempt in range(_MARK_TRIES):
        try:
            return bool(drain.mark_draining(table, book, run, sent, time.time()))
        except Exception as e:  # noqa: BLE001 - retried, then reported by the caller
            logger.warning("openserp mark_draining failed: %s", type(e).__name__)
            if attempt + 1 < _MARK_TRIES:
                time.sleep(_MARK_BACKOFF_S * (attempt + 1))
    return None


def _observe_unmarked(
    drain: Any, table: Any, book: str, run: str, sent: int, planned: int
) -> None:
    """The fill row could not be marked draining: no worker will be scaled up for the queued
    messages, so the caller runs the searches itself. Close this run's row so the next run does
    not wait on it."""
    from src.utils.observe import observe_error

    try:
        drain.finish(table, book, run=run)
        closed = "the fill row was closed"
    except Exception as e:  # noqa: BLE001 - reported in the note
        closed = f"the fill row could not be closed ({type(e).__name__}); it ages out"
    observe_error(
        "phase3",
        "openserp_mark_draining_failed",
        book=book,
        sent=sent,
        planned=planned,
        note="DynamoDB failed marking the fill row draining, so the autoscaler will not scale "
        f"workers for the {sent} queued messages; {closed} and Phase 3 now runs the "
        "searches itself (a top-up: it uses the cached answers instead, never the NAT; "
        "answers the workers cache later replay free). Check the task "
        "role's dynamodb:UpdateItem on the cache table",
    )


def _observe_fill(book: str, sent: int, messages: List[Dict[str, Any]]) -> None:
    from src.utils.observe import observe, observe_warn

    if sent < len(messages):
        observe_warn(
            "phase3",
            "openserp_fill_partial",
            book=book,
            sent=sent,
            planned=len(messages),
            note="some search messages were not sent; the next top-up of this fill sends those "
            "searches (Phase 3 never sends them from the NAT on a used fill)",
        )
    observe(
        "phase3",
        "openserp_fill",
        book=book,
        entities=sent,
        searches=sum(len(m["searches"]) for m in messages),
        status="ok",
    )


def _after_lost_race(drain: Any, table: Any, book: str, now: float) -> str:
    return WAIT if drain.waiting(drain.read(table, book), now) else RUN


def _existing_fill(drain: Any, book: str, row: Any, now: float) -> str:
    """WAIT/USED when the book's fill row already decides it, else "" (a new fill is needed)."""
    from src.utils.observe import observe, observe_warn

    if drain.waiting(row, now):
        observe("phase3", "openserp_waits_for_workers", book=book, status="ok")
        return WAIT
    if drain.usable_drained(row, now):
        return _topup_or_used(drain, book, row)
    if drain.stale_drain(row, now):  # the autoscaler alerted
        observe_warn(
            "phase3",
            "openserp_fill_stale",
            book=book,
            note="the workers made no progress on this book's searches for "
            f"{drain.STALE_SECONDS // 3600} h; Phase 3 goes on with what the cache holds (it "
            "never searches from the NAT) and the rest stay unsearched. Check the worker "
            "service's logs",
        )
        return USED
    return ""


def _topup_or_used(drain: Any, book: str, row: Any) -> str:
    """A drained fill: TOPUP while the cache still lacks some of its searches and the fill was
    topped up fewer than ``MAX_TOPUPS`` times (``decide`` then sends only the missing ones), else
    USED. A used fill never searches from the NAT (``openserp_enrichment.block_live_search``).
    """
    from src.utils.observe import observe

    if drain.topups(row) < drain.MAX_TOPUPS:
        return TOPUP
    observe(
        "phase3",
        "openserp_topups_used",
        book=book,
        topups=drain.topups(row),
        status="ok",
    )
    return USED


def _send_and_mark(
    drain: Any,
    table: Any,
    sqs: Any,
    queue_url: str,
    book: str,
    run: str,
    messages: List[Dict[str, Any]],
) -> str:
    """Send the fill, then mark the row draining. RUN when nothing was sent or the row could
    not be marked (nothing would scale workers); WAIT otherwise."""
    sent = enqueue(sqs, queue_url, messages)
    if sent == 0:
        return _fill_failed(table, book, run, sent, len(messages))
    marked = _mark_draining(drain, table, book, run, sent)
    if (
        marked is None
    ):  # DynamoDB failed: nothing scales workers, so Phase 3 searches itself
        _observe_unmarked(drain, table, book, run, sent, len(messages))
        return RUN
    if not marked:  # another run owns the row and its autoscaler watches the queue
        observe("phase3", "openserp_fill_superseded", book=book, status="ok")
        return WAIT
    _observe_fill(book, sent, messages)
    return WAIT


def decide(
    output_root: Path,
    book: str,
    run: str,
    config: Dict[str, Any],
    max_items: Optional[int] = None,
    clients: Optional[Tuple[Any, Any]] = None,
    now: Optional[float] = None,
) -> str:
    """RUN: Phase 3's OpenSERP steps run now (workers off, nothing to search, or the fill could
    not be sent). USED: they run on a drained or stale fill (closed at the run's end). WAIT: the
    workers are searching this book; skip the steps and hand off. Errors propagate (the caller
    runs the steps itself)."""
    from src.utils import openserp_drain as drain

    queue_url = os.environ.get("OPENSERP_WORK_QUEUE_URL", "")
    if not workers_enabled(config) or not queue_url:
        return RUN
    now = time.time() if now is None else now
    table, sqs = clients or _clients(config)
    row = drain.read(table, book)
    early = _existing_fill(drain, book, row, now)
    if early and early != TOPUP:
        return early
    messages = build_messages(output_root, book, run, max_items)
    if not messages:
        return USED if early else RUN  # every answer cached: the steps replay them
    if not drain.begin_fill(
        table, book, run, row, now, topup=bool(early)
    ):  # another writer got there first
        lost = _after_lost_race(drain, table, book, now)
        return USED if early and lost == RUN else lost
    if early:
        from src.utils.observe import observe

        observe(
            "phase3",
            "openserp_topup",
            book=book,
            topup=drain.topups(row) + 1,
            entities=len(messages),
            searches=sum(len(m["searches"]) for m in messages),
            status="ok",
        )
    decision = _send_and_mark(drain, table, sqs, queue_url, book, run, messages)
    # a top-up that could not go out: the first fill's cached answers are used as they are
    # (RUN would search from the NAT); the next run fills again
    return USED if early and decision == RUN else decision


def close(book: str, config: Dict[str, Any]) -> None:
    """The Phase 3 run that used the book's fill finished: close it (the next run fills again).
    Never raises: an open row only makes the next run reuse the cached answers."""
    if not workers_enabled(config) or not os.environ.get("OPENSERP_WORK_QUEUE_URL"):
        return
    from src.utils import openserp_drain as drain

    try:
        if drain.finish(_clients(config)[0], book):
            observe(
                "phase3",
                "openserp_fill_closed",
                status="ok",
                book=book,
            )
    except Exception as e:  # noqa: BLE001
        observe(
            "phase3",
            "openserp_fill_close_failed",
            status="warn",
            book=book,
            err=type(e).__name__,
            note="the next run reuses this fill until its answers near expiry",
        )


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser(description="Count or send a book's OpenSERP fill")
    ap.add_argument("--output-dir", type=Path, default=Path("output"))
    ap.add_argument("--book", default=os.environ.get("BOOK_NAME", "all"))
    ap.add_argument("--max-items", type=int, default=None)
    ap.add_argument(
        "--dry-run", action="store_true", help="count only; do not send to SQS"
    )
    args = ap.parse_args()

    from src.utils.config import load_config

    config = load_config()
    if args.dry_run:
        messages = build_messages(args.output_dir, args.book, "dry-run", args.max_items)
        logger.info(
            "OpenSERP fill: %d entities, %d searches",
            len(messages),
            sum(len(m["searches"]) for m in messages),
        )
        return 0
    if not os.environ.get("OPENSERP_WORK_QUEUE_URL") or not workers_enabled(config):
        logger.error(
            "set OPENSERP_WORK_QUEUE_URL and openserp.workers_enabled: nothing sent"
        )
        return 2
    run = f"manual-{int(time.time())}"
    decision = decide(args.output_dir, args.book, run, config, args.max_items)
    logger.info("OpenSERP fill for %s: %s", args.book, decision)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

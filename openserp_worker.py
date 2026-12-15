#!/usr/bin/env python3
"""SQS-driven OpenSERP sidecar worker (D22): search only, no Grok.

Runs alongside its own OpenSERP/Chromium sidecar (reached at localhost:7001). Drains the OpenSERP
work queue one entity at a time. Each message (``phase3_enqueue_openserp``, schema 2) carries the
searches one entity's Phase 3 enrichment will send; the worker sends them, so every answer lands in
the shared search cache (``openserp_search_v1`` / ``openserp_image_v1``, keyed on query, limit and
start). Phase 3 then reads them from the cache and Grok judges the results in batched rounds:
nothing is judged, stamped or written to a record here.

    receive (invisible for VisibilityTimeout; a heartbeat extends it while searching)
      -> send each search (a cached one costs nothing)
      -> DELETE the message  (done; also when searches failed with OpenSERP up: Phase 3 sends
         those itself)
      -> every search failed and OpenSERP is down: sent again later as a new, delayed message

Crash / Spot interruption before the delete -> visibility lapses -> another worker retries (the
searches already answered replay from the cache). A SIGTERM (Spot reclaim) stops the heartbeat
and exits WITHOUT deleting the in-flight message so it is redelivered cleanly.
"""

import json
import logging
import os
import signal
import threading
import time
from typing import Any, List, Optional

logger = logging.getLogger("openserp_worker")

from src.utils.observe import (  # noqa: E402
    observe,
    observe_error,
    observe_warn,
    observe_warn_counted,
)
from src.enrichment.openserp_plan import (  # noqa: E402
    ENTITY_TYPES,
    MAX_SEARCHES,
    Search,
)

MAX_QUERY_CHARS = 500

_HEARTBEAT_FRACTION = 3  # extend visibility every VT/3 seconds
_MAX_ENTITY_SECONDS = (
    45 * 60
)  # hard cap: stop heartbeating a stuck entity -> redeliver/DLQ

_shutdown = threading.Event()
# owner 2026-12-15: after a degraded-engine stop the worker is REPLACED, not paused - a new Fargate
# task usually gets a new public IP, and the engines CAPTCHA by address (the pause kept the same one)
_replace = threading.Event()
# the exit code when the worker asks for a fresh task: 0 (the essential container's exit stops the
# task and the service starts another; a non-zero code would also wake the task-stop alert rule)
EXIT_REPLACE = 0


def _valid_search(s: Any, limit: int, pages: int) -> Optional[Search]:
    """One UNTRUSTED [query, images, start, limit] from a message, or None. ``limit`` and the
    result offsets must be what this deployment's config makes (``openserp.results_per_query``,
    ``openserp.max_result_pages``): any other value is a cache key Phase 3 never reads.
    """
    if not isinstance(s, list) or len(s) != 4:
        return None
    query, images, start, n = s
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
        return None
    if not isinstance(images, bool) or isinstance(n, bool) or n != limit:
        return None
    if isinstance(start, bool) or not isinstance(start, int):
        return None
    if not 0 <= start <= (pages - 1) * limit or start % limit:
        return None
    return query, images, start, n


def parse_searches(body: Any) -> Optional[List[Search]]:
    """The message's searches, or None when the message is not a schema-2 search message (any
    bad entry rejects the whole message: it was not written by the producer)."""
    import src.enrichment.openserp_enrichment as oe

    if not isinstance(body, dict) or body.get("schema") != 2:
        return None
    if body.get("entity_type") not in ENTITY_TYPES:
        return None
    raw = body.get("searches")
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_SEARCHES:
        return None
    limit, pages = oe._paging_limits()
    searches = [_valid_search(s, limit, pages) for s in raw]
    if any(s is None for s in searches):
        return None
    return [s for s in searches if s is not None]


def _install_sigterm() -> None:
    """On SIGTERM (Spot reclaim / ECS stop), request a clean drain without deleting in-flight work."""

    def _handler(_signum, _frame):
        logger.info(
            "SIGTERM received — draining; in-flight message will be redelivered"
        )
        _shutdown.set()

    signal.signal(signal.SIGTERM, _handler)


_GONE_CODES = ("ReceiptHandleIsInvalid", "MessageNotInflight", "InvalidParameterValue")


def _message_gone(exc: Exception) -> bool:
    """The receipt handle is no longer valid (the message was redelivered or deleted)."""
    code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
    return code in _GONE_CODES


class _Heartbeat:
    """Background visibility extender for one in-flight message."""

    def __init__(self, sqs: Any, queue_url: str, receipt: str, visibility: int):
        self._sqs = sqs
        self._queue_url = queue_url
        self._receipt = receipt
        self._visibility = visibility
        self._stop = threading.Event()
        # set when the visibility can no longer be kept (extension failed / 45-min cap): the
        # message may already be with another worker, so the loop must not delete or requeue it
        self.lost = threading.Event()
        self._started = time.monotonic()
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "_Heartbeat":
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        interval = max(5, self._visibility // _HEARTBEAT_FRACTION)
        while not self._stop.wait(interval):
            if time.monotonic() - self._started > _MAX_ENTITY_SECONDS:
                self.lost.set()
                observe_warn_counted(
                    "openserp_worker",
                    "entity_time_cap",
                    key=(),
                    note=f"one message ran over {_MAX_ENTITY_SECONDS}s; the heartbeat stopped "
                    "and it redelivers (not deleted by this worker). Check the openserp sidecar "
                    "for a stuck search",
                    cap_s=_MAX_ENTITY_SECONDS,
                )
                return
            if not self._extend():
                return

    def _extend(self) -> bool:
        """Extend the visibility; one retry on a transient error. A gone message / invalid
        receipt handle is lost at once. False (and ``lost`` set) when it cannot be kept.
        """
        err: Optional[Exception] = None
        for _attempt in range(2):
            try:
                self._sqs.change_message_visibility(
                    QueueUrl=self._queue_url,
                    ReceiptHandle=self._receipt,
                    VisibilityTimeout=self._visibility,
                )
                return True
            except Exception as e:  # noqa: BLE001 - retried once, then lost
                err = e
                if _message_gone(e):
                    break
        self.lost.set()
        observe_warn_counted(
            "openserp_worker",
            "heartbeat_failed",
            key=(type(err).__name__,),
            note="the visibility extension failed; the message may redeliver to another "
            "worker, so this worker will not delete it. Check the worker role's "
            "sqs:ChangeMessageVisibility and SQS reachability",
            err=type(err).__name__,
        )
        return False

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)


# pause after an OpenSERP outage stop for the shared stop window
from src.utils.grok_models import (  # noqa: E402
    TRANSIENT_STOP_SECONDS as OUTAGE_PAUSE_S,
)


def _pause_on_outage(e: BaseException) -> str:
    """The breaker opened (OpenSERP down): say so, pause, then look again - an open breaker would
    stop every later message too. Degraded engines (``search_answer``) replace the task instead
    (``_replace_task``): pausing kept the address the engines CAPTCHA."""
    import src.enrichment.openserp_enrichment as oe
    from src.utils.grok_models import SearchDegraded

    if isinstance(e, SearchDegraded):
        return _replace_task()
    observe_error(
        "openserp_worker",
        "openserp_down",
        note=f"pausing {OUTAGE_PAUSE_S}s; the message is sent again later. Check the "
        "openserp sidecar's health and logs",
        pause_s=OUTAGE_PAUSE_S,
    )
    _shutdown.wait(OUTAGE_PAUSE_S)  # a SIGTERM ends the pause at once
    oe.reset_circuit()  # the breaker starts again
    return "defer"


_GAP_DEFAULT_S = 45.0
# a message stops being searched before the heartbeat's cap (_MAX_ENTITY_SECONDS): with the gap
# between searches a large message could outlast it, lose its visibility and be searched twice
_MESSAGE_BUDGET_S = _MAX_ENTITY_SECONDS - 5 * 60


def _out_of_time(done: int, total: int) -> str:
    """Re-queue a message that ran out of time: its answers so far are cached (the replay
    costs nothing), the rest are sent later."""
    observe_warn_counted(
        "openserp_worker",
        "message_out_of_time",
        key=("budget",),
        every=25,
        searched=done,
        searches=total,
        budget_s=_MESSAGE_BUDGET_S,
        note="a message's searches did not fit its time with the gap between searches; it was "
        "sent again later (its answers so far are cached). Many of these: lower "
        "openserp.worker_search_gap_seconds or raise openserp.worker_visibility_seconds",
    )
    return "defer"


def search_gap_seconds() -> float:
    """``openserp.worker_search_gap_seconds`` (0-600, default 45): the least time between two
    searches this worker sends out (owner 2026-12-15: slower per address, fewer CAPTCHAs).
    """
    from src.utils.config import load_config

    raw = (load_config().get("openserp") or {}).get(
        "worker_search_gap_seconds", _GAP_DEFAULT_S
    )
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0 <= raw <= 600:
        return float(raw)
    observe_warn_counted(
        "openserp_worker",
        "bad_search_gap",
        key=("worker_search_gap_seconds",),
        every=500,
        value=str(raw)[:20],
        note=f"not a number from 0 to 600; using {_GAP_DEFAULT_S:.0f}. Fix "
        "openserp.worker_search_gap_seconds in config.yaml",
    )
    return _GAP_DEFAULT_S


_gap: dict = {"s": None, "last": None}  # last: this process has sent no search yet


def _pace() -> None:
    """Wait out the rest of the gap since this worker's last search (a SIGTERM ends it)."""
    if _gap["s"] is None:
        _gap["s"] = search_gap_seconds()
    if _gap["last"] is not None:
        wait = _gap["last"] + float(_gap["s"]) - time.monotonic()
        if wait > 0:
            _shutdown.wait(wait)
    _gap["last"] = time.monotonic()


def _replace_task() -> str:
    """The engines answer this task's address with CAPTCHAs: re-queue the message (delayed)
    and exit after it, so the ECS service starts a fresh task (usually a new public IP).
    """
    observe_warn(  # one per task (each replacement is a new process): a log line, not an alert
        "openserp_worker",
        "engines_degraded",
        note="this task is replaced (a new task usually has a new public IP); the message is "
        "sent again later. If replacements keep recurring, the engines CAPTCHA every AWS "
        "address: look for 'CAPTCHA detected' in this log group's openserp streams and which "
        "engines still answer, and raise openserp.worker_search_gap_seconds",
        action="replace_task",
    )
    _replace.set()
    return "defer"


def process_message(body: dict, openserp_url: str) -> str:
    """Send one message's searches. Returns 'done' (delete: answered, or partly - Phase 3 sends
    the failed ones itself), 'skip' (delete: not a search message) or 'defer' (OpenSERP is down:
    nothing answered; re-queued as a fresh, delayed message so an outage never fills the DLQ).
    """
    import src.enrichment.openserp_enrichment as oe
    from src.utils.grok_models import ServiceUnreachable

    searches = parse_searches(body)
    from src.utils.find_queue import clean_for_log

    raw_type = body.get("entity_type", "") if isinstance(body, dict) else ""
    entity = clean_for_log(raw_type, 40)  # untrusted: one log token
    if searches is None:
        observe_warn_counted(
            "openserp_worker",
            "bad_message",
            key=(entity or "?",),
            note="not a search message (schema 2); deleted. Many of these: check what sends "
            "to the openserp-work queue",
            entity_type=entity or "?",
        )
        return "skip"
    trace = oe._new_trace(entity, "", {}, "")
    started = time.monotonic()
    try:
        with oe._tracing(trace):
            for query, images, start, limit in searches:
                if time.monotonic() - started > _MESSAGE_BUDGET_S:
                    return _out_of_time(len(trace["queries"]), len(searches))
                # the answer only (no link-safety or site filter: Phase 3 applies them)
                issued = oe._metric_value("queries_issued")
                oe.prefetch_search(query, openserp_url, limit, start, images)
                if oe._metric_value("queries_issued") > issued:
                    _pace()  # it went out to the engines (a cached answer costs nothing)
    except ServiceUnreachable as e:
        return _pause_on_outage(e)
    statuses = [q["status"] for q in trace["queries"]]
    failed = statuses.count("error")
    if failed == len(statuses) and not oe._openserp_reachable(openserp_url):
        oe._metric("entities_unavailable")
        return "defer"  # OpenSERP is down: send them again later
    # with OpenSERP up, a failed search is this query's problem: Phase 3 sends it itself
    observe(
        "openserp_worker",
        "searched",
        status=("warn" if failed else "ok"),
        type=entity,
        searches=len(statuses),
        failed=failed,
    )
    return "done"


def _sqs_call(fn: Any, event: str, note: str, **kwargs: Any) -> tuple:
    """One SQS call, retried once. Returns (True, response) or (False, None) after an
    observe_error(event, note): a transient ClientError must not kill the worker unseen.
    """
    err: Optional[Exception] = None
    for _attempt in range(2):
        try:
            return True, fn(**kwargs)
        except (
            Exception
        ) as e:  # noqa: BLE001 - reported below; the caller decides what next
            err = e
    observe_error(
        "openserp_worker", event, note=note, err=type(err).__name__ if err else "?"
    )
    return False, None


DEFER_DELAY_S = 900  # SQS's longest per-message delay
MAX_DEFERRALS = (
    96  # 24 h of 15-min deferrals; then ordinary retries (-> the alarmed DLQ)
)
_DEFERRALS_ATTR = "deferrals"


def _deferrals(message: dict) -> int:
    attr = (message.get("MessageAttributes") or {}).get(_DEFERRALS_ATTR) or {}
    try:
        return max(0, int(attr.get("StringValue", 0)))
    except (TypeError, ValueError):
        return 0


def _delete(sqs: Any, queue_url: str, receipt: str) -> bool:
    ok, _ = _sqs_call(
        sqs.delete_message,
        "delete_failed",
        "the message was processed but not deleted: it redelivers (answers replay from the "
        "cache). Check the worker role's sqs:DeleteMessage",
        QueueUrl=queue_url,
        ReceiptHandle=receipt,
    )
    return ok


def _requeue(sqs: Any, queue_url: str, message: dict, receipt: str) -> None:
    """Task 1.2f: an OpenSERP outage is not this message's fault. Send it again as a
    new, delayed message (receive count 0) and delete the old one, so an outage cannot move the
    queue into the DLQ. Bounded: after MAX_DEFERRALS (24 h) the message is kept as an ordinary,
    counted retry, so one that ALWAYS stops the service ends in the alarmed DLQ. If the send
    fails, the old message is kept the same way."""
    n = _deferrals(message)
    if n >= MAX_DEFERRALS:
        observe_error(
            "openserp_worker",
            "defer_cap",
            note="deferred for 24 h; now counted toward the DLQ. Check the openserp sidecar "
            "health and logs, then redrive the DLQ",
            deferrals=n,
        )
        return
    sent, _ = _sqs_call(
        sqs.send_message,
        "requeue_failed",
        "the message redelivers and counts toward the DLQ; check the worker role's "
        "sqs:SendMessage",
        QueueUrl=queue_url,
        MessageBody=message.get("Body", ""),
        DelaySeconds=DEFER_DELAY_S,
        MessageAttributes={
            _DEFERRALS_ATTR: {"DataType": "Number", "StringValue": str(n + 1)}
        },
    )
    if not sent:
        return  # kept: an ordinary, counted redelivery
    deleted, _ = _sqs_call(
        sqs.delete_message,
        "requeue_delete_failed",
        "the deferred copy was sent but the old message was not deleted: it redelivers once "
        "more (a duplicate search, answered from the cache). Check the worker role's "
        "sqs:DeleteMessage",
        QueueUrl=queue_url,
        ReceiptHandle=receipt,
    )
    if not deleted:
        return
    observe(
        "openserp_worker",
        "deferred",
        status="ok",
        delay_s=DEFER_DELAY_S,
    )


def run_worker(
    sqs: Any,
    queue_url: str,
    openserp_url: str,
    visibility: int = 900,
    idle_exit_polls: int = 5,
) -> int:
    """Receive-process-delete loop. Returns the number of messages completed (done+skip)."""
    _replace.clear()  # a fresh run of this process is not (yet) asking to be replaced
    tally = {"done": 0, "skip": 0, "defer": 0, "bad_envelope": 0}
    try:
        return _poll_loop(
            sqs, queue_url, openserp_url, visibility, idle_exit_polls, tally
        )
    finally:
        _observe_cycle(tally)


def _observe_cycle(tally: dict) -> None:
    """One summary per poll cycle (a run of the receive loop): counted, never per message."""
    degraded = tally["skip"] or tally["defer"] or tally["bad_envelope"]
    observe(
        "openserp_worker",
        "cycle",
        status="warn" if degraded else "ok",
        note=(
            "some messages were skipped/deferred/unreadable; see the earlier "
            "openserp_worker lines for the cause"
            if degraded
            else ""
        ),
        completed=tally["done"] + tally["skip"],
        done=tally["done"],
        skipped=tally["skip"],
        deferred=tally["defer"],
        bad_envelope=tally["bad_envelope"],
    )


def _finish(
    sqs: Any, queue_url: str, m: dict, receipt: str, verdict: str, lost: bool
) -> int:
    """Delete / requeue after processing. Returns 1 when a message completed (done+skip)."""
    if lost:
        # The visibility lapsed: another worker may hold the message now. Deleting (or
        # requeueing) here could drop its work or duplicate it; leave it to redeliver.
        # The searches are cached, so the replay is cheap.
        observe_warn_counted(
            "openserp_worker",
            "visibility_lost",
            key=(verdict,),
            note="visibility lapsed while searching; the message was left for redelivery "
            "(not deleted/requeued). If frequent, raise openserp.worker_visibility_seconds",
            verdict=verdict,
        )
    elif verdict in ("done", "skip"):
        return 1 if _delete(sqs, queue_url, receipt) else 0
    elif verdict == "defer":
        _requeue(sqs, queue_url, m, receipt)
    return 0


def _poll_loop(sqs, queue_url, openserp_url, visibility, idle_exit_polls, tally) -> int:
    completed = 0
    idle = 0
    while not _shutdown.is_set():
        ok, resp = _sqs_call(
            sqs.receive_message,
            "receive_failed",
            "the worker exits on purpose after two failed receives and ECS restarts it; if it "
            "keeps recurring check the worker role's sqs:ReceiveMessage and the queue URL",
            QueueUrl=queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=20,
            VisibilityTimeout=visibility,
            MessageAttributeNames=[_DEFERRALS_ATTR],
        )
        if not ok:
            break
        resp = resp or {}
        msgs = resp.get("Messages", [])
        if not msgs:
            idle += 1
            if idle >= idle_exit_polls:
                logger.info("queue empty for %d polls — exiting", idle)
                break
            continue
        idle = 0
        m = msgs[0]
        receipt = m.get("ReceiptHandle")
        if not receipt:
            tally["bad_envelope"] += 1
            observe_warn_counted(
                "openserp_worker",
                "no_receipt_handle",
                key=(),
                note="SQS returned a message without a ReceiptHandle; it was skipped and will "
                "redeliver. If repeated, check the queue/SDK versions",
            )
            continue
        try:
            body = json.loads(m.get("Body", ""))
        except Exception:  # noqa: BLE001
            tally["bad_envelope"] += 1
            observe_warn_counted(
                "openserp_worker",
                "undecodable_body",
                key=(),
                note="message body is not JSON; deleted. Many of these: check what sends to "
                "the openserp-work queue",
            )
            _delete(sqs, queue_url, receipt)
            continue

        with _Heartbeat(sqs, queue_url, receipt, visibility) as beat:
            verdict = process_message(body, openserp_url)
        lost = beat.lost.is_set()
        tally[verdict] = tally.get(verdict, 0) + 1

        if _shutdown.is_set() and verdict != "done":
            # Interrupted mid-flight: leave the message for redelivery.
            break
        completed += _finish(sqs, queue_url, m, receipt, verdict, lost)
        if _replace.is_set():
            break  # the message is re-queued: exit, ECS starts a fresh task
    return completed


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(message)s")
    _install_sigterm()

    from src.utils.config import enable_aws_mode, get_aws_region, load_config

    queue_url = os.environ.get("OPENSERP_WORK_QUEUE_URL", "")
    cache_table = os.environ.get("CACHE_TABLE", "")
    if not queue_url or not cache_table:
        # without the shared table the answers would be cached in this container and lost
        observe_error(
            "openserp_worker",
            "misconfigured",
            note="OPENSERP_WORK_QUEUE_URL and CACHE_TABLE must both be set (the worker task "
            "definition); nothing searched",
            queue_set=bool(queue_url),
            cache_table_set=bool(cache_table),
        )
        return 2
    config = load_config()
    region = get_aws_region(config)
    enable_aws_mode(
        region, cache_table=cache_table
    )  # the search cache is the api-cache table
    openserp_url = os.environ.get("OPENSERP_URL", "http://localhost:7001")

    import boto3

    import src.enrichment.openserp_enrichment as oe

    oe.reset_metrics()
    sqs = boto3.client("sqs", region_name=region)
    vt = int(config.get("openserp", {}).get("worker_visibility_seconds", 900))

    logger.info(
        "OpenSERP worker starting (queue=%s, openserp=%s)", queue_url, openserp_url
    )
    completed = run_worker(sqs, queue_url, openserp_url, visibility=vt)
    m = oe.get_metrics()
    observe(
        "openserp_worker",
        "done",
        status="ok",
        messages=completed,
        queries_issued=m.get("queries_issued", 0),
        queries_cached=m.get("queries_cached", 0),
        unavailable=m.get("entities_unavailable", 0),
        replaced=_replace.is_set(),
    )
    return EXIT_REPLACE if _replace.is_set() else 0


if __name__ == "__main__":
    raise SystemExit(main())

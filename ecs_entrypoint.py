"""ECS entrypoint — run pipeline phase with local filesystem, sync to S3 incrementally."""

import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, NoReturn, Optional, Union

import boto3

from src.schemas.entity_registry import PHASE23_ENTITY_DIRS
from src.utils.aws_clients import (
    SHORT_DDB_CONFIG,
    get_aws_region,
    get_bounded_dynamo_table,
    get_dynamo_table,
    get_s3,
    is_s3_not_found,
)
from src.utils.file_lock import is_local_artifact
from src.utils import item_attempts, lock_token, phase3_summary
from src.utils.observe import (
    FIRST_ERROR_ENV,
    first_error as observe_first_error,
    read_first_error,
    observe,
    observe_alert,
    observe_error,
    observe_info,
    observe_warn,
    bound_book_name,
    observe_warn_counted,
    publish_alert,
)
from src.utils.record_lock import WAIT_ENV as RECORD_LOCK_WAIT_ENV
from src.utils.record_lock import RecordLockTimeout

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(message)s"
)
# Use structured JSON logging in ECS for CloudWatch Logs Insights
if os.environ.get("ECS_CONTAINER_METADATA_URI"):
    from src.utils.json_logging import configure_json_logging

    configure_json_logging()
    # Resolve ECS task ID for log correlation
    _meta_uri = os.environ.get("ECS_CONTAINER_METADATA_URI_V4", "")
    if _meta_uri and not os.environ.get("ECS_TASK_ID"):
        try:
            import requests as _req

            _task_meta = _req.get(f"{_meta_uri}/task", timeout=2).json()
            os.environ["ECS_TASK_ID"] = _task_meta.get("TaskARN", "").split("/")[-1]
            os.environ.setdefault("ECS_TASK_FAMILY", _task_meta.get("Family", ""))
        except Exception as _meta_err:  # noqa: BLE001 - logs only lose their task id
            observe(
                "task",
                "metadata_unavailable",
                status="warn",
                err=type(_meta_err).__name__,
                note=(
                    "log lines carry no task id; check the ECS task metadata "
                    "endpoint if this repeats"
                ),
            )
logger = logging.getLogger(__name__)

BUCKET = os.environ["S3_BUCKET"]
REGION = get_aws_region()
WORKDIR = Path("/tmp/pipeline")
SYNC_INTERVAL = int(os.environ.get("SYNC_INTERVAL", "120"))  # seconds
# Process (= ECS task) start time, used by the reconcile drain barrier's freshness guard: a barrier
# whose completed_at predates this is a stale previous-run signal and is ignored (HIGH#5).
_TASK_START_TS = time.time()
# Entity subdirs Phase 3 downloads and Phases 2/3 upload at final sync — ONE list (DRY), so a new
# entity dir cannot be downloaded-but-never-uploaded (images were missing from both: Phase 2 image
# records were never final-synced and Phase 3 never saw them).
_PHASE23_ENTITY_DIRS = PHASE23_ENTITY_DIRS
# Shared across books, so a book-scoped Phase 3 downloads them in FULL (the per-book manifest cannot
# list them): bibliography + supplemental (keyed bib_<hash>.json by the deterministic pass), maps
# (URL-keyed; one foldout is referenced from many chapters and books: map_common) and narrative_notes
# (relocated out of the shared bibliography). Every other Phase 3 dir is in the book manifest
# (book_manifest.MANIFESTED_ENTITY_TYPES); tests pin that each dir is one or the other.
_PHASE3_CROSS_BOOK_DIRS = frozenset(
    {"bibliography", "supplemental", "maps", "map_features", "narrative_notes"}
)
# Not downloaded in bulk for Phase 3: promoted map image binaries. Phase 3 reads an existing one only
# to retry a map's undecided vision check (map_common.needs_vision_image); those few are fetched by
# _download_pending_map_images. Downloading them all made every task GET the whole corpus's binaries
# and re-stage them all for AV scan at the final sync.
_PHASE3_DOWNLOAD_EXCLUDE = ("output/maps/files/",)
# Paths used by _clear_title_cache_if_reprocess (module constants so tests can
# redirect them to a temp dir without patching Path globally).
_CONFIG_PATH = Path("/app/config.yaml")
_CACHE_BOOKS_DIR = Path("/app/cache/api/books")

# Global state for SIGTERM handler
_current_phase_script = ""
_balance_checked = False  # this task's Grok credit preflight passed (task 1.1c)
# the xAI balance (USD) this task read at its start; None: not read (the notice gives no spend)
_balance_start: Dict[str, Optional[float]] = {"usd": None}
# The batch a resumed Phase 2 run (retrieve task) was started from: marked retrieved before the
# run, so a reclaim mid-run must hand it back to the poller (see _handle_sigterm)
_current_resume_batch = ""


def _requeue_interrupted_resume() -> None:
    """A resumed Phase 2 run was stopped mid-run: its batch's answers are in the cache, but the
    job is marked retrieved - put it back to ``ready`` so the poller retrieves it again and a new
    task resumes the book (after the poller's retrieve claim lapses, up to 6 h). Alerted (Slack):
    the book is delayed."""
    if not _current_resume_batch:
        return
    try:
        from src.utils import job_queue
        from src.utils.job_queue import update_job_status

        phase = "phase3" if "phase3" in _current_phase_script else "phase2"
        try:
            newer = job_queue.live_batch_for(
                job_queue._get_table(), phase, os.environ.get("BOOK_NAME", "")
            )
        except (
            Exception
        ):  # noqa: BLE001 - cannot tell: hand the batch back (a resume is cheap)
            newer = None
            observe_warn(
                "batch",
                "live_batch_check_failed",
                book=os.environ.get("BOOK_NAME", ""),
                note="could not tell whether a later batch round is live, so the interrupted "
                "batch is handed back for a resume; check DynamoDB access to the job queue",
            )
        if newer:
            # the resumed run already handed off / submitted the NEXT round: retrieving this one
            # again would start a second resume that asks for that round's requests again
            observe(
                "batch",
                "resume_not_requeued",
                status="ok",
                batch=_current_resume_batch,
                newer=newer,
                note="a later round is live",
            )
            return
        update_job_status(_current_resume_batch, "ready")
        observe_error(
            "batch",
            "resume_interrupted",
            batch=_current_resume_batch,
            book=os.environ.get("BOOK_NAME", ""),
            note="the task resuming this book was stopped: the job is ready again; the poller "
            "resumes it once its retrieve claim lapses (up to 6 h)",
            escalate=not _sigterm_running.is_set(),  # no SNS publish in the 2.5 s step thread
        )
        if _sigterm_running.is_set():  # the stop alert carries it instead
            _cleanup_notes.append(
                "the interrupted batch was handed back to the poller (resumes within 6 h)"
            )
    except Exception as e:  # noqa: BLE001 - the emergency path must not raise
        in_sigterm = _sigterm_running.is_set()
        if in_sigterm:  # a short bounded thread: the stop alert names the step instead
            _note_cleanup_problem("batch_requeue")
        observe_error(
            "batch",
            "requeue_failed",
            batch=_current_resume_batch,
            book=os.environ.get("BOOK_NAME", ""),
            err=type(e).__name__,
            note="the interrupted batch was not handed back: "
            + _STEP_ACTION["batch_requeue"],
            escalate=not in_sigterm,
        )


# Set once a failure alert for this task has gone out, so a later path (the watchdog's SIGTERM, a
# re-raised exception) does not alert the same stop twice.
_stop_alerted = False

# Phase 3 attempt bookkeeping for THIS task (task 1.2b): set when _claim_enrich_attempt counted
# an attempt; cleared once it is given back, so a task gives back at most once and never gives
# back a previous run's attempt. _watchdog_stop: the watchdog (not Spot/ECS) sent the SIGTERM - a
# stalled run is a real failure and keeps its attempt, whether or not its alert was delivered.
_attempt_claimed = False
_watchdog_stop = False
_phase_failed = False  # the phase failed and its attempt counts (_attempt_counts)


def _mark_stop_alerted() -> None:
    """A stop already alerted another way (the watchdog's _notify_failure), delivered."""
    global _stop_alerted
    _stop_alerted = True
    _mark_task(alerted=True)


def _reset_spot_ladder() -> None:
    """The phase succeeded: reset this family and book's Spot price ladder (src/utils/spot_ladder,
    task 1.1b). Never raises: a leftover row only makes the next launch start one rung up.
    """
    family = os.environ.get("ECS_TASK_FAMILY", "")
    if not family:
        return
    from src.utils import spot_ladder

    try:
        spot_ladder.reset(_cache_table(), family, os.environ.get("BOOK_NAME", ""))
    except Exception as e:  # noqa: BLE001 - the phase already succeeded
        observe(
            "spot",
            "ladder_reset_failed",
            status="warn",
            family=family,
            err=type(e).__name__,
            note=(
                "the next launch of this book starts one rung up (never above the "
                "on-demand price)"
            ),
        )


def _mark_task(**fields: Any) -> bool:
    """Record ``fields`` on this task's stop marker (src/utils/task_marker), read by the trigger
    Lambda when ECS reports the task STOPPED (task 1.1b). Only in ECS. Never raises."""
    task_id = os.environ.get("ECS_TASK_ID", "")
    if not task_id:
        return False
    from src.utils import task_marker

    try:
        task_marker.mark(_cache_table(), task_id, **fields)
        return True
    except Exception as e:  # noqa: BLE001 - exit paths must reach their exit
        observe(
            "task",
            "marker_failed",
            status="warn",
            fields=",".join(sorted(fields)),
            err=type(e).__name__,
            note="the trigger Lambda may alert this stop a second time",
        )
        return False


def _alert_phase_stopped(event: str, note: str, **fields: Any) -> None:
    """ONE alert for a phase that stops without finishing (task 1.1, 2026-11-18): an
    ``OBSERV phase.<event> status=error`` line, which observe_error escalates to the
    phase2-complete topic (email + Slack). Carries phase and book; ``note`` says what to do. At
    most once per task. Never raises."""
    global _stop_alerted
    if _stop_alerted:
        observe(
            "phase",
            "stop_alert_suppressed",
            status="ok",
            event_=event,
            note="this task's stop was already alerted",
        )
        return
    _stop_alerted = True
    delivered = False
    try:
        delivered = observe_alert(
            "phase",
            event,
            note=note,
            dedup_key=os.environ.get("ECS_TASK_ID", "") or "local",
            phase=Path(_current_phase_script).stem if _current_phase_script else "",
            book=os.environ.get("BOOK_NAME", ""),
            task=os.environ.get("ECS_TASK_ID", ""),
            **fields,
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - callers (SIGTERM, exit paths) must reach their exit
        observe_error(
            "phase",
            "stop_alert_failed",
            stop_event=event,
            err=type(e).__name__,
            note="the stop alert could not be sent; read this task's log for the stop reason "
            "and check the SNS topic and the task role's sns:Publish",
        )
    if delivered:
        _mark_task(alerted=True)
        return
    # not delivered (no NAT = no route to SNS): the marker is reached through the DynamoDB
    # gateway endpoint, and the trigger Lambda relays this alert when ECS reports the stop
    from src.utils import task_marker

    _mark_task(
        unsent_event=str(event)[:60],
        unsent_note=str(note)[: task_marker.UNSENT_NOTE_MAX],
    )


def _sigterm_next_step() -> "tuple[str, bool]":
    """(what the SIGTERM alert says happens next, whether this is an OUTSIDE stop). A stop from
    outside the task (a Spot reclaim, an ECS stop, a deploy) is not the book's fault: its Phase 3
    attempt is given back (task 1.2b, owner: Spot can be lost at any time) and the queue row
    stays; the dev-wwii-spot-recovery / task-failure rules relaunch it as soon as ECS reports the
    stop. A watchdog stop (the run stalled) or an already-alerted stop still counts. Decided
    BEFORE the alert (which marks the stop alerted); no AWS call."""
    queued = "phase3" in _current_phase_script and bool(os.environ.get("BOOK_NAME"))
    if _watchdog_stop or _stop_alerted or _failure_counted():
        if queued:
            return (
                "The book stays queued and is retried (this counts as an attempt)",
                False,
            )
        return "Re-trigger the phase for this book", False
    if queued:
        return (
            "The book stays queued and is relaunched when ECS reports the stop; no "
            "re-trigger needed",
            True,
        )
    return "Re-trigger the phase for this book", True


def _failure_counted() -> bool:
    """The phase already failed and its attempt counts (_attempt_counts): a SIGTERM during the
    failure handling gives nothing back."""
    return _phase_failed


def _give_back_own_attempt(stop_alerted: bool = False) -> bool:
    """Give back the attempt THIS task claimed, at most once (task 1.2b). Never raises.
    ``stop_alerted``: the SIGTERM path, whose stop alert was just sent and whose 30 s window must
    not wait on a second publish, so a failed give back is only logged there; on every other path
    it is alerted."""
    global _attempt_claimed
    if not _attempt_claimed:
        return False
    _attempt_claimed = False
    from src.utils import pending_queue

    book = os.environ.get("BOOK_NAME", "")
    try:
        given = pending_queue.give_back(
            _cache_table(), book, task_id=os.environ.get("ECS_TASK_ID", "")
        )
        if given:
            _mark_task(
                given_back=True
            )  # the trigger Lambda must not give it back again
        return given
    except Exception as e:  # noqa: BLE001 - exit paths must reach their alert and exit
        observe_error(
            "queue",
            "give_back_failed",
            book=book,
            err=type(e).__name__,
            note="this attempt still counts toward queue.phase3_max_attempts; check the task "
            "role's DynamoDB access to the pending queue",
            escalate=not stop_alerted,
        )
        return False


# a failed first sync this quick is retried once (ECS allows 30 s after SIGTERM)
EMERGENCY_RETRY_IF_UNDER_S = 10.0
EMERGENCY_SYNC_BUDGET_S = (
    18.0  # the retry ends by then: the cleanup and alert need the rest
)


def _emergency_sync(started: Optional[float] = None) -> bool:
    """The SIGTERM upload, retried once if the first try failed fast (task 1.2f: a brief S3 or
    network blip must not lose up to 2 minutes of work). BOTH attempts run in one thread with a
    hard deadline (EMERGENCY_SYNC_BUDGET_S from SIGTERM), so a hung first upload cannot keep the
    lock, NAT lease and stop alert from happening before ECS's SIGKILL (StopTimeout 30 s for the
    pipeline container, cloudformation/compute.yaml). ``started``: when the SIGTERM came (the
    child's stop counts against the same budget). Returns whether the work reached S3. Never
    raises.
    """
    start = started if started is not None else time.monotonic()
    # a record another task holds is waited for a few seconds only: the window is 30 s
    os.environ[RECORD_LOCK_WAIT_ENV] = "2"
    _sync_still_running.clear()
    done: list = []
    attempt = [1]

    def work() -> None:
        ok = _sync_attempt(1)
        if not ok and time.monotonic() - start < EMERGENCY_RETRY_IF_UNDER_S:
            attempt[0] = 2  # a failed first sync this quick is retried once
            ok = _sync_attempt(2)
        done.append(ok)

    worker = threading.Thread(target=work, name="emergency-sync", daemon=True)
    worker.start()
    worker.join(max(0.0, EMERGENCY_SYNC_BUDGET_S - (time.monotonic() - start)))
    if worker.is_alive():
        _sync_still_running.set()  # the lock stays: see _emergency_stop
        # it may go on uploading for the few seconds until the task exits (S3 puts are atomic per
        # object); the alert says unsynced, so the operator knows work may be missing
        # escalate=False: the SIGTERM handler's own "unsynced" alert follows on this path
        observe_error(
            "phase",
            "emergency_sync_failed",
            book=os.environ.get("BOOK_NAME", ""),
            attempt=attempt[0],
            err="deadline",
            note=f"the sync did not finish in {EMERGENCY_SYNC_BUDGET_S:.0f} s; changes since "
            "the last sync may be lost: re-trigger the phase for this book",
            escalate=False,
        )
        return False
    return bool(done and done[0])


def _sync_attempt(attempt: int) -> bool:
    started = time.monotonic()
    try:
        _final_sync(_current_phase_script)
        logger.info("Emergency sync complete (attempt %d)", attempt)
        return True
    except Exception as e:  # noqa: BLE001 - the emergency path must reach its exit
        # escalate=False: the SIGTERM handler's own "unsynced" alert follows on this path
        observe_error(
            "phase",
            "emergency_sync_failed",
            book=os.environ.get("BOOK_NAME", ""),
            attempt=attempt,
            took_s=f"{time.monotonic() - started:.1f}",
            err=type(e).__name__,
            note="the emergency sync failed; changes since the last sync may be lost: "
            "re-trigger the phase for this book",
            escalate=False,
        )
        return False


# The phase process this task is running (``_run_child``): the SIGTERM handler stops it first, so
# the emergency sync does not race its writes and it does not go on spending after the task stops.
_child: Dict[str, Any] = {}
CHILD_STOP_WAIT_S = 5.0  # of ECS's 30 s window: the sync and the alert need the rest
_APP_DIR = "/app"  # the phase process's working directory
# why the phase process stopped, written by it (stop_cause.record_stop); outside output/, never synced
_STOP_DETAIL = WORKDIR / ".stop_detail.json"
# the first error the phase process logged (observe.FIRST_ERROR_ENV), same place and rule
_FIRST_ERROR = WORKDIR / ".first_error.txt"
_PHASE_PROGRESS = (
    WORKDIR / ".phase_progress.json"
)  # the phase's "now", for the heartbeat
_sigterm_running = threading.Event()


def _run_child(cmd: list, env: dict) -> "subprocess.CompletedProcess":
    """Run the phase process (cwd /app) and wait for it; the handle is kept for the SIGTERM
    handler. The argv is built from ``sys.executable``, a fixed phase script and ``_scope_args``
    (no shell).

    The process is reaped by a helper thread, never by the main thread: the SIGTERM handler runs
    ON the main thread, and a main thread inside ``proc.wait()`` holds Popen's wait lock, so the
    handler could never see the child exit (it always fell through to SIGKILL after the full
    wait). The main thread only waits on an Event, which the handler can wait on too."""
    from src.utils import stop_cause

    _STOP_DETAIL.unlink(missing_ok=True)  # only this run's stop may be read back
    _FIRST_ERROR.unlink(missing_ok=True)  # and only this run's first error
    _PHASE_PROGRESS.unlink(missing_ok=True)  # and only this run's progress
    env = {
        **env,
        phase3_summary.PROGRESS_ENV: str(_PHASE_PROGRESS),
        stop_cause.STOP_DETAIL_ENV: str(_STOP_DETAIL),
        FIRST_ERROR_ENV: str(_FIRST_ERROR),
    }
    proc = subprocess.Popen(
        cmd, cwd=_APP_DIR, env=env
    )  # nosec B603 - fixed argv, no shell
    exited = threading.Event()
    _child.update(p=proc, exited=exited)
    threading.Thread(
        target=lambda: (proc.wait(), exited.set()), name="phase-reaper", daemon=True
    ).start()
    if _sigterm_running.is_set():
        _stop_child()  # a SIGTERM came while the process was starting
    try:
        while not exited.wait(1.0):
            pass
    finally:
        _child.clear()
    return subprocess.CompletedProcess(cmd, proc.returncode)


def _stop_child() -> None:
    """Stop the running phase process (SIGTERM, then SIGKILL after CHILD_STOP_WAIT_S). Never
    raises."""
    proc, exited = _child.get("p"), _child.get("exited")
    if proc is None or exited is None or exited.is_set():
        return
    try:
        proc.terminate()
        if exited.wait(CHILD_STOP_WAIT_S):
            return
        proc.kill()
        # escalate=False: the SIGTERM handler's stop alert follows on this path
        observe_error(
            "phase",
            "child_killed",
            note=f"the phase process did not stop within {CHILD_STOP_WAIT_S:.0f} s of SIGTERM "
            "and was killed; its last writes may be partial (the next run of the book redoes "
            "them)",
            escalate=False,
        )
    except Exception as e:  # noqa: BLE001 - the emergency path must reach its exit
        # escalate=False: the SIGTERM handler's stop alert follows on this path
        observe_error(
            "phase",
            "child_stop_failed",
            err=type(e).__name__,
            note="the phase process may still be running until the task exits",
            escalate=False,
        )


# --- The SIGTERM window (ECS StopTimeout 30 s, then SIGKILL) -----------------------------------
# ONE hard deadline, SIGTERM_HARD_DEADLINE_S (29 s) after the SIGTERM; every step's budget is what
# is left of its phase, so a hung AWS call in one step cannot starve the next. In order of
# importance, in seconds from the SIGTERM:
#   0 - 18    stop the phase process + the upload (EMERGENCY_SYNC_BUDGET_S, one deadline thread)
#   18 - 24   cleanup, each step in its own thread with its own join timeout, also cut by
#             SIGTERM_STEPS_END_S so a late start never eats the alert's time:
#             lock keep/release decision (cap 4: the guard wait counts in it) -> NAT lease (1.5)
#             -> batch re-queue (2.5)
#   24 - 29   the task marker (cap 2), the stop alert (cap 6), the attempt give-back (cap 2): each
#             skipped, with an observe line and a named entry in the stop alert, when no time left
# A DynamoDB call in the SIGTERM path uses connect 2 s + read 3 s and no retries
# (_SIGTERM_DDB_CONFIG) so one call is over in 5 s; the join timeouts bound the clients this
# module does not build (nat_lease, job_queue), whose threads are daemons and die with the task.
_SIGTERM_DDB_CONFIG = SHORT_DDB_CONFIG
SIGTERM_STEPS_END_S = 24.0
SIGTERM_HARD_DEADLINE_S = 29.0
_SIGTERM_STEP_CAP_S = {
    "lock": 4.0,
    "nat_lease": 1.5,
    "batch_requeue": 2.5,
    "marker": 2.0,
    "alert": 6.0,
    "give_back": 2.0,
}
# where each step's budget ends, counted from the SIGTERM
_SIGTERM_STEP_END_S = {
    "lock": SIGTERM_STEPS_END_S,
    "nat_lease": SIGTERM_STEPS_END_S,
    "batch_requeue": SIGTERM_STEPS_END_S,
    "marker": SIGTERM_HARD_DEADLINE_S,
    "alert": SIGTERM_HARD_DEADLINE_S,
    "give_back": SIGTERM_HARD_DEADLINE_S,
}
# Set when the upload thread was still running at its deadline: the lock is then left to its TTL
_sync_still_running = threading.Event()
# Cleanup steps of this SIGTERM that did not complete (skipped, timed out, failed): named in the
# stop alert, so the operator knows what to finish by hand
_cleanup_problems: list = []
# What the SIGTERM cleanup did that the operator should know (a batch handed back): same alert
_cleanup_notes: list = []
# The bounded step threads: ``active`` scopes the one DynamoDB table a step builds and reuses
_step = threading.local()


def _note_cleanup_problem(name: str) -> None:
    """Record that SIGTERM cleanup step ``name`` did not complete (once per step)."""
    if name not in _cleanup_problems:
        _cleanup_problems.append(name)


def _run_bounded(name: str, fn: Callable[[], Any], budget_s: float) -> bool:
    """Run ``fn`` in a daemon thread and wait at most ``budget_s`` for it. True when it finished
    (raised or not: an exception is said and counts as finished); False on timeout (said). Never
    raises. A timed-out call may still complete in the background until the task exits.
    """
    failure: list = []

    def run() -> None:
        _step.active = (
            True  # this thread's one table (_cache_table) lives as long as the step
        )
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - the emergency path must reach the alert
            failure.append(e)

    if budget_s <= 0:
        _note_cleanup_problem(name)
        observe_error(
            "phase",
            "sigterm_cleanup_skipped",
            step=name,
            book=os.environ.get("BOOK_NAME", ""),
            note=f"the SIGTERM window had no time left for '{name}': "
            + _STEP_ACTION[name],
            escalate=False,
        )
        return False
    worker = threading.Thread(target=run, name=f"sigterm-{name}", daemon=True)
    worker.start()
    worker.join(budget_s)
    if worker.is_alive():
        _note_cleanup_problem(name)
        observe_error(
            "phase",
            "sigterm_cleanup_timeout",
            step=name,
            budget_s=budget_s,
            book=os.environ.get("BOOK_NAME", ""),
            note=f"'{name}' did not finish in {budget_s:.1f} s of the SIGTERM window: "
            + _STEP_ACTION[name],
            escalate=False,
        )
        return False
    if failure:
        _note_cleanup_problem(name)
        observe_error(
            "phase",
            "sigterm_cleanup_failed",
            step=name,
            err=type(failure[0]).__name__,
            book=os.environ.get("BOOK_NAME", ""),
            note=f"'{name}' failed on SIGTERM: " + _STEP_ACTION[name],
            escalate=False,
        )
    return True


_STEP_ACTION = {
    "lock": "a stale lock blocks a re-trigger until its TTL (2 h): delete the .lock item for "
    "this book from the cache table",
    "nat_lease": "the NAT lease lapses on its own; check the NAT is removed when no task runs",
    "batch_requeue": "the interrupted batch may stay 'retrieved': set its job back to 'ready' "
    "so the poller resumes the book",
    "marker": "the trigger Lambda may alert this stop a second time; no action needed",
    "alert": "this stop alert may not have been delivered: read this task's log for the stop "
    "reason",
    "give_back": "the Phase 3 attempt of this stop still counts toward queue.phase3_max_attempts: "
    "reset it in the pending queue if the book is near its cap",
}


def _handle_sigterm(_signum, _frame):
    """Emergency sync on spot termination — 30 second window. Not re-entered: a second SIGTERM
    (the watchdog's, then ECS's) while it runs is ignored instead of starting a second sync.
    """
    if _sigterm_running.is_set():
        logger.warning("SIGTERM received again: the emergency stop is already running")
        return
    _sigterm_running.set()
    try:
        _emergency_stop()
    except (
        Exception
    ) as e:  # noqa: BLE001 - the task must still exit; the flag stays set
        observe_error(
            "phase",
            "emergency_stop_failed",
            err=type(e).__name__,
            book=os.environ.get("BOOK_NAME", ""),
            note="the SIGTERM handler failed part-way: check that the book's .lock under "
            "output/ was removed and re-trigger the phase",
        )
    # The flag is NOT cleared: a second SIGTERM (ECS's, after the watchdog's) arriving while the
    # interpreter exits must not start a second stop.
    sys.exit(143)


def _emergency_stop() -> None:
    """The SIGTERM work: stop the phase process, upload, free the lock and NAT lease, re-queue an
    interrupted resume, alert (or leave the alert to the trigger), give back an outside stop's
    attempt."""
    received = time.monotonic()
    _cleanup_problems.clear()
    _cleanup_notes.clear()
    logger.warning("SIGTERM received — stopping the phase, then emergency S3 sync")
    _stop_child()
    _sync_still_running.clear()
    synced = _emergency_sync(received)
    # Each step on its own, with its own deadline (see the budget above): a failed upload must not
    # keep the lock (it would block the re-trigger the alert asks for, up to the 2 h TTL) or the
    # NAT lease. Then the batch re-queue (preserves work) and, last, the stop alert.
    lock_kept = _sync_still_running.is_set()
    if lock_kept:
        # The upload thread may still be writing: a re-triggered task would download stale data
        # the moment the lock is gone. The lock lapses by itself (TTL).
        observe_warn(
            "lock",
            "kept_sync_running",
            book=os.environ.get("BOOK_NAME", ""),
            note="the final upload was still running when the task stopped, so the phase lock "
            "was left in place (it lapses after its 2 h TTL) to keep a re-triggered task from "
            "downloading stale data. Nothing to do unless the book is still locked after the "
            "TTL: then re-trigger it",
        )
    if not lock_kept:
        # the lock step first: its guard wait and its delete share one budget
        try:
            _remove_lock(
                _current_phase_script, bounded_s=_step_budget(received, "lock")
            )
        except Exception as e:  # noqa: BLE001 - the emergency path must reach the alert
            _note_cleanup_problem("lock")
            observe_error(
                "phase",
                "sigterm_cleanup_failed",
                step="lock",
                err=type(e).__name__,
                book=os.environ.get("BOOK_NAME", ""),
                note="the lock step failed on SIGTERM: " + _STEP_ACTION["lock"],
                escalate=False,
            )
    for name, fn in (
        ("nat_lease", _release_nat_lease),
        ("batch_requeue", _requeue_interrupted_resume),
    ):
        _run_bounded(name, fn, _step_budget(received, name))
    _report_stop(received, synced, lock_kept)


def _report_stop(received: float, synced: bool, lock_kept: bool) -> None:
    """The last SIGTERM steps, each bounded by what is left of the hard deadline: the task marker,
    the stop alert (or leaving it to the trigger), the attempt give-back."""
    next_step, outside = _sigterm_next_step()
    # An outside stop is reported by the trigger Lambda, which knows its cause (Spot reclaim, ECS
    # stop, deploy) and the next launch (src/utils/spot_ladder): one alert, not two. The task only
    # records what it knows; if that record fails, or a cleanup step did not complete (the
    # trigger cannot know), it alerts itself.
    marked = [False]
    if outside:
        _run_bounded(
            "marker",
            lambda: marked.__setitem__(0, _mark_task(sigterm=True, synced=synced)),
            _step_budget(received, "marker"),
        )
    if marked[0] and not _cleanup_problems and not _cleanup_notes:
        observe(
            "phase",
            "stop_reported_by_trigger",
            status="ok",
            synced=synced,
            note="the trigger Lambda alerts this stop with its cause",
        )
    else:
        _run_bounded(
            "alert",
            lambda: _alert_stop_in_task(synced, next_step, lock_kept=lock_kept),
            _step_budget(received, "alert"),
        )
    if outside:  # after the alert: a slow DynamoDB call must not cost the alert
        _run_bounded(
            "give_back",
            lambda: _give_back_own_attempt(stop_alerted=True),
            _step_budget(received, "give_back"),
        )


def _step_budget(received: float, name: str) -> float:
    """Seconds the SIGTERM step ``name`` may take: its cap, cut so it ends by its end time after
    the SIGTERM (cleanup: SIGTERM_STEPS_END_S, what is left is the alert's; the tail steps:
    SIGTERM_HARD_DEADLINE_S, just under ECS's 30 s StopTimeout). Zero or less: no time is left.
    """
    left = _SIGTERM_STEP_END_S[name] - (time.monotonic() - received)
    return min(_SIGTERM_STEP_CAP_S[name], left)


_LOCK_KEPT_NOTE = (
    " The phase lock was left in place because the upload may still be running; it lapses "
    "after 2 h. Do nothing unless the book is still locked after that: then re-trigger it."
)


def _unfinished_cleanup_note() -> str:
    """The SIGTERM cleanup notes and the steps that did not complete, short (an alert note is
    capped): each step's own OBSERV line in the task log says what to do by hand."""
    text = ""
    if _cleanup_notes:
        text += " " + "; ".join(_cleanup_notes) + "."
    if _cleanup_problems:
        text += (
            " Not done: "
            + ", ".join(_cleanup_problems)
            + " (task log: OBSERV phase.sigterm_cleanup_*)."
        )
    return text


def _alert_stop_in_task(synced: bool, next_step: str, lock_kept: bool = False) -> None:
    """The SIGTERM alert, sent by the task itself (a watchdog stop, no stop marker, or a cleanup
    step the trigger cannot know failed)."""
    _alert_phase_stopped(
        "task_stopped",
        (
            (
                "the task was stopped before the phase finished; what had changed was uploaded. "
                f"{next_step}"
            )
            if synced
            else (
                "the task was stopped before the phase finished AND its emergency upload failed: "
                f"changes since the last 2-minute sync are lost. {next_step}"
            )
        )
        + (_LOCK_KEPT_NOTE if lock_kept else "")
        + _unfinished_cleanup_note(),
        signal="SIGTERM",
        synced=synced,
    )


signal.signal(signal.SIGTERM, _handle_sigterm)


def _read_s3_manifest(prefix_filter: str = "") -> list:
    """Read the pending manifest from S3. Returns list of S3 keys matching prefix ([] when there
    is none). Any other S3 error is observed and re-raised."""
    try:
        s3 = _s3_client()
        resp = s3.get_object(Bucket=BUCKET, Key="manifests/pending.json")
        keys = json.loads(resp["Body"].read())
        if prefix_filter:
            keys = [k for k in keys if k.startswith(prefix_filter)]
        return keys
    except Exception as e:  # noqa: BLE001 - no manifest = the caller's full download
        if not is_s3_not_found(e):
            # Not "no manifest": returning [] would make the caller download ALL content
            # (cost/time runaway after a transient S3 error). Fail loud; the run is retried.
            observe_error(
                "s3_sync",
                "manifest_unreadable",
                error=type(e).__name__,
                note="The pending manifest could not be read; the run stops instead of "
                "downloading ALL content. Check s3://<bucket>/manifests/pending.json and the "
                "task role's s3:GetObject, then re-trigger the phase",
            )
            raise
        return []


def _download_keys(keys: list, local_dir: Path) -> int:
    """Download specific S3 keys to local dir. Returns count."""
    s3 = _s3_client()
    count = 0
    # Also download metadata files for the same chapters
    extra_keys = set()
    for key in keys:
        parts = key.split("/")
        if len(parts) >= 3:
            # content/BookName/chapter1/file.md → also get meta.yaml
            chapter_prefix = "/".join(parts[:3]) + "/"
            extra_keys.add(chapter_prefix)

    # Download the specific files plus their chapter metadata
    all_prefixes = extra_keys
    downloaded = set()
    for prefix in all_prefixes:
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
            for obj in page.get("Contents", []):
                k = obj["Key"]
                if k not in downloaded:
                    local = _download_target(local_dir, k)
                    if local is None:
                        continue
                    local.parent.mkdir(parents=True, exist_ok=True)
                    s3.download_file(BUCKET, k, str(local))
                    downloaded.add(k)
                    count += 1
    return count


def _clear_manifest() -> None:
    """Clear the pending manifest after processing."""
    try:
        _s3_client().delete_object(Bucket=BUCKET, Key="manifests/pending.json")
        logger.info("Cleared manifest")
    except Exception as e:  # noqa: BLE001 - the next run re-reads the old manifest
        observe_warn(
            "s3_sync",
            "manifest_not_cleared",
            error=type(e).__name__,
            note="The pending manifest was not cleared, so the next run processes its keys "
            "again (repeat work). Delete s3://<bucket>/manifests/pending.json if it persists",
        )


_s3: dict = {}


def _s3_client():
    """The wrapper's S3 client (one per process): adaptive retries and bounded timeouts, so a
    short S3 throttle or blip is retried here instead of failing a sync (task 1.2f)."""
    if "c" not in _s3:
        _s3["c"] = get_s3(region=REGION)
    return _s3["c"]


_downloaded_keys: dict = {}  # key → mtime at download time
# key → when this task last downloaded or uploaded it (task 1.5): a record the phase then
# removes locally is deleted from S3 too, unless another writer replaced it after that time
_synced_at: dict = {}
_synced_etag: dict = (
    {}
)  # key → the S3 ETag this task downloaded (when the listing gave it)


def _base_root() -> Path:
    """Where the base copies of the shared records this task downloaded are kept (D27)."""
    return WORKDIR / ".bases"


def _note_download(key: str, local: Path, etag: str = "") -> None:
    """Record a downloaded key: its local mtime (unchanged-file skip) and when it was downloaded
    (a later S3 delete of a record the phase removed must not undo another task's newer write).
    """
    _downloaded_keys[key] = local.stat().st_mtime
    _synced_at[key] = time.time()
    if etag:
        _synced_etag[key] = etag
    from src.utils import shared_record_upload as sru

    if sru.is_shared_record(
        key
    ):  # the base copy of the three-way merge at upload (D27)
        sru.snapshot_base(_base_root(), key, local.read_bytes())


_deleted_keys: set = (
    set()
)  # Files deleted locally (merged) — remove from S3 in final sync


def track_deletion(local_path: Path) -> None:
    """Record a local file deletion for S3 cleanup in final sync."""
    try:
        rel = local_path.relative_to(WORKDIR)
        _deleted_keys.add(str(rel))
    except ValueError:
        # Path not under WORKDIR — try relative to /app via symlink resolution
        try:
            resolved = local_path.resolve()
            rel = resolved.relative_to(WORKDIR)
            _deleted_keys.add(str(rel))
        except ValueError:
            pass


def _safe_local_path(local_dir: Path, key: str) -> Optional[Path]:
    """Local path for an S3 key under ``local_dir``, or None if the key must not be downloaded:
    a folder-marker key (ends with '/') has no file content, and a key whose ``..`` segments (or an
    absolute key) lead outside ``local_dir`` must never be written - including a ``..`` that merely
    stays inside it but leaves the synced prefix (``contentrepository/B/../../ecs_entrypoint.py``).

    The containment test is LEXICAL (``normpath``), deliberately NOT ``resolve()``: in the container
    ``/app/contentrepository`` etc. are symlinks into the work dir, and resolving them made every
    legitimate Phase 1 key look like an escape (it downloaded nothing and the phase exited 1).
    """
    if not key or key.endswith("/") or ".." in key.split("/"):
        return None  # S3 keys never legitimately contain a '..' segment
    local = local_dir / key
    base = os.path.normpath(local_dir)
    candidate = os.path.normpath(local)
    if candidate != base and not candidate.startswith(base + os.sep):
        return None
    return local


def _download_target(local_dir: Path, key: str) -> Optional[Path]:
    """Where to write ``key`` under ``local_dir``, or None to skip it. A folder-marker key is
    skipped quietly; an unsafe key (``..`` / absolute) is skipped with an actionable alert.
    """
    local = _safe_local_path(local_dir, key)
    if local is None and key and not key.endswith("/"):
        observe_warn(
            "s3_sync",
            "unsafe_key_skipped",
            note=(
                "an S3 key that resolves outside the work dir was NOT downloaded; inspect the "
                "key in the data bucket and delete it if unexpected"
            ),
            key=key[:200],
        )
    return local


def _is_unchanged_download(key: str, local: Path) -> bool:
    """True when ``local`` is still the copy this task downloaded for ``key`` (same mtime)."""
    mtime = _downloaded_keys.get(key)
    try:
        return mtime is not None and local.stat().st_mtime == mtime
    except OSError:
        return False  # removed since: not skipped


def _unchanged_downloads(local_dir: Optional[Path] = None) -> set:
    """The downloaded keys whose local copy is unchanged since the download (same mtime): the
    ones a final upload may skip. A downloaded file the task then modified - or removed - is not
    in it."""
    out = set()
    for key in list(_downloaded_keys):  # a SIGTERM sync may run mid-download
        local = _safe_local_path(local_dir or WORKDIR, key)
        if local is not None and _is_unchanged_download(key, local):
            out.add(key)
    return out


def s3_sync_down(prefix: str, local_dir: Path) -> int:
    """Download S3 prefix to local dir. Returns file count. Skips folder-marker keys and unsafe
    keys (see ``_download_target``)."""
    s3 = _s3_client()
    paginator = s3.get_paginator("list_objects_v2")
    count = 0
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            local = _download_target(local_dir, key)
            if local is None:
                continue
            local.parent.mkdir(parents=True, exist_ok=True)
            s3.download_file(BUCKET, key, str(local))
            _note_download(key, local, obj.get("ETag", ""))
            count += 1
    return count


BACKGROUND_LOCK_WAIT_S = (
    5.0  # the background sync retries every pass: it does not wait long
)
_unlocked_alerted: list = []  # once per process


def _upload_file(
    s3, f: Path, key: str, dest: str, wait_s: Optional[float] = None
) -> bool:
    """Upload one file; False when it was not (a shared record unchanged since this task
    downloaded it, or one that could not be merged and was quarantined). A shared entity
    record (a person, unit, place, equipment or bibliography record, or a directory's index) goes through ``shared_record_upload``: one writer at a time,
    and another task's change to it is merged, never overwritten (D27). Everything else is a plain
    upload. Raises ``RecordLockTimeout`` (alerted) when another writer held the record's lock for
    ``wait_s`` (default ``record_lock.WAIT_SECONDS``)."""
    from src.utils import shared_record_upload as sru

    if dest != key or not sru.is_shared_record(key):
        s3.upload_file(str(f), BUCKET, dest)
        _synced_etag.pop(key, None)
        return True
    if not os.environ.get("CACHE_TABLE"):
        if not _unlocked_alerted:
            _unlocked_alerted.append(1)
            observe_error(
                "record_lock",
                "no_table",
                note="CACHE_TABLE is not set, so shared records are uploaded without the record "
                "lock and another task's change to one can be overwritten. Set CACHE_TABLE (the "
                "task definition does)",
            )
        s3.upload_file(str(f), BUCKET, dest)
        _synced_etag.pop(key, None)
        return True
    if _is_unchanged_download(key, f):
        return False
    outcome = sru.upload_record(
        s3, BUCKET, _cache_table(), f, key, _synced_etag, _base_root(), wait_s
    )
    if outcome == "quarantined":
        # the stored copy was kept and this task's copy is held (alerted by the upload): it is
        # NOT uploaded, so it is neither counted nor logged as uploaded
        observe_warn_counted(
            "sync",
            "record_quarantined",
            key=("record_quarantined",),
            note="a shared record could not be merged with the stored copy, so this task's copy "
            "is held under the quarantine prefix and not uploaded; resolve the held copy as the "
            "record_lock alert describes",
            record=key,
        )
        return False
    return True


def _sync_candidates(local_dir: Path, prefix: str, exclude: list):
    """(file, S3 key) of every file under ``local_dir`` an upload may send: not a symlink (a link
    could point at any file on the task), not a temp file or lock sidecar (``is_local_artifact``),
    not excluded - an exclude pattern matches the file NAME (substring) or a path segment (so
    "files" excludes the files/ subdir). The ONE walk for the final and the background sync.
    """
    for f in local_dir.rglob("*"):
        if not f.is_file() or f.is_symlink() or is_local_artifact(f):
            continue
        rel = str(f.relative_to(local_dir))
        if any(pat in f.name or pat in rel.split("/") for pat in exclude):
            continue
        yield f, f"{prefix}/{rel}"


def _mtime(f: Path) -> Optional[float]:
    """The file's mtime, or None once it is gone (merged away between the walk and the read)."""
    try:
        return f.stat().st_mtime
    except FileNotFoundError:
        return None


def s3_sync_up(
    local_dir: Path,
    prefix: str,
    exclude_patterns: "list | None" = None,
    skip_keys: "set | None" = None,
) -> tuple:
    """Upload local dir to S3 prefix. Returns (file_count, uploaded_keys). A binary goes to the AV
    staging area (``av_scan.staged_key``): it is counted, but not in ``uploaded_keys`` (the next
    phase's manifest) - it reaches its own key only after a clean ClamAV scan."""
    from src.ingestion.av_scan import staged_key

    s3 = _s3_client()
    exclude = exclude_patterns or []
    skip = skip_keys or set()
    count = staged = 0
    uploaded = []
    lock_failed: list = []
    for f, key in _sync_candidates(local_dir, prefix, exclude):
        if key in skip:
            continue
        dest = staged_key(key)
        try:
            if not _upload_file(s3, f, key, dest):
                continue
        except RecordLockTimeout:
            lock_failed.append(key)  # alerted by the lock; the other records still go
            continue
        count += 1
        if dest == key:
            uploaded.append(key)
        else:
            staged += 1
    if staged:
        observe(
            "av",
            "staged_for_scan",
            status="ok",
            prefix=prefix,
            count=staged,
            dest="unscanned/",
        )
    if lock_failed:
        raise RecordLockTimeout(
            f"{len(lock_failed)} shared record(s) not uploaded: {', '.join(lock_failed[:3])}"
        )
    return count, uploaded


class BackgroundSync:
    """Periodically sync output and cache dirs to S3. Includes watchdog."""

    # Max time with no uploads before self-terminating (4 hours)
    WATCHDOG_TIMEOUT = int(os.environ.get("WATCHDOG_TIMEOUT", "14400"))

    def __init__(self, interval: int = 120):
        self._interval = interval
        self._stop = threading.Event()
        self._thread = None
        self._uploaded_mtimes: dict = {}  # key → mtime of last upload
        self._last_activity_time = time.time()
        # Shared forward-progress clock exposed by the in-container /status API (the
        # authoritative "ongoing task?" signal the nat_teardown Lambda polls). Marked on
        # every real upload below — true progress, not mere liveness.
        from ecs_modules.container_status import ProgressState

        self.progress = ProgressState()

    def start(self):
        """Start the background sync thread + the in-container status API."""
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        logger.info("Background S3 sync started (every %ds)", self._interval)
        try:
            from ecs_modules.container_status import start_status_server

            start_status_server(self.progress)
        except Exception as e:  # noqa: BLE001 - status API is best-effort
            logger.warning("Status API not started: %s", e)

    def stop(self):
        """Stop the background sync thread, after one last pass: the changes since the last tick
        (up to the interval) are uploaded, never left behind."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=30)
            try:
                self._upload_changed()
            except (
                Exception
            ) as e:  # noqa: BLE001 - the final sync still runs after this
                logger.warning("Background sync: final flush failed: %s", e)

    def _run(self):
        while not self._stop.wait(self._interval):
            self._sync()

    # background passes in a row with failed uploads before the operator is told (10 min)
    S3_ALERT_AFTER_PASSES = 5

    def _sync(self):
        try:
            _heartbeat_nat_lease()  # M3: keep NAT lease alive while task runs
            _refresh_lock(_current_phase_script)  # a long run must not outlive its lock
            self._upload_changed()
            if self._s3_failing_passes and (
                self._s3_failing_passes * self._interval < self.WATCHDOG_TIMEOUT
            ):
                # S3 is the reason nothing uploaded: the task is not stuck - do not kill it as
                # a stall (the work stays on disk and is uploaded when S3 answers). Bounded: an
                # S3 failure as long as the watchdog window lets the watchdog act as before.
                return
            # Watchdog: self-terminate if no activity for too long
            idle = time.time() - self._last_activity_time
            if idle > self.WATCHDOG_TIMEOUT:
                logger.error(
                    "WATCHDOG: No activity for %.0f minutes — task appears stuck. Terminating.",
                    idle / 60,
                )
                self._stop.set()
                try:
                    _notify_failure(_current_phase_script, -1, av_line=False)
                except (
                    Exception
                ) as e:  # noqa: BLE001 - the SIGTERM below alerts instead
                    # escalate=False: the alert channel is what failed; the SIGTERM handler
                    # below sends the stop alert instead
                    observe_error(
                        "watchdog",
                        "notify_failed",
                        err=type(e).__name__,
                        note="the stop alert is sent by the SIGTERM handler instead",
                        escalate=False,
                    )
                # _notify_failure marks the stop alerted when it was delivered, so the SIGTERM
                # below alerts only if that notice failed
                _mark_watchdog_stop()  # the stall counts as an attempt (not an outside stop)
                os.kill(os.getpid(), signal.SIGTERM)
        except Exception as e:
            logger.warning("Background sync error: %s", e)

    _s3_failing_passes = 0

    def _upload_changed(self) -> None:
        """Upload the output/ and artifacts/ files changed since the last pass. A file that fails
        to upload does not stop the pass (task 1.2f); it is retried next pass."""
        failed = 0
        for name, prefix in [("output", "output"), ("artifacts", "artifacts")]:
            d = WORKDIR / name
            if d.exists():
                n, f = self._sync_changed(d, prefix)
                failed += f
                if n:
                    self._last_activity_time = time.time()
                    self.progress.mark()
                    logger.info("Background sync: uploaded %d %s files", n, name)
        self._note_s3_pass(failed)

    def _note_s3_pass(self, failed: int) -> None:
        """Count passes with failed uploads; tell the operator once S3 has failed for
        S3_ALERT_AFTER_PASSES passes in a row (the work is only on the task's disk meanwhile).
        """
        if not failed:
            if self._s3_failing_passes >= self.S3_ALERT_AFTER_PASSES:
                observe(
                    "s3",
                    "sync_recovered",
                    status="ok",
                    note="background uploads resumed",
                )
            self._s3_failing_passes = 0
            from src.utils import service_outage

            service_outage.ok("s3")
            return
        self._s3_failing_passes += 1
        if self._s3_failing_passes == self.S3_ALERT_AFTER_PASSES:
            observe_error(
                "s3",
                "sync_failing",
                note=(
                    f"Background S3 uploads have failed for {self._s3_failing_passes} passes "
                    f"({self._s3_failing_passes * self._interval // 60} min): this task's work "
                    "since then is only on its disk and is lost if the task stops. Check S3 "
                    "health and the task role's s3:PutObject on the data bucket"
                ),
                failed_files=failed,
                book=os.environ.get("BOOK_NAME", ""),
            )

    def _changed_since_sync(self, key: str, mtime: float, now: float) -> bool:
        """Whether a file is due: changed since its download and its last upload, and not
        modified in the last 2 s (it may still be mid-write)."""
        if (
            _downloaded_keys.get(key) == mtime
            or self._uploaded_mtimes.get(key) == mtime
        ):
            return False
        return now - mtime >= 2

    def _sync_changed(self, local_dir: Path, prefix: str) -> tuple:
        """Upload only files modified since last sync. Returns (uploaded, failed). A binary goes to
        the AV staging area (``av_scan.staged_key``)."""
        from src.ingestion.av_scan import staged_key

        s3 = _s3_client()
        exclude = [
            "-parsed.json"
        ]  # Keep parsed excluded (triggers Phase 2 via S3 notification)
        count = failed = 0
        now = time.time()
        for f, key in _sync_candidates(local_dir, prefix, exclude):
            mtime = _mtime(f)
            if mtime is None or not self._changed_since_sync(key, mtime, now):
                continue  # removed since the walk (merged away), or not due
            try:
                # a binary goes to the AV staging area, never straight to its key
                if not _upload_file(
                    s3, f, key, staged_key(key), BACKGROUND_LOCK_WAIT_S
                ):
                    continue
            except FileNotFoundError:
                continue  # removed between the scan and the upload (merged away): not S3
            except RecordLockTimeout:
                continue  # another task holds the record: alerted by the lock, retried next pass
            except Exception as e:  # noqa: BLE001 - retried next pass; counted
                from src.utils import service_outage

                service_outage.failed("s3", "background_upload", type(e).__name__)
                failed += 1
                continue
            self._uploaded_mtimes[key] = mtime
            # a record removed later is deleted from S3 too
            _synced_at[key] = time.time()
            count += 1
        return count, failed


def _load_secrets():
    """Fetch GROK_API_KEY and the optional NARA / Safe Browsing / NOAA keys from Secrets Manager
    if not already set."""
    sm = None
    if not os.environ.get("GROK_API_KEY"):
        secret_id = os.environ.get("SECRETS_ID", "")
        if secret_id:
            try:
                sm = boto3.client("secretsmanager", region_name=REGION)
                resp = sm.get_secret_value(SecretId=secret_id)
                os.environ["GROK_API_KEY"] = resp["SecretString"]
                logger.info("Loaded API key from Secrets Manager")
            except Exception as e:
                logger.error("Failed to load secret %s: %s", secret_id, e)
    # Optional API keys, each a plain-string secret ``<env>-wwii-pipeline/<name>`` -> an env var.
    # NARA_API_KEY: config.py maps it to api.nara_api_key (Phase-3 bibliography resolver; a miss
    # must not block Grok or the run). SAFE_BROWSING_API_KEY: link_safety (off without it).
    # NOAA_API_KEY: config.py maps it to api.noaa_api_token (observed weather, D25).
    sm = _load_optional_secret(
        sm, "NARA_API_KEY", "NARA_SECRET_ID", "nara-api-key", _alert_nara_key_missing
    )
    sm = _load_optional_secret(
        sm,
        "SAFE_BROWSING_API_KEY",
        "SAFE_BROWSING_SECRET_ID",
        "safe-browsing-api-key",
        lambda secret, e: logger.info(
            "Safe Browsing API key not loaded (%s): %s", secret, type(e).__name__
        ),
    )
    sm = _load_optional_secret(
        sm, "NOAA_API_KEY", "NOAA_SECRET_ID", "noaa-api-key", _warn_noaa_key_missing
    )
    # xAI Management API key: reads the live credit balance (task 1.1c), Grok phases only. It
    # can buy credit and manage keys, so it is held in grok_balance, NOT os.environ: no phase
    # subprocess inherits it. Its absence is alerted by _preflight_balance_check (which stops
    # the phase), not here.
    from src.utils import grok_balance

    if _uses_grok(_current_phase_script) and not os.environ.get(
        grok_balance.MANAGEMENT_KEY_ENV
    ):
        env = os.environ.get("ENV_NAME", "dev")
        mgmt_secret = os.environ.get(
            "XAI_MANAGEMENT_SECRET_ID", f"{env}-wwii-pipeline/xai-management-key"
        )
        try:
            sm = sm or boto3.client("secretsmanager", region_name=REGION)
            resp = sm.get_secret_value(SecretId=mgmt_secret)
            grok_balance.set_management_key(resp["SecretString"])
            logger.info("Loaded xAI management key from Secrets Manager")
        except (
            Exception
        ) as e:  # noqa: BLE001 - reported (and stopped on) by the preflight
            logger.warning(
                "xAI management key not loaded (%s): %s", mgmt_secret, type(e).__name__
            )


def _load_optional_secret(sm, env_var: str, id_env: str, name: str, on_missing):
    """Load ``env_var`` from the secret ``<env>-wwii-pipeline/<name>`` (override the id with
    ``id_env``) unless it is already set; ``on_missing(secret_id, error)`` says what a miss means.
    Returns the Secrets Manager client once one was made (so the next key reuses it). Never
    raises: an optional key must not block the run."""
    if os.environ.get(env_var):
        return sm
    env = os.environ.get("ENV_NAME", "dev")
    secret_id = os.environ.get(id_env, f"{env}-wwii-pipeline/{name}")
    try:
        sm = sm or boto3.client("secretsmanager", region_name=REGION)
        resp = sm.get_secret_value(SecretId=secret_id)
        os.environ[env_var] = resp["SecretString"].strip()
        logger.info("Loaded %s from Secrets Manager", env_var)
    except Exception as e:  # noqa: BLE001 - optional; on_missing says what that means
        on_missing(secret_id, e)
    return sm


def _warn_noaa_key_missing(secret_id: str, error: Exception) -> None:
    """D25: without the NOAA key the observed-weather step does not run (Phase 3 only; the other
    phases do not use it)."""
    if "phase3" not in _current_phase_script:
        return
    observe_warn(
        "noaa",
        "key_unavailable",
        note=(
            f"The NOAA API key ({secret_id}) did not load, so this Phase 3 run skips observed "
            "weather (NOAA; a --people-only run does not use it). Create the secret (a plain string: "
            "the key) or fix the task role's "
            "secretsmanager:GetSecretValue, then re-run Phase 3"
        ),
        secret=secret_id,
        error=type(error).__name__,
    )


def _alert_nara_key_missing(secret_id: str, error: Exception) -> None:
    """D8b (task 1.2f): without the NARA key Phase 3 leaves every archive-path citation
    unresolved for the next run (never "not found online") - say so, once, so the key is fixed
    before the next run. Other phases do not use NARA: a warning only."""
    if "phase3" not in _current_phase_script:
        logger.warning(
            "NARA API key not loaded (%s): %s", secret_id, type(error).__name__
        )
        return
    observe_error(
        "nara",
        "key_unavailable",
        note=(
            f"The NARA API key ({secret_id}) did not load, so this Phase 3 run leaves NARA "
            "citations unresolved (retried next run, never marked not found). Check the secret "
            "and the task role's secretsmanager:GetSecretValue, then re-run Phase 3"
        ),
        secret=secret_id,
        error=type(error).__name__,
        book=os.environ.get("BOOK_NAME", ""),
    )


def _setup_symlinks():
    """Symlink workdir paths into /app so scripts find them."""
    app_dir = Path("/app")
    symlinks = {
        "contentrepository": WORKDIR / "content",
        "output": WORKDIR / "output",
        "cache": WORKDIR / "cache",
        "review": WORKDIR / "review",
        "logs": WORKDIR / "logs",
    }
    for name, target in symlinks.items():
        link = app_dir / name
        target.mkdir(parents=True, exist_ok=True)
        if link.is_symlink():
            link.unlink()
        elif link.is_dir():
            import shutil

            shutil.rmtree(link)
        elif link.exists():
            link.unlink()
        link.symlink_to(target)


def _patch_config():
    """Enable AWS mode in config.yaml so scripts use DynamoDB cache. Entity JSON is
    S3-authoritative (DynamoDB deprecated for JSON storage; Dynamo kept only for
    queue/coordination): filesystem backend -> output/*.json synced to S3."""
    from src.utils.config import enable_aws_mode

    enable_aws_mode(
        REGION,
        bucket=BUCKET,
        cache_table=os.environ.get("CACHE_TABLE", ""),
        config_path=Path("/app/config.yaml"),
    )
    logger.info("Patched config.yaml: aws.enabled=true, s3_bucket=%s", BUCKET)


def _get_openserp_alb_dns() -> str:
    """Find the OpenSERP task private IP. Returns empty string if not found."""
    try:
        env = os.environ.get("ENV_NAME", "dev")
        cluster = f"{env}-wwii-pipeline"
        ecs = boto3.client("ecs", region_name=REGION)
        tasks = ecs.list_tasks(
            cluster=cluster, serviceName=f"{env}-wwii-openserp", desiredStatus="RUNNING"
        )
        task_arns = tasks.get("taskArns", [])
        if not task_arns:
            _warn_openserp_ip(
                "no_running_task",
                "ECS lists no RUNNING OpenSERP task yet. If this persists, check the service's "
                "events and stopped tasks in the ECS console",
            )
            return ""
        resp = ecs.describe_tasks(cluster=cluster, tasks=task_arns[:1])
        for task in resp.get("tasks", []):
            for attachment in task.get("attachments", []):
                for detail in attachment.get("details", []):
                    if detail.get("name") == "privateIPv4Address":
                        return detail["value"]
        _warn_openserp_ip(
            "no_private_ip",
            "the OpenSERP task has no privateIPv4Address attachment (no network interface "
            "yet, or the task is stopping). Check the task in the ECS console",
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - reported below, the caller treats "" as not up
        _warn_openserp_ip(
            "discovery_failed",
            "ECS list_tasks/describe_tasks failed. Check the task role's ecs:ListTasks and "
            "ecs:DescribeTasks permissions and ECS availability",
            error=type(e).__name__,
        )
    return ""


def _warn_openserp_ip(reason: str, note: str, **fields: Any) -> None:
    """One counted, actionable line per IP-discovery failure reason (the start loop polls)."""
    observe_warn_counted(
        "openserp", "ip_discovery", key=(reason,), note=note, reason=reason, **fields
    )


def _clear_title_cache_if_reprocess(phase_script: str) -> None:
    """Idempotent re-run hygiene: when a REPROCESS of this title is requested,
    clear ONLY this title's per-title event cache (cache/api/books/{TITLE}/events/).

    The per-title Grok event cache is content-hash keyed and persists across runs;
    a stale/corrupt entry under a title otherwise re-fails every re-run with no
    auto-remediation (the cross-title failure root cause). This clears exactly the
    running title's cache — never global, never another title. Reprocess intent =
    processing.force_reprocess true, OR processing.reprocess_types non-empty, OR
    REPROCESS_TITLE env == BOOK_NAME.
    """
    if not any(n in phase_script for n in ("phase2", "phase3", "ocr_crosscheck")):
        return
    book = os.environ.get("BOOK_NAME", "").strip()
    if not book:
        return
    try:
        if not _reprocess_requested(book):
            return
        _clear_title_events_cache(book)
    except Exception as e:  # noqa: BLE001 - never block the run
        observe_warn(
            "cache",
            "title_clear_skipped",
            book=book,
            err=type(e).__name__,
            note=(
                "the reprocess re-uses this title's cached event answers; delete "
                f"{_CACHE_BOOKS_DIR}/{book}/events by hand if a stale answer keeps failing"
            ),
        )


def _reprocess_requested(book: str) -> bool:
    """processing.force_reprocess, processing.reprocess_types, or REPROCESS_TITLE == book."""
    import yaml as _yaml

    cfg = _yaml.safe_load(_CONFIG_PATH.read_text()) or {}
    proc = cfg.get("processing", {}) or {}
    return (
        bool(proc.get("force_reprocess", False))
        or bool(proc.get("reprocess_types"))
        or os.environ.get("REPROCESS_TITLE", "").strip() == book
    )


def _clear_title_events_cache(book: str) -> None:
    """Remove the book's per-title event cache; never anything outside the books cache root
    (defense-in-depth even if a malformed title slipped past the slug checks)."""
    import shutil

    cache_dir = _CACHE_BOOKS_DIR / book / "events"
    base = _CACHE_BOOKS_DIR.resolve()
    resolved = cache_dir.resolve()
    if not (resolved == base or base in resolved.parents):
        logger.error("Refusing per-title cache clear outside base: %s", resolved)
        return
    if cache_dir.exists():
        shutil.rmtree(cache_dir, ignore_errors=True)
        logger.info("Reprocess: cleared per-title event cache for %r", book)


def _scope_args(phase_script: str, args: list) -> list:
    """Append --book <BOOK_NAME> to the PHASE 2 subprocess so EXTRACTION is scoped
    to the same title the inputs were downloaded for (and phase2's scope guard
    engages). Without it, download-scope (BOOK_NAME env) and extraction-scope
    (--book) are decoupled and a title run can process whatever is on disk.

    PHASE 2 ONLY: phase3_enrich_data.py has no --book arg (it already scopes via
    the BOOK_NAME env + its S3 download), so appending --book there would crash
    argparse. No-op for phase0/1/3, when BOOK_NAME is unset, or when --book is
    already present.
    """
    book = os.environ.get("BOOK_NAME", "").strip()
    if not book:
        return args
    if "phase2" not in phase_script:
        return args
    if "--book" in args:
        return args
    scoped = args + ["--book", book]
    # Authorize a declared large-volume run: if EXPECTED_COUNT is set (from the trigger payload),
    # pass it to Phase 2 so the unoverridable run-scope guard is satisfied by an explicit matching
    # declaration (expected == actual). Omitted -> the <=50 ceiling still applies (fail-loud).
    exp = os.environ.get("EXPECTED_COUNT", "").strip()
    if exp.isdigit() and "--expected-count" not in args:
        scoped += ["--expected-count", exp]
    return scoped


EGRESS_PROBES = (
    "https://checkip.amazonaws.com",
    "https://www.cloudflare.com/cdn-cgi/trace",
)


def _egress_ok(rounds: int = 3) -> bool:
    """True if the public internet is reachable: either probe answers, in any of ``rounds``
    tries 5 s apart (two unrelated hosts, so one site's outage is not taken for ours).
    """
    import requests as _req

    for n in range(rounds):
        if any(_probe_answers(_req, url) for url in EGRESS_PROBES):
            return True
        if n + 1 < rounds:
            time.sleep(5)
    return False


def _probe_answers(requests_mod: Any, url: str) -> bool:
    """One egress probe: True if ``url`` answered (below 500). Unreachable is False - the caller
    tries the next probe and reports when all fail."""
    try:
        return requests_mod.get(url, timeout=5, allow_redirects=False).status_code < 500
    except Exception:  # noqa: BLE001 - unreachable is the answer being probed for
        return False


def _ensure_nat_if_needed(phase_script: str) -> None:
    """Bring the NAT gateway up for any phase that needs the public internet.

    NAT is required by BOTH Phase 2 (Grokipedia/Wikipedia + the Grok API — there
    is no VPC endpoint for those) AND Phase 3 (geocoding/NOAA/NARA/OpenSERP).
    Only Phase 0/1 (local parse) need no internet. This is DECOUPLED from OpenSERP:
    OpenSERP (the browser service) is Phase-3 only, but NAT must be up earlier so
    Phase 2's Grok/Wiki lookups can reach the internet.
    """
    if not _needs_internet(phase_script):
        return
    stem = Path(phase_script).stem
    # An import needs the internet only for its title-page metadata request, which is fail-safe:
    # one try, and on failure the import goes on (the metadata-gap marker records what is missing).
    optional = _is_import(phase_script)
    if optional and not _import_asks_grok(phase_script):
        return  # the request is switched off: the import needs no internet at all
    # READINESS CONTRACT: Phase 2/3 need public egress (Grok/Wiki/geocode). Invoke
    # the nat-manager and WAIT until it reports status=ready (NAT available + ACTIVE
    # route + endpoints). nat-manager itself blocks on route-active, but a cold NAT
    # can exceed one Lambda's budget, so retry here until ready or a generous
    # deadline. The long-lived ECS task can afford this wait (unlike the old 240s
    # trigger Lambda that fail-closed/livelocked). Phase 3 self-heals this way too:
    # if NAT was torn down during the human dedup wait, this brings it back up.
    max_attempts = (
        1 if optional else int(os.environ.get("NAT_READY_MAX_ATTEMPTS", "6"))
    )  # ~6 x ~2min
    state = {"request": {"action": "create"}, "failed_over": False}
    for attempt in range(1, max_attempts + 1):
        where = f"{stem} (attempt {attempt}/{max_attempts})"
        if _nat_attempt(state, where, optional):
            logger.info("NAT ready for %s", where)
            return
        if attempt < max_attempts:
            time.sleep(10)
    if optional:
        observe_warn(
            "nat",
            "unavailable",
            phase=stem,
            note="going on without internet (the title-page metadata request will be skipped)",
        )
        return
    _nat_never_ready(phase_script, stem, max_attempts)


def _needs_internet(phase_script: str) -> bool:
    """Whether a phase needs NAT: Phase 2/3, the OCR cross-check (fetches the validation URL) and
    the import tasks (their optional title-page metadata request asks Grok)."""
    return any(
        name in phase_script
        for name in (
            "phase2",
            "phase3",
            "ocr_crosscheck",
            "phase0_convert",
            "phase0_video",
        )
    )


def _nat_attempt(state: dict, where: str, optional: bool) -> bool:
    """One nat-manager call; True when NAT is ready AND (for a required phase) the internet
    answers. ``state`` carries the next request (create, or one failover to the other AZ when NAT
    says ready but nothing is reachable, task 1.2c) across attempts. Never raises."""
    try:
        payload = _invoke_nat_manager(state["request"])
    except Exception as e:  # noqa: BLE001 - retried by the caller
        logger.error("NAT create invoke FAILED for %s: %s", where, e)
        return False
    if payload is None:  # a FunctionError, already said
        return False
    status = payload.get("status")
    if payload.get("failover") or state["request"]["action"] == "create":
        state["request"] = {
            "action": "create"
        }  # acted on (or none asked): back to create
    if status == "ready" and (optional or _egress_ok()):
        return True
    if status == "ready" and not state["failed_over"]:
        state["failed_over"] = True
        state["request"] = {"action": "failover", "nat_id": payload.get("nat", "")}
        observe_error(
            "nat",
            "no_egress",
            phase=where,
            nat=payload.get("nat", ""),
            note="NAT reported ready but the internet is unreachable; asking nat-manager to "
            "fail over to the other AZ. If it repeats, check the NAT instances and route "
            "tables (nat-manager logs)",
        )
        return False
    logger.warning(
        "NAT NOT READY for %s (status=%s, missing=%s) — retrying",
        where,
        status,
        payload.get("missing"),
    )
    return False


def _invoke_nat_manager(request: dict) -> Optional[dict]:
    """The nat-manager Lambda's answer to ``request`` ({} when it is not JSON), or None when the
    Lambda itself failed (FunctionError, said by the helper). Raises on an invoke error. The
    client is ``nat_lease.nat_manager_client`` (read timeout above the callee's, no retries).
    """
    from src.utils import nat_lease

    return nat_lease.invoke_nat_manager(
        request, env_name=os.environ.get("ENV_NAME", "dev")
    )


def _nat_never_ready(phase_script: str, stem: str, max_attempts: int) -> NoReturn:
    """Retries exhausted for a phase that needs the internet: fail LOUD (proceeding guarantees a
    mass egress failure), free the lock, exit 1."""
    logger.error(
        "NAT NEVER became ready for %s after %d attempts — egress will fail; "
        "aborting the phase so it can be retried cleanly.",
        stem,
        max_attempts,
    )
    _alert_phase_stopped(
        "nat_not_ready",
        f"NAT never became ready after {max_attempts} attempts, so the phase stopped before any "
        "work. Check the nat-manager Lambda logs. "
        + _queue_followup(
            "connectivity", f"NAT not ready after {max_attempts} attempts"
        ),
        attempts=max_attempts,
    )
    # with no NAT this task has no route to SNS (no SNS VPC endpoint), so the alert above is most
    # likely not delivered: it is left on the task's stop marker, and the trigger Lambda relays
    # it when ECS reports the stop (trigger_handler._alert_unreported_stop)
    # Release the phase lock the trigger holds BEFORE exiting so a sibling can
    # relaunch immediately instead of waiting out the stale-lock grace window
    # (~5 min) or the 2h lock TTL. Queued work (pending#*) is untouched and the
    # reconcile/poll backstop re-drives it. Best-effort — never mask the exit.
    try:
        _remove_lock(_current_phase_script or phase_script)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to release lock before NAT-abort exit: %s", e)
    sys.exit(1)


def _start_openserp_if_needed(phase_script: str) -> None:
    """Scale OpenSERP service to 1 and discover its IP — PHASE 3 ONLY.

    OpenSERP (live web-search browser service) is a Phase-3-only dependency.
    NAT is handled separately by _ensure_nat_if_needed (phase2+phase3), so this
    function no longer manages NAT — it only brings up the OpenSERP service. Not started when
    web search is off (``_openserp_switched_off``: use_openserp false, absent or unreadable).
    """
    if "phase3" not in phase_script:
        return
    if _openserp_switched_off():
        # task 1.4: the operator switched web search off - do not pay for the service (Fargate
        # + NAT time); the non-search steps run without it
        observe(
            "openserp",
            "not_started",
            status="ok",
            reason="use_openserp_off",
            note="supplemental_material.use_openserp is false",
        )
        return
    try:
        env = os.environ.get("ENV_NAME", "dev")
        cluster = f"{env}-wwii-pipeline"
        service = f"{env}-wwii-openserp"
        ecs = boto3.client("ecs", region_name=REGION)
        resp = ecs.describe_services(cluster=cluster, services=[service])
        svc = resp.get("services", [{}])[0]
        if svc.get("runningCount", 0) > 0:
            # Already running (possibly another task's): never redeploy it. Discover the IP and
            # probe it; a running task that has no IP or does not answer is a failure, not a
            # silent return that leaves a stale openserp_url in config.
            failure = _wait_openserp_ready(tries=OPENSERP_START_TRIES)
            if failure:
                _alert_openserp_down(
                    f"the service reports a running task but it is not usable ({failure}); "
                    "check the task's logs and security group (port 7001), or stop the task "
                    "so ECS replaces it"
                )
            return

        if svc.get("desiredCount", 0) == 0:
            # NAT/VPC endpoints are already ensured by _ensure_nat_if_needed
            # (called earlier in run_phase for phase2+phase3); just scale up.
            ecs.update_service(cluster=cluster, service=service, desiredCount=1)
            logger.info("Started OpenSERP service (scaling from 0 to 1)")
        elif svc.get("pendingCount", 0) > 0:
            # another task's start is in flight: forcing a new deployment would kill the task
            # that is about to serve both runs. Wait for it instead.
            logger.info("OpenSERP task is starting (pending); waiting, not redeploying")
        else:
            # desired=1 with nothing running or pending: genuinely stuck - force a deployment
            ecs.update_service(
                cluster=cluster,
                service=service,
                desiredCount=1,
                forceNewDeployment=True,
            )
            observe(
                "openserp",
                "forced_deployment",
                status="ok",
                note="desired=1 with no running or pending task, so a new deployment was forced",
            )

        failure = _wait_openserp_ready(tries=OPENSERP_START_TRIES)
        if failure:
            _alert_openserp_down(
                f"it did not become usable in 12 minutes ({failure}); check the ECS service "
                "events and the task logs"
            )
    except Exception as e:
        _alert_openserp_down(
            f"starting it raised {type(e).__name__}; check the task role's "
            "ecs:DescribeServices/UpdateService permissions"
        )


# 12 minutes for BOTH paths: a task another run is still booting reports running before it
# answers, and a ready task answers on the first probe
OPENSERP_START_TRIES = 72


def _wait_openserp_ready(tries: int) -> str:
    """Poll (10 s apart) until the OpenSERP task has an IP AND answers on :7001, then patch
    config's openserp_url. Returns "" when ready, else why not ("no task IP" / "no answer on
    port 7001")."""
    import requests as _req

    failure = "no task IP"
    for n in range(tries):
        ip = _get_openserp_alb_dns()
        if ip and not _is_private_ip(ip):
            failure = "task address is not a private IP"
        elif ip:
            if _probe_answers(_req, f"http://{ip}:7001/"):
                _patch_openserp_url(ip)
                logger.info("OpenSERP ready at %s:7001", ip)
                return ""
            failure = "no answer on port 7001"
        if n + 1 < tries:
            time.sleep(10)
    return failure


def _alert_openserp_down(reason: str) -> None:
    """OpenSERP could not be started for this Phase 3 run. Owner decision D8c (task 1.2f): stop
    the whole phase before any work, stamp nothing, alert; the book is deferred (connectivity)
    and resumes when OpenSERP is back. Skipped when the operator switched OpenSERP off
    (supplemental_material.use_openserp: false) - then there is nothing to wait for."""
    if _openserp_switched_off():
        observe(
            "openserp",
            "not_started",
            status="ok",
            reason=reason,
            note="use_openserp is off",
        )
        return
    _alert_phase_stopped(
        "openserp_unavailable",
        (
            f"OpenSERP did not start ({reason}), so Phase 3 stopped before any work. Check the "
            f"ECS service {os.environ.get('ENV_NAME', 'dev')}-wwii-openserp. "
            + _queue_followup("connectivity", f"OpenSERP did not start: {reason}")
        ),
        reason=reason,
    )
    _exit_before_work()


def _exit_before_work() -> None:
    """A preflight stopped the phase before any work (already alerted and queued): free the lock
    at once (owner decision D10) and this task's NAT demand, then exit 1."""
    _remove_lock(_current_phase_script)
    _release_nat_lease()  # nothing will run: drop this task's NAT demand
    sys.exit(1)


def _is_import(phase_script: str) -> bool:
    """A Phase 0 import task (document or video), whose only internet use is the title-page
    metadata request to Grok."""
    return "phase0_convert" in phase_script or "phase0_video" in phase_script


def _import_asks_grok(phase_script: str) -> bool:
    """True if this import will make its title-page metadata request (ingestion.book_metadata)."""
    if not _is_import(phase_script):
        return False
    from src.ingestion import book_metadata

    return book_metadata.enabled()


def _uses_grok(phase_script: str) -> bool:
    """Phases that spend Grok credit and have the internet to read the balance: Phase 2/3, and a
    Phase 0 import whose title-page request is on (owner 2026-11-18: halt it under the floor too,
    better to deal with low credit earlier)."""
    return (
        "phase2" in phase_script
        or "phase3" in phase_script
        or _import_asks_grok(phase_script)
    )


def _preflight_balance_check(phase_script: str) -> None:
    """Task 1.1c (owner 2026-11-18): read the LIVE xAI credit balance before any Grok spend.
    Under the floor ($25): stop, alert, defer ``funding`` (resumes on its own after a top-up).
    Unreadable: stop, do not guess (``config`` is held for the operator; ``connectivity``
    resumes on its own). Other phases: nothing."""
    global _balance_checked
    if not _uses_grok(phase_script) or _balance_checked:
        return  # (a batch run_phase hands on to run_submit_only: one check per task)
    from src.utils import grok_balance

    if not grok_balance.check_enabled(_config_or_empty()):
        observe(
            "grok",
            "balance_check",
            status="ok",
            enabled="false",
            note=(
                "api.grok.balance_check is off: this deployment does not gate runs "
                "on the xAI credit balance"
            ),
        )
        return
    floor, warn_at, _ = grok_balance.thresholds(_config_or_empty())
    try:
        usd = grok_balance.balance_usd()
    except grok_balance.BalanceUnreadable as e:
        fix = (
            "Check the xAI management key (Secrets Manager "
            f"{os.environ.get('ENV_NAME', 'dev')}-wwii-pipeline/xai-management-key, billing "
            "read) and the Grok key"
            if e.cause == "config"
            else "Check xAI status (status.x.ai) and this task's network path"
        )
        _alert_phase_stopped(
            "grok_balance_unreadable",
            f"The xAI credit balance could not be read ({e.reason}), so the phase stopped "
            f"before any Grok spend (it never guesses). {fix}. "
            + _queue_followup(e.cause, f"xAI balance unreadable: {e.reason}"),
            reason=e.reason,
        )
        _exit_before_work()
        return
    if usd < floor:
        _alert_phase_stopped(
            "grok_credits_low",
            f"xAI prepaid credit is ${usd:.2f}, under the ${floor:.2f} floor, so the phase "
            "stopped before any Grok spend. Top up at https://console.x.ai (Billing). "
            + _queue_followup("funding", f"xAI credit ${usd:.2f} under ${floor:.2f}"),
            balance_usd=f"{usd:.2f}",
            floor_usd=f"{floor:.2f}",
        )
        _exit_before_work()
        return
    _balance_checked = True
    _balance_start["usd"] = (
        usd  # the completion notice's Grok spend is the fall from it
    )
    observe(
        "grok",
        "balance",
        status="ok",
        usd=round(usd, 2),
        floor=round(floor, 2),
        warn_at=round(warn_at, 2),
    )


def _funds_stop_file() -> Path:
    """The file this phase run's balance monitor writes to stop its Grok work under the floor
    (``grok_models.FUNDS_STOP_ENV``): in the task's own temp dir, and a new name for every phase
    run, so a monitor of an earlier phase in the same task can never stop a later one.
    """
    import tempfile
    import uuid

    path = Path(tempfile.gettempdir()) / f"wwii-grok-funds-stop-{uuid.uuid4().hex}"
    path.unlink(missing_ok=True)
    return path


def _heartbeat_for(
    phase_script: str,
) -> Optional[Callable[[Optional[float]], Any]]:
    """The run-health heartbeat's ``tick`` for a Phase 3 run (None for other phases): a "still
    running" notice when the run is long or costly (``phase3.heartbeat_*``), see
    ``phase3_heartbeat``."""
    if "phase3" not in phase_script:
        return None
    from src.utils import phase3_heartbeat

    return phase3_heartbeat.Heartbeat(
        _config_or_empty(),
        _TASK_START_TS,
        _balance_start.get("usd"),
        progress_path=_PHASE_PROGRESS,
    ).tick


def _run_child_watched(phase_script: str, cmd: list, env: dict) -> Any:
    """Run the phase child with the xAI balance watched (``_start_balance_monitor``) and its
    funds-stop file named in its environment: every launch that spends - a run, a submit-only
    run, a retrieve re-run (TODO: the last two had no monitor or no stop file) - stops at the
    floor the same way."""
    from src.utils import grok_models

    funds_stop = _funds_stop_file()
    env[grok_models.FUNDS_STOP_ENV] = str(funds_stop)
    monitor = _start_balance_monitor(phase_script, funds_stop)
    try:
        return _run_child(cmd, env=env)
    finally:
        if monitor is not None:
            monitor.stop()


def _start_balance_monitor(phase_script: str, stop_file: Optional[Path] = None):
    """During a Grok phase, read the xAI balance every ``balance_check_minutes``: a warning every
    hour while it is at or under ``credit_warn_usd`` ($50), and under ``credit_floor_usd`` ($25)
    the phase's Grok work stops (``stop_file``) and the book is deferred (funding), as at the start
    (owner 2026-12-10). Returns the monitor (``stop()`` it), or None for other phases.
    """
    from src.utils import grok_balance

    if not _uses_grok(phase_script) or not grok_balance.check_enabled(
        _config_or_empty()
    ):
        return None
    floor, warn_at, minutes = grok_balance.thresholds(_config_or_empty())
    task = os.environ.get("ECS_TASK_ID", "") or "local"
    book = os.environ.get("BOOK_NAME", "")

    def alert(usd: float) -> None:
        observe_alert(
            "grok",
            "credits_low",
            note=(
                f"xAI prepaid credit is ${usd:.2f} (warning at ${warn_at:.2f}). At "
                f"${floor:.2f} this phase stops its Grok work and the book is deferred (funding) "
                "until a top-up. Top up now at https://console.x.ai (Billing)"
            ),
            dedup_key=f"{task}.{grok_balance.hour_bucket()}",
            balance_usd=f"{usd:.2f}",
            book=book,
        )

    def floor_reached(usd: float) -> None:
        detail = f"the xAI balance ${usd:.2f} is under the ${floor:.2f} floor (read during the run)"
        if stop_file is None:
            raise RuntimeError("no funds-stop file for this phase")
        tmp = stop_file.with_suffix(".tmp")
        tmp.write_text(detail, encoding="utf-8")
        tmp.replace(stop_file)  # whole or absent: the phase never reads half a file
        # alerted now (escalated): the phase may be minutes from its next Grok call, where it
        # stops and its FAILED notice for the funding exit follows
        observe(
            "grok",
            "floor_reached",
            status="error",
            usd=round(usd, 2),
            floor=round(floor, 2),
            book=book,
            note="the phase stops its Grok work now and the book is deferred (funding); top up "
            "at https://console.x.ai (Billing) and it resumes on its own",
        )

    def unreadable(reason: str) -> None:
        observe_warn_counted(
            "grok",
            "balance_unreadable",
            key=(task,),
            every=4,
            note=(
                "The xAI credit balance could not be read mid-run, so the low-credit warning and "
                "the floor stop cannot act; the run goes on (no credit still stops it, HTTP 402). "
                "Check the xai-management-key secret and status.x.ai"
            ),
            reason=reason,
        )

    monitor = grok_balance.LowBalanceMonitor(
        warn_at,
        minutes,
        alert,
        unreadable,
        floor_usd=floor,
        floor_reached=floor_reached,
        on_read=_heartbeat_for(phase_script),
    )
    monitor.start()
    return monitor


def _openserp_switched_off() -> bool:
    """True if config.yaml says supplemental_material.use_openserp: false."""
    sm = _config_or_empty().get("supplemental_material") or {}
    # the same default as phase3_enrich_data: absent / unreadable = off
    return sm.get("use_openserp", False) is not True


def _is_private_ip(ip: str) -> bool:
    """True if ``ip`` parses as a private address (the OpenSERP task's VPC address). Anything
    else - a public address, a hostname, garbage - is never probed or written to the config.
    """
    import ipaddress

    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return False


def _patch_openserp_url(ip: str) -> None:
    """Patch config.yaml with OpenSERP task IP (private addresses only)."""
    import yaml

    if not _is_private_ip(ip):
        raise ValueError(f"OpenSERP address {ip!r} is not a private IP; not patched")

    config_path = Path("/app/config.yaml")
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    # only the address: the operator's use_openserp is never overridden (task 1.4; it used to be
    # forced true here, so `use_openserp: false` had no effect once the service started)
    config.setdefault("external_maps", {})["openserp_url"] = f"http://{ip}:7001"
    # temp file + replace: a SIGTERM mid-write must not leave the config truncated
    tmp = config_path.with_name(config_path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        yaml.dump(config, f, default_flow_style=False)
    os.replace(tmp, config_path)


def _stop_on_preflight_refusal(resp: Any) -> None:
    """xAI refused the preflight probe for funds (402, or 403 naming credit) or the key (401):
    stop before any work, alerted with what to do."""
    if resp.status_code == 402 or (
        resp.status_code == 403 and "credit" in resp.text.lower()
    ):
        logger.error("PREFLIGHT FAILED: Grok API credits depleted. Aborting.")
        _alert_phase_stopped(
            "grok_credits_depleted",
            "xAI reports no API credits (HTTP %d), so the phase stopped before any work. "
            "Top up the xAI account. " % resp.status_code
            + _queue_followup("funding", "xAI reports no credits at preflight"),
        )
        _exit_before_work()
    if resp.status_code == 401:
        logger.error("PREFLIGHT FAILED: Invalid API key. Aborting.")
        _alert_phase_stopped(
            "grok_key_invalid",
            "xAI rejected the API key (HTTP 401), so the phase stopped before any work. "
            "Fix the Secrets Manager secret named by SECRETS_ID. "
            + _queue_followup("config", "xAI rejected the API key (HTTP 401)"),
        )
        _exit_before_work()


def _preflight_credit_check() -> None:
    """Verify Grok API credits are available by making a minimal request."""
    api_key = os.environ.get("GROK_API_KEY", "")
    if not api_key:
        return
    from src.utils import grok_models as _grok_models

    try:
        from src.grok_client import one_shot_chat  # the credit gate holds the probe too

        resp = one_shot_chat(
            api_key,
            _grok_models.default_model(),
            [{"role": "user", "content": "hi"}],
            max_tokens=1,
            what="the start-up credit probe",
            timeout=15,
        )
        _stop_on_preflight_refusal(resp)
        resp.raise_for_status()
        logger.info("Preflight OK: Grok API credits available")
        # every configured model is served AS ITSELF (a retired one is redirected silently);
        # the probe above already asked the default
        default = _grok_models.default_model()
        _grok_models.check_served(default, resp.json(), "preflight")
        _grok_models.preflight(
            api_key, _grok_models.configured_models(), probed={default}
        )
    except (_grok_models.GrokUnreachable, _grok_models.GrokFundsExhausted) as e:
        # derived from GrokModelUnavailable: caught first so an outage is not a "model gone"
        cause = (
            "funding"
            if isinstance(e, _grok_models.GrokFundsExhausted)
            else "connectivity"
        )
        _alert_phase_stopped(
            f"grok_{cause}",
            f"Grok stopped the preflight ({type(e).__name__}). "
            + _queue_followup(cause, f"preflight: {type(e).__name__}"),
        )
        _exit_before_work()
    except _grok_models.GrokModelUnavailable:
        logger.error(
            "PREFLIGHT FAILED: a configured Grok model is unavailable. Aborting."
        )
        # the model alert (OBSERV grok.model_unavailable) says how to fix config.yaml; this one
        # says the book is now held and how to resume it, or it would sit unnoticed
        _alert_phase_stopped(
            "grok_model_unavailable",
            "A configured Grok model is unavailable (see grok.model_unavailable); stopped "
            "before any work. "
            + _queue_followup("config", "a configured Grok model is unavailable"),
        )
        _exit_before_work()
    except SystemExit:
        raise
    except Exception as e:
        observe(
            "preflight",
            "unverified",
            status="warn",
            error=e,
            note=(
                "Grok credits/models not verified at start; proceeding (every answer"
                " is still model-checked). Check xAI status / the API key if this "
                "repeats."
            ),
        )


def _preflight_schema_upgrade() -> None:
    """Hold the phase while the stored data still needs a breaking schema step this code has
    (owner 2026-11-25, D2-Q2: "nothing is run until that upgrade is accomplished"; D2-5). One S3
    read, and none at all while the code has no breaking step. Fails closed: when the upgrade
    record cannot be read, the phase does not run on data it may not be able to use. The deploy
    check (scripts/schema_upgrade.py check) normally stops such code before it is deployed; this
    is the backstop. Phase 3 books are held on their queue row (cause ``schema_upgrade``) and
    resumed by the release script; other phases are re-triggered after it."""
    from src.schemas import upgrade_state, version_steps

    if not version_steps.breaking_steps():
        return
    try:
        from src.utils.storage import S3Storage

        due = upgrade_state.pending(upgrade_state.read_state(S3Storage(BUCKET)))
        why = upgrade_state.describe(due)
    except (
        Exception
    ) as e:  # noqa: BLE001 - unknown state: fail closed (said in the alert)
        due, why = [
            ("?", "?", "?")
        ], f"the upgrade record is unreadable ({type(e).__name__})"
    if not due:
        return
    _alert_phase_stopped(
        "schema_upgrade_pending",
        f"The stored data still needs breaking schema step(s) of this code ({why}), so the phase "
        f"stopped before any work. Run `{upgrade_state.UPGRADE_COMMAND}` (a dry run), then add "
        "--apply (it also releases books held while the record was unreadable). "
        + _queue_followup("schema_upgrade", f"breaking schema step(s) due: {why}"),
    )
    _exit_before_work()


def _preflight_runtime_tables() -> None:
    """Omission check: the lookup-table loaders fall back to "empty" silently, so a table missing
    from the image is only visible here (2026-11-06: config/ and data/ were absent from the image
    for weeks with no signal). Emits OBSERV runtime.table_unusable status=error per bad table.
    Non-blocking."""
    from src.utils.runtime_tables import check_runtime_tables

    try:
        check_runtime_tables(Path("/app"))
    except Exception as e:  # noqa: BLE001 - a preflight must never stop the phase
        logger.warning("Runtime-table preflight failed (proceeding anyway): %s", e)


def _preflight_notification_subscriptions() -> None:
    """Non-blocking: warn if notification/alarm SNS topics have no confirmed subscription.

    Catches the silent-gap class where an email subscription was never confirmed
    (SNS purges unconfirmed subs after 3 days) so alarms/notifications go
    nowhere. This never aborts the run — it only logs a WARNING so the pipeline
    keeps working while making the misconfiguration visible in logs.
    """
    region = REGION
    account = os.environ.get("AWS_ACCOUNT_ID", "")
    env = os.environ.get("ENV_NAME", "dev")
    # The topics that are supposed to reach a human operator.
    topic_arns = [
        os.environ.get("NOTIFICATION_TOPIC_ARN", ""),
        f"arn:aws:sns:{region}:{account}:{env}-wwii-alarms" if account else "",
    ]
    try:
        sns = boto3.client("sns", region_name=region)
    except Exception as e:  # pragma: no cover - client init rarely fails
        logger.warning("SNS subscription preflight skipped (client init): %s", e)
        return

    for arn in topic_arns:
        if arn:
            _warn_if_no_confirmed_subs(sns, arn)


def _warn_if_no_confirmed_subs(sns, topic_arn: str) -> None:
    """Emit a canonical OBSERV anomaly (never raise) if a topic has no confirmed subscription.

    Uses observe() (not a bare logger.warning) so a no-subscriber topic is a greppable
    `OBSERV notify.no_subscriber` anomaly that reaches the alerting path, not just a log line a
    human has to notice. Non-blocking — the pipeline continues regardless."""

    short = topic_arn.rsplit(":", 1)[-1]
    try:
        subs = sns.list_subscriptions_by_topic(TopicArn=topic_arn).get(
            "Subscriptions", []
        )
    except Exception as e:
        # Topic missing / no permission — surface but never block.
        observe(
            "notify",
            "preflight_check_failed",
            status="warn",
            topic=short,
            reason=type(e).__name__,
            note="could not list SNS subscriptions for the notification topic",
        )
        return
    confirmed = any(
        s.get("SubscriptionArn", "") not in ("", "PendingConfirmation", "Deleted")
        for s in subs
    )
    if confirmed:
        observe("notify", "subscriber_ok", status="ok", topic=short)
        return
    pending = sum(
        1 for s in subs if s.get("SubscriptionArn", "") == "PendingConfirmation"
    )
    detail = f"{pending}_pending_confirmation" if pending else "none"
    # status=warn (not error) so it escalates to Slack ONCE per window without being treated as a
    # data-affecting failure — a missing operator subscription is a config gap, not corruption.
    observe(
        "notify",
        "no_subscriber",
        status="warn",
        topic=short,
        subscriptions=detail,
        note=(
            "SNS topic has NO confirmed subscription — notifications/alarms will NOT be "
            "delivered until one is confirmed (set aws.notification_email / confirm the sub). "
            "Non-blocking; pipeline continues"
        ),
    )


def _topic_has_confirmed_sub(sns, topic_arn: str) -> bool:
    """True iff ``topic_arn`` has at least one CONFIRMED subscription (so a publish will actually
    reach an endpoint). Fail-safe: returns True on any lookup error so we never spuriously claim a
    notification was undelivered when we simply couldn't check."""
    try:
        subs = sns.list_subscriptions_by_topic(TopicArn=topic_arn).get(
            "Subscriptions", []
        )
        return any(
            s.get("SubscriptionArn", "") not in ("", "PendingConfirmation", "Deleted")
            for s in subs
        )
    except Exception:  # noqa: BLE001 - can't check -> don't claim undelivered
        return True


def _start_item_attempts_run(phase_name: str) -> None:
    """Failures of held-item kinds (src/utils/item_attempts) count once per run. A run = one
    book's phase work on one UTC day, so a submit task and its retrieve rounds share it (inherited
    by the phase child through the environment)."""
    os.environ[item_attempts.RUN_ID_ENV] = item_attempts.run_id_for(
        phase_name, os.environ.get("BOOK_NAME", "")
    )
    item_attempts.reset_run_state()


def _download_inputs_or_hold(phase_script: str) -> None:
    """``_download_inputs``; a stored record that cannot be read (RecordCorrupt) holds the book
    exactly as a phase that exits EXIT_DATA_CORRUPT: no attempt is wasted on retries (a retry
    cannot fix it) and the operator is told once. Never returns on corruption."""
    from src.utils import stop_cause

    try:
        _download_inputs(phase_script)
    except stop_cause.RecordCorrupt as e:
        _hold_corrupt_inputs(phase_script, e)


def _hold_corrupt_inputs(phase_script: str, error: BaseException) -> NoReturn:
    """Hold the book for corrupt stored input (the parent task's twin of a child's exit 83):
    queue it as held ("failure" = manual resume), count the attempt only if that fails, send ONE
    failure notice naming the record, free the lock and the NAT demand, exit 83."""
    global _current_resume_batch
    from src.utils import stop_cause

    _current_resume_batch = (
        ""  # nothing is running: a SIGTERM must not re-queue a batch
    )
    cause = stop_cause.cause_for_exit(stop_cause.EXIT_DATA_CORRUPT) or "failure"
    path = getattr(error, "path", "") or type(error).__name__
    try:
        # the one alert: _notify_failure (a log-only observe line, not a second error alert)
        next_step = _queue_followup(
            cause, f"data corruption: stored record {path} could not be read"
        )
        _attempt_counts()  # no-op when the deferral gave the attempt back
        _notify_failure(
            phase_script,
            stop_cause.EXIT_DATA_CORRUPT,
            f"DATA CORRUPTION: stored record {str(path)[:200]} could not be read, so the "
            f"book is held (a retry cannot fix it). Repair or delete that record. {next_step}",
        )
    finally:
        _remove_lock(phase_script)
        _release_nat_lease()
    sys.exit(stop_cause.EXIT_DATA_CORRUPT)


def _prepare_task(phase_script: str) -> None:
    """Everything a phase run needs before its process starts - ONE sequence for run_phase and
    run_submit_only: the work dir, NAT (+ VPC endpoints) up FIRST (``_load_secrets`` needs the
    Secrets Manager endpoint and the credit check reaches api.x.ai over NAT; phase0/1 are a
    no-op), the version line, secrets, the preflights, config, OpenSERP, symlinks, the inputs
    and (Phase 3) the schema stamps."""
    phase_name = Path(phase_script).stem
    _adopt_lock(
        phase_script
    )  # the trigger's lock for this launch: refreshed, freed exactly
    WORKDIR.mkdir(parents=True, exist_ok=True)
    _start_item_attempts_run(phase_name)
    # structured logging context (entrypoint + BackgroundSync threads)
    os.environ["PIPELINE_PHASE"] = phase_name
    _ensure_nat_if_needed(phase_script)
    _clear_title_cache_if_reprocess(phase_script)
    # Version provenance: the git SHA this image was built from (baked by CI as ENV GIT_SHA) in
    # the first log line of every phase, so a stale deploy is obvious (XChannel-8 E2E finding).
    logger.info(
        "OBSERV pipeline.version sha=%s phase=%s",
        os.environ.get("GIT_SHA", "unknown"),
        phase_name,
    )
    logger.info("[step] %s: loading secrets", phase_name)
    _load_secrets()
    logger.info("[step] %s: preflight schema upgrade check", phase_name)
    _preflight_schema_upgrade()
    logger.info("[step] %s: preflight credit check", phase_name)
    _preflight_balance_check(phase_script)
    _preflight_credit_check()
    _preflight_notification_subscriptions()
    _preflight_runtime_tables()
    _patch_config()
    _start_openserp_if_needed(phase_script)
    if "phase1" in phase_script:
        _prepare_phase1()
    _setup_symlinks()
    logger.info("[step] %s: downloading inputs from S3", phase_name)
    _download_inputs_or_hold(phase_script)
    if "phase3" in phase_script:
        _stamp_schema_versions()


def _use_batch_or_hold(phase_script: str, phase_name: str) -> bool:
    """``_should_use_batch_mode``; an unreadable config holds the book (no return)."""
    try:
        return _should_use_batch_mode(phase_script)
    except BatchConfigUnreadable as e:
        _hold_unreadable_batch_config(phase_script, phase_name, e)


def _resolve_batch_args_or_hold(phase_script, extra_args, phase_name, sync):
    """``_resolve_ecs_batch_args``; an unreadable config stops the sync and holds the book."""
    try:
        return _resolve_ecs_batch_args(phase_script, extra_args, phase_name, sync)
    except BatchConfigUnreadable as e:
        sync.stop()
        _hold_unreadable_batch_config(phase_script, phase_name, e)


def run_phase(phase_script: str, extra_args: list) -> None:
    """Run a pipeline phase script with incremental S3 sync."""
    global _current_phase_script
    _current_phase_script = phase_script
    # count this Phase 3 attempt before anything can fail (queue row = the retry; cap = no loop)
    if not _claim_enrich_attempt():
        _remove_lock(phase_script)  # free the lock the trigger took for this launch
        sys.exit(0)  # deliberately not run: alerted, nothing to retry
    _acquire_nat_lease()  # M3: register NAT demand for the life of this task
    phase_name = Path(phase_script).stem
    if not os.environ.get("BOOK_NAME"):
        os.environ["BOOK_NAME"] = ""
    _prepare_task(phase_script)

    # Delegate to submit-only if batch mode enabled for this phase (the task is prepared)
    if _use_batch_or_hold(phase_script, phase_name):
        run_submit_only(phase_script, extra_args, prepared=True)
        return

    sync = BackgroundSync(SYNC_INTERVAL)
    if "phase2" in phase_script or "phase3" in phase_script:
        sync.start()

    # Defect guard (St. Vith 2026-09-27): in AWS/ECS a --batch run normally goes submit-only so the
    # batch is enqueued for the poller. An EXPLICIT disable (config/env) instead strips --batch and
    # runs synchronous. Returns (handled, extra_args): handled -> it already ran submit-only.
    handled, extra_args = _resolve_batch_args_or_hold(
        phase_script, extra_args, phase_name, sync
    )
    if handled:
        return

    env = os.environ.copy()
    env["PIPELINE_PHASE"] = phase_name
    cmd = [sys.executable, phase_script] + _scope_args(phase_script, extra_args)
    logger.info("[step] %s: running extraction", phase_name)
    logger.info(
        "Phase started: %s",
        phase_name,
        extra={"extra_fields": {"event": "phase_start", "phase": phase_name}},
    )
    import time as _time

    _phase_start = _time.monotonic()
    _av_snapshot()
    result = _run_child_watched(phase_script, cmd, env)
    _phase_duration = _time.monotonic() - _phase_start

    sync.stop()

    if result.returncode != 0:
        _fail_run(phase_script, phase_name, result.returncode, _phase_duration)

    logger.info(
        "Phase complete: %s (%.0fs)",
        phase_name,
        _phase_duration,
        extra={
            "extra_fields": {
                "event": "phase_complete",
                "phase": phase_name,
                "duration_s": round(_phase_duration),
            }
        },
    )

    if "phase1" in phase_script:
        _clear_manifest()

    logger.info("[step] %s: final S3 sync", phase_name)
    _final_sync(phase_script)
    _post_process(phase_script)
    _reset_spot_ladder()  # finished: this book's next launch starts small on Spot again
    _release_nat_lease()  # M3: task done — drop NAT demand


def _fail_run(
    phase_script: str, phase_name: str, returncode: int, duration: float = 0.0
) -> NoReturn:
    """A phase run ended with a non-zero code: log it, defer or count the failure, notify, sync
    what was saved, free the lock and the NAT lease, exit with the code. One path for a run that
    failed in ``run_phase`` and for a batch run (Phase 3 rounds) settled in this task.
    """
    logger.error(
        "Phase failed: %s (code %d, %.0fs)",
        phase_name,
        returncode,
        duration,
        extra={
            "extra_fields": {
                "event": "phase_failed",
                "phase": phase_name,
                "returncode": returncode,
                "duration_s": round(duration),
            }
        },
    )
    try:
        next_step = _defer_on_stop_cause(returncode)
        # a real failure (not deferred): the attempt counts even if a SIGTERM follows
        _attempt_counts()
        _notify_failure(phase_script, returncode, next_step)
        _final_sync_failed_phase(phase_script)
        _audit_failed_phase2(phase_script, returncode)
        _audit_failed_phase3(phase_script, returncode)
    finally:
        # every phase, Phase 3 too (owner decision D10, task 1.3), even if a step above
        # raised: the book is still queued (src/utils/pending_queue) and the reconcile's
        # retry needs the lock free
        _remove_lock(phase_script)
        _release_nat_lease()  # M3: task exiting — drop NAT demand
    sys.exit(returncode)


def _prepare_phase1() -> None:
    """Phase 1 pre-processing: clear own lock. (The dedup review status is reset by the trigger
    when it launches Phase 1: this task's role may not write it.)"""
    _remove_lock(_current_phase_script)


def _env_batch_override(phase_key: str) -> "Optional[bool]":
    """Per-phase batch override from env (BATCH_PHASE2 / BATCH_PHASE3), or None if unset.

    A NO-REBUILD testing escape hatch: config.yaml is baked into the image at build time
    (Dockerfile COPY config.yaml), so flipping batch.<phase> there needs a rebuild. An env var
    can be set per-task (task-def / trigger) without rebuilding. Truthy: 1/true/yes/on. Falsy:
    0/false/no/off. An unset or UNPARSEABLE value returns None (caller falls back to config —
    i.e. today's behavior is unchanged when the env var is absent).
    """
    if not phase_key:
        return None
    raw = os.environ.get(f"BATCH_{phase_key.upper()}")
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    observe_warn(
        "batch",
        "env_unparseable",
        env=f"BATCH_{phase_key.upper()}",
        value=raw[:40],
        note=f"BATCH_{phase_key.upper()} is not true/false, so it was ignored and config.yaml "
        "decides the batch mode. Fix the value in the task definition / trigger env "
        "(1/true/yes/on or 0/false/no/off) and redeploy",
    )
    return None


def _resolve_ecs_batch_args(phase_script, extra_args, phase_name, sync):
    """St. Vith guard. In ECS, a --batch run normally force-submits (poller enqueue). An EXPLICIT
    disable strips --batch and runs synchronous. Returns (handled, extra_args): handled=True means
    submit-only already ran and the caller must return.
    """
    _in_ecs = bool(
        os.environ.get("ECS_TASK_ID") or os.environ.get("ECS_CONTAINER_METADATA_URI_V4")
    )
    if not (_in_ecs and "--batch" in extra_args):
        return False, extra_args
    if _batch_explicitly_disabled(phase_script):
        logger.info(
            "Batch EXPLICITLY disabled for %s — stripping --batch, running synchronous "
            "in-process (no batch submitted)",
            phase_name,
        )
        return False, [a for a in extra_args if a != "--batch"]
    observe_warn(
        "batch",
        "routing_overridden",
        phase=phase_name,
        book=os.environ.get("BOOK_NAME", ""),
        note="--batch was requested but batch-mode routing said no, so the run was forced to "
        "submit-only (the poller gets the batch; St. Vith 2026-09-27). Set batch."
        f"{'phase2' if 'phase2' in phase_script else 'phase3'} in config.yaml (or BATCH_"
        "PHASE2/BATCH_PHASE3) to match what is wanted",
    )
    sync.stop()
    run_submit_only(phase_script, extra_args, prepared=True)
    return True, extra_args


class BatchConfigUnreadable(Exception):
    """/app/config.yaml (batch.*) could not be read, so whether this run is batch is unknown.
    Running the paid step in-process would skip the poller enqueue (St. Vith 2026-09-27) and
    spend without the batch discount, so the run is held instead (``_hold_unreadable_batch_config``).
    """


def _hold_unreadable_batch_config(
    phase_script: str, phase_name: str, error: BaseException
) -> NoReturn:
    """Fail closed: say what to fix, then end the run as a config stop (EXIT_CONFIG: the book is
    held for the operator, not counted as a failure that retries into the same error).
    """
    from src.utils import stop_cause

    observe_error(
        "batch",
        "config_unreadable",
        phase=phase_name,
        book=os.environ.get("BOOK_NAME", ""),
        error=type(error.__cause__ or error).__name__,
        note="/app/config.yaml could not be read, so whether this run is a batch is unknown; "
        "the paid step was NOT run in-process and the book is held. Fix the image's config.yaml "
        "(or set BATCH_PHASE2/BATCH_PHASE3), redeploy, then run "
        "`scripts/resume_book.py <book>`",
    )
    _fail_run(phase_script, phase_name, stop_cause.EXIT_CONFIG)


def _batch_explicitly_disabled(phase_script: str) -> bool:
    """True iff batch is EXPLICITLY turned off for this phase (env override falsy, or config
    batch.<phase> present and falsy). Distinct from a config-READ failure — which must still
    fail-safe to submit-only (St. Vith poller-orphan guard). Used so an INTENTIONAL disable runs
    synchronous in-process instead of being force-submitted as a batch. A read error RAISES
    BatchConfigUnreadable (unknown is not "enabled": guessing could run a no-batch book in batch
    mode); the caller holds the book.
    """
    import yaml

    phase_key = (
        "phase2"
        if "phase2" in phase_script
        else "phase3" if "phase3" in phase_script else ""
    )
    if not phase_key:
        return False
    override = _env_batch_override(phase_key)
    if override is not None:
        return override is False
    try:
        with open("/app/config.yaml", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        batch_cfg = (cfg or {}).get("batch") or {}  # null = not configured
        # Explicit key present AND falsy == intentional disable. Absent key != explicit.
        return phase_key in batch_cfg and not batch_cfg.get(phase_key)
    except Exception as e:  # noqa: BLE001 - unknown: the caller holds the book
        raise BatchConfigUnreadable(e) from e


def _should_use_batch_mode(phase_script: str) -> bool:
    """Check if batch mode is enabled for this phase.

    Precedence: a per-phase env override (BATCH_PHASE2 / BATCH_PHASE3) WINS over config — a
    no-rebuild testing switch (config.yaml is build-baked). When the env var is absent, behavior is
    EXACTLY the config-driven path below (back-compat).

    Returning False here routes the run through the IN-PROCESS extractor path,
    which does NOT enqueue a batch_job# record for the poller (only the
    submit-only path does). A silently-swallowed error therefore used to send a
    batch run down the non-enqueueing path — orphaning the batch from the poller
    (St. Vith 2026-09-27). So a config-read failure now RAISES BatchConfigUnreadable: the caller
    holds the book instead of running the paid step in-process on a guess.
    """
    import yaml

    phase_key = (
        "phase2"
        if "phase2" in phase_script
        else "phase3" if "phase3" in phase_script else ""
    )

    if not phase_key:
        return False  # a phase without a batch mode needs no config
    override = _env_batch_override(phase_key)
    if override is not None:
        logger.info(
            "Batch mode %s for %s via env BATCH_%s override (config.yaml ignored)",
            "ENABLED" if override else "DISABLED",
            phase_key,
            phase_key.upper(),
        )
        return override

    try:
        with open("/app/config.yaml", encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        batch_cfg = (cfg or {}).get("batch") or {}  # null = not configured
        if batch_cfg.get(phase_key, False):
            logger.info("Batch mode enabled for %s — using submit-only flow", phase_key)
            return True
        logger.info(
            "Batch mode NOT enabled for %s (batch.%s falsy)", phase_key, phase_key
        )
    except Exception as e:  # noqa: BLE001 - unknown: the caller holds the book
        # Do NOT silently pick the in-process path — that skips batch_job# enqueue.
        raise BatchConfigUnreadable(e) from e
    return False


def _get_book_entity_files(s3, book_name: str) -> list:
    """Get list of entity file S3 keys for a book using the book manifest (fast), else every
    record the entity indexes name; the full bibliography either way (cross-book)."""
    keys = _manifest_keys(book_name)
    if keys:
        return keys
    logger.info(
        "No book manifest for %s, falling back to full index download", book_name
    )
    referenced = _indexed_keys(s3)
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=BUCKET, Prefix="output/bibliography/"
    ):
        for obj in page.get("Contents", []):
            referenced.add(obj["Key"])
    return list(referenced)


def _manifest_keys(book_name: str) -> list:
    """The book manifest's record keys ([] when there is none, or it cannot be read: said)."""
    from src.utils.book_manifest import BookManifest

    try:
        all_files = BookManifest(dynamo_table=_cache_table()).get_all_files(book_name)
    except Exception as e:  # noqa: BLE001 - falls back to the full index download
        observe_warn(
            "phase3",
            "book_manifest_unreadable",
            book=book_name,
            error=type(e).__name__,
            note="The book manifest could not be read, so Phase 3 falls back to the entity "
            "indexes (slower). Check DynamoDB access to the cache table",
        )
        return []
    keys = [
        f"output/{entity_type}/{fn}"
        for entity_type, filenames in (all_files or {}).items()
        for fn in filenames
    ]
    if keys:
        logger.info("Book manifest: %d files for %s", len(keys), book_name)
    return keys


def _indexed_keys(s3) -> set:
    """Every record key the manifested entities' indexes name (an unreadable index is said)."""
    from src.utils.book_manifest import MANIFESTED_ENTITY_TYPES

    referenced: set = set()
    for subdir in MANIFESTED_ENTITY_TYPES:
        index_key = f"output/{subdir}/index.json"
        _download_s3_file(s3, index_key, optional=True)
        index_path = WORKDIR / index_key
        if not index_path.exists():
            continue
        try:
            index = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            # continuing would hide this entity's records from Phase 3, which would then
            # recreate them: stop the run (RecordCorrupt -> held for the operator)
            observe_error(
                "phase3",
                "index_unreadable",
                entity=subdir,
                error=type(e).__name__,
                note="An entity index could not be read, so this book-scoped Phase 3 stopped "
                "(it would not see that entity's records and would recreate them). Rebuild "
                "the index (re-run the Phase 2 dedup step for the book), then re-run Phase 3",
            )
            from src.utils.stop_cause import RecordCorrupt

            raise RecordCorrupt(index_key, type(e).__name__) from e
        referenced.update(
            f"output/{subdir}/{fn}"
            for fn in (index or {}).values()
            if isinstance(fn, str)
        )
    return referenced


def _download_inputs(phase_script: str) -> None:
    """Download the appropriate inputs from S3 for this phase."""
    if "phase0" in phase_script:
        _download_phase0_inputs()
    elif "phase1" in phase_script:
        _download_phase1_inputs()
    elif "phase2" in phase_script:
        n = _download_phase2_inputs()
        logger.info("Downloaded %d files for Phase 2", n)
    elif "phase3" in phase_script:
        _download_phase3_from_s3()


def _download_phase0_inputs() -> None:
    """Download source content for Phase 0 (raw sources incl. OOB markdown).

    Phase 0 normalizes sources under ``contentrepository/`` (OOB Chandra
    markdown in ``*/ocr_output/*.md``, PDFs, etc.), so it needs the same content
    prefix Phase 1 consumes. Reuse the Phase 1 content download.

    P1-C2: a SELF-FETCHING task (phase0_convert / phase0_video) is launched with
    CONVERT_KEY / VIDEO_KEY set and downloads its own single source object inside
    convert_key()/process_video(). It must NOT also run the book-scoped Phase-1
    sync — that sync fails LOUD with sys.exit(1) on an empty/absent book prefix
    (these self-fetching keys live at their raw upload path, not a
    contentrepository/{book}/ prefix), which would crash the task before it ever
    fetched its own input. Short-circuit here so the task proceeds to its own
    fetch.
    """
    if (
        os.environ.get("CONVERT_KEY")
        or os.environ.get("VIDEO_KEY")
        or "ocr_crosscheck" in os.environ.get("PIPELINE_PHASE", "")
    ):
        logger.info(
            "Phase 0 self-fetching task (CONVERT_KEY/VIDEO_KEY set, or the OCR cross-check) — "
            "skipping the book-scoped Phase-1 sync; the task fetches its own source objects."
        )
        return
    _download_phase1_inputs()


def _download_phase1_inputs() -> None:
    """Download content files for Phase 1 (incremental or full)."""
    book_name = os.environ.get("BOOK_NAME", "").strip()
    _snapshot_content_keys()  # BEFORE any S3 listing: see its docstring

    # BOOK-SCOPED run: sync the ENTIRE book prefix from S3, NOT the manifest. The
    # manifest (manifests/pending.json) is written by a read-merge-write in the
    # trigger that LOSES updates when SNS fans a single upload out to several
    # concurrent invocations (each sees a key subset) — so a 3-chapter book can end
    # up with only 1-2 chapters in the manifest, and Phase 1 would parse an
    # INCOMPLETE book. Since the whole book is in S3 under one prefix and we are
    # scoped to it, listing the prefix is the authoritative, race-free source.
    if book_name:
        prefix = f"contentrepository/{book_name}/"
        n = s3_sync_down(prefix, Path("/app"))
        if n == 0:
            alt = _find_book_prefix_case_insensitive(book_name)
            if alt and alt != prefix:
                prefix = alt
                n = s3_sync_down(prefix, Path("/app"))
        if n == 0:
            # Fail LOUD: a book-scoped run that downloaded nothing would parse an
            # EMPTY book and silently "succeed" — the exact incomplete-parse class
            # this fix exists to prevent. Exit non-zero so reconcile/operator notice.
            observe_error(
                "phase1",
                "scoped_download_empty",
                book=book_name,
                prefix=prefix,
                note="A book-scoped Phase 1 found no files under its S3 prefix, so it stopped "
                "instead of parsing an empty book. Check the upload under "
                f"s3://{BUCKET}/{prefix} (and that BOOK_NAME matches its folder), then "
                "re-trigger Phase 1",
            )
            _remove_lock(_current_phase_script)
            _release_nat_lease()
            sys.exit(1)
        logger.info("Downloaded %d content files (book-scoped, prefix=%s)", n, prefix)
        os.environ["_PHASE1_MODE"] = f"Book-scoped full parse: {n} files ({book_name})"
        return

    keys = _read_s3_manifest("contentrepository/")
    if keys:
        n = _download_keys(keys, Path("/app"))
        logger.info("Downloaded %d content files (incremental)", n)
        os.environ["_PHASE1_MODE"] = f"Incremental: {n} new files"
        return

    prefix = "contentrepository/"
    logger.warning("No manifest and no BOOK_NAME — downloading ALL content")
    n = s3_sync_down(prefix, Path("/app"))
    logger.info("Downloaded %d content files (full, prefix=%s)", n, prefix)
    os.environ["_PHASE1_MODE"] = f"Full re-parse: {n} files"


def _find_book_prefix_case_insensitive(book_name: str) -> str:
    """Find S3 prefix with case-insensitive book name match."""
    pages = (
        _s3_client()
        .get_paginator("list_objects_v2")
        .paginate(Bucket=BUCKET, Prefix="contentrepository/", Delimiter="/")
    )  # every page: a single list call saw only the first 1000 books
    for page in pages:
        for cp in page.get("CommonPrefixes", []):
            folder = cp["Prefix"].rstrip("/").split("/")[-1]
            if folder.lower() == book_name.lower() and folder != book_name:
                logger.warning("Book name case mismatch: %s → %s", book_name, folder)
                return f"contentrepository/{folder}/"
    return ""


def _wait_for_reconcile_barrier() -> str:
    """Block until a FRESH Phase-2 dedup/reconcile barrier is present (bibliography fully published)
    or a bounded timeout elapses, and RETURN the outcome ("seen" | "timeout" | "disabled").

    Fail-OPEN: on timeout Phase 3 proceeds anyway (same as pre-barrier behavior) but logs a WARNING
    so the missed drain is observable. Timeout is configurable via RECONCILE_BARRIER_WAIT_SECS
    (default 300s); 0 disables the wait.

    Correctness guards:
    - FRESHNESS: judged by ``_judge_barrier``. When the barrier and the run marker both carry a
      ``run_id`` the match is AUTHORITATIVE (equal => fresh, different => stale, regardless of
      timestamps), because Phase 3 starts AFTER the reconcile published and so a barrier is
      legitimately older than this task. Without run ids (marker write failed / legacy barrier) it
      falls back to the timestamp rule: ``completed_at`` before this task's start is STALE.
      Residual gap: a Phase 3 launched before the reconcile has cleared the old marker+barrier
      sees a consistent OLD pair; the pipeline chain launches Phase 3 only after dedup.
    - CROSS-BOOK (FINDING 1): waits for EITHER this book's barrier OR the ``_all`` full-corpus
      barrier — the full-corpus reconcile unions all books and publishes ``_all``; a per-book
      reconcile publishes the book key. Seeing either (fresh) means the corpus Phase 3 needs is
      published.
    """
    try:
        timeout = int(os.environ.get("RECONCILE_BARRIER_WAIT_SECS", "300"))
    except (TypeError, ValueError):
        timeout = 300
    if timeout <= 0:
        return "disabled"
    # dict.fromkeys: BOOK_NAME unset/empty makes both keys "_all" — poll it once, not twice.
    keys = list(
        dict.fromkeys(
            [_reconcile_barrier_key(), "manifests/reconcile_complete/_all.json"]
        )
    )
    # Only accept barriers published at/after this task started — a few seconds of slack for clock
    # skew. _TASK_START_TS is set at module import (process start = task start).
    min_completed_at = _TASK_START_TS - 30
    s3 = _s3_client()
    deadline = time.time() + timeout
    interval = 5
    waited = 0
    unproven = (
        False  # a complete barrier seen, rejected only for its age (no run id to match)
    )
    while time.time() < deadline:
        for key in keys:
            obj = _get_barrier(s3, key)
            if obj is None:
                continue
            body = _parse_barrier_body(obj)
            fresh, via = _judge_barrier(s3, body, min_completed_at, key)
            if not fresh:
                unproven = unproven or (via == "timestamp" and _has_time(body))
                continue
            completed_at = body["completed_at"]
            observe(
                "reconcile",
                "barrier_seen",
                status="ok",
                key=key,
                waited_s=waited,
                via=via,
                barrier_age_s=round(time.time() - completed_at, 1),
                run_id=str(body.get("run_id"))[:32],
                canonical_count=str(body.get("canonical_count"))[:16],
                ordering="ok",
            )
            return "seen"
        time.sleep(interval)
        waited += interval
    return _alert_barrier_timeout(keys, waited, unproven)


def _get_barrier(s3: Any, key: str) -> Any:
    """The barrier object, or None while it is absent (404) or unreadable; a read ERROR (not a
    404) is counted and said, since a barrier that cannot be read makes Phase 3 wait it out.
    """
    try:
        return s3.get_object(Bucket=BUCKET, Key=key)
    except Exception as e:  # noqa: BLE001 - polled again until the deadline
        if not is_s3_not_found(e):
            observe_warn_counted(
                "reconcile",
                "barrier_read_failed",
                key=(key,),
                error=type(e).__name__,
                note="The reconcile barrier could not be read (not a 404), so Phase 3 keeps "
                "waiting for it. Check S3 read access on the dedup/ prefix",
            )
        return None


def _has_time(body: dict) -> bool:
    at = body.get("completed_at")
    return isinstance(at, (int, float)) and not isinstance(at, bool)


def _alert_barrier_timeout(keys: list, waited: int, unproven: bool) -> str:
    """Phase 3 timed out waiting for a fresh reconcile barrier: alert what to do, and return the
    outcome ("timeout_incomplete" | "timeout")."""
    # Timed out waiting for a fresh reconcile barrier. Distinguish "just slow" from KNOWN-incomplete:
    # if pending batch jobs for THIS book are still queued (e.g. a slow Grok batch offloaded to the
    # batch-poller), the bibliography/late records will DEFINITELY be missing this run — a loud,
    # distinct anomaly (not the soft 'might miss'), and doubly so if the poller is disabled.
    outstanding = _pending_batches_for_book()
    if outstanding:
        observe_error(
            "reconcile",
            "barrier_timeout_incomplete",
            note=(
                "Phase 3 is going on with KNOWN-INCOMPLETE bibliography data: late "
                "bibliography/endnote records from the queued batch will be missed. Re-run Phase 3 "
                "for this book after the batch-poller has drained the queue"
            ),
            keys=",".join(keys),
            waited_s=waited,
            pending_batches=outstanding,
            book=os.environ.get("BOOK_NAME", ""),
        )
        return "timeout_incomplete"
    if unproven:
        # an earlier reconcile finished but carries no run id this task can match (its run
        # marker write failed): a Phase 3 re-run alone would wait and raise this again
        note = (
            "Phase 3 found only a reconcile barrier older than this task whose run id it could "
            "not match, so it cannot prove the bibliography is current, and went on. Re-run the "
            "Phase 2 dedup step for this book (it writes a run id), then Phase 3"
        )
    else:
        note = (
            "Phase 3 did not see the bibliography reconcile finish and is going on; late "
            "bibliography records can be missing. Check the end of the Phase 2 log for the "
            "reconcile (failed, or slower than RECONCILE_BARRIER_WAIT_SECS), fix it and re-run "
            "the Phase 2 dedup step, then Phase 3 (Phase 3 alone waits again)"
        )
    observe_error(
        "reconcile",
        "barrier_unproven" if unproven else "barrier_timeout",
        note=note,
        keys=",".join(keys),
        waited_s=waited,
        book=os.environ.get("BOOK_NAME", ""),
    )
    return "timeout"


def _pending_batches_for_book() -> int:
    """Count pending batch jobs queued for the CURRENT book (BOOK_NAME). A lookup error counts 0
    (the barrier's own timeout alert still goes out) and is said, since it may hide that the data
    is known-incomplete."""
    try:
        from src.utils.job_queue import get_active_jobs

        book = os.environ.get("BOOK_NAME", "")
        return sum(1 for j in get_active_jobs() if not book or j.book == book)
    except Exception as e:  # noqa: BLE001 - the timeout alert follows either way
        observe_warn(
            "reconcile",
            "pending_check_failed",
            error=type(e).__name__,
            note="Could not count this book's queued batches, so the barrier timeout alert "
            "cannot say whether bibliography data is known-incomplete. Check DynamoDB access; "
            "treat the run as possibly incomplete",
        )
        return 0


def _download_phase3_provenance_inputs(_s3, book_name: str) -> None:
    """PROVENANCE (#1 project goal): pull the book's content/ tree (events + source_section records)
    to local so the Phase-3 event_provenance stamp can build the EventID->SourceSectionID index and
    stamp a resolvable SourceSectionID onto every event + sub-event. Without this the stamp globs an
    empty local tree -> `event_provenance.stamp resolved=0 reason=no_source_sections` and extracted
    records cannot be traced to their source paragraph (XChannel-8 2026-10-30). Book token is
    validated (traversal-safe); fail-safe (missing prefix -> 0 files).

    UNSCOPED Phase 3 (empty ``book_name``, whole-corpus mode) pulls the whole ``output/content/``
    tree: the parsed documents there feed the in-document map step, image->person linking and link
    review, which previously were skipped silently because only the book-scoped path fetched them
    (XChannel-8 2026-11-07: maps=0 after a manual unscoped Phase 3)."""
    from src.ingestion.book_slug import is_safe_slug

    if book_name:
        if not is_safe_slug(book_name):
            _alert_phase_stopped(
                "provenance_prefetch_refused",
                "The book name is not a safe slug, so its source sections were NOT downloaded "
                "and its records would get no SourceSectionID provenance: Phase 3 stopped "
                "before any work. Fix BOOK_NAME (the slug rule: src/ingestion/book_slug.py). "
                + _queue_followup("config", f"unsafe book slug {book_name[:80]!r}"),
                book=book_name[:80],
            )
            _exit_before_work()
        prefix = f"output/content/{book_name}/"
    else:
        prefix = "output/content/"
    try:
        n = s3_sync_down(prefix, WORKDIR)
        logger.info(
            "Phase 3 provenance inputs: downloaded %d content/source_section file(s) for %s "
            "(enables SourceSectionID stamping + in-document maps)",
            n,
            book_name or "ALL books",
        )
    except Exception as e:  # noqa: BLE001 - Phase 3 must not run without its sources
        _alert_phase_stopped(
            "provenance_prefetch_failed",
            "The source sections of this run were not downloaded, so its records would get no "
            "SourceSectionID provenance: Phase 3 stopped before any work. Check S3 access to "
            "output/content/. "
            + _queue_followup("connectivity", f"provenance inputs: {type(e).__name__}"),
            book=book_name or "ALL",
            error=type(e).__name__,
        )
        _exit_before_work()


def _download_phase3_from_s3() -> None:
    """Fallback: download entity files from S3 for Phase 3."""
    # Drain/ordering barrier: wait for the Phase-2 dedup/reconcile step to finish PUBLISHING the
    # canonical bibliography before we snapshot it. Without this, Phase 3's download could precede
    # the reconcile upload and miss just-reconciled records (the HIGH#5 late-arrival gap). This is
    # an ordering signal only — S3 remains the authoritative store, not a data queue.
    barrier_status = _wait_for_reconcile_barrier()
    entity_dirs = list(_PHASE23_ENTITY_DIRS)
    s3 = _s3_client()
    book_name = os.environ.get("BOOK_NAME", "")
    total = 0

    if book_name:
        logger.info("Scoped download for book: %s", book_name)
        referenced = _get_book_entity_files(s3, book_name)
        # Shared dirs are not in the per-book manifest: the scoped filter would drop all of them
        # (a single-book run once got no bibliography, then no maps/images: PHASE3_MAP gap 27).
        per_dir: Dict[str, int] = {}
        for subdir in entity_dirs:
            (WORKDIR / "output" / subdir).mkdir(parents=True, exist_ok=True)
            _download_s3_file(s3, f"output/{subdir}/index.json", optional=True)
            if subdir in _PHASE3_CROSS_BOOK_DIRS:
                per_dir[subdir], _ = _download_s3_prefix_skip_existing(
                    s3, f"output/{subdir}/", _PHASE3_DOWNLOAD_EXCLUDE
                )
                continue
            subdir_files = [f for f in referenced if f.startswith(f"output/{subdir}/")]
            for key in subdir_files:
                _download_s3_file(s3, key)
            per_dir[subdir] = len(subdir_files)
        total = sum(per_dir.values())
        logger.info("Downloaded %d entity files (scoped to %s)", total, book_name)
        observe(
            "phase3",
            "scoped_download",
            status="ok",
            book=book_name,
            files=" ".join(f"{d}={n}" for d, n in per_dir.items()),
        )
        _download_pending_map_images(s3)
        _download_map_link_targets(s3)
        _download_phase3_provenance_inputs(s3, book_name)
        _observe_bibliography_download_coverage(s3, barrier_status)
    else:
        for subdir in entity_dirs:
            d, _skipped = _download_s3_prefix_skip_existing(
                s3, f"output/{subdir}/", _PHASE3_DOWNLOAD_EXCLUDE
            )
            total += d
        logger.info("Downloaded %d entity files for Phase 3 (full)", total)
        _download_pending_map_images(s3)
        _download_phase3_provenance_inputs(s3, "")
        _observe_bibliography_download_coverage(s3, barrier_status)


# What a map's interior links to (D23): the WHOLE corpus of these, not this book's share, so a
# place, unit or day another book already has is found and updated, never made again.
_MAP_LINK_DIRS = ("places", "people_groups", "dates")


def _download_map_link_targets(s3) -> int:
    """A book-scoped Phase 3 holds only its own places, units and dates; when a local map still
    needs its interior read (``map_features.needs_features``), download the rest of those three
    directories too (once per map: a read map is not read again). Returns the files downloaded.
    """
    from src.extraction.map_features import needs_features

    due = 0
    for f in sorted((WORKDIR / "output" / "maps").glob("*.json")):
        try:
            due += bool(needs_features(json.loads(f.read_text(encoding="utf-8"))))
        except (OSError, ValueError) as e:
            observe_warn_counted(
                "phase3",
                "map_record_unreadable",
                key=("link_targets",),
                file=f.name,
                error=type(e).__name__,
                note="A map record could not be read, so its interior features may not be read "
                "this run. Repair or delete output/maps/"
                + f.name
                + "; the next run retries",
            )
            continue
    if not due:
        return 0
    got = 0
    for subdir in _MAP_LINK_DIRS:
        n, _ = _download_s3_prefix_skip_existing(
            s3, f"output/{subdir}/", _PHASE3_DOWNLOAD_EXCLUDE
        )
        got += n
    observe(
        "phase3",
        "map_link_targets",
        status="ok",
        maps_due=due,
        downloaded=got,
    )
    return got


def _download_pending_map_images(s3) -> int:
    """Download the image binary of each local Map record that still needs its tier-3 vision check
    (``map_common.needs_vision_image``) or its interior read (``map_features.needs_features``): the
    only existing map binaries Phase 3 reads. Returns the number downloaded. A binary missing from S3 is logged (optional) and the vision check then logs
    ``maps.vision_skipped``, as before."""
    from src.extraction.map_common import needs_vision_image
    from src.extraction.map_features import needs_features

    pending = downloaded = 0
    for f in sorted((WORKDIR / "output" / "maps").glob("*.json")):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            # (the index file is a list/dict that parses; only a corrupt record lands here)
            observe_warn_counted(
                "phase3",
                "map_record_unreadable",
                key=("images",),
                file=f.name,
                error=type(e).__name__,
                note="A map record could not be read, so its image is not fetched for the "
                "vision check. Repair or delete output/maps/"
                + f.name
                + "; the next run retries",
            )
            continue
        lip = rec.get("local_image_path") if isinstance(rec, dict) else None
        if not lip or not (needs_vision_image(rec) or needs_features(rec)):
            continue
        pending += 1
        key = f"output/maps/files/{Path(str(lip)).name}"
        if not (WORKDIR / key).exists():
            _download_s3_file(s3, key, optional=True)
            downloaded += int((WORKDIR / key).exists())
    observe(
        "phase3",
        "map_images_for_vision",
        status="ok",
        pending=pending,
        downloaded=downloaded,
    )
    return downloaded


def _observe_bibliography_download_coverage(
    s3, barrier_status: str = "unknown"
) -> None:
    """Observability guard (both items): cross-check the number of bibliography records in S3
    against what landed locally for Phase 3. A mismatch means the resolver will silently run on
    a partial/empty corpus (the exact 'bib.resolve in=0 while S3 has N files' blind spot a scoped
    download can introduce). Emits an OBSERV line and WARNs loudly on any shortfall. Fail-safe.
    """
    try:
        s3_count = _s3_bibliography_count(s3)
        local_dir = WORKDIR / "output" / "bibliography"
        local_count = (
            len([p for p in local_dir.glob("*.json") if p.name != "index.json"])
            if local_dir.exists()
            else 0
        )
    except Exception as e:  # noqa: BLE001 - observability must never break the download
        observe_warn_counted(
            "phase3",
            "bibliography_coverage_unchecked",
            key=("coverage",),
            error=type(e).__name__,
            note="Could not compare the downloaded bibliography with S3, so a partial download "
            "would not be said. Check S3 list access on output/bibliography/",
        )
        return
    observe(
        "phase3",
        "bib_download",
        status=(
            "ok" if local_count >= s3_count else "warn"
        ),  # the shortfall alert follows
        s3=s3_count,
        local=local_count,
        barrier=barrier_status,
    )
    if local_count < s3_count:
        observe_error(
            "phase3",
            "bib_download_shortfall",
            note=(
                f"SHORTFALL: {local_count} of {s3_count} bibliography records downloaded, so "
                "the resolver runs on a partial set. Fix the cause (field cause), then re-run "
                "Phase 3 for this book"
            ),
            # the cause rides as a field: the note is capped by observe
            cause=_bib_shortfall_cause(barrier_status),
            local=local_count,
            s3=s3_count,
            missing=s3_count - local_count,
            barrier=barrier_status,
            book=os.environ.get("BOOK_NAME", ""),
        )


def _s3_bibliography_count(s3) -> int:
    """The bibliography records (not the index) in S3, across every listing page."""
    count = 0
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=BUCKET, Prefix="output/bibliography/"
    ):
        for obj in page.get("Contents", []):
            name = obj["Key"].rsplit("/", 1)[-1]
            count += name.endswith(".json") and name != "index.json"
    return count


def _bib_shortfall_cause(barrier_status: str) -> str:
    """The likely cause of a bibliography shortfall, from the drain barrier's outcome."""
    if barrier_status in ("timeout", "timeout_incomplete"):
        return (
            "reconcile barrier TIMED OUT: Phase 3 snapshotted before the reconcile "
            "finished; raise RECONCILE_BARRIER_WAIT_SECS or find why it is slow/failed"
        )
    if barrier_status == "seen":
        return (
            "barrier SEEN, so not the drain race: likely a scoped-download filter "
            "dropping cross-book bibliography files"
        )
    return (
        f"barrier {barrier_status}: likely a scoped-download filter dropping "
        "cross-book bibliography files"
    )


# The entity record dirs a book-scoped Phase 2 restores from S3 before it runs. The SCORED ones
# (the yield gate counts them) AND every extractor that de-duplicates against the records on
# local disk: weather (its index.json), logistics and casualties (their record files). Without
# them a fresh container - every batch round's retrieve task is one - sees none and writes each
# statement again (USA-E-XChannel 2026-11-16: 13 duplicate weather records across rounds; 102
# duplicate casualties from a casualty re-run).
REHYDRATED_ENTITY_DIRS = (
    "people",
    "people_groups",
    "dates",
    "places",
    "equipment",
    "weather",
    "logistics",
    "casualties",
)


def _rehydrate_scored_entities() -> int:
    """RESUME CORRECTNESS (XChannel-8 2026-10-29): on a resume that leaves existing data in place, a
    FRESH task container has an empty local disk, but Phase-2 extraction + the yield gate both read
    LOCAL files. The default input download pulls entity INDEX files only and SKIPS a parsed file
    whose event already exists — so local ended up with people/dates=0 (gate false-starved 'people')
    AND no parsed file ('No parsed files found' crash). Comprehensively rehydrate a book-scoped
    resume's local state from the authoritative S3 copies:
      • the SCORED entity record dirs (so the yield gate counts persisted entities), and
      • the book's content/ prefix (parsed + event files, so extraction finds its input).
    Fail-safe (a missing dir -> 0 files, no error). Returns the count rehydrated."""
    rehydrated = 0
    for _edir in REHYDRATED_ENTITY_DIRS:
        rehydrated += s3_sync_down(f"output/{_edir}/", WORKDIR)
    # The book's parsed/event content — extraction needs the parsed file locally even when its event
    # already exists on S3 (the default scan skips it, assuming "event present => already done").
    from src.ingestion.book_slug import is_safe_slug

    _book = os.environ.get("BOOK_NAME", "")
    if is_safe_slug(_book):  # main() refuses an unsafe one; checked here too (keys)
        rehydrated += s3_sync_down(f"output/content/{_book}/", WORKDIR)
    logger.info(
        "Phase 2 resume: rehydrated %d existing record/content file(s) from S3 so extraction + the "
        "yield gate see persisted state (not just this run's new writes)",
        rehydrated,
    )
    return rehydrated


def _scope_to_manifest_chapters(parsed_keys: list) -> None:
    """Phase 2 runs the chapters Phase 1 just produced (the manifest), not every chapter on disk:
    the book-scoped resume rehydrate pulls the whole book's content, and Phase 2 would otherwise
    re-extract (and pay for) every chapter's entities when one chapter was re-submitted. Sets
    ``PHASE2_CHAPTERS`` (phase2_extract._apply_chapter_scope) unless already set (a resumed run's
    scope, from its batch job). Only this book's keys count."""
    if os.environ.get("PHASE2_CHAPTERS"):
        return
    book = os.environ.get("BOOK_NAME", "").strip()
    if not book:
        return  # chapter names are per book: never merge several books' names into one scope
    prefix = f"output/content/{book}/"
    chapters = sorted(
        {
            k.rsplit("/", 1)[-1].replace("-parsed.json", "")
            for k in parsed_keys
            if k.endswith("-parsed.json") and k.startswith(prefix)
        }
    )
    if chapters:
        os.environ["PHASE2_CHAPTERS"] = ",".join(chapters)
        observe(
            "phase2",
            "chapter_scope",
            status="ok",
            book=book or "-",
            chapters=",".join(chapters)[:300],
            note="from the Phase 1 manifest",
        )


def _download_phase2_inputs() -> int:
    """Download only unprocessed parsed files + entity dirs for cross-referencing."""
    s3 = _s3_client()

    new_parsed = _download_phase2_parsed(s3)

    # Download entity index files only (not full dirs — extraction uses filename-based indexes)
    index_prefixes = [
        "output/people/index.json",
        "output/people_groups/index.json",
        "output/places/index.json",
        "output/equipment/index.json",
        "output/dates/index.json",
    ]
    for key in index_prefixes:
        _download_s3_file(s3, key, optional=True)

    # RESUME CORRECTNESS (XChannel-8 2026-10-29): the yield gate counts LOCAL entity RECORD files
    # (_log_phase2_summary -> _count_entity_dir(output_root/<entity>)). On a resume that leaves
    # existing data in place, downloading index.json ONLY left local people/dates=0 while S3 had
    # 58/18 — so the gate saw produced=0 and FALSELY fail_stopped ('people' starved). Rehydrate the
    # SCORED entity record dirs from S3 for a book-scoped run so the gate's local view matches the
    # authoritative S3 totals. Scoped + fail-safe (missing dir -> 0 files, no error).
    _resume_book = os.environ.get("BOOK_NAME", "")
    if _resume_book:
        new_parsed += _rehydrate_scored_entities()

    # Download the run-scope record Phase 1 wrote (authoritative per-book section count) so the
    # Phase-2 run-scope guard can reconcile its ACTUAL work-set against the INDEPENDENT upstream
    # count (source-vs-actual). Without this pull the record stays in S3 and Phase 2's read_scope
    # returns None → falls back to the magic-50 ceiling (the old Phase1→2 chaining failure). Scoped
    # to this book.
    _rs_book = os.environ.get("BOOK_NAME", "")
    if _rs_book:
        # Validate the book token before building the key (the one slug rule; read_scope
        # re-validates on the consuming side, so this just avoids issuing a malformed GET).
        from src.ingestion.book_slug import is_safe_slug

        if is_safe_slug(_rs_book):
            _download_s3_file(
                # Phase 1 uploads this; absence downgrades the scope guard -> warn.
                s3,
                f"output/manifests/run_scope/{_rs_book}.json",
                optional="warn",
            )

    # Download the per-entity processed-events markers so the optional-entity
    # skip logic (_is_processed) can fire. WITHOUT these, every Phase-2 retrieve
    # re-run re-extracts weather/equipment/logistics/casualties/supplemental LIVE
    # from scratch (they are NOT in the batch — only events are), making the
    # "retrieve" path redo most of extraction every time (cost + ~1h latency).
    # The markers are uploaded by _final_sync; here we pull them back.
    for _etype in (
        "weather",
        "equipment",
        "logistics",
        "casualties",
        "supplemental",
    ):
        _download_s3_file(s3, f"output/{_etype}/.processed_events.json", optional=True)

    # Bibliography/supplemental: SCOPED READS — Phase 2 no longer bulk-downloads these dirs
    # (the 13k+ file bibliography prefix caused N*2 download thrash under concurrent per-book
    # Fargate tasks). Concurrent-write safety comes from the per-writer SHARD scheme: each task
    # writes bib_<hash>__<writer>.json, so two tasks citing the same source never write the same
    # key (an additive last-writer-wins sync cannot drop a mention). A writer only ever touches
    # its OWN shard, so it needs no shared-dir read. The per-task reconcile folds that task's own
    # shards; the FULL-CORPUS reconcile in the dedup phase (_reconcile_bibliography_full_corpus,
    # runs once after all Phase-2 tasks) downloads the whole dir and unions mentions across every
    # task's shards into the canonical bib_<hash>.json. Phase 3 enrichment still full-downloads.

    return new_parsed


def _download_phase2_parsed(s3) -> int:
    """The parsed files Phase 2 extracts: the manifest's (fast, one DynamoDB read), else every
    parsed file in S3 without an event file (all of them with FORCE_DOWNLOAD_PARSED)."""
    # Try manifest first (fast — single DynamoDB read)
    manifest_keys = _read_manifest()
    parsed_keys = [k for k in manifest_keys if k.endswith("-parsed.json")]

    if parsed_keys:
        start = time.time()
        for i, key in enumerate(parsed_keys, 1):
            _download_s3_file(s3, key)
            if i % 500 == 0:
                elapsed = int(time.time() - start)
                logger.info(
                    "Downloading %d of %d parsed files (%ds elapsed)",
                    i,
                    len(parsed_keys),
                    elapsed,
                )
        logger.info(
            "Phase 2 incremental (manifest): %d parsed files from manifest",
            len(parsed_keys),
        )
        _scope_to_manifest_chapters(parsed_keys)
        new_parsed = len(parsed_keys)
    else:
        # Fallback: scan S3 for parsed files without event files
        book_name = os.environ.get("BOOK_NAME", "")
        scan_prefix = f"output/content/{book_name}/" if book_name else "output/content/"
        logger.info(
            "No manifest found, falling back to S3 scan (prefix: %s)", scan_prefix
        )
        force_all = os.environ.get("FORCE_DOWNLOAD_PARSED") == "1"
        if force_all:
            existing_events: set = set()
        else:
            existing_events = _list_s3_keys_matching(s3, scan_prefix, "-event.json")
        new_parsed = _download_new_parsed(s3, existing_events, prefix=scan_prefix)
        logger.info(
            "Phase 2 incremental (S3 scan): %d new parsed files, %d existing events skipped",
            new_parsed,
            len(existing_events),
        )
    return new_parsed


def _list_s3_keys_matching(s3, prefix: str, suffix: str) -> set:
    """List S3 keys under prefix that end with suffix."""
    keys: set = set()
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=BUCKET, Prefix=prefix
    ):
        for obj in page.get("Contents", []):
            if obj["Key"].endswith(suffix):
                keys.add(obj["Key"])
    return keys


def _download_new_parsed(
    s3, existing_events: set, prefix: str = "output/content/"
) -> int:
    """Download parsed files without corresponding event files (the prefix is listed once)."""
    keys = [
        obj["Key"]
        for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=BUCKET, Prefix=prefix
        )
        for obj in page.get("Contents", [])
        if obj["Key"].endswith("-parsed.json")
        and obj["Key"].replace("-parsed.json", "-event.json") not in existing_events
    ]
    if keys:
        logger.info("Downloading %d parsed files from %s", len(keys), prefix)
    start = time.time()
    for count, key in enumerate(keys, 1):
        _download_s3_file(s3, key)
        if count % 500 == 0:
            logger.info(
                "Downloading %d of %d files (%ds elapsed)",
                count,
                len(keys),
                int(time.time() - start),
            )
    return len(keys)


def _download_s3_prefix(s3, prefix: str) -> int:
    """Download all files under an S3 prefix."""
    # Count first
    total = 0
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=BUCKET, Prefix=prefix
    ):
        total += len(page.get("Contents", []))
    if total:
        logger.info("Downloading %d files from %s", total, prefix)

    start = time.time()
    count = 0
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=BUCKET, Prefix=prefix
    ):
        for obj in page.get("Contents", []):
            _download_s3_file(s3, obj["Key"])
            count += 1
            if count % 500 == 0:
                elapsed = int(time.time() - start)
                logger.info(
                    "Downloading %d of %d from %s (%ds elapsed)",
                    count,
                    total,
                    prefix,
                    elapsed,
                )
    return count


def _download_s3_prefix_skip_existing(
    s3, prefix: str, exclude_prefixes: "tuple[str, ...]" = ()
) -> tuple:
    """Download files under an S3 prefix, skipping those already local and keys under any of
    ``exclude_prefixes`` (counted as skipped).

    Returns (downloaded, skipped) counts.
    """
    downloaded = 0
    skipped = 0
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=BUCKET, Prefix=prefix
    ):
        for obj in page.get("Contents", []):
            if obj["Key"].startswith(exclude_prefixes):
                skipped += 1
                continue
            local = WORKDIR / obj["Key"]
            if local.exists():
                skipped += 1
                continue
            _download_s3_file(s3, obj["Key"])
            downloaded += 1
    return downloaded, skipped


def _download_s3_file(s3, key: str, *, optional: Union[bool, str] = False) -> None:
    """Download a single S3 file to the local workdir.

    ``optional`` sets the severity of a 404:
      * ``False`` (default) — the key came from a listing or a manifest; a 404 is a real loss:
        loud ``OBSERV download.file_missing status=error``.
      * ``True`` — a FIXED, well-known key that may legitimately not exist yet (an index,
        ``.processed_events.json``, an exclusion list), e.g. on a cold start:
        ``OBSERV download.optional_absent status=ok`` (countable, not an alarm).
      * ``"warn"`` — fixed key whose absence DEGRADES a guard (run_scope): ``status=warn``.
    Non-404 errors always raise.
    """
    from botocore.exceptions import ClientError

    if optional not in (False, True, "warn"):
        raise ValueError(
            f"_download_s3_file optional must be False|True|'warn': {optional!r}"
        )
    local = _download_target(WORKDIR, key)
    # an unsafe key (``..`` / absolute) is never written outside the work dir
    if local is None:
        if not optional and key and not key.endswith("/"):
            # a REQUIRED file (from a listing or manifest) was not downloaded: the run goes on
            # without it, so this is an error, not the warning _download_target already said
            observe_error(
                "download",
                "unsafe_required_key",
                key=key[:200],
                note="a required input was skipped because its S3 key resolves outside the "
                "work dir; the phase runs without it. Inspect and fix the key in the bucket",
            )
        return
    local.parent.mkdir(parents=True, exist_ok=True)
    try:
        s3.download_file(BUCKET, key, str(local))
        _note_download(key, local)
    except ClientError as e:
        if is_s3_not_found(e) and optional:
            observe(
                "download",
                "optional_absent",
                status="warn" if optional == "warn" else "ok",
                key=key,
                bucket=BUCKET,
            )
        elif is_s3_not_found(e):
            # #15: a key enumerated by list_objects_v2 that 404s on download means a PARSED
            # file vanished between list and download — the corpus is silently shortened. This
            # was a debug-level skip (indistinguishable from an intentional no-op). Make it a
            # loud canonical OBSERV at the point of loss so a disappearing input is alertable.
            observe_error(
                "download",
                "file_missing",
                reason=e.response["Error"]["Code"],
                key=key,
                bucket=BUCKET,
                note="key listed but 404 on download — file vanished between list and get",
            )
        else:
            raise


# the ``pending#content`` keys this Phase 1 run took as its input (``_snapshot_content_keys``),
# consumed only once the work is done (``_clear_processed_content_keys``): {"keys": [...]}
_content_claim: dict = {}


def _content_key_of_book(key: str, book_name: str) -> bool:
    """Whether the queued content key ``key`` belongs to ``book_name`` ('' = every book). The book
    is named by the slug rules only (src/ingestion/book_slug: the folder for chapter content, the
    filename stem for a source document), never by a substring of the key."""
    if not book_name:
        return True
    from src.ingestion.book_slug import queued_key_book

    return queued_key_book(key) == book_name


def _snapshot_content_keys() -> None:
    """Remember the ``pending#content`` keys (this book's, or all for a whole-queue run) queued
    NOW. Called BEFORE Phase 1 lists S3, so every remembered key was uploaded before the listing
    and is in this run's input; a key queued later (even for the same book) is not remembered and
    survives the prune, to be processed by the next run. A failed read leaves no snapshot:
    ``_clear_processed_content_keys`` then falls back (said)."""
    _content_claim.clear()
    book_name = os.environ.get("BOOK_NAME", "").strip()
    try:
        item = (
            _cache_table()
            .get_item(Key={"cache_key": "pending#content"}, ConsistentRead=True)
            .get("Item")
        ) or {}
    except Exception as e:  # noqa: BLE001 - counted; the prune falls back
        observe_warn_counted(
            "phase1",
            "content_snapshot_failed",
            key=(book_name, type(e).__name__),
            book=book_name or "-",
            error=type(e).__name__,
            note="the pending#content queue could not be read at the start, so the processed "
            "keys cannot be pruned exactly: a whole-queue run leaves them queued (repeat work, "
            "no loss) and a book run prunes by book name. Check the task role's "
            "dynamodb:GetItem on pending#content",
        )
        return
    _content_claim["keys"] = [
        k for k in item.get("keys") or [] if _content_key_of_book(k, book_name)
    ]


def _clear_processed_content_keys(table, book_name: str) -> None:
    """Remove from pending#content exactly the keys this Phase 1 run took as its input (the
    snapshot of ``_snapshot_content_keys``): keys queued while it ran, for any book, stay queued.
    Without a snapshot (its read failed): a book run removes that book's keys by name (the
    previous rule); a whole-queue run removes nothing (the next run repeats the work: no loss).
    """
    from src.utils import pending_queue

    snapshot = _content_claim.get("keys")
    if snapshot is not None:
        removed = pending_queue.prune_keys(table, "pending#content", consumed=snapshot)
    elif book_name:
        removed = pending_queue.prune_keys(
            table,
            "pending#content",
            match=lambda k: _content_key_of_book(k, book_name),
        )
    else:
        observe_warn_counted(
            "phase1",
            "content_not_pruned",
            key=("whole-queue",),
            note="a whole-queue Phase 1 had no snapshot of its input keys, so pending#content "
            "was left as it is: the next run processes those files again (repeat work, no "
            "loss); check the task role's dynamodb:GetItem on pending#content",
        )
        return
    _content_claim.clear()
    logger.info(
        "Pruned pending#content: removed %d key(s) (%s)",
        removed,
        book_name or "whole queue",
    )


def _invoke_trigger_phase_complete(phase: str) -> None:
    """Tell the trigger Lambda a phase finished so it drives the NEXT phase from
    parked pending#* queues immediately (event-driven chain; the 15-min scheduled
    check is only a backstop). Best-effort — a lost invoke is covered by the poll."""
    _invoke_trigger(
        {"source": "phase-complete", "phase": phase},
        f"phase {phase} complete -> drive the next phase",
    )


def _invoke_trigger(payload: dict, what: str) -> bool:
    """Invoke the trigger Lambda asynchronously. Best-effort: a lost invoke is picked up by the
    hourly reconcile (the queue rows stay), so a failure only warns. Returns whether it was sent.
    """
    try:
        env_name = os.environ.get("ENV_NAME", "dev")
        boto3.client("lambda", region_name=REGION).invoke(
            FunctionName=f"{env_name}-wwii-trigger",
            InvocationType="Event",
            Payload=json.dumps(payload).encode(),
        )
        observe(
            "trigger",
            "invoked",
            status="ok",
            what=what,
        )
        return True
    except Exception as e:  # noqa: BLE001 - the hourly reconcile is the backstop
        observe_warn(
            "trigger",
            "invoke_failed",
            what=what,
            err=type(e).__name__,
            note=(
                "check this task role's lambda:InvokeFunction on "
                f"{os.environ.get('ENV_NAME', 'dev')}-wwii-trigger and the Lambda's "
                "throttles; the hourly reconcile does the work late (up to an hour)"
            ),
        )
        return False


def _advance_doc_lifecycle(completed_phase: str) -> None:
    """Advance this doc's doc#{book} lifecycle after a completed phase, so the SFN
    dispatcher (Option 1 — SFN owns lifecycle) re-enumerates it at the NEXT phase
    (or marks it terminal). Multi-doc only; serial mode uses the pending#/phase-
    complete chain and has no doc# records. The dispatcher claimed the doc to
    'running' at dispatch; here we move it to the next READY state.

      phase1 -> parsed    (next_phase phase2)   READY
      phase2 -> extracted (next_phase phase3)   READY
      phase3 -> done                            TERMINAL
    """
    if os.environ.get("MULTI_DOC_ENABLED", "false").lower() != "true":
        return
    book = os.environ.get("BOOK_NAME", "")
    if not book:
        return
    transition = {
        "1": ("parsed", "phase2"),
        "2": ("extracted", "phase3"),
        "3": ("done", None),
    }.get(completed_phase)
    if not transition:
        return
    status, next_phase = transition
    try:
        from src.ingestion import doc_lifecycle

        if doc_lifecycle.set_status(book, status, next_phase=next_phase):
            logger.info(
                "doc lifecycle: %s -> %s (next=%s) after phase %s",
                book,
                status,
                next_phase,
                completed_phase,
            )
        else:  # set_status already alerted (unknown doc) or logged (done doc re-run)
            logger.info(
                "doc lifecycle: %s NOT advanced to %s after phase %s",
                book,
                status,
                completed_phase,
            )
    except Exception as e:
        observe_error(
            "doc_lifecycle",
            "advance_failed",
            doc_id=book,
            to_status=status,
            reason=type(e).__name__,
            note="the doc# status write failed, so the dispatcher will not see this phase as "
            "done; check DynamoDB access of the task role, then fix the doc# record by hand",
        )


def _offramp_doc_needs_review(reason: str) -> None:
    """Off-ramp this doc to needs-review (multi-doc): the dedup gate blocked it, so
    the SFN dispatcher must stop re-enumerating it. Resumes via human_gate (review
    UI -> set_status back to a READY state)."""
    if os.environ.get("MULTI_DOC_ENABLED", "false").lower() != "true":
        return
    book = os.environ.get("BOOK_NAME", "")
    if not book:
        return
    try:
        from src.ingestion import doc_lifecycle

        if doc_lifecycle.set_status(book, "needs-review"):
            logger.info("doc lifecycle: %s -> needs-review (%s)", book, reason)
        else:  # set_status already alerted (unknown doc) or logged (done doc)
            logger.info("doc lifecycle: %s NOT off-ramped (%s)", book, reason)
    except Exception as e:
        observe_error(
            "doc_lifecycle",
            "offramp_failed",
            doc_id=book,
            reason=type(e).__name__,
            note="the doc# needs-review write failed, so the dispatcher may re-dispatch a "
            "blocked doc; check DynamoDB access of the task role and set the record by hand",
        )


def _final_sync_failed_phase(phase_script: str) -> None:
    """_final_sync on a FAILED phase's exit path. A sync failure here would otherwise propagate
    and silently skip the failed-phase audit, lock release and NAT-lease drop that follow — so
    it is caught and made LOUD (a lost upload is a real anomaly: status=error). Never raises.
    """
    try:
        _final_sync(phase_script)
    except (
        Exception
    ) as e:  # noqa: BLE001 - must not skip the audit/cleanup that follows
        observe_error(
            "phase",
            "final_sync_failed",
            phase=Path(phase_script).stem,
            error=type(e).__name__,
            book=os.environ.get("BOOK_NAME", ""),
            note="The failed phase's last changes were NOT uploaded (the traceback is in this "
            "task's log). The cleanup and failure alert still ran; re-trigger the phase for "
            "this book once the cause (S3 access, a held record lock) is fixed",
        )


def _audit_failed_phase2(phase_script: str, returncode: int) -> None:
    """A FAILED/halted Phase 2 (e.g. the yield-gate fail_stop) skips _post_process, but its
    partial corpus is exactly what the operator must root-cause — so still run the post-sync
    referential audit (call AFTER _final_sync). No-op for other phases. Never raises."""
    if "phase2" in phase_script:
        _post_sync_referential_enforce(f"Phase 2 (post-sync, failed rc={returncode})")


def _audit_failed_phase3(phase_script: str, returncode: int) -> None:
    """A FAILED Phase 3 skips the post-sync checks of a finished run, but its partial writes are
    uploaded: run the post-sync referential repair and audit on them too (call AFTER
    ``_final_sync``), and stamp the book's queue row with the failed run (``last_failed_at``,
    ``last_failed_rc``) - the record that says its Phase 3 is incomplete. No-op for other phases.
    Never raises."""
    if "phase3" not in phase_script:
        return
    _post_sync_referential_enforce(f"Phase 3 (post-sync, failed rc={returncode})")
    book = os.environ.get("BOOK_NAME", "")
    try:
        from src.utils import pending_queue

        stamped = bool(book) and pending_queue.record_failed_run(
            _cache_table(), book, returncode
        )
        observe(
            "phase3",
            "failed_run_recorded",
            status="ok",
            book=book or "-",
            returncode=returncode,
            stamped=stamped,
        )
    except Exception as e:  # noqa: BLE001 - the failure alert already went out
        observe_warn(
            "phase3",
            "failed_run_not_recorded",
            book=book or "-",
            error=type(e).__name__,
            note="the failed Phase 3 run was not stamped on the book's queue row "
            "(last_failed_at / last_failed_rc); its failure alert names it. Check the task "
            "role's dynamodb:UpdateItem on the cache table",
        )


def _post_sync_referential_enforce(phase_label: str) -> None:
    """Referential repair + audit against the AUTHORITATIVE S3 corpus, run AFTER ``_final_sync``.

    Phase processes skip their in-main referential audit when S3_BUCKET is set: before the sync,
    S3 holds only what the periodic background sync pushed, so records written in the final
    seconds look dangling. Emits ``OBSERV integrity.post_sync_audit`` with the audit status so a
    NOT-MEASURED run (timeout / env skip / error -> status=unknown) is a warn, never mistaken for
    clean. Never raises.
    """
    try:
        from src.utils.referential_integrity import run_for_phase as _ref_enforce

        # Repairs + re-audits S3 directly (S3Storage has the complete corpus incl. content/events).
        report = _ref_enforce(WORKDIR / "output", phase=phase_label) or {}
        ref_status = report.get("status", "unknown")
        observe(
            "integrity",
            "post_sync_audit",
            status="ok" if ref_status == "ok" else "warn",
            phase=phase_label,
            referential_status=ref_status,
            dangling=int(report.get("total_dangling", 0) or 0),
        )
    except Exception as e:  # noqa: BLE001 - enforcement must never crash teardown
        observe(
            "integrity",
            "post_sync_audit",
            status="warn",
            phase=phase_label,
            referential_status="error",
            error=type(e).__name__,
        )


def _refresh_validation_corpus(book: str = "", entities: tuple = ()) -> None:
    """Make the LOCAL tree the authoritative post-sync corpus for a local-tree validator (run AFTER
    _final_sync and the S3-side referential repair). No-op without S3_BUCKET (local is authoritative).

      * ``output/content/`` (``<book>/`` only, when given) - the events and chapter text;
      * the entity dirs the repair mutates - re-downloaded with OVERWRITE: the local copies predate
        the S3-side down-bind repair (else a validator audits stale records);
      * ``entities`` - other dirs the validator reads, skip-existing (local copies are this run's
        own, newest writes; the rest exist only in S3).
    """
    if not os.environ.get("S3_BUCKET"):
        return
    s3 = _s3_client()
    _download_s3_prefix_skip_existing(
        s3, f"output/content/{book}/" if book else "output/content/"
    )
    # the SAME entity set the repair mutates (single source of truth)
    from src.utils.referential_integrity import _MENTION_REPAIR_ENTITIES

    for ent in _MENTION_REPAIR_ENTITIES:
        _download_s3_prefix(s3, f"output/{ent}/")
    for ent in entities:
        if ent not in _MENTION_REPAIR_ENTITIES:
            _download_s3_prefix_skip_existing(s3, f"output/{ent}/")


def _corpus_books() -> List[str]:
    """The book slugs under the local ``output/content/`` (an unscoped run's whole corpus).

    Only a directory whose name is a valid slug (src.ingestion.book_slug.is_safe_slug) AND that
    holds at least one ``*-event.json`` is a book. Anything else (a stray directory that would
    only yield a HARD "no readable event") is skipped with an actionable alert.
    """
    from src.ingestion.book_slug import is_safe_slug

    root = WORKDIR / "output" / "content"
    if not root.is_dir():
        return []
    books = []
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        if is_safe_slug(d.name) and next(d.glob("*-event.json"), None) is not None:
            books.append(d.name)
            continue
        observe_warn_counted(
            "provenance",
            "stray_content_dir",
            key=("stray", d.name),
            note=f"output/content/{d.name}/ is not a book (invalid slug or no *-event.json): "
            "it was skipped by the provenance gate. Remove it locally and from "
            f"s3://{BUCKET}/output/content/{d.name}/ if it is junk, or fix its name/contents",
            directory=d.name,
        )
    return books


def _provenance_gate(phase: str, refresh: bool = True) -> tuple:
    """Provenance validation at a phase end, against the post-sync corpus
    (scripts/validate_provenance). Returns (passed, reason). Reports are uploaded to
    ``output/reports/provenance/``. FAIL-CLOSED: a validation that cannot run does not pass.
    ``refresh=False`` when the caller already refreshed the local corpus (Phase 3).
    A task with a BOOK_NAME validates that book; an UNSCOPED task validates EVERY book of the
    corpus (none found = failed, not passed), so a whole-corpus run is held like a book's.
    The corpus is refreshed ONCE, before the per-book loop. COST: scripts.validate_provenance
    validates one book per call and each call re-reads every entity file of the corpus, so an
    unscoped run is O(books x entity files) local parsing (no paid calls); there is no
    multi-book pass to use.
    """
    book = os.environ.get("BOOK_NAME", "")
    import time as _time

    started = _time.monotonic()
    try:
        from scripts import validate_provenance as vp

        if refresh:
            _refresh_validation_corpus(book, vp.TEXT_CITING_ENTITIES)
        books = [book] if book else _corpus_books()
        if not books:
            raise LookupError("no book under output/content/ to validate")
        results = [
            (b, *vp.validate_and_record(WORKDIR / "output", b, phase)) for b in books
        ]
    except Exception as e:  # noqa: BLE001 - fail closed, loudly
        observe_error(
            "provenance",
            "validation_failed",
            phase=phase,
            book=book or "ALL",
            error=type(e).__name__,
            note="provenance validation could not run: treated as failed. Check S3 access "
            "and that output/content/ holds the book's records, then re-run",
        )
        return False, f"provenance validation could not run ({type(e).__name__})"
    observe(
        "provenance",
        "gate_timing",
        status="ok",
        phase=phase,
        book=book or "ALL",
        books=len(results),
        seconds=round((_time.monotonic() - started), 1),
    )
    return _provenance_verdict(vp, phase, results)


def _provenance_verdict(vp, phase: str, results: list) -> tuple:
    """Upload each book's report; (passed, reason) over the books' findings."""
    failed_books, hard = [], 0
    for b, findings, report in results:
        _upload_provenance_report(report, f"output/{vp.report_key(b, phase)}")
        if not findings.ok:
            failed_books.append(b)
            hard += sum(findings.failed.values())
    if not failed_books:
        return True, "provenance validation passed"
    more = f" (+{len(failed_books) - 5} more)" if len(failed_books) > 5 else ""
    return False, (
        f"provenance validation failed: {hard} hard finding(s) in "
        f"{', '.join(failed_books[:5])}{more} "
        f"(reports s3://{BUCKET}/output/reports/provenance/)"
    )


def _upload_provenance_report(report: Path, key: str) -> None:
    """Upload a provenance report (the validation already ran: an upload failure is alerted on
    its own, never read as a failed validation)."""
    if not os.environ.get("S3_BUCKET"):
        return
    try:
        _s3_client().upload_file(str(report), BUCKET, key)
    except Exception as e:  # noqa: BLE001
        observe_error(
            "provenance",
            "report_upload_failed",
            key=key,
            error=type(e).__name__,
            note="the validation ran; its report is only in the task's local tree",
        )


def _provenance_gate_mode() -> str:
    """The provenance gate mode (scripts/validate_provenance.gate_mode); ``block`` when it cannot
    be read - a gate that cannot load its mode is closed."""
    try:
        from scripts.validate_provenance import gate_mode

        return gate_mode()
    except Exception as e:  # noqa: BLE001
        observe_error(
            "provenance",
            "gate_mode_unavailable",
            error=type(e).__name__,
            book=os.environ.get("BOOK_NAME", ""),
            note="The provenance gate mode could not be read, so the gate is CLOSED (block): a "
            "book with a failed provenance check is held. Fix scripts/validate_provenance "
            "(import error in this task's log) or set PROVENANCE_GATE",
        )
        return "block"


def _phase_end_held(provenance: tuple, phase_label: str) -> bool:
    """True when a failed provenance validation holds the book at ``phase_label``'s end (gate mode
    ``block``); the failure itself is already alerted by the validation."""
    passed, reason = provenance
    if passed or _provenance_gate_mode() != "block":
        return False
    publish_alert(
        f"WWII Pipeline: provenance review needed ({phase_label})",
        f"{reason}\n\nThe book is held at the end of {phase_label} for review. Fix the "
        "records and re-run, or set PROVENANCE_GATE=warn to release it.",
        attempts=3,
    )
    return True


def _phase3_gate_decision(dedup_ok: bool, provenance: tuple) -> tuple:
    """The Phase-2 -> Phase-3 gate: (action, reason, held_by). The dedup gate, held also by a
    failed provenance validation when the provenance gate mode is ``block`` (warn: alerted, not
    held). ``held_by`` names what holds Phase 3 ("dedup", "provenance" or both)."""
    action, reason = _dedup_gate_decision(dedup_ok)
    held_by = [] if action == "auto_proceed" else ["dedup"]
    passed, prov_reason = provenance
    if passed:
        return action, reason, held_by
    if _provenance_gate_mode() != "block":
        return action, f"{reason}; {prov_reason} (gate=warn: not held)", held_by
    reason = prov_reason if action == "auto_proceed" else f"{reason}; {prov_reason}"
    return "block", reason, held_by + ["provenance"]


class _PostSyncCheck(NamedTuple):
    """The post-sync Phase 3 check: whether the local corpus was refreshed (the provenance gate
    reuses it); ``problem``: why the BOOK's output is not validated ("" = no book-level problem:
    the validation could not run, or a failure names no single record); ``record_failures``: each
    failing record's path under output/ (``people/x.json``, ``content/<book>/<ch>-event.json``)
    -> its FAIL lines (each is quarantined); every FAIL line; ``validated``: the validation ran
    (so the record quarantine is brought up to date: new failures tagged, passing records
    released)."""

    refreshed: bool
    problem: str = ""
    record_failures: Optional[Dict[str, List[str]]] = None
    failures: tuple = ()
    validated: bool = False


def _phase3_durable_referential_fix() -> _PostSyncCheck:
    """Post-_final_sync referential repair + validation for Phase 3, run against the AUTHORITATIVE,
    COMPLETE corpus (S3 when S3_BUCKET is set) AFTER the local->S3 sync — so (a) the stale-sub-event
    down-bind repair is DURABLE (nothing clobbers it, unlike the in-main() repair which the sync
    overwrote) and (b) validation audits the real state (the in-task validator saw a local tree
    lacking output/content -> false EventID danglers). Fail-safe: never raises into the pipeline.
    A validation that FAILS, or that could not run, quarantines the book (owner 2026-12-03: "A
    fail should be quarantined so it can be reviewed for the reason for the failure"): see
    ``_quarantine_phase3``.
    """
    _post_sync_referential_enforce("Phase 3 (post-sync)")
    enforce_problem = _post_sync_provenance_enforce()
    check = _phase3_post_sync_validation()
    if not enforce_problem:
        return check
    # a skipped enforcement is a book-level problem: the book is retried / quarantined like a
    # validation that could not run, never finalised on an unchecked corpus
    problem = (
        f"{enforce_problem}; {check.problem}" if check.problem else enforce_problem
    )
    return check._replace(problem=problem)


def _post_sync_provenance_enforce() -> str:
    """Provenance-completeness enforcement on the authoritative post-sync corpus. "" when it ran;
    else why it did not (an alert, and the caller counts it as a problem of the book: it must not
    be finalised without the check). Never raises."""
    try:
        # MUST also run on the authoritative post-sync corpus. main() runs it only on the
        # local/no-S3 branch (the in-main run would be clobbered by the trailing sync), so without
        # this the provenance mandate's end-of-phase check never ran in production.
        from src.utils.provenance_integrity import run_for_phase as _prov_enforce

        _prov_enforce(WORKDIR / "output", phase="Phase 3 (post-sync)")
    except Exception as e:  # noqa: BLE001 - enforcement must never crash teardown
        observe_error(
            "provenance",
            "post_sync_enforcement_not_run",
            escalate=False,  # the book retry-or-quarantine sends the alert
            error=type(e).__name__,
            book=os.environ.get("BOOK_NAME", ""),
            note="provenance enforcement did not run on the post-sync corpus, so the book is "
            "retried (quarantined on a repeat: see needs-review/). Check this task's log for the "
            "error and src/utils/provenance_integrity",
        )
        return (
            f"the post-sync provenance enforcement could not run ({type(e).__name__}), so "
            "the output's provenance is unchecked"
        )
    return ""


def _phase3_post_sync_validation() -> _PostSyncCheck:
    """The post-sync Phase 3 validation of ``_phase3_durable_referential_fix``."""
    refreshed = False
    try:
        # validate_phase3 audits a LOCAL tree. Two staleness hazards to close so it reflects the
        # AUTHORITATIVE post-repair S3 state (else it false-FAILs):
        #   1. output/content (events key-space) is NOT in the Phase-3 input download -> pull it
        #      (skip-existing is fine; events are not mutated by the repair).
        #   2. The entity records (places/people_groups/dates/people/equipment) WERE downloaded as
        #      Phase-3 input BEFORE the S3-side down-bind repair above ran, so the local copies still
        #      carry the pre-repair dangling Sub_eventID. Re-download the repaired entity dirs with
        #      OVERWRITE so validate audits the repaired records, not the stale input snapshot.
        #      (Root cause of the observed "repair=0 dangling but validate_phase3 FAIL 26" split.)
        # every entity the provenance validation reads too (it runs on this same corpus next)
        from scripts.validate_provenance import TEXT_CITING_ENTITIES

        _refresh_validation_corpus(entities=TEXT_CITING_ENTITIES)
        refreshed = True
        from scripts._validate_common import Report
        from scripts.validate_phase3 import run as _validate_phase3

        report = Report()
        rc = _validate_phase3(
            str(WORKDIR / "output"), strict_coverage=False, report=report
        )
        logger.info("Post-sync Phase-3 validation exit=%d (0=pass, 1=fail)", rc)
        if rc != 0:
            # the record quarantine / the book retry-or-quarantine send the alerts
            observe_error(
                "phase3",
                "validation_failed",
                escalate=False,
                note="failing records are quarantined; a failure tied to no record retries the "
                "book (see needs-review/)",
                exit_code=rc,
                failures=len(report.failures),
                records=len(report.record_failures),
                unattributed=len(report.unattributed),
                book=os.environ.get("BOOK_NAME", ""),
            )
            problem = (
                f"the post-sync Phase 3 validation found {len(report.unattributed)} hard "
                "failure(s) that name no single record"
                if report.unattributed
                else ""
            )
            return _PostSyncCheck(
                refreshed,
                problem,
                dict(report.record_failures),
                tuple(report.failures),
                validated=True,
            )
    except Exception as e:  # noqa: BLE001 - validation must never crash teardown
        logger.warning("post-sync Phase-3 validation skipped: %s", e)
        observe_error(
            "phase3",
            "validation_not_run",
            escalate=False,  # the book retry-or-quarantine sends the alert
            note="the book is retried (quarantined on a repeat): see needs-review/",
            error=type(e).__name__,
            book=os.environ.get("BOOK_NAME", ""),
        )
        return _PostSyncCheck(
            refreshed,
            f"the post-sync Phase 3 validation could not run ({type(e).__name__}), so the "
            "output is unchecked",
        )
    return _PostSyncCheck(refreshed, validated=True)


from src.ingestion.review_reject import (  # noqa: E402
    QUARANTINE_CATEGORY,
)

QUARANTINE_MAX_FAILURES = (
    200  # FAIL lines kept in the review record (the count is always kept)
)


def _quarantine_phase3(check: _PostSyncCheck, repeated: bool = True) -> None:
    """A book whose post-sync validation failed (or could not run) is quarantined for review:
    its Phase 3 row is held for the operator (never re-run or marked finished on its own), a
    review record with the FAIL lines is written to needs-review/phase3-validation/<book>.json,
    and ONE alert says where to look and how to release it. Never raises (a step that fails is
    alerted, and the caller still off-ramps the doc)."""
    from src.utils import pending_queue

    book = os.environ.get("BOOK_NAME", "")
    task = os.environ.get("ECS_TASK_ID", "")
    held = _hold_quarantined(book, check.problem) if book else False
    if book:
        where = f"s3://{BUCKET}/needs-review/{QUARANTINE_CATEGORY}/{book}.json"
        release = (
            f"release the book with `{pending_queue.RESUME_COMMAND} {book}` (it re-runs "
            "Phase 3), or delete its queue row to leave it as it is"
        )
    else:
        # an unscoped run has no book row to hold or release
        where = f"s3://{BUCKET}/needs-review/{QUARANTINE_CATEGORY}/task-{task or 'unknown'}.json"
        release = "re-run Phase 3 once the records are fixed"
    message = (
        f"{book or f'Phase 3 task {task}'}: {check.problem}"
        f"{', again after a retry' if repeated else ''}. The output is quarantined (not "
        f"finished{', its queue row is held' if held else ''}). The FAIL lines are in {where} "
        "and in this task's log under '=== PHASE3 VALIDATION FAIL'. The records checked are the "
        "corpus's, so a failure may come from another book's records: review each, fix the "
        f"records or the step that wrote them, then {release}."
    )
    try:
        _write_quarantine_record(
            check, book or f"task-{task or 'unknown'}", message, release
        )
    except Exception as e:  # noqa: BLE001 - alerted with the whole message instead
        observe_error(
            "phase3",
            "quarantine_record_failed",
            note=f"the review record could not be written ({type(e).__name__}). {message}",
            book=book,
        )


def _hold_quarantined(book: str, reason: str) -> bool:
    """Hold the book's Phase 3 row for the operator; False (alerted) when it cannot be held."""
    from src.utils import pending_queue

    try:
        return pending_queue.hold_for_operator(
            _cache_table(),
            book,
            pending_queue.VALIDATION_HOLD,
            reason,
            alert=False,  # the quarantine alert (reject_to_review) says why and what to do
        )
    except Exception as e:  # noqa: BLE001 - alerted: the record and alert still go out
        observe_error(
            "phase3",
            "quarantine_hold_failed",
            note=f"the book's Phase 3 row could not be held, so the reconcile may run it again "
            f"before review. Set its defer_cause to '{pending_queue.VALIDATION_HOLD}' in the "
            "api-cache table, or delete the row",
            book=book,
            error=type(e).__name__,
        )
        return False


def _write_quarantine_record(
    check: _PostSyncCheck, name: str, message: str, release: str
) -> None:
    """The review record (needs-review/phase3-validation/<name>.json) and its one alert."""
    from src.ingestion.review_reject import reject_to_review
    from src.utils.clock import utc_now_iso

    failures = list(check.failures)
    reject_to_review(
        _s3_client(),
        BUCKET,
        f"output/ (Phase 3 of {name})",
        name,
        check.problem,
        category=QUARANTINE_CATEGORY,
        alert_subject=f"WWII Pipeline: Phase 3 output quarantined ({name})"[:100],
        alert_message=message,
        extra={
            "failure_count": len(failures),
            "failures": failures[:QUARANTINE_MAX_FAILURES],
            "truncated": len(failures) > QUARANTINE_MAX_FAILURES,
            "task_id": os.environ.get("ECS_TASK_ID", ""),
            "quarantined_at": utc_now_iso(),
            "release": release,
        },
    )


from src.ingestion.review_reject import (  # noqa: E402
    RECORD_QUARANTINE_CATEGORY,
)


def _quarantine_records(check: _PostSyncCheck) -> None:
    """Bring the record quarantine up to date after a validation that ran (owner 2026-12-03:
    "quarantine a record is OK"): every failing record's S3 object is tagged quarantine=true in
    place (``src/utils/record_quarantine``: never moved), records quarantined for the first time
    get a marker and ONE alert with a review record (needs-review/phase3-records/<book>.json), and
    the marker of a record this run found passing is dropped (its tag went when it was rewritten:
    the task role may only ADD the quarantine tag). The book itself goes on. Never raises.
    """

    failing = dict(check.record_failures or {})
    book = os.environ.get("BOOK_NAME", "") or (
        f"task-{os.environ.get('ECS_TASK_ID', '') or 'unknown'}"
    )
    try:
        s3 = _s3_client()
        untagged = _tag_failing_records(s3, failing)
        new = _update_quarantine_markers(s3, failing)
        if new or untagged:
            _report_new_quarantines(s3, book, failing, new, untagged)
        elif failing:
            observe(
                "phase3",
                "records_still_quarantined",
                status="ok",
                count=len(failing),
                note="already reported",
            )
    except Exception as e:  # noqa: BLE001 - alerted with what to do
        observe_error(
            "phase3",
            "record_quarantine_failed",
            note=f"the record quarantine could not be brought up to date ({type(e).__name__}); "
            f"{len(failing)} record(s) failed the post-sync validation (the FAIL lines are in "
            "this task's log under '=== PHASE3 VALIDATION FAIL'). Check the task role's S3 "
            "access to output/ tags and needs-review/; the next Phase 3 run tries again",
            book=book,
            records=len(failing),
        )


def _update_quarantine_markers(s3, failing: Dict[str, List[str]]) -> List[str]:
    """Mark the newly failing records; drop the marker of a record this run validated and found
    passing (a record not in this run's corpus, e.g. another book's casualty file, keeps its
    marker). Returns the new ones."""
    from src.utils import record_quarantine as rq

    already = {k[len("output/") :] for k in rq.known(s3, BUCKET)}
    new = sorted(set(failing) - already)
    for path in new:
        rq.remember(s3, BUCKET, f"output/{path}", failing[path][0])
    for path in sorted(already - set(failing)):
        if (WORKDIR / "output" / path).is_file():
            rq.forget(s3, BUCKET, f"output/{path}")
    return new


def _tag_failing_records(s3, failing: Dict[str, List[str]]) -> List[str]:
    """Tag each failing record quarantined; the ones that could not be tagged (with why)."""
    from src.utils import record_quarantine as rq

    untagged = []
    for path, lines in sorted(failing.items()):
        try:
            rq.quarantine(s3, BUCKET, f"output/{path}", lines[0])
        except Exception as e:  # noqa: BLE001 - listed as untagged in the alert
            untagged.append(f"{path} ({type(e).__name__})")
    return untagged


def _report_new_quarantines(
    s3, book: str, failing: Dict[str, List[str]], new: List[str], untagged: List[str]
) -> None:
    """The review record (needs-review/phase3-records/<book>.json) and its one alert."""
    from src.ingestion.review_reject import reject_to_review
    from src.utils.clock import utc_now_iso

    where = f"s3://{BUCKET}/needs-review/{RECORD_QUARANTINE_CATEGORY}/{book}.json"
    reject_to_review(
        s3,
        BUCKET,
        f"output/ (records failing Phase 3 validation, {book})",
        book,
        f"{len(new)} record(s) newly failed the post-sync Phase 3 validation",
        category=RECORD_QUARANTINE_CATEGORY,
        alert_subject=f"WWII Pipeline: {len(new)} record(s) quarantined ({book})"[:100],
        alert_message=(
            f"After {book}: {len(new)} record(s) newly failed the post-sync Phase 3 validation "
            f"({len(failing)} failing in all) and are tagged quarantine=true in place"
            + (f"; {len(untagged)} could NOT be tagged" if untagged else "")
            + f". Each record and its FAIL lines are in {where}. Fix the record or the step "
            "that wrote it: writing the fixed record drops its tag, and the next Phase 3 run "
            "re-validates it (tagging it again if it still fails). The book itself went on."
        ),
        extra={
            "new": new[:QUARANTINE_MAX_FAILURES],
            "records": dict(list(sorted(failing.items()))[:QUARANTINE_MAX_FAILURES]),
            "record_count": len(failing),
            "untagged": untagged,
            "task_id": os.environ.get("ECS_TASK_ID", ""),
            "quarantined_at": utc_now_iso(),
        },
    )


def _clear_validation_failures() -> None:
    """The book's output validated: a past validation failure no longer counts toward the next
    quarantine (the row may stay, e.g. waiting for its sources). Never raises."""
    from src.utils import pending_queue

    book = os.environ.get("BOOK_NAME", "")
    if not book:
        return
    try:
        pending_queue.clear_validation_failures(_cache_table(), book)
    except (
        Exception
    ) as e:  # noqa: BLE001 - a stale count only quarantines one retry earlier
        observe_warn(
            "phase3",
            "validation_count_clear_failed",
            note="the book's past validation-failure count was not cleared, so its next "
            "book-level validation failure quarantines it without a retry; check the task "
            "role's DynamoDB access",
            book=book,
            error=type(e).__name__,
        )


def _retry_or_quarantine_book(check: _PostSyncCheck) -> bool:
    """A book-level validation problem (it could not run, or a failure names no record): the book
    is retried - its queue row stays, so the reconcile runs it again - and a repeat quarantines it
    (owner 2026-12-03: "A second retry failure of the book should quarantine it";
    ``queue.phase3_validation_retries``, default 1). A book with no queue row (a manual or
    unscoped run) is quarantined at once: nothing would retry it. True when quarantined. Never
    raises.
    """
    from src.utils import pending_queue

    book = os.environ.get("BOOK_NAME", "")
    retries = pending_queue.validation_retries(_config_or_empty())
    try:
        failures = (
            pending_queue.count_validation_failure(_cache_table(), book) if book else 0
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - counted as a repeat: never retry unchecked forever
        failures = retries + 1
        observe_warn(
            "phase3",
            "validation_count_failed",
            note="the validation-failure count could not be kept, so the book is quarantined "
            "now instead of retried; check the task role's DynamoDB access",
            book=book,
            error=type(e).__name__,
        )
    if book and 0 < failures <= retries:
        observe_warn(
            "phase3",
            "validation_retry",
            note=f"{check.problem}: the book is retried by the reconcile (failure {failures} "
            f"of {retries + 1}); a repeat quarantines it",
            book=book,
        )
        return False
    _quarantine_phase3(check, repeated=failures > retries)
    return True


_OUTCOME_COMPLETE = "complete"
_OUTCOME_HELD = (
    "held"  # retried / quarantined / provenance-held: already alerted by its own path
)


def _post_process(phase_script: str) -> None:
    """Run post-processing steps after a successful phase."""
    if "phase1" in phase_script:
        _post_process_phase1()
    if "phase2" in phase_script:
        _post_process_phase2()
    outcome = _OUTCOME_COMPLETE
    if "phase3" in phase_script:
        outcome = _post_process_phase3(phase_script)
    else:
        _remove_lock(phase_script)

    # Only stop OpenSERP if no more books pending in either queue
    # "" = nothing queued; None = the lookup failed (said): unknown, so OpenSERP is NOT stopped
    # under queued work (the idle reaper stops it if nothing runs)
    if _get_next_pending_book() == "" and _get_next_pending_enrich() == "":
        _stop_openserp_if_running(phase_script)
    _notify_complete(phase_script, outcome)


def _post_process_phase1() -> None:
    """After Phase 1: prune this book's processed content keys, then hand on to Phase 2."""
    # Clear ONLY the content keys this Phase 1 run actually processed — a blind
    # delete_item discarded content that arrived (and was queued) WHILE this
    # phase ran, stranding it (the B460 defect). Remove just this book's keys.
    try:
        table = _cache_table()
        book_name = os.environ.get("BOOK_NAME", "")
        _clear_processed_content_keys(table, book_name)
    except Exception as e:  # noqa: BLE001 - the next Phase 1 sees the keys again
        from src.utils.pending_queue import PruneConflict

        observe_warn(
            "phase1",
            "pending_content_not_pruned",
            error=type(e).__name__,
            note=(
                "pending#content kept changing while this run pruned it, so none of this "
                "book's keys were removed: they stay queued and are processed AGAIN by the "
                "next Phase 1 run (repeat work, no loss). Nothing to do unless it repeats; "
                "then wait for the book's uploads to finish"
                if isinstance(e, PruneConflict)
                else "This book's processed content keys were not removed from the pending "
                "queue: they stay queued and are processed AGAIN by the next Phase 1 run "
                "(repeat work, no loss). Check DynamoDB access to the cache table"
            ),
        )
    if _multi_doc_enabled():
        # Multi-doc: the SFN dispatcher OWNS phase progression (Option 1). Only
        # advance the doc lifecycle; do NOT also launch Phase 2 via the serial
        # manual/phase-complete paths — that would double-drive (two Phase 2
        # tasks racing the same book).
        _advance_doc_lifecycle("1")
    else:
        # Serial: trigger Phase 2 directly + drive any parked content via the
        # event-driven phase-complete chain (no doc# lifecycle in serial mode).
        book_name = os.environ.get("BOOK_NAME", "")
        _invoke_trigger(
            {"source": "manual", "book": book_name, "phase": "2"},
            f"Phase 2 for book {book_name}",
        )
        _invoke_trigger_phase_complete("1")


def _post_process_phase2() -> None:
    """After Phase 2: the post-sync audit, dedup, the Phase 3 gate and the hand-on."""
    # _post_process always follows _final_sync (sync, retrieve and in-task-batch paths), so
    # S3 now holds the complete Phase-2 corpus. Audit BEFORE dedup, as the in-main run did.
    _settle_manifest_claim()  # the work is durable: only now leave the book's queue row
    _post_sync_referential_enforce("Phase 2 (post-sync)")
    provenance = _provenance_gate("2")
    dedup_ok = False
    for attempt in range(2):
        try:
            _run_dedup_detection()
            dedup_ok = True
            break
        except Exception as e:
            logger.error("Dedup detection failed (attempt %d/2): %s", attempt + 1, e)
    if not dedup_ok:
        logger.error(
            "Dedup detection failed after 2 attempts — sending notification anyway"
        )
    # Dedup gate decision: auto-proceed ONLY when detection ran cleanly with
    # zero groups and the run isn't suspiciously large; otherwise block for
    # human review. Notify on the decision either way (auto-proceed is now
    # observable, not silent).
    gate_action, gate_reason, held_by = _phase3_gate_decision(dedup_ok, provenance)
    logger.info("Dedup gate: %s — %s", gate_action, gate_reason)
    if held_by == ["dedup"] and not _multi_doc_enabled():
        # queued held BEFORE the alert that sends the reviewer to the UI (D26-1). A book that
        # also failed provenance is not queued: "Mark complete" must not release it
        _hold_book_for_dedup_review(gate_reason)
    _notify_dedup_gate(gate_action, gate_reason, held_by)

    if _multi_doc_enabled():
        # Multi-doc: SFN owns progression. On auto-proceed advance to phase3;
        # if the gate blocks, off-ramp the doc to needs-review (human gate) so
        # the dispatcher stops re-enumerating it (it resumes via human_gate).
        if gate_action == "auto_proceed":
            _advance_doc_lifecycle("2")  # -> extracted, next_phase phase3
        else:
            _offramp_doc_needs_review(gate_reason)
    else:
        if gate_action == "auto_proceed":
            logger.info("Auto-triggering Phase 3 (%s)", gate_reason)
            book_name = os.environ.get("BOOK_NAME", "")
            _invoke_trigger(
                {"source": "manual", "book": book_name, "phase": "3"},
                f"Phase 3 for book {book_name}",
            )
        # NOTE: dedup gate blocked (awaiting human review) — do NOT schedule
        # teardown here. The nat_teardown cron Lambda will tear NAT down once the
        # queue is empty + no container is running; a pending dedup review simply
        # means NAT may idle until the cron's demand check next finds it idle.

        # Check for other books in the per-book queue — trigger next, skip teardown
        next_book = _get_next_pending_book()
        if next_book:
            logger.info(
                "Next book in queue: %s — triggering Phase 2, keeping networking up",
                next_book,
            )
            _invoke_trigger(
                {"source": "manual", "book": next_book, "phase": "2"},
                f"Phase 2 for the next book {next_book}",
            )
        else:
            # Event-driven: tell the trigger Phase 2 is done so it drains any
            # content parked while this run was busy.
            _invoke_trigger_phase_complete("2")


def _post_process_phase3(phase_script: str) -> str:
    """After Phase 3: the durable repair, the provenance gate, the book's end; the lock is freed
    after them (task 1.3) and before the next book is triggered. Returns the book's outcome
    (``_OUTCOME_COMPLETE`` or ``_OUTCOME_HELD``: a validation problem, retried or quarantined, or
    a provenance hold) so the completion notice says what really happened."""
    outcome = _OUTCOME_COMPLETE
    # Phase 3 complete. The lock is released only AFTER the S3-side repair and the provenance
    # gate below (task 1.3): released first, another task could start and download the
    # records while they are being rewritten.
    # DURABLE referential repair + validation: run it HERE (after _final_sync, against S3) — NOT
    # only inside phase3 main(). The in-main() enforcement ran before the final local->S3 sync,
    # so its S3-side down-bind repair was clobbered by the sync and it audited a local tree that
    # lacks output/content (events) -> false EventID danglers. Post-sync S3 is the authoritative,
    # complete corpus; repairing it now makes the fix durable and the audit truthful.
    try:
        check = _phase3_durable_referential_fix()
        # FIRST: nothing after this (the provenance gate may raise) can skip them
        if check.validated:
            _quarantine_records(check)
        if check.problem:
            outcome = _OUTCOME_HELD
        if check.problem and _retry_or_quarantine_book(check):
            _offramp_doc_needs_review(check.problem)
        elif not check.problem:
            _clear_validation_failures()
        # After every merge (dedup auto-merge, bibliography reconcile, review-UI merges): the book
        # is "done" only if its provenance holds - in gate mode block, held for review instead.
        # the corpus the fix refreshed is reused; if its refresh failed, the gate refreshes itself
        held = _phase_end_held(
            _provenance_gate("3", refresh=not check.refreshed), "Phase 3"
        )
        if check.problem:
            pass  # retried, or quarantined and held for the operator, above
        elif held:
            outcome = _OUTCOME_HELD
            _offramp_doc_needs_review("provenance validation failed after Phase 3")
        else:
            _advance_doc_lifecycle("3")  # doc# -> done (multi-doc; terminal)
        if not check.problem:
            # done either way: a provenance off-ramp goes to human review, not to an automatic
            # rerun (nor to a rerun for its sources, D37-5). A book with a validation problem
            # keeps its row: retried, or held for the operator.
            _finish_own_enrich_row(wait_for_sources=not held)
    finally:
        # released even if the repair or the gate raises (D10; the enrich row then stays
        # queued for the reconcile), and before the next book is triggered: it needs the lock
        _remove_lock(phase_script)
    # the outcome is known: a finished book's completion notice carries the URL finds; a held or
    # retried one has no completion notice, so its pending finds are said here. Known gaps (both
    # leave the finds pending, never lost: the next run's notice names them): an exception above
    # skips this, but its own failure alert stops the task; an undelivered completion notice
    # is logged as alert.publish_failed with its full text
    _notify_url_review_pending(outcome)
    next_enrich = _get_next_pending_enrich()
    if next_enrich:
        logger.info(
            "Next book for enrichment: %s — triggering Phase 3, keeping networking up",
            next_enrich,
        )
        # the trigger tries each queued book until one launches (one may be running in
        # another task: naming only the first left the rest for the hourly reconcile); the
        # rows stay until each book's own task succeeds (task 1.2)
        _invoke_trigger(
            {"source": "enrich-next"}, "launch the next queued Phase 3 book"
        )
    return outcome


def _config_or_empty() -> dict:
    """config.yaml, or {} (the callers' defaults apply) if it cannot be read."""
    try:
        from src.utils.config import load_config

        return load_config() or {}
    except Exception as e:  # noqa: BLE001 - a default is safer than stopping the chain
        observe(
            "config",
            "unreadable",
            status="warn",
            err=e,
            note="using defaults",
        )
        return {}


def _cache_table_name() -> str:
    from src.utils.aws_clients import cache_table_name

    return cache_table_name()


_table_build_lock = threading.Lock()


def _cache_table() -> Any:
    """The api-cache table (queues, leases, locks, manifests): the ONE handle builder of this
    module, with the one name rule (``aws_clients.cache_table_name``). While the SIGTERM handler
    runs the client has short timeouts and no retries (``_SIGTERM_DDB_CONFIG``): one hung call
    must not use up ECS's 30 s StopTimeout."""
    scoped = getattr(_step, "active", False)
    if scoped and getattr(_step, "table", None) is not None:
        return _step.table  # one table per bounded SIGTERM step, reused within it
    with (
        _table_build_lock
    ):  # boto3's default-session resource builder is not thread-safe
        if _sigterm_running.is_set():
            from botocore.config import Config

            table = get_dynamo_table(
                _cache_table_name(),
                region=REGION,
                client_config=Config(**_SIGTERM_DDB_CONFIG),
            )
        else:
            table = get_dynamo_table(_cache_table_name(), region=REGION)
    if scoped:
        _step.table = table
    return table


def _next_lookup_failed(kind: str, e: Exception) -> None:
    """The next-book lookup failed: counted, with what it costs and what to check."""
    observe_warn_counted(
        "queue",
        "next_book_lookup_failed",
        key=(kind, type(e).__name__),
        kind=kind,
        error=type(e).__name__,
        note=f"could not read the Phase {'2' if kind == 'parsed' else '3'} queue, so no next "
        "book was triggered by this task and OpenSERP was left running; the hourly reconcile "
        "starts any queued book. Check the task role's dynamodb:Scan on the cache table",
    )


def _get_next_pending_book() -> Optional[str]:
    """The next book waiting for Phase 2 (all scan pages; src/utils/pending_queue), '' when none,
    None when the queue could not be read (said)."""
    from src.utils import pending_queue

    try:
        return pending_queue.next_book(_cache_table(), "parsed")
    except (
        Exception
    ) as e:  # noqa: BLE001 - unknown, not "none": the callers fail closed
        _next_lookup_failed("parsed", e)
    return None


def _get_next_pending_enrich() -> Optional[str]:
    """The next book waiting for Phase 3, other than the one this task runs; '' when none, None
    when the queue could not be read (said)."""
    from src.utils import pending_queue

    try:
        return pending_queue.next_book(
            _cache_table(),
            "enrich",
            exclude=os.environ.get("BOOK_NAME", ""),
            retry_minutes=pending_queue.defer_retry_minutes(_config_or_empty()),
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - unknown, not "none": the callers fail closed
        _next_lookup_failed("enrich", e)
    return None


def _finish_own_enrich_row(wait_for_sources: bool = True) -> None:
    """Phase 3 succeeded for this book: remove ITS OWN queue row (task 1.2). Before, the row of
    the NEXT book was deleted when it was triggered, so a failed book was never retried. A book
    whose sources (NARA, archive.org, Gutenberg) were down keeps its row, deferred to run again
    (D37-5, ``_wait_for_sources``).
    """
    book = os.environ.get("BOOK_NAME", "")
    if not book:
        return
    from src.utils import pending_queue

    if wait_for_sources and _wait_for_sources(book):
        return
    try:
        pending_queue.finish(_cache_table(), "enrich", book)
        observe(
            "queue",
            "enrich_done",
            status="ok",
            book=book,
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - a leftover row only means one extra (idempotent) run
        observe_warn(
            "queue",
            "enrich_done_failed",
            note="the finished book's pending#enrich# row was not removed; the reconcile may "
            "run Phase 3 for it once more (harmless). Delete the row if it repeats",
            book=book,
            error=type(e).__name__,
        )


def _wait_for_sources(book: str) -> bool:
    """D37-5: note each source's outage (``source_outages``, alerting one down for 3 days); when
    one was down this run, defer the book's row ``source_outage`` (run again after
    ``queue.source_outage_retry_hours``, no limit) and give the attempt back. True when deferred.
    Never raises: on an error the row is finished as before (the next run of the book retries).
    """
    from src.utils import pending_queue, source_outages

    run = _phase_results().get("service_outages") or {}
    down = source_outages.down_sources(run)
    try:
        table = _cache_table()
        now = time.time()
        since = source_outages.record(table, run, now)
        source_outages.alert_long_outages(table, since, book, now)
        down = source_outages.hold_sources(table, since, book, now)  # not the stopped
        if not down:
            return False
        names = ", ".join(source_outages.SOURCES[s] for s in down)
        cause = pending_queue.defer(
            table, book, "source_outage", f"{names} did not answer for some citations"
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - finishing the row is the old, safe behaviour
        observe_warn(
            "queue",
            "source_wait_failed",
            book=book,
            error=type(e).__name__,
            note="the book's sources were not all reached, but it could not be queued to run "
            "again; its citations are searched on its next run. Check the task role's "
            "DynamoDB access to the api-cache table",
        )
        return False
    if cause != "source_outage":
        return False
    _mark_task(given_back=True)  # its attempts start again (pending_queue.defer)
    observe(
        "queue",
        "waits_for_sources",
        status="ok",
        book=book,
        sources=",".join(down),
        retry_h=pending_queue.source_outage_retry_hours(),
    )
    return True


def _mark_watchdog_stop() -> None:
    global _watchdog_stop
    _watchdog_stop = True


def _mark_attempt_claimed() -> None:
    global _attempt_claimed
    _attempt_claimed = True
    # the trigger Lambda gives the attempt back for a task killed by an outside stop before it
    # could (task 1.1b); it must know this task, and not an earlier one, counted it
    _mark_task(claimed=True, book=os.environ.get("BOOK_NAME", ""))


def _attempt_counts() -> None:
    """This task's claimed attempt is now a counted failure: neither this task (a later SIGTERM)
    nor the trigger Lambda (an outside stop) may give it back (1.2b follow-up). No-op when nothing
    is claimed (never claimed, or already given back by a deferral)."""
    global _attempt_claimed, _phase_failed
    if not _attempt_claimed:
        return
    _attempt_claimed, _phase_failed = False, True
    if not _mark_task(claimed=False) and os.environ.get("ECS_TASK_ID"):
        observe_error(
            "queue",
            "attempt_counted_unmarked",
            book=os.environ.get("BOOK_NAME", ""),
            note="the stop marker still says claimed: if ECS stops this task from outside, the "
            "trigger may give this failed attempt back (one extra retry). Check the task "
            "role's DynamoDB access",
        )


_attempt_of: dict = (
    {}
)  # this task's Phase 3 attempt {"n", "cap"} (the step-failure notice)


def _claim_enrich_attempt() -> bool:
    """A Phase 3 task is starting: count this attempt on the book's queue row FIRST (task 1.2;
    owner decision D8c-2). The row stays until the run succeeds (_finish_own_enrich_row), so any
    other ending - crash, preflight abort, SIGTERM, gate failure - leaves the book queued for the
    hourly reconcile, and the count bounds the retries. Returns False when the cap is passed:
    the caller must not run (the row is deferred "failure", never dropped, and an alert gives
    the resume command). A stop that is not the book's fault gives the attempt back
    (_queue_followup, task 1.2b)."""
    book = os.environ.get("BOOK_NAME", "")
    if not book or "phase3" not in _current_phase_script:
        return True  # unscoped / other phases: not queue-managed here
    from src.utils import pending_queue
    from src.utils.config import load_config

    try:
        cap = pending_queue.max_attempts(load_config())
    except Exception:  # noqa: BLE001 - the default cap still applies
        cap = pending_queue.DEFAULT_MAX_ATTEMPTS
    try:
        attempts, allowed = pending_queue.claim_attempt(
            _cache_table(), book, cap, task_id=os.environ.get("ECS_TASK_ID", "")
        )
    except Exception as e:  # noqa: BLE001 - not counting must not stop a run
        observe_warn(
            "queue",
            "claim_failed",
            note="this Phase 3 attempt was not counted, so a failure will not be retried "
            "automatically. Re-trigger Phase 3 by hand if it fails",
            book=book,
            error=type(e).__name__,
        )
        return True
    if allowed:
        _mark_attempt_claimed()
        _attempt_of["n"], _attempt_of["cap"] = attempts, cap
        observe(
            "queue",
            "enrich_attempt",
            status="ok",
            book=book,
            attempt=attempts,
            max=cap,
        )
        return True
    steps = _failed_steps_of(book)
    observe_error(
        "queue",
        "enrich_deferred",
        note=(
            f"Run `{pending_queue.RESUME_COMMAND} {book}` after fixing the cause (earlier "
            f"alerts): Phase 3 failed {cap} times, so the book is deferred, not retried"
            + (f". Last failed step(s): {steps}" if steps else "")
        ),
        failed_steps=steps or "unknown",
        book=book,
        cause="failure",
        attempts=attempts - 1,
    )
    return False


def _failed_steps_of(book: str) -> str:
    """The steps that failed in ``book``'s last run, from its queue row ('' if unknown)."""
    from src.utils import pending_queue

    try:
        steps = pending_queue.failed_steps(_cache_table(), book)
        return ", ".join(steps[:4]) + (
            f" (+{len(steps) - 4})" if len(steps) > 4 else ""
        )
    except Exception:  # noqa: BLE001 - the hold alert goes out without them
        return ""


def _hold_book_for_dedup_review(reason: str) -> None:
    """The dedup gate stopped this book (D26-1): queue it for Phase 3, held until "Mark complete"
    in the Dedup Review UI. That release resumes each held book as its own named Phase 3 run. Never
    raises (the run is on its way to exit)."""
    book = os.environ.get("BOOK_NAME", "")
    if not book:
        observe_warn(
            "queue",
            "dedup_hold_no_book",
            note="the dedup gate stopped a run with no BOOK_NAME, so nothing was queued for the "
            "review release; re-trigger Phase 3 for each book after the review",
        )
        return
    from src.utils import pending_queue

    try:
        held = pending_queue.hold_for_review(_cache_table(), book, reason)
    except Exception as e:  # noqa: BLE001 - alerted with the way out
        observe_error(
            "queue",
            "dedup_hold_failed",
            note=f"the book could not be queued for the review release ({type(e).__name__}); "
            f"after the review, trigger Phase 3 for {book} by hand",
            book=book,
            error=type(e).__name__,
        )
        return
    if not held:
        observe(
            "queue",
            "dedup_hold_kept",
            status="ok",
            book=book,
            note=(
                "the book's queue row is already held for another cause; Mark "
                "complete does not release it (see scripts/resume_book.py list)"
            ),
        )
        return
    observe(
        "queue",
        "dedup_hold",
        status="ok",
        book=book,
        note="queued for Phase 3, held until the Dedup Review is marked complete",
    )


def _queue_followup(cause: str, reason: str) -> str:
    """A Phase 3 run stopped for ``cause`` (src/utils/pending_queue.CAUSES), not counted as a
    failure (owner 2026-11-18, decision 4(b)): defer the book's queue row, give this attempt back,
    and return the sentence the stop alert ends with (what happens next). Other phases are not
    queue-managed here: "re-trigger". Never raises."""
    book = os.environ.get("BOOK_NAME", "")
    not_queued = _next_step_without_queue(book)
    if not_queued:
        return not_queued
    from src.utils import pending_queue

    try:
        deferred = pending_queue.defer(
            _cache_table(),
            book,
            cause,
            reason,
            pending_queue.max_connectivity_deferrals(_config_or_empty()),
            pending_queue.max_funding_deferrals(_config_or_empty()),
            alert=False,  # the caller's failure notice (_notify_failure) is this hold's alert
        )
    except Exception as e:  # noqa: BLE001 - the caller is on its way to exit
        observe_error(
            "queue",
            "enrich_defer_failed",
            book=book,
            cause=cause,
            err=type(e).__name__,
            note="the book could not be marked deferred, so this attempt still counts; its queue "
            "row stays and the hourly reconcile retries it. Check the task role's DynamoDB access",
        )
        _attempt_counts()  # as the alert says: this attempt counts (no later give-back)
        return (
            "The book could not be marked deferred, so this attempt still counts; its queue "
            "row stays and the hourly reconcile retries it"
        )
    if not deferred:
        observe(
            "queue",
            "enrich_not_queued",
            status="warn",
            book=book,
            cause=cause,
            note="no queue row (claim failed or a duplicate task finished it)",
        )
        return "The book has no Phase 3 queue row, so re-trigger the phase for it"
    _give_back_own_attempt()
    observe(
        "queue",
        "enrich_deferred",
        status="ok",
        book=book,
        cause=deferred,
        reason=reason,
    )
    return pending_queue.deferred_next_step(book, cause, deferred, reason)


def _next_step_without_queue(book: str) -> str:
    """The alert's next step for a stop that is not a queued Phase 3 book, else ""."""
    source = os.environ.get("CONVERT_KEY") or os.environ.get("VIDEO_KEY") or ""
    if _is_import(_current_phase_script) and source:
        # a Phase 0 import has no queue row: name the upload to repeat (owner 2026-11-20)
        return (
            "Then re-upload the same file under the same name (it keeps its book slug) to "
            f"s3://{BUCKET}/{source[:200]}"
        )
    if "phase0_ocr_crosscheck" in _current_phase_script and book:
        from src.ingestion.ocr_chunk_manifest import redrive_command

        return "Then re-drive the OCR merge: " + redrive_command(book)
    if book and "phase2" in _current_phase_script and _phase2_still_queued(book):
        return (
            "It stays on the Phase 2 queue: the trigger's scheduled check launches it again "
            "once the cause is cleared (for credit: once the balance is over the floor). No "
            "re-trigger is needed"
        )
    if not book or "phase3" not in _current_phase_script:
        return "Then re-trigger the phase for this book"
    return ""


def _phase2_still_queued(book: str) -> bool:
    """True when the book's Phase 2 queue row (``pending#parsed#<book>``) still exists, with keys
    or as a keys-less marker: a run that stops before its work is durable leaves it
    (``_settle_manifest_claim`` removes it only then), and the trigger's scheduled reconcile
    relaunches the book from it. Any doubt (unreadable) is False: the alert then says to
    re-trigger, which is never wrong."""
    try:
        item = _cache_table().get_item(Key={"cache_key": f"pending#parsed#{book}"})
    except Exception:  # noqa: BLE001 - the caller is on its way to exit
        return False
    return bool(item.get("Item"))


def _defer_on_stop_cause(returncode: int) -> str:
    """The phase script exited with a src/utils/stop_cause code: defer (Grok funds,
    connectivity) or hold (data corruption) instead of counting a failure, and return what
    happens next for the failure notice. A step failure (82) is counted and retried. Other
    codes: nothing (the attempt counts), ''."""
    from src.utils import stop_cause

    if returncode == stop_cause.EXIT_STEP_FAILED:
        results = _phase_results()
        failed = [str(x) for x in (results.get("errored_sources") or [])]
        # steps whose requests the batch rounds set aside: unfinished, named like a failure
        failed += [str(x) for x in (results.get("pending_sources") or [])]
        steps = ", ".join(failed[:4]) + (
            f" (+{len(failed) - 4})" if len(failed) > 4 else ""
        )
        _record_failed_steps(failed)
        # what happens next goes FIRST: the alert note is capped at 300 characters
        return (
            f"Phase 3 did not finish: {_retry_sentence()}. Work already saved is kept. "
            f"Failed step(s): {steps or 'unknown'}"
        )
    cause = stop_cause.cause_for_exit(returncode)
    if not cause:
        return ""
    reason = f"the phase exited {returncode} ({cause})"
    stop = stop_cause.read_stop(_STOP_DETAIL)
    if stop.get("cause") == cause and stop.get("detail"):
        # e.g. "openserp: 5 consecutive failed searches ...": the queue waits longer for it
        reason = " ".join(stop["detail"].split())[:200]
    if returncode == stop_cause.EXIT_DATA_CORRUPT:
        reason = _alert_data_corruption()
    # the hold's one message is the run's failure notice (_notify_failure: book state + next step),
    # so _queue_followup sends no hold alert of its own
    return _queue_followup(cause, reason)


def _record_failed_steps(steps: list) -> None:
    """Keep the failed steps on the book's queue row (the cap hold and `resume_book.py list`
    name them). Never raises."""
    book = os.environ.get("BOOK_NAME", "")
    if not book or not steps or "phase3" not in _current_phase_script:
        return
    from src.utils import pending_queue

    try:
        pending_queue.record_failed_steps(_cache_table(), book, steps)
    except Exception as e:  # noqa: BLE001 - the alert still names them
        observe(
            "queue",
            "failed_steps_not_recorded",
            status="warn",
            book=book,
            err=type(e).__name__,
        )


def _retry_sentence() -> str:
    """What happens to the book after this counted failure: retried, or - on the last allowed
    attempt - held at the next start (so the operator knows now, not a run later)."""
    n, cap = _attempt_of.get("n"), _attempt_of.get("cap")
    if not n or not cap:
        return "it stays queued and is retried (attempt-capped)"
    if n >= cap:
        book = os.environ.get("BOOK_NAME", "")
        from src.utils import pending_queue

        return (
            f"this was the LAST attempt ({n} of {cap}): the book is held at its next start - "
            f"fix the cause, then run `{pending_queue.RESUME_COMMAND} {book}`"
        )
    return f"it stays queued and is retried (attempt {n} of {cap})"


def _alert_data_corruption() -> str:
    """Alert loudly that the book's own stored data stopped Phase 3 (exit 83): name only the
    corrupt step(s) and their (truncated) error, so the operator can find the record. Returns
    the queue reason."""
    steps, detail = _corruption_summary(_phase_results())
    observe_error(
        "phase",
        "data_corrupt",
        note=(
            f"DATA CORRUPTION stopped Phase 3 step(s) {steps}: a stored record could not be "
            "read. A retry cannot fix it, so the book is held and its corpus stays unrepaired "
            "until resumed. Repair or delete the record named in the error, then resume the book"
        ),
        steps=steps,
        error=detail,
        book=os.environ.get("BOOK_NAME", ""),
    )
    return f"data corruption in step(s) {steps}"


def _corrupt_steps(stats: dict) -> dict:
    """{step: its (truncated) error} of the steps that stopped on a corrupt record."""
    return {
        n: str(s.get("error", ""))[:120]
        for n, s in stats.items()
        if isinstance(s, dict) and s.get("corrupt")
    }


def _corrupt_record_names(found: list) -> list:
    """Up to 10 corrupt record names, then how many more there are."""
    names = [str(r) for r in found[:10]]
    if len(found) > 10:
        names.append(f"... {len(found) - 10} more in .phase_results.json")
    return names


def _corruption_summary(results: dict) -> "tuple[str, str]":
    """(the corrupt steps, the detail: each step's error and up to 10 record names)."""
    bad = _corrupt_steps(results.get("source_stats") or {})
    records = _corrupt_record_names(results.get("corrupt_records") or [])
    steps = ", ".join(bad) or ("skipped records" if records else "unknown")
    parts = [f"{n}: {err}" for n, err in bad.items()]
    if records:
        parts.append(f"records: {', '.join(records)}")
    return steps, "; ".join(parts)[:400]


def _dedup_has_no_pending() -> bool:
    """Check if dedup reports have zero duplicates requiring review.

    Returns True ONLY when every expected report exists, parses, and reports
    zero duplicate groups. A missing or unparseable report returns False
    (fail-safe: do NOT silently auto-proceed on a detection failure — that
    conflates "no duplicates" with "detection broke"). Callers that need to
    distinguish those cases should use _dedup_gate_decision().
    """
    for subdir in ["people", "people_groups", "places", "equipment"]:
        report = WORKDIR / "output" / subdir / "duplicate_report.json"
        if not report.exists():
            # Missing report = detection did not produce output for this type.
            # Fail safe: treat as "pending" so we block/alert rather than skip.
            logger.warning(
                "Dedup report missing for %s — not treating as no-pending", subdir
            )
            return False
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("Dedup report unreadable for %s: %s", subdir, e)
            return False
        if data.get("duplicate_groups", 0) > 0:
            return False
    return True


def _count_entities() -> int:
    """Count entity files across dedup-relevant types (proxy for run size)."""
    total = 0
    for subdir in ["people", "people_groups", "places", "equipment"]:
        d = WORKDIR / "output" / subdir
        if d.exists():
            total += sum(1 for _ in d.glob("*.json"))
    return total


def _dedup_gate_decision(dedup_ok: bool) -> tuple:
    """Decide how the dedup gate should proceed and why.

    Returns (action, reason) where action is one of:
      - "auto_proceed": detection ran, all reports present + zero groups → safe.
      - "block": duplicates pending, OR detection failed/reports missing, OR a
        suspicious zero (many entities but zero groups) → require human review.
    Never silently auto-proceeds on a detection failure or a suspicious zero.
    """
    if not dedup_ok:
        return "block", "dedup detection failed — blocking for human review"
    if not _dedup_has_no_pending():
        return (
            "block",
            "duplicate groups pending review (or a report missing/unreadable)",
        )
    # All reports present, parsed, zero groups. Guard against silent detection
    # under-performance: a large corpus finding zero ambiguous groups is
    # suspicious and should be reviewed, not auto-skipped.
    entity_count = _count_entities()
    threshold = int(os.environ.get("DEDUP_ZERO_SUSPICION_THRESHOLD", "500"))
    if entity_count >= threshold:
        return (
            "block",
            f"zero duplicate groups across {entity_count} entities (>= {threshold}) "
            "— suspicious, blocking for human review",
        )
    return "auto_proceed", f"zero duplicate groups across {entity_count} entities"


def _dedup_gate_message(action: str, reason: str, held_by: tuple) -> str:
    """The gate notice: the decision, and what to do - the provenance report, or (a block for
    review) the Dedup Review UI deep link, so the operator can act without hunting for it.
    """
    message = f"Dedup gate: {action}\nReason: {reason}\nBucket: {BUCKET}"
    if "provenance" in held_by:
        message += (
            "\n\nPhase 3 is held: records cite source content that is not where they say "
            "(see the report in the reason). Fix the extraction and re-run Phase 2, or set "
            "PROVENANCE_GATE=warn to release it."
        )
    dedup_url = os.environ.get("DEDUP_REVIEW_URL", "")
    if action != "auto_proceed" and "dedup" in held_by and dedup_url:
        message += f"\n\nPhase 3 is blocked until this is reviewed.\nDedup Review UI: {dedup_url}"
    return message


def _notify_dedup_gate(action: str, reason: str, held_by: tuple = ("dedup",)) -> None:
    """Notify (non-blocking) on the Phase-3 gate decision, incl. auto-proceed. ``held_by`` (from
    _phase3_gate_decision) picks the subject and the action link: the Dedup Review UI for dedup,
    the report for provenance."""
    topic_arn = os.environ.get("NOTIFICATION_TOPIC_ARN", "")
    if not topic_arn:
        observe(
            "dedup_gate",
            "notify",
            status="ok",
            action=action,
            delivered="no",
            reason="no_topic_arn",
        )
        return
    subject = (
        "WWII Pipeline: dedup auto-proceed"
        if action == "auto_proceed"
        else f"WWII Pipeline: {' + '.join(held_by) or 'dedup'} review needed"
    )
    try:
        message = _dedup_gate_message(action, reason, held_by)
        if not publish_alert(subject, message, topic_arn=topic_arn, attempts=3):
            raise RuntimeError("publish_alert returned False")
        sns = boto3.client(
            "sns", region_name=REGION
        )  # read-only: list the subscriptions
        # Observability: a publish to a topic with NO confirmed subscriber "succeeds" but reaches
        # no inbox — a clean "dedup auto-proceed" then looks identical to a broken notifier. Emit a
        # greppable OBSERV stating the outcome AND whether it will actually be delivered.
        delivered = _topic_has_confirmed_sub(sns, topic_arn)
        observe(
            "dedup_gate",
            "notify",
            status="ok",
            action=action,
            delivered=("yes" if delivered else "no_confirmed_subscriber"),
            topic=topic_arn.rsplit(":", 1)[-1],
        )
        if not delivered:
            observe_warn(
                "dedup_gate",
                "notify_undelivered",
                action=action,
                topic=topic_arn.rsplit(":", 1)[-1],
                note=(
                    "published but the topic has NO confirmed subscriber; no email/alert will "
                    "arrive (set aws.notification_email / confirm a subscription on "
                    "NOTIFICATION_TOPIC_ARN)"
                ),
            )
    except Exception as e:  # noqa: BLE001 - non-blocking: the gate decision stands
        observe(
            "dedup_gate",
            "notify_failed",
            status="warn",
            action=action,
            err=type(e).__name__,
            note=(
                "the gate decision stands but nobody was told; check SNS publish "
                "access on NOTIFICATION_TOPIC_ARN (a held book shows in the Dedup "
                "Review UI)"
            ),
        )


def _notify_url_review_pending(outcome: str = _OUTCOME_HELD) -> None:
    """For a Phase 3 run that did NOT complete (held, or retried): tell the operator that
    TEXTUAL fetch-finds still await human review, with the URL Review UI link. A completed run
    never sends this: its completion notice carries the count and the link (``_phase3_section``,
    ``_phase3_next_line``). Called from ``_post_process_phase3`` once the outcome is known.
    Non-blocking and fail-safe; never raises."""
    if outcome == _OUTCOME_COMPLETE:
        return  # folded into the completion notice: one message for a finished book
    topic_arn = os.environ.get("NOTIFICATION_TOPIC_ARN", "")
    if not topic_arn:
        return
    try:
        from src.enrichment.fetch_review import list_pending

        count = len(list_pending())
        if count <= 0:
            observe(
                "urlreview",
                "pending",
                status="ok",
                count="0",
                note="no review email",
            )
            return
        book = _book_for_notice()
        message = (
            f"{count} URL find(s) await human review for {book}.\n"
            f"This Phase 3 run did NOT complete (outcome: {outcome}; its own hold or retry "
            "alert says why), so there is no completion summary. The finds are still "
            "pending: review them whenever you like, they do not block the book.\n"
            f"Bucket: {BUCKET}\n\n"
            "These are Grok-confirmed primary-source finds (wayback/NARA/archive.org/Gutenberg). "
            "Affirm to promote a URL into Phase-0/1 ingestion (like an uploaded source), or reject "
            "to mark it 'won't do'."
        )
        review_url = os.environ.get("URL_REVIEW_URL", "")
        if review_url:
            message += f"\n\nURL Review UI: {review_url}"
        noun = "find awaits" if count == 1 else "finds await"
        if publish_alert(
            f"WWII Pipeline: {count} URL {noun} review ({book})",
            message,
            topic_arn=topic_arn,
            attempts=3,
        ):
            observe(
                "urlreview",
                "pending",
                status="ok",
                count=count,
                note="notification sent",
            )
    except (
        Exception
    ) as e:  # noqa: BLE001 - a notification must never break Phase-3 completion
        logger.warning("Failed to send URL-review notification: %s", e)


def _run_dedup_detection() -> None:
    """Run duplicate detection scripts after Phase 2."""
    from src.dedup.merge import set_deletion_callback

    set_deletion_callback(track_deletion)
    _reclassify_military_units()
    _cleanup_entity_indexes()
    _migrate_exclusions_to_dynamo()
    _download_dedup_data()
    _reconcile_bibliography_full_corpus()
    try:
        _execute_dedup_scripts()
    finally:
        # D26-3: each book's manifest names the survivor of every record this step merged away.
        # Bibliography is shared: Phase 3 downloads it in full, so its manifest is not read.
        from src.utils.aws_clients import get_dynamo_table
        from src.utils.book_manifest import BookManifest, flush_moves

        flush_moves(BookManifest(dynamo_table=get_dynamo_table()))
    _maybe_generate_surname_report()


def _maybe_generate_surname_report() -> None:
    """Growth-triggered, human-gated corpus-frequency surname suggestion report.
    Regenerates only when the people corpus grew past the configured threshold.
    Suggestion-only — never edits the curated surname table. Fail-safe."""
    try:
        from src.dedup.surname_report import maybe_generate
        from src.utils.config import load_config

        maybe_generate(WORKDIR / "output" / "people", load_config())
    except Exception as e:  # noqa: BLE001 - report is best-effort, never blocks dedup
        observe(
            "dedup",
            "surname_report_skipped",
            status="warn",
            err=type(e).__name__,
            note=(
                "the suggestion report was not regenerated (advisory only; dedup is "
                "unaffected)"
            ),
        )


def _reclassify_military_units() -> None:
    """Reclassify military units from places to groups."""
    try:
        from src.dedup.reclassify_military_units import reclassify

        reclassify(WORKDIR / "output")
    except Exception as e:  # noqa: BLE001 - never blocks dedup, but must be loud
        # Detail (may include paths / record text) stays in CloudWatch; the Slack line gets the type.
        logger.exception("Military unit reclassification failed")
        observe_error(
            "dedup",
            "reclassify_failed",
            error=type(e).__name__,
            book=os.environ.get("BOOK_NAME", ""),
            note="Military units filed as places were NOT moved to groups this run, so dedup "
            "sees them as places. Fix the error (traceback in this task's log), then re-run "
            "the Phase 2 dedup step",
        )


def _cleanup_entity_indexes() -> None:
    """Clean stale index entries before dedup."""
    try:
        from src.dedup.cleanup_indexes import cleanup_index

        for entity, name_field in [
            ("people", "name"),
            ("people_groups", "group_name"),
            ("places", "current_name"),
            ("equipment", "common_name"),
        ]:
            entity_dir = WORKDIR / "output" / entity
            if entity_dir.exists():
                cleanup_index(entity_dir, name_field, dry_run=False)
    except Exception as e:  # noqa: BLE001 - never blocks dedup, but must be loud
        logger.exception("Index cleanup failed")
        observe_error(
            "dedup",
            "index_cleanup_failed",
            error=type(e).__name__,
            book=os.environ.get("BOOK_NAME", ""),
            note="Stale entity index entries were NOT removed before dedup, so dedup may "
            "compare against records that no longer exist. Fix the error (traceback in this "
            "task's log), then re-run the Phase 2 dedup step",
        )


def _migrate_exclusions_to_dynamo() -> None:
    """Migrate local exclusion files to DynamoDB (one-time, idempotent)."""
    try:
        from src.dedup.exclusions import migrate_local_to_dynamo

        logger.info("Migrating dedup exclusions to DynamoDB")
        s3_migrate = _s3_client()
        migration_files = [
            "output/people/not_duplicates.json",
            "output/places/not_duplicates.json",
            "output/people_groups/not_related.json",
            "output/equipment/not_duplicates.json",
        ]
        for key in migration_files:
            _download_s3_file(s3_migrate, key, optional=True)
        for entity, subdir in [
            ("people", "people"),
            ("places", "places"),
            ("groups", "people_groups"),
            ("equipment", "equipment"),
        ]:
            entity_dir = WORKDIR / "output" / subdir
            if entity_dir.exists():
                migrate_local_to_dynamo(entity, entity_dir)
    except Exception as e:
        logger.warning("Exclusion migration failed: %s", e)


def _download_dedup_data() -> None:
    """Download entity files needed for cross-book dedup comparison."""
    s3 = _s3_client()
    dedup_files = [
        "output/people/index.json",
        "output/people_groups/index.json",
        "output/places/index.json",
        "output/equipment/index.json",
    ]
    for key in dedup_files:
        _download_s3_file(s3, key, optional=True)
    for prefix in [
        "output/people/",
        "output/people_groups/",
        "output/places/",
        "output/equipment/",
    ]:
        _download_s3_prefix_skip_existing(s3, prefix)
    d, s = _download_s3_prefix_skip_existing(s3, "output/content/")
    logger.info(
        "Dedup: downloaded entity + event files (%d event files, %d skipped)",
        d,
        s,
    )


def _reconcile_bibliography_full_corpus() -> None:
    """Full-corpus bibliography reconcile — runs ONCE after all Phase-2 book tasks finish.

    Phase-2 tasks write per-writer shards ``bib_<hash>__<writer>.json`` (concurrent-safe on the
    shared ``output/bibliography/`` S3 prefix) and only reconcile their OWN local shards. The
    mentions produced by DIFFERENT concurrent tasks for the same citation live in separate shards
    on S3 and are not unioned until something sees the WHOLE dir. The dedup phase is that moment:
    download the complete bibliography dir, collapse every shard into the canonical
    ``bib_<hash>.json`` (union mentions + fuzzy near-title dedup), and upload the result. This is
    the rebuild-time step the deterministic-shard scheme (Option B) depends on for correctness —
    without it, scoped reads would drop cross-task mentions. Fail-safe: never breaks dedup.
    """
    try:
        s3 = _s3_client()
        # Clear any stale barrier from a previous run FIRST, so Phase 3 cannot observe an old
        # completion signal and snapshot before THIS run's reconcile finishes. This reconcile
        # produces the cross-book UNION, so it owns the "_all" barrier.
        _clear_reconcile_barrier(s3, key="manifests/reconcile_complete/_all.json")
        _clear_reconcile_barrier(s3, key=_RECONCILE_RUN_MARKER_KEY)
        run_id = _start_reconcile_run(s3)
        n = _download_s3_prefix(s3, "output/bibliography/")
        logger.info("Full-corpus bibliography reconcile: downloaded %d files", n)
        from src.extraction.bibliography import reconcile_bibliography_dir

        bib_dir = WORKDIR / "output" / "bibliography"
        removed: list = []
        held: list = []
        merged_away = reconcile_bibliography_dir(bib_dir, removed=removed, held=held)
        if held:
            observe_error(
                "reconcile",
                "records_held",
                count=len(held),
                examples=",".join(sorted(held)[:5])[:300],
                note="these bibliography records were left out of the merge and left unchanged "
                "(each is named in a schema.not_usable or bib.record_unreadable line above): fix "
                "or restore each, then re-run the reconcile. Everything else merged",
            )
        # Upload the collapsed canonical files; shards were unlinked locally by reconcile, but
        # their S3 copies still exist — remove them so the prefix reflects the canonical set.
        # (a record whose lock timed out raises here: the shards stay, they still hold its data)
        up, _ = s3_sync_up(bib_dir, "output/bibliography")
        _delete_orphaned_bibliography_shards(s3, bib_dir)
        # a record folded into another (same footnote text, near-identical title) is merged away
        # too, under its own canonical name: without this it is downloaded again next run. Its id
        # must resolve first (a pointer to the survivor), else it is kept for the next run.
        from src.extraction.bibliography import record_merge_pointers

        if record_merge_pointers(bib_dir):
            _delete_merged_bibliography_records(s3, bib_dir, removed)
        elif removed:
            observe_error(
                "bib",
                "merged_delete_deferred",
                count=len(set(removed)),
                note="merge pointers were not all stored (see id_aliases.write_failed), so the "
                "merged-away records stay on S3 and are combined again next run",
            )
        logger.info(
            "Full-corpus bibliography reconcile: merged_away=%d, uploaded %d canonical files",
            merged_away,
            up,
        )
        # Publish a completion BARRIER only after the canonical set is fully uploaded + orphan
        # shards removed. Phase 3 waits on this before snapshotting output/bibliography/, closing
        # the race where Phase 3's download preceded the reconcile upload and missed late-arriving
        # (just-reconciled) records. S3 is still the authoritative store — this is a drain/ordering
        # signal, NOT a data queue.
        canonical_count = len(
            [p for p in bib_dir.glob("*.json") if p.name != "index.json"]
        )
        _publish_reconcile_barrier(
            s3,
            canonical_count=canonical_count,
            key="manifests/reconcile_complete/_all.json",
            run_id=run_id,
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - reconcile is best-effort, never blocks dedup
        logger.warning("Full-corpus bibliography reconcile failed: %s", e)
        observe_error(
            "reconcile",
            "failed",
            note=(
                "the full-corpus bibliography reconcile failed, so no barrier was published: the "
                "next Phase 3 waits out RECONCILE_BARRIER_WAIT_SECS and works on unmerged "
                "bibliography shards. Fix the cause (see this task's log), then re-run the "
                "reconcile (Phase 2 dedup step) before Phase 3"
            ),
            error=type(e).__name__,
        )


# S3 key for the "Phase-2 dedup/reconcile finished publishing bibliography" barrier. Book-scoped so
# concurrent books don't clobber each other's signal.
# Run marker written by the full-corpus reconcile BEFORE it publishes the barrier. The barrier
# body carries the same run_id, so Phase 3 judges freshness by identity (barrier.run_id ==
# marker.run_id) instead of comparing against its own start time — Phase 3 starts AFTER the
# reconcile published, so a time comparison against Phase 3's start rejects a correct barrier.
_RECONCILE_RUN_MARKER_KEY = "manifests/reconcile_complete/_run.json"


def _start_reconcile_run(s3) -> Optional[str]:
    """Record a fresh run_id marker at reconcile start. Returns the id, or None if the marker
    could not be written (Phase 3 then falls back to the timestamp freshness check)."""
    run_id = uuid.uuid4().hex
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=_RECONCILE_RUN_MARKER_KEY,
            Body=json.dumps({"run_id": run_id, "started_at": time.time()}).encode(),
        )
        return run_id
    except Exception as e:  # noqa: BLE001 - must not block dedup
        observe_warn(
            "reconcile",
            "run_marker_write_failed",
            note=(
                "Phase 3 falls back to the timestamp freshness check and may wait out "
                "RECONCILE_BARRIER_WAIT_SECS; check the task role's s3:PutObject on "
                "manifests/ and re-run the dedup phase"
            ),
            error=type(e).__name__,
        )
        return None


_RUN_ID_RE = re.compile(r"[0-9a-f]{32}")  # uuid4().hex


def _parse_barrier_body(obj) -> dict:
    """Decode a barrier S3 object; anything that is not a JSON object yields {} (=> stale)."""
    try:
        body = json.loads(obj["Body"].read().decode())
    except (
        Exception
    ):  # noqa: BLE001 - corrupt/partial write: treat as no usable barrier
        return {}
    return body if isinstance(body, dict) else {}


def _read_run_marker(s3) -> Optional[dict]:
    """Return the reconcile run marker, or None if absent/unreadable/malformed. Anything other
    than a plain 'not there yet' is surfaced so a permissions problem is not silent."""
    try:
        raw = s3.get_object(Bucket=BUCKET, Key=_RECONCILE_RUN_MARKER_KEY)
    except Exception as e:  # noqa: BLE001
        if not is_s3_not_found(e) and not isinstance(e, KeyError):
            observe_warn_counted(
                "reconcile",
                "run_marker_read_failed",
                key=("run_marker_read_failed", type(e).__name__),
                note=(
                    "falling back to the timestamp freshness check; verify the task role "
                    "has s3:GetObject on manifests/reconcile_complete/"
                ),
                error=type(e).__name__,
            )
        return None
    marker = _parse_barrier_body(raw)
    # Validate shapes: the marker is S3 JSON, so a wrong type must degrade to the timestamp path
    # (and never reach logs / comparisons) rather than raise out of the wait loop.
    if not _RUN_ID_RE.fullmatch(str(marker.get("run_id", ""))):
        return None
    started = marker.get("started_at")
    if isinstance(started, bool) or not isinstance(started, (int, float)):
        return None
    return marker


def _judge_barrier(
    s3, body: dict, min_completed_at: float, key: str
) -> "tuple[bool, str]":
    """Decide whether ``body`` is a fresh barrier. Returns (fresh, via) with via in
    {"run_id", "timestamp"}; logs why a barrier was rejected so a timeout is diagnosable.
    """
    completed_at = body.get("completed_at")
    if isinstance(completed_at, bool) or not isinstance(completed_at, (int, float)):
        logger.debug("reconcile barrier %s missing completed_at; ignoring", key)
        return False, "timestamp"
    barrier_id = body.get("run_id")
    if barrier_id is not None and not _RUN_ID_RE.fullmatch(str(barrier_id)):
        barrier_id = None  # malformed: ignore it (never logged), use the timestamp rule
    marker = _read_run_marker(s3) if barrier_id else None
    if marker:
        if marker["run_id"] == barrier_id and completed_at >= marker.get(
            "started_at", 0
        ):
            return True, "run_id"
        observe(
            "reconcile",
            "barrier_run_mismatch",
            status="ok",
            key=key,
            barrier_run_id=str(barrier_id)[:64],
            marker_run_id=str(marker["run_id"])[:64],
            note="ignoring",
        )
        return False, "run_id"
    if completed_at < min_completed_at:
        observe(
            "reconcile",
            "barrier_stale",
            status="ok",
            key=key,
            age_s=round(time.time() - completed_at, 1),
            note="predates task start, ignoring",
        )
        return False, "timestamp"
    return True, "timestamp"


def _reconcile_barrier_key() -> str:
    # `or` (not a get() default): BOOK_NAME is set to "" at startup, which would otherwise yield
    # the nonsense key manifests/reconcile_complete/.json.
    book = os.environ.get("BOOK_NAME") or "_all"
    return f"manifests/reconcile_complete/{book}.json"


def _clear_reconcile_barrier(s3, key: Optional[str] = None) -> None:
    """Delete a stale barrier from a previous run (so Phase 3 cannot observe an old signal)."""
    try:
        s3.delete_object(Bucket=BUCKET, Key=key or _reconcile_barrier_key())
    except Exception as e:  # noqa: BLE001 - best-effort
        observe_warn(
            "reconcile",
            "barrier_clear_failed",
            note=(
                "a previous run's barrier may remain and be mistaken for fresh; check the task "
                "role's s3:DeleteObject on manifests/reconcile_complete/ then re-run dedup"
            ),
            key=key or _reconcile_barrier_key(),
            error=type(e).__name__,
        )


def _publish_reconcile_barrier(
    s3,
    canonical_count: int = -1,
    key: Optional[str] = None,
    run_id: Optional[str] = None,
) -> None:
    """Write the reconcile-complete barrier (records how many canonical files were published so it
    is comparable with Phase 3's download coverage). Best-effort; a failure here must not break
    dedup (Phase 3 falls back to its bounded wait timing out, then proceeds)."""
    barrier_key = key or _reconcile_barrier_key()
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=barrier_key,
            Body=json.dumps(
                {
                    "book": os.environ.get("BOOK_NAME") or "_all",
                    "completed_at": time.time(),
                    "canonical_count": canonical_count,
                    "run_id": run_id,
                    "_schema": "reconcile_barrier_v1",
                }
            ).encode(),
        )
        observe(
            "reconcile",
            "barrier_published",
            status="ok",
            key=barrier_key,
            canonical_count=canonical_count,
        )
    except Exception as e:  # noqa: BLE001
        observe_warn(
            "reconcile",
            "barrier_publish_failed",
            note=(
                "Phase 3 will wait out RECONCILE_BARRIER_WAIT_SECS and proceed with possibly "
                "incomplete bibliography; check s3:PutObject on manifests/ and re-run dedup"
            ),
            key=barrier_key,
            error=type(e).__name__,
        )


def _delete_merged_bibliography_records(s3, bib_dir: Path, removed: list) -> None:
    """Delete the S3 copy of each bibliography record reconcile merged away (its id is on the
    survivor's ``merged_from``). Only names reconcile itself removed, and only when no local file
    of that name came back. A failed delete is an error: the record would return next run.
    """
    import re as _re

    failed = deleted = 0
    for name in sorted(set(removed)):
        if (bib_dir / name).exists():
            continue  # a file of that name is back: it is a record, never deleted
        if not _re.fullmatch(r"bib_[0-9A-Za-z_.-]{1,120}\.json", name):
            observe_error(
                "bib",
                "merged_delete_skipped",
                name=name[:120],
                note="an unexpected file name; its S3 copy is kept and returns next run: check "
                f"output/bibliography/ in s3://{BUCKET} and delete it by hand",
            )
            continue
        deleted += 1
        try:
            s3.delete_object(Bucket=BUCKET, Key=f"output/bibliography/{name}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            observe_error(
                "bib",
                "merged_delete_failed",
                key=f"output/bibliography/{name}",
                err=type(e).__name__,
                note="a merged-away record is still on S3 and returns next run; delete it by "
                "hand (aws s3 rm) or check the task role's s3:DeleteObject",
            )
    observe(
        "bib",
        "merged_deleted",
        status="ok",
        count=(deleted - failed),
        failed=failed,
    )


def _delete_orphaned_bibliography_shards(s3, bib_dir: Path) -> None:
    """Delete S3 bibliography shard objects (``bib_<hash>__<writer>.json``) that reconcile has
    collapsed away — i.e. any S3 key whose basename is not present in the reconciled local dir.
    Keeps the S3 prefix in sync with the canonical set. Fail-safe per key."""
    local_names = {p.name for p in bib_dir.glob("*.json")}
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=BUCKET, Prefix="output/bibliography/"
    ):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            name = key.rsplit("/", 1)[-1]
            # Only ever delete shard-form orphans, never a canonical/other file.
            if "__" in name and name not in local_names:
                try:
                    s3.delete_object(Bucket=BUCKET, Key=key)
                except Exception as e:  # noqa: BLE001 - the others are still cleaned
                    observe_warn_counted(
                        "bibliography",
                        "shard_cleanup_failed",
                        key=("delete",),
                        s3_key=key,
                        error=type(e).__name__,
                        note="An orphan bibliography shard was NOT deleted from S3, so the next "
                        "Phase 3 downloads it again. Delete the named key, or re-run Phase 3",
                    )


def _auto_merge_exact_duplicates() -> None:
    """Auto-merge entity pairs with identical normalized names (no human review needed)."""
    entity_configs = [
        ("people", "PersonID"),
        ("people_groups", "GroupID"),
        ("places", "PlaceID"),
        ("equipment", "EquipmentID"),
    ]
    total = 0
    for subdir, id_field in entity_configs:
        total += _auto_merge_entity_type(WORKDIR / "output" / subdir, id_field)
    if total:
        logger.info("Auto-merged %d exact duplicate entities", total)


def _auto_merge_entity_type(entity_dir: Path, id_field: str) -> int:
    """Auto-merge exact duplicates for one entity type (src/dedup/exact_match: exact names, an exact
    alias, a full-name transliteration with no conflicting fact; owner 2026-11-25, D3). Every other
    group stays in the report for the Dedup Review UI. Returns merge count."""

    report_file = entity_dir / "duplicate_report.json"
    if not report_file.exists():
        return 0
    try:
        report = json.loads(report_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        observe_warn(
            "dedup",
            "report_unreadable",
            entity=entity_dir.name,
            error=type(e).__name__,
            note="The duplicate report could not be read, so no exact duplicates of this "
            "entity were auto-merged. Re-run the Phase 2 dedup step (it rewrites the report)",
        )
        return 0

    # The report stores the list of duplicate groups under "duplicates";
    # "duplicate_groups" is an INT count (not the list). Older/other reports may
    # use "groups". Pick the first key whose value is actually a list — never
    # iterate the int count (that raised 'int' object is not iterable, which
    # failed dedup for every doc and blocked the whole pipeline at the gate).
    groups = None
    groups_key = None
    for candidate in ("duplicates", "duplicate_groups", "groups"):
        value = report.get(candidate)
        if isinstance(value, list):
            groups = value
            groups_key = candidate
            break
    if groups is None:
        return 0
    remaining = []
    merged = 0

    for group in groups:
        got, keep = _auto_merge_group(entity_dir, group, id_field)
        merged += got
        if keep:
            remaining.append(group)  # left for the Dedup Review UI

    report[groups_key] = remaining
    # Keep the INT summary count in lock-step with the pruned list. The dedup GATE
    # (_dedup_has_no_pending) reads the "duplicate_groups" INT, while the review UI reads the
    # "duplicates" LIST. If auto-merge empties the list but leaves a stale count > 0, the gate
    # blocks Phase 3 forever while the UI shows nothing to review (an unresolvable stuck gate).
    # Recompute the count from what actually remains so the two can never diverge.
    if isinstance(report.get("duplicate_groups"), int):
        report["duplicate_groups"] = len(remaining)
    report_file.write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return merged


def _auto_merge_group(entity_dir: Path, group: dict, id_field: str) -> tuple:
    """(merged away, keep in the report) for one duplicate-report group: merged when
    src/dedup/exact_match allows it without a person, else kept for the Dedup Review UI. Members
    already merged away are dropped first; every record is brought to the current schema (a record
    that cannot be used keeps the group); after a partial merge or an error the group keeps only
    the records still on disk; an error merging one group never stops the others (D2-7).
    """
    from src.dedup.exact_match import auto_merge_rule
    from src.dedup.merge import merge_generic

    entity = entity_dir.name
    members: list = []
    try:
        members = _present_members(entity_dir, group)
        if len(members) < 2:
            return 0, False  # nothing left to review: the others were merged away
        records = _auto_merge_records(entity_dir, members)
        if records is None:
            return 0, True
        rule, why = auto_merge_rule(records, entity)
        if rule is None:
            _say_left_for_review(entity, len(members), why)
            return 0, True
        if merge_generic(entity_dir, members, 0, id_field) is None:
            return _prune_group(entity_dir, group, members)  # said by the merge
        observe(
            "dedup",
            "auto_merged",
            status="ok",
            entity=entity,
            rule=rule,
            merged=(len(members) - 1),
        )
        return len(members) - 1, False
    except Exception as e:  # noqa: BLE001 - one group must never stop the dedup step
        observe_error(
            "dedup",
            "auto_merge_group_failed",
            entity=entity,
            files=len(members),
            error=type(e).__name__,
            note="this duplicate group was not (fully) merged and stays in the report for review; "
            "the rest of the dedup step went on. See the traceback logged with this line",
        )
        logger.error("auto-merge group traceback entity=%s", entity, exc_info=True)
        return _prune_group(entity_dir, group, members) if members else (0, True)


def _say_left_for_review(entity: str, files: int, why: str) -> None:
    observe(
        "dedup",
        "auto_merge_skipped",
        status="ok",
        entity=entity,
        files=files,
        reason=why,
        note="left for review",
    )


def _present_members(entity_dir: Path, group: dict) -> list:
    """The group's members whose file is still on disk; the group is cut to them. A member with
    no usable file name is kept (``_auto_merge_records`` says it and keeps the group).
    """
    from src.dedup.merge import member_file_name

    members = [m for m in group.get("people", []) if isinstance(m, dict)]
    present = [
        m
        for m in members
        if not member_file_name(m) or (entity_dir / member_file_name(m)).exists()
    ]
    if len(present) < len(members):
        observe(
            "dedup",
            "auto_merge_member_gone",
            status="ok",
            entity=entity_dir.name,
            gone=(len(members) - len(present)),
            note="already merged away, dropped from its report group",
        )
        group["people"] = present
    return present


def _auto_merge_records(
    entity_dir: Path, members: list
) -> Optional[List[Dict[str, Any]]]:
    """Every member's record brought forward, or None (the group stays for review): a member with
    no usable file name, or a group too big to merge unreviewed, is said here; an unreadable or
    unusable record is said by load_for_merge (checked before any record is read)."""
    from src.dedup.exact_match import MAX_AUTO_GROUP
    from src.dedup.merge import load_for_merge, member_file_name

    if len(members) > MAX_AUTO_GROUP:
        _say_left_for_review(
            entity_dir.name, len(members), f"more than {MAX_AUTO_GROUP} records"
        )
        return None
    names = [member_file_name(m) for m in members]
    if not all(names):
        observe(
            "dedup",
            "auto_merge_member_unnamed",
            status="warn",
            entity=entity_dir.name,
            note=(
                "a duplicate-report member has no usable file name, so its group is "
                "left for review: re-run duplicate detection"
            ),
        )
        return None
    loaded = [load_for_merge(entity_dir / n, entity_dir.name) for n in names]
    records = [r for r in loaded if r is not None]
    return records if len(records) == len(loaded) else None


def _prune_group(entity_dir: Path, group: dict, members: list) -> tuple:
    """After a partial merge: (merged away, keep) with the group cut to the members still on disk,
    so a kept group never names a file the merge already removed (that would alert every run).
    """
    from src.dedup.merge import member_file_name

    kept = [
        m
        for m in members
        if not member_file_name(m) or (entity_dir / member_file_name(m)).exists()
    ]
    group["people"] = kept
    return len(members) - len(kept), len(kept) >= 2


def _extract_coords_from_place(data: dict) -> tuple:
    """Extract (lat, lon) from a place data dict (top level, else ``coordinates``). Returns
    (None, None) if missing or not numbers."""
    lat = _first_of(data, "latitude", "lat")
    lon = _first_of(data, "longitude", "lon", "lng")
    coords = data.get("coordinates")
    if lat is None and isinstance(coords, dict):
        lat = _first_of(coords, "latitude", "lat")
        lon = _first_of(coords, "longitude", "lon")
    if lat is None or lon is None:
        return None, None
    try:
        return float(lat), float(lon)
    except (ValueError, TypeError):
        return None, None  # not a number


def _first_of(data: dict, *keys: str) -> Any:
    """The first truthy value among ``keys`` (the spellings a field has had), else None."""
    return next((data[k] for k in keys if data.get(k)), None)


def _generate_places_coords() -> None:
    """Generate coords.json for cross-book place dedup distance matching."""
    places_dir = WORKDIR / "output" / "places"
    if not places_dir.exists():
        return
    skip = {"index.json", "coords.json", "duplicate_report.json", "not_duplicates.json"}
    coords: dict = {}
    for f in places_dir.glob("*.json"):
        if f.name in skip:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            lat, lon = _extract_coords_from_place(data)
            if lat is not None:
                coords[f.name] = {
                    "lat": lat,
                    "lon": lon,
                    "PlaceID": data.get("PlaceID", ""),
                }
        except (json.JSONDecodeError, OSError) as e:
            observe_warn_counted(
                "places",
                "coords_record_unreadable",
                key=("coords",),
                file=f.name,
                error=type(e).__name__,
                note="A place record could not be read, so it is missing from coords.json (the "
                "map layer). Repair or delete the record; coords.json is rebuilt next run",
            )
    coords_file = places_dir / "coords.json"
    coords_file.write_text(json.dumps(coords), encoding="utf-8")
    logger.info("Generated places coords.json (%d entries)", len(coords))

    # Also store in DynamoDB for cross-run persistence (per-place items)
    try:
        table_name = os.environ.get("CACHE_TABLE", "")
        if table_name:
            logger.info("Writing %d place coords to DynamoDB", len(coords))
            table = _cache_table()
            with table.batch_writer() as batch:
                for filename, c in coords.items():
                    batch.put_item(
                        Item={
                            "cache_key": f"place_coords#{filename}",
                            "lat": str(c["lat"]),
                            "lon": str(c["lon"]),
                            "PlaceID": c["PlaceID"],
                        }
                    )
            logger.info("Wrote %d place coords to DynamoDB", len(coords))
    except Exception as e:
        logger.warning("Failed to store coords in DynamoDB: %s", e)


def _execute_dedup_scripts() -> None:
    """Run dedup detection scripts and upload reports."""
    # Generate places coords cache for cross-book distance matching
    _generate_places_coords()

    # Run each detector as a module from the repo root (/app). A detector that is missing (python -m
    # exits 1) or fails means that entity type got NO duplicate report this run — a data-affecting
    # gap, so it is an observe_error (Slack-escalated), never a silent skip.
    dedup_modules = {
        "src.dedup.find_duplicate_people": "people",
        "src.dedup.find_duplicate_places_v2": "places",
        "src.dedup.find_duplicate_groups": "groups",
        "src.dedup.find_duplicate_equipment": "equipment",
    }
    succeeded: list = []
    dedup_env = os.environ.copy()
    dedup_env["PYTHONPATH"] = "/app"
    for module, entity_type in dedup_modules.items():
        logger.info("Running dedup: %s", module)
        result = subprocess.run(
            [sys.executable, "-m", module], cwd="/app", env=dedup_env, check=False
        )
        if result.returncode != 0:
            observe_error(
                "dedup",
                "detector_failed",
                detector=module,
                returncode=result.returncode,
                note="no duplicate report for this entity this run; its incremental marker is NOT "
                "advanced, so the next run re-checks its new records. Fix the detector",
            )
        else:
            succeeded.append(entity_type)
    # Auto-merge exact duplicates (identical normalized names) without human review
    _auto_merge_exact_duplicates()

    # Record dedup run timestamps for incremental mode
    from src.dedup.incremental import set_last_dedup_run

    # only for detectors that succeeded: a failed one keeps its old marker (its new records would
    # otherwise never be deduped)
    for entity_type in succeeded:
        set_last_dedup_run(entity_type)

    # Sync dedup reports to S3
    entity_dirs = ["people", "people_groups", "places", "equipment"]
    for subdir in entity_dirs:
        d = WORKDIR / "output" / subdir
        report = d / "duplicate_report.json"
        if report.exists():
            _s3_client().upload_file(
                str(report), BUCKET, f"output/{subdir}/duplicate_report.json"
            )
    logger.info("Uploaded dedup reports to S3")


def _write_manifest(keys: list) -> None:
    """Write list of changed S3 keys to DynamoDB for next phase."""
    try:
        table = _cache_table()
        table.put_item(
            Item={
                "cache_key": "manifest#phase2",
                "keys": keys,
            }
        )
        logger.info("Wrote manifest to DynamoDB: %d keys", len(keys))
    except (
        Exception
    ) as e:  # noqa: BLE001 - said below; the run's own output is already in S3
        observe_error(
            "manifest",
            "write_failed",
            book=os.environ.get("BOOK_NAME", "") or "-",
            keys=len(keys),
            error=type(e).__name__,
            note="the Phase 2 changed-keys manifest (manifest#phase2) was not written: "
            "a DynamoDB item is limited to 400 KB (about 5000 keys), so a ValidationException "
            "means this book is too large for one row; otherwise check the task role's "
            "dynamodb:PutItem. The review UI and pipeline_status then see stale keys; "
            "the run's entities are already in S3",
        )


# the keys Phase 2 read from its queue row (``_read_manifest``), consumed only once the work is
# durably done (``_settle_manifest_claim``): {"row": <cache_key>, "keys": [...], "read_at": <ms>}
_manifest_claim: dict = {}


def _read_manifest_row(table, row: str, book_name: str) -> list:
    """The keys of queue row ``row`` ([] when it has none). A book's own ``pending#parsed#`` row
    becomes this run's claim (``_manifest_claim``) whether it holds keys or is only the trigger's
    keys-less marker; ``read_at`` is taken BEFORE the read, so a marker queued after it survives
    ``_settle_manifest_claim``."""
    from src.utils import pending_queue

    read_at = pending_queue.now_ms()
    item = table.get_item(Key={"cache_key": row}, ConsistentRead=True).get("Item")
    keys = list((item or {}).get("keys") or [])
    if not keys:
        if item and book_name:  # a keys-less marker: this run serves it
            _manifest_claim.clear()
            _manifest_claim.update(row=row, keys=[], read_at=read_at)
        return []
    logger.info("Read %s from DynamoDB: %d keys", row, len(keys))
    if row.startswith("pending#"):
        _manifest_claim.clear()
        _manifest_claim.update(row=row, keys=keys, read_at=read_at)
    return keys


def _read_manifest() -> list:
    """The parsed-file keys this Phase 2 run works on, or [] (the caller then scans S3).

    A book run reads ONLY its own queue row ``pending#parsed#<book>``: never another book's keys
    (the shared ``manifest#phase2`` / unscoped ``pending#parsed`` rows hold whichever book wrote
    last). The row is NOT deleted here: a run that dies after the read (Spot reclaim, a crash while
    downloading) must leave the book queued, and keys the trigger appends while the run works must
    survive. ``_settle_manifest_claim`` removes exactly the keys read, once the work is durable.
    """
    book_name = os.environ.get("BOOK_NAME", "")
    try:
        table = _cache_table()
        rows: tuple
        if book_name:
            rows = (f"pending#parsed#{book_name}",)
        else:  # a whole-corpus run: the legacy unscoped queue, then the shared manifest
            rows = ("pending#parsed", "manifest#phase2")
        for row in rows:
            keys = _read_manifest_row(table, row, book_name)
            if keys:
                return keys
    except Exception as e:  # noqa: BLE001 - counted; the caller scans S3 for this book
        observe_warn_counted(
            "manifest",
            "read_failed",
            key=(book_name, type(e).__name__),
            book=book_name or "-",
            error=type(e).__name__,
            note="the Phase 2 queue row could not be read, so this run scans S3 for the "
            "book's unprocessed parsed files instead (slower, same scope). Check the task "
            "role's dynamodb:GetItem on pending#parsed#*",
        )
    return []


def _settle_manifest_claim() -> None:
    """Phase 2's work is durable (it finished, or its batch was handed to the poller): remove
    from the book's queue row exactly the keys this run read, then the keys-less marker row
    itself if no request came in since the read (``drop_served_marker``). Keys or a marker
    queued meanwhile stay, so the book runs again for them. A failure leaves the row queued: the
    next reconcile repeats the book's Phase 2 (cache hits, no loss), said here."""
    claim = dict(_manifest_claim)
    if not claim.get("row"):
        return
    from src.utils import pending_queue

    try:
        table = _cache_table()
        if claim.get("keys"):
            pending_queue.prune_keys(table, claim["row"], consumed=claim["keys"])
        if claim.get("read_at") is not None:
            pending_queue.drop_served_marker(table, claim["row"], claim["read_at"])
        _manifest_claim.clear()
    except Exception as e:  # noqa: BLE001 - the row stays queued: repeat work, no loss
        observe_warn(
            "manifest",
            "not_consumed",
            row=claim["row"],
            keys=len(claim.get("keys") or []),
            error=type(e).__name__,
            note="Phase 2 finished but its queue row was not cleared, so the "
            "next reconcile runs this book's Phase 2 again (repeat work, no loss). Check the "
            "task role's DynamoDB access (UpdateItem and DeleteItem on pending#parsed#*); if the "
            "row keeps changing, wait for the book's uploads to finish",
        )


def _sync_maps_with_av_staging(maps_dir: "Path", skip: set) -> tuple:
    """The maps directory's upload: the records to production and the downloaded map images to
    the AV staging area - which ``s3_sync_up`` now does for every binary (``av_scan.staged_key``),
    honouring ``skip`` for both (an unchanged downloaded image is not staged and scanned again).
    """
    return s3_sync_up(maps_dir, "output/maps", skip_keys=skip)


def _final_sync_phase1() -> None:
    """Phase 1 final upload: parsed book content + the run_scope section-count records."""
    # Phase 1: upload book content (parsed files trigger Phase 2)
    d = WORKDIR / "output" / "content"
    if d.exists():
        n, _ = s3_sync_up(d, "output/content")
        logger.info("Final sync: uploaded %d output files", n)
    # The authoritative per-book section count (run_scope.record_scope) that Phase 2's
    # scope guard reconciles against. It was written locally but never uploaded, so in ECS
    # Phase 2 always 404'd and silently fell back to the magic-50 ceiling.
    rs = WORKDIR / "output" / "manifests" / "run_scope"
    if rs.exists():
        n_rs, _ = s3_sync_up(rs, "output/manifests/run_scope")
        observe(
            "run_scope",
            "synced",
            status="ok",
            files=n_rs,
        )


def _deletable_record_key(key: str) -> bool:
    """The only S3 keys the final sync may delete: entity records ``output/<entity>/...json``
    (not sidecars, binaries, parsed content or anything outside output/) - one rule for the
    tracked and the detected removals (DRY)."""
    from src.utils.entity_records import is_record_file

    parts = key.split("/")
    if len(parts) < 3 or parts[0] != "output" or parts[1] not in _PHASE23_ENTITY_DIRS:
        return False
    local = _safe_local_path(WORKDIR, key)
    return local is not None and key.endswith(".json") and is_record_file(local)


def _removed_downloads() -> set:
    """Entity records this task downloaded or background-uploaded and the phase then removed
    locally: their S3 copy must go too, or the next download brings them back (task 1.5: the
    phase runs in a subprocess, so its unlinks never reached ``track_deletion``)."""
    out = set()
    for key in list(_synced_at):
        if not _deletable_record_key(key):
            continue
        local = _safe_local_path(WORKDIR, key)
        if local is not None and not local.exists():
            out.add(key)
    return out


def _changed_in_s3_since_download(s3, key: str) -> bool:
    """True when another writer replaced ``key`` in S3 after this task synced it (so deleting it
    would destroy their update). Unknown -> True: never delete on a guess."""
    at = _synced_at.get(key)
    if at is None:
        return False  # tracked in-process and never synced: this task owns it
    try:
        head = s3.head_object(Bucket=BUCKET, Key=key)
    except Exception as e:  # noqa: BLE001
        return not is_s3_not_found(e)  # gone already: nothing to do
    etag = _synced_etag.get(key)
    if etag:  # the S3 object's own identity: no clock involved
        return head.get("ETag") != etag
    # a background upload has no recorded ETag: compare times (the task clock is NTP-synced;
    # S3 stamps LastModified before upload_file returned, so our own upload is never "newer")
    modified = head.get("LastModified")
    return modified is None or modified.timestamp() > at + 1


# more removed records than this (and than MASS_DELETE_FRACTION of the synced records) in one
# final sync is not a merge: something removed the corpus locally - delete nothing, alert
MASS_DELETE_MIN = 50
MASS_DELETE_FRACTION = 0.05


def _mass_delete_refused(keys: set) -> bool:
    """True (and alerted) when ``keys`` is too many to be merges."""
    synced = sum(1 for k in _synced_at if _deletable_record_key(k))
    if len(keys) <= max(MASS_DELETE_MIN, MASS_DELETE_FRACTION * synced):
        return False
    observe_error(
        "sync",
        "mass_delete_refused",
        note=(
            f"The phase removed {len(keys)} of {synced} synced records locally - far more than "
            "a merge does - so none were deleted from S3. Check the task log for what removed "
            "them; if they really should go, delete them by hand"
        ),
        count=len(keys),
        synced=synced,
        book=os.environ.get("BOOK_NAME", ""),
    )
    return True


def _forget_synced(key: str) -> None:
    """A deleted key: a later final sync in this process must not look at it again."""
    _synced_at.pop(key, None)
    _synced_etag.pop(key, None)
    _downloaded_keys.pop(key, None)
    _deleted_keys.discard(key)


def _keys_to_delete(removed: Optional[set]) -> set:
    """The record keys to delete from S3: the merges this process tracked one by one, plus the
    DETECTED removals (files gone locally) unless there are so many that it looks like a mass
    removal (``_mass_delete_refused``: then none of those)."""
    detected = _removed_downloads() if removed is None else removed
    detected = {k for k in detected if _deletable_record_key(k)}
    if _mass_delete_refused(detected):
        detected = set()
    return {k for k in set(_deleted_keys) if _deletable_record_key(k)} | detected


def _delete_record(s3, key: str) -> str:
    """Delete one removed record from S3; "" when deleted, else why it was kept (another task
    rewrote it after this one synced it, or the delete failed - reported by the caller).
    """
    try:
        if _changed_in_s3_since_download(s3, key):
            return "changed_since_download"
        s3.delete_object(Bucket=BUCKET, Key=key)
    except Exception as e:  # noqa: BLE001 - reported by the caller
        return type(e).__name__
    _forget_synced(key)
    return ""


def _delete_merged_from_s3(removed: Optional[set] = None) -> None:
    """Delete from S3 the records this task merged away or removed. ``removed`` is the set seen
    BEFORE the final uploads (``_removed_downloads``): a record the still-running phase removes
    after that (a SIGTERM sync) keeps its S3 copy, since its replacement may not be uploaded yet.
    A delete that fails would leave a duplicate entity in S3 that the next phase downloads
    again: alert, never silently (task 1.2f). A record another task rewrote after this one
    synced it is kept and alerted, and a mass removal deletes nothing (task 1.5); S3 versioning
    keeps every deleted record restorable."""
    keys = _keys_to_delete(removed)
    if not keys:
        return
    s3 = _s3_client()
    left = [(key, why) for key in sorted(keys) if (why := _delete_record(s3, key))]
    observe(
        "sync",
        "records_deleted",
        status=("warn" if left else "ok"),
        count=(len(keys) - len(left)),
        kept=len(left),
    )
    if left:
        _alert_merged_left(left)


def _alert_merged_left(left: list) -> None:
    """Alert that merged-away records are still in S3. The keys (built from entity names, so
    untrusted) go to a manifest and to sanitised OBSERV lines - never into a command for the
    operator to paste - and the operator reviews them before deleting."""
    task = os.environ.get("ECS_TASK_ID", "") or "local"
    manifest = f"manifests/merged_delete_left/{_safe_key_part(task)}.json"
    keys_at = f"s3://{BUCKET}/{manifest}"
    try:
        _s3_client().put_object(
            Bucket=BUCKET,
            Key=manifest,
            Body=json.dumps([k for k, _ in left], indent=1).encode(),
            ContentType="application/json",
        )
    except Exception:  # noqa: BLE001 - the per-key OBSERV lines below still list them
        keys_at = "this task's log (OBSERV s3.merged_delete_left lines)"
    observe_error(
        "s3",
        "merged_delete_failed",
        note=(
            f"{len(left)} removed record(s) are still in S3 and would come back on the next "
            f"download (a failed delete, or another task rewrote it since: "
            f"changed_since_download). The keys are in {keys_at}: review each, delete it from "
            "the data bucket if it is really gone, then re-run dedup for the book"
        ),
        count=len(left),
        error=left[0][1],
    )
    for key, err in left:
        observe("s3", "merged_delete_left", status="error", key=key, err=err)


def _safe_key_part(value: str) -> str:
    """``value`` as one safe S3 key segment."""
    import re as _re

    return _re.sub(r"[^A-Za-z0-9._-]", "_", value)[:128] or "x"


def _final_sync(phase_script: str = ""):
    """Final upload of new output to S3. Only uploads entity subdirs, not parsed/event files."""
    if "phase0" in phase_script:
        # Phase 0: upload the OOB structured rows + crosswalk it produced.
        d = WORKDIR / "output" / "oob"
        if d.exists():
            n, _ = s3_sync_up(d, "output/oob")
            logger.info("Final sync: uploaded %d Phase 0 output files", n)
        return
    if "phase1" in phase_script:
        _final_sync_phase1()
    elif "phase2" in phase_script or "phase3" in phase_script:
        _final_sync_phase23(phase_script)


def _upload_merge_backups() -> bool:
    """Upload the pipeline's merge undo material (``src.dedup.merge``: WORKDIR/dedup/backups) to
    S3 ``dedup/backups/`` (versioned, kept forever). True when there is none or all went up;
    False (alerted) when the upload failed: the merged-away deletes must then wait."""
    d = WORKDIR / "dedup" / "backups"
    if not d.exists():
        return True
    try:
        n, _ = s3_sync_up(d, "dedup/backups")
    except Exception as e:  # noqa: BLE001 - alerted; the caller defers the deletes
        observe_error(
            "s3",
            "merge_backup_upload_failed",
            reason=type(e).__name__,
            note="The merge undo backups did not reach S3, so the merged-away records were "
            "NOT deleted from S3 (they stay there as duplicates). Check the task role's "
            "s3:PutObject on dedup/backups/ and the bucket, then re-run the phase for the book: "
            "it downloads the records again, and the sync that uploads the backups deletes them",
        )
        return False
    if n:
        logger.info("Final sync: uploaded %d merge backup files", n)
    return True


def _alert_merged_delete_deferred(
    removed: set, lock_failed: bool, backups_ok: bool
) -> None:
    """Say the merged-away S3 deletes of this sync were skipped.

    A record-lock timeout is alerted by the lock itself (``record_lock.timeout``) and the task
    then fails (RecordLockTimeout), so the retry redoes the merge and deletes: only an OBSERV
    info line here. When just the backup upload failed nothing raises and there is NO retry;
    ``_upload_merge_backups`` alerted with the action (it names the cause), so this adds no
    second alert. The records stay in S3 until a sync whose backup upload works deletes them:
    the in-memory tracking dies with this task, so that needs the phase re-run for the book
    (it downloads the records again, merges again and deletes)."""
    pending = {
        k for k in (set(_deleted_keys) | set(removed)) if _deletable_record_key(k)
    }
    if not pending:
        return
    observe(
        "s3",
        "merged_delete_deferred",
        status="ok",
        count=len(pending),
        lock_failed=lock_failed,
        backups_ok=backups_ok,
        book=os.environ.get("BOOK_NAME", ""),
        note=(
            "deleted by the retry of this task"
            if lock_failed
            else "deleted by the next phase run for the book whose backup upload works"
        ),
    )


def _delete_unless_deferred(removed: set, lock_failed: bool, backups_ok: bool) -> None:
    """The merged-away S3 deletes, or (an upload failed) the alert that they wait."""
    if lock_failed or not backups_ok:
        _alert_merged_delete_deferred(removed, lock_failed, backups_ok)
    else:
        _delete_merged_from_s3(removed)


def _final_sync_phase23(phase_script: str) -> None:
    """Phase 2/3 final sync: only the entity subdirs (not the book dirs with parsed/event files),
    the artifacts, the diagnostics cache, the S3 deletes of removed records, the manifest.
    Raises RecordLockTimeout at the END (after everything else ran) when a shared record could
    not be uploaded."""
    # Phase 2/3: only upload entity subdirs, skip book dirs with parsed/event files
    entity_dirs = [*_PHASE23_ENTITY_DIRS, "metrics"]
    total = 0
    all_uploaded = []
    # Skip only the downloaded files the task did NOT change (same mtime as at download): a file
    # it modified, or created, is always uploaded. Phase 3 too: re-uploading every unchanged
    # downloaded record (shared bibliography/maps for every book) cost a PUT each and widened
    # the window in which a concurrent task's update to a shared record is overwritten.
    skip = _unchanged_downloads()
    # removed records, seen BEFORE the uploads: a record the phase removes after this (a
    # SIGTERM sync while it still runs) keeps its S3 copy until a later sync (task 1.5)
    removed = _removed_downloads()
    lock_failed: list = []
    for subdir in entity_dirs:
        d = WORKDIR / "output" / subdir
        if not d.exists():
            continue
        try:
            if subdir == "maps":
                n, keys = _sync_maps_with_av_staging(d, skip)
            else:
                n, keys = s3_sync_up(d, f"output/{subdir}", skip_keys=skip)
        except RecordLockTimeout as e:
            # the other directories, the deletes and the manifest still run; then it stops
            lock_failed.append(str(e))
            continue
        total += n
        all_uploaded.extend(keys)
    logger.info("Final sync: uploaded %d entity files", total)

    # Durable artifact store (patches, documents, ...) — persist to S3 so the
    # downloaded masters are not lost when the task exits (artifacts/ is NOT
    # under output/). Rides the same final flush. (ARTIFACT_STORE_DESIGN.md)
    art = WORKDIR / "artifacts"
    if art.exists():
        n_art, _ = s3_sync_up(art, "artifacts")
        if n_art:
            logger.info("Final sync: uploaded %d artifact files", n_art)

    _sync_diagnostics_cache()
    backups_ok = _upload_merge_backups()

    # Delete merged/removed records from S3 (task 1.5): the ones tracked in this process
    # and every downloaded record the phase removed locally (a dedup merge, a narrative
    # note moved out of bibliography/, a shard folded in). NOT when an upload failed on a
    # record lock (the merge winner may be the one not uploaded: S3 would lose the loser and
    # keep the winner without the merged data) or the undo backups did not reach S3.
    _delete_unless_deferred(removed, bool(lock_failed), backups_ok)

    # Write manifest to DynamoDB so next phase only downloads changed files
    if all_uploaded and "phase2" in phase_script:
        _write_manifest(all_uploaded)
    if lock_failed:  # alerted by the lock (record_lock.timeout): the retry uploads them
        raise RecordLockTimeout("; ".join(lock_failed)[:500])


def _sync_diagnostics_cache() -> None:
    """Upload the Grok api-cache directory for offline replay. Never raises."""
    # DIAGNOSTICS: persist the Grok api-cache (batch_requests.jsonl + the per-type cached
    # request/response entries the retrieve pass wrote) so a run is replayable offline
    # post-hoc — e.g. to re-run the optional-entity extract-vs-persist without re-calling Grok
    # (the gap that forced code-level repro of equipment=0). The cache is at /app/cache/api
    # (NOT under WORKDIR), so point at it explicitly. Book-scoped so concurrent per-book tasks
    # don't collide and a book's responses are retrievable on their own. Bounded by corpus
    # (~hundreds of small JSON files / book); fail-safe — a diagnostics upload must never break
    # the phase.
    from src.ingestion.book_slug import is_safe_slug

    try:
        cache_api = Path("/app/cache/api")
        if cache_api.exists():
            book = os.environ.get("BOOK_NAME", "").strip()
            # the one slug rule, so a crafted BOOK_NAME cannot write outside diagnostics/cache/
            prefix = (
                f"diagnostics/cache/{book}"
                if is_safe_slug(book)
                else "diagnostics/cache/_all"
            )
            n_cache, _ = s3_sync_up(cache_api, prefix)
            observe(
                "cache",
                "synced",
                status="ok",
                files=n_cache,
                prefix=prefix,
            )
        else:
            # the answers themselves live in the DynamoDB api-cache (when it is on); this
            # directory holds only batch JSONL and rejected answers kept for diagnosis
            observe(
                "cache",
                "synced",
                status="ok",
                outcome="absent",
                files="0",
                dir=cache_api,
            )
    except Exception as e:  # noqa: BLE001 - diagnostics upload is best-effort
        observe(
            "cache",
            "synced",
            status="warn",
            reason=type(e).__name__,
            note=(
                "this run's request/answer files are not kept for offline replay "
                "(the run itself is unaffected); check S3 access to "
                "diagnostics/cache/"
            ),
        )


PHASE_NAMES = {
    "phase1_parse.py": "Phase 1 (Parse)",
    "phase2_extract.py": "Phase 2 (Extract)",
    "phase3_enrich_data.py": "Phase 3 (Enrich)",
}

PHASE_SUFFIXES = {
    "phase1_parse.py": "phase1-parse",
    "phase2_extract.py": "phase2-extract",
    "phase3_enrich_data.py": "phase3-enrich",
}


def _stamp_entity_dir(p, entity, skip) -> int:
    """Stamp every record in entity-dir ``p`` to ``entity``'s current schema version (see
    ``_stamp_file``). Returns the number stamped. +OBSERV stamped."""
    # Guard: a dir name that isn't a known entity would make entity_version() fall back to the MIN
    # version - the exact silent-downgrade bug this function was fixed to prevent. Refuse + log loud
    # rather than stamp wrong.
    from src.schemas import ENTITY_SCHEMA_VERSIONS

    if entity not in ENTITY_SCHEMA_VERSIONS:
        observe_error(
            "schema",
            "stamp_unknown_entity",
            entity=entity,
            note="not in ENTITY_SCHEMA_VERSIONS; skipped to avoid a MIN-version mis-stamp. "
            "Register the entity in src/schemas or remove the stray directory",
        )
        return 0
    files = [f for f in p.glob("*.json") if f.name not in skip]
    d_updated = sum(_stamp_file(f, entity) for f in files)
    if d_updated:
        observe(
            "schema",
            "stamped",
            status="ok",
            entity=entity,
            stamped=d_updated,
            of=len(files),
        )
    return d_updated


def _read_json_record(filepath: Path):
    """The parsed record in ``filepath`` (one json.loads; the caller decides what a bad file means)."""
    return json.loads(filepath.read_text(encoding="utf-8"))


def _same_content(before: dict, after: dict) -> bool:
    """Whether two versions of a record differ only in their schema metadata."""
    meta = ("_schema_version", "_last_updated")
    return {k: v for k, v in before.items() if k not in meta} == {
        k: v for k, v in after.items() if k not in meta
    }


_NON_DICT_SKIPS: dict = (
    {}
)  # entity -> legacy list-shaped records skipped (this process)


def _skip_non_dict_record(filepath: Path, entity: str) -> int:
    """A list-shaped (legacy container) record carries no ``_schema_version`` to stamp: skipped,
    counted at info level (a supported legacy shape, not an alert). Returns 0."""
    n = _NON_DICT_SKIPS[entity] = _NON_DICT_SKIPS.get(entity, 0) + 1
    if n == 1 or n % 25 == 0:  # first and every 25th, with the running count
        observe_info(
            "schema",
            "stamp_skipped_non_dict",
            entity=entity,
            file=filepath.name,
            count=n,
            note="legacy list-shaped record: nothing to stamp (supported shape, no action needed "
            "unless the count is unexpected)",
        )
    return 0


def _stamp_file(filepath: Path, entity: str) -> int:
    """Bring one record to ``entity``'s current schema version and write it through the guarded
    writer. Returns 1 if stamped, 0 otherwise.

    * a record already at the current version is NOT rewritten (so its ``_last_updated`` stays);
    * only a record that validates against its current schema (``bring_forward``) is stamped: an
      invalid / future / needs-release-upgrade one is left exactly as it is and counted;
    * the write is ``write_json_with_lock`` (the schema guard), taken under the record's own lock
      (reentrant) so a concurrent writer's update is not lost between this read and write.
    """
    from src.schemas import entity_version
    from src.schemas.schema_contract import bring_forward
    from src.utils.file_lock import exclusive_lock, write_json_with_lock

    try:
        current = entity_version(entity)
        # cheap lock-free pre-read: most records are already current and need no lock or write
        pre = _read_json_record(filepath)
        if not isinstance(pre, dict):
            return _skip_non_dict_record(filepath, entity)
        if pre.get("_schema_version") == current:
            return 0
        with exclusive_lock(filepath):
            data = _read_json_record(filepath)
            if not isinstance(data, dict):
                return _skip_non_dict_record(filepath, entity)
            if data.get("_schema_version") == current:
                return 0
            fwd = bring_forward(data, entity)
            if not fwd.usable:
                observe_warn_counted(
                    "schema",
                    "stamp_not_usable",
                    key=(entity, fwd.status),
                    entity=entity,
                    file=filepath.name,
                    forward_status=fwd.status,
                    detail=fwd.detail,
                    note="A record was NOT stamped because it does not validate against its current "
                    "schema (left as it was). Repair it (see detail) or, for needs_release_upgrade/"
                    "future, run the schema upgrade release",
                )
                return 0
            # a pure version stamp keeps _last_updated; a forward step that reshaped the record
            # (e.g. a renamed mention key) is a content change and gets today's date
            if not write_json_with_lock(
                filepath,
                fwd.record,
                entity=entity,
                keep_last_updated=_same_content(data, fwd.record),
            ):
                return 0  # the guard refused: it has already alerted (write_json.update_refused)
        return 1
    except Exception as e:  # noqa: BLE001 - one record: counted, the others are stamped
        observe_warn_counted(
            "schema",
            "stamp_failed",
            key=(entity,),
            file=filepath.name,
            error=type(e).__name__,
            note="A record was not stamped with its schema version (left as it was). A "
            "JSONDecodeError means the record is corrupt: repair or delete it; else re-run",
        )
        return 0


def _stampable_entity_dirs() -> list:
    """The entity dirs to stamp: every PHASE23 entity dir (one list, read from the registry at call
    time) that has a registry schema. One without a schema yet is skipped with a counted note.
    """
    from src.schemas import entity_registry as er

    with_schema = {s.name for s in er.ENTITY_REGISTRY}
    dirs = []
    for d in er.PHASE23_ENTITY_DIRS:
        if d in with_schema:
            dirs.append(d)
        else:
            observe_warn_counted(
                "schema",
                "stamp_skip_no_schema",
                key=(d,),
                entity=d,
                note="entity dir has no schema in src/schemas/entity_registry, so its records were "
                "not stamped (no validator to check them). Add its EntitySpec to the registry",
            )
    return dirs


def _stamp_schema_versions() -> None:
    """Stamp _schema_version on every output record that is behind its entity's current version.

    Each entity has its OWN target version (src/schemas.ENTITY_SCHEMA_VERSIONS); the directory name
    IS the entity. Dirs come from the entity registry (PHASE23_ENTITY_DIRS), under this task's
    WORKDIR output root; only records that validate are stamped (see ``_stamp_file``).
    """
    from src.schemas import SCHEMA_VERSION

    # No trigger-Lambda disable here (removed 2026-11-25): stamping rewrites only this task's local
    # files (they reach S3 at the later syncs), so the disable protected nothing, while it throttled
    # every pipeline event and, if the task was killed mid-stamp, left the trigger off with no alert.
    output = WORKDIR / "output"
    skip = {
        "index.json",
        "duplicate_report.json",
        "not_duplicates.json",
        "not_related.json",
        "review_queue.json",
        ".processed_events.json",
    }
    updated = 0
    for d in _stampable_entity_dirs():
        p = output / d
        if p.exists():
            updated += _stamp_entity_dir(p, d, skip)
    # Event files -> entity 'events'
    content = output / "content"
    if content.exists():
        for f in content.rglob("*-event.json"):
            updated += _stamp_file(f, "events")
    logger.info(
        "Schema migration: stamped %d files (per-entity versions; max v%s)",
        updated,
        SCHEMA_VERSION,
    )


def _held_lock_keys() -> list:
    """Return all currently-held pipeline lock keys.

    Serial mode (multi_doc off): exact batch_get of the 3 singleton phase keys
    (unchanged pre-M2 behavior). Multi-doc mode: a prefix scan on `lock#` so
    per-document keys (`...phase2-extract#Book`) are also detected — required so
    NAT/OpenSERP teardown decisions stay correct under concurrency (§12.2, §15).
    """
    env_name = os.environ.get("ENV_NAME", "dev")
    table_name = _cache_table_name()
    if _multi_doc_enabled():
        from src.utils.ddb_scan import scan_prefix

        table = _cache_table()
        return [
            i["cache_key"] for i in scan_prefix(table, "lock#", projection="cache_key")
        ]
    # Serial: exact keys only
    dynamodb = boto3.client("dynamodb", region_name=REGION)
    lock_keys = [
        f"lock#{env_name}-wwii-phase1-parse",
        f"lock#{env_name}-wwii-phase2-extract",
        f"lock#{env_name}-wwii-phase3-enrich",
    ]
    resp = dynamodb.batch_get_item(
        RequestItems={
            table_name: {
                "Keys": [{"cache_key": {"S": k}} for k in lock_keys],
                "ProjectionExpression": "cache_key",
            }
        }
    )
    return [i["cache_key"]["S"] for i in resp.get("Responses", {}).get(table_name, [])]


def _openserp_demand_present() -> bool:
    """Aggregate OpenSERP demand across ALL jobs (operator rule: if multiple jobs
    are in play OpenSERP must NOT shut down; shut down only when NO job needs it).

    Returns True if ANY document anywhere still needs OpenSERP:
      - any Phase 2 or Phase 3 lock is held (any book — per-book or singleton), OR
      - any Phase 2 or Phase 3 ECS task is RUNNING/PENDING (any book).

    Demand-counted like the NAT lease (§4): teardown is decided by the aggregate,
    never by a single job's completion. Fail-safe: on error return True (keep up).
    """
    env_name = os.environ.get("ENV_NAME", "dev")
    serp_suffixes = ("phase2-extract", "phase3-enrich")
    try:
        # 1) Any held lock for a serp phase (per-book key `...#Book` or singleton).
        for held in _held_lock_keys():
            if any(suf in held for suf in serp_suffixes):
                return True
        # 2) Any running/pending serp-phase task (covers the window before a lock
        #    is written or after it's cleared but the task still runs) — EXCLUDING
        #    the current task. _stop_openserp_if_running is called from WITHIN a
        #    finishing phase2/3 task that is itself still RUNNING; without this
        #    self-exclusion the task counts ITSELF as demand and never tears
        #    OpenSERP down ("didn't shut down when done"). Mirrors NAT's lease model
        #    where the finishing task releases its own demand before teardown.
        cluster = f"{env_name}-wwii-pipeline"
        ecs = boto3.client("ecs", region_name=REGION)
        self_task_id = os.environ.get("ECS_TASK_ID", "")
        for suf in serp_suffixes:
            family = f"{env_name}-wwii-{suf}"
            for status in ("RUNNING", "PENDING"):
                arns = ecs.list_tasks(
                    cluster=cluster, family=family, desiredStatus=status
                ).get("taskArns", [])
                # Exclude the current task (ARN ends in /{taskId}).
                others = [a for a in arns if a.rsplit("/", 1)[-1] != self_task_id]
                if others:
                    return True
    except Exception as e:  # noqa: BLE001 - keeps OpenSERP up (safe), said
        observe_warn_counted(
            "openserp",
            "demand_check_failed",
            key=(type(e).__name__,),
            error=type(e).__name__,
            note="OpenSERP demand could not be read, so it is kept up (a Fargate task bills "
            "until the idle reaper stops it): check the task role's ecs:ListTasks and "
            "dynamodb:Scan",
        )
        return True
    return False


def _stop_openserp_if_running(phase_script: str) -> None:
    """Scale OpenSERP to 0 after Phase 2/3 — ONLY when no job anywhere still needs
    it (operator rule: multiple jobs in play => keep OpenSERP up; shut down only
    when the queue is empty of serp-phase work)."""
    if "phase1" in phase_script:
        return
    if _openserp_demand_present():
        logger.info(
            "Skipping OpenSERP teardown — another job still needs it (aggregate demand > 0)"
        )
        return
    try:
        env = os.environ.get("ENV_NAME", "dev")
        cluster = f"{env}-wwii-pipeline"
        service = f"{env}-wwii-openserp"
        ecs = boto3.client("ecs", region_name=REGION)
        ecs.update_service(cluster=cluster, service=service, desiredCount=0)
        logger.info("Scaled OpenSERP to 0 (no job needs it)")
    except (
        Exception
    ) as e:  # noqa: BLE001 - said: a running Fargate task bills until the reaper
        observe_warn_counted(
            "openserp",
            "scale_down_failed",
            key=(type(e).__name__,),
            error=type(e).__name__,
            note="OpenSERP was not scaled to 0 and keeps billing (Fargate) until the idle "
            "reaper stops it: check the task role's ecs:UpdateService on the openserp "
            "service, or scale it to 0 by hand",
        )


# the run's AV totals when this phase started (src/utils/av_totals): the phase notice reports the
# difference - the one AV notification of a run (owner 2026-12-11). None: not taken (or not
# readable) - the line then gives no counts, never cumulative ones.
_av_at_start: Dict[str, Optional[Dict[str, int]]] = {"totals": None}


def _av_snapshot() -> None:
    """Remember the AV totals at the start of the phase. Never raises."""
    from src.utils import av_totals

    try:
        _av_at_start["totals"] = av_totals.read(_cache_table())
    except (
        Exception
    ) as e:  # noqa: BLE001 - no table here: the line gives no counts, said
        _av_at_start["totals"] = None
        observe_warn_counted(
            "av",
            "run_snapshot_failed",
            key=(type(e).__name__,),
            note="the AV totals at the phase start could not be read, so the phase notice's AV "
            "line gives no counts. Check the task role's DynamoDB read",
            err=type(e).__name__,
        )


def _av_section() -> str:
    """The AV line of the phase notice: what the AV passes did since this phase started (all
    books) and what still waits in unscanned/. "" when nothing happened and nothing waits. A file
    that keeps waiting is named in every notice until it clears (it needs a person). Never
    raises."""
    from src.utils import av_totals

    try:
        table = _cache_table()
        line = av_totals.run_line(
            _av_at_start["totals"],
            av_totals.read(table),
            av_totals.waiting(_s3_client(), BUCKET),
            av_totals.last_errors(table),
        )
    except Exception as e:  # noqa: BLE001 - the notice goes out without it, said
        observe_warn_counted(
            "av",
            "run_summary_failed",
            key=(type(e).__name__,),
            note="the phase notice has no AV line: check the task role's DynamoDB / S3 reads",
            err=type(e).__name__,
        )
        return ""
    observe(
        "av",
        "run_summary",
        status=("warn" if line.action else "ok"),
        line=line.line[:300],
    )
    return "" if line.empty else f"\n\n{line.line}"


def _failure_cause_section() -> str:
    """The failure alert's cause lines: why the phase says it stopped (its stop detail sidecar:
    cause + detail for exits 80/81/83/84) and the phase's first status=error (its sidecar; else
    the wrapper's own, labeled as such). Local reads only (no AWS call), so the watchdog path may use it. '' when neither is known.
    """
    from src.utils import stop_cause

    stop = stop_cause.read_stop(_STOP_DETAIL)
    lines = ""
    if stop.get("cause"):
        detail = " ".join(stop.get("detail", "").split())[:300]
        lines += (
            f"Stop cause: {stop['cause']}" + (f" - {detail}" if detail else "") + "\n"
        )
    search = phase3_summary.search_line(stop_cause.read_stop_search(_STOP_DETAIL))
    if search:  # an OpenSERP stop: how degraded the searching was before it stopped
        lines += f"{search}\n"
    first = read_first_error(_FIRST_ERROR)
    if first:
        lines += f"First error of this run: {first}\n"
    elif (
        observe_first_error()
    ):  # the phase left none: this is the wrapper's own, not the phase's
        lines += (
            f"First error in the ECS wrapper (not the phase): {observe_first_error()}\n"
        )
    return lines + "\n" if lines else ""


def _alert_table() -> Any:
    """The queue table for the failure alert's one read: bounded (``SHORT_DDB_CONFIG``), so a slow
    DynamoDB cannot hold the alert back by more than a few seconds."""
    return get_bounded_dynamo_table(_cache_table_name(), region=REGION)


def _book_state_for_alert(book: str) -> "tuple[str, str]":
    """(the book's queue state, what happens next) for the failure alert, from its Phase 3 queue
    row; ('', '') for any other phase or when the row cannot be read (the alert goes out
    without them: it must not wait on, or fail on, DynamoDB)."""
    if not book or "phase3" not in _current_phase_script:
        return "", ""
    from src.utils import pending_queue

    try:
        cap = pending_queue.max_attempts(_config_or_empty())
        state = pending_queue.book_state(_alert_table(), book)
        return (
            pending_queue.state_text(state, cap),
            pending_queue.next_step_text(book, state, cap),
        )
    except Exception as e:  # noqa: BLE001 - the failure alert still goes out
        observe(
            "phase",
            "failure_state_unreadable",
            status="warn",
            book=book,
            err=type(e).__name__,
            note="the failure alert lacks the book's queue state: "
            f"`{pending_queue.RESUME_COMMAND} list` shows it",
        )
        return "", ""


def _notify_failure(
    phase_script: str, returncode: int, next_step: str = "", av_line: bool = True
) -> None:
    """Publish the failure notification (the one publisher, publish_alert). Marks the stop
    alerted only when it was delivered, so a failed publish does not suppress a later alert.
    ``next_step``: what happens to the book now (a queue deferral), added to the message.
    ``av_line``: False on a path that must not wait on S3 / DynamoDB reads (the watchdog).
    """
    from src.utils import stop_cause

    phase_name = PHASE_NAMES.get(phase_script, phase_script)
    # one line, bounded (the slug is validated at intake; do not trust it in a message body)
    book = " ".join((os.environ.get("BOOK_NAME", "") or "(all books)").split())[:120]
    state, derived = _book_state_for_alert(book) if av_line else ("", "")
    next_step = next_step or derived
    sent = publish_alert(
        f"WWII Pipeline: {phase_name} FAILED",
        f"{phase_name} failed for book {book}: exit code {returncode}, "
        f"{stop_cause.describe_exit(returncode)}.\nBucket: {BUCKET}\n\n"
        + _failure_cause_section()
        + (f"Book state: {state}.\n" if state else "")
        + (f"Next: {next_step}.\n\n" if next_step else "")
        + "Check logs: aws logs tail "
        + f"/ecs/{os.environ.get('ENV_NAME', 'dev')}-wwii-pipeline --region {REGION} --since 30m"
        + (_av_section() if av_line else ""),
    )
    if sent:
        _mark_stop_alerted()
        observe(
            "phase",
            "failure_notice",
            status="ok",
            returncode=returncode,
        )
    else:
        observe(
            "phase",
            "failure_notice",
            status="warn",
            returncode=returncode,
            note=(
                "not delivered (no NOTIFICATION_TOPIC_ARN or SNS error); a later "
                "stop alert may still go out"
            ),
        )


def _notify_complete(phase_script: str, outcome: str = _OUTCOME_COMPLETE) -> None:
    """Publish the completion notification to SNS, only for a book that really completed. A held
    or quarantined book already raised its own alert (retry / quarantine / provenance hold): a
    "complete, all entities enriched" notice for it would be false and a double alert.
    """
    if outcome != _OUTCOME_COMPLETE:
        logger.info(
            "Completion notice skipped for %s: outcome %s (alerted by its own path)",
            phase_script,
            outcome,
        )
        return
    topic_arn = os.environ.get("NOTIFICATION_TOPIC_ARN", "")
    if not topic_arn:
        observe_warn_counted(
            "phase",
            "complete_notice_no_topic",
            key=("complete_notice",),
            note="the completion notice was not sent: set NOTIFICATION_TOPIC_ARN in the task "
            "definition (operators get no 'phase complete' email/Slack until it is)",
            phase=phase_script,
        )
        return
    phase_name = PHASE_NAMES.get(phase_script, phase_script)
    subject = f"WWII Pipeline: {phase_name} complete"
    message = f"{phase_name} completed successfully.\nBucket: {BUCKET}"
    message += _build_results_section()
    is_phase3 = "phase3" in phase_script
    urls: Optional[int] = None
    if is_phase3:
        # the run's duration and Grok spend: in the subject, and the section below
        seconds, spend = time.time() - _TASK_START_TS, _grok_spend()
        urls = _pending_url_finds()
        message += _phase3_section(spend, seconds, urls)
        subject = "WWII Pipeline: " + phase3_summary.subject(
            _book_for_notice(), spend, seconds
        )
    else:
        message += _build_phase_section(phase_script)
    message += _av_section()
    if is_phase3:
        message += _phase3_next_line(urls)

    # the ONE publisher (observe.publish_alert): never raises, says a failure
    if publish_alert(subject, message, topic_arn=topic_arn, attempts=3):
        logger.info("Sent completion notification for %s", phase_name)


def _build_results_section() -> str:
    """Build entity counts / processed stats from .phase_results.json."""
    results_file = WORKDIR / "output" / ".phase_results.json"
    if not results_file.exists():
        return ""
    try:
        results = json.loads(results_file.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 - the notice goes out without the block
        observe_warn(
            "phase",
            "results_unreadable",
            error=type(e).__name__,
            note="The completion notice is sent WITHOUT its entity counts (.phase_results.json "
            "could not be read). Read the phase's OBSERV summary lines in this task's log",
        )
        return ""
    counts = results.get("entity_counts", {})
    parts = [*_counts_lines(results, counts), *_source_lines(results)]
    errored = results.get("errored_sources") or []
    if errored:
        parts.append(
            f"\n\n⚠ ENRICHMENT FAILURES: {len(errored)} source(s) failed — "
            f"{', '.join(errored)}. Check Phase 3 logs; affected entities were "
            "not enriched this run."
        )
    # Warn if all optional extractors produced 0 with significant events
    optional = ["equipment", "weather", "logistics", "casualties"]
    if counts and all(counts.get(t, 0) == 0 for t in optional):
        event_count = counts.get("dates", 0)
        if event_count > 5:
            parts.append(
                f"\n\n⚠ WARNING: All optional extractors produced 0 entities with "
                f"{event_count}+ events — check logs for extraction failures"
            )
    return "".join(parts)


def _counts_lines(results: dict, counts: dict) -> list:
    """The entity counts and processed/enriched totals of the completion notice."""
    parts = []
    if counts:
        parts.append("\n\nEntity counts:")
        parts.extend(f"\n  {t}: {c}" for t, c in sorted(counts.items()))
    if "processed" in results:
        parts.append(
            f"\n\nProcessed: {results['processed']}, Failed: {results.get('failed', 0)}"
        )
    if "enriched" in results:
        parts.append(f"\n\nEnriched: {results['enriched']} items")
    return parts


def _source_lines(results: dict) -> list:
    """C3: per-source enrichment stats - partial success and any source failure, for the
    operator (the notice goes to the phase2-complete topic: email + Slack)."""
    source_stats = results.get("source_stats")
    if not source_stats or not isinstance(source_stats, dict):
        return []
    return ["\n\nEnrichment by source:"] + [
        _source_line(src, st) for src, st in sorted(source_stats.items())
    ]


def _source_line(src: str, st: Any) -> str:
    if not isinstance(
        st, dict
    ):  # a plain count (or junk) from a step: shown, never assumed
        return f"\n  ? {src}: {' '.join(str(st).split())[:60]} (no step stats)"
    if st.get("status") == "error":
        return f"\n  ✗ {src}: ERROR — {st.get('error', 'see logs')}"
    if st.get("status") == "pending":
        return (
            f"\n  ⚠ {src}: INCOMPLETE — requests were set aside after repeated batch "
            f"failures ({st.get('enriched', 0)} done); the book stays queued"
        )
    extra = ""
    if "attempted" in st:  # geocode-style richer stats
        extra = (
            f" (attempted {st.get('attempted', 0)}, "
            f"not_found {st.get('not_found', 0)}, "
            f"errors {st.get('errors', 0)})"
        )
    return f"\n  ✓ {src}: {st.get('enriched', 0)}{extra}"


def _build_phase_section(phase_script: str) -> str:
    """Build phase-specific notification content."""
    if "phase1" in phase_script:
        return _phase1_section()
    if "phase2" in phase_script:
        dedup_url = os.environ.get("DEDUP_REVIEW_URL", "")
        return (
            f"\n\nPhase 3 is blocked until you review duplicates.\nDedup Review UI: {dedup_url}"
            if dedup_url
            else ""
        )
    return ""  # Phase 3 has its own section (_notify_complete): never built here


def _phase1_section() -> str:
    parts = []
    mode = os.environ.get("_PHASE1_MODE", "")
    if mode:
        parts.append(f"\nMode: {mode}")
    content_dir = WORKDIR / "output" / "content"
    parsed = (
        sorted(f.name for f in content_dir.rglob("*-parsed.json"))
        if content_dir.exists()
        else []
    )
    if parsed:
        parts.append(f"\n\nParsed {len(parsed)} file(s):\n")
        parts.append("\n".join(f"  {f}" for f in parsed))
    return "".join(parts)


def _book_for_notice() -> str:
    """The book slug, one line and bounded, for a notice (the slug is validated at intake; do
    not trust it in a message)."""
    return bound_book_name(os.environ.get("BOOK_NAME", ""))


def _grok_spend() -> Optional[float]:
    """The xAI balance that fell during this task (read now against the balance read at its
    start), or None when either is unknown. Includes other tasks' spend in the same window.
    Never raises."""
    start = _balance_start.get("usd")
    if start is None:
        return None
    from src.utils import grok_balance

    try:
        return phase3_summary.spend_usd(start, grok_balance.balance_usd())
    except Exception as e:  # noqa: BLE001 - the notice goes out with spend n/a, said
        observe_warn_counted(
            "grok",
            "spend_unreadable",
            key=(type(e).__name__,),
            note="the completion notice gives no Grok spend (the balance could not be read at "
            "the end): read the grok.balance lines of this task's log, or the xAI console",
            err=type(e).__name__,
        )
        return None


def _pending_url_finds() -> Optional[int]:
    """How many URL finds wait for human review (None: unreadable). Never raises."""
    try:
        from src.enrichment.fetch_review import list_pending

        return len(list_pending())
    except Exception as e:  # noqa: BLE001 - the notice goes out without the count, said
        observe_warn_counted(
            "urlreview",
            "count_unreadable",
            key=(type(e).__name__,),
            note="the completion notice gives no count of URL finds awaiting review: open the "
            "URL Review UI to see them",
            err=type(e).__name__,
        )
        return None


def _result_claim(results: dict) -> str:
    """The notice's verdict line: "all enriched" only when the counts prove a clean run."""
    if phase3_summary.clean_run(results):
        return (
            "Result: clean. No step errors or set-aside requests, no map vision errors, map "
            "feature vision errors or image caption failures, no degraded, deferred or "
            "unavailable searches, no links still not ready, no breaker opens."
        )
    if not results:
        return "Result: finished, but the run's results file was not readable: nothing is proven."
    return (
        "Result: finished WITH GAPS. Not every entity is proven enriched: see the lines "
        "below."
    )


def _phase3_section(spend: Optional[float], seconds: float, urls: Optional[int]) -> str:
    """The Phase 3 part of the completion notice: the verdict (only 'clean' when the counts prove
    it), duration and Grok spend, the degraded / skipped counts, URL finds awaiting review, and
    that the book is not held (a held book gets no completion notice). ``_notify_complete`` is the
    only caller."""
    results = _phase_results()
    lines = [
        f"\n\nBook: {_book_for_notice()}",
        _result_claim(results),
        f"Duration: {phase3_summary.duration_text(seconds)} (this task). "
        f"Grok spend: {phase3_summary.spend_text(spend)} (xAI balance fall over this window, "
        "all tasks in this window; batch jobs billed later are not included)"
        + (
            ""
            if spend is not None
            else ". n/a: the balance was unreadable at the start or end, or it ROSE "
            "(a top-up or month reset), so the fall is not the spend"
        ),
    ]
    degraded = phase3_summary.degraded_lines(results.get("run_summary"))
    lines += [f"Degraded / skipped: {ln}" for ln in degraded]
    lines.append(
        "URL finds awaiting review: " + ("unknown" if urls is None else str(urls))
    )
    # always "no": this notice is sent only for outcome COMPLETE, and a complete run removes the
    # book's queue row (pending_queue.finish), so a held book has no completion notice at all
    lines.append("Held: no")
    return "\n".join(lines)


def _phase3_next_line(urls: Optional[int]) -> str:
    """The notice's one 'Next:' line: the URL review link when finds wait, else none."""
    review = os.environ.get("URL_REVIEW_URL", "")
    if urls:
        return f"\n\nNext: review {urls} URL find(s)" + (
            f": {review}" if review else ""
        )
    if urls is None:
        return "\n\nNext: open the URL Review UI (the pending count was unreadable)"
    return "\n\nNext: none"


def _acquire_nat_lease() -> None:
    """Register this task's NAT demand (M3, §4). AWS mode only; never blocks."""
    if not os.environ.get("ECS_TASK_ID") and not os.environ.get(
        "ECS_CONTAINER_METADATA_URI_V4"
    ):
        return  # local run — no cluster NAT to manage
    try:
        from src.utils import nat_lease

        nat_lease.acquire_lease()  # says its own failure (nat.lease_acquire_failed)
    except Exception as e:  # noqa: BLE001 - never blocks the task; said
        observe_warn_counted(
            "nat",
            "lease_acquire_failed",
            key=("entrypoint", type(e).__name__),
            error=type(e).__name__,
            note="the NAT lease could not be requested (import or client error), so the NAT "
            "may be torn down under this task: read this task's log for the traceback",
        )


def _heartbeat_nat_lease() -> None:
    """Extend this task's NAT lease (called from the background sync loop)."""
    if not os.environ.get("ECS_TASK_ID") and not os.environ.get(
        "ECS_CONTAINER_METADATA_URI_V4"
    ):
        return
    try:
        from src.utils import nat_lease

        nat_lease.heartbeat_lease()  # says its own failure (nat.lease_heartbeat_failed)
    except Exception as e:  # noqa: BLE001 - never blocks the task; said
        observe_warn_counted(
            "nat",
            "lease_heartbeat_failed",
            key=("entrypoint", type(e).__name__),
            error=type(e).__name__,
            note="the NAT lease heartbeat failed (import or client error): the lease lapses "
            "and the NAT may be torn down under this task; read this task's log",
        )


def _release_nat_lease() -> None:
    """Drop this task's NAT demand (normal exit / SIGTERM / human-gate park)."""
    if not os.environ.get("ECS_TASK_ID") and not os.environ.get(
        "ECS_CONTAINER_METADATA_URI_V4"
    ):
        return
    try:
        from src.utils import nat_lease

        nat_lease.release_lease()
    except Exception as e:  # noqa: BLE001 - the exit paths must reach their exit
        # SIGTERM: runs in a short bounded thread, so no SNS publish here; the stop alert names
        # the step (_note_cleanup_problem) instead
        in_sigterm = _sigterm_running.is_set()
        if in_sigterm:
            _note_cleanup_problem("nat_lease")
        observe_error(
            "nat",
            "lease_release_failed",
            err=type(e).__name__,
            book=os.environ.get("BOOK_NAME", ""),
            note="this task's NAT lease was not released: " + _STEP_ACTION["nat_lease"],
            escalate=not in_sigterm,
        )


def _multi_doc_enabled() -> bool:
    """True if multi-document concurrency is switched on (kill-switch).

    Honors EITHER source so the switch is reproducible from the repo:
      1. MULTI_DOC_ENABLED env var — set on the phase task defs from the
         CFN MultiDocEnabled param (committed infra). This is the authoritative,
         repo-tracked switch and is checked first.
      2. concurrency.multi_doc.enabled in the baked config.yaml (local override).
    Defaults to False (serial per-phase behavior) when neither is set.

    NOTE: the lifecycle guards (_advance_doc_lifecycle / _offramp_doc_needs_review)
    read the SAME env var; keeping this helper consistent with them avoids the
    split-brain where the branch selector said "serial" while the guards said
    "multi-doc" (which stranded docs at phase1 and blocked Phase 3).
    """
    from src.utils.phase_lock import multi_doc_enabled

    return multi_doc_enabled(str(_CONFIG_PATH))


def _lock_key(phase_script: str) -> str:
    """Build the DynamoDB lock key for a phase.

    Serial mode (multi_doc off) OR no book set → the historical singleton
    per-phase key `lock#{env}-wwii-{suffix}` (byte-identical to pre-M2 behavior,
    so pool=1 == serial). Multi-doc mode WITH a book → the per-document key
    `lock#{env}-wwii-{suffix}#{book}`, letting different books hold the same
    phase concurrently while still serializing the same book+phase (§12.2).
    """
    from src.utils.phase_lock import lock_key

    return lock_key(
        PHASE_SUFFIXES.get(phase_script, ""),
        os.environ.get("BOOK_NAME", ""),
        _multi_doc_enabled(),
    )


LOCK_TTL_S = (
    7200  # a lock's lifetime from its last refresh; BackgroundSync refreshes it
)
# lock key -> the token (its ``response``: the acquire timestamp) this task holds it by. The refresh
# and the delete are conditional on it, so a task whose lock lapsed and was re-taken by another
# never extends or deletes the other task's lock.
_lock_token: Dict[str, str] = {}
# locks this task found lost (lapsed and gone, or another task's now): never extended or deleted
_lock_lost_alerted: set = set()
# refresh (BackgroundSync thread) and release (main thread / SIGTERM) never interleave: a refresh
# racing a clean release would otherwise fail its condition and report a false "lock lost".
# Re-entrant: the SIGTERM handler runs on the main thread and may interrupt it inside the guard.
_lock_guard = threading.RLock()
# The SIGTERM release waits this long for the guard (a refresh holds it across a DynamoDB call);
# ECS allows 30 s in all. The delete is conditional on this task's token, so going on without the
# guard cannot remove another task's lock.
LOCK_GUARD_WAIT_S = 2.0


def _acquire_lock(phase_script: str) -> bool:
    """Acquire a DynamoDB lock for this phase. Returns True if acquired. A DynamoDB failure is NOT
    an acquired lock (it used to "proceed anyway": two runs of one book could then pay twice):
    it is said and returns False (the caller waits and retries, or defers)."""
    from src.utils.record_lock import condition_failed

    lock_key = _lock_key(phase_script)
    if not lock_key:
        return True
    logger.info("Acquiring DynamoDB lock: %s", lock_key)
    token = (
        lock_token.new_token()
    )  # the trigger reads its time part (_lock_age_seconds)
    try:
        _cache_table().put_item(
            Item={
                "cache_key": lock_key,
                "response": token,
                "ttl": int(time.time()) + LOCK_TTL_S,
            },
            ConditionExpression="attribute_not_exists(cache_key)",
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - held, or DynamoDB failing: not acquired either way
        if condition_failed(e):
            logger.warning("DynamoDB lock already held: %s", lock_key)
        else:  # counted: a waiting task polls this every few seconds
            observe_warn_counted(
                "lock",
                "acquire_failed",
                key=(lock_key,),
                lock=lock_key,
                error=type(e).__name__,
                note="The phase lock could not be taken (DynamoDB error), so this run waits "
                "instead of running unlocked. Check DynamoDB access to the cache table",
            )
        return False
    _lock_token[lock_key] = token
    logger.info("Acquired DynamoDB lock: %s", lock_key)
    return True


def _adopt_lock(phase_script: str) -> None:
    """Note the token of the lock the trigger took for this launch, so this task can refresh and
    free exactly that lock. No lock (local run, a phase without one) or a read error: nothing is
    noted; the lock is then freed only if its row is this launch's (``_launch_lock_token``).
    """
    lock_key = _lock_key(phase_script)
    if not lock_key or lock_key in _lock_token or not _lock_owned:
        return
    try:
        item = (
            _cache_table()
            .get_item(Key={"cache_key": lock_key}, ConsistentRead=True)
            .get("Item")
            or {}
        )
    except Exception as e:  # noqa: BLE001 - the lock is still freed at the end
        observe_error(
            "lock",
            "adopt_failed",
            lock=lock_key,
            error=type(e).__name__,
            book=os.environ.get("BOOK_NAME", ""),
            note="The phase lock could not be read, so it is not refreshed: it lapses after "
            "2 h and a long run may then overlap a new launch of the book (double spend). "
            "Check DynamoDB access (task role, cache table); if this run passes 2 h, check "
            "for a second task on this book and stop the newer one",
        )
        return
    _adopt_row(lock_key, item)


def _adopt_row(lock_key: str, item: dict) -> None:
    """Adopt the lock row ``item`` as this task's, when it is: its token is LOCK_TOKEN (the
    trigger's), or - without one - any row (inferred, said once)."""
    row_token = str(item.get("response") or "")
    expected = os.environ.get(lock_token.LOCK_TOKEN_ENV, "")
    if row_token and expected and row_token != expected:
        observe_error(
            "lock",
            "adopt_foreign",
            lock=lock_key,
            book=os.environ.get("BOOK_NAME", ""),
            note="The lock row for this book is not the one the trigger took for this launch "
            "(its token differs from LOCK_TOKEN): this task's lock lapsed and another task "
            "holds it now. This task does not refresh or free it. Check the running tasks for "
            "this book and stop the newer one",
        )
    elif row_token:
        if not expected:
            _warn_ownership_inferred(lock_key, "adopted")
        _lock_token[lock_key] = row_token
    elif os.environ.get("ECS_TASK_ID"):
        # a launched task normally holds the trigger's lock: none means none to protect
        observe(
            "lock",
            "adopt_none",
            status="warn",
            lock=lock_key,
            note=(
                "no lock row for this launch, so this run is not protected against a"
                " second launch of the book; check the trigger Lambda took the lock"
            ),
        )


def _warn_ownership_inferred(lock_key: str, what: str) -> None:
    """The launch passed no LOCK_TOKEN (an older trigger Lambda), so the lock row's owner is
    inferred, not proven. Said once per task."""
    observe_warn_counted(
        "lock",
        "ownership_inferred",
        key=("no_lock_token",),
        lock=lock_key,
        what=what,
        note="This task got no LOCK_TOKEN from the trigger, so which lock row is this launch's "
        "is inferred from the row's book and time. Deploy the current trigger Lambda "
        "(cloudformation stack) so it passes the token",
    )


def _refresh_lock(phase_script: str) -> None:
    """Extend the held lock's TTL (called every BackgroundSync pass): a Phase 3 run can outlast
    the 2 h TTL, after which a second launch of the book would run beside it. Conditional on this
    task's token: a lock that is no longer ours is marked lost and said (once), never extended -
    and never deleted by ``_remove_lock``. Never raises."""
    from src.utils.record_lock import condition_failed

    lock_key = _lock_key(phase_script)
    with _lock_guard:
        token = _lock_token.get(lock_key)
        if not token or lock_key in _released_locks or lock_key in _lock_lost_alerted:
            return
        try:
            _cache_table().update_item(
                Key={"cache_key": lock_key},
                UpdateExpression="SET #t = :ttl",
                ConditionExpression="#r = :tok",
                ExpressionAttributeNames={"#t": "ttl", "#r": "response"},
                ExpressionAttributeValues={
                    ":ttl": int(time.time()) + LOCK_TTL_S,
                    ":tok": token,
                },
            )
            return
        except Exception as e:  # noqa: BLE001 - the next pass tries again
            if not condition_failed(e):
                observe(
                    "lock",
                    "refresh_failed",
                    status="warn",
                    lock=lock_key,
                    err=type(e).__name__,
                    note=(
                        "retried next pass; the lock lapses 2 h after its last "
                        "refresh"
                    ),
                )
                return
        if lock_key in _released_locks:
            return  # this task freed it while the refresh was in flight: not lost
        _lock_lost_alerted.add(lock_key)
    observe_error(
        "lock",
        "lost",
        lock=lock_key,
        book=os.environ.get("BOOK_NAME", ""),
        note="This task's phase lock lapsed and is gone or held by another task: two runs "
        "may now work on the same book (double spend, conflicting writes). Check the running "
        "tasks for this book and stop the newer one",
    )


# locks this task has already released. Released once only (task 1.3): a second release (a
# SIGTERM during the Phase 3 post-sync repair, then its finally) could delete the lock a retry task
# has just taken - the token condition (_lock_token) now guards that too, when the token is known
_released_locks: set = set()
# Whether this task holds the phase lock it may delete. A task the trigger launched holds it (the
# trigger took it for the launch). A RETRIEVE task that resumes a Phase 3 run starts without it and
# sets this only when it has taken the lock itself (``_wait_for_lock``): deleting a lock it never
# took would end another book's (serial mode) or another run's mutual exclusion.
_lock_owned = True


def _stop_decides_lock(lock_key: str, bounded_s: Optional[float]) -> bool:
    """True when the SIGTERM stop owns the release of ``lock_key``, so an unbounded caller (the
    ``finally`` blocks of run_phase / Phase 3 unwinding through sys.exit(143)) must not touch it:
    the emergency upload may still be writing (the lock stays; its TTL frees it), or the handler
    already released it (bounded) or chose to keep it."""
    if _sync_still_running.is_set():
        logger.info("Not removing %s: the emergency sync is still running", lock_key)
        return True
    if _sigterm_running.is_set() and bounded_s is None:
        logger.info("Not removing %s: the SIGTERM handler decided it", lock_key)
        return True
    return False


def _remove_lock(phase_script: str, bounded_s: Optional[float] = None) -> None:
    """Remove the DynamoDB lock for this phase (once per task), only if it is still this task's
    (its token, or, without one, the launch's own lock item). ``bounded_s``: the SIGTERM path -
    the DynamoDB delete gets at most that long (see ``_run_bounded``)."""
    lock_key = _lock_key(phase_script)
    if not lock_key or lock_key in _released_locks:
        return
    if _stop_decides_lock(lock_key, bounded_s):
        return
    if not _lock_owned:
        logger.info("Not removing %s: this task does not hold it", lock_key)
        return
    deadline = None if bounded_s is None else time.monotonic() + bounded_s
    token = _claim_release(
        lock_key,
        wait=(
            LOCK_GUARD_WAIT_S
            if bounded_s is None
            else max(0.0, min(LOCK_GUARD_WAIT_S, bounded_s))
        ),
    )
    if token is None:
        return
    if deadline is None:
        _delete_lock(lock_key, token)
    else:  # the guard wait above counts against the same budget
        _run_bounded(
            "lock",
            lambda: _delete_lock(lock_key, token),
            deadline - time.monotonic(),
        )


def _claim_release(lock_key: str, wait: float = LOCK_GUARD_WAIT_S) -> Optional[str]:
    """Decide the release of ``lock_key`` and mark it released: returns the token to delete with
    ("" when none is known: ``_delete_lock`` then looks the launch's own item up, it never
    deletes unconditionally) or None when nothing is to be deleted.
    Takes ``_lock_guard`` for the state only, with a timeout: the guard is held across a DynamoDB
    call by ``_refresh_lock``, and this runs in the SIGTERM handler's 30 s window. The DynamoDB
    delete itself runs outside the guard."""
    got = _lock_guard.acquire(timeout=wait)
    try:
        if lock_key in _lock_lost_alerted:
            logger.info(
                "Not removing %s: it was lost (another task may hold it)", lock_key
            )
            return None
        if lock_key in _released_locks:
            return None
        _released_locks.add(
            lock_key
        )  # before the delete: a SIGTERM mid-call must not repeat it
        return _lock_token.get(lock_key, "")
    finally:
        if got:
            _lock_guard.release()
        else:
            observe_warn_counted(
                "lock",
                "guard_timeout",
                key=(lock_key,),
                lock=lock_key,
                note=f"A lock refresh held the guard for over {wait:.1f} s "
                "(a slow DynamoDB call); the release went on without it. If a 'lock.lost' "
                "alert follows, check the cache table's latency",
            )


# The trigger takes the launch's lock BEFORE it starts the task, so (without a LOCK_TOKEN) a lock
# row stamped later than ``_TASK_START_TS`` belongs to another launch (``_launch_lock_token``).
_LAUNCH_CLOCK_SLACK_S = 5


def _launch_lock_token(lock_key: str) -> Optional[str]:
    """The token of the lock row, when it is THIS launch's (read once, ConsistentRead); None when
    the row is gone or another launch's. With ``LOCK_TOKEN`` (set by the trigger) the row is this
    launch's when its ``response`` equals it. Without one (an older trigger) the row carries no
    task id, so it is inferred (and said once): it names this book (or "all") and was taken
    before this task started - which an OLDER foreign lock also satisfies. Never raises.
    """
    try:
        item = (
            _cache_table()
            .get_item(Key={"cache_key": lock_key}, ConsistentRead=True)
            .get("Item")
            or {}
        )
    except Exception as e:  # noqa: BLE001 - not deleting is the safe side
        observe_warn(
            "lock",
            "release_skipped",
            lock=lock_key,
            error=type(e).__name__,
            note=_RELEASE_SKIPPED_NOTE.format(key=lock_key),
        )
        return None
    token = str(item.get("response", ""))
    ours = _row_is_launch_lock(item, token, lock_key)
    if ours:
        return token
    if item:
        observe_warn(
            "lock",
            "release_skipped",
            lock=lock_key,
            note="this task knows no token for the phase lock and the lock row is not this "
            "launch's, so it was left in place. "
            + _RELEASE_SKIPPED_NOTE.format(key=lock_key),
        )
    else:
        logger.info("Lock %s is already gone (expired); nothing to remove", lock_key)
    return None


def _row_is_launch_lock(item: dict, token: str, lock_key: str) -> bool:
    """Whether the lock row ``item`` (response ``token``) is this launch's: by LOCK_TOKEN, or
    inferred from book and time when the trigger passed none."""
    expected = os.environ.get(lock_token.LOCK_TOKEN_ENV, "")
    if expected:
        return bool(token) and token == expected
    if not item:
        return False
    _warn_ownership_inferred(lock_key, "released")
    taken = lock_token.acquired_at(token)
    book = os.environ.get("BOOK_NAME", "")
    return (
        taken is not None
        and taken <= _TASK_START_TS + _LAUNCH_CLOCK_SLACK_S
        and item.get("book", "all") in {book, "all", ""}
    )


_RELEASE_SKIPPED_NOTE = (
    "Check the running tasks for this book; if none runs, delete item cache_key={key} from the "
    "cache table so the next run is not blocked"
)


def _delete_lock(lock_key: str, token: str) -> None:
    """The DynamoDB delete of ``_remove_lock``, ALWAYS conditional on a token: ``token``, or (none
    known) the token of this launch's own lock row (``_launch_lock_token``). No guard.
    """
    from src.utils.record_lock import condition_failed

    token = token or _launch_lock_token(lock_key) or ""
    if not token:
        return
    try:
        _cache_table().delete_item(
            Key={"cache_key": lock_key},
            ConditionExpression="#r = :tok",
            ExpressionAttributeNames={"#r": "response"},
            ExpressionAttributeValues={":tok": token},
        )
        logger.info("Removed lock: %s", lock_key)
    except Exception as e:  # noqa: BLE001 - exit paths must reach their exit
        if condition_failed(e):
            observe_warn(
                "lock",
                "not_ours",
                lock=lock_key,
                note="The phase lock was not removed: it is gone (expired after its 2 h TTL) "
                "or another task holds it now. Nothing to do if no other task runs this "
                "book; otherwise check the running tasks for it - two may be working on it",
            )
            return
        _released_locks.discard(lock_key)  # not released: a later call may retry
        observe_warn(
            "lock",
            "release_failed",
            lock=lock_key,
            error=type(e).__name__,
            note=f"The phase lock was not removed, so the next run of this phase waits up to "
            f"its 2 h TTL. To release it sooner, delete item cache_key={lock_key} from table "
            f"{_cache_table_name()}",
        )


def run_submit_only(
    phase_script: str, extra_args: list, prepared: bool = False
) -> None:
    """Run phase in batch mode, submit to Grok, enqueue job, then exit immediately.
    ``prepared``: run_phase already ran ``_prepare_task`` for this task (it is not repeated).
    """
    global _current_phase_script
    _current_phase_script = phase_script
    if "phase2" not in phase_script and "phase3" not in phase_script:
        observe_error(
            "batch",
            "submit_only_unsupported",
            phase=Path(phase_script).stem,
            note="Only Phase 2 and Phase 3 run batch rounds, so this submit-only task stopped "
            "before any work. Launch the phase without --submit-only / --batch",
        )
        _remove_lock(phase_script)
        sys.exit(2)
    if not prepared and not _attempt_claimed and not _claim_enrich_attempt():
        # called straight from `--submit-only`: run_phase's claim did not happen, so the attempt
        # cap is enforced here (never twice: run_phase / the resume claim set _attempt_claimed)
        _remove_lock(phase_script)
        sys.exit(0)  # deliberately not run: alerted, nothing to retry
    _acquire_nat_lease()  # M3: register NAT demand
    phase_name = Path(phase_script).stem
    if "--batch" not in extra_args:
        extra_args = ["--batch"] + extra_args
    if not prepared:
        _prepare_task(phase_script)

    logger.info("[step] %s: submitting batch to Grok API", phase_name)
    # (the phase process runs its batch rounds itself; nothing in this process is patched)
    sync = BackgroundSync(SYNC_INTERVAL)
    sync.start()

    cmd = [sys.executable, phase_script] + _scope_args(phase_script, extra_args)
    logger.info("Running (submit-only): %s", " ".join(cmd))
    env = os.environ.copy()
    env["PIPELINE_PHASE"] = Path(phase_script).stem
    result = _run_child_watched(phase_script, cmd, env)

    sync.stop()

    # Phase 2 and Phase 3 (the only phases with batch rounds: the poller and the trigger submit
    # only these) run their rounds in the child, each waiting in the task: settle from its exit
    # status. The old non-batch rerun / in-task post-process branches below this were unreachable.
    _settle_phase2_task(phase_script, result.returncode)


def _log_handed_off(
    batch_id: str, batch_name: str, phase_script: str = "phase2_extract.py"
) -> None:
    """A Phase 2 or Phase 3 batch round went to the poller: logged, NOT sent to email/Slack
    (owner 2026-12-09: normal progress, no action - "benign" alerts are disallowed). The poller's
    "batch complete" notice, or a failed or expired batch's alert, is what the operator hears.
    """
    label = _phase_label(phase_script)
    from src.utils.batch_api import in_task_wait_minutes
    from src.utils.batch_rounds import round_of

    try:
        from src.utils.config import load_config

        wait = in_task_wait_minutes(load_config())
    except Exception:  # noqa: BLE001 - the log line must not fail on config
        wait = in_task_wait_minutes()
    observe(
        "batch",
        "handed_off_task",
        status="ok",
        phase=label,
        book=os.environ.get("BOOK_NAME", "") or "?",
        round=round_of(batch_name) or "?",
        batch=batch_id,
        batch_name=batch_name or batch_id,
        wait_minutes=f"{wait:.0f}",
        note="not answered within the in-task wait: the poller resumes the book from the next "
        "round when Grok has answered (nothing was retried live)",
    )


def _enqueue_from_metrics(phase_script: str, batch_id: str = "") -> bool:
    """Find the latest batch metrics (or those of ``batch_id``) and enqueue the job. Returns True
    if a batch was enqueued. No "batch submitted" notice: it carries no decision (the hand-off
    is logged, and the poller's "Batch Status" notices cover failure, partial failure and
    completion)."""
    metrics = _batch_metrics(batch_id)
    if metrics is None:
        return False
    batch_id = metrics["batch_id"]
    phase = "phase2" if "phase2" in phase_script else "phase3"
    book = os.environ.get("BOOK_NAME", "unknown")
    request_count = metrics.get("total_requests", 0)

    if _already_enqueued(batch_id):
        observe(
            "batch",
            "enqueue_skipped",
            status="ok",
            batch=batch_id,
            book=book,
            note="its job row already exists (these metrics were enqueued before)",
        )
        return False

    logger.info(
        "Enqueueing batch job to DynamoDB: batch_id=%s, phase=%s, book=%s, requests=%d",
        batch_id,
        phase,
        book,
        request_count,
    )
    # A batch whose answers already came back in THIS task (the in-process poll ran to completion)
    # is recorded as retrieved: as "pending" the poller launched a second, --retrieve-only task
    # for it that re-ran the phase's paid calls and rewrote its entities after dedup (2026-11-10).
    status = "retrieved" if _retrieved_in_task(metrics) else "pending"
    if status == "retrieved":
        observe(
            "batch",
            "retrieved_in_task",
            status="ok",
            batch=batch_id,
            requests=request_count,
            answered=_answered(metrics),
            note="recorded as retrieved (nothing for the poller)",
        )
    _enqueue_or_alert(
        batch_id,
        phase,
        book,
        metrics.get("batch_name", ""),
        request_count,
        status=status,
    )
    return True


def _batch_metrics(batch_id: str = "") -> Optional[dict]:
    """The metrics of ``batch_id`` (a resumed task also holds earlier rounds' metrics, so the
    handed-off batch itself, never "the newest file"), else the newest; None when there are none
    or they carry no batch id (said: a submitted batch without metrics is not enqueued).
    """
    metrics_dir = WORKDIR / "output" / "metrics"
    files = (
        sorted(metrics_dir.glob("batch_*.json"), key=lambda f: f.stat().st_mtime)
        if metrics_dir.exists()
        else []
    )
    if batch_id:
        files = [f for f in files if f.name.startswith(f"batch_{batch_id}_")]
    if not files:
        logger.warning(
            "No batch metrics files found%s", f" for {batch_id}" if batch_id else ""
        )
        return None
    try:
        metrics = json.loads(files[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        observe_error(
            "batch",
            "metrics_unreadable",
            file=files[-1].name,
            error=type(e).__name__,
            note="The submitted batch's metrics could not be read, so it is NOT enqueued for "
            "the poller (paid, unretrieved). Enqueue it by hand (job_queue.enqueue_job with "
            "the batch id from the file name)",
        )
        return None
    if not isinstance(metrics, dict) or not metrics.get("batch_id"):
        logger.warning("No batch_id in %s", files[-1].name)
        return None
    return metrics


def _already_enqueued(batch_id: str) -> bool:
    """Whether ``batch_id`` already has its job row, other than its own ``in_task`` placeholder
    (one keyed read, no scan). The ONLY duplicate
    an enqueue must skip: the same batch's metrics seen twice. The old guard skipped any job of
    the same phase, book and request count - two different paid batches of one request each -
    and so orphaned the second (never polled, never retrieved). Unknown (the read failed) is
    "not enqueued": a second row for one batch is harmless, a missing row loses a paid batch.
    """
    from src.utils.job_queue import IN_TASK, _get_table

    try:
        item = (
            _get_table()
            .get_item(Key={"cache_key": f"batch_job#{batch_id}"})
            .get("Item")
        )
    except Exception as e:  # noqa: BLE001 - enqueue anyway (see above)
        observe_warn(
            "batch",
            "enqueue_check_failed",
            batch=batch_id,
            error=type(e).__name__,
            note="Could not check whether the batch was already enqueued, so it is enqueued "
            "(at worst its row is written twice). Check DynamoDB access if this repeats",
        )
        return False
    # an in_task row is this batch's own placeholder (job_queue.record_in_task): it is replaced
    return (
        isinstance(item, dict)
        and item.get("batch_id") == batch_id
        and item.get("status") != IN_TASK
    )


def _answered(metrics: dict) -> int:
    return int(metrics.get("api_successes", 0) or 0) + int(
        metrics.get("api_errors", 0) or 0
    )


def _retrieved_in_task(metrics: dict) -> bool:
    """Whether every request of the batch has an answer recorded in its metrics (the in-process
    poll and retrieve completed) and at least one succeeded. A submit-only batch records none; an
    all-error batch stays with the poller."""
    total = int(metrics.get("total_requests", 0) or 0)
    ok = int(metrics.get("api_successes", 0) or 0)
    return total > 0 and ok > 0 and _answered(metrics) >= total


def _phase_results() -> dict:
    """The phase's ``.phase_results.json`` (empty when missing or unreadable: an unreadable one is
    said - its readers then miss the run's service outages and step failures)."""
    path = WORKDIR / "output" / ".phase_results.json"
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        observe_warn(
            "phase",
            "results_unreadable",
            error=type(e).__name__,
            note="The phase's .phase_results.json could not be read, so its service outages "
            "and step failures are not reported in this task's decisions or notices. Read the "
            "phase's own OBSERV lines in this task's log",
        )
        return {}


def _settle_phase2_task(
    phase_script: str, returncode: int, retrieved_batch: str = ""
) -> None:
    """After a Phase 2 run (submit-only task, or a resumed retrieve task), from its exit status:

    - HANDED_OFF_EXIT (75): a batch round was not answered within the in-task wait: enqueue THAT
      batch (``pending_batch``) for the poller, which resumes the book in a new task; no post-
      processing yet;
    - 0: the book is finished (every round answered): post-process (dedup gate, notify, Phase 3);
    - otherwise (incl. the round cap, exit 1): failed - nothing enqueued, no post-processing.

    ``retrieved_batch`` - the batch this task resumed from: recorded as retrieved first (so the
    enqueue's duplicate guard does not see it as still pending)."""
    from src.utils.batch_rounds import HANDED_OFF_EXIT
    from src.utils.job_queue import update_job_status

    if retrieved_batch:
        update_job_status(
            retrieved_batch,
            "retrieved" if returncode in (0, HANDED_OFF_EXIT) else "failed",
        )
    if returncode == HANDED_OFF_EXIT:
        _settle_handed_off(phase_script)
        return
    if returncode != 0:
        if "phase3" in phase_script:  # the one failure path of a Phase 3 run
            _fail_run(phase_script, Path(phase_script).stem, returncode)
        _final_sync_failed_phase(phase_script)
        _audit_failed_phase2(phase_script, returncode)
        logger.error("Phase 2 exited with code %d", returncode)
        sys.exit(returncode)
    _final_sync(phase_script)
    _stop_openserp_if_running(phase_script)
    _post_process(phase_script)
    if "phase3" in phase_script:
        _reset_spot_ladder()  # finished: this book's next launch starts small on Spot again
        _release_nat_lease()
    logger.info(
        "%s complete in this task (every batch round answered).",
        _phase_label(phase_script),
    )


def _settle_handed_off(phase_script: str) -> None:
    """HANDED_OFF_EXIT: enqueue the round's batch for the poller (or, Phase 3, leave the book to
    the OpenSERP workers), sync, and end this task; a hand-off nothing can resume fails (exit 1,
    the attempt counts)."""
    results = _phase_results()
    pending = str(results.get("pending_batch") or "")
    if not pending and results.get("pending_drain") and "phase3" in phase_script:
        _leave_phase3_for_workers(phase_script, str(results["pending_drain"]))
        return
    enqueued = _enqueue_handed_off(phase_script, results, pending)
    _sync_handed_off(phase_script, enqueued)
    if not enqueued:
        _handoff_not_enqueued(pending)
    _log_handed_off_safely(results, pending, phase_script)
    logger.info(
        "%s handed batch %s to the poller; this task ends.",
        _phase_label(phase_script),
        pending,
    )


def _enqueue_handed_off(phase_script: str, results: dict, pending: str) -> bool:
    """Every batch this run handed off has its job row for the poller (False when one has none)."""
    fired = [str(b) for b in results.get("fired_batches") or [] if b]
    if fired:  # Phase 3 fired its rounds without waiting: each already is the poller's
        return _fired_enqueued(phase_script, fired)
    return bool(pending) and _enqueue_from_metrics(phase_script, batch_id=pending)


def _sync_handed_off(phase_script: str, enqueued: bool) -> None:
    """The hand-off's end of task: sync; Phase 2's queue row is done once its batch is the
    poller's; OpenSERP stops; Phase 3 leaves the book to the poller."""
    _final_sync(phase_script)
    if enqueued and "phase2" in phase_script:
        _settle_manifest_claim()
    _stop_openserp_if_running(phase_script)
    if "phase3" in phase_script:
        _leave_phase3_for_poller(handed_off=enqueued)


def _log_handed_off_safely(results: dict, pending: str, phase_script: str) -> None:
    try:
        _log_handed_off(
            pending, str(results.get("pending_batch_name") or ""), phase_script
        )
    except (
        Exception
    ):  # noqa: BLE001 - the batch IS enqueued; a log line never fails the settle
        logger.warning("hand-off log line failed for batch %s", pending, exc_info=True)


def _fired_enqueued(phase_script: str, fired: List[str]) -> bool:
    """Every batch a Phase 3 run fired (``phase3_enrich_data.fire_round``) has its job row, so
    the poller retrieves it: a row the run could not mark is enqueued from its metrics now. False
    when one has none at all (its answers would be paid for and lost)."""
    from src.utils.job_queue import job_statuses

    try:
        statuses = job_statuses(fired)
    except Exception as e:  # noqa: BLE001 - each is then enqueued from its metrics
        observe_warn(
            "batch",
            "fired_rows_unreadable",
            error=type(e).__name__,
            note="the fired batches' job rows could not be read: enqueueing each from its "
            "metrics (a row that exists is skipped)",
        )
        statuses = {}
    ok = True
    for batch_id in fired:
        if statuses.get(batch_id) and statuses[batch_id] != "in_task":
            continue  # pending (or already answered): the poller has it
        if not _enqueue_from_metrics(phase_script, batch_id=batch_id) and not (
            statuses.get(batch_id)
        ):
            ok = False
            observe_error(
                "batch",
                "fired_not_enqueued",
                batch=batch_id,
                book=os.environ.get("BOOK_NAME", ""),
                note="a fired batch has no job row and could not be enqueued from its "
                "metrics: the poller will not retrieve it. Re-create its job row "
                "(job_queue.enqueue_job, status pending) from its metrics#<id> row",
            )
    return ok


def _handoff_not_enqueued(pending: str) -> NoReturn:
    """A hand-off nothing can resume: a failure - its attempt counts (the trigger must not give
    it back as an outside stop) - alerted, exit 1."""
    _attempt_counts()
    observe_error(
        "batch",
        "handoff_not_enqueued",
        batch=pending or "?",
        book=os.environ.get("BOOK_NAME", ""),
        note="a batch round was handed off but not enqueued: nothing will resume the "
        "book. Re-create the batch's job row (job_queue.enqueue_job, status pending) "
        "or re-trigger the phase for this book (its answers are cached)",
    )
    sys.exit(1)


def _phase_label(phase_script: str) -> str:
    return "Phase 3" if "phase3" in phase_script else "Phase 2"


def _leave_phase3_for_workers(phase_script: str, book: str) -> None:
    """D22: this Phase 3 run handed its OpenSERP searches to the SQS workers (exit 75 with
    ``pending_drain``, no batch pending). Like a batch hand-off: sync what it did, give back its
    attempt, free the lock and the NAT demand; the book's queue row stays. The workers'
    autoscaler launches the book again once the queue is empty (``src/utils/openserp_drain``).
    """
    _final_sync(phase_script)
    _stop_openserp_if_running(phase_script)
    _leave_phase3_for_poller(handed_off=True)
    observe(
        "phase3",
        "handed_to_openserp_workers",
        status="ok",
        book=book,
        note="resumes when the openserp-work queue is empty",
    )


def _leave_phase3_for_poller(handed_off: bool = True) -> None:
    """A Phase 3 round was handed to the batch poller: this task is NOT a failure and NOT done.
    Give back its attempt (a round trip is progress; only a failure counts toward
    queue.phase3_max_attempts, and the resumed task claims its own) - but only when the batch WAS
    enqueued: a hand-off nothing can resume stays counted. Free the lock (the resumed task takes
    it) and drop this task's NAT demand (the pending batch job keeps NAT up). The book's queue row
    stays, so a lost batch is still picked up by the reconcile."""
    if handed_off:
        _give_back_own_attempt()
    _remove_lock(_current_phase_script or "phase3_enrich_data.py")
    _release_nat_lease()


def _enqueue_or_alert(
    batch_id: str,
    phase: str,
    book: str,
    batch_name: str,
    request_count: int,
    status: str = "pending",
) -> bool:
    """Register the submitted batch for the poller (batch_job#) AND verify it
    landed — a batch submitted to Grok but NOT enqueued is an orphan that stalls
    the pipeline with no downstream signal (root cause of the Patton epub stall,
    2026-09-30). Per the operator alerting principle: every transition logs, and
    a failure OR an unexplained/anomalous outcome ALERTS (email+Slack), never
    silent. We do not need to know WHY the transition failed to alert on it."""
    import time as _t

    from src.utils.job_queue import BatchJob, enqueue_job

    try:
        written = enqueue_job(
            BatchJob(
                batch_id=batch_id,
                phase=phase,
                book=book,
                batch_name=batch_name,
                submitted_at=int(_t.time()),
                status=status,
                request_count=request_count,
            )
        )
    except Exception as e:
        observe_alert(
            "batch",
            "enqueue_failed",
            dedup_key=batch_id,
            batch=batch_id,
            book=book,
            requests=request_count,
            error=f"{type(e).__name__}: {str(e)[:200]}",
            note="batch SUBMITTED to Grok but enqueue_job FAILED: it is ORPHANED, the "
            f"poller will never retrieve it. Recover by writing a batch_job#{batch_id} "
            "record (status=pending) so the poller picks it up.",
        )
        raise
    if not written:
        observe(
            "batch",
            "enqueue_skipped",
            status="ok",
            batch=batch_id,
            book=book,
            note="another task enqueued it first (its row was kept)",
        )
        return False
    # Verify the transition actually completed — do not trust the write blindly.
    try:
        from src.utils.job_queue import get_job as _get_job

        if _get_job(batch_id) is None:
            observe_alert(
                "batch",
                "enqueue_readback_missing",
                dedup_key=batch_id,
                batch=batch_id,
                book=book,
                note="enqueued but the batch_job# record is absent on read-back: treat "
                "the batch as orphaned; investigate (job_queue table) and re-write "
                "the record before the poll cycle.",
            )
    except Exception as e:  # verification is best-effort; never mask the enqueue
        observe_warn_counted(
            "batch",
            "enqueue_verify_skipped",
            key=(type(e).__name__,),
            batch=batch_id,
            book=book,
            error=f"{type(e).__name__}: {str(e)[:200]}",
            note="post-enqueue read-back could not run, so the enqueue is unverified; "
            f"check that batch_job#{batch_id} exists and the job_queue table is reachable.",
        )
    return True


def _populate_cache(grok_client, mapped: dict, batch_id: str) -> int:
    """Store a retrieved batch's answers where the re-run will look for them: under the book's
    prefix (``books/<BOOK_NAME>/<type>``, as the in-task path and every per-book lookup use - bare
    keys were invisible to the re-run, which then asked Grok again), and not at all when the cache
    is switched off (GROK_CACHE_DISABLED). Returns the number stored."""
    from src.grok_client import _cache_globally_disabled, current_book

    if _cache_globally_disabled():
        observe(
            "batch",
            "cache_populate",
            status="ok",
            outcome="skipped",
            reason="cache_disabled",
            batch=batch_id,
        )
        return 0
    book = os.environ.get("BOOK_NAME", "").strip()
    token = current_book.set(book) if book else None
    populated = 0
    try:
        for cache_type, entries in mapped.items():
            cache = grok_client._get_cache(cache_type)
            for our_id, content in entries.items():
                cache[our_id] = content
                populated += 1
    finally:
        if token is not None:
            current_book.reset(token)
    logger.info(
        "Populated %d cache entries from batch %s (book=%s)",
        populated,
        batch_id,
        book or "-",
    )
    return populated


def _map_batch_results_by_index(submitted, ordered_results, batch_id="", strict=False):
    """The answers only: ``_map_batch_results(...).mapped`` ({cache_type: {our_id: content}})."""
    return _map_batch_results(submitted, ordered_results, batch_id, strict).mapped


def _map_batch_results(submitted, ordered_results, batch_id="", strict=False):
    """Map batch results to OUR cache keys by POSITION (the xAI results API does not
    echo our custom_id — only a server batch_request_id). ``submitted`` is the
    submission-ordered list of (our_request_id, cache_type); ``ordered_results`` is
    the API-ordered list of BatchResult. Returns ``MappedResults`` (``mapped`` =
    {cache_type: {our_id: cleaned_content}}, plus ``failed_ids`` and ``count_mismatch``).

    Delegates to the SHARED positional mapper (src.utils.batch_api.map_results_positionally) so this
    retrieve-only path carries the SAME safety as the realtime grok_client path — in particular the
    empty-slot-amid-substantive-siblings DESYNC guard that this copy previously lacked (it would
    silently cache a mis-positioned empty slot and persist 0 for a whole entity — the XChannel-8
    places=0 data-loss class). Fail-safe: on count mismatch the shared mapper returns {} and logs an
    error (never silently mis-key); a desync-empty slot is NOT cached and emits a loud observe_error,
    so the phase re-run treats it as a cache miss instead of trusting an empty result.
    """
    from src.utils.batch_api import align_by_request_id, map_results_positionally

    # each answer to its own request first (the API returns them out of order)
    ordered_results = align_by_request_id(
        submitted, ordered_results, batch_id=batch_id, strict=strict
    )

    def _on_desync(our_id, cache_type, _br):
        observe_error(
            "batch",
            "result_unmapped",
            request_id=our_id,
            cache_type=cache_type,
            batch_id=batch_id,
            note=(
                "retrieve-only positional map produced empty result for this entity while "
                "siblings succeeded — NOT caching (phase re-run will treat as cache miss)"
            ),
        )

    return map_results_positionally(
        submitted,
        ordered_results,
        batch_id=batch_id,
        on_desync=_on_desync,
    )


class BatchAnswersNotMapped(RuntimeError):
    """A retrieved (paid) batch whose answers could not be put in the cache: the run must not
    resume, or it would ask Grok the same requests again."""


def _check_batch_answers(batch_id, submitted, mapped, populated) -> None:
    """Alert (``observe_error``) when the retrieved batch's answers did not all reach the cache,
    and raise ``BatchAnswersNotMapped`` when NONE can be used (nothing submitted on record, a
    count mismatch, or nothing stored): resuming then re-asks every request (double spend).
    Some per-request failures (a truncated or empty answer) alert but let the resume re-ask just
    those."""
    expected = len(submitted)
    if expected == 0:
        why = "no submitted request ids are on record for it (metrics missing or empty)"
    elif mapped.count_mismatch:
        why = "its result count differs from what was submitted"
    elif populated == 0:
        why = "none of its answers was stored (cache disabled, or every answer failed)"
    elif populated < expected:
        observe_error(
            "batch",
            "answers_partly_cached",
            batch=batch_id,
            submitted=expected,
            cached=populated,
            failed=len(mapped.failed_ids),
            note="Some answers of the retrieved batch were not cached (failed, truncated or "
            "empty): the resumed run asks just those again (paid). See the result_unmapped / "
            "batch_result_failed lines for the cause",
        )
        return
    else:
        return
    observe_error(
        "batch",
        "answers_not_cached",
        batch=batch_id,
        submitted=expected,
        cached=populated,
        note=f"The retrieved batch was NOT marked retrieved: {why}. Resuming would ask Grok "
        "for every request again (paid twice). Check the batch's metrics file (submitted_request_ids) "
        "and its results at xAI, fix the cause, then re-queue the batch job as ready",
    )
    raise BatchAnswersNotMapped(f"batch {batch_id}: {why}")


def _resumes_rounds(phase_script: str) -> bool:
    """Phase 2 and Phase 3 run their batch ROUNDS in the task: a retrieve task RESUMES them (batch
    mode stays on, the round count continues) instead of re-running the phase synchronously.
    """
    return "phase2" in phase_script or "phase3" in phase_script


def _book_latest_round() -> int:
    """The book's highest Phase 3 round on record (several batches were in flight, and the one
    answered last need not be the latest round); 0 when unreadable (said)."""
    from src.utils.job_queue import _get_table, latest_round

    try:
        return latest_round(_get_table(), "phase3", os.environ.get("BOOK_NAME", ""))
    except Exception as e:  # noqa: BLE001 - the batch's own round is used
        observe_warn(
            "batch",
            "latest_round_unreadable",
            error=type(e).__name__,
            note="the round count continues from this batch's round, which may be lower than "
            "the book's latest: the round cap then counts fewer rounds than ran",
        )
        return 0


def _retrieve_rerun_env(phase_script: str, batch_name: str = "") -> dict:
    """Environment for the retrieve re-run (it reads the cache the batch results populated).

    Phase 2 RESUMES its batch rounds: batch mode stays on (the next dependent stage is the next
    round, each waiting up to batch.in_task_wait_minutes) and ``BATCH_ROUND_START`` continues the
    book's round count from the retrieved batch's round, so the cap counts every round.

    Other phases re-run SYNCHRONOUSLY: BATCH_PHASE2=true in the task env would override the
    dropped --batch (phase2_extract._resolve_batch_mode: env wins) and re-queue every cache miss
    into a NEW batch instead of calling the API, so it is removed."""
    env = os.environ.copy()
    env["SKIP_RETRY"] = "1"
    env["PIPELINE_PHASE"] = Path(phase_script).stem
    if _resumes_rounds(phase_script):
        from src.utils.batch_rounds import round_of

        last = round_of(batch_name)
        if "phase3" in phase_script:
            last = max(last, _book_latest_round())
        env["BATCH_ROUND_START"] = str(last + 1)
        return env
    env.pop("BATCH_PHASE2", None)
    return env


def _submitted_from_dynamo_metrics(batch_id: str) -> list:
    """The batch's submitted (request_id, cache_type) pairs from its DynamoDB ``metrics#<id>``
    copy (``grok_client._save_metrics``). For a task killed right after submitting, before its
    metrics file reached S3 (the background sync runs every 2 min). [] when not found.
    """
    try:
        from src.utils.job_queue import submitted_pairs

        pairs = submitted_pairs(batch_id)
    except (
        Exception
    ) as e:  # noqa: BLE001 - a fallback: the caller reports nothing mapped
        observe(
            "batch",
            "metrics_fallback_failed",
            status="warn",
            batch=batch_id,
            err=e,
        )
        return []
    if pairs:
        observe(
            "batch",
            "metrics_from_dynamo",
            status="ok",
            batch=batch_id,
            requests=len(pairs),
        )
    return pairs


PHASE3_RESUME_LOCK_WAIT_S = 1800
PHASE3_RESUME_LOCK_POLL_S = 30


def _begin_phase3_resume(phase_script: str) -> bool:
    """A retrieve task is about to RESUME a handed-off Phase 3 run (its answers are cached): what
    ``run_phase`` does before a run, in the same order. True to go on, False when the task must
    end (it has said why): the book stays queued, and because the answers are cached a later
    Phase 3 run for it picks up where this one would have.

    - the lock: taken FIRST (waiting up to PHASE3_RESUME_LOCK_WAIT_S for another Phase 3 - in
      serial mode another book's, or this book's own run still firing batches), BEFORE the inputs
      are downloaded, so the run never works on a copy another run is changing, and the trigger
      cannot launch the same book while this task runs it. A task waiting holds no attempt;
    - then, with the lock: a batch of the book fired while this task waited (its run went on)
      means this is not the last one answered - the resume is left to that batch's retrieve
      (``_book_batches_still_out``), else its requests would be asked and paid for again;
    - the attempt: claimed (the hand-off gave its own back), so only a FAILED resume counts toward
      queue.phase3_max_attempts. A refusal means the book is deferred or held (alerted): the lock is
      given back;
    - the credit floor, OpenSERP and NAT: as at the start of a run (more spend follows).
    """
    global _lock_owned
    _lock_owned = (
        False  # until _wait_for_lock takes it: never delete a lock held by another
    )
    _acquire_nat_lease()
    if not _wait_for_lock(phase_script):
        _release_nat_lease()
        observe(
            "batch",
            "resume_waiting",
            status="ok",
            book=os.environ.get("BOOK_NAME", ""),
            note=(
                "another Phase 3 holds the lock; the book stays queued and its "
                "answers are cached, so the reconcile resumes it"
            ),
        )
        return False
    if _book_batches_still_out(_current_resume_batch) or not _claim_enrich_attempt():
        _remove_lock(phase_script)
        _release_nat_lease()
        return False
    try:
        _preflight_schema_upgrade()
        _preflight_balance_check(phase_script)
        _preflight_credit_check()
        _start_openserp_if_needed(phase_script)
    except Exception:
        # (a deliberate preflight stop frees the lock itself and exits: SystemExit passes)
        _remove_lock(phase_script)
        _release_nat_lease()
        raise
    return True


def _wait_for_lock(phase_script: str) -> bool:
    """Take the phase lock, waiting up to PHASE3_RESUME_LOCK_WAIT_S for it to be freed. The NAT
    lease is extended on every poll (it lasts 15 minutes; the wait can be 30). Marks the lock as
    this task's (``_lock_owned``) only when it was taken."""
    global _lock_owned
    deadline = time.monotonic() + PHASE3_RESUME_LOCK_WAIT_S
    while not _acquire_lock(phase_script):
        if time.monotonic() >= deadline:
            return False
        _heartbeat_nat_lease()
        time.sleep(PHASE3_RESUME_LOCK_POLL_S)
    _lock_owned = True
    return True


def _submitted_from_local_metrics(batch_id: str) -> list:
    """[(our request id, cache type), ...] in submission order, from the batch's local metrics
    file: ``submitted_request_ids`` (authoritative: our custom ids in order), else the older
    ``request_details``. [] when there is none (an unreadable metrics file is said)."""
    metrics_dir = WORKDIR / "output" / "metrics"
    for mf in sorted(
        metrics_dir.glob("batch_*.json"), key=lambda f: f.stat().st_mtime, reverse=True
    ):
        try:
            metrics = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            observe_warn(
                "batch",
                "metrics_unreadable",
                file=mf.name,
                error=type(e).__name__,
                note="A batch metrics file could not be read; the DynamoDB copy is used if "
                "this was the retrieved batch. Delete the file if it is corrupt",
            )
            continue
        if isinstance(metrics, dict) and metrics.get("batch_id") == batch_id:
            return _submitted_pairs(metrics)
    return []


def _submitted_pairs(metrics: dict) -> list:
    sri = metrics.get("submitted_request_ids") or []
    if not sri:
        return [
            (d["request_id"], d.get("cache_type", "default"))
            for d in metrics.get("request_details", [])
        ]
    pairs = []
    for pair in sri:
        if isinstance(pair, (list, tuple)):
            rid = pair[0] if pair else ""  # a malformed empty pair is skipped
            ct = pair[1] if len(pair) > 1 else "default"
        else:
            rid, ct = pair, "default"
        if rid:
            pairs.append((rid, ct))
    return pairs


def _cache_batch_answers(batch_id: str) -> int:
    """Retrieve the batch's results and put each answer in the cache under its own request id.
    Costs nothing and needs no lock or inputs (only the batch's metrics, downloaded by the caller).
    Returns how many answers were cached."""
    # Retrieve results in SUBMISSION ORDER. The xAI results API was thought not to echo our (it does; aligned by id first)
    # custom_id (only a server-assigned batch_request_id), so we map results to OUR
    # cache keys by POSITION against the submission-ordered request_details in metrics.
    api_key = os.environ.get("GROK_API_KEY", "")
    from src.utils.batch_api import retrieve_results_ordered, verify_served_models

    ordered_results = retrieve_results_ordered(api_key, batch_id)
    logger.info("Retrieved %d ordered results", len(ordered_results))
    verify_served_models(ordered_results, "batch_retrieve_only")

    # Load the submission-ordered (OUR cache key, cache_type) list. Prefer the new
    # submitted_request_ids (authoritative — our custom_ids in order); fall back to
    # request_details only for older metrics that predate that field. (The xAI results
    # API omits custom_id, so request_details[].request_id may be the server id — not
    # our cache key — which is why submitted_request_ids is preferred.)
    submitted = _submitted_from_local_metrics(
        batch_id
    ) or _submitted_from_dynamo_metrics(batch_id)

    from src.grok_client import GrokClient

    cache_dir = Path("/app/cache/api")
    cache_dir.mkdir(parents=True, exist_ok=True)
    grok_client = GrokClient(cache_dir)

    from src.utils.batch_api import requires_id_alignment

    mapped = _map_batch_results(
        submitted,
        ordered_results,
        batch_id,
        strict=requires_id_alignment(submitted, _current_phase_script),
    )
    populated = _populate_cache(grok_client, mapped.mapped, batch_id)
    _check_batch_answers(batch_id, submitted, mapped, populated)
    from src.utils import verdict_tally

    # YES / NO share of the link checks in this batch (owner 2026-12-14), on its job row. Only
    # tracking: it never fails the retrieve (the answers are cached already)
    try:
        verdict_tally.record(batch_id, verdict_tally.tally(mapped.mapped))
    except Exception as e:  # noqa: BLE001 - said; the retrieve goes on
        observe_warn(
            "batch",
            "verdict_tally_failed",
            batch=batch_id,
            error=type(e).__name__,
            note="the batch's YES/NO counts were not taken (its answers are cached as usual): "
            "scripts/batch_verdicts.py will not list it; see the traceback-free error type",
        )
    return populated


def run_retrieve_only(phase_script: str, extra_args: list, batch_id: str) -> None:
    """Retrieve completed batch results and re-run phase with cached data."""
    # Register the phase for the SIGTERM handler. Without this, a spot reclaim of a --retrieve-only
    # task hit _handle_sigterm with _current_phase_script="" → _final_sync("")/_remove_lock("") were
    # no-ops, so in-task entities were lost and the lock leaked (§1.0d H3).
    global _current_phase_script, _current_resume_batch, _lock_owned
    if "phase3" in phase_script:
        # a retrieve task never starts with the lock (the trigger did not launch it): until
        # _wait_for_lock takes it, no exit path, SIGTERM or NAT abort may delete a lock that
        # belongs to another run
        _lock_owned = False
    _current_phase_script = phase_script

    WORKDIR.mkdir(parents=True, exist_ok=True)
    _start_item_attempts_run(Path(phase_script).stem)
    _load_secrets()
    _patch_config()

    # READINESS GATE: the retrieve task makes Grok egress (retrieve_results) and runs
    # _post_process (SNS + trigger Lambda) — all NAT-only. Validate NAT is ready
    # (available + ACTIVE route + endpoints) with self-heal, the SAME contract as
    # run_phase/run_submit_only. Previously this path trusted the batch-poller's
    # state-only NAT wait (no route-active check) → the "available != routable" race.
    _ensure_nat_if_needed(phase_script)
    job = _retrieve_job(batch_id)

    os.environ["FORCE_DOWNLOAD_PARSED"] = "1"  # Retrieve needs all parsed files
    _setup_symlinks()
    if not _load_retrieved_answers(phase_script, batch_id):
        return  # a Phase 3 resume that could not start (said; the book stays queued)

    # Re-run the phase on the cached results. Phase 2 keeps --batch: it resumes its rounds.
    # Others re-run without it (hits cache; skip retry since batch results are authoritative).
    resume = _resumes_rounds(phase_script)
    sync = BackgroundSync(SYNC_INTERVAL)
    sync.start()
    env = _retrieve_rerun_env(phase_script, job.batch_name)
    cmd = [sys.executable, phase_script] + _scope_args(
        phase_script, _rerun_args(extra_args, resume)
    )
    logger.info("Re-running with cached results: %s", " ".join(cmd))
    # a resumed run spends again: watch the balance as run_phase does
    result = _run_child_watched(phase_script, cmd, env)
    sync.stop()
    if resume:
        # already marked retrieved; on failure it is marked failed in settle
        _current_resume_batch = ""  # the run ended: settled below, nothing to re-queue
        _settle_phase2_task(phase_script, result.returncode, retrieved_batch=batch_id)
        logger.info("Retrieve-only complete for batch %s", batch_id)
        return
    _finish_retrieve(phase_script, batch_id, result.returncode)


def _retrieve_job(batch_id: str) -> Any:
    """The batch's job row, its book (validated) set as BOOK_NAME; a missing job or an unsafe
    book exits 1, alerted."""
    from src.ingestion.book_slug import is_safe_slug
    from src.utils.job_queue import get_job, update_job_status

    job = get_job(batch_id)
    if not job:
        observe_error(
            "batch",
            "retrieve_job_missing",
            batch=batch_id,
            note="A retrieve task was launched for a batch with no job row, so its answers are "
            "NOT retrieved (paid, unused). Re-create its row with job_queue.enqueue_job (status "
            "pending) so the poller retrieves it, or re-run the phase for its book",
        )
        sys.exit(1)
    # Scope downloads to the book being retrieved (avoid processing entire backlog)
    if job.book and job.book != "unknown":
        if not is_safe_slug(job.book):
            # BOOK_NAME becomes a lock key, S3 prefixes, queue rows and --book: never from a
            # job row that is not a plain book name
            observe_error(
                "batch",
                "retrieve_book_rejected",
                batch=batch_id,
                book=str(job.book)[:80],
                note="the batch job names an unsafe book: not retrieved. Check the batch_job# "
                "row (who wrote it); delete it once checked",
            )
            update_job_status(batch_id, "failed")
            sys.exit(1)
        os.environ["BOOK_NAME"] = job.book
    logger.info(
        "Retrieving batch %s (%s/%s, %d reqs)",
        batch_id,
        job.phase,
        job.book,
        job.request_count,
    )
    return job


def _answers_cached(batch_id: str) -> bool:
    """Cache the batch's answers; False (the job marked ``failed``, already alerted) when none
    could be used - the batch is then NOT marked retrieved and no run resumes on it."""
    from src.utils.job_queue import update_job_status

    from src.utils import grok_models as _grok_models

    try:
        _cache_batch_answers(batch_id)
    except BatchAnswersNotMapped:
        update_job_status(batch_id, "failed")
        return False
    except (
        _grok_models.GrokModelUnavailable
    ) as stop:  # a BaseException: no handler below sees it
        _stop_for_grok(stop, batch_id)
    return True


def _grok_stop_cause(stop: BaseException) -> str:
    """``funding`` / ``connectivity`` (wait, then retry) or ``config`` (waiting does not fix it: a
    retired or unknown model, or a credit gate with no budget set). The order matters: every
    stop derives from ``GrokModelUnavailable``, and a misconfigured gate is a kind of funding stop.
    """
    from src.utils import grok_models as gm

    if isinstance(stop, gm.GrokGateMisconfigured):
        return "config"
    if isinstance(stop, gm.GrokFundsExhausted):
        return "funding"
    if isinstance(stop, gm.GrokUnreachable):
        return "connectivity"
    return "config"


def _park_retrieve_job(batch_id: str, cause: str) -> str:
    """Stop the poller launching a paid retrieve task for ``batch_id`` every cycle after a Grok
    stop. funding / connectivity: its claim lapses after the queue's retry interval (a retrieve
    task is tried again then, and the wait doubles with each stop). config (a retired model): the job is marked ``failed`` so it is
    never retrieved until an operator fixes the model and sets it ``ready``. Returns the sentence
    the alert carries. Never raises."""
    from src.utils import job_queue, pending_queue

    try:
        if cause == "config":
            job_queue.update_job_status(batch_id, "failed")
            return (
                f"Batch {batch_id} is marked failed, so no more retrieve tasks start for it. "
                "After fixing config.yaml (api.grok.model / model_map), run "
                f"`job_queue.update_job_status('{batch_id}', 'ready')` to retrieve it"
            )
        base = pending_queue.defer_retry_minutes(_config_or_empty())
        wait = job_queue.park_retrieve(batch_id, base * 60)
        return (
            f"Batch {batch_id} is retrieved again after about {max(1, wait // 60)} minutes "
            "(no retrieve task starts before then; the wait doubles with each stop of this "
            f"batch, up to {job_queue.RETRIEVE_PARK_CAP_S // 3600} hours)"
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - said: the poller may relaunch a paid retrieve
        observe_error(
            "batch",
            "retrieve_not_parked",
            batch=batch_id,
            cause=cause,
            err=type(e).__name__,
            note="the Grok stop could not be recorded on the batch, so the poller may start "
            "another retrieve task for it. Check the task role's dynamodb access; stop it by "
            f"hand: job_queue.update_job_status('{batch_id}', 'failed')",
        )
        return "The batch could not be parked: the poller may retry it"


def _stop_for_grok(stop: BaseException, batch_id: str = "") -> NoReturn:
    """A Grok stop (``grok_models``: outage, no funds, model gone) reached this wrapper process -
    in a retrieve-only run, which asks Grok for the batch's results itself. Park the batch's job,
    alert once with what happens next, free the lock and the NAT lease, exit with the stop's code
    (``stop_cause``). Before: the stop escaped as a traceback, with no alert, the lock held and
    the job left for the poller to retry at full price."""
    from src.utils import stop_cause

    cause = _grok_stop_cause(stop)
    parked = _park_retrieve_job(batch_id, cause) if batch_id else ""
    event = "grok_model_unavailable" if cause == "config" else f"grok_{cause}"
    _alert_phase_stopped(
        event,
        f"Grok stopped this task ({type(stop).__name__}) while it "
        + (f"retrieved batch {batch_id}. " if batch_id else "ran. ")
        + (parked + ". " if parked else "")
        + _queue_followup(cause, f"{type(stop).__name__}: {str(stop)[:120]}"),
        **({"batch": batch_id} if batch_id else {}),
    )
    try:
        _remove_lock(_current_phase_script)
    except Exception as e:  # noqa: BLE001 - the exit still happens
        observe_error(
            "lock",
            "release_failed",
            err=type(e).__name__,
            note="the phase lock was not removed and blocks a re-trigger until its TTL; "
            "delete the .lock file under output/ for this book in S3",
        )
    _release_nat_lease()
    sys.exit(
        {
            "funding": stop_cause.EXIT_FUNDING,
            "connectivity": stop_cause.EXIT_CONNECTIVITY,
        }.get(cause, stop_cause.EXIT_CONFIG)
    )


def _load_retrieved_answers(phase_script: str, batch_id: str) -> bool:
    """Put the batch's answers in the cache and download the inputs. Phase 3: the answers first
    (free, no lock, only the metrics), then the lock, THEN the inputs - a resumed run must not
    work on a copy another run is still changing; False when the resume could not start.
    """
    global _current_resume_batch
    from src.utils.job_queue import update_job_status

    if "phase3" in phase_script:
        _download_s3_prefix(_s3_client(), "output/metrics/")
        if not _answers_cached(batch_id):
            return False
        update_job_status(batch_id, "retrieved")
        if _book_batches_still_out(batch_id):
            return False  # its answers are cached; the book's last batch answered resumes it
        _current_resume_batch = batch_id
        if not _begin_phase3_resume(phase_script):
            _current_resume_batch = (
                ""  # nothing is running: a SIGTERM must not re-queue it
            )
            return False
        _download_inputs_or_hold(phase_script)
        _stamp_schema_versions()
        return True
    _download_inputs(phase_script)
    # Download metrics so cache_type mapping is available for result classification
    _download_s3_prefix(_s3_client(), "output/metrics/")
    if not _answers_cached(batch_id):
        return False
    if _resumes_rounds(phase_script):
        # the answers are in the (shared) cache: the job is retrieved NOW, not after the resumed
        # run - that run can take several 90-min rounds, past the poller's retrieve claim, and a
        # still-"ready" job would be retrieved again by a second task on the same book. A
        # reclaim mid-run puts it back to ready (_handle_sigterm).
        update_job_status(batch_id, "retrieved")
        _current_resume_batch = batch_id
    return True


def _book_batches_still_out(batch_id: str) -> bool:
    """Whether another Phase 3 batch of this book is still being answered (a run fires several
    without waiting): then this retrieve only caches its answers and ends, and the LAST one
    answered resumes the run - one resume, not one per batch. Each retrieve marks its own batch
    retrieved BEFORE asking, so two answered together cannot both leave it to the other. An
    unreadable table resumes (the book's lock keeps a second run off it)."""
    from src.utils.job_queue import _get_table, live_batch_for

    book = os.environ.get("BOOK_NAME", "")
    try:
        other = live_batch_for(_get_table(), "phase3", book)
    except Exception as e:  # noqa: BLE001 - said; resuming is the safe side
        observe_warn(
            "batch",
            "siblings_unreadable",
            batch=batch_id,
            error=type(e).__name__,
            note="could not check the book's other batches: resuming now (the lock keeps a "
            "second run off the book)",
        )
        return False
    if not other:
        return False
    observe(
        "batch",
        "resume_left_to_last",
        status="ok",
        batch=batch_id,
        waiting_for=other,
        book=book,
        note="answers cached; the book's last batch answered resumes the run",
    )
    return True


def _rerun_args(extra_args: list, resume: bool) -> list:
    """A resumed run (Phase 2 rounds) keeps --batch; any other re-run drops it (cache hits)."""
    if not resume:
        return [a for a in extra_args if a != "--batch"]
    return list(extra_args) if "--batch" in extra_args else ["--batch", *extra_args]


def _finish_retrieve(phase_script: str, batch_id: str, returncode: int) -> None:
    """A non-resumed retrieve re-run ended: sync, then mark the job and post-process (or exit
    with the failure)."""
    from src.utils.job_queue import update_job_status

    if returncode != 0:
        _final_sync_failed_phase(phase_script)
        logger.error("Retrieve phase exited with code %d", returncode)
        _audit_failed_phase2(phase_script, returncode)
        update_job_status(batch_id, "failed")
        sys.exit(returncode)
    _final_sync(phase_script)
    update_job_status(batch_id, "retrieved")
    _post_process(phase_script)
    logger.info("Retrieve-only complete for batch %s", batch_id)


def _dispatch(argv: list) -> None:
    """Run the requested mode. A wrapper crash (an Exception, not a deliberate SystemExit) sends
    one alert before it propagates (task 1.1): before, only the traceback was left."""
    from src.utils import grok_models as _grok_models

    try:
        if argv[1] == "--submit-only":
            run_submit_only(argv[2], argv[3:])
        elif argv[1] == "--retrieve-only":
            run_retrieve_only(argv[3], argv[4:], batch_id=argv[2])
        else:
            run_phase(argv[1], argv[2:])
    except _grok_models.GrokModelUnavailable as stop:
        # a BaseException, so the clause below never sees it: any Grok call the wrapper itself
        # makes (the retrieve) that stops the run ends here, alerted and cleaned up
        _stop_for_grok(stop, argv[2] if argv[1] == "--retrieve-only" else "")
    except (
        Exception
    ) as crash:  # SystemExit is not an Exception: deliberate exits pass through
        # the lock first (the NAT lease is released at exit): a crash on any path - including
        # the final sync's RecordLockTimeout on a success path - must not leave the phase locked
        # for its TTL, blocking the re-trigger the alert asks for
        try:
            _remove_lock(_current_phase_script)
        except Exception as e:  # noqa: BLE001 - the alert below still goes out
            observe_error(
                "lock",
                "release_failed",
                err=type(e).__name__,
                note="the phase lock was not removed and blocks a re-trigger until its TTL; "
                "delete the .lock file under output/ for this book in S3",
            )
        if isinstance(crash, RecordLockTimeout):
            note = (
                "the phase finished but some shared records were NOT uploaded: another task "
                "held their record lock (record_lock.timeout names them). Re-trigger the phase "
                "for this book; its answers are cached, so the re-run is cheap"
            )
        else:
            note = (
                "the task's wrapper (ecs_entrypoint.py) crashed before the phase finished; see "
                "the traceback in this task's log, fix it, then re-trigger the phase for this book"
            )
        _alert_phase_stopped("crashed", note, error=type(crash).__name__)
        raise


def _refuse_unsafe_book_name() -> None:
    """BOOK_NAME goes into S3 prefixes, lock keys, ``--book`` and cache paths: a name that is not
    a safe slug (``book_slug.is_safe_slug``) stops the task before any of that (exit 2).
    """
    from src.ingestion.book_slug import is_safe_slug

    book = os.environ.get("BOOK_NAME", "")
    # a leading "-" would read as an option of the phase script (``--book -x``)
    if book and (not is_safe_slug(book) or book.startswith("-")):
        observe_error(
            "task",
            "unsafe_book_name",
            book=book[:80],
            note="BOOK_NAME is not a safe slug, so the task stopped before touching S3 or "
            "DynamoDB. Fix the launch (the slug rule: src/ingestion/book_slug.py)",
        )
        sys.exit(2)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(
            "Usage: ecs_entrypoint.py <phase_script> [args...]\n"
            "       ecs_entrypoint.py --submit-only <phase_script> [args...]\n"
            "       ecs_entrypoint.py --retrieve-only <batch_id> <phase_script> [args...]"
        )
        sys.exit(1)
    _refuse_unsafe_book_name()

    # M3 (§4): acquire a NAT lease for the WHOLE lifetime of this task, once,
    # regardless of which path runs (phase / submit-only / retrieve-only). This
    # closes the gap where the retrieve-only task held no lease, and guarantees a
    # task's egress demand is always represented while it lives. atexit release is
    # a backstop; SIGTERM + explicit release paths still fire.
    _acquire_nat_lease()
    import atexit as _atexit

    _atexit.register(_release_nat_lease)

    _dispatch(sys.argv)

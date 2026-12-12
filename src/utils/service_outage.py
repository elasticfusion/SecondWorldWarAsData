"""One way to report that an external or AWS service did not answer (task 1.2f, owner
2026-11-18: "deferred yes, dropped never"; every service failure is resumable).

* ``failed(service, op, reason)`` - an outage, not an answer: a counted OBSERV
  ``<service>.unavailable`` warning that says what to check, and a note in the current ``watch()``
  scope so the work item it happened in is NOT recorded as a genuine miss ("not found online",
  "not on archive.org") - it is retried next run instead. With ``stop_after`` (an AWS service a
  run cannot do without) that many failures in a row stop the run like an unreachable Grok
  (``grok_models.ServiceUnreachable``: Phase 3 exits EXIT_CONNECTIVITY, the book is deferred and
  resumes on its own). Outside a phase task (a Lambda, a script) nothing is stopped.
* ``ok(service)`` - the service answered: its failure streak starts again.
* ``watch()`` - collect the outages of one work item (one citation, one image), including those
  hit by work it hands to a thread pool: ``OutagePool`` (or ``carry``) runs each task in the
  submitter's watch scope (owner 2026-11-20). Only that scope is carried, no other context.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

_streaks: Dict[str, int] = {}
_run_failed: set = set()  # services that failed at least once in this run (a process)
_run_ok: set = set()  # services that answered at least once in this run
_run_ops: Dict[str, set] = {}  # each failed service's failed operations this run
UNCONFIGURED_OPS = frozenset(
    {"no_api_key"}
)  # a missing key: configuration, not an outage
DOWN_STREAK = 2  # failures in a row at the end of a run: down (one late failure is not)
_lock = threading.Lock()
_scope: contextvars.ContextVar[Optional[List[str]]] = contextvars.ContextVar(
    "service_outage_scope", default=None
)

# what to check, per service (the counted warning must be actionable)
_CHECK = {
    "archive_org": "archive.org status (https://archive.org) and this task's network path",
    "gutendex": "https://gutendex.com and this task's network path",
    "openserp": "the OpenSERP ECS service and its /health",
    "nara": "the NARA API key secret (<env>-wwii-pipeline/nara-api-key) and catalog.archives.gov",
    "dynamodb": "DynamoDB service health and the task role's access to the api-cache table",
    "image_host": "the image host named in the log line (an outage, not a dead link)",
    "s3": "S3 service health and the task role's access to the data bucket",
    "grok": "the xAI status page (https://status.x.ai), the API key secret and remaining credit",
    "grokipedia": "https://grokipedia.com status and this task's network path (NAT)",
    "google_redirect": "whether www.google.com answers this task's egress (NAT): OpenSERP's "
    "Google results are google.com/goto redirects resolved from here (src/utils/search_redirect)",
}


@contextlib.contextmanager
def watch() -> Iterator[List[str]]:
    """The services that failed while this work item ran (empty = every source answered)."""
    seen: List[str] = []
    parent = _scope.get()
    token = _scope.set(seen)
    try:
        yield seen
    finally:
        _scope.reset(token)
        if (
            parent is not None
        ):  # an outage inside a nested scope is one in the outer scope too
            with _lock:
                parent.extend(s for s in seen if s not in parent)


def carry(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``fn`` bound to the CURRENT watch scope, to run in another thread: outages it reports land
    in that scope (a pool thread does not inherit context variables). No scope: unchanged.
    """
    seen = _scope.get()

    def run(*args: Any, **kwargs: Any) -> Any:
        token = _scope.set(seen)
        try:
            return fn(*args, **kwargs)
        finally:
            _scope.reset(token)

    return run


class OutagePool(ThreadPoolExecutor):
    """A ThreadPoolExecutor whose tasks report outages into the submitter's ``watch()`` scope
    (``carry``); ``map`` goes through ``submit`` too."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future:
        return super().submit(carry(fn), *args, **kwargs)


def _in_phase_task() -> bool:
    return os.environ.get("PIPELINE_PHASE", "").startswith("phase")


def failed(service: str, op: str, reason: str, stop_after: Optional[int] = None) -> int:
    """Record one outage of ``service`` (see the module docstring). Returns the streak."""
    from src.utils.observe import observe_warn_counted

    with _lock:
        streak = _streaks.get(service, 0) + 1
        _streaks[service] = streak
        _run_failed.add(service)
        _run_ops.setdefault(service, set()).add(op)
    seen = _scope.get()
    if seen is not None:
        with _lock:  # a watch scope may be shared by pool threads (carry)
            if service not in seen:
                seen.append(service)
    observe_warn_counted(
        service,
        "unavailable",
        key=(op,),
        note=(
            f"{service} did not answer ({op}); the work it was for is retried next run, never "
            f"recorded as a miss. Check {_CHECK.get(service, service)} if this repeats"
        ),
        op=op,
        reason=str(reason)[:80],
        streak=streak,
    )
    if stop_after and streak >= stop_after and _in_phase_task():
        from src.utils import grok_models

        grok_models.stop_run(
            grok_models.ServiceUnreachable,
            service,
            f"{streak} {op} failures in a row ({str(reason)[:80]})",
        )
    return streak


# DynamoDB failures in a row before a phase run stops: the URL registry and search cache cannot
# coordinate without it (a few throttles are retried; a lasting outage defers the book)
DYNAMO_STOP_AFTER = 10


def dynamodb_failed(op: str, e: BaseException) -> int:
    """One DynamoDB call failed (not a conditional-check miss): see ``failed``."""
    return failed("dynamodb", op, type(e).__name__, stop_after=DYNAMO_STOP_AFTER)


def deferred(service: str, op: str) -> None:
    """``service`` answered "not yet" (e.g. a fresh Google /goto: ``search_redirect.NOT_READY``):
    the current ``watch()`` scope notes it like an outage - the work item's answer is not cached
    and the item is not recorded as a miss - but it is NOT a failure: no streak, not reported as
    down at the end of the run, no warning. The caller counts it (its own summary says how many);
    ``op`` is kept for the record only."""
    seen = _scope.get()
    if seen is not None:
        with _lock:
            if service not in seen:
                seen.append(service)
    logger.debug("service_outage.deferred %s (%s)", service, op)


def ok(service: str) -> None:
    """The service answered: its failure streak starts again."""
    with _lock:
        _streaks.pop(service, None)
        _run_ok.add(service)


def this_run() -> Dict[str, List[str]]:
    """``{"failed", "answered", "down", "unconfigured"}``: the services that failed at least once in
    this run, those that answered at least once, those DOWN when it ended (``DOWN_STREAK`` failures
    in a row at the end, or it never answered: D37-5 retries the book later; one bad query among
    answers is not an outage), and those that only failed for want of configuration (a missing API
    key: not an outage, never retried for)."""
    with _lock:
        unconfigured = {s for s, ops in _run_ops.items() if ops <= UNCONFIGURED_OPS}
        down = {
            s
            for s in _run_failed
            if _streaks.get(s, 0) >= DOWN_STREAK
            or (s not in _run_ok and _streaks.get(s))
        }
        return {
            "failed": sorted(_run_failed),
            "answered": sorted(_run_ok),
            "down": sorted(down - unconfigured),
            "unconfigured": sorted(unconfigured),
        }


def what_to_check(service: str) -> str:
    """What to look at when ``service`` does not answer (the counted warning's wording)."""
    return _CHECK.get(service, service)


def reset() -> None:
    """Forget every streak (tests; a new run in the same process)."""
    with _lock:
        _streaks.clear()
        _run_failed.clear()
        _run_ok.clear()
        _run_ops.clear()

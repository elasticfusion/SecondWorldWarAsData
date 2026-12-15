"""Exit codes a phase script uses to say WHY it stopped, when the cause is not the book's fault
(task 1.2b, owner 2026-11-18). The ECS wrapper maps them to a queue deferral
(src/utils/pending_queue.defer) that gives the attempt back and resumes automatically, instead of
counting a failure. Any other non-zero exit is an ordinary failure (counted, capped).

Raised by: Grok funds running out mid-run, Grok or the network unreachable after the shared
client's retries (D8, task 1.2e: ``grok_models.GrokFundsExhausted`` / ``GrokUnreachable``, mapped
here by ``run_main``). 3/4 are run_scope_guard's and 75 is Phase 2's batch hand-off.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

EXIT_FUNDING = 80
EXIT_CONNECTIVITY = 81
# A Phase 3 step raised and stopped partway (owner 2026-11-18): the book is NOT finished - it stays
# queued and is retried (an ordinary failure: counted, capped). Data corruption is the exception:
# a retry cannot fix it, so the book is held for the operator and the alert says so loudly.
EXIT_STEP_FAILED = 82
EXIT_DATA_CORRUPT = 83
# The run's configuration forbids Grok calls (credit gating on without a usable budget): held for
# the operator, a retry cannot fix it
EXIT_CONFIG = 84

_CAUSE_BY_EXIT = {
    EXIT_FUNDING: "funding",
    EXIT_CONNECTIVITY: "connectivity",
    EXIT_DATA_CORRUPT: "failure",  # held for the operator (pending_queue MANUAL_RESUME)
    EXIT_CONFIG: "config",  # held for the operator (pending_queue MANUAL_RESUME)
}


# What each exit code of a phase run means, for the failure alert (an operator cannot read "81")
EXIT_MEANING = {
    1: "the phase crashed with an unhandled error",
    3: "the run-scope guard refused the run (scope does not match what was declared)",
    4: "the run-scope guard refused an undeclared large run",
    EXIT_FUNDING: "xAI credit ran out (funding)",
    EXIT_CONNECTIVITY: "Grok or OpenSERP was unreachable (connectivity)",
    EXIT_STEP_FAILED: "a Phase 3 step raised and stopped partway (step failure)",
    EXIT_DATA_CORRUPT: "a stored record is corrupt (data corruption)",
    EXIT_CONFIG: "the run's configuration forbids Grok calls (config)",
    137: "the task was killed (SIGKILL: out of memory, or ECS's stop timeout)",
    143: "the task was stopped by SIGTERM (Spot reclaim, deploy or manual stop)",
    -1: "the watchdog found no activity and stopped the run (stalled)",
}


def describe_exit(code: int) -> str:
    """A human-readable meaning of a phase exit code ('an unrecognised exit code' if unknown)."""
    return EXIT_MEANING.get(code, "an unrecognised exit code")


class RecordCorrupt(ValueError):
    """A record the book has already STORED (``output/<entity>/*.json``) cannot be read or fails
    its schema. Raised only by the readers of stored records (``entity_records.read_record``),
    never for a service answer: an HTML error page, a Grok reply that does not parse or a write
    guard rejecting an LLM answer are retryable faults of a service, and classing them as
    corruption would let untrusted content hold a book. A ``ValueError`` so existing
    ``except ValueError`` handlers keep working."""

    def __init__(self, path: Any, reason: str):
        super().__init__(f"stored record {path} is corrupt: {reason}")
        self.path = str(path)


def is_data_corruption(error: BaseException) -> bool:
    """True if ``error`` is, or was raised from, a ``RecordCorrupt`` (the book's own stored data
    is bad, so a retry cannot fix it). Walks the explicit ``__cause__`` chain (``raise X from
    e``), so a step that wraps the error keeps the classification. The implicit ``__context__``
    is not followed: a step that caught a RecordCorrupt, set the record aside and then hit an
    unrelated error inside that ``except`` must not hold the book. Any other error is not
    corruption."""
    seen: set = set()
    e: Optional[BaseException] = error
    while e is not None and id(e) not in seen:
        if isinstance(e, RecordCorrupt):
            return True
        seen.add(id(e))
        e = e.__cause__
    return False


# Where a stopped phase says WHY (cause + detail) for the ECS wrapper, which sees only the exit code:
# set by the wrapper for each phase process (ecs_entrypoint._run_child), which clears it first
STOP_DETAIL_ENV = "STOP_DETAIL_PATH"


def record_stop(
    cause: str, detail: str, search: Optional[Dict[str, int]] = None
) -> None:
    """Write this stop's cause and detail where the wrapper reads them (``STOP_DETAIL_PATH``), so
    its deferral and alert can name the service that stopped the run (an OpenSERP outage is a
    ``connectivity`` stop like a Grok outage, but waits longer and is fixed elsewhere). Not a
    record: a small sidecar the wrapper deletes before each run. ``search``: the run's OpenSERP
    counts (``phase3_summary.search_counts``) for a search stop, so the alert can say how degraded
    the searching was. Never raises."""
    path = os.environ.get(STOP_DETAIL_ENV)
    if not path:
        return
    try:
        body: Dict[str, Any] = {"cause": cause, "detail": str(detail)[:300]}
        if search:
            body["search"] = {str(k): int(v) for k, v in search.items()}
        Path(path).write_text(json.dumps(body), encoding="utf-8")
    except OSError as e:
        logger.warning(
            "stop detail not written (%s): the alert names only the cause", e
        )


def is_search_block(detail: str) -> bool:
    """A connectivity stop caused by OpenSERP (its search engines blocked the task's egress, or
    the service is down: ``grok_models.ServiceUnreachable`` from ``where="openserp"``), not by
    Grok. It waits longer before the book is retried (``pending_queue``)."""
    return str(detail).strip().lower().startswith("openserp")


def read_stop(path: Path) -> Dict[str, str]:
    """The stop's {cause, detail} written by ``record_stop`` ({} when none or unreadable)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return (
        {k: str(data.get(k, "")) for k in ("cause", "detail")}
        if isinstance(data, dict)
        else {}
    )


def read_stop_search(path: Path) -> Dict[str, int]:
    """The OpenSERP counts a search stop recorded (``record_stop(search=...)``), {} when none."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        search = data.get("search") if isinstance(data, dict) else None
        return {str(k): int(v) for k, v in search.items()} if search else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _search_counts_for(detail: str) -> Optional[Dict[str, int]]:
    """The run's OpenSERP counts when this stop is OpenSERP's (``is_search_block``), else None."""
    if not is_search_block(detail):
        return None
    from src.utils.phase3_summary import search_counts

    return search_counts()


def run_main(main: Callable[[], Any]) -> Any:
    """Run a phase script's ``main`` and turn a Grok stop into its exit code. Other exits and
    exceptions are unchanged (a model that is gone still stops the run with an error).
    """
    from src.utils.grok_models import (
        GrokFundsExhausted,
        GrokGateMisconfigured,
        GrokUnreachable,
    )
    from src.utils.observe import observe_error

    from src.utils.wikimedia_client import WikimediaBlocked

    try:
        return main()
    except WikimediaBlocked as e:
        record_stop("wikimedia_blocked", str(e))
        # owner TODO Q18: a Wikimedia 403 stops the run and a PERSON finds out why; held for the
        # operator (like a config stop), never resumed on its own into the same 403.
        # escalate=False: wikimedia.blocked already alerted with the host, User-Agent and checks
        observe_error(
            "phase",
            "stopped",
            escalate=False,
            cause="wikimedia_blocked",
            detail=str(e)[:200],
            note="Wikimedia refused the pipeline (HTTP 403): see the wikimedia.blocked alert "
            "for what to check (User-Agent / WIKIMEDIA_CONTACT, egress IP block, request rate); "
            "fix it, then `python3 scripts/resume_book.py <book>`",
        )
        return EXIT_CONFIG
    except GrokGateMisconfigured as e:
        record_stop("config", str(e))
        # escalate=False: credit_gate's no_budget/bad_budget alert and the run's failure notice
        # already say it
        observe_error(
            "phase",
            "stopped",
            escalate=False,
            cause="config",
            detail=str(e)[:200],
            note="credit gating is on without a usable budget: set cost.budget_usd (or "
            "GROK_BUDGET_USD), then `python3 scripts/resume_book.py <book>`",
        )
        return EXIT_CONFIG
    except GrokFundsExhausted as e:
        record_stop("funding", str(e))
        # escalate=False: the exit code makes ecs_entrypoint._notify_failure publish the run's
        # "<phase> FAILED" alert, which names the funding stop and what to do
        observe_error(
            "phase",
            "stopped",
            escalate=False,
            cause="funding",
            detail=str(e)[:200],
            note="xAI credit is exhausted: top up at https://console.x.ai (Billing); the book "
            "is deferred and resumes on its own",
        )
        return EXIT_FUNDING
    except GrokUnreachable as e:
        record_stop("connectivity", str(e), _search_counts_for(str(e)))
        # escalate=False: same run-failure alert as the funding stop above
        observe_error(
            "phase",
            "stopped",
            escalate=False,
            cause="connectivity",
            detail=str(e)[:200],
            note=(
                "OpenSERP stopped answering (its search engines block the NAT's IP, or the "
                "service is down): check /ecs/<env>-wwii-openserp for CAPTCHA / blocked; the "
                "book is deferred and retried after queue.search_block_retry_hours"
                if is_search_block(str(e))
                else "Grok (api.x.ai) was unreachable: check the task's network (NAT) and "
                "https://status.x.ai; the book is deferred and resumes on its own"
            ),
        )
        return EXIT_CONNECTIVITY


def cause_for_exit(returncode: int) -> Optional[str]:
    """The deferral cause for a phase exit code, or None for an ordinary failure."""
    return _CAUSE_BY_EXIT.get(returncode)

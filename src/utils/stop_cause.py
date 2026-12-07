"""Exit codes a phase script uses to say WHY it stopped, when the cause is not the book's fault
(task 1.2b, owner 2026-11-18). The ECS wrapper maps them to a queue deferral
(src/utils/pending_queue.defer) that gives the attempt back and resumes automatically, instead of
counting a failure. Any other non-zero exit is an ordinary failure (counted, capped).

Raised by: Grok funds running out mid-run, Grok or the network unreachable after the shared
client's retries (D8, task 1.2e: ``grok_models.GrokFundsExhausted`` / ``GrokUnreachable``, mapped
here by ``run_main``). 3/4 are run_scope_guard's and 75 is Phase 2's batch hand-off.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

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
        # escalate=False: same run-failure alert as the funding stop above
        observe_error(
            "phase",
            "stopped",
            escalate=False,
            cause="connectivity",
            detail=str(e)[:200],
            note="Grok (api.x.ai) was unreachable: check the task's network (NAT) and "
            "https://status.x.ai; the book is deferred and resumes on its own",
        )
        return EXIT_CONNECTIVITY


def cause_for_exit(returncode: int) -> Optional[str]:
    """The deferral cause for a phase exit code, or None for an ordinary failure."""
    return _CAUSE_BY_EXIT.get(returncode)

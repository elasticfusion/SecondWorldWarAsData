"""The Phase 3 run-health heartbeat: ONE "still running" notice when a run is long or costly, then
at most one per ``heartbeat_every_hours``; silent otherwise (owner-approved, audit #5).

The wrapper's balance monitor calls ``Heartbeat.tick`` after each balance read (every
``balance_check_minutes``), so there is no extra xAI call. Abnormal means the task has run longer
than ``phase3.heartbeat_after_hours`` (default 6) or its xAI balance fell more than
``phase3.heartbeat_spend_usd`` (default 10). The keys are soft-coded: a missing or invalid value
falls back to its default. The last notice time is per PROCESS (module state), so a task that runs
the phase and then its retrieve re-run sends no second notice inside the interval; a relaunched
task starts its own clock. The balance monitor ticks after an unreadable read too (``usd=None``),
so the time trigger works while xAI is down; with the balance check disabled there is no heartbeat.
"""

import os
import re
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

from src.utils import phase3_summary
from src.utils.observe import bound_book_name, observe, publish_alert

_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")  # ids pasted into the stop command

# the last delivered notice of THIS process (all Heartbeat instances share it)
_last_sent: list = [None]
_last_lock = threading.Lock()


def reset() -> None:
    """Forget the last notice (tests / a new process)."""
    with _last_lock:
        _last_sent[0] = None


def _token(value: str, fallback: str) -> str:
    return value if _SAFE_TOKEN.fullmatch(value or "") else fallback


def _count(value: Any) -> str:
    """A sidecar count as text: a non-negative int, else 'unknown'."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return "unknown"
    return str(n) if n >= 0 else "unknown"


DEFAULTS = {
    "heartbeat_after_hours": 6.0,
    "heartbeat_spend_usd": 10.0,
    "heartbeat_every_hours": 6.0,
}


def settings(config: Optional[dict]) -> Dict[str, float]:
    """The three ``phase3.*`` heartbeat settings; a missing, non-numeric or non-positive value
    uses its default."""
    section = (config or {}).get("phase3")
    section = section if isinstance(section, dict) else {}
    out = {}
    for key, default in DEFAULTS.items():
        try:
            value = float(section.get(key, default))
        except (TypeError, ValueError):
            value = default
        out[key] = value if value > 0 else default
    return out


class Heartbeat:
    """Decides, from each balance read, whether the run is abnormal and a heartbeat is due."""

    def __init__(
        self,
        config: Optional[dict],
        started_at: float,
        start_balance: Optional[float],
        progress_path: Any = "",
        clock: Callable[[], float] = time.time,
    ):
        self._cfg = settings(config)
        self._started = started_at
        self._start_balance = start_balance
        self._progress_path = progress_path
        self._clock = clock
        self.sent = 0

    def due(self, spend: Optional[float], now: float) -> bool:
        """True when the run is abnormal (long or costly) and none was sent within the interval."""
        hours = (now - self._started) / 3600.0
        abnormal = hours >= self._cfg["heartbeat_after_hours"] or (
            spend is not None and spend >= self._cfg["heartbeat_spend_usd"]
        )
        if not abnormal:
            return False
        with _last_lock:
            last = _last_sent[0]
        return (
            last is None or (now - last) / 3600.0 >= self._cfg["heartbeat_every_hours"]
        )

    def tick(self, usd: Optional[float]) -> bool:
        """Called with each balance read. Sends the heartbeat when due; True when sent. Never
        raises."""
        try:
            now = self._clock()
            spend = phase3_summary.spend_usd(self._start_balance, usd)
            if not self.due(spend, now):
                return False
            subject, body = self.message(spend, now - self._started)
            sent = publish_alert(subject, body, attempts=1)
            if sent:
                with _last_lock:
                    _last_sent[0] = now
                self.sent += 1
                observe("phase3", "heartbeat", status="ok", n=self.sent)
            else:
                # not delivered: tried again at the next read, said by publish_alert's own line
                observe(
                    "phase3",
                    "heartbeat_not_sent",
                    status="warn",
                    note="the 'still running' notice reached nobody; tried again at the next "
                    "balance read",
                )
            return sent
        except Exception as e:  # noqa: BLE001 - a heartbeat must never stop the run
            observe(
                "phase3",
                "heartbeat_failed",
                status="warn",
                err=type(e).__name__,
                note="the 'still running' notice could not be built",
            )
            return False

    def message(self, spend: Optional[float], seconds: float) -> Tuple[str, str]:
        """(subject, body) of the heartbeat."""
        book = bound_book_name(os.environ.get("BOOK_NAME", ""))
        task = _token(os.environ.get("ECS_TASK_ID", ""), "<task-id>")
        env = _token(os.environ.get("ENV_NAME", ""), "dev")
        region = _token(
            os.environ.get("AWS_REGION", "")
            or os.environ.get("AWS_DEFAULT_REGION", ""),
            "us-east-1",
        )
        progress = phase3_summary.read_progress(self._progress_path)
        search = progress.get("search")
        search = search if isinstance(search, dict) else {}
        step = str(progress.get("step") or "")[:60]
        state = str(progress.get("state") or "?")[:20]
        lines = [
            f"Phase 3 is still running for {book}.",
            f"Running: {phase3_summary.duration_text(seconds)} (this task). "
            f"Grok spend so far: {phase3_summary.spend_text(spend)} (xAI balance fall; all "
            "tasks in this window).",
            "Step: " + (f"{step} ({state})" if step else "unknown (not yet reported)"),
            "Entities enriched so far: " + _count(progress.get("enriched")),
            "OpenSERP breaker opens: " + _count(search.get("breaker_opened")),
            "",
            "Nothing to do unless this is unexpected. To stop it (the book resumes where it "
            f"left off): aws ecs stop-task --cluster {env}-wwii-pipeline --task {task} "
            f"--region {region}",
            "Next heartbeat in at least "
            f"{self._cfg['heartbeat_every_hours']:g} h, only while the run stays long or costly.",
        ]
        subject = (
            f"WWII Pipeline: Phase 3 still running — {book} "
            f"({phase3_summary.duration_text(seconds)}, {phase3_summary.spend_text(spend)})"
        )
        return subject, "\n".join(lines)

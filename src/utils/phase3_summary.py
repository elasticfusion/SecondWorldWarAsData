"""The Phase 3 run summary: what the completion notice (and a search stop's failure notice) says
about how the run really went.

Two sides, because the phase script and the ECS wrapper are separate processes:

- the phase script ``snapshot()``s its in-process counters (the OpenSERP metrics and the counted
  per-item warnings that repeat and cost Grok) into ``.phase_results.json`` (``run_summary``) and,
  when a search outage stops it, into the stop sidecar (``stop_cause.record_stop(search=...)``);
- the wrapper renders them (``degraded_lines``, ``search_line``) and decides whether "all enriched"
  is proven (``clean_run``). Pure functions: no AWS, no I/O except the counters read in
  ``snapshot()``.
"""

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.utils.observe import counted_warning_totals, observe_warn_counted

# where the phase says what it is doing now, for the wrapper's run-health heartbeat (set by the
# wrapper for each phase process, like stop_cause.STOP_DETAIL_ENV)
PROGRESS_ENV = "PHASE_PROGRESS_PATH"

# per-item warnings that repeat and each cost a Grok call (a bug is asked again every run):
# (scope, event, the label of the summary line)
COUNTED_WARNINGS = (
    ("map_link", "vision_error", "map vision errors"),
    ("map_features", "vision_error", "map feature vision errors"),
    ("images", "caption_failed", "image caption failures"),
)

# the OpenSERP metrics the summary reports (openserp_enrichment._METRIC_KEYS names)
SEARCH_KEYS = (
    "queries_issued",
    "queries_degraded",
    "queries_timeout",
    "queries_deferred",
    "entities_deferred",
    "entities_unavailable",
    "goto_second_pass_resolved",
    "goto_still_not_ready",
    "breaker_opened",
    "engine_cooldown_waits",
    "pages_grade_1",
    "pages_grade_2",
    "pages_grade_3",
    "pages_grade_4",
    "pages_grade_5",
    "pages_unreliable",
)
_GRADES = tuple(f"pages_grade_{n}" for n in range(1, 6))
# any of these non-zero: part of the book's searching did not happen or did not count
_GAP_KEYS = (
    "queries_degraded",
    "queries_deferred",
    "entities_deferred",
    "entities_unavailable",
    "goto_still_not_ready",
    "breaker_opened",
)


def search_counts() -> Dict[str, int]:
    """This process's OpenSERP metrics, the ``SEARCH_KEYS`` only ({} when they cannot be read:
    the summary then has no search line, never a wrong one)."""
    try:
        from src.enrichment.openserp_enrichment import get_metrics

        metrics = get_metrics()
        return {k: int(metrics.get(k, 0) or 0) for k in SEARCH_KEYS}
    except Exception:  # noqa: BLE001 - a missing line must not stop the phase
        return {}


def warning_counts() -> Dict[str, Dict[str, int]]:
    """{"scope.event": {error type: count}} of the counted per-item warnings seen so far."""
    out: Dict[str, Dict[str, int]] = {}
    for scope, event, _label in COUNTED_WARNINGS:
        totals = counted_warning_totals(scope, event)
        if totals:
            out[f"{scope}.{event}"] = {
                ",".join(k) or "unknown": n for k, n in sorted(totals.items())
            }
    return out


def snapshot() -> Dict[str, Any]:
    """The run's counters for ``.phase_results.json`` (``run_summary``)."""
    return {"search": search_counts(), "warnings": warning_counts()}


def enriched_so_far(source_stats: Any) -> int:
    """The entities the steps have enriched so far (non-dict step values are not counted)."""
    if not isinstance(source_stats, dict):
        return 0
    return sum(
        _clean_int(st.get("enriched"))
        for st in source_stats.values()
        if isinstance(st, dict)
    )


_PROGRESS_MAX_BYTES = 64 * 1024


def record_progress(step: str, state: str, source_stats: Any) -> None:
    """Say where the phase is (``step`` is ``running`` or ``done``), what it enriched so far and
    its OpenSERP counts, in the sidecar the wrapper's heartbeat reads. Not a record. Never
    raises."""
    path = os.environ.get(PROGRESS_ENV)
    if not path:
        return
    try:
        body = {
            "step": str(step)[:60],
            "state": str(state)[:20],
            "enriched": enriched_so_far(source_stats),
            "search": search_counts(),
        }
        target = Path(path)
        # a fresh name per write (no fixed .tmp a second writer or a planted link could share)
        fd, tmp = tempfile.mkstemp(
            dir=target.parent, prefix=".progress-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(body))
            os.replace(
                tmp, target
            )  # whole or absent: the reader never sees half a file
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except (
        Exception
    ) as e:  # noqa: BLE001 - never raises: a progress note must not stop the phase
        observe_warn_counted(
            "phase3",
            "progress_not_written",
            key=(type(e).__name__,),
            note="the Phase 3 heartbeat will lack the current step and counts (the progress "
            "file could not be written: check the task's /tmp)",
            err=type(e).__name__,
        )


def read_progress(path: Any) -> Dict[str, Any]:
    """The phase's last ``record_progress`` ({} when none, unreadable or over
    ``_PROGRESS_MAX_BYTES``)."""
    try:
        with open(path, "rb") as f:
            raw = f.read(_PROGRESS_MAX_BYTES + 1)
        if len(raw) > _PROGRESS_MAX_BYTES:
            return {}  # not ours: record_progress writes a few hundred bytes
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _clean_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def search_line(search: Optional[Dict[str, Any]]) -> str:
    """One line of the search health counts ('' when there are none): degraded of issued,
    timeouts, breaker opens, held and unfinished work, and the page grades. Zeros are left out,
    except degraded of issued, which is always the first fact."""
    if not search:
        return ""
    n = {k: _clean_int(search.get(k)) for k in SEARCH_KEYS}
    parts = [f"{n['queries_degraded']} of {n['queries_issued']} queries degraded"]
    for key, text in (
        ("queries_timeout", "{} OpenSERP timeouts"),
        ("breaker_opened", "{} breaker opens"),
        ("engine_cooldown_waits", "{} waits for blocked engines to recover"),
        ("queries_deferred", "{} queries deferred"),
        ("entities_deferred", "{} entities deferred"),
        ("entities_unavailable", "{} entities left unsearched (OpenSERP unavailable)"),
        ("goto_second_pass_resolved", "{} held answers resolved in the second pass"),
        ("goto_still_not_ready", "{} links still not ready (retried next run)"),
        ("pages_unreliable", "{} pages judged unreliable"),
    ):
        if n[key]:
            parts.append(text.format(n[key]))
    grades = [f"{g[-1]}:{n[g]}" for g in _GRADES if n[g]]
    if grades:
        parts.append("pages by reliability grade " + " ".join(grades))
    return "Search: " + ", ".join(parts)


def warning_lines(warnings: Optional[Dict[str, Dict[str, int]]]) -> List[str]:
    """One line per repeating per-item warning that occurred: 'map vision errors: 30 (TypeError)'.
    The Grok call of each is repeated next run, so the count is money."""
    lines = []
    for scope, event, label in COUNTED_WARNINGS:
        by_type = (warnings or {}).get(f"{scope}.{event}") or {}
        total = sum(_clean_int(v) for v in by_type.values())
        if total:
            types = ", ".join(sorted(str(t) for t in by_type))
            lines.append(f"{label}: {total} ({types}); asked again next run")
    return lines


def degraded_lines(summary: Optional[Dict[str, Any]]) -> List[str]:
    """The summary's degraded / skipped lines: the search line and the repeating-warning lines."""
    summary = summary or {}
    lines = [search_line(summary.get("search"))] if summary.get("search") else []
    return [ln for ln in lines if ln] + warning_lines(summary.get("warnings"))


def clean_run(results: Dict[str, Any]) -> bool:
    """True only when the counts PROVE a clean run: step stats exist, no step errored or has
    requests set aside, no counted per-item warning (map vision errors, map feature vision errors,
    image caption failures: each is asked again next run), and the search had no degraded,
    deferred or unavailable work and no breaker open. Anything missing is not proof."""
    stats = results.get("source_stats")
    run = results.get("run_summary") or {}
    search = run.get("search")
    if not stats or not search:
        return False
    if results.get("errored_sources") or results.get("pending_sources"):
        return False
    if warning_lines(run.get("warnings")) or _any_step_unfinished(stats):
        return False
    return not any(_clean_int(search.get(k)) for k in _GAP_KEYS)


def _any_step_unfinished(stats: Dict[str, Any]) -> bool:
    """True when a step's stats say it errored or has requests set aside (non-dict values are
    plain counts and say neither)."""
    return any(
        isinstance(st, dict) and st.get("status") in ("error", "pending")
        for st in stats.values()
    )


def duration_text(seconds: float) -> str:
    """h:mm."""
    minutes = max(0, int(seconds)) // 60
    return f"{minutes // 60}:{minutes % 60:02d}"


def spend_usd(start: Optional[float], end: Optional[float]) -> Optional[float]:
    """The xAI balance that fell between two reads. None when either is unknown or the balance
    ROSE (a top-up or a month reset in the window: the fall is not the spend)."""
    if start is None or end is None or end > start:
        return None
    return round(start - end, 2)


def spend_text(spend: Optional[float]) -> str:
    return "n/a" if spend is None else f"${spend:.2f}"


def subject(book: str, spend: Optional[float], seconds: float) -> str:
    """'Phase 3 complete — <book> ($X.XX, h:mm)'."""
    return f"Phase 3 complete — {book} ({spend_text(spend)}, {duration_text(seconds)})"

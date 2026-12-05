"""Expected-yield observability — the single highest-leverage fix from the 2026-10-28 audit.

The pipeline's telemetry was *activity-oriented*: every step logged what it DID (count=0, status=ok)
but never what it SHOULD have produced. So `produced=0` was indistinguishable from `eligible=0`, and
a data-loss bug (the `paragraph_numbers`→empty-`Sub-event_fulltext` starvation that yielded 0
equipment / 7 places / 6 groups) passed every OBSERV step as healthy.

`observe_yield` encodes the two alarms both audit tracks converged on:
  • fulltext_nonempty == 0 AND sub_events > 0  -> STARVATION / data-loss upstream (the incident)
  • produced == 0        AND fulltext_nonempty > 0 -> EXTRACTION REGRESSION (input present, nothing out)

It emits a single greppable `OBSERV yield.<entity>` line (INFO when healthy, WARNING when an alarm
trips) carrying the baseline (sub_events, fulltext_nonempty) alongside produced — so `produced=0` is
never again ambiguous. Fail-safe: observability must never raise into extraction.
"""

import logging
from typing import Any, Dict, Optional

from src.utils.observe import observe_info, observe_warn, observe_warn_counted

logger = logging.getLogger(__name__)


def observe_yield(
    entity: str,
    event_id: str,
    sub_events: int,
    fulltext_nonempty: int,
    produced: int,
) -> str:
    """Emit `OBSERV yield.<entity>` with the expected-yield baseline + an anomaly verdict.

    Args:
        entity: entity type (e.g. "equipment", "places").
        event_id: owning EventID (for correlation back to the event pass).
        sub_events: number of sub-events the event pass produced (upstream baseline).
        fulltext_nonempty: how many of those sub-events carried REAL resolved paragraph text
            (not a summary fallback) — the input actually available to extraction.
        produced: entities this pass actually extracted/persisted.

    Returns the verdict string ("ok" | "starvation" | "regression"). Never raises.
    """
    try:
        verdict = _classify_yield(sub_events, fulltext_nonempty, produced)
        fields: Dict[str, Any] = {
            "event_id": event_id,
            "sub_events": sub_events,
            "fulltext_nonempty": fulltext_nonempty,
            "produced": produced,
            "verdict": verdict,
        }
        if verdict == "starvation":
            observe_warn_counted(
                "yield",
                entity,
                key=(entity, verdict),
                note="sub-events exist but NO resolved fulltext reached extraction (upstream "
                "data loss; cf. paragraph_numbers 2026-10-28): check this event's "
                "Sub-event_fulltext in the Phase 1 output and re-run Phase 1 for the book",
                **fields,
            )
        elif verdict == "regression":
            observe_warn_counted(
                "yield",
                entity,
                key=(entity, verdict),
                note="fulltext was present but extraction produced NOTHING (extraction "
                "regression): check the extractor's Grok answers for this event and re-run "
                "the entity pass",
                **fields,
            )
        else:
            observe_info("yield", entity, **fields)
        return verdict
    except Exception as e:  # noqa: BLE001 - observability must never break extraction
        _observer_failed("observe_yield", entity, e)
        return "ok"


def _observer_failed(observer: str, entity: str, error: BaseException) -> None:
    """A yield observer itself failed: the entity's yield went unobserved. Counted, said once per
    (observer, entity, error)."""
    observe_warn(
        "yield",
        "observer_failed",
        note="the yield check of this entity did not run, so a zero yield would go unnoticed; "
        "fix the error (run the step with DEBUG logging for the traceback)",
        observer=observer,
        entity=entity,
        err=type(error).__name__,
    )


def _classify_yield(sub_events: int, fulltext_nonempty: int, produced: int) -> str:
    """Pure verdict logic (testable without logging side effects)."""
    if sub_events > 0 and fulltext_nonempty == 0:
        return "starvation"
    if fulltext_nonempty > 0 and produced == 0:
        return "regression"
    return "ok"


def _has_real_fulltext(se: dict) -> bool:
    """True if a sub-event's Sub-event_fulltext holds real paragraph text (not a summary fallback)."""
    if not isinstance(se, dict):
        return False
    ft = se.get("Sub-event_fulltext")
    if not isinstance(ft, dict):
        return False
    return any(k != "summary" and str(v).strip() for k, v in ft.items())


def count_nonempty_fulltext(event_data: Optional[dict]) -> int:
    """Count sub-events whose `Sub-event_fulltext` holds REAL paragraph text (not a summary
    fallback). A dict keyed by `Paragraph_*` is real; a `{"summary": ...}` fallback is NOT. This is
    the `fulltext_nonempty` baseline for observe_yield. Fail-safe -> 0.
    """
    try:
        if not isinstance(event_data, dict):
            return 0
        subs = (event_data.get("Event") or {}).get("Sub-events") or []
        return sum(1 for se in subs if _has_real_fulltext(se))
    except Exception:  # noqa: BLE001
        return 0


def observe_extraction(
    entity: str,
    event_data: Optional[dict],
    produced: int,
    empty_counter: Optional[dict] = None,
) -> str:
    """The ONE yield observation of an entity extractor for one event: emits ``observe_yield``
    (baseline from ``event_data``: its EventID and sub-event count) and the whole-event
    ``all_subevents_empty`` alarm. ``empty_counter`` is the ``{"empty": n}`` dict the extractor
    fills through ``note_empty_fulltext_skip``; without one the empties are derived from
    ``event_data`` (sub-events without real fulltext). Returns the verdict. Never raises.
    """
    try:
        from src.extraction.starvation_signal import warn_all_subevents_empty

        event_obj = event_data.get("Event") if isinstance(event_data, dict) else None
        event_obj = event_obj if isinstance(event_obj, dict) else {}
        sub_events = len(event_obj.get("Sub-events") or [])
        event_id = event_obj.get("EventID") or "?"
        nonempty = count_nonempty_fulltext(event_data)
        verdict = observe_yield(entity, event_id, sub_events, nonempty, produced)
        empty = (
            int(empty_counter.get("empty", 0))
            if isinstance(empty_counter, dict)
            else sub_events - nonempty
        )
        warn_all_subevents_empty(entity, event_id, sub_events, empty)
        return verdict
    except Exception as e:  # noqa: BLE001 - observability must never break extraction
        _observer_failed("observe_extraction", entity, e)
        return "ok"

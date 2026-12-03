"""Credit-aware submission gating (M4.2, CONCURRENCY_AND_NAT_SPEC §9.0/§9.1).

An overspend on Grok is a **correctness** problem, not just a cost one: requests
submitted beyond available credit fail silently (dropped / generic errors), so the
work is not processed. This module gates batch submission on available credit,
cluster-wide, so N concurrent submitters cannot jointly overspend:

    reserve(estimated_cost) -> True  => enough credit; caller submits
                            -> False => HOLD the work in the pending queue (do
                                        NOT drop it) and alert; resume on top-up

Balance model: no confirmed Grok balance API, so we track an operator-set budget
(`cost.budget_usd`) decremented by an atomic DynamoDB running-spend counter
(`credit#spend`). Each submitter atomically adds its estimated cost BEFORE
submitting; if that would exceed the budget, it rolls back and holds.

Pricing (§9.1, verified docs.x.ai 2026-09-21) is a config-overridable table keyed
by model; batch discount is 20% for the grok-4.20/4.3 family (NOT ~50%).
"""

from __future__ import annotations

import logging
import math
import os
import threading
from decimal import Decimal
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

SPEND_KEY = "credit#spend"

# xAI standard-context prices (< 200k prompt tokens), USD per 1M tokens, from
# https://docs.x.ai/developers/pricing (checked 2026-11-12). Config api.grok.pricing overrides
# these. Batch discount is a fraction (0.20 = 20% off; grok-build-0.1 has none).
_GROK_43 = {"input": 1.25, "output": 2.50, "batch_discount": 0.20}
_GROK_45_PLUS = {"input": 2.00, "output": 6.00, "batch_discount": 0.20}
DEFAULT_PRICING: Dict[str, Dict[str, float]] = {
    "grok-4.3": dict(_GROK_43),
    "grok-4.20-0309-reasoning": dict(_GROK_43),
    "grok-4.20-0309-non-reasoning": dict(_GROK_43),
    "grok-4.5": dict(_GROK_45_PLUS),
    "grok-4.6": dict(_GROK_45_PLUS),
    "grok-4.7": dict(_GROK_45_PLUS),
    "grok-build-0.1": {"input": 1.00, "output": 2.00, "batch_discount": 0.0},
}

from src.utils.grok_models import DEFAULT_MODEL as _DEFAULT_MODEL  # noqa: E402


def _pricing_for(
    model: str, config: Optional[Dict[str, Any]] = None
) -> Dict[str, float]:
    """Resolve the price row for a model, config overriding the verified defaults."""
    table = dict(DEFAULT_PRICING)
    if config:
        override = config.get("api", {}).get("grok", {}).get("pricing", {})
        for m, row in override.items():
            table[m] = {**table.get(m, {}), **row}
    return table.get(
        model,
        table.get(
            _DEFAULT_MODEL, {"input": 1.25, "output": 2.50, "batch_discount": 0.20}
        ),
    )


def estimate_cost_usd(
    input_tokens: int,
    output_tokens: int,
    model: str = _DEFAULT_MODEL,
    is_batch: bool = True,
    config: Optional[Dict[str, Any]] = None,
) -> float:
    """Estimate USD cost for a set of requests (§9.1: tokens × price × batch discount).

    Prices are per 1M tokens. The batch discount applies only in batch mode and
    only to models that carry one (grok-4.20/4.3 family = 20%; others = 0).
    """
    row = _pricing_for(model, config)
    cost = (input_tokens / 1_000_000.0) * row.get("input", 0.0)
    cost += (output_tokens / 1_000_000.0) * row.get("output", 0.0)
    if is_batch:
        cost *= 1.0 - float(row.get("batch_discount", 0.0))
    return round(cost, 6)


# xAI speech-to-text, REST (batch) transcription, USD per hour of audio, from
# https://x.ai/news/grok-stt-and-tts-apis (checked 2026-12-03; Cloudflare lists the same
# $0.001667 per minute). Config api.grok.pricing.stt.usd_per_hour overrides it.
STT_USD_PER_HOUR = 0.10


def estimate_stt_usd(
    audio_seconds: float, config: Optional[Dict[str, Any]] = None
) -> float:
    """Estimated USD cost of transcribing ``audio_seconds`` of audio (at least one second)."""
    row = (((config or {}).get("api") or {}).get("grok") or {}).get("pricing") or {}
    rate = (row.get("stt") or {}).get("usd_per_hour", STT_USD_PER_HOUR)
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        rate = math.nan
    if not math.isfinite(rate) or rate < 0:
        _say(
            "bad_stt_price",
            ValueError(str(rate)),
            f"api.grok.pricing.stt.usd_per_hour is not a non-negative number, so speech-to-text "
            f"is estimated at the published ${STT_USD_PER_HOUR}/h. Fix the setting",
        )
        rate = STT_USD_PER_HOUR
    if not math.isfinite(audio_seconds):
        return (
            math.inf
        )  # unknown length: reserve() holds it (bad_estimate), never the cheapest
    return round(max(audio_seconds, 1.0) / 3600.0 * rate, 6)


class BadAmount(ValueError):
    """A configured dollar amount (env or config) that is not a number."""


def _usd_setting(
    env_name: str, config_key: str, config: Optional[Dict[str, Any]]
) -> Optional[float]:
    """A dollar amount: the ``env_name`` env var, else ``cost.<config_key>``; None when neither is
    set. A value that is set but not a non-negative number raises ``BadAmount`` - a typo must
    never read as "not set" (that silently removed the budget cap)."""
    raw: Any = os.getenv(env_name)
    source = env_name
    if not raw and config:
        raw = (config.get("cost") or {}).get(config_key)
        source = f"cost.{config_key}"
    if raw is None or raw == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as e:
        raise BadAmount(f"{source}={str(raw)[:40]!r} is not a number") from e
    if not math.isfinite(value) or value < 0:  # NaN, inf (= no cap) or negative
        raise BadAmount(
            f"{source}={str(raw)[:40]!r} is not a finite non-negative number"
        )
    return value


def _budget_usd(config: Optional[Dict[str, Any]]) -> Optional[float]:
    """Operator budget ceiling. None => no budget configured. ``BadAmount`` when it is set but
    unreadable (the caller HOLDS the work)."""
    return _usd_setting("GROK_BUDGET_USD", "budget_usd", config)


def _gating_enabled(config: Optional[Dict[str, Any]]) -> bool:
    if not config:
        return False
    return bool(config.get("cost", {}).get("credit_gating", False))


def gating_configured(config: Optional[Dict[str, Any]]) -> bool:
    """True when ``reserve`` would actually gate (``cost.credit_gating`` on), so a caller on a hot
    path (every live Grok call) skips the estimate when it is off."""
    return _gating_enabled(config)


def _spend_alert_usd(config: Optional[Dict[str, Any]]) -> Optional[float]:
    """Soft spend-alert threshold (§9). None => no soft alert (an unreadable value is said)."""
    try:
        return _usd_setting("GROK_SPEND_ALERT_USD", "spend_alert_usd", config)
    except BadAmount as e:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "credit_gate",
            "bad_spend_alert",
            key=("spend_alert_usd",),
            error=str(e),
            note="The soft spend alert is OFF until this is a number: fix GROK_SPEND_ALERT_USD "
            "or cost.spend_alert_usd",
        )
        return None


def _maybe_spend_alert(
    resp: Dict[str, Any],
    reserved: float,
    budget: float,
    config: Optional[Dict[str, Any]],
) -> None:
    """Log a SPEND ALERT marker when accrued spend crosses a threshold multiple.

    Soft heads-up (§9): re-armed at each multiple of spend_alert_usd (e.g. $10,
    $20, ...) so a long drain keeps the operator informed. The 'SPEND ALERT'
    string is picked up by a CloudWatch metric filter -> alarm -> Slack. Never
    raises — a monitoring miss must not affect the reservation.
    """
    threshold = _spend_alert_usd(config)
    if not threshold or threshold <= 0:
        return
    try:
        new_total = float(resp.get("Attributes", {}).get("spend_usd", 0))
        prev_total = new_total - reserved
        # Crossed a new multiple of `threshold` with this reservation?
        if int(new_total // threshold) > int(prev_total // threshold):
            logger.warning(
                "SPEND ALERT: accrued Grok spend $%.2f crossed $%.0f (budget $%.2f)",
                new_total,
                (int(new_total // threshold)) * threshold,
                budget,
            )
    except Exception as e:  # noqa: BLE001 - monitoring must never break reserve
        _say(
            "spend_alert_failed",
            e,
            "The soft spend alert could not be computed for this "
            "reservation (the reservation stands). Check the credit#spend item",
        )


def _say(event: str, error: BaseException, note: str) -> None:
    """A credit-gate side path failed (the reservation decision is unaffected): said once per
    event and every 25th after."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "credit_gate", event, key=(event,), error=type(error).__name__, note=note
    )


_tables: Dict[str, Any] = {}
_tables_lock = threading.Lock()


def _table():
    """The cache table handle, built once per table name (``reserve`` runs on every live Grok
    call when gating is on: a boto3 resource per call is slow and not thread-safe to build).
    """
    from src.utils.aws_clients import cache_table_name, get_dynamo_table

    name = cache_table_name()
    with _tables_lock:
        if name not in _tables:
            _tables[name] = get_dynamo_table(name)
        return _tables[name]


def current_spend_usd() -> float:
    """Read the cluster-wide accrued/reserved spend counter (0 if absent)."""
    try:
        resp = _table().get_item(Key={"cache_key": SPEND_KEY})
        item = resp.get("Item")
        if item and "spend_usd" in item:
            return float(item["spend_usd"])
    except Exception as e:  # noqa: BLE001 - a report value only
        _say(
            "spend_read_failed",
            e,
            "The accrued spend could not be read (shown as 0). "
            "Check DynamoDB access to the cache table",
        )
    return 0.0


def misconfigured(config: Optional[Dict[str, Any]] = None) -> bool:
    """True when gating is on but the budget is unset or unreadable (every call is held until the
    operator sets it: waiting does not help). Never raises."""
    if not _gating_enabled(config):
        return False
    try:
        return _budget_usd(config) is None
    except BadAmount:
        return True


def held_stop_class(config: Optional[Dict[str, Any]] = None) -> type:
    """The run-stopping exception for a held call: ``GrokGateMisconfigured`` (held for the
    operator) when there is no usable budget, else ``GrokFundsExhausted`` (over budget or the
    counter unreachable: deferred, resumes on its own)."""
    from src.utils import grok_models

    if misconfigured(config):
        return grok_models.GrokGateMisconfigured
    return grok_models.GrokFundsExhausted


def _as_amount(value: Any) -> float:
    """A dollar amount as a float; anything that is not a number is NaN (callers hold/skip it)."""
    try:
        return float(value)
    except (TypeError, ValueError, ArithmeticError):  # e.g. float(10**400) overflows
        return math.nan


def _say_held(
    estimated_cost_usd: float, budget: float, whole_budget: bool = False
) -> None:
    """A reservation over the budget: HOLD (the "HOLDING work" text is what the CloudWatch
    credit-hold alarm matches)."""
    if whole_budget:
        # waiting never helps: no counter state can admit a request bigger than the budget
        logger.error(
            "Credit gate: one reservation of $%.4f is larger than the whole budget $%.2f — "
            "HOLDING work. Check the estimator (credit_gate.estimate_cost_usd and the request's "
            "token counts); if the estimate is right, raise cost.budget_usd (or GROK_BUDGET_USD) "
            "and resume the held book",
            estimated_cost_usd,
            budget,
        )
        return
    logger.error(
        "Credit gate: reservation of $%.4f would exceed budget $%.2f — HOLDING work. Raise "
        "cost.budget_usd (or GROK_BUDGET_USD) and resume the held books, or wait for the "
        "next budget",
        estimated_cost_usd,
        budget,
    )


def reserve(estimated_cost_usd: float, config: Optional[Dict[str, Any]] = None) -> bool:
    """Atomically reserve estimated cost against the budget before submitting.

    Returns True if the reservation fits within budget (caller may submit), False
    if it would exceed budget (caller must HOLD the work, not drop it). When
    gating is disabled or no budget is set, always returns True (no-op gate) — so
    existing serial behavior is unchanged until an operator opts in.
    """
    from src.utils.observe import observe_error

    if not _gating_enabled(config):
        return True
    try:
        budget = _budget_usd(config)
    except BadAmount as e:
        observe_error(
            "credit_gate",
            "bad_budget",
            error=str(e),
            note="HOLDING work: credit gating is on but the budget is not a number, so nothing "
            "is submitted. Fix GROK_BUDGET_USD or cost.budget_usd, then resume the work",
        )
        return False
    if budget is None:
        # gating on with no budget is a misconfiguration: it used to let EVERYTHING through
        observe_error(
            "credit_gate",
            "no_budget",
            note="HOLDING work: credit gating is on (cost.credit_gating) but no budget is set, "
            "so nothing is submitted. Set cost.budget_usd (or GROK_BUDGET_USD), or turn "
            "credit_gating off, then resume the work",
        )
        return False
    estimated_cost_usd = _as_amount(estimated_cost_usd)
    if not math.isfinite(estimated_cost_usd) or estimated_cost_usd < 0:
        # a NaN would raise below and a negative one would LOWER the counter (admitting more)
        observe_error(
            "credit_gate",
            "bad_estimate",
            estimate=str(estimated_cost_usd)[:40],
            note="HOLDING work: the cost estimate is not a non-negative number, so nothing is "
            "submitted. Fix the estimator (credit_gate.estimate_cost_usd / its token counts)",
        )
        return False
    cost = Decimal(str(estimated_cost_usd))
    room = (
        Decimal(str(budget)) - cost
    )  # the most the counter may hold before this reservation
    if room < 0:
        # this one request alone is over the whole budget: no counter state can admit it
        _say_held(estimated_cost_usd, budget, whole_budget=True)
        return False
    try:
        table = _table()
        # Atomic add, admitted only while the counter leaves room for it. A DynamoDB CONDITION
        # cannot use if_not_exists() or arithmetic (only the update can), so the room is computed
        # here and the condition compares the stored value to it; an absent counter is 0.
        resp = table.update_item(
            Key={"cache_key": SPEND_KEY},
            UpdateExpression="SET spend_usd = if_not_exists(spend_usd, :z) + :c",
            ConditionExpression="attribute_not_exists(spend_usd) OR spend_usd <= :room",
            ExpressionAttributeValues={
                ":c": cost,
                ":room": room,
                ":z": Decimal("0"),
            },
            ReturnValues="UPDATED_NEW",
        )
        _maybe_spend_alert(resp, estimated_cost_usd, budget, config)
        return True
    except Exception as e:
        # ConditionalCheckFailed => would exceed budget => hold. Any other error
        # is treated conservatively as "cannot confirm budget" => hold + alert.
        from src.utils.record_lock import condition_failed

        if condition_failed(e):
            _say_held(estimated_cost_usd, budget)
        else:
            observe_error(
                "credit_gate",
                "reserve_failed",
                error=type(e).__name__,
                note="HOLDING work: the spend counter could not be read or updated, so nothing "
                "is submitted. Check DynamoDB access to the cache table, then resume the work",
            )
        return False


def release(estimated_cost_usd: float, config: Optional[Dict[str, Any]] = None) -> None:
    """Roll back a reservation (e.g. submission aborted after reserving)."""
    try:
        if not _gating_enabled(config) or _budget_usd(config) is None:
            return
    except BadAmount:
        return  # reserve() held (never reserved) with this budget: nothing to roll back
    estimated_cost_usd = _as_amount(estimated_cost_usd)
    if not math.isfinite(estimated_cost_usd) or estimated_cost_usd <= 0:
        # silent: reserve() never reserved such an amount and already alerted (bad_estimate)
        return
    try:
        # never below zero: a counter that went negative would silently admit more than the
        # budget (a double release, or a release after the counter was reset)
        _table().update_item(
            Key={"cache_key": SPEND_KEY},
            UpdateExpression="SET spend_usd = spend_usd - :c",
            ConditionExpression="spend_usd >= :c",
            ExpressionAttributeValues={":c": Decimal(str(estimated_cost_usd))},
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - the reservation stays counted (over, never under)
        from src.utils.record_lock import condition_failed

        if condition_failed(e):
            from src.utils.observe import observe_error

            # an accounting error, not a transient: logged every time (not rate-limited)
            observe_error(
                "credit_gate",
                "release_below_zero",
                error=type(e).__name__,
                note="A release was larger than the spend counter, or there is no counter (released "
                "twice, or the counter was reset or deleted), so the counter was left as it is. Check credit#spend in the cache "
                "table against the real spend",
            )
            return
        _say(
            "release_failed",
            e,
            "A reservation was not returned to the budget, so the "
            "spend counter is high by its estimate (work may be held early). Check DynamoDB "
            "access; lower credit#spend in the cache table by the estimate if it matters",
        )

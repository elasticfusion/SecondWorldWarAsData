"""The ONE way to report an item the pipeline drops instead of storing (owner 2026-12-16: "If grok is
dropping anything, we should understand why. Poorly formed prompt? Grok misbehaving?").

Every drop of a model-produced item goes through :func:`report_drop`, so the cause of every drop can be
read from the logs as one table (``OBSERV drop.item``): entity, reason class, field, how often, with the
sub-event and the quote that would let someone find the text.

Reason classes (exactly one per drop):

- ``prompt_contract``: the model returned something its prompt allows (or does not forbid) but our
  validator rejects, e.g. ``null`` for a field the prompt does not ask for. Fix the prompt or the
  validator; never the model.
- ``model_output``: the model returned something its prompt forbids: malformed JSON, a quote that is not
  in the source text, an invented URL, a missing identity echo, an out-of-list value.
- ``code``: our code failed on a valid answer (a parser crash, a write the guard refused for a field the
  code should have filled, a duplicate request id).
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from src.utils.observe import observe_info, observe_warn_counted

PROMPT_CONTRACT = "prompt_contract"
MODEL_OUTPUT = "model_output"
CODE = "code"
REASON_CLASSES = (PROMPT_CONTRACT, MODEL_OUTPUT, CODE)

_ACTIONS = {
    PROMPT_CONTRACT: "the prompt allows what the validator rejects: align the prompt and the "
    "validator (scripts/check_prompt_schema_alignment.py), then re-run the event",
    MODEL_OUTPUT: "the model broke its prompt's contract: check the cached answer for this "
    "sub-event; if it repeats, tighten the prompt or the model",
    CODE: "our code failed on a valid answer: fix the code path named in field, then re-run the event",
}

_QUOTE_CHARS = 80
_MESSAGE_CHARS = 160


def report_drop(
    entity: str,
    reason_class: str,
    field: str,
    message: str = "",
    *,
    sub_event_id: Optional[str] = None,
    event_id: Optional[str] = None,
    quote: Optional[str] = None,
    item: Any = None,
) -> None:
    """Report one dropped item. ``field`` is the validator field (or the step) that failed;
    ``message`` the validator's or parser's own words. Counted per (entity, reason_class, field), so a
    run's drops are one line per cause, not one per item."""
    if reason_class not in REASON_CLASSES:
        reason_class = CODE  # an unclassified drop is our bug: classify it
    fields: Dict[str, Any] = dict(
        entity=entity,
        reason_class=reason_class,
        field=str(field)[:80],
        message=str(message)[:_MESSAGE_CHARS],
        sub_event_id=sub_event_id or "",
        event_id=event_id or "",
        quote=(quote or "")[:_QUOTE_CHARS],
        item_name=_item_name(item),
    )
    # EVERY drop is one info line with its sub-event and quote (owner: understand every drop); the
    # warning is counted (1st and every 25th per cause) so a cause does not flood the alerts
    observe_info("drop", "item_detail", **fields)
    observe_warn_counted(
        "drop",
        "item",
        key=(entity, reason_class, field),
        note=_ACTIONS[reason_class],
        **fields,
    )


def _item_name(item: Any) -> str:
    if isinstance(item, dict):
        for k in ("name", "common_name", "place_name", "group_name", "description"):
            v = item.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()[:60]
    return ""

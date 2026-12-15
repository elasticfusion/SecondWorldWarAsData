"""YES / NO counts of a retrieved batch's relevance verdicts (owner 2026-12-14: "I'd like to
track percentages of YES/NO for these completed batches").

The OpenSERP link checks ask Grok whether each search result is about the entity:
``openserp_verify`` answers one result (``{"relevant": "YES"}``), ``openserp_verify_batch``
several (``{"verdicts": ["YES", "NO", ...]}``). When a batch is retrieved
(``ecs_entrypoint._cache_batch_answers``) its answers are counted here, written on its
``batch_job#`` row (``verdict_yes`` / ``verdict_no`` / ``verdict_unclear``) and logged
(``OBSERV batch.verdicts``); ``scripts/batch_verdicts.py`` reports them per batch and per book.

"unclear" is a verdict that is neither YES nor NO, or an answer that holds none (unparseable,
or another shape). Counting never alerts: the step that reads the answer judges it (and repairs
or re-asks it) as before. The shares are what Grok ANSWERED: a batched answer whose verdict count
does not match its results is still counted here, though the step discards it
(``openserp_enrichment._parse_batch_verdicts``) and asks again.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Mapping

YES_NO_KINDS = ("openserp_verify", "openserp_verify_batch")
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def verdicts_of(content: Any) -> List[str]:
    """The verdicts in one answer, upper-cased ([] when it holds none). A non-YES/NO item is
    kept as it is: ``tally`` counts it unclear."""
    if isinstance(content, str):
        try:
            content = json.loads(_FENCE.sub("", content.strip()), strict=False)
        except (ValueError, RecursionError):  # untrusted model text: never raises
            return []
    if not isinstance(content, dict):
        return []
    if "verdicts" in content and isinstance(content["verdicts"], list):
        return [str(v).strip().upper() for v in content["verdicts"]]
    if "relevant" in content:
        return [str(content["relevant"]).strip().upper()]
    return []


def tally(mapped: Mapping[str, Mapping[str, Any]]) -> Dict[str, int]:
    """Counts over a batch's answers (``{cache_type: {request_id: content}}``, the retrieve's
    mapping): ``answers`` (yes/no requests), ``yes``, ``no``, ``unclear``. Other kinds are not
    counted."""
    out = {"answers": 0, "yes": 0, "no": 0, "unclear": 0}
    for kind in YES_NO_KINDS:
        for content in (mapped.get(kind) or {}).values():
            out["answers"] += 1
            found = verdicts_of(content)
            if not found:
                out["unclear"] += 1
            for v in found:
                key = "yes" if v == "YES" else "no" if v == "NO" else "unclear"
                out[key] += 1
    return out


def percent(part: int, whole: int) -> str:
    return f"{100.0 * part / whole:.1f}%" if whole else "-"


def summary(counts: Mapping[str, int]) -> str:
    """'YES 62.0% (640) / NO 35.4% (365) / unclear 2.6% (27) of 1032 verdicts'."""
    total = sum(int(counts.get(k, 0) or 0) for k in ("yes", "no", "unclear"))
    return (
        " / ".join(
            f"{label} {percent(int(counts.get(k, 0) or 0), total)} ({int(counts.get(k, 0) or 0)})"
            for label, k in (("YES", "yes"), ("NO", "no"), ("unclear", "unclear"))
        )
        + f" of {total} verdicts"
    )


def count_batch(batch_id: str, api_key: str) -> Dict[str, int]:
    """Count a batch retrieved before this tracking existed (``scripts/batch_verdicts.py
    --count``): its results are fetched from xAI again (free: retrieval is not billed) and paired
    with its requests by THEIR ids (strict: deliberately stricter than the retrieve, which may
    pair some kinds by position - a count is never built on a guessed pairing), from its
    ``metrics#<id>`` row. Raises ValueError (nothing recorded) when the batch is not settled yet
    (its results would be partial), its requests are unknown (no metrics row), its results cannot
    all be paired with them, or it holds no yes/no link checks."""
    from src.utils.batch_api import (
        align_by_request_id,
        alignment_degraded,
        map_results_positionally,
        retrieve_results_ordered,
    )
    from src.utils.job_queue import SETTLED_STATUSES, job_statuses, submitted_pairs

    status = job_statuses([batch_id]).get(batch_id, "")
    if status not in SETTLED_STATUSES:
        raise ValueError(
            f"the batch is {status or 'not on record'}, not answered: count it once it is "
            "retrieved (its results would be partial)"
        )
    submitted = submitted_pairs(batch_id)
    if not submitted:
        raise ValueError(f"no metrics#{batch_id} row: its requests are unknown")
    ordered = retrieve_results_ordered(api_key, batch_id)
    ordered = align_by_request_id(submitted, ordered, batch_id=batch_id, strict=True)
    if alignment_degraded(ordered):
        raise ValueError(
            "its results cannot all be paired with its requests (ids missing or unalignable): "
            "not counted"
        )
    counts = tally(
        map_results_positionally(submitted, ordered, batch_id=batch_id).mapped
    )
    if not counts["answers"]:
        raise ValueError("it holds no YES/NO link checks: nothing to count")
    return counts


def record(batch_id: str, counts: Mapping[str, int], table: Any = None) -> None:
    """Write the counts on the batch's job row and log them (``OBSERV batch.verdicts``). A batch
    with no yes/no answers is not recorded. A failed write only logs (the answers are cached
    either way). Never raises."""
    from src.utils.observe import observe, observe_warn

    if not counts.get("answers"):
        return
    total = sum(int(counts.get(k, 0)) for k in ("yes", "no", "unclear"))
    observe(
        "batch",
        "verdicts",
        batch=batch_id,
        answers=counts["answers"],
        yes=counts["yes"],
        no=counts["no"],
        unclear=counts["unclear"],
        yes_pct=percent(counts["yes"], total),
        no_pct=percent(counts["no"], total),
        unclear_pct=percent(counts["unclear"], total),
    )
    try:
        if table is None:
            from src.utils.job_queue import _get_table

            table = _get_table()
        table.update_item(
            Key={"cache_key": f"batch_job#{batch_id}"},
            UpdateExpression="SET verdict_yes = :y, verdict_no = :n, verdict_unclear = :u",
            ConditionExpression="attribute_exists(cache_key)",
            ExpressionAttributeValues={
                ":y": int(counts["yes"]),
                ":n": int(counts["no"]),
                ":u": int(counts["unclear"]),
            },
        )
    except Exception as e:  # noqa: BLE001 - the log line above keeps the counts
        from src.utils.record_lock import condition_failed

        gone = condition_failed(e)
        code = (
            getattr(e, "response", {}).get("Error", {}).get("Code") or type(e).__name__
        )
        observe_warn(
            "batch",
            "verdicts_not_recorded",
            batch=batch_id,
            error=code,
            note="the batch's YES/NO counts are in the batch.verdicts log line but not on its "
            "job row, so scripts/batch_verdicts.py will not show it; "
            + (
                "its batch_job# row no longer exists (expired or removed)"
                if gone
                else "check DynamoDB access (dynamodb:UpdateItem on the cache table)"
            ),
        )

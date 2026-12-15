"""Rows a person writes to the cache table with operator credentials (``pull#``, ``pullscan#``,
``copynote#`` ...): the pipeline roles may read them but never write them (cloudformation
``LeadingKeys`` denies). Each row is ``{"cache_key": <prefix><id>, "response": <JSON text>}``.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterator, List, Optional, Tuple


def rows(table: Any, prefix: str) -> Iterator[Dict[str, Any]]:
    """Every row's parsed body under ``prefix`` (a paginated scan of the table). A body that is not
    a JSON object is skipped; a read error is raised to the caller (it decides what is said).
    """
    from boto3.dynamodb.conditions import Attr

    kwargs: Dict[str, Any] = {"FilterExpression": Attr("cache_key").begins_with(prefix)}
    while True:
        resp = table.scan(**kwargs)
        for it in resp.get("Items", []):
            row = read_row(it.get("response"))
            if row is not None:
                yield row
        if not resp.get("LastEvaluatedKey"):
            return
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def load(table: Any, prefixes: Tuple[str, ...]) -> Dict[str, List[Dict[str, Any]]]:
    """The rows of several prefixes in ONE scan of the table (a scan reads every item, whatever its
    filter: one per prefix would cost the whole table again each time), by prefix. Raises on a
    read error."""
    out: Dict[str, List[Dict[str, Any]]] = {p: [] for p in prefixes}
    kwargs: Dict[str, Any] = {"FilterExpression": _any_prefix(prefixes)}
    while True:
        resp = table.scan(**kwargs)
        for it in resp.get("Items", []):
            _route(it, out)
        if not resp.get("LastEvaluatedKey"):
            return out
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _any_prefix(prefixes: Tuple[str, ...]) -> Any:
    from boto3.dynamodb.conditions import Attr

    cond = Attr("cache_key").begins_with(prefixes[0])
    for p in prefixes[1:]:
        cond = cond | Attr("cache_key").begins_with(p)
    return cond


def _route(item: Dict[str, Any], out: Dict[str, List[Dict[str, Any]]]) -> None:
    key = str(item.get("cache_key") or "")
    prefix = next((p for p in out if key.startswith(p)), None)
    row = read_row(item.get("response"))
    if prefix is not None and row is not None:
        out[prefix].append(row)


def read_row(text: Any) -> Optional[Dict[str, Any]]:
    """A row's body as a dict, or None when it is not a JSON object."""
    try:
        row = json.loads(text or "{}")
    except (TypeError, ValueError):
        return None
    return row if isinstance(row, dict) else None

"""NARA record groups: which group a citation names, and where NARA holds it (owner 2026-11-25, D12 / D15).

One source, ``config/nara_record_groups.yaml`` (built by scripts/build_nara_record_groups.py):
* ``patterns`` - our citation signals, in order (the first match wins). DETERMINISTIC: Grok is not
  asked for record groups (its guesses were unreliable);
* ``record_groups`` - NARA's own index (Guide to Federal Records, "Overview of Records Locations"):
  each group's title and holdings.

The holding address is a GROUP-level fact: NARA's index says where a group's textual records are, not
where one series of it is (that comes from the series' catalog entry, read when NARA resolves the
citation). So a group gets one address only when one location holds most of its textual records
(``MAJORITY``); otherwise the address names the main locations and says the catalog entry decides.
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from src.utils.observe import observe

logger = logging.getLogger(__name__)

CONFIG = Path(__file__).resolve().parents[2] / "config" / "nara_record_groups.yaml"
TABLE = "config/nara_record_groups.yaml"  # its runtime_tables name
MAJORITY = (
    0.9  # share of a group's textual records one location must hold to be "the" address
)
_RG_IN_TEXT = re.compile(r"\bRG\s*(\d{1,3})\b", re.IGNORECASE)
_SHOWN = 3  # locations named when a group is held in several
_MAX_TEXT = (
    2000  # characters of a citation the patterns scan (bounds a slow future pattern)
)
# how a record's record_group was found (provenance, D12): written in the citation's own reference,
# or inferred from the citation's words by a pattern (a signal, not a statement of the source)
CITED = "cited"
PATTERN = "pattern"


@lru_cache(maxsize=1)
def _load() -> Tuple[List[Tuple["re.Pattern[str]", int]], Dict[int, Dict[str, Any]]]:
    """(compiled patterns, record groups). Empty on a missing or bad file: the omission is said by
    runtime_tables at startup and here once; record-group search then runs unscoped (as on a miss).
    """
    import yaml

    try:
        doc = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
        groups = {int(k): v for k, v in (doc.get("record_groups") or {}).items()}
        patterns = [
            (re.compile(p["pattern"], re.I), int(p["rg"]))
            for p in doc.get("patterns") or []
        ]
    except Exception as e:  # noqa: BLE001 - degrade to "no record group", said once
        observe(
            "nara_record_groups",
            "unusable",
            status="warn",
            file=TABLE,
            err=type(e).__name__,
            note=(
                "no record group is identified (NARA search runs unscoped); rebuild "
                "it with scripts/build_nara_record_groups.py"
            ),
        )
        return [], {}
    return patterns, groups


def lookup(text: str) -> Optional[int]:
    """The record group a citation names (the first pattern that matches), or None."""
    text = (text or "")[:_MAX_TEXT]
    for pattern, number in _load()[0]:
        if pattern.search(text):
            return number
    return None


def label(number: int) -> str:
    return f"RG {number}"


def from_reference(text: Any) -> Optional[int]:
    """The record group written in a reference ("RG 407, Box 12" -> 407), or None - also for a number
    NARA's index does not list ("RG 0", a typo, an invented one): never stored as a group.
    """
    m = _RG_IN_TEXT.search(str(text or ""))
    number = int(m.group(1)) if m else None
    return number if number is not None and number in _load()[1] else None


def number_of(record: Dict[str, Any]) -> Optional[int]:
    """A bibliography record's record group: its ``record_group`` field, else the one written in its
    ``archive_reference_number`` (records from before the field existed)."""
    value = record.get("record_group")
    if type(value) is int:
        return value
    return from_reference(record.get("archive_reference_number"))


def title(number: int) -> str:
    return str((_load()[1].get(number) or {}).get("title") or "")


def _textual(number: int) -> Dict[str, float]:
    """{location: cubic feet} of the group's textual records."""
    out: Dict[str, float] = {}
    for h in (_load()[1].get(number) or {}).get("holdings") or []:
        if h.get("kind") == "Textual" and h.get("location"):
            out[h["location"]] = out.get(h["location"], 0.0) + float(
                h.get("cubic_feet") or 0
            )
    return out


def address(number: int) -> Optional[str]:
    """Where NARA holds the group's textual records, or None when NARA lists none."""
    held = _textual(number)
    total = sum(held.values())
    if not held or total <= 0:
        return None
    ranked = sorted(held, key=held.get, reverse=True)  # type: ignore[arg-type]
    if held[ranked[0]] / total >= MAJORITY:
        return f"National Archives and Records Administration (NARA), {ranked[0]}"
    shown = "; ".join(ranked[:_SHOWN]) + ("; others" if len(ranked) > _SHOWN else "")
    return (
        f"National Archives and Records Administration (NARA): {label(number)} is held at several "
        f"locations ({shown}); the series' catalog entry names its location"
    )

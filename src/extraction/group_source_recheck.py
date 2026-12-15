"""people_groups source-recheck — a thin configuration of the reusable SourceRechecker.

Recovers the two CRITICAL group fields from retained source text:
  * nationality (absolute dedup veto; also required for Wikipedia disambiguation);
  * a Combat Command's parent division (makes a bare CCA/CCB/CCR identifiable).
Gap-fill only; source-first; fail-safe. See src/extraction/source_recheck.py. Nationality is
Grok's judgement of the passage around the unit; it is never taken from the source book.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

from src.extraction.source_recheck import FieldRecheckSpec, SourceRechecker

_CC_RE = re.compile(r"\bcc[\s\-]*[abr]\b|\bcombat command\s+[abr]\b", re.I)

_FIELDS = {
    # judged by Grok from the passage around the unit (owner 2026-12-03), never from the book
    "nationality": "ISO 3166-1 alpha-3 (e.g. USA, DEU, GBR) of the nation this unit belongs to, "
    "judged from the passage's context (the side it fights on, its name, commanders and the units "
    "around it), or null if the passage does not show it. Never infer it from the book or its "
    "author",
    "parent_organization": 'the parent division name (e.g. "3rd Armored Division") or null',
}


def _needs(rec: Dict[str, Any]) -> List[str]:
    out = []
    if not (rec.get("nationality") or rec.get("country_of_origin")):
        out.append("nationality")
    name = (rec.get("name") or rec.get("group_name") or "").lower()
    is_cc = bool(_CC_RE.search(name))
    if is_cc and "division" not in (rec.get("parent_organization") or "").lower():
        out.append("parent_organization")
    return out


# provenance of the removed source-book prior (repaired by enrich_groups.reset_book_prior)
BOOK_PRIOR = "source_book_hint"


def from_book_prior(rec: Dict[str, Any]) -> bool:
    """The record's nationality came from the source book's title, not its text."""
    provenance = rec.get("_provenance")
    prov = provenance.get("nationality") if isinstance(provenance, dict) else None
    return isinstance(prov, dict) and prov.get("sourced_from") == BOOK_PRIOR


_SPEC = FieldRecheckSpec(
    fields=_FIELDS,
    needed=_needs,
    label="people_group",
)
_RECHECKER = SourceRechecker(_SPEC)


def recheck_group_from_source(data: Dict[str, Any], grok_client: Any) -> int:
    """Recover missing critical group fields (nationality, CC parent division) from the
    retained source text. Gap-fill only. Returns the count filled."""
    return _RECHECKER.recheck(data, grok_client)

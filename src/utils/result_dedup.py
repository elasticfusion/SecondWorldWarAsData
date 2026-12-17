"""Centralized, schema-consistent JSON result de-duplication (RESULT_DEDUP_DESIGN.md).

ONE function (`dedup_entity`) run at the central write path collapses duplicate RESULT
entries uniformly for every entity type — so "don't repeat JSON results" behaves
identically everywhere, instead of ~20 enrichers each half-doing it.

Identity = the SOURCE URL (clean_url: every query param kept except tracking ones), NOT the claim text: the same fact from two
different URLs is TWO entries (corroboration preserved — the Churchill case); the SAME
URL re-returned collapses to one. Mention lists are left to entity_records.merge_mentions; free-form entries on a
canonical hash.

UPSERT (not discard): on a same-URL match, on a duplicate (or enricher-marked) re-observation refresh `checked_at` and
SAFE-MERGE new fields (fill-only / upgrade-only / list-union / NEVER downgrade good data
with a worse/empty re-search), and append a `history[]` observation (results tracked
over time). First-writer-wins, order preserved, idempotent.

Pure + fail-safe: never raises; on any error leaves data untouched.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, List

from src.utils.clock import utc_today_iso
from src.utils.observe import observe_warn_counted
from src.utils.url_hygiene import clean_url

logger = logging.getLogger(__name__)

# Per-entity URL-bearing result-list fields (dedup identity = clean_url of entry["url"],
# or the string for a str list). Field names verified against the actual schemas.
# NOTE: mention lists (event_mentions/mentions) are DELIBERATELY excluded — they are
# ULID-keyed (deduped at the entity-store layer) and their item schemas are
# additionalProperties:false, so stamping recheck fields on them would BLOCK the write.
# Only URL-identity result arrays (which permit additive fields) are deduped here.
DEDUP_FIELDS: Dict[str, Dict[str, str]] = {
    "places": {"images": "url", "web_results": "url"},
    "people": {
        "images": "url",
        "military_awards": "url",
        "academic_references": "url",
    },
    "people_groups": {"images": "url", "web_results": "url"},
    "equipment": {"images": "url", "additional_sources": "url"},
    "bibliography": {"resource_urls": "url"},
    "source_section": {"primary_sources": "url"},
}

_MAX_HISTORY = 20  # cap per-entry observation log so it can't grow unbounded


def _entry_url(entry: Any) -> str:
    """Clean URL identity for a result entry (dict with 'url', or a bare string)."""
    if isinstance(entry, str):
        return clean_url(entry) or entry
    if isinstance(entry, dict):
        return clean_url(entry.get("url", "")) or ""
    return ""


def _canonical_hash(entry: Any) -> str:
    try:
        return hashlib.sha256(
            json.dumps(entry, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
    except Exception:  # noqa: BLE001
        return str(entry)


def _richer(new: Any, old: Any) -> bool:
    """Is ``new`` strictly richer than ``old`` (upgrade-only)? More populated fields /
    longer string. Never downgrade: a thinner/empty new value is NOT richer."""
    if isinstance(old, dict) and isinstance(new, dict):
        return sum(1 for v in new.values() if v) > sum(1 for v in old.values() if v)
    if isinstance(old, str) and isinstance(new, str):
        return len(new.strip()) > len(old.strip())
    return bool(new) and not bool(old)


def _safe_merge(old: dict, new: dict) -> dict:
    """Fill-only / upgrade-only merge of a NEW dict entry into the stored OLD one.
    Fills empty/absent fields; replaces a non-empty field ONLY if the new value is
    strictly richer; never deletes. Returns the merged dict (new object)."""
    merged = dict(old)
    for k, v in new.items():
        if k in ("history", "checked_at"):
            continue  # recheck metadata handled separately
        cur = merged.get(k)
        if cur in (None, "", [], {}):
            if v not in (None, "", [], {}):
                merged[k] = v
        elif _richer(v, cur):
            merged[k] = v
    return merged


_STRAY_MARKER = (
    "_observed_now"  # never trusted: untrusted JSON could forge "verified today"
)
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _valid_day(value: Any) -> bool:
    """A real YYYY-MM-DD date string that is not after today (UTC)."""
    if not isinstance(value, str) or not _DAY_RE.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return value <= utc_today_iso()


def _initial_day(entry: dict) -> str:
    """The entry's own checked_at when valid, else "" (the caller then uses today)."""
    prior = entry.get("checked_at")
    return prior if _valid_day(prior) and isinstance(prior, str) else ""


def _clean_history(entry: dict) -> list:
    """The entry's history[] without malformed rows (not a dict, or checked_at not a valid
    non-future YYYY-MM-DD). A dropped row is a counted, actionable warning."""
    hist = entry.get("history")
    if not isinstance(hist, list):
        return []
    kept = [r for r in hist if isinstance(r, dict) and _valid_day(r.get("checked_at"))]
    if len(kept) != len(hist):
        observe_warn_counted(
            "result_dedup",
            "history_row_dropped",
            key=("malformed",),
            note="a result entry's history[] row had no valid past YYYY-MM-DD checked_at and "
            "was dropped; find the writer that produced it (Grok/web JSON or a hand edit)",
            dropped=len(hist) - len(kept),
            url=str(entry.get("url", ""))[:200],
        )
    return kept


def _last_day(hist: list) -> Any:
    last = hist[-1] if hist else None
    return last.get("checked_at") if isinstance(last, dict) else None


def _observe(
    entry: dict, source: str = "", http_status: Any = None, initial: bool = False
) -> None:
    """Append a capped history[] observation (results tracked over time), at most one row
    per day. checked_at + history[] are NON-CONTENT (excluded from change-detection, see #7).
    ``initial``: back-fill the first row from the entry's own checked_at (no false
    "verified today"); an existing checked_at is then left as is."""
    hist = _clean_history(entry)
    today = utc_today_iso()
    day = _initial_day(entry) or today if initial else today
    if _last_day(hist) == day:
        return  # already observed today
    obs = {"checked_at": day}
    if source:
        obs["source"] = source
    if http_status is not None:
        obs["http_status"] = http_status
    hist.append(obs)
    entry["history"] = hist[-_MAX_HISTORY:]
    if not (initial and _initial_day(entry)):
        entry["checked_at"] = today


def _observe_entry(entry: dict, incoming: dict, initial: bool = False) -> None:
    _observe(
        entry,
        source=incoming.get("source", ""),
        http_status=incoming.get("http_status"),
        initial=initial,
    )


def entry_key(entry: Any, ident: str) -> str:
    """The identity ``_dedup_list`` files an entry under (its URL, else a canonical hash)."""
    key = _entry_url(entry) if ident == "url" else ""
    return key or _canonical_hash(entry)


def _dedup_list(items: List[Any], ident: str) -> List[Any]:
    """Dedup one URL-identity result list, UPSERT-merging duplicates. Order preserved.
    Identity = clean_url(entry['url']) (dict) or clean_url(string); a url-less/free-form
    entry falls back to a canonical hash (so distinct free-form entries are not merged).

    checked_at/history change ONLY on a real observation: a duplicate merge (the source
    was returned again) or the first history row of an entry that has none. A plain write of an unchanged list is a no-op.
    """
    out: List[Any] = []
    index: Dict[str, int] = {}  # identity -> position in out
    for entry in items:
        key = entry_key(entry, ident)  # url-less / free-form -> canonical hash
        if key in index:
            pos = index[key]
            existing = out[pos]
            if isinstance(existing, dict) and isinstance(entry, dict):
                merged = _safe_merge(existing, entry)
                _observe_entry(merged, entry)
                out[pos] = merged
            # str/duplicate: keep the first; nothing to merge.
        else:
            index[key] = len(out)
            out.append(_first_seen(entry))
    return out


def _first_seen(entry: Any) -> Any:
    """A first-seen entry is stamped only when it has no valid history row yet."""
    if not isinstance(entry, dict):
        return entry
    if entry.get("history"):
        clean = _clean_history(entry)
        if clean:
            entry["history"] = clean
            return entry
        entry.pop("history", None)
    _observe_entry(entry, entry, initial=True)
    return entry


def _strip_stray_marker(data: Dict[str, Any], fields: Dict[str, str]) -> None:
    """Remove a stray in-band ``_observed_now`` key from every entry (defensive)."""
    for field_name in fields:
        items = data.get(field_name)
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, dict):
                    entry.pop(_STRAY_MARKER, None)


def dedup_entity(data: Dict[str, Any], entity: str) -> Dict[str, Any]:
    """Dedup all declared result-list fields for ``entity`` IN PLACE (and return data).
    Pure + fail-safe: on any error, leave data untouched."""
    try:
        fields = DEDUP_FIELDS.get(entity)
        if not fields or not isinstance(data, dict):
            return data
        _strip_stray_marker(data, fields)  # first: also holds on the fail-safe path
        for field_name, ident in fields.items():
            items = data.get(field_name)
            if isinstance(items, list) and items:
                data[field_name] = _dedup_list(items, ident)
    except Exception as e:  # noqa: BLE001 - never break a write
        logger.warning("result dedup skipped for %s: %s", entity, e)
    return data

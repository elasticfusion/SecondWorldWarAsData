#!/usr/bin/env python3
"""Re-verify the Hall of Valor citations of the people records on S3 (one-off backfill).

Citations attached by the old Hall of Valor rule (same surname + first initial) may belong to a
different person. The in-pipeline re-verification (``award_hall_of_valor.reverify_person_citations``)
only reaches a person who is enriched again, and Phase 2/3 skip people already enriched, so the
records already on S3 need this one pass (owner 2026-12-05: "the only data worth fixing is on S3").

For every ``output/people/*.json`` with a Hall of Valor citation that has no ``match_rule`` marker
(in ``biographical_profile.military_awards``, else ``military_awards``) it calls
``reverify_person_citations`` with the Hall of Valor source built as the pipeline builds it
(``award_registry.sources_for``): the recipient page is read from the preserved copy
(``award_sources/us_hall_of_valor/<sha>.html``) or the fetch cache; one polite fetch happens only
when there is no copy. No Grok. Outcomes per citation: ``ok`` (marker added), ``removed`` (the page
names a different person: the citation fields are stripped, the award stays, the removal is kept in
the award's ``sourcing_attempts``), ``unverifiable`` (page not readable, name not full, ...:
``verified=False`` + a reason). Removed citations are NOT re-sourced here (no searches): the
person's next enrichment does that.

DRY-RUN by default: no record or page-store write, BUT a dry run still makes real polite web
fetches (1.1 s apart) for citations with no stored copy and writes the local on-disk fetch cache
(AWARD_CACHE_DIR) with them; a fetched page is not preserved to storage (read-only), the fetch cache
keeps it for ``--apply``. A citation found unverifiable is recorded on the award (outcome + date +
reason) and is not re-read or re-fetched for UNVERIFIABLE_RETRY_DAYS (30) days. ``--apply`` writes a person only when
it changed, through ``S3Storage.write_json`` (the schema write guard) and reads it back. It is
refused (nothing read or written) while a pipeline task runs, or when the bucket is not versioned
(``schema_upgrade._refuse_unsafe``, checked before reading and again before the first write).
Safety is re-checked every SAFETY_EVERY_WRITES (50) writes or SAFETY_EVERY_SECONDS (300 s).
Exit 1 when anything is left undone: an unreadable person, a write that failed, a NEWLY
unverifiable citation, or the Hall of Valor source being disabled. A citation already flagged
unverifiable within the retry window is reported as ``already_flagged`` and is not a failure.

Usage (run from the repo root; needs ``S3_BUCKET=<env>-wwii-data-pipeline`` and AWS credentials with
S3 list/get/put on that bucket, S3 GetBucketVersioning, ECS list/describe tasks):
    AWS_PROFILE=wwii S3_BUCKET=dev-wwii-data-pipeline \\
        python3 scripts/reverify_award_citations.py [--env dev] [--report PATH]            # dry run
    ... python3 scripts/reverify_award_citations.py --apply
    python3 scripts/reverify_award_citations.py --local DIR   # DIR holds output/ (no AWS)
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._s3_repair import (  # noqa: E402
    add_common_args,
    open_storage,
    put_verified,
    write_report,
)
from src.enrichment.award_hall_of_valor import (  # noqa: E402
    HallOfValorSource,
    _is_hov_citation,
    recent_unverifiable_reason,
    reverify_person_citations,
)
from src.enrichment.award_registry import sources_for  # noqa: E402
from src.utils.entity_records import is_record_file  # noqa: E402
from src.utils.observe import observe, observe_error, observe_warn_counted  # noqa: E402

logger = logging.getLogger("reverify_award_citations")

SCOPE = "reverify_award_citations"
PEOPLE = "output/people"
# A person file without one of these cannot hold a Hall of Valor citation: skipped without parsing.
_MARKERS = (b"valor.militarytimes.com", b"Hall of Valor")
SAFETY_EVERY_WRITES = 50
SAFETY_EVERY_SECONDS = 300.0
_REGISTRY = Path(__file__).resolve().parent.parent / "config" / "award_sources.yaml"


class ReadOnlyStorage:
    """Page-store view for a dry run: reads pass through, writes (page preservation) are dropped."""

    def __init__(self, inner: Any):
        self._inner = inner

    def exists(self, path: str) -> bool:
        return self._inner.exists(path)

    def read_bytes(self, path: str) -> bytes:
        return self._inner.read_bytes(path)

    def write_bytes(self, path: str, data: bytes) -> None:
        return None

    def write_json(self, path: str, data: Dict[str, Any]) -> bool:
        return (
            True  # dry run: nothing is written, the planned write is treated as landed
        )


def build_sources(storage: Any) -> List[Any]:
    """The pipeline's US sources (registry-driven) over ``storage``; the Hall of Valor one counts
    its page-copy reads and polite fetches in ``.counts``."""
    registry = os.environ.get("AWARD_SOURCES_REGISTRY") or str(_REGISTRY)
    sources = sources_for("USA", storage=storage, registry_path=registry)
    for s in sources:
        if isinstance(s, HallOfValorSource):
            _count_reads(s)
    return sources


def _count_reads(source: HallOfValorSource) -> None:
    counts = {"page_copies_read": 0, "polite_fetches": 0}
    cached, fetch = source._cached_page, source._get
    cache_dir = source._cache

    def cached_page(url: str) -> Optional[str]:
        html = cached(url)
        if html is not None:
            counts["page_copies_read"] += 1
        return html

    def get(url: str) -> Optional[str]:
        # only a fetch-cache miss reaches the network (polite_get returns a cached body at once)
        name = hashlib.sha256(url.encode()).hexdigest()[:16] + ".html"
        if not (cache_dir / name).exists():
            counts["polite_fetches"] += 1
        return fetch(url)

    source._cached_page = cached_page  # type: ignore[method-assign]
    source._get = get  # type: ignore[method-assign]
    source.counts = counts  # type: ignore[attr-defined]


def _awards(person: Dict[str, Any]) -> list:
    """The award list the pipeline re-verifies (award_sources._gather_person_awards precedence)."""
    bp = person.get("biographical_profile") or {}
    return bp.get("military_awards") or person.get("military_awards") or []


def _last_reason(award: Dict[str, Any]) -> str:
    for a in reversed(award.get("sourcing_attempts") or []):
        if a.get("outcome") == "citation_unverifiable":
            return str(a.get("reason") or "unknown")
    return "unknown"


def reverify_person(person: Dict[str, Any], sources: List[Any]) -> Dict[str, Any]:
    """Re-verify one person in place. Returns {"changed", "ok": n, "removed": [url],
    "unverifiable": [{"url", "reason"}], "no_source": n}."""
    had_bp = "biographical_profile" in person
    before = copy.deepcopy(person)
    todo = [
        (a, str(a.get("source_url") or ""))
        for a in _awards(person)
        if _is_hov_citation(a) and not a.get("match_rule")
    ]
    flagged = {
        id(a): recent_unverifiable_reason(a, u) for a, u in todo
    }  # before the re-verification refreshes the date
    result = reverify_person_citations(person, sources) if todo else {}
    if not had_bp and person.get("biographical_profile") == {}:
        person.pop("biographical_profile")  # the pipeline helper adds an empty one
    out = _classify(todo, result.get("no_source", 0), flagged)
    out["changed"] = person != before
    return out


def _classify(
    todo: list, no_source: int, flagged: Optional[Dict[int, Optional[str]]] = None
) -> Dict[str, Any]:
    """What happened to each citation in ``todo`` (award, url) after the re-verification."""
    out: Dict[str, Any] = {
        "ok": 0,
        "removed": [],
        "unverifiable": [],
        "already_flagged": [],
        "no_source": no_source,
    }
    if no_source:
        return out
    for award, url in todo:
        if not award.get("citation_text"):
            out["removed"].append(url)
        elif award.get("match_rule"):
            out["ok"] += 1
        else:
            item = {"url": url, "reason": _last_reason(award)}
            prior = (flagged or {}).get(id(award))
            # flagged within the retry window and still the same reason: nothing new
            out[
                "already_flagged" if prior == item["reason"] else "unverifiable"
            ].append(item)
    return out


def _new_report(apply: bool) -> Dict[str, Any]:
    return {
        "applied": apply,
        "scanned": 0,
        "skipped_no_hall_of_valor": 0,
        "with_citations_to_check": 0,
        "unchanged": 0,
        "reverified_ok": [],
        "removed": [],
        "unverifiable": [],
        "already_flagged": [],
        "unreadable": [],
        "no_source": [],
        "to_write": 0,
        "written": 0,
        "write_failed": [],
        "page_copies_read": 0,
        "polite_fetches": 0,
        "ok": True,
    }


def _who(person: Dict[str, Any], key: str) -> Dict[str, Any]:
    return {
        "person_id": person.get("PersonID"),
        "name": person.get("name") or person.get("current_name"),
        "key": key,
    }


def _record(report: Dict[str, Any], person: Dict[str, Any], key: str, r: dict) -> None:
    who = _who(person, key)
    if r["no_source"]:
        report["no_source"].append({**who, "citations": r["no_source"]})
    if r["ok"]:
        report["reverified_ok"].append({**who, "citations": r["ok"]})
    for url in r["removed"]:
        report["removed"].append({**who, "removed_url": url})
    for u in r["already_flagged"]:
        report["already_flagged"].append(
            {**who, "url": u["url"], "reason": u["reason"]}
        )
    for u in r["unverifiable"]:
        report["unverifiable"].append({**who, "url": u["url"], "reason": u["reason"]})
        observe_warn_counted(
            SCOPE,
            "unverifiable_citation",
            key=(u["reason"],),
            note="a Hall of Valor citation could not be re-verified (reason in the report): fix "
            "the cause named by the reason (page unreachable, person name not full, foreign "
            "url), then re-run",
            reason=u["reason"],
        )


def _read_person(storage: Any, key: str, report: Dict[str, Any]) -> Optional[dict]:
    """The person record at ``key`` when it can hold a Hall of Valor citation, else None."""
    try:
        raw = storage.read_bytes(key)
    except Exception as exc:  # noqa: BLE001 - reported, the run continues
        return _unreadable(report, key, type(exc).__name__)
    if not any(m in raw for m in _MARKERS):
        report["skipped_no_hall_of_valor"] += 1
        return None
    try:
        person = json.loads(raw.decode("utf-8"))
    except ValueError:
        return _unreadable(report, key, "invalid_json")
    if not isinstance(person, dict):
        return _unreadable(report, key, "not_an_object")
    return person


def _unreadable(report: Dict[str, Any], key: str, why: str) -> None:
    report["unreadable"].append({"key": key, "reason": why})
    observe_warn_counted(
        SCOPE,
        "person_unreadable",
        key=(why,),
        note="a person record could not be read or parsed (key and reason in the report): restore "
        "it from its S3 version or delete it, then re-run",
        record=key[:200],
        reason=why,
    )
    return None


class _WriteGuard:
    """Runs ``safety`` before the first write, then after every SAFETY_EVERY_WRITES writes or
    SAFETY_EVERY_SECONDS seconds, so a pipeline task that starts mid-run is caught."""

    def __init__(self, safety: Optional[Callable[[], None]]):
        self._safety = safety
        self._writes = 0
        self._checked: Optional[float] = None  # monotonic time of the last check

    def before_write(self) -> None:
        if self._safety is None:
            return
        now = time.monotonic()
        if (
            self._checked is None
            or self._writes >= SAFETY_EVERY_WRITES
            or now - self._checked >= SAFETY_EVERY_SECONDS
        ):
            self._safety()
            self._checked, self._writes = now, 0
        self._writes += 1


def _write_person(
    storage: Any,
    key: str,
    person: Dict[str, Any],
    report: Dict[str, Any],
    guard: Optional[_WriteGuard],
) -> None:
    if guard is not None:
        guard.before_write()
    if put_verified(storage, key, person, SCOPE):
        report["written"] += 1
    else:
        report["write_failed"].append(key)


def reverify(
    storage: Any,
    apply: bool = False,
    safety: Optional[Callable[[], None]] = None,
    sources: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """Scan ``output/people`` and re-verify; with ``apply`` write the changed people. ``safety``
    raises when writing is unsafe (running task, unversioned bucket): it runs before reading and
    again before the first write. ``report["ok"]`` False: something is left (exit code 1).
    """
    if apply and safety:
        safety()
    if sources is None:
        sources = build_sources(storage if apply else ReadOnlyStorage(storage))
    report = _new_report(apply)
    guard = _WriteGuard(safety)
    for key in storage.list_files(PEOPLE):
        if is_record_file(Path(key)):
            _check_key(storage, key, report, sources, guard)
    return _finish(report, sources)


def _check_key(
    storage: Any,
    key: str,
    report: Dict[str, Any],
    sources: List[Any],
    guard: Optional[_WriteGuard],
) -> None:
    report["scanned"] += 1
    person = _read_person(storage, key, report)
    if person is None:
        return
    r = reverify_person(person, sources)
    if not (
        r["ok"]
        or r["removed"]
        or r["unverifiable"]
        or r["already_flagged"]
        or r["no_source"]
    ):
        report["skipped_no_hall_of_valor"] += 1  # a mention only, no citation to check
        return
    report["with_citations_to_check"] += 1
    _record(report, person, key, r)
    if not r["changed"]:
        report["unchanged"] += 1
        return
    report["to_write"] += 1
    if report["applied"]:
        _write_person(storage, key, person, report, guard)


def _finish(report: Dict[str, Any], sources: List[Any]) -> Dict[str, Any]:
    for s in sources:
        for k, v in getattr(s, "counts", {}).items():
            report[k] += v
    report["ok"] = not any(
        report[k] for k in ("unreadable", "write_failed", "unverifiable", "no_source")
    )
    _emit(report)
    return report


def _emit(report: Dict[str, Any]) -> None:
    flat = {
        k: (len(v) if isinstance(v, list) else v)
        for k, v in report.items()
        if k != "ok"
    }
    ok = report["ok"]
    observe(
        SCOPE,
        "applied" if report["applied"] else "planned",
        status="ok" if ok else "error",
        note="" if ok else "records are left undone: see the report",
        **flat,
    )
    if not ok:
        observe_error(
            SCOPE,
            "incomplete",
            note="some people were not re-verified or written (unreadable, write_failed, "
            "unverifiable, no_source in the report): fix each cause, make sure no pipeline task "
            "runs, then re-run",
        )


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n")[0],
        epilog="A dry run writes no record, but it still makes real polite web fetches for "
        "citations without a stored page copy and writes the local fetch cache (AWARD_CACHE_DIR).",
    )
    add_common_args(ap, "tmp/reverify_award_citations_report.json")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    storage, safety = open_storage(args)
    report = reverify(storage, apply=args.apply, safety=safety)
    write_report(args.report, report)
    _say(report, args.report)
    return 0 if report["ok"] else 1


def _say(r: Dict[str, Any], path: str) -> None:
    for x in r["removed"]:
        logger.info("removed: %s %s %s", x["name"], x["person_id"], x["removed_url"])
    for x in r["unverifiable"]:
        logger.info("unverifiable (%s): %s %s", x["reason"], x["name"], x["person_id"])
    logger.info(
        "%s: scanned=%d checked=%d ok=%d removed=%d unverifiable=%d already_flagged=%d unchanged=%d written=%d/%d "
        "page_copies_read=%d polite_fetches=%d unreadable=%d report=%s",
        "APPLIED" if r["applied"] else "DRY RUN (no changes; --apply to write)",
        r["scanned"],
        r["with_citations_to_check"],
        sum(x["citations"] for x in r["reverified_ok"]),
        len(r["removed"]),
        len(r["unverifiable"]),
        len(r["already_flagged"]),
        r["unchanged"],
        r["written"],
        r["to_write"],
        r["page_copies_read"],
        r["polite_fetches"],
        len(r["unreadable"]),
        path,
    )


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Restore S3 keys to the version that was current at a given time (point-in-time recovery).

For each key (``--key K``, repeatable) or every key under ``--prefix P``, this finds the version
that was current at ``--at TIME`` (the newest version with LastModified <= TIME; a delete marker
current then means "absent then") and plans one action per key:

* ``restore``: the key changed since; that version is COPIED back as the current one (a copy, so
  the bad current version stays as an old version and nothing is lost);
* ``delete``: the key did not exist at TIME but exists now; only with ``--allow-delete`` (it adds a
  delete marker, the object stays recoverable), otherwise listed as ``skipped``;
* ``unchanged``: already the version of that time.

Dry run by default (the plan is printed and written to the report); ``--apply`` executes. It
refuses while a pipeline task runs or when the bucket is not versioned (``scripts/_s3_repair``),
a key or prefix outside output/, contentrepository/, dedup/, ocr-output/, artifacts/, manifests/,
a TIME in the future, and a plan of more than ``--max`` keys (default 500).

Old versions survive only as long as the bucket lifecycle keeps them: forever for output/,
contentrepository/, dedup/, ocr-output/, artifacts/; 30 days for manifests/ and relocated/.

Usage (S3 credentials and ``S3_BUCKET=<env>-wwii-data-pipeline``):
    python3 scripts/restore_s3_versions.py --key output/maps/index.json --at 2026-12-05T08:00:00Z
    python3 scripts/restore_s3_versions.py --prefix output/places/ --at 2026-12-05T08:00:00Z \\
        --max 2000 --apply
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._s3_repair import (  # noqa: E402
    add_common_args,
    aws_context,
    check_restore_key,
    list_key_versions,
    parse_at,
    plan_key,
    restore_version,
    safe_text,
    write_report,
)
from src.utils.observe import observe_error, observe_warn_counted  # noqa: E402

logger = logging.getLogger("restore_s3_versions")

SCOPE = "restore_s3_versions"
DEFAULT_MAX = 500


def build_plan(
    s3: Any,
    bucket: str,
    keys: List[str],
    prefixes: List[str],
    at: datetime,
    allow_delete: bool,
) -> Dict[str, Dict[str, Any]]:
    """{key: plan_key(...)} for every named key and every key under the prefixes."""
    found: Dict[str, List[Dict[str, Any]]] = {}
    for key in keys:
        found.update(list_key_versions(s3, bucket, key, exact=True))
    for prefix in prefixes:
        found.update(list_key_versions(s3, bucket, prefix))
    plan = {k: plan_key(v, at, allow_delete) for k, v in sorted(found.items())}
    for key in keys:
        if key not in plan:
            plan[key] = {"action": "unchanged", "why": "no version of this key exists"}
    return plan


def apply_plan(s3: Any, bucket: str, plan: Dict[str, Dict[str, Any]]) -> Dict[str, str]:
    """Execute the restore/delete entries; {key: error type} of the ones that failed (each said
    with a counted, actionable alert)."""
    failed: Dict[str, str] = {}
    for key, p in plan.items():
        if p["action"] not in ("restore", "delete"):
            continue
        try:
            if p["action"] == "restore":
                restore_version(s3, bucket, key, p["version_id"], p.get("size", 0))
            else:
                s3.delete_object(Bucket=bucket, Key=key)
        except Exception as exc:  # noqa: BLE001 - counted below; the run exits 1
            failed[key] = type(exc).__name__
            observe_warn_counted(
                SCOPE,
                "key_failed",
                key=(p["action"], type(exc).__name__),
                note="the key was not restored: check s3:GetObjectVersion, s3:PutObject and "
                "s3:DeleteObject on the bucket and that the version still exists "
                "(lifecycle), then re-run (it is idempotent)",
                record=safe_text(key),
                action=p["action"],
                reason=type(exc).__name__,
            )
    return failed


def _refuse_mass_plan(plan: Dict[str, Dict[str, Any]], max_keys: int) -> None:
    todo = [k for k, p in plan.items() if p["action"] != "unchanged"]
    if len(todo) > max_keys:
        raise SystemExit(
            f"refused: {len(todo)} keys would change (more than --max {max_keys}); narrow the "
            "prefix, or raise --max if this is intended"
        )


def run(
    s3: Any,
    bucket: str,
    *,
    keys: List[str],
    prefixes: List[str],
    at: datetime,
    apply: bool = False,
    allow_delete: bool = False,
    max_keys: int = DEFAULT_MAX,
    safety: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Plan (and with ``apply`` perform) the restore; the report. SystemExit on a refusal."""
    for k in [*keys, *prefixes]:
        check_restore_key(k)
    if apply and safety:
        safety()  # BEFORE reading: a task finishing mid-scan would make the plan stale
    plan = build_plan(s3, bucket, keys, prefixes, at, allow_delete)
    _refuse_mass_plan(plan, max_keys)
    failed: Dict[str, str] = {}
    if apply:
        if safety:
            safety()  # a task may have started during the scan
        failed = apply_plan(s3, bucket, plan)
    counts: Dict[str, int] = {}
    for p in plan.values():
        counts[p["action"]] = counts.get(p["action"], 0) + 1
    return {
        "ok": not failed,
        "applied": apply,
        "at": at.isoformat(),
        "counts": counts,
        "failed": failed,
        "plan": {k: p for k, p in plan.items() if p["action"] != "unchanged"},
    }


def _say(report: Dict[str, Any], report_path: str) -> None:
    for key, p in report["plan"].items():
        logger.info("%s %s (%s)", p["action"], safe_text(key), p["why"])
    c = report["counts"]
    logger.info(
        "OBSERV restore_s3_versions.%s at=%s restore=%d delete=%d skipped=%d unchanged=%d "
        "failed=%d report=%s%s",
        "applied" if report["applied"] else "planned",
        report["at"],
        c.get("restore", 0),
        c.get("delete", 0),
        c.get("skipped", 0),
        c.get("unchanged", 0),
        len(report["failed"]),
        report_path,
        "" if report["applied"] else " (dry run; --apply to write)",
    )


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--key", action="append", default=[], help="a key (repeatable)")
    ap.add_argument("--prefix", action="append", default=[], help="a key prefix")
    ap.add_argument("--at", required=True, help="ISO-8601 UTC time to restore to")
    ap.add_argument(
        "--allow-delete",
        action="store_true",
        help="also delete keys that did not exist at --at",
    )
    ap.add_argument("--max", type=int, default=DEFAULT_MAX, dest="max_keys")
    add_common_args(ap, "tmp/restore_s3_versions_report.json")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not (args.key or args.prefix):
        ap.error("give at least one --key or --prefix")
    if args.max_keys < 1:
        ap.error("--max must be at least 1")
    if args.local:
        ap.error("--local is not supported: versions exist only on S3")
    at = parse_at(args.at)
    storage, safety = aws_context(args.env, args.region)
    report: Dict[str, Any] = {
        "ok": False,
        "applied": args.apply,
        "error": "did not finish",
    }
    try:
        report = run(
            storage.s3,
            storage.bucket,
            keys=args.key,
            prefixes=args.prefix,
            at=at,
            apply=args.apply,
            allow_delete=args.allow_delete,
            max_keys=args.max_keys,
            safety=safety,
        )
    except BaseException as exc:
        report["error"] = type(exc).__name__
        if not isinstance(exc, SystemExit):
            observe_error(
                SCOPE,
                "run_failed",
                reason=type(exc).__name__,
                note="the restore stopped; nothing further was written; see the traceback, "
                "then re-run (idempotent)",
            )
        raise
    finally:
        write_report(args.report, report)  # ALWAYS: also after a crash or a refusal
    _say(report, args.report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

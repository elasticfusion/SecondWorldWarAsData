#!/usr/bin/env python3
"""The upgrade release for BREAKING schema steps (owner 2026-11-25, D2-4 / D2-5).

A breaking step (src/schemas/version_steps ``_BREAKING``, with its ``UPGRADES`` function) is never
applied on the fly: this script applies it to every stored record, then records it
(src/schemas/upgrade_state) and resumes the books held for it (pending_queue cause
``schema_upgrade``).

Modes
  check            exit 1 when the stored data has not had every breaking step of THIS code (the
                   deploy check: deploy_all.sh runs it before deploying). Reads one S3 object.
  plan (default)   dry run: which records each pending step would upgrade, and which cannot be
                   (report written to --report); changes nothing.
  plan --apply     upgrade them. Refused while a pipeline task runs or the bucket is not
                   versioned (each overwritten record stays recoverable as its previous S3 version).
                   Idempotent: an upgraded record is current, so a re-run finds nothing to do. The
                   upgrade is recorded, and the held books resumed, only when EVERY record of the
                   entity was upgraded; otherwise exit 1 and the report names what is left.

Order for a release with a breaking step: stop the pipeline -> run this with the NEW code (dry run,
then --apply) -> deploy (the deploy check now passes).

Usage: AWS_PROFILE=wwii python3 scripts/schema_upgrade.py [check|plan] [--apply] [--env dev]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils.observe import observe, observe_error  # noqa: E402

logger = logging.getLogger("schema_upgrade")

OUTPUT = "output"


def _bucket(env: str) -> str:
    return f"{env}-wwii-data-pipeline"


def check(storage) -> int:
    from src.schemas import upgrade_state

    try:
        due = upgrade_state.pending(upgrade_state.read_state(storage))
    except Exception as e:  # noqa: BLE001 - cannot tell: do not deploy
        # Operator CLI / deploy check (run by a person or the deploy step, exit 1 is shown): the
        # console error IS seen, so it is not routed through observe_error.
        observe_error(
            "schema_upgrade",
            "check",
            escalate=False,
            err=type(e).__name__,
            note=f"{upgrade_state.STATE_KEY} cannot be read or is not a valid upgrade record, "
            "so it is unknown whether the data has had this code's breaking steps: do not "
            "deploy. Check read access to it; if it was damaged, restore its previous S3 version",
        )
        return 1
    if not due:
        observe(
            "schema_upgrade",
            "check",
            status="ok",
            note="no breaking step is pending",
        )
        return 0
    observe_error(
        "schema_upgrade",
        "check",
        escalate=False,
        due=upgrade_state.describe(due),
        note="the stored data has not had these breaking steps: do not deploy. Stop the "
        f"pipeline, run `{upgrade_state.UPGRADE_COMMAND}` (dry run) then add --apply, then deploy",
    )
    return 1


def _entity_of(key: str) -> str:
    """The entity of a stored record key, '' for a file that is not a record."""
    from src.utils.entity_records import is_record_file
    from src.utils.file_lock import _resolve_entity_type

    path = Path(key)
    return _resolve_entity_type(path) if is_record_file(path) else ""


def plan(storage, entities: set) -> Dict[str, Any]:
    """For every record of ``entities``: ``upgrade`` (key, upgraded record) or ``blocked``."""
    from src.schemas.schema_contract import UPGRADED, release_upgrade

    upgrade: List[Tuple[str, dict]] = []
    blocked: List[Dict[str, str]] = []
    scanned = 0
    for key in storage.list_files(OUTPUT, "*.json"):
        entity = _entity_of(key)
        if entity not in entities:
            continue
        scanned += 1
        try:
            out = release_upgrade(storage.read_json(key), entity)
        except Exception as e:  # noqa: BLE001 - unreadable: blocks the entity's record
            blocked.append(
                {"key": key[:300], "status": "unreadable", "detail": type(e).__name__}
            )
            continue
        if out.status == UPGRADED:
            upgrade.append((key, out.record))
        elif not out.usable:
            blocked.append(
                {"key": key[:300], "status": out.status, "detail": out.detail}
            )
    return {"scanned": scanned, "upgrade": upgrade, "blocked": blocked}


def apply_upgrades(storage, upgrade: List[Tuple[str, dict]]) -> List[Dict[str, str]]:
    """Write each upgraded record (the central write guard checks it again) and read it back;
    the ones that did not land are returned."""
    from src.schemas import entity_version

    failed = []
    for key, record in upgrade:
        try:
            wrote = storage.write_json(key, record) is not False
            back = storage.read_json(key) if wrote else {}
            landed = wrote and back.get("_schema_version") == entity_version(
                _entity_of(key)
            )
        except Exception as e:  # noqa: BLE001 - said in the report, the run exits 1
            landed, why = False, type(e).__name__
        else:
            why = "the write guard refused it (see its log line)"
        if not landed:
            failed.append({"key": key[:300], "status": "not_written", "detail": why})
    return failed


def finish(storage, due, git_sha: str) -> None:
    """Record the upgrade of every due entity, then read it back: raises unless no step is pending
    any more (a write that did not land must not release the held books)."""
    from src.schemas import upgrade_state

    through: Dict[str, str] = {}
    for entity, _, to in due:
        through[entity] = max(through.get(entity, to), to, key=_v)
    state = upgrade_state.recorded(upgrade_state.read_state(storage), through, git_sha)
    storage.write_json(upgrade_state.STATE_KEY, state)
    if upgrade_state.pending(upgrade_state.read_state(storage)):
        raise SystemExit(
            f"the upgrade was applied but {upgrade_state.STATE_KEY} did not record it: check "
            "write access to it, then re-run --apply (records already upgraded are skipped)"
        )


def release_held(table) -> List[str]:
    """Resume every book held for the upgrade. Idempotent, so it also releases books left held by
    an earlier run that recorded the upgrade but could not resume them all, or held while the
    upgrade record was unreadable."""
    from src.utils import pending_queue

    return pending_queue.resume_cause(table, "schema_upgrade")


def _v(version: str) -> tuple:
    from src.schemas import _version_tuple

    return _version_tuple(version)


def run_plan(storage, opts: Dict[str, Any], aws: Dict[str, Any]) -> int:
    from src.schemas import upgrade_state

    if opts["apply"]:
        _refuse_unsafe(
            aws
        )  # BEFORE reading: a task finishing mid-scan would make the plan stale
    due = upgrade_state.pending(upgrade_state.read_state(storage))
    if not due:
        resumed = release_held(aws["table"]) if opts["apply"] else []
        observe(
            "schema_upgrade",
            "nothing_due",
            status="ok",
            resumed=(",".join(resumed) or "-"),
            note="no breaking step is pending",
        )
        return 0
    found = plan(storage, {e for e, _, _ in due})
    report = {
        "due": upgrade_state.describe(due),
        "scanned": found["scanned"],
        "to_upgrade": [k for k, _ in found["upgrade"]],
        "blocked": found["blocked"],
    }
    if opts["apply"]:
        report["not_written"] = apply_upgrades(storage, found["upgrade"])
        if not found["blocked"] and not report["not_written"]:
            report.update(_record_if_clean(storage, due, opts, aws))
    _write_report(opts["report"], report)
    return _say(report, opts)


def _record_if_clean(storage, due, opts, aws) -> Dict[str, Any]:
    """Record the upgrade and release the books, only if no task started meanwhile and a fresh
    scan finds nothing left (a record written by old code during the run is still to upgrade).
    """
    _refuse_unsafe(aws)
    again = plan(storage, {e for e, _, _ in due})
    left = [k for k, _ in again["upgrade"]] + [b["key"] for b in again["blocked"]]
    if left:
        return {"left_after_apply": left}
    finish(storage, due, opts["git_sha"])
    return {"resumed": release_held(aws["table"])}


def _refuse_unsafe(aws: Dict[str, Any]) -> None:
    from scripts.phase_snapshot import refuse_if_busy

    refuse_if_busy(aws["ecs"], aws["env"])
    status = aws["s3"].get_bucket_versioning(Bucket=aws["bucket"]).get("Status")
    if status != "Enabled":
        raise SystemExit(
            f"refused: bucket {aws['bucket']} is not versioned ({status or 'never enabled'}), so "
            "an overwritten record could not be recovered; enable versioning first"
        )


def _write_report(path: str, report: Dict[str, Any]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")


def _say(report: Dict[str, Any], opts: Dict[str, Any]) -> int:
    left = (
        len(report["blocked"])
        + len(report.get("not_written", []))
        + len(report.get("left_after_apply", []))
    )
    observe(
        "schema_upgrade",
        "applied" if opts["apply"] else "planned",
        status="ok",
        due=report["due"],
        scanned=report["scanned"],
        to_upgrade=len(report["to_upgrade"]),
        blocked=len(report["blocked"]),
        not_written=len(report.get("not_written", [])),
        resumed=",".join(report.get("resumed", [])) or "-",
        report=opts["report"],
    )
    if left:
        observe_error(
            "schema_upgrade",
            "incomplete",
            escalate=False,
            left=left,
            note="these records are not upgraded (blocked, not written, or written by a task "
            "during the run), so the upgrade is NOT recorded and held books stay held: fix each "
            f"one named in {opts['report']} (or the step's upgrade function), make sure no "
            "pipeline task runs, then re-run",
        )
        return 1
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("mode", nargs="?", default="plan", choices=("check", "plan"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--env", default="dev")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--report", default="tmp/schema_upgrade_report.json")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    import boto3

    from scripts.e2e_reset_data import SAFE_ENVS
    from scripts.phase_snapshot import _git_sha, _names
    from src.utils.aws_clients import get_dynamo_table, get_s3
    from src.utils.storage import S3Storage

    if args.env not in SAFE_ENVS:
        raise SystemExit(f"refused for env {args.env!r}")
    bucket = _bucket(args.env)
    storage = S3Storage(bucket, region=args.region)
    if args.mode == "check":
        return check(storage)
    aws = {
        "env": args.env,
        "bucket": bucket,
        "s3": get_s3(region=args.region),
        "ecs": boto3.client("ecs", region_name=args.region),
        "table": get_dynamo_table(_names(args.env)[1], region=args.region),
    }
    opts = {"apply": args.apply, "report": args.report, "git_sha": _git_sha()}
    return run_plan(storage, opts, aws)


if __name__ == "__main__":
    sys.exit(main())

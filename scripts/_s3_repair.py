"""Scaffolding shared by the one-off S3 repair scripts (``repair_date_duplicates``,
``reverify_award_citations``): ONE argument set, storage choice, safety refusal, guarded write and
report for every data repair (owner 2026-12-05: the only data worth fixing is on S3).

* ``add_common_args`` / ``open_storage``: the argument set (--apply, --env, --region, --local,
  --report) and the storage choice. S3: the bucket must be ``<env>-wwii-data-pipeline`` (a wrong
  bucket would be checked against the wrong cluster); ``safety`` is ``schema_upgrade._refuse_unsafe``
  (no pipeline task running, bucket versioned) and raises SystemExit. ``--local DIR`` gives a
  ``LocalStorage`` and no safety check.
* ``put_verified``: a write through the central schema write guard, read back.
* ``write_report``: the JSON report.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from src.utils.observe import observe_warn_counted
from src.utils.storage import LocalStorage


def add_common_args(ap: argparse.ArgumentParser, report_default: str) -> None:
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--env", default=os.environ.get("ENV_NAME", "dev"))
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument("--local", type=Path, help="a directory holding output/ (no AWS)")
    ap.add_argument("--report", default=report_default)


def aws_context(env: str, region: str) -> Tuple[Any, Callable[[], None]]:
    """(S3Storage, safety) for the bucket of ``env``; SystemExit when ``S3_BUCKET`` is unset or is
    not ``<env>-wwii-data-pipeline``."""
    import boto3

    from scripts.e2e_reset_data import ResetError
    from scripts.schema_upgrade import _refuse_unsafe
    from src.utils.aws_clients import s3_and_bucket
    from src.utils.storage import S3Storage

    s3, bucket = s3_and_bucket()
    if not bucket:
        raise SystemExit("set S3_BUCKET (e.g. dev-wwii-data-pipeline)")
    if bucket != f"{env}-wwii-data-pipeline":
        raise SystemExit(
            f"refused: S3_BUCKET {bucket!r} is not {env}-wwii-data-pipeline (--env {env})"
        )
    aws = {
        "env": env,
        "bucket": bucket,
        "s3": s3,
        "ecs": boto3.client("ecs", region_name=region),
    }

    def safety() -> None:
        try:
            _refuse_unsafe(aws)
        except ResetError as exc:  # a running task: a clean refusal, no traceback
            raise SystemExit(f"refused: {exc}") from exc

    return S3Storage(bucket, region=region), safety


class RecursiveLocalStorage(LocalStorage):
    """``LocalStorage`` whose ``list_files`` recurses like ``S3Storage.list_files`` (the local
    listing is non-recursive and would miss ``content/<book>/chapterN/*-event.json``).
    """

    def list_files(self, prefix: str, pattern: str = "*.json") -> list[str]:
        base = self._resolve(prefix)
        if not base.exists():
            return []
        return [
            str(f.relative_to(self.base_dir))
            for f in sorted(base.rglob(pattern))
            if f.is_file()
        ]


def open_storage(args: argparse.Namespace) -> Tuple[Any, Optional[Callable[[], None]]]:
    """(storage, safety) for the parsed common arguments."""
    if not re.fullmatch(r"[a-z0-9-]{1,20}", args.env):
        raise SystemExit(f"refused: bad --env {args.env!r}")
    if args.local:
        return RecursiveLocalStorage(args.local), None
    return aws_context(args.env, args.region)


def put_verified(storage: Any, key: str, doc: Dict[str, Any], scope: str) -> bool:
    """Write ``doc`` through the guarded writer and read it back: False when the schema guard
    refused it (it logs why), the write failed or the read-back differs."""
    try:
        storage.write_json(key, doc)  # mutates ``doc`` as the guard repairs it
        back = storage.read_json(key)
    except (
        Exception
    ) as exc:  # noqa: BLE001 - counted; the caller reports the record as left
        observe_warn_counted(
            scope,
            "write_failed",
            key=(type(exc).__name__,),
            note="a record could not be written or read back; check S3 write access, then re-run",
            record=key[:200],
            reason=type(exc).__name__,
        )
        return False
    if back != json.loads(json.dumps(doc)):
        observe_warn_counted(
            scope,
            "write_refused",
            key=(key.split("/")[1] if "/" in key else key,),
            note="the schema write guard refused this record (see its log line for the field); "
            "fix the record or the schema, then re-run",
            record=key[:200],
        )
        return False
    return True


def write_report(path: str, report: Dict[str, Any]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")

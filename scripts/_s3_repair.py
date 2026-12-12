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
* ``list_key_versions`` / ``version_at`` / ``plan_key`` / ``restore_version``: point-in-time recovery
  from S3 object versions, the base of ``restore_s3_versions.py`` and ``undo_merge.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.utils.observe import observe_warn_counted
from src.utils.url_hygiene import scrub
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
        wrote = storage.write_json(key, doc)  # mutates ``doc`` as the guard repairs it
        back = storage.read_json(key) if wrote is not False else None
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
    if back is None or back != json.loads(json.dumps(doc)):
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


# --- point-in-time recovery from S3 object versions ----------------------------------------------

# Data prefixes a restore may touch (old versions of the first five are kept forever; manifests/ 30
# days). Anything else (config, quarantine, tmp, the AV staging area) is refused.
RESTORE_PREFIXES = (
    "output/",
    "contentrepository/",
    "dedup/",
    "ocr-output/",
    "artifacts/",
    "manifests/",
)
COPY_LIMIT = 5 * 1024**3  # copy_object cannot copy a larger object in one call


def safe_text(value: object, limit: int = 200) -> str:
    """A key or id as one log-safe line (keys are untrusted text)."""
    return scrub(value)[:limit]


def parse_at(text: str, now: Optional[datetime] = None) -> datetime:
    """``text`` (ISO-8601; no zone means UTC) as an aware UTC time. SystemExit when it is not a
    time or lies in the future."""
    try:
        at = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise SystemExit(
            f"refused: --at {safe_text(text, 60)!r} is not ISO-8601"
        ) from exc
    at = (
        at.replace(tzinfo=timezone.utc)
        if at.tzinfo is None
        else at.astimezone(timezone.utc)
    )
    if at > (now or datetime.now(timezone.utc)):
        raise SystemExit(f"refused: --at {at.isoformat()} is in the future")
    return at


def check_restore_key(key: str) -> str:
    """``key`` (or a prefix) when it lies under an allowed data prefix, else SystemExit."""
    segments = key.split("/")
    if (
        not key.startswith(RESTORE_PREFIXES)
        or ".." in segments
        or "\\" in key
        or key != key.strip()
    ):
        raise SystemExit(
            f"refused: {safe_text(key, 80)!r} is not under one of {', '.join(RESTORE_PREFIXES)}"
        )
    return key


def list_key_versions(
    s3: Any, bucket: str, prefix: str, exact: bool = False
) -> Dict[str, List[Dict[str, Any]]]:
    """{key: versions newest first} under ``prefix`` (only the key itself when ``exact``), from the
    paginated ``list_object_versions``; a delete marker has ``delete_marker`` True."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    pages = s3.get_paginator("list_object_versions").paginate(
        Bucket=bucket, Prefix=prefix
    )
    for page in pages:
        for kind, flag in (("Versions", False), ("DeleteMarkers", True)):
            for v in page.get(kind, []):
                if exact and v["Key"] != prefix:
                    continue
                out.setdefault(v["Key"], []).append(
                    {
                        "version_id": v["VersionId"],
                        "last_modified": v["LastModified"],
                        "is_latest": bool(v.get("IsLatest")),
                        "delete_marker": flag,
                        "etag": v.get("ETag", ""),
                        "size": v.get("Size", 0),
                    }
                )
    for versions in out.values():  # newest first; the latest wins a same-time tie
        versions.sort(key=lambda v: (v["last_modified"], v["is_latest"]), reverse=True)
    return out


def version_at(
    versions: List[Dict[str, Any]], at: datetime
) -> Optional[Dict[str, Any]]:
    """The version current at ``at`` (the newest with LastModified <= at), or None when the key was
    absent then (no version yet, or a delete marker was current)."""
    for v in versions:
        if v["last_modified"] <= at:
            return None if v["delete_marker"] else v
    return None


def _same_version(current: Dict[str, Any], target: Dict[str, Any]) -> bool:
    """True when ``current`` is ``target`` (same version, or the same content by ETag)."""
    if current["version_id"] == target["version_id"]:
        return True
    return (
        not current["delete_marker"]
        and bool(current["etag"])
        and current["etag"] == target["etag"]
    )


def plan_key(
    versions: List[Dict[str, Any]], at: datetime, allow_delete: bool
) -> Dict[str, Any]:
    """What to do with one key to make it as it was at ``at``: action ``restore`` (copy the version
    back), ``delete`` (absent then, present now), ``skipped`` (that delete without
    ``allow_delete``) or ``unchanged``."""
    current = next((v for v in versions if v["is_latest"]), versions[0])
    target = version_at(versions, at)
    if target is None:
        if current["delete_marker"]:
            return {"action": "unchanged", "why": "absent then and now"}
        return {
            "action": "delete" if allow_delete else "skipped",
            "why": "absent at that time, present now"
            + ("" if allow_delete else " (pass --allow-delete)"),
        }
    if _same_version(current, target):
        return {"action": "unchanged", "why": "already the version of that time"}
    return {
        "action": "restore",
        "version_id": target["version_id"],
        "last_modified": target["last_modified"].isoformat(),
        "size": target["size"],
        "why": (
            "current is a delete marker"
            if current["delete_marker"]
            else "changed since"
        ),
    }


def read_version_json(s3: Any, bucket: str, key: str, version_id: str) -> Any:
    """The JSON body of one object version."""
    body = s3.get_object(Bucket=bucket, Key=key, VersionId=version_id)["Body"].read()
    return json.loads(body.decode("utf-8"))


def restore_version(
    s3: Any, bucket: str, key: str, version_id: str, size: int = 0
) -> None:
    """Make ``version_id`` the current version of ``key`` by COPYING it onto the key (the bad
    current version stays as an old version). Over 5 GB the managed multipart ``s3.copy`` is used.
    Raises on failure."""
    source = {"Bucket": bucket, "Key": key, "VersionId": version_id}
    if size > COPY_LIMIT:
        s3.copy(source, bucket, key)
    else:
        s3.copy_object(Bucket=bucket, Key=key, CopySource=source)

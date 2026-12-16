#!/usr/bin/env python3
"""Pin a copy of NOAA GHCN-Daily into our bucket (D25-N). Operator-run.

    AWS_PROFILE=wwii S3_BUCKET=dev-wwii-data-pipeline python3 scripts/pin_ghcnd.py            # dry run
    AWS_PROFILE=wwii S3_BUCKET=dev-wwii-data-pipeline python3 scripts/pin_ghcnd.py --apply    # copy

Copies, server side, from the public NOAA Open Data bucket ``noaa-ghcn-pds`` to
``reference/noaa-ghcnd/<version>/``: the by-year csv.gz files (default 1940-1945), the station and
inventory tables and the version string. It then writes ``MANIFEST.json`` and, last,
``reference/noaa-ghcnd/CURRENT.json`` ({version, years}), which Phase 3 reads. Until CURRENT.json
changes, Phase 3 keeps using the earlier pin. The pipeline roles cannot write this prefix.

Integrity model (trust on first use): the SHA-256 in ``MANIFEST.json`` is computed BY S3 during
the server-side copy, so it vouches that the bucket still holds what the copy produced, not that
NOAA's file was genuine: NOAA publishes no checksum we could compare it to. The source object's
ETag and size are read before and after each copy and the pin aborts if they change (a file NOAA
rewrote mid-copy). A version that is already pinned is never overwritten without ``--force``
(its ``MANIFEST.json`` is written with ``If-None-Match: *`` too).
"""

import argparse
import json
import getpass
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Tuple

# Repo root on sys.path so `src.*` imports work when run as `python3 scripts/<name>.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.enrichment.ghcnd import PIN_PREFIX, parse_version_text, year_key  # noqa: E402
from src.utils.aws_clients import data_bucket, get_s3, is_s3_not_found  # noqa: E402

SOURCE_BUCKET = "noaa-ghcn-pds"
TABLES = ("ghcnd-stations.txt", "ghcnd-inventory.txt", "ghcnd-version.txt")
DEFAULT_YEARS = "1940-1945"

logger = logging.getLogger("pin_ghcnd")


def parse_years(spec: str) -> List[int]:
    """``1939-1945`` or ``1943,1944``."""
    years: set = set()
    for part in spec.split(","):
        lo, _, hi = part.strip().partition("-")
        years.update(range(int(lo), int(hi or lo) + 1))
    if not years or min(years) < 1750 or max(years) > 2100:
        raise ValueError(f"unreasonable years: {spec}")
    return sorted(years)


def read_version(public_s3: Any) -> str:
    body = public_s3.get_object(Bucket=SOURCE_BUCKET, Key="ghcnd-version.txt")[
        "Body"
    ].read()
    return parse_version_text(body.decode("utf-8", "replace"))


def plan(version: str, years: List[int]) -> List[Tuple[str, str]]:
    """(source key, our key) for every object to copy."""
    items = [(f"csv.gz/by_year/{y}.csv.gz", year_key(version, y)) for y in years]
    items += [(t, f"{PIN_PREFIX}/{version}/{t}") for t in TABLES]
    return items


def identity() -> str:
    """Who pinned: the AWS caller ARN when STS answers, else the OS user.

    The ARN carries the account id; it is kept on purpose (operator audit needs it)."""
    try:
        import boto3

        return boto3.client("sts").get_caller_identity()["Arn"]
    except Exception:  # noqa: BLE001 - provenance only; the OS user is a fine fallback
        return getpass.getuser()


def current_years(s3: Any, bucket: str) -> List[int]:
    """Years of the active pin: [] only when there is no CURRENT.json (not found).

    Any other failure (AccessDenied, throttling, unparsable file) raises CurrentUnreadable, so
    the narrowing guard can never pass because the check itself failed."""
    try:
        body = s3.get_object(Bucket=bucket, Key=f"{PIN_PREFIX}/CURRENT.json")["Body"]
        return sorted(int(y) for y in json.loads(body.read())["years"])
    except Exception as exc:  # noqa: BLE001 - classified below
        if is_s3_not_found(exc):
            return []
        raise CurrentUnreadable(f"{type(exc).__name__}: {exc}") from exc


class CurrentUnreadable(Exception):
    """CURRENT.json exists but could not be read; the narrowing check cannot run."""


def narrowing(old: List[int], new: List[int]) -> List[int]:
    """Years the active pin has that the new pin would drop."""
    return sorted(set(old) - set(new))


class SourceChanged(Exception):
    """The NOAA source object changed (ETag / size) while it was being copied."""


def _signature(head: dict) -> Tuple[Any, Any]:
    return head.get("ETag"), head.get("ContentLength")


def _exists(s3: Any, bucket: str, key: str) -> bool:
    """True when ``key`` exists. Any failure other than not-found raises: the check must never
    pass because it could not run."""
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except Exception as exc:  # noqa: BLE001 - classified here
        if is_s3_not_found(exc):
            return False
        raise


def copy_one(
    s3: Any,
    bucket: str,
    src: str,
    dst: str,
    public_s3: Any = None,
    force: bool = True,
) -> dict:
    """Server-side copy with an S3-computed SHA-256; returns the manifest entry.

    ChecksumAlgorithm=SHA256 makes S3 compute and store the checksum during the copy, so no
    bytes are downloaded (the by-year files are large). For multipart copies it is a
    checksum-of-checksums ("<b64>-<parts>"), which is exactly what head_object returns later, so
    ghcnd can verify without a download. The ETag is recorded as well.

    Trust on first use: the checksum is S3's own over what it copied. ``public_s3`` (the NOAA
    bucket): the source's ETag and size are read before and after; a change raises
    ``SourceChanged`` (nothing is activated, CURRENT.json is written last).

    ``force=False`` copies only an ABSENT object: one already there (a concurrent pin of the same
    version) is kept and described, never overwritten (its size is still checked against the
    source)."""
    skip = not force and _exists(s3, bucket, dst)
    before = (
        _signature(public_s3.head_object(Bucket=SOURCE_BUCKET, Key=src))
        if public_s3
        else None
    )
    if skip:
        logger.info("  %s already exists: kept, not copied again", dst)
    else:
        s3.copy(
            {"Bucket": SOURCE_BUCKET, "Key": src},
            bucket,
            dst,
            ExtraArgs={"ChecksumAlgorithm": "SHA256"},
        )
    if public_s3:
        after = _signature(public_s3.head_object(Bucket=SOURCE_BUCKET, Key=src))
        if after != before:
            raise SourceChanged(
                f"s3://{SOURCE_BUCKET}/{src} changed during the copy "
                f"(ETag, bytes) {before} -> {after}"
            )
    head = s3.head_object(Bucket=bucket, Key=dst, ChecksumMode="ENABLED")
    if before and before[1] is not None and head["ContentLength"] != before[1]:
        raise SourceChanged(
            f"{dst}: {head['ContentLength']} bytes copied, the source has {before[1]}"
        )
    return {
        "key": dst,
        "bytes": head["ContentLength"],
        "source_bucket": SOURCE_BUCKET,
        "source_key": src,
        "source_etag": before[0] if before else None,
        "etag": head.get("ETag"),
        "checksum_sha256": head.get("ChecksumSHA256"),
    }


def already_pinned(s3: Any, bucket: str, version: str) -> bool:
    """True when ``<version>/MANIFEST.json`` exists (that version is pinned). Any failure other
    than not-found raises: the check must never pass because it could not run."""
    return _exists(s3, bucket, f"{PIN_PREFIX}/{version}/MANIFEST.json")


def put_manifest(s3: Any, bucket: str, version: str, body: bytes, force: bool) -> None:
    """Write MANIFEST.json; without ``--force`` only if it does not exist (``IfNoneMatch="*"``),
    on top of the ``already_pinned`` check made before the copy."""
    args: dict = {
        "Bucket": bucket,
        "Key": f"{PIN_PREFIX}/{version}/MANIFEST.json",
        "Body": body,
        "ContentType": "application/json",
    }
    if not force:
        args["IfNoneMatch"] = "*"
    s3.put_object(**args)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--years", default=DEFAULT_YEARS)
    ap.add_argument(
        "--force",
        action="store_true",
        help="allow a pin whose years do not include every year of CURRENT.json, and re-pin a "
        "version that is already pinned (overwrites its MANIFEST.json)",
    )
    ap.add_argument("--apply", action="store_true", help="copy (default is a dry run)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        return _run(args)
    except (
        Exception
    ) as e:  # noqa: BLE001 - operator tool: actionable message, non-zero exit
        logger.error(
            "GHCND pin FAILED (%s: %s). CURRENT.json is written last, so nothing was activated; "
            "check AWS credentials, S3_BUCKET and --years, then rerun.",
            type(e).__name__,
            e,
        )
        return 1


def _blocked_by_narrowing(
    s3: Any, bucket: str, years: List[int], args: argparse.Namespace
) -> bool:
    """Warn when the new pin drops years CURRENT.json has; True = refuse (apply without --force)."""
    try:
        old = current_years(s3, bucket)
    except CurrentUnreadable as exc:
        logger.error(
            "Cannot read %s/CURRENT.json (%s), so the narrowing check cannot run. Fix the "
            "bucket permissions or retry%s.",
            PIN_PREFIX,
            exc,
            "; --apply refused" if args.apply else "",
        )
        return bool(args.apply)
    dropped = narrowing(old, years)
    if not dropped:
        return False
    logger.warning(
        "--years %s would DROP pinned years %s that CURRENT.json has today; Phase 3 would "
        "lose them. Add them to --years%s.",
        args.years,
        dropped,
        "" if args.force else " (or pass --force to narrow on purpose)",
    )
    return bool(args.apply and not args.force)


def _run(args: argparse.Namespace) -> int:
    bucket = data_bucket()
    if not bucket:
        logger.error("S3_BUCKET is not set: export S3_BUCKET=<env bucket> and re-run")
        return 2
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config

    public_s3 = boto3.client(
        "s3", region_name="us-east-1", config=Config(signature_version=UNSIGNED)
    )
    s3 = get_s3()
    years = parse_years(args.years)
    version = read_version(public_s3)
    items = plan(version, years)
    if already_pinned(s3, bucket, version) and not args.force:
        logger.error(
            "GHCND %s is already pinned (%s/%s/MANIFEST.json exists): nothing is overwritten. "
            "Pin a newer version, or pass --force to re-pin this one on purpose.",
            version,
            PIN_PREFIX,
            version,
        )
        return 4
    logger.info("GHCND %s -> s3://%s/%s/%s/", version, bucket, PIN_PREFIX, version)
    for src, dst in items:
        logger.info("  %s %s -> %s", "copy" if args.apply else "would copy", src, dst)
    if _blocked_by_narrowing(s3, bucket, years, args):
        return 3
    if not args.apply:
        logger.info("Dry run. Rerun with --apply to copy.")
        return 0
    objects = [
        copy_one(s3, bucket, src, dst, public_s3, args.force) for src, dst in items
    ]
    if (
        read_version(public_s3) != version
    ):  # NOAA refreshed mid-copy: the label would be false
        logger.error(
            "GHCND version changed from %s during the copy; nothing was activated. "
            "Rerun --apply.",
            version,
        )
        return 1
    manifest = {
        "version": version,
        "years": years,
        "source_bucket": SOURCE_BUCKET,
        "pinned_at": datetime.now(timezone.utc).isoformat(),
        "pinned_by": identity(),
        "objects": objects,
    }
    put_manifest(
        s3, bucket, version, json.dumps(manifest, indent=2).encode(), args.force
    )
    s3.put_object(  # last: Phase 3 switches to this pin only once everything is in place
        Bucket=bucket,
        Key=f"{PIN_PREFIX}/CURRENT.json",
        Body=json.dumps({"version": version, "years": years}).encode(),
        ContentType="application/json",
    )
    logger.info(
        "Pinned GHCND %s (%d objects). Phase 3 uses it from now on.",
        version,
        len(items),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

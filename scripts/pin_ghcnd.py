#!/usr/bin/env python3
"""Pin a copy of NOAA GHCN-Daily into our bucket (D25-N). Operator-run.

    AWS_PROFILE=wwii S3_BUCKET=dev-wwii-data python3 scripts/pin_ghcnd.py            # dry run
    AWS_PROFILE=wwii S3_BUCKET=dev-wwii-data python3 scripts/pin_ghcnd.py --apply    # copy

Copies, server side, from the public NOAA Open Data bucket ``noaa-ghcn-pds`` to
``reference/noaa-ghcnd/<version>/``: the by-year csv.gz files (default 1940-1945), the station and
inventory tables and the version string. It then writes ``MANIFEST.json`` and, last,
``reference/noaa-ghcnd/CURRENT.json`` ({version, years}), which Phase 3 reads. Until CURRENT.json
changes, Phase 3 keeps using the earlier pin. The pipeline roles cannot write this prefix.
"""

import argparse
import json
import logging
import os
import sys
from typing import Any, List, Tuple

from pathlib import Path

# Repo root on sys.path so `src.*` imports work when run as `python3 scripts/<name>.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.enrichment.ghcnd import PIN_PREFIX, valid_version, year_key  # noqa: E402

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
    version = body.decode("utf-8", "replace").strip()
    if not valid_version(version):
        raise ValueError(f"unusable GHCND version string: {version!r}")
    return version


def plan(version: str, years: List[int]) -> List[Tuple[str, str]]:
    """(source key, our key) for every object to copy."""
    items = [(f"csv.gz/by_year/{y}.csv.gz", year_key(version, y)) for y in years]
    items += [(t, f"{PIN_PREFIX}/{version}/{t}") for t in TABLES]
    return items


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--years", default=DEFAULT_YEARS)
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


def _run(args: argparse.Namespace) -> int:
    bucket = os.environ.get("S3_BUCKET", "").strip()
    if not bucket:
        logger.error("S3_BUCKET is not set: export S3_BUCKET=<env bucket> and re-run")
        return 2
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config

    public_s3 = boto3.client(
        "s3", region_name="us-east-1", config=Config(signature_version=UNSIGNED)
    )
    s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    years = parse_years(args.years)
    version = read_version(public_s3)
    items = plan(version, years)
    logger.info("GHCND %s -> s3://%s/%s/%s/", version, bucket, PIN_PREFIX, version)
    for src, dst in items:
        logger.info("  %s %s -> %s", "copy" if args.apply else "would copy", src, dst)
    if not args.apply:
        logger.info("Dry run. Rerun with --apply to copy.")
        return 0
    for src, dst in items:
        s3.copy(
            {"Bucket": SOURCE_BUCKET, "Key": src}, bucket, dst
        )  # server side; multipart for the large files
    if (
        read_version(public_s3) != version
    ):  # NOAA refreshed mid-copy: the label would be false
        logger.error(
            "GHCND version changed from %s during the copy; nothing was activated. "
            "Rerun --apply.",
            version,
        )
        return 1
    sizes = {d: s3.head_object(Bucket=bucket, Key=d)["ContentLength"] for _, d in items}
    manifest = {
        "version": version,
        "years": years,
        "objects": [{"key": d, "bytes": n} for d, n in sizes.items()],
    }
    s3.put_object(
        Bucket=bucket,
        Key=f"{PIN_PREFIX}/{version}/MANIFEST.json",
        Body=json.dumps(manifest, indent=2).encode(),
        ContentType="application/json",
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

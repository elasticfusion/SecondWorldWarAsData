"""Which Lambdas the deploy updates from the shared code package, and proof that it did.

``scripts/update_lambdas.sh`` kept a hand-written list of functions; five were missing
(credit-check, clamp-pool, enumerate-pending, human-gate, price-refresh), so they ran the package
from the day CloudFormation created them. credit-check had no ``credit_check`` module, the
trigger's credit gate failed open, and a Phase 2 run launched under the credit floor
(2026-12-09). The list is now DISCOVERED: every ``<env>-wwii-*`` function except those
CloudFormation defines inline (``ZipFile``, handler ``index.*``), other runtimes and images. Each handler's module must be
in the package, and after the update each function's code hash must be the package's.

Usage:
    python scripts/lambda_targets.py list --env dev --region us-east-1
    python scripts/lambda_targets.py check-handlers --env dev --region us-east-1 --package DIR
    python scripts/lambda_targets.py verify --env dev --region us-east-1 --zip lambda-code.zip
Exit 0 on success; 1 with one line per problem (what is wrong and what to do).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import sys
from pathlib import Path
from typing import Dict, Iterable, List

# The package's top-level modules: a handler outside them (CloudFormation inline ZipFile code,
# ``index.*``) is not from the package. An allow-list, so a function another stack adds under the
# same prefix is never given this package by accident.
PACKAGE_HANDLER_PREFIXES = ("lambda_handlers.", "scripts.")


def packaged_targets(
    functions: Iterable[Dict[str, str]], env: str
) -> List[Dict[str, str]]:
    """The functions of this environment that run the shared package (a Python zip function
    whose handler is in the package), sorted by name. Container-image functions have no
    handler."""
    prefix = f"{env}-wwii-"
    return sorted(
        (
            f
            for f in functions
            if f.get("FunctionName", "").startswith(prefix)
            and f.get("PackageType", "Zip") == "Zip"
            and str(f.get("Runtime", "")).startswith("python")
            and str(f.get("Handler", "")).startswith(PACKAGE_HANDLER_PREFIXES)
        ),
        key=lambda f: f["FunctionName"],
    )


def handler_module_path(handler: str) -> Path:
    """``lambda_handlers.credit_check.handler`` -> ``lambda_handlers/credit_check.py``."""
    module = handler.rsplit(".", 1)[0]
    return Path(*module.split(".")).with_suffix(".py")


def missing_handlers(targets: Iterable[Dict[str, str]], package: Path) -> List[str]:
    """One problem line per function whose handler module is not in the package."""
    return [
        f"{f['FunctionName']}: handler {f['Handler']} needs {handler_module_path(f['Handler'])}, "
        "which is not in the Lambda package - add it to the copy step in "
        "scripts/update_lambdas.sh, then deploy"
        for f in targets
        if not (package / handler_module_path(f["Handler"])).is_file()
    ]


def package_sha256(zip_path: Path) -> str:
    """The code hash Lambda reports (``CodeSha256``: base64 of the zip's SHA-256)."""
    return base64.b64encode(hashlib.sha256(zip_path.read_bytes()).digest()).decode()


def stale_functions(targets: Iterable[Dict[str, str]], expected_sha: str) -> List[str]:
    """One problem line per function not running the package just uploaded."""
    return [
        f"{f['FunctionName']}: runs code {f.get('CodeSha256', '?')}, not the uploaded package "
        f"{expected_sha} - its update failed or did not finish; re-run scripts/update_lambdas.sh"
        for f in targets
        if f.get("CodeSha256") != expected_sha
    ]


def _functions(region: str) -> List[Dict[str, str]]:
    import boto3

    out: List[Dict[str, str]] = []
    for page in (
        boto3.client("lambda", region_name=region)
        .get_paginator("list_functions")
        .paginate()
    ):
        out.extend(page["Functions"])
    return out


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["list", "check-handlers", "verify"])
    ap.add_argument("--env", default="dev")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--package", type=Path)
    ap.add_argument("--zip", type=Path)
    args = ap.parse_args(argv)
    targets = packaged_targets(_functions(args.region), args.env)
    if not targets:
        print(
            f"no {args.env}-wwii-* Lambda found in {args.region}: check the account and region"
        )
        return 1
    if args.command == "list":
        print(" ".join(f["FunctionName"] for f in targets))
        return 0
    if args.command == "check-handlers":
        problems = missing_handlers(targets, args.package)
    else:
        problems = stale_functions(targets, package_sha256(args.zip))
    for p in problems:
        print(f"  ✗ {p}")
    if not problems:
        print(f"  ✓ {len(targets)} packaged Lambdas: {args.command} ok")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

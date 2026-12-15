#!/usr/bin/env python3
"""Decide the OpenSERP updater's pending proposal: go or no-go (owner 2026-12-14).

    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache python3 scripts/approve_openserp_engines.py --show
    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache python3 scripts/approve_openserp_engines.py --go
    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache python3 scripts/approve_openserp_engines.py --no-go

The proposal and its report are in the "OpenSERP go/no-go" alert (Slack + email) and in S3
(output/review/openserp_capabilities/<date>.md). --go makes its engine sets the ones every pipeline
search asks and, when it carries a new build, moves ECR dev-latest to it; --no-go keeps what runs now
(the same proposal is not alerted again). See src/utils/openserp_engines.py.
"""

import argparse
import getpass
import json
import logging
import sys
from pathlib import Path

# Repo root on sys.path so `src.*` imports work when run as `python3 scripts/<name>.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils import openserp_engines as oe  # noqa: E402


def _show(prop: dict) -> str:
    cand = json.loads(prop.get("candidate") or "{}")
    engines = oe.parse_engines(prop.get("engines"))
    return "\n".join(
        [
            f"status: {prop.get('status') or 'none'}  (fingerprint {prop.get('fingerprint', '-')})",
            f"recommendation: {prop.get('recommendation', '-')}",
            *(
                f"{k} engines: {', '.join(engines.get(k, [])) or 'none'}"
                for k in oe.KINDS
            ),
            "candidate: "
            + (
                f"{cand.get('version')} ({str(cand.get('digest', ''))[7:19]})"
                if cand
                else "none"
            ),
            f"report: {prop.get('report', '-')}",
        ]
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    pick = ap.add_mutually_exclusive_group(required=True)
    pick.add_argument("--go", action="store_true", help="use the proposal")
    pick.add_argument("--no-go", action="store_true", help="keep what runs now")
    pick.add_argument("--show", action="store_true", help="print the proposal only")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if args.show:
            print(_show(oe.read_proposal()))
            return 0
        done = oe.decide(args.go, who=getpass.getuser())
    except oe.DecisionError as e:
        print(f"ERROR: {e}. Nothing else changed.", file=sys.stderr)
        return 2
    except (
        Exception
    ) as e:  # noqa: BLE001 - operator tool: report, never a bare traceback
        print(
            f"ERROR: decision NOT recorded: {type(e).__name__}: {e}. Check AWS credentials, "
            "CACHE_TABLE=<env>-wwii-api-cache, dynamodb access to the table and (for a "
            "candidate) ecr:BatchGetImage / ecr:PutImage on wwii-openserp, then re-run.",
            file=sys.stderr,
        )
        return 1
    if not args.go:
        print(
            "No-go recorded: nothing changes; the same proposal is not alerted again."
        )
        return 0
    engines = done["engines"]
    print(
        "Go recorded. Pipeline searches now ask - "
        + "; ".join(
            f"{k}: {', '.join(engines.get(k, [])) or 'all enabled'}" for k in oe.KINDS
        )
        + f" (running tasks pick it up within {oe.REFRESH_S // 60} minutes)."
    )
    cand = done["candidate"]
    if cand:
        print(
            f"ECR dev-latest is now {cand.get('version')} ({cand.get('digest')}, source "
            f"https://github.com/elasticfusion/openserp/commit/{cand.get('head')}); the "
            "previous image is rollback-previous. The updater's next daily run restarts dev's OpenSERP when no "
            "Phase 3 task is running.\nThen record the source in the superproject unless the "
            f"gitlink already points there: git -C openserp fetch origin && git -C openserp "
            f"checkout {cand.get('head')} && git add openserp && commit (gate + reviews)."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

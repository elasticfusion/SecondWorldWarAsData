#!/usr/bin/env python3
"""Lift a site ban: take the site off the permanent denylist and mark it accepted, so it is never
banned automatically again (``src/utils/page_rejections.py``).

    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache python3 scripts/lift_site_ban.py example.org
    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache python3 scripts/lift_site_ban.py --show example.org
    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache python3 scripts/lift_site_ban.py --backfill-accepted

--backfill-accepted (once, after the ban was introduced 2026-12-15): marks accepted every site with
an OpenSERP find in the review queue (a page Grok accepted before accepted sites were recorded), so
none of them is banned automatically. One scan of the find events.

Pages rejected for an entity stay rejected for that entity; only the site-wide ban is lifted.
"""

import argparse
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

# Repo root on sys.path so `src.*` imports work when run as `python3 scripts/<name>.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils import page_rejections, url_registry  # noqa: E402


def use_dynamodb() -> bool:
    """Point this process at the DynamoDB cache table named by ``CACHE_TABLE`` (a private copy of
    config.yaml in AWS mode; the repo's config.yaml is not touched). False when it is not set:
    the script never falls back to the local cache, where a ban or a mark would reach nothing.
    """
    from src.utils import config as cfg
    from src.utils import search_cache

    table = os.environ.get("CACHE_TABLE", "").strip()
    if not table:
        print(
            "CACHE_TABLE is not set (e.g. dev-wwii-api-cache): nothing done",
            file=sys.stderr,
        )
        return False
    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "us-east-1"
    )
    private = Path(tempfile.mkdtemp(prefix="lift_site_ban-")) / "config.yaml"
    shutil.copy(cfg._CONFIG_PATH, private)  # noqa: SLF001 - this process only
    cfg.enable_aws_mode(region, cache_table=table, config_path=private)
    cfg._CONFIG_PATH = private  # noqa: SLF001
    search_cache._backend.clear()  # noqa: SLF001 - built again, now on DynamoDB
    print(f"cache table: {table} ({region})")
    return True


def backfill_accepted() -> int:
    """Mark accepted the site of every stored OpenSERP find. 0, or 1 when the scan had errors."""
    from src.enrichment.fetch_review import load_events
    from src.enrichment.openserp_enrichment import FIND_PROVIDER

    events, errors = load_events()
    sites = sorted(
        {
            url_registry.site_of(str(e.get("endpoint") or ""))
            for e in events
            if e.get("provider") == FIND_PROVIDER
        }
        - {""}
    )
    failed = [site for site in sites if not page_rejections.accept(site)]
    print(
        f"{len(sites) - len(failed)} sites marked accepted from {len(events)} find events"
    )
    if errors or failed:
        print(
            f"{errors} find records unreadable, {len(failed)} sites not marked: run it again "
            "(automatic bans stay off until it succeeds)",
            file=sys.stderr,
        )
        return 1
    if not page_rejections.mark_backfilled():
        print("the backfill mark was not written: run it again", file=sys.stderr)
        return 1
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("site", nargs="?", help="the site (host) or a URL on it")
    ap.add_argument("--show", action="store_true", help="print the site's state only")
    ap.add_argument(
        "--backfill-accepted",
        action="store_true",
        help="mark accepted every site with a stored OpenSERP find",
    )
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not use_dynamodb():
        return 2
    if args.backfill_accepted:
        return backfill_accepted()
    if not args.site:
        ap.error("a site is required")
    site = url_registry.site_of(args.site)
    if not site:
        print(f"not a site: {args.site!r}", file=sys.stderr)
        return 2
    try:
        banned = url_registry.is_domain_excluded(site)
    except url_registry.DenylistUnreadable:
        print("the denylist could not be read (DynamoDB): try again", file=sys.stderr)
        return 1
    print(f"{site}: banned={banned} accepted={page_rejections.is_accepted(site)}")
    if args.show:
        return 0
    # accepted first: a site lifted but not marked would be banned again by the next rejection
    if not page_rejections.accept(site):
        print(
            "the site was NOT marked accepted, so the ban is not lifted: try again",
            file=sys.stderr,
        )
        return 1
    if not url_registry.lift_domain_exclusion(site):
        print("the ban was NOT lifted (see the log line above)", file=sys.stderr)
        return 1
    print(f"{site}: ban lifted; marked accepted (never banned automatically again)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

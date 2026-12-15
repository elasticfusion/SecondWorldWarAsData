#!/usr/bin/env python3
"""YES / NO share of the link checks in each retrieved batch (owner 2026-12-14).

    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache python3 scripts/batch_verdicts.py
    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache python3 scripts/batch_verdicts.py --book USA-E-XChannel --days 3

    # a batch retrieved before the counting existed: fetch its results again (free) and count
    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache GROK_API_KEY=... python3 scripts/batch_verdicts.py --count <batch_id>

One line per batch whose answers were retrieved (counted by ``src/utils/verdict_tally`` when the
batch is retrieved), newest first, then the total. Read only; it scans every page of the cache
table (as the poller's job listing does), so run it now and then, not in a loop.
"""

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils.verdict_tally import percent, summary  # noqa: E402


def rows(table, book: str, days: float) -> list:
    """The job rows that carry verdict counts, of ``book`` (any when empty), submitted within
    ``days``, newest first."""
    from src.utils.ddb_scan import scan_prefix

    since = time.time() - days * 86400
    out = []
    for item in scan_prefix(
        table,
        "batch_job#",
        projection="batch_id, batch_name, book, #s, submitted_at, verdict_yes, verdict_no, "
        "verdict_unclear",
        names={"#s": "status"},
        extra_filter="attribute_exists(verdict_yes)",
    ):
        if book and item.get("book") != book:
            continue
        if float(item.get("submitted_at", 0) or 0) < since:
            continue
        out.append(item)
    return sorted(out, key=lambda i: -float(i.get("submitted_at", 0) or 0))


def report(items: list) -> str:
    lines = [f"{'submitted (UTC)':16}  {'YES':>14}  {'NO':>14}  {'unclear':>12}  batch"]
    total = {"yes": 0, "no": 0, "unclear": 0}
    for i in items:
        c = {k: int(i.get(f"verdict_{k}", 0) or 0) for k in total}
        n = sum(c.values())
        for k in total:
            total[k] += c[k]
        when = time.strftime(
            "%Y-%m-%d %H:%M", time.gmtime(float(i.get("submitted_at", 0)))
        )
        lines.append(
            f"{when:16}  {percent(c['yes'], n):>6} {c['yes']:>7}  {percent(c['no'], n):>6} "
            f"{c['no']:>7}  {percent(c['unclear'], n):>5} {c['unclear']:>6}  "
            f"{i.get('batch_name') or i.get('batch_id')}"
        )
    lines.append(f"Total ({len(items)} batches): {summary(total)}")
    return "\n".join(lines)


def _count(batch_ids: list) -> int:
    """Count each batch from its xAI results (free) and write the counts on its job row."""
    from src.utils.verdict_tally import count_batch, record

    key = os.environ.get("GROK_API_KEY", "")
    if not key:
        print(
            "ERROR: --count needs GROK_API_KEY to read the batch results (reading is free)",
            file=sys.stderr,
        )
        return 2
    failed = 0
    for batch_id in batch_ids:
        try:
            counts = count_batch(batch_id, key)
        except (
            Exception
        ) as e:  # noqa: BLE001 - operator tool: say it, go on with the next
            print(f"ERROR {batch_id}: {type(e).__name__}: {e}", file=sys.stderr)
            failed += 1
            continue
        record(batch_id, counts)
        print(f"{batch_id}: {summary(counts)}")
    return 1 if failed else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--book", default="", help="one book (default: every book)")
    ap.add_argument(
        "--days", type=float, default=7.0, help="batches submitted within (7)"
    )
    ap.add_argument(
        "--count",
        metavar="BATCH_ID",
        nargs="+",
        help="count these batches from xAI (free) and record them, then report",
    )
    args = ap.parse_args(argv)
    if not os.environ.get("CACHE_TABLE"):
        print(
            "ERROR: set CACHE_TABLE=<env>-wwii-api-cache (and AWS credentials)",
            file=sys.stderr,
        )
        return 2
    rc = _count(args.count) if args.count else 0  # 0 ok, 1 a batch failed, 2 no key
    if rc == 2:
        return 2
    try:
        from src.utils.aws_clients import get_dynamo_table

        items = rows(get_dynamo_table(os.environ["CACHE_TABLE"]), args.book, args.days)
    except (
        Exception
    ) as e:  # noqa: BLE001 - operator tool: report, never a bare traceback
        print(
            f"ERROR: {type(e).__name__}: {e}. Check AWS credentials and CACHE_TABLE.",
            file=sys.stderr,
        )
        return 1
    print(
        report(items)
        if items
        else "No retrieved batch with YES/NO counts in that window."
    )
    return rc


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Repoint every book's manifest from a merged-away entity file to its survivor (D26-3).

    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache \\
        python3 scripts/repoint_manifest.py people Smith_01ABC.json Smith_01XYZ.json

Only needed when a dedup run's own repoint failed (the alert `book_manifest.repoint_failed` names
the pairs). Safe to repeat: a manifest that no longer lists the old file is left as it is.
"""

import argparse
import logging
import sys

from src.utils.aws_clients import get_dynamo_table
from src.utils.book_manifest import MANIFESTED_ENTITY_TYPES, BookManifest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("entity", choices=MANIFESTED_ENTITY_TYPES)
    ap.add_argument("old", help="the merged-away entity file name")
    ap.add_argument("new", help="the surviving entity file name")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    manifest = BookManifest(dynamo_table=get_dynamo_table())
    changed = manifest.repoint(args.entity, {args.old: args.new})
    print(f"{changed} book manifest(s) now list {args.new} instead of {args.old}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

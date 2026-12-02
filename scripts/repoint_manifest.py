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

from pathlib import Path

# Repo root on sys.path so `src.*` imports work when run as `python3 scripts/<name>.py`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils.aws_clients import get_dynamo_table  # noqa: E402
from src.dedup.merge import member_file_name  # noqa: E402
from src.utils.book_manifest import MANIFESTED_ENTITY_TYPES, BookManifest  # noqa: E402


def is_entity_file_name(name: str) -> bool:
    """A plain entity file name (``.json``, spaces allowed as in ``Smith John_01ABC.json``): the
    repo's one rule for a record's file name (``merge.member_file_name``: no path, no ``..``).
    """
    return name.endswith(".json") and member_file_name({"filename": name}) == name


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("entity", choices=MANIFESTED_ENTITY_TYPES)
    ap.add_argument("old", help="the merged-away entity file name")
    ap.add_argument("new", help="the surviving entity file name")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    bad = [n for n in (args.old, args.new) if not is_entity_file_name(n)]
    if bad:
        print(
            f"ERROR: {bad} is not an entity file name (a plain file name ending .json, no "
            "'/', '\\' or '..'). Nothing changed. Pass the bare file names, e.g. 01ABC.json.",
            file=sys.stderr,
        )
        return 2
    try:
        changed = BookManifest(dynamo_table=get_dynamo_table()).repoint(
            args.entity, {args.old: args.new}
        )
    except (
        Exception
    ) as e:  # noqa: BLE001 - operator tool: report, never a bare traceback
        print(
            f"ERROR: repoint failed part-way: {type(e).__name__}: {e}. Re-running is safe (the "
            "survivor is added before the old name is removed). Check AWS credentials and the "
            "table, then re-run.",
            file=sys.stderr,
        )
        return 1
    print(f"{changed} book manifest(s) now list {args.new} instead of {args.old}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

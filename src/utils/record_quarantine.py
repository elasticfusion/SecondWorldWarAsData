"""Quarantine ONE stored record in place: the S3 object under ``output/`` is tagged
``quarantine=true`` (+ ``quarantine_reason``), never moved or deleted (a move would orphan the
cross-reference mentions it holds). The one owner of the tag, used by the S3 validation backstop
(a schema-invalid record that reached S3) and by the post-sync Phase 3 validation (a record that
failed it).

Rewriting the object (a sync re-upload) drops the tag; the post-sync validation runs over the
corpus at the end of every Phase 3 run, so a record that still fails is tagged again then. A
marker per quarantined record (``MARKER_PREFIX`` + its key) remembers which records are already
quarantined, so only NEW ones are alerted, and the marker of a record that now passes is removed.
"""

from __future__ import annotations

import re
from typing import Any, Set

TAG_KEY = "quarantine"
REASON_KEY = "quarantine_reason"
REASON_MAX = 256  # S3 tag values are at most 256 characters
MARKER_PREFIX = "needs-review/quarantined-records/"
# S3 tag values allow letters, digits, spaces and + - = . _ : / @ (anything else: InvalidTag)
_NOT_TAG_SAFE = re.compile(r"[^\w\s+\-=.:/@]", re.UNICODE)


def tag_value(text: Any) -> str:
    """``text`` made a valid S3 tag value (disallowed characters become spaces, capped)."""
    return " ".join(_NOT_TAG_SAFE.sub(" ", str(text)).split())[:REASON_MAX]


def quarantine(s3: Any, bucket: str, key: str, reason: str) -> None:
    """Tag ``key`` quarantined with ``reason`` (raises the S3 error: the caller alerts)."""
    s3.put_object_tagging(
        Bucket=bucket,
        Key=key,
        Tagging={
            "TagSet": [
                {"Key": TAG_KEY, "Value": "true"},
                {"Key": REASON_KEY, "Value": tag_value(reason)},
            ]
        },
    )


def is_quarantined(s3: Any, bucket: str, key: str) -> bool:
    """True when ``key`` carries ``quarantine=true``; False when it does not or cannot be read."""
    try:
        tags = s3.get_object_tagging(Bucket=bucket, Key=key).get("TagSet", [])
    except (
        Exception
    ):  # noqa: BLE001 - unreadable tags: validate it again (the safe side)
        return False
    return any(t.get("Key") == TAG_KEY and t.get("Value") == "true" for t in tags)


def known(s3: Any, bucket: str) -> Set[str]:
    """The record keys already quarantined (their markers). Raises the S3 error."""
    found: Set[str] = set()
    pages = s3.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=MARKER_PREFIX
    )
    for page in pages:
        found.update(
            str(o["Key"])[len(MARKER_PREFIX) :] for o in page.get("Contents", [])
        )
    return found


def remember(s3: Any, bucket: str, key: str, reason: str) -> None:
    """Record that ``key`` is quarantined (its marker). Raises the S3 error."""
    s3.put_object(
        Bucket=bucket,
        Key=MARKER_PREFIX + key,
        Body=tag_value(reason).encode("utf-8"),
    )


def forget(s3: Any, bucket: str, key: str) -> None:
    """``key`` passes again: drop its marker. Raises the S3 error."""
    s3.delete_object(Bucket=bucket, Key=MARKER_PREFIX + key)

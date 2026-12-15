"""Entity deduplication (merge, review).

``REVIEW_STATUS_KEY``: the S3 key of the human dedup review status. The Dedup Review UI marks it
complete; every Phase 1 launch (the trigger's ``_run_task``, the dispatcher's enumerate_pending)
resets it, so an earlier "Mark complete" cannot release books a new upload's Phase 2 holds. The
pipeline task role may not write it (a task that processes untrusted text must not be able to mark
the human review complete).
"""

from __future__ import annotations

import json
from typing import Any

REVIEW_STATUS_KEY = "dedup/review_status.json"


def reset_review_status(s3: Any, bucket: str, where: str, book: str = "") -> bool:
    """Reset the review status to not complete before a Phase 1 launch. True when written; a
    failure is alerted (with what to do) and False is returned: the caller still launches.
    """
    try:
        s3.put_object(
            Bucket=bucket,
            Key=REVIEW_STATUS_KEY,
            Body=json.dumps({"complete": False, "reviewed": {}}).encode(),
            ContentType="application/json",
        )
        return True
    except Exception as e:  # noqa: BLE001 - alerted; the launch goes ahead
        from src.utils.observe import observe_error

        observe_error(
            "dedup",
            "review_reset_failed",
            where=where,
            book=book,
            err=type(e).__name__,
            note=f"a Phase 1 launch could not reset {REVIEW_STATUS_KEY} to not complete, so an "
            "earlier Mark complete may still stand: write "
            '{"complete": false, "reviewed": {}} to it, and check this Lambda role\'s '
            "s3:PutObject on that key",
        )
        return False

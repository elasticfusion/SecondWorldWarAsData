"""Lambda handler for Phase 3 gate — blocks enrichment until dedup review is complete.

Sits between Phase 2 completion and Phase 3. When an entity file is created,
this handler checks if dedup review is done. If yes, forwards to Phase 3.
If no, the event is dropped. The "Mark complete" release is NOT handled here (D26): the trigger
Lambda resumes each book held for the review (queue cause ``dedup_review``) and launches Phase 3
per book; nothing runs over the whole corpus.
"""

import json
import logging
import os

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

from src.dedup import REVIEW_STATUS_KEY as STATUS_KEY  # noqa: E402


def handler(event, _context):
    """Check dedup gate and conditionally invoke Phase 3."""
    import os

    from src.utils.aws_clients import data_bucket
    from src.utils.config import get_aws_region, load_config
    from src.utils.storage import S3Storage

    config = load_config()
    bucket = data_bucket()
    region = get_aws_region(config)
    storage = S3Storage(bucket=bucket, region=region) if bucket else None

    # Check if dedup review is complete
    try:
        status = storage.read_json(STATUS_KEY)
        is_complete = status.get("complete", False)
    except Exception:
        # No status file = review not started yet, block Phase 3
        is_complete = False

    if not is_complete:
        logger.info("Dedup review not complete — Phase 3 blocked")
        return {"action": "blocked", "reason": "dedup review pending"}

    # Review is complete — forward all entity files to Phase 3
    logger.info("Dedup review complete — forwarding to Phase 3")

    aws = config.get("aws", {})
    if not aws.get("enabled"):
        return {"action": "passed", "reason": "dedup complete"}

    # In AWS mode, invoke Phase 3 for all pending entity files
    import boto3

    lambda_client = boto3.client("lambda", region_name=get_aws_region(config))
    phase3_function = os.getenv("PHASE3_FUNCTION_NAME", "")

    # Regular entity event — forward directly to Phase 3
    if phase3_function:
        lambda_client.invoke(
            FunctionName=phase3_function,
            InvocationType="Event",
            Payload=json.dumps(event),
        )
    return {"action": "forwarded"}

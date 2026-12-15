"""Lambda handler for Phase 2: Extract entities from parsed chapters.

Triggered by S3 event (via SNS) when *-parsed.json files appear in output/.
"""

import json
import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))


def handler(event, _context):
    """Process SNS → S3 event: extract entities from a parsed chapter."""
    from src.grok_client import GrokClient
    from src.utils.backends import create_cache_backend, create_storage
    from src.utils.config import load_config

    config = load_config()
    storage = create_storage(config, Path("."))
    cache = create_cache_backend(config, Path("cache/api"))

    # Get API key from Secrets Manager or env
    api_key = _get_api_key(config)
    grok_client = GrokClient(cache, api_key=api_key)

    # NOTE: Phase 2 does NOT use OpenSERP — it is Phase-3 only (Phase 2 is limited
    # to Grokipedia/Wikipedia + local-corpus work, so it never brings up NAT).

    records = _extract_s3_records(event)
    results = {"processed": 0, "failed": 0}

    for _bucket, key in records:
        if not key.endswith("-parsed.json"):
            continue
        try:
            logger.info("Extracting: %s", key)
            _extract_chapter(key, storage, grok_client, config)
            results["processed"] += 1
        except Exception as e:
            logger.error("Failed to extract %s: %s", key, e)
            results["failed"] += 1

    _notify_phase2_complete(results, config)
    return results


def _extract_s3_records(event: dict) -> list[tuple[str, str]]:
    """Extract (bucket, key) pairs from SNS → S3 event."""
    from lambda_handlers._handler_common import extract_s3_records

    return extract_s3_records(event)


def _get_api_key(config: dict) -> str:
    """Get Grok API key from Secrets Manager or environment."""
    from lambda_handlers._handler_common import get_api_key

    return get_api_key(config)


def _extract_chapter(key: str, storage, grok_client, config: dict) -> None:
    """Extract entities from a single parsed chapter."""
    from src.extraction.events import extract_events

    # Download parsed file to temp
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        data = storage.read_json(key)
        parsed_file = tmpdir / Path(key).name
        parsed_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        # Extract events
        book_name = key.split("/")[2]  # output/content/{BookName}/chapter*-parsed.json
        output_dir = tmpdir / "output" / "content" / book_name
        output_dir.mkdir(parents=True, exist_ok=True)

        result = extract_events(parsed_file, grok_client, output_dir)

        # Upload results to storage
        if result and result.exists():
            dest = f"output/content/{book_name}/{result.name}"
            storage.write_json(dest, json.loads(result.read_text(encoding="utf-8")))
            logger.info("Uploaded: %s", dest)


def _notify_phase2_complete(results: dict, config: dict) -> None:
    """Publish Phase 2 completion notification to SNS."""
    topic_arn = os.getenv("PHASE2_COMPLETE_TOPIC_ARN", "")
    if not topic_arn:
        return

    aws = config.get("aws", {})
    if not aws.get("enabled"):
        return

    import boto3

    from src.utils.config import get_aws_region

    sns = boto3.client("sns", region_name=get_aws_region(config))
    dedup_url = os.getenv("DEDUP_REVIEW_URL", "")

    message = (
        f"Phase 2 extraction complete.\n\n"
        f"Processed: {results['processed']}\n"
        f"Failed: {results['failed']}\n\n"
        f"Next step: Review duplicates before Phase 3 enrichment.\n"
        f"Dedup Review UI: {dedup_url}\n\n"
        f"Phase 3 is blocked until you complete the review."
    )

    sns.publish(
        TopicArn=topic_arn,
        Subject="WWII Pipeline: Phase 2 Complete — Review Duplicates",
        Message=message,
    )
    logger.info("Phase 2 completion notification sent")

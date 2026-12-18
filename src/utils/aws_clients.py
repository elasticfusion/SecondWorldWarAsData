"""Shared AWS handles and error checks: the single owner of region, cache-table name, DynamoDB
table handles, S3 clients/bucket, "AWS mode", S3 not-found and the paginated "any item" scan.

Region resolves through ``config.get_aws_region`` (``AWS_REGION`` -> ``AWS_DEFAULT_REGION`` ->
``aws.region`` of a given config -> ``us-east-1``); the cache-table name through
``cache_table_name``. Handles are NOT cached: tests monkeypatch ``boto3.resource``/``boto3.client``
and a cached handle would leak a fake from one test into the next (a cache needs a reset hook in
tests/conftest.py, which is not part of this change); a boto3 resource costs about 100 ms, once
per call site, not per item.
"""

from __future__ import annotations

import os
import logging
from typing import Any, Dict, Optional, Tuple

from src.utils.config import get_aws_region

logger = logging.getLogger(__name__)

__all__ = [
    "aws_mode",
    "cache_table_name",
    "cache_table_or_none",
    "data_bucket",
    "get_aws_region",
    "get_bounded_dynamo_table",
    "get_dynamo_table",
    "get_s3",
    "in_ecs",
    "in_lambda",
    "is_s3_not_found",
    "s3_and_bucket",
    "scan_any",
]

_S3_NOT_FOUND_CODES = ("NoSuchKey", "404", "NotFound")  # NoSuchBucket is a real failure


def cache_table_name(config: Optional[Dict[str, Any]] = None) -> str:
    """The shared API-cache DynamoDB table name: ``CACHE_TABLE`` env, else the config's
    ``aws.cache_table``, else ``{ENV_NAME|dev}-wwii-api-cache``. The one default."""
    env = os.getenv("CACHE_TABLE", "").strip()
    if env:
        return env
    named = ((config or {}).get("aws") or {}).get("cache_table")
    return str(named or f"{os.getenv('ENV_NAME', 'dev')}-wwii-api-cache")


def get_dynamo_table(
    name: Optional[str] = None,
    *,
    region: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    client_config: Any = None,
) -> Any:
    """Return a DynamoDB ``Table`` handle for ``name`` (default :func:`cache_table_name`) in
    ``region`` (default :func:`get_aws_region`). ``client_config`` is an optional botocore
    ``Config`` (batch_stats uses short timeouts and no retries). boto3 is imported lazily.
    """
    import boto3

    kwargs: Dict[str, Any] = {"region_name": region or get_aws_region(config)}
    if aws_mode(config):
        _log_region_once(kwargs["region_name"])
    if client_config is not None:
        kwargs["config"] = client_config
    ddb: Any = boto3.resource("dynamodb", **kwargs)  # untyped boto3
    return ddb.Table(name or cache_table_name(config))


# One DynamoDB call over in 5 s (connect 2 s + read 3 s, no retries): for a call on an alert path
# or in the SIGTERM window, where a slow table must not delay the message or use up the stop timeout
SHORT_DDB_CONFIG: Dict[str, Any] = {
    "connect_timeout": 2,
    "read_timeout": 3,
    "retries": {"max_attempts": 1},
}


def get_bounded_dynamo_table(
    name: Optional[str] = None, *, region: Optional[str] = None
) -> Any:
    """A DynamoDB ``Table`` handle whose calls are bounded by ``SHORT_DDB_CONFIG``."""
    from botocore.config import Config

    return get_dynamo_table(
        name, region=region, client_config=Config(**SHORT_DDB_CONFIG)
    )


def in_lambda() -> bool:
    """True inside an AWS Lambda (``AWS_LAMBDA_FUNCTION_NAME`` is set by the runtime)."""
    return bool(os.getenv("AWS_LAMBDA_FUNCTION_NAME"))


def in_ecs() -> bool:
    """True inside an ECS task (the agent sets ``ECS_CONTAINER_METADATA_URI_V4`` on Fargate,
    ``ECS_CONTAINER_METADATA_URI`` on older platform versions)."""
    return bool(
        os.getenv("ECS_CONTAINER_METADATA_URI_V4")
        or os.getenv("ECS_CONTAINER_METADATA_URI")
    )


def aws_mode(config: Optional[Dict[str, Any]] = None) -> bool:
    """The ONE "running against AWS" predicate: the config's ``aws.enabled`` is true, or this is
    a Lambda or an ECS task. ``CACHE_TABLE`` alone does NOT count: it only NAMES the table, so a
    developer shell that exports it (operator scripts do) keeps local runs off real DynamoDB.
    """
    return bool(
        ((config or {}).get("aws") or {}).get("enabled") or in_lambda() or in_ecs()
    )


def cache_table_or_none(config: Optional[Dict[str, Any]] = None) -> Optional[Any]:
    """The cache table handle in AWS mode (:func:`aws_mode`), else None (local run or test).
    ``config`` defaults to the loaded ``config.yaml``. In a Lambda with no ``CACHE_TABLE`` the
    default table name is one its role cannot reach, so return None (one warning) instead.
    """
    if config is None:
        from src.utils.config import load_config

        config = load_config()
    if not aws_mode(config):
        return None
    if in_lambda() and not os.getenv("CACHE_TABLE", "").strip():
        _warn_lambda_without_table()
        return None
    return get_dynamo_table(config=config)


_warned_no_table = [False]


def _warn_lambda_without_table() -> None:
    if _warned_no_table[0]:
        return
    _warned_no_table[0] = True
    from src.utils.observe import observe_warn

    observe_warn(
        "aws_clients",
        "lambda_without_cache_table",
        note="this Lambda has no CACHE_TABLE environment variable (and no DynamoDB permission), so "
        "the cache/provenance/registry calls are skipped. Add CACHE_TABLE and dynamodb statements "
        "to the function in cloudformation/compute.yaml if it needs the table",
        function=os.getenv("AWS_LAMBDA_FUNCTION_NAME", ""),
    )


_logged_region = [False]


def _log_region_once(region: str) -> None:
    """L4: an env region beats ``aws.region``; log the resolved one once per process."""
    if _logged_region[0]:
        return
    _logged_region[0] = True
    logger.info(
        "AWS region resolved to %s (AWS_REGION > AWS_DEFAULT_REGION > aws.region)",
        region,
    )


# Lambdas have 30-60 s timeouts: a small budget fails fast instead of retrying until timeout.
_S3_LAMBDA_BUDGET = (3, 5, 20)  # (max attempts, connect s, read s)
_S3_DEFAULT_BUDGET = (10, 10, 60)


def _s3_budget() -> Tuple[int, int, int]:
    return _S3_LAMBDA_BUDGET if in_lambda() else _S3_DEFAULT_BUDGET


def get_s3(*, region: Optional[str] = None) -> Any:
    """An S3 client in ``region`` (default :func:`get_aws_region`). ECS/local: adaptive retries
    (10 attempts, read 60 s). Inside a Lambda: 3 attempts, connect 5 s, read 20 s."""
    import boto3
    from botocore.config import Config

    attempts, connect, read = _s3_budget()
    resolved = region or get_aws_region()
    if aws_mode():
        _log_region_once(resolved)
    return boto3.client(
        "s3",
        region_name=resolved,
        config=Config(
            retries={"mode": "adaptive", "max_attempts": attempts},
            connect_timeout=connect,
            read_timeout=read,
        ),
    )


def data_bucket() -> str:
    """The data bucket name: ``S3_BUCKET`` env, whitespace stripped ('' when unset)."""
    return os.environ.get("S3_BUCKET", "").strip()


def s3_and_bucket() -> Tuple[Any, str]:
    """``(S3 client, bucket)``, or ``(None, '')`` when ``S3_BUCKET`` is unset."""
    bucket = data_bucket()
    if not bucket:
        return None, ""
    return get_s3(), bucket


def s3_error_code(e: BaseException) -> str:
    """The AWS error code of a botocore ``ClientError`` (``AccessDenied``, ``403``, ``NoSuchKey``,
    ...), or "" for anything else (a non-ClientError, a ``response`` of None): what an alert names so
    it says WHICH failure, not just "ClientError"."""
    response = getattr(e, "response", None)
    if not isinstance(response, dict):
        return ""
    error = response.get("Error")
    return str(error.get("Code", "") or "") if isinstance(error, dict) else ""


#: S3 codes of a failed condition (``If-Match`` / ``If-None-Match`` on a write, a copy source or a
#: delete: 412) or of a concurrent conditional write that won (409): "the object is not the one the
#: caller saw". The ONE list (shared_record_upload and av_scan both use it).
PRECONDITION_CODES = ("PreconditionFailed", "412", "ConditionalRequestConflict")


def is_s3_not_found(e: BaseException) -> bool:
    """True for an S3 "no such key" (``NoSuchKey``, ``404``, ``NotFound``): an expected
    absence. Any other error, including a non-ClientError or a ``response`` of None, is False.
    """
    if type(e).__name__ == "NoSuchKey":  # s3.exceptions.NoSuchKey or a test double
        return True
    return s3_error_code(e) in _S3_NOT_FOUND_CODES


def scan_any(table: Any, **kwargs: Any) -> bool:
    """True when a paginated ``table.scan(**kwargs)`` finds at least one item. Pass
    ``FilterExpression`` etc.; a filtered page can be empty while a later one is not."""
    params = dict(kwargs)
    while True:
        resp = table.scan(**params)
        if resp.get("Items"):
            return True
        last = resp.get("LastEvaluatedKey")
        if not last:
            return False
        params["ExclusiveStartKey"] = last

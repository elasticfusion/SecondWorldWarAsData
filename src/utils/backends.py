"""Factory functions for Storage and CacheBackend based on config."""

import os
from pathlib import Path

from src.utils.cache_backend import CacheBackend, DiskCacheBackend
from src.utils.storage import LocalStorage, Storage


def create_storage(config: dict, base_dir: Path) -> Storage:
    """Create Storage backend based on config.

    Returns S3Storage if aws.enabled is true, otherwise LocalStorage.
    """
    aws = config.get("aws", {})
    if aws.get("enabled"):
        from src.utils.storage import S3Storage

        return S3Storage(
            bucket=aws["s3_bucket"],
            prefix=aws.get("s3_prefix", ""),
            region=aws.get("region", "us-east-1"),
        )
    return LocalStorage(base_dir)


def create_cache_backend(config: dict, cache_dir: Path) -> CacheBackend:
    """Create CacheBackend based on config.

    DynamoCacheBackend when aws.enabled is true OR the ``CACHE_TABLE`` env var names the table (every
    Lambda that caches has it; the shipped config.yaml keeps aws.enabled false, and only the ECS
    wrapper turns it on), otherwise DiskCacheBackend (local runs only: diskcache is not in the Lambda
    package, owner 2026-11-26).
    """
    aws = config.get("aws", {})
    table = os.environ.get("CACHE_TABLE", "").strip()
    if aws.get("enabled") or table:
        from src.utils.aws_clients import cache_table_name
        from src.utils.cache_backend import DynamoCacheBackend

        return DynamoCacheBackend(
            # the ONE default name (it was "wwii-api-cache", a table that does not exist)
            table_name=table or aws.get("cache_table") or cache_table_name(),
            region=os.environ.get("AWS_REGION")
            or os.environ.get("AWS_DEFAULT_REGION")
            or aws.get("region"),
            ttl_days=aws.get("cache_ttl_days", 90),
        )
    return DiskCacheBackend(cache_dir)

"""Factory functions for Storage and CacheBackend based on config."""

from pathlib import Path

from src.utils.cache_backend import CacheBackend, DiskCacheBackend
from src.utils.storage import LocalStorage, Storage


def create_storage(config: dict, base_dir: Path) -> Storage:
    """Create Storage backend based on config.

    Returns S3Storage if aws.enabled is true, otherwise LocalStorage.
    """
    aws = config.get("aws", {})
    if aws.get("enabled"):
        from src.utils.config import get_aws_region
        from src.utils.storage import S3Storage

        return S3Storage(
            bucket=aws["s3_bucket"],
            prefix=aws.get("s3_prefix", ""),
            region=get_aws_region(config),
        )
    return LocalStorage(base_dir)


def create_cache_backend(config: dict, cache_dir: Path) -> CacheBackend:
    """Create CacheBackend based on config.

    DynamoCacheBackend in AWS mode (``aws_clients.aws_mode``: aws.enabled, the ``CACHE_TABLE`` env var, or a
    Lambda; every Lambda that caches has it; the shipped config.yaml keeps aws.enabled false, and only the ECS
    wrapper turns it on), otherwise DiskCacheBackend (local runs only: diskcache is not in the Lambda
    package, owner 2026-11-26).
    """
    aws = config.get("aws", {})
    from src.utils.aws_clients import aws_mode, cache_table_name, get_aws_region

    if aws_mode(config):
        from src.utils.cache_backend import DynamoCacheBackend

        return DynamoCacheBackend(
            table_name=cache_table_name(config),
            region=get_aws_region(config),
            ttl_days=aws.get("cache_ttl_days", 90),
        )
    return DiskCacheBackend(cache_dir)

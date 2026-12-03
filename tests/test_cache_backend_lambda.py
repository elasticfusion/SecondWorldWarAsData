"""diskcache is not in the Lambda package (owner 2026-11-26): every Lambda cache is DynamoDB.

The shipped config.yaml keeps aws.enabled false (only the ECS wrapper turns it on), so the cache
choice for a Lambda rests on AWS_LAMBDA_FUNCTION_NAME (CACHE_TABLE names the table). Before, the URL-review Lambda built a disk
cache on Lambda's read-only file system and silently lost its Grok client.
"""

from pathlib import Path

import pytest

from src.utils import backends


def _no_diskcache(monkeypatch):
    import builtins

    real = builtins.__import__

    def imp(name, *a, **k):
        if name == "diskcache":
            raise ImportError("not in the Lambda package")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", imp)


def test_the_lambda_package_has_no_diskcache():
    names = [
        line.split("=")[0].split(">")[0].strip().lower()
        for line in Path("requirements-lambda.txt").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert "diskcache" not in names


def test_a_lambda_with_cache_table_gets_dynamodb_even_with_aws_disabled(monkeypatch):
    from src.utils.cache_backend import DynamoCacheBackend

    _no_diskcache(monkeypatch)
    monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
    cache = backends.create_cache_backend(
        {"aws": {"enabled": False}}, Path("cache/api")
    )
    assert isinstance(cache, DynamoCacheBackend)
    assert cache.table_name == "dev-wwii-api-cache"


def test_book_metadata_uses_the_same_rule(monkeypatch):
    from src.ingestion import book_metadata
    from src.utils.cache_backend import DynamoCacheBackend

    _no_diskcache(monkeypatch)
    monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
    assert isinstance(book_metadata._cache(), DynamoCacheBackend)


def test_without_diskcache_a_local_cache_says_what_to_set(monkeypatch, tmp_path):
    from src.utils.cache_backend import DiskCacheBackend

    _no_diskcache(monkeypatch)
    with pytest.raises(RuntimeError, match="set CACHE_TABLE"):
        DiskCacheBackend(tmp_path)


def test_the_url_review_lambda_says_when_it_has_no_grok_client(monkeypatch, caplog):
    import lambda_handlers.urlreview_ui_handler as ui

    def boom(*a, **k):
        raise RuntimeError("x")

    seen = []
    monkeypatch.setenv(
        "GROK_API_KEY", "k"
    )  # a key is configured but the client cannot start
    monkeypatch.setattr(backends, "create_cache_backend", boom)
    monkeypatch.setattr(ui, "observe_warn_counted", lambda *a, **k: seen.append(a))
    assert ui._grok_client() is None
    assert seen and seen[0][1] == "grok_unavailable"


def test_a_grok_client_built_from_a_path_in_a_lambda_uses_dynamodb(monkeypatch):
    """The OCR merge Lambda's translation builds GrokClient(<path>): it used to get a disk cache
    (the Path branch checked aws.enabled only)."""
    from src import grok_client
    from src.utils.cache_backend import DynamoCacheBackend

    _no_diskcache(monkeypatch)
    monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
    monkeypatch.setattr(
        "src.utils.config.load_config", lambda *a, **k: {"aws": {"enabled": False}}
    )
    monkeypatch.setattr(
        DynamoCacheBackend,
        "preload",
        lambda self: pytest.fail("whole-table scan in a Lambda"),
    )
    g = grok_client.GrokClient(Path("cache/api"), api_key="x")
    assert isinstance(g._cache_backend, DynamoCacheBackend)

"""openserp worker + enqueue script use the shared get_aws_region rule."""

from unittest.mock import MagicMock, patch

import pytest

from src.utils.config import get_aws_region

CFG = {"aws": {"region": "eu-west-2"}, "openserp": {}}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)


def _enqueue_region():
    import phase3_enqueue_openserp as mod

    with (
        patch("boto3.client") as bc,
        patch("src.utils.aws_clients.get_dynamo_table", return_value=MagicMock()),
    ):
        mod._clients(CFG)
    return bc.call_args.kwargs["region_name"]


def _worker_region(monkeypatch):
    import openserp_worker as mod

    monkeypatch.setenv("OPENSERP_WORK_QUEUE_URL", "http://q")
    monkeypatch.setenv("CACHE_TABLE", "t")
    with (
        patch("src.utils.config.load_config", return_value=CFG),
        patch("src.utils.config.enable_aws_mode") as em,
        patch("boto3.client") as bc,
        patch.object(mod, "run_worker", return_value=0),
        patch("src.enrichment.openserp_enrichment.get_metrics", return_value={}),
    ):
        assert mod.main() == 0
    assert em.call_args.args[0] == bc.call_args.kwargs["region_name"]
    return bc.call_args.kwargs["region_name"]


def test_env_region_wins_in_both(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    assert get_aws_region(CFG) == "ap-south-1"
    assert _enqueue_region() == "ap-south-1"
    assert _worker_region(monkeypatch) == "ap-south-1"


def test_config_region_when_no_env(monkeypatch):
    assert _enqueue_region() == get_aws_region(CFG) == "eu-west-2"
    assert _worker_region(monkeypatch) == "eu-west-2"

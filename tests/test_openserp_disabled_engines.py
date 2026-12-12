"""Bing, Yandex and Baidu stay out of OpenSERP in BOTH task definitions (owner decision 2026-12-12).

From the ECS NAT Bing answers only a query's first word, Yandex always CAPTCHAs and Baidu
answers mostly untranslated Chinese pages, so none of them may feed /mega. The standalone service and the worker's sidecar browser must agree, or
one path would quietly keep querying the broken engines.
"""

import pytest

from tests.test_spot_ladder import _compute

DISABLED = {
    "OPENSERP_BING_DISABLED": "true",
    "OPENSERP_YANDEX_DISABLED": "true",
    "OPENSERP_BAIDU_DISABLED": "true",
}


def _openserp_env(task_def: str) -> dict:
    containers = _compute()[task_def]["Properties"]["ContainerDefinitions"]
    (box,) = [c for c in containers if c["Name"] == "openserp"]
    return {e["Name"]: e["Value"] for e in box.get("Environment", [])}


@pytest.mark.parametrize("task_def", ["OpenSerpTaskDef", "OpenSerpWorkerTaskDef"])
def test_bing_yandex_and_baidu_are_disabled(task_def):
    env = _openserp_env(task_def)
    assert {k: env.get(k) for k in DISABLED} == DISABLED


def test_both_openserp_containers_disable_the_same_engines():
    def disabled(task_def):
        return {
            k
            for k, v in _openserp_env(task_def).items()
            if k.endswith("_DISABLED") and v == "true"
        }

    assert disabled("OpenSerpTaskDef") == disabled("OpenSerpWorkerTaskDef")

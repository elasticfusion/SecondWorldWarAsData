"""Yandex and Baidu stay out of OpenSERP in BOTH task definitions (owner decision 2026-12-12);
Bing is back (owner 2026-12-13, after the updater's NAT probe found it on topic again). Google and
DuckDuckGo are blacklisted for good (owner 2026-12-15): both answer AWS addresses with a CAPTCHA.

Yandex always CAPTCHAs and Baidu answers mostly untranslated Chinese pages, so neither may feed
/mega. The standalone service and the worker's sidecar browser must agree, or
one path would quietly keep querying the broken engines.
"""

import pytest

from tests.test_spot_ladder import _compute

DISABLED = {
    "OPENSERP_YANDEX_DISABLED": "true",
    "OPENSERP_BAIDU_DISABLED": "true",
    "OPENSERP_GOOGLE_DISABLED": "true",
    "OPENSERP_DUCKDUCKGO_DISABLED": "true",
}


def _openserp_env(task_def: str) -> dict:
    containers = _compute()[task_def]["Properties"]["ContainerDefinitions"]
    (box,) = [c for c in containers if c["Name"] == "openserp"]
    return {e["Name"]: e["Value"] for e in box.get("Environment", [])}


@pytest.mark.parametrize("task_def", ["OpenSerpTaskDef", "OpenSerpWorkerTaskDef"])
def test_captcha_and_off_topic_engines_are_disabled_and_bing_is_back(task_def):
    env = _openserp_env(task_def)
    assert {k: env.get(k) for k in DISABLED} == DISABLED
    assert "OPENSERP_BING_DISABLED" not in env
    assert "OPENSERP_ECOSIA_DISABLED" not in env  # Bing and Ecosia are what is left


def test_both_openserp_containers_disable_the_same_engines():
    def disabled(task_def):
        return {
            k
            for k, v in _openserp_env(task_def).items()
            if k.endswith("_DISABLED") and v == "true"
        }

    assert disabled("OpenSerpTaskDef") == disabled("OpenSerpWorkerTaskDef")


def test_the_updater_never_proposes_an_engine_the_services_disable():
    """The daily updater probes in its own sandbox, without these settings: its DISABLED_ENGINES
    must name the same engines, or it would propose one the services never start."""
    from scripts.openserp_updater import update as up

    env = _openserp_env("OpenSerpWorkerTaskDef")
    disabled = {
        k[len("OPENSERP_") : -len("_DISABLED")].lower()
        for k, v in env.items()
        if k.startswith("OPENSERP_") and k.endswith("_DISABLED") and v == "true"
    }
    assert set(up.DISABLED_ENGINES) == disabled

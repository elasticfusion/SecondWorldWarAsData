"""D25: the NOAA key comes from Secrets Manager on AWS and from .env (the environment) locally."""

import os
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import config as cfg  # noqa: E402


def test_the_env_var_becomes_the_config_token_beside_the_nara_key(monkeypatch):
    monkeypatch.setenv("NOAA_API_KEY", "noaa-k")
    monkeypatch.setenv("NARA_API_KEY", "nara-k")
    c = {}
    cfg._apply_env_overrides(c)
    assert c == {"api": {"noaa_api_token": "noaa-k", "nara_api_key": "nara-k"}}
    monkeypatch.delenv("NOAA_API_KEY")
    c = {"api": {"noaa_api_token": "from-yaml"}}
    cfg._apply_env_overrides(c)
    assert c["api"]["noaa_api_token"] == "from-yaml"  # no env: the file's value stays


class _SM:
    def __init__(self, secrets):
        self.secrets, self.asked = secrets, []

    def get_secret_value(self, SecretId):
        self.asked.append(SecretId)
        if SecretId not in self.secrets:
            raise KeyError(SecretId)
        return {"SecretString": self.secrets[SecretId] + "\n"}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    # _load_secrets writes os.environ: restore it whatever a test does
    with mock.patch.dict(os.environ):
        for k in ("GROK_API_KEY", "NARA_API_KEY", "NOAA_API_KEY", "SAFE_BROWSING_API_KEY",
                  "NOAA_SECRET_ID", "SECRETS_ID"):  # fmt: skip
            os.environ.pop(k, None)
        os.environ["ENV_NAME"] = "dev"
        monkeypatch.setattr(ee, "_uses_grok", lambda script: False)
        yield


def test_the_key_is_read_from_its_own_secret_and_stripped(monkeypatch):
    sm = _SM({"dev-wwii-pipeline/noaa-api-key": "abc123"})
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: sm)
    ee._load_secrets()
    assert os.environ["NOAA_API_KEY"] == "abc123"
    assert "dev-wwii-pipeline/nara-api-key" in sm.asked  # the others are still tried


def test_a_key_already_in_the_environment_is_not_fetched(monkeypatch):
    monkeypatch.setenv("NOAA_API_KEY", "local")
    sm = _SM({})
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: sm)
    ee._load_secrets()
    assert "dev-wwii-pipeline/noaa-api-key" not in sm.asked
    assert os.environ["NOAA_API_KEY"] == "local"


def test_the_secret_id_can_be_overridden(monkeypatch):
    monkeypatch.setenv("NOAA_SECRET_ID", "other/noaa")
    sm = _SM({"other/noaa": "k2"})
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: sm)
    ee._load_secrets()
    assert os.environ["NOAA_API_KEY"] == "k2"


def test_a_missing_noaa_secret_warns_in_phase3_only_and_never_stops_the_run(
    monkeypatch,
):
    sm = _SM({})
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: sm)
    with (
        mock.patch.object(ee, "observe_warn") as warn,
        mock.patch.object(ee, "observe_error"),
    ):
        monkeypatch.setattr(ee, "_current_phase_script", "phase3_enrich_data.py")
        ee._load_secrets()
        assert warn.call_args.args[:2] == ("noaa", "key_unavailable")
        note = warn.call_args.kwargs["note"]
        assert "dev-wwii-pipeline/noaa-api-key" in note and "GetSecretValue" in note
        warn.reset_mock()
        monkeypatch.setattr(ee, "_current_phase_script", "phase2_extract.py")
        ee._load_secrets()
        warn.assert_not_called()
    assert "NOAA_API_KEY" not in os.environ


def test_the_nara_miss_still_alerts_in_phase3(monkeypatch):
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: _SM({}))
    monkeypatch.setattr(ee, "_current_phase_script", "phase3_enrich_data.py")
    with (
        mock.patch.object(ee, "observe_error") as err,
        mock.patch.object(ee, "observe_warn"),
    ):
        ee._load_secrets()
    assert err.call_args.args[:2] == ("nara", "key_unavailable")


def test_one_secrets_client_serves_every_key(monkeypatch):
    made = []
    sm = _SM({})

    def client(*a, **k):
        made.append(1)
        return sm

    monkeypatch.setattr(ee.boto3, "client", client)
    with mock.patch.object(ee, "observe_error"), mock.patch.object(ee, "observe_warn"):
        ee._load_secrets()
    assert len(made) == 1
    assert {"dev-wwii-pipeline/nara-api-key", "dev-wwii-pipeline/safe-browsing-api-key",
            "dev-wwii-pipeline/noaa-api-key"} <= set(sm.asked)  # fmt: skip


def test_a_missing_safe_browsing_key_is_only_logged(monkeypatch, caplog):
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: _SM({}))
    monkeypatch.setattr(ee, "_current_phase_script", "phase3_enrich_data.py")
    with (
        mock.patch.object(ee, "observe_error"),
        mock.patch.object(ee, "observe_warn") as warn,
    ):
        ee._load_secrets()
    assert "Safe Browsing API key not loaded" in caplog.text
    assert all(c.args[0] != "safe_browsing" for c in warn.call_args_list)


def test_the_nara_miss_outside_phase3_is_a_plain_warning(monkeypatch, caplog):
    monkeypatch.setattr(ee.boto3, "client", lambda *a, **k: _SM({}))
    monkeypatch.setattr(ee, "_current_phase_script", "phase2_extract.py")
    with mock.patch.object(ee, "observe_error") as err:
        ee._load_secrets()
    err.assert_not_called()
    assert "NARA API key not loaded" in caplog.text

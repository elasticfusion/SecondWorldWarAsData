"""DRY P2.6 guard: the phase Lambda handlers share lambda_handlers._handler_common for the SNS->S3
record extraction (phase1/2/3) and the Grok API-key fetch (phase2/3)."""

from lambda_handlers._handler_common import extract_s3_records, get_api_key


def test_extract_s3_records_unwraps_sns():
    event = {
        "Records": [
            {
                "Sns": {
                    "Message": '{"Records":[{"s3":{"bucket":{"name":"b"},"object":{"key":"k.json"}}}]}'
                }
            }
        ]
    }
    assert extract_s3_records(event) == [("b", "k.json")]


def test_extract_s3_records_empty():
    assert extract_s3_records({}) == []


def test_get_api_key_env_fallback(monkeypatch):
    monkeypatch.setenv("GROK_API_KEY", "env-key")
    assert get_api_key({"aws": {}}) == "env-key"  # no secrets_id -> env

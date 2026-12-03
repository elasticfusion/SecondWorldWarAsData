"""fetch_review._load_events in DynamoDB mode (the Lambda environment)."""

import json
import src.enrichment.fetch_review as FR
from src.utils import fetch_provenance as fp


class _Table:
    def __init__(self, items):
        self._items = items

    def scan(self, **kwargs):
        return {"Items": self._items}


def test_load_events_dynamo_filters_textual_pending(monkeypatch):
    rec_pending = {
        "fetch_event_id": "e1",
        "kind": fp.TEXTUAL,
        "review_status": fp.PENDING,
        "provider": "wayback",
        "endpoint": "http://x",
    }
    rec_struct = {"fetch_event_id": "e2", "kind": "structured", "review_status": None}
    items = [
        {"cache_key": fp._KEY_PREFIX + "e1", "response": json.dumps(rec_pending)},
        {"cache_key": fp._KEY_PREFIX + "e2", "response": json.dumps(rec_struct)},
    ]
    monkeypatch.setattr(fp, "_table", lambda: _Table(items))
    pend = FR.list_pending()
    assert [p["fetch_event_id"] for p in pend] == ["e1"]  # only TEXTUAL+pending


def test_load_events_local_when_no_table(monkeypatch, tmp_path):
    monkeypatch.setattr(fp, "_table", lambda: None)
    d = tmp_path / "ev"
    d.mkdir()
    (d / "wayback.jsonl").write_text(
        json.dumps(
            {"fetch_event_id": "e3", "kind": fp.TEXTUAL, "review_status": fp.PENDING}
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(fp, "_LOCAL_DIR", d)
    assert [p["fetch_event_id"] for p in FR.list_pending()] == ["e3"]


def test_resolve_table_follows_the_one_aws_mode_rule(monkeypatch):
    """The review Lambda (CACHE_TABLE set, config.aws.enabled false) and ECS resolve the table
    through fetch_provenance._table (aws_clients.cache_table_or_none); a Lambda with no
    CACHE_TABLE still gets the default table."""
    import src.enrichment.fetch_review as FR2
    from unittest import mock

    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "dev-wwii-urlreview-ui")
    monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    with mock.patch("boto3.resource") as res:
        handle = FR2._resolve_table(fp)
    assert handle is res.return_value.Table.return_value
    res.assert_called_once_with("dynamodb", region_name="us-east-1")
    res.return_value.Table.assert_called_once_with("dev-wwii-api-cache")


def test_resolve_table_is_none_when_the_lookup_fails(monkeypatch):
    import src.enrichment.fetch_review as FR2

    monkeypatch.setattr(
        fp, "_table", lambda: (_ for _ in ()).throw(RuntimeError("no table"))
    )
    assert FR2._resolve_table(fp) is None


def test_resolve_table_falls_back_to_config(monkeypatch):
    """No CACHE_TABLE env -> fall back to the config-driven fp._table()."""
    import src.enrichment.fetch_review as FR2

    monkeypatch.delenv("CACHE_TABLE", raising=False)
    monkeypatch.setattr(fp, "_table", lambda: "CONFIG_HANDLE")
    assert FR2._resolve_table(fp) == "CONFIG_HANDLE"

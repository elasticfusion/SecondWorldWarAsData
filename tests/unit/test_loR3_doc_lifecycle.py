"""R3: set_status return is used by the ecs callers; done re-run is a non-alerting no-op; upsert
protects running / in-flight docs; _seed_docs uses the BOOK_NAME slug and alerts a done re-seed.
"""

import os
from unittest import mock

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from src.ingestion import doc_lifecycle as dl  # noqa: E402


@pytest.fixture
def table(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        t = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        with mock.patch.object(dl, "_table", return_value=t):
            yield t


def test_done_rerun_is_info_noop_not_error(table):
    dl.upsert("d", status="done", book="b")
    with (
        mock.patch.object(dl, "observe_error") as err,
        mock.patch.object(dl, "observe_info") as info,
    ):
        assert dl.set_status("d", "parsed", next_phase="phase2") is False
    assert not err.called
    assert info.call_args.args[:2] == ("doc_lifecycle", "rerun_of_done_doc")
    assert info.call_args.kwargs["note"]
    assert dl.get("d")["status"] == "done"


def test_unknown_doc_still_errors(table):
    with mock.patch.object(dl, "observe_error") as err:
        assert dl.set_status("ghost", "parsed") is False
    assert err.call_args.args[:2] == ("doc_lifecycle", "set_status_refused")


@pytest.mark.parametrize(
    "state",
    [
        "running",
        "expanding",
        "ocr",
        "parsed",
        "extracted",
        "deduped",
        "enriched",
        "done",
    ],
)
def test_upsert_refuses_running_inflight_and_done(table, state):
    dl.upsert("d", status=state, book="b")
    assert dl.upsert("d", status="held_unprocessed", book="x") is False
    assert dl.get("d")["status"] == state and dl.get("d")["book"] == "b"


@pytest.mark.parametrize(
    "state", ["held_unprocessed", "routed", "failed", "needs-review"]
)
def test_upsert_resets_idle_or_offramped_docs(table, state):
    dl.upsert("d", status=state)
    assert dl.upsert("d", status="held_unprocessed", next_phase="phase2") is True
    assert dl.get("d")["next_phase"] == "phase2"


# --- ecs callers ------------------------------------------------------------------------------


def _ecs(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")  # read at ecs_entrypoint import
    import ecs_entrypoint

    return ecs_entrypoint


@pytest.mark.parametrize("ok,word", [(True, "->"), (False, "NOT")])
def test_advance_uses_the_set_status_return(monkeypatch, caplog, ok, word):
    monkeypatch.setenv("MULTI_DOC_ENABLED", "true")
    monkeypatch.setenv("BOOK_NAME", "Bk")
    ecs = _ecs(monkeypatch)
    with mock.patch.object(dl, "set_status", return_value=ok) as ss:
        with caplog.at_level("INFO"):
            ecs._advance_doc_lifecycle("1")
    ss.assert_called_once_with("Bk", "parsed", next_phase="phase2")
    msgs = [r.getMessage() for r in caplog.records if "doc lifecycle" in r.getMessage()]
    assert msgs and word in msgs[-1]


def test_offramp_uses_the_return_and_alerts_on_exception(monkeypatch, caplog):
    monkeypatch.setenv("MULTI_DOC_ENABLED", "true")
    monkeypatch.setenv("BOOK_NAME", "Bk")
    ecs = _ecs(monkeypatch)
    with mock.patch.object(dl, "set_status", return_value=False):
        with caplog.at_level("INFO"):
            ecs._offramp_doc_needs_review("why")
    assert any("NOT off-ramped" in r.getMessage() for r in caplog.records)
    with (
        mock.patch.object(dl, "set_status", side_effect=RuntimeError("x")),
        mock.patch.object(ecs, "observe_error") as err,
    ):
        ecs._offramp_doc_needs_review("why")
        ecs._advance_doc_lifecycle("2")
    assert [c.args[1] for c in err.call_args_list] == [
        "offramp_failed",
        "advance_failed",
    ]
    assert all(c.kwargs["note"] for c in err.call_args_list)


# --- trigger _seed_docs -----------------------------------------------------------------------


def _trigger():
    from lambda_handlers import trigger_handler

    return trigger_handler


def test_seed_docs_uses_content_slug_not_first_segment():
    th = _trigger()
    with mock.patch.object(dl, "upsert", return_value=True) as up:
        th._seed_docs(
            [
                "contentrepository/Bk/chapter1/a.json",
                "contentrepository/_system/Other/chapter2/b.json",
                "output/x/y.json",
            ],
            "phase1",
        )
    assert sorted(c.args[0] for c in up.call_args_list) == ["Bk", "Other"]


def test_seed_refused_for_running_doc_is_quiet_done_doc_alerts_counted():
    th = _trigger()
    with (
        mock.patch.object(dl, "upsert", return_value=False),
        mock.patch.object(dl, "get", return_value={"status": "running"}),
        mock.patch.object(th, "observe_warn_counted") as warn,
    ):
        th._seed_docs(["contentrepository/Bk/chapter1/a.json"], "phase1")
    assert not warn.called
    with (
        mock.patch.object(dl, "upsert", return_value=False),
        mock.patch.object(dl, "get", return_value={"status": "done"}),
        mock.patch.object(th, "observe_warn_counted") as warn,
    ):
        th._seed_docs(["contentrepository/Bk/chapter1/a.json"], "phase1")
    assert warn.call_args.args[:2] == ("doc_lifecycle", "reseed_of_done_doc")
    assert "reset" in warn.call_args.kwargs["note"]


def test_seed_write_failure_is_an_error_alert():
    th = _trigger()
    with (
        mock.patch.object(dl, "upsert", side_effect=RuntimeError("boom")),
        mock.patch.object(th, "observe_error") as err,
    ):
        th._seed_docs(["contentrepository/Bk/chapter1/a.json"], "phase1")
    assert err.call_args.args[:2] == ("doc_lifecycle", "seed_failed")


def test_alert_calls_do_not_collide_with_observe_reserved_fields(table, caplog):
    """The real observe_* (not mocked): a `status=` field collides with observe()'s own."""
    dl.upsert("d", status="done")
    assert dl.set_status("d", "parsed") is False
    assert dl.set_status("ghost", "parsed") is False
    th = _trigger()
    with (
        mock.patch.object(dl, "upsert", return_value=False),
        mock.patch.object(dl, "get", return_value={"status": "done"}),
    ):
        th._seed_docs(["contentrepository/Bk/chapter1/a.json"], "phase1")

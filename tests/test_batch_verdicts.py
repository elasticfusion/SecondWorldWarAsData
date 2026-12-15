"""YES / NO share of a retrieved batch's link checks (owner 2026-12-14: "I'd like to track
percentages of YES/NO for these completed batches"): src/utils/verdict_tally.py, counted in
ecs_entrypoint._cache_batch_answers, reported by scripts/batch_verdicts.py."""

import os
import time

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("S3_BUCKET", "test-bucket")  # ecs_entrypoint reads it at import

from src.utils import verdict_tally as vt  # noqa: E402


@pytest.mark.parametrize(
    "content, want",
    [
        ('{"relevant": "YES"}', ["YES"]),
        ('```json\n{"verdicts": ["yes", "NO", "maybe"]}\n```', ["YES", "NO", "MAYBE"]),
        ({"verdicts": ["NO"]}, ["NO"]),
        ("not json", []),
        ('{"other": 1}', []),
        ("[1, 2]", []),
        ('{"relevant": null}', ["NONE"]),  # counted unclear
        ("[" * 100000, []),  # deeply nested (RecursionError): never raises
    ],
)
def test_each_answer_shape_gives_its_verdicts(content, want):
    assert vt.verdicts_of(content) == want


def test_a_batch_is_counted_by_verdict_and_other_kinds_are_left_out():
    mapped = {
        "openserp_verify_batch": {
            "a": '{"verdicts": ["YES", "YES", "NO"]}',
            "b": '{"verdicts": ["NO", "maybe"]}',
            "c": "garbled",
        },
        "openserp_verify": {"d": '{"relevant": "YES"}'},
        "places": {"e": '{"verdicts": ["YES"]}'},  # not a link check
    }
    assert vt.tally(mapped) == {"answers": 4, "yes": 3, "no": 2, "unclear": 2}
    assert vt.summary({"yes": 3, "no": 2, "unclear": 2}) == (
        "YES 42.9% (3) / NO 28.6% (2) / unclear 28.6% (2) of 7 verdicts"
    )


@pytest.fixture
def table(monkeypatch):
    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="t-cache",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield boto3.resource("dynamodb", region_name="us-east-1").Table("t-cache")


def test_the_counts_go_on_the_job_row_and_in_the_log(table, caplog):
    table.put_item(
        Item={"cache_key": "batch_job#b1", "batch_id": "b1", "status": "ready"}
    )
    vt.record("b1", {"answers": 2, "yes": 3, "no": 1, "unclear": 0}, table=table)
    row = table.get_item(Key={"cache_key": "batch_job#b1"})["Item"]
    assert (row["verdict_yes"], row["verdict_no"], row["verdict_unclear"]) == (3, 1, 0)
    assert "batch.verdicts" in caplog.text and "yes_pct=75.0%" in caplog.text


def test_no_row_and_no_yes_no_answers_never_raise(table, caplog):
    vt.record("missing", {"answers": 1, "yes": 1, "no": 0, "unclear": 0}, table=table)
    assert (
        "batch.verdicts_not_recorded" in caplog.text
        and "no longer exists" in caplog.text
    )
    vt.record("b2", {"answers": 0, "yes": 0, "no": 0, "unclear": 0}, table=table)


def test_the_retrieve_counts_every_batch_it_caches(monkeypatch):
    import ecs_entrypoint as ee
    from src.utils import batch_api

    recorded = []
    mapped = {"openserp_verify_batch": {"k": '{"verdicts": ["YES", "NO"]}'}}
    monkeypatch.setattr(batch_api, "retrieve_results_ordered", lambda *a: [])
    monkeypatch.setattr(batch_api, "verify_served_models", lambda *a: None)
    monkeypatch.setattr(ee, "_submitted_from_local_metrics", lambda b: [("k", "x")])
    monkeypatch.setattr(
        ee, "_map_batch_results", lambda *a, **k: type("M", (), {"mapped": mapped})()
    )
    monkeypatch.setattr(ee, "_populate_cache", lambda g, m, b: 1)
    monkeypatch.setattr(ee, "_check_batch_answers", lambda *a: None)
    import src.grok_client as gc

    monkeypatch.setattr(gc, "GrokClient", lambda *a, **k: object())
    monkeypatch.setattr(vt, "record", lambda b, c: recorded.append((b, c)))
    monkeypatch.setattr(
        ee, "Path", lambda p: type("P", (), {"mkdir": lambda *a, **k: None})()
    )
    assert ee._cache_batch_answers("b9") == 1
    assert recorded == [("b9", {"answers": 1, "yes": 1, "no": 1, "unclear": 0})]

    def boom(*a):
        raise RuntimeError("x")

    monkeypatch.setattr(vt, "record", boom)
    assert ee._cache_batch_answers("b9") == 1  # tracking never fails the retrieve


def test_the_report_lists_each_batch_and_the_total(table):
    from scripts import batch_verdicts as S

    now = int(time.time())
    for bid, book, y, n, u, age in (
        ("b1", "BookA", 60, 40, 0, 100),
        ("b2", "BookA", 10, 30, 10, 50),
        ("b3", "BookB", 5, 5, 0, 10),
        ("b4", "BookA", 1, 1, 0, 30 * 86400),  # too old
    ):
        table.put_item(
            Item={
                "cache_key": f"batch_job#{bid}",
                "batch_id": bid,
                "batch_name": f"phase3-{book}-{bid}",
                "book": book,
                "status": "retrieved",
                "submitted_at": now - age,
                "verdict_yes": y,
                "verdict_no": n,
                "verdict_unclear": u,
            }
        )
    table.put_item(
        Item={"cache_key": "batch_job#b5", "book": "BookA", "submitted_at": now}
    )
    items = S.rows(table, "BookA", 7)
    assert [i["batch_id"] for i in items] == ["b2", "b1"]  # newest first, counted only
    text = S.report(items)
    assert "phase3-BookA-b2" in text.splitlines()[1]
    assert text.splitlines()[-1] == (
        "Total (2 batches): YES 46.7% (70) / NO 46.7% (70) / unclear 6.7% (10) of 150 verdicts"
    )


def test_a_batch_retrieved_before_the_counting_is_counted_from_xai(monkeypatch):
    """--count: the results are fetched again (free), paired with the batch's requests as the
    retrieve pairs them (by id, then by position), and counted."""
    from src.utils import batch_api, job_queue

    submitted = [("k1", "openserp_verify_batch"), ("k2", "places")]
    monkeypatch.setattr(job_queue, "submitted_pairs", lambda b: submitted)
    status = {"b1": "retrieved"}
    monkeypatch.setattr(job_queue, "job_statuses", lambda ids: status)
    monkeypatch.setattr(
        batch_api, "retrieve_results_ordered", lambda key, b: ["r1", "r2"]
    )
    aligned = []
    monkeypatch.setattr(
        batch_api,
        "align_by_request_id",
        lambda s, o, batch_id, strict: aligned.append((batch_id, strict)) or o,
    )
    mapped = {
        "openserp_verify_batch": {"k1": '{"verdicts": ["YES", "NO", "NO"]}'},
        "places": {"k2": "{}"},
    }
    monkeypatch.setattr(
        batch_api,
        "map_results_positionally",
        lambda s, o, batch_id: type("M", (), {"mapped": mapped})(),
    )
    monkeypatch.setattr(batch_api, "alignment_degraded", lambda o: False)
    assert vt.count_batch("b1", "key") == {
        "answers": 1,
        "yes": 1,
        "no": 2,
        "unclear": 0,
    }
    assert aligned == [("b1", True)]
    status["b1"] = "pending"  # still being answered: its results would be partial
    with pytest.raises(ValueError, match="not answered"):
        vt.count_batch("b1", "key")
    status["b1"] = "retrieved"
    monkeypatch.setattr(batch_api, "alignment_degraded", lambda o: True)
    with pytest.raises(ValueError, match="cannot all be paired"):
        vt.count_batch("b1", "key")
    monkeypatch.setattr(batch_api, "alignment_degraded", lambda o: False)
    mapped.pop("openserp_verify_batch")
    with pytest.raises(ValueError, match="no YES/NO"):
        vt.count_batch("b1", "key")
    monkeypatch.setattr(job_queue, "submitted_pairs", lambda b: [])
    with pytest.raises(ValueError, match="metrics#b1"):
        vt.count_batch("b1", "key")


def test_the_count_option_records_each_batch_and_needs_the_key(
    monkeypatch, capsys, table
):
    from scripts import batch_verdicts as S

    monkeypatch.setenv("CACHE_TABLE", "t-cache")
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    assert S.main(["--count", "b1"]) == 2
    assert "GROK_API_KEY" in capsys.readouterr().err
    monkeypatch.setenv("GROK_API_KEY", "k")
    recorded = []
    monkeypatch.setattr(
        vt,
        "count_batch",
        lambda b, key: (
            (_ for _ in ()).throw(ValueError("no metrics"))
            if b == "bad"
            else {"answers": 1, "yes": 2, "no": 1, "unclear": 0}
        ),
    )
    monkeypatch.setattr(vt, "record", lambda b, c: recorded.append(b))
    assert S.main(["--count", "b1", "bad"]) == 1  # one failed: said, the other recorded
    out = capsys.readouterr()
    assert recorded == ["b1"] and "b1: YES 66.7% (2)" in out.out
    assert "ERROR bad" in out.err
    assert "No retrieved batch" in out.out  # the report still follows the count


def test_the_submitted_pairs_come_from_the_metrics_row(table, monkeypatch):
    import json

    from src.utils import job_queue

    monkeypatch.setattr(job_queue, "_get_table", lambda: table)
    table.put_item(
        Item={
            "cache_key": "metrics#b1",
            "response": json.dumps(
                {"submitted_request_ids": [["k1", "openserp_verify_batch"], ["k2"], []]}
            ),
        }
    )
    assert job_queue.submitted_pairs("b1") == [
        ("k1", "openserp_verify_batch"),
        ("k2", "default"),
    ]
    assert job_queue.submitted_pairs("nope") == []

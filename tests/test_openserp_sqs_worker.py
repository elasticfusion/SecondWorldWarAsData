"""D22: the SQS OpenSERP worker (search only) and the Phase 3 fill, fully offline.

The worker sends a message's searches so their answers land in the search cache; it asks Grok
nothing, writes no record and moves no paging cursor. Phase 3 fills the queue (``decide``), waits
while it drains, and its OpenSERP steps then read the answers from the cache.
"""

import json
import time
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

import openserp_worker as w
import phase3_enqueue_openserp as p
import src.enrichment.openserp_enrichment as oe
from src.utils import grok_models
from src.utils import openserp_drain as drain

ULID = "01HX7YZABCDEFGHJKMNPQRSTVW"


def _body(searches=None, **kw):
    return {
        "schema": 2,
        "entity_type": "people",
        "entity_path": "people/x.json",
        "book": "B",
        "run": "r1",
        "searches": (
            [["q one", False, 0, 5], ["q two", True, 0, 5]]
            if searches is None
            else searches
        ),
        **kw,
    }


@pytest.fixture(autouse=True)
def _deployment(monkeypatch):
    """results_per_query 5, max_result_pages 3; no answer is in the search cache."""
    monkeypatch.setattr(oe, "_paging_limits", lambda: (5, 3))
    monkeypatch.setattr(oe, "search_is_cached", lambda *a: False)


@pytest.fixture
def searches(monkeypatch):
    """oe.prefetch_search, recorded; each query answers with ``statuses[query]``."""
    sent, statuses = [], {}

    def search(q, url, limit=None, start=0, images=False):
        sent.append((q, images, start, limit))
        oe._trace_query(q, statuses.get(q, "results"), 1)
        return []

    monkeypatch.setattr(oe, "prefetch_search", search)
    return sent, statuses


# ---------------- worker: the message ----------------


@pytest.mark.parametrize(
    "body",
    [
        "not a dict",
        _body(schema=1),
        _body(entity_type="bibliography"),
        _body(searches=[]),
        _body(searches=[["q", False, 0, 5]] * (w.MAX_SEARCHES + 1)),
        _body(searches=[["q", False, 0]]),
        _body(searches=[["", False, 0, 5]]),
        _body(searches=[["q" * (w.MAX_QUERY_CHARS + 1), False, 0, 5]]),
        _body(searches=[["q", "yes", 0, 5]]),
        _body(searches=[["q", False, -5, 5]]),
        _body(searches=[["q", False, True, 5]]),
        _body(searches=[["q", False, 0, 6]]),  # not the configured results per query
        _body(searches=[["q", False, 3, 5]]),  # not a page boundary
        _body(searches=[["q", False, 15, 5]]),  # beyond max_result_pages
        _body(searches=[["q", False, 0, False]]),
        _body(searches=[["ok", False, 0, 5], "bad"]),
    ],
)
def test_a_message_that_is_not_a_search_message_is_deleted_unsearched(
    searches, body, caplog
):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()  # counted warns fire on the first occurrence of a key
    sent, _ = searches
    assert w.process_message(body, "http://serp") == "skip"
    assert sent == []
    assert "OBSERV openserp_worker.bad_message status=warn" in caplog.text


def test_the_worker_sends_each_search_as_planned(searches, caplog):
    sent, _ = searches
    body = _body(
        searches=[["q one", False, 0, 5], ["q two", True, 0, 5], ["q", False, 10, 5]]
    )
    assert w.process_message(body, "http://serp") == "done"
    assert sent == [("q one", False, 0, 5), ("q two", True, 0, 5), ("q", False, 10, 5)]
    assert (
        "OBSERV openserp_worker.searched status=ok type=people searches=3 failed=0"
        in caplog.text
    )


def test_some_failed_searches_still_finish_the_message(searches, caplog):
    _, statuses = searches
    statuses["q one"] = "error"
    assert w.process_message(_body(), "http://serp") == "done"  # Phase 3 sends that one
    assert "OBSERV openserp_worker.searched status=warn" in caplog.text


def test_every_search_failing_with_openserp_down_defers_the_message(
    searches, monkeypatch
):
    _, statuses = searches
    statuses.update({"q one": "error", "q two": "error"})
    monkeypatch.setattr(oe, "_openserp_reachable", lambda url: False)
    assert w.process_message(_body(), "http://serp") == "defer"


def test_every_search_failing_with_openserp_up_is_left_to_phase3(searches, monkeypatch):
    """A query that fails on a healthy OpenSERP would be deferred for a day and hold the book."""
    _, statuses = searches
    statuses.update({"q one": "error", "q two": "error"})
    monkeypatch.setattr(oe, "_openserp_reachable", lambda url: True)
    assert w.process_message(_body(), "http://serp") == "done"


def test_openserp_down_pauses_and_looks_again(monkeypatch, caplog):
    resets = []
    monkeypatch.setattr(w._shutdown, "wait", lambda *_: False)
    monkeypatch.setattr(oe, "reset_circuit", lambda: resets.append(1))
    monkeypatch.setattr(
        oe,
        "prefetch_search",
        MagicMock(side_effect=grok_models.ServiceUnreachable("down")),
    )
    assert w.process_message(_body(), "http://serp") == "defer"
    assert resets == [1]
    assert "OBSERV openserp_worker.openserp_down status=error" in caplog.text


def test_the_worker_asks_no_grok_and_writes_no_record(monkeypatch, searches):
    for name in (
        "enrich_one_person",
        "commit_paging",
        "_verify_and_apply",
        "find_page",
    ):
        monkeypatch.setattr(
            oe, name, MagicMock(side_effect=AssertionError(f"{name} called"))
        )
    assert w.process_message(_body(), "http://serp") == "done"


def test_a_worker_answer_is_a_cache_hit_for_phase3(monkeypatch):
    """End to end on the real cache key: what the worker searched, Phase 3 does not send."""

    class Backend:
        store: dict = {}

        def get(self, k):
            return self.store.get(k)

        def put(self, k, v, ttl_days=30):
            self.store[k] = v

    backend = Backend()
    monkeypatch.setattr("src.utils.search_cache._get_backend", lambda: backend)
    live = []

    def live_search(query, url, limit, start, cfg, images=False, hold=None):
        live.append(query)
        return [{"url": "https://e.org/a", "title": "t", "description": "d"}]

    monkeypatch.setattr(oe, "_live_search", live_search)
    monkeypatch.setattr(oe, "_drop_excluded_domains", lambda r: r)
    monkeypatch.setattr(
        oe, "_paging_limits", lambda: (5, 2)
    )  # page 2 (start 5) is the last
    oe.reset_circuit()
    assert w.process_message(_body(searches=[["q", False, 5, 5]]), "u") == "done"
    assert oe._search_openserp("q", "u", limit=5, start=5) and live == ["q"]
    monkeypatch.undo()  # the real search_is_cached: the producer sees the answer held
    monkeypatch.setattr("src.utils.search_cache._get_backend", lambda: backend)
    monkeypatch.setattr(oe, "_paging_limits", lambda: (5, 2))  # as the worker searched
    assert oe.search_is_cached("q", False, 5, 5)
    assert not oe.search_is_cached("q", True, 5, 5)  # an image search is another answer


# ---------------- worker: the loop ----------------


def _msg(body):
    return {"ReceiptHandle": "r1", "Body": json.dumps(body)}


def test_run_worker_deletes_a_finished_message(searches):
    sqs = MagicMock()
    sqs.receive_message.side_effect = [{"Messages": [_msg(_body())]}, {"Messages": []}]
    assert w.run_worker(sqs, "qurl", "http://s", visibility=10, idle_exit_polls=1) == 1
    sqs.delete_message.assert_called_once_with(QueueUrl="qurl", ReceiptHandle="r1")


def test_sigterm_mid_message_leaves_it_for_redelivery(monkeypatch):
    def deferred(*_a):
        w._shutdown.set()  # Spot reclaim arrives while searching
        return "defer"

    monkeypatch.setattr(w, "process_message", deferred)
    sqs = MagicMock()
    sqs.receive_message.side_effect = [{"Messages": [_msg(_body())]}]
    w._shutdown.clear()
    try:
        w.run_worker(sqs, "qurl", "http://s", visibility=10)
    finally:
        w._shutdown.clear()
    sqs.delete_message.assert_not_called()
    sqs.send_message.assert_not_called()


def _defer_run(monkeypatch, send_fails=False, deferrals=None):
    monkeypatch.setattr(w, "process_message", lambda *a: "defer")
    sqs = MagicMock()
    if send_fails:
        sqs.send_message.side_effect = RuntimeError("AccessDenied")
    body = json.dumps(_body())
    msg = {"ReceiptHandle": "r1", "Body": body}
    if deferrals is not None:
        msg["MessageAttributes"] = {"deferrals": {"StringValue": str(deferrals)}}
    sqs.receive_message.side_effect = [{"Messages": [msg]}, {"Messages": []}]
    w.run_worker(sqs, "qurl", "http://s", idle_exit_polls=1)
    return sqs, body


def test_an_outage_requeues_the_message_fresh_so_it_never_reaches_the_dlq(monkeypatch):
    sqs, body = _defer_run(monkeypatch)
    sqs.send_message.assert_called_once_with(
        QueueUrl="qurl",
        MessageBody=body,
        DelaySeconds=w.DEFER_DELAY_S,
        MessageAttributes={"deferrals": {"DataType": "Number", "StringValue": "1"}},
    )
    sqs.delete_message.assert_called_once_with(QueueUrl="qurl", ReceiptHandle="r1")


def test_deferrals_are_counted_and_capped(monkeypatch, caplog):
    sqs, _ = _defer_run(monkeypatch, deferrals=4)
    assert (
        sqs.send_message.call_args.kwargs["MessageAttributes"]["deferrals"][
            "StringValue"
        ]
        == "5"
    )
    sqs, _ = _defer_run(monkeypatch, deferrals=w.MAX_DEFERRALS)
    sqs.send_message.assert_not_called()
    sqs.delete_message.assert_not_called()  # an ordinary, counted retry now (-> DLQ)
    assert "OBSERV openserp_worker.defer_cap" in caplog.text


def test_a_failed_requeue_keeps_the_original_message(monkeypatch, caplog):
    sqs, _ = _defer_run(monkeypatch, send_fails=True)
    sqs.delete_message.assert_not_called()
    assert "OBSERV openserp_worker.requeue_failed" in caplog.text


# ---------------- the fill (Phase 3) ----------------

PERSON = {"name": "Bruce C. Clarke", "PersonID": ULID}
PLAN = [("q", False, 0, 5)]


def _tree(tmp_path, n=1):
    (tmp_path / "people").mkdir()
    for i in range(n):
        (tmp_path / "people" / f"p{i}.json").write_text(json.dumps(PERSON))
    (tmp_path / "people" / "index.json").write_text("{}")
    (tmp_path / "people" / "broken.json").write_text("{not json")
    return tmp_path


def test_build_messages_carries_each_entitys_plan(tmp_path, monkeypatch):
    import src.enrichment.openserp_plan as plan_mod

    seen = []
    monkeypatch.setattr(
        plan_mod, "plan", lambda kind, data, limit=None: seen.append(kind) or list(PLAN)
    )
    sec = tmp_path / "content" / "B" / "source_section"
    sec.mkdir(parents=True)
    (sec / "s.json").write_text(json.dumps({"SourceSectionID": ULID}))
    msgs = p.build_messages(_tree(tmp_path, 2), "B", "r1")
    assert [m["entity_path"] for m in msgs] == [
        "people/p0.json",
        "people/p1.json",
        "content/B/source_section/s.json",
    ]
    assert msgs[0]["searches"] == [list(PLAN[0])] and msgs[0]["schema"] == 2
    assert msgs[0]["run"] == "r1" and msgs[0]["book"] == "B"
    assert (
        w.parse_searches(msgs[0]) == PLAN
    )  # what the producer writes, the worker reads
    capped = p.build_messages(tmp_path, "B", "r1", max_items=1)
    assert [m["entity_path"] for m in capped] == [
        "people/p0.json",
        msgs[2]["entity_path"],
    ]


def test_an_entity_with_nothing_to_search_sends_no_message(tmp_path, monkeypatch):
    import src.enrichment.openserp_plan as plan_mod

    monkeypatch.setattr(plan_mod, "plan", lambda kind, data, limit=None: [])
    assert p.build_messages(_tree(tmp_path), "B", "r1") == []


def test_an_entity_whose_answers_are_all_cached_sends_no_message(tmp_path, monkeypatch):
    import src.enrichment.openserp_plan as plan_mod

    two = [("a", False, 0, 5), ("b", True, 0, 5)]
    monkeypatch.setattr(plan_mod, "plan", lambda kind, data, limit=None: list(two))
    held = {two[0]}
    monkeypatch.setattr(oe, "search_is_cached", lambda *s: tuple(s) in held)
    [msg] = p.build_messages(_tree(tmp_path), "B", "r1")
    assert msg["searches"] == [
        list(s) for s in two
    ]  # one missing: all sent (held ones free)
    held.add(two[1])
    assert p.build_messages(tmp_path, "B", "r1") == []


def test_enqueue_sends_in_tens_and_counts_failures():
    sqs = MagicMock()
    sqs.send_message_batch.side_effect = [
        {"Successful": [{}] * 10},
        RuntimeError("throttled"),
        {"Successful": [{}] * 2, "Failed": [{"Id": "2"}]},
    ]
    assert p.enqueue(sqs, "q", [{"n": i} for i in range(23)]) == 12
    assert sqs.send_message_batch.call_count == 3


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        sqs = boto3.client("sqs", region_name="us-east-1")
        url = sqs.create_queue(QueueName="work")["QueueUrl"]
        monkeypatch.setenv("OPENSERP_WORK_QUEUE_URL", url)
        yield table, sqs, url


ON = {"openserp": {"workers_enabled": True}}


def _decide(tmp_path, aws, config=ON, now=None):
    table, sqs, _url = aws
    return p.decide(tmp_path, "B", "r1", config, clients=(table, sqs), now=now)


def _planned(monkeypatch, searches=PLAN):
    import src.enrichment.openserp_plan as plan_mod

    monkeypatch.setattr(plan_mod, "plan", lambda kind, data, limit=None: list(searches))


def test_a_fill_sends_the_messages_and_waits(tmp_path, aws, monkeypatch, caplog):
    table, sqs, url = aws
    _planned(monkeypatch)
    assert _decide(_tree(tmp_path, 3), aws) == p.WAIT
    row = drain.read(table, "B")
    assert row["status"] == drain.DRAINING and row["msg_count"] == 3
    attrs = sqs.get_queue_attributes(
        QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"]
    )["Attributes"]
    assert attrs["ApproximateNumberOfMessages"] == "3"
    assert (
        "OBSERV phase3.openserp_fill status=ok book=B entities=3 searches=3"
        in caplog.text
    )
    assert _decide(tmp_path, aws) == p.WAIT  # a second look while draining: no new fill
    assert drain.read(table, "B")["run"] == "r1"


def test_workers_off_or_no_queue_runs_the_steps(tmp_path, aws, monkeypatch):
    table, _sqs, _url = aws
    _planned(monkeypatch)
    _tree(tmp_path)
    assert _decide(tmp_path, aws, config={}) == p.RUN
    monkeypatch.delenv("OPENSERP_WORK_QUEUE_URL")
    assert _decide(tmp_path, aws) == p.RUN
    assert drain.read(table, "B") is None


def test_nothing_to_search_runs_the_steps_without_a_fill(tmp_path, aws, monkeypatch):
    table, _sqs, _url = aws
    _planned(monkeypatch, [])
    assert _decide(_tree(tmp_path), aws) == p.RUN
    assert drain.read(table, "B") is None


def test_a_drained_fill_runs_the_steps_and_the_run_end_closes_it(
    tmp_path, aws, monkeypatch
):
    table, _sqs, _url = aws
    _planned(monkeypatch)
    _tree(tmp_path)
    real_build = p.build_messages
    monkeypatch.setattr(p, "build_messages", lambda *a, **k: [])  # every answer cached
    now = time.time()
    table.put_item(
        Item={
            "cache_key": drain.key("B"),
            "book": "B",
            "status": drain.DRAINED,
            "drained_at": int(now),
            "updated_at": int(now),
        }
    )
    assert _decide(tmp_path, aws, now=now) == p.USED
    monkeypatch.setattr(p, "_clients", lambda config: (table, None))
    p.close("B", ON)
    assert drain.read(table, "B")["status"] == drain.DONE
    monkeypatch.setattr(p, "build_messages", real_build)
    assert _decide(tmp_path, aws) == p.WAIT  # the next run fills again


def _drained(table, now, topups=0):
    table.put_item(
        Item={
            "cache_key": drain.key("B"),
            "book": "B",
            "status": drain.DRAINED,
            "drained_at": int(now),
            "updated_at": int(now),
            "created_at": int(now) - 3600,
            "run": "r0",
            "topups": topups,
        }
    )


def test_a_drained_fill_missing_searches_is_topped_up_through_the_workers(
    tmp_path, aws, monkeypatch, caplog
):
    """Owner 2026-12-15: what the cache lacks goes through the workers' IPs, never the NAT."""
    table, sqs, url = aws
    _planned(monkeypatch)
    _tree(tmp_path, 2)
    now = time.time()
    _drained(table, now)
    assert _decide(tmp_path, aws, now=now) == p.WAIT
    row = drain.read(table, "B")
    assert row["status"] == drain.DRAINING and row["topups"] == 1
    assert row["created_at"] == int(now) - 3600  # the first fill's start is kept
    assert "OBSERV phase3.openserp_topup" in caplog.text and "topup=1" in caplog.text
    attrs = sqs.get_queue_attributes(
        QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"]
    )["Attributes"]
    assert attrs["ApproximateNumberOfMessages"] == "2"


def test_after_its_last_top_up_a_drained_fill_is_used_as_it_is(
    tmp_path, aws, monkeypatch, caplog
):
    table, sqs, url = aws
    _planned(monkeypatch)
    _tree(tmp_path, 2)
    now = time.time()
    _drained(table, now, topups=drain.MAX_TOPUPS)
    assert _decide(tmp_path, aws, now=now) == p.USED  # bounded: no endless refill
    assert "OBSERV phase3.openserp_topups_used" in caplog.text
    attrs = sqs.get_queue_attributes(
        QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"]
    )["Attributes"]
    assert attrs["ApproximateNumberOfMessages"] == "0"


def test_a_used_fill_never_searches_from_the_nat(monkeypatch):
    import src.enrichment.openserp_enrichment as oe

    sent = []
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch", lambda *a, **k: sent.append(1)
    )
    oe.block_live_search(True)
    try:
        with pytest.raises(oe._SearchBlocked):
            oe._live_search("q", "http://o", 5, 0, {"rate_limit_seconds": 0})
        assert sent == [] and oe.skipped_live_searches() == 1
    finally:
        oe.block_live_search(False)
    assert oe.skipped_live_searches() == 0


def test_phase3_blocks_live_searches_only_on_a_used_fill(monkeypatch, tmp_path):
    import types

    import phase3_enrich_data as P
    import src.enrichment.openserp_enrichment as oe

    seen = []
    monkeypatch.setattr(oe, "block_live_search", lambda b: seen.append(b))
    monkeypatch.setattr(oe, "reset_metrics", lambda: None)
    monkeypatch.setattr(oe, "write_metrics", lambda d: None)
    monkeypatch.setattr(P, "_update_lock_status", lambda s: None)
    monkeypatch.setattr(P, "_run_openserp_entity_steps", lambda *a: 0)
    monkeypatch.setattr(P, "_run_openserp_map_steps", lambda *a: 0)
    for decision in (p.USED, p.RUN):
        monkeypatch.setattr(P, "_openserp_fill_decision", lambda a, c, d=decision: d)
        monkeypatch.setattr(P, "_openserp_waits_for_workers", lambda: False)
        P._run_openserp_enrichment(
            types.SimpleNamespace(output_dir=tmp_path), {}, None, None
        )
    assert seen == [True, False, False, False]  # set, then lifted at the group's end


def test_an_old_drained_fill_is_filled_again(tmp_path, aws, monkeypatch):
    table, _sqs, _url = aws
    _planned(monkeypatch)
    _tree(tmp_path)
    old = time.time() - drain.DRAINED_USE_SECONDS - 60
    table.put_item(
        Item={
            "cache_key": drain.key("B"),
            "book": "B",
            "status": drain.DRAINED,
            "drained_at": int(old),
            "updated_at": int(old),
        }
    )
    assert _decide(tmp_path, aws) == p.WAIT


def test_a_stale_drain_runs_the_steps_itself(tmp_path, aws, monkeypatch, caplog):
    table, _sqs, _url = aws
    _planned(monkeypatch)
    _tree(tmp_path)
    old = int(time.time() - drain.STALE_SECONDS - 60)
    table.put_item(
        Item={
            "cache_key": drain.key("B"),
            "book": "B",
            "status": drain.DRAINING,
            "draining_at": old,
            "updated_at": old,
        }
    )
    assert _decide(tmp_path, aws) == p.USED  # taken over: closed at the run's end
    assert "OBSERV phase3.openserp_fill_stale" in caplog.text


def test_a_fill_left_half_sent_is_filled_again_after_an_hour(
    tmp_path, aws, monkeypatch
):
    table, _sqs, _url = aws
    _planned(monkeypatch)
    _tree(tmp_path)
    now = time.time()
    table.put_item(
        Item={
            "cache_key": drain.key("B"),
            "book": "B",
            "status": drain.FILLING,
            "run": "dead",
            "updated_at": int(now - 60),
        }
    )
    assert _decide(tmp_path, aws, now=now) == p.WAIT  # still being sent
    assert drain.read(table, "B")["run"] == "dead"
    later = now + drain.FILL_STALE_SECONDS
    assert _decide(tmp_path, aws, now=later) == p.WAIT
    assert drain.read(table, "B")["run"] == "r1"  # this run filled it


def test_a_fill_that_cannot_be_sent_runs_the_steps_and_alerts(
    tmp_path, aws, monkeypatch, caplog
):
    table, _sqs, _url = aws
    _planned(monkeypatch)
    _tree(tmp_path)
    monkeypatch.setattr(p, "enqueue", lambda *a: 0)
    assert _decide(tmp_path, aws) == p.RUN
    assert drain.read(table, "B")["status"] == drain.DONE  # never held for a day
    assert "OBSERV phase3.openserp_fill_failed" in caplog.text
    assert "sqs:SendMessage" in caplog.text


def test_a_partly_sent_fill_waits_and_says_so(tmp_path, aws, monkeypatch, caplog):
    table, _sqs, _url = aws
    _planned(monkeypatch)
    _tree(tmp_path, 3)
    monkeypatch.setattr(p, "enqueue", lambda *a: 2)
    assert _decide(tmp_path, aws) == p.WAIT
    assert drain.read(table, "B")["msg_count"] == 2
    assert "OBSERV phase3.openserp_fill_partial" in caplog.text


def test_close_never_raises(monkeypatch, caplog):
    monkeypatch.setenv("OPENSERP_WORK_QUEUE_URL", "q")
    monkeypatch.setattr(
        p, "_clients", MagicMock(side_effect=RuntimeError("no credentials"))
    )
    p.close("B", ON)
    assert "OBSERV phase3.openserp_fill_close_failed" in caplog.text


def test_the_worker_will_not_start_without_its_queue_and_table(monkeypatch, caplog):
    monkeypatch.delenv("CACHE_TABLE", raising=False)
    monkeypatch.setenv("OPENSERP_WORK_QUEUE_URL", "q")
    monkeypatch.setattr(w, "_install_sigterm", lambda: None)
    assert w.main() == 2
    assert "OBSERV openserp_worker.misconfigured status=error" in caplog.text


def test_the_worker_caches_in_the_shared_table(monkeypatch, tmp_path):
    """The worker has no entrypoint: it switches its own config to AWS mode, or every answer
    would be cached in the container and lost."""
    import shutil

    from src.utils import config as cfg

    path = tmp_path / "config.yaml"
    shutil.copy(cfg._CONFIG_PATH, path)
    monkeypatch.setattr(cfg, "_CONFIG_PATH", path)
    monkeypatch.setenv("OPENSERP_WORK_QUEUE_URL", "q")
    monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
    monkeypatch.setattr(w, "_install_sigterm", lambda: None)
    monkeypatch.setattr(w, "run_worker", lambda *a, **k: 0)
    monkeypatch.setattr(boto3, "client", MagicMock())
    assert w.main() == 0
    aws_cfg = cfg.load_config(path)["aws"]
    assert aws_cfg["enabled"] is True and aws_cfg["cache_table"] == "dev-wwii-api-cache"


def test_an_entity_with_a_blocked_search_is_never_stamped_searched(
    monkeypatch, tmp_path
):
    """Even with other queries' results: the blocked one is the next fill's, so the entity must
    stay unsearched; no OpenSERP-outage count either (it is not one)."""
    import src.enrichment.openserp_enrichment as oe

    counted = []
    monkeypatch.setattr(oe, "_count_unavailable_run", lambda t: counted.append(t))
    trace = {
        "queries": [
            {"query": "a", "status": "results", "results": 5},
            {"query": "b", "status": "blocked", "results": 0},
        ],
        "verdicts": [{"verdict": "NO"}],
    }
    assert oe.search_outcome(trace, changed=False) == "unavailable"
    assert oe._settle(tmp_path, trace, changed=False) is False and counted == []
    trace["queries"] = [
        {"query": "b", "status": "error", "results": 0}
    ]  # a real outage
    oe._settle(tmp_path, trace, changed=False)
    assert len(counted) == 1


def test_the_prefetch_traces_a_blocked_search_as_blocked(monkeypatch):
    import src.enrichment.openserp_enrichment as oe

    traced = []
    monkeypatch.setattr(oe, "_breaker_is_open", lambda: False)
    monkeypatch.setattr(oe, "_trace_query", lambda q, st, count=0: traced.append(st))

    def blocked(*a):
        raise oe._SearchBlocked("q")

    monkeypatch.setattr(oe, "_search_answer", blocked)
    assert oe.prefetch_search("q", "http://o") == []
    assert traced == ["blocked"]


@pytest.mark.parametrize("failure", ["send", "mark", "race"])
def test_a_top_up_that_cannot_go_out_uses_the_cache_never_the_nat(
    tmp_path, aws, monkeypatch, failure
):
    table, _sqs, _url = aws
    _planned(monkeypatch)
    _tree(tmp_path, 2)
    now = time.time()
    _drained(table, now)
    if failure == "send":
        monkeypatch.setattr(p, "enqueue", lambda *a: 0)
    elif failure == "mark":
        monkeypatch.setattr(p, "_mark_draining", lambda *a: None)
    else:
        monkeypatch.setattr(drain, "begin_fill", lambda *a, **k: False)
        monkeypatch.setattr(p, "_after_lost_race", lambda *a: p.RUN)
    assert _decide(tmp_path, aws, now=now) == p.USED


# ---- owner 2026-12-15: replace the task on degraded engines; a gap between searches --------


def test_the_poll_loop_exits_after_a_replacement_and_main_says_so(monkeypatch):
    import openserp_worker as w

    monkeypatch.setattr(w, "_replace", type(w._replace)())
    finished = []

    class SQS:
        def receive_message(self, **k):
            return {"Messages": [{"ReceiptHandle": "r", "Body": "{}"}]}

    def degraded(body, url):
        w._replace.set()
        return "defer"

    monkeypatch.setattr(w, "process_message", degraded)
    monkeypatch.setattr(w, "_finish", lambda *a: finished.append(a[4]) or 0)

    class Beat:
        def __init__(self, *a):
            self.lost = type(w._replace)()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

    monkeypatch.setattr(w, "_Heartbeat", Beat)
    tally = {"done": 0, "skip": 0, "defer": 0, "bad_envelope": 0}
    w._poll_loop(SQS(), "q", "http://o", 900, 5, tally)
    assert finished == ["defer"]  # the message was re-queued, then the loop stopped
    assert (
        w.EXIT_REPLACE == 0
    )  # the task stops either way; 0 keeps the stop-alert rule quiet


def test_only_searches_that_go_out_are_paced(monkeypatch):
    import openserp_worker as w
    from src.enrichment import openserp_enrichment as oe

    paced = []
    monkeypatch.setattr(w, "_pace", lambda: paced.append(1))
    issued = {"n": 0}
    monkeypatch.setattr(oe, "_metric_value", lambda k: issued["n"])

    def search(query, url, limit, start, images):
        if query == "live":
            issued["n"] += 1

    monkeypatch.setattr(oe, "prefetch_search", search)
    monkeypatch.setattr(
        w,
        "parse_searches",
        lambda b: [("cached", False, 0, 10), ("live", False, 0, 10)],
    )
    monkeypatch.setattr(oe, "_new_trace", lambda *a: {"queries": []})
    w.process_message({"entity_type": "people"}, "http://o")
    assert paced == [1]


def test_the_gap_waits_out_the_rest_of_the_interval(monkeypatch):
    import openserp_worker as w

    waits = []
    monkeypatch.setattr(w._shutdown, "wait", lambda s: waits.append(round(s)))
    clock = iter([100.0, 110.0, 110.0])
    monkeypatch.setattr(w.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(w, "_gap", {"s": 45.0, "last": None})
    w._pace()  # the first search of this process: no wait
    w._pace()  # 10 s later: waits the other 35
    assert waits == [35]


def test_a_bad_gap_setting_falls_back(monkeypatch, caplog):
    import logging

    import openserp_worker as w

    monkeypatch.setattr(
        "src.utils.config.load_config",
        lambda: {"openserp": {"worker_search_gap_seconds": "slow"}},
    )
    with caplog.at_level(logging.WARNING):
        assert w.search_gap_seconds() == 45.0
    assert "bad_search_gap" in caplog.text
    monkeypatch.setattr(
        "src.utils.config.load_config",
        lambda: {"openserp": {"worker_search_gap_seconds": 0}},
    )
    assert w.search_gap_seconds() == 0.0


def test_a_message_that_runs_out_of_time_is_sent_again(monkeypatch, caplog):
    import logging

    import openserp_worker as w
    from src.enrichment import openserp_enrichment as oe

    searched = []
    monkeypatch.setattr(oe, "prefetch_search", lambda q, *a: searched.append(q))
    monkeypatch.setattr(oe, "_metric_value", lambda k: 0)
    monkeypatch.setattr(oe, "_new_trace", lambda *a: {"queries": []})
    monkeypatch.setattr(
        w, "parse_searches", lambda b: [("a", False, 0, 10), ("b", False, 0, 10)]
    )
    clock = iter([0.0, 1.0, w._MESSAGE_BUDGET_S + 1])
    monkeypatch.setattr(w.time, "monotonic", lambda: next(clock))
    with caplog.at_level(logging.WARNING):
        assert w.process_message({"entity_type": "people"}, "http://o") == "defer"
    assert searched == ["a"]
    assert "OBSERV openserp_worker.message_out_of_time" in caplog.text
    assert w._MESSAGE_BUDGET_S < w._MAX_ENTITY_SECONDS

"""Phase 3 review fixes 1-4 (2026-12-01): the write guard, Grok answer identity and escapes, the
cost holes, and the one ULID pattern. Each test pins one finding of tmp/p3review/REVIEW.md.
"""

import json
from unittest import mock

import jsonschema
import pytest
import ulid

from src.schemas import ULID_PATTERN, ULID_REGEX, is_ulid

# --- 4. the one ULID pattern ----------------------------------------------------------------


def test_a_trailing_newline_is_not_a_ulid_anywhere():
    good = str(ulid.new())
    assert is_ulid(good) and ULID_REGEX.match(good)
    assert not is_ulid(good + "\n") and not ULID_REGEX.match(good + "\n")
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(good + "\n", {"type": "string", "pattern": ULID_PATTERN})


def test_a_first_character_above_7_is_not_a_ulid():
    """26 Crockford characters hold 130 bits; a ULID is 128, so it starts with 0-7."""
    good = str(ulid.new())
    assert not is_ulid("8" + good[1:]) and not is_ulid("Z" + good[1:])
    assert is_ulid("7" + good[1:])
    assert not is_ulid(good.lower()) and not is_ulid(None) and not is_ulid(1)


def test_the_dead_schemas_module_is_gone():
    from pathlib import Path

    assert not (Path(__file__).resolve().parents[2] / "src" / "schemas.py").exists()


# --- 1. the write guard ---------------------------------------------------------------------


def _person(pid=None):
    return {"PersonID": pid or str(ulid.new()), "name": "Smith"}


def test_a_corrupt_record_is_refused_and_never_overwritten(tmp_path):
    from src.utils import entity_records
    from src.utils.file_lock import locked_json
    from src.utils.stop_cause import RecordCorrupt

    entity_records.reset_corrupt_records()
    rec = tmp_path / "people" / "smith.json"
    rec.parent.mkdir()
    rec.write_text('{"PersonID": "01', encoding="utf-8")  # truncated
    with mock.patch("src.utils.observe.observe_error") as alert:
        with pytest.raises(RecordCorrupt):
            with locked_json(rec) as (_data, save):
                save(_person())  # never reached
    assert rec.read_text(encoding="utf-8") == '{"PersonID": "01'
    assert str(rec) in entity_records.corrupt_records()  # the book is held
    assert alert.call_args.args[:2] == ("record", "corrupt")
    entity_records.reset_corrupt_records()


def test_a_corrupt_index_is_set_aside_not_overwritten(tmp_path):
    from src.utils.file_lock import locked_json

    idx = tmp_path / "people" / "index.json"
    idx.parent.mkdir()
    idx.write_text("{not json", encoding="utf-8")
    with mock.patch("src.utils.observe.observe_error") as alert:
        with locked_json(idx) as (data, save):
            assert data == {}
            save({"smith": "smith.json"})
    kept = list(idx.parent.glob(".index.json.corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "{not json"
    assert json.loads(idx.read_text(encoding="utf-8")) == {"smith": "smith.json"}
    assert alert.call_args.args[:2] == ("locked_json", "corrupt_file_set_aside")


def test_an_empty_file_is_still_a_new_file(tmp_path):
    from src.utils.file_lock import locked_json

    rec = tmp_path / "people" / "smith.json"
    rec.parent.mkdir()
    rec.write_text("  \n", encoding="utf-8")
    with locked_json(rec) as (data, _save):
        assert data == {}


@pytest.mark.parametrize(
    "target",
    [
        "src.schemas.entity_registry.load_schema",  # the schema cannot load
        "src.schemas.schema_contract.get_validator",  # the validator itself crashes (not a ValidationError)
    ],
)
def test_a_guard_that_cannot_check_refuses_the_write(tmp_path, target):
    from src.utils.file_lock import write_json_with_lock

    d = tmp_path / "people"
    d.mkdir()
    with (
        mock.patch(target, side_effect=RecursionError("boom")),
        mock.patch("src.utils.observe.observe_error") as alert,
    ):
        assert write_json_with_lock(d / "p.json", _person(), entity="people") is False
    assert not (d / "p.json").exists()
    assert alert.call_args.args[:2] == ("file_lock", "guard_failed")
    assert "REFUSED" in alert.call_args.kwargs["note"]


def test_an_empty_reference_id_is_never_invented():
    from src.utils.file_lock import _repair_empty_ulids

    rec = {
        "EventID": "",
        "event_mentions": [{"MentionID": "", "Sub-eventID": "", "PlaceID": ""}],
        "DateMentionID": "",
        "note": None,
    }
    left = _repair_empty_ulids(rec)
    # an empty legacy mention id is dropped, never filled (no mention has an id, D38)
    assert "MentionID" not in rec["event_mentions"][0]
    assert "DateMentionID" not in rec
    assert rec["EventID"] == "" and rec["event_mentions"][0]["Sub-eventID"] == ""
    assert rec["event_mentions"][0]["PlaceID"] == "" and rec["note"] is None
    assert sorted(left) == ["EventID", "PlaceID", "Sub-eventID"]


# --- 2. Grok answers: escapes and identity --------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        r'{"a": "C:\\dir"}',
        r'{"a": "x\\\\y"}',
        r'{"a": "\u00e9 \n \"q\" \/"}',
        r'{"a": "end\\"}',
    ],
)
def test_valid_json_is_never_changed_by_the_escape_repair(text):
    from src.grok_client import GrokClient
    from src.utils.batch_api import fix_json_escapes

    assert fix_json_escapes(text) == text
    assert GrokClient._sanitize_completion_content(text) == text
    json.loads(fix_json_escapes(text))


def test_invalid_escapes_are_repaired_one_at_a_time():
    from src.utils.batch_api import fix_json_escapes

    assert json.loads(fix_json_escapes(r'{"a": "\d+ \u12"}')) == {"a": r"\d+ \u12"}
    assert json.loads(fix_json_escapes(r'{"a": "\d"}', drop=True)) == {"a": "d"}


def test_an_unproven_answer_is_cached_marked_not_stamped():
    from src.utils import request_identity as ri

    body = ri.mark_unproven({"unit": "3rd"}, "a" * 16)
    assert "RequestID" not in body and "BookID" not in body
    assert ri.verify(dict(body), "", "a" * 16) == ({"unit": "3rd"}, "unproven")
    assert ri.verify(dict(body), "", "b" * 16)[1] == "mismatch"  # another request's
    assert ri.verify({"unit": "3rd"}, "", "a" * 16)[1] == "missing"


def test_a_model_cannot_forge_the_unproven_marker():
    """The RequestID is in the prompt, so a model (or scraped text) can write the marker; without
    the seal over the answer it reads as missing (re-asked, said), never as stored-unproven.
    """
    from src.utils import request_identity as ri

    forged = {"unit": "3rd", ri.UNPROVEN_KEY: "a" * 16}
    assert ri.verify(dict(forged), "", "a" * 16)[1] == "missing"
    stored = ri.mark_unproven({"unit": "3rd"}, "a" * 16)
    tampered = {**stored, "unit": "4th"}  # the seal covers the answer
    assert ri.verify(dict(tampered), "", "a" * 16)[1] == "missing"


@pytest.fixture
def grok(tmp_path, monkeypatch):
    from src import grok_client as gc
    from src.utils.cache_backend import DiskCacheBackend

    monkeypatch.setenv("GROK_API_KEY", "test-not-a-key")
    monkeypatch.delenv("GROK_CACHE_DISABLED", raising=False)
    token = gc.current_book.set(None)
    yield gc.GrokClient(DiskCacheBackend(tmp_path / "c"))
    gc.current_book.reset(token)


def test_an_unechoed_answer_is_not_stamped_as_proven_in_the_cache(grok):
    from src import grok_client as gc
    from src.utils import request_identity as ri

    reply = {"choices": [{"message": {"content": json.dumps({"unit": "3rd"})}}]}
    with mock.patch.object(grok, "_call_api", return_value=reply):
        assert grok.extract_json("P", cache_type="group_enrichment") == {"unit": "3rd"}
    key = grok.cache_key_for("P", None, "group_enrichment", 0.1)
    cached = json.loads(grok._get_cache("group_enrichment")[key])
    assert "RequestID" not in cached and ri.UNPROVEN_KEY in cached
    with (
        mock.patch.object(grok, "_call_api") as api,
        mock.patch.object(gc, "observe_warn") as warn,
    ):  # the re-read is accepted, unproven: no paid call, no second alert
        assert grok.extract_json("P", cache_type="group_enrichment") == {"unit": "3rd"}
    api.assert_not_called()
    warn.assert_not_called()


# --- 3. cost holes --------------------------------------------------------------------------


def test_the_transport_never_retries_a_post():
    from src.utils.http_pool import _build_session

    retry = _build_session(retry_rate_limited=True).get_adapter("https://x").max_retries
    assert "POST" not in retry.allowed_methods and "GET" in retry.allowed_methods


def test_retry_after_may_be_an_http_date():
    from src.grok_client import _retry_after_seconds

    assert _retry_after_seconds({"Retry-After": "7"}) == 7
    assert _retry_after_seconds({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 0
    assert _retry_after_seconds({"Retry-After": "soon"}) == 60
    assert _retry_after_seconds({}) == 60


def test_an_exhausted_transport_retry_stops_the_run_as_an_outage(grok):
    import requests

    from src.utils import grok_models

    with (
        mock.patch.object(
            grok, "_call_api_retrying", side_effect=requests.exceptions.RetryError("x")
        ),
        mock.patch.object(grok_models, "stop_run", side_effect=RuntimeError) as stop,
    ):
        with pytest.raises(RuntimeError):
            grok._call_api([{"role": "user", "content": "hi"}])
    assert stop.call_args.args[0] is grok_models.GrokUnreachable


_GATED = {"cost": {"credit_gating": True, "budget_usd": 5}}


def test_an_unreadable_budget_holds_the_work_and_alerts(monkeypatch):
    from src.utils import credit_gate

    monkeypatch.setenv("GROK_BUDGET_USD", "5O")  # a typo: letter O
    with (
        mock.patch.object(credit_gate, "_table") as table,
        mock.patch("src.utils.observe.observe_error") as alert,
    ):
        assert credit_gate.reserve(0.01, config=_GATED) is False
    table.assert_not_called()
    assert alert.call_args.args[:2] == ("credit_gate", "bad_budget")
    credit_gate.release(0.01, config=_GATED)  # nothing to roll back, never raises


def test_a_reserve_error_alerts_the_operator(monkeypatch):
    from src.utils import credit_gate

    monkeypatch.delenv("GROK_BUDGET_USD", raising=False)
    with (
        mock.patch.object(credit_gate, "_table") as table,
        mock.patch("src.utils.observe.observe_error") as alert,
    ):
        table.return_value.update_item.side_effect = OSError("dynamo down")
        assert credit_gate.reserve(0.01, config=_GATED) is False
    assert alert.call_args.args[:2] == ("credit_gate", "reserve_failed")


def _reply_with(status):
    resp = mock.MagicMock(status_code=status, headers={})
    resp.json.return_value = {
        "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]
    }
    return resp


def test_a_live_call_over_budget_stops_the_run_as_out_of_funds(grok, monkeypatch):
    from src.utils import credit_gate, grok_models

    monkeypatch.delenv("GROK_BUDGET_USD", raising=False)
    grok._config = _GATED
    with (
        mock.patch.object(credit_gate, "reserve", return_value=False) as reserve,
        mock.patch.object(grok, "_post_with_deadline") as post,
        mock.patch.object(grok_models, "stop_run", side_effect=RuntimeError) as stop,
    ):
        with pytest.raises(RuntimeError):
            grok._call_api_retrying.__wrapped__(
                grok, [{"role": "user", "content": "hi"}]
            )
    assert reserve.call_args.args[0] > 0  # the call's estimated cost
    assert stop.call_args.args[0] is grok_models.GrokFundsExhausted
    post.assert_not_called()


def test_an_error_response_gives_its_reservation_back(grok, monkeypatch):
    from src.utils import credit_gate

    grok._config = _GATED
    with (
        mock.patch.object(credit_gate, "reserve", return_value=True),
        mock.patch.object(credit_gate, "release") as release,
        mock.patch.object(grok, "_post_with_deadline", return_value=_reply_with(500)),
    ):
        with pytest.raises(Exception):
            grok._call_api_retrying.__wrapped__(
                grok, [{"role": "user", "content": "hi"}]
            )
    assert release.call_count == 1 and release.call_args.args[0] > 0


def test_live_calls_touch_no_counter_when_gating_is_off(grok):
    from src.utils import credit_gate

    grok._config = {}
    with (
        mock.patch.object(credit_gate, "reserve") as reserve,
        mock.patch.object(grok, "_call_api_retrying", return_value={"ok": 1}),
    ):
        assert grok._call_api([{"role": "user", "content": "hi"}]) == {"ok": 1}
    reserve.assert_not_called()


def _job(n):
    return {
        "cache_key": f"batch_job#b{n}",
        "batch_id": f"b{n}",
        "phase": "phase3",
        "book": "B",
        "submitted_at": 1,
        "status": "pending",
    }


def test_active_jobs_are_read_from_every_scan_page():
    from src.utils import job_queue

    table = mock.MagicMock()
    table.scan.side_effect = [
        {"Items": [_job(1)], "LastEvaluatedKey": {"cache_key": "x"}},
        {"Items": [_job(2)]},
    ]
    with mock.patch.object(job_queue, "_get_table", return_value=table):
        assert [j.batch_id for j in job_queue.get_active_jobs()] == ["b1", "b2"]
    assert table.scan.call_count == 2


def test_only_the_same_batch_is_a_duplicate_enqueue(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")  # read at import
    import ecs_entrypoint as ep

    table = mock.MagicMock()
    with mock.patch("src.utils.job_queue._get_table", return_value=table):
        table.get_item.return_value = {"Item": _job(1)}
        assert ep._already_enqueued("b1") is True
        table.get_item.return_value = {}
        assert (
            ep._already_enqueued("b2") is False
        )  # same book/phase/count: still enqueued
        table.get_item.side_effect = OSError("down")
        with mock.patch.object(ep, "observe_warn") as warn:
            assert ep._already_enqueued("b3") is False  # unknown: enqueue, never orphan
        assert warn.call_args.args[:2] == ("batch", "enqueue_check_failed")


def test_a_run_stop_is_never_swallowed_by_the_search_cache():
    from src.utils import grok_models, search_cache

    backend = mock.MagicMock()
    backend.get.side_effect = grok_models.ServiceUnreachable("dynamodb down")
    backend.bump.side_effect = grok_models.ServiceUnreachable("dynamodb down")
    with mock.patch.object(search_cache, "_get_backend", return_value=backend):
        with pytest.raises(grok_models.ServiceUnreachable):
            search_cache.cached_answer("archive_org", "q", lambda: {"x": 1})
        with pytest.raises(grok_models.ServiceUnreachable):
            search_cache.bump_counter("ns", "id", ttl_days=1)


def test_an_answer_too_big_to_cache_is_said():
    from src.utils import search_cache

    backend = mock.MagicMock()
    backend.get.return_value = None
    with (
        mock.patch.object(search_cache, "_get_backend", return_value=backend),
        mock.patch("src.utils.observe.observe_warn_counted") as warn,
    ):
        big = "x" * (search_cache.MAX_ANSWER_CHARS + 1)
        assert search_cache.cached_answer("archive_org", "q", lambda: big) == big
    backend.put.assert_not_called()
    assert warn.call_args.args[:2] == ("search_cache", "answer_too_big")


# --- pre-existing issues in the same files ---------------------------------------------------


def test_write_json_with_lock_takes_the_lock_and_is_reentrant(tmp_path):
    """It took no lock at all; now it shares locked_json's, and a write of the same file from
    inside locked_json (same thread) does not wait on itself."""
    from src.utils import file_lock

    rec = tmp_path / "people" / "p.json"
    entered = []
    real = file_lock._exclusive

    def spy(path):
        entered.append(path)
        return real(path)

    with mock.patch.object(file_lock, "_exclusive", side_effect=spy):
        assert file_lock.write_json_with_lock(rec, _person(), entity="people")
    assert entered == [rec]
    with file_lock.locked_json(rec) as (data, _save):
        assert file_lock.write_json_with_lock(rec, _person(data["PersonID"]))


def test_an_evicted_answer_is_not_served_from_the_preloaded_copy():
    from src.utils.cache_backend import DynamoCacheBackend

    backend = DynamoCacheBackend.__new__(DynamoCacheBackend)
    backend.prefix, backend._table = "", mock.MagicMock()
    backend._local, backend._preloaded = {"k": "bad answer"}, True
    assert backend.pop("k") == "bad answer"
    backend._table.get_item.return_value = {}
    assert "k" not in backend  # re-asked, not the evicted answer again


def test_unreadable_records_while_indexing_are_one_alert(tmp_path):
    from src.utils import entity_index

    d = tmp_path / "people"
    d.mkdir()
    (d / "a.json").write_text("{broken", encoding="utf-8")
    (d / "b.json").write_text(json.dumps({"PersonID": str(ulid.new()), "name": "B"}))
    from src.utils import entity_records

    entity_records.reset_corrupt_records()
    with mock.patch("src.utils.observe.observe_error") as alert:
        index = entity_index._build_from_contents(d, "PersonID", "name")
    assert list(index) == ["b"]
    events = [c.args[:2] for c in alert.call_args_list]
    assert events.count(("entity_index", "read_failed")) == 1
    assert ("record", "corrupt") in events  # the book is held, like any corrupt record
    assert str(d / "a.json") in entity_records.corrupt_records()
    entity_records.reset_corrupt_records()


def test_a_status_update_never_creates_a_bare_job_row():
    from botocore.exceptions import ClientError

    from src.utils import job_queue

    table = mock.MagicMock()
    table.update_item.side_effect = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"
    )
    with (
        mock.patch.object(job_queue, "_get_table", return_value=table),
        mock.patch("src.utils.observe.observe_warn") as warn,
    ):
        job_queue.update_job_status("gone", "retrieved")
    kwargs = table.update_item.call_args.kwargs
    assert kwargs["ConditionExpression"] == "attribute_exists(cache_key)"
    assert warn.call_args.args[:2] == ("batch", "job_row_missing")


def test_a_reasked_answer_carries_only_the_proof_it_had():
    from src.grok_client import GrokClient
    from src.utils import request_identity as ri

    proven = GrokClient._restamp({"x": 1, "RequestID": "re-ask"}, "", "orig", True)
    assert proven == {"x": 1, "RequestID": "orig"}
    unproven = GrokClient._restamp({"x": 1, "RequestID": "WRONG"}, "", "orig", False)
    assert "RequestID" not in unproven
    assert ri.verify(dict(unproven), "", "orig") == ({"x": 1}, "unproven")


def test_one_shared_session_per_kind_built_once():
    from src.utils import http_pool

    http_pool.close_session()
    a, b = http_pool.get_session(), http_pool.get_session()
    assert a is b and http_pool.get_session(retry_rate_limited=False) is not a
    http_pool.close_session()


def test_a_local_cache_key_cannot_leave_its_directory(tmp_path):
    from src.utils.search_cache import _LocalBackend

    backend = _LocalBackend(tmp_path / "c")
    backend.put("search#../../evil#x", "v")
    assert backend.get("search#../../evil#x") == "v"
    assert [p.parent for p in (tmp_path / "c").iterdir()] == [tmp_path / "c"]


def test_concurrent_writers_never_lose_an_update(tmp_path):
    import threading

    from src.utils.file_lock import locked_json

    idx = tmp_path / "people" / "index.json"

    def bump():
        for _ in range(25):
            with locked_json(idx) as (data, save):
                save({"n": int(data.get("n", 0)) + 1})

    threads = [threading.Thread(target=bump) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert json.loads(idx.read_text(encoding="utf-8"))["n"] == 200


def test_a_nested_update_of_the_same_file_is_refused(tmp_path):
    from src.utils.file_lock import locked_json

    idx = tmp_path / "people" / "index.json"
    with locked_json(idx) as (_data, _save):
        with pytest.raises(RuntimeError, match="nested locked_json"):
            with locked_json(idx):
                pass


def test_an_empty_record_file_is_said():
    import tempfile
    from pathlib import Path

    from src.utils.file_lock import locked_json

    with tempfile.TemporaryDirectory() as d:
        rec = Path(d) / "people" / "p.json"
        rec.parent.mkdir()
        rec.write_text("", encoding="utf-8")
        with mock.patch("src.utils.observe.observe_warn_counted") as warn:
            with locked_json(rec) as (data, _save):
                assert data == {}
        assert warn.call_args.args[:2] == ("locked_json", "empty_record")


def test_a_naive_http_date_is_utc():
    from src.grok_client import _retry_after_seconds

    assert _retry_after_seconds({"Retry-After": "Wed, 21 Oct 2015 07:28:00 -0000"}) == 0


def test_a_slow_drip_body_is_cut_at_the_deadline():
    from src.utils import url_hygiene

    resp = mock.MagicMock(raw=None)
    resp.iter_content.return_value = iter([b"x"] * 5)
    with mock.patch(
        "time.monotonic", side_effect=[0.0, 1.0, 999.0, 999.0, 999.0, 999.0]
    ):
        body, why = url_hygiene.stream_capped(resp, 100, deadline_s=10)
    assert why == "too_slow" and body == b"xx"


def test_an_in_task_placeholder_is_replaced_but_a_settled_row_is_not():
    import os

    from botocore.exceptions import ClientError

    from src.utils import job_queue

    os.environ.setdefault("S3_BUCKET", "test-bucket")
    import ecs_entrypoint as ep

    table = mock.MagicMock()
    with mock.patch("src.utils.job_queue._get_table", return_value=table):
        table.get_item.return_value = {"Item": {**_job(1), "status": "in_task"}}
        assert ep._already_enqueued("b1") is False  # its own placeholder: enqueue
        job = job_queue._job_from_item(_job(1))
        assert job_queue.enqueue_job(job) is True
        kwargs = table.put_item.call_args.kwargs
        assert "attribute_not_exists(cache_key)" in kwargs["ConditionExpression"]
        assert kwargs["ExpressionAttributeValues"] == {":in_task": "in_task"}
        table.put_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
        )
        assert job_queue.enqueue_job(job) is False  # never overwrites a settled row


def test_active_jobs_filter_names_pending_rows_only():
    from src.utils import job_queue

    table = mock.MagicMock()
    table.scan.return_value = {"Items": []}
    with mock.patch.object(job_queue, "_get_table", return_value=table):
        job_queue.get_active_jobs()
    kwargs = table.scan.call_args.kwargs
    assert "#s = :status" in kwargs["FilterExpression"]
    assert kwargs["ExpressionAttributeValues"][":status"] == "pending"
    assert kwargs["ExpressionAttributeNames"] == {"#s": "status"}


def test_lock_sidecars_and_temp_files_are_never_synced():
    from pathlib import Path

    from src.utils.file_lock import is_local_artifact

    assert is_local_artifact(Path("output/people/index.json.lock"))
    assert is_local_artifact(Path("output/people/tmpab12.tmp"))
    assert not is_local_artifact(Path("output/people/smith.json"))


def test_safe_get_never_returns_half_a_body():
    from src.utils import url_hygiene

    resp = mock.MagicMock(status_code=200)
    with (
        mock.patch.object(url_hygiene, "clean_url", side_effect=lambda u: u),
        mock.patch.object(
            url_hygiene, "resolved_host_is_safe", return_value=["1.2.3.4"]
        ),
        mock.patch.object(url_hygiene, "_pinned_get", return_value=resp),
        mock.patch.object(
            url_hygiene, "stream_capped", return_value=(b"half", "too_slow")
        ),
    ):
        assert url_hygiene.safe_get("https://example.org/scan.tif") is None
    resp.close.assert_called_once()


def test_a_large_cap_gets_a_longer_deadline():
    from src.utils import url_hygiene

    assert url_hygiene.body_deadline_s(1_000) == url_hygiene.BODY_DEADLINE_S
    assert url_hygiene.body_deadline_s(25 * 1024 * 1024) > 250


def test_a_call_that_never_connected_gives_its_reservation_back(grok):
    import requests

    from src.utils import credit_gate

    grok._config = _GATED
    with (
        mock.patch.object(credit_gate, "reserve", return_value=True),
        mock.patch.object(credit_gate, "release") as release,
        mock.patch.object(grok, "_post_with_deadline", side_effect=_refused()),
    ):
        with pytest.raises(requests.ConnectionError):
            grok._call_api_retrying.__wrapped__(
                grok, [{"role": "user", "content": "hi"}]
            )
    assert release.call_count == 1


def _refused():
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    return requests.ConnectionError(
        MaxRetryError(None, "/", NewConnectionError(None, "refused"))
    )


def test_a_connection_dropped_after_sending_keeps_its_reservation(grok):
    """The request may have been answered and billed (grok_client.never_sent)."""
    import requests

    from src.utils import credit_gate

    grok._config = _GATED
    dropped = requests.ConnectionError("Connection aborted: RemoteDisconnected")
    with (
        mock.patch.object(credit_gate, "reserve", return_value=True),
        mock.patch.object(credit_gate, "release") as release,
        mock.patch.object(grok, "_post_with_deadline", side_effect=dropped),
    ):
        with pytest.raises(requests.ConnectionError):
            grok._call_api_retrying.__wrapped__(
                grok, [{"role": "user", "content": "hi"}]
            )
    assert release.call_count == 0

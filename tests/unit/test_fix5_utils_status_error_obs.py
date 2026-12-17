"""Fix 5: failures that used to be a raw ``logger.error("OBSERV ... status=error")`` line (which
never reaches the operator) now go through ``observe_error``. These tests pin the scope.event,
the fields, a non-empty actionable note and the escalation choice."""

import json
from unittest.mock import MagicMock

import pytest

from src.utils import observe

ULID_A = "01HX7YZABCDEFGHJKMNPQRSTV3"
ULID_B = "01HX7YZABCDEFGHJKMNPQRSTV4"
ULID_C = "01HX7YZABCDEFGHJKMNPQRSTV5"


@pytest.fixture
def calls(monkeypatch):
    """Every observe_error call as (scope, event, kwargs)."""
    seen = []

    def fake(scope, event, **kw):
        seen.append((scope, event, kw))
        return "error"

    monkeypatch.setattr(observe, "observe_error", fake)
    for name in (  # modules that bound observe_error at import
        "src.utils.pending_queue",
        "src.utils.run_scope",
        "src.utils.find_pages",
        "src.utils.open_blocklists",
        "src.utils.batch_api",
        "src.utils.credit_hold",
        "src.utils.id_aliases",
        "src.utils.find_queue",
        "src.utils.round_approval",
        "src.extraction.corpus_links",
        "src.extraction.map_depicted",
        "src.extraction.map_finds",
        "src.enrichment.copy_issues",
        "src.enrichment.fetch_review",
        "src.enrichment.acquisition_fetchers",
        "src.enrichment.bibliography_finds",
        "src.enrichment.find_recheck",
        "src.enrichment.nara_pull_list",
    ):
        monkeypatch.setattr(f"{name}.observe_error", fake)
    return seen


def _one(calls, scope, event):
    hits = [c for c in calls if c[0] == scope and c[1] == event]
    assert hits, f"no {scope}.{event} in {[c[:2] for c in calls]}"
    kw = hits[0][2]
    assert kw.get("note", "").strip(), "an error must say what to do"
    return kw


def test_stop_cause_stops_are_not_escalated_twice(calls):
    from src.utils import stop_cause
    from src.utils.grok_models import GrokFundsExhausted, GrokUnreachable

    def funds():
        raise GrokFundsExhausted("402")

    def down():
        raise GrokUnreachable("dns")

    assert stop_cause.run_main(funds) == stop_cause.EXIT_FUNDING
    assert stop_cause.run_main(down) == stop_cause.EXIT_CONNECTIVITY
    stops = [c for c in calls if c[:2] == ("phase", "stopped")]
    assert [c[2]["cause"] for c in stops] == ["funding", "connectivity"]
    for _, _, kw in stops:  # the exit code makes ecs_entrypoint._notify_failure alert
        assert kw["escalate"] is False and kw["note"].strip()


def test_grok_run_stopped_is_not_escalated_and_has_a_note(calls, monkeypatch):
    from src.utils import grok_models

    monkeypatch.setattr(grok_models, "_stopped", {})
    with pytest.raises(grok_models.GrokUnreachable):
        grok_models.stop_run(grok_models.GrokUnreachable, "here", "no route")
    kw = _one(calls, "grok", "run_stopped")
    assert kw["escalate"] is False and kw["kind"] == "GrokUnreachable"


def test_model_unavailable_escalates_with_a_note(calls, monkeypatch):
    from src.utils import grok_models

    monkeypatch.setattr(grok_models, "_stopped", {})
    monkeypatch.setattr(grok_models, "_alerted", set())
    monkeypatch.setattr(observe, "publish_alert", lambda *a, **k: True)
    for served, detail in (("", ""), ("other", ""), ("", "404")):
        with pytest.raises(grok_models.GrokModelUnavailable):
            grok_models.model_unavailable("grok-x", "w", served, detail)
    kws = [c[2] for c in calls if c[1] == "model_unavailable"]
    assert kws and all(k["note"].strip() and "escalate" not in k for k in kws)


def test_id_aliases_refusal_is_an_error_with_note(calls):
    from src.utils import id_aliases

    assert id_aliases.record("people", "x", ULID_A, "t") is False
    kw = _one(calls, "id_aliases", "refused")
    assert kw["entity"] == "people" and kw["old"] == "x"


def test_find_queue_bad_provider_and_entity_without_id(calls):
    from src.utils import find_queue

    assert find_queue._refusal("nope", "ok", "https://example.org/") is None
    assert _one(calls, "find_queue", "bad_provider")["provider"] == "nope"
    assert find_queue.entity_origin("person", {"name": "X"}, "q") is None
    assert _one(calls, "find_queue", "entity_without_id")["entity"] == "person"


def test_round_approval_unreadable_uses_non_colliding_field(calls, monkeypatch):
    from src.utils import round_approval

    table = MagicMock()
    table.get_item.side_effect = OSError("x")
    monkeypatch.setattr(round_approval, "_table", lambda: table)
    assert round_approval.approved_extra("phase3", "Book") == 0
    kw = _one(calls, "batch", "approval_unreadable")
    assert kw["approval_scope"] == "Book" and kw["phase"] == "phase3"


def test_credit_hold_invalid_hold_is_an_error(calls):
    from src.utils import credit_hold

    table = MagicMock()
    table.get_item.return_value = {"Item": {"holds": {"forged": "{not json"}}}
    assert credit_hold.held_requests(table, {}) == {}
    kw = _one(calls, "credit", "hold_invalid")
    assert kw["id"] == "forged" and "holds.forged" in kw["note"]


def test_batch_align_mixed_ids_is_an_error(calls):
    from src.utils import batch_api

    class R:
        def __init__(self, i):
            self.request_id = i

    out = batch_api.align_by_request_id(
        [("a", None), ("b", None)], [R("a"), R("a")], batch_id="bid"
    )
    assert [r.request_id for r in out] == ["a", "b"]
    kw = _one(calls, "batch", "align")
    assert kw["batch"] == "bid" and kw["results"] == 2


def test_find_pages_write_failure_is_an_error(calls, monkeypatch):
    from src.utils import find_pages

    monkeypatch.setattr(find_pages.time, "sleep", lambda s: None)

    def boom():
        raise OSError("s3")

    assert find_pages._with_retry("page", boom) is False
    kw = _one(calls, "find_pages", "write_failed")
    assert kw["what"] == "page" and kw["err"] == "OSError"


def test_map_finds_draft_invalid_uses_fetch_event_id(calls):
    from src.extraction import map_finds

    map_finds._bad({"fetch_event_id": "ev1"}, "why")
    kw = _one(calls, "map_finds", "draft_invalid")
    assert kw["fetch_event_id"] == "ev1" and "why" in kw["note"]


def test_corpus_links_write_failed_event_name(calls):
    from src.extraction import corpus_links

    corpus_links._write_failed("write", "corpus-links/x", OSError("e"))
    kw = _one(calls, "corpus_links", "write_failed")
    assert kw["err"] == "OSError"


def test_merge_pointer_refused_is_an_error(calls, monkeypatch):
    import src.dedup.merge as mod

    seen = []
    monkeypatch.setattr(mod, "observe_error", lambda s, e, **k: seen.append((s, e, k)))
    assert mod.store_merge_pointer("people", ULID_A, "not-a-ulid", "t") is False
    assert seen and seen[0][:2] == ("dedup", "merge_pointer_refused")
    assert seen[0][2]["note"].strip()


def _event_file(tmp_path, refs):
    f = tmp_path / "ch1-event.json"
    f.write_text(
        json.dumps(
            {
                "Event": {
                    "EventID": ULID_A,
                    "Sub-events": [{"Sub-eventID": ULID_B, "people": refs}],
                }
            }
        )
    )
    return f


def test_rebase_repoints_under_lock_and_leaves_untouched_files_lockless(tmp_path):
    from src.dedup.merge import _rebase_event_file

    f = _event_file(tmp_path, [ULID_C, ULID_C])
    assert _rebase_event_file(f, ULID_C, ULID_A, "people") == 2
    refs = json.loads(f.read_text())["Event"]["Sub-events"][0]["people"]
    assert refs == [ULID_A]  # both were the merged-away id: the survivor is listed once
    other = tmp_path / "o-event.json"
    other.write_text(f.read_text())
    before = {p.name for p in tmp_path.iterdir()}
    assert (
        _rebase_event_file(other, "01HX7YZABCDEFGHJKMNPQRSTVZ", ULID_A, "people") == 0
    )
    assert {
        p.name for p in tmp_path.iterdir()
    } == before  # no .lock sidecar for a no-op


def test_rebase_of_a_corrupt_event_file_is_an_error_not_a_crash(tmp_path):
    from src.dedup.merge import _rebase_event_file

    f = tmp_path / "ch1-event.json"
    f.write_text("{not json")
    assert _rebase_event_file(f, ULID_C, ULID_A, "people") == 0
    assert f.read_text() == "{not json"


def test_loop_and_table_failures_are_errors(calls, monkeypatch, tmp_path):
    from src.enrichment import copy_issues, nara_pull_list
    from src.utils import open_blocklists, pending_queue, run_scope

    assert copy_issues.notes_by_record(None, rows=[{"note_id": "n"}]) == {}
    assert _one(calls, "copy_issues", "row_invalid")["note_id"] == "n"
    assert nara_pull_list.scan_bindings(None, rows=[{"slug": "s"}]) == {}
    assert _one(calls, "nara_pull", "scan_row_invalid")["slug"] == "s"

    monkeypatch.setattr(
        open_blocklists, "_refresh", lambda force: (_ for _ in ()).throw(OSError("x"))
    )
    assert open_blocklists.refresh() == 0
    assert _one(calls, "open_blocklists", "refresh_failed")["err"] == "OSError"

    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert run_scope.record_scope(blocker, "Book", 3) is False
    kw = _one(calls, "run_scope", "record")
    assert kw["book"] == "Book"

    table = MagicMock()
    table.update_item.side_effect = [
        {"Attributes": {"attempts": 9}},
        OSError("x"),
    ]
    assert pending_queue.RESUME_COMMAND

"""Phase 3 fires what each step queued when the step ends, and goes on (owner 2026-12-14: "these
jobs need to be batched"; "I don't care how many rounds"; "stop it and fix it"; "as they
accumulate, we should be submitting more").

Before: every request of the whole pass waited in one collector until the pass ended, so a run
that stopped mid-pass (2026-12-14 15:05Z, 1,373 queued checks) submitted nothing. Now a step that
leaves ``batch.min_requests`` or more queued is a round of its own, submitted WITHOUT waiting
(``fire_round`` / ``GrokClient.fire_batch``): later steps' batches go out while earlier ones are
still answered. A request already in a fired batch is never queued (paid) again; the poller
retrieves each batch, and the LAST one answered resumes the run (``ecs_entrypoint``).
"""

import ast
import json
import types
from pathlib import Path
from unittest import mock

import pytest

import phase3_enrich_data as P
from src.utils import batch_rounds, job_queue, round_approval
from src.utils.batch_api import BatchCollector, BatchRequest
from src.utils.batch_rounds import HANDED_OFF_EXIT, round_of

ROOT = Path(__file__).resolve().parent.parent


class FireGrok:
    """``fire_batch`` records what it submitted and restarts the collector (never waits)."""

    def __init__(self):
        self.batch_mode = True
        self._batch_collector = BatchCollector()
        self.submitted = []
        self.forgot = 0

    def fire_batch(self, batch_name, on_fired=None):
        self.submitted.append(
            (batch_name, [r.request_id for r in self._batch_collector.requests])
        )
        self._batch_collector = BatchCollector()
        self.batch_mode = True
        batch_id = f"batch-{len(self.submitted)}"
        if on_fired is not None:
            on_fired(batch_id, batch_name)
        return [batch_id]

    def forget_awaiting(self):
        self.forgot += 1


def _q(grok, *keys):
    for k in keys:
        grok._batch_collector.add(
            BatchRequest(k, [{"role": "user", "content": k}], "m", 0.1, "places")
        )


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("BATCH_ROUND_START", raising=False)
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(batch_rounds, "publish_alert", lambda s, m: None)
    monkeypatch.setattr(round_approval, "approved_extra", lambda phase, scope: 0)
    marked = []
    monkeypatch.setattr(
        job_queue, "update_job_status", lambda b, s: marked.append((b, s))
    )
    return marked


def _batches(grok, config=None, min_requests=2):
    rounds = P.new_rounds(config or {})
    return rounds, P.StepBatches(grok, rounds, min_requests)


# --- fire and go on ----------------------------------------------------------------------------


def test_a_step_fires_its_batch_hands_it_to_the_poller_and_goes_on(_env):
    grok = FireGrok()
    _, sb = _batches(grok)
    _q(grok, "a", "b", "c")
    sb.after_step("openserp_people", 3)
    name, ids = grok.submitted[0]
    assert ids == ["a", "b", "c"] and "-openserp_people-r1-3reqs" in name
    assert round_of(name) == 1  # a resumed run continues the count from it
    assert _env == [
        ("batch-1", "pending")
    ]  # the poller's at once, not at the task's end
    assert grok.batch_mode and grok._batch_collector.requests == []  # keeps collecting
    assert sb.fired == ["batch-1"] and sb.enriched == 3


def test_batches_accumulate_while_earlier_ones_are_answered():
    """The owner's point: as requests accumulate, more batches go out - one per step that
    queued enough, none waiting for another."""
    grok = FireGrok()
    _, sb = _batches(grok)
    for step, keys in (
        ("openserp_people", ["p1", "p2"]),
        ("openserp_equipment", ["e1", "e2", "e3"]),
        ("openserp_groups", ["g1", "g2"]),
    ):
        _q(grok, *keys)
        sb.after_step(step, 0)
    assert [ids for _, ids in grok.submitted] == [
        ["p1", "p2"],
        ["e1", "e2", "e3"],
        ["g1", "g2"],
    ]
    assert [round_of(n) for n, _ in grok.submitted] == [1, 2, 3]
    assert sb.fired == ["batch-1", "batch-2", "batch-3"]  # all three out at once


def test_fewer_than_min_requests_wait_for_the_next_step():
    grok = FireGrok()
    _, sb = _batches(grok, min_requests=3)
    _q(grok, "a")
    sb.after_step("people_groups", 0)
    assert not grok.submitted and len(grok._batch_collector.requests) == 1
    _q(grok, "b", "c")
    sb.after_step("places", 0)
    assert grok.submitted[0][1] == ["a", "b", "c"]  # carried, then batched together


def test_nothing_happens_outside_batch_mode():
    grok = FireGrok()
    grok.batch_mode, grok._batch_collector = False, None
    _, sb = _batches(grok)
    sb.after_step("places", 1)
    assert not grok.submitted


def test_a_step_label_can_never_fake_a_round_number():
    grok = FireGrok()
    rounds, _ = _batches(grok)
    rounds.admit([BatchRequest("a", [], "m", 0.1, "places")], grok)
    _q(grok, "a")
    P.fire_round(grok, rounds, label="Odd-r99-Step")
    assert round_of(grok.submitted[0][0]) == 1


# --- the end of a pass -------------------------------------------------------------------------


def _rounds_run(tmp_path, monkeypatch, grok, sb, rounds, passes, unanswered=()):
    passes = iter(passes)

    def steps(args, cfg, g, stats, workers, step_batches=None):
        _q(g, *next(passes, []))
        step_batches.after_step("places", 1)
        return 1

    monkeypatch.setattr(P, "_run_enrichment_steps", steps)
    waited = []

    def wait(ids, minutes):
        waited.append(list(ids))
        return [b for b in ids if b in unanswered]

    monkeypatch.setattr(P, "wait_for_fired", wait)
    out = P._run_batch_rounds(
        types.SimpleNamespace(output_dir=tmp_path), {}, grok, {}, 1, 1, rounds, sb
    )
    return out, waited


def test_answered_batches_let_the_next_pass_run_in_the_task(tmp_path, monkeypatch):
    grok = FireGrok()
    rounds, sb = _batches(grok)
    _q(grok, "a", "b")
    sb.after_step("places", 1)  # the first pass (main) fired one
    out, waited = _rounds_run(
        tmp_path, monkeypatch, grok, sb, rounds, [["x1", "x2"], []]
    )
    assert out == (3, None)
    assert waited == [
        ["batch-1"],
        ["batch-2"],
    ]  # each pass's batches, then the next pass
    assert [ids for _, ids in grok.submitted] == [["a", "b"], ["x1", "x2"]]


def test_a_pass_ends_by_firing_its_remainder_too(tmp_path, monkeypatch):
    monkeypatch.setenv("BATCH_MIN_REQUESTS", "1")
    grok = FireGrok()
    rounds, sb = _batches(grok, min_requests=5)
    _q(grok, "a")  # fewer than the step minimum: left for the end of the pass
    sb.after_step("places", 0)
    out, _ = _rounds_run(tmp_path, monkeypatch, grok, sb, rounds, [[]])
    assert out[1] is None and grok.submitted[0][1] == ["a"]
    assert "-r1-1reqs" in grok.submitted[0][0] and "places" not in grok.submitted[0][0]


def test_batches_not_answered_in_time_are_all_left_to_the_poller(tmp_path, monkeypatch):
    grok = FireGrok()
    rounds, sb = _batches(grok)
    for step in ("openserp_people", "openserp_places"):
        _q(grok, f"{step}1", f"{step}2")
        sb.after_step(step, 0)
    (enriched, stop), _ = _rounds_run(
        tmp_path,
        monkeypatch,
        grok,
        sb,
        rounds,
        [],
        unanswered=("batch-1", "batch-2"),
    )
    results = json.loads((tmp_path / ".phase_results.json").read_text())
    assert stop == HANDED_OFF_EXIT
    assert results["fired_batches"] == ["batch-1", "batch-2"]
    assert results["pending_batch"] == "batch-2"
    assert (
        round_of(results["pending_batch_name"]) == 2
    )  # named: the log shows its round


def test_the_round_cap_still_guards_against_a_runaway(tmp_path):
    grok = FireGrok()
    rounds, sb = _batches(grok, config={"batch": {"phase3_max_rounds": 1}})
    _q(grok, "a", "b")
    sb.after_step("people_groups", 0)
    _q(grok, "c", "d")
    with pytest.raises(P.RoundsOverCap):
        sb.after_step("places", 0)
    assert len(grok.submitted) == 1  # no spend past the cap
    code = P._stopped_early(
        types.SimpleNamespace(output_dir=tmp_path),
        0,
        {},
        P.RoundsOverCap("places"),
        rounds,
        sb.fired,
    )
    results = json.loads((tmp_path / ".phase_results.json").read_text())
    assert code == 1 and "over cap (1)" in results["incomplete"]
    assert results["fired_batches"] == ["batch-1"]  # still the poller's: not lost


def test_phase3_has_its_own_high_round_cap():
    assert P.new_rounds({}).cap == P.DEFAULT_PHASE3_MAX_ROUNDS == 100
    assert (
        P.new_rounds({"batch": {"max_rounds": 8}}).cap == 100
    )  # Phase 2's cap is not it
    assert P.new_rounds({"batch": {"phase3_max_rounds": 40}}).cap == 40


def test_waiting_for_fired_batches_reads_their_job_rows(monkeypatch):
    rows = {"b1": "pending", "b2": "retrieved"}
    monkeypatch.setattr(
        job_queue, "job_statuses", lambda ids: {b: rows[b] for b in ids}
    )
    sleeps = []
    monkeypatch.setattr(
        P.time, "sleep", lambda s: sleeps.append(s) or rows.update(b1="retrieved")
    )
    assert P.wait_for_fired(["b1", "b2"], minutes=5) == []
    assert sleeps  # waited once, then all were in
    rows["b1"] = "pending"
    assert P.wait_for_fired(["b1", "b2"], minutes=0) == ["b1"]
    monkeypatch.setattr(
        job_queue, "job_statuses", lambda ids: (_ for _ in ()).throw(OSError("x"))
    )
    assert P.wait_for_fired(["b1"], minutes=5) == ["b1"]  # unreadable: the poller's


# --- every step reports, and the OpenSERP metrics survive a stop ------------------------------


def test_only_run_step_runs_a_step_so_every_step_reports():
    """Every step goes through ``_run_step`` (the hook): ``run_enrichment_step`` is called
    nowhere else, and the two geocode passes (their own stats) report via ``_after_step``.
    """
    tree = ast.parse((ROOT / "phase3_enrich_data.py").read_text())
    callers = {
        f.name
        for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef)
        for n in ast.walk(f)
        if isinstance(n, ast.Call)
        and getattr(n.func, "id", "") == "run_enrichment_step"
    }
    assert callers == {"_run_enrichment_steps", "_run_step"}  # the hook, nested in it
    src = (ROOT / "phase3_enrich_data.py").read_text()
    import re

    reported = re.findall(r'_after_step\(\s*_?run_step,\s*"(\w+)"', src)
    assert reported == ["geocode", "geocode_new_places"]


def test_a_step_run_outside_run_step_still_reports():
    seen = []
    run_step = types.SimpleNamespace(after_step=lambda name, n: seen.append((name, n)))
    P._after_step(run_step, "geocode", 4)
    P._after_step(object(), "geocode", 4)  # no step batches: nothing to report to
    assert seen == [("geocode", 4)]


def test_the_openserp_metrics_are_written_when_a_step_round_stops_the_run(
    monkeypatch, tmp_path
):
    from src.enrichment import openserp_enrichment as oe

    written = []
    monkeypatch.setattr(oe, "reset_metrics", lambda: None)
    monkeypatch.setattr(oe, "write_metrics", lambda d: written.append(d))
    monkeypatch.setattr(P, "_openserp_fill_decision", lambda a, c: None)
    monkeypatch.setattr(P, "_openserp_waits_for_workers", lambda: False)
    monkeypatch.setattr(P, "_update_lock_status", lambda s: None)

    def stops(*a, **k):
        raise P.RoundsOverCap("openserp_people")

    monkeypatch.setattr(P, "_run_openserp_entity_steps", stops)
    with pytest.raises(P.RoundsOverCap):
        P._run_openserp_enrichment(
            types.SimpleNamespace(output_dir=tmp_path), {}, object(), None
        )
    assert written == [tmp_path]


# --- the client: fire_batch and never paying twice --------------------------------------------


def _client(tmp_path, monkeypatch):
    import src.grok_client as gc
    from src.utils.cache_backend import DiskCacheBackend

    monkeypatch.setenv("GROK_API_KEY", "test-not-a-key")
    monkeypatch.setenv("BATCH_MIN_REQUESTS", "1")
    client = gc.GrokClient(DiskCacheBackend(tmp_path / "c"), batch_mode=True)
    client.cache_dir = tmp_path
    return client


def test_fire_batch_submits_every_part_without_waiting_and_remembers_them(
    tmp_path, monkeypatch
):
    from src.utils.batch_api import BatchPending

    client = _client(tmp_path, monkeypatch)
    for k in ("k1", "k2", "k3"):
        client._batch_collector.add(BatchRequest(k, [], "m", 0.1, "places"))
    part1, part2 = BatchCollector(), BatchCollector()
    part1.add(BatchRequest("k1", [], "m", 0.1, "places"))
    for k in ("k2", "k3"):
        part2.add(BatchRequest(k, [], "m", 0.1, "places"))
    waits = []

    def one(name, wait):
        waits.append(wait)
        raise BatchPending(f"b-{len(waits)}", name)

    split = types.SimpleNamespace(parts=[part1, part2], oversized=[])
    with (
        mock.patch.object(BatchCollector, "split", return_value=split),
        mock.patch.object(client, "_submit_one_batch", side_effect=one),
    ):
        assert client.fire_batch("phase3-BookA-places-r1-3reqs") == ["b-1", "b-2"]
    assert waits == [0.0, 0.0]  # never waited; the second part went out too
    assert client._awaiting_ids == {"k1", "k2", "k3"}
    assert client.batch_mode and len(client._batch_collector) == 0  # collects on


def test_a_request_already_in_a_fired_batch_is_not_queued_again(tmp_path, monkeypatch):
    import src.grok_client as gc

    client = _client(tmp_path, monkeypatch)
    client._awaiting_ids.add("ck-1")
    with pytest.raises(gc.BatchModeCollecting):
        client._queue_messages(
            [{"role": "user", "content": "q"}], ("q", None), 0.1, "places", "ck-1", "m"
        )
    assert len(client._batch_collector) == 0  # waits for its answer, never paid twice
    with pytest.raises(gc.BatchModeCollecting):
        client._queue_messages(
            [{"role": "user", "content": "q"}], ("q", None), 0.1, "places", "ck-2", "m"
        )
    assert len(client._batch_collector) == 1  # a new request is queued as before


def test_a_later_part_failing_never_loses_an_earlier_paid_one(
    _env, tmp_path, monkeypatch
):
    """Part 1 of a split round is handed off, part 2's submit fails (an outage, the credit gate):
    part 1 is already the poller's and in ``fired``, so the stop names it."""
    from src.utils.batch_api import BatchPending

    client = _client(tmp_path, monkeypatch)
    for k in ("k1", "k2"):
        client._batch_collector.add(BatchRequest(k, [], "m", 0.1, "places"))
    part1, part2 = BatchCollector(), BatchCollector()
    part1.add(BatchRequest("k1", [], "m", 0.1, "places"))
    part2.add(BatchRequest("k2", [], "m", 0.1, "places"))
    calls = []

    def one(name, wait):
        calls.append(name)
        if len(calls) == 1:
            raise BatchPending("b-1", name)
        raise RuntimeError("xAI down")

    rounds, sb = _batches(client)
    split = types.SimpleNamespace(parts=[part1, part2], oversized=[])
    with (
        mock.patch.object(BatchCollector, "split", return_value=split),
        mock.patch.object(client, "_submit_one_batch", side_effect=one),
        pytest.raises(RuntimeError),
    ):
        sb.after_step("openserp_places", 0)
    assert sb.fired == ["b-1"] and ("b-1", "pending") in _env


def test_a_failed_batchs_requests_may_be_asked_again_once_all_are_settled(
    tmp_path, monkeypatch
):
    """``wait_for_fired`` counts a failed batch as settled: no answer came, so the next pass must
    be able to queue its requests again (the round cap and max_request_attempts bound it).
    """
    grok = FireGrok()
    rounds, sb = _batches(grok)
    _q(grok, "a", "b")
    sb.after_step("places", 1)
    _rounds_run(tmp_path, monkeypatch, grok, sb, rounds, [[]])
    assert grok.forgot == 1  # cleared before the next pass


def test_the_awaiting_set_is_cleared_by_the_client(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    client._awaiting_ids.update({"a", "b"})
    client.forget_awaiting()
    assert client._awaiting_ids == set()

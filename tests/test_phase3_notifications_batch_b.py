"""Phase 3 notification fixes, batch B (2026-12-13).

#3  the completion notice is a real run summary (duration, Grok spend, degraded / skipped counts,
    URL finds, held, one Next line) and claims a clean run only when the counts prove it.
#4  the "enrichment in progress" message is gone; the trigger's launch notice carries the attempt
    number and, on a relaunch, why the book stopped before. It goes through publish_alert.
#7  repeating per-item warnings that cost Grok (map vision errors, caption failures) are one line.
#11 search degradation counts reach the completion notice and the failure notice of a search stop.
A   observe: secrets are masked before a note is cut; an empty note falls back to err= / error=.
"""

import json
import os
import time
from unittest import mock

import pytest
import requests

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import ecs_entrypoint as ee  # noqa: E402
from src.utils import observe as obs  # noqa: E402
from src.utils import phase3_summary as ps  # noqa: E402
from src.utils import stop_cause  # noqa: E402

P3 = "src/phases/phase3_enrich.py"

SEARCH = {
    "queries_issued": 340,
    "queries_degraded": 12,
    "queries_timeout": 3,
    "queries_deferred": 4,
    "entities_deferred": 2,
    "entities_unavailable": 0,
    "goto_second_pass_resolved": 5,
    "goto_still_not_ready": 1,
    "breaker_opened": 1,
    "pages_grade_1": 10,
    "pages_grade_2": 5,
    "pages_grade_3": 0,
    "pages_grade_4": 1,
    "pages_grade_5": 0,
    "pages_unreliable": 2,
}
CLEAN_SEARCH = {k: 0 for k in SEARCH} | {"queries_issued": 340, "pages_grade_1": 9}
STATS = {
    "people": {"enriched": 40},
    "places": {"enriched": 12, "attempted": 14, "not_found": 2, "errors": 0},
}


@pytest.fixture(autouse=True)
def _fresh_counts():
    obs.reset_counted_warnings()
    yield
    obs.reset_counted_warnings()


# --- phase3_summary: pure functions --------------------------------------------------------------


def test_duration_and_subject():
    assert ps.duration_text(3 * 3600 + 7 * 60 + 59) == "3:07"
    assert ps.duration_text(-5) == "0:00"
    assert (
        ps.subject("Patton", 5.6, 13 * 3600 + 46 * 60)
        == "Phase 3 complete — Patton ($5.60, 13:46)"
    )
    assert ps.subject("Patton", None, 60) == "Phase 3 complete — Patton (n/a, 0:01)"


def test_spend_is_the_balance_fall_and_never_negative():
    assert ps.spend_usd(89.35, 84.4) == 4.95
    assert ps.spend_usd(80.0, 90.0) is None  # a top-up mid-run: not a spend
    assert ps.spend_usd(None, 84.4) is None
    assert ps.spend_usd(89.0, None) is None


def test_search_line_reports_degraded_timeouts_breaker_and_grades():
    line = ps.search_line(SEARCH)
    assert line.startswith("Search: 12 of 340 queries degraded")
    for part in (
        "3 OpenSERP timeouts",
        "1 breaker opens",
        "4 queries deferred",
        "2 entities deferred",
        "5 held answers resolved in the second pass",
        "1 links still not ready",
        "2 pages judged unreliable",
        "pages by reliability grade 1:10 2:5 4:1",
    ):
        assert part in line


def test_search_line_leaves_zeros_out_and_is_empty_without_counts():
    assert ps.search_line(CLEAN_SEARCH) == (
        "Search: 0 of 340 queries degraded, pages by reliability grade 1:9"
    )
    assert ps.search_line({}) == ""
    assert ps.search_line(None) == ""


def test_warning_lines_name_count_and_error_types():
    lines = ps.warning_lines(
        {
            "map_link.vision_error": {"TypeError": 29, "ValueError": 1},
            "images.caption_failed": {"Timeout": 2},
        }
    )
    assert lines == [
        "map vision errors: 30 (TypeError, ValueError); asked again next run",
        "image caption failures: 2 (Timeout); asked again next run",
    ]
    assert ps.warning_lines({}) == [] and ps.warning_lines(None) == []


def test_snapshot_reads_the_counted_warnings_of_this_process():
    for _ in range(3):
        obs.observe_warn_counted(
            "map_link", "vision_error", key=("TypeError",), every=1, note="n"
        )
    obs.observe_warn_counted("images", "caption_failed", key=("Timeout",), note="n")
    with mock.patch.object(ps, "search_counts", return_value={"queries_issued": 1}):
        snap = ps.snapshot()
    assert snap["warnings"] == {
        "map_link.vision_error": {"TypeError": 3},
        "images.caption_failed": {"Timeout": 1},
    }
    assert snap["search"] == {"queries_issued": 1}


def test_search_counts_come_from_the_openserp_metrics():
    from src.enrichment import openserp_enrichment as oe

    oe.reset_metrics()
    oe._metric("queries_issued", 7)
    oe._metric("queries_degraded", 2)
    counts = ps.search_counts()
    assert counts["queries_issued"] == 7 and counts["queries_degraded"] == 2
    assert set(counts) == set(ps.SEARCH_KEYS)
    oe.reset_metrics()


def _results(**over):
    base = {
        "source_stats": STATS,
        "errored_sources": [],
        "pending_sources": [],
        "run_summary": {"search": CLEAN_SEARCH, "warnings": {}},
    }
    return base | over


def test_clean_run_requires_counts_that_prove_it():
    assert ps.clean_run(_results()) is True


@pytest.mark.parametrize(
    "results",
    [
        {},  # nothing read: nothing proven
        _results(source_stats={}),
        _results(run_summary={}),  # no search counts
        _results(errored_sources=["people"]),
        _results(pending_sources=["places"]),
        _results(
            run_summary={
                "search": CLEAN_SEARCH,
                "warnings": {"map_link.vision_error": {"TypeError": 1}},
            }
        ),
        _results(
            run_summary={
                "search": CLEAN_SEARCH,
                "warnings": {"map_features.vision_error": {"X": 2}},
            }
        ),
        _results(
            run_summary={
                "search": CLEAN_SEARCH,
                "warnings": {"images.caption_failed": {"X": 1}},
            }
        ),
        _results(source_stats={"people": {"status": "error"}}),
        _results(run_summary={"search": CLEAN_SEARCH | {"queries_degraded": 1}}),
        _results(run_summary={"search": CLEAN_SEARCH | {"entities_deferred": 1}}),
        _results(run_summary={"search": CLEAN_SEARCH | {"goto_still_not_ready": 1}}),
        _results(run_summary={"search": CLEAN_SEARCH | {"breaker_opened": 1}}),
    ],
)
def test_any_gap_means_no_clean_claim(results):
    assert ps.clean_run(results) is False


def test_non_dict_source_stats_values_do_not_crash_clean_run():
    assert ps.clean_run(_results(source_stats={"people": 5, "places": None})) is True
    assert (
        ps.clean_run(_results(source_stats={"people": 5, "x": {"status": "error"}}))
        is False
    )


def test_the_clean_sentence_names_what_clean_run_checks():
    claim = ee._result_claim(_results())
    for word in ("vision errors", "caption failures", "step errors", "breaker"):
        assert word in claim


def test_a_balance_that_rose_is_not_a_spend():
    assert ps.spend_usd(80.0, 100.0) is None  # a top-up in the window
    assert ps.spend_usd(80.0, 80.0) == 0.0


def test_the_notice_says_why_spend_is_n_a(notice, monkeypatch):
    monkeypatch.setattr(ee, "_grok_spend", lambda: None)
    _subject, body = notice(GAPPY)
    assert "Grok spend: n/a" in body and "ROSE" in body
    assert (
        "all tasks in this window" in body and "billed later are not included" in body
    )


def test_held_is_no_because_only_a_complete_run_sends_this_notice(notice, monkeypatch):
    _s, body = notice(GAPPY)
    assert "Held: no" in body
    ee.publish_alert.reset_mock()
    ee._notify_complete(P3, "held")  # a held book: its own alert, no completion notice
    ee.publish_alert.assert_not_called()


def test_phase_section_never_builds_phase3():
    assert ee._build_phase_section(P3) == ""


# --- #3 / #7 / #11 the completion notice ---------------------------------------------------------


@pytest.fixture
def notice(monkeypatch, tmp_path):
    """Run ``_notify_complete`` for Phase 3 against a results file; returns (subject, body)."""
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:topic")
    monkeypatch.setenv("BOOK_NAME", "USA-E-XChannel")
    monkeypatch.setenv("URL_REVIEW_URL", "https://review.example/urls")
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    monkeypatch.setattr(ee, "_av_section", lambda: "\n\nAV: 2 scanned, 0 infected")
    monkeypatch.setattr(ee, "_grok_spend", lambda: 5.6)
    monkeypatch.setattr(ee, "_pending_url_finds", lambda: 3)
    monkeypatch.setattr(ee, "_TASK_START_TS", time.time() - (13 * 3600 + 46 * 60 + 5))
    pub = mock.Mock(return_value=True)
    monkeypatch.setattr(ee, "publish_alert", pub)

    def run(results):
        (tmp_path / "output").mkdir(exist_ok=True)
        (tmp_path / "output" / ".phase_results.json").write_text(json.dumps(results))
        pub.reset_mock()
        ee._notify_complete(P3, ee._OUTCOME_COMPLETE)
        return pub.call_args.args[0], pub.call_args.args[1]

    return run


GAPPY = {
    "enriched": 52,
    "entity_counts": {"people": 40, "places": 12},
    "source_stats": STATS,
    "errored_sources": [],
    "pending_sources": [],
    "run_summary": {
        "search": SEARCH,
        "warnings": {"map_link.vision_error": {"TypeError": 30}},
    },
}


def test_subject_has_book_spend_and_duration(notice):
    subject, _ = notice(GAPPY)
    assert subject == "WWII Pipeline: Phase 3 complete — USA-E-XChannel ($5.60, 13:46)"


def test_the_body_is_a_run_summary_and_prints_a_sample(notice, capsys):
    subject, body = notice(GAPPY)
    print("\nSUBJECT:", subject, "\n" + body)
    assert "Duration: 13:46 (this task). Grok spend: $5.60" in body
    assert "Degraded / skipped: Search: 12 of 340 queries degraded" in body
    assert (
        "Degraded / skipped: map vision errors: 30 (TypeError); asked again next run"
        in body
    )
    assert "URL finds awaiting review: 3" in body
    assert "Held: no" in body
    assert "AV: 2 scanned, 0 infected" in body
    assert "✓ people: 40" in body  # the per-source lines stay
    assert body.rstrip().endswith(
        "Next: review 3 URL find(s): https://review.example/urls"
    )


def test_the_hard_coded_claims_are_gone(notice):
    _, body = notice(GAPPY)
    assert "All entities enriched" not in body
    assert "Enrichment steps completed" not in body
    assert "finished WITH GAPS" in body and "Result: clean" not in body


def test_a_clean_run_says_so_and_next_is_none_without_finds(notice, monkeypatch):
    monkeypatch.setattr(ee, "_pending_url_finds", lambda: 0)
    _, body = notice(GAPPY | {"run_summary": {"search": CLEAN_SEARCH, "warnings": {}}})
    assert "Result: clean." in body and "WITH GAPS" not in body
    assert "Search: 0 of 340 queries degraded" in body  # always shown: it is the proof
    assert "asked again next run" not in body
    assert body.rstrip().endswith("Next: none")


def test_unreadable_results_prove_nothing(notice, monkeypatch, tmp_path):
    notice(GAPPY)
    (tmp_path / "output" / ".phase_results.json").unlink()
    ee.publish_alert.reset_mock()
    ee._notify_complete(P3, ee._OUTCOME_COMPLETE)
    body = ee.publish_alert.call_args.args[1]
    assert "nothing is proven" in body and "Result: clean" not in body


def test_unknown_spend_and_url_count_are_said(notice, monkeypatch):
    monkeypatch.setattr(ee, "_grok_spend", lambda: None)
    monkeypatch.setattr(ee, "_pending_url_finds", lambda: None)
    subject, body = notice(GAPPY)
    assert "(n/a, 13:46)" in subject
    assert "Grok spend: n/a" in body
    assert "URL finds awaiting review: unknown" in body
    assert "Next: open the URL Review UI" in body


def test_other_phases_keep_their_subject(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:topic")
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    monkeypatch.setattr(ee, "_av_section", lambda: "")
    pub = mock.Mock(return_value=True)
    monkeypatch.setattr(ee, "publish_alert", pub)
    ee._notify_complete("src/phases/phase1_parse.py")
    assert pub.call_args.args[0].startswith("WWII Pipeline: ")
    assert "Phase 3 complete" not in pub.call_args.args[0]


# --- the spend (balance fall) --------------------------------------------------------------------


def test_grok_spend_is_the_fall_from_the_start_balance(monkeypatch):
    from src.utils import grok_balance

    monkeypatch.setitem(ee._balance_start, "usd", 89.35)
    monkeypatch.setattr(grok_balance, "balance_usd", lambda: 84.4)
    assert ee._grok_spend() == 4.95


def test_grok_spend_is_none_without_a_start_balance(monkeypatch):
    monkeypatch.setitem(ee._balance_start, "usd", None)
    assert ee._grok_spend() is None


def test_an_unreadable_end_balance_gives_no_spend_and_says_so(monkeypatch):
    from src.utils import grok_balance

    def boom():
        raise grok_balance.BalanceUnreadable("connectivity", "timeout")

    monkeypatch.setitem(ee._balance_start, "usd", 89.0)
    monkeypatch.setattr(grok_balance, "balance_usd", boom)
    warn = mock.Mock()
    monkeypatch.setattr(ee, "observe_warn_counted", warn)
    assert ee._grok_spend() is None
    assert "balance" in warn.call_args.kwargs["note"]


def test_pending_url_finds_counts_or_says_unreadable(monkeypatch):
    from src.enrichment import fetch_review

    monkeypatch.setattr(fetch_review, "list_pending", lambda: [1, 2])
    assert ee._pending_url_finds() == 2

    def boom():
        raise OSError("s3")

    monkeypatch.setattr(fetch_review, "list_pending", boom)
    warn = mock.Mock()
    monkeypatch.setattr(ee, "observe_warn_counted", warn)
    assert ee._pending_url_finds() is None
    assert "URL Review UI" in warn.call_args.kwargs["note"]


# --- the phase writes the summary ----------------------------------------------------------------


def test_the_phase_results_carry_the_run_summary():
    import phase3_enrich_data as p3

    obs.observe_warn_counted(
        "map_link", "vision_error", key=("TypeError",), every=1, note="n"
    )
    summary = p3._run_summary()
    assert set(summary) == {"search", "warnings"}
    assert summary["warnings"]["map_link.vision_error"] == {"TypeError": 1}


def test_map_vision_errors_are_counted_as_they_are_logged():
    from src.extraction import map_link_source

    client = mock.Mock()
    client.extract_json_with_image.side_effect = TypeError("bad")
    for _ in range(3):
        assert (
            map_link_source._vision_depicted(client, "http://x/y.png", "t", {}, 5)
            is None
        )
    assert obs.counted_warning_totals("map_link", "vision_error") == {("TypeError",): 3}


def test_openserp_timeouts_are_counted(monkeypatch):
    from src.enrichment import openserp_enrichment as oe
    from src.utils import fetch_provenance

    oe.reset_metrics()

    def timeout(*a, **k):
        raise requests.exceptions.ReadTimeout("slow")

    monkeypatch.setattr(fetch_provenance, "recorded_fetch", timeout)
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr(oe, "_breaker_record_failure", lambda: None)
    with pytest.raises(oe._SearchFailed):
        oe._live_search("Patton", "http://x", 5, 0, {})
    assert oe.get_metrics()["queries_timeout"] == 1
    assert oe.get_metrics()["queries_issued"] == 1
    oe.reset_metrics()


# --- #11 the stop sidecar and the failure notice -------------------------------------------------


def test_a_search_stop_records_the_counts(monkeypatch, tmp_path):
    from src.utils import grok_models

    sidecar = tmp_path / "stop.json"
    monkeypatch.setenv(stop_cause.STOP_DETAIL_ENV, str(sidecar))
    monkeypatch.setattr(ps, "search_counts", lambda: {"queries_degraded": 5})

    def main():
        raise grok_models.GrokUnreachable("openserp: 5 search answers in a row")

    assert stop_cause.run_main(main) == stop_cause.EXIT_CONNECTIVITY
    assert stop_cause.read_stop(sidecar)["detail"].startswith("openserp:")
    assert stop_cause.read_stop_search(sidecar) == {"queries_degraded": 5}


def test_a_grok_outage_records_no_search_counts(monkeypatch, tmp_path):
    from src.utils import grok_models

    sidecar = tmp_path / "stop.json"
    monkeypatch.setenv(stop_cause.STOP_DETAIL_ENV, str(sidecar))
    monkeypatch.setattr(ps, "search_counts", lambda: {"queries_degraded": 5})

    def main():
        raise grok_models.GrokUnreachable("api.x.ai: connection refused")

    stop_cause.run_main(main)
    assert stop_cause.read_stop_search(sidecar) == {}


def test_read_stop_search_survives_a_missing_or_bad_file(tmp_path):
    assert stop_cause.read_stop_search(tmp_path / "none") == {}
    bad = tmp_path / "bad.json"
    bad.write_text('{"search": 3}')
    assert stop_cause.read_stop_search(bad) == {}
    bad.write_text("not json")
    assert stop_cause.read_stop_search(bad) == {}


def test_the_failure_notice_names_the_search_health(monkeypatch, tmp_path):
    sidecar = tmp_path / "stop.json"
    monkeypatch.setenv(stop_cause.STOP_DETAIL_ENV, str(sidecar))
    stop_cause.record_stop("connectivity", "openserp: breaker open", search=SEARCH)
    monkeypatch.setattr(ee, "_STOP_DETAIL", sidecar)
    monkeypatch.setattr(ee, "_FIRST_ERROR", tmp_path / "none")
    section = ee._failure_cause_section()
    assert "Stop cause: connectivity - openserp: breaker open" in section
    assert "Search: 12 of 340 queries degraded" in section
    assert "1 breaker opens" in section and "3 OpenSERP timeouts" in section


def test_a_stop_without_search_counts_has_no_search_line(monkeypatch, tmp_path):
    sidecar = tmp_path / "stop.json"
    monkeypatch.setenv(stop_cause.STOP_DETAIL_ENV, str(sidecar))
    stop_cause.record_stop("funding", "xAI credit exhausted")
    monkeypatch.setattr(ee, "_STOP_DETAIL", sidecar)
    monkeypatch.setattr(ee, "_FIRST_ERROR", tmp_path / "none")
    assert "Search:" not in ee._failure_cause_section()


# --- #4 one start message ------------------------------------------------------------------------


def test_the_enrichment_started_message_is_gone():
    import phase3_enrich_data as p3

    assert not hasattr(p3, "_notify_enrichment_started")
    source = open(p3.__file__, encoding="utf-8").read()
    assert "enrichment in progress" not in source


@pytest.fixture
def th(monkeypatch):
    import lambda_handlers.trigger_handler as handler
    from src.utils import pending_queue

    monkeypatch.setenv("NOTIFICATION_TOPIC_ARN", "arn:topic")
    monkeypatch.setattr(handler, "_trigger_config", lambda: {})
    monkeypatch.setattr(handler, "_alert_dynamo", lambda: object())
    handler.state = {"exists": False, "attempts": 0, "cause": "", "reason": ""}
    monkeypatch.setattr(pending_queue, "book_state", lambda t, b: handler.state)
    pub = mock.Mock(return_value=True)
    monkeypatch.setattr(handler, "publish_alert", pub)
    handler.pub = pub
    return handler


def _enrich(th):
    return th.TASK_FAMILIES[th.PHASE3_TASK_DEF]


def test_attempt_is_the_count_before_this_launch_plus_one(th):
    """The trigger only launches: the task counts its own attempt at start
    (pending_queue.claim_attempt), so the row read here holds the PREVIOUS attempts and the
    launch notice's number is attempts + 1."""
    import inspect

    from src.utils import pending_queue

    assert "claim_attempt" not in inspect.getsource(th)
    for n in (0, 1, 2):
        th.state = {"exists": n > 0, "attempts": n, "cause": "", "reason": ""}
        th._notify_launch(_enrich(th), "Patton", "manual")
        assert f"Attempt: {n + 1} of 3" in th.pub.call_args.args[1]
    assert pending_queue.claim_attempt  # the one place an attempt is counted


def test_a_secret_in_the_defer_reason_is_masked_before_the_cut(th):
    secret = "xai-" + "A1b2C3d4" * 6
    th.state = {
        "exists": True,
        "attempts": 1,
        "cause": "connectivity",
        "reason": "x" * 185 + secret,
    }
    th._notify_launch(_enrich(th), "Patton", "manual")
    msg = th.pub.call_args.args[1]
    assert secret[:12] not in msg and "A1b2C3d4" not in msg


def test_the_launch_book_name_is_bounded_to_one_line(th):
    th._notify_launch(_enrich(th), "Pat\nton" + "y" * 500, "manual")
    msg = th.pub.call_args.args[1]
    book_line = [ln for ln in msg.splitlines() if ln.startswith("Book:")][0]
    assert len(book_line) <= len("Book: ") + 120 and "Source: manual" in msg


def test_the_launch_notice_goes_through_publish_alert(th):
    th._notify_launch(_enrich(th), "Patton", "manual")
    subject, msg = th.pub.call_args.args
    assert subject == "WWII Pipeline: enrich started"
    assert "Book: Patton" in msg and "Source: manual" in msg
    assert th.pub.call_args.kwargs["topic_arn"] == "arn:topic"


def test_a_first_launch_says_attempt_one_and_no_relaunch(th):
    th._notify_launch(_enrich(th), "Patton", "manual")
    msg = th.pub.call_args.args[1]
    assert "Attempt: 1 of 3" in msg and "Relaunch" not in msg


def test_a_relaunch_says_the_previous_stops_cause(th):
    th.state = {
        "exists": True,
        "attempts": 2,
        "cause": "connectivity",
        "reason": "openserp: 5 consecutive failed searches",
    }
    th._notify_launch(_enrich(th), "Patton", "schedule")
    msg = th.pub.call_args.args[1]
    assert "Attempt: 3 of 3" in msg
    assert "Relaunch after: connectivity openserp: 5 consecutive failed searches" in msg


def test_a_relaunch_with_no_recorded_cause_says_so(th):
    th.state = {"exists": True, "attempts": 1, "cause": "", "reason": ""}
    th._notify_launch(_enrich(th), "Patton", "schedule")
    assert "no recorded cause" in th.pub.call_args.args[1]


def test_other_tasks_read_no_queue_row(th, monkeypatch):
    from src.utils import pending_queue

    reader = mock.Mock()
    monkeypatch.setattr(pending_queue, "book_state", reader)
    th._notify_launch("dev-wwii-phase1-parse", "Patton", "s3")
    reader.assert_not_called()
    assert "Attempt" not in th.pub.call_args.args[1]


def test_an_unreadable_row_still_sends_the_launch_notice(th, monkeypatch):
    from src.utils import pending_queue

    def boom(t, b):
        raise RuntimeError("ddb")

    monkeypatch.setattr(pending_queue, "book_state", boom)
    seen = mock.Mock()
    monkeypatch.setattr(th, "observe", seen)
    th._notify_launch(_enrich(th), "Patton", "manual")
    assert th.pub.called and "Attempt" not in th.pub.call_args.args[1]
    assert seen.call_args.args[:2] == ("launch", "attempt_unreadable")


def test_no_topic_sends_nothing(th, monkeypatch):
    monkeypatch.delenv("NOTIFICATION_TOPIC_ARN")
    monkeypatch.setattr(th, "NOTIFY_TOPIC", "")
    th._notify_launch(_enrich(th), "Patton", "manual")
    th.pub.assert_not_called()


def test_a_caller_count_field_is_renamed_not_dropped(caplog):
    obs.reset_counted_warnings()
    with caplog.at_level("WARNING"):
        n = obs.observe_warn_counted("t", "e", key=("k",), note="n", count=7)
    assert n == 1 and "n=7" in caplog.text


def test_observe_warn_every_logs_each_occurrence(caplog):
    with caplog.at_level("WARNING"):
        for _ in range(3):
            obs.observe_warn_every("t", "e2", key=("k",), note="n")
    assert caplog.text.count("e2") >= 3
    assert obs.counted_warning_totals("t", "e2") == {("k",): 3}


def test_bound_book_name():
    assert obs.bound_book_name("") == "(all books)"
    assert obs.bound_book_name("a\nb  c") == "a b c"
    assert len(obs.bound_book_name("z" * 999)) == 120


# --- observe: the batch A review follow-ups ------------------------------------------------------


@pytest.fixture
def first_error():
    obs.reset_first_error()
    yield
    obs.reset_first_error()


def test_a_secret_at_the_cut_is_masked_not_half_shown(first_error):
    secret = "xai-" + "A" * 60
    note = (
        "x" * 183 + " " + secret
    )  # the 200-character cut would leave ~13 secret characters
    obs._note_first_error("s", "e", note)
    kept = obs.first_error()
    assert "xai-" not in kept and "AAAA" not in kept


def test_a_secret_at_the_note_limit_of_the_log_line_is_masked(caplog):
    secret = "xai-" + "B" * 60
    note = "y" * (obs.NOTE_LIMIT - 8) + " " + secret
    with caplog.at_level("INFO"):
        obs.observe("s", "e", status="warn", note=note)
    assert "xai-" not in caplog.text and "BBBB" not in caplog.text


def test_a_secret_in_a_field_at_its_limit_is_masked(caplog):
    value = "z" * 190 + " xai-" + "C" * 60
    with caplog.at_level("INFO"):
        obs.observe("s", "e", status="warn", url=value)
    assert "xai-" not in caplog.text and "CCCC" not in caplog.text


def test_an_empty_note_falls_back_to_the_err_field(first_error):
    obs.observe_error("map_link", "vision_error", escalate=False, err="TypeError")
    assert obs.first_error() == "map_link.vision_error: err=TypeError"


def test_a_generic_note_falls_back_to_error_field(first_error):
    obs.observe_error(
        "x", "y", escalate=False, note="Failed.", error="KeyError", err=""
    )
    assert obs.first_error() == "x.y: error=KeyError"


def test_a_real_note_is_kept_over_the_err_field(first_error):
    obs.observe_error("x", "y", escalate=False, note="the disk is full", err="OSError")
    assert obs.first_error() == "x.y: the disk is full"


def test_no_note_and_no_err_field_keeps_the_empty_note(first_error):
    obs.observe_error("x", "y", escalate=False)
    assert obs.first_error() == "x.y: "

"""O4: failure paths of the bibliography resolver, the Phase 3 resolve step, the URL-review queue
and the NARA acquisition fetcher alert with an action instead of logging at debug/warning only.
"""

from __future__ import annotations

import pytest

import phase3_enrich_data as p3
import src.enrichment.acquisition_fetchers as af
import src.enrichment.bibliography_resolver as br
import src.enrichment.fetch_review as fr
from src.utils import fetch_provenance as fp
from src.utils import service_outage


class Rec:
    """Records observe_* calls: (event, fields)."""

    def __init__(self):
        self.errors, self.warns = [], []

    def error(self, scope, event, **kw):
        self.errors.append((scope, event, kw))

    def warn(self, scope, event, **kw):
        self.warns.append((scope, event, kw))
        return 1


@pytest.fixture
def rec(monkeypatch):
    r = Rec()
    for mod in (fr, af, br):
        monkeypatch.setattr(mod, "observe_error", r.error)
        monkeypatch.setattr(mod, "observe_warn_counted", r.warn)
    monkeypatch.setattr(br, "observe_warn", r.warn)
    monkeypatch.setattr(fr, "observe_warn", r.warn)
    service_outage.reset()
    af.reset_run_state()
    yield r
    service_outage.reset()
    af.reset_run_state()


# ---------------------------------------------------------------- fetch_review
def _aws(monkeypatch, on: bool):
    import src.utils.aws_clients as ac

    monkeypatch.setattr(ac, "aws_mode", lambda config=None: on)
    import src.utils.config as cfg

    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: {})


def test_resolve_table_in_aws_mode_never_falls_back_to_local(monkeypatch, rec):
    _aws(monkeypatch, True)
    monkeypatch.setattr(fp, "_table", lambda: None)
    with pytest.raises(fr.ReviewStoreUnavailable):
        fr._resolve_table(fp)
    assert rec.errors[0][1] == "store_unavailable"
    assert "CACHE_TABLE" in rec.errors[0][2]["note"]


def test_resolve_table_raising_lookup_in_aws_mode_fails(monkeypatch, rec):
    _aws(monkeypatch, True)

    def boom():
        raise OSError("x")

    monkeypatch.setattr(fp, "_table", boom)
    with pytest.raises(fr.ReviewStoreUnavailable):
        fr._resolve_table(fp)
    assert rec.errors[0][2]["reason"] == "OSError"


def test_resolve_table_local_mode_is_none_and_a_raise_is_counted(monkeypatch, rec):
    _aws(monkeypatch, False)
    monkeypatch.setattr(fp, "_table", lambda: None)
    assert fr._resolve_table(fp) is None
    assert not rec.errors and not rec.warns

    def boom():
        raise OSError("x")

    monkeypatch.setattr(fp, "_table", boom)
    assert fr._resolve_table(fp) is None
    assert rec.warns[0][1] == "table_lookup_failed"


def test_load_events_in_aws_mode_without_table_reports_one_error_not_empty_local(
    monkeypatch, rec, tmp_path
):
    _aws(monkeypatch, True)
    monkeypatch.setattr(fp, "_table", lambda: None)
    events, errors = fr._load_events_counted()
    assert (events, errors) == ([], 1)


def test_dynamo_scan_failure_is_an_error_alert(rec):
    class T:
        def scan(self, **_k):
            raise RuntimeError("denied")

    events, errors = fr._load_events_dynamo(T(), fp)
    assert (events, errors) == ([], 1)
    assert rec.errors[0][1] == "scan_failed"
    assert "Scan" in rec.errors[0][2]["note"]


def test_list_affirmed_returns_error_count_and_alerts(monkeypatch, rec):
    ev = {"fetch_event_id": "e1", "review_status": fp.AFFIRMED}
    monkeypatch.setattr(fr, "_load_events_counted", lambda: ([ev], 2))
    out = fr.list_affirmed()
    assert list(out) == [ev] and out.load_errors == 2
    assert rec.errors[0][1] == "affirmed_load_errors"


def test_list_affirmed_clean_has_no_alert(monkeypatch, rec):
    monkeypatch.setattr(fr, "_load_events_counted", lambda: ([], 0))
    out = fr.list_affirmed()
    assert out == [] and out.load_errors == 0 and not rec.errors


def test_submit_with_load_errors_and_nothing_listed_is_not_an_empty_queue(
    monkeypatch, rec
):
    lst = fr.AffirmedList()
    lst.load_errors = 3
    monkeypatch.setattr(fr, "list_affirmed", lambda: lst)
    called = []
    monkeypatch.setattr(
        fr, "_s3_client_and_bucket", lambda: called.append(1) or (None, "")
    )
    out = fr.submit_affirmed_batch()
    assert out["load_errors"] == 3 and out["submitted"] == 0
    assert not called
    assert rec.errors[0][1] == "submit_not_attempted"


def test_set_review_status_failure_is_counted_with_an_action(monkeypatch, rec):
    class T:
        def get_item(self, **_k):
            raise RuntimeError("throttled")

    monkeypatch.setattr(fr, "_resolve_table", lambda _fp: T())
    assert fr.set_review_status("e1", fp.AFFIRMED) is False
    assert rec.warns[0][1] == "set_status_failed"
    assert rec.warns[0][2]["new_status"] == fp.AFFIRMED


def test_set_review_status_store_unavailable_returns_false(monkeypatch, rec):
    def unavailable(_fp):
        raise fr.ReviewStoreUnavailable("x")

    monkeypatch.setattr(fr, "_resolve_table", unavailable)
    assert fr.set_review_status("e1", fp.AFFIRMED) is False


def test_claim_content_hash_with_store_unavailable_is_fail_open(monkeypatch, rec):
    def unavailable(_fp):
        raise fr.ReviewStoreUnavailable("x")

    monkeypatch.setattr(fr, "_resolve_table", unavailable)
    assert fr._claim_content_hash("sha", "s") == fr.CLAIM_ERROR
    fr.release_content_hash("sha", "s")  # no raise


# ---------------------------------------------------------------- acquisition
class Resp:
    def __init__(self, code, body=None, ctype="application/json"):
        self.status_code = code
        self._body = body if body is not None else {"naId": "5"}
        self.headers = {"Content-Type": ctype}

    def json(self):
        return self._body


def _fetches(monkeypatch, *responses):
    calls = []
    seq = list(responses)

    def fake(*a, **k):
        calls.append(a)
        r = seq.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(fp, "recorded_fetch", fake)
    return calls


def test_missing_nara_key_alerts_once_and_is_not_attempted(rec):
    entry = {"resource_urls": ["https://catalog.archives.gov/id/123"]}
    assert af._nara_fetcher(entry, {}) is None
    assert af._nara_fetcher(entry, {}) is None
    assert len(rec.errors) == 1
    scope, event, kw = rec.errors[0]
    assert (scope, event) == ("acquisition", "nara_not_attempted")
    assert "NOT attempted" in kw["note"] and "nara_api_key" in kw["note"]
    # configuration, not an outage: never listed as down
    assert "nara" in service_outage.this_run()["unconfigured"]
    assert "nara" not in service_outage.this_run()["down"]


@pytest.mark.parametrize("code", [401, 403])
def test_nara_auth_refusal_is_an_outage_not_no_scans(monkeypatch, rec, code):
    calls = _fetches(monkeypatch, Resp(code))
    with service_outage.watch() as seen:
        assert af._fetch_nara_record("5", "k") is None
    assert seen == ["nara"]  # the work item is retried, not recorded as an answer
    assert len(calls) == 1  # no paid-quota second search with a key NARA refused
    scope, event, kw = rec.warns[0]
    assert event == "nara_lookup_failed" and kw["http_status"] == code
    assert "nara_api_key" in kw["note"]


def test_nara_404_falls_back_to_search_and_warns_at_warning_level(monkeypatch, rec):
    calls = _fetches(monkeypatch, Resp(404), Resp(200, {"naId": "5"}))
    assert af._fetch_nara_record("5", "k") == {"naId": "5"}
    assert len(calls) == 2
    assert rec.warns[0][1] == "nara_direct_lookup_failed"


def test_nara_404_on_both_is_a_warning_not_an_outage(monkeypatch, rec):
    _fetches(monkeypatch, Resp(404), Resp(404))
    with service_outage.watch() as seen:
        assert af._fetch_nara_record("5", "k") is None
    assert seen == []
    assert rec.warns[-1][1] == "nara_lookup_failed"
    assert rec.warns[-1][2]["http_status"] == 404


def test_nara_5xx_and_transport_error_are_outages(monkeypatch, rec):
    _fetches(monkeypatch, Resp(503), Resp(503))
    with service_outage.watch() as seen:
        assert af._fetch_nara_record("5", "k") is None
    assert seen == ["nara"]
    _fetches(monkeypatch, ConnectionError("down"))
    with service_outage.watch() as seen:
        assert af._fetch_nara_record("5", "k") is None
    assert seen == ["nara"]
    assert rec.warns[-1][2]["reason"] == "ConnectionError"


def test_nara_html_shell_is_reported(monkeypatch, rec):
    _fetches(monkeypatch, Resp(200, {}, "text/html"))
    assert af._fetch_nara_record("5", "k") is None
    assert rec.warns[-1][2]["reason"] == "html_shell"


# ---------------------------------------------------------------- resolver
def test_resolve_failure_is_counted_by_reason_with_an_action(monkeypatch, rec):
    def boom(*a, **k):
        raise br.SchemaGuardRefused("schema guard refused bibliography write x.json")

    monkeypatch.setattr(br, "_process_bib_file", boom)
    stats = {"errors": 0}

    class F:
        name = "x.json"

    br._resolve_one_bib_file(F(), None, {}, {}, stats, [], [])
    assert stats["errors"] == 1
    scope, event, kw = rec.warns[0]
    assert (scope, event) == ("bib", "resolve_failed")
    assert kw["reason"] == "schema_guard_refused" and "NOT saved" in kw["note"]


def test_resolve_failure_other_reason_names_the_exception_type(monkeypatch, rec):
    br._alert_resolve_failed("y.json", KeyError("k"))
    assert rec.warns[0][2]["reason"] == "KeyError"


def test_write_bib_refusal_raises_schema_guard_refused(monkeypatch, tmp_path):
    import src.utils.file_lock as fl

    monkeypatch.setattr(fl, "write_json_with_lock", lambda *a, **k: False)
    with pytest.raises(br.SchemaGuardRefused):
        br._write_bib(tmp_path / "b.json", {}, "resolved")


def _stats(**kw):
    s = {
        k: 0
        for k in (
            "resolved",
            "errors",
            "not_citation",
            "skipped",
            "reference_identified",
            "held_unprocessed",
            "backend_down",
        )
    }
    s.update(kw)
    return s


def test_summary_zero_of_n_is_an_error_with_action(rec):
    br._alert_resolve_anomalies(_stats(), 4)
    assert [e[2]["reason"] for e in rec.errors] == ["zero_resolved"]
    assert rec.errors[0][2]["tried"] == 4 and "re-run" in rec.errors[0][2]["note"]


def test_summary_errors_and_backend_down_alert(rec):
    br._alert_resolve_anomalies(_stats(resolved=1, errors=2, backend_down=3), 6)
    assert [e[2]["reason"] for e in rec.errors] == ["errors"]
    assert rec.warns[0][2]["reason"] == "backend_down"


def test_summary_clean_run_is_silent(rec):
    br._alert_resolve_anomalies(_stats(resolved=2), 2)
    assert not rec.errors and not rec.warns


def test_outage_count_failure_is_counted(monkeypatch, rec):
    import src.utils.search_cache as sc

    monkeypatch.setattr(sc, "bump_counter", lambda *a, **k: 0)
    assert br._count_outage_run("f.json") == 0
    assert rec.warns[0][1] == "outage_count_failed"


# ---------------------------------------------------------------- phase 3 step
def test_phase3_step_keeps_error_counts_and_alerts(monkeypatch):
    import src.utils.observe as ob

    seen = []
    monkeypatch.setattr(ob, "observe_error", lambda *a, **k: seen.append((a, k)))
    stats = {}
    p3.run_enrichment_step(stats, "bibliography_resolve", lambda: 2)
    p3._note_resolve_stats(
        stats, "bibliography_resolve", {"resolved": 2, "errors": 3, "backend_down": 1}
    )
    assert stats["bibliography_resolve"]["errors"] == 3
    assert stats["bibliography_resolve"]["backend_down"] == 1
    assert stats["bibliography_resolve"]["enriched"] == 2
    assert seen[0][0][1] == "bibliography_resolve_errors"


def test_phase3_step_without_errors_does_not_alert(monkeypatch):
    import src.utils.observe as ob

    seen = []
    monkeypatch.setattr(ob, "observe_error", lambda *a, **k: seen.append(a))
    stats = {}
    p3.run_enrichment_step(stats, "bibliography_resolve", lambda: 2)
    p3._note_resolve_stats(stats, "bibliography_resolve", {"resolved": 2})
    assert stats["bibliography_resolve"]["errors"] == 0 and not seen


def test_phase3_note_skips_a_failed_step(monkeypatch):
    stats = {"bibliography_resolve": {"status": "error", "enriched": 0}}
    p3._note_resolve_stats(stats, "bibliography_resolve", {"errors": 5})
    assert "errors" not in stats["bibliography_resolve"]

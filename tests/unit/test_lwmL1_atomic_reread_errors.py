import json
from pathlib import Path
from unittest import mock

import phase3_enrich_data as p3
from src.enrichment import award_source_pages as asp
from src.enrichment import bibliography_resolver as br


def test_phase_results_written_atomically(tmp_path):
    p3._write_phase_results(tmp_path, {"errored_sources": ["x"]})
    assert json.loads((tmp_path / ".phase_results.json").read_text()) == {
        "errored_sources": ["x"]
    }
    assert not list(tmp_path.glob("*.tmp"))


def test_phase_results_failed_write_keeps_previous(tmp_path):
    (tmp_path / ".phase_results.json").write_text('{"old": 1}')
    with mock.patch("os.replace", side_effect=OSError("boom")):
        try:
            p3._write_phase_results(tmp_path, {"new": 1})
        except OSError:
            pass
    assert json.loads((tmp_path / ".phase_results.json").read_text()) == {"old": 1}


def test_reread_missing_file_is_counted_not_raised(tmp_path):
    with mock.patch.object(br, "observe_warn_counted") as w:
        assert br._reread_for_queue(tmp_path / "gone.json") is None
    assert w.called


def test_reread_bad_json_is_alerted_not_raised(tmp_path):
    f = tmp_path / "bad.json"
    f.write_text("{nope")
    with mock.patch("src.utils.observe.observe_error") as e:
        assert br._reread_for_queue(f) is None
    assert e.called


def test_reread_good(tmp_path):
    f = tmp_path / "ok.json"
    f.write_text('{"a": 1}')
    assert br._reread_for_queue(f) == {"a": 1}


def test_queue_if_outage_capped_survives_deleted_file(tmp_path):
    stats = {"queued": 0}
    q: list = []
    with mock.patch.object(br, "_count_outage_run", return_value=99):
        br._queue_if_outage_capped(tmp_path / "gone.json", stats, q)
    assert q == [] and stats["queued"] == 0


class _Store:
    def __init__(self, fail=False):
        self.files = {}
        self.fail = fail

    def write_bytes(self, path, body):
        if self.fail:
            raise OSError("full")
        self.files[path] = body


def _attempt(url):
    return {"outcome": "error", "source": "s", "error": f"500 {url}"}


def test_error_records_do_not_overwrite_and_are_idempotent():
    st = _Store()
    p1 = asp.persist_sourcing_errors(st, "P1", "n", "Medal", [_attempt("a")])
    p2 = asp.persist_sourcing_errors(st, "P1", "n", "Medal", [_attempt("b")])
    p3_ = asp.persist_sourcing_errors(st, "P1", "n", "Medal", [_attempt("a")])
    assert p1 != p2 and p1 == p3_
    assert len(st.files) == 2


def test_person_id_sanitised():
    st = _Store()
    p = asp.persist_sourcing_errors(st, "../../etc/x", "n", "Medal", [_attempt("a")])
    assert ".." not in Path(p).parts and p.startswith("award_sourcing_errors/")


def test_failure_is_counted_alert():
    with mock.patch.object(asp, "observe_warn_counted") as w:
        assert (
            asp.persist_sourcing_errors(_Store(True), "P", "n", "M", [_attempt("a")])
            is None
        )
    assert w.called and w.call_args.kwargs["note"]

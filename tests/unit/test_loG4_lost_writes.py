"""loG4: atomic provenance report, EventID validation, review-queue write, update_enriched reasons."""

import json
from unittest.mock import patch

import pytest

import scripts.validate_provenance as vp
from src.enrichment import bibliography_resolver as br
from src.enrichment.enrich_write import UpdateResult, update_enriched

ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


def test_write_report_is_atomic(tmp_path):
    f = vp.Findings("b", "2")
    with patch.object(vp, "atomic_write_bytes") as w:
        vp.write_report(tmp_path, f)
    assert w.call_count == 1
    out = vp.write_report(tmp_path, f)
    assert json.loads(out.read_text())["book"] == "b"


def test_report_failure_still_observes_then_raises(tmp_path):
    with (
        patch.object(vp, "validate", return_value=vp.Findings("b", "2")),
        patch.object(vp, "write_report", side_effect=OSError("disk full")),
        patch.object(vp, "observe") as obs,
        patch("src.utils.observe.observe") as obs2,
    ):
        with pytest.raises(OSError):
            vp.validate_and_record(tmp_path, "b")
    calls = obs.call_args_list + obs2.call_args_list
    assert any(c.kwargs.get("status") == "error" for c in calls)


def test_run_prints_summary_once(tmp_path, capsys, caplog):
    with (
        patch.object(vp, "validate", return_value=vp.Findings("b", "2")),
        caplog.at_level("INFO", logger=vp.logger.name),
    ):
        vp.run(str(tmp_path), "b")
    assert capsys.readouterr().out.count("Provenance validation:") == 1
    assert "Provenance validation:" not in caplog.text


@pytest.mark.parametrize("bad", [None, "", "None", "not-a-ulid"])
def test_bad_event_id_is_hard(tmp_path, bad):
    folder = tmp_path / "c"
    folder.mkdir()
    ev_file = folder / "chapter1-event.json"
    ev_file.write_text(json.dumps({"Event": {"EventID": bad}}))
    (folder / "chapter1-parsed.json").write_text(json.dumps({"paragraphs": []}))
    book = vp.Book(slug="b") if hasattr(vp.Book, "__dataclass_fields__") else None
    vp._add_chapter(book, folder, ev_file)
    assert not book.chapters and "None" not in book.event_files
    assert book.skipped[0]["level"] == vp.HARD
    assert "EventID" in book.skipped[0]["reason"]


def test_non_dict_record_is_counted_hard():
    f = vp.Findings("b", "2")
    vp._unreadable_record(f, "people", "x.json", ["a"])
    assert f.failed["P2-REC"] == 1 and f.checked["P2-REC"] == 1 and not f.ok


def test_review_queue_empty_overwrites_stale(tmp_path):
    # the resolver's own (tagged) entries go stale-free; a foreign entry (supplemental's) stays
    own = {"origin": br.REVIEW_QUEUE_ORIGIN, "file": "a.json"}
    (tmp_path / "review_queue.json").write_text(json.dumps([{"old": 1}, own]))
    br._write_review_queue(tmp_path, [])
    assert json.loads((tmp_path / "review_queue.json").read_text()) == [{"old": 1}]
    br._write_review_queue(tmp_path, [own])
    assert json.loads((tmp_path / "review_queue.json").read_text()) == [{"old": 1}, own]


def test_review_queue_failure_is_alerted(tmp_path):
    with (
        patch("src.utils.file_lock._guarded_save", side_effect=OSError("x")),
        patch.object(br, "observe_error") as oe,
    ):
        br._write_review_queue(tmp_path, [{"a": 1}])
    assert oe.call_args.args[:2] == ("bibliography", "review_queue_write_failed")
    assert oe.call_args.kwargs["note"]


def test_review_queue_refused_is_alerted(tmp_path):
    with (
        patch("src.utils.file_lock._guarded_save", return_value=False),
        patch.object(br, "observe_error") as oe,
    ):
        br._write_review_queue(tmp_path, [])
    assert oe.called


def test_update_enriched_missing(tmp_path):
    r = update_enriched(tmp_path / "people" / "nope.json", "people", lambda r: r)
    assert r is UpdateResult.MISSING and not r
    assert not (tmp_path / "people" / "nope.json").exists()


def test_update_enriched_written_and_refused(tmp_path):
    p = tmp_path / "x.json"
    p.write_text("{}")
    assert update_enriched(p, "people", lambda r: r) is UpdateResult.WRITTEN
    with patch("src.utils.file_lock._guarded_save", return_value=False):
        r = update_enriched(p, "people", lambda r: r)
    assert r is UpdateResult.REFUSED and not r


def test_update_enriched_future_schema(tmp_path):
    p = tmp_path / "x.json"
    p.write_text("{}")
    with patch("src.schemas.schema_contract.read_for_update", return_value=({}, True)):
        r = update_enriched(p, "people", lambda r: r)
    assert r is UpdateResult.FUTURE_SCHEMA and not r

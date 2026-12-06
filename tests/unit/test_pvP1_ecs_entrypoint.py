"""Provenance (MEDIUM): Phase 3 stops when its source sections cannot be downloaded, and an
unscoped Phase 3 validates every book of the corpus (fail closed)."""

from types import SimpleNamespace
from unittest import mock

import pytest


@pytest.fixture
def ee(monkeypatch, tmp_path):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    import ecs_entrypoint as mod

    monkeypatch.setattr(mod, "WORKDIR", tmp_path)
    monkeypatch.setattr(mod, "_refresh_validation_corpus", mock.Mock())
    monkeypatch.setattr(mod, "_s3_client", mock.Mock())
    return mod


def test_prefetch_failure_stops_with_one_alert_and_queues_followup(ee):
    with (
        mock.patch.object(ee, "s3_sync_down", side_effect=RuntimeError("denied")),
        mock.patch.object(ee, "_alert_phase_stopped") as stopped,
        mock.patch.object(ee, "_queue_followup", return_value="queued") as queued,
        mock.patch.object(ee, "_exit_before_work", side_effect=SystemExit(1)) as ex,
        pytest.raises(SystemExit),
    ):
        ee._download_phase3_provenance_inputs(object(), "Book_A")
    assert stopped.call_count == 1 and stopped.call_args.args[0] == (
        "provenance_prefetch_failed"
    )
    assert queued.call_args.args[0] == "connectivity"
    ex.assert_called_once()


def test_unsafe_slug_stops_and_holds_for_config(ee):
    with (
        mock.patch.object(ee, "s3_sync_down") as sync,
        mock.patch.object(ee, "_alert_phase_stopped") as stopped,
        mock.patch.object(ee, "_queue_followup", return_value="") as queued,
        mock.patch.object(ee, "_exit_before_work", side_effect=SystemExit(1)),
        pytest.raises(SystemExit),
    ):
        ee._download_phase3_provenance_inputs(object(), "../x")
    sync.assert_not_called()
    assert stopped.call_count == 1 and queued.call_args.args[0] == "config"


def test_successful_prefetch_does_not_stop(ee):
    with (
        mock.patch.object(ee, "s3_sync_down", return_value=2),
        mock.patch.object(ee, "_exit_before_work") as ex,
    ):
        ee._download_phase3_provenance_inputs(object(), "Book_A")
    ex.assert_not_called()


def _findings(ok):
    return SimpleNamespace(ok=ok, failed={"P2-Q1": 0 if ok else 2})


def _books(tmp_path, *names):
    for n in names:
        (tmp_path / "output" / "content" / n).mkdir(parents=True)
        (tmp_path / "output" / "content" / n / "c1-event.json").write_text("{}")


def test_unscoped_gate_validates_every_book_and_fails_if_one_fails(
    ee, monkeypatch, tmp_path
):
    from scripts import validate_provenance as vp

    monkeypatch.delenv("BOOK_NAME", raising=False)
    _books(tmp_path, "A", "B")
    results = {"A": _findings(True), "B": _findings(False)}
    with mock.patch.object(
        vp,
        "validate_and_record",
        side_effect=lambda root, b, ph: (results[b], tmp_path / f"{b}.json"),
    ) as run:
        passed, reason = ee._provenance_gate("3")
    assert [c.args[1] for c in run.call_args_list] == ["A", "B"]
    assert not passed and "2 hard finding" in reason and "B" in reason
    uploads = [c.args[2] for c in ee._s3_client.return_value.upload_file.call_args_list]
    assert uploads == [
        "output/reports/provenance/A-phase3.json",
        "output/reports/provenance/B-phase3.json",
    ]


def test_unscoped_gate_passes_when_all_books_pass(ee, monkeypatch, tmp_path):
    from scripts import validate_provenance as vp

    monkeypatch.delenv("BOOK_NAME", raising=False)
    _books(tmp_path, "A")
    with mock.patch.object(
        vp, "validate_and_record", return_value=(_findings(True), tmp_path / "r.json")
    ):
        assert ee._provenance_gate("3", refresh=False)[0] is True


def test_unscoped_gate_with_no_books_fails_closed_and_alerts(ee, monkeypatch):
    monkeypatch.delenv("BOOK_NAME", raising=False)
    with mock.patch.object(ee, "observe_error") as err:
        passed, _ = ee._provenance_gate("3", refresh=False)
    assert passed is False
    assert err.call_args.args[:2] == ("provenance", "validation_failed")
    assert "output/content" in err.call_args.kwargs["note"]


def test_unscoped_failure_holds_phase3_in_block_mode(ee, monkeypatch):
    monkeypatch.setattr(ee, "_provenance_gate_mode", lambda: "block")
    action, _, held_by = ee._phase3_gate_decision(True, (False, "x"))
    assert action == "block" and "provenance" in held_by


def test_corpus_books_skips_stray_dirs_with_alert(ee, tmp_path):
    _books(tmp_path, "A", "B")
    content = tmp_path / "output" / "content"
    (content / "empty").mkdir()
    (content / "bad name!").mkdir()
    (content / "bad name!" / "c-event.json").write_text("{}")
    (content / "file.txt").write_text("x")
    with mock.patch.object(ee, "observe_warn_counted") as warn:
        assert ee._corpus_books() == ["A", "B"]
    assert sorted(c.kwargs["directory"] for c in warn.call_args_list) == [
        "bad name!",
        "empty",
    ]
    assert all(
        c.args[:2] == ("provenance", "stray_content_dir") for c in warn.call_args_list
    )
    assert all(c.kwargs["note"] for c in warn.call_args_list)


def test_unscoped_gate_refreshes_once_for_many_books(ee, monkeypatch, tmp_path):
    from scripts import validate_provenance as vp

    monkeypatch.delenv("BOOK_NAME", raising=False)
    _books(tmp_path, "A", "B", "C")
    with mock.patch.object(
        vp, "validate_and_record", return_value=(_findings(True), tmp_path / "r.json")
    ) as run:
        assert ee._provenance_gate("2")[0] is True
    assert run.call_count == 3
    assert ee._refresh_validation_corpus.call_count == 1

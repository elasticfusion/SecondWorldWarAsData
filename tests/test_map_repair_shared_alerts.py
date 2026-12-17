"""The map repair's cross-run "warn only when the set changes" lives in the shared cache table
(alert_window), never in a local file: a fresh ECS task starts with an empty output/ and must not
warn again about a set an earlier task already warned about. The link report is write-only, one
file per book, under output/metrics/ (the dir the Phase 2/3 final sync uploads).
"""

import json

from src.extraction import map_feature_repairs as mfr
from src.extraction import map_provenance as mp
from tests.test_map_feature_repairs import (
    BOOK,
    F_PERSON,
    SharedTable,
    _props,
    _report,
    _world,
    share,
)


def _said(caplog, event):
    return [
        r.getMessage()
        for r in caplog.records
        if f"map_feature_repairs.{event} " in r.getMessage()
    ]


def test_a_fresh_task_does_not_warn_again_when_the_shared_store_has_the_set(
    tmp_path, caplog, monkeypatch
):
    table = share(monkeypatch)
    first = _world(tmp_path / "task1")
    mfr.repair_map_features(first, apply_fold=True)
    assert len(_said(caplog, "map_only_groups_unresolved")) == 1
    assert any(k.startswith("map_repair#all#left#") for k in table.items)
    caplog.clear()
    fresh = _world(tmp_path / "task2")  # a new task: no local state at all
    mfr.repair_map_features(fresh, apply_fold=True)
    assert _said(caplog, "map_only_groups_unresolved") == []
    assert len(_said(caplog, "map_only_groups_unresolved_unchanged")) == 1


def test_a_changed_set_or_another_book_warns_again(tmp_path, caplog, monkeypatch):
    share(monkeypatch)
    mfr.repair_map_features(_world(tmp_path / "a"), apply_fold=True)
    caplog.clear()
    mfr.repair_map_features(_world(tmp_path / "b"), apply_fold=True, book=BOOK)
    assert len(_said(caplog, "map_only_groups_unresolved")) == 1  # key is per book


def test_a_local_run_without_a_shared_table_warns_once_per_run(
    tmp_path, caplog, monkeypatch
):
    monkeypatch.setattr(
        "src.utils.aws_clients.cache_table_or_none", lambda *a, **k: None
    )
    out = _world(tmp_path)
    mfr.repair_map_features(out, apply_fold=True)
    mfr.repair_map_features(out, apply_fold=True)
    assert len(_said(caplog, "map_only_groups_unresolved")) == 2
    assert not list(
        out.glob("_map_*")
    )  # no local state file, nothing at the output root


def test_the_link_report_is_per_book_under_metrics_and_never_read(
    tmp_path, monkeypatch
):
    share(monkeypatch, SharedTable())
    out = _world(tmp_path)
    mfr.repair_map_features(out, apply_fold=True, book=BOOK)
    report = _report(out, BOOK)
    assert (
        report.parent == out / "metrics"
        and report.name == f"map_link_report-{BOOK}.json"
    )
    assert json.loads(report.read_text())["maps_checked"] >= 1
    assert not (out / "_map_link_report.json").exists()
    assert not (out / "_map_repair_state.json").exists()


def test_a_book_name_cannot_leave_the_metrics_dir(tmp_path, monkeypatch):
    share(monkeypatch)
    out = _world(tmp_path)
    r = mfr._Repair(out, False, "../evil")
    assert r._report_path().parent == out / "metrics"


def test_the_first_accepted_claimed_book_wins(tmp_path):
    content = tmp_path / "content"
    (content / "Real").mkdir(parents=True)
    rec = {"references": [{"book": "Nope"}, {"book": "Real"}]}
    assert mp.map_book(rec, content) == "Real"
    rec = {
        "references": [{"book": "Nope"}],
        "features_provenance": {"found_in": "Real"},
    }
    assert mp.map_book(rec, content) == "Real"
    assert mp.map_book({"references": [{"book": "Nope"}]}, content, "Real") == "Real"


def test_a_scoped_run_resolves_only_references_of_its_book(tmp_path):
    out = _world(tmp_path)
    books = mp.BookChapters(out / "content")
    refs = [{"paragraph_number": 1, "text": "x", "book": "Other"}]
    stats, found = mp.fill_references(refs, books, only_book=BOOK)
    assert (
        stats["references_out_of_scope"] == 1
        and found == []
        and "EventID" not in refs[0]
    )


def test_a_stored_person_the_resolver_no_longer_returns_is_cleared(
    tmp_path, monkeypatch
):
    share(monkeypatch)
    out = _world(tmp_path)
    path = out / "map_features"
    f = next(p for p in path.glob("*.json") if p.name != "index.json")
    fc = json.loads(f.read_text())
    for feat in fc["features"]:
        if feat["properties"]["FeatureID"] == F_PERSON:
            feat["properties"]["PersonID"] = "01HZZZZZZZZZZZZZZZZZZZZXXX"
    f.write_text(json.dumps(fc))
    (out / "people" / "george v. millett.json").unlink()
    (out / "people" / "john millett.json").unlink()
    counts = mfr.repair_map_features(out, apply_fold=False)
    assert counts["features_person_cleared"] >= 1
    assert not _props(out, F_PERSON).get("PersonID")


def test_a_group_whose_features_file_failed_to_write_is_not_folded(
    tmp_path, monkeypatch
):
    share(monkeypatch)
    out = _world(tmp_path)
    real = mfr._update

    def failing(path, change):
        if path.parent.name == "map_features":
            return mfr.Updated(True, False, None)
        return real(path, change)

    monkeypatch.setattr(mfr, "_update", failing)
    counts = mfr.repair_map_features(out, apply_fold=True)
    assert counts.get("groups_folded", 0) == 0 and counts["features_write_failed"] >= 1
    assert counts["groups_fold_skipped_unwritten"] >= 1


def test_an_unreadable_features_file_stops_the_fold(tmp_path, monkeypatch, caplog):
    share(monkeypatch)
    out = _world(tmp_path)
    bad = out / "map_features" / "01HZZZZZZZZZZZZZZZZZZZZBAD.json"
    bad.write_text("{not json")
    counts = mfr.repair_map_features(out, apply_fold=True)
    assert counts["features_unreadable"] == 1 and counts.get("groups_folded", 0) == 0
    assert counts["fold_plan_size"] == 0
    assert len(_said(caplog, "fold_skipped_unreadable")) == 1


def test_a_group_that_gained_data_since_the_scan_is_not_folded(tmp_path, monkeypatch):
    share(monkeypatch)
    out = _world(tmp_path)
    r = mfr._Repair(out, True, "")
    r.provenance()
    r.scan_groups()
    r.analyse()
    plan = r.fold_plan()
    assert plan
    victim = next(iter(next(iter(plan.values()))))
    path = r.groups[victim].path
    rec = json.loads(path.read_text())
    rec["description"] = "a human wrote this"
    path.write_text(json.dumps(rec))
    r.fold(plan)
    assert path.exists() and r.counts["groups_fold_skipped_changed"] == 1


def test_the_fold_plan_line_names_the_keys_a_fold_discards(
    tmp_path, caplog, monkeypatch
):
    share(monkeypatch)
    out = _world(tmp_path)
    mfr.repair_map_features(out, apply_fold=False)
    lines = _said(caplog, "fold_plan")
    assert lines and all("discards=" in x for x in lines)

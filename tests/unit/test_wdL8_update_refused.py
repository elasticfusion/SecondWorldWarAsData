"""L8: the central alert on a record the write guard refuses (write_json.update_refused)."""

import json
import logging

import pytest

from src.utils import file_lock, observe


@pytest.fixture(autouse=True)
def _clean():
    observe.reset_counted_warnings()
    file_lock._refusal_alerted.clear()
    yield
    file_lock._refusal_alerted.clear()


def _bad_person(tmp_path, name="p.json"):
    d = tmp_path / "people"
    d.mkdir(exist_ok=True)
    return d / name, {"name": 5, "bogus_field_xyz": 1}


def _errors(caplog, event):
    return [
        r.getMessage()
        for r in caplog.records
        if f"OBSERV write_json.{event} status=error" in r.getMessage()
    ]


def test_refused_write_alerts_once_and_returns_false(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    results = []
    for i in range(5):
        path, data = _bad_person(tmp_path, f"p{i}.json")
        results.append(file_lock.write_json_with_lock(path, data))
    assert results == [False] * 5
    errs = _errors(caplog, "update_refused")
    assert len(errs) == 1  # same (entity, reason): one error, the rest counted
    assert "entity=people" in errs[0] and "file=p0.json" in errs[0]
    assert "NOT written" in errs[0]
    assert not (tmp_path / "people" / "p0.json").exists()
    totals = observe.counted_warning_totals("write_json", "update_refused_count")
    assert sum(totals.values()) == 5


def test_precheck_without_stats_does_not_alert(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    path, data = _bad_person(tmp_path)
    assert file_lock._validate_entity(path, data, record_stats=False) is False
    assert not _errors(caplog, "update_refused")
    assert not observe.counted_warning_totals("write_json", "update_refused_count")


def test_locked_json_refusal_alerted_once_not_twice(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    path, _ = _bad_person(tmp_path)
    path.write_text(json.dumps({"name": "x"}))
    with file_lock.locked_json(path) as (_data, save):
        assert save({"name": 5, "bogus_field_xyz": 1}) is False
    assert len(_errors(caplog, "update_refused")) == 0  # scope is locked_json here
    msgs = [
        r.getMessage()
        for r in caplog.records
        if "update_refused status=error" in r.getMessage()
    ]
    assert len(msgs) == 1 and "OBSERV locked_json.update_refused" in msgs[0]


def test_write_json_or_raise(tmp_path):
    path, data = _bad_person(tmp_path)
    with pytest.raises(file_lock.WriteRefused):
        file_lock.write_json_or_raise(path, data)
    ok = tmp_path / "oob" / "r.json"
    file_lock.write_json_or_raise(ok, {"a": 1})
    assert ok.exists()

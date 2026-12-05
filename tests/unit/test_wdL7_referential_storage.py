"""L7: stale sub-event repair is book-scoped / report-only on S3 / cancellable; storage guards."""

import json
import threading
from unittest.mock import MagicMock

import pytest

import src.utils.referential_integrity as RI
from src.utils.storage import LocalStorage, S3Storage

EV = "1HZMC6KKXZEVVB3Q0BEBKDTDNH"
EV_OTHER = "2HZMC6KKXZEVVB3Q0BEBKDTDNH"
SUB = "7GVTHMZ4YZ1W53FPYAPMD2S5YD"
STALE = "STALESTALESTALESTALESTAL00"


def _event(path, event_id, sub=SUB):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"Event": {"EventID": event_id, "Sub-events": [{"Sub-eventID": sub}]}}
        )
    )


def _person(path, pid, event_id):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "PersonID": pid,
                "name": "X",
                "event_mentions": [{"EventID": event_id, "Sub-eventID": STALE}],
            }
        )
    )


def _corpus(tmp_path):
    out = tmp_path / "output"
    _event(out / "content" / "BookA" / "c1-event.json", EV)
    _event(out / "content" / "BookB" / "c1-event.json", EV_OTHER)
    _person(out / "people" / "a.json", "01HX7YZABCDEFGHJKMNPQRSTVW", EV)
    _person(out / "people" / "b.json", "01HX7YZABCDEFGHJKMNPQRSTVX", EV_OTHER)
    return out


def _sub(path):
    return json.loads(path.read_text())["event_mentions"][0]["Sub-eventID"]


def test_local_repair_only_touches_the_current_books_mentions(tmp_path):
    out = _corpus(tmp_path)
    n = RI.repair_dangling_subevents(LocalStorage(out), book="BookA")
    assert n == 1
    assert _sub(out / "people" / "a.json") is None
    assert _sub(out / "people" / "b.json") == STALE  # other book untouched


def test_local_repair_needs_a_book(tmp_path, monkeypatch):
    monkeypatch.delenv("BOOK_NAME", raising=False)
    out = _corpus(tmp_path)
    assert RI.repair_dangling_subevents(LocalStorage(out)) == 0
    assert _sub(out / "people" / "a.json") == STALE


def test_local_repair_with_no_book_events_repairs_nothing(tmp_path):
    out = _corpus(tmp_path)
    assert RI.repair_dangling_subevents(LocalStorage(out), book="Missing") == 0
    assert _sub(out / "people" / "a.json") == STALE


def test_local_repair_incomplete_listing_repairs_nothing(tmp_path):
    out = _corpus(tmp_path)
    (out / "content" / "BookA" / "c2-event.json").write_text("{not json")
    assert RI.repair_dangling_subevents(LocalStorage(out), book="BookA") == 0
    assert _sub(out / "people" / "a.json") == STALE


def test_refused_write_is_not_counted(tmp_path, monkeypatch):
    out = _corpus(tmp_path)
    monkeypatch.setattr("src.utils.file_lock._guarded_save", lambda *a, **k: False)
    assert RI.repair_dangling_subevents(LocalStorage(out), book="BookA") == 0
    assert _sub(out / "people" / "a.json") == STALE


def test_cancel_stops_before_any_write(tmp_path):
    out = _corpus(tmp_path)
    cancel = threading.Event()
    cancel.set()
    assert (
        RI.repair_dangling_subevents(LocalStorage(out), book="BookA", cancel=cancel)
        == 0
    )
    assert _sub(out / "people" / "a.json") == STALE


def test_repair_logs_old_ids(tmp_path, caplog):
    out = _corpus(tmp_path)
    with caplog.at_level("INFO", logger=RI.__name__):
        RI.repair_dangling_subevents(LocalStorage(out), book="BookA")
    assert any(
        STALE in r.getMessage() and "old_ids" in r.getMessage() for r in caplog.records
    )


def _s3():
    st = S3Storage.__new__(S3Storage)
    st.bucket, st.prefix, st.s3 = "b", "output", MagicMock()
    return st


def test_s3_repair_never_writes():
    st = _s3()
    st.write_json = MagicMock()
    assert RI.repair_dangling_subevents(st, book="BookA") == 0
    st.write_json.assert_not_called()
    st.s3.put_object.assert_not_called()


def test_s3_enforce_reports_stale_counts_without_writing(monkeypatch):
    st = _s3()
    monkeypatch.setattr(RI, "_s3_event_ids", lambda s: {"BookA": {EV, SUB}})
    rec = {"event_mentions": [{"EventID": EV, "Sub-eventID": STALE}]}
    monkeypatch.setattr(
        RI,
        "_iter_records",
        lambda s, d: iter([("people/a.json", rec)] if d == "people" else []),
    )
    monkeypatch.setattr(
        RI, "audit", lambda s: {"edges": [], "total_dangling": 0, "pk_counts": {}}
    )
    sent = []
    monkeypatch.setattr(
        "src.utils.observe.publish_alert", lambda *a, **k: sent.append(a) or True
    )
    rep = RI.enforce(st, alert_topic_arn="arn", region="r", book="BookA")
    assert rep["stale_subevents"] == {"people": 1}
    assert rec["event_mentions"][0]["Sub-eventID"] == STALE
    st.s3.put_object.assert_not_called()
    assert sent and "ACTION" in sent[0][1] and "BookA" in sent[0][1]


def test_timeout_sets_cancel_and_stays_unknown(monkeypatch):
    monkeypatch.delenv("SKIP_PHASE_REFERENTIAL_ENFORCE", raising=False)
    monkeypatch.setenv("PHASE_REFERENTIAL_ENFORCE_TIMEOUT", "1")
    seen = {}
    done = threading.Event()

    def slow(output_root, phase, book="", cancel=None):
        cancel.wait(10)
        seen["cancelled"] = cancel.is_set()
        done.set()
        return {"edges": [], "total_dangling": 0, "status": "ok"}

    monkeypatch.setattr(RI, "_enforce_for_phase", slow)
    rep = RI.run_for_phase("/tmp/x", phase="Phase 1")
    assert done.wait(3) and seen["cancelled"]
    assert rep["status"] == "unknown" and rep["skipped"] == "timeout"


# ---- storage ----
def test_local_write_json_returns_bool_and_is_atomic(tmp_path):
    st = LocalStorage(tmp_path)
    assert st.write_json("misc/x.json", {"a": 1}) is True
    assert json.loads((tmp_path / "misc" / "x.json").read_text()) == {"a": 1}
    assert not list((tmp_path / "misc").glob("*.tmp"))


def test_local_write_json_refused_returns_false(tmp_path, monkeypatch):
    monkeypatch.setattr("src.utils.file_lock._validate_entity", lambda *a, **k: False)
    st = LocalStorage(tmp_path)
    assert st.write_json("people/x.json", {"a": 1}) is False
    assert not (tmp_path / "people" / "x.json").exists()


def test_s3_write_json_refused_returns_false_and_ok_true(monkeypatch):
    st = _s3()
    monkeypatch.setattr("src.utils.file_lock._validate_entity", lambda *a, **k: True)
    assert st.write_json("misc/x.json", {"a": 1}) is True
    monkeypatch.setattr("src.utils.file_lock._validate_entity", lambda *a, **k: False)
    assert st.write_json("people/x.json", {}) is False
    assert st.s3.put_object.call_count == 1


class _CE(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


def test_exists_only_not_found_is_missing():
    st = _s3()
    st.s3.head_object.side_effect = _CE("404")
    assert st.exists("a.json") is False
    st.s3.head_object.side_effect = _CE("AccessDenied")
    with pytest.raises(_CE):
        st.exists("a.json")

"""R3: locked per-record sub-event repair, complete recursive event listing, per-book stale alert."""

import json
from unittest.mock import MagicMock

import src.utils.referential_integrity as RI
from src.utils.storage import LocalStorage, S3Storage

EV = "1HZMC6KKXZEVVB3Q0BEBKDTDNH"
EV_B = "2HZMC6KKXZEVVB3Q0BEBKDTDNH"
SUB = "7GVTHMZ4YZ1W53FPYAPMD2S5YD"
SUB_B = "8GVTHMZ4YZ1W53FPYAPMD2S5YD"
STALE = "STALESTALESTALESTALESTAL00"
PID = "01HX7YZABCDEFGHJKMNPQRSTVW"


def _event(path, event_id, sub):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"Event": {"EventID": event_id, "Sub-events": [{"Sub-eventID": sub}]}}
        )
    )


def _person(path, event_id=EV, name="X"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "PersonID": PID,
                "name": name,
                "event_mentions": [{"EventID": event_id, "Sub-eventID": STALE}],
            }
        )
    )


def test_concurrent_change_between_scan_and_write_survives(tmp_path, monkeypatch):
    out = tmp_path / "output"
    _event(out / "content" / "BookA" / "c1-event.json", EV, SUB)
    pf = out / "people" / "a.json"
    _person(pf)
    real = RI._stale_subevent_refs
    state = {"n": 0}

    def racing(data, valid, book_events=None):
        refs = real(data, valid, book_events)
        state["n"] += 1
        if state["n"] == 1:  # scan done: a concurrent writer renames the person
            d = json.loads(pf.read_text())
            d["name"] = "Renamed"
            pf.write_text(json.dumps(d))
        return refs

    monkeypatch.setattr(RI, "_stale_subevent_refs", racing)
    assert RI.repair_dangling_subevents(LocalStorage(out), book="BookA") == 1
    final = json.loads(pf.read_text())
    assert final["name"] == "Renamed"
    assert final["event_mentions"][0]["Sub-eventID"] is None


def test_record_fixed_concurrently_is_not_rewritten(tmp_path, monkeypatch):
    out = tmp_path / "output"
    _event(out / "content" / "BookA" / "c1-event.json", EV, SUB)
    pf = out / "people" / "a.json"
    _person(pf)
    real = RI._stale_subevent_refs
    state = {"n": 0}

    def racing(data, valid, book_events=None):
        refs = real(data, valid, book_events)
        state["n"] += 1
        if state["n"] == 1:
            d = json.loads(pf.read_text())
            d["event_mentions"][0]["Sub-eventID"] = SUB
            pf.write_text(json.dumps(d))
        return refs

    monkeypatch.setattr(RI, "_stale_subevent_refs", racing)
    assert RI.repair_dangling_subevents(LocalStorage(out), book="BookA") == 0
    assert json.loads(pf.read_text())["event_mentions"][0]["Sub-eventID"] == SUB


def test_book_events_from_top_level_and_chapter_dirs(tmp_path):
    out = tmp_path / "output"
    _event(out / "content" / "BookA" / "top-event.json", EV, SUB)
    _event(out / "content" / "BookA" / "chapter2" / "c2-event.json", EV_B, SUB_B)
    ids = RI._book_event_ids(LocalStorage(out), "BookA")
    assert ids == {EV, SUB, EV_B, SUB_B}


def test_book_events_unreadable_file_means_nothing_repaired(tmp_path):
    out = tmp_path / "output"
    _event(out / "content" / "BookA" / "top-event.json", EV, SUB)
    bad = out / "content" / "BookA" / "chapter2" / "x-event.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{nope")
    _person(out / "people" / "a.json")
    assert RI._book_event_ids(LocalStorage(out), "BookA") is None
    assert RI.repair_dangling_subevents(LocalStorage(out), book="BookA") == 0


def _s3():
    st = S3Storage.__new__(S3Storage)
    st.bucket, st.prefix, st.s3 = "b", "output", MagicMock()
    return st


def _enforce_s3(monkeypatch, book):
    st = _s3()
    monkeypatch.setattr(
        RI, "_s3_event_ids", lambda s: {"BookA": {EV, SUB}, "BookB": {EV_B, SUB_B}}
    )
    recs = [
        {"event_mentions": [{"EventID": EV_B, "Sub-eventID": STALE}] * 2},
        {"event_mentions": [{"EventID": EV, "Sub-eventID": STALE}]},
    ]
    monkeypatch.setattr(
        RI,
        "_iter_records",
        lambda s, d: iter(
            [("people/%d.json" % i, r) for i, r in enumerate(recs)]
            if d == "people"
            else []
        ),
    )
    monkeypatch.setattr(
        RI, "audit", lambda s: {"edges": [], "total_dangling": 0, "pk_counts": {}}
    )
    sent = []
    monkeypatch.setattr(
        "src.utils.observe.publish_alert", lambda *a, **k: sent.append(a) or True
    )
    return RI.enforce(st, alert_topic_arn="arn", region="r", book=book), sent


def test_stale_of_other_books_does_not_alert(monkeypatch, caplog):
    with caplog.at_level("INFO", logger=RI.__name__):
        rep, sent = _enforce_s3(monkeypatch, "BookC")
    assert sent == []
    assert "stale_subevents" not in rep
    assert rep["stale_subevents_other_books"] == {"BookA": 1, "BookB": 2}
    assert any("stale_subevents_other_books" in r.getMessage() for r in caplog.records)


def test_stale_of_current_book_alerts_naming_the_book(monkeypatch):
    rep, sent = _enforce_s3(monkeypatch, "BookB")
    assert rep["stale_subevents"] == {"people": 2}
    assert rep["stale_subevents_other_books"] == {"BookA": 1}
    assert len(sent) == 1
    body = sent[0][1]
    assert "BookB" in body and "BOOK_NAME=BookB" in body and "BookA" not in body

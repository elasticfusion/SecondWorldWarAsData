"""U1: image PlaceMentionID/DateMentionID hold the MENTION id (not the entity id); ambiguity links none."""

import json

import src.extraction.images as im

SE = "01JSUBEVENT00000000000000A"
P1, P2 = "01JPLACE000000000000000001", "01JPLACE000000000000000002"
M1, M2 = "01JMENTION0000000000000001", "01JMENTION0000000000000002"
D1, DM1 = "01JDATE0000000000000000001", "01JDATEMENT00000000000000001"
EV = "01JEVENT0000000000000000001"


def _write(d, fname, rec):
    d.mkdir(exist_ok=True)
    (d / fname).write_text(json.dumps(rec))
    idx = d / "index.json"
    cur = json.loads(idx.read_text()) if idx.exists() else {}
    cur[fname] = fname
    idx.write_text(json.dumps(cur))


def _place(d, pid, mid, name, seid=SE):
    _write(
        d,
        f"{pid}.json",
        {
            "PlaceID": pid,
            "current_name": name,
            "event_mentions": [{"MentionID": mid, "EventID": EV, "Sub_eventID": seid}],
        },
    )


def _date(d, did, mid, val):
    _write(
        d,
        f"{did}.json",
        {
            "DateID": did,
            "date_start": val,
            "event_mentions": [
                {"DateMentionID": mid, "EventID": EV, "Sub_eventID": SE}
            ],
        },
    )


def _run(places, dates, n=1):
    event_data = {
        "EventID": EV,
        "Event_Name": "E",
        "sub_events": [{"Sub-eventID": SE, "Sub-event_summary": "s"}],
    }
    pl, dl = im._place_links(places), im._date_links(dates)
    recs = []
    for _ in range(n):
        rec, _c = im._process_single_image(
            {"url": "", "alt_text": "a"},
            event_data,
            "B",
            places,
            dates,
            False,
            places,
            None,
            pl,
            dl,
        )
        recs.append(rec)
    return recs, pl, dl


def _force_ctx(monkeypatch):
    monkeypatch.setattr(
        im,
        "_find_sub_event_for_image",
        lambda img, ed: {"EventID": EV, "Event_Name": "E", "Sub-eventID": SE},
    )


def test_single_match_stores_mention_ids(tmp_path, monkeypatch):
    _force_ctx(monkeypatch)
    _place(tmp_path / "p", P1, M1, "Bastogne")
    _date(tmp_path / "d", D1, DM1, "1944-12-20")
    (rec,), _, _ = _run(tmp_path / "p", tmp_path / "d")
    assert rec["PlaceMentionID"] == M1 != P1
    assert rec["place_name"] == "Bastogne"
    assert rec["DateMentionID"] == DM1 != D1
    assert rec["date"] == "1944-12-20"


def test_two_places_link_none_and_count(tmp_path, monkeypatch):
    _force_ctx(monkeypatch)
    _place(tmp_path / "p", P1, M1, "A")
    _place(tmp_path / "p", P2, M2, "B")
    (rec,), pl, _ = _run(tmp_path / "p", tmp_path / "d")
    assert rec["PlaceMentionID"] is None and rec["place_name"] is None
    assert pl.stats["ambiguous"] == 1  # reported once, in the end-of-run summary


def test_same_place_mentioned_twice_is_not_ambiguous(tmp_path, monkeypatch):
    _force_ctx(monkeypatch)
    _write(
        tmp_path / "p",
        "x.json",
        {
            "PlaceID": P1,
            "current_name": "A",
            "event_mentions": [
                {"MentionID": M1, "EventID": EV, "Sub_eventID": SE},
                {"MentionID": M2, "EventID": EV, "Sub_eventID": SE},
            ],
        },
    )
    (rec,), _, _ = _run(tmp_path / "p", tmp_path / "d")
    assert rec["PlaceMentionID"] == M1


def test_index_built_once_per_run(tmp_path, monkeypatch):
    _force_ctx(monkeypatch)
    _place(tmp_path / "p", P1, M1, "A")
    _date(tmp_path / "d", D1, DM1, "1944-12-20")
    calls = []
    real = im.load_record
    monkeypatch.setattr(
        im, "load_record", lambda *a, **k: calls.append(a) or real(*a, **k)
    )
    recs, pl, dl = _run(tmp_path / "p", tmp_path / "d", n=3)
    assert pl.builds == 1 and dl.builds == 1
    assert len(calls) == 2  # one place + one date file, read once for three images
    assert all(r["PlaceMentionID"] == M1 for r in recs)

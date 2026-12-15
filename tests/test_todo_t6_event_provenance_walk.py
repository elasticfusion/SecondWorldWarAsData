"""TODO B 1920 - event_provenance: one failing event write does not abort the walk (later events
still get their SourceSectionID); an EventID absent from the index / an unreadable file is counted,
and the whole run says so with ONE observe_error at the end."""

import json
from pathlib import Path

import ulid

from src.extraction import event_provenance as ep
import src.utils.observe as observe_mod


def _book(tmp_path: Path):
    out = tmp_path / "output"
    book = out / "content" / "Book"
    (book / "source_section").mkdir(parents=True)
    return out, book


def _event(book: Path, name: str, eid: str):
    (book / name).write_text(
        json.dumps({"Event": {"EventID": eid, "Sub-events": [{"x": 1}]}})
    )


def _section(book: Path, eid: str, sid: str):
    (book / "source_section" / f"{sid}.json").write_text(
        json.dumps({"EventID": eid, "SourceSectionID": sid})
    )


def _fake_write(event_file: Path, sid: str) -> bool:
    data = json.loads(event_file.read_text())
    ep._apply_sid(data["Event"], sid)
    event_file.write_text(json.dumps(data))
    return True


def test_a_failing_event_does_not_stop_the_later_events(tmp_path, monkeypatch):
    out, book = _book(tmp_path)
    eids = [str(ulid.new()) for _ in range(3)]
    sids = [str(ulid.new()) for _ in range(3)]
    for i, (e, s) in enumerate(zip(eids, sids)):
        _event(book, f"chapter{i}-event.json", e)
        _section(book, e, s)

    def write(event_file, sid):
        if event_file.name == "chapter0-event.json":
            raise RuntimeError("boom")  # the first one the walk may meet fails
        return _fake_write(event_file, sid)

    monkeypatch.setattr(ep, "_write_event", write)
    errors = []
    monkeypatch.setattr(
        observe_mod, "observe_error", lambda *a, **k: errors.append((a, k))
    )

    stamped = ep.stamp_event_source_sections(out)

    assert stamped == 2
    done = {
        p.name: json.loads(p.read_text())["Event"].get("SourceSectionID")
        for p in book.glob("*-event.json")
    }
    assert done["chapter0-event.json"] is None
    assert done["chapter1-event.json"] == sids[1]
    assert done["chapter2-event.json"] == sids[2]
    assert len(errors) == 1  # ONE alert at the end
    kw = errors[0][1]
    assert errors[0][0][:2] == ("event_provenance", "events_unstamped")
    assert kw["write_failed"] == 1 and kw["scanned"] == 3


def test_unknown_unreadable_and_not_event_are_counted_not_skipped(
    tmp_path, monkeypatch
):
    out, book = _book(tmp_path)
    good, other = str(ulid.new()), str(ulid.new())
    sid = str(ulid.new())
    _section(book, good, sid)
    _event(book, "a-event.json", good)
    _event(book, "b-event.json", other)  # EventID not in the index
    (book / "c-event.json").write_text("{not json")
    (book / "d-event.json").write_text(json.dumps({"something": "else"}))
    monkeypatch.setattr(ep, "_write_event", _fake_write)

    counts = ep._stamp_walk(out, ep._build_event_section_index(out))

    assert counts["scanned"] == 4
    assert counts["stamped"] == 1
    assert counts["unknown_event"] == 1
    assert counts["unreadable"] == 1
    assert counts["not_event"] == 1


def test_walk_survives_an_unexpected_exception_from_one_event(tmp_path, monkeypatch):
    out, book = _book(tmp_path)
    for i in range(2):
        e = str(ulid.new())
        _event(book, f"chapter{i}-event.json", e)
        _section(book, e, str(ulid.new()))
    monkeypatch.setattr(
        ep,
        "_write_event",
        lambda f, s: (
            (_ for _ in ()).throw(OSError("disk"))
            if f.name == "chapter0-event.json"
            else _fake_write(f, s)
        ),
    )
    counts = ep._stamp_walk(out, ep._build_event_section_index(out))
    assert counts["write_failed"] == 1 and counts["stamped"] == 1
    assert "walk_aborted" not in counts

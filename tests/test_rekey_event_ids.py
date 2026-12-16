"""scripts/rekey_event_ids.py: v1 -> v2 EventID pointers (owner Q2 re-key, 2026-12-06)."""

from scripts.rekey_event_ids import plan
from src.utils.deterministic_ids import event_id, event_id_v1

DOC = {
    "book": "USA-E-XChannel",
    "chapter_number": 8,
    "chapter_title": "The Sixth of June",
    "section_id": "",
    "_file_stem": "chapter8full",
}


def test_main_event_is_pointed_at_its_v2_id_notes_get_none():
    rows = plan([DOC])
    assert rows == [
        (
            "USA-E-XChannel/chapter8full",
            "761S0P9QED2Q16K3PJ2QGAHC5E",
            event_id("USA-E-XChannel", "chapter8"),
        )
    ]
    # the ambiguous v1 notes id (minted with no book) is not claimed by one book
    assert event_id_v1("", "chapter8full", "notes") not in {r[1] for r in rows}


def test_main_refuses_a_bad_slug(capsys):
    from scripts.rekey_event_ids import main

    assert main(["--book", "../x"]) == 2
    assert "refused" in capsys.readouterr().out


def test_every_path_derives_the_same_v2_event_id(tmp_path):
    import json

    from src.extraction import footnote_notes
    from src.extraction.events import _apply_deterministic_ids
    from src.extraction.windows import window_event

    doc = {k: v for k, v in DOC.items() if not k.startswith("_")}
    expected = event_id("USA-E-XChannel", "chapter8")
    assert window_event(doc)["Event"]["EventID"] == expected
    resp = _apply_deterministic_ids({"Event": {"Sub-events": []}}, doc)
    assert resp["Event"]["EventID"] == expected
    # the notes-event: the same book + chapter key, section "notes <file stem>" - and the window event the
    # entity extractors are asked about carries it too
    doc = {
        **doc,
        "paragraphs": [{"absolute_number": 1, "text": "x<sup>[1]</sup>"}],
        "footnotes": [{"number": 1, "text": "A note.", "paragraph_number": 1}],
    }
    (tmp_path / "chapter8full-parsed.json").write_text(json.dumps(doc))
    ev = tmp_path / "chapter8full-event.json"
    ev.write_text(json.dumps({"Event": {"EventID": expected, "Sub-events": []}}))
    notes_file = footnote_notes.write_chapter_notes(ev, tmp_path)
    notes_id = event_id(
        "USA-E-XChannel", "chapter8", footnote_notes.notes_section("chapter8full")
    )
    assert json.loads(notes_file.read_text())["Event"]["EventID"] == notes_id
    assert (
        window_event(footnote_notes.notes_parsed(notes_file))["Event"]["EventID"]
        == notes_id
    )


class _S3:
    def __init__(self, objects):
        self.objects = objects

    def get_paginator(self, _name):
        objs = self.objects

        class _P:
            def paginate(self, **_kw):
                return [{"Contents": [{"Key": k} for k in objs]}]

        return _P()

    def get_object(self, Bucket, Key):  # noqa: N803 - boto3 names
        import io

        return {"Body": io.BytesIO(self.objects[Key])}


def test_s3_reader_skips_unreadable_other_book_and_nested_files(capsys):
    import json

    from scripts.rekey_event_ids import _parsed_from_s3

    p = "output/content/USA-E-XChannel/"
    s3 = _S3(
        {
            p + "chapter8full-parsed.json": json.dumps(DOC).encode(),
            p + "bad-parsed.json": b"{not json",
            p + "other-parsed.json": json.dumps({**DOC, "book": "X"}).encode(),
            p + "source_section/x-parsed.json": json.dumps(DOC).encode(),
            p + "chapter8full-event.json": b"{}",
        }
    )
    docs = _parsed_from_s3(s3, "b", "USA-E-XChannel")
    assert [d["_file_stem"] for d in docs] == ["chapter8full"]
    out = capsys.readouterr().out
    assert "UNREADABLE" in out and "SKIP" in out

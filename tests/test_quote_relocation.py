"""A mention whose quote is in another sub-event is moved there (provenance P2-Q1 repair,
2026-12-09: a date and a people-group mention of USA-E-XChannel quoted paragraph 77 but named
another sub-event)."""

import json

from src.extraction import quote_relocation as qr

BOOK = "BookA"
EV = "7VSJHRBMBC9B7XKW28R5XXFC8G"
S1 = "3MPEQFY01TD68P20TEDTQ8P7GS"
S2 = "1DC0MB65QWERTYXZASDFGHJK8M"
S3 = "0BTX5F0FCW5F301D2ZMM2FPHSM"
QUOTE = (
    "The Combined Chiefs of Staff in September made him temporarily responsible for taking "
    "the necessary executive action"
)


def _tree(tmp_path, s3_text="nothing about the chiefs here"):
    content = tmp_path / "content" / BOOK
    content.mkdir(parents=True)
    event = {
        "Event": {
            "EventID": EV,
            "Sub-events": [
                {
                    "Sub-eventID": S1,
                    "Sub-event_fulltext": {"Paragraph_076": "the preceding text"},
                },
                {
                    "Sub-eventID": S2,
                    "Sub-event_fulltext": {
                        "Paragraph_077": f"In 1943. {QUOTE} to plan."
                    },
                },
                {"Sub-eventID": S3, "Sub-event_fulltext": {"Paragraph_078": s3_text}},
            ],
        }
    }
    (content / "chapter3full-event.json").write_text(json.dumps(event))
    return tmp_path


def _date_record(tmp_path, mention):
    d = tmp_path / "dates"
    d.mkdir(exist_ok=True)
    rec = {
        "DateID": "01M9CC4Q1CKGT76KCSXAX50GA2",
        "date_start": "1943-09-01",
        "date_precision": "exact",
        "event_mentions": [{"book": BOOK, **mention}],
    }
    f = d / "19430901_PJKCN2AY.json"
    f.write_text(json.dumps(rec))
    return f


def _m(sub, **kw):
    return {"EventID": EV, "Sub_eventID": sub, "original_text": QUOTE, **kw}


def _mention(f):
    return json.loads(f.read_text())["event_mentions"][0]


def test_a_quote_in_one_other_sub_event_is_moved_there(tmp_path):
    root = _tree(tmp_path)
    f = _date_record(root, _m(S3, paragraph_numbers=[78]))
    counts = qr.relocate_quotes(root, BOOK)
    m = _mention(f)
    assert m["Sub_eventID"] == S2 and m["paragraph_numbers"] == [77]
    assert counts["mentions_moved"] == 1 and counts["records_changed"] == 1


def test_a_quote_already_in_its_sub_event_is_left(tmp_path):
    root = _tree(tmp_path)
    f = _date_record(root, _m(S2))
    counts = qr.relocate_quotes(root, BOOK)
    assert _mention(f)["Sub_eventID"] == S2 and counts["in_place"] == 1
    assert counts["records_changed"] == 0


def test_a_quote_in_two_other_sub_events_is_ambiguous_and_left(tmp_path):
    root = _tree(tmp_path, s3_text=QUOTE)
    f = _date_record(root, _m(S1))
    counts = qr.relocate_quotes(root, BOOK)
    assert _mention(f)["Sub_eventID"] == S1 and counts["ambiguous"] == 1


def test_a_short_quote_proves_no_location(tmp_path):
    root = _tree(tmp_path)
    f = _date_record(root, _m(S3, original_text="Combined Chiefs"))
    counts = qr.relocate_quotes(root, BOOK)
    assert _mention(f)["Sub_eventID"] == S3 and counts["too_short"] == 1


def test_a_quote_nowhere_is_left_for_the_validator(tmp_path):
    root = _tree(tmp_path)
    f = _date_record(
        root, _m(S3, original_text="a sentence that the book never printed at all")
    )
    counts = qr.relocate_quotes(root, BOOK)
    assert _mention(f)["Sub_eventID"] == S3 and counts["not_in_any_sub_event"] == 1


def test_the_spelling_of_the_sub_event_field_is_kept(tmp_path):
    root = _tree(tmp_path)
    f = _date_record(root, {"EventID": EV, "Sub-eventID": S3, "original_text": QUOTE})
    qr.relocate_quotes(root, BOOK)
    m = _mention(f)
    assert m["Sub-eventID"] == S2 and "Sub_eventID" not in m


def test_it_is_idempotent(tmp_path):
    root = _tree(tmp_path)
    f = _date_record(root, _m(S3))
    qr.relocate_quotes(root, BOOK)
    first = f.read_text()
    again = qr.relocate_quotes(root, BOOK)
    assert f.read_text() == first and again["records_changed"] == 0


# --- the matcher: a quote across a page break at the edge of its sub-event (2026-12-09) -------


def test_a_quote_running_into_the_next_sub_events_paragraph_belongs_to_its_start():
    from src.utils.quote_match import build_index, locate

    index = build_index(
        [
            {
                "absolute_number": 77,
                "text": "In September the Combined Chiefs of Staff made him",
            },
            {
                "absolute_number": 78,
                "text": "temporarily responsible for the plans. Then came May.",
            },
        ]
    )
    quote = (
        "the Combined Chiefs of Staff made him temporarily responsible for the plans"
    )
    assert locate(quote, index, [76, 77])[1] == "exact"  # starts in the scope: in place
    assert locate(quote, index, [78, 79])[1] == "exact"  # ends in the scope: in place
    assert locate(quote, index, [10, 11]) == (
        [],
        "",
    )  # touches neither paragraph: not here


def test_a_quote_wholly_in_the_next_two_paragraphs_is_not_in_the_scope():
    from src.utils.quote_match import build_index, locate

    index = build_index(
        [
            {
                "absolute_number": 77,
                "text": "The preceding paragraph of the sub-event.",
            },
            {
                "absolute_number": 78,
                "text": "In September the Combined Chiefs of Staff made him",
            },
            {"absolute_number": 79, "text": "temporarily responsible for the plans."},
        ]
    )
    quote = (
        "the Combined Chiefs of Staff made him temporarily responsible for the plans"
    )
    assert locate(quote, index, [76, 77]) == (
        [],
        "",
    )  # 78-79 is another sub-event's text


def test_a_moved_mention_names_its_new_sub_event_everywhere(tmp_path):
    root = _tree(tmp_path)
    event_file = root / "content" / BOOK / "chapter3full-event.json"
    data = json.loads(event_file.read_text())
    data["Event"]["Sub-events"][1]["Sub-event_Name"] = "Executive action for COSSAC"
    event_file.write_text(json.dumps(data))
    f = _date_record(
        root, _m(S3, Sub_event_Name="An unrelated sub-event", paragraphs=[78])
    )
    qr.relocate_quotes(root, BOOK)
    m = _mention(f)
    assert m["Sub_eventID"] == S2
    assert (
        m["Sub_event_Name"] == "Executive action for COSSAC"
    )  # not the old sub-event's
    assert m["paragraphs"] == [77]


def test_each_move_is_logged_with_the_old_and_new_sub_event(tmp_path, caplog):
    import logging

    root = _tree(tmp_path)
    _date_record(root, _m(S3))
    with caplog.at_level(logging.INFO):
        qr.relocate_quotes(root, BOOK)
    assert f"from_sub_event={S3}" in caplog.text and f"to_sub_event={S2}" in caplog.text


def test_a_failing_relocation_is_alerted_and_the_links_still_run(
    tmp_path, monkeypatch, caplog
):
    import logging

    from src.extraction import sub_event_links

    root = _tree(tmp_path)
    monkeypatch.setattr(
        qr, "relocate_quotes", lambda *a: (_ for _ in ()).throw(OSError("disk"))
    )
    with caplog.at_level(logging.ERROR):
        sub_event_links.link_sub_events(root, BOOK)
    assert "quote_relocation.repair_failed" in caplog.text

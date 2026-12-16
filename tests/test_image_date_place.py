"""Image place and date (owner 2026-12-16): the date of the ACTION an image illustrates, found
deterministically (caption > image text > nearby paragraph > sub-event range > event range), the
place the caption names; vision call failures are not attempts; a date written in the image.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.extraction import image_date_place as idp
from src.extraction import image_map_vision as imv
import src.extraction.images as im

BOOK = "B"
EV = "01HZZZZZZZZZZZZZZZZZZZZEV1"
SE = "01HZZZZZZZZZZZZZZZZZZZZSE1"
SE2 = "01HZZZZZZZZZZZZZZZZZZZZSE2"
IMG = "01HZZZZZZZZZZZZZZZZZZZZMG1"
URL = "contentrepository/B/_figures/files/p0418-0.png"
P_CAUSEWAY = "01HZZZZZZZZZZZZZZZZZZZZPC1"
P_FIERE = "01HZZZZZZZZZZZZZZZZZZZZPC2"
P_RIVER = "01HZZZZZZZZZZZZZZZZZZZZPC3"
D6, D8, D9, D10 = (f"01HZZZZZZZZZZZZZZZZZZZZDT{i}" for i in (6, 8, 9, "A"))

PARAS = {
    "Paragraph_043": "At the end of 6 June, there were at la Fiere some 600 men.",
    "Paragraph_045": "Late on 8 June two men discovered a submerged road. Millett was captured on 10 June.",
    "Paragraph_051": "AMFREVILLE later when a patrol reached the position.",
    "Paragraph_052": "LA FIERE CAUSEWAY. *Merderet River* is in foreground.",
    "Paragraph_057": "One such attempt made on 9 June failed.",
}


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _entity(d: Path, name: str, rec: dict) -> None:
    _write(d / name, rec)
    index = (
        json.loads((d / "index.json").read_text())
        if (d / "index.json").exists()
        else {}
    )
    index[name[:-5]] = name
    _write(d / "index.json", index)


def _mention(se, quote):
    return {"EventID": EV, "Sub_eventID": se, "original_text": quote}


def _tree(tmp_path: Path, image: dict, paras=PARAS) -> Path:
    out = tmp_path
    _write(
        out / "content" / BOOK / "chapter10full-event.json",
        {
            "Event": {
                "EventID": EV,
                "Sub-events": [
                    {"Sub-eventID": SE, "Sub-event_fulltext": paras},
                    {
                        "Sub-eventID": SE2,
                        "Sub-event_fulltext": {"Paragraph_090": "Nothing dated."},
                    },
                ],
            }
        },
    )
    _write(
        out / "content" / BOOK / "chapter10full-parsed.json",
        {"images": [{"url": URL, "paragraph_number": 51}]},
    )
    places = out / "places"
    for pid, name in (
        (P_CAUSEWAY, "la Fière causeway"),
        (P_FIERE, "la Fière"),
        (P_RIVER, "Merderet River"),
    ):
        _entity(
            places,
            f"{pid}.json",
            {
                "PlaceID": pid,
                "current_name": name,
                "event_mentions": [_mention(SE, "x")],
            },
        )
    dates = out / "dates"
    for did, day, quote in (
        (
            D6,
            "1944-06-06",
            "At the end of 6 June, there were at la Fiere some 600 men.",
        ),
        (D8, "1944-06-08", "Late on 8 June two men discovered a submerged road."),
        (D9, "1944-06-09", "One such attempt made on 9 June failed."),
        (D10, "1944-06-10", "Millett was captured on 10 June."),
    ):
        _entity(
            dates,
            f"{did}.json",
            {"DateID": did, "date_start": day, "event_mentions": [_mention(SE, quote)]},
        )
    rec = {
        "ImageID": IMG,
        "image_title": "La Fière Causeway",
        "source": f"Original book illustration - {BOOK}",
        "url": URL,
        "EventID": EV,
        "Sub-eventID": SE,
        "place_name": None,
        "PlaceID": None,
        "date": None,
        "DateID": None,
        **image,
    }
    _write(out / "images" / f"{IMG}.json", rec)
    return out


def _image(out: Path) -> dict:
    return json.loads((out / "images" / f"{IMG}.json").read_text())


def test_la_fiere_gets_the_causeway_and_the_nearest_dated_paragraph(tmp_path):
    out = _tree(
        tmp_path, {"caption": "LA FIERE CAUSEWAY. Merderet River is in foreground."}
    )
    first = idp.link_image_dates_places(out)
    rec = _image(out)
    assert (rec["PlaceID"], rec["place_basis"]) == (P_CAUSEWAY, "caption")
    assert (rec["date"], rec["DateID"], rec["date_basis"]) == (
        "1944-06-09",
        D9,
        "nearby_text",
    )
    assert rec["date_paragraph"] == 57
    assert rec["date_source_text"] == "One such attempt made on 9 June failed."
    assert first["changed"] == 1
    assert idp.link_image_dates_places(out)["changed"] == 0  # idempotent


def test_without_a_caption_the_figure_paragraph_is_used(tmp_path):
    # figure at paragraph 51: 045 (8..10 June) and 057 (9 June) are 6 away; the one before wins
    out = _tree(tmp_path, {"caption": None})
    idp.link_image_dates_places(out)
    rec = _image(out)
    assert rec["date_basis"] == "nearby_text" and rec["date_paragraph"] == 45
    assert (rec["date"], rec["date_end"]) == ("1944-06-08", "1944-06-10")


def test_a_paragraph_with_several_dates_gives_a_range(tmp_path):
    paras = dict(PARAS)
    del paras["Paragraph_057"]
    out = _tree(tmp_path, {"caption": None}, paras)
    idp.link_image_dates_places(out)
    rec = _image(out)
    assert (rec["date"], rec["date_end"], rec["DateID"]) == (
        "1944-06-08",
        "1944-06-10",
        D8,
    )


def test_a_date_written_in_the_image_beats_the_text(tmp_path):
    out = _tree(
        tmp_path,
        {"caption": None, "date_in_image": {"text": "8 June", "source": "grok_vision"}},
    )
    idp.link_image_dates_places(out)
    rec = _image(out)
    assert (rec["date"], rec["DateID"], rec["date_basis"]) == (
        "1944-06-08",
        D8,
        "image_text",
    )
    assert rec["date_source_text"] == "8 June"


def test_a_caption_relative_date_uses_the_books_own_mention(tmp_path):
    out = _tree(tmp_path, {"caption": "AERIAL VIEW ON D PLUS 2."})
    dates = out / "dates"
    _entity(
        dates,
        "dplus.json",
        {
            "DateID": "01HZZZZZZZZZZZZZZZZZZZZDTB",
            "date_start": "1944-06-08",
            "event_mentions": [_mention(SE2, "On D plus 2 the attack went on.")],
        },
    )
    idp.link_image_dates_places(out)
    rec = _image(out)
    assert (rec["date"], rec["date_basis"]) == ("1944-06-08", "caption")


def test_a_phase2_date_the_caption_names_is_tagged_caption_and_kept(tmp_path):
    out = _tree(
        tmp_path,
        {"caption": "Troops on 6 June 1944.", "date": "1944-06-06", "DateID": D6},
    )
    idp.link_image_dates_places(out)
    rec = _image(out)
    assert (rec["date"], rec["date_basis"], rec["DateID"]) == (
        "1944-06-06",
        "caption",
        D6,
    )


def test_a_phase2_date_the_caption_does_not_name_is_replaced_by_a_better_basis(
    tmp_path,
):
    # changed on purpose (2026-12-16 review): it used to be kept untagged whatever the caption
    out = _tree(tmp_path, {"caption": None, "date": "1944-06-06", "DateID": D6})
    idp.link_image_dates_places(out)
    rec = _image(out)
    assert (rec["date"], rec["date_basis"]) == ("1944-06-08", "nearby_text")


def test_d_plus_1_does_not_match_d_plus_10(tmp_path):
    out = _tree(tmp_path, {"caption": "AERIAL VIEW ON D PLUS 1."})
    _entity(
        out / "dates",
        "dplus.json",
        {
            "DateID": "01HZZZZZZZZZZZZZZZZZZZZDTB",
            "date_start": "1944-06-16",
            "event_mentions": [_mention(SE2, "On D plus 10 the attack went on.")],
        },
    )
    idp.link_image_dates_places(out)
    assert _image(out)["date_basis"] != "caption"


def test_a_vague_date_gives_iso_bounds_and_sorts_on_the_resolved_ones(tmp_path):
    out = _tree(tmp_path, {"caption": None, "Sub-eventID": SE2})
    _entity(
        out / "dates",
        "early.json",
        {
            "DateID": "01HZZZZZZZZZZZZZZZZZZZZDTC",
            "date_start": "early-1942-03",
            "resolved_earliest": "1942-03-01T00:00:00Z",
            "resolved_latest": "1942-03-10T23:59:59Z",
            "event_mentions": [_mention(SE2, "In early March 1942 the unit formed.")],
        },
    )
    idp.link_image_dates_places(out)
    rec = _image(out)
    assert rec["date_basis"] == "sub_event_range"
    assert (rec["date"], rec["date_end"]) == ("1942-03-01", "1942-03-10")
    assert rec["date_source_text"] == "In early March 1942 the unit formed."


def test_a_date_record_with_no_iso_form_is_skipped(tmp_path):
    out = _tree(tmp_path, {"caption": None, "Sub-eventID": SE2})
    _entity(
        out / "dates",
        "vague.json",
        {
            "DateID": "01HZZZZZZZZZZZZZZZZZZZZDTC",
            "date_start": "early-1942-03",
            "event_mentions": [_mention(SE2, "In early March 1942 the unit formed.")],
        },
    )
    idp.link_image_dates_places(out)
    assert _image(out)["date"] == "1944-06-06"  # the event range of the ISO dates only


def test_a_dated_paragraph_beyond_the_cap_is_not_nearby():
    far = idp.DateMention("a", "1944-06-08", None, "1", "1", "q", 40)
    near = idp.DateMention("b", "1944-06-09", None, "2", "2", "q", 61)
    assert idp.nearest([far], 51) == []  # 11 away
    assert idp.nearest([near], 51) == [near]  # 10 away


def test_no_dated_paragraph_falls_back_to_the_event_range(tmp_path):
    out = _tree(tmp_path, {"caption": None, "Sub-eventID": SE2})
    idp.link_image_dates_places(out)
    rec = _image(out)
    assert rec["date_basis"] == "event_range"
    assert (rec["date"], rec["date_end"]) == ("1944-06-06", "1944-06-10")


@pytest.mark.parametrize(
    "text,hint,want",
    [
        ("6 June 1944", None, "1944-06-06"),
        ("June 6, 1944", None, "1944-06-06"),
        ("1944-06-06", None, "1944-06-06"),
        ("6 June", "1944", "1944-06-06"),
        ("6 June", None, None),  # no year: never a guess
        ("31 June 1944", None, None),  # cannot exist
        ("summer", "1944", None),
    ],
)
def test_parse_written_date(text, hint, want):
    assert idp.parse_written_date(text, hint) == want


def test_far_dated_paragraph_falls_through_to_the_sub_event_range(tmp_path):
    paras = {"Paragraph_090": "Late on 8 June two men discovered a submerged road."}
    out = _tree(tmp_path, {"caption": None}, paras)  # figure at 51: 39 away
    idp.link_image_dates_places(out)
    assert _image(out)["date_basis"] == "sub_event_range"


def test_image_text_without_an_entity_keeps_a_linked_date_and_is_one_alert(tmp_path):
    out = _tree(
        tmp_path,
        {
            "caption": None,
            "date": "1944-06-06",
            "DateID": D6,
            "date_basis": "nearby_text",
            "date_in_image": {"text": "20 June 1944", "source": "grok_vision"},
        },
    )
    counts = idp.link_image_dates_places(out)
    rec = _image(out)
    assert counts["image_date_without_entity"] == 1
    assert (rec["date"], rec["DateID"]) == ("1944-06-06", D6)


def test_written_year_outside_the_war_is_refused():
    assert idp.parse_written_date("6 June 1844", "1944") is None
    assert idp.parse_written_date("6 June 2044", None) is None


def test_nearest_tie_prefers_the_paragraph_before():
    before = idp.DateMention("a", "1944-06-08", None, "1", "1", "q", 48)
    after = idp.DateMention("b", "1944-06-09", None, "2", "2", "q", 54)
    assert idp.nearest([after, before], 51) == [before]


def test_caption_naming_two_places_in_one_sentence_stays_ambiguous(tmp_path):
    out = _tree(tmp_path, {"caption": None})
    ix = im._place_links(out / "places")
    assert ix.link(SE, "Troops at la Fiere and Merderet River") == (None, None)
    assert (
        ix.link(SE, "LA FIERE CAUSEWAY. Merderet River in foreground.")[0] == P_CAUSEWAY
    )


# ---- vision: a failed call is not an attempt; released once; the written date is kept --------


def _pending(tmp_path, **extra):
    d = tmp_path / "images"
    d.mkdir(parents=True, exist_ok=True)
    rec = {
        "ImageID": IMG,
        "image_title": "Figure",
        "url": "https://example.org/f.jpg",
        "source": f"Original book illustration - {BOOK}",
        "map_check": "pending_vision",
        **extra,
    }
    f = d / f"{IMG}.json"
    f.write_text(json.dumps(rec))
    return f


def test_a_failed_vision_call_is_not_an_attempt(tmp_path, monkeypatch):
    f = _pending(tmp_path)
    monkeypatch.setattr(imv, "_image_bytes", lambda rec, root: b"img")
    failed = SimpleNamespace(method="error", classification="unknown", description="")
    monkeypatch.setattr(imv, "vision_is_map", lambda b, c, g: (None, failed))
    counts = imv.resolve_pending(tmp_path, object(), download=False)
    rec = json.loads(f.read_text())
    assert counts["call_failed"] == 1 and counts["undecided"] == 0
    assert not rec.get("map_vision_attempts") and rec["map_vision_call_failures"] == 1


def test_an_image_handed_to_a_person_without_an_answer_is_released_once(
    tmp_path, monkeypatch
):
    f = _pending(
        tmp_path, map_vision_attempts=3, map_vision_needs_human=True, needs_review=True
    )
    monkeypatch.setattr(imv, "_image_bytes", lambda rec, root: b"img")
    photo = SimpleNamespace(
        method="grok-vision",
        classification="photograph",
        description="soldiers",
        date_written="6 June 1944",
    )
    monkeypatch.setattr(imv, "vision_is_map", lambda b, c, g: (False, photo))
    counts = imv.resolve_pending(tmp_path, object(), download=False)
    rec = json.loads(f.read_text())
    assert counts["not_map"] == 1
    assert rec["map_check"] == "not_map" and rec["map_vision_released_at"]
    assert rec["date_in_image"] == {"text": "6 June 1944", "source": "grok_vision"}


def test_release_then_verdict_leaves_needs_review_false(tmp_path, monkeypatch):
    f = _pending(
        tmp_path,
        map_vision_attempts=3,
        map_vision_needs_human=True,
        needs_review=True,
        map_vision_call_failures=5,
        host_unavailable_runs=2,
    )
    monkeypatch.setattr(imv, "_image_bytes", lambda rec, root: b"img")
    photo = SimpleNamespace(
        method="grok-vision", classification="photograph", description="d"
    )
    monkeypatch.setattr(imv, "vision_is_map", lambda b, c, g: (False, photo))
    imv.resolve_pending(tmp_path, object(), download=False)
    rec = json.loads(f.read_text())
    assert rec["needs_review"] is False
    assert rec["map_vision_call_failures"] == 0 and rec["host_unavailable_runs"] == 0


def test_call_failures_at_the_cap_hand_the_image_to_a_person(tmp_path, monkeypatch):
    f = _pending(tmp_path, map_vision_call_failures=imv.MAX_VISION_CALL_FAILURES - 1)
    monkeypatch.setattr(imv, "_image_bytes", lambda rec, root: b"img")
    failed = SimpleNamespace(method="error", classification="unknown", description="")
    monkeypatch.setattr(imv, "vision_is_map", lambda b, c, g: (None, failed))
    counts = imv.resolve_pending(tmp_path, object(), download=False)
    rec = json.loads(f.read_text())
    assert counts["needs_human"] == 1
    assert rec["map_vision_needs_human"] and rec["needs_review"]


def test_no_client_is_a_call_failure_not_an_attempt(tmp_path, monkeypatch):
    f = _pending(tmp_path)
    monkeypatch.setattr(imv, "_image_bytes", lambda rec, root: b"img")
    counts = imv.resolve_pending(tmp_path, None, download=False)
    rec = json.loads(f.read_text())
    assert counts["call_failed"] == 1
    assert not rec.get("map_vision_attempts") and rec["map_vision_call_failures"] == 1


def test_a_dead_link_still_counts_as_an_attempt(tmp_path, monkeypatch):
    """No bytes from a dead link (not an outage): the image can never be read, so the attempt
    counts and the cap hands it to a person (tests/test_outages_are_not_answers.py)."""
    f = _pending(tmp_path)
    monkeypatch.setattr(imv, "_image_bytes", lambda rec, root: None)
    counts = imv.resolve_pending(tmp_path, object(), download=False)
    rec = json.loads(f.read_text())
    assert counts["undecided"] == 1 and rec["map_vision_attempts"] == 1


def test_a_written_date_is_kept_when_grok_answers_but_does_not_decide(
    tmp_path, monkeypatch
):
    f = _pending(tmp_path)
    monkeypatch.setattr(imv, "_image_bytes", lambda rec, root: b"img")
    cap = SimpleNamespace(
        method="grok-vision",
        classification="unknown",
        description="",
        date_written="6 June 1944",
    )
    monkeypatch.setattr(imv, "vision_is_map", lambda b, c, g: (None, cap))
    counts = imv.resolve_pending(tmp_path, object(), download=False)
    rec = json.loads(f.read_text())
    assert counts["undecided"] == 1 and rec["map_vision_attempts"] == 1
    assert rec["date_in_image"]["text"] == "6 June 1944"


def test_release_happens_only_once():
    rec = {
        "map_check": "pending_vision",
        "map_vision_needs_human": True,
        "map_vision_attempts": 3,
    }
    assert imv.release_uncalled(rec) and not rec["map_vision_needs_human"]
    rec["map_vision_needs_human"] = True
    assert not imv.release_uncalled(rec)  # a second hand-over stays with the person


def test_an_image_grok_answered_for_is_not_released():
    rec = {
        "map_check": "pending_vision",
        "map_vision_needs_human": True,
        "caption_method": "grok-vision",
        "vision_classification": "unknown",
    }
    assert not imv.release_uncalled(rec)


def test_captioner_keeps_a_written_date_verbatim():
    from src.extraction.image_captioner import _caption_from_result, _prompt

    cap = _caption_from_result(
        {
            "description": "d",
            "classification": "photograph",
            "confidence": 0.9,
            "date_written": "6 JUNE 44",
        },
        {},
    )
    assert cap.date_written == "6 JUNE 44"
    assert "date_written" in _prompt({}) and "{'" not in _prompt({})


def _place_tree(tmp_path, names):
    for i, name in enumerate(names):
        pid = f"01HZZZZZZZZZZZZZZZZZZZZP{i:02d}"
        _entity(
            tmp_path / "places",
            f"{pid}.json",
            {
                "PlaceID": pid,
                "current_name": name,
                "event_mentions": [_mention(SE, "x")],
            },
        )
    return im._place_links(tmp_path / "places")


def test_lead_sentence_ignores_an_abbreviation_stop(tmp_path):
    ix = _place_tree(tmp_path, ["Isigny", "Vire"])
    pid, name, _ = ix.link_with_basis(SE, "Gen. Bradley at Isigny. Vire in background.")
    assert name == "Isigny"
    pid, name, _ = ix.link_with_basis(SE, "U.S. troops at Vire. Isigny behind.")
    assert name == "Vire"


def test_a_form_inside_a_longer_one_is_dropped_by_word_only(tmp_path):
    ix = _place_tree(tmp_path, ["Aix", "Aixe Causeway"])
    # "aix" is not a whole word of "aixe causeway": both named, ambiguous
    assert ix.link(SE, "Aix and Aixe Causeway")[0] is None
    ix2 = _place_tree(tmp_path / "b", ["la Fière", "la Fière causeway"])
    assert ix2.link(SE, "LA FIERE CAUSEWAY seen")[1] == "la Fière causeway"


def test_release_keeps_a_captioner_review_flag():
    rec = {
        "map_check": "pending_vision",
        "map_vision_needs_human": True,
        "caption_confidence": 0.4,
        "needs_review": True,
    }
    assert imv.release_uncalled(rec)
    assert rec["needs_review"] is True  # the captioner's own reason stays


@pytest.mark.parametrize(
    "text", ["3 marine divisions", "decided 6 times", "6 mayors 1944"]
)
def test_a_word_that_starts_like_a_month_is_not_a_date(text):
    assert idp.parse_written_date(text, "1944") is None


def test_abbreviated_months_still_parse():
    assert idp.parse_written_date("6 Jun. 1944", None) == "1944-06-06"
    assert idp.parse_written_date("Sept 3, 1944", None) == "1944-09-03"


def test_an_initial_does_not_end_the_lead_sentence():
    assert im._lead_end("Gen. Omar N. Bradley at Isigny. Vire in background.") == len(
        "gen. omar n. bradley at isigny"
    )


def test_title_and_caption_are_separate_sentences():
    assert idp._own_text(
        {"image_title": "Isigny", "caption": "Vire in background."}
    ) == ("Isigny. Vire in background.")


def test_the_untitled_placeholder_is_not_the_lead_sentence():
    text = idp._own_text(
        {"image_title": "Untitled", "caption": "Troops at Isigny. Vire in background."}
    )
    assert text == "Troops at Isigny. Vire in background."
    assert im._lead_end(text) == len("troops at isigny")

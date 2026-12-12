"""D38: every sub-event lists the ids of every entity it mentions (src/extraction/sub_event_links)."""

import json
from pathlib import Path

import pytest

from src.extraction import sub_event_links as L
from src.schemas.events_output import SUB_EVENT_ENTITY_KEYS

EID = "01K00000000000000000000EV1"
SE1 = "01K00000000000000000000S01"
SE2 = "01K00000000000000000000S02"
P_IKE = "01K00000000000000000000P01"
PL_PARIS = "01K00000000000000000000PA1"
PL_BELG = "01K00000000000000000000PB1"
W_RAIN = "01K00000000000000000000W01"
D_OCT5 = "01K00000000000000000000D05"
IMG = "01K00000000000000000000M01"


def _w(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _mention(seid=SE1, **kw):
    return {"EventID": EID, "Sub_eventID": seid, **kw}


@pytest.fixture
def out(tmp_path, monkeypatch):
    from src.utils import source_labels

    rules = dict(source_labels.rules())
    rules["books"] = {
        **rules["books"],
        "Book": {"document_type": "book", "published": 1951},
    }
    monkeypatch.setattr(source_labels, "rules", lambda: rules)
    o = tmp_path / "output"
    # "It was raining so hard in Paris that Eisenhower had to drive to Belgium on October 5 1944"
    _w(
        o / "people" / "Ike.json",
        {"PersonID": P_IKE, "event_mentions": [_mention(), _mention(SE2)]},
    )
    _w(
        o / "places" / "Paris.json",
        {"PlaceID": PL_PARIS, "event_mentions": [_mention()]},
    )
    _w(
        o / "places" / "Belgium.json",
        {"PlaceID": PL_BELG, "event_mentions": [_mention()]},
    )
    _w(
        o / "weather" / "rain.json",
        {"WeatherID": W_RAIN, "event_mentions": [_mention()]},
    )
    _w(
        o / "dates" / "oct5.json",
        {"DateID": D_OCT5, "date_start": "1944-10-05", "event_mentions": [_mention()]},
    )
    # an image carries its event link at the top level, with the other sub-event spelling
    _w(o / "images" / "img.json", {"ImageID": IMG, "EventID": EID, "Sub-eventID": SE2})
    _w(o / "places" / "index.json", {"Paris": "Paris.json"})  # not a record
    _w(
        o / "content" / "Book" / "ch1-event.json",
        {
            "Event": {
                "EventID": EID,
                "Sub-events": [
                    {"Sub-eventID": SE1, "people": ["STALE"]},
                    {"Sub-eventID": SE2},
                ],
            }
        },
    )
    return o


def _subs(out):
    data = json.loads((out / "content" / "Book" / "ch1-event.json").read_text())
    return data["Event"]["Sub-events"]


def test_every_entity_of_the_sentence_is_listed_on_its_sub_event(out):
    assert L.link_sub_events(out) == 1
    se1, se2 = _subs(out)
    assert se1["people"] == [P_IKE]  # the stale id is replaced by the derived one
    assert se1["places"] == sorted([PL_PARIS, PL_BELG])
    assert se1["weather"] == [W_RAIN]
    assert se1["dates"] == [D_OCT5]
    # Eisenhower links back to BOTH sub-events that mention him
    assert se2["people"] == [P_IKE]
    assert se2["images"] == [IMG]
    assert se2["places"] == []


def test_absent_entity_dirs_are_left_untouched(out):
    L.link_sub_events(out)
    se1, _ = _subs(out)
    assert "equipment" not in se1  # no equipment/ dir downloaded: no list written


def test_second_run_changes_nothing(out):
    L.link_sub_events(out)
    before = (out / "content" / "Book" / "ch1-event.json").read_bytes()
    assert L.link_sub_events(out) == 0
    assert (out / "content" / "Book" / "ch1-event.json").read_bytes() == before


def test_book_scope_only_touches_that_book(out):
    other = out / "content" / "Other" / "x-event.json"
    _w(other, {"Event": {"EventID": EID, "Sub-events": [{"Sub-eventID": SE1}]}})
    L.link_sub_events(out, book="Book")
    assert "people" not in json.loads(other.read_text())["Event"]["Sub-events"][0]


def test_entity_without_a_sub_event_is_alerted(out, monkeypatch):
    _w(
        out / "places" / "Nowhere.json",
        {"PlaceID": "01K00000000000000000000PN1", "event_mentions": [{"EventID": EID}]},
    )
    seen = []
    monkeypatch.setattr(
        "src.utils.observe.observe_error", lambda *a, **k: seen.append((a, k))
    )
    L.link_sub_events(out)
    assert seen and seen[0][0][1] == "links_incomplete"
    assert seen[0][1]["records_without_sub_event"] == 1
    assert "places/Nowhere.json" in seen[0][1]["sample"]


def test_one_bad_event_file_does_not_stop_the_rest(out):
    (out / "content" / "Book" / "a-event.json").write_text("{not json")
    assert L.link_sub_events(out) == 1  # ch1 still linked


def test_schema_declares_every_key_the_writer_writes():
    assert sorted(L.sub_event_keys()) == sorted(SUB_EVENT_ENTITY_KEYS)


def test_linked_event_still_validates(out):
    from src.schemas.entity_registry import ENTITY_REGISTRY, load_schema
    from src.schemas.schema_contract import get_validator

    L.link_sub_events(out)
    spec = next(s for s in ENTITY_REGISTRY if s.name == "events")
    data = json.loads((out / "content" / "Book" / "ch1-event.json").read_text())
    assert not list(get_validator(load_schema(spec)).iter_errors(data))


def test_phase2_step_alerts_and_continues_on_error(monkeypatch, tmp_path):
    import phase2_extract

    def boom(_out, book=None):
        raise RuntimeError("x")

    seen = []
    monkeypatch.setattr(L, "link_sub_events", boom)
    monkeypatch.setattr(phase2_extract, "observe_error", lambda *a, **k: seen.append(a))
    phase2_extract._link_sub_events(tmp_path)  # does not raise
    assert seen == [("sub_event_links", "step_failed")]


def test_phase3_runs_the_step_and_counts_nothing_as_enriched(monkeypatch, tmp_path):
    import phase3_enrich_data

    calls = []
    monkeypatch.setattr(
        L, "link_sub_events", lambda out, book=None: calls.append(out) or 7
    )
    assert phase3_enrich_data._link_sub_events(tmp_path) == 0
    assert calls == [tmp_path]


def test_mention_of_a_missing_sub_event_is_not_a_link(out, monkeypatch):
    _w(
        out / "places" / "Ghost.json",
        {
            "PlaceID": "01K00000000000000000000PG1",
            "event_mentions": [_mention("01K00000000000000000000S99")],
        },
    )
    seen = []
    monkeypatch.setattr(
        "src.utils.observe.observe_error", lambda *a, **k: seen.append(k)
    )
    L.link_sub_events(out)
    assert seen[0]["dangling_mentions"] == 1
    assert seen[0]["records_without_sub_event"] == 1


def test_unreadable_record_holds_every_write(out, monkeypatch):
    (out / "places" / "Broken.json").write_text("{bad")
    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    before = (out / "content" / "Book" / "ch1-event.json").read_bytes()
    assert L.link_sub_events(out) == 0
    assert (out / "content" / "Book" / "ch1-event.json").read_bytes() == before


def test_bad_book_slug_is_refused(out):
    with pytest.raises(ValueError):
        L.link_sub_events(out, book="../etc")


def test_non_ulid_record_id_is_not_linked(out, monkeypatch):
    _w(
        out / "people" / "Bad.json",
        {"PersonID": "not-a-ulid", "event_mentions": [_mention()]},
    )
    monkeypatch.setattr("src.utils.observe.observe_error", lambda *a, **k: None)
    L.link_sub_events(out)
    assert "not-a-ulid" not in _subs(out)[0]["people"]


def test_empty_entity_dir_does_not_erase_links(out):
    L.link_sub_events(out)
    for f in (out / "places").glob("*.json"):
        if f.name != "index.json":
            f.unlink()  # only index.json left: a partial / empty download
    L.link_sub_events(out)
    assert _subs(out)[0]["places"] == sorted([PL_PARIS, PL_BELG])


def test_book_scope_ignores_other_books_records(out, monkeypatch):
    other_event = "01K00000000000000000000EV2"
    _w(
        out / "people" / "Other.json",
        {
            "PersonID": "01K00000000000000000000P02",
            "event_mentions": [
                {"EventID": other_event, "Sub_eventID": "01K00000000000000000000S03"}
            ],
        },
    )
    seen = []
    monkeypatch.setattr(
        "src.utils.observe.observe_error", lambda *a, **k: seen.append(k)
    )
    L.link_sub_events(out, book="Book")
    assert not seen  # the other book's record is not judged against this book
    assert _subs(out)[0]["people"] == [P_IKE]


def test_book_without_event_files_is_alerted(out, monkeypatch):
    seen = []
    monkeypatch.setattr(
        "src.utils.observe.observe_error", lambda *a, **k: seen.append(k)
    )
    L.link_sub_events(out, book="NoSuchBook")
    assert seen and seen[0]["no_event_files"] == 1


def test_merge_ref_keys_cover_every_linked_type():
    from src.dedup.merge import _ID_FIELD_TO_REF_KEY

    for _, pk, key in L.linked_entities():
        assert _ID_FIELD_TO_REF_KEY[pk] == key

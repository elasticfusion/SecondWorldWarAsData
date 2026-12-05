"""G7: caption names, image-person gate, group enrichment normalisation, recall-gap dedupe."""

import json
from unittest.mock import MagicMock, patch

import pytest

from src.extraction import enrich_groups as EG
from src.extraction import image_person_link as IPL
from src.extraction import recall_gap as RG
from src.extraction.caption_names import parse_caption_person_names


def test_title_only_ignorecase():
    assert parse_caption_person_names("General Eisenhower addresses paratroopers.") == [
        "Eisenhower"
    ]
    assert parse_caption_person_names("GENERAL Patton at the front") == ["Patton"]
    assert parse_caption_person_names("the general strike was lost") == []


def test_cue_needs_word_boundary():
    # "outstanding" contains the cue "standing" but is not a cue
    assert parse_caption_person_names("An outstanding, General") == []
    assert parse_caption_person_names("Standing: General Bradley") == ["Bradley"]


def test_people_photo_gate_reads_existing_verdict_only():
    assert IPL._is_people_photo({"vision_classification": "Map"}) is False
    assert IPL._is_people_photo({"content_type": "map"}) is False
    assert IPL._is_people_photo({"vision_classification": "photograph"}) is True
    assert (
        IPL._is_people_photo({"classification": "map"}) is True
    )  # not a field images.py writes
    assert IPL._is_people_photo({}) is True


def test_no_vision_call(tmp_path):
    people = tmp_path / "people"
    people.mkdir()
    (people / "a.json").write_text(
        json.dumps({"name": "Omar Bradley", "PersonID": "X"})
    )
    docs = [{"book": "B", "images": [{"url": "u", "caption": "General Bradley."}]}]
    with patch("src.extraction.image_captioner.ImageCaptioner") as cap:
        IPL.link_images_to_people(docs, people, grok_client=MagicMock())
    cap.assert_not_called()


def test_nationality_normalised():
    assert (
        EG._nationality_contradiction({"nationality": "UK"}, {"nationality": "GBR"})
        is None
    )
    assert (
        EG._nationality_contradiction(
            {"country_of_origin": "United Kingdom"}, {"nationality": "gbr"}
        )
        is None
    )
    assert EG._nationality_contradiction({"nationality": "USA"}, {"nationality": "GBR"})


def test_echelon_non_string_does_not_raise():
    assert (
        EG._echelon_contradiction(
            {"military_hierarchy": {"a": 1}}, {"unit_type": "division"}
        )
        is None
    )


def test_ambiguous_is_gated(tmp_path):
    f = tmp_path / "g.json"
    f.write_text(json.dumps({"name": "9th Division", "enrichment_status": "ambiguous"}))
    with patch.object(EG, "should_re_search", return_value=False):
        assert EG._load_enrichable_group(f) is None
    with patch.object(EG, "should_re_search", return_value=True):
        assert EG._load_enrichable_group(f) is not None


def test_unreadable_group_alerts(tmp_path):
    f = tmp_path / "g.json"
    f.write_text("{not json")
    with patch.object(EG, "observe_warn_counted") as w:
        assert EG._load_enrichable_group(f) is None
    assert w.call_args.args[1] == "enrich_group_unreadable"
    assert w.call_args.kwargs["note"]


def test_enrich_all_loads_each_file_once(tmp_path):
    (tmp_path / "g.json").write_text(json.dumps({"name": "X Corps"}))
    with (
        patch.object(
            EG, "_load_enrichable_group", wraps=EG._load_enrichable_group
        ) as ld,
        patch.object(EG, "enrich_group", return_value=False),
    ):
        EG.enrich_all_groups(tmp_path, MagicMock())
    assert ld.call_count == 1


def _queue(tmp_path):
    d = tmp_path / "people"
    d.mkdir()
    return d


def _item(m="General Patton"):
    return {
        "category": "recall-gap",
        "mention": m,
        "event_id": "E",
        "sub_event_id": "S",
    }


def test_queue_dedupes(tmp_path):
    d = _queue(tmp_path)
    RG._append_recall_gap_items(d, [_item()])
    RG._append_recall_gap_items(d, [_item("general  patton"), _item("Colonel Jones")])
    q = json.loads((d / "review_queue.json").read_text())
    assert [i["mention"] for i in q] == ["General Patton", "Colonel Jones"]


def test_queue_non_list_not_replaced(tmp_path):
    d = _queue(tmp_path)
    (d / "review_queue.json").write_text(json.dumps({"keep": 1}))
    with patch.object(RG, "observe_error") as err:
        RG._append_recall_gap_items(d, [_item()])
    assert json.loads((d / "review_queue.json").read_text()) == {"keep": 1}
    assert err.call_args.args[1] == "review_queue_not_list"


def test_major_offensive_not_a_gap():
    assert RG.find_rank_anchored_mentions(
        "The Major Offensive began. General Patton"
    ) == ["General Patton"]


@pytest.mark.parametrize(
    "mention,keys,expected",
    [
        ("General Patton", {"george patton"}, True),
        ("General John Smith", {"walter smith"}, False),
        ("General J. Smith", {"john smith"}, True),
        ("General Smith", {"john smith"}, True),
        ("General Patton", {"patton hall"}, False),
    ],
)
def test_mention_resolution(mention, keys, expected):
    assert RG._mention_resolved(mention, keys) is expected

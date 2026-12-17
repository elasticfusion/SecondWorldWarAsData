"""Tests for src/dedup/merge.py — entity merge and event ref updates."""

# pylint: disable=missing-function-docstring

import json

import pytest


@pytest.fixture
def output_root(tmp_path):
    """Create a minimal output directory with people and event files."""
    people_dir = tmp_path / "people"
    people_dir.mkdir()
    (people_dir / "index.json").write_text("{}", encoding="utf-8")
    return tmp_path


@pytest.fixture
def two_people(output_root):
    """Create two people files that are duplicates."""
    people_dir = output_root / "people"
    primary = {
        "PersonID": "01HX7YZABCDEFGHJKMNPQRSTVW",
        "name": "Omar Bradley",
        "event_mentions": [
            {
                "MentionID": "01HX7YZABCDEFGHJKMNPQRSTV1",
                "EventID": "01HX7YZABCDEFGHJKMNPQRSTV2",
                "Sub-eventID": "01HX7YZABCDEFGHJKMNPQRSTV3",
                "Sub_eventID": "01HX7YZABCDEFGHJKMNPQRSTV3",
                "Event_Name": "Lorraine",
            }
        ],
    }
    secondary = {
        "PersonID": "01HX7YZABCDEFGHJKMNPQRSTVX",
        "name": "Omar N. Bradley",
        "event_mentions": [
            {
                "MentionID": "01HX7YZABCDEFGHJKMNPQRSTV4",
                "EventID": "01HX7YZABCDEFGHJKMNPQRSTV5",
                "Sub-eventID": "01HX7YZABCDEFGHJKMNPQRSTV6",
                "Sub_eventID": "01HX7YZABCDEFGHJKMNPQRSTV6",
                "Event_Name": "Bulge",
            }
        ],
    }
    (people_dir / "omar bradley.json").write_text(json.dumps(primary), encoding="utf-8")
    (people_dir / "omar n bradley.json").write_text(
        json.dumps(secondary), encoding="utf-8"
    )
    return [
        {"filename": "omar bradley.json", "name": "Omar Bradley"},
        {"filename": "omar n bradley.json", "name": "Omar N. Bradley"},
    ]


class TestUpdateEventRefs:
    def test_replaces_old_id_in_event_files(self, output_root):
        from src.dedup.merge import update_event_refs

        content_dir = output_root / "content" / "book1"
        content_dir.mkdir(parents=True)
        event = {
            "Event": {
                "EventID": "01HX7YZABCDEFGHJKMNPQRSTV3",
                "Sub-events": [
                    {
                        "Sub-eventID": "01HX7YZABCDEFGHJKMNPQRSTV4",
                        "people": ["OLD_ID", "OTHER"],
                    }
                ],
            }
        }
        (content_dir / "ch01-event.json").write_text(
            json.dumps(event), encoding="utf-8"
        )

        update_event_refs(output_root, "OLD_ID", "NEW_ID", "people")

        result = json.loads(
            (content_dir / "ch01-event.json").read_text(encoding="utf-8")
        )
        assert result["Event"]["Sub-events"][0]["people"] == ["NEW_ID", "OTHER"]

    def test_replaces_in_entity_subdirs(self, output_root):
        from src.dedup.merge import update_event_refs

        old_id = "01HX7YZABCDEFGHJKMNPQRSTV7"
        new_id = "01HX7YZABCDEFGHJKMNPQRSTV8"
        logistics_dir = output_root / "logistics"
        logistics_dir.mkdir()
        data = {
            "LogisticsID": "01HX7YZABCDEFGHJKMNPQRSTV9",
            "logistics_type": "supply",
            "impacted_people": [old_id],
        }
        (logistics_dir / "supply.json").write_text(json.dumps(data), encoding="utf-8")

        update_event_refs(output_root, old_id, new_id, "people")

        result = json.loads((logistics_dir / "supply.json").read_text(encoding="utf-8"))
        assert new_id in json.dumps(result)
        assert old_id not in json.dumps(result)

    def test_handles_corrupted_event_file(self, output_root):
        from src.dedup.merge import update_event_refs

        content_dir = output_root / "content" / "book1"
        content_dir.mkdir(parents=True)
        (content_dir / "bad-event.json").write_text("not json", encoding="utf-8")

        # Should not raise
        update_event_refs(output_root, "OLD", "NEW", "people")


class TestUpdateIndex:
    def test_updates_index_entry(self, output_root):
        from src.dedup.merge import update_index

        index_path = output_root / "people" / "index.json"
        index_path.write_text(
            json.dumps({"omar n bradley": "omar n bradley.json"}), encoding="utf-8"
        )

        update_index(index_path, "Omar N. Bradley", "omar bradley.json")

        result = json.loads(index_path.read_text(encoding="utf-8"))
        # people are keyed by ``normalize_name`` (as the extractor files them): no dots
        assert result["omar n bradley"] == "omar bradley.json"

    def test_noop_if_index_missing(self, tmp_path):
        from src.dedup.merge import update_index

        # Should not raise
        update_index(tmp_path / "nope.json", "test", "test.json")


class TestMergeGeneric:
    def test_merges_event_mentions_and_aliases(self, output_root):
        from src.dedup.merge import merge_generic

        equip_dir = output_root / "equipment"
        equip_dir.mkdir()
        primary = {
            "EquipmentID": "01HX7YZABCDEFGHJKMNPQRSTVA",
            "common_name": "Sherman",
            "event_mentions": [
                {
                    "MentionID": "01HX7YZABCDEFGHJKMNPQRSTVB",
                    "EventID": "01HX7YZABCDEFGHJKMNPQRSTVC",
                    "Sub_eventID": "01HX7YZABCDEFGHJKMNPQRSTVD",
                }
            ],
            "aliases": [],
        }
        secondary = {
            "EquipmentID": "01HX7YZABCDEFGHJKMNPQRSTVE",
            "common_name": "M4 Sherman",
            "event_mentions": [
                {
                    "MentionID": "01HX7YZABCDEFGHJKMNPQRSTVF",
                    "EventID": "01HX7YZABCDEFGHJKMNPQRSTVG",
                    "Sub_eventID": "01HX7YZABCDEFGHJKMNPQRSTVH",
                }
            ],
        }
        (equip_dir / "sherman.json").write_text(json.dumps(primary), encoding="utf-8")
        (equip_dir / "m4 sherman.json").write_text(
            json.dumps(secondary), encoding="utf-8"
        )

        people = [
            {"filename": "sherman.json", "name": "Sherman"},
            {"filename": "m4 sherman.json", "name": "M4 Sherman"},
        ]
        result = merge_generic(equip_dir, people, primary_idx=0, id_field="EquipmentID")

        assert result == "Sherman"
        assert not (equip_dir / "m4 sherman.json").exists()

        merged = json.loads((equip_dir / "sherman.json").read_text(encoding="utf-8"))
        assert len(merged["event_mentions"]) == 2
        assert "M4 Sherman" in merged["aliases"]

    def test_deduplicates_mentions_by_sub_event_id(self, output_root):
        from src.dedup.merge import merge_generic

        equip_dir = output_root / "equipment"
        equip_dir.mkdir()
        primary = {
            "EquipmentID": "01HX7YZABCDEFGHJKMNPQRSTVJ",
            "common_name": "Tiger",
            "event_mentions": [
                {
                    "MentionID": "01HX7YZABCDEFGHJKMNPQRSTVK",
                    "EventID": "01HX7YZABCDEFGHJKMNPQRSTVM",
                    "Sub_eventID": "01HX7YZABCDEFGHJKMNPQRSTVN",
                }
            ],
            "aliases": [],
        }
        secondary = {
            "EquipmentID": "01HX7YZABCDEFGHJKMNPQRSTVP",
            "common_name": "Tiger I",
            "event_mentions": [
                {
                    "MentionID": "01HX7YZABCDEFGHJKMNPQRSTVQ",
                    "EventID": "01HX7YZABCDEFGHJKMNPQRSTVR",
                    "Sub_eventID": "01HX7YZABCDEFGHJKMNPQRSTVN",
                }
            ],
        }
        (equip_dir / "tiger.json").write_text(json.dumps(primary), encoding="utf-8")
        (equip_dir / "tiger i.json").write_text(json.dumps(secondary), encoding="utf-8")

        people = [
            {"filename": "tiger.json", "name": "Tiger"},
            {"filename": "tiger i.json", "name": "Tiger I"},
        ]
        merge_generic(equip_dir, people, primary_idx=0)

        merged = json.loads((equip_dir / "tiger.json").read_text(encoding="utf-8"))
        # no quote on either: they cannot be told to be the same statement - both kept (a lost
        # statement cannot be recovered; a duplicate can be cleaned up)
        assert len(merged["event_mentions"]) == 2

    def test_deduplicates_the_same_statement_of_a_sub_event(self, output_root):
        from src.dedup.merge import merge_generic

        equip_dir = output_root / "equipment"
        equip_dir.mkdir()
        mention = {
            "EventID": "01HX7YZABCDEFGHJKMNPQRSTVM",
            "Sub_eventID": "01HX7YZABCDEFGHJKMNPQRSTVN",
            "original_text": "a Tiger was knocked out",
        }
        primary = {
            "EquipmentID": "01HX7YZABCDEFGHJKMNPQRSTVJ",
            "common_name": "Tiger",
            "event_mentions": [dict(mention, MentionID="01HX7YZABCDEFGHJKMNPQRSTVK")],
            "aliases": [],
        }
        secondary = {
            "EquipmentID": "01HX7YZABCDEFGHJKMNPQRSTVP",
            "common_name": "Tiger I",
            "event_mentions": [dict(mention, MentionID="01HX7YZABCDEFGHJKMNPQRSTVQ")],
        }
        (equip_dir / "tiger.json").write_text(json.dumps(primary), encoding="utf-8")
        (equip_dir / "tiger i.json").write_text(json.dumps(secondary), encoding="utf-8")
        merge_generic(
            equip_dir,
            [
                {"filename": "tiger.json", "name": "Tiger"},
                {"filename": "tiger i.json", "name": "Tiger I"},
            ],
            primary_idx=0,
        )
        merged = json.loads((equip_dir / "tiger.json").read_text(encoding="utf-8"))
        assert len(merged["event_mentions"]) == 1  # Deduped

    def test_returns_none_on_missing_primary(self, tmp_path):
        from src.dedup.merge import merge_generic

        people = [{"filename": "nope.json", "name": "Nope"}]
        assert merge_generic(tmp_path, people, primary_idx=0) is None


class TestDoMerge:
    def test_merges_and_deletes_secondary(self, output_root, two_people):
        from src.dedup.merge import do_merge

        people_dir = output_root / "people"
        result = do_merge(people_dir, two_people, primary_idx=0)

        assert result == "Omar Bradley"
        assert not (people_dir / "omar n bradley.json").exists()

        merged = json.loads(
            (people_dir / "omar bradley.json").read_text(encoding="utf-8")
        )
        assert merged["PersonID"] == "01HX7YZABCDEFGHJKMNPQRSTVW"
        assert len(merged["event_mentions"]) >= 2

    def test_returns_none_on_missing_primary(self, output_root):
        from src.dedup.merge import do_merge

        people_dir = output_root / "people"
        people = [{"filename": "nope.json", "name": "Nope"}]
        assert do_merge(people_dir, people, primary_idx=0) is None


class TestDynamoMergeSync:
    """Dedup merges operate on the S3-authoritative JSON files. The DynamoDB entity store
    was removed, so merges must NOT attempt any Dynamo sync (no delete/put)."""

    def test_do_merge_no_dynamo_sync(self, output_root, two_people):
        from unittest.mock import MagicMock, patch
        from src.dedup import merge as m

        store = MagicMock()
        people_dir = output_root / "people"
        # Even if a store were somehow returned, merge must not call it (sync removed).
        with patch("src.utils.entity_store.get_entity_store", return_value=store):
            m.do_merge(people_dir, two_people, primary_idx=0)
        assert not store.delete.called
        assert not store.put.called

    def test_do_merge_noop_without_store(self, output_root, two_people):
        from unittest.mock import patch
        from src.dedup import merge as m

        people_dir = output_root / "people"
        # No store → must still complete the file merge without error
        with patch("src.utils.entity_store.get_entity_store", return_value=None):
            result = m.do_merge(people_dir, two_people, primary_idx=0)
        assert result == "Omar Bradley"
        assert not (people_dir / "omar n bradley.json").exists()  # secondary removed

    def test_merge_generic_no_dynamo_sync(self, output_root):
        from unittest.mock import MagicMock, patch
        from src.dedup import merge as m

        places_dir = output_root / "places"
        places_dir.mkdir()
        primary = {
            "PlaceID": "01HX7YZABCDEFGHJKMNPQRSTVS",
            "name": "Bastogne",
            "event_mentions": [],
        }
        secondary = {
            "PlaceID": "01HX7YZABCDEFGHJKMNPQRSTVT",
            "name": "Bastonge",
            "event_mentions": [{"Sub_eventID": "01HX7YZABCDEFGHJKMNPQRSTVV"}],
        }
        (places_dir / "bastogne.json").write_text(json.dumps(primary), encoding="utf-8")
        (places_dir / "bastonge.json").write_text(
            json.dumps(secondary), encoding="utf-8"
        )
        people = [
            {"filename": "bastogne.json", "name": "Bastogne"},
            {"filename": "bastonge.json", "name": "Bastonge"},
        ]
        store = MagicMock()
        with patch("src.utils.entity_store.get_entity_store", return_value=store):
            m.merge_generic(places_dir, people, 0, id_field="PlaceID")
        # No Dynamo sync — the file merge is authoritative.
        assert not store.delete.called
        assert not store.put.called
        # Secondary file removed, primary retained (file merge happened).
        assert not (places_dir / "bastonge.json").exists()
        assert (places_dir / "bastogne.json").exists()

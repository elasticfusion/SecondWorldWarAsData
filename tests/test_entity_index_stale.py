"""entity_index: an index.json entry whose file is gone is skipped, not a hole (2026-12-08)."""

import json

from src.utils import entity_index as ei

ULID = "01HZABCDEFGHJKMNPQRSTVWXYZ"


def test_a_missing_file_in_index_json_is_skipped_and_said(tmp_path, monkeypatch):
    people = tmp_path / "people"
    people.mkdir()
    (people / "ike.json").write_text(json.dumps({"PersonID": ULID, "name": "Ike"}))
    (people / "index.json").write_text(
        json.dumps({"ike": "ike.json", "ray w barker": "ray w barker.json"})
    )
    seen = []
    monkeypatch.setattr(
        "src.utils.observe.observe_warn_counted", lambda *a, **k: seen.append(k)
    )
    index = ei._build_from_index_json(people, people / "index.json", "PersonID")
    assert index == {"ike": ULID}  # no EntityIndexIncomplete
    assert seen and seen[0]["entries"] == 1 and "ray w barker" in seen[0]["first"]


def test_an_existing_unreadable_file_still_stops_the_build(tmp_path):
    import pytest

    people = tmp_path / "people"
    people.mkdir()
    (people / "bad.json").write_text("{not json")  # exists, has no id in its name
    (people / "odd.json").mkdir()  # exists, cannot be read as a file
    (people / "index.json").write_text(
        json.dumps({"bad": "bad.json", "odd": "odd.json"})
    )
    with pytest.raises(ei.EntityIndexIncomplete):
        ei._build_from_index_json(people, people / "index.json", "PersonID")


def test_a_non_string_index_value_is_skipped_as_stale(tmp_path, monkeypatch):
    people = tmp_path / "people"
    people.mkdir()
    (people / "index.json").write_text(json.dumps({"x": None}))
    monkeypatch.setattr("src.utils.observe.observe_warn_counted", lambda *a, **k: None)
    assert ei._build_from_index_json(people, people / "index.json", "PersonID") == {}


def test_only_a_missing_file_counts_as_missing(tmp_path, monkeypatch):
    from pathlib import Path

    assert ei._missing(tmp_path / "nope.json")

    def denied(self, *a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "stat", denied)
    assert not ei._missing(tmp_path / "locked.json")

"""Index keys: cleanup and merge use the key form each entity's extractor uses (review B1), and
the cleanup cannot remove an index wholesale (review M3)."""

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

from src.dedup import cleanup_indexes as ci
from src.dedup import merge as M
from src.utils import id_aliases as ia
from src.utils.index_keys import index_key, key_forms
from src.utils.text_utils import normalize_name

A = "01HX7YZABCDEFGHJKMNPQRSTVA"
B = "01HX7YZABCDEFGHJKMNPQRSTVB"

NAMES = ["Dwight D. Eisenhower", "Karl Dönitz", "Patrick O'Brien", "Жуков"]


def _person(d: Path, fn: str, pid: str, name: str, **extra) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / fn).write_text(
        json.dumps({"PersonID": pid, "name": name, "event_mentions": [], **extra})
    )


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(ia, "_table", lambda: None)
    monkeypatch.setattr(M, "_note_manifest_move", lambda *a: None)


@pytest.mark.parametrize("name", NAMES)
def test_the_cleanup_neither_removes_nor_adds_for_extractor_keyed_people(
    tmp_path, name
):
    """The extractor keys people on normalize_name (accents folded, '.,\' stripped)."""
    d = tmp_path / "people"
    _person(d, "p.json", A, name)
    (d / "index.json").write_text(json.dumps({normalize_name(name): "p.json"}))
    stats = ci.cleanup_index(d, "name", dry_run=False)
    assert (stats["removed_stale"], stats["removed_missing"], stats["added"]) == (
        0,
        0,
        0,
    )
    assert json.loads((d / "index.json").read_text()) == {
        normalize_name(name): "p.json"
    }


@pytest.mark.parametrize("name", NAMES)
def test_a_record_without_an_entry_is_added_under_the_extractor_key(tmp_path, name):
    d = tmp_path / "people"
    _person(d, "p.json", A, name)
    _person(d, "q.json", B, "Quincy Adams")
    (d / "index.json").write_text(
        json.dumps({"zzz": "gone.json", "quincy adams": "q.json"})
    )
    ci.cleanup_index(d, "name", dry_run=False)
    assert json.loads((d / "index.json").read_text()) == {
        "quincy adams": "q.json",
        normalize_name(name): "p.json",
    }


def test_a_key_is_checked_against_every_name_and_alias_of_its_record(tmp_path):
    d = tmp_path / "people"
    _person(d, "p.json", A, "Karl Dönitz", aliases=["Karl Doenitz", "K. Dönitz"])
    index = {
        "karl donitz": "p.json",
        "karl doenitz": "p.json",
        "k donitz": "p.json",
        "karl dönitz": "p.json",  # an older index: the plain lower-cased name
        "nobody": "p.json",
    }
    (d / "index.json").write_text(json.dumps(index))
    stats = ci.cleanup_index(d, "name", dry_run=False)
    assert stats["removed_stale"] == 1
    assert "nobody" not in json.loads((d / "index.json").read_text())


def test_places_and_equipment_keys_follow_their_extractors(tmp_path):
    assert index_key("places", "Metz-Fr") == "metz-fr"
    assert index_key("equipment", " M4 Sherman ") == "M4 Sherman"
    assert index_key("people_groups", "1st Inf. Div.") == normalize_name(
        "1st Inf. Div."
    )
    assert index_key("people", "   ") == ""
    assert "karl donitz" in key_forms("Karl Dönitz")
    d = tmp_path / "equipment"
    d.mkdir()
    (d / "e.json").write_text(
        json.dumps(
            {
                "EquipmentID": A,
                "common_name": "M4 Sherman",
                "technical_identifier": "M4A3",
                "event_mentions": [],
            }
        )
    )
    (d / "index.json").write_text(
        json.dumps({"M4A3": "e.json", "M4 Sherman": "e.json"})
    )
    stats = ci.cleanup_index(d, "common_name", dry_run=False)
    assert stats["removed_stale"] == 0 and stats["added"] == 0


@pytest.mark.parametrize(
    "old", ["Dwight D. Eisenhower", "Karl Dönitz", "Patrick O'Brien"]
)
def test_the_merged_away_name_resolves_to_the_survivor_and_survives_the_cleanup(
    tmp_path, old
):
    d = tmp_path / "output" / "people"
    _person(d, "w.json", A, "Winner Person")
    _person(d, "l.json", B, old)
    (d / "index.json").write_text(
        json.dumps({"winner person": "w.json", normalize_name(old): "l.json"})
    )
    members = [
        {"filename": "w.json", "name": "Winner Person"},
        {"filename": "l.json", "name": old},
    ]
    assert M.do_merge(d, members, 0) == "Winner Person"
    index = json.loads((d / "index.json").read_text())
    # find-or-create looks the name up under normalize_name: it now finds the survivor
    assert index[normalize_name(old)] == "w.json"
    stats = ci.cleanup_index(d, "name", dry_run=False)
    assert stats["removed_stale"] == 0 and stats["added"] == 0
    assert json.loads((d / "index.json").read_text())[normalize_name(old)] == "w.json"
    # the survivor lists the name, so the entry is never judged stale
    assert old in json.loads((d / "w.json").read_text())["aliases"]


def test_the_report_name_of_the_secondary_is_an_alias_and_an_index_entry(tmp_path):
    d = tmp_path / "output" / "people"
    _person(d, "w.json", A, "John Smith")
    _person(d, "l.json", B, "John Q Smith")
    (d / "index.json").write_text(json.dumps({"john smith": "w.json"}))
    members = [
        {"filename": "w.json", "name": "John Smith"},
        {"filename": "l.json", "name": "Smith, John"},  # the report's own spelling
    ]
    assert M.do_merge(d, members, 0) == "John Smith"
    index = json.loads((d / "index.json").read_text())
    assert index["smith john"] == "w.json" and index["john q smith"] == "w.json"
    assert "Smith, John" in json.loads((d / "w.json").read_text())["aliases"]
    assert ci.cleanup_index(d, "name", dry_run=False)["removed_stale"] == 0


# --- M3: the mass-removal guard ------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected", [(1.0, 0.5), (7, 0.5), (-1, 0.0), ("x", 0.2)]
)
def test_the_fraction_is_clamped(value, expected):
    assert ci.clamp_fraction(value) == expected


def test_a_cli_fraction_of_one_cannot_switch_the_guard_off(tmp_path):
    d = tmp_path / "output" / "people"
    d.mkdir(parents=True)
    (d / "index.json").write_text(
        json.dumps({f"n{i}": f"gone{i}.json" for i in range(80)})
    )
    assert (
        ci.main(
            [
                "--apply",
                "--output-root",
                str(tmp_path / "output"),
                "--max-removed-fraction",
                "1.0",
            ]
        )
        == 1
    )
    assert len(json.loads((d / "index.json").read_text())) == 80


def test_a_small_index_losing_every_entry_is_refused_and_alerted(tmp_path, caplog):
    d = tmp_path / "people"
    d.mkdir()
    (d / "index.json").write_text(json.dumps({"a": "gone.json", "b": "gone2.json"}))
    with caplog.at_level("ERROR", logger="observe"):
        stats = ci.cleanup_index(d, "name", dry_run=False)
    assert stats["error"] is True
    assert len(json.loads((d / "index.json").read_text())) == 2
    assert "OBSERV dedup.index_cleanup_refused" in caplog.text


def test_a_small_index_losing_some_entries_is_still_cleaned(tmp_path):
    d = tmp_path / "people"
    _person(d, "a.json", A, "Alpha")
    (d / "index.json").write_text(json.dumps({"alpha": "a.json", "b": "gone.json"}))
    assert ci.cleanup_index(d, "name", dry_run=False)["removed_missing"] == 1

"""TODO 3433: the write in ``places._find_or_create_place`` (places.py:582) stamps the new record with
its entity's ``_schema_version`` and today's ``_last_updated``, so incremental change detection sees it.
The call passes ``entity="places"`` (as the update path does); the stamp is the places entity either way.
"""

import json

import pytest

import src.extraction.places as pl
from src.schemas import entity_version
from src.utils import file_lock
from src.utils.clock import utc_today_iso

MENTION = {"PlaceMentionID": "01PMENTION0000000000000000"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import src.extraction.enrich_places as ep

    monkeypatch.setattr(ep, "enrich_place_from_grokipedia", lambda rec: None)
    monkeypatch.setattr(ep, "enrich_place_from_wikipedia", lambda rec: None)


@pytest.fixture
def places_dir(tmp_path):
    d = tmp_path / "places"
    d.mkdir()
    return d


def test_a_created_place_is_stamped_with_the_places_version_and_today(places_dir):
    out = pl._find_or_create_place("Bastogne", MENTION, places_dir, {})
    rec = json.loads(out.read_text())
    assert rec["_schema_version"] == entity_version("places")
    assert rec["_last_updated"] == utc_today_iso()
    assert rec["current_name"] == "Bastogne"


def test_the_write_resolves_to_the_places_entity(places_dir, monkeypatch):
    seen = []
    real = pl.write_json_with_lock

    def spy(path, data, *a, **k):
        seen.append((path, k.get("entity")))
        return real(path, data, *a, **k)

    monkeypatch.setattr(pl, "write_json_with_lock", spy)
    out = pl._find_or_create_place("Wiltz", MENTION, places_dir, {})
    [(path, entity)] = seen
    assert path == out
    # the stamp is the entity's own, whether given explicitly or taken from the directory
    assert (entity or file_lock._stamp_entity(path, None)) == "places"


def test_the_indexed_record_is_the_stamped_file_and_found_again(places_dir):
    index = {}
    out = pl._find_or_create_place("Clervaux", MENTION, places_dir, index)
    assert json.loads((places_dir / "index.json").read_text())["clervaux"] == out.name
    again = pl._find_or_create_place("Clervaux", MENTION, places_dir, {})
    assert again == out
    assert "_last_updated" not in json.loads((places_dir / "index.json").read_text())


def test_a_refused_write_is_never_indexed(places_dir, monkeypatch):
    monkeypatch.setattr(pl, "write_json_with_lock", lambda *a, **k: False)
    with pytest.raises(RuntimeError, match="refused by its schema"):
        pl._find_or_create_place("Houffalize", MENTION, places_dir, {})
    index_file = places_dir / "index.json"
    assert not index_file.exists() or "houffalize" not in json.loads(
        index_file.read_text()
    )

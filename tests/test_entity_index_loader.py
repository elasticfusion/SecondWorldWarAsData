"""DRY P2.1 guard: the identical 'load index.json -> dict, {} if missing' that dates/places/
weather/people each duplicated is now the shared _entity_common.load_json_index. Pin its contract +
that the per-entity loaders delegate.
"""

import json

from src.extraction._entity_common import load_json_index


def test_load_json_index_missing_returns_empty(tmp_path):
    assert load_json_index(tmp_path / "index.json") == {}


def test_load_json_index_reads_dict(tmp_path):
    p = tmp_path / "index.json"
    p.write_text(json.dumps({"alpha": "f1.json", "beta": "f2.json"}), encoding="utf-8")
    assert load_json_index(p) == {"alpha": "f1.json", "beta": "f2.json"}


def test_load_json_index_unreadable_raises(tmp_path):
    # never start an index empty: every existing entity would be created again
    import pytest

    from src.utils.entity_index import EntityIndexIncomplete

    p = tmp_path / "index.json"
    p.write_text("{bad", encoding="utf-8")
    with pytest.raises(EntityIndexIncomplete):
        load_json_index(p)


def test_per_entity_index_wrappers_are_gone():
    # the extractors call _entity_common.load_json_index directly (no per-entity copies)
    import src.extraction.dates as D
    import src.extraction.people as P
    import src.extraction.places as PL
    import src.extraction.weather_central as W

    assert not hasattr(D, "_load_dates_index")
    assert not hasattr(PL, "_load_places_index")
    assert not hasattr(W, "_load_weather_index")
    assert not hasattr(P, "_load_people_index")

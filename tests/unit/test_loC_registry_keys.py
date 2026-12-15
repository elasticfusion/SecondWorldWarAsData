"""people_groups / weather_central processed registries use the location-independent key."""

import json

from src.extraction import people_groups as pg
from src.extraction._entity_common import event_registry_key


def _ev(tmp_path, book, name="chapter1-event1.json"):
    d = tmp_path / "contentrepository" / book
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_text("{}")
    return f


def _reg(entity_dir, data):
    entity_dir.mkdir(parents=True, exist_ok=True)
    from src.extraction._entity_common import PROCESSED_REGISTRY

    (entity_dir / PROCESSED_REGISTRY).write_text(json.dumps(data))


def test_groups_new_key_written_and_read(tmp_path):
    f = _ev(tmp_path, "Book_A")
    gd = tmp_path / "out" / "people_groups"
    pg._mark_as_processed(gd, f, 2, "2024-01-01")
    reg = json.loads(next(gd.glob("*.json")).read_text())
    assert list(reg) == [event_registry_key(f)]
    assert not list(reg)[0].startswith("/")
    assert pg._is_already_processed(gd, f)


def test_groups_legacy_absolute_key_recognised(tmp_path):
    f = _ev(tmp_path, "Book_A")
    gd = tmp_path / "people_groups"
    _reg(gd, {str(f.resolve()): {"processed_at": "x"}})
    assert pg._is_already_processed(gd, f)


def test_groups_other_book_same_name_not_confused(tmp_path):
    a, b = _ev(tmp_path, "Book_A"), _ev(tmp_path, "Book_B")
    gd = tmp_path / "people_groups"
    pg._mark_as_processed(gd, a, 1, "x")
    assert pg._is_already_processed(gd, a)
    assert not pg._is_already_processed(gd, b)
    _reg(gd, {a.name: True})  # legacy bare name is not trusted in a shared registry
    assert not pg._is_already_processed(gd, b)


def test_weather_registry_gate_and_key(tmp_path):
    from src.extraction import weather_central as wc

    src_text = open(wc.__file__).read()
    assert "event_registry_key(event_file): True" in src_text
    assert "is_event_processed(_processed, event_file, per_book=False)" in src_text
    assert "str(event_file) in _processed" in src_text

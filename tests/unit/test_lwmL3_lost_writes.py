"""Lost writes / concurrency, group L3: batch index persist, creation counting, map find known-set."""

import inspect

import pytest

from src.extraction import entity_writers as ew
from src.extraction import map_finds as mf
from src.utils import fetch_provenance as fp


def test_batch_extract_persists_index_by_delta_only():
    """No other index write in batch_parallel: the one writer is persist_index(base=snapshot)."""
    from src.extraction import batch_parallel as bp

    src = inspect.getsource(bp)
    assert "persist_index(index_file, index, base=index_base)" in src
    for line in src.splitlines():
        if "index_file" in line:
            assert "write_json" not in line and "json.dump" not in line


@pytest.fixture(autouse=True)
def _reset():
    ew.reset_creation_counts()
    yield
    ew.reset_creation_counts()


def test_a_refused_creation_is_not_counted(tmp_path, monkeypatch):
    import src.extraction.places as pl

    monkeypatch.setattr(pl, "write_json_with_lock", lambda *a, **k: False)
    for n in range(3):
        with pytest.raises(RuntimeError):
            ew.find_or_create_place(f"Town {n}", tmp_path / "p")
    assert ew._created.get("places", 0) == 0


def test_a_created_place_is_counted_once(tmp_path):
    ew.find_or_create_place("Bastogne", tmp_path / "p")
    ew.find_or_create_place("Bastogne", tmp_path / "p")
    assert ew._created["places"] == 1


def test_cap_alert_is_sent_outside_the_dates_lock(tmp_path, monkeypatch):
    import src.utils.file_lock as fl
    import src.utils.observe as obs

    monkeypatch.setattr(ew, "MAX_CREATED_PER_RUN", 1)
    held = {"now": False}
    real = fl.locked_json

    from contextlib import contextmanager

    @contextmanager
    def tracking(path, *a, **k):
        with real(path, *a, **k) as v:
            held["now"] = True
            try:
                yield v
            finally:
                held["now"] = False

    monkeypatch.setattr(fl, "locked_json", tracking)
    seen = []
    monkeypatch.setattr(
        obs, "observe_error", lambda s, e, **k: seen.append((e, held["now"]))
    )
    ew.find_or_create_date({"date_start": "1944-12-16"}, tmp_path / "d")
    with pytest.raises(ValueError):
        ew.find_or_create_date({"date_start": "1944-12-17"}, tmp_path / "d")
    assert seen == [("creation_cap", False)]


def test_unreadable_map_record_skips_import_with_one_alert(tmp_path, monkeypatch):
    from src.enrichment import fetch_review

    url = "https://www.loc.gov/item/aachen-1944/"
    draft = {
        "MapID": "01HX7YZABCDEFGHJKMNPQRSTVX",
        "map_title": "Aachen 1944",
        "external_source_url": url,
        "place_name": "Aachen",
    }
    event = {
        "provider": mf.PROVIDER,
        "fetch_event_id": "ev-1",
        "endpoint": url,
        "review_status": fp.AFFIRMED,
        "request_params": {"map_draft": draft},
    }
    monkeypatch.setattr(fetch_review, "load_events", lambda: ([event], 0))
    (tmp_path / "broken.json").write_text("{not json")
    sent = []
    monkeypatch.setattr(mf, "observe_error", lambda s, e, **k: sent.append(e))
    imported = []
    monkeypatch.setattr(mf, "_import_one", lambda *a, **k: imported.append(1) or 1)
    assert mf.apply_approved(tmp_path, {}) == 0
    assert imported == [] and sent == ["known_maps_unreadable"]


def test_existing_date_is_found_after_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(ew, "MAX_CREATED_PER_RUN", 1)
    first = ew.find_or_create_date({"date_start": "1944-12-16"}, tmp_path / "d")
    with pytest.raises(ValueError):  # a NEW date is refused past the cap
        ew.find_or_create_date({"date_start": "1944-12-17"}, tmp_path / "d")
    again = ew.find_or_create_date({"date_start": "1944-12-16"}, tmp_path / "d")
    assert again == first

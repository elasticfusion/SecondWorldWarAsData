"""Legacy (no-provenance) place hierarchy re-check at enrichment time (owner decision 2026-12-05)."""

import json

import pytest

import src.extraction.enrich_places as ep


class _Grok:
    model = "grok-test"

    def __init__(self, answer=None):
        self.answer, self.calls = answer, 0

    def extract_json(self, prompt, **kw):
        self.calls += 1
        return self.answer


@pytest.fixture(autouse=True)
def _io(monkeypatch):
    monkeypatch.setattr(
        ep,
        "write_json_with_lock",
        lambda p, d, **k: p.write_text(json.dumps(d)) or True,
    )
    monkeypatch.setattr(ep, "inject_metadata", lambda d, entity: None)
    alerts = []
    monkeypatch.setattr(
        ep, "observe_warn_counted", lambda *a, **k: alerts.append((a, k))
    )
    ep._reset_legacy_stats()
    return alerts


def _place(tmp_path, hierarchy, name="Caen"):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"current_name": name, "hierarchy": hierarchy}))
    return f


def _read(f):
    return json.loads(f.read_text())["hierarchy"]


def test_unrecognised_country_cleared_and_grok_asked_once(tmp_path, _io):
    f = _place(tmp_path, {"country": "Normandy", "continent": "Europe"})
    g = _Grok({"country": "France", "continent": "Europe"})
    assert ep.enrich_place(f, g) is True
    assert g.calls == 1
    h = _read(f)
    assert h["country"] == "France"
    assert h["field_provenance"]["country"]["source"] == "grok"
    assert h["continent"] == "Europe"
    assert len(_io) == 1 and _io[0][1]["key"] == ("not a recognised country",)
    assert ep.enrich_place(f, g) is False  # second run: no second Grok call
    assert g.calls == 1


def test_cleared_provenance_records_previous_and_reason(tmp_path):
    f = _place(tmp_path, {"country": "Normandy", "continent": "Europe"})
    g = _Grok(None)  # Grok answers "unknown"
    ep.enrich_place(f, g)
    h = _read(f)
    entry = h["field_provenance"]["country"]
    assert entry["source"] == "cleared" and entry["previous"] == "Normandy"
    assert entry["reason"] == "not a recognised country" and entry["date"]
    assert "country" not in h and "continent" not in h
    assert h["field_provenance"]["continent"]["previous"] == "Europe"
    assert h["field_provenance"][ep._GROK_ASKED_KEY]
    ep.enrich_place(f, g)
    assert g.calls == 1


def test_recognised_legacy_country_kept_with_legacy_provenance_no_grok(tmp_path):
    f = _place(tmp_path, {"country": "France", "continent": "Europe"})
    g = _Grok({"country": "Belgium"})
    assert ep.enrich_place(f, g) is False
    assert g.calls == 0
    h = _read(f)
    assert h["country"] == "France"
    assert h["field_provenance"]["country"]["source"] == "legacy"
    assert ep._legacy_stats["kept"] == 1


def test_legacy_country_is_replaceable_by_a_later_source():
    place = {"hierarchy": {"country": "France", "continent": "Europe"}}
    ep.repair_legacy_hierarchy(place)
    assert ep._merge_hierarchy(
        place, {"country": "Belgium"}, source="wikipedia_category"
    )
    assert place["hierarchy"]["country"] == "Belgium"
    assert not ep._needs_enrichment(
        {
            "hierarchy": {
                "country": "France",
                "continent": "Europe",
                "field_provenance": {"country": {"source": "legacy"}},
            }
        }
    )


def test_wrong_legacy_continent_rederived_without_grok(tmp_path):
    f = _place(tmp_path, {"country": "France", "continent": "Asia"})
    g = _Grok({"country": "France"})
    ep.enrich_place(f, g)
    h = _read(f)
    assert g.calls == 0 and h["continent"] == "Europe"
    prov = h["field_provenance"]["continent"]
    assert prov["source"] == "derived_from_country" and prov["previous"] == "Asia"
    assert ep._legacy_stats["rederived"] == 1


def test_record_with_provenance_is_untouched(tmp_path):
    hier = {
        "country": "Normandy",
        "continent": "Asia",
        "field_provenance": {
            "country": {"source": "wikipedia_category"},
            "continent": {"source": "grok"},
            ep._GROK_ASKED_KEY: "2026-01-01",
        },
    }
    place = {"hierarchy": json.loads(json.dumps(hier))}
    assert ep.repair_legacy_hierarchy(place) is False
    assert place["hierarchy"] == hier


def test_repair_is_idempotent():
    place = {"hierarchy": {"country": "Normandy", "continent": "Asia"}}
    assert ep.repair_legacy_hierarchy(place) is True
    snapshot = json.loads(json.dumps(place))
    assert ep.repair_legacy_hierarchy(place) is False
    assert place == snapshot


def test_region_that_is_a_country_is_only_counted():
    place = {
        "hierarchy": {"country": "France", "continent": "Europe", "region": "Belgium"}
    }
    ep.repair_legacy_hierarchy(place)
    assert place["hierarchy"]["region"] == "Belgium"
    assert ep._legacy_stats["region_is_country"] == 1


def test_non_dict_hierarchy_ignored():
    for bad in (None, [], "x"):
        assert ep.repair_legacy_hierarchy({"hierarchy": bad}) is False


def test_needs_work_prescan_sees_repair_without_side_effects(tmp_path, _io):
    bad = _place(tmp_path, {"country": "Normandy", "continent": "Europe"})
    assert ep._place_needs_work(bad) is True
    fine = tmp_path / "q.json"
    fine.write_text(
        json.dumps(
            {
                "current_name": "X",
                "hierarchy": {"country": "France", "continent": "Europe"},
            }
        )
    )
    assert ep._place_needs_work(fine) is False
    assert not _io and ep._legacy_stats["cleared"] == 0


def test_enrich_all_places_logs_summary(tmp_path, caplog):
    _place(tmp_path, {"country": "Normandy", "continent": "Europe"})
    import logging

    with caplog.at_level(logging.INFO):
        ep.enrich_all_places(tmp_path, _Grok({"country": "France"}), max_workers=1)
    assert "places.legacy_hierarchy kept=0 cleared=1 rederived=0" in caplog.text


def test_repair_write_refused_alerts(tmp_path, monkeypatch, _io):
    monkeypatch.setattr(ep, "write_json_with_lock", lambda p, d, **k: False)
    f = _place(tmp_path, {"country": "France", "continent": "Asia"})
    ep.enrich_place(f, _Grok(None))
    assert any(k.get("key") == ("schema_guard",) for _, k in _io)


def test_asked_but_country_still_missing_is_not_re_asked():
    h = {"continent": "Europe", "field_provenance": {"grok_asked_at": "2026-12-01"}}
    assert ep._needs_enrichment({"hierarchy": h}) is False
    assert ep._needs_enrichment({"hierarchy": {"continent": "Europe"}}) is True


def test_unknown_answer_after_cleared_country_asked_once(tmp_path):
    f = _place(tmp_path, {"country": "Normandy", "continent": "Europe"})
    g = _Grok(
        {"country": "Atlantis", "region": "Somewhere"}
    )  # changes something else, no country
    ep.enrich_place(f, g)
    n = g.calls
    ep.enrich_place(f, g)
    assert g.calls == n == 1


def test_trust_of_returns_float():
    assert ep._trust_of({"country": {"source": "legacy"}}, "country") == 0.5
    assert ep._trust_of.__annotations__["return"] is float


def test_legacy_alias_country_normalised_with_original_recorded(tmp_path):
    f = _place(tmp_path, {"country": "USA", "continent": "North America"})
    g = _Grok({})
    ep.enrich_place(f, g)
    h = _read(f)
    assert g.calls == 0
    assert h["country"] == ep.canonical_country("USA") != "USA"
    e = h["field_provenance"]["country"]
    assert e["source"] == "legacy" and e["original"] == "USA"


def test_a_cleared_country_is_asked_again_even_after_an_earlier_grok_answer():
    from src.extraction import enrich_places as ep

    data = {
        "name": "Somewhere",
        "hierarchy": {
            "country": "Normandy",
            "field_provenance": {ep._GROK_ASKED_KEY: "2026-01-01"},
        },
    }
    ep.repair_legacy_hierarchy(data, dry_run=False)
    assert ep._GROK_ASKED_KEY not in data["hierarchy"]["field_provenance"]

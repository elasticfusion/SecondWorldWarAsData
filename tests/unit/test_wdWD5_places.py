"""WD5: place hierarchy comes from recognised countries, with per-field provenance and trust."""

import pytest

import src.extraction.enrich_places as ep


def _page(*cats):
    return {"categories": [{"title": f"Category:{c}"} for c in cats]}


def test_geography_of_normandy_is_not_a_country():
    assert ep._parse_wiki_page(_page("Geography of Normandy")) == {}
    assert ep._extract_country_from_cats(["Category:Geography of Normandy"]) is None


def test_country_category_is_recognised_and_continent_derived():
    got = ep._parse_wiki_page(_page("Geography of Normandy", "Cities in France"))
    assert got == {"country": "France", "continent": "Europe"}


def test_continent_is_not_taken_from_keywords():
    page = {"extract": "A town in Asia and Europe", "categories": []}
    assert ep._parse_wiki_page(page) == {}


def test_wikipedia_hierarchy_is_stored_with_provenance():
    place = {}
    ep._apply_place_wikipedia(
        place,
        {
            "wikipedia_url": "https://en.wikipedia.org/wiki/Caen",
            "hierarchy": {"country": "France", "continent": "Europe"},
        },
    )
    prov = place["hierarchy"]["field_provenance"]["country"]
    assert prov["source"] == "wikipedia_category"
    assert prov["source_url"] == "https://en.wikipedia.org/wiki/Caen"


def test_grok_replaces_a_wikipedia_guess_and_records_model():
    place = {
        "hierarchy": {
            "country": "Germany",
            "continent": "Europe",
            "field_provenance": {
                "country": {"source": "wikipedia_category"},
                "continent": {"source": "wikipedia_category"},
            },
        }
    }
    assert ep._apply_enrichment(
        place, {"country": "Poland", "continent": "Asia"}, "grok-x"
    )
    h = place["hierarchy"]
    assert (
        h["country"] == "Poland" and h["continent"] == "Europe"
    )  # derived, not Grok's
    assert h["field_provenance"]["country"]["source"] == "grok"
    assert h["field_provenance"]["country"]["model"] == "grok-x"


def test_lower_trust_does_not_replace_higher():
    place = {}
    ep._merge_hierarchy(place, {"country": "France"}, source="grok", ref="m")
    assert not ep._merge_hierarchy(
        place, {"country": "Belgium"}, source="wikipedia_category", ref="u"
    )
    assert place["hierarchy"]["country"] == "France"


def test_value_without_provenance_is_never_overwritten():
    place = {"hierarchy": {"country": "France", "continent": "Europe"}}
    assert not ep._merge_hierarchy(place, {"country": "Belgium"}, source="geocoder")
    assert place["hierarchy"]["country"] == "France"


def test_unrecognised_grok_country_is_not_stored_and_is_alerted(monkeypatch):
    alerts = []
    monkeypatch.setattr(ep, "observe_warn_counted", lambda *a, **k: alerts.append(k))
    place = {}
    assert not ep._merge_hierarchy(place, {"country": "Normandy"}, source="grok")
    assert "hierarchy" not in place and alerts and alerts[0]["value"] == "Normandy"


def test_aliases_resolve():
    assert ep.canonical_country("USA") == "United States"
    assert ep.canonical_country("england") == "United Kingdom"
    assert ep.canonical_country("Normandy") is None
    assert ep.canonical_country(None) is None


def test_wikipedia_guess_is_asked_of_grok_once_but_legacy_is_not():
    guess = {
        "hierarchy": {
            "country": "France",
            "continent": "Europe",
            "field_provenance": {"country": {"source": "wikipedia_category"}},
        }
    }
    assert ep._needs_enrichment(guess) is True
    ep._merge_hierarchy(guess, {"country": "France"}, source="grok")
    assert ep._needs_enrichment(guess) is False
    legacy = {"hierarchy": {"country": "France", "continent": "Europe"}}
    assert ep._needs_enrichment(legacy) is False


def test_grok_prompt_carries_the_places_context():
    place = {
        "geocode_context": {
            "latitude": 49.2,
            "longitude": -0.4,
            "radius_km": 50,
            "country": "France",
            "text": None,
            "MapID": None,
            "source": "map_context",
        },
        "aliases": ["Kaen"],
        "hierarchy": {"country": "Germany"},
    }
    prompt = ep._grok_prompt("Caen", place)
    assert "49.20" in prompt and "mostly in France" in prompt
    assert "Kaen" in prompt and "Germany" in prompt
    assert prompt.startswith("Look up this WWII-era geographic location: Caen")
    assert ep._grok_prompt("Caen", None) == ep.PROMPT.format(name="Caen")


class _Grok:
    model = "grok-test"

    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def extract_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.answer


def test_enrich_place_end_to_end_writes_provenance(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(
        ep,
        "write_json_with_lock",
        lambda p, d, **k: p.write_text(json.dumps(d)) or True,
    )
    monkeypatch.setattr(ep, "inject_metadata", lambda d, entity: None)
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"current_name": "Caen"}))
    g = _Grok({"country": "France", "continent": "Europe", "region": "Normandy"})
    assert ep.enrich_place(f, g) is True
    h = json.loads(f.read_text())["hierarchy"]
    assert h["region"] == "Normandy"
    assert h["field_provenance"]["region"] == {
        "source": "grok",
        "date": h["field_provenance"]["region"]["date"],
        "model": "grok-test",
    }
    assert "Caen" in g.prompts[0]


@pytest.mark.parametrize("bad", [None, "x", 5])
def test_non_dict_hierarchy_is_left_alone(bad):
    place = {"hierarchy": bad} if bad else {}
    if bad:
        assert not ep._merge_hierarchy(place, {"country": "France"})


@pytest.mark.parametrize(
    "name,continent",
    [
        ("Dutch East Indies", "Asia"),
        ("Netherlands East Indies", "Asia"),
        ("French Indochina", "Asia"),
        ("Siam", "Asia"),
        ("Ceylon", "Asia"),
        ("Persia", "Asia"),
        ("Malaya", "Asia"),
        ("Manchukuo", "Asia"),
        ("Manchuria", "Asia"),
        ("British India", "Asia"),
        ("Burma", "Asia"),
        ("Palestine", "Asia"),
        ("Transjordan", "Asia"),
        ("Anglo-Egyptian Sudan", "Africa"),
        ("French West Africa", "Africa"),
        ("Belgian Congo", "Africa"),
        ("Rhodesia", "Africa"),
        ("Newfoundland", "North America"),
        ("Prussia", "Europe"),
    ],
)
def test_wwii_era_country_names(name, continent):
    assert ep.canonical_country(name) == name  # kept as the source names it
    assert ep.continent_of(name) == continent
    place = {}
    ep._merge_hierarchy(place, {"country": name.lower()})
    assert place["hierarchy"]["country"] == name


def test_grok_unknown_answer_is_not_asked_again(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(
        ep,
        "write_json_with_lock",
        lambda p, d, **k: p.write_text(json.dumps(d)) or True,
    )
    monkeypatch.setattr(ep, "inject_metadata", lambda d, entity: None)
    f = tmp_path / "p.json"
    f.write_text(
        json.dumps(
            {
                "current_name": "Caen",
                "hierarchy": {
                    "country": "France",
                    "continent": "Europe",
                    "field_provenance": {"country": {"source": "wikipedia_category"}},
                },
            }
        )
    )
    assert ep._needs_enrichment(json.loads(f.read_text())) is True
    g = _Grok({})  # Grok has no country: a clean, empty answer
    ep.enrich_place(f, g)
    saved = json.loads(f.read_text())
    assert saved["hierarchy"]["field_provenance"]["grok_asked_at"]
    assert ep._needs_enrichment(saved) is False
    ep.enrich_place(f, g)
    assert len(g.prompts) == 1  # never re-asked


def test_grok_error_is_not_recorded_as_an_answer(tmp_path, monkeypatch):
    data = {"current_name": "Caen"}

    def boom(*a, **k):
        raise RuntimeError("503")

    monkeypatch.setattr(ep, "_try_grok", boom)
    assert ep._enrich_place_data(data, "Caen", object()) == (False, True)
    assert "hierarchy" not in data

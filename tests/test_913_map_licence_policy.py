"""Owner decision 913: an external map's licence verdict is derived from the licence TYPE the
site states, unless the host is a government or configured public-domain source."""

import pytest

from src.extraction import map_licence
from src.extraction import openserp_maps as om


class Grok:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def extract_json(self, **_k):
        self.calls += 1
        return self.answer


def _judge(answer):
    return om._analyze_license_with_grok(
        "x.org", "https://x.org/t", "t" * 200, Grok(answer)
    )


@pytest.mark.parametrize(
    "name,reuse",
    [
        ("Public Domain", "full"), ("CC0", "full"), ("CC0 1.0 Universal", "full"),
        ("CC BY 4.0", "full"), ("cc-by", "full"), ("CC-BY-SA", "full"),
        ("Creative Commons Attribution-ShareAlike 3.0 Unported", "full"),
        ("PD-USGov", "full"), ("US Government work", "full"),
        ("CC BY-NC 4.0", "non_commercial"), ("CC-BY-NC-SA", "non_commercial"),
    ],
)  # fmt: skip
def test_recognised_licences(name, reuse):
    assert map_licence.classify(name)[1] == reuse


@pytest.mark.parametrize(
    "name",
    ["Unknown", "none", "N/A", "Copyrighted", "All Rights Reserved", "", None, 5,
     "CC BY-ND 4.0", "free to use", "CC BY-NC-ND", "Public Domain Dedication Pending Review"],
)  # fmt: skip
def test_unrecognised_licences(name):
    assert map_licence.classify(name) is None


def test_boolean_alone_is_not_enough():
    for lic in ("Unknown", "none", "n/a", "copyrighted", "", None, "weird custom"):
        v = _judge(
            {"non_commercial_allowed": True, "license": lic, "reason": "page says ok"}
        )
        assert v["allowed"] is False and "not a recognised licence" in v["reason"]


def test_missing_licence_key_not_allowed():
    assert _judge({"non_commercial_allowed": True})["allowed"] is False


def test_recognised_licence_allowed_and_recorded():
    v = _judge({"non_commercial_allowed": True, "license": "CC BY 4.0", "reason": "ok"})
    assert v["allowed"] is True and v["license"] == "CC BY 4.0"
    assert v["reason"] == "ok" and v["terms_url"] == "https://x.org/t"


def test_non_commercial_licence_allowed_for_this_check_and_labelled():
    v = _judge(
        {"non_commercial_allowed": True, "license": "CC BY-NC 4.0", "reason": "r"}
    )
    assert v["allowed"] is True and v["reason"].startswith("non-commercial use only")


def test_model_false_overrides_recognised_licence():
    v = _judge({"non_commercial_allowed": False, "license": "CC0"})
    assert v["allowed"] is False


def test_government_host_skips_grok(monkeypatch):
    g = Grok({"non_commercial_allowed": False})
    v = om._check_license_terms("https://www.archives.gov/maps/1", g)
    assert v["allowed"] is True and g.calls == 0


def test_public_domain_source_skips_grok(monkeypatch):
    monkeypatch.setattr(
        map_licence,
        "_policy",
        lambda: (frozenset(), {"cc0": ("p", "full")}, ("pd.example.org",)),
    )
    g = Grok({"non_commercial_allowed": False})
    v = om._check_license_terms("https://maps.pd.example.org/a", g)
    assert v["allowed"] is True and g.calls == 0
    assert (
        "public-domain source" in v["license"].lower()
        or "Public Domain" in v["license"]
    )
    assert map_licence.is_public_domain_host("evilpd.example.org") is None


def test_unusable_table_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(map_licence, "_CONFIG", tmp_path / "missing.yaml")
    map_licence.reset()
    try:
        assert map_licence.classify("CC0") is None
    finally:
        monkeypatch.undo()
        map_licence.reset()


# --- review fixes -------------------------------------------------------------------------------


def _cache_with(monkeypatch, verdict):
    import json

    from src.utils import search_cache

    monkeypatch.setattr(
        search_cache, "get_cached", lambda src, key: json.dumps(verdict)
    )


def test_cached_allowed_verdict_is_held_to_the_current_table(monkeypatch):
    stale = {
        "allowed": True,
        "license": "Free to use",
        "reason": "ok",
        "terms_url": None,
    }
    _cache_with(monkeypatch, stale)
    g = Grok({})
    v = om._check_license_terms("https://maps.example.net/a", g)
    assert v["allowed"] is False and "not a recognised licence" in v["reason"]
    assert g.calls == 0  # no Grok call to downgrade it


def test_cached_recognised_and_assumed_verdicts_stand(monkeypatch):
    for lic in ("CC BY 4.0", om.ASSUMED_PUBLIC_DOMAIN):
        _cache_with(monkeypatch, {"allowed": True, "license": lic, "reason": "r"})
        assert om._cached_verdict("maps.example.net")["allowed"] is True
    _cache_with(monkeypatch, {"allowed": False, "license": "Weird", "reason": "r"})
    assert om._cached_verdict("maps.example.net")["allowed"] is False


def test_unrecognised_licence_is_a_counted_warning_naming_it():
    from src.utils import observe

    observe.reset_counted_warnings()
    v = _judge({"non_commercial_allowed": True, "license": "Open Maps Licence 2"})
    assert v["allowed"] is False
    assert observe.counted_warning_totals("openserp_maps", "licence_unrecognised")
    observe.reset_counted_warnings()
    _judge({"non_commercial_allowed": False, "license": "All Rights Reserved"})
    assert not observe.counted_warning_totals("openserp_maps", "licence_unrecognised")


def test_unusable_table_alert_says_restart(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(map_licence, "_CONFIG", tmp_path / "missing.yaml")
    map_licence.reset()
    try:
        map_licence.classify("CC0")
        assert "restart" in caplog.text
    finally:
        monkeypatch.undo()
        map_licence.reset()


@pytest.mark.parametrize(
    "name", ["CC BY 3.0 US", "CC-BY-3.0-DE", "cc_by_3.0 us", "CC BY 4.0 International"]
)
def test_country_code_after_version_is_dropped(name):
    assert map_licence.classify(name)[0] == "cc_by"


def test_licence_elements_after_a_version_are_not_country_codes():
    assert map_licence.classify("CC BY 3.0 NC")[0] != "cc_by"  # not stripped to "cc by"
    assert map_licence.classify("CC BY 3.0 ND") is None
    assert map_licence.classify("attribution") is None  # bare alias dropped


def _table(monkeypatch, tmp_path, text):
    cfg = tmp_path / "t.yaml"
    cfg.write_text(text)
    monkeypatch.setattr(map_licence, "_CONFIG", cfg)
    map_licence.reset()


@pytest.mark.parametrize(
    "text",
    [
        "filler_words: [licence]\nlicences:\n  a: {reuse: full, aliases: [licence]}\n",  # empty alias
        "licences:\n  a: {reuse: full, aliases: [cc by]}\n  b: {reuse: non_commercial, aliases: [CC-BY]}\n",  # conflict
        "licences:\n  a: {reuse: full, aliases: [cc by]}\npublic_domain_hosts: {}\n",  # not a list
        "licences:\n  a: {reuse: full, aliases: [cc by]}\npublic_domain_hosts: [com]\n",  # one label
        "licences:\n  a: {reuse: full, aliases: [cc by]}\npublic_domain_hosts: [a..b]\n",
    ],
)
def test_bad_tables_are_unusable(monkeypatch, tmp_path, text):
    _table(monkeypatch, tmp_path, text)
    try:
        assert map_licence._policy() is None
        assert map_licence.classify("CC BY") is None
    finally:
        monkeypatch.undo()
        map_licence.reset()


def test_same_alias_twice_under_one_licence_and_good_hosts_are_fine(
    monkeypatch, tmp_path
):
    _table(
        monkeypatch,
        tmp_path,
        "licences:\n  a: {reuse: full, aliases: [cc by, CC-BY]}\npublic_domain_hosts: [Maps.Example.org.]\n",
    )
    try:
        assert map_licence.classify("CC BY") == ("a", "full")
        assert (
            map_licence.is_public_domain_host("x.maps.example.org")
            == "maps.example.org"
        )
    finally:
        monkeypatch.undo()
        map_licence.reset()


def test_shipped_table_has_no_bare_attribution_alias():
    import yaml

    data = yaml.safe_load(map_licence._CONFIG.read_text())
    aliases = [a for spec in data["licences"].values() for a in spec["aliases"]]
    assert "attribution" not in aliases and isinstance(
        data["public_domain_hosts"], list
    )


def test_openserp_maps_imports_map_licence_once():
    import inspect

    assert inspect.getsource(om).count("import map_licence") == 1

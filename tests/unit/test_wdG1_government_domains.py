"""G1: data-driven government hosts (config/government_domains.yaml) and shared hosts."""

import pytest

from src.extraction import openserp_maps as om
from src.utils import runtime_tables


@pytest.fixture(autouse=True)
def _fresh_tables():
    om._reset_domain_tables()
    yield
    om._reset_domain_tables()


@pytest.mark.parametrize(
    "host",
    ["gov.uk", "www.gov.uk", "x.gouv.fr", "gc.ca", "gov.ab.ca", "www.go.jp", "x.army.mil",
     "NARA.GOV.", "www.admin.ch", "history.army.mil", "a.b.c.www.gov.uk",
     "x.y.z.gov.ab.ca", "deep.sub.history.army.mil", "a.b.nara.gov"],
)  # fmt: skip
def test_government_hosts(host):
    assert om._is_government_host(host)


@pytest.mark.parametrize(
    "host",
    ["evilgov.com", "gov.uk.evil.com", "notgov.uk", "evilmil.com", "gov", "mil", "a..gov",
     "harvard.edu", "", None, "ago.th", "gov.com", "gov.co.evil.com", "notgo.jp"],
)  # fmt: skip
def test_not_government_hosts(host):
    assert not om._is_government_host(host)


@pytest.mark.parametrize(
    "url,license_,reason",
    [
        ("https://www.loc.gov/m", "Public Domain (US Government host)", "US Government host (presumed)"),
        ("https://x.army.mil/m", "Public Domain (US Government host)", "US Government host mil (presumed)"),
        ("https://www.gov.uk/m", "Public Domain (presumed: government host, United Kingdom)",
         "government host gov.uk: presumed public domain by owner policy (government documents of any government are treated as public domain; not a legal determination for this country)"),
        ("https://x.gouv.fr/m", "Public Domain (presumed: government host, France)",
         "government host gouv.fr: presumed public domain by owner policy (government documents of any government are treated as public domain; not a legal determination for this country)"),
    ],
)  # fmt: skip
def test_label_per_country(url, license_, reason):
    class Boom:
        def extract_json(self, **k):
            raise AssertionError("no Grok call for a government host")

    v = om._check_license_terms(url, Boom())
    assert v["allowed"] is True and v["license"] == license_ and v["reason"] == reason


def test_longest_domain_wins():
    assert om._government_match("a.gov.ab.ca") == (
        "gov.ab.ca",
        om._government_match("gov.ab.ca")[1],
    )


def test_shared_hosts_come_from_config(monkeypatch, tmp_path):
    (tmp_path / "shared_hosting_domains.yaml").write_text(
        "domains:\n  - example-host.org\n"
    )
    monkeypatch.setattr(om, "_CONFIG_DIR", tmp_path)
    assert om._is_shared_host("a.example-host.org")
    assert not om._is_shared_host("notexample-host.org")
    assert not om._is_shared_host("blogspot.com")  # only what the file lists


def test_shipped_shared_hosts_kept():
    for h in ("x.blogspot.com", "a.github.io", "sites.google.com", "www.wordpress.com"):
        assert om._is_shared_host(h)
    assert not om._is_shared_host("loc.gov")


def test_missing_files_alert_once_and_fail_safe(monkeypatch, tmp_path):
    alerts = []
    import src.utils.observe as ob

    monkeypatch.setattr(ob, "observe_error", lambda *a, **k: alerts.append((a, k)))
    monkeypatch.setattr(om, "_CONFIG_DIR", tmp_path)
    assert om._is_government_host("www.loc.gov")  # built-in US floor
    assert om._is_government_host("x.army.mil")
    assert not om._is_government_host("gov.uk")  # other countries: licence check runs
    assert om._is_shared_host("x.blogspot.com")  # built-in floor keeps the climb guard
    assert not om._is_shared_host("x.org")
    tables = sorted(k["table"] for _, k in alerts)
    assert tables == [
        "government_domains.yaml",
        "shared_hosting_domains.yaml",
    ]  # once each
    assert all("restore" in k["note"] for _, k in alerts)


def test_broken_yaml_alerts(monkeypatch, tmp_path):
    alerts = []
    import src.utils.observe as ob

    monkeypatch.setattr(ob, "observe_error", lambda *a, **k: alerts.append(k))
    (tmp_path / "government_domains.yaml").write_text("domains: [unclosed\n")
    monkeypatch.setattr(om, "_CONFIG_DIR", tmp_path)
    assert not om._is_government_host("gov.uk")
    assert len(alerts) == 1 and alerts[0]["problem"] == "ParserError"


@pytest.mark.parametrize(
    "body", ["domains:\n  - gov.uk\n", "domains:\n  gov.uk: 5\n", "domains: gov.uk\n"]
)
def test_wrong_shape_alerts_and_keeps_us_floor(monkeypatch, tmp_path, body):
    alerts = []
    import src.utils.observe as ob

    monkeypatch.setattr(ob, "observe_error", lambda *a, **k: alerts.append(k))
    (tmp_path / "government_domains.yaml").write_text(body)
    monkeypatch.setattr(om, "_CONFIG_DIR", tmp_path)
    assert om._is_government_host("www.loc.gov")
    assert not om._is_government_host("gov.uk")
    assert len(alerts) == 1 and "mapping" in alerts[0]["problem"]


def test_shared_hosts_wrong_shape_alerts(monkeypatch, tmp_path):
    alerts = []
    import src.utils.observe as ob

    monkeypatch.setattr(ob, "observe_error", lambda *a, **k: alerts.append(k))
    (tmp_path / "shared_hosting_domains.yaml").write_text("domains:\n  a: b\n")
    monkeypatch.setattr(om, "_CONFIG_DIR", tmp_path)
    assert om._is_shared_host("x.blogspot.com")  # fallback floor
    assert len(alerts) == 1 and "list" in alerts[0]["problem"]


def test_tables_registered_and_valid():
    from pathlib import Path

    for f in ("config/government_domains.yaml", "config/shared_hosting_domains.yaml"):
        assert runtime_tables.REQUIRED_RUNTIME_TABLES[f] == "domains"
    root = Path(__file__).resolve().parents[2]
    assert runtime_tables.check_runtime_tables(root) == []


def test_entries_are_normalised_and_the_us_floor_always_applies(monkeypatch):
    from src.extraction import openserp_maps as om

    real = om._load_domain_table

    def only_uk(name, mapping=False):
        return {"gov.uk": "United Kingdom"} if mapping else real(name, mapping)

    only_uk.cache_clear = real.cache_clear  # the module's reset fixture calls it
    monkeypatch.setattr(om, "_load_domain_table", only_uk)
    # the floor applies though the table lacks gov
    assert om._is_government_host("www.nara.gov")
    assert om._is_government_host("x.gov.uk")
    assert om._normalised({".Gov.UK.": "UK"}) == {"gov.uk": "UK"}

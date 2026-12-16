"""Round WL group G5: stub refusal, fail-closed licence blacklist, GHCN-D far-station flag."""

import pytest

import src.enrichment.fetch_review as FR
import src.enrichment.ghcnd as g
import src.enrichment.source_retrieval as sr
from src.utils import find_pages
from tests import test_ghcnd_pinned as tg


# ---- item 1: no kept page -> refused ----------------------------------------------------------
class _S3:
    def __init__(self):
        self.puts = []

    def put_object(self, **kw):
        self.puts.append(kw)


def test_find_without_kept_page_is_refused_with_counted_warning(monkeypatch):
    monkeypatch.setattr(find_pages, "load", lambda params: None)
    monkeypatch.setattr(FR, "_read_status", lambda fid: "affirmed")
    s3 = _S3()
    warned, marked = [], []
    monkeypatch.setattr(FR, "list_affirmed", lambda: [{"fetch_event_id": "e1"}])
    monkeypatch.setattr(FR, "_s3_client_and_bucket", lambda: (s3, "b"))
    monkeypatch.setattr(FR, "set_review_status", lambda *a: marked.append(a) or True)
    monkeypatch.setattr(
        FR, "observe_warn_counted", lambda s, e, **k: warned.append((s, e))
    )
    monkeypatch.setattr(FR, "observe_anomaly", lambda *a, **k: None)
    out = FR.submit_affirmed_batch()
    assert out["submitted"] == 0 and out["skipped"] == 1
    assert s3.puts == [] and marked == []  # nothing uploaded, status unchanged
    assert ("fetch_review", "no_kept_page") in warned


def test_batch_failure_is_escalated_not_just_logged(monkeypatch):
    monkeypatch.setattr(find_pages, "load", lambda params: b"<html>x</html>")
    monkeypatch.setattr(FR, "_read_status", lambda fid: "affirmed")

    class Bad:
        def put_object(self, **kw):
            raise RuntimeError("s3 down")

    warned = []
    monkeypatch.setattr(FR, "list_affirmed", lambda: [{"fetch_event_id": "e1"}])
    monkeypatch.setattr(FR, "_s3_client_and_bucket", lambda: (Bad(), "b"))
    monkeypatch.setattr(FR, "_claim_content_hash", lambda d, s: FR.CLAIM_ERROR)
    monkeypatch.setattr(
        FR, "observe_warn_counted", lambda s, e, **k: warned.append((s, e))
    )
    monkeypatch.setattr(FR, "observe_anomaly", lambda *a, **k: None)
    assert FR.submit_affirmed_batch()["skipped"] == 1
    assert ("fetch_review", "submit_failed") in warned


def test_no_bucket_is_an_error_alert(monkeypatch):
    errs = []
    monkeypatch.setattr(FR, "list_affirmed", lambda: [{"fetch_event_id": "e1"}])
    monkeypatch.setattr(FR, "_s3_client_and_bucket", lambda: (None, ""))
    monkeypatch.setattr(FR, "observe_error", lambda s, e, **k: errs.append((s, e)))
    assert FR.submit_affirmed_batch()["skipped"] == 1
    assert ("fetch_review", "submit_no_bucket") in errs


# ---- item 2: blacklist fails closed -----------------------------------------------------------
def test_default_blacklist_path_is_not_cwd_relative():
    assert sr.DEFAULT_BLACKLIST.is_absolute() and sr.DEFAULT_BLACKLIST.exists()


def test_malformed_blacklist_raises_and_alerts(tmp_path, monkeypatch):
    errs = []
    monkeypatch.setattr(sr, "observe_error", lambda s, e, **k: errs.append((s, e)))
    bad = tmp_path / "b.yaml"
    bad.write_text("blacklist: [unclosed")
    with pytest.raises(sr.BlacklistUnavailable):
        sr.load_blacklist(bad)
    bad.write_text("- just\n- a list\n")
    with pytest.raises(sr.BlacklistUnavailable):
        sr.load_blacklist(bad)
    assert errs == [("source_retrieval", "blacklist_unreadable")] * 2


def test_retrieve_downloads_nothing_when_blacklist_unreadable(tmp_path, monkeypatch):
    def boom():
        raise sr.BlacklistUnavailable("x")

    monkeypatch.setattr(sr, "load_blacklist", boom)
    monkeypatch.setattr(
        sr, "_download_to_quarantine", lambda *a: pytest.fail("downloaded")
    )
    res = sr.retrieve_source({"resource_urls": ["https://ebay.com/x"]}, tmp_path)
    assert res["status"] == "error" and "blacklist" in res["reason"]


# ---- item 3: GHCN-D distance cap and no-data listing ------------------------------------------
def test_far_station_is_recorded_flagged_never_shown_as_local_weather():
    stations = g.parse_stations(tg.STATIONS_TXT)
    day = {"PRCP": [("FAR00000001", 30.0)]}  # ~170 km from Bastogne
    default = g.build_observed(day, stations, *tg.BASTOGNE, "1944-12-16", "v1")
    assert default and default["far_station"] is True  # past the 150 km default cap
    assert default["element_stations"]["PRCP"]["far_station"] is True
    assert default["station_distance_km"] > 100
    local = g.build_observed(day, stations, *tg.BASTOGNE, "1944-12-16", "v1", 500.0)
    assert local and local["far_station"] is False


def test_a_station_on_another_continent_is_no_record_of_the_place():
    stations = {"AUS00000001": (-33.9, 151.2, "SYDNEY")}
    day = {"TMAX": [("AUS00000001", 250.0)]}
    assert g.build_observed(day, stations, *tg.BASTOGNE, "1944-12-16", "v1") is None


def test_distance_is_recorded_for_a_near_station():
    stations = g.parse_stations(tg.STATIONS_TXT)
    day = {"TMAX": [("NEAR0000001", -25.0)]}
    obs = g.build_observed(day, stations, *tg.BASTOGNE, "1944-12-16", "v1")
    assert 0 < obs["station_distance_km"] <= g.DEFAULT_MAX_STATION_KM
    assert obs["far_station"] is False


@pytest.mark.parametrize(
    "cfg,want",
    [
        ({}, g.DEFAULT_MAX_STATION_KM),
        ({"weather": {"ghcnd_max_station_km": 12}}, 12.0),
        ({"weather": {"ghcnd_max_station_km": "x"}}, g.DEFAULT_MAX_STATION_KM),
        ({"weather": {"ghcnd_max_station_km": -3}}, g.DEFAULT_MAX_STATION_KM),
    ],
)
def test_max_station_km_config(monkeypatch, cfg, want):
    import src.utils.config as c

    monkeypatch.setattr(c, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(g, "observe_warn_counted", lambda *a, **k: None)
    assert g.max_station_km() == want

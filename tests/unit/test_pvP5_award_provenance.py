"""PV P5: award citations carry the preserved page path and the TRUE fetch date."""

import os
from unittest.mock import MagicMock, patch

from src.enrichment.award_hall_of_valor import HallOfValorSource
from src.enrichment.award_polite_source import PoliteSource
from src.enrichment.award_sources import AwardCitation

URL = "https://valor.militarytimes.com/recipient/recipient-1/"


class Store:
    def __init__(self, fail=False):
        self.files, self.writes, self.fail = {}, 0, fail

    def exists(self, p):
        return p in self.files

    def write_bytes(self, p, b):
        if self.fail:
            raise OSError("boom")
        self.writes += 1
        self.files[p] = b

    def read_bytes(self, p):
        return self.files[p]


def _resp():
    r = MagicMock()
    r.status_code = 200
    r.headers = {"Content-Type": "text/html"}
    return r


def _src(tmp_path, storage):
    s = PoliteSource(
        tmp_path, source_id="src", crawl_delay=0, session=MagicMock(), storage=storage
    )
    return s


def _do_get(s, text="<html>x</html>"):
    r = _resp()
    r.text = text
    with (
        patch.object(s, "_ssrf_ok", return_value=["1.1.1.1"]),
        patch.object(s, "_pinned_fetch", return_value=r),
        patch("src.enrichment.award_polite_source._cap_body", return_value=True),
        patch("src.enrichment.award_polite_source._throttle_host"),
    ):
        return s.polite_get(URL)


def test_fetch_records_preserved_path_and_fetch_time(tmp_path):
    st = Store()
    s = _src(tmp_path, st)
    assert _do_get(s) == "<html>x</html>"
    prov = s.page_provenance(URL)
    assert prov["preserved_path"] in st.files
    assert prov["retrieved_date"] and len(prov["retrieved_date"]) == 10


def test_cache_hit_reuses_stored_provenance_not_run_date(tmp_path):
    st = Store()
    s = _src(tmp_path, st)
    _do_get(s)
    meta = next(tmp_path.glob("*.meta.json"))
    meta.write_text(
        '{"fetched_at": "2020-01-02T03:04:05+00:00", "preserved_path": "award_sources/src/x.html"}'
    )
    assert s.polite_get(URL) == "<html>x</html>"  # cache hit
    assert s.page_provenance(URL) == {
        "retrieved_date": "2020-01-02",
        "preserved_path": "award_sources/src/x.html",
    }
    assert st.writes == 1  # not re-preserved


def test_cache_hit_preserves_once_when_missing(tmp_path):
    st = Store()
    s = _src(tmp_path, None)
    _do_get(s)
    s2 = _src(tmp_path, st)
    s2.polite_get(URL)
    s2.polite_get(URL)
    assert st.writes == 1
    assert s2.page_provenance(URL)["preserved_path"] in st.files


def _key(tmp_path):
    import hashlib

    return tmp_path / f"{hashlib.sha256(URL.encode()).hexdigest()[:16]}.html"


def test_legacy_cache_has_no_date_never_mtime(tmp_path):
    s = _src(tmp_path, None)
    key = _key(tmp_path)
    key.write_text("old")
    os.utime(key, (1_000_000_000, 1_000_000_000))
    assert s.page_provenance(URL)["retrieved_date"] is None


def test_write_failure_keeps_observed_fetch_date(tmp_path):
    s = _src(tmp_path, Store())
    with patch("os.replace", side_effect=OSError("ro")):
        _do_get(s)
    assert not list(tmp_path.glob("*.meta.json"))
    prov = s.page_provenance(URL)
    assert prov["retrieved_date"] and prov["preserved_path"]


def test_refetch_keeps_date_of_preserved_bytes(tmp_path):
    st = Store()
    s = _src(tmp_path, st)
    _do_get(s)
    meta = next(tmp_path.glob("*.meta.json"))
    import json

    d = json.loads(meta.read_text())
    d["fetched_at"] = "2020-01-02T03:04:05+00:00"
    meta.write_text(json.dumps(d))
    _key(tmp_path).unlink()  # cache lost -> re-fetch; preserved copy already exists
    _do_get(s, "<html>new</html>")
    assert s.page_provenance(URL)["retrieved_date"] == "2020-01-02"
    assert st.writes == 1


def test_invalid_sidecar_fields_ignored_with_alert(tmp_path):
    s = _src(tmp_path, None)
    _key(tmp_path).write_text("x")
    (tmp_path / (_key(tmp_path).name + ".meta.json")).write_text(
        '{"fetched_at": "yesterday", "preserved_path": "../etc/passwd"}'
    )
    with patch("src.utils.observe.observe_warn_counted") as w:
        prov = s.page_provenance(URL)
    assert prov == {"retrieved_date": None, "preserved_path": None}
    assert w.call_count == 2


def test_hov_removed_citation_drops_preserved_path_and_match_rule():
    from src.enrichment.award_hall_of_valor import _apply_verdict

    for outcome, detail in (("removed", "Other Person"),):
        award = {
            "citation_text": "c",
            "source_name": HallOfValorSource.name,
            "source_url": URL,
            "preserved_path": "award_sources/x/1.html",
            "match_rule": "old",
            "verified": True,
        }
        _apply_verdict(award, "John Smith", outcome, detail)
        assert "preserved_path" not in award and "match_rule" not in award


def test_preserve_failure_alerts(tmp_path):
    s = _src(tmp_path, Store(fail=True))
    with patch("src.utils.observe.observe_warn_counted") as w:
        _do_get(s)
    assert w.called
    assert s.page_provenance(URL)["preserved_path"] is None


def test_hov_citation_carries_provenance(tmp_path):
    s = HallOfValorSource(tmp_path, session=MagicMock(), storage=Store())
    html = (
        "<title>John Smith - Hall of Valor</title><p>The President takes pleasure in presenting "
        "the Silver Star to Private John Smith for gallantry in action in 1944 near Anzio, "
        "displaying extraordinary heroism and conspicuous courage under fire.</p>"
    )
    with patch.object(
        s,
        "page_provenance",
        return_value={"retrieved_date": "2021-05-05", "preserved_path": "k/p.html"},
    ):
        out = s._citations_from_page(URL, html, "John Smith", "")
    assert out, "expected a citation"
    assert out[0].retrieved_date == "2021-05-05"
    assert out[0].preserved_path == "k/p.html"


def test_attach_copies_preserved_path_and_date():
    from src.enrichment import award_sources as a

    award = {"retrieved_date": "1999-01-01"}
    c = AwardCitation(
        "t", "n", "u", "2021-05-05", preserved_path="k/p.html", verified=True
    )
    with patch.object(a, "_first_match", return_value=(c, [])):
        assert a._source_one_award(award, "John", [MagicMock()])
    assert award["preserved_path"] == "k/p.html"
    assert award["retrieved_date"] == "2021-05-05"
    c2 = AwardCitation("t", "n", "u", None, verified=True)
    with patch.object(a, "_first_match", return_value=(c2, [])):
        a._source_one_award(award, "John", [MagicMock()])
    assert (
        "retrieved_date" not in award
    )  # unknown date is never replaced by the run date

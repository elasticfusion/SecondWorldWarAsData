"""Backlog batch E (G1): enrichment-module fixes, each with its observability."""

import io
import json
from unittest.mock import MagicMock

import pytest
from PIL import Image


@pytest.fixture
def warns(monkeypatch):
    """Record observe_warn_counted calls of every module this batch touched."""
    import phase3_enqueue_openserp as p3
    from src.enrichment import (
        award_hall_of_valor,
        award_registry,
        enrichment_gate,
        followed_links,
        openserp_enrichment,
        unit_patch,
    )
    from src.extraction import enrich_biographies

    seen = []

    def rec(scope, event, **kw):
        seen.append((scope, event))
        return 1

    for mod in (
        award_hall_of_valor,
        award_registry,
        enrichment_gate,
        followed_links,
        openserp_enrichment,
        unit_patch,
        enrich_biographies,
    ):
        monkeypatch.setattr(mod, "observe_warn_counted", rec)
    import src.utils.observe as obs

    monkeypatch.setattr(obs, "observe_warn_counted", rec)  # grokipedia looks it up late
    monkeypatch.setattr(
        p3, "observe_warn", lambda scope, event, **kw: seen.append((scope, event))
    )
    return seen


# ---- hall of valor: truncation marker ----------------------------------------------------


def test_long_citation_is_cut_with_a_marker_and_counted(warns):
    from src.enrichment import award_hall_of_valor as hov

    prose = "x" * 70 + " for extraordinary heroism in action " + "word " * 2000
    cite = hov._extract_citation(prose)
    assert cite.endswith(hov.CITATION_TRUNCATED_MARKER)
    assert len(cite) <= hov._MAX_CITATION_CHARS + len(hov.CITATION_TRUNCATED_MARKER)
    assert ("award_hall_of_valor", "citation_truncated") in warns


def test_short_citation_is_untouched(warns):
    from src.enrichment import award_hall_of_valor as hov

    prose = "x" * 70 + " for extraordinary heroism in action at the bridge."
    assert hov._extract_citation(prose).endswith("at the bridge.")
    assert not warns


# ---- award registry ----------------------------------------------------------------------


def test_missing_registry_warns_and_is_not_cached(tmp_path, warns):
    from src.enrichment import award_registry as reg

    path = tmp_path / "reg.yaml"
    assert reg.load_registry(str(path)) == ()
    assert ("award_registry", "registry_missing") in warns
    path.write_text("sources:\n  - {id: a, enabled: true, adapter: hall_of_valor}\n")
    assert len(reg.load_registry(str(path))) == 1  # the miss was not cached


def test_unimplemented_enabled_adapter_warns(warns):
    from src.enrichment import award_registry as reg

    assert reg.build_source({"id": "x", "enabled": True, "adapter": "nope"}) is None
    assert ("award_registry", "adapter_not_implemented") in warns


def test_selector_builds_sources_once_per_code(monkeypatch):
    from src.enrichment import award_registry as reg

    calls = []
    monkeypatch.setattr(
        reg, "sources_for", lambda code, **kw: calls.append(code) or [object()]
    )
    sel = reg.make_selector(storage=None)
    first = sel("USA")
    assert sel("USA") is first and sel("GBR") is not first
    assert calls == ["USA", "GBR"]


# ---- award sources -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "award,power",
    [
        ("Croix de Guerre 1940", "BEL"),
        ("Croix de Guerre", "FRA"),
        ("Silver Star Medal", "USA"),
        ("Distinguished Flying Cross", None),  # USA and GBR both issue it: ambiguous
        ("Air Medal", "USA"),
        ("Royal Air Medals of nothing", None),
    ],
)
def test_awarding_power_longest_whole_phrase(award, power):
    from src.enrichment.award_sources import awarding_power

    assert awarding_power(award) == power


def test_gathering_awards_does_not_add_a_profile():
    from src.enrichment.award_sources import _gather_person_awards

    person = {"name": "A B"}
    assert _gather_person_awards(person) == ([], "A B")
    assert "biographical_profile" not in person


# ---- followed links ----------------------------------------------------------------------


def test_an_anchor_open_at_eof_is_a_link(monkeypatch, warns):
    from src.enrichment import followed_links as fl

    monkeypatch.setattr(fl, "_not_flagged", lambda links, page: links)
    got = fl.candidates("https://a.org/x", '<a href="/y">Last link', config={})
    assert got == [("https://a.org/y", "Last link")]


def test_config_failure_is_warned(monkeypatch, warns):
    from src.enrichment import followed_links as fl
    import src.utils.config as cfg

    monkeypatch.setattr(cfg, "load_config", MagicMock(side_effect=OSError("x")))
    assert fl._loaded_config() == {}
    assert ("followed_links", "config_unreadable") in warns


def test_kept_page_failure_is_warned(monkeypatch, warns):
    from src.enrichment import followed_links as fl
    from src.utils import find_pages

    monkeypatch.setattr(find_pages, "lookup", MagicMock(side_effect=OSError("x")))
    assert fl.kept_html("https://a.org/x") == ""
    assert ("followed_links", "kept_page_unreadable") in warns


# ---- enrichment gate ---------------------------------------------------------------------


def test_string_stamp_does_not_raise(warns):
    import time

    from src.enrichment.enrichment_gate import should_check_enrichment

    assert (
        should_check_enrichment({"enrichment_checked_at": str(int(time.time()))})
        is False
    )
    assert should_check_enrichment({"enrichment_checked_at": "yesterday"}) is True
    assert ("enrichment_gate", "checked_at_unparseable") in warns


def test_unparseable_last_search_is_warned(warns):
    from src.enrichment.enrichment_gate import should_re_search

    assert should_re_search({"last_enrichment_search": "not a date"}) is True
    assert ("enrichment_gate", "last_search_unparseable") in warns


# ---- grokipedia --------------------------------------------------------------------------

SEARCH = (
    '<a href="/page/Bruce_Willis">x</a><a href="/page/Bruce_C._Clarke">y</a>'
    '<a href="/page/M4_Sherman">z</a>'
)


def test_first_page_url_requires_the_slug_to_match_the_name():
    from src.enrichment.grokipedia import first_page_url

    assert first_page_url(SEARCH).endswith("Bruce_Willis")  # no name: unchanged
    assert first_page_url(SEARCH, "Bruce Clarke").endswith("Bruce_C._Clarke")
    assert first_page_url(SEARCH, "Sherman tank M4").endswith("M4_Sherman")
    assert first_page_url(SEARCH, "Omar Bradley") is None


def test_a_page_rendered_by_another_entity_is_answered_from_the_cache(monkeypatch):
    from src.enrichment import grokipedia as g

    store = {}
    import src.utils.search_cache as sc

    monkeypatch.setattr(sc, "get_cached", lambda ns, k: store.get((ns, k)))
    monkeypatch.setattr(
        sc, "cache_result", lambda ns, k, v, **kw: store.__setitem__((ns, k), v)
    )
    monkeypatch.setattr(g, "_grokipedia_dedup_skip", lambda url: bool(store))
    monkeypatch.setattr(g, "_render_grokipedia_text", lambda u, t: "Article text")
    monkeypatch.setattr(g, "_finalize_grokipedia", lambda u, r: None)
    url = "https://grokipedia.com/page/X"
    assert g.fetch_grokipedia_rendered(url) == "Article text"
    # the registry now says "fetched": the second entity still gets the text
    assert g.fetch_grokipedia_rendered(url) == "Article text"


def test_registry_failure_in_dedup_is_warned(monkeypatch, warns):
    from src.enrichment import grokipedia as g
    from src.utils import url_registry

    monkeypatch.setattr(
        url_registry, "should_fetch_content", MagicMock(side_effect=OSError("x"))
    )
    assert g._grokipedia_dedup_skip("https://grokipedia.com/page/X") is False
    assert ("grokipedia", "url_registry_failed") in warns


# ---- unit patch --------------------------------------------------------------------------


def _png(size):
    buf = io.BytesIO()
    Image.new("RGB", size, (9, 9, 9)).save(buf, "PNG")
    return buf.getvalue()


def test_patch_vision_runs_largest_first_and_stops_at_the_first_yes(monkeypatch, warns):
    from src.enrichment import unit_patch as up

    sizes = {"https://a/1": (10, 10), "https://a/2": (40, 40), "https://a/3": (20, 20)}
    monkeypatch.setattr(up, "_safe_url", lambda u: u)
    monkeypatch.setattr(up, "_download", lambda u: _png(sizes[u]))
    asked = []

    def vision(data, unit, nat, client):
        asked.append(Image.open(io.BytesIO(data)).size)
        return {"model": "m", "request_id": "r", "checked_at": "t"}

    monkeypatch.setattr(up, "_vision_is_patch", vision)
    best = up._select_best_patch([{"url": u} for u in sizes], "u", "US", MagicMock())
    assert asked == [(40, 40)]  # one paid call
    assert best["width"] == 40 and "area" not in best


def test_patch_no_decodable_candidate_warns_and_pays_nothing(monkeypatch, warns):
    from src.enrichment import unit_patch as up

    monkeypatch.setattr(up, "_safe_url", lambda u: u)
    monkeypatch.setattr(up, "_download", lambda u: b"<html>")
    vision = MagicMock()
    monkeypatch.setattr(up, "_vision_is_patch", vision)
    assert (
        up._select_best_patch([{"url": "https://a/1"}], "u", "US", MagicMock()) is None
    )
    vision.assert_not_called()
    assert ("unit_patch", "no_decodable_candidate") in warns


def test_patch_without_output_root_warns(warns):
    from src.enrichment import unit_patch as up

    out = up.acquire_unit_patch(
        [{"url": "https://a/1"}],
        group_id="g",
        unit_name="u",
        nationality="US",
        grok_client=MagicMock(),
        output_root=None,
    )
    assert out is None and ("unit_patch", "no_output_root") in warns


def test_group_patch_candidates_come_from_an_image_search(monkeypatch):
    from src.enrichment import openserp_enrichment as oe
    from src.enrichment import unit_patch as up

    monkeypatch.setattr(oe, "unit_patch_queries", lambda n, nat: ["q patch"])
    imgs = MagicMock(
        return_value=[{"url": "https://a/p.png", "page_url": "https://a/"}]
    )
    monkeypatch.setattr(oe, "_search_openserp_images", imgs)
    monkeypatch.setattr(
        oe, "_search_openserp", MagicMock(side_effect=AssertionError("web search"))
    )
    got = {}
    monkeypatch.setattr(
        up, "acquire_unit_patch", lambda c, **kw: got.update(c=c) or {"url": "u"}
    )
    assert oe._acquire_group_unit_patch(
        "1st ID", "US", "gid", "http://o", MagicMock(), None
    )
    assert got["c"][0]["url"] == "https://a/p.png"


def test_group_patch_failure_is_warned(monkeypatch, warns):
    from src.enrichment import openserp_enrichment as oe

    monkeypatch.setattr(
        oe, "_acquire_group_unit_patch", MagicMock(side_effect=ValueError("boom"))
    )
    assert oe._apply_group_unit_patch({}, "n", "US", "u", MagicMock(), None) is False
    assert ("openserp_enrichment", "unit_patch_failed") in warns


# ---- web photos --------------------------------------------------------------------------


def test_spent_budget_makes_no_text_prefilter_call(monkeypatch):
    from src.enrichment import web_photos as wp

    prefilter = MagicMock()
    monkeypatch.setattr(wp, "_prefilter", prefilter)
    budget = wp.Budget(0)
    out = wp.find_photos(
        [{"url": "https://a/p.jpg"}], MagicMock(), MagicMock(), [], 3, budget
    )
    assert out == []
    prefilter.assert_not_called()


# ---- biographies -------------------------------------------------------------------------


def test_a_failed_billed_extraction_is_not_paid_twice(monkeypatch, warns):
    from src.extraction import enrich_biographies as eb

    marked = []
    monkeypatch.setattr(eb, "_mark_transient_miss", lambda n, r: marked.append(n))
    grok = MagicMock()
    grok.extract_json.side_effect = RuntimeError("503")
    assert (
        eb.extract_biographical_data("Bruce Clarke", "text", "Wikipedia", grok) is None
    )
    assert grok.extract_json.call_count == 1  # no use_cache=False re-pay
    assert marked == ["Bruce Clarke"]  # left unstamped: not "no data"
    assert ("enrich_biographies", "grok_extract_failed") in warns


def test_an_empty_answer_is_no_data_and_not_a_failure(monkeypatch, warns):
    from src.extraction import enrich_biographies as eb

    monkeypatch.setattr(eb, "_mark_transient_miss", MagicMock())
    grok = MagicMock()
    grok.extract_json.return_value = {}
    assert eb.extract_biographical_data("X Y", "t", "s", grok) is None
    assert grok.extract_json.call_count == 1 and not warns


def test_worker_failure_is_counted_and_heartbeat_stops(monkeypatch, tmp_path, warns):
    from pathlib import Path

    from src.extraction import enrich_biographies as eb
    import src.utils.heartbeat as hb

    stopped = []

    class HB:
        def __init__(self, **kw):
            pass

        def start(self):
            pass

        def ping(self, *_):
            pass

        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(hb, "Heartbeat", HB)
    monkeypatch.setattr(
        eb, "enrich_person_biography", MagicMock(side_effect=ValueError("bug"))
    )
    anomalies = []
    monkeypatch.setattr(eb, "observe_anomaly", lambda *a, **kw: anomalies.append(kw))
    n = eb._enrich_people_parallel(
        [Path("a.json"), Path("b.json")], MagicMock(), False, 2
    )
    assert n == 0 and stopped == [True]
    assert ("enrich_biographies", "person_worker_failed") in warns
    assert anomalies[0]["needed"] == 2 and anomalies[0]["failed"] == 2


def test_group_lookup_failure_raises_and_blocks_provisional_creation(
    monkeypatch, warns
):
    from src.extraction import enrich_biographies as eb
    import src.dedup.unit_key as uk

    eb._unit_key.cache_clear()
    monkeypatch.setattr(uk, "derive_unit_key", MagicMock(side_effect=ValueError("x")))
    with pytest.raises(eb.GroupLookupFailed):
        eb._find_group_file_by_key("9th Division", {"a": "a.json"}, None)
    assert ("biographies", "group_lookup_failed") in warns
    create = MagicMock()
    monkeypatch.setattr(eb, "_validate_and_canonicalize_unit", create)
    assert (
        eb._resolve_or_create_group_file(
            "9th Division", {"a": "a.json"}, None, MagicMock(), {}
        )
        is None
    )
    create.assert_not_called()
    eb._unit_key.cache_clear()


def test_award_persist_failure_is_warned(monkeypatch, warns):
    from src.extraction import enrich_biographies as eb

    monkeypatch.setattr(
        eb, "_persist_award_attempts", MagicMock(side_effect=OSError("x"))
    )
    eb._persist_award_errors({}, object())
    assert ("enrich_biographies", "award_errors_not_persisted") in warns


# ---- phase 3 fill ------------------------------------------------------------------------


def test_fill_uses_load_record_and_counts_skipped(tmp_path, monkeypatch, warns):
    import phase3_enqueue_openserp as p3
    import src.enrichment.openserp_plan as plan_mod
    from src.enrichment import openserp_enrichment as oe

    (tmp_path / "people").mkdir()
    (tmp_path / "people" / "ok.json").write_text(json.dumps({"name": "A B"}))
    (tmp_path / "people" / "list.json").write_text("[1, 2]")  # not a record
    (tmp_path / "people" / "bad.json").write_text("{nope")
    monkeypatch.setattr(plan_mod, "plan", lambda k, d, limit=None: [("q", False, 0, 5)])
    monkeypatch.setattr(oe, "search_is_cached", lambda *s: False)
    reported = []
    import src.utils.entity_records as er

    monkeypatch.setattr(
        er, "report_corrupt", lambda f, scope, e: reported.append(f.name)
    )
    msgs = p3.build_messages(tmp_path, "B", "r")
    assert [m["entity_path"] for m in msgs] == ["people/ok.json"]
    assert sorted(reported) == ["bad.json", "list.json"]  # alerted, not debug-skipped
    assert ("phase3", "openserp_fill_records_skipped") in warns

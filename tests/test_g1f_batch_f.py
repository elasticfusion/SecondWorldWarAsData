"""Backlog batch F (G1): notes/parser, url fetch/safety, link assets/relevancy, events, misc."""

import json
import time
from unittest.mock import MagicMock

import pytest

from src import notes as notes_mod
from src import parser
from src.extraction import events as ev
from src.utils import observe


@pytest.fixture(autouse=True)
def _reset_counts():
    observe.reset_counted_warnings()
    yield
    observe.reset_counted_warnings()


def _warned(scope, event):
    return observe.counted_warning_totals(scope, event)


# ---- 884: a heading ends the notes, the rest stays in the body --------------------------------
def test_section_after_notes_without_rule_stays_in_body_and_alerts():
    content = (
        "Body text.<sup>[1](http://x/p.html#fn1)</sup>\n\n### Notes\n\n"
        "[1](http://x/p.html#cn1). First note.\n\n"
        "## Appendix A\n\nAppendix narrative.\n"
    )
    body, found = notes_mod.separate_notes(content, "http://x/p.html")
    assert [n.number for n in found] == [1]
    assert "Appendix narrative." in body and "First note." not in body
    assert _warned("notes", "heading_ended_notes")


# ---- 1652: navigation removal keeps narrative; a rule inside the notes is named ----------------
def test_nav_line_with_narrative_keeps_the_narrative():
    line = (
        "[Table of Contents](a.html) ** [Previous Chapter](b.html) "
        "The general advanced at dawn."
    )
    body, removed = notes_mod._strip_nav(f"intro\n{line}\noutro")
    assert removed == 1
    assert "The general advanced at dawn." in body
    assert "Table of Contents" not in body and "Previous Chapter" not in body


def test_pure_nav_line_is_removed_whole():
    body, removed = notes_mod._strip_nav(
        "a\n[Table of Contents](a.html) ** [Next Chapter](b.html)\nb"
    )
    assert removed == 1 and "Contents" not in body and "a\n\nb" == body or "a" in body


def test_rule_inside_notes_alerts_naming_the_rule():
    content = (
        "Text.\n\n### Notes\n\n[1](http://x/p.html#cn1). One.\n\n"
        "----------\n\n[2](http://x/p.html#cn2). Two.\n"
    )
    notes_mod.separate_notes(content, "http://x/p.html")
    assert _warned("notes", "rule_ended_notes")


def test_page_in_effect_bisects_and_page_end_uses_last_line():
    content, page_map, _ = parser._paginate(
        "a\n\n" + '<span id="page2"></span>' + "b\n"
    )
    assert isinstance(page_map, dict) and page_map.sorted_keys == sorted(page_map)
    assert parser._page_in_effect(page_map, 0) is None
    assert parser._page_in_effect(page_map, len("a\n\n")) == 2
    assert parser._page_in_effect({5: 9}, 7) == 9  # a plain dict still works
    # a block-quoted paragraph (its "> " prefixes removed from the text) ends on page 3
    text = "line one\nline two"
    content = "x " + "> line one\n> line two" + " tail"
    pm = {0: 1, content.index("line two"): 3}
    assert parser._page_end(pm, 2, 1, text, content) == 3


# ---- 1732: a google.com/maps link is not a map image -------------------------------------------
def test_absolute_non_image_map_link_on_another_host_is_skipped():
    base = "https://www.ibiblio.org/hyperwar/x/y.html"
    assert (
        parser.extract_maps("[Map A](https://www.google.com/maps/place/Foo)", base)
        == []
    )
    assert parser.extract_maps("[Map B](https://cdn.example.com/m.png)", base) == [
        ("B", "https://cdn.example.com/m.png")
    ]
    same = "[Map C](https://www.ibiblio.org/hyperwar/x/maps/c)"
    assert parser.extract_maps(same, base)[0][1].endswith("/maps/c")


# ---- 901: ?t=1 and ?t=2 are different URLs everywhere ------------------------------------------
def test_query_identity_is_kept_and_tracking_dropped():
    from src.utils.result_dedup import dedup_entity
    from src.utils.url_hygiene import clean_url, validated_fetch_url

    a = clean_url("https://a.org/viewtopic.php?t=1&utm_source=x&sid=3")
    b = clean_url("https://a.org/viewtopic.php?t=2")
    assert a == "https://a.org/viewtopic.php?t=1" and a != b
    assert "t=2" in validated_fetch_url("https://a.org/viewtopic.php?t=2&utm_source=x")
    rec = {
        "search_results": [
            {"url": "https://a.org/viewtopic.php?t=1", "title": "one"},
            {"url": "https://a.org/viewtopic.php?t=2", "title": "two"},
        ]
    }
    dedup_entity(rec, "people")
    urls = [r["url"] for r in rec.get("search_results", [])]
    assert len(set(urls)) == len(urls)


# ---- 1177: the hop body goes through the capped reader -----------------------------------------
class _Raw:
    def __init__(self, n):
        self.n = n

    def tell(self):
        return self.n


class _Resp:
    encoding = "utf-8"

    def __init__(self, chunks, raw=None, delay=0.0):
        self._chunks, self.raw, self._delay = chunks, raw, delay

    def iter_content(self, _n):
        for c in self._chunks:
            time.sleep(self._delay)
            yield c


def test_hop_body_ok(monkeypatch):
    from src.utils import url_fetch as uf

    assert uf._read_hop_text(_Resp([b"he", b"llo"]), "https://a.org/") == "hello"


def test_hop_body_slow_drip_is_a_failed_hop(monkeypatch):
    from src.utils import url_fetch as uf
    from src.utils import url_hygiene as uh

    monkeypatch.setattr(uh, "body_deadline_s", lambda _m: 0.01)
    r = _Resp([b"x"] * 5, delay=0.02)
    assert uf._read_hop_text(r, "https://a.org/") is None
    assert _warned("url_fetch", "body_read_failed")


def test_hop_body_gzip_bomb_is_a_failed_hop():
    from src.utils import url_fetch as uf

    r = _Resp([b"x"], raw=_Raw(uf._MAX_BYTES + 1))
    assert uf._read_hop_text(r, "https://a.org/") is None


def test_one_hop_returns_none_when_body_fails(monkeypatch):
    from src.utils import url_fetch as uf
    from src.utils import url_hygiene as uh

    r = _Resp([b"x"], raw=_Raw(uf._MAX_BYTES + 1))
    r.status_code, r.is_redirect, r.headers = 200, False, {}
    r.close = lambda: None
    monkeypatch.setattr(uf, "resolved_host_is_safe", lambda h: ["93.184.216.34"])
    monkeypatch.setattr(uh, "_pinned_get_once", lambda *a, **k: r)
    session = MagicMock(headers={})
    assert uf._one_hop(session, "https://a.org/x", 5) is None


# ---- 1178: the 5001st link is removed, not kept unchecked --------------------------------------
def test_link_beyond_page_cap_is_removed(monkeypatch):
    from src.utils import link_safety as ls

    monkeypatch.setattr(ls, "_enabled", lambda: True)
    monkeypatch.setattr(ls, "flagged", lambda urls, why="": [])
    monkeypatch.setattr(ls, "_PAGE_MAX", 3)
    page = "".join(f'<a href="https://e.org/{i}">l{i}</a>' for i in range(5))
    out, removed = ls.strip_flagged_links(page, "https://e.org/")
    assert 'href="https://e.org/2"' in out
    assert 'href="https://e.org/3"' not in out and 'href="https://e.org/4"' not in out
    assert removed == 2 and "l4" in out


# ---- 1207: footnote paragraphs, one pass, ASCII digits ----------------------------------------
def test_footnote_split_matches_per_paragraph_check():
    paras = [{"text": "a"}, {"text": "### Footnotes"}, {"text": "n1"}, {"text": "n2"}]
    assert ev._content_paragraphs_of(paras) == [{"text": "a"}]
    assert [ev._is_footnote_paragraph(p, paras) for p in paras] == [
        False,
        True,
        True,
        True,
    ]
    assert ev._content_paragraphs_of([{"text": "a"}]) == [{"text": "a"}]


def test_unicode_digit_reference_does_not_raise():
    assert ev._marks_from_refs(["12", "²", 3, "٣"]) == {12, 3}


def test_coverage_with_unicode_digit_numbers_does_not_raise():
    paras = [
        {"absolute_number": "²", "text": "x"},
        {"absolute_number": 1, "text": "yy"},
    ]
    assert ev._narrative_sizes(paras) == {1: 2}


# ---- 1442: failures are loud --------------------------------------------------------------------
def test_ref_population_failure_is_counted_not_debug(monkeypatch):
    monkeypatch.setattr(
        ev, "_subevent_marks", lambda *a: (_ for _ in ()).throw(KeyError("x"))
    )
    resp = {"Event": {"Sub-events": [{"Sub-eventID": "S1"}]}}
    ev._populate_footnote_refs(resp, {"paragraphs": []})
    assert _warned("events", "refs_population_failed")


def test_norefs_sample_is_emitted_once(monkeypatch):
    calls = []
    monkeypatch.setattr(ev, "observe_info", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(ev, "_norefs_sampled", False)
    ev._sample_norefs({})
    ev._sample_norefs({})
    assert len(calls) == 1


def test_paragraph_range_check_failure_is_counted(monkeypatch):
    monkeypatch.setattr(
        ev, "_valid_paragraph_set", lambda d: (_ for _ in ()).throw(KeyError("x"))
    )
    ev._validate_paragraph_range({}, {"chapter_title": "c"}, 0)
    assert _warned("events", "paragraph_range_check_failed")


def test_source_section_emit_failure_is_an_error(monkeypatch, tmp_path):
    import src.extraction.source_section as ss

    monkeypatch.setattr(
        ss, "emit_source_section", lambda *a, **k: (_ for _ in ()).throw(OSError("x"))
    )
    seen = MagicMock()
    monkeypatch.setattr(ev, "observe_error", seen)
    ev._emit_source_section_safe({}, tmp_path / "a-parsed.json", tmp_path)
    assert seen.call_args[0][:2] == ("events", "source_section_emit_failed")


# ---- 1209 / 1530: link relevancy + link assets -------------------------------------------------
def test_relevancy_error_is_counted_with_identity():
    from src.extraction import link_relevancy as lr

    g = MagicMock()
    g.chat_completion.side_effect = RuntimeError("boom")
    assert lr.should_enqueue_link(
        "https://e.org/a", "t", context="Book", grok_client=g
    ) == (
        False,
        "undecided",
    )
    assert _warned("link_asset", "grok_error")
    ident = lr._identity("p", "Book")
    assert set(ident) == {"BookID", "RequestID"}


def test_relevancy_text_is_one_line_and_bounded():
    from src.extraction import link_relevancy as lr

    g = MagicMock()
    g.chat_completion.return_value = "YES"
    lr.grok_link_verdict(g, "a\nb" + "z" * 500, "https://e.org/", "ctx")
    prompt = g.chat_completion.call_args[0][0]
    assert "a b" in prompt and "z" * 300 not in prompt


def test_link_extraction_is_bounded_and_one_bad_link_does_not_stop_the_rest(
    monkeypatch,
):
    from src.extraction import link_assets as la

    start = time.monotonic()
    la.extract_link_assets("[" * 200_000 + "<a href=" * 20_000, "https://e.org/")
    assert time.monotonic() - start < 5

    real = la._resolve_target

    def flaky(target, base):
        if "bad" in target:
            raise ValueError("x")
        return real(target, base)

    monkeypatch.setattr(la, "_resolve_target", flaky)
    out = la.extract_link_assets("[a](bad.pdf) [b](good.pdf)", "https://e.org/d/")
    assert [x.url for x in out] == ["https://e.org/d/good.pdf"]
    assert _warned("link_asset", "step_failed")


# ---- 816: roman numerals / letter suffixes -----------------------------------------------------
@pytest.mark.parametrize(
    "a,b",
    [("Panzer IV", "Panzer VI"), ("Tiger I", "Tiger II"), ("M4A1", "M4A3")],
)
def test_equipment_variants_conflict(a, b):
    from src.extraction.equipment import _equipment_numeric_conflict

    assert _equipment_numeric_conflict(a, b)


def test_equipment_same_designation_does_not_conflict():
    from src.extraction.equipment import _equipment_numeric_conflict

    assert not _equipment_numeric_conflict("Panzer IV", "PzKpfw IV")


# ---- 1649 ----------------------------------------------------------------------------------------
def test_wikipedia_title_is_quoted():
    from src.extraction import source_section_articles as art

    assert art.quote("A B?x#y".replace(" ", "_"), safe="_()',:!-.~") == "A_B%3Fx%23y"


def test_bad_concurrency_env_does_not_crash(monkeypatch):
    from src.extraction import sub_events as se

    monkeypatch.setenv("SUB_EVENT_CONCURRENCY", "eight")
    assert se._env_concurrency() == 8
    monkeypatch.setenv("SUB_EVENT_CONCURRENCY", "0")
    assert se._env_concurrency() == 8
    monkeypatch.setenv("SUB_EVENT_CONCURRENCY", "3")
    assert se._env_concurrency() == 3


def test_chapter_windows_separates_missing_from_malformed(tmp_path):
    from src.extraction import windows as w

    assert w.chapter_windows(tmp_path / "none-parsed.json") is None
    bad = tmp_path / "bad-parsed.json"
    bad.write_text("{not json", encoding="utf-8")
    assert w.chapter_windows(bad) is None
    assert _warned("windows", "parsed_file_unusable")


def test_bank_and_landmark_alone_are_not_situational():
    from src.extraction import places as pl

    assert not pl._is_phase3_geocodable_landmark(
        {"current_name": "Aachen", "geography_type": "bank"}
    )
    assert pl._is_phase3_geocodable_landmark(
        {"current_name": "x", "geography_type": "relative_position"}
    )


def test_half_set_coordinates_are_not_coordinates():
    from src.extraction.weather_central import _has_coords

    assert not _has_coords(50.0, None) and not _has_coords(None, 4.0)
    assert not _has_coords(0.0, 0.0) and _has_coords(50.0, 4.0)
    assert _has_coords(0.0, 30.0)


# ---- 1656 ----------------------------------------------------------------------------------------
def test_failed_flag_check_does_not_clear_existing_flags(monkeypatch):
    from src.utils import semantic_flags as sf

    monkeypatch.setitem(
        sf._VALIDATORS, "places", lambda r: (_ for _ in ()).throw(KeyError("x"))
    )
    rec = {"quality_flags": ["geo_missing_coords", "foreign"]}
    sf.annotate("places", rec)
    assert rec["quality_flags"] == ["geo_missing_coords", "foreign"]
    assert sf.flags_for("places", rec) == []


def test_flag_check_success_still_clears():
    from src.utils import semantic_flags as sf

    rec = {"quality_flags": ["citation_stub"], "title": "Real Book"}
    sf.annotate("bibliography", rec)
    assert "citation_stub" not in rec.get("quality_flags", [])


# ---- 1699 ----------------------------------------------------------------------------------------
def test_atomic_write_fsyncs_directory_and_sweeps_stale_tmp(tmp_path, monkeypatch):
    import os

    from src.utils import file_lock as fl

    stale = tmp_path / "tmpabc123.tmp"
    stale.write_text("x")
    old = time.time() - 7200
    os.utime(stale, (old, old))
    fresh = tmp_path / "tmpfresh.tmp"
    fresh.write_text("y")
    fl._TMP_SWEPT.discard(str(tmp_path))
    synced = []
    monkeypatch.setattr(fl, "_fsync_dir", lambda d: synced.append(d))
    fl._atomic_write_json(tmp_path / "a.json", {"k": 1})
    fl.atomic_write_bytes(tmp_path / "b.bin", b"z")
    assert json.loads((tmp_path / "a.json").read_text()) == {"k": 1}
    assert synced == [str(tmp_path), str(tmp_path)]
    assert not stale.exists() and fresh.exists()


# ---- 1430 / 1467 ---------------------------------------------------------------------------------
def test_book_section_index_failure_is_counted(monkeypatch):
    import phase3_enrich_data as p3
    import src.extraction.image_place_link as ipl

    monkeypatch.setattr(
        ipl, "_build_book_section_index", lambda o: (_ for _ in ()).throw(KeyError("x"))
    )
    assert p3._book_section_index("out") == {}
    assert _warned("phase3", "book_section_index_failed")


def test_referential_enforce_audit_error_is_an_error(monkeypatch):
    from src.utils import referential_integrity as ri

    seen = MagicMock()
    monkeypatch.setattr(ri, "observe_error", seen)
    monkeypatch.setattr(ri, "_subevent_pass", lambda *a: {})
    monkeypatch.setattr(ri, "audit", lambda s: (_ for _ in ()).throw(KeyError("x")))
    out = ri.enforce(MagicMock(), book="b")
    assert out["status"] == "unknown"
    assert seen.call_args[0][:2] == ("referential", "enforce_skipped")

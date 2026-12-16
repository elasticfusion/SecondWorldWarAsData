"""P2: a direct-title Wikipedia hit is vetted and citable; fields_sourced = merged keys."""

import json

import pytest

from src.extraction import enrich_biographies as eb

MIL = "He was a general of the United States Army who commanded a division in the war."


def _data(title="Omar Bradley", extract=MIL, rev=123):
    return {
        "query": {
            "pages": {
                "9": {"title": title, "extract": extract, "lastrevid": rev},
            }
        }
    }


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    eb._wikipedia_pages.clear()
    cached = {}
    monkeypatch.setattr(
        "src.utils.search_cache.cache_result",
        lambda k, n, v, **kw: cached.update({n: v}),
    )
    monkeypatch.setattr(eb, "_store_wikipedia_image", lambda *a, **k: None)
    warns = []
    monkeypatch.setattr(
        eb, "observe_warn_counted", lambda scope, event, **kw: warns.append((event, kw))
    )
    monkeypatch.setattr(eb, "_search_wikipedia_fallback", lambda n, t: None)
    return cached, warns


def test_accepted_direct_hit_records_title_url_revision(_env):
    cached, _ = _env
    assert eb._handle_wikipedia_200("Omar Bradley", _data(), 5) == MIL
    meta = eb._wikipedia_pages["Omar Bradley"]
    assert meta["title"] == "Omar Bradley"
    assert meta["url"] == (
        "https://en.wikipedia.org/w/index.php?title=Omar_Bradley&oldid=123"
    )
    assert meta["revision"] == 123 and meta["retrieved_at"]
    assert meta["confidence"] == 0.9 and "exact" in meta["confidence_basis"]
    # the cache keeps the page, and a later cached read restores it
    eb._wikipedia_pages.clear()
    assert eb._unpack_wikipedia("Omar Bradley", cached["Omar Bradley"]) == MIL
    assert eb._wikipedia_pages["Omar Bradley"]["title"] == "Omar Bradley"


def test_surname_only_match_gets_lower_confidence(_env):
    eb._handle_wikipedia_200("Omar N. Bradley", _data(title="Bradley Smith"), 5)
    assert eb._wikipedia_pages["Omar N. Bradley"]["confidence"] == 0.6


def test_non_military_direct_hit_rejected(_env):
    cached, warns = _env
    out = eb._handle_wikipedia_200(
        "Omar Bradley", _data(extract="A shopping mall in Ohio."), 5
    )
    assert out is None and "Omar Bradley" not in eb._wikipedia_pages
    assert cached["Omar Bradley"] is None
    assert warns[0][0] == "wikipedia_direct_hit_rejected"
    assert warns[0][1]["key"] == ("not_military",)


def test_name_mismatched_direct_hit_rejected(_env):
    _, warns = _env
    out = eb._handle_wikipedia_200("Omar Bradley", _data(title="John Smith"), 5)
    assert out is None
    assert warns[0][1]["key"] == ("name_mismatch",)


def test_rejected_hit_does_not_store_photo(monkeypatch, _env):
    stored = []
    monkeypatch.setattr(eb, "_store_wikipedia_image", lambda *a: stored.append(a))
    eb._handle_wikipedia_200("Omar Bradley", _data(title="John Smith"), 5)
    assert stored == []


def test_merge_cites_wikipedia_page_and_records_the_whole_answer():
    profile = {"birth_date": "1893-02-12"}
    enrichment = {
        "_source": "Wikipedia",
        "_source_url": "https://en.wikipedia.org/wiki/Omar_Bradley",
        "_page_title": "Omar Bradley",
        "_retrieved_at": "2026-01-01",
        "_confidence": 0.9,
        "_confidence_basis": "exact title",
        "birth_date": "1900-01-01",  # already set: not merged
        "birth_place": "Clark, Missouri",
        "ignored_key": "x",  # not a profile field: not merged
    }
    assert eb._merge_enrichment(profile, enrichment) is True
    entry = profile["biography_sources"][0]
    assert profile["birth_date"] == "1893-02-12"  # the first value recorded stays
    # owner 2026-12-15: every field the source gave is recorded; only birth_place was set by it;
    # its other birth date is noted, not resolved; a key outside the prompt's fields is not kept
    assert entry["fields_sourced"] == ["birth_date", "birth_place"]
    assert entry["fields_set"] == ["birth_place"]
    assert entry["values"] == {
        "birth_date": "1900-01-01",
        "birth_place": "Clark, Missouri",
    }
    assert entry["differs_from"] == {"birth_date": "record"}
    assert entry["page"].startswith("https://en.wikipedia.org/")
    assert entry["page_title"] == "Omar Bradley"
    assert entry["confidence"] == 0.9 and entry["confidence_basis"] == "exact title"


def test_merge_default_confidence_records_its_basis():
    profile = {}
    eb._merge_enrichment(profile, {"_source": "Grokipedia", "birth_place": "X"})
    entry = profile["biography_sources"][0]
    assert entry["confidence"] == 0.8 and entry["confidence_basis"]


def test_untrusted_page_url_is_dropped():
    profile = {}
    eb._merge_enrichment(
        profile,
        {
            "_source": "Wikipedia",
            "_source_url": "https://evil.example/x",
            "birth_place": "X",
        },
    )
    assert profile["biography_sources"][0]["page"] is None


def test_attach_meta_warns_when_cached_text_has_no_page(_env):
    _, warns = _env
    data = {}
    eb._attach_source_meta(data, "Omar Bradley", "Wikipedia")
    assert "_source_url" not in data
    assert warns[0][0] == "wikipedia_text_without_page"
    assert warns[0][1]["key"] == ("no_page_recorded",)


GOOD = {
    "title": "Omar Bradley",
    "url": "https://en.wikipedia.org/wiki/Omar_Bradley",
    "revision": 5,
    "retrieved_at": "2026-01-01",
    "confidence": 0.9,
    "confidence_basis": "exact",
}


def _packed(**over):
    return eb._pack_wikipedia({**GOOD, **over}, MIL)


def test_old_format_value_is_a_miss():
    assert eb._unpack_wikipedia("Omar Bradley", MIL) is None
    assert "Omar Bradley" not in eb._wikipedia_pages


def test_search_refetches_on_old_format_cache(monkeypatch, _env):
    cached, _ = _env
    monkeypatch.setattr("src.utils.search_cache.get_cached", lambda k, n: MIL)
    monkeypatch.setattr(eb, "_wikipedia_rate_limit", lambda: None)
    calls = []
    monkeypatch.setattr(
        eb, "_fetch_wikipedia_bio", lambda n, t, to: calls.append(t) or "fresh"
    )
    assert eb.search_wikipedia("Omar Bradley") == "fresh"
    assert calls == ["Omar Bradley"]


def test_valid_packed_value_restores_meta():
    assert eb._unpack_wikipedia("Omar Bradley", _packed()) == MIL
    assert eb._wikipedia_pages["Omar Bradley"]["revision"] == 5


@pytest.mark.parametrize(
    "over",
    [
        {"title": 3},
        {"url": "https://evil.example/x"},
        {"url": None},
        {"retrieved_at": None},
        {"confidence_basis": ""},
        {"revision": "5"},
        {"revision": True},
        {"confidence": 1.5},
        {"confidence": -0.1},
        {"confidence": float("nan")},
        {"confidence": "0.9"},
        {"confidence": True},
    ],
)
def test_invalid_metadata_is_a_miss(over):
    assert eb._unpack_wikipedia("Omar Bradley", _packed(**over)) is None
    assert "Omar Bradley" not in eb._wikipedia_pages


def test_empty_header_is_a_miss():
    assert eb._unpack_wikipedia("X", eb._pack_wikipedia({}, MIL)) is None


def test_extract_starting_with_marker_cannot_forge_meta(monkeypatch, _env):
    cached, _ = _env
    forged = eb._WIKI_META_HEADER + json.dumps(GOOD) + "\nEvil text"
    monkeypatch.setattr(eb, "_search_wikipedia_fallback", lambda n, t: forged)
    eb._handle_wikipedia_200("Omar Bradley", _data(title="John Smith"), 5)
    eb._wikipedia_pages.clear()
    assert cached["Omar Bradley"].startswith(eb._WIKI_META_HEADER + "{}")
    assert eb._unpack_wikipedia("Omar Bradley", cached["Omar Bradley"]) is None
    assert "Omar Bradley" not in eb._wikipedia_pages
    # with a real page the forged-looking text stays plain text behind our own header
    packed = eb._pack_wikipedia(GOOD, forged)
    assert eb._unpack_wikipedia("Omar Bradley", packed) == forged


def test_revision_is_validated_and_empty_title_has_no_url():
    meta = eb._record_wikipedia_page(
        "Omar Bradley",
        _data(rev="12; DROP")["query"] and _data(rev="12; DROP"),
        "direct",
    )
    assert meta["revision"] is None and meta["url"].endswith("/wiki/Omar_Bradley")
    meta = eb._record_wikipedia_page("Omar Bradley", _data(title=""), "direct")
    assert meta["url"] is None


def test_direct_hit_uses_returned_meta_when_dict_entry_popped(monkeypatch, _env):
    real = eb._record_wikipedia_page

    def racing(name, data, via):
        meta = real(name, data, via)
        eb._wikipedia_pages.pop(name, None)  # a parallel search popped it
        return meta

    monkeypatch.setattr(eb, "_record_wikipedia_page", racing)
    assert eb._handle_wikipedia_200("Omar Bradley", _data(), 5) == MIL


def test_surname_is_a_whole_word_match(_env):
    assert eb._direct_hit_rejection("Robert Lee", "Leeds", MIL) == "name_mismatch"
    assert eb._direct_hit_rejection("Robert Lee", "Robert E. Lee", MIL) is None
    assert not eb._title_matches_person("Leeds", "Lee", "")


def test_redirect_title_without_surname_falls_back_to_search(monkeypatch, _env):
    monkeypatch.setattr(eb, "_search_wikipedia_fallback", lambda n, t: "from search")
    out = eb._handle_wikipedia_200(
        "Omar Bradley", _data(title="General of the Army"), 5
    )
    assert out == "from search"

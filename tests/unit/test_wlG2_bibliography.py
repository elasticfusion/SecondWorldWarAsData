"""Group G2: null source_metadata, keyword-only biblio-note matches, same-title merges, op. cit."""

from src.enrichment import bibliography_resolver as br
from src.enrichment import hyperwar_biblio as hb
from src.extraction import bibliography as B


def test_meta_replaces_null_and_non_dict():
    for stored in (None, "x", []):
        e = {"source_metadata": stored}
        br._meta(e).update({"a": 1})
        assert e["source_metadata"] == {"a": 1}
    e = {}
    assert br._meta(e) == {} and e["source_metadata"] == {}


def test_meta_ro_never_mutates():
    e = {"source_metadata": None}
    assert br._meta_ro(e) == {}
    assert e["source_metadata"] is None


def test_enrich_from_biblio_note_with_null_metadata():
    e = {
        "source_metadata": None,
        "verbatim_reference": "Sylvan Diary, 3 Sep 44",
        "mentions": [
            {
                "source_url": "https://www.ibiblio.org/hyperwar/USA/USA-E-Siegfried/USA-E-Siegfried-3.html"
            }
        ],
    }
    br._enrich_from_biblio_note(e, {})
    assert e["source_metadata"]["biblio_category"] == "archival"
    assert not e.get("archive_physical_address")


URL = "https://www.ibiblio.org/hyperwar/USA/USA-E-Siegfried/USA-E-Siegfried-3.html"


def test_biblio_note_match_is_marked_keyword_unverified(monkeypatch):
    monkeypatch.setattr(
        hb, "_VOLUME_BIBLIO_URLS", {"USA-E-Siegfried": "https://x/B.html"}
    )
    out = hb.resolve_from_biblio_note("Sylvan Diary", URL)
    assert out["match_basis"] == "keyword" and out["verified"] is False
    assert out["biblio_note_url"] == "https://x/B.html"


def test_biblio_note_url_omitted_when_not_in_map(monkeypatch):
    monkeypatch.setattr(hb, "_VOLUME_BIBLIO_URLS", {})
    out = hb.resolve_from_biblio_note("Sylvan Diary", URL)
    assert "biblio_note_url" not in out
    assert out["verified"] is False


def _g(title, author=None, ref=None):
    d = {"title": title, "citation": {"author": author or []}}
    if ref:
        d["archive_reference_number"] = ref
    return [("f.json", d)]


def test_generic_titles_of_different_authors_do_not_merge():
    groups = {"a": _g("Report", ["Smith"]), "b": _g("Report", ["Jones"])}
    review = []
    assert B._exact_title_collapse_groups(groups, review) == 0
    assert set(groups) == {"a", "b"}
    assert len(review) == 1  # different works, listed for review


def test_generic_title_without_evidence_goes_to_review():
    groups = {"a": _g("Diary"), "b": _g("Diary")}
    review = []
    assert B._exact_title_collapse_groups(groups, review) == 0
    assert review[0]["rule"] == "same_title_no_shared_author_or_ref"


def test_same_author_or_ref_merges():
    groups = {"a": _g("Report", ["Smith"]), "b": _g("Report", ["Smith"])}
    assert B._exact_title_collapse_groups(groups) == 1
    groups = {"a": _g("Report", None, "RG 407"), "b": _g("Report", None, "rg 407")}
    assert B._exact_title_collapse_groups(groups) == 1


def test_specific_title_without_evidence_still_merges():
    groups = {"a": _g("116th Inf S-3 Jnl"), "b": _g("116th Inf S-3 Jnl")}
    assert B._exact_title_collapse_groups(groups) == 1


def test_opcit_without_author_match_is_none_and_counted(monkeypatch):
    seen = []
    monkeypatch.setattr(B, "observe_warn_counted", lambda *a, **k: seen.append(a))
    works = [{"title": "Other Book", "short": "other", "author": "jones"}]
    assert B._resolve_opcit("Smith", works) is None
    assert seen and seen[0][1] == "opcit_unresolved"
    assert B._resolve_opcit("Jones", works) == "Other Book"

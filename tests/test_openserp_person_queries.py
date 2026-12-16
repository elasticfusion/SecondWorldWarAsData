"""TODO "Biography provenance" item 12d (owner 2026-12-15): a person is searched under the most
complete name the record knows, and a person with recorded awards also by the award names (the
owner's "WWII Capt. R. D. Rae" search found his DSC pages; the pipeline's never did)."""

import os

os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.enrichment.openserp_enrichment as oe  # noqa: E402
from src.dedup.rank_grades import fuller_name, fullest_name  # noqa: E402


def _rae(**extra):
    return {
        "name": "R. D. Rae",
        "aliases": ["Capt. Robert D. Rae"],
        "rank": "Captain",
        **extra,
    }


def test_the_query_uses_the_most_complete_name():
    oe.reset_metrics()
    qs = oe.person_queries("R. D. Rae", _rae(), "web_results")
    assert qs and all(q.startswith("Robert D. Rae ") for q in qs)
    assert oe.get_metrics()["query_name_completed"] == 1


def test_awards_add_an_award_query_only_to_web_results():
    awards = [
        {"award": "Distinguished Service Cross"},
        "distinguished service cross",  # the same award again: once
        "Silver Star",
        "Bronze Star",  # past the cap
    ]
    data = _rae(biographical_profile={"military_awards": awards})
    qs = oe.person_queries("R. D. Rae", data, "web_results")
    assert qs[-1] == "Robert D. Rae Distinguished Service Cross Silver Star"
    assert len(qs) == 3
    photos = oe.person_queries("R. D. Rae", data, "portrait_images")
    assert not any("Distinguished" in q for q in photos)


def test_no_awards_no_award_query():
    assert len(oe.person_queries("R. D. Rae", _rae(), "web_results")) == 2


def test_an_alias_naming_someone_else_is_not_used():
    assert (
        fullest_name("R. D. Rae", ["Richard Rae", "Robert D. Smith", None, 7])
        == "R. D. Rae"
    )


def test_a_spelled_out_initial_is_more_complete():
    assert fuller_name("R. D. Rae", "Robert D. Rae") == "Robert D. Rae"
    assert fuller_name("Robert D. Rae", "R. D. Rae") == "Robert D. Rae"
    assert fuller_name("R. D. Rae", "Robert Rae") == "R. D. Rae"  # D. unaccounted for
    assert fuller_name("J. Smith", "John A. Smith") == "John A. Smith"


def test_the_first_given_names_must_match():
    # an initial standing for a LATER word is another person's name (reviewer, batch D)
    assert fuller_name("D. Rae", "Robert D. Rae") == "D. Rae"
    assert fuller_name("J. Smith", "Mary Jane Smith") == "J. Smith"


def test_an_award_site_hit_from_the_award_query_is_dropped(monkeypatch):
    # the award citation step sources award-registry sites; the web candidates never carry them
    data = _rae(
        biographical_profile={"military_awards": ["Distinguished Service Cross"]}
    )
    hits = {
        "Robert D. Rae Distinguished Service Cross": [
            {"url": "https://valor.militarytimes.com/hero/1", "title": "Rae"},
            {"url": "https://sonsoflibertymuseum.org/rae", "title": "Rae"},
        ]
    }
    monkeypatch.setattr(oe, "_search_openserp", lambda q, *a, **k: hits.get(q, []))
    monkeypatch.setattr(oe, "_page_start", lambda origin: 0)
    monkeypatch.setattr(oe.find_queue, "entity_origin", lambda *a, **k: None)
    got = oe._collect_person_candidates("f", "R. D. Rae", data, "http://serp")
    assert [h["url"] for h in got["web_results"]] == [
        "https://sonsoflibertymuseum.org/rae"
    ]

"""A person mentioned many times is enriched once (2026-11-14 full-book run: "Enriching (phase 2):
Eisenhower" per mention per round, each paying a 5 s Wikipedia wait even on a cache hit).
"""

from unittest import mock

from src.extraction import enrich_biographies as E


def test_an_enriched_person_is_skipped_once_every_source_answered():
    answered = {"asked_at": "2026-12-01", "result": "found"}
    assert E._is_already_enriched(
        {
            "enrichment_status": "enriched",
            "biographical_profile": {
                "ranks": ["General"],
                "biography_lookups": {
                    s: answered
                    for s in (
                        "Grokipedia",
                        "Wikipedia",
                        "Wikidata",
                        "Wikipedia (native language)",
                    )
                },
            },
        }
    )


def test_an_enriched_person_is_asked_of_the_source_that_never_was():
    """Owner 2026-12-15 (Andrew B. Cunningham): a person found by one source is asked of the
    other; a record from before per-source lookups counts a listed source as answered.
    """
    person = {
        "enrichment_status": "enriched",
        "biographical_profile": {
            "biography_sources": [{"source": "Wikipedia", "values": {"rank": "x"}}]
        },
    }
    assert not E._is_already_enriched(person)
    from src.extraction.biography_sources import sources_to_ask

    assert sources_to_ask(person)[:1] == [
        "Grokipedia"
    ] and "Wikipedia" not in sources_to_ask(person)


def test_a_person_not_yet_enriched_is_not_skipped():
    assert not E._is_already_enriched({"name": "X", "biographical_profile": {}})


def test_a_cached_wikipedia_answer_waits_for_no_rate_limit_slot():
    with (
        mock.patch(
            "src.utils.search_cache.get_cached",
            return_value=E._pack_wikipedia(
                {
                    "title": "Eisenhower",
                    "url": "https://en.wikipedia.org/wiki/Eisenhower",
                    "revision": 1,
                    "retrieved_at": "2026-01-01",
                    "confidence": 0.9,
                    "confidence_basis": "exact",
                },
                "cached bio",
            ),
        ),
        mock.patch.object(E, "_wikipedia_rate_limit") as wait,
    ):
        assert E.search_wikipedia("Eisenhower") == "cached bio"
    wait.assert_not_called()
    with (
        mock.patch("src.utils.search_cache.get_cached", return_value="NOT_FOUND"),
        mock.patch.object(E, "_wikipedia_rate_limit") as wait,
    ):
        assert E.search_wikipedia("Nobody") is None
    wait.assert_not_called()

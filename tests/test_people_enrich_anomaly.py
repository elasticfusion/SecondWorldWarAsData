"""people enrich.anomaly fires only when people NEEDED enrichment and none got it (2026-12-08:
one already-enriched person raised a benign "zero_enriched" alert). Only the already-enriched
gate (``already``) is subtracted: ``skipped`` also counts lookups that found nothing or failed,
and a run where every lookup failed is exactly the dead path the alert must still catch.
"""

import pytest

from src.extraction import people


@pytest.mark.parametrize(
    "counts,alerted",
    [
        (  # every person already enriched: nothing needed
            {
                "total": 1,
                "enriched": 0,
                "skipped": 1,
                "already": 1,
                "collecting": 0,
                "errors": 0,
            },
            False,
        ),
        (  # every lookup failed (skipped, not already enriched): the dead path, alerted
            {
                "total": 4,
                "enriched": 0,
                "skipped": 4,
                "already": 0,
                "collecting": 0,
                "errors": 0,
            },
            True,
        ),
        (  # an old counter dict without "already" still alerts
            {"total": 1, "enriched": 0, "skipped": 1, "collecting": 0, "errors": 0},
            True,
        ),
        ({"total": 3, "enriched": 0, "skipped": 1, "collecting": 0, "errors": 2}, True),
        (
            {"total": 3, "enriched": 2, "skipped": 1, "collecting": 0, "errors": 0},
            False,
        ),
        (
            {"total": 0, "enriched": 0, "skipped": 0, "collecting": 0, "errors": 0},
            False,
        ),
    ],
)
def test_zero_enriched_only_when_some_needed_it(monkeypatch, counts, alerted):
    seen = []
    monkeypatch.setattr(people, "observe_anomaly", lambda *a, **k: seen.append(a))
    monkeypatch.setattr(people, "observe", lambda *a, **k: None)
    token = people._enrich_counts.set(dict(counts))
    try:
        people._emit_enrich_summary("batch")
    finally:
        people._enrich_counts.reset(token)
    assert bool(seen) is alerted


def test_serial_path_counts_an_already_enriched_person(monkeypatch):
    """The serial path bumps ``already`` for a person the gate skips, so a run of such people
    does not alert; a person whose lookup fails is ``skipped`` only."""
    from src.extraction import enrich_biographies as eb

    monkeypatch.setattr(eb, "enrich_person_from_sources", lambda p, g: False)
    monkeypatch.setattr(people, "_observe_enrich_persisted", lambda *a, **k: None)
    people._reset_enrich_counts()
    answered = {"asked_at": "2026-12-01", "result": "found"}
    people._enrich_person_phase2(
        {
            "name": "A",
            "enrichment_status": "enriched",
            "biographical_profile": {
                "biography_lookups": {
                    s: answered
                    for s in (
                        "Grokipedia",
                        "Wikipedia",
                        "Wikidata",
                        "Wikipedia (native language)",
                    )
                }
            },
        },
        object(),
    )
    people._enrich_person_phase2({"name": "B"}, object())
    c = people._enrich_counts.get()
    assert (c["total"], c["skipped"], c["already"]) == (2, 2, 1)

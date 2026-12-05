"""Phase 3 observability: geocode skip-reason attribution (OBSERV geocode.dir)."""

import json

from src.enrichment.places_grok_geocode import geocode_places_dir


def _write(d, name, place):
    (d / f"{name}.json").write_text(json.dumps(place))


def test_geocode_skip_reasons_attributed(tmp_path):
    """Every skip is attributed to a reason (no black-box 'skipped N')."""
    pd = tmp_path / "places"
    pd.mkdir()
    # non-geocodable (unit-relative area)
    _write(
        pd,
        "unit",
        {"PlaceID": "01B", "current_name": "5th Division sector", "coordinates": {}},
    )
    # already has coords
    _write(
        pd,
        "hascoords",
        {
            "PlaceID": "01C",
            "current_name": "Aachen",
            "coordinates": {"latitude": 50.77, "longitude": 6.08},
            "geocode_source": "nominatim",
        },
    )
    # already attempted (status set) + no coords + geocodable name
    _write(
        pd,
        "attempted",
        {
            "PlaceID": "01D",
            "current_name": "Düren",
            "coordinates": {},
            "enrichment_status": "geocoded",
        },
    )

    # No grok_client/geocoder needed: every place should SKIP before any resolve call.
    report = geocode_places_dir(pd, grok_client=None, write=False)

    assert report.attempted == 0
    assert report.skipped == 3
    # Stem-primary naming: a normally-named file always yields a name, so skip_no_name does not
    # fire here (it is reserved for reserved-stem/truly-nameless records).
    assert report.skip_no_name == 0
    assert report.skip_non_geocodable == 1
    assert report.skip_has_coords == 1
    assert report.skip_already_attempted == 1
    # reason counters sum to the total (no unattributed skips)
    total_reasons = (
        report.skip_no_name
        + report.skip_non_geocodable
        + report.skip_has_coords
        + report.skip_already_attempted
    )
    assert total_reasons == report.skipped


def test_place_name_none_for_reserved_stem_keeps_skip_no_name_reachable():
    """skip_no_name remains reachable: _place_name returns None for a reserved stem with no name
    field and only prose (no capitalized toponym) in its mentions."""
    from src.enrichment.places_grok_geocode import _place_name

    rec = {
        "PlaceID": "01A",
        "coordinates": {},
        "event_mentions": [{"original_text": "it was taken"}],
    }
    assert _place_name(rec, stem="index") is None
    assert _place_name(rec, stem="duplicate_report") is None
    # A real stem (even short) IS a name -> not a no-name skip.
    assert _place_name(rec, stem="ulm") == "ulm"


def test_geocode_observability_never_raises(tmp_path):
    """Empty dir -> clean zero report, no exception (fail-safe OBSERV)."""
    pd = tmp_path / "places"
    pd.mkdir()
    report = geocode_places_dir(pd, grok_client=None, write=False)
    assert report.skipped == 0 and report.attempted == 0


def test_bib_resolve_captures_not_citation_samples(tmp_path, caplog):
    """resolve_bibliography_dir logs OBSERV bib.resolve with a sample of the rejected
    not-citation verbatims (so the military-citation pattern gap is visible)."""
    import logging
    from src.enrichment import bibliography_resolver as br

    bd = tmp_path / "bibliography"
    bd.mkdir()
    (bd / "r1.json").write_text(
        json.dumps(
            {
                "BibliographyID": "01X",
                "title": "Unknown",
                "mentions": [
                    # Genuine PROSE (no citation structure) -> correctly not_citation.
                    {
                        "verbatim_reference": "The attack began at dawn and continued all day."
                    }
                ],
            }
        )
    )
    with caplog.at_level(logging.INFO):
        br.resolve_bibliography_dir(bd, grok_client=None, config={"holdings_index": {}})
    obs = [r.message for r in caplog.records if "OBSERV bib.resolve" in r.message]
    assert obs, "no OBSERV bib.resolve line emitted"
    assert "not_citation_samples=" in obs[0]
    assert "in_=1" in obs[0]
    assert "not_citation=1" in obs[0]  # prose correctly classified not_citation
    assert "not_citation_samples=[]" not in obs[0]  # the sample WAS captured
    assert "attack_began_at_dawn" in obs[0]  # the actual rejected prose is visible


def test_bib_resolve_sample_scrubs_control_chars(tmp_path, caplog):
    """A crafted verbatim with \\r/\\n (untrusted-at-rest) must NOT splice a forged
    OBSERV line — control chars are scrubbed to spaces."""
    import logging

    from src.enrichment import bibliography_resolver as br

    bd = tmp_path / "bibliography"
    bd.mkdir()
    (bd / "r1.json").write_text(
        json.dumps(
            {
                "BibliographyID": "01Y",
                "title": "Unknown",
                "mentions": [
                    {"verbatim_reference": "evil\r\nOBSERV phase3.step name=forged"}
                ],
            }
        )
    )
    with caplog.at_level(logging.INFO):
        br.resolve_bibliography_dir(bd, grok_client=None, config={"holdings_index": {}})
    obs = [r.message for r in caplog.records if "OBSERV bib.resolve" in r.message]
    assert obs
    # the \r and \n inside the sample are replaced with spaces (no raw control chars)
    assert "\r" not in obs[0] and "\nOBSERV" not in obs[0]
    assert "evil_OBSERV_phase3.step_name=forged" in obs[0]  # whitespace -> underscores

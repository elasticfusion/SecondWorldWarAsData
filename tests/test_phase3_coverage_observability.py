"""Q2 regression: Phase-3 bibliography + weather enrichers emit a machine-parseable coverage
summary (OBSERV *.summary) and a 0-of-N anomaly (OBSERV *.anomaly), mirroring enrich.summary.
"""

import json
import logging
from pathlib import Path


def _mk(dirp: Path, name: str, body: dict) -> Path:
    f = dirp / name
    f.write_text(json.dumps(body))
    return f


def test_bibliography_summary_and_anomaly(tmp_path, monkeypatch, caplog):
    import src.extraction.supplemental_advanced as S

    _mk(tmp_path, "bib_1.json", {"BibliographyID": "a", "title": "A"})
    _mk(tmp_path, "bib_2.json", {"BibliographyID": "b", "title": "B"})
    # 0-of-N ISBN/copyright enrichment is NORMAL (most records have no derivable ISBN/copyright),
    # NOT a failure -> summary is emitted but NO anomaly (the real failure signal is the separate
    # bibliography_resolver.resolve_bibliography_dir -> bibliography.resolve_anomaly).
    monkeypatch.setattr(S, "_enrich_bib_file", lambda *a, **k: False)
    with caplog.at_level(logging.INFO):
        n = S.enrich_bibliography(tmp_path, {}, object())
    assert n == 0
    msgs = "\n".join(r.getMessage() for r in caplog.records)
    assert "OBSERV bibliography.summary status=ok total=2 enriched=0 skipped=2" in msgs
    assert (
        "bibliography.anomaly" not in msgs
    )  # 0-of-N is NOT an anomaly here (was a false alarm)


def test_bibliography_summary_no_anomaly_when_enriched(tmp_path, monkeypatch, caplog):
    import src.extraction.supplemental_advanced as S

    _mk(tmp_path, "bib_1.json", {"BibliographyID": "a", "title": "A"})
    monkeypatch.setattr(S, "_enrich_bib_file", lambda *a, **k: True)
    with caplog.at_level(logging.INFO):
        S.enrich_bibliography(tmp_path, {}, object())
    msgs = "\n".join(r.getMessage() for r in caplog.records)
    assert "OBSERV bibliography.summary status=ok total=1 enriched=1 skipped=0" in msgs
    assert "bibliography.anomaly" not in msgs


def test_weather_observations_summary_names_each_providers_counts(
    tmp_path, monkeypatch, caplog
):
    """One machine-parseable line: records asked, written, and each provider's counts."""
    import src.enrichment.weather_observations as wo

    monkeypatch.setattr("src.utils.aws_clients.s3_and_bucket", lambda: (None, ""))
    from tests.weather_fixtures import weather_record

    rec = weather_record(
        location={
            "place_name": "x",
            "PlaceID": None,
            "latitude": 49.4,
            "longitude": -1.0,
        }
    )
    _mk(tmp_path, "w1.json", rec)
    monkeypatch.setattr(
        wo, "fetch_open_meteo", lambda w: None
    )  # an outage: nothing recorded
    with caplog.at_level(logging.INFO):
        assert wo.enrich_weather_observations(tmp_path, "", 0, True) == 0
    msgs = "\n".join(r.getMessage() for r in caplog.records)
    assert "OBSERV weather.observations status=ok asked=1 written=0" in msgs
    assert "open_meteo_archive_ok=0" in msgs

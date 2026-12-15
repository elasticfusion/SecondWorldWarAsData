"""The external-maps CLI (``python -m src.extraction.external_maps``): it passed ``events_dir``
against ``import_maps``' signature (every argument shifted by one) and looked for its files under
src/ (TODO review 2026-12-15, item 6164)."""

from pathlib import Path

import src.extraction.external_maps as em

ROOT = Path(__file__).resolve().parents[1]


def test_main_calls_import_maps_with_its_own_parameters(monkeypatch, capsys):
    seen = {}

    def fake(
        yaml_path,
        output_dir,
        places_dir,
        dates_dir,
        storage_backend="filesystem",
        allowed_licenses=None,
    ):
        seen.update(
            yaml_path=yaml_path,
            output_dir=output_dir,
            places_dir=places_dir,
            dates_dir=dates_dir,
            storage_backend=storage_backend,
        )
        return []

    monkeypatch.setattr(em, "import_maps", fake)
    monkeypatch.setattr(Path, "exists", lambda self: True)
    em.main()
    assert seen["yaml_path"] == ROOT / "external_maps.yaml"  # the repo root, not src/
    assert seen["output_dir"] == ROOT / "output" / "external_maps"
    assert seen["places_dir"] == ROOT / "output" / "places"
    assert seen["dates_dir"] == ROOT / "output" / "dates"
    assert seen["storage_backend"] == "filesystem"

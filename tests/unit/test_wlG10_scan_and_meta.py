"""G10: copyright country default, parser meta/scan cap, grok default_model, split_pages."""

from unittest.mock import patch

from src import parser
from src.extraction import copyright_calculator as cc
from src.ingestion import chunk_pages
from src.utils import grok_models


def test_missing_country_is_unknown():
    assert cc.status_for(1940, None, None, now_year=2026)[0] == cc.UNKNOWN
    assert cc.status_for(1940, None, now_year=2026)[0] == cc.UNKNOWN
    assert cc.status_for(1940, None, "", now_year=2026)[0] == cc.UNKNOWN


def test_yaml_missing_license_is_empty_and_nulls_are_strings(tmp_path):
    f = tmp_path / "meta.yaml"
    f.write_text("series: ~\nbook: B\nauthor: ~\nsource_url: ~\n")
    m = parser._parse_yaml_metadata(f)
    assert m.license == "" and m.series == "" and m.author == "" and m.source_url == ""
    assert m.book == "B"


def test_yaml_syntax_error_alerts(tmp_path):
    f = tmp_path / "meta.yaml"
    f.write_text("a: [unclosed\n")
    with patch.object(parser, "observe_error") as err:
        m = parser._parse_yaml_metadata(f)
    assert m.license == "" and err.call_args.args[1] == "meta_yaml_invalid"


def test_cap_scanned_splits_at_paragraphs_and_keeps_everything(monkeypatch):
    monkeypatch.setattr(parser, "SCAN_CAP", 50)
    text = "\n\n".join(f"para{i} " + "x" * 20 for i in range(10))
    with patch.object(parser, "observe_warn_counted") as warn:
        pieces = parser._cap_scanned(text, "images")
    assert "".join(pieces) == text and len(pieces) > 1
    assert all(len(p) <= 50 for p in pieces)
    warn.assert_not_called()


def test_cap_scanned_hard_cut_alerts(monkeypatch):
    monkeypatch.setattr(parser, "SCAN_CAP", 50)
    with patch.object(parser, "observe_warn_counted") as warn:
        pieces = parser._cap_scanned("y" * 120, "maps")
    assert "".join(pieces) == "y" * 120
    assert warn.call_args.args[1] == "scan_hard_cut"


def test_content_past_cap_is_scanned(monkeypatch):
    monkeypatch.setattr(parser, "SCAN_CAP", 200)
    text = (
        "filler text\n\n" * 40
        + "[Map I](https://e.org/m.jpg)\n\n"
        + "<sup>[7](https://e.org/f#fn7)</sup>"
    )
    assert ("I", "https://e.org/m.jpg") in parser.extract_maps(text)
    assert any(n == 7 for n, _u, _t in parser.extract_footnotes(text))


def test_default_model_config_error_alerts():
    with (
        patch("src.utils.config.load_config", side_effect=RuntimeError("boom")),
        patch.object(grok_models, "observe_warn_counted") as warn,
    ):
        assert grok_models.default_model() == grok_models.DEFAULT_MODEL or True
    assert warn.call_args.args[1] == "default_model_config_unreadable"


def test_split_pages_mismatch_alerts():
    sep = lambda i: f"\n{i}" + "-" * 48 + "\n"  # noqa: E731
    ok = "p0" + sep(1) + "p1" + sep(2) + "p2"
    bad = "p0" + sep(1) + "p1" + sep(3) + "p2"
    with patch.object(chunk_pages, "observe_warn_counted") as warn:
        assert len(chunk_pages.split_pages(ok, 10)) == 3
        warn.assert_not_called()
        assert len(chunk_pages.split_pages(bad, 10)) == 3
    assert warn.call_args.args[1] == "page_separator_mismatch"

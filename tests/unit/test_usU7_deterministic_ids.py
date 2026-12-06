import inspect
from unittest.mock import patch

from src.utils import deterministic_ids as d

W = "src.utils.deterministic_ids.observe_warn_counted"


def test_existing_ids_pinned_unchanged():
    # all-non-Latin names still collapse (documented, not changed)
    assert d.sub_event_id("X", name="Москва") == d.sub_event_id("X", name="Берлин")
    assert d.event_id("Book_A", "chapter1") == d.event_id("book-a", "Chapter1")
    assert d.book_id("Book_A") != d.book_id("book-a")


def test_empty_normalisation_warns():
    with patch(W) as w:
        d.sub_event_id("X", name="Москва")
    assert w.call_args.args[:2] == ("ids", "normalize_empty")
    assert w.call_args.kwargs["note"]


def test_no_warn_for_latin_or_empty():
    with patch(W) as w:
        d.sub_event_id("X", name="Bastogne")
        d.event_id("b", None)
        d.equipment_stub_id("")
    w.assert_not_called()


def test_equipment_stub_warns_and_none():
    with patch(W) as w:
        assert d.equipment_stub_id("танк") is None
    w.assert_called_once()


def test_reconcile_recovers_cosmetic_and_ignores_omitted_id():
    with patch(W) as w:
        out = d.reconcile_echoed_keys(["A1", "B2"], {"a1": 1}, "sub")
    assert out == {"A1": 1}
    w.assert_not_called()


def test_reconcile_unmatched_response_key_warns():
    with patch(W) as w:
        out = d.reconcile_echoed_keys(["A1"], {"A1": 1, "zzz": 2}, "sub")
    assert out == {"A1": 1}
    assert w.call_args.args[:2] == ("xref", "echoed_keys_unmatched")
    assert w.call_args.kwargs["unmatched"] == 1


def test_reconcile_known_id_omitted_by_model_is_silent():
    with patch(W) as w:
        out = d.reconcile_echoed_keys(["A1", "B2", "C3"], {"A1": 1}, "sub")
    assert out == {"A1": 1}
    w.assert_not_called()


def test_normalize_empty_note_is_field_specific():
    with patch(W) as w:
        d.event_id("Москва", "chapter1")
    assert "owner decision" in w.call_args.kwargs["note"]
    assert "Latin/ASCII label" not in w.call_args.kwargs["note"]
    with patch(W) as w:
        d.event_id("book", "Глава")
    assert w.call_args.kwargs["field"] == "chapter"
    assert "Latin/ASCII label" in w.call_args.kwargs["note"]


def test_reconcile_all_matched_silent():
    with patch(W) as w:
        d.reconcile_echoed_keys(["A1"], {"A1": 1}, "sub")
    w.assert_not_called()


def test_reconcile_exception_warns_and_returns_keyed():
    keyed = {"a": 1}
    with (
        patch(W) as w,
        patch.object(
            d, "_reconcile_known_against_keyed", side_effect=RuntimeError("boom")
        ),
    ):
        assert d.reconcile_echoed_keys(["A"], keyed, "sub") is keyed
    assert w.call_args.args[:2] == ("xref", "echoed_keys_error")


def test_map_feature_id_has_no_tile_param():
    assert "tile" not in inspect.signature(d.map_feature_id).parameters
    assert d.map_feature_id("m", "place", "Lüttich") != d.map_feature_id(
        "m", "place", "Luttich"
    )

"""WL G9: location-independent registry key with legacy handling; rank date specificity."""

import json
from unittest.mock import MagicMock

import src.extraction._entity_common as C
import src.extraction.people as P


def _ev(root, book):
    f = root / book / "chapter1-event.json"
    f.parent.mkdir(parents=True)
    f.write_text("{}")
    return f


def test_key_is_slug_and_name_independent_of_location(tmp_path):
    a = _ev(tmp_path / "x", "Book_A")
    b = _ev(tmp_path / "y" / "z", "Book_A")
    assert (
        C.event_registry_key(a)
        == C.event_registry_key(b)
        == "Book_A/chapter1-event.json"
    )


def test_unsafe_folder_falls_back_to_path_and_alerts(tmp_path, monkeypatch):
    f = _ev(tmp_path, "bad folder!")
    warn = MagicMock()
    monkeypatch.setattr("src.utils.observe.observe_warn_counted", warn)
    assert C.event_registry_key(f) == str(f.resolve())
    assert warn.call_args.args[1] == "event_key_no_book_slug"


def test_legacy_bare_name_trusted_only_per_book(tmp_path):
    f = _ev(tmp_path, "Book_A")
    reg = {"chapter1-event.json": {}}
    assert C.is_event_processed(reg, f, per_book=True) is True


def test_legacy_bare_name_not_trusted_in_shared_registry_alerts_once_counted(
    tmp_path, monkeypatch
):
    f = _ev(tmp_path, "Book_A")
    warn = MagicMock(return_value=1)
    monkeypatch.setattr("src.utils.observe.observe_warn_counted", warn)
    assert C.is_event_processed({"chapter1-event.json": {}}, f, per_book=False) is False
    assert warn.call_args.args[1] == "legacy_bare_name_not_trusted"
    assert C.is_event_processed({"Book_A/chapter1-event.json": {}}, f, per_book=False)


def test_people_registry_roundtrip_and_other_book_not_processed(tmp_path):
    a, b = _ev(tmp_path, "A"), _ev(tmp_path, "B")
    pd = tmp_path / "people"
    pd.mkdir()
    P._mark_event_processed(a, pd, {}, 1, 0)
    assert list(json.loads((pd / ".processed_events.json").read_text())) == [
        "A/chapter1-event.json"
    ]
    assert P._check_if_processed(a, pd) is True
    assert P._check_if_processed(b, pd) is False


def _r(date):
    return {"rank": "Captain", "branch": "Army", "date": date}


def test_ranks_keep_specific_date_over_year():
    for order in ([_r("1944"), _r("1944-06-06")], [_r("1944-06-06"), _r("1944")]):
        out = P._deduplicate_ranks(order)
        assert len(out) == 1 and out[0]["date"] == "1944-06-06"


def test_ranks_conflicting_dates_take_earliest():
    out = P._deduplicate_ranks([_r("1944-09-01"), _r("1943-02-03"), _r(None)])
    assert out[0]["date"] == "1943-02-03"

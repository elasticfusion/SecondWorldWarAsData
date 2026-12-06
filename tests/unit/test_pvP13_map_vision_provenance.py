"""P13: a non-dict vision answer is said (and not stored); a null request_id/model is said."""

from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from src.extraction import map_depicted, map_features, map_link_source

OBS = "src.extraction.map_depicted.observe_warn_counted"


@pytest.fixture(autouse=True)
def _no_system_prompt(monkeypatch):
    monkeypatch.setattr(map_features, "_system_prompt", lambda kind: None)


def _client(answer, rid="01RID", model="grok-x"):
    c = MagicMock()
    c.extract_json_with_image_base64.return_value = answer
    c.extract_json_with_image.return_value = answer
    c.vision_base64_request_id.return_value = rid
    c._get_model.return_value = model
    return c


def _events(m):
    return [c.args[1] for c in m.call_args_list]


def test_features_non_dict_answer_said_and_not_answer():
    img = Image.new("RGB", (10, 10))
    with patch(OBS) as m:
        assert map_features._ask(_client(["x"]), "p", img, "k") == (None, None)
    assert _events(m) == ["vision_answer_not_object"]
    assert m.call_args.kwargs["key"] == ("k", "list")


def test_features_dict_answer_silent():
    img = Image.new("RGB", (10, 10))
    with patch(OBS) as m:
        assert map_features._ask(_client({"a": 1}), "p", img, "k") == (
            {"a": 1},
            "01RID",
        )
    m.assert_not_called()


def test_link_url_non_dict_said():
    c = _client("text")
    with patch(OBS) as m:
        out = map_link_source._vision_depicted(c, "https://x/y.png", "t", {}, 5)
    assert out is None
    assert _events(m) == ["vision_answer_not_object"]


def test_provenance_unknown_said_for_id_and_model():
    with patch(OBS) as m:
        map_depicted.warn_provenance_unknown("s", "k", None, None)
    assert _events(m) == ["request_id_unknown", "model_unknown"]
    assert "vision_request_id" in m.call_args_list[0].kwargs["note"]


def test_provenance_known_silent():
    with patch(OBS) as m:
        map_depicted.warn_provenance_unknown("s", "k", "01R", "m")
    m.assert_not_called()


def test_store_answer_null_ids_said_and_still_stored(tmp_path):
    mf = tmp_path / "m.json"
    mf.write_text("{}")
    c = _client({"depicted": None}, model=None)
    summary = {"read": 0, "skipped": 0, "depicted": 0}
    with patch(OBS) as m, patch.object(map_depicted, "store", return_value=True) as st:
        map_link_source._store_answer(
            mf, {"depicted": None}, "u", "b", c, summary, None
        )
    assert _events(m) == ["request_id_unknown", "model_unknown"]
    assert st.call_args.args[2]["request_id"] is None


def test_read_map_missing_request_id_said():
    img = Image.new("RGB", (10, 10))
    ans = {"legend": [], "features": []}
    c = _client(ans, rid=None)
    with patch(OBS) as m:
        r = map_features.read_map(c, img)
    assert r is not None and r.request_ids == []
    assert "request_id_unknown" in _events(m)
    assert "model_unknown" not in _events(m)


def test_features_non_dict_answer_evicts_cached_reply():
    img = Image.new("RGB", (10, 10))
    c = _client(["x"])
    c._base64_key_basis.return_value = "basis"
    c._vision_key_basis.return_value = "scoped"
    with patch(OBS):
        map_features._ask(c, "p", img, "k")
    c.evict_completion.assert_called_once_with("scoped", None, "k", 0.0)


def test_link_url_non_dict_evicts_cached_reply():
    c = _client("text")
    c._vision_key_basis.side_effect = lambda b, k: b
    with patch(OBS):
        map_link_source._vision_depicted(c, "https://x/y.png", "t", {}, 5)
    key = c.evict_completion.call_args.args[0]
    assert key.endswith(":https://x/y.png")


def test_dict_answer_not_evicted():
    c = _client({"a": 1})
    map_features._ask(c, "p", Image.new("RGB", (10, 10)), "k")
    c.evict_completion.assert_not_called()


def test_evict_failure_alerted_not_raised():
    c = MagicMock()
    c.evict_completion.side_effect = RuntimeError("down")
    with patch(OBS) as m:
        assert map_depicted.evict_vision(c, "p", "k", image_url="u") is False
    assert _events(m) == ["vision_evict_failed"]

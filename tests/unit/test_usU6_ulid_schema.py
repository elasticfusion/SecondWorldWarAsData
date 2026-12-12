"""U6: primary-key refusal (never a random replacement), cached validators, no unguarded writer."""

from pathlib import Path
from unittest.mock import patch

import pytest
from jsonschema import ValidationError

from src.schemas.schema_contract import get_validator
from src.utils import file_lock, json_validator

ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


@pytest.fixture(autouse=True)
def _fresh_alert_state():
    file_lock._malformed_alerted.clear()
    yield
    file_lock._malformed_alerted.clear()


def _pk(entity="people"):
    from src.schemas.entity_registry import ENTITY_REGISTRY

    return next(s.required_id for s in ENTITY_REGISTRY if s.name == entity)


def _repair(val, entity="people"):
    pk = _pk(entity)
    rec = {pk: val}
    with patch("src.utils.observe.observe_error") as err:
        ok = file_lock._repair_primary_key(entity, rec, Path(f"x_{ULID}.json"))
    return ok, rec[pk], err


def test_lowercase_ulid_is_uppercased_same_id():
    ok, val, err = _repair(ULID.lower())
    assert ok and val == ULID
    err.assert_not_called()


def test_valid_ulid_untouched():
    ok, val, _ = _repair(ULID)
    assert ok and val == ULID


@pytest.mark.parametrize("bad", ["abc123", ULID[:-1], "x" * 30, 12345, " " + ULID])
def test_malformed_key_refused_not_replaced(bad):
    ok, val, err = _repair(bad)
    assert ok is False and val == bad
    assert err.call_args.args[:2] == ("file_lock", "primary_key_malformed")
    assert err.call_args.kwargs["field"] == _pk()
    assert err.call_args.kwargs["note"]


def test_missing_key_still_minted():
    ok, val, _ = _repair(None)
    assert ok and file_lock._ULID_RE.match(val)


def test_validate_entity_blocks_malformed_key(tmp_path):
    d = tmp_path / "people"
    d.mkdir()
    f = d / f"A_{ULID}.json"
    rec = {_pk(): "legacyfrag", "name": "A"}
    with patch("src.utils.observe.observe_error"):
        assert file_lock.write_json_with_lock(f, rec) is False
    assert not f.exists()


def test_get_validator_caches_entity_and_dict():
    assert get_validator("people") is get_validator("people")
    schema = {"type": "object", "required": ["a"]}
    assert get_validator(schema) is get_validator(schema)
    with pytest.raises(ValueError):
        get_validator("no_such_entity")


def test_dict_validator_same_result_as_validate_and_no_recheck():
    import jsonschema

    schema = {
        "type": "object",
        "required": ["a"],
        "properties": {"a": {"type": "integer"}},
    }
    with patch.object(
        jsonschema.Draft202012Validator,
        "check_schema",
        wraps=jsonschema.Draft202012Validator.check_schema,
    ) as cs:
        for _ in range(5):
            assert json_validator._validate_against_schema({"a": 1}, schema, "") is True
            assert (
                json_validator._validate_against_schema({"a": "x"}, schema, "") is False
            )
    assert cs.call_count <= 1


def test_people_groups_validation_uses_cache_and_drops_invalid():
    from src.extraction import people_groups as pg

    with patch("jsonschema.validate", side_effect=AssertionError("uncached")):
        assert pg._validate_group_items([{"x": 1}, "bad"]) == []


def test_supplemental_validate_raises_validation_error():
    from src.extraction import supplemental as sup

    with pytest.raises(ValidationError):
        sup.validate_supplemental_json({"bogus": 1})


def test_no_unguarded_validate_and_write_json():
    assert not hasattr(json_validator, "validate_and_write_json")
    src = Path(json_validator.__file__).read_text()
    assert "use_lock" not in src and "json.dump" not in src


def test_validate_phase3_has_no_hardcoded_draft7():
    text = Path("scripts/validate_phase3.py").read_text()
    assert "Draft7Validator" not in text and "get_validator" in text


def test_malformed_first_is_error_then_counted_warning_with_find_all_note():
    pk = _pk()
    with (
        patch("src.utils.observe.observe_error") as err,
        patch("src.utils.observe.observe_warn_counted") as warn,
    ):
        for i in range(3):
            assert not file_lock._settle_key(
                "people", pk, {pk: "bad"}, Path(f"a{i}.json")
            )
    assert err.call_count == 1
    assert warn.call_count == 2
    assert warn.call_args.kwargs["key"] == ("people", pk)
    note = err.call_args.kwargs["note"]
    assert "jq" in note and "output/people/" in note and "EVERY rewrite" in note


def test_malformed_file_name_is_sanitized():
    pk = _pk()
    name = "evil\nOBSERV x.y status=ok" + "z" * 200 + ".json"
    with patch("src.utils.observe.observe_error") as err:
        file_lock._settle_key("people", pk, {pk: "bad"}, Path(name))
    shown = err.call_args.kwargs["file"]
    assert "\n" not in shown and len(shown) <= 80


def test_case_fix_is_counted_and_non_ascii_not_uppercased():
    pk = _pk()
    rec = {pk: ULID.lower()}
    with patch("src.utils.observe.observe_warn_counted") as warn:
        assert file_lock._settle_key("people", pk, rec, Path("a.json"))
    assert rec[pk] == ULID
    assert warn.call_args.args[:2] == ("file_lock", "primary_key_case_fixed")
    assert warn.call_args.kwargs["key"] == ("people", pk)
    # U+0131 (dotless i) upper-cases to ASCII "I"; the ULID alphabet has no I, use a letter that maps
    tricky = (
        "\ufb00" + ULID[2:].lower()
    )  # ligature ff -> "FF" (length changes), never valid
    rec2 = {pk: tricky}
    with patch("src.utils.observe.observe_error"):
        assert not file_lock._settle_key("people", pk, rec2, Path("b.json"))
    assert rec2[pk] == tricky
    k = "\u017f"  # long s upper-cases to ASCII "S"
    rec3 = {pk: ULID[:-1] + k}
    with patch("src.utils.observe.observe_error"):
        assert not file_lock._settle_key("people", pk, rec3, Path("c.json"))
    assert rec3[pk] == ULID[:-1] + k


def test_item_validator_shares_the_get_validator_cache():
    from src.schemas._common import item_validator

    schema = {"type": "object"}
    assert item_validator(schema) is get_validator(schema)


def test_dict_cache_growth_warns_once_over_256():
    from src.schemas import schema_contract as sc

    saved = dict(sc._DICT_VALIDATORS)
    sc._DICT_VALIDATORS.clear()
    keep = []
    try:
        with patch("src.utils.observe.observe_warn_counted") as warn:
            for _ in range(sc._DICT_CACHE_WARN):
                keep.append({"type": "object"})
                get_validator(keep[-1])
            warn.assert_not_called()
            keep.append({"type": "object"})
            get_validator(keep[-1])
            assert warn.call_count == 1
            assert warn.call_args.args[:2] == (
                "schema_contract",
                "dict_validator_cache_large",
            )
            assert warn.call_args.kwargs["note"]
    finally:
        sc._DICT_VALIDATORS.clear()
        sc._DICT_VALIDATORS.update(saved)

"""A cached answer with a number in it survives DynamoDB (2026-12-12).

boto3 refuses Python floats ("Float types are not supported. Use Decimal types instead"), so every
map / image vision answer (confidence, coordinates) failed to cache in AWS - `map_link.vision_error
err=TypeError at=types.py:171`, 22-30 a run - and was paid for again every run. The local disk
cache pickles, so nothing failed outside AWS. The fake table below runs every item through boto3's
own serializer, exactly as the real table does.
"""

from decimal import Decimal

import pytest
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

from src.utils.cache_backend import DynamoCacheBackend, _from_dynamo, _to_dynamo


class _Table:
    """Stores what DynamoDB would: serialized on put (raises like boto3), deserialized on get."""

    def __init__(self):
        self.items = {}
        self._ser, self._de = TypeSerializer(), TypeDeserializer()

    def put_item(self, Item):
        self.items[Item["cache_key"]] = {
            k: self._ser.serialize(v) for k, v in Item.items()
        }

    def get_item(self, Key):
        raw = self.items.get(Key["cache_key"])
        if raw is None:
            return {}
        return {"Item": {k: self._de.deserialize(v) for k, v in raw.items()}}

    def scan(self, **_kw):
        return {
            "Items": [
                {k: self._de.deserialize(v) for k, v in raw.items()}
                for raw in self.items.values()
            ]
        }


def _backend(table=None):
    b = DynamoCacheBackend.__new__(DynamoCacheBackend)
    b.table_name, b.prefix, b.ttl_days = "t", "", 90
    b._table = table or _Table()
    b._local, b._preloaded = {}, False
    return b


VISION_ANSWER = {
    "is_map": True,
    "confidence": 0.92,
    "bbox": [[12.5, 48.25], [13.0, 49.75]],
    "features": [{"name": "Omaha Beach", "lat": 49.369, "lon": -0.871, "rank": 1}],
    "notes": "ok",
}


def test_a_float_is_refused_by_boto3_itself():
    with pytest.raises(TypeError, match="Float types are not supported"):
        _Table().put_item(Item={"cache_key": "k", "response": {"x": 0.5}})


def test_a_vision_answer_with_floats_is_cached_and_read_back_as_it_was():
    table = _Table()
    _backend(table)["k"] = VISION_ANSWER
    fresh = _backend(
        table
    )  # another process: read from DynamoDB, not this process's copy
    assert fresh["k"] == VISION_ANSWER
    assert isinstance(fresh["k"]["confidence"], float)
    assert isinstance(fresh["k"]["features"][0]["rank"], int)  # not Decimal('1')


def test_membership_and_preload_read_numbers_back_too():
    table = _Table()
    _backend(table)["k"] = VISION_ANSWER
    b = _backend(table)
    assert "k" in b and b._local["k"] == VISION_ANSWER
    p = _backend(table)
    assert p.preload() == 1 and p["k"] == VISION_ANSWER


def test_a_string_answer_is_unchanged():
    table = _Table()
    _backend(table)["k"] = '{"relevant": "YES"}'
    assert _backend(table)["k"] == '{"relevant": "YES"}'


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 1e200, 1e-200])
def test_a_number_dynamodb_cannot_hold_is_stored_as_null_and_said(bad, caplog):
    table = _Table()
    _backend(table)["k"] = {"confidence": bad, "ok": 0.5}
    assert _backend(table)["k"] == {"confidence": None, "ok": 0.5}
    assert "cache.unstorable_number" in caplog.text


def test_this_process_keeps_what_any_other_process_reads_back():
    table = _Table()
    answer = {"pair": (1.5, 2), "n": float("nan")}
    b = _backend(table)
    b["k"] = answer
    assert b["k"] == _backend(table)["k"] == {"pair": [1.5, 2], "n": None}
    answer["pair"] = "changed"  # the caller's object is not the cached one
    assert b["k"]["pair"] == [1.5, 2]


def test_a_whole_float_may_read_back_as_an_int_equal_in_value():
    table = _Table()
    _backend(table)["k"] = {"confidence": 1.0, "zero": 0.0}
    back = _backend(table)["k"]
    assert back == {
        "confidence": 1,
        "zero": 0,
    }  # DynamoDB keeps no int/float distinction


@pytest.mark.parametrize(
    "value",
    [
        0.1,
        1e-7,
        123456.789,
        -0.871,
        [1.5, (2.5, 3)],
        {"a": {"b": [0.25]}},
        True,
        None,
        "x",
    ],
)
def test_conversion_round_trips(value):
    back = _from_dynamo(_to_dynamo(value))
    expected = [1.5, [2.5, 3]] if isinstance(value, list) else value
    assert back == expected


def test_decimals_from_dynamodb_become_ints_or_floats():
    assert _from_dynamo(
        {"a": Decimal("3"), "b": Decimal("0.5"), "c": [Decimal("1E+2")]}
    ) == {
        "a": 3,
        "b": 0.5,
        "c": [100],
    }

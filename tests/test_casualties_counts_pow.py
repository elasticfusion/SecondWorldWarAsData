"""Casualty fixes found reading two S3 records (owner 2026-12-16): ``casualties_01M9DYQF...``
("100 prisoners taken": type casualties, counts 0, no nationality) and ``casualties_01M9E319...``
("D-Day losses for 82d Airborne Division": no quote, counts 0). Grok's cached answers had the real
numbers: ``"captured": {"value": 100, "qualifier": "exact"}``; the count reader turned every
``{"value", "qualifier"}`` count - the shape the prompt asks for - into 0 / unknown, so every
stored casualty (92 of 92 on dev: 86 casualties, 4 pow, 1 killed, 1 non_battle) had zero counts. POW is its own record type (owner: "POW should
be distinct")."""

import os

os.environ.setdefault("S3_BUCKET", "test-bucket")

from src.extraction import casualties as C  # noqa: E402
from src.utils.prompt_loader import load_prompt, render_prompt  # noqa: E402

EV = "5TQNE72XEHV4RGDYCN36H9DNVD"
SE = "3PK46BQYT16AP5N2W0FS2G3XKA"


def _build(item):
    return C._build_casualty(
        {"original_text": "The quote.", **item}, EV, SE, "B", "Ch", 10, {}, {}, {}, {}, {}  # type: ignore[arg-type]
    )


def test_counts_in_the_prompts_own_shape_are_read():
    got = C._normalize_counts(
        {
            "killed": {"value": 156, "qualifier": "exact"},
            "wounded": {"value": 0, "qualifier": "exact"},
            "missing": {"value": 756, "qualifier": "approximately"},
            "captured": {"value": None, "qualifier": "unknown"},
            "total": {"value": "1,259", "qualifier": "exact"},
            "affected": {"value": 45},
        }
    )
    assert got["killed"] == {"value": 156, "qualifier": "exact"}
    assert got["wounded"] == {"value": 0, "qualifier": "exact"}
    assert got["missing"] == {"value": 756, "qualifier": "approximately"}
    # a null count stays null (never a fabricated 0), with the reason
    assert got["captured"] == {
        "value": None,
        "qualifier": "unknown",
        "count_basis": "not_stated",
    }
    assert got["total"]["value"] == 1259
    assert got["affected"]["value"] == 45


def test_older_count_shapes_still_read():
    got = C._normalize_counts(
        {"killed": 45, "wounded": "about 120", "missing": "more than 10"}
    )
    assert got["killed"] == {"value": 45, "qualifier": "exact"}
    assert got["wounded"] == {"value": 120, "qualifier": "approximately"}
    assert got["missing"] == {"value": 10, "qualifier": "greater_than"}
    assert C._normalize_count_value(True) == {
        "value": None,
        "qualifier": "unknown",
        "count_basis": "invalid_value",
    }
    assert (
        C._normalize_count_value({"value": 5, "qualifier": "weird"})["qualifier"]
        != "weird"
    )


def test_the_82d_airborne_record_keeps_its_numbers_and_nationality():
    rec = _build(
        {
            "type": "casualties",
            "side": "allied",
            "nationality": "usa",
            "description": "D-Day losses for 82d Airborne Division",
            "count": {
                "killed": {"value": 156, "qualifier": "exact"},
                "missing": {"value": 756, "qualifier": "exact"},
                "total": {"value": 1259, "qualifier": "exact"},
            },
        }
    )
    assert rec["type"] == "casualties" and rec["nationality"] == "USA"
    assert (
        rec["count"]["killed"]["value"] == 156
        and rec["count"]["total"]["value"] == 1259
    )


def test_a_country_name_is_not_a_nationality():
    assert C._nationality("Germany") is None and C._nationality(None) is None
    assert C._nationality(" deu ") == "DEU"


def test_prisoners_typed_casualties_become_a_pow_record_without_a_total():
    rec = _build(
        {
            "type": "casualties",
            "side": "axis",
            "nationality": "DEU",
            "description": "100 prisoners taken",
            "count": {
                "killed": {"value": None, "qualifier": "unknown"},
                "captured": {"value": 100, "qualifier": "exact"},
                "total": {"value": 100, "qualifier": "exact"},
            },
        }
    )
    assert rec["type"] == "pow" and rec["nationality"] == "DEU"
    assert rec["count"]["captured"] == {"value": 100, "qualifier": "exact"}
    assert "total" not in rec["count"]  # prisoners never add to a casualty total


def test_a_record_with_losses_and_prisoners_stays_casualties():
    rec = _build(
        {
            "type": "casualties",
            "description": "300 killed and 100 captured",
            "count": {
                "killed": {"value": 300, "qualifier": "exact"},
                "captured": {"value": 100, "qualifier": "exact"},
            },
        }
    )
    assert rec["type"] == "casualties" and rec["count"]["killed"]["value"] == 300


def test_a_pow_record_keeps_its_type_and_loses_a_total():
    rec = _build(
        {
            "type": "pow",
            "description": "garrison surrendered",
            "count": {
                "captured": {"value": 200, "qualifier": "exact"},
                "total": {"value": 200, "qualifier": "exact"},
            },
        }
    )
    assert rec["type"] == "pow" and "total" not in rec["count"]


def test_the_pow_file_is_named_for_its_type(tmp_path):
    rec = _build(
        {
            "type": "pow",
            "description": "x",
            "count": {"captured": {"value": 5, "qualifier": "exact"}},
        }
    )
    assert C._save_casualty(rec, tmp_path)
    assert list(tmp_path.glob("pow_*.json"))


def test_the_prompt_shows_a_pow_record_and_requires_a_quote():
    t = load_prompt("casualties")
    assert '"type": "pow"' in t["schema"] and '"role": "captor"' in t["schema"]
    text = render_prompt("casualties", entity_context="c", sub_event_block="b")
    assert "PRISONERS OF WAR ARE THEIR OWN RECORD" in text
    assert "original_text is REQUIRED on every record" in text
    assert "{'" not in text


def test_an_unusable_count_is_unknown_never_a_crash():
    for bad in (
        -5,
        -2.5,
        float("nan"),
        float("inf"),
        ",",
        {"value": float("nan")},
        {"value": -1},
    ):
        got = C._normalize_count_value(bad)
        assert got["value"] is None and got["qualifier"] == "unknown", bad
        assert got["count_basis"] in ("invalid_value", "unparseable_text", "not_stated")
    assert C._normalize_counts({"killed": float("nan")})["killed"]["value"] is None


def test_the_type_is_read_case_insensitively_and_a_missing_one_defaults():
    rec = _build(
        {
            "type": "POW",
            "description": "x",
            "count": {"captured": {"value": 5, "qualifier": "exact"}},
        }
    )
    assert rec["type"] == "pow"
    rec = _build(
        {
            "type": "Casualties",
            "description": "x",
            "count": {"captured": {"value": 5, "qualifier": "exact"}},
        }
    )
    assert rec["type"] == "pow"  # derived from its only count
    assert _build({"description": "x"})["type"] == "casualties"


def test_a_count_that_is_not_a_dict_or_a_captured_string_is_safe():
    rec = _build({"type": "casualties", "description": "x", "count": 12})
    assert rec["type"] == "casualties"
    rec = _build(
        {"type": "casualties", "description": "x", "count": {"captured": "about 40"}}
    )
    assert rec["type"] == "pow" and rec["count"]["captured"]["value"] == 40


def test_an_absurdly_long_digit_string_does_not_crash_the_reader():
    got = C._normalize_count_value("9" * 5000)
    # not a count of men: unknown, never cut to its first 12 digits and called exact
    assert got["value"] is None and got["count_basis"] == "invalid_value"

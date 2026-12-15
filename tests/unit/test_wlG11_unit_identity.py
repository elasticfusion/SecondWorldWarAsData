"""WL G11: roman/letter units, nationality veto, map affiliation, ISBN, locked bibliography write."""

import json
from unittest import mock

import pytest

from src.dedup.unit_key import derive_unit_key, unit_keys_match
from src.extraction import map_unit_match as mum
from src.extraction import supplemental_advanced as sa


@pytest.mark.parametrize(
    "name",
    ["Company C", "Company I", "Battery L", "Co. C", "civ", "Troop D", "Battery M"],
)
def test_letters_and_words_are_not_roman_numbers(name):
    assert derive_unit_key(name).numbers == frozenset()


@pytest.mark.parametrize(
    "name,num",
    [
        ("I Corps", "1"),
        ("VII Corps", "7"),
        ("V Armored Corps", "5"),
        ("XV Airborne Corps", "15"),
        ("LXVI Corps", "66"),
        ("Company C, 2nd Battalion", "2"),
    ],
)
def test_roman_before_an_echelon_noun_is_a_number(name, num):
    assert num in derive_unit_key(name).numbers


def test_nationality_veto_is_shared_by_unit_keys_match():
    k = derive_unit_key
    assert not unit_keys_match(k("5th Panzer Army"), k("5th Army"))[0]
    assert not unit_keys_match(
        k("1st British Airborne Division"), k("1st SS Division")
    )[0]
    assert unit_keys_match(k("352nd VG Division"), k("352nd Volksgrenadier Division"))[
        0
    ]
    assert unit_keys_match(k("US 9th Division"), k("9th Division"))[0]
    assert unit_keys_match(k("Ninth Division"), k("9th Infantry Division"))[0]


def test_key_equality_is_unchanged_by_nation():
    a, b = derive_unit_key("1st SS Division"), derive_unit_key("1st SS Division")
    assert a == b and hash(a) == hash(b)
    assert derive_unit_key("5th Panzer Army").nation == "german"


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Assault Gun Brigade", "unknown"),
        ("1st SS Panzer Division", "hostile"),
        ("Task Force Assault", "unknown"),
        ("Russian 2nd Army", "unknown"),
        ("352nd Volksgrenadier Division", "hostile"),
    ],
)
def test_group_affiliation_whole_words(name, expected):
    assert mum.group_affiliation(name) == expected


@pytest.mark.parametrize(
    "d,expected",
    [
        ({"nationality": "Russian"}, "unknown"),
        ({"nationality": "Australian"}, "unknown"),
        ({"nationality": "Austrian"}, "unknown"),
        ({"nationality": "US"}, "friend"),
        ({"nationality": "United States"}, "friend"),
        ({"nationality": "German"}, "hostile"),
    ],
)
def test_nationality_field_whole_words(d, expected):
    assert mum._affiliation_of(d, "9th Division") == expected


def test_resolve_unit_vetoes_nation_not_the_right_unit():
    idx = [
        ("G1", "5th Army", derive_unit_key("5th Army"), "friend"),
        ("G2", "5th Panzer Army", derive_unit_key("5th Panzer Army"), "hostile"),
    ]
    gid, before = mum.resolve_unit("5th Army", "friend", None, idx)
    assert (gid, before) == ("G1", 1)


@pytest.mark.parametrize(
    "isbn,ok",
    [
        ("9780306406157", True),
        ("978-0-306-40615-7", True),
        ("0306406152", True),
        ("080442957X", True),
        ("080442957x", True),
        ("9780306406158", False),
        ("0306406153", False),
        ("123456789", False),
        ("NOT_FOUND", False),
    ],
)
def test_isbn_checksum(isbn, ok):
    assert (sa._validate_isbn(isbn) is not None) is ok


class _Grok:
    def __init__(self, answer):
        self.answer = answer
        self.model = "grok-x"

    def chat_completion(self, **kw):
        return self.answer

    def _get_model(self, t):
        return "grok-x"


_CIT = {"title": "T", "author": "A", "publication_date": "1990", "type": "book"}


def test_extract_isbn_reads_json_answer_and_x_check_digit():
    assert sa.extract_isbn(_CIT, _Grok('{"isbn": "0-8044-2957-X"}')) == "080442957X"
    assert sa.extract_isbn(_CIT, _Grok("978-0-306-40615-7")) == "9780306406157"
    assert sa.extract_isbn(_CIT, _Grok('{"isbn": null}')) is None


def test_extract_isbn_bad_checksum_is_rejected_and_alerted():
    with mock.patch.object(sa, "observe_warn_counted") as warn:
        assert sa.extract_isbn(_CIT, _Grok('{"isbn": "9780306406158"}')) is None
    assert warn.call_args.args[1] == "isbn_rejected"


def test_enrich_isbn_records_provenance():
    mat = {"citation": dict(_CIT)}
    assert sa._enrich_isbn(
        mat, mat["citation"], {"extract_isbn": True}, _Grok("9780306406157")
    )
    src = mat["source_metadata"]["isbn_source"]
    assert mat["citation"]["isbn"] == "9780306406157"
    assert src["source"] == "grok" and src["model"] == "grok-x" and src["asked_at"]


def test_verify_archive_url_unexpected_error_is_alerted_not_raised():
    with (
        mock.patch("src.utils.url_hygiene.safe_get", side_effect=ValueError("boom")),
        mock.patch.object(sa, "observe_error") as err,
    ):
        r = sa.verify_archive_url("https://x.example/a")
    assert (
        r["verified"] is False and err.call_args.args[1] == "archive_url_verify_failed"
    )


def test_bibliography_save_keeps_concurrent_changes(tmp_path):
    f = tmp_path / "b.json"
    before = {"title": "T", "citation": {"title": "T"}}
    f.write_text(json.dumps({**before, "alt_title": "concurrent"}))
    after = {"title": "T", "citation": {"title": "T", "isbn": "9780306406157"}}
    with mock.patch("src.utils.file_lock._validate_entity", return_value=True):
        assert sa._save_enriched_data(f, after, 1, entity="bibliography", before=before)
    out = json.loads(f.read_text())
    assert out["alt_title"] == "concurrent"
    assert out["citation"]["isbn"] == "9780306406157"


def test_container_write_goes_through_locked_writer(tmp_path):
    with mock.patch("src.utils.file_lock.write_json_with_lock", return_value=True) as w:
        assert sa._save_enriched_data(tmp_path / "s.json", {"a": 1}, 1) is True
    w.assert_called_once()
    with mock.patch("src.utils.file_lock.write_json_with_lock", return_value=False):
        with mock.patch.object(sa, "observe_error") as err:
            assert sa._save_enriched_data(tmp_path / "s.json", {"a": 1}, 1) is False
    assert err.call_args.args[1] == "enrichment_write_blocked"


@pytest.mark.parametrize(
    "name", ["C Squadron", "D Battalion", "A Flight", "B Company", "M Battalion"]
)
def test_single_letter_before_subunit_noun_is_not_a_number(name):
    assert derive_unit_key(name).numbers == frozenset()


def test_c_squadron_of_numbered_regiment_keeps_only_the_regiment_number():
    assert derive_unit_key("C Squadron, 5th Royal Tank Regiment").numbers == {"5"}
    assert derive_unit_key("XII Corps").numbers == {"12"}


@pytest.mark.parametrize(
    "answer,expected",
    [
        ("null", None),
        ('"NOT_FOUND"', None),
        ('{"isbn": null}', None),
        ('{"isbn": "NOT_FOUND"}', None),
        ('```json\n{"isbn": "0-8044-2957-X"}\n```', "0-8044-2957-X"),
        ("978-0-306-40615-7", "978-0-306-40615-7"),
        ("080442957X", "080442957X"),
        ("NOT_FOUND", "NOT_FOUND"),  # not JSON: raw text, _validate_isbn rejects it
    ],
)
def test_isbn_from_answer(answer, expected):
    assert sa._isbn_from_answer(answer) == expected


def test_isbn_null_answer_is_not_alerted_as_rejected():
    with mock.patch.object(sa, "observe_warn_counted") as warn:
        assert sa.extract_isbn(_CIT, _Grok("null")) is None
        assert sa.extract_isbn(_CIT, _Grok('"NOT_FOUND"')) is None
    warn.assert_not_called()


def test_isbn_long_whitespace_answer_is_bounded():
    assert sa._isbn_from_answer("```" + " " * 200000 + "x") is not None


def test_merge_changes_keeps_other_fields_one_level_deep():
    fresh = {"a": 1, "c": {"x": 1, "y": 2}, "z": "concurrent"}
    sa._merge_changes(fresh, {"c": {"x": 1}}, {"c": {"x": 5}, "n": 1})
    assert fresh == {"a": 1, "c": {"x": 5, "y": 2}, "z": "concurrent", "n": 1}


def test_save_merged_guard_refusal_returns_false_and_alerts(tmp_path):
    f = tmp_path / "b.json"
    f.write_text(json.dumps({"title": "T"}))
    with (
        mock.patch("src.utils.file_lock.write_json_with_lock", return_value=False),
        mock.patch("src.utils.file_lock._validate_entity", return_value=False),
        mock.patch.object(sa, "observe_error") as err,
    ):
        assert (
            sa._save_enriched_data(
                f, {"title": "U"}, 1, entity="bibliography", before={"title": "T"}
            )
            is False
        )
    assert err.call_args.args[1] == "enrichment_write_blocked"

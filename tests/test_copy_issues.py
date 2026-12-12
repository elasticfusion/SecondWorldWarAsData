"""D7 (owner): notes on a copy's problems, so copies of one document from different sites can be
compared. A person writes them (copynote# rows, scripts/copy_issues.py); Phase 3 puts them on the
record's ``copy_issues``."""

import json
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

from src.enrichment import copy_issues as ci

A = "01HX7YZABCDEFGHJKMNPQRSTVW"
B = "01HX7YZABCDEFGHJKMNPQRSTVX"
ITEM = "https://archive.org/details/lorrainecampaign00cole"
HELD = "contentrepository/nara-scans/NARA-RG407-x.pdf"


def _note(**kw):
    args = dict(
        bibliography_id=A,
        copy=ITEM,
        issues=["missing_pages"],
        by="D. C.",
        noted_on="2026-12-03",
        pages="40-52",
        text="plates missing",
    )
    args.update(kw)
    return ci.note(**args)


# --- a note -----------------------------------------------------------------------------------


def test_a_note_carries_who_when_and_what():
    n = _note(issues=["illegible", "missing_pages", "illegible"])
    assert n["issues"] == ["illegible", "missing_pages"]  # once each, in order
    assert (
        n["copy"] == ITEM and n["noted_by"] == "D. C." and n["noted_on"] == "2026-12-03"
    )
    assert ci.valid(n)


@pytest.mark.parametrize(
    "kw",
    [
        {"issues": []},
        {"issues": ["smudged"]},
        {"pages": "40-52; DROP TABLE"},
        {"copy": "http://archive.org/details/x"},  # not https
        {"copy": "contentrepository/../secrets"},
        {"copy": "s3://bucket/x"},
        {"by": "  "},
        {"noted_on": "3 Dec 2026"},
        {"bibliography_id": "bib_1"},
    ],
)
def test_a_bad_note_is_refused(kw):
    with pytest.raises(ValueError):
        _note(**kw)


@pytest.mark.parametrize("pages", ["40-52", "iii, 12", "pp. 3-5", "p. 7"])
def test_page_references_people_write_are_kept(pages):
    assert _note(pages=pages)["pages"] == pages


def test_a_held_copy_can_be_noted():
    assert _note(copy=HELD)["copy"] == HELD


@pytest.mark.parametrize(
    "change",
    [
        {"issues": ["smudged"]},
        {"issues": "missing_pages"},
        {"copy": "javascript:alert(1)"},
        {"noted_by": "x" * 61},
        {"noted_by": 7},
        {"note_id": "1"},
        {"note": ["x"]},
        {"pages": "<b>"},
    ],
)
def test_a_tampered_row_is_not_valid(change):
    assert not ci.valid({**_note(), **change})


def test_copies_of_a_record_are_every_copy_it_knows_once():
    rec = {
        "download_path": HELD,
        "resource_urls": [ITEM, ITEM, 7],
        "source_metadata": {
            "findings": [{"url": ITEM}, {"url": "https://a.org/b"}, "x"]
        },
    }
    assert ci.copies_of(rec) == [HELD, ITEM, "https://a.org/b"]


# --- Phase 3 puts them on the record ----------------------------------------------------------


def test_the_records_notes_and_its_absorbed_ids_go_on_it_oldest_first():
    first, second = _note(), _note(bibliography_id=B, copy=HELD, issues=["illegible"])
    rec = {"BibliographyID": A, "merged_from": [B], "resource_urls": [ITEM]}
    rec["download_path"] = HELD
    assert ci.apply(rec, {A: [first], B: [second]}) is True
    assert [n["note_id"] for n in rec["copy_issues"]] == sorted(
        [first["note_id"], second["note_id"]]
    )
    assert set(rec["copy_issues"][0]) == set(ci._ON_RECORD)  # no store-only fields
    assert ci.apply(rec, {A: [first], B: [second]}) is False  # nothing new: no change


def test_a_withdrawn_note_comes_off_the_record():
    rec = {"BibliographyID": A, "resource_urls": [ITEM]}
    ci.apply(rec, {A: [_note()]})
    assert ci.apply(rec, {}) is True and "copy_issues" not in rec


def test_unreadable_notes_leave_the_record_as_it_is():
    rec = {"BibliographyID": A, "resource_urls": [ITEM]}
    ci.apply(rec, {A: [_note()]})
    assert ci.apply(rec, None) is False and len(rec["copy_issues"]) == 1


def _table():
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ddb.create_table(
        TableName="dev-wwii-api-cache",
        KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName="dev-wwii-id-aliases",
        KeySchema=[{"AttributeName": "alias_key", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "alias_key", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    return ddb.Table("dev-wwii-api-cache")


def test_the_rows_are_read_and_a_bad_one_is_said_not_used(monkeypatch, caplog):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        table = _table()
        good = _note()
        table.put_item(
            Item={
                "cache_key": ci.PREFIX + good["note_id"],
                "response": json.dumps(good),
            }
        )
        bad = {**_note(), "copy": "javascript:alert(1)"}
        table.put_item(Item={"cache_key": ci.PREFIX + "x", "response": json.dumps(bad)})
        table.put_item(Item={"cache_key": "pullscan#y", "response": json.dumps(good)})
        with caplog.at_level("ERROR"):
            got = ci.notes_by_record(table)
    assert [n["note_id"] for n in got[A]] == [good["note_id"]]
    assert "copy_issues.row_invalid" in caplog.text


def test_an_unreadable_table_is_said_and_changes_nothing(caplog):
    class Broken:
        def scan(self, **kw):
            raise RuntimeError("AccessDenied")

    with caplog.at_level("ERROR"):
        assert ci.notes_by_record(Broken()) is None
    assert (
        "copy_issues.unreadable" in caplog.text and "check read access" in caplog.text
    )


def test_phase3_writes_the_notes_on_the_record_and_it_validates(tmp_path):
    import src.enrichment.bibliography_resolver as br
    from src.schemas.bibliography_output import BIBLIOGRAPHY_OUTPUT_SCHEMA
    from jsonschema import validate

    rec = {
        "BibliographyID": A,
        "title": "The Lorraine Campaign",
        "citation": {"title": "The Lorraine Campaign"},
        "resource_urls": [ITEM],
        "search_status": "resolved",
    }
    f = tmp_path / "bib_1.json"
    f.write_text(json.dumps(rec))
    with patch.object(br, "_search_in_order") as search:
        br.resolve_bibliography_dir(
            tmp_path,
            object(),
            {
                "holdings_index": {},
                "bib_finds": {},
                "bib_scans": {},
                "copy_notes": {A: [_note()]},
            },
        )
    out = json.loads(f.read_text())
    assert search.call_count == 0
    assert out["copy_issues"][0]["issues"] == ["missing_pages"]
    validate(
        out["copy_issues"], BIBLIOGRAPHY_OUTPUT_SCHEMA["properties"]["copy_issues"]
    )


def test_a_local_run_without_the_table_keeps_the_notes_a_record_has(
    tmp_path, monkeypatch
):
    import src.enrichment.bibliography_resolver as br
    from src.utils import fetch_provenance as fp

    monkeypatch.setattr(fp, "_table", lambda: None)
    assert (
        br._run_config({"bib_finds": {}, "bib_scans": {}, "holdings_index": {}})[
            "copy_notes"
        ]
        is None
    )


# --- the operator script ----------------------------------------------------------------------


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        table = _table()
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="dev-wwii-data-pipeline")
        rec = {
            "BibliographyID": A,
            "title": "t",
            "resource_urls": [ITEM],
            "download_path": HELD,
        }
        s3.put_object(
            Bucket="dev-wwii-data-pipeline",
            Key="output/bibliography/bib_0.json",
            Body=json.dumps(rec),
        )
        from src.utils import id_aliases

        id_aliases._TABLE.clear()
        monkeypatch.setenv("ID_ALIAS_TABLE", "dev-wwii-id-aliases")
        yield table


def _cli(*argv):
    import scripts.copy_issues as cli

    return cli.main(list(argv))


_ADD = ("add", "--env", "dev", "--bib", A, "--copy", ITEM, "--issue", "missing_pages",
        "--issue", "illegible", "--pages", "40-52", "--by", "D. C.", "--noted-on", "2026-12-03")  # fmt: skip


def _rows(table):
    return [
        json.loads(i["response"])
        for i in table.scan()["Items"]
        if i["cache_key"].startswith(ci.PREFIX)
    ]


def test_add_writes_a_note_after_a_dry_run(aws, capsys):
    assert _cli(*_ADD, "--dry-run") == 0 and _rows(aws) == []
    assert _cli(*_ADD) == 0
    (row,) = _rows(aws)
    assert row["issues"] == ["illegible", "missing_pages"] and ci.valid(row)


def test_a_copy_the_record_does_not_have_is_refused(aws):
    args = list(_ADD)
    args[args.index(ITEM)] = "https://example.org/other"
    with pytest.raises(SystemExit, match="is not a copy of"):
        _cli(*args)
    assert _rows(aws) == []


def test_list_shows_every_copy_and_its_notes(aws, capsys):
    _cli(*_ADD)
    capsys.readouterr()
    assert _cli("list", "--env", "dev", "--bib", A) == 0
    out = capsys.readouterr().out
    assert (
        f"{HELD}: no notes" in out
        and "illegible,missing_pages 40-52 (D. C. 2026-12-03" in out
    )


def test_remove_withdraws_a_note(aws):
    _cli(*_ADD)
    (row,) = _rows(aws)
    assert _cli("remove", "--env", "dev", "--note-id", row["note_id"], "--dry-run") == 0
    assert len(_rows(aws)) == 1
    assert _cli("remove", "--env", "dev", "--note-id", row["note_id"]) == 0
    assert _rows(aws) == []
    assert _cli("remove", "--env", "dev", "--note-id", "bad") == 2


# --- only a person writes them ----------------------------------------------------------------


def test_every_role_that_may_not_write_scan_rows_may_not_write_notes_either():
    root = Path(__file__).resolve().parent.parent / "cloudformation"
    for name in ("iam.yaml", "dispatcher.yaml", "ocr.yaml"):
        text = (root / name).read_text()
        assert text.count("- pullscan#*") == text.count("- copynote#*") > 0, name


def test_list_shows_a_note_on_a_copy_the_record_no_longer_has(aws, capsys):
    gone = _note(copy="https://example.org/gone")
    aws.put_item(
        Item={"cache_key": ci.PREFIX + gone["note_id"], "response": json.dumps(gone)}
    )
    assert _cli("list", "--env", "dev", "--bib", A) == 0
    assert (
        "https://example.org/gone [no longer a copy of the record]: missing_pages"
        in (capsys.readouterr().out)
    )


# --- review fixes -------------------------------------------------------------------------


def test_a_note_on_a_copy_the_record_does_not_know_is_said_not_applied(caplog):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    rec = {"BibliographyID": A, "resource_urls": [ITEM]}
    stray = _note(copy="https://example.org/other")
    with caplog.at_level("WARNING"):
        ci.apply(rec, {A: [stray, _note()]})
    assert [n["copy"] for n in rec["copy_issues"]] == [ITEM]
    assert (
        "not_a_copy" in caplog.text and "scripts/copy_issues.py remove" in caplog.text
    )


def test_a_record_carries_at_most_the_schemas_number_of_notes(caplog):
    from src.utils.observe import reset_counted_warnings

    reset_counted_warnings()
    rec = {"BibliographyID": A, "resource_urls": [ITEM]}
    with caplog.at_level("WARNING"):
        ci.apply(rec, {A: [_note() for _ in range(ci.MAX_NOTES + 2)]})
    assert len(rec["copy_issues"]) == ci.MAX_NOTES and "over_cap" in caplog.text


def test_a_record_url_with_tracking_matches_its_note():
    rec = {"BibliographyID": A, "resource_urls": [ITEM + "?utm_source=x"]}
    n = _note(copy=ITEM + "?utm_source=x")
    assert n["copy"] == ITEM and ci.valid(n)
    ci.apply(rec, {A: [n]})
    assert rec["copy_issues"][0]["copy"] == ITEM


@pytest.mark.parametrize(
    "change",
    [
        {"note": "a\x00b"},
        {"note": "x" * 501},
        {"note": ""},
        {"noted_by": "D.\u202eC."},
        {"noted_on": "2026-13-45"},
        {"pages": 12},
    ],
)
def test_a_row_not_as_the_cli_writes_it_is_not_valid(change):
    assert not ci.valid({**_note(), **change})


@pytest.mark.parametrize(
    "path,held",
    [
        (HELD, True),
        ("output/content/B405/chapter1/B405.pdf", True),
        ("unprocesseddocs/B405.pdf", True),
        ("n/a", False),
        ("contentrepository/../x", False),
        ("contentrepository//x", False),
        ("contentrepository/./x", False),
        ("/etc/passwd", False),
        (7, False),
    ],
)
def test_only_a_real_held_path_counts_as_held(path, held):
    import src.enrichment.bibliography_resolver as br

    assert br._holds_copy({"download_path": path}) is held
    if held:
        assert _note(copy=path)["copy"] == path


def test_the_scans_and_the_notes_are_read_in_one_scan(monkeypatch):
    import src.enrichment.bibliography_resolver as br
    from src.utils import fetch_provenance as fp

    note = _note()

    class Table:
        scans = 0

        def scan(self, **kw):
            Table.scans += 1
            return {
                "Items": [
                    {
                        "cache_key": ci.PREFIX + note["note_id"],
                        "response": json.dumps(note),
                    }
                ]
            }

    monkeypatch.setattr(fp, "_table", lambda: Table())
    cfg = br._run_config({"bib_finds": {}, "holdings_index": {}})
    assert Table.scans == 1 and cfg["bib_scans"] == {}
    assert [n["note_id"] for n in cfg["copy_notes"][A]] == [note["note_id"]]


def test_a_held_record_never_takes_a_duplicates_online_resolution(tmp_path):
    """Dedup reuse copies an identical citation's resolution onto a record without a copy - never
    onto a held one (D7), and a held one is never copied to another."""
    import src.enrichment.bibliography_resolver as br

    online = {"BibliographyID": A, "title": "MS # B-405", "citation": {"title": "MS # B-405"},
              "verbatim_reference": "MS # B-405", "resource_urls": [ITEM],
              "search_status": "resolved", "search_source": "archive_org", "availability": "online"}  # fmt: skip
    held = {"BibliographyID": B, "title": "MS # B-405", "citation": {"title": "MS # B-405"},
            "verbatim_reference": "MS # B-405", "download_path": "contentrepository/x/B405.pdf",
            "search_status": "resolved", "search_source": "local_holding", "availability": "local"}  # fmt: skip
    cached = {br._citation_key(online): online}
    assert br._citation_key(held) == br._citation_key(online)
    br._resolve_or_reuse(held, None, {"holdings_index": {}}, cached)
    assert held["search_source"] == "local_holding" and held["availability"] == "local"
    assert "resource_urls" not in held
    cache: dict = {}
    br._resolve_or_reuse(held, None, {"holdings_index": {}}, cache)
    assert cache == {}  # a held record is never copied to another


def test_add_refuses_past_the_cap(aws, monkeypatch):
    monkeypatch.setattr(ci, "MAX_NOTES", 1)
    assert _cli(*_ADD) == 0
    with pytest.raises(SystemExit, match="remove one first"):
        _cli(*_ADD)


def test_a_raw_holding_moves_to_its_processed_copy_once_ingested():
    import src.enrichment.bibliography_resolver as br

    entry = {"citation": {"title": "MS # B-405"}}
    raw = {"B405": ("unprocesseddocs/B405.pdf", "unprocessed")}
    br.resolve_bibliography_entry(entry, None, {"holdings_index": raw})
    assert entry["search_status"] == "held_unprocessed"
    done = {"B405": ("output/content/B405/B405.pdf", "processed")}
    br.resolve_bibliography_entry(entry, None, {"holdings_index": done})
    assert (
        entry["search_status"] == "resolved"
        and entry["search_source"] == "local_holding"
    )
    assert entry["download_path"] == "output/content/B405/B405.pdf"
    scan = {"download_path": HELD, "search_source": "nara_research_visit"}
    assert br._may_adopt(scan) is False  # a visit scan is never replaced by a lookup


def test_a_note_on_a_record_url_not_in_clean_form_round_trips(aws):
    import scripts.copy_issues  # noqa: F401 - the CLI under test

    s3 = boto3.client("s3", region_name="us-east-1")
    rec = {"BibliographyID": A, "title": "t", "resource_urls": [ITEM + "#page/2"]}
    s3.put_object(
        Bucket="dev-wwii-data-pipeline",
        Key="output/bibliography/bib_0.json",
        Body=json.dumps(rec),
    )
    args = list(_ADD)
    args[args.index(ITEM)] = ITEM + "#page/2"
    assert _cli(*args) == 0
    (row,) = _rows(aws)
    assert row["copy"] == ITEM and ci.valid(row)  # stored clean: valid when read back
    notes = ci.notes_by_record(aws)
    ci.apply(rec, notes)
    assert rec["copy_issues"][0]["copy"] == ITEM


def test_a_raw_holding_looked_up_again_is_not_a_change():
    import src.enrichment.bibliography_resolver as br

    raw = {"holdings_index": {"B405": ("unprocesseddocs/B405.pdf", "unprocessed")}}
    entry = {"citation": {"title": "MS # B-405"}}
    assert br._adopt_if_changed(entry, raw) is True
    assert (
        br._adopt_if_changed(entry, raw) is False
    )  # the same holding: nothing to write

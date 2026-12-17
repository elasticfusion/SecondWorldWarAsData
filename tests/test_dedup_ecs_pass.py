"""The ECS dedup step: the index cleanup runs after the corpus download and keeps merge aliases;
a pass of auto-merges repoints refs in ONE corpus scan and keeps a group whose merge did not
complete (code-dedup-schemas MAJOR 3 / 7, deep-ecs-2 M3)."""

import json
import os
from unittest import mock

import pytest

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as E
from src.dedup import merge as M
from src.dedup import ref_rebase
from src.utils import id_aliases as ia

EV = "01HX7YZABCDEFGHJKMNPQRSTVE"
SE = "01HX7YZABCDEFGHJKMNPQRSTVS"


def _id(c):
    return "01HX7YZABCDEFGHJKMNPQRSTV" + c


def test_the_cleanup_runs_after_the_corpus_download(monkeypatch):
    order = []
    monkeypatch.setattr(
        E, "_reclassify_military_units", lambda: order.append("reclassify")
    )
    monkeypatch.setattr(
        E, "_migrate_exclusions_to_dynamo", lambda: order.append("migrate")
    )
    monkeypatch.setattr(E, "_download_dedup_data", lambda: order.append("download"))
    monkeypatch.setattr(E, "_cleanup_entity_indexes", lambda: order.append("cleanup"))
    monkeypatch.setattr(
        E, "_reconcile_bibliography_full_corpus", lambda: order.append("bib")
    )
    monkeypatch.setattr(E, "_execute_dedup_scripts", lambda: order.append("detect"))
    monkeypatch.setattr(
        E, "_maybe_generate_surname_report", lambda: order.append("report")
    )
    monkeypatch.setattr(M, "set_deletion_callback", lambda cb: None)
    with (
        mock.patch("src.utils.aws_clients.get_dynamo_table"),
        mock.patch("src.utils.book_manifest.flush_moves"),
    ):
        E._run_dedup_detection()
    assert order.index("download") < order.index("cleanup") < order.index("detect")


def test_the_cleanup_cleans_the_corpus_indexes_and_keeps_aliases(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "WORKDIR", tmp_path)
    d = tmp_path / "output" / "places"
    d.mkdir(parents=True)
    (d / "metz.json").write_text(
        json.dumps(
            {
                "PlaceID": _id("A"),
                "current_name": "Metz",
                "aliases": ["Metz-Fr"],
                "event_mentions": [],
            }
        )
    )
    (d / "index.json").write_text(
        json.dumps({"metz": "metz.json", "metz-fr": "metz.json", "ghost": "gone.json"})
    )
    E._cleanup_entity_indexes()
    assert json.loads((d / "index.json").read_text()) == {
        "metz": "metz.json",
        "metz-fr": "metz.json",
    }


def test_a_cleanup_crash_is_one_actionable_error_and_never_stops_dedup(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(E, "WORKDIR", tmp_path)
    with (
        mock.patch(
            "src.dedup.cleanup_indexes.clean_entity_indexes",
            side_effect=RuntimeError("x"),
        ),
        mock.patch.object(E, "observe_error") as err,
    ):
        E._cleanup_entity_indexes()
    assert err.call_args.args[:2] == ("dedup", "index_cleanup_failed")
    assert "re-run the Phase 2 dedup step" in err.call_args.kwargs["note"]


@pytest.fixture
def pass_corpus(tmp_path, monkeypatch):
    monkeypatch.setattr(ia, "_table", lambda: None)
    monkeypatch.setattr(M, "_note_manifest_move", lambda *a: None)
    root = tmp_path / "output"
    d = root / "places"
    d.mkdir(parents=True)
    for (
        sub
    ) in ref_rebase.ENTITY_SCAN_DIRS:  # the ECS task downloads every scanned directory
        (root / sub).mkdir(exist_ok=True)
    groups = []
    refs = []
    for n, (a, b) in enumerate((("A", "B"), ("C", "D"), ("F", "G"))):
        for c in (a, b):
            (d / f"{c}.json").write_text(
                json.dumps(
                    {
                        "PlaceID": _id(c),
                        "current_name": f"Town {n}",
                        "event_mentions": [],
                    }
                )
            )
            refs.append(_id(c))
        groups.append(
            {
                "people": [
                    {"filename": f"{a}.json", "name": f"Town {n}"},
                    {"filename": f"{b}.json", "name": f"Town {n}"},
                ]
            }
        )
    (d / "duplicate_report.json").write_text(
        json.dumps({"duplicate_groups": 3, "duplicates": groups})
    )
    ev = root / "content" / "book" / "ch1-event.json"
    ev.parent.mkdir(parents=True)
    ev.write_text(
        json.dumps(
            {
                "Event": {
                    "EventID": EV,
                    "Sub-events": [{"Sub-eventID": SE, "places": refs}],
                }
            }
        )
    )
    return d, ev


def _places(ev):
    return json.loads(ev.read_text())["Event"]["Sub-events"][0]["places"]


def test_a_pass_of_auto_merges_scans_the_corpus_once(pass_corpus):
    d, ev = pass_corpus
    with mock.patch.object(M, "rebase_corpus", wraps=ref_rebase.rebase_corpus) as scan:
        assert E._auto_merge_entity_type(d, "PlaceID") == 3
    assert scan.call_count == 1
    assert _places(ev) == [_id("A"), _id("C"), _id("F")]
    assert sorted(p.name for p in d.glob("?.json")) == ["A.json", "C.json", "F.json"]
    assert json.loads((d / "duplicate_report.json").read_text())["duplicates"] == []


def test_an_incomplete_scan_keeps_every_group_in_the_report(pass_corpus, caplog):
    d, ev = pass_corpus
    # unparseable AND naming a merged-away id: its refs may dangle (a file naming none cannot)
    (ev.parent / "bad-event.json").write_text("{ not json " + _id("B"))
    with caplog.at_level("ERROR", logger="observe"):
        assert E._auto_merge_entity_type(d, "PlaceID") == 0
    report = json.loads((d / "duplicate_report.json").read_text())
    assert report["duplicate_groups"] == 3 and len(report["duplicates"]) == 3
    assert all((d / f"{c}.json").exists() for c in "ABCDFG")  # no loser deleted
    assert "OBSERV dedup.rebase_incomplete" in caplog.text
    (
        ev.parent / "bad-event.json"
    ).unlink()  # repaired: the next pass finishes all three
    assert E._auto_merge_entity_type(d, "PlaceID") == 3
    assert json.loads((d / "duplicate_report.json").read_text())["duplicates"] == []


def test_a_flush_crash_keeps_the_groups_and_is_one_actionable_error(pass_corpus):
    d, ev = pass_corpus
    with (
        mock.patch.object(M.MergeBatch, "retire_all", side_effect=RuntimeError("x")),
        mock.patch.object(E, "observe_error") as err,
    ):
        assert E._auto_merge_entity_type(d, "PlaceID") == 0
    assert err.call_args.args[:2] == ("dedup", "auto_merge_flush_failed")
    assert "next dedup run finishes" in err.call_args.kwargs["note"]
    assert len(json.loads((d / "duplicate_report.json").read_text())["duplicates"]) == 3


def test_a_group_with_a_blocked_pointer_stays_while_the_others_merge(pass_corpus):
    d, ev = pass_corpus
    real = M.store_merge_pointer

    def pointer(entity, old, new, source="dedup"):
        return False if old == _id("D") else real(entity, old, new, source)

    with mock.patch.object(M, "store_merge_pointer", pointer):
        assert E._auto_merge_entity_type(d, "PlaceID") == 2
    report = json.loads((d / "duplicate_report.json").read_text())
    assert [m["filename"] for g in report["duplicates"] for m in g["people"]] == [
        "C.json",
        "D.json",
    ]
    assert (d / "D.json").exists() and not (d / "B.json").exists()


def _download_calls(monkeypatch, tmp_path):
    monkeypatch.setattr(E, "WORKDIR", tmp_path)
    seen = {"prefixes": [], "files": []}
    monkeypatch.setattr(E, "_s3_client", lambda: object())
    monkeypatch.setattr(
        E,
        "_download_s3_prefix_skip_existing",
        lambda s3, prefix, *a, **k: seen["prefixes"].append(prefix) or (0, 0),
    )
    monkeypatch.setattr(
        E, "_download_s3_file", lambda s3, key, **k: seen["files"].append(key)
    )
    return seen


def test_the_dedup_download_covers_every_directory_the_repoint_scans(
    tmp_path, monkeypatch
):
    seen = _download_calls(monkeypatch, tmp_path)
    E._download_dedup_data()
    for sub in ref_rebase.ENTITY_SCAN_DIRS:
        assert f"output/{sub}/" in seen["prefixes"]
        assert (tmp_path / "output" / sub).is_dir()  # even when its S3 prefix is empty
    for sub in ("people", "people_groups", "places", "equipment"):
        assert f"output/{sub}/index.json" in seen["files"]
    assert "output/content/" in seen["prefixes"]


def test_the_scanned_directories_download_json_record_files_only(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "WORKDIR", tmp_path)
    monkeypatch.setattr(E, "_s3_client", lambda: object())
    monkeypatch.setattr(E, "_download_s3_file", lambda *a, **k: None)
    suffixes = {}
    monkeypatch.setattr(
        E,
        "_download_s3_prefix_skip_existing",
        lambda s3, prefix, *a, only_suffix="", **k: suffixes.update(
            {prefix: only_suffix}
        )
        or (0, 0),
    )
    E._download_dedup_data()
    for sub in ref_rebase.ENTITY_SCAN_DIRS:
        assert suffixes[f"output/{sub}/"] == ".json"
    assert suffixes["output/content/"] == ""


def test_the_prefix_download_skips_keys_without_the_suffix(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "WORKDIR", tmp_path)
    keys = ["output/maps/files/a.json", "output/maps/files/a.png", "output/maps/b.JSON"]

    class S3:
        def get_paginator(self, name):
            return self

        def paginate(self, **k):
            return [{"Contents": [{"Key": key} for key in keys]}]

    got = []
    monkeypatch.setattr(E, "_download_s3_file", lambda s3, key, **k: got.append(key))
    assert E._download_s3_prefix_skip_existing(
        S3(), "output/maps/", only_suffix=".json"
    ) == (1, 2)
    assert got == ["output/maps/files/a.json"]


def test_a_failed_listing_creates_no_directory_and_stops_the_download(
    tmp_path, monkeypatch
):
    seen = _download_calls(monkeypatch, tmp_path)

    def boom(s3, prefix, *a, **k):
        raise RuntimeError("list failed")

    monkeypatch.setattr(E, "_download_s3_prefix_skip_existing", boom)
    with pytest.raises(RuntimeError):
        E._download_dedup_data()
    assert not (tmp_path / "output" / "weather").exists()


def test_a_ref_in_each_scanned_directory_is_repointed_in_the_ecs_pass(
    pass_corpus, monkeypatch
):
    from src.utils import file_lock

    # the minimal holder records are not schema-valid; this test is about the scan, not the guard
    monkeypatch.setattr(file_lock, "_validate_entity", lambda *a, **k: True)
    d, ev = pass_corpus
    root = d.parent
    holders = {}
    for sub in ref_rebase.ENTITY_SCAN_DIRS:
        if sub == "places":
            continue
        f = root / sub / "holder.json"
        f.write_text(json.dumps({"note": sub, "PlaceID": _id("B")}))
        holders[sub] = f
    assert E._auto_merge_entity_type(d, "PlaceID") == 3
    for sub, f in holders.items():
        assert json.loads(f.read_text())["PlaceID"] == _id("A"), sub


def test_an_absent_scanned_directory_keeps_the_losers_and_alerts(pass_corpus, caplog):
    d, ev = pass_corpus
    (d.parent / "weather").rmdir()
    with caplog.at_level("ERROR", logger="observe"):
        assert E._auto_merge_entity_type(d, "PlaceID") == 0
    assert all((d / f"{c}.json").exists() for c in "ABCDFG")
    assert "OBSERV dedup.rebase_dir_missing" in caplog.text
    assert "weather" in caplog.text
    assert len(json.loads((d / "duplicate_report.json").read_text())["duplicates"]) == 3

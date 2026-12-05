"""L2: scripts/undo_merge.py undoes one pipeline dedup merge on S3 (moto)."""

import importlib.util
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from src.utils import observe
from src.utils.storage import S3Storage

ROOT = Path(__file__).resolve().parents[2]
BUCKET = "dev-wwii-data-pipeline"
W, L = "01ARZ3NDEKTSV4RRFFQ69G5FAV", "01BRZ3NDEKTSV4RRFFQ69G5FAV"
EV, EV2 = "01GRZ3NDEKTSV4RRFFQ69G5FAV", "01HRZ3NDEKTSV4RRFFQ69G5FAV"
SUB = "01JRZ3NDEKTSV4RRFFQ69G5FAV"
KEEP = "01NRZ3NDEKTSV4RRFFQ69G5FAV"
EVENT_KEY = "output/content/bk/chapter1/c1-event.json"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location(
        "undo_merge", ROOT / "scripts" / "undo_merge.py"
    )
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("AWS_PROFILE", "CACHE_TABLE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    observe.reset_counted_warnings()


@pytest.fixture
def s3():
    with mock_aws():
        c = boto3.client("s3", region_name="us-east-1")
        c.create_bucket(Bucket=BUCKET)
        c.put_bucket_versioning(
            Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        yield c


@pytest.fixture
def storage(s3):
    return S3Storage(BUCKET)


class FakePointers:
    def __init__(self, table):
        self.table = dict(table)
        self.deleted = []

    def lookup(self, entity, old_id):
        return self.table.get((entity, old_id))

    def delete(self, entity, old_id, survivor):
        self.deleted.append((entity, old_id, survivor))
        self.table.pop((entity, old_id))


class FakeExclusions:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    def __call__(self, *args):
        self.calls.append(args)
        return self.ok


def _m(event, text, sub=SUB):
    return {
        "EventID": event,
        "Sub-eventID": sub,
        "original_text": text,
        "PlaceMentionID": "01KRZ3NDEKTSV4RRFFQ69G5FAV",
    }


def _place(pid, name, mentions, aliases=()):
    return {
        "PlaceID": pid,
        "current_name": name,
        "aliases": list(aliases),
        "event_mentions": mentions,
    }


def _put(s3, key, doc):
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(doc).encode())


def _get(s3, key):
    return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())


def _exists(s3, key):
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        return True
    except s3.exceptions.ClientError:
        return False


def _event(winner_id):
    return {
        "Event": {
            "EventID": EV,
            "Sub-events": [{"Sub-eventID": SUB, "places": [winner_id, KEEP]}],
        }
    }


def scenario(mod, s3, *, record=True, winner_changed=False, other_loser=False):
    """A merge of Loser into Winner as the pipeline leaves it on S3."""
    pre = _place(W, "Winner", [_m(EV2, "own")], ["Old Alias"])
    loser = _place(L, "Loser Town", [_m(EV, "from loser")], ["Lo"])
    merged = _place(
        W,
        "Winner",
        [_m(EV2, "own"), _m(EV, "from loser")],
        ["Old Alias", "Loser Town", "Lo"],
    )
    _put(s3, "output/places/Loser.json", loser)
    _put(s3, "output/places/Winner.json", pre)
    time.sleep(1.1)
    merged_at = datetime.now(timezone.utc)
    time.sleep(1.1)  # the sync uploads the winner after the merge
    _put(s3, "output/places/Winner.json", merged)
    if winner_changed:
        time.sleep(1.1)
        merged["event_mentions"].append(
            _m(EV2, "later", sub="01MRZ3NDEKTSV4RRFFQ69G5FAV")
        )
        _put(s3, "output/places/Winner.json", merged)
    time.sleep(1.1)
    s3.delete_object(Bucket=BUCKET, Key="output/places/Loser.json")
    keys = mod.backup_keys("places", "Loser.json", "Winner.json")
    _put(s3, keys["loser"], loser)
    _put(s3, keys["winner_pre"], pre)
    if other_loser:
        _put(s3, "dedup/backups/places/Winner.json.pre-merge.Other.json", pre)
    if record:
        _put(
            s3,
            keys["record"],
            {
                "entity": "places",
                "loser_file": "Loser.json",
                "loser_id": L,
                "winner_file": "Winner.json",
                "winner_id": W,
                "winner_pre_merge_file": "Winner.json.pre-merge.Loser.json",
                "merged_at": merged_at.isoformat(),
                "source": "pipeline-dedup",
                "book": "bk",
            },
        )
    _put(s3, EVENT_KEY, _event(W))
    return pre, loser, merged


def run(mod, storage, **kw):
    kw.setdefault("loser_file", "Loser.json")
    kw.setdefault("pointers", FakePointers({("places", L): W}))
    kw.setdefault("exclude", FakeExclusions())
    return mod.undo(storage, "places", **kw)


def test_backup_names_are_in_one_function(mod):
    assert mod.backup_keys("people", "A.json", "B.json") == {
        "loser": "dedup/backups/people/A.json",
        "winner_pre": "dedup/backups/people/B.json.pre-merge.A.json",
        "record": "dedup/backups/people/A.json.merge.json",
    }


def test_unchanged_winner_gets_its_pre_merge_copy_and_everything_is_undone(
    mod, s3, storage
):
    pre, loser, _ = scenario(mod, s3)
    ptr, exc = FakePointers({("places", L): W}), FakeExclusions()
    rpt = run(mod, storage, apply=True, pointers=ptr, exclude=exc)
    assert rpt["ok"], rpt
    assert _get(s3, "output/places/Loser.json")["PlaceID"] == L
    won = _get(s3, "output/places/Winner.json")
    assert won["aliases"] == ["Old Alias"] and len(won["event_mentions"]) == 1
    steps = {s["step"]: s for s in rpt["steps"]}
    assert steps["winner"]["mode"] == "restore_pre_merge"
    assert _get(s3, EVENT_KEY)["Event"]["Sub-events"][0]["places"] == [L, KEEP]
    assert ptr.deleted == [("places", L, W)]
    assert exc.calls == [
        ("places", "Loser.json", "Winner.json", "Loser Town", "Winner")
    ]


def test_dry_run_changes_nothing(mod, s3, storage):
    scenario(mod, s3)
    before = (_get(s3, "output/places/Winner.json"), _get(s3, EVENT_KEY))
    ptr, exc = FakePointers({("places", L): W}), FakeExclusions()
    rpt = run(mod, storage, pointers=ptr, exclude=exc)
    assert rpt["ok"] and not rpt["applied"]
    assert {s["status"] for s in rpt["steps"]} == {"planned"}
    assert not _exists(s3, "output/places/Loser.json")
    assert (_get(s3, "output/places/Winner.json"), _get(s3, EVENT_KEY)) == before
    assert not ptr.deleted and not exc.calls


def test_changed_winner_only_loses_the_losers_contribution(mod, s3, storage):
    scenario(mod, s3, winner_changed=True)
    rpt = run(mod, storage, apply=True)
    assert rpt["ok"], rpt
    assert {s["step"]: s for s in rpt["steps"]}["winner"][
        "mode"
    ] == "strip_contribution"
    won = _get(s3, "output/places/Winner.json")
    assert won["aliases"] == ["Old Alias"]
    texts = sorted(m["original_text"] for m in won["event_mentions"])
    assert texts == [
        "later",
        "own",
    ]  # the later change survives, the loser's mention is gone


def test_winner_with_other_losers_is_stripped_not_restored(mod, s3, storage):
    scenario(mod, s3, other_loser=True)
    rpt = run(mod, storage, apply=True)
    assert {s["step"]: s for s in rpt["steps"]}["winner"][
        "mode"
    ] == "strip_contribution"


def test_strip_keeps_what_the_winner_already_held(mod):
    pre = _place(W, "Winner", [_m(EV, "same")], ["Lo"])
    loser = _place(L, "Loser", [_m(EV, "same")], ["Lo", "Extra"])
    cur = _place(W, "Winner", [_m(EV, "same")], ["Lo", "Extra", "Loser"])
    out, counts = mod.strip_contribution(cur, loser, pre)
    assert out["aliases"] == ["Lo"] and len(out["event_mentions"]) == 1
    assert counts == {"aliases": 2, "event_mentions": 0, "map_mentions": 0}


def test_without_a_record_versions_and_pointer_are_used(mod, s3, storage):
    scenario(mod, s3, record=False)
    ptr = FakePointers({("places", L): W})
    rpt = run(mod, storage, apply=True, pointers=ptr, winner_file="Winner.json")
    assert rpt["ok"], rpt
    assert rpt["source"] == "versions"
    assert _get(s3, "output/places/Loser.json")["PlaceID"] == L
    assert _get(s3, "output/places/Winner.json")["aliases"] == ["Old Alias"]
    assert ptr.deleted


def test_without_a_record_the_winner_file_is_found_by_its_id(mod, s3, storage):
    scenario(mod, s3, record=False)
    rpt = run(mod, storage)
    assert rpt["winner_file"] == "Winner.json"


def test_loser_id_finds_the_record(mod, s3, storage):
    scenario(mod, s3)
    rpt = run(mod, storage, loser_file=None, loser_id=L)
    assert rpt["ok"] and rpt["loser_file"] == "Loser.json"
    with pytest.raises(mod.UndoRefused, match="--loser-file"):
        run(mod, storage, loser_file=None, loser_id="01CRZ3NDEKTSV4RRFFQ69G5FAV")


def test_a_different_live_loser_record_is_refused_and_nothing_is_written(
    mod, s3, storage
):
    scenario(mod, s3)
    _put(
        s3,
        "output/places/Loser.json",
        _place("01DRZ3NDEKTSV4RRFFQ69G5FAV", "Other", []),
    )
    ptr = FakePointers({("places", L): W})
    rpt = run(mod, storage, apply=True, pointers=ptr)
    assert not rpt["ok"] and [s["step"] for s in rpt["steps"]] == ["loser"]
    assert not ptr.deleted
    assert _get(s3, EVENT_KEY) == _event(W)


def test_rerun_after_success_is_safe(mod, s3, storage):
    scenario(mod, s3)
    ptr = FakePointers({("places", L): W})
    assert run(mod, storage, apply=True, pointers=ptr)["ok"]
    # the record is marked undone, so a later lookup refuses it as stale
    with pytest.raises(mod.UndoRefused, match="already undone"):
        run(mod, storage, apply=True, pointers=ptr)


def test_pointer_to_another_survivor_is_a_failed_step(mod, s3, storage):
    scenario(mod, s3)
    other = "01ERZ3NDEKTSV4RRFFQ69G5FAV"
    ptr = FakePointers({("places", L): other})
    rpt = run(mod, storage, apply=True, pointers=ptr)
    step = {s["step"]: s for s in rpt["steps"]}["pointer"]
    assert not rpt["ok"] and step["status"] == "failed" and not ptr.deleted


def test_event_the_winner_still_mentions_is_left_and_listed(mod, s3, storage):
    pre, loser, merged = scenario(mod, s3)
    pre["event_mentions"].append(
        _m(EV, "winner's own", sub="01MRZ3NDEKTSV4RRFFQ69G5FAV")
    )
    keys = mod.backup_keys("places", "Loser.json", "Winner.json")
    _put(s3, keys["winner_pre"], pre)
    rpt = run(mod, storage, apply=True)
    ev = {s["step"]: s for s in rpt["steps"]}["events"]
    assert ev["ambiguous_events"] == [EV] and ev["files"] == 0
    assert _get(s3, EVENT_KEY) == _event(W)


def test_exclusion_not_read_back_is_a_failed_step(mod, s3, storage):
    scenario(mod, s3)
    rpt = run(mod, storage, apply=True, exclude=FakeExclusions(ok=False))
    assert not rpt["ok"]
    assert {s["step"]: s for s in rpt["steps"]}["exclusion"]["status"] == "failed"


def test_safety_refusal_stops_before_any_write(mod, s3, storage):
    scenario(mod, s3)

    def busy():
        raise SystemExit("refused: a pipeline task is running")

    with pytest.raises(SystemExit, match="running"):
        run(mod, storage, apply=True, safety=busy)
    assert not _exists(s3, "output/places/Loser.json")


def test_unknown_entity_and_bad_names_are_refused(mod, storage):
    with pytest.raises(mod.UndoRefused):
        mod.undo(storage, "weather", loser_file="a.json")
    with pytest.raises(mod.UndoRefused, match="plain file name"):
        mod.undo(storage, "places", loser_file="../x.json")

"""D27 (owner 2026-11-25): one writer at a time per shared record, and another task's change to it
is merged (three ways, against the copy this task started from), never overwritten. Run against
moto (S3 + DynamoDB)."""

import json
import os
import threading

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("S3_BUCKET", "test-bucket")

from src.utils import record_lock as rl  # noqa: E402
from src.utils import shared_record_upload as sru  # noqa: E402
from src.utils.record_merge import merge_records  # noqa: E402

BUCKET = "test-bucket"
KEY = "output/people/Smith_01ARZ3NDEKTSV4RRFFQ69G5FAV.json"
PID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


@pytest.fixture
def aws(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv(rl.WAIT_ENV, raising=False)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="dev-wwii-api-cache",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield s3, table


def _mention(book, quote, **extra):
    return {
        "EventID": f"E-{book}",
        "Sub-eventID": f"S-{book}-{quote}",
        "original_text": quote,
        "book": book,
        **extra,
    }


def _person(*mentions, **extra):
    return {
        "PersonID": PID,
        "name": "Smith",
        "event_mentions": list(mentions),
        "aliases": [],
        **extra,
    }


class Task:
    """One phase task: it downloads the stored record (copy + base + ETag), edits its copy, and
    uploads."""

    def __init__(self, tmp_path, name, s3):
        self.s3, self.etags = s3, {}
        self.base_root = tmp_path / name / ".bases"
        self.file = tmp_path / name / "Smith.json"
        self.file.parent.mkdir(parents=True)

    def download(self):
        raw = self.s3.get_object(Bucket=BUCKET, Key=KEY)["Body"].read()
        self.file.write_bytes(raw)
        self.etags[KEY] = self.s3.head_object(Bucket=BUCKET, Key=KEY)["ETag"]
        sru.snapshot_base(self.base_root, KEY, raw)
        return self

    def edit(self, fn):
        rec = json.loads(self.file.read_text())
        fn(rec)
        self.file.write_text(json.dumps(rec))
        return self

    def new(self, record):
        self.file.write_text(json.dumps(record))
        return self

    def upload(self, table):
        return sru.upload_record(
            self.s3, BUCKET, table, self.file, KEY, self.etags, self.base_root
        )


def _put(s3, record):
    s3.put_object(Bucket=BUCKET, Key=KEY, Body=json.dumps(record).encode())


def _stored(s3):
    return json.loads(s3.get_object(Bucket=BUCKET, Key=KEY)["Body"].read())


def _held(s3):
    resp = s3.list_objects_v2(Bucket=BUCKET, Prefix=sru.QUARANTINE_PREFIX)
    return [o["Key"] for o in resp.get("Contents", [])]


# --- the merge rules ------------------------------------------------------------------------


def _merge(base, stored, ours):
    return merge_records(base, stored, ours)


def test_both_tasks_mentions_are_kept():
    a, b = _mention("A", "one"), _mention("B", "two")
    merged, conflicts = _merge(_person(), _person(a), _person(b))
    assert merged["event_mentions"] == [a, b] and conflicts == []


def test_a_stale_copy_never_reverts_the_other_tasks_change():
    base = _person(rank="Colonel", biography="", flag=False)
    stored = _person(
        rank="General", biography="bio", flag=True
    )  # the other task changed three
    ours = _person(
        rank="Colonel", biography="", flag=False, nationality="US"
    )  # we changed one
    merged, conflicts = _merge(base, stored, ours)
    assert (merged["rank"], merged["biography"], merged["flag"]) == (
        "General",
        "bio",
        True,
    )
    assert merged["nationality"] == "US" and conflicts == []


def test_a_field_both_changed_differently_is_ours_and_reported():
    merged, conflicts = _merge(
        _person(rank="Major"), _person(rank="General"), _person(rank="Colonel")
    )
    assert merged["rank"] == "Colonel" and conflicts == ["/rank"]


def test_a_mention_we_enriched_and_the_other_task_enriched_differently_keep_both_fields():
    m = _mention("A", "one")
    merged, _ = _merge(
        _person(m),
        _person({**m, "place": "Omaha"}),
        _person({**m, "date": "1944-06-06"}),
    )
    assert merged["event_mentions"] == [{**m, "place": "Omaha", "date": "1944-06-06"}]


def test_a_removal_holds_unless_the_other_task_changed_it():
    base = _person(
        aliases=["Smitty", "J. Smith"], rank="Colonel", images=[{"ImageID": "I1"}]
    )
    # we removed an alias, the rank and the image; nobody else touched them
    ours = _person(aliases=["Smitty"])
    ours.pop("rank", None)
    merged, _ = _merge(base, base, ours)
    assert merged["aliases"] == ["Smitty"] and "rank" not in merged
    assert "images" not in merged
    # the other task changed the rank and the image, so those stay
    stored = _person(
        aliases=["Smitty", "J. Smith"],
        rank="General",
        images=[{"ImageID": "I1", "url": "u"}],
    )
    merged, _ = _merge(base, stored, ours)
    assert merged["rank"] == "General" and merged["images"] == [
        {"ImageID": "I1", "url": "u"}
    ]
    assert merged["aliases"] == ["Smitty"]


def test_lists_of_strings_merge_as_sets_and_objects_by_id():
    base = _person(aliases=["a"], images=[{"ImageID": "I1"}])
    stored = _person(aliases=["a", "b"], images=[{"ImageID": "I1"}, {"ImageID": "I2"}])
    ours = _person(
        aliases=["a", "c"],
        images=[{"ImageID": "I1", "caption": "x"}, {"ImageID": "I3"}],
    )
    merged, _ = _merge(base, stored, ours)
    assert merged["aliases"] == ["a", "b", "c"]
    assert merged["images"] == [
        {"ImageID": "I1", "caption": "x"},
        {"ImageID": "I2"},
        {"ImageID": "I3"},
    ]


def test_a_coordinate_pair_both_changed_is_not_unioned():
    merged, conflicts = _merge({"c": [1.0, 2.0]}, {"c": [3.0, 4.0]}, {"c": [5.0, 6.0]})
    assert merged["c"] == [5.0, 6.0] and conflicts == ["/c"]


def test_items_that_share_an_event_id_are_not_one_item():
    refs = [{"EventID": "E1", "text": "a"}, {"EventID": "E1", "text": "b"}]
    merged, _ = _merge({"r": []}, {"r": []}, {"r": refs})
    assert merged["r"] == refs


def test_last_updated_is_the_later_and_an_index_merges_by_key():
    merged, _ = _merge(
        {"_last_updated": "2026-10-01"},
        {"_last_updated": "2026-11-02"},
        {"_last_updated": "2026-11-01"},
    )
    assert merged["_last_updated"] == "2026-11-02"
    index, _ = _merge(
        {"A": "a.json"}, {"A": "a.json", "B": "b.json"}, {"A": "a.json", "C": "c.json"}
    )
    assert index == {"A": "a.json", "B": "b.json", "C": "c.json"}


def test_no_base_keeps_what_is_filled_in_and_inputs_do_not_change():
    stored, ours = _person(biography="stored"), _person(biography="", rank="Colonel")
    before = json.dumps([stored, ours], sort_keys=True)
    merged, _ = _merge(None, stored, ours)
    assert merged["biography"] == "stored" and merged["rank"] == "Colonel"
    assert json.dumps([stored, ours], sort_keys=True) == before


# --- which keys are shared records ----------------------------------------------------------


@pytest.mark.parametrize(
    "key,shared",
    [
        (KEY, True),
        ("output/people/index.json", True),
        ("output/bibliography/bib_abc.json", True),
        ("output/places/x.json", True),
        # maps and supplemental too (TODO gap 28: concurrent book tasks append to them)
        ("output/maps/x.json", True),
        ("output/supplemental/book.json", True),
        ("output/maps/files/x.png", False),  # a map image is a plain upload
        ("output/people/sub/x.json", False),
        ("output/people/x.json.lock", False),
        ("output/people/.x.json", False),
        ("output/weather/x.json", False),
        ("artifacts/people/x.json", False),
    ],
)
def test_which_keys_are_shared_records(key, shared):
    assert sru.is_shared_record(key) is shared


# --- two tasks, one record ------------------------------------------------------------------


def test_two_tasks_that_share_a_person_keep_both_books_mentions_and_fields(
    aws, tmp_path
):
    s3, table = aws
    _put(s3, _person(rank="Colonel"))
    a = Task(tmp_path, "a", s3).download()
    b = Task(tmp_path, "b", s3).download()
    a.edit(
        lambda r: r["event_mentions"].append(_mention("A", "one"))
        or r.update(rank="General")
    )
    b.edit(
        lambda r: r["event_mentions"].append(_mention("B", "two"))
        or r.update(nationality="US")
    )
    assert a.upload(table) == "uploaded"
    assert b.upload(table) == "merged"  # B started from the copy A then changed
    stored = _stored(s3)
    assert sorted(m["book"] for m in stored["event_mentions"]) == ["A", "B"]
    assert stored["rank"] == "General" and stored["nationality"] == "US"
    assert KEY not in b.etags  # B's next upload merges again


def test_a_second_upload_after_a_merge_keeps_the_other_tasks_changes(aws, tmp_path):
    s3, table = aws
    _put(s3, _person())
    a = Task(tmp_path, "a", s3).download()
    b = Task(tmp_path, "b", s3).download()
    a.edit(lambda r: r["event_mentions"].append(_mention("A", "one")))
    a.upload(table)
    b.edit(lambda r: r["event_mentions"].append(_mention("B", "two")))
    b.upload(table)  # merged: B's file still lacks A's mention
    b.edit(lambda r: r["event_mentions"].append(_mention("B", "three")))
    b.upload(table)  # must not drop A's mention (B's file never had it)
    books = sorted(
        m["book"] + m["original_text"] for m in _stored(s3)["event_mentions"]
    )
    assert books == ["Aone", "Bthree", "Btwo"]


def test_a_second_upload_by_the_same_task_is_a_plain_upload_while_nobody_else_wrote(
    aws, tmp_path
):
    s3, table = aws
    _put(s3, _person())
    a = Task(tmp_path, "a", s3).download()
    a.edit(lambda r: r["event_mentions"].append(_mention("A", "one")))
    assert a.upload(table) == "uploaded"
    a.edit(lambda r: r["event_mentions"].append(_mention("A", "two")))
    assert a.upload(table) == "uploaded"
    assert len(_stored(s3)["event_mentions"]) == 2


def test_a_record_both_tasks_create_is_merged_not_replaced(aws, tmp_path):
    s3, table = aws
    a = Task(tmp_path, "a", s3).new(_person(_mention("A", "one")))
    b = Task(tmp_path, "b", s3).new(_person(_mention("B", "two")))
    assert a.upload(table) == "uploaded"
    assert b.upload(table) == "merged"
    assert len(_stored(s3)["event_mentions"]) == 2


def test_nothing_to_add_stores_nothing(aws, tmp_path):
    s3, table = aws
    _put(s3, _person(_mention("A", "one")))
    etag = s3.head_object(Bucket=BUCKET, Key=KEY)["ETag"]
    b = Task(tmp_path, "b", s3).new(_person(_mention("A", "one")))
    assert b.upload(table) == "unchanged"
    assert s3.head_object(Bucket=BUCKET, Key=KEY)["ETag"] == etag


def test_a_writer_that_ignores_the_lock_is_caught_by_the_conditional_write(
    aws, tmp_path, monkeypatch
):
    s3, table = aws
    _put(s3, _person())
    a = Task(tmp_path, "a", s3).download()
    a.edit(lambda r: r["event_mentions"].append(_mention("A", "one")))
    real, intruded = sru._put, []

    def intruder(s3_, bucket, key, body, stored_etag):
        if (
            not intruded
        ):  # another writer (no lock) stores between our HEAD and our write
            intruded.append(1)
            _put(s3, _person(_mention("X", "late")))
        return real(s3_, bucket, key, body, stored_etag)

    monkeypatch.setattr(sru, "_put", intruder)
    assert a.upload(table) == "merged"  # the 412 made it merge instead of overwrite
    assert sorted(m["book"] for m in _stored(s3)["event_mentions"]) == ["A", "X"]


def test_a_record_that_keeps_changing_is_alerted_and_raises(
    aws, tmp_path, monkeypatch, caplog
):
    s3, table = aws
    _put(s3, _person())
    a = Task(tmp_path, "a", s3).download()
    a.edit(lambda r: r.update(rank="Colonel"))
    monkeypatch.setattr(sru, "_put", lambda *args: None)
    with pytest.raises(sru.RecordConflict):
        a.upload(table)
    assert "record_lock.conflict_retries status=error" in caplog.text
    assert table.scan()["Items"] == []  # the lock is released


def test_simultaneous_uploads_lose_nothing(aws, tmp_path):
    """Many tasks upload at once: the lock makes it one at a time and every mention stays."""
    s3, table = aws
    _put(s3, _person())
    tasks = [Task(tmp_path, f"t{i}", s3).download() for i in range(6)]
    for i, t in enumerate(tasks):
        t.edit(lambda r, i=i: r["event_mentions"].append(_mention(f"B{i}", f"q{i}")))
    errors = []

    def run(t):
        try:
            t.upload(table)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(t,)) for t in tasks]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert sorted(m["book"] for m in _stored(s3)["event_mentions"]) == [
        f"B{i}" for i in range(6)
    ]
    assert table.scan()["Items"] == []  # every lock released


def test_a_stored_record_that_is_not_an_object_is_kept_and_the_local_copy_held(
    aws, tmp_path, caplog
):
    s3, table = aws
    s3.put_object(Bucket=BUCKET, Key=KEY, Body=b"[1]")
    a = Task(tmp_path, "a", s3).new(_person())
    assert a.upload(table) == "quarantined"
    assert "record_lock.not_mergeable status=error" in caplog.text
    assert s3.get_object(Bucket=BUCKET, Key=KEY)["Body"].read() == b"[1]"
    assert len(_held(s3)) == 1


def test_two_different_entities_on_one_file_name_are_alerted_and_not_fused(
    aws, tmp_path, caplog
):
    s3, table = aws
    _put(s3, _person(_mention("A", "one")))
    other = _person(_mention("B", "two"))
    other["PersonID"] = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
    b = Task(tmp_path, "b", s3).new(other)
    assert b.upload(table) == "quarantined"
    assert "record_lock.key_collision status=error" in caplog.text
    assert _stored(s3)["PersonID"] == PID  # the stored record is kept
    held = _held(s3)
    assert len(held) == 1 and held[0].startswith(sru.QUARANTINE_PREFIX + KEY)
    kept = json.loads(s3.get_object(Bucket=BUCKET, Key=held[0])["Body"].read())
    assert kept["PersonID"].endswith("FAW")
    assert (
        b.upload(table) == "quarantined" and len(_held(s3)) == 1
    )  # same copy, one object


# --- the lock -------------------------------------------------------------------------------


def test_a_held_lock_blocks_then_times_out_with_an_alert(aws, caplog):
    _s3, table = aws
    clock = {"t": 1000.0}
    with rl.record_lock(table, KEY, clock=lambda: clock["t"]):
        with pytest.raises(rl.RecordLockTimeout):
            with rl.record_lock(
                table,
                KEY,
                wait_s=2,
                clock=lambda: clock["t"],
                sleep=lambda s: clock.update(t=clock["t"] + 1),
            ):
                pass
    assert "record_lock.timeout status=error" in caplog.text
    assert "expires by itself after" in caplog.text
    with rl.record_lock(table, KEY):  # released: free again
        pass


def test_the_emergency_sync_waits_only_a_few_seconds(aws, monkeypatch):
    _s3, table = aws
    monkeypatch.setenv(rl.WAIT_ENV, "2")
    clock = {"t": 1000.0}
    with rl.record_lock(table, KEY, clock=lambda: clock["t"]):
        with pytest.raises(rl.RecordLockTimeout):
            with rl.record_lock(
                table,
                KEY,
                clock=lambda: clock["t"],
                sleep=lambda s: clock.update(t=clock["t"] + 1),
            ):
                pass
    assert clock["t"] < 1010


def test_an_expired_or_forged_far_future_lock_is_taken_over(aws):
    _s3, table = aws
    row = f"reclock#{KEY}"
    table.put_item(Item={"cache_key": row, "owner": "dead", "expires_at": 1})
    with rl.record_lock(table, KEY):
        assert table.get_item(Key={"cache_key": row})["Item"]["owner"] != "dead"
    table.put_item(
        Item={"cache_key": row, "owner": "forged", "expires_at": 9_999_999_999}
    )
    with rl.record_lock(table, KEY):
        assert table.get_item(Key={"cache_key": row})["Item"]["owner"] != "forged"


def test_the_lock_is_released_when_the_body_raises(aws):
    _s3, table = aws
    with pytest.raises(ValueError):
        with rl.record_lock(table, KEY):
            raise ValueError("x")
    assert table.scan()["Items"] == []


def test_a_table_error_other_than_a_held_lock_propagates():
    class Broken:
        def put_item(self, **k):
            raise RuntimeError("ddb down")

    with pytest.raises(RuntimeError):
        with rl.record_lock(Broken(), KEY):
            pass


# --- the wrapper's routing ------------------------------------------------------------------


@pytest.fixture
def ee(aws, tmp_path, monkeypatch):
    import ecs_entrypoint as mod

    _s3, table = aws
    monkeypatch.setenv("CACHE_TABLE", "dev-wwii-api-cache")
    monkeypatch.setattr(mod, "BUCKET", BUCKET)
    monkeypatch.setattr(mod, "WORKDIR", tmp_path / "work")
    monkeypatch.setattr(mod, "_cache_table", lambda: table)
    monkeypatch.setattr(mod, "_synced_etag", {})
    monkeypatch.setattr(mod, "_downloaded_keys", {})
    return mod


def test_the_wrapper_routes_shared_records_skips_unchanged_downloads_and_plain_uploads_the_rest(
    aws, ee, tmp_path
):
    s3, _table = aws
    f = tmp_path / "Smith.json"
    f.write_text(json.dumps(_person(_mention("A", "one"))))
    assert ee._upload_file(s3, f, KEY, KEY) is True
    assert len(_stored(s3)["event_mentions"]) == 1 and KEY in ee._synced_etag
    ee._downloaded_keys[KEY] = f.stat().st_mtime  # downloaded and not changed since
    s3.put_object(Bucket=BUCKET, Key=KEY, Body=b"{}")
    assert ee._upload_file(s3, f, KEY, KEY) is False
    assert _stored(s3) == {}
    other = "output/weather/w.json"
    assert ee._upload_file(s3, f, other, other) is True
    assert s3.get_object(Bucket=BUCKET, Key=other)["Body"].read()


def test_a_download_keeps_the_base_copy_of_a_shared_record_only(aws, ee, tmp_path):
    f = tmp_path / "Smith.json"
    f.write_text(json.dumps(_person()))
    ee._note_download(KEY, f, '"etag"')
    assert json.loads((ee._base_root() / KEY).read_text())["PersonID"] == PID
    assert ee._synced_etag[KEY] == '"etag"'
    ee._note_download("output/weather/w.json", f)
    assert not (ee._base_root() / "output/weather/w.json").exists()


def _two_dirs(ee, held):
    for d in ("people", "places"):
        p = ee.WORKDIR / "output" / d
        p.mkdir(parents=True)
        (p / "x.json").write_text(json.dumps({"PlaceID": PID, "PersonID": PID}))
    return held


def test_a_lock_timeout_does_not_stop_the_other_records_or_directories(
    aws, ee, monkeypatch
):
    s3, _table = aws
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    _two_dirs(ee, None)
    for n in ("a", "y", "z"):
        (ee.WORKDIR / f"output/people/{n}.json").write_text("{}")
    real = ee._upload_file

    def flaky(s3_, f, key, dest):
        if key.endswith("people/x.json"):
            raise rl.RecordLockTimeout(key)
        return real(s3_, f, key, dest)

    monkeypatch.setattr(ee, "_upload_file", flaky)
    with pytest.raises(rl.RecordLockTimeout):
        ee.s3_sync_up(ee.WORKDIR / "output/people", "output/people")
    # the record after the contended one still went
    assert (
        s3.get_object(Bucket=BUCKET, Key="output/people/y.json")["Body"].read() == b"{}"
    )


def test_the_background_sync_retries_a_contended_record_without_an_s3_outage(
    aws, ee, monkeypatch
):
    s3, _table = aws
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    _two_dirs(ee, None)
    outages = []
    from src.utils import service_outage

    monkeypatch.setattr(service_outage, "failed", lambda *a: outages.append(a))
    monkeypatch.setattr(
        ee, "_upload_file", lambda *a: (_ for _ in ()).throw(rl.RecordLockTimeout("k"))
    )
    sync = ee.BackgroundSync()
    os.utime(ee.WORKDIR / "output/people/x.json", (1, 1))  # old enough to be uploaded
    uploaded, failed = sync._sync_changed(ee.WORKDIR / "output/people", "output/people")
    assert (uploaded, failed) == (0, 0) and outages == []
    assert "output/people/x.json" not in sync._uploaded_mtimes  # tried again next pass


# --- round 2 --------------------------------------------------------------------------------


def test_an_edit_made_while_the_upload_runs_is_not_lost_at_the_next_merge(
    aws, tmp_path, monkeypatch
):
    """The phase edits its file while the background sync is uploading: the base is the bytes that
    went up, not a re-read, so the edit is still ours (not "removed by the other task").
    """
    s3, table = aws
    _put(s3, _person())
    a = Task(tmp_path, "a", s3).download()
    a.edit(lambda r: r["event_mentions"].append(_mention("A", "one")))
    real = sru._put

    def edit_during(*args):
        a.edit(lambda r: r["event_mentions"].append(_mention("A", "late")))
        return real(*args)

    monkeypatch.setattr(sru, "_put", edit_during)
    assert a.upload(table) == "uploaded"
    monkeypatch.setattr(sru, "_put", real)
    other = Task(tmp_path, "b", s3).download()  # another task writes in between
    other.edit(lambda r: r.update(rank="General"))
    other.upload(table)
    assert (
        a.upload(table) == "merged"
    )  # a's "late" edit was never uploaded: it is a change of a's
    stored = _stored(s3)
    assert sorted(m["original_text"] for m in stored["event_mentions"]) == [
        "late",
        "one",
    ]
    assert stored["rank"] == "General"


def test_a_file_that_did_not_change_since_its_last_upload_is_not_uploaded_again(
    aws, tmp_path
):
    s3, table = aws
    _put(s3, _person())
    a = Task(tmp_path, "a", s3).download()
    a.edit(lambda r: r.update(rank="Colonel"))
    assert a.upload(table) == "uploaded"
    version = s3.head_object(Bucket=BUCKET, Key=KEY)["ETag"]
    assert a.upload(table) == "unchanged"
    assert s3.head_object(Bucket=BUCKET, Key=KEY)["ETag"] == version


def test_a_record_removed_between_the_read_and_the_write_is_created_again(
    aws, tmp_path, monkeypatch
):
    s3, table = aws
    _put(s3, _person())
    a = Task(tmp_path, "a", s3).download()
    a.edit(lambda r: r.update(rank="Colonel"))
    s3.delete_object(Bucket=BUCKET, Key=KEY)  # gone since the download
    assert a.upload(table) == "uploaded"
    assert _stored(s3)["rank"] == "Colonel"


def test_a_put_that_finds_the_key_gone_is_retried_not_raised():
    class Gone:
        def put_object(self, **k):
            err = Exception("gone")
            err.response = {"Error": {"Code": "NoSuchKey"}}
            raise err

    assert sru._put(Gone(), "b", KEY, b"{}", '"etag"') is None


def test_items_with_the_same_event_id_in_two_copies_are_not_one_item():
    stored = {"r": [{"EventID": "E1", "text": "a"}]}
    ours = {"r": [{"EventID": "E1", "text": "b"}]}
    merged, _ = merge_records({"r": []}, stored, ours)
    assert merged["r"] == [
        {"EventID": "E1", "text": "a"},
        {"EventID": "E1", "text": "b"},
    ]


def test_a_list_of_items_that_cannot_be_told_apart_keeps_every_one():
    dup = {"note": "x"}
    merged, _ = merge_records(
        {"n": [dup, dup]},
        {"n": [dup, dup, {"note": "y"}]},
        {"n": [dup, dup, {"note": "z"}]},
    )
    assert {"note": "y"} in merged["n"] and {"note": "z"} in merged["n"]


def test_a_large_string_list_merges_quickly():
    base = {"a": [str(i) for i in range(20000)]}
    stored = {"a": base["a"] + ["s"]}
    ours = {"a": base["a"] + ["o"]}
    merged, _ = merge_records(base, stored, ours)
    assert merged["a"][-2:] == ["s", "o"]


def test_two_records_too_big_to_merge_are_alerted_and_held(
    aws, tmp_path, monkeypatch, caplog
):
    s3, table = aws
    _put(s3, _person(_mention("A", "one")))
    monkeypatch.setattr(sru, "MAX_MERGE_BYTES", 10)
    b = Task(tmp_path, "b", s3).new(_person(_mention("B", "two")))
    assert b.upload(table) == "quarantined"
    assert "record_lock.not_mergeable status=error" in caplog.text
    assert len(_stored(s3)["event_mentions"]) == 1 and len(_held(s3)) == 1


def test_an_unlocked_upload_is_alerted_once(aws, ee, tmp_path, monkeypatch, caplog):
    s3, _table = aws
    monkeypatch.delenv("CACHE_TABLE")
    monkeypatch.setattr(ee, "_unlocked_alerted", [])
    f = tmp_path / "Smith.json"
    f.write_text(json.dumps(_person()))
    ee._upload_file(s3, f, KEY, KEY)
    ee._upload_file(s3, f, KEY, KEY)
    assert caplog.text.count("record_lock.no_table status=error") == 1


def test_a_lock_without_an_expiry_is_taken_over_and_a_bad_wait_setting_is_ignored(
    aws, monkeypatch
):
    _s3, table = aws
    table.put_item(Item={"cache_key": f"reclock#{KEY}", "owner": "odd"})
    monkeypatch.setenv(rl.WAIT_ENV, "soon")
    with rl.record_lock(table, KEY):
        assert (
            table.get_item(Key={"cache_key": f"reclock#{KEY}"})["Item"]["owner"]
            != "odd"
        )


# --- list records (owner 2026-12-10: bibliography/review_queue.json was held, never merged) ---


def test_rows_both_tasks_added_are_kept_in_order():
    base = [{"q": 1}]
    assert sru.merge_rows(base, [{"q": 1}, {"q": 2}], [{"q": 1}, {"q": 3}]) == [
        {"q": 1},
        {"q": 2},
        {"q": 3},
    ]


def test_a_row_this_task_removed_goes_and_one_another_task_removed_stays_gone():
    base = [{"q": 1}, {"q": 2}]
    stored = [{"q": 1}]  # another task disposed of q2
    ours = [{"q": 2}, {"q": 3}]  # this task disposed of q1 and added q3
    assert sru.merge_rows(base, stored, ours) == [{"q": 3}]


def test_with_no_base_the_rows_are_unioned_and_none_repeated():
    assert sru.merge_rows(None, [{"q": 1}], [{"q": 1}, {"q": 2}, {"q": 2}]) == [
        {"q": 1},
        {"q": 2},
    ]


def test_a_list_record_two_tasks_appended_to_is_merged_not_held(aws, tmp_path, caplog):
    s3, table = aws
    key = "output/bibliography/review_queue.json"
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps([{"q": 1}]).encode())
    tasks = []
    for name, row in (("a", {"q": 2}), ("b", {"q": 3})):
        f = tmp_path / name / "review_queue.json"
        f.parent.mkdir(parents=True)
        raw = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        sru.snapshot_base(tmp_path / name / ".bases", key, raw)
        etags = {key: s3.head_object(Bucket=BUCKET, Key=key)["ETag"]}
        f.write_text(json.dumps(json.loads(raw) + [row]))
        tasks.append((f, etags, tmp_path / name / ".bases"))
    results = [
        sru.upload_record(s3, BUCKET, table, f, key, etags, base)
        for f, etags, base in tasks
    ]
    assert results == ["uploaded", "merged"]
    stored = json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    assert stored == [{"q": 1}, {"q": 2}, {"q": 3}]
    assert _held(s3) == [] and "not_mergeable" not in caplog.text
    assert "record_lock.rows_merged status=ok" in caplog.text


def _list_upload(s3, table, tmp_path, key, stored, ours, base=True):
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(stored).encode())
    f = tmp_path / "t" / key.rsplit("/", 1)[1]
    f.parent.mkdir(parents=True, exist_ok=True)
    bases = tmp_path / "t" / ".bases"
    if base:
        sru.snapshot_base(bases, key, json.dumps(stored).encode())
    f.write_text(json.dumps(ours) if not isinstance(ours, str) else ours)
    # no ETag: as if another task wrote the stored copy since this one downloaded it
    return sru.upload_record(s3, BUCKET, table, f, key, {}, bases)


def test_a_list_this_task_did_not_change_stores_nothing(aws, tmp_path):
    s3, table = aws
    key = "output/bibliography/review_queue.json"
    assert _list_upload(s3, table, tmp_path, key, [{"q": 1}], [{"q": 1}]) == "unchanged"


def test_a_list_against_an_object_is_still_held(aws, tmp_path, caplog):
    s3, table = aws
    key = "output/bibliography/review_queue.json"
    assert _list_upload(s3, table, tmp_path, key, {"q": 1}, [{"q": 2}]) == "quarantined"
    assert "record_lock.not_mergeable status=error" in caplog.text


def test_a_row_too_deep_to_compare_is_held_not_raised(
    aws, tmp_path, monkeypatch, caplog
):
    s3, table = aws
    key = "output/bibliography/review_queue.json"

    def too_deep(*a, **k):
        raise RecursionError("too deep")

    monkeypatch.setattr(sru, "merge_rows", too_deep)
    assert (
        _list_upload(s3, table, tmp_path, key, [{"q": 1}], [{"q": 2}]) == "quarantined"
    )
    assert "record_lock.not_mergeable status=error" in caplog.text


def test_a_list_merged_with_no_base_says_so(aws, tmp_path, caplog):
    s3, table = aws
    key = "output/bibliography/review_queue.json"
    out = _list_upload(s3, table, tmp_path, key, [{"q": 1}], [{"q": 2}], base=False)
    assert out == "merged" and "record_lock.rows_no_base status=warn" in caplog.text
    assert json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()) == [
        {"q": 1},
        {"q": 2},
    ]


def test_two_maps_with_different_map_ids_on_one_file_are_not_merged():
    with pytest.raises(sru.NotMergeable):
        sru._check_same_entity({"MapID": "01A"}, {"MapID": "01B"})
    sru._check_same_entity({"MapID": "01A"}, {"MapID": "01A"})
    sru._check_same_entity({"materials": []}, {"materials": []})  # supplemental: no id


def test_a_map_reference_two_tasks_appended_keeps_both():
    """The overwrite gap 28 closed: each task's appended reference survives the merge."""
    from src.utils.record_merge import merge_records

    base = {"MapID": "01A", "references": [{"ReferenceID": "r1"}]}
    stored = {
        "MapID": "01A",
        "references": [{"ReferenceID": "r1"}, {"ReferenceID": "r2"}],
    }
    ours = {
        "MapID": "01A",
        "references": [{"ReferenceID": "r1"}, {"ReferenceID": "r3"}],
    }
    merged, conflicts = merge_records(base, stored, ours)
    assert [r["ReferenceID"] for r in merged["references"]] == ["r1", "r2", "r3"]
    assert conflicts == []

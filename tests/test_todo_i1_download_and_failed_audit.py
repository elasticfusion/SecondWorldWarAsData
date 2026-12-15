"""TODO review 2026-12-15 (partly done -> done): an S3 key is never written outside the work dir
(``_download_s3_file``, items 2287 / 4402), and a FAILED Phase 3 is audited and recorded as
incomplete (``_audit_failed_phase3``, item 3408)."""

import os

os.environ.setdefault("S3_BUCKET", "test-bucket")  # ecs_entrypoint reads it at import

import boto3  # noqa: E402
import pytest  # noqa: E402
from moto import mock_aws  # noqa: E402

import ecs_entrypoint as ee  # noqa: E402
from src.utils import pending_queue  # noqa: E402


class _S3:
    def __init__(self):
        self.asked = []

    def download_file(self, bucket, key, local):
        self.asked.append((key, local))
        with open(local, "w") as f:
            f.write("{}")


@pytest.mark.parametrize(
    "key",
    ["../outside.json", "output/../../etc/x.json", "/abs/x.json", "output/places/"],
)
def test_an_unsafe_or_folder_key_is_never_downloaded(
    monkeypatch, tmp_path, key, caplog
):
    monkeypatch.setattr(ee, "WORKDIR", tmp_path / "work")
    s3 = _S3()
    ee._download_s3_file(s3, key)
    assert s3.asked == []
    assert not (tmp_path / "outside.json").exists()
    if not key.endswith("/"):
        assert "s3_sync.unsafe_key_skipped" in caplog.text


def test_a_normal_key_is_downloaded_under_the_work_dir(monkeypatch, tmp_path):
    work = tmp_path / "work"
    monkeypatch.setattr(ee, "WORKDIR", work)
    s3 = _S3()
    ee._download_s3_file(s3, "output/places/p.json")
    assert s3.asked == [("output/places/p.json", str(work / "output/places/p.json"))]
    assert (work / "output/places/p.json").exists()


@pytest.fixture
def table(monkeypatch):
    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="t-cache",
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield boto3.resource("dynamodb", region_name="us-east-1").Table("t-cache")


def test_a_failed_phase3_is_audited_and_stamped_incomplete(monkeypatch, table, caplog):
    table.put_item(Item={"cache_key": pending_queue.row_key("enrich", "BookA")})
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    audited = []
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", audited.append)
    ee._audit_failed_phase3("phase3_enrich_data.py", 82)
    assert audited == ["Phase 3 (post-sync, failed rc=82)"]
    row = table.get_item(Key={"cache_key": pending_queue.row_key("enrich", "BookA")})[
        "Item"
    ]
    assert row["last_failed_rc"] == 82 and row["last_failed_at"] > 0
    assert "phase3.failed_run_recorded" in caplog.text and "stamped=True" in caplog.text


def test_other_phases_and_finished_books_are_left_alone(monkeypatch, table):
    monkeypatch.setenv("BOOK_NAME", "Gone")
    monkeypatch.setattr(ee, "_cache_table", lambda: table)
    audited = []
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", audited.append)
    ee._audit_failed_phase3("phase2_extract.py", 1)
    assert audited == []
    ee._audit_failed_phase3(
        "phase3_enrich_data.py", 1
    )  # no queue row: nothing to stamp
    assert pending_queue.record_failed_run(table, "Gone", 1) is False


def test_a_failed_stamp_is_said_and_never_raises(monkeypatch, caplog):
    monkeypatch.setenv("BOOK_NAME", "BookA")
    monkeypatch.setattr(ee, "_post_sync_referential_enforce", lambda label: None)

    def broken():
        raise RuntimeError("dynamo down")

    monkeypatch.setattr(ee, "_cache_table", broken)
    ee._audit_failed_phase3("phase3_enrich_data.py", 82)
    assert "phase3.failed_run_not_recorded" in caplog.text


def test_the_failure_path_runs_the_phase3_audit():
    src = (ee.Path(ee.__file__)).read_text()
    i = src.index("def _fail_run(")
    body = src[i : src.index("\ndef ", i + 10)]
    assert "_audit_failed_phase3(phase_script, returncode)" in body


def test_a_required_file_skipped_as_unsafe_is_an_error(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(ee, "WORKDIR", tmp_path / "work")
    ee._download_s3_file(_S3(), "output/../../x.json")  # required (from a listing)
    assert "download.unsafe_required_key" in caplog.text
    caplog.clear()
    ee._download_s3_file(_S3(), "output/../../x.json", optional=True)
    assert "download.unsafe_required_key" not in caplog.text

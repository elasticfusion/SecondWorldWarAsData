"""TODO 4284: the dead DynamoDB shortcut ``_materialize_from_dynamo`` is gone; S3 is the one path."""

import inspect
import os
from pathlib import Path

os.environ.setdefault("S3_BUCKET", "test-bucket")

import ecs_entrypoint as ep  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def test_the_function_no_longer_exists():
    assert not hasattr(ep, "_materialize_from_dynamo")


def test_no_python_source_defines_or_calls_it():
    hits = []
    for base in ("src", "lambda_handlers", "scripts"):
        for p in (ROOT / base).rglob("*.py"):
            if "_materialize_from_dynamo" in p.read_text(
                encoding="utf-8", errors="ignore"
            ):
                hits.append(str(p))
    for p in ROOT.glob("*.py"):
        if "_materialize_from_dynamo" in p.read_text(encoding="utf-8", errors="ignore"):
            hits.append(str(p))
    assert hits == []


def test_download_inputs_and_dedup_download_are_unconditional_s3(monkeypatch):
    # the config.yaml read for processing.force_reprocess existed only to skip the stub
    for fn in (ep._download_inputs, ep._download_dedup_data):
        src = inspect.getsource(fn)
        assert "force_reprocess" not in src and "dynamo" not in src.lower()

    calls = []
    monkeypatch.setattr(ep, "_download_phase3_from_s3", lambda: calls.append("p3"))
    ep._download_inputs("phase3_enrich_data.py")
    assert calls == ["p3"]  # no condition in front of the S3 download


def test_dedup_download_reads_the_entity_prefixes_from_s3(monkeypatch, tmp_path):
    from src.dedup.ref_rebase import ENTITY_SCAN_DIRS

    monkeypatch.setattr(ep, "WORKDIR", tmp_path)
    prefixes, files = [], []
    monkeypatch.setattr(ep, "_s3_client", lambda: object())
    monkeypatch.setattr(
        ep, "_download_s3_file", lambda s3, key, optional=False: files.append(key)
    )
    monkeypatch.setattr(
        ep,
        "_download_s3_prefix_skip_existing",
        lambda s3, prefix, **k: prefixes.append(prefix) or (0, 0),
    )
    ep._download_dedup_data()
    # the entity dirs dedup compares, then every directory the merge repoint scans (so "refs
    # repointed, then delete" holds), then the event files
    expected = ["people", "people_groups", "places", "equipment"]
    expected += [d for d in ENTITY_SCAN_DIRS if d not in expected]
    assert prefixes == [f"output/{d}/" for d in expected] + ["output/content/"]
    assert "output/people/index.json" in files

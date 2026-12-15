"""TODO 4372: every fixed TRACKING key a download step fetches (index.json, .processed_events.json,
not_duplicates.json, not_related.json, manifests/run_scope/<book>.json) is passed ``optional``, so a
clean-slate 404 is ``download.optional_absent`` (not ``file_missing`` status=error). A key from a
listing or a manifest (parsed / event / entity records) is NOT optional: its 404 stays loud.
"""

import os
import re

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("S3_BUCKET", "test-bucket")
import ecs_entrypoint as ee  # noqa: E402

TRACKING = re.compile(
    r"(?:^|/)(?:index\.json|\.processed_events\.json|not_duplicates\.json|not_related\.json)$"
    r"|manifests/run_scope/"
)
ENTITY_RECORD = re.compile(r"-(?:parsed|event)\.json$")


class _EmptyPaginator:
    def paginate(self, **kw):
        return iter([{}])  # a page with no Contents: nothing is listed


class _FakeS3:
    """Nothing exists: every download is a 404, every listing is empty."""

    def __init__(self):
        self.downloads = []

    def download_file(self, bucket, key, dest):
        self.downloads.append(key)
        raise ClientError(
            {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject"
        )

    def get_paginator(self, name):
        return _EmptyPaginator()


@pytest.fixture
def clean_slate(tmp_path, monkeypatch):
    monkeypatch.setattr(ee, "WORKDIR", tmp_path)
    monkeypatch.setenv("BOOK_NAME", "Utah")
    s3 = _FakeS3()
    monkeypatch.setattr(ee, "_s3_client", lambda: s3)
    errors, infos = [], []
    monkeypatch.setattr(ee, "observe_error", lambda *a, **k: errors.append((a, k)))
    monkeypatch.setattr(ee, "observe", lambda *a, **k: infos.append((a, k)) or "ok")
    passed = {}  # key -> the ``optional`` value it was requested with
    real = ee._download_s3_file

    def spy(s3_, key, *, optional=False):
        passed[key] = optional
        return real(s3_, key, optional=optional)

    monkeypatch.setattr(ee, "_download_s3_file", spy)
    return s3, errors, infos, passed


def _check(clean_slate, expected_keys):
    _, errors, infos, passed = clean_slate
    tracking = {k for k in passed if TRACKING.search(k)}
    assert expected_keys <= tracking
    for key in tracking:
        assert passed[key] in (True, "warn"), f"{key} must be optional"
    # nothing of ours was reported as a lost file
    assert [e for e in errors if e[0][:2] == ("download", "file_missing")] == []
    absent = {k["key"] for a, k in infos if a[:2] == ("download", "optional_absent")}
    assert expected_keys <= absent
    for a, k in infos:
        if a[:2] == ("download", "optional_absent"):
            assert k["status"] in ("ok", "warn")


def test_phase2_inputs_pass_optional_for_every_tracking_key(clean_slate, monkeypatch):
    monkeypatch.setattr(ee, "_download_phase2_parsed", lambda s3: 0)
    monkeypatch.setattr(ee, "_rehydrate_scored_entities", lambda: 0)
    expected = {
        f"output/{d}/index.json"
        for d in ("people", "people_groups", "places", "equipment", "dates")
    } | {
        f"output/{d}/.processed_events.json"
        for d in ("weather", "equipment", "logistics", "casualties", "supplemental")
    }
    expected.add("output/manifests/run_scope/Utah.json")
    ee._download_phase2_inputs()
    _check(clean_slate, expected)
    # the run-scope key's absence degrades a guard: a warning, the rest are countable info
    assert clean_slate[3]["output/manifests/run_scope/Utah.json"] == "warn"
    assert clean_slate[3]["output/people/index.json"] is True


def test_dedup_downloads_and_exclusion_migration_pass_optional(clean_slate):
    ee._download_dedup_data()
    ee._migrate_exclusions_to_dynamo()
    _check(
        clean_slate,
        {
            "output/people/index.json",
            "output/places/index.json",
            "output/people_groups/index.json",
            "output/equipment/index.json",
            "output/people/not_duplicates.json",
            "output/places/not_duplicates.json",
            "output/people_groups/not_related.json",
            "output/equipment/not_duplicates.json",
        },
    )


def test_a_scoped_phase3_download_passes_optional_for_every_index(
    clean_slate, monkeypatch
):
    for name in (
        "_download_pending_map_images",
        "_download_map_link_targets",
        "_download_phase3_provenance_inputs",
        "_observe_bibliography_download_coverage",
    ):
        monkeypatch.setattr(ee, name, lambda *a, **k: 0)
    monkeypatch.setattr(ee, "_wait_for_reconcile_barrier", lambda: "ok")
    monkeypatch.setattr(ee, "_get_book_entity_files", lambda s3, book: [])
    ee._download_phase3_from_s3()
    _check(clean_slate, {f"output/{d}/index.json" for d in ee._PHASE23_ENTITY_DIRS})


def test_a_listed_or_manifested_key_is_not_optional(clean_slate):
    s3, errors, _, _ = clean_slate
    ee._download_s3_file(s3, "output/content/Utah/chapter1-parsed.json")
    assert [e[0][:2] for e in errors] == [("download", "file_missing")]
    assert ENTITY_RECORD.search(errors[0][1]["key"])


def test_an_invalid_optional_value_is_refused(clean_slate):
    with pytest.raises(ValueError):
        ee._download_s3_file(clean_slate[0], "output/people/index.json", optional="yes")


def test_no_call_site_fetches_a_tracking_key_without_optional():
    """Static guard for call sites the runs above do not reach."""
    import ast
    from pathlib import Path

    src = Path(ee.__file__).read_text(encoding="utf-8")
    bad = []
    for node in ast.walk(ast.parse(src)):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", "") == "_download_s3_file"
            and len(node.args) >= 2
        ):
            text = ast.unparse(node.args[1])
            if re.search(
                r"index\.json|processed_events|not_duplicates|not_related|run_scope",
                text,
            ):
                if not any(k.arg == "optional" for k in node.keywords):
                    bad.append((node.lineno, text))
    assert bad == []

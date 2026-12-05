"""G5: scripts/reverify_award_citations.py backfills the Hall of Valor re-verification on S3 (moto)."""

import json

import boto3
import pytest
from moto import mock_aws

from scripts import phase_snapshot, reverify_award_citations as mod
from src.enrichment.award_hall_of_valor import MATCH_RULE, HallOfValorSource
from src.enrichment.award_source_pages import _page_path
from src.utils import observe
from src.utils.storage import S3Storage

BUCKET = "dev-wwii-data-pipeline"
NAME = HallOfValorSource.name
U_RIGHT = "https://valor.militarytimes.com/recipient/recipient-1/"
U_WRONG = "https://valor.militarytimes.com/recipient/recipient-2/"
U_GONE = "https://valor.militarytimes.com/recipient/recipient-3/"
P_RIGHT, P_WRONG, P_GONE, P_PLAIN, P_DONE = (
    "01ARZ3NDEKTSV4RRFFQ69G5FA%d" % i for i in range(1, 6)
)


def _html(title):
    return (
        f"<html><head><title>{title} - Hall of Valor: Silver Star</title></head></html>"
    )


def _award(url, **extra):
    a = {
        "award": "Silver Star",
        "citation_text": "for gallantry in action",
        "source_name": NAME,
        "source_url": url,
        "retrieved_date": "2026-01-01",
        "verified": True,
    }
    a.update(extra)
    return a


def _person(pid, name, awards, nested=True):
    p = {"PersonID": pid, "name": name}
    if nested:
        p["biographical_profile"] = {"military_awards": awards}
    else:
        p["military_awards"] = awards
    return p


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    for k in ("AWS_PROFILE", "CACHE_TABLE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWARD_CACHE_DIR", str(tmp_path / "hov_cache"))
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


@pytest.fixture
def web(monkeypatch):
    """Replaces the polite fetch; ``web.pages`` maps url -> html (missing -> None)."""

    class Web:
        pages: dict = {}
        calls: list = []

    w = Web()
    w.pages, w.calls = {}, []

    def polite_get(self, url, **kw):
        w.calls.append(url)
        return w.pages.get(url)

    monkeypatch.setattr(HallOfValorSource, "polite_get", polite_get)
    return w


def _put(s3, key, doc):
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(doc).encode())


def _copy(s3, url, title):
    s3.put_object(
        Bucket=BUCKET,
        Key=_page_path("us_hall_of_valor", url),
        Body=_html(title).encode(),
    )


def _seed(s3):
    _put(
        s3,
        f"output/people/{P_RIGHT}.json",
        _person(P_RIGHT, "Audie Murphy", [_award(U_RIGHT)]),
    )
    _put(
        s3,
        f"output/people/{P_WRONG}.json",
        _person(P_WRONG, "Audie Murphy", [_award(U_WRONG)], nested=False),
    )
    _put(
        s3,
        f"output/people/{P_PLAIN}.json",
        {"PersonID": P_PLAIN, "name": "Omar Bradley"},
    )
    _put(
        s3,
        f"output/people/{P_DONE}.json",
        _person(P_DONE, "Audie Murphy", [_award(U_RIGHT, match_rule=MATCH_RULE)]),
    )
    _copy(s3, U_RIGHT, "Audie Leon Murphy")
    _copy(s3, U_WRONG, "Alan Murphy")


def _versions(s3):
    out = {}
    for v in s3.list_object_versions(Bucket=BUCKET).get("Versions", []):
        out[v["Key"]] = out.get(v["Key"], 0) + 1
    return out


def _doc(s3, pid):
    return json.loads(
        s3.get_object(Bucket=BUCKET, Key=f"output/people/{pid}.json")["Body"].read()
    )


def test_dry_run_writes_nothing_and_reports(s3, storage, web):
    _seed(s3)
    before = _versions(s3)
    r = mod.reverify(storage, apply=False)
    assert _versions(s3) == before
    assert web.calls == []
    assert r["scanned"] == 4 and r["with_citations_to_check"] == 2
    assert [x["removed_url"] for x in r["removed"]] == [U_WRONG]
    assert r["removed"][0]["person_id"] == P_WRONG
    assert r["removed"][0]["name"] == "Audie Murphy"
    assert [x["person_id"] for x in r["reverified_ok"]] == [P_RIGHT]
    assert r["to_write"] == 2 and r["written"] == 0 and r["ok"] is True
    assert r["page_copies_read"] == 2 and r["polite_fetches"] == 0


def test_apply_removes_wrong_marks_right_and_writes_only_changed(s3, storage, web):
    _seed(s3)
    r = mod.reverify(storage, apply=True)
    assert r["written"] == 2 and r["ok"] is True
    wrong = _doc(s3, P_WRONG)["military_awards"][0]
    assert "citation_text" not in wrong and "source_url" not in wrong
    assert wrong["award"] == "Silver Star"
    att = wrong["sourcing_attempts"][0]
    assert att["outcome"] == "citation_removed" and att["removed_source_url"] == U_WRONG
    right = _doc(s3, P_RIGHT)["biographical_profile"]["military_awards"][0]
    assert right["match_rule"] == MATCH_RULE and right["citation_text"]
    v = _versions(s3)
    assert v[f"output/people/{P_WRONG}.json"] == 2
    assert v[f"output/people/{P_RIGHT}.json"] == 2
    assert (
        v[f"output/people/{P_PLAIN}.json"] == 1
    )  # no Hall of Valor citation: not touched
    assert v[f"output/people/{P_DONE}.json"] == 1  # already marked: not rewritten
    assert "biographical_profile" not in _doc(s3, P_PLAIN)
    # second run has nothing left to do and writes nothing
    r2 = mod.reverify(storage, apply=True)
    assert r2["with_citations_to_check"] == 0 and r2["written"] == 0
    assert _versions(s3) == v


def test_polite_fetch_only_without_a_copy(s3, storage, web):
    _put(
        s3,
        f"output/people/{P_GONE}.json",
        _person(P_GONE, "Audie Murphy", [_award(U_GONE)]),
    )
    web.pages[U_GONE] = _html("Audie Murphy")
    r = mod.reverify(storage, apply=True)
    assert web.calls == [U_GONE]
    assert r["polite_fetches"] == 1 and r["page_copies_read"] == 0
    assert (
        _doc(s3, P_GONE)["biographical_profile"]["military_awards"][0]["match_rule"]
        == MATCH_RULE
    )


def test_unverifiable_is_reported_marked_once_and_fails_the_run(s3, storage, web):
    _put(
        s3,
        f"output/people/{P_GONE}.json",
        _person(P_GONE, "Audie Murphy", [_award(U_GONE)]),
    )  # no copy, the fetch fails
    r = mod.reverify(storage, apply=True)
    assert r["ok"] is False and r["written"] == 1
    assert r["unverifiable"][0]["reason"] == "page_unavailable"
    assert r["unverifiable"][0]["url"] == U_GONE
    award = _doc(s3, P_GONE)["biographical_profile"]["military_awards"][0]
    assert award["verified"] is False and award["citation_text"]  # kept, not dropped
    assert len(award["sourcing_attempts"]) == 1
    calls = len(web.calls)
    r2 = mod.reverify(storage, apply=True)  # flagged within the window: not re-fetched
    assert r2["written"] == 0 and r2["unchanged"] == 1
    assert r2["ok"] is True and r2["unverifiable"] == []
    assert r2["already_flagged"][0]["reason"] == "page_unavailable"
    assert len(web.calls) == calls
    assert _versions(s3)[f"output/people/{P_GONE}.json"] == 2


def test_unreadable_person_fails_the_run(s3, storage, web):
    s3.put_object(
        Bucket=BUCKET,
        Key=f"output/people/{P_GONE}.json",
        Body=b'{"x": "valor.militarytimes.com" ',
    )
    r = mod.reverify(storage, apply=False)
    assert r["ok"] is False
    assert r["unreadable"] == [
        {"key": f"output/people/{P_GONE}.json", "reason": "invalid_json"}
    ]


def test_source_disabled_is_left_undone(s3, storage, web):
    _seed(s3)
    r = mod.reverify(storage, apply=True, sources=[])
    assert r["ok"] is False and len(r["no_source"]) == 2 and r["written"] == 0


def test_dry_run_page_store_is_read_only(s3, storage):
    ro = mod.ReadOnlyStorage(storage)
    ro.write_bytes("award_sources/x/y.html", b"<html>")
    assert not storage.exists("award_sources/x/y.html")


def _main(monkeypatch, tmp_path, *extra, busy=()):
    monkeypatch.setenv("S3_BUCKET", BUCKET)
    monkeypatch.setattr(phase_snapshot, "pipeline_tasks", lambda *a, **k: list(busy))
    report = tmp_path / "report.json"
    code = mod.main(["--env", "dev", "--report", str(report), *extra])
    return code, json.loads(report.read_text())


def test_main_dry_run_then_apply(s3, web, monkeypatch, tmp_path):
    _seed(s3)
    before = _versions(s3)
    code, rep = _main(monkeypatch, tmp_path)
    assert code == 0 and rep["applied"] is False and _versions(s3) == before
    code, rep = _main(monkeypatch, tmp_path, "--apply")
    assert code == 0 and rep["written"] == 2


def test_apply_refused_while_a_task_runs(s3, web, monkeypatch, tmp_path):
    _seed(s3)
    before = _versions(s3)
    with pytest.raises(SystemExit, match="pipeline task"):
        _main(monkeypatch, tmp_path, "--apply", busy=["arn:task/1"])
    assert _versions(s3) == before and web.calls == []
    assert not (tmp_path / "report.json").exists()


def test_apply_refused_on_unversioned_bucket(s3, web, monkeypatch, tmp_path):
    s3.put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Suspended"}
    )
    _seed(s3)
    with pytest.raises(SystemExit, match="not versioned"):
        _main(monkeypatch, tmp_path, "--apply")


def test_task_started_mid_scan_stops_before_first_write(s3, storage, web):
    _seed(s3)
    calls = []

    def safety():
        calls.append(1)
        if len(calls) == 2:
            raise SystemExit("refused: a task started")

    before = _versions(s3)
    with pytest.raises(SystemExit):
        mod.reverify(storage, apply=True, safety=safety)
    assert len(calls) == 2 and _versions(s3) == before


def test_bucket_must_match_env(s3, monkeypatch, tmp_path):
    monkeypatch.setenv("S3_BUCKET", "prod-wwii-data-pipeline")
    with pytest.raises(SystemExit, match="not dev-wwii-data-pipeline"):
        mod.main(["--env", "dev", "--report", str(tmp_path / "r.json")])


def test_local_directory(web, tmp_path):
    out = tmp_path / "data" / "output" / "people"
    out.mkdir(parents=True)
    (out / f"{P_WRONG}.json").write_text(
        json.dumps(_person(P_WRONG, "Audie Murphy", [_award(U_WRONG)]))
    )
    web.pages[U_WRONG] = _html("Alan Murphy")
    code = mod.main(
        [
            "--local",
            str(tmp_path / "data"),
            "--apply",
            "--report",
            str(tmp_path / "r.json"),
        ]
    )
    assert code == 0
    award = json.loads((out / f"{P_WRONG}.json").read_text())["biographical_profile"][
        "military_awards"
    ][0]
    assert "citation_text" not in award

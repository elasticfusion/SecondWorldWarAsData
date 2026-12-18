"""A book's ``_figures/`` objects are scanned like any other binary (owner 2026-12-17, "ok scan"):
no exemption by name and no promotion stamp. They are still never routed to OCR or parse, a scan
that runs out of budget leaves them held with a retry marker, and the bucket policy still denies
writes there to every principal but the pipeline roles (defence in depth)."""

import json
import os
from pathlib import Path
from unittest import mock

import pytest
import yaml

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import src.ingestion.av_scan as av
from src.ingestion.av_scan import ScanResult, Verdict
from tests.test_av_scan_integrity import Bucket, Scanner

ROOT = Path(__file__).resolve().parent.parent
LEGACY = "contentrepository/Book/_figures/files/p1-0.png"
SYSTEM = "contentrepository/_system/Book/_figures/files/p1-0.png"
REPORT = "contentrepository/Book/_figures/figures.json"
CHAPTER = "contentrepository/Book/chapter1/chapter1-content.md"


def _figures(n, book="Cross-Channel_Attack"):
    return [f"contentrepository/{book}/_figures/files/p{i:04d}-0.png" for i in range(n)]


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "marker")
    monkeypatch.setattr(av, "freeze_submitter", lambda *a, **k: None)
    monkeypatch.setattr(av._time, "sleep", lambda s: None)
    av._MOVE_ALERTS.reset()


class RecordingScanner(Scanner):
    """Scanner that answers CLEAN for every key unless told otherwise."""

    def __init__(self, bucket, verdicts=None, default=Verdict.CLEAN):
        super().__init__(bucket, verdicts or {})
        self.default = default

    def scan(self, bucket, keys):
        self.verdicts = {**{k: self.default for k in keys}, **self.verdicts}
        return super().scan(bucket, keys)


@pytest.fixture
def th(monkeypatch):
    import lambda_handlers.trigger_handler as t

    monkeypatch.setattr(t, "AV_SCAN_ENABLED", True)
    monkeypatch.setattr(t, "BUCKET", "b")
    monkeypatch.setattr(t, "_add_av_totals", lambda *a, **k: None)
    monkeypatch.setattr(t, "_say_drain_left", lambda *a, **k: None)
    return t


@pytest.fixture
def routed(th, monkeypatch):
    """Everything a key could be routed to: OCR, convert/video tasks, the parse queue, Phase 1."""
    seen = {
        "ocr": mock.Mock(),
        "phase0": mock.Mock(),
        "queue": mock.Mock(),
        "validate": mock.Mock(side_effect=lambda keys: keys),
        "launch": mock.Mock(),
    }
    monkeypatch.setattr(th, "_submit_ocr_batch", seen["ocr"])
    monkeypatch.setattr(th, "_submit_phase0", seen["phase0"])
    monkeypatch.setattr(th, "_queue_pending", seen["queue"])
    monkeypatch.setattr(th, "_validate_parse_keys", seen["validate"])
    monkeypatch.setattr(th, "_launch_phase1_if_idle", seen["launch"])
    monkeypatch.setattr(th, "_multi_doc_active", lambda: False)
    return seen


def _world(th, monkeypatch, objs, scanner):
    b = Bucket(objs)
    monkeypatch.setattr(th, "s3", b)
    monkeypatch.setattr(th, "_make_av_scanner", lambda *a: scanner(b))
    return b


# --- an uploaded figure is scanned, and never routed ----------------------------------------------


@pytest.mark.parametrize("key", [LEGACY, SYSTEM])
def test_an_uploaded_figure_is_scanned_and_never_routed(th, routed, monkeypatch, key):
    scanners = []

    def make(b):
        scanners.append(RecordingScanner(b))
        return scanners[0]

    _world(th, monkeypatch, {key: b"\x89PNG"}, make)
    th._handle_content_topic([key])
    assert scanners[0].requested == [[key]]  # scanned like any other binary
    for call in routed.values():
        call.assert_not_called()  # never OCR, convert, video, parse or Phase 1


def test_an_infected_figure_is_quarantined_not_exempt(th, routed, monkeypatch):
    b = _world(
        th,
        monkeypatch,
        {LEGACY: b"virus"},
        lambda b: RecordingScanner(b, {LEGACY: Verdict.INFECTED}),
    )
    th._handle_content_topic([LEGACY])
    assert LEGACY not in b.objs and b.objs["quarantine/" + LEGACY] == b"virus"
    routed["ocr"].assert_not_called()


def test_a_figure_scan_failure_alerts_and_raises(th, routed, monkeypatch):
    _world(th, monkeypatch, {LEGACY: b"x"}, lambda b: RecordingScanner(b))
    monkeypatch.setattr(th, "_av_run_gate", mock.Mock(side_effect=RuntimeError("boom")))
    err = mock.Mock()
    monkeypatch.setattr(th, "observe_error", err)
    with pytest.raises(RuntimeError, match="boom"):
        th._handle_content_topic([LEGACY])
    args, kw = err.call_args
    assert args == ("av", "gate_failed") and LEGACY in kw["keys"] and kw["note"]


def test_a_folder_marker_and_a_non_figure_lookalike_are_not_scanned_as_figures(
    th, routed, monkeypatch
):
    scanners = []
    _world(
        th,
        monkeypatch,
        {},
        lambda b: scanners.append(RecordingScanner(b)) or scanners[0],
    )
    th._handle_content_topic(["contentrepository/Book/_figures/"])
    assert scanners == []  # nothing to scan: no scanner was even built


def test_the_figures_report_is_text_and_is_sniffed_not_launched(
    th, routed, monkeypatch
):
    scanners = []
    _world(
        th,
        monkeypatch,
        {REPORT: json.dumps({"figures": []}).encode()},
        lambda b: scanners.append(RecordingScanner(b)) or scanners[0],
    )
    th._handle_content_topic([REPORT])
    assert (
        scanners and scanners[0].requested == []
    )  # read, found text: no scan launched
    for call in routed.values():
        call.assert_not_called()


def test_with_av_disabled_a_figure_is_not_scanned_and_still_not_routed(
    th, routed, monkeypatch
):
    monkeypatch.setattr(th, "AV_SCAN_ENABLED", False)
    scanners = []
    _world(
        th,
        monkeypatch,
        {LEGACY: b"x"},
        lambda b: scanners.append(RecordingScanner(b)) or scanners[0],
    )
    th._handle_content_topic([LEGACY])
    assert scanners == []
    for call in routed.values():
        call.assert_not_called()


# --- Phase 1 writes ~100+ figures a book: scanned in as few launches as the gate allows -----------


def test_a_phase1_batch_of_120_figures_is_one_gate_pass_and_chapters_still_parse(
    th, routed, monkeypatch
):
    figs = _figures(120)
    scanners = []

    def make(b):
        scanners.append(RecordingScanner(b))
        return scanners[0]

    objs = {k: b"\x89PNG" for k in figs}
    objs[CHAPTER] = b"# chapter\n"
    _world(th, monkeypatch, objs, make)
    th._handle_content_topic(figs + [CHAPTER])
    assert len(scanners[0].requested) == 1  # ONE scanner call for the whole batch...
    assert sorted(scanners[0].requested[0]) == sorted(figs)  # ...over every figure
    routed["ocr"].assert_called_once_with(
        []
    )  # no figure (or anything else) goes to OCR
    routed["queue"].assert_called_once_with(
        [CHAPTER]
    )  # the chapter parses; figures do not


def test_figures_and_other_binaries_of_one_batch_share_one_gate_pass(
    th, routed, monkeypatch
):
    pdf = "contentrepository/Other/Other.pdf"
    scanners = []

    def make(b):
        scanners.append(RecordingScanner(b))
        return scanners[0]

    _world(th, monkeypatch, {pdf: b"%PDF-", LEGACY: b"\x89PNG"}, make)
    th._handle_content_topic([pdf, LEGACY])
    assert len(scanners[0].requested) == 1
    assert sorted(scanners[0].requested[0]) == sorted([pdf, LEGACY])
    routed["ocr"].assert_called_once_with([pdf])  # the PDF goes on; the figure does not


def test_the_launch_count_of_a_120_figure_book():
    """ECS caps a launch's container overrides at 8192 characters in all, and AV_KEYS rides in
    them: 120 figure keys do not fit one launch. The scanner splits them into the fewest chunks that
    do (2 for a 120-figure book), launched together and polled after, never one launch per key.
    """
    figs = _figures(120)
    chunks = av.chunk_keys(figs)
    assert len(chunks) == 2
    assert [k for c in chunks for k in c] == figs  # order kept, nothing dropped
    for chunk in chunks:
        override = json.dumps(
            {
                "containerOverrides": [
                    {
                        "name": "clamav",
                        "environment": [
                            {"name": "AV_KEYS", "value": json.dumps(chunk)},
                            {
                                "name": "AV_RESULT_KEY",
                                "value": "av-scan/results/1767000000-0123456789ab.json",
                            },
                        ],
                    }
                ]
            }
        )
        assert len(override) < 8192
    assert av.chunk_keys([]) == []
    assert len(av.chunk_keys(figs[:60])) == 1  # a short book is a single launch


def test_the_scanner_launches_every_chunk_before_it_polls_and_fails_a_chunk_alone(
    monkeypatch,
):
    figs = _figures(120)
    events = []
    results = {}

    def run_task(task_def, group, extra_env):
        env = {e["name"]: e["value"] for e in extra_env}
        events.append(("launch", env["AV_RESULT_KEY"]))
        if len(events) == 2:
            raise RuntimeError("RunTask refused")  # the second chunk's launch fails
        keys = json.loads(env["AV_KEYS"])
        results[env["AV_RESULT_KEY"]] = {
            "db": {"built_at": 1_000_000, "version": 1},
            "results": {k: {"verdict": "clean", "etag": "e"} for k in keys},
        }
        return True

    class S3:
        def get_object(self, Bucket, Key):  # noqa: N803 - boto3 signature
            events.append(("poll", Key))
            import io

            return {"Body": io.BytesIO(json.dumps(results[Key]).encode())}

    scanner = av.EcsClamavScanner(run_task, S3(), "td", clock=lambda: 1_000_000)
    out = scanner.scan("b", figs)
    kinds = [e[0] for e in events]
    assert kinds[:2] == ["launch", "launch"]  # both launched before any poll
    first, second = av.chunk_keys(figs)
    got = {r.key: r.verdict for r in out}
    assert [r.key for r in out] == figs
    assert all(got[k] is Verdict.CLEAN for k in first)
    assert all(
        got[k] is Verdict.ERROR for k in second
    )  # fail-closed, for that chunk only


# --- the scan time budget leaves the rest HELD with a retry path ----------------------------------


def test_figures_the_scan_budget_did_not_reach_are_held_with_a_retry_marker(
    th, routed, monkeypatch
):
    figs = _figures(10)
    late = figs[6:]

    class Budgeted(RecordingScanner):
        def scan(self, bucket, keys):
            out = super().scan(bucket, keys)
            return [
                (
                    ScanResult(r.key, Verdict.ERROR, detail=av.SCAN_BUDGET, etag=r.etag)
                    if r.key in late
                    else r
                )
                for r in out
            ]

    b = _world(th, monkeypatch, {k: b"\x89PNG" for k in figs}, lambda b: Budgeted(b))
    th._handle_content_topic(figs)
    held = {k for k in late if av.held_marker(k) in b.objs}
    assert held == set(late)  # not dropped: each has its retry marker
    assert not any(av.held_marker(k) in b.objs for k in figs[:6])
    assert all(k in b.objs for k in figs)  # held in place, never quarantined or deleted
    assert not any(k.startswith("quarantine/") for k in b.objs)


def test_the_drain_sends_held_figures_through_the_gate_again(th, routed, monkeypatch):
    figs = _figures(3)
    b = _world(
        th, monkeypatch, {k: b"\x89PNG" for k in figs}, lambda b: RecordingScanner(b)
    )
    av.hold_for_retry(b, "b", figs, "scan_budget")
    seen = []
    monkeypatch.setattr(
        th, "_handle_content_topic", lambda keys, **kw: seen.append(list(keys))
    )
    th._retry_held_uploads(deadline=float("inf"))
    assert seen == [
        sorted(figs)
    ]  # the held figures, as one batch (one pass, not one per key)


def test_the_held_figures_retry_scans_them_and_drops_their_markers(
    th, routed, monkeypatch
):
    figs = _figures(3)
    scanners = []
    b = _world(
        th,
        monkeypatch,
        {k: b"\x89PNG" for k in figs},
        lambda b: scanners.append(RecordingScanner(b)) or scanners[0],
    )
    av.hold_for_retry(b, "b", figs, "scan_budget")
    th._retry_held_uploads(deadline=float("inf"))
    assert sorted(scanners[0].requested[0]) == sorted(figs)
    assert not any(k.startswith(av.HELD_MARKERS) for k in b.objs)


# --- no exemption, no stamp -----------------------------------------------------------------------


def test_there_is_no_figure_exemption_and_no_promotion_stamp(th):
    for name in ("_figure_promoted", "_av_gate_figures"):
        assert not hasattr(th, name), name
    for name in ("promotion_metadata", "PROMOTED_META_RUN", "PROMOTED_META_ETAG"):
        assert not hasattr(av, name), name
    text = (ROOT / "src" / "ingestion" / "av_scan.py").read_text()
    assert '"MetadataDirective"' not in text and "MetadataDirective=" not in text
    assert "av-scanned" not in text and "av-etag" not in text


def test_a_promoted_object_keeps_its_content_type_and_headers():
    """Promotion is the plain copy again: ContentType, ContentDisposition, ContentEncoding,
    CacheControl and user metadata survive unscanned/ -> prod (real S3 semantics via moto).
    """
    boto3 = pytest.importorskip("boto3")
    moto = pytest.importorskip("moto")
    with moto.mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="av-test-bucket")
        src, dest = "unscanned/output/maps/files/a.png", "output/maps/files/a.png"
        s3.put_object(
            Bucket="av-test-bucket",
            Key=src,
            Body=b"\x89PNG....",
            ContentType="image/png",
            ContentDisposition='inline; filename="a.png"',
            ContentEncoding="identity",
            CacheControl="max-age=31536000",
            Metadata={"submitter": "u1"},
        )
        etag = s3.head_object(Bucket="av-test-bucket", Key=src)["ETag"]
        assert av._move_key(s3, "av-test-bucket", src, dest, expected_etag=etag)
        head = s3.head_object(Bucket="av-test-bucket", Key=dest)
        assert head["ContentType"] == "image/png"
        assert head["ContentDisposition"] == 'inline; filename="a.png"'
        assert head["ContentEncoding"] == "identity"
        assert head["CacheControl"] == "max-age=31536000"
        assert head["Metadata"] == {"submitter": "u1"}  # and nothing stamped on top
        with pytest.raises(s3.exceptions.ClientError):
            s3.head_object(Bucket="av-test-bucket", Key=src)  # moved


def test_content_keys_still_never_routes_a_figure():
    import lambda_handlers.trigger_handler as th

    with mock.patch.object(th, "BUCKET", "b"):
        assert th._content_keys([LEGACY, SYSTEM, REPORT, CHAPTER]) == [CHAPTER]
    assert th._figure_keys(
        [LEGACY, SYSTEM, LEGACY, "contentrepository/Book/_figures/"]
    ) == [
        LEGACY,
        SYSTEM,
    ]


def test_bucket_policy_denies_figure_writes_except_pipeline_roles():
    class L(yaml.SafeLoader):
        pass

    L.add_multi_constructor(
        "!",
        lambda loader, suffix, node: (
            loader.construct_scalar(node)
            if isinstance(node, yaml.ScalarNode)
            else loader.construct_sequence(node, deep=True)
        ),
    )
    tpl = yaml.load((ROOT / "cloudformation" / "storage.yaml").read_text(), Loader=L)
    stmts = tpl["Resources"]["DataBucketPolicy"]["Properties"]["PolicyDocument"][
        "Statement"
    ]
    (st,) = [
        s
        for s in stmts
        if isinstance(s, dict) and s.get("Sid") == "DenyFiguresWritesExceptPipeline"
    ]
    assert st["Effect"] == "Deny" and st["Action"] == "s3:PutObject"
    assert any(r.endswith("/contentrepository/*/_figures/*") for r in st["Resource"])
    assert any(
        r.endswith("/contentrepository/_system/*/_figures/*") for r in st["Resource"]
    )
    allowed = st["Condition"]["ArnNotEquals"]["aws:PrincipalArn"]
    assert sorted(a.rsplit("/", 1)[1] for a in allowed) == [
        "${EnvironmentName}-wwii-ecs-task-role",
        "${EnvironmentName}-wwii-trigger-role",
    ]

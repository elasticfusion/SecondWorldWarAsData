"""AV review round 7 (fix/av-scan): the scanner's liveness does not depend on uploads (EICAR canary and
probe), the held-marker ETag survives the once-a-day mark, the release script confirms before it
removes the quarantine copy and refuses infected files, deploy keeps the operator list.
"""

import json
import os
import re
from pathlib import Path

import pytest
import yaml

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("S3_BUCKET", "test-bucket")

import scripts.av_entrypoint as ep
import src.ingestion.av_scan as av
from scripts import av_release as rel
from scripts import deploy_aws
from src.ingestion.av_scan import EcsClamavScanner, scan_and_gate
from tests import test_av_review_round3 as r3
from tests.test_av_release import (
    KEY,
    Q,
    WHO,
    WHY,
    VBucket,
    _apply,
    _quiet,  # noqa: F401 - autouse fixture of the release tests
    _record,
    _vid,
)
from tests.test_av_review_round4 import Fixed, alive
from tests.test_av_scan_integrity import Bucket

ROOT = Path(__file__).resolve().parent.parent
UPLOAD, KEYS = r3.UPLOAD, r3.KEYS
clock, alerts, _events = r3.clock, r3.alerts, r3._events
DAY = 24 * 3600


@pytest.fixture(autouse=True)
def _reviews(monkeypatch):
    monkeypatch.setattr(av, "reject_to_review", lambda *a, **k: "marker")
    monkeypatch.setattr(av, "freeze_submitter", lambda *a, **k: None)


def _marker(b, key=UPLOAD):
    return json.loads(b.objs[av.held_marker(key)])


# --- C-M1: the canary the scan task runs -------------------------------------------------------------


def test_the_eicar_string_is_built_at_run_time_and_is_the_standard_one():
    assert ep._eicar() == (
        b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    )
    source = Path(ep.__file__).read_text()
    assert (
        "EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*" not in source
    )  # never whole in a file


@pytest.mark.parametrize(
    "entry, ok",
    [
        ({"verdict": "infected", "signature": "Win.Test.EICAR_HDB-1"}, True),
        ({"verdict": "clean", "signature": ""}, False),  # a scanner that misses EICAR
        ({"verdict": "infected", "signature": "Trojan.Other"}, False),
        ({"verdict": "error", "signature": "", "detail": "x"}, False),
    ],
)
def test_the_canary_is_ok_only_when_clamav_calls_eicar_infected(monkeypatch, entry, ok):
    seen = {}

    def fake(local, deadline):
        seen["body"] = Path(local).read_bytes()
        return dict(entry)

    monkeypatch.setattr(ep, "_clamscan_entry", fake)
    got = ep._canary(None)
    assert got["ok"] is ok and seen["body"] == ep._eicar()


def test_a_canary_that_raises_is_not_ok_and_never_raises(monkeypatch):
    def boom(local, deadline):
        raise OSError("disk full")

    monkeypatch.setattr(ep, "_clamscan_entry", boom)
    got = ep._canary(None)
    assert got["ok"] is False and got["verdict"] == "error"


def test_the_result_carries_the_canary_beside_the_verdicts_and_not_among_them():
    class S3:
        def put_object(self, Bucket, Key, Body):
            self.body = json.loads(Body)

    s3, canary = S3(), {"verdict": "infected", "signature": "Eicar", "ok": True}
    ep._put_result(s3, "b", "r", {"built_at": 1}, {"a": {"verdict": "clean"}}, canary)
    assert s3.body["canary"] == canary and "canary" not in s3.body["results"]
    ep._put_result(s3, "b", "r", {}, {"a": {"verdict": "clean"}})
    assert "canary" not in s3.body


def test_a_probe_task_with_no_files_still_reports_its_canary(monkeypatch):
    from tests.test_av_entrypoint import S3, _scan_env

    s3 = S3({})
    _scan_env(monkeypatch, s3, [], Path("."))
    ep._scan()
    out = s3.puts["av-scan/results/r.json"]
    assert out["results"] == {} and out["canary"]["ok"] is True


# --- C-M1: the trigger's reading of it ---------------------------------------------------------------


def _scanner(b):
    return EcsClamavScanner(lambda *a, **k: None, b, "td")


def _canary(ok=True):
    return {"verdict": "infected" if ok else "clean", "signature": "Eicar", "ok": ok}


def test_a_correct_canary_alone_records_the_scanner_alive(clock, alerts):
    b = Bucket()
    payload = {"db": {"built_at": clock.time()}, "results": {}, "canary": _canary()}
    _scanner(b)._results([], payload, "av-scan/results/r.json", "b")
    assert av.scanner_alive_at(b, "b") == clock.time()


def test_a_wrong_canary_is_a_fault_alerted_once_a_day_and_no_proof_of_life(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    etag = av._current_etag(b, "b", UPLOAD)
    payload = {
        "db": {"built_at": clock.time()},
        "results": {UPLOAD: {"verdict": "clean", "etag": etag}},
        "canary": _canary(ok=False),
    }
    for _ in range(3):
        _scanner(b)._results([UPLOAD], payload, "av-scan/results/r.json", "b")
    assert av.scanner_alive_at(b, "b") == 0.0  # not even its "clean" file counts
    ((_, _, kw),) = _events(alerts, "canary_failed")
    assert "EICAR" in kw["note"] and "NOT counted" in kw["note"]
    clock.now += DAY + 1
    _scanner(b)._results([UPLOAD], payload, "av-scan/results/r.json", "b")
    assert len(_events(alerts, "canary_failed")) == 2  # the next day, again


def test_a_result_without_a_canary_is_neither_proof_nor_fault(clock, alerts):
    b = Bucket()
    _scanner(b)._results([], {"db": {}, "results": {}}, "av-scan/results/r.json", "b")
    assert av.scanner_alive_at(b, "b") == 0.0 and _events(alerts, "canary_failed") == []


class Probe:
    """A scanner whose probe answers ``outcome`` (an alive one records the time, as the real one)."""

    def __init__(self, b, clock, outcome):
        self.b, self.clock, self.outcome, self.calls = b, clock, outcome, 0

    def probe(self, bucket):
        self.calls += 1
        if self.outcome == av.PROBE_ALIVE:
            alive(self.b, self.clock)
        return self.outcome


def test_an_idle_system_still_quarantines_a_lone_poison_file(clock, alerts):
    """No other upload ever proves the scanner alive: the drain's probe does."""
    b = Bucket({UPLOAD: b"doc"})
    probe = Probe(b, clock, av.PROBE_ALIVE)
    for _ in range(8):
        scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
        av.take_held_detailed(b, "b", 25, probe)
        clock.now += 900
        if UPLOAD not in b.objs:
            break
    assert UPLOAD not in b.objs and f"quarantine/{UPLOAD}" in b.objs
    assert probe.calls >= 1 and _events(alerts, "scanner_silent") == []


def test_an_outage_with_a_silent_probe_never_quarantines_and_alerts_once_a_day(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    probe = Probe(b, clock, av.PROBE_SILENT)
    for _ in range(
        6
    ):  # 90 minutes: the fake clock starts at 22:13 UTC, so still the same day
        scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
        av.take_held_detailed(b, "b", 25, probe)
        clock.now += 900
    assert UPLOAD in b.objs and f"quarantine/{UPLOAD}" not in b.objs
    assert _marker(b)["deadline_attempts"] == 0
    ((_, _, kw),) = _events(alerts, "scanner_silent")  # 6 drains: ONE alert
    assert "no scan task has returned a canary or file verdict since" in kw["note"]
    assert "repeats once a day" in kw["note"]
    clock.now += DAY
    av.take_held_detailed(b, "b", 25, probe)
    assert len(_events(alerts, "scanner_silent")) == 2


def test_a_faulty_canary_probe_neither_counts_deadlines_nor_repeats_the_silent_alert(
    clock, alerts
):
    b = Bucket({UPLOAD: b"doc"})
    probe = Probe(b, clock, av.PROBE_FAULT)
    for _ in range(5):
        scan_and_gate(b, "b", [UPLOAD], Fixed(av.SCAN_DEADLINE))
        av.take_held_detailed(b, "b", 25, probe)
        clock.now += 900
    assert UPLOAD in b.objs and _events(alerts, "scanner_silent") == []


def test_a_delivered_alert_is_marked_a_rate_limited_one_is_retried(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    av.hold_for_retry(b, "b", [UPLOAD], av.SCAN_DEADLINE)
    alerts.deliver = False
    av.take_held_detailed(b, "b")
    av.take_held_detailed(b, "b")
    assert len(_events(alerts, "scanner_silent")) == 2  # not delivered: not marked
    alerts.deliver = True
    av.take_held_detailed(b, "b")
    av.take_held_detailed(b, "b")
    assert len(_events(alerts, "scanner_silent")) == 3


class _Ecs(EcsClamavScanner):
    def __init__(self, b, payload=None, fail=False):
        super().__init__(lambda *a, **k: None, b, "td")
        self.launched, self.payload, self.fail = [], payload, fail

    def _launch(self, keys, result_key):
        if self.fail:
            raise RuntimeError("no capacity")
        self.launched.append((keys, result_key))
        self.b_result = result_key


def test_the_probe_launches_one_task_with_no_files_and_reads_its_canary(
    clock, monkeypatch
):
    b = Bucket()
    sc = _Ecs(b)
    monkeypatch.setattr(
        av, "_poll_av_result", lambda *a, **k: {"results": {}, "canary": _canary()}
    )
    assert sc.probe("b") == av.PROBE_ALIVE
    ((keys, result_key),) = sc.launched
    assert keys == [] and "-probe-" in result_key
    assert av.scanner_alive_at(b, "b") == clock.time()


@pytest.mark.parametrize(
    "payload, want",
    [
        ({"results": {}, "canary": _canary(ok=False)}, av.PROBE_FAULT),
        ({"results": {}}, av.PROBE_SILENT),  # older image: no canary
    ],
)
def test_the_probe_outcomes_that_are_not_alive(
    clock, alerts, monkeypatch, payload, want
):
    b = Bucket()
    monkeypatch.setattr(av, "_poll_av_result", lambda *a, **k: payload)
    assert _Ecs(b).probe("b") == want
    assert av.scanner_alive_at(b, "b") == 0.0


def test_a_probe_that_cannot_launch_or_returns_nothing_is_silent(clock, monkeypatch):
    b = Bucket()
    assert _Ecs(b, fail=True).probe("b") == av.PROBE_SILENT
    clock.sleep(av._AV_PROBE_EVERY_S)  # a probe is attempted once per cadence

    def timeout(*a, **k):
        raise TimeoutError("not ready")

    monkeypatch.setattr(av, "_poll_av_result", timeout)
    assert _Ecs(b).probe("b") == av.PROBE_SILENT


def test_the_probe_is_not_launched_without_time_for_it(clock):
    sc = _Ecs(Bucket())
    sc._deadline = clock.monotonic() + av._AV_CALLER_MARGIN_S + av._AV_PROBE_MIN_S - 1
    assert sc.probe("b") == av.PROBE_SKIPPED and sc.launched == []


# --- C-M2: the once-a-day mark keeps the claim working -----------------------------------------------


def test_the_alert_mark_does_not_make_the_claim_drop_the_key(clock, alerts):
    b = Bucket({UPLOAD: b"doc"})
    for _ in range(3):
        av.hold_for_retry(b, "b", [UPLOAD], av.DB_STALE)
    (held,) = av.take_held_detailed(b, "b")
    assert _marker(b)["alerted"]  # the alert was delivered and marked: the ETag changed
    assert held.marker_etag == av._current_etag(b, "b", av.held_marker(UPLOAD))
    got = av.claim_held_keys(b, "b", [UPLOAD], {UPLOAD: held.marker_etag})
    assert got == [UPLOAD]


def test_update_marker_etag_reports_the_new_etag(clock):
    b = Bucket({"m": b"{}"})
    ok, etag = av._update_marker_etag(b, "b", "m", lambda r: {"a": 1})
    assert ok and etag == Bucket.etag_of(b.objs["m"]).strip('"')
    assert av._update_marker_etag(b, "b", "m", lambda r: None) == (True, "")


# --- C-minor2/3, C-minor5, S-M2: av_release.py -------------------------------------------------------


def test_the_first_partial_record_is_not_history_and_carries_the_copy_stamp():
    b = VBucket({Q: b"doc"})
    _apply(b)
    rec = _record(b)
    assert rec["history"] == []  # the "pending" record of the attempt is not a release
    assert rec["copy_started_at"] > 0 and "phase" not in rec


def test_a_release_after_an_earlier_one_keeps_only_real_releases_in_history():
    b = VBucket({Q: b"doc"})
    _apply(b)
    b.replace(Q, b"doc2")
    del b.objs[KEY]
    _apply(b)
    assert [h.get("phase") for h in _record(b)["history"]] == [None]


class _Multipart(VBucket):
    """A bucket whose production copy has a multipart-style ETag and a LastModified."""

    when = 2_000.0

    def head_object(self, Bucket, Key, **kw):
        head = super().head_object(Bucket, Key, **kw)
        if Key == KEY:
            head["ETag"] = '"abcdef-2"'
            head["LastModified"] = type(
                "T", (), {"timestamp": lambda s: _Multipart.when}
            )()
        return head


def _leftover(when_after_stamp, named=None, size_ok=True):
    """A production copy made by a first run whose second record write failed: only the pending
    record exists. Returns (bucket, the dry-run version id)."""
    b = _Multipart({Q: b"doc"})
    dry = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)
    b.objs[KEY] = b"doc" if size_ok else b"docs"
    b._bump(KEY)
    record = rel._new_record(
        KEY,
        [],
        WHO,
        "",
        WHY,
        "quarantine-unscannable",
        dry["version_id"],
        phase=rel.PHASE_PENDING,
        copy_started_at=1_000.0,
    )
    if named:
        record["etags"] = named
    b.objs[av.released_marker(KEY)] = json.dumps(record).encode()
    _Multipart.when = 1_000.0 + (5 if when_after_stamp else -120)
    return b, dry


def _src(b):
    return {"etag": '"abcdef-2"', "size": 3, "version_id": _vid(b, Q)}


def test_a_multipart_copy_made_after_the_stamp_is_recognised_when_the_second_record_failed():
    b, _ = _leftover(True)
    prod = b.head_object(Bucket="b", Key=KEY)
    assert rel._prod_is_released_copy(b, "b", KEY, prod, _src(b)) is True


@pytest.mark.parametrize(
    "kw",
    [
        {"when_after_stamp": False},  # older than the attempt: someone else's object
        {"when_after_stamp": True, "size_ok": False},
        {
            "when_after_stamp": True,
            "named": ['"other-9"'],
        },  # the record names other bytes
    ],
)
def test_a_multipart_object_that_does_not_fit_the_stamp_is_not_taken_for_the_copy(kw):
    b, _ = _leftover(**kw)
    prod = b.head_object(Bucket="b", Key=KEY)
    assert rel._prod_is_released_copy(b, "b", KEY, prod, _src(b)) is False


@pytest.mark.parametrize(
    "offset, fits", [(-59, True), (-61, False), (3600, True), (3601, False)]
)
def test_the_stamp_window_is_a_minute_before_to_an_hour_after(offset, fits):
    """R8 C-m1: a stale object written long before, or one written long after, is not the copy."""
    b, _ = _leftover(True)
    _Multipart.when = 1_000.0 + offset
    prod = b.head_object(Bucket="b", Key=KEY)
    record = json.loads(b.objs[av.released_marker(KEY)])
    assert rel._stamp_fits(record, prod) is fits


def test_a_multipart_object_is_not_recognised_without_a_stamp():
    b, _ = _leftover(True)
    record = json.loads(b.objs[av.released_marker(KEY)])
    del record["copy_started_at"]
    b.objs[av.released_marker(KEY)] = json.dumps(record).encode()
    prod = b.head_object(Bucket="b", Key=KEY)
    assert rel._prod_is_released_copy(b, "b", KEY, prod, _src(b)) is False


def _after_second_record(b, action):
    """Run ``action()`` right after the release record's SECOND write (the copy is recorded)."""
    real, n = b.put_object, {"n": 0}

    def put(**k):
        out = real(**k)
        if k["Key"] == av.released_marker(KEY):
            n["n"] += 1
            if n["n"] == 2:
                action()
        return out

    b.put_object = put


def test_quarantine_stays_when_production_is_not_the_copy(_quiet):  # noqa: F811
    b = VBucket({Q: b"doc"})
    _after_second_record(b, lambda: b.replace(KEY, b"another upload"))
    with pytest.raises(rel.ReleaseError, match="left in place"):
        _apply(b)
    assert Q in b.objs and b.deletes == []
    assert [e for e, _ in _quiet if e == "release_unconfirmed"]
    assert "released" not in [e for e, _ in _quiet]  # no success alert


def test_quarantine_stays_when_the_record_lacks_the_copy(_quiet):  # noqa: F811
    b = VBucket({Q: b"doc"})

    def clobber():
        rec = _record(b)
        rec["version_ids"] = []
        b.objs[av.released_marker(KEY)] = json.dumps(rec).encode()

    _after_second_record(b, clobber)
    with pytest.raises(rel.ReleaseError, match="does not name the copy"):
        _apply(b)
    assert Q in b.objs


def test_a_confirmed_release_removes_the_quarantine_copy_after_the_second_record(
    _quiet,  # noqa: F811 - the fixture, by name
):
    b = VBucket({Q: b"doc"})
    _apply(b)
    assert Q not in b.objs and _record(b)["version_ids"] == [_vid(b, KEY)]


def test_an_infected_quarantine_is_refused_unless_overridden_and_the_override_is_recorded(
    _quiet,  # noqa: F811 - the fixture, by name
):
    b = VBucket({Q: b"doc"}, category="av-infected")
    with pytest.raises(rel.ReleaseError, match="INFECTED"):
        _apply(b)
    assert Q in b.objs and KEY not in b.objs and av.released_marker(KEY) not in b.objs
    dry = rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY, i_know_infected=True)
    out = rel.release_quarantined(
        b,
        "b",
        KEY,
        who=WHO,
        why=WHY,
        version_id=dry["version_id"],
        apply=True,
        i_know_infected=True,
    )
    assert out["applied"] and _record(b)["i_know_infected"] is True
    ((_, kw),) = [x for x in _quiet if x[0] == "released"]
    assert kw["i_know_infected"] is True and "--i-know-infected" in kw["note"]


def test_a_quarantine_without_a_reason_record_is_refused_too():
    b = VBucket({Q: b"doc"}, category="")
    with pytest.raises(rel.ReleaseError, match="no usable quarantine-reason record"):
        rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)


def test_the_dry_run_shows_the_review_category_and_a_normal_release_records_no_override(
    _quiet,  # noqa: F811 - the fixture, by name
):
    b = VBucket({Q: b"doc"})
    assert (
        rel.release_quarantined(b, "b", KEY, who=WHO, why=WHY)["review_category"]
        == "av-unscannable"
    )
    _apply(b)
    assert "i_know_infected" not in _record(b)
    ((_, kw),) = [x for x in _quiet if x[0] == "released"]
    assert kw["i_know_infected"] is None and "--i-know-infected" not in kw["note"]


def test_the_cli_passes_the_override_and_rejects_it_for_the_held_case(capsys):
    b = VBucket({Q: b"doc"}, category="av-infected")

    class Sts:
        def get_caller_identity(self):
            return {"Arn": WHO}

    argv = ["quarantine", KEY, "--why", WHY]
    assert rel.main(argv, s3=b, bucket="b", sts=Sts()) == 1
    assert "INFECTED" in capsys.readouterr().err
    ok = argv + ["--i-know-infected", "--apply", "--version-id", _vid(b, Q)]
    assert rel.main(ok, s3=b, bucket="b", sts=Sts()) == 0
    assert rel.main(["held", KEY, "--why", WHY, "--i-know-infected"], b, "b") == 2


def test_review_marker_key_is_the_one_reject_to_review_writes():
    from src.ingestion import review_reject as rr

    assert rr.review_marker_key("book-x", "av-unscannable", KEY).startswith(
        "needs-review/av-unscannable/book-x-"
    )


# --- C-minor1 / S-M1: config and deploy --------------------------------------------------------------


def test_the_held_retry_cap_is_documented_as_at_least_two():
    text = (ROOT / "config.yaml.example").read_text()
    assert "minimum 2" in text.split("held_retry_max_tasks")[1].split("\n")[0]
    assert "raised to 2" in (ROOT / "docs/current/core/CONFIGURATION.md").read_text()


EXISTING = [{"ParameterKey": "AvReleaseOperatorArns", "ParameterValue": "x"}]


def test_the_operator_list_is_kept_on_update_unless_given():
    f = deploy_aws.av_release_operators_param
    assert f("update", None, EXISTING) == {
        "ParameterKey": "AvReleaseOperatorArns",
        "UsePreviousValue": True,
    }
    assert f("update", "arn:aws:iam::123456789012:role/op", EXISTING)[
        "ParameterValue"
    ].endswith("role/op")
    assert f("update", "", EXISTING) == {
        "ParameterKey": "AvReleaseOperatorArns",
        "ParameterValue": "",
    }
    assert (
        f("update", None, [])["ParameterValue"] == ""
    )  # new to the stack: the empty default
    assert f("create", None, EXISTING)["ParameterValue"] == ""


def test_deploy_passes_the_operator_parameter_and_has_the_flag():
    text = (ROOT / "scripts/deploy_aws.py").read_text()
    assert "av_release_operators_param(" in text and '"--av-release-operators"' in text


def test_the_pipeline_keeps_the_stacks_operator_list_by_not_overriding_it():
    """``aws cloudformation deploy`` sends UsePreviousValue for every template parameter that is not in
    --parameter-overrides, so deploy.yml must never name AvReleaseOperatorArns (it would reset it).
    """
    wf = (ROOT / ".github/workflows/deploy.yml").read_text()
    assert "AvReleaseOperatorArns" not in wf and "--parameter-overrides" in wf


def _cfn_loader():
    class L(yaml.SafeLoader):
        pass

    L.add_multi_constructor("!", lambda loader, suffix, node: None)
    return L


def _param(name):
    return yaml.load(
        (ROOT / "cloudformation" / name).read_text(), Loader=_cfn_loader()
    )["Parameters"]["AvReleaseOperatorArns"]


@pytest.mark.parametrize("template", ["main.yaml", "storage.yaml"])
def test_the_operator_pattern_is_checked_per_list_element(template):
    """CloudFormation applies AllowedPattern of a CommaDelimitedList to EACH element."""
    pattern = re.compile(_param(template)["AllowedPattern"])
    ok = [
        "",
        "arn:aws:iam::123456789012:role/dev-operator",
        "arn:aws:iam::123456789012:user/a.b@c/d",
        "arn:aws:iam::123456789012:role/team/ops-role",
    ]
    bad = [
        "*",
        "arn:aws:iam::123456789012:role/*",
        "arn:aws:iam::*:role/x",
        "arn:aws:iam::123456789012:role/a?",
        "arn:aws:iam::123456789012:root",
        "arn:aws:iam::123456789012:role/dev-wwii-trigger-role",
        "arn:aws:iam::123456789012:role/dev-wwii-ecs-task-role",
        "arn:aws:iam::123456789012:role/p/dev-wwii-av-scan-task-role",
        "arn:aws:iam::123456789012:role/dev-wwii-av-freshclam-task-role",
        "arn:aws:iam::123456789012:role/a,arn:aws:iam::123456789012:role/b",  # one element only
        " arn:aws:iam::123456789012:role/a",
        "arn:aws:s3:::bucket",
    ]
    assert all(pattern.fullmatch(v) for v in ok)
    assert not any(pattern.fullmatch(v) for v in bad)


def test_the_two_templates_use_the_same_pattern_and_main_passes_the_list_down():
    assert (
        _param("main.yaml")["AllowedPattern"]
        == _param("storage.yaml")["AllowedPattern"]
    )
    assert (
        "AvReleaseOperatorArns: !Join"
        in (ROOT / "cloudformation/main.yaml").read_text()
    )


# --- S-L6: botocore knows conditional copy -----------------------------------------------------------


def test_the_installed_botocore_knows_copy_object_if_none_match():
    import botocore.session

    shape = (
        botocore.session.get_session()
        .get_service_model("s3")
        .operation_model("CopyObject")
        .input_shape
    )
    assert "IfNoneMatch" in shape.members


def test_the_pinned_botocore_is_new_enough_for_conditional_copy():
    """S3 added If-None-Match on CopyObject in botocore 1.35.x (2024-11); the pins are far past it."""
    pins = {}
    for name in ("requirements.txt", "requirements-lambda.txt"):
        for line in (ROOT / name).read_text().splitlines():
            m = re.match(r"\s*(boto3|botocore)\s*(==|>=)\s*(\d+)\.(\d+)", line)
            if m:
                pins[(name, m.group(1))] = (int(m.group(3)), int(m.group(4)))
    assert pins and all(v >= (1, 36) for v in pins.values()), pins

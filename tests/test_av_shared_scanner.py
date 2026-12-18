"""Shared EcsClamavScanner in av_scan (same code all phases): the ClamAV launcher+poller, with the
ECS run-task fn + s3 client + task def INJECTED so Phase-0 (trigger_handler) and Phase-3
(ecs_entrypoint) use the identical scanner. Verdict mapping + fail-closed verified, and the result
JSON ``{"db": ..., "results": {key: {verdict, signature, etag, ...}}}`` is NOT trusted blindly:
a malformed result, an entry without the scanned object's ETag and a clean from a stale or undated
signature database all clear nothing.
"""

import json
import time

import pytest

from src.ingestion import av_scan
from src.ingestion.av_scan import EcsClamavScanner, Verdict

DAY = 86400


class _S3:
    def __init__(self, payload):
        self._payload = payload

    def get_object(self, Bucket, Key):
        body = json.dumps(self._payload).encode()

        class B:
            def read(self_inner):
                return body

        return {"Body": B()}


def _payload(results, built_at=None, **extra):
    db = {
        "built_at": time.time() - 3600 if built_at is None else built_at,
        "version": 27,
    }
    return {"db": db, "results": results, **extra}


def _scan(payload, keys, **kw):
    return EcsClamavScanner(lambda *a, **k: None, _S3(payload), "x", **kw).scan(
        "b", keys
    )


@pytest.fixture(autouse=True)
def _alerts(monkeypatch):
    """Capture ``av.<event>`` alerts: observe_error(scope, event, **fields)."""
    seen = []

    def fake(scope, event, **k):
        seen.append((event, k))
        k["_delivered"].append(True)  # as observe_error does for a delivered escalation

    monkeypatch.setattr("src.utils.observe.observe_error", fake)
    av_scan._MOVE_ALERTS.reset()
    return seen


def test_verdict_mapping_and_task_launch():
    launched = {}

    def run_task(td, group, extra_env=None):
        launched["td"] = td
        launched["env"] = {e["name"]: e["value"] for e in (extra_env or [])}

    s3 = _S3(
        _payload(
            {
                "k1": {
                    "verdict": "clean",
                    "etag": '"a"',
                    "version_id": "v1",
                    "size": 5,
                },
                "k2": {"verdict": "infected", "signature": "Eicar", "etag": '"b"'},
            }
        )
    )
    res = EcsClamavScanner(run_task, s3, "dev-wwii-av-scan").scan(
        "bucket", ["k1", "k2", "k3"]
    )
    assert launched["td"] == "dev-wwii-av-scan"
    assert "AV_KEYS" in launched["env"] and "AV_RESULT_KEY" in launched["env"]
    byk = {r.key: r for r in res}
    assert byk["k1"].verdict is Verdict.CLEAN
    assert (byk["k1"].etag, byk["k1"].version_id, byk["k1"].size) == ('"a"', "v1", 5)
    assert byk["k2"].verdict is Verdict.INFECTED and byk["k2"].etag == '"b"'
    assert byk["k3"].verdict is Verdict.ERROR  # unreported key -> fail-closed ERROR


def test_fail_closed_on_launch_error():
    def boom(*a, **k):
        raise RuntimeError("ecs down")

    res = EcsClamavScanner(boom, _S3({}), "x").scan("b", ["k1", "k2"])
    assert all(r.verdict is Verdict.ERROR for r in res)


def test_infected_signature_carried():
    res = _scan(
        _payload({"k1": {"verdict": "infected", "signature": "Win.Test.EICAR"}}), ["k1"]
    )
    assert res[0].signature == "Win.Test.EICAR"


# --- m3: a result of the wrong shape is ERROR with an actionable alert --------------------------


@pytest.mark.parametrize(
    "payload",
    [
        ["a", "list"],
        "a string",
        {
            "k1": {"verdict": "clean", "etag": '"a"'}
        },  # the old flat format (older image)
        {"db": {}, "results": ["not", "a", "dict"]},
        None,
    ],
)
def test_a_malformed_result_is_error_for_every_key_and_alerts(payload, _alerts):
    res = _scan(payload, ["k1", "k2"])
    assert [r.verdict for r in res] == [Verdict.ERROR, Verdict.ERROR]
    assert {r.detail for r in res} == {av_scan.RESULT_MALFORMED}
    ((event, kw),) = _alerts
    assert event == "result_malformed"
    assert "Dockerfile.clamav" in kw["note"] and kw["escalate"] is True


def test_a_malformed_alert_is_once_per_hour_not_per_chunk(_alerts):
    for _ in range(3):
        _scan(["bad"], ["k"])
    assert [kw["escalate"] for _, kw in _alerts] == [True, False, False]


@pytest.mark.parametrize(
    "entry", ["clean", 7, None, ["clean"], {"verdict": ["clean"]}, {"verdict": "bogus"}]
)
def test_a_malformed_entry_is_error_not_clean(entry):
    res = _scan(_payload({"k1": entry}), ["k1"])
    assert res[0].verdict is Verdict.ERROR


def test_a_clean_without_the_scanned_etag_is_error():
    res = _scan(_payload({"k1": {"verdict": "clean"}}), ["k1"])
    assert res[0].verdict is Verdict.ERROR
    assert (
        res[0].detail == av_scan.RESULT_MALFORMED
    )  # held at the gate, not quarantined
    res = _scan(_payload({"k1": {"verdict": "clean", "etag": 5}}), ["k1"])
    assert res[0].verdict is Verdict.ERROR


# --- M2: the signature database must be dated and fresh -----------------------------------------


def test_a_stale_database_clears_nothing_but_an_infected_still_stands(_alerts):
    results = {
        "ok": {"verdict": "clean", "etag": '"a"'},
        "bad": {"verdict": "infected", "signature": "X", "etag": '"b"'},
    }
    res = _scan(_payload(results, built_at=time.time() - 4 * DAY), ["ok", "bad"])
    by = {r.key: r for r in res}
    assert by["ok"].verdict is Verdict.ERROR and by["ok"].detail == av_scan.DB_STALE
    assert by["bad"].verdict is Verdict.INFECTED
    ((event, kw),) = _alerts
    assert event == "db_stale" and "freshclam" in kw["note"] and kw["escalate"] is True
    assert "4.0 days old" in kw["note"] and "HELD" in kw["note"]


def test_the_age_limit_is_configurable_and_defaults_to_three_days():
    results = {"k": {"verdict": "clean", "etag": '"a"'}}
    two_days = _payload(results, built_at=time.time() - 2 * DAY)
    assert _scan(two_days, ["k"])[0].verdict is Verdict.CLEAN  # default 3 days
    assert av_scan.AV_DB_MAX_AGE_DAYS == 3
    assert _scan(two_days, ["k"], max_db_age_days=1)[0].verdict is Verdict.ERROR


@pytest.mark.parametrize(
    "db", [None, {}, {"built_at": 0}, {"built_at": "x"}, {"built_at": True}, []]
)
def test_a_missing_or_undated_database_clears_nothing(db, _alerts):
    payload = {"db": db, "results": {"k": {"verdict": "clean", "etag": '"a"'}}}
    assert _scan(payload, ["k"])[0].verdict is Verdict.ERROR
    assert (
        _alerts[0][0] == "db_stale"
        and "no signature database date" in _alerts[0][1]["note"]
    )


def test_the_database_age_uses_the_injected_clock():
    results = {"k": {"verdict": "clean", "etag": '"a"'}}
    payload = _payload(results, built_at=1_000_000)
    fresh = _scan(payload, ["k"], clock=lambda: 1_000_000 + DAY)
    stale = _scan(payload, ["k"], clock=lambda: 1_000_000 + 10 * DAY)
    assert (fresh[0].verdict, stale[0].verdict) == (Verdict.CLEAN, Verdict.ERROR)


# --- M2: limits exceeded is ERROR (neither clean nor infected) ----------------------------------


def test_limits_exceeded_is_error_with_its_size():
    entry = {
        "verdict": "error",
        "detail": av_scan.LIMITS_EXCEEDED,
        "etag": '"a"',
        "size": 9,
    }
    res = _scan(_payload({"k": entry}), ["k"])[0]
    assert res.verdict is Verdict.ERROR and res.detail == av_scan.LIMITS_EXCEEDED
    assert res.size == 9 and res.etag == '"a"'


# --- review round 1: deploy-order-safe superset, future dates, details that HOLD ---------------


def test_the_superset_result_is_read_by_the_new_reader_from_db_and_results():
    entry = {"verdict": "clean", "etag": '"a"', "size": 3}
    payload = _payload(
        {"k": entry}, k=entry
    )  # + the flat layout of the previous release
    res = _scan(payload, ["k"])[0]
    assert res.verdict is Verdict.CLEAN and res.etag == '"a"'


def test_the_old_reader_reads_the_new_json_the_entrypoint_writes():
    """Image first, then the Lambda: the previous release's reader does ``verdicts.get(key)`` and
    needs ``"verdict"`` in what it gets."""
    import io

    from scripts import av_entrypoint as ep

    class S3:
        def put_object(self, Bucket, Key, Body):
            self.body = Body

    s3 = S3()
    results = {
        "contentrepository/a.pdf": {"verdict": "clean", "signature": "", "etag": '"a"'},
        "unscanned/b.jpg": {"verdict": "infected", "signature": "Eicar", "etag": '"b"'},
    }
    ep._put_result(s3, "b", "av-scan/results/r.json", {"built_at": 1}, results)
    verdicts = json.load(io.BytesIO(s3.body))
    assert verdicts.get("contentrepository/a.pdf")["verdict"] == "clean"  # OLD reader
    assert verdicts.get("unscanned/b.jpg")["signature"] == "Eicar"
    assert verdicts["results"] == results and verdicts["db"] == {"built_at": 1}  # NEW


def test_a_legacy_flat_only_result_is_held_not_quarantined(_alerts):
    """A result written by the OLD image (no db/results) read by the new Lambda: every key is
    RESULT_MALFORMED, which the gate HOLDS in place."""
    legacy = {"k1": {"verdict": "clean", "etag": '"a"'}}
    res = _scan(legacy, ["k1"])
    assert res[0].verdict is Verdict.ERROR and res[0].detail == av_scan.RESULT_MALFORMED
    assert res[0].detail in av_scan._HOLD_DETAILS
    assert "deploy order" in _alerts[0][1]["note"]


def test_a_database_dated_in_the_future_is_unreadable(_alerts):
    now = 1_000_000_000
    results = {"k": {"verdict": "clean", "etag": '"a"'}}
    payload = _payload(results, built_at=now + 2 * 3600)  # more than 1 h ahead
    res = _scan(payload, ["k"], clock=lambda: now)[0]
    assert res.verdict is Verdict.ERROR and res.detail == av_scan.DB_STALE
    assert "future" in _alerts[0][1]["note"]
    # within the 1 h clock-skew allowance it is fresh
    near = _payload(results, built_at=now + 1800)
    assert _scan(near, ["k"], clock=lambda: now)[0].verdict is Verdict.CLEAN


def test_the_checksum_travels_from_the_result_to_the_scan_result():
    entry = {"verdict": "clean", "etag": '"a"', "checksum_sha256": "abc="}
    assert _scan(_payload({"k": entry}), ["k"])[0].checksum_sha256 == "abc="


def test_a_scan_budget_entry_is_an_error_that_is_held_and_alerted_once(_alerts):
    results = {
        "k1": {"verdict": "clean", "etag": '"a"'},
        "k2": {"verdict": "error", "signature": "", "detail": av_scan.SCAN_BUDGET},
    }
    res = _scan(_payload(results), ["k1", "k2"])
    assert res[0].verdict is Verdict.CLEAN
    assert res[1].verdict is Verdict.ERROR and res[1].detail == av_scan.SCAN_BUDGET
    assert av_scan.SCAN_BUDGET in av_scan._HOLD_DETAILS
    ((event, kw),) = _alerts
    assert event == av_scan.SCAN_BUDGET and kw["files"] == 1


def test_the_hold_details_are_the_ones_that_are_no_property_of_the_file():
    assert av_scan._HOLD_DETAILS == {
        av_scan.OBJECT_CHANGED,
        av_scan.DB_STALE,
        av_scan.RESULT_MALFORMED,
        av_scan.SCAN_BUDGET,
        av_scan.SCAN_DEADLINE,
        av_scan.SCAN_NO_TIME,
        av_scan.CANARY_FAILED,
        av_scan.BIND_UNCHECKED,
    }
    # a limit / encrypted / broken file IS a property of the file: quarantined at the gate
    assert not set(av_scan.UNSCANNABLE_FILE_DETAILS) & av_scan._HOLD_DETAILS

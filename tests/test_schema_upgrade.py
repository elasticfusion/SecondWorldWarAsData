"""The upgrade release for breaking schema steps, end to end, on a FAUX entity (owner 2026-11-26).

No real entity has a breaking step yet, so the whole flow is exercised on ``test_widgets``, an entity
that exists only inside these tests (registered by the ``widgets`` fixture: its own schema, its own
versions, one breaking step and its upgrade). Nothing real is touched; S3 and DynamoDB are moto.

    test_widgets: 2.24 -> 2.25 (forward) -> 3.0 (BREAKING: ``colour`` renamed ``color``, required)
"""

import json

import boto3
import pytest
from moto import mock_aws

import scripts.schema_upgrade as SU
from src.schemas import ENTITY_SCHEMA_VERSIONS, upgrade_state, version_steps
from src.schemas import entity_registry
from src.schemas import schema_contract as SC
from src.utils import pending_queue

W = "test_widgets"
BUCKET = "dev-wwii-data-pipeline"
TABLE = "dev-wwii-api-cache"
REGION = "us-east-1"
ULID = "01M00000000000000000000{}"

WIDGET_SCHEMA = {
    "type": "object",
    "properties": {
        "WidgetID": {"type": "string"},
        "name": {"type": "string"},
        "color": {"type": "string"},
    },
    "patternProperties": {"^_": {}},
    "required": ["WidgetID", "color"],
    "additionalProperties": False,
}


def _rename_colour(rec):
    """The faux breaking step's upgrade: a value it cannot find is a failure, never a guess."""
    rec["color"] = rec.pop("colour")
    return rec


@pytest.fixture
def widgets(monkeypatch):
    spec = entity_registry.EntitySpec(
        W, "faux:WIDGET_SCHEMA", f"output/{W}/*.json", None, "WidgetID"
    )
    monkeypatch.setattr(
        entity_registry, "ENTITY_REGISTRY", [*entity_registry.ENTITY_REGISTRY, spec]
    )
    real_load = entity_registry.load_schema
    monkeypatch.setattr(
        entity_registry,
        "load_schema",
        lambda s: WIDGET_SCHEMA if s.name == W else real_load(s),
    )
    monkeypatch.setitem(ENTITY_SCHEMA_VERSIONS, W, "3.0")
    monkeypatch.setitem(version_steps._HISTORY, W, ["2.24", "2.25", "3.0"])
    monkeypatch.setattr(version_steps, "_BREAKING", frozenset({(W, "2.25", "3.0")}))
    monkeypatch.setitem(version_steps.UPGRADES, (W, "2.25", "3.0"), _rename_colour)
    monkeypatch.delitem(SC._VALIDATORS, W, raising=False)
    yield
    SC._VALIDATORS.pop(W, None)


def _old(i, version="2.25", **extra):
    return {
        "WidgetID": ULID.format(i),
        "name": f"w{i}",
        "colour": "red",
        "_schema_version": version,
        **extra,
    }


# --- the schema layer ---------------------------------------------------------------------------


def test_an_old_widget_waits_for_the_release_and_only_the_release_upgrades_it(widgets):
    assert SC.bring_forward(_old("001"), W).status == SC.NEEDS_RELEASE_UPGRADE
    out = SC.release_upgrade(
        _old("001", "2.24"), W
    )  # a forward step, then the breaking one
    assert out.status == SC.UPGRADED and out.usable
    assert out.record["color"] == "red" and "colour" not in out.record
    assert out.record["_schema_version"] == "3.0"


def test_a_widget_the_upgrade_cannot_handle_is_invalid_not_guessed(widgets):
    rec = _old("001")
    del rec["colour"]
    out = SC.release_upgrade(rec, W)
    assert out.status == SC.INVALID and "KeyError" in out.detail


def test_a_breaking_step_with_no_upgrade_is_invalid(widgets, monkeypatch):
    monkeypatch.delitem(version_steps.UPGRADES, (W, "2.25", "3.0"))
    assert "has no upgrade" in SC.release_upgrade(_old("001"), W).detail


def test_a_current_widget_is_left_as_it_is(widgets):
    rec = {"WidgetID": ULID.format("001"), "color": "blue", "_schema_version": "3.0"}
    assert SC.release_upgrade(rec, W).status == SC.CURRENT


def test_pending_follows_the_recorded_state(widgets):
    assert upgrade_state.pending({}) == [(W, "2.25", "3.0")]
    done = upgrade_state.recorded({}, {W: "3.0"}, "abc")
    assert upgrade_state.pending(done) == []
    assert upgrade_state.pending(upgrade_state.recorded({}, {W: "2.25"}, "abc")) != []


# --- the release, end to end (moto) -------------------------------------------------------------


@pytest.fixture
def aws(monkeypatch, tmp_path):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    import scripts.phase_snapshot as ps

    monkeypatch.setattr(ps, "pipeline_tasks", lambda *a: [])
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        s3.put_bucket_versioning(
            Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"}
        )
        ddb = boto3.client("dynamodb", region_name=REGION)
        ddb.create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "cache_key", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "cache_key", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        from src.utils.storage import S3Storage

        table = boto3.resource("dynamodb", region_name=REGION).Table(TABLE)
        yield {
            "storage": S3Storage(BUCKET),
            "s3": s3,
            "table": table,
            "env": "dev",
            "bucket": BUCKET,
            "ecs": None,
            "report": str(tmp_path / "report.json"),
        }


def _put(s3, key, rec):
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(rec).encode())


def _get(s3, key):
    return json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())


def _hold_book(table, book):
    """A Phase 3 book held by the preflight (the queue row, deferred schema_upgrade)."""
    table.put_item(
        Item={"cache_key": pending_queue.row_key("enrich", book), "attempts": 1}
    )
    assert (
        pending_queue.defer(table, book, "schema_upgrade", "faux step due")
        == "schema_upgrade"
    )


def _run(a, apply=False):
    opts = {"apply": apply, "report": a["report"], "git_sha": "faux"}
    return SU.run_plan(a["storage"], opts, a)


def _report(a):
    return json.loads(open(a["report"]).read())


def test_the_whole_release_on_faux_widgets(widgets, aws, caplog):
    s3, storage, table = aws["s3"], aws["storage"], aws["table"]
    key = f"output/{W}/"
    _put(s3, key + "a.json", _old("00A", "2.24"))
    _put(s3, key + "b.json", _old("00B"))
    broken = _old("00C")
    del broken["colour"]
    _put(s3, key + "c.json", broken)
    current = {
        "WidgetID": ULID.format("00D"),
        "color": "blue",
        "_schema_version": "3.0",
    }
    _put(s3, key + "d.json", current)
    _put(s3, key + "index.json", {"not": "a record"})
    _hold_book(table, "Faux_Book")

    # 1. the deploy check refuses this code: the data has not had the breaking step
    assert SU.check(storage) == 1
    assert "schema_upgrade.check status=error" in caplog.text

    # 2. dry run: names what it would do and what it cannot, changes nothing
    assert _run(aws) == 1
    rep = _report(aws)
    assert rep["scanned"] == 4 and sorted(rep["to_upgrade"]) == [
        key + "a.json",
        key + "b.json",
    ]
    assert [b["key"] for b in rep["blocked"]] == [key + "c.json"]
    assert "colour" in _get(s3, key + "a.json")

    # 3. apply with one record it cannot upgrade: the others are upgraded, nothing is recorded,
    #    the book stays held
    assert _run(aws, apply=True) == 1
    assert _get(s3, key + "a.json")["color"] == "red"
    assert _get(s3, key + "a.json")["_schema_version"] == "3.0"
    assert upgrade_state.read_state(storage) == {}
    assert pending_queue.runnable_books(table, "enrich") == []
    assert "schema_upgrade.incomplete" in caplog.text

    # the overwritten record is still recoverable: the bucket kept its previous version
    versions = s3.list_object_versions(Bucket=BUCKET, Prefix=key + "a.json")["Versions"]
    assert len(versions) == 2

    # 4. the operator fixes the record; re-running finishes, records, and releases the book
    _put(s3, key + "c.json", _old("00C"))
    assert _run(aws, apply=True) == 0
    rep = _report(aws)
    assert rep["to_upgrade"] == [
        key + "c.json"
    ]  # idempotent: a and b were not touched again
    assert rep["resumed"] == ["Faux_Book"]
    assert upgrade_state.pending(upgrade_state.read_state(storage)) == []
    assert pending_queue.runnable_books(table, "enrich") == ["Faux_Book"]
    assert _get(s3, key + "d.json") == current

    # 5. now the deploy check passes, and a re-run has nothing to do
    assert SU.check(storage) == 0
    assert _run(aws, apply=True) == 0


def test_apply_is_refused_on_an_unversioned_bucket(widgets, aws):
    aws["s3"].put_bucket_versioning(
        Bucket=BUCKET, VersioningConfiguration={"Status": "Suspended"}
    )
    _put(aws["s3"], f"output/{W}/a.json", _old("00A"))
    with pytest.raises(SystemExit, match="not versioned"):
        _run(aws, apply=True)
    assert "colour" in _get(aws["s3"], f"output/{W}/a.json")


def test_apply_is_refused_while_a_pipeline_task_runs(widgets, aws, monkeypatch):
    import scripts.phase_snapshot as ps

    monkeypatch.setattr(ps, "pipeline_tasks", lambda *a: ["arn:task/1"])
    _put(aws["s3"], f"output/{W}/a.json", _old("00A"))
    with pytest.raises(ps.ResetError, match="pipeline task"):
        _run(aws, apply=True)


def test_with_no_breaking_step_nothing_is_due(aws):
    """Today's real code: no breaking step, so the check passes and the release has nothing to do."""
    assert version_steps.breaking_steps() == []
    assert SU.check(aws["storage"]) == 0
    assert _run(aws, apply=True) == 0


# --- the held book (pending_queue) and the phase preflight --------------------------------------


def test_a_schema_upgrade_hold_is_kept_until_the_release_resumes_it(aws):
    table = aws["table"]
    _hold_book(table, "Faux_Book")
    assert pending_queue.runnable_books(table, "enrich") == []
    assert pending_queue.resume_cause(table, "schema_upgrade") == ["Faux_Book"]
    assert pending_queue.runnable_books(table, "enrich") == ["Faux_Book"]
    with pytest.raises(ValueError):
        pending_queue.resume_cause(table, "funding")  # not a held cause


@pytest.fixture
def entry(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    import ecs_entrypoint as E

    calls = {}
    monkeypatch.setattr(
        E,
        "_alert_phase_stopped",
        lambda ev, note, **k: calls.update(event=ev, note=note),
    )
    monkeypatch.setattr(E, "_queue_followup", lambda cause, reason: f"[{cause}]")

    def stop():
        raise SystemExit(0)

    monkeypatch.setattr(E, "_exit_before_work", stop)
    return E, calls


def test_the_preflight_holds_the_phase_while_the_step_is_due(
    widgets, entry, monkeypatch
):
    E, calls = entry
    monkeypatch.setattr(upgrade_state, "read_state", lambda storage: {})
    with pytest.raises(SystemExit):
        E._preflight_schema_upgrade()
    assert calls["event"] == "schema_upgrade_pending"
    assert (
        "test_widgets 2.25 -> 3.0" in calls["note"]
        and "[schema_upgrade]" in calls["note"]
    )
    assert upgrade_state.UPGRADE_COMMAND in calls["note"]


def test_the_preflight_fails_closed_when_the_record_is_unreadable(
    widgets, entry, monkeypatch
):
    E, calls = entry

    def boom(storage):
        raise ValueError("x")

    monkeypatch.setattr(upgrade_state, "read_state", boom)
    with pytest.raises(SystemExit):
        E._preflight_schema_upgrade()
    assert "unreadable" in calls["note"]


def test_the_preflight_passes_once_upgraded_and_reads_nothing_with_no_breaking_step(
    widgets, entry, monkeypatch
):
    E, calls = entry
    monkeypatch.setattr(
        upgrade_state,
        "read_state",
        lambda s: upgrade_state.recorded({}, {W: "3.0"}, "x"),
    )
    E._preflight_schema_upgrade()
    monkeypatch.setattr(version_steps, "_BREAKING", frozenset())
    monkeypatch.setattr(upgrade_state, "read_state", lambda s: pytest.fail("read"))
    E._preflight_schema_upgrade()
    assert calls == {}


def test_the_write_guard_checks_the_faux_entity_too(widgets, aws):
    """So the end-to-end test proves the upgraded widgets pass the real write guard, not a bypass."""
    bad = {"WidgetID": ULID.format("00E"), "_schema_version": "3.0"}  # color missing
    aws["storage"].write_json(f"output/{W}/e.json", bad)
    assert not aws["storage"].exists(f"output/{W}/e.json")


def test_the_deploy_runs_the_check_and_stops_on_it():
    from pathlib import Path

    text = Path("scripts/deploy_all.sh").read_text()
    line = next(x for x in text.splitlines() if "schema_upgrade.py check" in x)
    assert "|| {" in line and "exit 1" in line


# --- review fixes (2026-11-26) ------------------------------------------------------------------


def test_apply_refuses_before_reading_anything_while_a_task_runs(
    widgets, aws, monkeypatch
):
    import scripts.phase_snapshot as ps

    monkeypatch.setattr(ps, "pipeline_tasks", lambda *a: ["arn:task/1"])
    monkeypatch.setattr(SU, "plan", lambda *a: pytest.fail("read the records"))
    monkeypatch.setattr(
        upgrade_state, "read_state", lambda s: pytest.fail("read the state")
    )
    with pytest.raises(ps.ResetError):
        _run(aws, apply=True)


@pytest.mark.parametrize(
    "entities",
    [
        {W: {"through": "999"}},  # would compare past every step
        {W: {"through": 3}},
        {W: {"through": "2.99"}},  # a version test_widgets never had
        {W: {"through": ["3.0"]}},
        {W: "3.0"},
        {"no_such_entity": {"through": "3.0"}},
    ],
)
def test_a_forged_or_damaged_state_never_passes(widgets, aws, caplog, entities):
    _put(aws["s3"], upgrade_state.STATE_KEY, {"entities": entities})
    with pytest.raises(ValueError):
        upgrade_state.read_state(aws["storage"])
    assert SU.check(aws["storage"]) == 1
    assert "cannot be read or is not a valid upgrade record" in caplog.text


def test_an_unreadable_state_is_not_taken_as_never_written(widgets):
    class Denied:
        def read_json(self, key):
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")

    with pytest.raises(Exception, match="AccessDenied"):
        upgrade_state.read_state(Denied())
    assert SU.check(Denied()) == 1


def test_a_state_write_that_did_not_land_keeps_the_books_held(
    widgets, aws, monkeypatch
):
    _put(aws["s3"], f"output/{W}/a.json", _old("00A"))
    _hold_book(aws["table"], "Faux_Book")
    real = aws["storage"].write_json
    monkeypatch.setattr(
        aws["storage"],
        "write_json",
        lambda k, d: None if k == upgrade_state.STATE_KEY else real(k, d),
    )
    with pytest.raises(SystemExit, match="did not record it"):
        _run(aws, apply=True)
    assert pending_queue.runnable_books(aws["table"], "enrich") == []


def test_books_left_held_are_released_by_a_later_apply(widgets, aws):
    """A book held while the record was unreadable, or not resumed by an earlier run, is released
    by the next --apply even though nothing is due any more."""
    _put(
        aws["s3"], upgrade_state.STATE_KEY, upgrade_state.recorded({}, {W: "3.0"}, "x")
    )
    _hold_book(aws["table"], "Faux_Book")
    assert _run(aws) == 0  # a dry run releases nothing
    assert pending_queue.runnable_books(aws["table"], "enrich") == []
    assert _run(aws, apply=True) == 0
    assert pending_queue.runnable_books(aws["table"], "enrich") == ["Faux_Book"]


def test_a_record_written_by_old_code_during_the_run_stops_the_recording(
    widgets, aws, monkeypatch
):
    s3 = aws["s3"]
    _put(s3, f"output/{W}/a.json", _old("00A"))
    real = SU.apply_upgrades

    def and_old_code_writes(storage, upgrade):
        out = real(storage, upgrade)
        _put(s3, f"output/{W}/late.json", _old("00Z"))  # an old task, mid-run
        return out

    monkeypatch.setattr(SU, "apply_upgrades", and_old_code_writes)
    assert _run(aws, apply=True) == 1
    assert _report(aws)["left_after_apply"] == [f"output/{W}/late.json"]
    assert upgrade_state.read_state(aws["storage"]) == {}
    monkeypatch.setattr(SU, "apply_upgrades", real)
    assert _run(aws, apply=True) == 0  # the re-run upgrades it and records
    assert upgrade_state.pending(upgrade_state.read_state(aws["storage"])) == []

"""The daily OpenSERP capability test and its human go / no-go (owner 2026-12-14).

"promote only if a human says go"; "it should output a report of failures with a human go/no go";
"report needs to be seen in email or slack or both"; "a regression test against the active
OpenSerp, as search engines adjust existing versions may have similar or worse issues"; image
searches "highly specific in all cases".

scripts/openserp_updater/update.py tests every engine, text and image, on the live image and a
candidate; src/utils/openserp_engines.py holds the decision; every pipeline search sends the
approved engines (openserp_enrichment._query_params).
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_openserp_updater import _rows, _template

import tests.test_openserp_updater as tu

ROOT = Path(__file__).resolve().parent.parent
up = tu.up  # the same module the ``calls`` fixture patches
calls = tu.calls  # the updater tests' fake run / aws fixture


def _good(query):
    return _rows(*[up.distinctive_word(query)] * 3)


def _all_good():
    return {
        kind: {e: {q: _good(q) for q in up.QUERIES[kind]} for e in up.ENGINES}
        for kind in up.KINDS
    }


# --- what is tested, and the verdict -----------------------------------------------------------


def test_every_image_query_is_specific_and_judged_by_its_subject():
    for q in up.IMAGE_PROBE_QUERIES:
        word = up.distinctive_word(q)
        assert word and len(q.split()) >= 4, q  # subject + context, never a bare name
    assert {up.distinctive_word(q) for q in up.IMAGE_PROBE_QUERIES} == {
        "bastogne",
        "sherman",
        "mcauliffe",
    }


def test_an_image_answer_is_on_topic_by_its_page_too():
    q = up.IMAGE_PROBE_QUERIES[0]
    rows = [
        {"title": "photo", "source": {"page_url": "https://x.example/bastogne-1944"}}
    ] * 3
    assert up.on_topic(q, rows)


def test_the_verdict_names_the_first_problem_and_what_the_engine_returned():
    res = _all_good()
    q = up.QUERIES["image"][0]
    res["image"]["duckduckgo"][q] = []
    res["search"]["google"][up.QUERIES["search"][1]] = _rows("Cookie consent", "a", "b")
    del res["image"]["ecosia"][up.QUERIES["image"][2]]  # never asked: no time left
    v = up.verdict(res)
    assert v["image"]["duckduckgo"].endswith("(got 0 rows)")
    assert "'Cookie consent'" in v["search"]["google"]
    assert v["image"]["ecosia"].startswith("not tested")
    assert v["image"]["bing"] == "" and v["search"]["bing"] == ""


def test_disabled_engines_are_never_proposed_but_said_when_they_answer():
    v = up.verdict(_all_good())
    proposed = up.proposed_engines(v)
    for kind in up.KINDS:
        assert not set(proposed[kind]) & set(up.DISABLED_ENGINES)
    assert up.recovered_engines(v) == list(up.DISABLED_ENGINES)


def _fail(res, kind, engine):
    res[kind][engine] = {up.QUERIES[kind][0]: []}  # asked, answered nothing


def test_no_go_when_a_kind_has_no_engine_or_the_candidate_loses_one():
    good = up.verdict(_all_good())
    assert up.recommendation(good, None) == ("go", [])
    res = _all_good()
    for e in up.ENGINES:
        _fail(res, "image", e)
    rec, why = up.recommendation(None, up.verdict(res))
    assert rec == "no-go" and "no working image engine" in why
    lost = _all_good()
    _fail(lost, "search", "bing")
    rec, why = up.recommendation(good, up.verdict(lost))
    assert rec == "no-go" and why == ["the candidate lost search/bing"]


def test_the_live_image_is_regression_tested_against_what_was_approved():
    res = _all_good()
    _fail(res, "image", "bing")
    v = up.verdict(res)
    assert up.live_losses(v, {"image": ["bing"], "search": ["google"]}) == [
        "image/bing"
    ]
    assert up.live_losses(v, {}) == []  # nothing approved yet: nothing lost
    res["image"][
        "bing"
    ] = {}  # never asked (no time left): untested, never a regression
    v = up.verdict(res)
    assert up.live_losses(v, {"image": ["bing"]}) == []
    assert up.untested(v) == ["image/bing"]


# --- the probe ---------------------------------------------------------------------------------


def _probe(monkeypatch, answer, seconds=3600.0):
    asked = []

    def search(base, engine, query, kind="search"):
        asked.append((kind, engine, query))
        return answer(kind, engine, query, asked.count((kind, engine, query)))

    monkeypatch.setattr(up, "search", search)
    monkeypatch.setattr(up.time, "sleep", lambda s: None)
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    monkeypatch.setattr(up, "_remaining", lambda: 99999.0)
    return up.probe("http://probe", seconds), asked


def test_a_failing_engine_kind_stops_after_one_retry(monkeypatch):
    def answer(kind, engine, query, n):
        return [] if (engine, kind) == ("google", "image") else _good(query)

    res, asked = _probe(monkeypatch, answer)
    first = up.QUERIES["image"][0]
    assert asked.count(("image", "google", first)) == 2  # asked, then once more
    assert not any(a[:2] == ("image", "google") and a[2] != first for a in asked)
    assert up._probe_retries == {"asked": 1, "recovered": 0}
    v = up.verdict(res)
    assert v["image"]["google"] and not v["search"]["google"]
    assert {a[0] for a in asked} == {"search", "image"}  # both endpoints


def test_a_consent_page_on_the_first_request_recovers_on_the_retry(monkeypatch):
    def answer(kind, engine, query, n):
        return [] if n == 1 and engine == "bing" else _good(query)

    res, _ = _probe(monkeypatch, answer)
    assert not up.verdict(res)["search"]["bing"]


def test_out_of_time_leaves_the_rest_not_tested(monkeypatch):
    res, asked = _probe(monkeypatch, lambda *a: [], seconds=10.0)
    assert asked == []
    assert all(v.startswith("not tested") for v in up.verdict(res)["search"].values())


def test_the_search_url_picks_the_kind(monkeypatch):
    seen = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"[]"

    monkeypatch.setattr(up, "_remaining", lambda: 999.0)
    monkeypatch.setattr(
        up.urllib.request,
        "urlopen",
        lambda url, timeout: seen.append((url, timeout)) or _Resp(),
    )
    up.search("http://h", "bing", "Bastogne 1944", "image")
    assert (
        seen[0][0].startswith("http://h/bing/image?")
        and seen[0][1] == up.SEARCH_TIMEOUT_S
    )


# --- the report --------------------------------------------------------------------------------


def _report(current=None, candidate=None, cand=None, approved=None):
    return up.report_text(
        "2026-12-14",
        current,
        candidate,
        cand,
        approved or {},
        "CACHE_TABLE=t python3 scripts/approve_openserp_engines.py",
        "s3://b/output/review/openserp_capabilities/2026-12-14.md",
    )


def test_the_decision_and_report_link_come_before_slacks_8000_characters():
    res = {k: {e: {} for e in up.ENGINES} for k in up.KINDS}
    for kind in up.KINDS:
        for e in up.ENGINES:
            res[kind][e] = {up.QUERIES[kind][0]: _rows(*["x" * 300] * 10)}
    cand = {"version": "v1-wwii-abc", "digest": "sha256:" + "a" * 64, "head": "abc"}
    text = _report(up.verdict(res), up.verdict(res), cand)
    head = text[:8000]
    assert "--go" in head and "--no-go" in head and "Full report: s3://" in head
    assert "openserp/commit/abc" in head  # the source to look at before --go
    assert "Failures:" in text and text.index("Action:") < text.index("Failures:")


def test_untrusted_titles_cannot_carry_slack_markup_into_the_report():
    res = _all_good()
    res["search"]["bing"][up.QUERIES["search"][0]] = _rows(
        "<!channel> <x|y> & z", "b", "c"
    )
    text = _report(up.verdict(res))
    assert "<!channel>" not in text and "<x|y>" not in text


def test_a_live_regression_leads_the_report():
    res = _all_good()
    _fail(res, "image", "bing")
    text = _report(up.verdict(res), approved={"image": ["bing"]})
    assert text.splitlines()[1].startswith(
        "REGRESSION: the live image no longer answers approved image/bing"
    )


# --- staging: never promoted without a person -------------------------------------------------


def test_a_candidate_is_staged_under_its_version_only(calls, monkeypatch, tmp_path):
    monkeypatch.setattr(up, "write_deploy_key", lambda home: tmp_path / "key")
    monkeypatch.setattr(up, "ecr_digest", lambda repo, tag: "sha256:" + "c" * 64)
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    cand = up.stage_candidate(
        "openserp-candidate", tmp_path, "wwii/v0.8.22", "v0.8.22", []
    )
    pushes = [c for c in calls.run if c[:2] in (["git", "push"], ["docker", "push"])]
    assert pushes[0][:2] == ["git", "push"]  # provenance first
    tags = [c[-1].rsplit(":", 1)[-1] for c in pushes if c[:2] == ["docker", "push"]]
    assert tags == [cand["version"]] and cand["version"].startswith("v0.8.22-wwii-")
    assert not any(t in ("dev-latest", "latest") for t in tags)
    assert not [
        c for c in calls.aws if c[:2] == ["ecr", "put-image"]
    ]  # no retag either
    assert cand["digest"].startswith("sha256:") and cand["head"].startswith("deadbeef")


def test_a_candidate_staged_this_week_is_reused_not_rebuilt(monkeypatch, tmp_path):
    monkeypatch.setenv("ECR_REPO_NAME", "wwii-openserp")
    monkeypatch.setenv("ECR_REPO_URI", "1.dkr/wwii-openserp")
    monkeypatch.setattr(up, "clone", lambda w: (tmp_path, "v0.8.23", "v0.8.22"))
    monkeypatch.setattr(up, "rebase", lambda *a: ("wwii/v0.8.23", "v0.8.23", []))
    monkeypatch.setattr(up, "refresh_base_pins", lambda r: [])
    monkeypatch.setattr(up, "_git", lambda *a: "deadbeef" * 5)
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    version = up.version_tag("v0.8.23", "deadbeef" * 5)
    today = up._dt.datetime.now(up._dt.timezone.utc).isoformat()
    details = {
        up.DEV_TAG: {
            "imageTags": ["v0.8.22-wwii-old", up.DEV_TAG],
            "imagePushedAt": today,
        },
        version: {
            "imageTags": [version],
            "imagePushedAt": today,
            "imageDigest": "sha256:" + "d" * 64,
        },
    }
    monkeypatch.setattr(
        up, "_image_details", lambda tag=up.DEV_TAG: details.get(tag, {})
    )
    monkeypatch.setattr(up, "build_and_check", lambda *a: pytest.fail("rebuilt"))
    cand = up.build_if_new(tmp_path)
    assert cand["image"] == "1.dkr/wwii-openserp@sha256:" + "d" * 64
    details[up.DEV_TAG] = details[version] | {"imageTags": [version, up.DEV_TAG]}
    assert up.build_if_new(tmp_path) is None  # approved: dev-latest is it


# --- the proposal and its alerts ---------------------------------------------------------------


@pytest.fixture
def table(calls):
    """A fake cache table behind the aws CLI's get-item / update-item (with its condition)."""
    rows = {}

    def get(args):
        key = json.loads(args[args.index("--key") + 1])["cache_key"]["S"]
        row = rows.get(key)
        return {"Item": {k: {"S": v} for k, v in row.items()}} if row else {}

    def update(args):
        key = json.loads(args[args.index("--key") + 1])["cache_key"]["S"]
        names = json.loads(args[args.index("--expression-attribute-names") + 1])
        raw = json.loads(args[args.index("--expression-attribute-values") + 1])
        vals = {k: v["S"] for k, v in raw.items()}
        row = dict(rows.get(key, {}))
        if "--condition-expression" in args:
            for term in args[args.index("--condition-expression") + 1].split(" AND "):
                n, v = term.split(" = ")
                if row.get(names[n]) != vals[v]:
                    raise up.AwsError("cond", "ConditionalCheckFailedException")
        expr = args[args.index("--update-expression") + 1][len("SET ") :]
        for part in expr.split(", "):
            n, v = part.split(" = ")
            row[names[n]] = vals[v]
        rows[key] = {**row, "cache_key": key}
        return {}

    calls.answers["dynamodb get-item"] = get
    calls.answers["dynamodb update-item"] = update
    return SimpleNamespace(rows=rows, calls=calls)


ENG = {"search": ["bing", "ecosia"], "image": ["bing"]}
CAND = {
    "repo": "wwii-openserp",
    "version": "v1-wwii-abc",
    "digest": "sha256:" + "e" * 64,
    "head": "abc",
    "image": "x",
}


def _alerts(table):
    return [c for c in table.calls.aws if c[0] == "ALERT"]


def _approve(table, engines):
    table.rows[up.APPROVED_KEY] = {
        "cache_key": up.APPROVED_KEY,
        "engines": json.dumps(engines),
    }


def test_a_new_proposal_is_written_then_alerted_once(table):
    assert up.propose(ENG, CAND, "go", "s3://r", "REPORT") == "alerted"
    row = table.rows[up.PROPOSAL_KEY]
    assert row["status"] == "pending" and row["alerted_at"]
    assert json.loads(row["candidate"])["digest"] == CAND["digest"]
    assert "image" not in json.loads(
        row["candidate"]
    )  # the build's local tag is not kept
    assert _alerts(table)[0][2] == "REPORT"  # the whole report is the alert body
    assert up.propose(ENG, CAND, "go", "s3://r", "REPORT").startswith("unchanged")
    assert len(_alerts(table)) == 1


def test_a_pending_proposal_is_reminded_after_a_week_with_todays_report(table):
    up.propose(ENG, CAND, "go", "s3://day1", "R")
    table.rows[up.PROPOSAL_KEY]["alerted_at"] = "2026-01-01T00:00:00Z"
    assert up.propose(ENG, CAND, "go", "s3://day8", "R") == "alerted"
    assert "still waiting" in _alerts(table)[-1][1]
    assert table.rows[up.PROPOSAL_KEY]["report"] == "s3://day8"


def test_a_rejected_proposal_is_not_alerted_again(table):
    up.propose(ENG, CAND, "go", "s3://r", "R")
    table.rows[up.PROPOSAL_KEY].update(
        status="rejected", alerted_at="2026-01-01T00:00:00Z"
    )
    assert up.propose(ENG, CAND, "go", "s3://r", "R") == "unchanged_rejected"
    assert len(_alerts(table)) == 1


def test_nothing_to_decide_when_the_approved_engines_still_pass(table):
    _approve(table, ENG)
    table.rows[up.PROPOSAL_KEY] = {
        "cache_key": up.PROPOSAL_KEY,
        "status": "pending",
        "fingerprint": "old",
    }
    assert up.propose(dict(ENG), None, "go", "s3://r", "R") == "none_needed"
    assert table.rows[up.PROPOSAL_KEY]["status"] == "superseded" and not _alerts(table)


def test_a_decision_made_meanwhile_is_never_overwritten(table, monkeypatch):
    up.propose(ENG, CAND, "go", "s3://r", "R")
    table.rows[up.PROPOSAL_KEY]["alerted_at"] = "2026-01-01T00:00:00Z"
    real_get = up._ddb_get

    def get_then_decide(
        key,
    ):  # the person runs --no-go right after the updater read the row
        row = real_get(key)
        table.rows[up.PROPOSAL_KEY]["status"] = "rejected"
        return row

    monkeypatch.setattr(up, "_ddb_get", get_then_decide)
    assert up.propose(ENG, CAND, "go", "s3://r", "R") == "decided_meanwhile"
    assert table.rows[up.PROPOSAL_KEY]["status"] == "rejected"
    assert len(_alerts(table)) == 1


def test_a_new_proposal_never_replaces_one_decided_meanwhile(table, monkeypatch):
    up.propose(ENG, CAND, "go", "s3://r", "R")
    real_get = up._ddb_get

    def get_then_decide(key):
        row = real_get(key)
        table.rows[up.PROPOSAL_KEY]["status"] = "approved"
        return row

    monkeypatch.setattr(up, "_ddb_get", get_then_decide)
    other = {"search": ["bing"], "image": ["bing"]}
    assert up.propose(other, None, "go", "s3://r", "R") == "decided_meanwhile"
    assert table.rows[up.PROPOSAL_KEY]["status"] == "approved"


def test_a_no_go_is_reopened_when_an_approved_engine_stays_lost(table):
    lost = ["image/bing"]
    up.propose(ENG, None, "go", "s3://r", "R", lost)
    table.rows[up.PROPOSAL_KEY].update(status="rejected", decided_at=up._now_iso())
    assert up.propose(ENG, None, "go", "s3://r", "R", lost) == "unchanged_rejected"
    table.rows[up.PROPOSAL_KEY]["decided_at"] = "2026-01-01T00:00:00Z"
    assert up.propose(ENG, None, "go", "s3://r", "R", lost) == "alerted"
    assert table.rows[up.PROPOSAL_KEY]["status"] == "pending"
    assert _alerts(table)[-1][1].startswith("OpenSERP regression: live lost image/bing")


def test_a_failed_alert_is_sent_again_on_the_next_run(table, monkeypatch):
    def boom(s, b):
        raise RuntimeError("sns")

    monkeypatch.setattr(up, "alert", boom)
    with pytest.raises(RuntimeError):
        up.propose(ENG, CAND, "go", "s3://r", "R")
    assert table.rows[up.PROPOSAL_KEY]["alerted_at"] == ""  # written first, not marked
    sent = []
    monkeypatch.setattr(up, "alert", lambda s, b: sent.append(s))
    assert up.propose(ENG, CAND, "go", "s3://r", "R") == "alerted" and sent


def test_no_test_while_phase3_shares_the_nat_and_a_week_of_none_is_said(
    table, monkeypatch
):
    monkeypatch.setattr(up, "phase3_running", lambda: True)
    monkeypatch.setattr(up, "probe_image", lambda *a: pytest.fail("tested in Phase 3"))
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    up.assess(None)
    assert not _alerts(table) and table.rows[up.PROPOSAL_KEY]["first_untested_at"]
    # never tested at all: counted from the first day without a test
    table.rows[up.PROPOSAL_KEY]["first_untested_at"] = "2026-01-01T00:00:00Z"
    up.assess(None)
    assert _alerts(table)[0][1] == "OpenSERP capability test not completed"


def _assess_env(table, monkeypatch, results):
    monkeypatch.setattr(up, "phase3_running", lambda: False)
    monkeypatch.setattr(up, "ecr_digest", lambda repo, tag: "sha256:" + "f" * 64)
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    tested, puts = [], []
    monkeypatch.setattr(
        up, "probe_image", lambda image, s: tested.append(image) or results()
    )
    table.calls.answers["s3api put-object"] = (
        lambda args: puts.append(args[args.index("--key") + 1]) or {}
    )
    return tested, puts


def test_assess_tests_the_live_image_first_reports_to_s3_and_proposes(
    table, monkeypatch
):
    tested, puts = _assess_env(table, monkeypatch, _all_good)
    up.assess(dict(CAND))
    live = "1.dkr.ecr.us-east-1.amazonaws.com/wwii-openserp@sha256:" + "f" * 64
    assert tested == [live, "x"]  # the regression test first: never the one starved
    day = up._dt.date.today().isoformat()
    assert puts == [f"{up.REPORT_PREFIX}/{day}.md", f"{up.REPORT_PREFIX}/{day}.json"]
    row = table.rows[up.PROPOSAL_KEY]
    assert row["status"] == "pending" and row["tested_at"]
    assert row["report"] == f"s3://dev-wwii-data/{up.REPORT_PREFIX}/{day}.md"
    enabled = ["google", "bing", "duckduckgo", "ecosia"]
    assert json.loads(row["engines"]) == {"search": enabled, "image": enabled}


def test_a_partial_test_proposes_nothing(table, monkeypatch):
    def partial():
        res = _all_good()
        res["image"]["ecosia"] = {}  # ran out of time
        return res

    _assess_env(table, monkeypatch, partial)
    up.assess(None)
    row = table.rows[up.PROPOSAL_KEY]
    assert "status" not in row and "tested_at" not in row and row["first_untested_at"]
    assert not _alerts(table)


def test_a_live_loss_is_proposed_only_when_seen_twice(table, monkeypatch):
    _approve(table, {"search": ["bing"], "image": ["bing"]})

    def lost_bing_images():
        res = _all_good()
        _fail(res, "image", "bing")
        return res

    _assess_env(table, monkeypatch, lost_bing_images)
    up.assess(None)
    assert not _alerts(table)
    assert table.rows[up.PROPOSAL_KEY]["last_seen"]
    up.assess(None)
    assert _alerts(table)[0][1].startswith("OpenSERP regression: live lost image/bing")


def test_a_report_that_cannot_be_written_still_alerts(table, monkeypatch):
    _assess_env(table, monkeypatch, _all_good)
    table.calls.answers["s3api put-object"] = up.AwsError("denied", "AccessDenied")
    up.assess(dict(CAND))  # a new build: proposed at once
    assert _alerts(table)
    assert table.rows[up.PROPOSAL_KEY]["report"].startswith("not written")


def test_a_gained_engine_is_proposed_only_when_seen_twice(table, monkeypatch):
    _approve(table, {"search": ["bing"], "image": ["bing"]})
    _assess_env(
        table, monkeypatch, _all_good
    )  # google, duckduckgo, ecosia answer today
    up.assess(None)
    assert not _alerts(table)  # one lucky day is not a change
    up.assess(None)
    assert _alerts(table)[0][1].startswith("OpenSERP go/no-go")


def test_the_not_completed_alert_repeats_weekly_not_daily(table, monkeypatch):
    monkeypatch.setattr(up, "phase3_running", lambda: True)
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    table.rows[up.PROPOSAL_KEY] = {
        "cache_key": up.PROPOSAL_KEY,
        "tested_at": "2026-01-01T00:00:00Z",
    }
    up.assess(None)
    up.assess(None)
    assert len(_alerts(table)) == 1


def test_every_step_runs_with_its_own_budget_even_when_the_build_fails(monkeypatch):
    sent, ran = [], []
    monkeypatch.setattr(up, "alert", lambda subject, body: sent.append(subject))
    monkeypatch.setattr(
        up,
        "build_if_new",
        lambda work: (_ for _ in ()).throw(up.UpdaterError("build failed", "x")),
    )
    monkeypatch.setattr(
        up, "assess", lambda cand: ran.append(("assess", cand, up._budget_s))
    )
    monkeypatch.setattr(
        up, "ensure_dev_runs_latest", lambda: ran.append(("restart", up._budget_s))
    )
    monkeypatch.setattr(up, "release_nat_lease", lambda: None)
    assert up.main() == 1
    assert ran == [
        ("assess", None, float(up.MATRIX_BUDGET_S)),
        ("restart", float(up.RESTART_BUDGET_S)),
    ]
    assert len(sent) == 1


# --- infrastructure ----------------------------------------------------------------------------


def test_the_build_timeout_holds_every_step_and_the_lease_outlives_queue_and_run():
    from lambda_handlers import openserp_updater_launcher as launcher

    project = _template("openserp_updater.yaml")["Resources"]["UpdaterProject"][
        "Properties"
    ]
    budgets = up.DEADLINE_S + up.MATRIX_BUDGET_S + up.RESTART_BUDGET_S
    assert budgets <= project["TimeoutInMinutes"] * 60
    queue_and_run = (
        project["TimeoutInMinutes"] + project["QueuedTimeoutInMinutes"]
    ) * 60
    assert launcher.LEASE_TTL_S > queue_and_run


def test_the_updater_may_write_only_the_proposal_and_its_reports():
    t = _template("openserp_updater.yaml")
    st = {
        s["Sid"]: s
        for s in t["Resources"]["UpdaterRole"]["Properties"]["Policies"][0][
            "PolicyDocument"
        ]["Statement"]
    }
    write = st["EngineProposalWrite"]
    assert write["Action"] == "dynamodb:UpdateItem"  # conditioned updates only
    assert write["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"] == [
        up.PROPOSAL_KEY
    ]
    assert st["EngineProposal"]["Action"] == "dynamodb:GetItem"
    assert st["CapabilityReports"]["Resource"]["Sub"].endswith(f"/{up.REPORT_PREFIX}/*")
    env = {
        e["Name"]: e["Value"]
        for e in t["Resources"]["UpdaterProject"]["Properties"]["Environment"][
            "EnvironmentVariables"
        ]
    }
    assert env["DATA_BUCKET"] == {"Ref": "DataBucketName"}
    main = _template("main.yaml")["Resources"]["OpenSerpUpdaterStack"]["Properties"][
        "Parameters"
    ]
    assert "DataBucketName" in main


def test_no_task_or_lambda_role_may_write_the_engine_rows_and_workers_may_read_the_approval():
    iam = (ROOT / "cloudformation" / "iam.yaml").read_text()
    assert (
        iam.count("- openserp_engines#*") == 2
    )  # ECS task role + Lambda role deny lists
    res = _template("iam.yaml")["Resources"]
    worker = res["OpenSerpWorkerTaskRole"]["Properties"]["Policies"][0][
        "PolicyDocument"
    ]["Statement"]
    read = [s for s in worker if s.get("Sid") == "ApprovedEngines"][0]
    assert read["Action"] == "dynamodb:GetItem"
    assert read["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"] == [
        "openserp_engines#approved"
    ]


def test_the_row_keys_match_between_the_updater_and_the_pipeline():
    from src.utils import openserp_engines as oe

    assert (up.APPROVED_KEY, up.PROPOSAL_KEY) == (oe.APPROVED_KEY, oe.PROPOSAL_KEY)
    assert tuple(up.KINDS) == oe.KINDS and set(up.ENGINES) == set(oe.KNOWN_ENGINES)

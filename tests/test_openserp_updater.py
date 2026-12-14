"""The OpenSERP updater (owner 2026-12-12: "openserp should be updated continuously", option B).

Its decisions and side effects (scripts/openserp_updater/update.py) and its infrastructure, all in
CloudFormation (cloudformation/openserp_updater.yaml; owner: "make sure all AWS steps are in the
CloudFormation"): dev's OpenSERP runs ECR ``dev-latest``, moved only by the updater; prod keeps the
deploy's pinned digest of ``latest``, which the updater never moves.
"""

import datetime as dt
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "openserp_update", ROOT / "scripts" / "openserp_updater" / "update.py"
)
up = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(up)


class _CfnLoader(yaml.SafeLoader):
    pass


def _tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


_CfnLoader.add_multi_constructor("!", _tag)


def _template(name):
    return yaml.load((ROOT / "cloudformation" / name).read_text(), Loader=_CfnLoader)


# --- decisions ------------------------------------------------------------------------------


def test_the_latest_release_is_the_highest_version_not_the_newest_name():
    assert (
        up.latest_release(["v0.8.9", "v0.8.22", "v0.8.3", "0.3.1", "v0.9.0-rc1"])
        == "v0.8.22"
    )
    assert up.latest_release(["main"]) is None
    assert up.newer("v0.8.23", "v0.8.22") and not up.newer("v0.8.22", "v0.8.22")


def test_our_release_is_read_from_the_newest_wwii_branch():
    assert up.our_release(["main", "wwii/v0.8.12", "wwii/v0.8.22", "dev"]) == "v0.8.22"


@pytest.mark.parametrize(
    "query, word",
    [
        ("John W. Merrill Lt. Col. USA World War II military service", "merrill"),
        ("Audie Murphy WWII Medal of Honor soldier", "murphy"),
        ("Carl Spaatz WWII general biography", "spaatz"),
        ("Anthony McAuliffe 101st Airborne Bastogne", "mcauliffe"),
    ],
)
def test_the_probe_judges_by_the_subjects_name(query, word):
    assert up.distinctive_word(query) == word


def _rows(*titles):
    return [{"title": t, "description": ""} for t in titles]


def test_first_word_junk_is_off_topic_and_a_real_answer_is_on_topic():
    q = "Carl Spaatz WWII general biography"
    junk = _rows(
        "Carl-bot Dashboard", "Carl (name) - Wikipedia", "Dungeon Crawler Carl"
    )
    good = _rows(
        "Carl Spaatz - Wikipedia", "General Carl A. Spaatz", "Spaatz | Britannica"
    )
    assert not up.on_topic(q, junk) and up.on_topic(q, good)
    assert not up.on_topic(q, good[:2])  # fewer than MIN_ROWS rows


def test_healthy_needs_google_and_duckduckgo_and_reports_recovered_engines():
    good = {q: _rows(*[up.distinctive_word(q)] * 3) for q in up.PROBE_QUERIES}
    results = {
        "google": good,
        "duckduckgo": good,
        "bing": good,  # enabled again (2026-12-13): no longer probed as a disabled engine
        "yandex": good,
        "baidu": {},
    }
    healthy, problems, recovered = up.probe_verdict(results)
    assert healthy and problems == [] and recovered == ["yandex"]
    results["duckduckgo"] = {}
    healthy, problems, _ = up.probe_verdict(results)
    assert not healthy and len(problems) == len(up.PROBE_QUERIES)


def test_pins_are_refreshed_and_an_unreadable_digest_is_said():
    old, new = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    text = (
        f"FROM --platform=$BUILDPLATFORM golang:1.26-bookworm@{old} AS build\n"
        f"FROM chromedp/headless-shell:stable@{old}\nRUN true\n"
    )
    out, changes, unknown = up.refresh_pins(
        text, lambda ref: new if "headless" in ref else ""
    )
    assert f"golang:1.26-bookworm@{old}" in out  # unknown digest: left as is ...
    assert unknown == ["golang:1.26-bookworm"]  # ... and said
    assert f"chromedp/headless-shell:stable@{new}" in out and len(changes) == 1


def test_our_own_pin_commits_are_not_carried_to_a_new_release():
    log = [
        ("a1", "fix(browser): --no-sandbox"),
        ("b2", up.PIN_COMMIT_SUBJECT),
        ("c3", "chore: deps"),
    ]
    assert up.patches_to_carry(log) == ["a1", "c3"]


@pytest.mark.parametrize(
    "files, go_mod, age, held",
    [
        (
            ["go.mod"],
            "+require github.com/new/single v1.0.0\n",
            5,
            "github.com/new/single",
        ),
        (
            ["go.mod"],
            "+// a comment about github.com/x\n",
            5,
            "",
        ),  # a comment is no module
        (
            ["core/x.go", "go.mod", "go.sum"],
            "-\tgithub.com/a/b v1.0\n+\tgithub.com/a/b v1.1\n",
            5,
            "",
        ),
        (["core/x.go"], "", 1, "released"),  # too new: waits
        (["Dockerfile", "core/x.go"], "", 5, "build / CI files: Dockerfile"),
        ([".github/workflows/ci.yml"], "", 5, "build / CI files"),
        (["go.mod"], "+replace github.com/a/b => github.com/evil/b v1\n", 5, "replace"),
        (
            ["go.mod"],
            "+\tgithub.com/new/mod v0.1.0\n",
            5,
            "adds Go modules: github.com/new/mod",
        ),
    ],
)
def test_a_new_upstream_release_waits_for_a_person_when_it_should(
    files, go_mod, age, held
):
    reason = up.release_hold_reason(files, go_mod, age)
    assert (held in reason) if held else reason == ""


def test_this_weeks_build_of_the_same_commit_is_not_built_again():
    week_day = dt.date(2026, 12, 16)
    tags = ["dev-latest", "v0.8.22-wwii-ff32f7fc4f1e"]
    assert up.built_this_week(
        tags, "2026-12-14T09:00:00+00:00", "v0.8.22-wwii-ff32f7fc4f1e", week_day
    )
    assert not up.built_this_week(
        tags, "2026-12-11T09:00:00+00:00", "v0.8.22-wwii-ff32f7fc4f1e", week_day
    )
    assert not up.built_this_week(
        tags, "2026-12-14T09:00:00+00:00", "v0.8.22-wwii-000000000000", week_day
    )


@pytest.mark.parametrize(
    "target, running, phase3, decision",
    [
        ("sha256:b", "sha256:b", False, "none"),
        ("sha256:b", "sha256:a", False, "restart"),
        (
            "sha256:b",
            "sha256:a",
            True,
            "wait",
        ),  # never restart OpenSERP under a Phase 3 run
        ("", "sha256:a", False, "none"),
    ],
)
def test_dev_is_restarted_only_between_phase3_runs(target, running, phase3, decision):
    assert up.restart_decision(target, running, phase3) == decision


# --- side effects (a fake run / aws) ----------------------------------------------------------


@pytest.fixture
def calls(monkeypatch):
    """Record run() and aws() calls; aws answers from ``answers`` (callable or dict)."""
    log = SimpleNamespace(run=[], aws=[], answers={})

    def fake_run(cmd, cwd=None, check=True, show=False, input_text=None):
        log.run.append(list(cmd))
        return (
            "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n"
            if cmd[:2] == ["git", "rev-parse"]
            else ""
        )

    def fake_aws(*args):
        log.aws.append(list(args))
        answer = log.answers.get(" ".join(args[:2]), {})
        if isinstance(answer, Exception):
            raise answer
        return answer(args) if callable(answer) else answer

    monkeypatch.setattr(up, "run", fake_run)
    monkeypatch.setattr(up, "aws", fake_aws)
    monkeypatch.setattr(
        up, "alert", lambda subject, body: log.aws.append(["ALERT", subject, body])
    )
    for k, v in {
        "ECR_REPO_URI": "1.dkr.ecr.us-east-1.amazonaws.com/wwii-openserp",
        "ECR_REPO_NAME": "wwii-openserp",
        "FORK_SSH_URL": "git@github.com:elasticfusion/openserp.git",
        "CLUSTER": "dev-wwii-pipeline",
        "SERVICES": "dev-wwii-openserp,dev-wwii-openserp-worker",
        "PHASE3_FAMILY": "dev-wwii-phase3-enrich",
        "DEPLOY_KEY_SECRET": "dev-wwii-openserp-updater/fork-deploy-key",
    }.items():
        monkeypatch.setenv(k, v)
    return log


def test_promotion_pushes_the_branch_first_and_dev_latest_last(
    calls, monkeypatch, tmp_path
):
    monkeypatch.setattr(up, "write_deploy_key", lambda home: tmp_path / "key")
    monkeypatch.setattr(
        up, "ecr_digest", lambda repo, tag: "sha256:old" if tag == up.DEV_TAG else ""
    )
    tagged = []
    monkeypatch.setattr(
        up, "ecr_tag", lambda repo, digest, tag: tagged.append((digest, tag))
    )
    up.promote("openserp-candidate", tmp_path, "wwii/v0.8.22", "v0.8.22", [])
    pushes = [c for c in calls.run if c[:2] in (["git", "push"], ["docker", "push"])]
    assert pushes[0][:2] == ["git", "push"]  # provenance first
    assert pushes[-1][-1].endswith(":dev-latest")  # the "done" marker last
    assert not any(
        c[-1].endswith(":latest") for c in pushes
    )  # prod's tag is never moved
    assert tagged == [("sha256:old", up.ROLLBACK_TAG)]
    alert = [c for c in calls.aws if c[0] == "ALERT"][0]
    assert (
        "git -C openserp checkout deadbeef" in alert[2]
    )  # a new commit: the gitlink action


def test_the_deploy_key_exists_only_for_the_push(calls, monkeypatch, tmp_path):
    key = tmp_path / "id_ed25519"
    key.write_text("k")
    monkeypatch.setattr(up, "write_deploy_key", lambda home: key)
    up.push_branch(tmp_path, "wwii/v0.8.22")
    assert not key.exists()


def test_a_missing_image_is_empty_but_any_other_ecr_error_raises(calls):
    calls.answers["ecr describe-images"] = up.AwsError(
        "not found", "ImageNotFoundException"
    )
    assert up.ecr_digest("wwii-openserp", "dev-latest") == ""
    calls.answers["ecr describe-images"] = up.AwsError(
        "denied", "AccessDeniedException"
    )
    with pytest.raises(up.AwsError):
        up.ecr_digest("wwii-openserp", "dev-latest")


def test_tagging_tolerates_only_an_existing_tag(calls):
    calls.answers["ecr batch-get-image"] = {
        "images": [
            {
                "imageManifest": "{}",
                "imageManifestMediaType": "application/vnd.oci.image.manifest.v1+json",
            }
        ]
    }
    calls.answers["ecr put-image"] = up.AwsError(
        "exists", "ImageAlreadyExistsException"
    )
    up.ecr_tag("wwii-openserp", "sha256:a", "dev-running")  # fine
    put = [c for c in calls.aws if c[:2] == ["ecr", "put-image"]][0]
    assert "--image-manifest-media-type" in put and "--image-digest" in put
    calls.answers["ecr put-image"] = up.AwsError("denied", "AccessDeniedException")
    with pytest.raises(up.AwsError):
        up.ecr_tag("wwii-openserp", "sha256:a", "dev-running")


def test_dev_running_moves_only_after_every_service_is_stable(calls, monkeypatch):
    digests = {up.DEV_TAG: "sha256:new", up.RUNNING_TAG: "sha256:old"}
    monkeypatch.setattr(up, "ecr_digest", lambda repo, tag: digests[tag])
    calls.answers["ecs list-tasks"] = {"taskArns": []}
    tagged = []
    monkeypatch.setattr(up, "ecr_tag", lambda repo, digest, tag: tagged.append(tag))
    up.ensure_dev_runs_latest()
    waits = [c for c in calls.run if c[:4] == ["aws", "ecs", "wait", "services-stable"]]
    assert len(waits) == 2 and tagged == [up.RUNNING_TAG]


def test_no_restart_while_phase3_runs(calls, monkeypatch):
    monkeypatch.setattr(
        up,
        "ecr_digest",
        lambda repo, tag: {"dev-latest": "sha256:n"}.get(tag, "sha256:o"),
    )
    calls.answers["ecs list-tasks"] = {"taskArns": ["arn:task/1"]}
    calls.answers["ecr describe-images"] = {
        "imageDetails": [
            {"imagePushedAt": dt.datetime.now(dt.timezone.utc).isoformat()}
        ]
    }
    up.ensure_dev_runs_latest()
    assert not [c for c in calls.aws if c[:2] == ["ecs", "update-service"]]


def _sandbox(monkeypatch, tmp_path, run_out, build_out, run_rc=0, build_rc=0):
    """verify_sandbox with docker run / docker build answering as given."""

    def fake(cmd, **kw):
        out, rc = (build_out, build_rc) if cmd[1] == "build" else (run_out, run_rc)
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")

    monkeypatch.setattr(up.subprocess, "run", fake)
    return lambda: up.verify_sandbox("golang:1.26", tmp_path)


@pytest.mark.parametrize(
    "run_out, build_out, run_rc, build_rc",
    [
        ("REACHABLE-169.254.170.2\n", "SANDBOX-OK-42\n", 1, 0),  # docker run reaches it
        (
            "SANDBOX-OK-42\n",
            "REACHABLE-169.254.169.254\n",
            0,
            1,
        ),  # a build RUN step does
        ("NO-CURL\n", "NO-CURL\n", 3, 3),  # no curl: never a pass
        ("", "", 125, 1),  # the container never started
        ("SANDBOX-OK-42\n", "", 0, 0),  # the build printed nothing: not proven
    ],
)
def test_the_sandbox_check_fails_closed(
    monkeypatch, tmp_path, run_out, build_out, run_rc, build_rc
):
    check = _sandbox(monkeypatch, tmp_path, run_out, build_out, run_rc, build_rc)
    with pytest.raises(up.UpdaterError, match="sandbox check failed"):
        check()


def test_the_sandbox_check_passes_only_when_both_paths_prove_it(monkeypatch, tmp_path):
    _sandbox(monkeypatch, tmp_path, "SANDBOX-OK-42\n", "#5 SANDBOX-OK-42\n")()
    script = up.sandbox_script()
    assert (
        all(ip in script for ip in up.CREDENTIAL_ENDPOINTS)
        and up.EGRESS_CONTROL in script
    )


def test_a_release_hold_is_alerted_once_and_marked_after_sending(calls, monkeypatch):
    monkeypatch.setenv("HOLD_PARAM", "/dev/wwii/openserp-updater/held-alerted")
    store = {"value": "-"}
    calls.answers["ssm get-parameter"] = lambda args: {
        "Parameter": {"Value": store["value"]}
    }

    def put(args):
        store["value"] = args[args.index("--value") + 1]
        return {}

    calls.answers["ssm put-parameter"] = put
    assert up._hold_alerted("v0.9.0") is False
    up._mark_hold_alerted("v0.9.0")
    assert up._hold_alerted("v0.9.0") is True and store["value"] == "v0.9.0"


def test_the_restart_check_runs_with_its_own_budget_even_when_the_build_fails(
    monkeypatch,
):
    sent, ran = [], []
    monkeypatch.setattr(up, "alert", lambda subject, body: sent.append(subject))
    monkeypatch.setattr(
        up,
        "build_if_new",
        lambda work: (_ for _ in ()).throw(up.UpdaterError("probe failed", "compare")),
    )
    monkeypatch.setattr(up, "ensure_dev_runs_latest", lambda: ran.append(up._budget_s))
    assert up.main() == 1
    assert ran == [float(up.RESTART_BUDGET_S)] and len(sent) == 1
    assert up.DEADLINE_S + up.RESTART_BUDGET_S < 60 * 60  # both fit TimeoutInMinutes


def test_a_retried_promotion_still_asks_for_the_gitlink(calls, monkeypatch, tmp_path):
    monkeypatch.setattr(up, "write_deploy_key", lambda home: tmp_path / "key")
    monkeypatch.setattr(
        up, "ecr_digest", lambda repo, tag: ""
    )  # no image of this commit yet
    monkeypatch.setattr(up, "ecr_tag", lambda *a: None)
    up.promote("img", tmp_path, "wwii/v0.8.22", "v0.8.22", [])
    alert = [c for c in calls.aws if c[0] == "ALERT"][0]
    assert "git -C openserp checkout" in alert[2]


# --- the git flow on real temp repos ----------------------------------------------------------


def _g(cwd, *args, date=None):
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": up.os.environ["PATH"],
        **({"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}),
    }
    return up.subprocess.run(
        ["git", "-c", "protocol.file.allow=always", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _commit(repo, name, text, msg, tag=None, date="2026-01-01T00:00:00Z"):
    (repo / name).write_text(text)
    _g(repo, "add", name)
    _g(repo, "commit", "-q", "-m", msg, date=date)
    if tag:
        _g(repo, "tag", "-a", tag, "-m", tag, date=date)


@pytest.fixture
def fork(tmp_path, monkeypatch):
    """upstream v0.8.22 (+ v0.8.23 later); the fork's wwii/v0.8.22 = v0.8.22 + a patch + a pin
    commit; both as file URLs the updater clones and fetches."""
    up_repo = tmp_path / "upstream"
    up_repo.mkdir()
    _g(up_repo, "init", "-q", "-b", "main")
    _commit(up_repo, "a.go", "package a\n", "base", tag="v0.8.22")
    fork_repo = tmp_path / "fork"
    _g(tmp_path, "clone", "-q", str(up_repo), str(fork_repo))
    _g(fork_repo, "checkout", "-q", "-b", "wwii/v0.8.22", "v0.8.22")
    _commit(
        fork_repo, "patch.go", "package a // no-sandbox\n", "fix(browser): --no-sandbox"
    )
    _commit(fork_repo, "Dockerfile", "FROM x\n", up.PIN_COMMIT_SUBJECT)
    monkeypatch.setenv("FORK_HTTPS_URL", f"file://{fork_repo}")
    monkeypatch.setenv("UPSTREAM_URL", f"file://{up_repo}")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    for k, v in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(up, "alert", lambda subject, body: None)
    monkeypatch.setattr(up, "_hold_alerted", lambda release: False)
    monkeypatch.setattr(up, "_mark_hold_alerted", lambda release: None)
    return SimpleNamespace(upstream=up_repo, fork=fork_repo, work=tmp_path / "work")


def test_on_todays_fork_the_run_stays_on_our_branch(fork):
    repo, upstream, ours = up.clone(fork.work)
    assert (upstream, ours) == ("v0.8.22", "v0.8.22")
    branch, release, notes = up.rebase(repo, upstream, ours)
    assert (branch, release, notes) == ("wwii/v0.8.22", "v0.8.22", [])
    assert (repo / "patch.go").exists()


def test_a_new_release_gets_our_patches_but_not_our_pin_commits(fork):
    _commit(
        fork.upstream,
        "b.go",
        "package b\n",
        "feature",
        tag="v0.8.23",
        date="2026-01-02T00:00:00Z",
    )
    repo, upstream, ours = up.clone(fork.work)
    branch, release, notes = up.rebase(repo, upstream, ours)
    assert (branch, release) == (
        "wwii/v0.8.23",
        "v0.8.23",
    ) and "rebased 1 patches" in notes[0]
    subjects = _g(
        repo, "log", "--format=%s", "refs/upstream-tags/v0.8.23..HEAD"
    ).splitlines()
    assert subjects == ["fix(browser): --no-sandbox"]


def test_a_release_that_changes_the_dockerfile_is_held_on_our_branch(fork):
    _commit(
        fork.upstream,
        "Dockerfile",
        "FROM evil\n",
        "build",
        tag="v0.8.23",
        date="2026-01-02T00:00:00Z",
    )
    repo, upstream, ours = up.clone(fork.work)
    branch, release, notes = up.rebase(repo, upstream, ours)
    assert (branch, release) == ("wwii/v0.8.22", "v0.8.22")
    assert "held" in notes[0] and "Dockerfile" in notes[0]


def test_a_patch_upstream_adopted_is_skipped_not_a_conflict(fork):
    _commit(
        fork.upstream,
        "patch.go",
        "package a // no-sandbox\n",
        "adopted",
        tag="v0.8.23",
        date="2026-01-02T00:00:00Z",
    )
    repo, upstream, ours = up.clone(fork.work)
    branch, release, _ = up.rebase(repo, upstream, ours)
    assert (branch, release) == ("wwii/v0.8.23", "v0.8.23")


def test_a_git_error_is_not_mistaken_for_a_moved_tag(fork, monkeypatch):
    repo, _, _ = up.clone(fork.work)
    real = up.subprocess.run
    monkeypatch.setattr(
        up.subprocess,
        "run",
        lambda cmd, **kw: (
            SimpleNamespace(returncode=128, stdout="", stderr="fatal: bad object")
            if cmd[:3] == ["git", "merge-base", "--is-ancestor"]
            else real(cmd, **kw)
        ),
    )
    with pytest.raises(up.UpdaterError, match="merge-base failed"):
        up._tag_moved(repo, "v0.8.22")


def test_a_moved_release_tag_stops_the_run(fork):
    _g(fork.upstream, "tag", "-d", "v0.8.22")
    _commit(
        fork.upstream, "c.go", "package c\n", "elsewhere", date="2026-01-03T00:00:00Z"
    )
    _g(fork.upstream, "tag", "-a", "v0.8.22", "-m", "moved")
    repo, upstream, ours = up.clone(fork.work)
    with pytest.raises(up.UpdaterError, match="no longer points"):
        up.rebase(repo, upstream, ours)


def test_untrusted_code_is_built_from_a_copy_without_git(fork):
    repo, _, _ = up.clone(fork.work)
    up._git(repo, "checkout", "--quiet", "-B", "wwii/v0.8.22", "origin/wwii/v0.8.22")
    src = up.export_source(repo, fork.work)
    assert (src / "patch.go").exists() and not (src / ".git").exists()


def test_a_failure_alerts_with_an_action(monkeypatch):
    sent = []
    monkeypatch.setattr(up, "alert", lambda subject, body: sent.append((subject, body)))
    monkeypatch.setattr(
        up,
        "build_if_new",
        lambda work: (_ for _ in ()).throw(
            up.UpdaterError(
                "the fork deploy key is not set", "put the key in the secret"
            )
        ),
    )
    assert up.main() == 1
    assert "Action: put the key in the secret" in sent[0][1]


def test_an_unexpected_error_still_alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(up, "alert", lambda subject, body: sent.append((subject, body)))
    monkeypatch.setattr(up, "build_if_new", lambda work: {}["missing"])
    assert up.main() == 1
    assert "unexpected KeyError" in sent[0][1] and "traceback" in sent[0][1]


def test_the_github_host_key_is_pinned_not_learned():
    assert up.GITHUB_HOST_KEY_DEFAULT.startswith(
        "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5"
    )


# --- infrastructure: all in CloudFormation --------------------------------------------------


def test_dev_openserp_runs_dev_latest_and_prod_the_pinned_digest():
    resources = _template("compute.yaml")["Resources"]
    for td in ("OpenSerpTaskDef", "OpenSerpWorkerTaskDef"):
        (box,) = [
            c
            for c in resources[td]["Properties"]["ContainerDefinitions"]
            if c["Name"] == "openserp"
        ]
        cond, prod, dev = box["Image"]["If"]
        assert cond == "IsProd" and prod == {"Ref": "OpenSerpImageUri"}
        assert dev["Sub"].endswith("/wwii-openserp:dev-latest")
        assert box["VersionConsistency"] == "enabled"


def test_the_updater_stack_is_dev_only():
    stack = _template("main.yaml")["Resources"]["OpenSerpUpdaterStack"]
    assert stack["Condition"] == "IsNotProd"


def test_the_project_builds_in_the_vpc_with_docker_and_a_bounded_run():
    project = _template("openserp_updater.yaml")["Resources"]["UpdaterProject"][
        "Properties"
    ]
    assert project["Environment"]["PrivilegedMode"] is True
    assert set(project["VpcConfig"]) >= {"VpcId", "Subnets", "SecurityGroupIds"}
    assert (
        project["TimeoutInMinutes"] * 60 > up.DEADLINE_S
    )  # update.py alerts before the kill
    assert project["ConcurrentBuildLimit"] == 1
    names = {e["Name"] for e in project["Environment"]["EnvironmentVariables"]}
    assert {"FORK_HTTPS_URL", "FORK_SSH_URL", "GITHUB_HOST_KEY"} <= names


def test_the_buildspec_blocks_credentials_for_containers():
    spec = (ROOT / "scripts" / "openserp_updater" / "buildspec.yml").read_text()
    for ip in up.CREDENTIAL_ENDPOINTS:
        assert f"iptables -I DOCKER-USER -d {ip} -j DROP" in spec


def test_the_role_is_scoped_to_what_the_run_touches():
    resources = _template("openserp_updater.yaml")["Resources"]
    role = resources["UpdaterRole"]["Properties"]
    statements = role["Policies"][0]["PolicyDocument"]["Statement"]
    star = {s["Sid"] for s in statements if s["Resource"] == "*"}
    assert star == {
        "EcrLogin",
        "Phase3Running",
        "VpcBuild",
    }  # no resource scope exists for these
    by_sid = {s["Sid"]: s for s in statements}
    assert by_sid["Phase3Running"]["Condition"]["ArnEquals"]["ecs:cluster"]
    assert set(by_sid["RestartDevOpenSerp"]["Action"]) == {
        "ecs:UpdateService",
        "ecs:DescribeServices",
    }
    assert "iam:PassRole" not in str(statements)
    trust = role["AssumeRolePolicyDocument"]["Statement"][0]["Condition"]
    assert "aws:SourceArn" in trust["ArnLike"]


def test_failures_and_a_stopped_schedule_alarm_to_the_alarm_topic():
    resources = _template("openserp_updater.yaml")["Resources"]
    failed = resources["UpdaterFailedAlarm"]["Properties"]
    stalled = resources["UpdaterNotRunningAlarm"]["Properties"]
    assert (
        failed["MetricName"] == "FailedBuilds"
        and stalled["MetricName"] == "SucceededBuilds"
    )
    assert (
        stalled["TreatMissingData"] == "breaching"
    )  # a run that never happens alarms too
    for alarm in (failed, stalled):
        assert alarm["AlarmActions"][0]["Sub"].endswith("-wwii-alarms")


def test_the_deploy_key_secret_is_created_by_cloudformation_and_kept():
    secret = _template("openserp_updater.yaml")["Resources"]["DeployKeySecret"]
    assert secret["Properties"]["SecretString"] == up.KEY_PLACEHOLDER
    # kept on delete/replace; a FAILED first create drops its SET-ME copy, so the fixed name does
    # not block the next deploy (2026-12-13: a plain Retain left an orphan that did)
    assert secret["DeletionPolicy"] == "RetainExceptOnCreate"
    assert secret["UpdateReplacePolicy"] == "Retain"


def test_the_deploy_packages_the_updaters_source():
    deploy = (ROOT / "scripts" / "deploy_all.sh").read_text()
    assert "scripts/openserp_updater/package.sh" in deploy
    package = (ROOT / "scripts" / "openserp_updater" / "package.sh").read_text()
    assert "openserp-updater/source.zip" in package and "mktemp" in package
    project = _template("openserp_updater.yaml")["Resources"]["UpdaterProject"][
        "Properties"
    ]
    assert project["Source"]["Location"]["Sub"].endswith("openserp-updater/source.zip")


def test_the_build_can_reach_the_vpc_interface_endpoints():
    """The VPC's interface endpoints (private DNS) admit 443 only from listed SGs; the updater's
    SG must be one, or its log delivery, ECR login and secret read hang in PRE_BUILD
    (2026-12-13)."""
    updater = _template("openserp_updater.yaml")
    ingress = updater["Resources"]["UpdaterEndpointIngress"]
    assert ingress["Type"] == "AWS::EC2::SecurityGroupIngress"
    props = ingress["Properties"]
    assert props["GroupId"] == {"Ref": "VpcEndpointSGId"}
    assert props["SourceSecurityGroupId"] == {"Ref": "UpdaterSG"}
    assert (props["IpProtocol"], props["FromPort"], props["ToPort"]) == (
        "tcp",
        443,
        443,
    )
    assert "VpcEndpointSGId" in updater["Parameters"]
    wired = _template("main.yaml")["Resources"]["OpenSerpUpdaterStack"]["Properties"]
    assert wired["Parameters"]["VpcEndpointSGId"] == {
        "GetAtt": "NetworkStack.Outputs.VpcEndpointSGId"
    }
    network = _template("network.yaml")
    assert network["Outputs"]["VpcEndpointSGId"]["Value"] == {"Ref": "VpcEndpointSG"}


def test_one_cause_failing_both_steps_alerts_once(monkeypatch):
    """build_if_new and ensure_dev_runs_latest both read the repository: one denied call failed
    both and sent the same alert twice (2026-12-13)."""
    sent = []
    monkeypatch.setattr(up, "_SAID", set())
    monkeypatch.setattr(up, "alert", lambda subject, body: sent.append(body))
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    assert up._say_failure("aws ecr describe-images failed: denied", "check") == 1
    assert up._say_failure("aws ecr describe-images failed: denied", "check") == 1
    assert up._say_failure("another cause", "check") == 1
    assert len(sent) == 2  # still counted as failures, alerted once per cause


def test_a_long_cli_error_keeps_its_start_and_its_end():
    head = "An error occurred (AccessDeniedException) when calling the DescribeImages operation:"
    tail = "because no VPC endpoint policy allows the ecr:DescribeImages action."
    text = head + " " + "x" * 900 + " " + tail
    out = up._clip(text)
    assert len(out) <= 400
    assert out.startswith("An error occurred (AccessDeniedException)")
    assert out.endswith("ecr:DescribeImages action.")
    assert up._clip("short\n error") == "short error"


def test_the_endpoints_let_the_updater_role_use_its_repository_and_secret():
    """The VPC's interface endpoints have their own policies (pull-only ECR, pipeline-only
    secrets): the updater's push/describe and its deploy-key read must be allowed there too, for
    its role only (2026-12-13: 'no VPC endpoint policy allows the ecr:DescribeImages action').
    """
    res = _template("network.yaml")["Resources"]
    role = "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/${EnvironmentName}-wwii-openserp-updater"
    statements = _template("openserp_updater.yaml")["Resources"]["UpdaterRole"][
        "Properties"
    ]["Policies"][0]["PolicyDocument"]["Statement"]
    needed = set(
        next(st for st in statements if st.get("Sid") == "EcrOpenSerpRepo")["Action"]
    )
    for name in ("EcrApiEndpoint", "EcrDkrEndpoint"):
        stmts = res[name]["Properties"]["PolicyDocument"]["Statement"]
        allowed = set()
        for st in stmts:
            acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            allowed |= set(acts)
        assert needed <= allowed, (name, needed - allowed)
        mine = [st for st in stmts if "aws:PrincipalArn" in str(st.get("Condition"))]
        assert len(mine) == 1
        assert mine[0]["Condition"]["StringEquals"]["aws:PrincipalArn"] == {"Sub": role}
        assert "repository/wwii-openserp" in mine[0]["Resource"]["Sub"]
    sm = res["SecretsManagerEndpoint"]["Properties"]["PolicyDocument"]["Statement"]
    mine = [st for st in sm if "aws:PrincipalArn" in str(st.get("Condition"))]
    assert len(mine) == 1 and mine[0]["Action"] == "secretsmanager:GetSecretValue"
    assert mine[0]["Resource"][0]["Sub"].endswith(
        ":secret:${EnvironmentName}-wwii-openserp-updater/*"
    )
    assert mine[0]["Condition"]["StringEquals"]["aws:PrincipalArn"] == {"Sub": role}


def test_a_failed_probe_says_what_the_engine_returned():
    q = up.PROBE_QUERIES[0]
    good = {x: _rows(*[up.distinctive_word(x)] * 3) for x in up.PROBE_QUERIES}
    results = {
        "google": dict(
            good, **{q: _rows("Cookie consent", "Before you continue", "Sign in")}
        ),
        "duckduckgo": dict(good, **{q: []}),
    }
    healthy, problems, _ = up.probe_verdict(results)
    assert not healthy
    assert problems[0].endswith(
        "(got 3 rows: 'Cookie consent' | 'Before you continue' | 'Sign in')"
    )
    assert problems[1].endswith("(got 0 rows)")  # blocked / CAPTCHA / error


def test_a_required_engines_off_topic_answer_is_asked_once_more(monkeypatch):
    asked = []
    q0 = up.PROBE_QUERIES[0]

    def search(base, engine, query):
        asked.append((engine, query))
        first = sum(1 for a in asked if a == (engine, query)) == 1
        if engine == "google" and query == q0 and first:
            return []  # the fresh profile's first request met a consent page
        if engine in up.REQUIRED_ENGINES:
            return _rows(*[up.distinctive_word(query)] * 3)
        return []  # disabled engines: still blocked, and never asked twice

    monkeypatch.setattr(up, "search", search)
    monkeypatch.setattr(up.time, "sleep", lambda s: None)
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    monkeypatch.setattr(up, "_remaining", lambda: 3600.0)
    results = up.probe("http://probe")
    assert asked.count(("google", q0)) == 2
    assert all(
        asked.count(("duckduckgo", q)) == 1 for q in up.PROBE_QUERIES
    )  # on topic
    assert up._probe_retries == {"asked": 1, "recovered": 1}
    assert all(asked.count(("yandex", q)) == 1 for q in up.PROBE_QUERIES)
    healthy, problems, _ = up.probe_verdict(results)
    assert healthy and problems == []


def _probe_with(monkeypatch, answer, left=3600.0):
    asked = []

    def search(base, engine, query):
        asked.append((engine, query))
        return answer(engine, query, asked.count((engine, query)))

    monkeypatch.setattr(up, "search", search)
    monkeypatch.setattr(up.time, "sleep", lambda s: None)
    monkeypatch.setattr(up, "log", lambda *a, **k: None)
    monkeypatch.setattr(up, "_remaining", lambda: left)
    return up.probe("http://probe"), asked


def test_a_lasting_block_is_asked_twice_and_the_second_answer_is_judged(monkeypatch):
    def answer(engine, query, n):
        if engine == "google":
            return _rows(f"blocked {n}", "x", "y")
        return _rows(*[up.distinctive_word(query)] * 3)

    results, asked = _probe_with(monkeypatch, answer)
    assert all(asked.count(("google", q)) == 2 for q in up.PROBE_QUERIES)
    assert results["google"][up.PROBE_QUERIES[0]][0]["title"] == "blocked 2"
    assert up._probe_retries == {"asked": 3, "recovered": 0}
    healthy, problems, _ = up.probe_verdict(results)
    assert not healthy and len(problems) == len(up.PROBE_QUERIES)


def test_no_retry_when_the_budget_is_short(monkeypatch):
    results, asked = _probe_with(monkeypatch, lambda e, q, n: [], left=100.0)
    assert len(asked) == len(asked and set(asked))  # every search asked once
    assert up._probe_retries == {"asked": 0, "recovered": 0}


def test_titles_in_an_alert_cannot_carry_slack_markup():
    rows = _rows("<!channel> click <https://evil.example|here> & win", "b", "c")
    summary = up.answer_summary(rows)
    assert "<" not in summary and ">" not in summary and "&" not in summary
    assert summary.startswith("3 rows: '")


def test_the_build_host_is_amazon_linux_2_until_dind_works_on_cgroup_v2():
    """Amazon Linux 2023 hosts (cgroup v2) broke the sandboxed docker run (2026-12-14): pinned to
    kernel 4 (not LATEST, which would move the host unannounced) until the dind cgroup setup
    exists."""
    env = _template("openserp_updater.yaml")["Resources"]["UpdaterProject"][
        "Properties"
    ]["Environment"]
    assert env["HostKernel"] == "LINUX_KERNEL_4"
    assert env["Type"] == "LINUX_CONTAINER"


def test_the_build_waits_for_egress_before_cloning():
    tries = []

    def connect(addr, timeout):
        tries.append(addr)
        if len(tries) < 3:
            raise OSError("timed out")
        return SimpleNamespace(close=lambda: None)

    t = [0.0]
    assert (
        up.wait_for_egress(connect=connect, sleep=lambda s: t.__setitem__(0, t[0] + s),
                           clock=lambda: t[0]) == 3
    )  # fmt: skip
    assert tries[0] == ("github.com", 443)


def test_no_egress_is_a_failure_that_says_what_to_check():
    t = [0.0]

    def never(addr, timeout):
        raise OSError("timed out")

    with pytest.raises(up.UpdaterError) as e:
        up.wait_for_egress(
            seconds=30, connect=never, sleep=lambda s: t.__setitem__(0, t[0] + s),
            clock=lambda: t[0],
        )  # fmt: skip
    assert "github.com:443" in str(e.value) and "NAT" in e.value.action


def test_clone_waits_for_egress_first(monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(up, "wait_for_egress", lambda: order.append("egress"))
    monkeypatch.setattr(up, "run", lambda args, **k: order.append(args[1]) or "")
    monkeypatch.setenv(
        "FORK_HTTPS_URL", "https://github.com/elasticfusion/openserp.git"
    )
    try:
        up.clone(tmp_path)
    except Exception:  # noqa: BLE001 - only the order matters here
        pass
    assert order[:2] == ["egress", "clone"]


def test_the_ci_lint_pin_knows_the_host_kernel_property():
    """cfn-lint 1.48 rejected HostKernel (E3002); CI and requirements-ci pin the same version."""
    root = Path(__file__).resolve().parent.parent
    reqs = (root / "requirements-ci.txt").read_text()
    deploy = (root / ".github" / "workflows" / "deploy.yml").read_text()
    pin = next(line for line in reqs.splitlines() if line.startswith("cfn-lint=="))
    assert pin == "cfn-lint==1.63.0"
    assert f"pip install {pin}" in deploy


def test_bing_is_no_longer_probed_as_disabled():
    """The owner re-enabled Bing (2026-12-13): the daily "answering again" alert stops."""
    assert "bing" not in up.DISABLED_ENGINES
    assert set(up.DISABLED_ENGINES) == {"yandex", "baidu"}

"""Keep OpenSERP current on dev (owner 2026-12-12: "openserp should be updated continuously").

Runs in AWS CodeBuild (cloudformation/openserp_updater.yaml), inside the VPC, so its probe leaves
through the same NAT as the pipeline. Once a day:

1. Clone our fork (elasticfusion/openserp, public: over https) and read upstream's (karust/openserp)
   release tags into their own namespace.
2. A newer upstream release - at least ``MIN_RELEASE_AGE_DAYS`` old, its tag unmoved, and not
   touching the build / CI files or adding ``replace`` directives (else: held, alerted, for a
   person) - gets our patches (the commits on ``wwii/<our release>`` past that release, minus
   this updater's own pin commits) cherry-picked onto it as ``wwii/<new release>``.
3. The Dockerfile's base-image digest pins are refreshed.
4. ``dev-latest`` already built from this commit this ISO week (its ``<release>-wwii-<commit>``
   tag and push date; ``apt-get upgrade`` in the image picks up OS fixes weekly): nothing to
   build.
5. Else, on a copy of the source with no ``.git`` (untrusted code never sees the deploy key or the
   repo's hooks), with the build's credential / metadata endpoints blocked for containers
   (buildspec.yml): ``go vet`` + ``go test -short`` in the pinned Go image, ``docker build``, a
   pinned, checksum-verified trivy (any fixable HIGH / CRITICAL fails), then the candidate is
   staged: the branch is pushed to the fork (deploy key written for that push only), then the
   image is pushed as ``<release>-wwii-<commit>`` only. A candidate staged this ISO week is reused,
   not rebuilt. ``dev-latest`` is NOT moved here (owner 2026-12-14: "promote only if a human says
   go").
6. The capability test (``assess``; skipped while a Phase 3 task shares the NAT's IP): the live
   image (``dev-running``) and the candidate are each started in the sandbox and every engine is
   asked, for text and image searches, specific queries (``QUERIES``). The report goes to S3
   (``REPORT_PREFIX/<day>.md`` + ``.json``) and, when it changes what would run, a PROPOSAL row
   (``openserp_engines#proposal``: the engines that passed, per kind, and the candidate) is written
   and alerted with the whole report and a recommendation (no-go: a kind with no working engine,
   or an engine the candidate lost). A pending proposal is alerted again every ``REMIND_DAYS``.
   A person decides with scripts/approve_openserp_engines.py --go / --no-go: --go moves
   ``dev-latest`` to the candidate (the old one keeps ``rollback-previous``) and makes the engine
   sets the approved row that every pipeline search sends as ``engines=``
   (src/utils/openserp_engines.py). ``latest`` (what a deploy pins, prod) is never moved. No new
   tag kind accumulates: superseded images lose their tags and the repository's 14-day untagged
   rule expires them.
7. Every run: when ``dev-latest`` is not what dev runs (``dev-running``) and no Phase 3 task is
   running, each dev OpenSERP service is restarted (its task definition uses ``dev-latest``,
   owner option B: nothing changes outside CloudFormation) and waited on until stable; only then
   ``dev-running`` moves.
8. A disabled engine (Yandex, Baidu; Bing re-enabled 2026-12-13) that answers on topic again is
   named in the report (re-enabling it is a CloudFormation change).

Alerts go to ``ALERT_TOPIC_ARN`` (``<env>-wwii-phase2-complete``: Slack + email); a run with
nothing to do only logs. Self-contained (stdlib + the AWS / git / docker CLIs of the CodeBuild
image), so its source zip needs nothing from the pipeline.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

# GitHub's published ed25519 host key (fingerprint SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU)
GITHUB_HOST_KEY_DEFAULT = (
    "github.com ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)
KEY_PLACEHOLDER = "SET-ME"  # the secret's value until the operator puts the deploy key
RELEASE_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
BRANCH_PREFIX = "wwii/"
PIN_COMMIT_SUBJECT = "chore: refresh base-image pins"
PIN_RE = re.compile(
    r"^(FROM\s+(?:--platform=\S+\s+)?)(\S+?):(\S+?)@(sha256:[0-9a-f]{64})", re.M
)
PROBE_QUERIES = (
    # well-known subjects: the probe tests the ENGINE, not how famous its subject is (an obscure
    # officer, John W. Merrill, failed Google's top-five check from a clean IP on 2026-12-13)
    "Audie Murphy WWII Medal of Honor soldier",
    "Carl Spaatz WWII general biography",
    "Anthony McAuliffe 101st Airborne Bastogne",
)
# image searches, each SPECIFIC (owner 2026-12-14): a place with its country and year, a vehicle
# with its war, a person with his role - one distinctive word each (``distinctive_word``)
IMAGE_PROBE_QUERIES = (
    "Bastogne Belgium 1944 siege photograph",
    "M4 Sherman tank World War II photograph",
    "Anthony McAuliffe general portrait photograph",
)
KINDS = ("search", "image")  # OpenSERP's /<engine>/search and /<engine>/image
QUERIES = {"search": PROBE_QUERIES, "image": IMAGE_PROBE_QUERIES}
# every OpenSERP engine, the enabled ones first (a run short of time leaves the last untested)
ENGINES = ("bing", "ecosia", "google", "duckduckgo", "yandex", "baidu")
# disabled in compute.yaml (Yandex, Baidu 2026-12-12; Google, DuckDuckGo 2026-12-15: CAPTCHAs on
# AWS addresses); Bing re-enabled by the owner 2026-12-13. Never proposed (the services do not
# start them); one that answers is reported as "recovered". Must equal the task definitions'
# OPENSERP_<ENGINE>_DISABLED set (tests/test_openserp_disabled_engines.py).
DISABLED_ENGINES = ("google", "duckduckgo", "yandex", "baidu")
# the search cache rows the updater reads / writes (same literals in src/utils/openserp_engines.py)
APPROVED_KEY = "openserp_engines#approved"
PROPOSAL_KEY = "openserp_engines#proposal"
REPORT_PREFIX = "output/review/openserp_capabilities"
REMIND_DAYS = 7  # a pending go/no-go is alerted again after this many days
MIN_ROWS = 3
MIN_RELEASE_AGE_DAYS = 3  # a new upstream release waits this long before it is built
# upstream changes a person must review before they run (supply chain): build / CI / tooling
SENSITIVE_PATHS = re.compile(r"^(Dockerfile|\.github/|Makefile|scripts/|.*\.sh$)")
DEV_TAG, RUNNING_TAG = (
    "dev-latest",
    "dev-running",
)  # rollback-previous: the approve script
# each of the steps (build, capability test, restart check) gets its budget: together under the
# CodeBuild timeout (TimeoutInMinutes), so a slow run still alerts itself
DEADLINE_S = 40 * 60
MATRIX_BUDGET_S = 30 * 60  # the live image's test, and the candidate's: half each
RESTART_BUDGET_S = 15 * 60
RESTART_PENDING_ALERT_DAYS = 7
PROBE_PAUSE_S = 3

_started = time.monotonic()


class UpdaterError(Exception):
    def __init__(self, what: str, action: str):
        super().__init__(what)
        self.action = action


# --- small, testable decisions --------------------------------------------------------------


def release_key(tag: str) -> Optional[Tuple[int, int, int]]:
    m = RELEASE_RE.match(tag.strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def latest_release(tags: Sequence[str]) -> Optional[str]:
    """The highest ``vX.Y.Z`` tag (pre-releases and other names ignored)."""
    releases = [(release_key(t), t.strip()) for t in tags]
    known = [(k, t) for k, t in releases if k]
    return max(known)[1] if known else None


def newer(candidate: str, current: str) -> bool:
    a, b = release_key(candidate), release_key(current)
    return bool(a and b and a > b)


def our_release(branches: Sequence[str]) -> Optional[str]:
    """The release our newest ``wwii/vX.Y.Z`` branch is built on."""
    tags = [
        b.strip()[len(BRANCH_PREFIX) :]
        for b in branches
        if b.strip().startswith(BRANCH_PREFIX)
    ]
    return latest_release(tags)


def distinctive_word(query: str) -> str:
    """The query word a relevant result must carry: the subject's surname - the longest
    capitalised word that is not a rank / generic term."""
    generic = {
        "world",
        "war",
        "general",
        "airborne",
        "biography",
        "military",
        "service",
        "wwii",
    }
    words = [w.strip(".,") for w in query.split()]
    names = [
        w for w in words if w[:1].isupper() and w.lower() not in generic and len(w) > 3
    ]
    return max(names, key=len).lower() if names else ""


def _row_text(row: Dict) -> str:
    """What a result says about its subject: title, description and, for an image, the page it
    is on (``source.page_url``)."""
    source = row.get("source")
    page = source.get("page_url", "") if isinstance(source, dict) else ""
    return f"{row.get('title', '')} {row.get('description', '')} {page}".lower()


def on_topic(query: str, rows: Sequence[Dict]) -> bool:
    """At least ``MIN_ROWS`` rows, and one of the top five names the query's subject."""
    word = distinctive_word(query)
    if len(rows) < MIN_ROWS or not word:
        return False
    return any(word in _row_text(r) for r in rows[:5])


def answer_summary(rows: Sequence[Dict], top: int = 3) -> str:
    """What an engine returned, for a failed probe's alert: "0 rows" (blocked, CAPTCHA, error) or
    the row count and its first titles (a weak or off-topic answer)."""
    if not rows:
        return "0 rows"
    titles = " | ".join(repr(_plain_title(r.get("title", ""))) for r in rows[:top])
    return f"{len(rows)} rows: {titles}"


def _plain_title(title: object) -> str:
    """A search result's title for an alert: one line, 60 chars, with ``<``, ``>``, ``&`` blanked
    (titles are untrusted: Slack would render ``<!channel>`` or ``<url|text>`` in them).
    """
    text = " ".join(str(title).split())
    return re.sub(r"[<>&]", " ", text)[:60]


Results = Dict[str, Dict[str, Dict[str, List[Dict]]]]  # {kind: {engine: {query: rows}}}
UNTESTED = "not tested"  # a verdict cell never asked: neither working nor failed
Verdict = Dict[str, Dict[str, str]]  # {kind: {engine: "" (works) | the problem}}


def verdict(results: Results) -> Verdict:
    """Each engine, for each kind: "" when every query was answered on topic, else the first
    problem ("not tested" when the run had no time left to ask it)."""
    out: Verdict = {}
    for kind in KINDS:
        for engine in ENGINES:
            asked = results.get(kind, {}).get(engine, {})
            problem = ""
            for query in QUERIES[kind]:
                if query not in asked:
                    problem = f"{UNTESTED} from {query!r} on (the test ran out of time)"
                    break
                if not on_topic(query, asked[query]):
                    problem = (
                        f"off-topic or empty for {query!r} "
                        f"(got {answer_summary(asked[query])})"
                    )
                    break
            out.setdefault(kind, {})[engine] = problem
    return out


def untested(v: Optional[Verdict]) -> List[str]:
    """``kind/engine`` cells of enabled engines the run had no time to ask: an incomplete test
    (never a proposal, never a regression)."""
    return [
        f"{kind}/{e}"
        for kind in KINDS
        for e in ENGINES
        if e not in DISABLED_ENGINES
        and str((v or {}).get(kind, {}).get(e, "")).startswith(UNTESTED)
    ]


def working(v: Verdict, kind: str) -> List[str]:
    """The enabled engines that passed ``kind`` (disabled ones are never proposed)."""
    return [
        e
        for e in ENGINES
        if e not in DISABLED_ENGINES and not v.get(kind, {}).get(e, "x")
    ]


def proposed_engines(v: Verdict) -> Dict[str, List[str]]:
    return {kind: working(v, kind) for kind in KINDS}


def recovered_engines(v: Verdict) -> List[str]:
    """Disabled engines that passed a kind: worth re-enabling (a CloudFormation change)."""
    return [
        e for e in DISABLED_ENGINES if any(not v.get(k, {}).get(e, "x") for k in KINDS)
    ]


def regressions(current: Verdict, candidate: Verdict) -> List[str]:
    """``kind/engine`` that works in the live image and not in the candidate."""
    return [
        f"{kind}/{e}"
        for kind in KINDS
        for e in ENGINES
        if not current.get(kind, {}).get(e, "x") and candidate.get(kind, {}).get(e, "x")
    ]


def live_losses(
    current: Optional[Verdict], approved: Dict[str, List[str]]
) -> List[str]:
    """``kind/engine`` a person approved that the LIVE image no longer answers: search engines
    change under an unchanged OpenSERP (owner 2026-12-14), so the running image is tested daily.
    """
    if not current:
        return []
    return [
        f"{kind}/{e}"
        for kind in KINDS
        for e in approved.get(kind, [])
        if current.get(kind, {}).get(e, "x")
        and not str(current.get(kind, {}).get(e, "")).startswith(UNTESTED)
    ]


def recommendation(
    current: Optional[Verdict], candidate: Optional[Verdict]
) -> Tuple[str, List[str]]:
    """("go" | "no-go", why): no-go when the image that would run has no working engine for a
    kind, or the candidate lost an engine the live image has. A person decides either way.
    """
    v = candidate or current or {}
    reasons = [f"no working {kind} engine" for kind in KINDS if not working(v, kind)]
    if candidate and current:
        reasons += [f"the candidate lost {r}" for r in regressions(current, candidate)]
    return ("no-go" if reasons else "go"), reasons


def report_text(
    day: str,
    current: Optional[Verdict],
    candidate: Optional[Verdict],
    cand: Optional[Dict],
    approved: Dict[str, List[str]],
    approve_cmd: str,
    report: str,
) -> str:
    """The capability report (S3 and the alert, the same text). The decision asked for and how to
    give it come FIRST (Slack keeps only the first 8,000 characters), then each engine's result per
    kind and image, then every failure with what the engine returned (titles made plain).
    """
    rec, reasons = recommendation(current, candidate)
    proposed = proposed_engines(candidate or current or {})
    lost = live_losses(current, approved)
    lines = [
        f"OpenSERP capability test {day} (from the NAT, text and image, {len(ENGINES)} engines)",
        *(
            [f"REGRESSION: the live image no longer answers approved {', '.join(lost)}"]
            if lost
            else []
        ),
        f"Recommendation: {rec.upper()}"
        + (f" - {'; '.join(reasons)}" if reasons else ""),
        (
            f"Candidate build: {cand['version']} ({cand['digest']}), source "
            f"https://github.com/elasticfusion/openserp/commit/{cand['head']}"
            if cand
            else "Candidate build: none (the live image was tested)"
        ),
    ]
    for kind in KINDS:
        lines.append(
            f"Proposed {kind} engines: {', '.join(proposed[kind]) or 'none'} "
            f"(approved now: {', '.join(approved.get(kind, [])) or 'none - all enabled'})"
        )
    lines += [
        "Action: decide - nothing changes until a person does:",
        f"  {approve_cmd} --go      (use the proposed engines"
        + (" and promote the candidate to dev-latest)" if cand else ")"),
        f"  {approve_cmd} --no-go   (keep what runs now)",
        f"Full report: {report}",
        "",
        "Results (ok / FAIL):",
    ]
    tested = [
        (label, v) for label, v in (("live", current), ("candidate", candidate)) if v
    ]
    for label, v in tested:
        for kind in KINDS:
            cells = [f"{e} {'ok' if not v[kind][e] else 'FAIL'}" for e in ENGINES]
            lines.append(f"  {label} {kind}: {', '.join(cells)}")
    recovered = recovered_engines(candidate or current or {})
    if recovered:
        lines.append(
            f"Disabled engine(s) answering again: {', '.join(recovered)} - to use one, remove "
            "OPENSERP_<ENGINE>_DISABLED from both OpenSERP task definitions "
            "(cloudformation/compute.yaml); the next test then proposes it."
        )
    failures = [
        f"  {label} {kind}/{e}: {_clip(v[kind][e], 240)}"
        for label, v in tested
        for kind in KINDS
        for e in ENGINES
        if v[kind][e]
    ]
    if failures:
        lines += ["", "Failures:", *failures]
    return "\n".join(lines)


def refresh_pins(
    dockerfile: str, resolve: Callable[[str], str]
) -> Tuple[str, List[str], List[str]]:
    """(the Dockerfile with every ``FROM image:tag@sha256:...`` pin at the tag's current digest,
    what changed, the pins whose digest could not be read - left as they are)."""
    changes: List[str] = []
    unknown: List[str] = []

    def one(m: "re.Match[str]") -> str:
        image, tag, pinned = m.group(2), m.group(3), m.group(4)
        current = resolve(f"{image}:{tag}")
        if not current:
            unknown.append(f"{image}:{tag}")
        elif current != pinned:
            changes.append(f"{image}:{tag} {pinned[:19]} -> {current[:19]}")
            return f"{m.group(1)}{image}:{tag}@{current}"
        return m.group(0)

    return PIN_RE.sub(one, dockerfile), changes, unknown


def patches_to_carry(log: Sequence[Tuple[str, str]]) -> List[str]:
    """Our commits to cherry-pick, from (sha, subject) oldest first: this updater's own pin
    commits are left out (the pins are refreshed again on the new release anyway)."""
    return [sha for sha, subject in log if not subject.startswith(PIN_COMMIT_SUBJECT)]


def release_hold_reason(
    changed_files: Sequence[str], go_mod_diff: str, age_days: float
) -> str:
    """Why a new upstream release must wait for a person ("" = it may be built): too new, or it
    changes the build / CI files, or adds ``replace`` directives or new modules."""
    if age_days < MIN_RELEASE_AGE_DAYS:
        return f"released {age_days:.1f} days ago (waits {MIN_RELEASE_AGE_DAYS} days)"
    sensitive = sorted(f for f in changed_files if SENSITIVE_PATHS.match(f))
    if sensitive:
        return "changes build / CI files: " + ", ".join(sensitive[:8])
    added = _go_mod_lines(go_mod_diff, "+")
    if any(line.startswith("replace") or "=>" in line for line in added):
        return "adds replace directives to go.mod"
    removed = {_module_of(line) for line in _go_mod_lines(go_mod_diff, "-")}
    new_modules = [m for m in map(_module_of, added) if m and m not in removed]
    if new_modules:
        return "adds Go modules: " + ", ".join(new_modules[:8])
    return ""


def _go_mod_lines(diff: str, sign: str) -> List[str]:
    """The added ("+") or removed ("-") go.mod lines, comments dropped."""
    out = []
    for line in diff.splitlines():
        if line.startswith(sign) and not line.startswith(sign * 3):
            text = line[1:].split("//", 1)[0].strip()
            if text:
                out.append(text)
    return out


def _module_of(line: str) -> str:
    """The module path a go.mod require line names ("" for anything else)."""
    words = line.split()
    if words and words[0] == "require":
        words = words[1:]
    return words[0] if len(words) >= 2 and "/" in words[0] else ""


def version_tag(release: str, head: str) -> str:
    return f"{release}-wwii-{head[:12]}"


def built_this_week(
    dev_tags: Sequence[str], pushed_at: str, version: str, today: _dt.date
) -> bool:
    """Whether ``dev-latest`` (its tags, push time) is already ``version``, built this ISO week."""
    if version not in dev_tags:
        return False
    try:
        pushed = _dt.datetime.fromisoformat(
            str(pushed_at).replace("Z", "+00:00")
        ).date()
    except ValueError:
        return False
    return pushed.isocalendar()[:2] == today.isocalendar()[:2]


def restart_decision(target: str, running: str, phase3_running: bool) -> str:
    """ "none" (dev already runs it), "restart", or "wait" (a Phase 3 task is running)."""
    if not target or target == running:
        return "none"
    return "wait" if phase3_running else "restart"


# --- side effects ---------------------------------------------------------------------------


def log(event: str, **fields: object) -> None:
    """One structured line (the CodeBuild log is in CloudWatch)."""
    detail = " ".join(f"{k}={v}" for k, v in fields.items())
    print(f"OBSERV openserp_updater.{event} {detail}", flush=True)


_budget_s = float(DEADLINE_S)  # the current step's budget (main sets it per step)


def _remaining() -> float:
    left = _budget_s - (time.monotonic() - _started)
    if left <= 0:
        raise UpdaterError(
            "the run is over its time budget", "see the CodeBuild log for the slow step"
        )
    return left


def run(
    cmd: Sequence[str],
    cwd: Optional[Path] = None,
    check: bool = True,
    show: bool = False,
) -> str:
    """Run ``cmd`` within the run's time budget. Its output is printed when it fails (and with
    ``show``), so the build log holds what went wrong; the alert gets its tail."""
    try:
        out = subprocess.run(
            list(cmd),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_remaining(),
        )
    except subprocess.TimeoutExpired:
        raise UpdaterError(
            f"{' '.join(cmd[:3])} ran past the run's time budget",
            "see the CodeBuild log for the slow step",
        ) from None
    if show or (check and out.returncode != 0):
        print(f"$ {' '.join(cmd[:6])}\n{out.stdout}\n{out.stderr}", flush=True)
    if check and out.returncode != 0:
        tail = (out.stdout + "\n" + out.stderr).strip()[-1500:]
        raise UpdaterError(
            f"{' '.join(cmd[:3])} failed (exit {out.returncode}):\n{tail}",
            "see the CodeBuild log for the full output",
        )
    return out.stdout


class AwsError(UpdaterError):
    def __init__(self, what: str, code: str):
        super().__init__(what, "check the updater role's access (CloudFormation)")
        self.code = code


def aws(*args: str) -> Dict:
    """The AWS CLI's JSON answer; a failure raises ``AwsError`` with the service's error code."""
    out = subprocess.run(
        ["aws", *args, "--output", "json"],
        capture_output=True,
        text=True,
        timeout=min(_remaining(), 300),
    )
    if out.returncode != 0:
        m = re.search(r"\(([A-Za-z]+(?:Exception|Error|Fault)?)\)", out.stderr)
        code = m.group(1) if m else "Unknown"
        raise AwsError(
            f"aws {' '.join(args[:2])} failed: {_clip(out.stderr.strip())}", code
        )
    return json.loads(out.stdout) if out.stdout.strip() else {}


def _clip(text: str, limit: int = 400) -> str:
    """``text`` cut to ``limit`` chars keeping its START (the error code and who was denied what)
    and its END (why): the middle is elided. A tail-only cut lost "AccessDenied ... not
    authorized to perform ecr:DescribeImages" (2026-12-13)."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    half = (limit - 5) // 2
    return f"{text[:half]} ... {text[-half:]}"


def env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise UpdaterError(
            f"{name} is not set",
            "check the CodeBuild project's environment (CloudFormation)",
        )
    return value


def env_name() -> str:
    return os.environ.get("ENV_NAME", "dev")


def build_link() -> str:
    build_id = os.environ.get("CODEBUILD_BUILD_ID", "")
    region = os.environ.get("AWS_REGION", "us-east-1")
    if not build_id:
        return ""
    project = build_id.partition(":")[0]
    return (
        f"https://{region}.console.aws.amazon.com/codesuite/codebuild/projects/{project}/build/"
        f"{urllib.parse.quote(build_id, safe='')}/?region={region}"
    )


def alert(subject: str, body: str) -> None:
    link = build_link()
    text = f"{body}\n\nBuild log: {link}" if link else body
    aws(
        "sns",
        "publish",
        "--topic-arn",
        env("ALERT_TOPIC_ARN"),
        "--subject",
        f"{subject} ({env_name()})"[:99],
        "--message",
        text[:20000],
    )
    log("alerted", subject=subject.replace(" ", "_")[:80])


def write_deploy_key(home: Path) -> Path:
    """The fork's deploy key on disk (mode 0600 from creation) for the push only."""
    secret = aws(
        "secretsmanager", "get-secret-value", "--secret-id", env("DEPLOY_KEY_SECRET")
    )
    key = str(secret.get("SecretString", "")).strip()
    if not key or KEY_PLACEHOLDER in key:
        raise UpdaterError(
            "the fork deploy key is not set",
            f"put the private deploy key of elasticfusion/openserp (write access) in the "
            f"secret {env('DEPLOY_KEY_SECRET')} (aws secretsmanager put-secret-value)",
        )
    ssh = home / ".ssh"
    ssh.mkdir(mode=0o700, parents=True, exist_ok=True)
    key_path = ssh / "id_ed25519"
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(key + "\n")
    host_key = os.environ.get("GITHUB_HOST_KEY") or GITHUB_HOST_KEY_DEFAULT
    (ssh / "known_hosts").write_text(
        host_key + "\n"
    )  # pinned: never trust-on-first-use
    return key_path


def resolve_digest(image_tag: str) -> str:
    out = run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            image_tag,
            "--format",
            "{{json .Manifest}}",
        ],
        check=False,
    )
    try:
        return str(json.loads(out).get("digest", ""))
    except (ValueError, AttributeError):
        return ""


def ecr_digest(repo: str, tag: str) -> str:
    """The digest ``tag`` names ("" when no image has it); any other error raises."""
    try:
        images = aws(
            "ecr",
            "describe-images",
            "--repository-name",
            repo,
            "--image-ids",
            f"imageTag={tag}",
        )
    except AwsError as e:
        if e.code == "ImageNotFoundException":
            return ""
        raise
    details = images.get("imageDetails") or []
    return str(details[0].get("imageDigest", "")) if details else ""


def ecr_tag(repo: str, digest: str, tag: str) -> None:
    """Point ``tag`` at ``digest`` (the manifest re-put with its media type, as
    scripts/image_pin.sh does); already there is fine, any other failure raises."""
    got = aws(
        "ecr",
        "batch-get-image",
        "--repository-name",
        repo,
        "--image-ids",
        f"imageDigest={digest}",
        "--accepted-media-types",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
    )
    images = got.get("images") or []
    if not images:
        raise UpdaterError(
            f"ECR has no image {digest[:19]} in {repo}",
            "it may have expired; check the repository's lifecycle policy",
        )
    image = images[0]
    try:
        aws(
            "ecr",
            "put-image",
            "--repository-name",
            repo,
            "--image-tag",
            tag,
            "--image-digest",
            digest,
            "--image-manifest",
            image["imageManifest"],
            "--image-manifest-media-type",
            image.get("imageManifestMediaType", ""),
        )
    except AwsError as e:
        if e.code != "ImageAlreadyExistsException":
            raise


REPORT_RESERVE_S = (
    120  # kept back in the test step for the report, the proposal and the alert
)
# a blocked engine times out here, not at the 120 s a build step allows
SEARCH_TIMEOUT_S = 45


def search(base: str, engine: str, query: str, kind: str = "search") -> List[Dict]:
    url = f"{base}/{engine}/{kind}?" + urllib.parse.urlencode(
        {"text": query, "limit": "10"}
    )
    try:
        with urllib.request.urlopen(  # noqa: S310 - our own container
            url, timeout=min(float(SEARCH_TIMEOUT_S), _remaining())
        ) as resp:
            data = json.loads(resp.read())
    except UpdaterError:
        raise
    except (
        Exception
    ):  # noqa: BLE001 - an engine that fails is "no rows" (judged by the verdict)
        return []
    rows = data if isinstance(data, list) else data.get("results", [])
    return [r for r in rows if isinstance(r, dict)]


RETRY_MIN_LEFT_S = (
    120  # a retry only with room for two more 45 s searches in the budget
)
_probe_retries = {
    "asked": 0,
    "recovered": 0,
}  # this run's probe retries (said in "probed")


def probe(base: str, seconds: float) -> Results:
    """Every engine, for each kind, with that kind's queries, within ``seconds``. An engine's kind
    stops at its first query still off topic after one retry (one failure already fails it, and a
    blocked engine's timeouts would use up the budget). A query not asked is absent: the verdict
    says "not tested"."""
    results: Results = {kind: {} for kind in KINDS}
    _probe_retries.update(asked=0, recovered=0)
    ends = time.monotonic() + seconds

    def left() -> float:  # never past the step's budget, less what the report needs
        step_left = _budget_s - (time.monotonic() - _started) - REPORT_RESERVE_S
        return min(ends - time.monotonic(), step_left)

    for engine in ENGINES:
        for kind in KINDS:
            asked = results[kind].setdefault(engine, {})
            for query in QUERIES[kind]:
                if left() < SEARCH_TIMEOUT_S + PROBE_PAUSE_S:
                    log("probe_out_of_time", engine=engine, kind=kind)
                    return results
                rows = search(base, engine, query, kind)
                time.sleep(PROBE_PAUSE_S)  # polite spacing, as the pipeline's searches
                if not on_topic(query, rows) and left() > RETRY_MIN_LEFT_S:
                    # once more: a fresh browser profile's first request may meet a consent page
                    log(
                        "probe_retry",
                        engine=engine,
                        kind=kind,
                        query=query[:60],
                        got=answer_summary(rows),
                    )
                    rows = search(base, engine, query, kind)
                    time.sleep(PROBE_PAUSE_S)
                    _probe_retries["asked"] += 1
                    _probe_retries["recovered"] += int(on_topic(query, rows))
                asked[query] = rows
                if not on_topic(query, rows):
                    break
    return results


def wait_healthy(base: str, seconds: int = 120) -> None:
    ends = time.monotonic() + seconds
    while time.monotonic() < ends:
        try:
            with urllib.request.urlopen(
                f"{base}/ready", timeout=5
            ) as resp:  # noqa: S310
                if resp.status == 200:
                    return
        except Exception:  # noqa: BLE001 - not up yet
            pass
        time.sleep(3)
    raise UpdaterError(
        "the candidate OpenSERP never answered /ready",
        "see the container log in the build log",
    )


# --- the run --------------------------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = True) -> str:
    return run(["git", *args], cwd=repo, check=check)


EGRESS_WAIT_S = (
    180  # a NAT the launcher just created can be "available" before it passes traffic
)
EGRESS_RETRY_S = 10


def wait_for_egress(
    host: str = "github.com",
    port: int = 443,
    seconds: float = EGRESS_WAIT_S,
    connect=socket.create_connection,
    sleep=time.sleep,
    clock=time.monotonic,
) -> int:
    """Wait until ``host:port`` accepts a TCP connection (the NAT passes traffic); returns the
    attempts taken. 2026-12-14: the 09:00 run cloned within a minute of a brand-new NAT turning
    "available" and timed out; the same NAT worked hours later. Raises UpdaterError after
    ``seconds``."""
    deadline = clock() + seconds
    attempts = 0
    while True:
        attempts += 1
        try:
            connect((host, port), timeout=EGRESS_RETRY_S).close()
            if attempts > 1:
                log("egress_ready", host=host, attempts=attempts)
            return attempts
        except OSError as e:
            if clock() >= deadline:
                raise UpdaterError(
                    f"no egress to {host}:{port} after {int(seconds)} s "
                    f"({attempts} tries: {type(e).__name__})",
                    "check the NAT (nat-manager log / the Networking UP notice) and the private "
                    "route table's 0.0.0.0/0 route; the next daily run retries",
                ) from e
            sleep(EGRESS_RETRY_S)


def clone(work: Path) -> Tuple[Path, str, str]:
    """(the checkout, upstream's newest release, ours)."""
    repo = work / "openserp"
    wait_for_egress()
    run(["git", "clone", "--quiet", "--", env("FORK_HTTPS_URL"), str(repo)])
    _git(repo, "config", "user.name", "wwii-openserp-updater")
    _git(repo, "config", "user.email", "openserp-updater@users.noreply.github.com")
    _git(
        repo,
        "fetch",
        "--quiet",
        "--no-tags",
        "--prune",
        "--",
        env("UPSTREAM_URL"),
        "+refs/tags/*:refs/upstream-tags/*",
    )
    refs = _git(
        repo, "for-each-ref", "--format=%(refname)", "refs/upstream-tags"
    ).split()
    upstream = latest_release([r.rsplit("/", 1)[-1] for r in refs])
    branches = [
        b.strip().replace("origin/", "", 1)
        for b in _git(repo, "branch", "-r", "--format=%(refname:short)").split()
    ]
    ours = our_release(branches)
    if not upstream or not ours:
        raise UpdaterError(
            f"no release found (upstream {upstream}, ours {ours})",
            "check the fork's wwii/v* branches and upstream's tags",
        )
    return repo, upstream, ours


def _tag_moved(repo: Path, ours: str) -> bool:
    """Whether upstream's tag ``ours`` no longer points at the base of our branch."""
    base = _git(repo, "rev-list", "-n1", f"refs/upstream-tags/{ours}").strip()
    merged = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base, f"origin/{BRANCH_PREFIX}{ours}"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=min(_remaining(), 120),
    )
    if merged.returncode not in (0, 1):
        raise UpdaterError(
            f"git merge-base failed (exit {merged.returncode}): {merged.stderr.strip()[-300:]}",
            "check the fork's branch and upstream's tag",
        )
    return merged.returncode == 1


def _release_age_days(repo: Path, tag: str) -> float:
    """Days since upstream created the tag (an annotated tag's own date, else its commit's); 0
    when unknown, so an unreadable date waits like a new release."""
    when = _git(
        repo,
        "for-each-ref",
        "--format=%(creatordate:unix)",
        f"refs/upstream-tags/{tag}",
    ).strip()
    try:
        return max(0.0, (time.time() - int(when)) / 86400)
    except ValueError:
        return 0.0


def rebase(repo: Path, upstream: str, ours: str) -> Tuple[str, str, List[str]]:
    """(our branch, its release, notes): onto ``upstream`` when that is a newer release that may
    be built, else ours as it is."""
    branch = f"{BRANCH_PREFIX}{ours}"
    if _tag_moved(repo, ours):
        raise UpdaterError(
            f"upstream's tag {ours} no longer points at the base of {branch}",
            "a moved release tag is a supply-chain warning: compare the tag with the fork's "
            "branch before anything is built",
        )
    if not newer(upstream, ours):
        _git(repo, "checkout", "--quiet", "-B", branch, f"origin/{branch}")
        return branch, ours, []
    changed = _git(
        repo,
        "diff",
        "--name-only",
        f"refs/upstream-tags/{ours}",
        f"refs/upstream-tags/{upstream}",
    ).split()
    go_mod = _git(
        repo,
        "diff",
        f"refs/upstream-tags/{ours}",
        f"refs/upstream-tags/{upstream}",
        "--",
        "go.mod",
    )
    hold = release_hold_reason(changed, go_mod, _release_age_days(repo, upstream))
    if hold:
        log("release_held", release=upstream, why=hold.replace(" ", "_")[:120])
        if not hold.startswith("released") and not _hold_alerted(upstream):
            alert(
                f"OpenSERP {upstream} needs review before it is built",
                f"Upstream {upstream} {hold} ({len(changed)} files changed since {ours}). "
                f"Action: review the diff (git diff {ours} {upstream} in karust/openserp); "
                f"to approve, push branch {BRANCH_PREFIX}{upstream} (our patches cherry-picked "
                f"onto {upstream}) to the fork - the updater then builds it.",
            )
            _mark_hold_alerted(upstream)  # after the alert: a failed send is sent again
        _git(repo, "checkout", "--quiet", "-B", branch, f"origin/{branch}")
        return branch, ours, [f"{upstream} held: {hold}"]
    log_lines = _git(
        repo,
        "log",
        "--reverse",
        "--no-merges",
        "--format=%H %s",
        f"refs/upstream-tags/{ours}..origin/{branch}",
    ).splitlines()
    picks = patches_to_carry([tuple(line.split(" ", 1)) for line in log_lines if " " in line])  # type: ignore[misc]
    new_branch = f"{BRANCH_PREFIX}{upstream}"
    _git(
        repo, "checkout", "--quiet", "-b", new_branch, f"refs/upstream-tags/{upstream}"
    )
    for sha in picks:
        _cherry_pick(repo, sha, upstream, new_branch, ours, len(picks))
    return (
        new_branch,
        upstream,
        [f"rebased {len(picks)} patches from {ours} onto {upstream}"],
    )


def _cherry_pick(
    repo: Path, sha: str, upstream: str, branch: str, ours: str, n: int
) -> None:
    picked = subprocess.run(
        ["git", "cherry-pick", "-x", sha], cwd=repo, capture_output=True, text=True
    )
    if picked.returncode == 0:
        return
    if not _git(
        repo, "status", "--porcelain"
    ).strip():  # empty: upstream adopted the patch
        _git(repo, "cherry-pick", "--skip")
        log("patch_adopted_upstream", commit=sha[:10])
        return
    conflicts = _git(repo, "diff", "--name-only", "--diff-filter=U").split()
    raise UpdaterError(
        f"our patch {sha[:10]} does not apply to upstream {upstream} "
        f"(conflicts: {', '.join(conflicts) or 'see the log'})",
        f"rebase it by hand: in the fork, branch {branch} from {upstream} and cherry-pick the "
        f"{n} commits of {BRANCH_PREFIX}{ours} past {ours}",
    )


def _held_seen() -> List[str]:
    """The releases whose hold was already alerted (SSM ``HOLD_PARAM``)."""
    value = aws("ssm", "get-parameter", "--name", env("HOLD_PARAM"))["Parameter"][
        "Value"
    ]
    return [r for r in str(value).split(",") if r and r != "-"]


def _hold_alerted(release: str) -> bool:
    """Whether ``release``'s hold was already said (once, not every day until a person acts)."""
    return release in _held_seen()


def _mark_hold_alerted(release: str) -> None:
    """Record the alert - after it was sent, so a failed send is sent again next run."""
    value = ",".join(_held_seen()[-20:] + [release])
    aws(
        "ssm",
        "put-parameter",
        "--name",
        env("HOLD_PARAM"),
        "--value",
        value,
        "--overwrite",
    )


def refresh_base_pins(repo: Path) -> List[str]:
    dockerfile = repo / "Dockerfile"
    text, changes, unknown = refresh_pins(dockerfile.read_text(), resolve_digest)
    notes = list(changes)
    if unknown:
        notes.append("digest unreadable (left pinned): " + ", ".join(unknown))
        log("pins_unreadable", images=",".join(unknown))
    if changes:
        dockerfile.write_text(text)
        _git(
            repo,
            "commit",
            "--quiet",
            "-am",
            f"{PIN_COMMIT_SUBJECT}\n\n" + "\n".join(changes),
        )
    return notes


def export_source(repo: Path, work: Path) -> Path:
    """The commit's files with no ``.git``: what untrusted code is built and tested from."""
    src = work / "src"
    shutil.rmtree(src, ignore_errors=True)
    src.mkdir(parents=True)
    archive = work / "src.tar"
    run(["git", "archive", "--format=tar", "-o", str(archive), "HEAD"], cwd=repo)
    run(
        [
            "tar",
            "-xf",
            str(archive),
            "-C",
            str(src),
            "--no-same-owner",
            "--no-same-permissions",
        ]
    )
    return src


def builder_image(src: Path) -> str:
    for m in PIN_RE.finditer((src / "Dockerfile").read_text()):
        if m.group(2).endswith("golang"):
            return f"{m.group(2)}:{m.group(3)}@{m.group(4)}"
    raise UpdaterError(
        "no pinned golang image in the Dockerfile",
        "the Dockerfile's build stage must be FROM golang:<tag>@sha256:...",
    )


_SANDBOX = [
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
    "--pids-limit",
    "512",
]


def install_trivy(work: Path) -> Path:
    version, sha = env("TRIVY_VERSION"), env("TRIVY_SHA256")
    tgz = work / "trivy.tgz"
    run(
        [
            "curl",
            "-sSfL",
            "-o",
            str(tgz),
            f"https://github.com/aquasecurity/trivy/releases/download/v{version}/"
            f"trivy_{version}_Linux-64bit.tar.gz",
        ]
    )
    if hashlib.sha256(tgz.read_bytes()).hexdigest() != sha:
        raise UpdaterError(
            f"trivy {version} checksum mismatch",
            "verify TRIVY_SHA256 against the release's checksums.txt",
        )
    run(["tar", "-xzf", str(tgz), "-C", str(work), "trivy"])
    return work / "trivy"


CREDENTIAL_ENDPOINTS = ("169.254.170.2", "169.254.169.254")  # blocked for containers
EGRESS_CONTROL = "https://proxy.golang.org/"  # must answer: proves curl and egress work
SANDBOX_OK = (
    "SANDBOX-OK-42"  # printed only by running the check: the script says $((6*7))
)


def sandbox_script() -> str:
    """Shell that prints ``SANDBOX-OK`` only when every credential endpoint is NOT reachable and
    the egress control IS (so a missing curl, a broken container or no network never passes).
    """
    blocked = " ".join(CREDENTIAL_ENDPOINTS)
    return (
        "set -u; command -v curl >/dev/null || { echo NO-CURL; exit 3; }; "
        f"for ip in {blocked}; do "
        'if curl -s -m 3 -o /dev/null "http://$ip/"; then echo "REACHABLE-$ip"; exit 1; fi; '
        "done; "
        f"curl -s -m 10 -o /dev/null {EGRESS_CONTROL} || {{ echo NO-EGRESS; exit 2; }}; "
        "echo SANDBOX-OK-$((6*7))"
    )


def verify_sandbox(image: str, work: Path) -> None:
    """Before any untrusted code runs, in BOTH paths it runs in - ``docker run`` (tests, probe)
    and ``docker build`` (the image's RUN steps) - a container must not reach the build's
    credential / metadata endpoints (buildspec.yml blocks them in DOCKER-USER) while ordinary
    egress works. Anything else stops the run before it builds."""
    script = sandbox_script()
    ran = subprocess.run(
        ["docker", "run", "--rm", *_SANDBOX, image, "sh", "-c", script],
        capture_output=True,
        text=True,
        timeout=min(_remaining(), 300),
    )
    ctx = work / "sandbox-check"
    ctx.mkdir(parents=True, exist_ok=True)
    (ctx / "Dockerfile").write_text(f"FROM {image}\nRUN {script}\n")
    built = subprocess.run(
        ["docker", "build", "--no-cache", "--progress=plain", str(ctx)],
        capture_output=True,
        text=True,
        timeout=min(_remaining(), 600),
    )
    for path, out in (("docker run", ran), ("docker build", built)):
        text = out.stdout + out.stderr
        if out.returncode != 0 or SANDBOX_OK not in text:
            raise UpdaterError(
                f"the sandbox check failed in {path} (exit {out.returncode}): "
                + " ".join(re.findall(r"REACHABLE-\S+|NO-CURL|NO-EGRESS", text))[:200],
                "nothing was built; check the iptables DOCKER-USER rules in buildspec.yml and "
                "that the builder image has curl",
            )
    log("sandbox_verified", image=image[:60])


def build_and_check(src: Path, work: Path) -> str:
    """The candidate image's local tag: tested, built and scanned from ``src`` (no ``.git``)."""
    verify_sandbox(builder_image(src), work)
    run(
        [
            "docker",
            "run",
            "--rm",
            *_SANDBOX,
            "--memory",
            "3g",
            "-v",
            f"{src}:/src:ro",
            "--tmpfs",
            "/tmp:exec,size=2g",
            "-e",
            "GOCACHE=/tmp/gocache",
            "-e",
            "GOPATH=/tmp/go",
            "-e",
            "GOFLAGS=-buildvcs=false",
            "-w",
            "/src",
            builder_image(src),
            "sh",
            "-c",
            "go vet ./... && go test -short ./...",
        ],
        show=True,
    )
    run(["docker", "build", "-t", "openserp-candidate", str(src)], show=True)
    trivy = install_trivy(work)
    run(
        [
            str(trivy),
            "image",
            "--severity",
            "HIGH,CRITICAL",
            "--ignore-unfixed",
            "--exit-code",
            "1",
            "--timeout",
            "15m",
            "--db-repository",
            "public.ecr.aws/aquasecurity/trivy-db",
            "openserp-candidate",
        ],
        show=True,
    )
    return "openserp-candidate"


def probe_image(image: str, seconds: float) -> Results:
    """Run ``image`` (a local tag or ``<repo>@<digest>``, pulled with the build's ECR login) in
    the sandbox and test it (``probe``) within ``seconds``; the container is removed after.
    """
    begun = time.monotonic()  # the pull and start-up count toward ``seconds``
    run(["docker", "rm", "-f", "openserp-probe"], check=False)
    run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            "openserp-probe",
            *_SANDBOX,
            "--memory",
            "2g",
            "-p",
            "127.0.0.1:7001:7001",
            image,
            "serve",
            "--host",
            "0.0.0.0",
            "--port",
            "7001",
        ]
    )
    try:
        wait_healthy("http://127.0.0.1:7001", seconds=int(min(120, seconds)))
        return probe("http://127.0.0.1:7001", seconds - (time.monotonic() - begun))
    finally:
        run(
            ["docker", "logs", "--tail", "250", "openserp-probe"],
            check=False,
            show=True,
        )
        run(["docker", "rm", "-f", "openserp-probe"], check=False)


def push_branch(repo: Path, branch: str) -> None:
    """Push the branch to the fork over ssh; the deploy key exists on disk for this push only."""
    key = write_deploy_key(Path.home())
    try:
        _git(repo, "remote", "set-url", "--push", "origin", env("FORK_SSH_URL"))
        _git(repo, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
    finally:
        key.unlink(missing_ok=True)


def stage_candidate(
    image: str, repo: Path, branch: str, release: str, notes: List[str]
) -> Dict[str, object]:
    """The built image, tested by go vet/test and trivy, pushed under its version tag only - the
    fork's branch first (every image's source is in the fork). ``dev-latest`` is NOT moved: a
    person decides (scripts/approve_openserp_engines.py --go). Returns the candidate."""
    uri, name = env("ECR_REPO_URI"), env("ECR_REPO_NAME")
    head = _git(repo, "rev-parse", "HEAD").strip()
    version = version_tag(release, head)
    push_branch(repo, branch)  # provenance first
    run(["docker", "tag", image, f"{uri}:{version}"])
    run(["docker", "push", "--quiet", f"{uri}:{version}"])
    digest = ecr_digest(name, version)
    log("staged", version=version, digest=digest[:19])
    return _candidate(name, version, release, head, digest, image, notes)


def _candidate(
    name: str,
    version: str,
    release: str,
    head: str,
    digest: str,
    image: str,
    notes: List[str],
) -> Dict[str, object]:
    return {
        "repo": name,
        "version": version,
        "release": release,
        "head": head,
        "digest": digest,
        "image": image,
        "notes": "; ".join(notes) or "base images current",
    }


def _image_details(tag: str = DEV_TAG) -> Dict:
    """``tag``'s ECR image details ({} when there is no such image)."""
    try:
        images = aws(
            "ecr",
            "describe-images",
            "--repository-name",
            env("ECR_REPO_NAME"),
            "--image-ids",
            f"imageTag={tag}",
        )
    except AwsError as e:
        if e.code == "ImageNotFoundException":
            return {}
        raise
    return (images.get("imageDetails") or [{}])[0]


def phase3_running() -> bool:
    tasks = aws(
        "ecs",
        "list-tasks",
        "--cluster",
        env("CLUSTER"),
        "--family",
        env("PHASE3_FAMILY"),
        "--desired-status",
        "RUNNING",
    )
    return bool(tasks.get("taskArns"))


def restart_services() -> None:
    """Each dev OpenSERP service: a new deployment (re-reads ``dev-latest``), waited on until
    stable; a deployment that does not settle stops here (``dev-running`` is not moved).
    """
    for service in env("SERVICES").split(","):
        aws(
            "ecs",
            "update-service",
            "--cluster",
            env("CLUSTER"),
            "--service",
            service,
            "--force-new-deployment",
        )
        run(
            [
                "aws",
                "ecs",
                "wait",
                "services-stable",
                "--cluster",
                env("CLUSTER"),
                "--services",
                service,
            ]
        )
        log("restarted", service=service)


def ensure_dev_runs_latest() -> None:
    name = env("ECR_REPO_NAME")
    target, running = ecr_digest(name, DEV_TAG), ecr_digest(name, RUNNING_TAG)
    decision = restart_decision(target, running, phase3_running())
    log("restart_decision", decision=decision, target=target[:19], running=running[:19])
    if decision == "restart":
        restart_services()
        ecr_tag(name, target, RUNNING_TAG)
    elif decision == "wait":
        age_days = _age_days(_image_details().get("imagePushedAt", ""))
        if age_days >= RESTART_PENDING_ALERT_DAYS:
            alert(
                "OpenSERP restart pending",
                f"A new OpenSERP image has waited {age_days} days for a moment with no Phase 3 "
                f"task running. Action: restart the OpenSERP services between Phase 3 runs "
                f"(aws ecs update-service --force-new-deployment for {env('SERVICES')}).",
            )


def _age_days(iso: object) -> int:
    try:
        pushed = _dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return 0
    return (_dt.datetime.now(_dt.timezone.utc) - pushed).days


def build_if_new(work: Path) -> Optional[Dict[str, object]]:
    """The candidate to test, or None when ``dev-latest`` is already this week's build of the
    current source. A candidate staged this week (waiting for a decision) is reused, not rebuilt.
    """
    repo, upstream, ours = clone(work)
    branch, release, notes = rebase(repo, upstream, ours)
    notes += refresh_base_pins(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()
    version = version_tag(release, head)
    today = _dt.date.today()
    dev = _image_details()
    if built_this_week(
        dev.get("imageTags") or [], dev.get("imagePushedAt", ""), version, today
    ):
        log("current", release=release, version=version)
        return None
    staged = _image_details(version)
    if built_this_week(
        staged.get("imageTags") or [], staged.get("imagePushedAt", ""), version, today
    ):
        digest = str(staged.get("imageDigest", ""))
        log("staged_reused", version=version, digest=digest[:19])
        name, uri = env("ECR_REPO_NAME"), env("ECR_REPO_URI")
        return _candidate(
            name, version, release, head, digest, f"{uri}@{digest}", notes
        )
    src = export_source(repo, work)
    image = build_and_check(src, work)
    return stage_candidate(image, repo, branch, release, notes)


# --- the daily capability test and its go / no-go (owner 2026-12-14) -------------------------


def _ddb_get(key: str) -> Dict[str, str]:
    """A cache-table row's string attributes ({} when there is none)."""
    item = (
        aws(
            "dynamodb",
            "get-item",
            "--table-name",
            env("CACHE_TABLE"),
            "--key",
            json.dumps({"cache_key": {"S": key}}),
            "--consistent-read",  # a decision just made is seen
        ).get("Item")
        or {}
    )
    return {k: v.get("S", "") for k, v in item.items() if isinstance(v, dict)}


def _ddb_set(key: str, expect: Dict[str, str], values: Dict[str, str]) -> bool:
    """SET ``values`` on the row (creating it if absent), only while its ``expect`` attributes
    still hold - so a person's decision made meanwhile is never overwritten. Other attributes are
    kept. False when ``expect`` no longer holds: nothing is written."""
    values = {k: v for k, v in values.items() if k != "cache_key"}
    names = {f"#v{i}": k for i, k in enumerate(values)}
    names.update({f"#e{i}": k for i, k in enumerate(expect)})
    vals = {f":v{i}": {"S": str(v)} for i, v in enumerate(values.values())}
    vals.update({f":e{i}": {"S": str(v)} for i, v in enumerate(expect.values())})
    args = [
        "dynamodb",
        "update-item",
        "--table-name",
        env("CACHE_TABLE"),
        "--key",
        json.dumps({"cache_key": {"S": key}}),
        "--update-expression",
        "SET " + ", ".join(f"#v{i} = :v{i}" for i in range(len(values))),
        "--expression-attribute-names",
        json.dumps(names),
        "--expression-attribute-values",
        json.dumps(vals),
    ]
    if expect:
        args += [
            "--condition-expression",
            " AND ".join(f"#e{i} = :e{i}" for i in range(len(expect))),
        ]
    try:
        aws(*args)
        return True
    except AwsError as e:
        if e.code == "ConditionalCheckFailedException":
            log("proposal_decided_meanwhile", key=key)
            return False
        raise


def _approved() -> Dict[str, List[str]]:
    """The approved engine sets ({} when a person has approved none yet); unknown names dropped
    (as src/utils/openserp_engines.parse_engines does)."""
    try:
        raw = json.loads(_ddb_get(APPROVED_KEY).get("engines") or "{}")
    except ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        k: [str(e) for e in raw[k] if str(e) in ENGINES]
        for k in KINDS
        if isinstance(raw.get(k), list)
    }


def fingerprint(engines: Dict[str, List[str]], digest: str) -> str:
    """One proposal's identity: its engine sets and its candidate image."""
    blob = json.dumps(
        [{k: sorted(engines.get(k, [])) for k in KINDS}, digest], sort_keys=True
    )
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _days_since(iso: str) -> int:
    """Whole days since ``iso``; a large number when it is empty (never done: due now)."""
    return _age_days(iso) if iso else 10**6


def approve_cmd() -> str:
    return (
        f"CACHE_TABLE={env('CACHE_TABLE')} python3 scripts/approve_openserp_engines.py"
    )


def put_report(day: str, text: str, data: Dict[str, object]) -> bool:
    """The report in S3: ``REPORT_PREFIX/<day>.md`` (``report_text``) and ``.json`` (the data).
    False when it could not be written (logged): the alert still carries the whole report.
    """
    bucket = env("DATA_BUCKET")
    try:
        for ext, body, ctype in (
            ("md", text, "text/markdown"),
            ("json", json.dumps(data, indent=1, sort_keys=True), "application/json"),
        ):
            with tempfile.NamedTemporaryFile("w", suffix=f".{ext}", delete=False) as f:
                f.write(body)
            try:
                aws(
                    "s3api",
                    "put-object",
                    "--bucket",
                    bucket,
                    "--key",
                    f"{REPORT_PREFIX}/{day}.{ext}",
                    "--body",
                    f.name,
                    "--content-type",
                    ctype,
                )
            finally:
                os.unlink(f.name)
    except AwsError as e:
        log("report_not_written", code=e.code, note="the alert carries the report")
        return False
    return True


def _due_again(prev: Dict[str, str], lost: Sequence[str]) -> bool:
    """A proposal seen before is said again: pending, every ``REMIND_DAYS``; after a no-go, only
    when it drops an approved engine the live image lost and the no-go is ``REMIND_DAYS`` old.
    """
    if prev.get("status") == "pending":
        return _days_since(prev.get("alerted_at", "")) >= REMIND_DAYS
    if prev.get("status") == "rejected" and lost:
        return _days_since(prev.get("decided_at", "")) >= REMIND_DAYS
    return False


def _new_proposal(
    fp: str,
    engines: Dict[str, List[str]],
    cand: Optional[Dict[str, object]],
    rec: str,
    report: str,
    prev: Dict[str, str],
) -> bool:
    """Replace the proposal row with a new pending one - only if it is still ``prev`` (a person
    deciding meanwhile wins). False when it changed."""
    expect = (
        {"fingerprint": prev["fingerprint"], "status": prev.get("status", "")}
        if prev.get("fingerprint")
        else {}
    )
    return _ddb_set(
        PROPOSAL_KEY,
        expect,
        {
            "status": "pending",
            "fingerprint": fp,
            "engines": json.dumps(engines),
            "candidate": json.dumps(
                {k: v for k, v in (cand or {}).items() if k != "image"}
            ),
            "recommendation": rec,
            "report": report,
            "created": _now_iso(),
            "alerted_at": "",  # first: a failed alert is sent again on the next run
            "decided_at": "",
            "decided_by": "",
        },
    )


def propose(
    engines: Dict[str, List[str]],
    cand: Optional[Dict[str, object]],
    rec: str,
    report: str,
    text: str,
    lost: Sequence[str] = (),
) -> str:
    """Write the proposal and alert it (Slack + email): once per change, again when due
    (``_due_again``). No proposal when nothing would change (no candidate, the approved sets still
    pass). Every write is conditioned on the row read, so a decision made meanwhile stands.
    Returns what was done (logged)."""
    digest = str((cand or {}).get("digest", ""))
    fp = fingerprint(engines, digest)
    prev = _ddb_get(PROPOSAL_KEY)
    approved = _approved()
    unchanged = all(sorted(engines[k]) == sorted(approved.get(k, [])) for k in KINDS)
    if not cand and unchanged and rec == "go":
        if prev.get("status") == "pending":
            _ddb_set(
                PROPOSAL_KEY,
                {"status": "pending", "fingerprint": prev.get("fingerprint", "")},
                {"status": "superseded", "decided_at": _now_iso()},
            )
        return "none_needed"
    lead = (
        f"OpenSERP regression: live lost {', '.join(lost)}; " if lost else "OpenSERP "
    )
    if prev.get("fingerprint") == fp:
        if not _due_again(prev, lost):
            return f"unchanged_{prev.get('status') or 'none'}"
        subject = f"{lead}go/no-go still waiting ({rec})"
        expect = {"fingerprint": fp, "status": prev.get("status", "")}
        if not _ddb_set(PROPOSAL_KEY, expect, {"status": "pending", "report": report}):
            return "decided_meanwhile"
    else:
        subject = f"{lead}go/no-go: {rec.upper()} recommended"
        if not _new_proposal(fp, engines, cand, rec, report, prev):
            return "decided_meanwhile"
    alert(subject, text)
    _ddb_set(
        PROPOSAL_KEY,
        {"fingerprint": fp, "status": "pending"},
        {"alerted_at": _now_iso()},
    )
    return "alerted"


def _say_untested(why: str) -> None:
    """No complete test today (``why``). Alerted when none completed for ``REMIND_DAYS``,
    counted from the first day without one when no test ever completed."""
    prev = _ddb_get(PROPOSAL_KEY)
    since = prev.get("tested_at") or prev.get("first_untested_at", "")
    if not since:
        _ddb_set(PROPOSAL_KEY, {}, {"first_untested_at": _now_iso()})
    days = _days_since(since) if since else 0
    log("matrix_" + why, days_since_test=days)
    if (
        days >= REMIND_DAYS
        and _days_since(prev.get("untested_alerted_at", "")) >= REMIND_DAYS
    ):
        _ddb_set(PROPOSAL_KEY, {}, {"untested_alerted_at": _now_iso()})
        alert(
            "OpenSERP capability test not completed",
            f"No complete OpenSERP capability test for {days} days (today: {why}). A test waits "
            "while a Phase 3 task runs (it shares the NAT's IP) and is incomplete when the step's "
            "30 minutes run out. Action: if Phase 3 keeps running through the updater's hour, "
            "move its ScheduleExpression (cloudformation/openserp_updater.yaml) to a quieter "
            "time; if the test runs out of time, see the build log's probe_retry and "
            "probe_out_of_time lines (slow engines) and raise MATRIX_BUDGET_S.",
        )


def _seen_twice(
    engines: Dict[str, List[str]], cand: Optional[Dict[str, object]]
) -> bool:
    """A change of engines with no new build (an engine lost OR gained) is proposed only when the
    previous complete test proposed the same sets: one bad or lucky day (a flaky engine, a
    blocked IP) is not a change. A new build is proposed at once."""
    seen = fingerprint(engines, "")
    prev = _ddb_get(PROPOSAL_KEY).get("last_seen", "")
    _ddb_set(PROPOSAL_KEY, {}, {"last_seen": seen})
    return bool(cand) or prev == seen


def _test_images(
    live: str, cand: Optional[Dict[str, object]]
) -> Tuple[Optional[Verdict], Optional[Verdict]]:
    """(live verdict, candidate verdict): the LIVE image first - the regression test is never
    the one starved of time - then the candidate, each with its share of the step."""
    uri = env("ECR_REPO_URI")
    each = (MATRIX_BUDGET_S - REPORT_RESERVE_S) / (2 if cand and live else 1)
    current_v = verdict(probe_image(f"{uri}@{live}", each)) if live else None
    candidate_v = verdict(probe_image(str(cand["image"]), each)) if cand else None
    return current_v, candidate_v


def assess(cand: Optional[Dict[str, object]]) -> None:
    """The daily capability test: every engine, text and image, for the live image and the
    candidate (if one was built); the report to S3; a proposal for a person to go / no-go. A
    partial test proposes nothing; a loss of an approved engine is proposed when seen twice.
    """
    if phase3_running():
        _say_untested("deferred")
        return
    name = env("ECR_REPO_NAME")
    live = ecr_digest(name, RUNNING_TAG) or ecr_digest(name, DEV_TAG)
    if not live and not cand:
        raise UpdaterError(
            "no OpenSERP image to test (no dev-running or dev-latest in ECR)",
            "check the ECR repository wwii-openserp and the deploy that seeds dev-latest",
        )
    current_v, candidate_v = _test_images(live, cand)
    rec, reasons = recommendation(current_v, candidate_v)
    engines = proposed_engines(candidate_v or current_v or {})
    approved = _approved()
    lost = live_losses(current_v, approved)
    gaps = untested(current_v) + untested(candidate_v)
    log(
        "probed",
        recommendation=rec,
        live_lost=",".join(lost) or "-",
        untested=",".join(gaps) or "-",
        search=",".join(engines["search"]) or "-",
        image=",".join(engines["image"]) or "-",
        candidate=str((cand or {}).get("version", "-")),
        # answers that were off-topic first and on topic when asked again: an engine flaky on
        # every first request would otherwise pass unseen
        retried=_probe_retries["asked"],
        retry_recovered=_probe_retries["recovered"],
    )
    day = _dt.date.today().isoformat()
    report = f"s3://{env('DATA_BUCKET')}/{REPORT_PREFIX}/{day}.md"
    text = report_text(
        day, current_v, candidate_v, cand, approved, approve_cmd(), report
    )
    data = {
        "day": day,
        "candidate": {k: v for k, v in (cand or {}).items() if k != "image"},
        "live_digest": live,
        "live": current_v,
        "candidate_verdict": candidate_v,
        "proposed": engines,
        "recommendation": rec,
        "reasons": reasons,
        "live_lost": lost,
        "untested": gaps,
    }
    if not put_report(day, text, data):
        report = "not written (see the build log)"
    if gaps:
        _say_untested("incomplete")  # never proposed from a partial test
        return
    _ddb_set(PROPOSAL_KEY, {}, {"tested_at": _now_iso()})
    if not _seen_twice(engines, cand):
        log(
            "change_seen_once",
            lost=",".join(lost) or "-",
            note="proposed if seen again",
        )
        return
    done = propose(engines, cand, rec, report, text, lost)
    log("proposal", done=done, report=report)


def main() -> int:
    work = Path(os.environ.get("WORK_DIR", "/tmp/openserp-updater"))
    work.mkdir(parents=True, exist_ok=True)
    failures = 0
    built: Dict[str, Optional[Dict[str, object]]] = {"candidate": None}
    # every step runs even when an earlier one fails: the live image is still tested, and a
    # pending restart never waits behind a failed build
    global _started, _budget_s
    steps = (
        (lambda: built.update(candidate=build_if_new(work)), DEADLINE_S),
        (lambda: assess(built["candidate"]), MATRIX_BUDGET_S),
        (ensure_dev_runs_latest, RESTART_BUDGET_S),
    )
    for step, budget in steps:
        _started, _budget_s = time.monotonic(), float(
            budget
        )  # each step its own budget
        try:
            step()
        except UpdaterError as e:
            failures += _say_failure(str(e), e.action)
        except (
            Exception
        ) as e:  # noqa: BLE001 - an unexpected error still alerts, with an action
            import traceback

            traceback.print_exc()
            failures += _say_failure(
                f"unexpected {type(e).__name__}: {e}",
                "see the traceback in the build log",
            )
    release_nat_lease()
    return 1 if failures else 0


NAT_LEASE_KEY = (
    "nat#lease#openserp-updater"  # written by the launcher Lambda before this build
)


def release_nat_lease() -> None:
    """Drop the NAT demand the launcher wrote for this build (the NAT may go when idle). A failed
    delete only logs: the lease's TTL (120 min) ends it anyway. Never raises."""
    global _started, _budget_s
    _started, _budget_s = (
        time.monotonic(),
        60.0,
    )  # its own budget: the steps may have used theirs
    table = os.environ.get("CACHE_TABLE", "")
    if not table:
        log("lease_not_released", note="CACHE_TABLE is not set; the lease TTL ends it")
        return
    try:
        aws(
            "dynamodb",
            "delete-item",
            "--table-name",
            table,
            "--key",
            json.dumps({"cache_key": {"S": NAT_LEASE_KEY}}),
        )
        log("lease_released", key=NAT_LEASE_KEY)
    except Exception as e:  # noqa: BLE001 - the TTL is the backstop
        log("lease_not_released", error=type(e).__name__, note="the lease TTL ends it")


_SAID: set = set()  # the failures already alerted in this run


def _say_failure(what: str, action: str) -> int:
    log("failed", what=what[:200].replace(" ", "_").replace("\n", "_"))
    if what in _SAID:
        # the same cause failing a second step: one alert per cause per run
        log("failed_again", note="already alerted in this run")
        return 1
    _SAID.add(what)
    try:
        alert("OpenSERP updater failed", f"{what}\nAction: {action}.")
    except (
        Exception
    ) as alert_error:  # noqa: BLE001 - the build fails anyway (the alarm says it)
        print(f"alert not sent: {alert_error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

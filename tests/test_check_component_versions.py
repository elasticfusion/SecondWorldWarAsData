"""scripts/check_component_versions.sh reads a forked submodule's releases from its `upstream`.

The openserp submodule's url is our fork (it carries local patches). A fork's tags stop at the
fork date, so comparing against the fork would call a stale OpenSERP "current" forever. With
`submodule.<path>.upstream` set, the check fetches release tags from upstream instead.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent / "scripts" / "check_component_versions.sh"
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(cwd, *args, date=None):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        **({"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}),
    }
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
    )


def _commit(repo, msg, tag=None, date="2026-01-01T00:00:00Z"):
    # Explicit dates: the script orders release tags by date, which one second cannot separate.
    (repo / "f.txt").write_text(msg)
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", msg, date=date)
    if tag:
        _git(repo, "tag", tag)


@pytest.fixture
def superproject(tmp_path):
    """upstream has v1 and v2; the fork was cut at v1 (+ a patch); the submodule pins the fork."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q")
    _commit(upstream, "one", tag="v1")
    fork = tmp_path / "fork"
    _git(tmp_path, "clone", "-q", str(upstream), str(fork))
    _commit(fork, "local patch")
    _commit(upstream, "two", tag="v2", date="2026-02-01T00:00:00Z")

    sup = tmp_path / "sup"
    (sup / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, sup / "scripts" / SCRIPT.name)
    _git(sup, "init", "-q")
    _git(sup, "clone", "-q", str(fork), "openserp")
    (sup / ".gitmodules").write_text(
        f'[submodule "openserp"]\n\tpath = openserp\n\turl = {fork}\n'
    )
    # `aws` stub: the backstop-drift check must skip, never reach a real account from a test.
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "aws").write_text("#!/bin/sh\nexit 1\n")
    (stub / "aws").chmod(0o755)
    return sup, stub


UPSTREAM_URL = "https://upstream.test/openserp.git"


def _run(sup, stub, *args):
    """Run the check. git resolves UPSTREAM_URL to the local upstream repo (insteadOf), so the
    script's https-only rule is exercised unchanged; `aws` is stubbed."""
    env = {
        **os.environ,
        "PATH": f"{stub}{os.pathsep}{os.environ['PATH']}",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file:https",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{sup.parent / 'upstream'}.insteadOf",
        "GIT_CONFIG_VALUE_0": UPSTREAM_URL,
    }
    out = subprocess.run(
        ["bash", str(sup / "scripts" / SCRIPT.name), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return out.returncode, out.stdout + out.stderr


def _set_upstream(sup, value=UPSTREAM_URL):
    with open(sup / ".gitmodules", "a") as f:
        f.write(f"\tupstream = {value}\n")


def test_without_upstream_the_fork_looks_current(superproject):
    # The failure this guards against: the fork's own tags stop at v1.
    _, out = _run(*superproject)
    assert "contains latest release v1" in out


def test_with_upstream_a_new_upstream_release_is_reported_behind(superproject):
    sup, stub = superproject
    _set_upstream(sup)
    rc, out = _run(sup, stub, "--strict")
    assert "BEHIND latest release v2" in out
    assert rc == 1


def test_a_fork_tag_newer_than_upstream_is_not_taken_for_a_release(superproject):
    sup, stub = superproject
    _git(
        sup / "openserp",
        "tag",
        "-a",
        "v9",
        "-m",
        "fork tag",
        date="2026-03-01T00:00:00Z",
    )
    _set_upstream(sup)
    _, out = _run(sup, stub)
    assert "BEHIND latest release v2" in out


def test_a_same_name_tag_on_both_sides_does_not_abort_the_check(superproject):
    sup, stub = superproject
    _git(sup / "openserp", "tag", "v2")  # the fork's own v2, not upstream's commit
    _set_upstream(sup)
    _, out = _run(sup, stub)
    assert "BEHIND latest release v2" in out
    assert "FAILED" not in out


def test_an_unreachable_upstream_fails_strict_and_names_the_url(superproject):
    sup, stub = superproject
    _set_upstream(sup, "https://127.0.0.1:9/nowhere.git")
    rc, out = _run(sup, stub, "--strict")
    assert rc == 1
    assert "https://127.0.0.1:9/nowhere.git FAILED" in out


@pytest.mark.parametrize(
    "value", ["--upload-pack=touch /tmp/x", "file:///tmp/x", "/tmp/x", "ext::sh -c id"]
)
def test_a_non_https_upstream_is_refused_never_fetched(superproject, value):
    sup, stub = superproject
    _set_upstream(sup, value)
    rc, out = _run(sup, stub, "--strict")
    assert rc == 1
    assert "is not an https URL" in out

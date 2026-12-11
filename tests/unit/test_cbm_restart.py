"""scripts/cbm_restart.sh against fake codebase-memory processes (never the real ones).

The fake binary is a script that ``exec -a "$0"``s a tiny Python process, so its argv[0] is the
fake binary's path - what the script matches on. ``--ui=true --port=N`` serves HTTP on N.
"""

import os
import shutil
import socket
import stat
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cbm_restart.sh"

pytestmark = pytest.mark.skipif(
    not (Path("/proc").is_dir() and shutil.which("ss") and shutil.which("curl")),
    reason="needs Linux /proc, ss and curl",
)

_FAKE = r"""#!/bin/bash
port=""
for a in "$@"; do case "$a" in --port=*) port="${a#--port=}" ;; esac; done
if [[ " $* " == *" --ui=true "* ]]; then
  exec -a "$0" python3 -c 'import sys, http.server as h
p = int([a for a in sys.argv if a.startswith("--port=")][0].split("=")[1])
h.HTTPServer(("127.0.0.1", p), h.SimpleHTTPRequestHandler).serve_forever()' "$@"
fi
exec -a "$0" python3 -c 'import time; time.sleep(300)' "$@"
"""

_TRAP_TERM = r"""import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(300)"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def env(tmp_path):
    fake = tmp_path / "bin" / "codebase-memory-mcp"
    fake.parent.mkdir()
    fake.write_text(_FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    procs = []

    def spawn(*args, trap_term=False):
        cmd = [str(fake), *args]
        if trap_term:
            cmd = [
                "bash",
                "-c",
                f'exec -a "{fake}" python3 -c "$0" "$@"',
                _TRAP_TERM,
                *args,
            ]
        p = subprocess.Popen(  # pylint: disable=consider-using-with
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        procs.append(p)
        _wait_argv0(p.pid, str(fake))
        return p

    def run(*args, port, wait=10):
        e = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "CBM_BIN": str(fake),
            "CBM_PORT": str(port),
            "CBM_LOG_DIR": str(tmp_path / "log"),
            "CBM_WAIT_SECONDS": str(wait),
        }
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            env=e,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    yield type("Env", (), {"fake": fake, "spawn": spawn, "run": run, "tmp": tmp_path})
    for p in procs:
        if p.poll() is None:
            p.kill()
    subprocess.run(["pkill", "-9", "-f", str(fake)], check=False)


def _argv(pid: int) -> list:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return []


def _wait_argv0(pid: int, want: str, timeout: float = 5.0) -> None:
    """Wait until the fake has exec'd (its argv[0] is the fake binary's path)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if _argv(pid)[:1] == [want.encode()]:
            return
        time.sleep(0.05)
    raise AssertionError(f"fake {pid} never exec'd as {want}")


def _alive(p) -> bool:
    return p.poll() is None


def _answers(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _spawn_ui(env, tries: int = 5):
    """A fake UI on a free port, up and answering: (process, port). ``_free_port`` lets the port
    go before the fake binds it, so another test worker (pytest -n) can take it in between and the
    fake exits; then a new port is tried."""
    for _ in range(tries):
        port = _free_port()
        p = env.spawn("--ui=true", f"--port={port}")
        end = time.monotonic() + 5
        while time.monotonic() < end and _alive(p) and not _answers(port):
            time.sleep(0.05)
        if _alive(p) and _answers(port):
            return p, port
    raise AssertionError(f"no fake UI came up in {tries} tries")


def test_restart_stops_ui_and_daemon_keeps_others_and_comes_up(env):
    ui, port = _spawn_ui(env)
    daemon = env.spawn("--cbm-daemon-internal")
    stdio = env.spawn()
    other_ui, _ = _spawn_ui(env)
    bystander_file = env.tmp / "codebase-memory-mcp.log"
    bystander_file.write_text("")
    bystander = subprocess.Popen(
        ["tail", "-f", str(bystander_file)]
    )  # pylint: disable=consider-using-with
    try:
        r = env.run(port=port)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "result=ok" in r.stdout.splitlines()[-1]
        assert not _alive(ui) and not _alive(daemon)
        assert _alive(stdio) and _alive(other_ui) and _alive(bystander)
        out = subprocess.run(
            [
                "curl",
                "-fsS",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                f"http://127.0.0.1:{port}/",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert out.stdout == "200"
        assert (env.tmp / "log" / "ui.log").exists()
    finally:
        bystander.kill()


def test_all_also_stops_stdio_servers(env):
    port = _free_port()
    stdio = env.spawn()
    r = env.run("--all", port=port)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not _alive(stdio)


def test_sigterm_ignored_gets_sigkill(env):
    port = _free_port()
    stubborn = env.spawn("--cbm-daemon-internal", trap_term=True)
    r = env.run(port=port)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ignored SIGTERM, sending SIGKILL" in r.stdout
    assert not _alive(stubborn)


def test_dry_run_changes_nothing(env):
    ui, port = _spawn_ui(env)
    r = env.run("--dry-run", port=port)
    assert r.returncode == 0, r.stderr
    assert f"stopping {ui.pid}" in r.stdout
    assert "result=dry-run" in r.stdout.splitlines()[-1]
    assert _alive(ui)
    assert not (env.tmp / "log").exists()


def test_foreign_listener_on_port_fails_not_ok(env):
    port = _free_port()
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))
        s.listen()
        r = env.run(port=port)
    assert r.returncode == 1
    assert "still in use" in r.stderr
    assert "result=fail" in r.stdout.splitlines()[-1]


def test_server_that_never_answers_fails(env):
    env.fake.write_text('#!/bin/bash\nexec -a "$0" sleep 30\n')
    r = env.run(port=_free_port(), wait=2)
    assert r.returncode == 1
    assert "did not answer" in r.stderr


@pytest.mark.parametrize("port", ["1;touch x", "70000", "abc", "0"])
def test_bad_port_is_usage_error(env, port):
    r = env.run(port=port)
    assert r.returncode == 2
    assert "CBM_PORT" in r.stderr
    assert not (env.tmp / "x").exists()


def test_unknown_option_is_usage_error(env):
    r = env.run("--bogus", port=_free_port())
    assert r.returncode == 2
    assert "unknown option" in r.stderr


def test_missing_binary_fails(env):
    env.fake.unlink()
    r = env.run("--dry-run", port=_free_port())
    assert r.returncode == 1
    assert "not found" in r.stderr


def test_parent_sh_of_the_ui_server_is_stopped_too(env):
    port = _free_port()
    fifo = env.tmp / "stdin.fifo"
    os.mkfifo(fifo)
    parent = subprocess.Popen(  # pylint: disable=consider-using-with
        [
            "sh",
            "-c",
            'exec 0<>"$1"; "$2" --ui=true --port="$3"; rc=$?; exit "$rc"',
            "cbm-ui",
            str(fifo),
            str(env.fake),
            str(port),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.5)
    try:
        r = env.run(port=port)
        assert r.returncode == 0, r.stdout + r.stderr
        assert f"{parent.pid}" in r.stdout.split("stopping", 1)[1].splitlines()[0]
        parent.wait(timeout=5)
    finally:
        if parent.poll() is None:
            parent.kill()


def test_two_restarts_leave_one_server_under_one_parent_sh(env):
    port = _free_port()
    for _ in range(2):
        r = env.run(port=port)
        assert r.returncode == 0, r.stdout + r.stderr
    servers = [
        int(d.name)
        for d in Path("/proc").iterdir()
        if d.name.isdigit() and _argv(int(d.name))[:1] == [str(env.fake).encode()]
    ]
    assert len(servers) == 1, servers
    ppid = int(Path(f"/proc/{servers[0]}/stat").read_text().split(")")[1].split()[1])
    parent = _argv(ppid)
    assert parent[:2] == [b"sh", b"-c"] and b"cbm-ui" in parent
    assert os.readlink(f"/proc/{servers[0]}/fd/0") == str(env.tmp / "log" / "ui.stdin")
    assert stat.S_IMODE((env.tmp / "log").stat().st_mode) == 0o700


def test_unexpected_failure_still_ends_with_a_result_line(env, tmp_path):
    blocked = tmp_path / "ro"
    blocked.mkdir()
    blocked.chmod(0o500)
    try:
        e_port = _free_port()
        r = subprocess.run(
            ["bash", str(SCRIPT)],
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "CBM_BIN": str(env.fake),
                "CBM_PORT": str(e_port),
                "CBM_LOG_DIR": str(blocked / "log"),
                "CBM_WAIT_SECONDS": "2",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert r.returncode == 1
        assert r.stdout.splitlines()[-1].startswith("cbm_restart: result=fail")
    finally:
        blocked.chmod(0o700)

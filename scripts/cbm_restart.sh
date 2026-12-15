#!/usr/bin/env bash
# Stop and restart the local codebase-memory-mcp UI server (http://127.0.0.1:<port>/) and its daemon.
#
#   scripts/cbm_restart.sh              stop the UI server on the port + the daemon, start a fresh
#                                       UI server, wait until it answers
#   scripts/cbm_restart.sh --all        ALSO stop the stdio MCP servers your editor/CLI started
#                                       (those clients lose their codebase-memory tools until you
#                                       restart / reconnect the MCP server in them)
#   scripts/cbm_restart.sh --dry-run    say what would be stopped and started, change nothing
#   CBM_PORT=9750 scripts/cbm_restart.sh  another UI port (default 9749)
#
# Only YOUR processes whose program (argv[0]) is $CBM_BIN are touched (never other users', never a
# process that merely mentions the name). The binary has no stop/restart subcommand, so this signals
# the processes and relaunches. The UI server exits when its stdin closes, so it is started with stdin
# on a FIFO held open read-write, under a small parent sh (the server also exits when its parent
# goes away). Log (appended): ~/.cache/cbm/ui.log.
# Last line is always "cbm_restart: result=<ok|fail|dry-run> ...".
# Exit status: 0 = the UI answers on the port; 1 = it did not (reason printed); 2 = bad usage.
set -euo pipefail

BIN="${CBM_BIN:-$HOME/.local/bin/codebase-memory-mcp}"
PORT="${CBM_PORT:-9749}"
LOG_DIR="${CBM_LOG_DIR:-$HOME/.cache/cbm}"
LOG="$LOG_DIR/ui.log"
FIFO="$LOG_DIR/ui.stdin"
WAIT_SECONDS="${CBM_WAIT_SECONDS:-20}"
# shellcheck disable=SC2016  # expanded by the child sh, not here
WRAPPER='exec 0<>"$1";' # the start of the parent sh's command (see the launch below)
DRY_RUN=0
ALL=0
STOPPED=0

RESULT_DONE=0
result() { # result <ok|fail|dry-run> <exit code> [message]
  RESULT_DONE=1
  [[ -n "${3:-}" ]] && echo "cbm_restart: $3" >&2
  echo "cbm_restart: result=$1 port=$PORT stopped=$STOPPED"
  exit "$2"
}
# Any other failure (set -e) still ends with a result line: the old servers may already be gone.
# shellcheck disable=SC2329  # called by the EXIT trap
on_exit() {
  local rc=$?
  [[ "$RESULT_DONE" == 1 || "$rc" == 0 || "$rc" == 2 ]] && return
  echo "cbm_restart: result=fail port=$PORT stopped=$STOPPED (unexpected error, exit $rc)"
}
trap on_exit EXIT

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --all) ALL=1 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "cbm_restart: unknown option '$arg' (try --help)" >&2; exit 2 ;;
  esac
done

if ! [[ "$PORT" =~ ^[0-9]{1,5}$ ]] || (( PORT < 1 || PORT > 65535 )); then
  echo "cbm_restart: CBM_PORT must be a port number 1-65535, got '$PORT'" >&2
  exit 2
fi
if ! [[ "$WAIT_SECONDS" =~ ^[0-9]{1,4}$ ]]; then
  echo "cbm_restart: CBM_WAIT_SECONDS must be a whole number, got '$WAIT_SECONDS'" >&2
  exit 2
fi
[[ "$(id -u)" -ne 0 ]] || result fail 1 "refusing to run as root (it would signal every user's servers)"
[[ -x "$BIN" ]] || result fail 1 "$BIN not found or not executable (set CBM_BIN)"
for tool in pgrep ps ss curl setsid nohup mkfifo; do
  command -v "$tool" >/dev/null || result fail 1 "$tool is required"
done
# $BIN as a literal pgrep pattern (pgrep -f takes a regex).
BIN_RE="$(printf '%s' "$BIN" | sed 's/[][\\.*^$+?(){}|]/\\&/g')"

# Running (a killed process its parent has not reaped yet is a zombie: it is stopped).
is_alive() {
  kill -0 "$1" 2>/dev/null || return 1
  [[ "$(ps -o stat= -p "$1" 2>/dev/null)" != Z* ]]
}

# argv of a pid, one arg per line ("" when the process is gone).
argv_of() { tr '\0' '\n' <"/proc/$1/cmdline" 2>/dev/null || true; }

# The parent sh this script starts the UI server under (or an older version's
# `sh -c "tail -f /dev/null | ..."`).
is_wrapper() {
  local a
  mapfile -t a < <(argv_of "$1")
  [[ ${#a[@]} -ge 3 && "${a[0]}" == sh && "${a[1]}" == -c ]] || return 1
  [[ "${a[2]}" == "$WRAPPER"* || "${a[2]}" == "tail -f /dev/null | "* ]]
}

# "pid<TAB>args" for each of my processes whose argv[0] is exactly $BIN.
list_procs() {
  local pid args
  for pid in $(pgrep -u "$(id -u)" -f -- "$BIN_RE" || true); do
    [[ "$pid" == "$$" ]] && continue
    mapfile -t args < <(argv_of "$pid")
    [[ ${#args[@]} -gt 0 && "${args[0]}" == "$BIN" ]] || continue
    printf '%s\t%s\n' "$pid" "${args[*]}"
  done
}

# The UI server on $PORT and the daemon always; the bare stdio servers only with --all. A UI server
# on ANOTHER port is left alone. Its parent sh (and, from an older version of this script, the
# `tail -f /dev/null` beside it) is stopped with it.
targets() {
  local pid cmd parent
  while IFS=$'\t' read -r pid cmd; do
    case " $cmd " in
      *" --cbm-daemon-internal "*) echo "$pid" ;;
      *" --ui=true "*)
        if [[ " $cmd " == *" --port=$PORT "* || ( " $cmd " != *" --port="* && "$PORT" == 9749 ) ]]; then
          echo "$pid"
          parent="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
          if [[ -n "$parent" && "$parent" != 1 ]] && is_wrapper "$parent"; then
            echo "$parent"
            pgrep -P "$parent" 2>/dev/null | grep -vx "$pid" || true
          fi
        fi ;;
      *) [[ "$ALL" == 1 ]] && echo "$pid" ;;
    esac
  done < <(list_procs)
}

mapfile -t PIDS < <(targets | sort -un)
echo "cbm_restart: codebase-memory processes now:"
list_procs | sed 's/^/  /'
if [[ ${#PIDS[@]} -eq 0 ]]; then
  echo "cbm_restart: nothing to stop"
else
  echo "cbm_restart: stopping ${PIDS[*]}"
fi
echo "cbm_restart: starting: $BIN --ui=true --port=$PORT  (stdin $FIFO, log $LOG)"
[[ "$DRY_RUN" == 1 ]] && result dry-run 0

if [[ ${#PIDS[@]} -gt 0 ]]; then
  kill "${PIDS[@]}" 2>/dev/null || true
  for _ in $(seq 1 10); do
    alive=0
    for p in "${PIDS[@]}"; do is_alive "$p" && alive=1; done
    [[ "$alive" == 0 ]] && break
    sleep 0.5
  done
  for p in "${PIDS[@]}"; do
    is_alive "$p" || continue
    echo "cbm_restart: $p ignored SIGTERM, sending SIGKILL"
    kill -9 "$p" 2>/dev/null || true
  done
  sleep 0.5
  survivors=()
  for p in "${PIDS[@]}"; do is_alive "$p" && survivors+=("$p"); done
  STOPPED=$(( ${#PIDS[@]} - ${#survivors[@]} ))
  [[ ${#survivors[@]} -eq 0 ]] || result fail 1 "could not stop ${survivors[*]}"
fi

# Something else still on the port (another user's server, another program): do not report its
# answer as ours.
if ss -ltnH "sport = :$PORT" 2>/dev/null | grep -q .; then
  result fail 1 "port $PORT is still in use by another process: $(ss -ltnpH "sport = :$PORT" 2>/dev/null | head -1)"
fi

# Private log dir / FIFO / log (umask only here: the server keeps the caller's umask). An existing
# directory is not chmod-ed (CBM_LOG_DIR could point anywhere).
(
  umask 077
  [[ -d "$LOG_DIR" ]] || mkdir -p "$LOG_DIR"
  [[ -p "$FIFO" ]] || { rm -f "$FIFO"; mkfifo -m 600 "$FIFO"; }
  echo "--- cbm_restart $(date -u +%Y-%m-%dT%H:%M:%SZ) port=$PORT" >>"$LOG"
) || result fail 1 "cannot prepare $LOG_DIR (log/FIFO)"
# The server exits when its parent changes (log: "parent.exited reason=ppid_changed"), so it needs a
# parent that lives as long as it does: a small sh that waits for it and exits with it. Values are
# passed as arguments, never pasted into the command string.
# shellcheck disable=SC2016  # expanded by the child sh, not here
setsid nohup sh -c "$WRAPPER"' "$2" --ui=true --port="$3"; rc=$?; exit "$rc"' \
  cbm-ui "$FIFO" "$BIN" "$PORT" >>"$LOG" 2>&1 &
child=$!

for _ in $(seq 1 "$WAIT_SECONDS"); do
  is_alive "$child" || { tail -n 20 "$LOG" >&2 || true; result fail 1 "the new UI server exited (log above)"; }
  if curl -fsS --connect-timeout 1 --max-time 2 -o /dev/null "http://127.0.0.1:$PORT/" 2>/dev/null; then
    echo "cbm_restart: UI up at http://127.0.0.1:$PORT/ (parent sh pid $child)"
    result ok 0
  fi
  sleep 1
done
tail -n 20 "$LOG" >&2 || true
result fail 1 "the UI did not answer on port $PORT within ${WAIT_SECONDS}s (log above)"

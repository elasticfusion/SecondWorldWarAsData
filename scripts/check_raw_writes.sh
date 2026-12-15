#!/bin/bash
# Raw-write bypass gate (data-quality block b-2).
#
# The central write guard (src/utils/file_lock.write_json_with_lock / guard_parsed_content /
# Storage.write_json) is the ONLY sanctioned way to persist an entity/parsed record: it enforces
# schema validation, PK repair, semantic flags and the stats catcher. A raw write to an entity
# output path SILENTLY BYPASSES all of that.
#
# Statically deciding "is THIS raw write an entity record?" is unreliable, so this gate is an
# ALLOW-LIST: every raw persistence call site in the guarded code must be listed in
# scripts/.raw_writes_allowlist with a one-line reason (what it writes and why that is not a guarded
# record). A site that is not listed FAILS the gate. A contributor who adds a raw write must either
# (a) route it through the central guard, or (b) if it is a legitimate NON-record sink (index, cache,
# metrics, S3 control marker, binary), add one line to the allow-list in the same commit.
#
# Matched sinks (single-line grep): json.dump( / bare dump( after `from json import dump`, .write_text(,
# .write_bytes(, f.write(json.dumps(...)), os.replace(, os.rename(, shutil.copy*/move(, put_object(,
# .upload_file(/.upload_fileobj(, and open()/os.fdopen()/Path.open() with a write/append/exclusive
# mode (positional or mode=), tolerating a space before "(". A multi-line `open(` whose NEXT line
# carries the "w"/"a"/"x" mode is matched by a one-line look-ahead (awk). Entries are keyed by file
# path + the stripped source line (NOT the line number, so unrelated edits do not churn the list);
# identical lines in one file need one entry each. The allow-list must be kept EXACT: a listed entry
# that no longer matches any line is STALE and FAILS the gate (naming the entry), so a stale entry
# can never mask a new identical line. The gate also fails (never passes silently) when grep/awk
# error, when the scope has no files, or when no site is found while the allow-list is non-empty.
# Reasons starting "KNOWN BYPASS" are record writes that still skip the guard: fix them when the
# file is next touched.
#
# Regenerate the candidate list with:  bash scripts/check_raw_writes.sh --print-sites
#
# KNOWN BLIND SPOTS (a tripwire, not a proof): a mode held in a variable (open(p, mode)), an open(
# whose mode is 2+ lines below it, a write via subprocess redirect, `from shutil import copy`, and
# aliased imports are not matched. The corpus-audit job (b-3) and the S3 Lambda backstop (b-1)
# catch an invalid record however it was written.

set -uo pipefail
cd "$(dirname "$0")/.."
export LC_ALL=C

ALLOW_FILE="scripts/.raw_writes_allowlist"
# Guarded code only: the pipeline writers (every root phase*.py incl. phase0_*/phase2_retry/
# phase3_enqueue_openserp, openserp_worker, the ECS orchestrator, extraction/enrichment under src and
# the Lambda handlers). tests/ and one-off scripts/ are not pipeline writers.
SCOPE=(src lambda_handlers phase*.py openserp_worker.py ecs_entrypoint.py)
PATTERN='json\.dump[[:space:]]*\(|from[[:space:]]+json[[:space:]]+import[^#]*\bdump\b|(^|[^._[:alnum:]])dump\(|\.write_text[[:space:]]*\(|\.write_bytes[[:space:]]*\(|\.write[[:space:]]*\([[:space:]]*json\.dumps|os\.replace[[:space:]]*\(|os\.rename[[:space:]]*\(|shutil\.(copy|copy2|copyfile|copyfileobj|move)[[:space:]]*\(|put_object[[:space:]]*\(|\.upload_file(obj)?[[:space:]]*\(|open[[:space:]]*\([[:space:]]*(mode=)?["'"'"'][wax]|open[[:space:]]*\([^)]*,[[:space:]]*(mode=)?["'"'"'][wax][bt+]*["'"'"']|open[[:space:]]*\([^)]*mode=["'"'"'][wax]'

# "path<TAB>stripped source line" per site, EXCLUDING the sanctioned central writers themselves
# (file_lock.py owns the atomic write; storage.py owns the backend writes). The exclusion is
# ANCHORED to the whole path field so a look-alike filename cannot evade counting.
# Returns non-zero (and says why on stderr) if the scan itself failed: grep exit 1 = no match is
# fine, 2 = error is not.
sites() {
  local files=() existing=() p err raw rc ml
  for p in "${SCOPE[@]}"; do [ -e "$p" ] && existing+=("$p"); done
  if [ "${#existing[@]}" -eq 0 ]; then echo "  ✗ raw-write gate: none of the scope paths exist" >&2; return 2; fi
  err="$(mktemp)"
  mapfile -t files < <(find "${existing[@]}" -name '*.py' -not -path '*/__pycache__/*' | LC_ALL=C sort)
  if [ "${#files[@]}" -eq 0 ]; then echo "  ✗ raw-write gate: no .py files in scope" >&2; rm -f "$err"; return 2; fi
  raw="$(grep -nHE "$PATTERN" "${files[@]}" 2>"$err")"; rc=$?
  if [ "$rc" -ge 2 ]; then echo "  ✗ raw-write gate: grep failed ($rc): $(head -c 300 "$err")" >&2; rm -f "$err"; return 2; fi
  # Multi-line open(: a line with an unclosed open( whose next line starts the mode argument.
  ml="$(awk '
    FNR == 1 { prev = "" }
    prev != "" && cur_ok(prev) && $0 ~ /^[[:space:]]*((mode=)?["\x27][wax][bt+]*["\x27]|[^)]*,[[:space:]]*(mode=)?["\x27][wax])/ { print FILENAME ":" FNR - 1 ":" prev }
    { prev = $0 }
    function cur_ok(l) { return l ~ /open[[:space:]]*\([^)]*$/ }
  ' "${files[@]}" 2>"$err")"; rc=$?
  if [ "$rc" -ne 0 ]; then echo "  ✗ raw-write gate: awk failed ($rc): $(head -c 300 "$err")" >&2; rm -f "$err"; return 2; fi
  rm -f "$err"
  printf '%s\n%s\n' "$raw" "$ml" | { grep . || true; } \
    | { grep -vE '^(src/utils/file_lock\.py|src/utils/storage\.py):' || true; } \
    | sed -E 's/^([^:]+):[0-9]+:[[:space:]]*/\1\t/; s/[[:space:]]+$//' \
    | sort
}

if [ "${1:-}" = "--print-sites" ]; then
  sites || exit 1
  exit 0
fi

# Fail CLOSED when the allow-list is missing: it must never silently disable the gate.
if [ ! -r "$ALLOW_FILE" ]; then
  echo "  ✗ raw-write gate: allow-list $ALLOW_FILE is missing or unreadable"
  exit 1
fi

# Entries: "path<TAB>line<TAB>reason"; every entry needs a non-empty reason.
bad="$(grep -vE '^[[:space:]]*(#|$)' "$ALLOW_FILE" | awk -F'\t' 'NF < 3 || $3 ~ /^[[:space:]]*$/ {print NR": "$1}')"
if [ -n "$bad" ]; then
  echo "  ✗ raw-write gate: allow-list entries without a path/line/reason (3 tab-separated fields):"
  echo "$bad" | sed 's/^/        /'
  exit 1
fi

current="$(sites)" || { echo "  ✗ raw-write gate: the site scan failed, refusing to pass (see above)"; exit 1; }
allowed="$(grep -vE '^[[:space:]]*(#|$)' "$ALLOW_FILE" | cut -f1,2 | sort)"
count="$(printf '%s\n' "$current" | grep -c .)"
if [ "$count" -eq 0 ] && [ -n "$allowed" ]; then
  echo "  ✗ raw-write gate: found NO raw-write sites but the allow-list has entries: the scan is broken or"
  echo "      the allow-list is stale. Fix the scan, or empty $ALLOW_FILE if every write was removed."
  exit 1
fi

new="$(comm -23 <(printf '%s\n' "$current") <(printf '%s\n' "$allowed"))"
if [ -n "$new" ]; then
  echo "  ✗ raw-write gate: raw write site(s) NOT in $ALLOW_FILE:"
  echo "$new" | sed 's/^/        /'
  echo "      Route record persistence through the central guard (write_json_with_lock /"
  echo "      guard_parsed_content / Storage.write_json). If it is a legitimate non-record sink,"
  echo "      add 'path<TAB>source line<TAB>reason' to $ALLOW_FILE in this commit."
  exit 1
fi

stale="$(comm -13 <(printf '%s\n' "$current") <(printf '%s\n' "$allowed"))"
if [ -n "$stale" ]; then
  echo "  ✗ raw-write gate: stale allow-list entr(y/ies) match no site any more (delete the line(s) from $ALLOW_FILE; the list must be exact):"
  echo "$stale" | sed 's/^/        /'
  exit 1
fi

echo "  ✓ raw-write gate: $count raw-write sites, all listed in $ALLOW_FILE"
exit 0

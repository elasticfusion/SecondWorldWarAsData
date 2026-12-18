#!/usr/bin/env python3
"""ClamAV container entrypoint — see Dockerfile.clamav + AV_SCANNING_DESIGN.md.

Commands (argv[1]):
  scan      Download AV_KEYS from S3, clamscan each, write the result JSON to
            s3://S3_BUCKET/AV_RESULT_KEY:

              {"db": {"built_at": <epoch>, "version": <int>, "files": {...}},
               "results": {key: {"verdict": clean|infected|error, "signature": "...",
                                 "detail": "...", "etag": "...", "version_id": "...",
                                 "size": <bytes>, "checksum_sha256": "..."}},
               "<key>": <the same entry>, ...}

            ``etag``/``version_id``/``size``/``checksum_sha256`` are those of the GetObject
            response whose bytes were scanned: the trigger promotes a file only while it still has
            them. The JSON is a SUPERSET (deploy-order safe): the previous release's flat
            ``{key: entry}`` layout is written beside ``db``/``results``, so the OLD trigger reads
            it too (image first, then the Lambda; the flat keys go in the next release). Signatures
            are synced from S3 first and must be the complete set (main, daily, bytecode):
            fail-closed, with fewer every key is reported ERROR (``db_stale``).
            The scan has a total time budget (``AV_SCAN_BUDGET_S``): files not reached are written
            as ``error`` / ``scan_budget`` before the trigger's 600 s poll ends, largest files last.
  freshclam Run freshclam to refresh the signature DB, then upload the .cvd/.cld
            files to s3://S3_BUCKET/AV_SIG_PREFIX for the scan task to sync. A failure alerts
            (observe_error -> the phase2-complete topic) and exits non-zero.

Also ``--alert-encrypted-archive=yes --alert-encrypted-doc=yes --alert-broken=yes`` (flags verified
in ClamAV 1.4.6, the version debian:bookworm installs): a password-protected archive/document
(``Heuristics.Encrypted.*``) and a broken executable (``Heuristics.Broken.Executable``) are mapped
to ``error`` / ``unscannable_encrypted`` / ``unscannable_broken`` - not clean (ClamAV could not look
inside) and not infected.

clamscan fails OPEN on its limits (clamscan --help, ClamAV 1.4: a file over --max-filesize and a scan
over --max-scantime are "skipped and assumed clean"; defaults 25 MB per file, 100 MB scanned,
120 s). So it runs with ``--alert-exceeds-max=yes`` (a limit hit becomes a
``Heuristics.Limits.Exceeded.*`` detection, mapped here to ``error`` / ``limits_exceeded``: never
clean, never infected), with the limits raised to ClamAV's maximum (4000M) so an inner file is
never skipped silently before the scan-size limit (whose alert is reliable), and with the object
size checked here first (observed: a 60 MB file inside a zip, over --max-filesize, was reported
OK even with the alert).

Liveness canary (R7 C-M1): every scan task also scans the EICAR test string, built in memory at run
time (never stored in S3 or in this file whole, so no scanner flags either) and reports its verdict
as the top-level ``"canary": {"verdict", "signature", "ok"}`` (``ok`` = ClamAV called it infected
with an EICAR signature). The trigger counts a task with a correct canary as proof the scanner is
alive even when no uploaded file got a verdict (a task with ``AV_KEYS=[]`` is such a probe), and a
wrong canary as a scanner fault. A result without ``canary`` is an older image or a signature-less
task: no proof, no fault.

A key absent from the results is treated as ERROR by the trigger (fail-closed), so partial output
is safe.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn

import boto3

# the repo root (in the image /app holds src/ beside this file and is already first on the path)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.utils.observe import observe_error  # noqa: E402

SIG_PREFIX = os.environ.get("AV_SIG_PREFIX", "clamav-sigs/")
SIG_DIR = "/var/lib/clamav"

# clamscan limits (max < 4 GB). MAX_SCANSIZE sits BELOW MAX_FILESIZE on purpose: the scan-size alert
# is the reliable one (a file over --max-filesize was observed to be reported OK even with the
# alert), so a file between the two is stopped by it, never skipped. A scan longer than
# MAX_SCANTIME_MS is reported as limits_exceeded before the trigger's 10-minute poll of a chunk gives
# up on the whole result. Memory/disk (AvScanTaskDef: 8 GiB, default 20 GiB ephemeral): the file is
# written to /tmp (4000M) and an archive is unpacked up to the scan size (3900M) -> ~8 GiB of the 20.
MAX_FILESIZE = os.environ.get("AV_MAX_FILESIZE", "4000M")
MAX_SCANSIZE = os.environ.get("AV_MAX_SCANSIZE", "3900M")
MAX_SCANTIME_MS = os.environ.get("AV_MAX_SCANTIME_MS", "540000")
SCAN_TIMEOUT_S = 1800
# the whole scan's time budget: the trigger polls the result for 600 s from the task LAUNCH (task
# start + signature sync take ~1-2 min of it), so the result is written by then, whatever is left
SCAN_BUDGET_S = float(os.environ.get("AV_SCAN_BUDGET_S", "420"))
_BUDGET_GRACE_S = 30.0  # a stuck step is abandoned this long after the budget
LIMITS_SIGNATURE = (
    "Heuristics.Limits.Exceeded"  # + ".MaxFileSize" / ".MaxScanSize" / ".MaxScanTime"
)
# the details below == src.ingestion.av_scan.* (a separate image; tests pin them equal)
LIMITS_EXCEEDED = "limits_exceeded"
UNSCANNABLE_ENCRYPTED = "unscannable_encrypted"
UNSCANNABLE_BROKEN = "unscannable_broken"
SCAN_BUDGET = "scan_budget"
DB_STALE = "db_stale"
ENCRYPTED_SIGNATURE = (
    "Heuristics.Encrypted."  # + Zip / PDF / OLE2 ... (--alert-encrypted-*)
)
BROKEN_SIGNATURE = "Heuristics.Broken."  # + Executable (--alert-broken)
# the ClamAV database files a scan needs: each base needs a .cvd or a .cld (freshclam writes .cld
# after an incremental update)
REQUIRED_SIGNATURES = ("main", "daily", "bytecode")
_CHUNK = 1024 * 1024

_S3 = None


def _bucket() -> str:
    """Read S3_BUCKET lazily (only when a command actually needs it) so the
    entrypoint can dispatch / reject an unknown command without a hard KeyError
    crash when the env is absent."""
    return os.environ["S3_BUCKET"]


def _s3():
    global _S3
    if _S3 is None:
        _S3 = boto3.client(
            "s3", region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
        )
    return _S3


class SignatureSetIncomplete(RuntimeError):
    """The signature files in SIG_DIR are not the complete, readable set a scan needs."""


def _sync_signatures_from_s3(s3, bucket: str) -> bool:
    """Download the signature DB files from S3 into SIG_DIR; True when the COMPLETE set is there
    (``REQUIRED_SIGNATURES``: main, daily and bytecode, each a readable .cvd/.cld with signatures).
    Scanning with fewer is unsafe, so a partial set raises ``SignatureSetIncomplete`` (the caller
    reports every key ``db_stale``); no signature file at all is False."""
    got = False
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=SIG_PREFIX):
        for obj in page.get("Contents", []):
            name = obj["Key"].rsplit("/", 1)[-1]
            if not name:
                continue
            s3.download_file(bucket, obj["Key"], os.path.join(SIG_DIR, name))
            got = True
    if got:
        _require_complete_signatures(SIG_DIR)
    return got


def _require_complete_signatures(sig_dir: str) -> None:
    """Raise ``SignatureSetIncomplete`` unless every ``REQUIRED_SIGNATURES`` base has a readable
    .cvd/.cld in ``sig_dir`` whose header counts at least one signature."""
    missing = []
    for base in REQUIRED_SIGNATURES:
        usable = False
        for ext in (".cvd", ".cld"):
            path = os.path.join(sig_dir, base + ext)
            if not os.path.exists(path):
                continue
            try:
                usable = usable or _cvd_info(path)["signatures"] > 0
            except (OSError, ValueError, IndexError) as e:
                print(
                    f"unreadable signature database {base}{ext}: {e}", file=sys.stderr
                )
        if not usable:
            missing.append(base)
    if missing:
        raise SignatureSetIncomplete(
            f"signature database incomplete: no usable {', '.join(missing)} (.cvd/.cld)"
        )


def _cvd_info(path: str) -> dict[str, Any]:
    """``{"version", "built_at", "signatures"}`` from a .cvd/.cld header: ``ClamAV-VDB:build time:version:
    signatures:functionality level:md5:dsig:builder:stime`` (``stime`` = build time, epoch s).
    """
    with open(path, "rb") as f:
        parts = f.read(512).decode("latin-1").split(":")
    if parts[0] != "ClamAV-VDB" or len(parts) < 3:
        raise ValueError(f"{path} is not a ClamAV database (bad header)")
    stime = parts[8].strip() if len(parts) > 8 else ""
    if stime.isdigit():
        built = int(stime)
    else:  # no stime: the human build time, "09 Jan 2025 10-12 +0000"
        built = int(
            datetime.strptime(parts[1].strip(), "%d %b %Y %H-%M %z").timestamp()
        )
    sigs = parts[3].strip() if len(parts) > 3 else ""
    return {
        "version": int(parts[2]),
        "built_at": built,
        "signatures": int(sigs) if sigs.isdigit() else 0,
    }


def _db_meta(sig_dir: str = SIG_DIR) -> dict[str, Any]:
    """The signature database's date for the result JSON: ``built_at``/``version`` of the NEWEST
    daily database (it changes several times a day; main/bytecode change rarely). Empty when there
    is no readable daily database (the trigger then clears nothing)."""
    files: dict[str, Any] = {}
    for name in sorted(os.listdir(sig_dir)):
        if name.endswith((".cvd", ".cld")):
            try:
                files[name] = _cvd_info(os.path.join(sig_dir, name))
            except (OSError, ValueError, IndexError) as e:
                print(f"unreadable signature database {name}: {e}", file=sys.stderr)
    daily = [v for n, v in files.items() if n.startswith("daily.")]
    if not daily:
        return {}
    newest = max(daily, key=lambda v: v["built_at"])
    return {
        "built_at": newest["built_at"],
        "version": newest["version"],
        "files": files,
    }


def _size_bytes(text: str) -> int:
    """``"4000M"`` / ``"500K"`` / ``"123"`` (clamscan's size syntax, binary units) in bytes."""
    unit = {"k": 1024, "m": 1024**2}.get(text[-1:].lower(), 1)
    return int(text[:-1] if unit > 1 else text) * unit


def _scansize() -> str:
    """The ``--max-scansize`` to use: always BELOW ``MAX_FILESIZE`` (its alert is the reliable one),
    whatever the environment says."""
    if _size_bytes(MAX_SCANSIZE) < _size_bytes(MAX_FILESIZE):
        return MAX_SCANSIZE
    return f"{max(1, _size_bytes(MAX_FILESIZE) // 1024**2 - 100)}M"


def _clamscan_cmd(local: str, max_scantime_ms: "int | None" = None) -> list[str]:
    """``max_scantime_ms``: the time left in the scan budget (never more than MAX_SCANTIME_MS)."""
    scantime = int(MAX_SCANTIME_MS)
    if max_scantime_ms is not None:
        scantime = max(1, min(scantime, max_scantime_ms))
    return [
        "clamscan",
        "--no-summary",
        "--database",
        SIG_DIR,
        "--alert-exceeds-max=yes",
        "--alert-encrypted-archive=yes",
        "--alert-encrypted-doc=yes",
        "--alert-broken=yes",
        f"--max-filesize={MAX_FILESIZE}",
        f"--max-scansize={_scansize()}",
        f"--max-scantime={scantime}",
        local,
    ]


def _error_entry(detail: str) -> dict[str, str]:
    return {"verdict": "error", "signature": "", "detail": detail}


def _detection_entry(sig: str, budget_hit: bool = False) -> dict[str, str]:
    """The entry of one detection: the ``Heuristics.*`` alerts that only say ClamAV could not look
    inside the file are ``error`` entries (never infected, never clean); ``budget_hit``: the scan
    time limit that fired was the REST OF THE SCAN BUDGET, not the file's own limit."""
    if sig.startswith(LIMITS_SIGNATURE):
        print(f"limits exceeded: {sig}")
        if budget_hit and sig.endswith("MaxScanTime"):
            return _error_entry(SCAN_BUDGET)
        return _error_entry(LIMITS_EXCEEDED)
    if sig.startswith(ENCRYPTED_SIGNATURE):
        print(f"unscannable (encrypted): {sig}")
        return _error_entry(UNSCANNABLE_ENCRYPTED)
    if sig.startswith(BROKEN_SIGNATURE):
        print(f"unscannable (broken): {sig}")
        return _error_entry(UNSCANNABLE_BROKEN)
    return {"verdict": "infected", "signature": sig}


def _verdict_entry(
    returncode: int, stdout: str, stderr: str, budget_hit: bool = False
) -> dict[str, str]:
    """clamscan's exit code + output as a result entry: 0 clean; 1 a detection (see
    ``_detection_entry``: a ClamAV could-not-scan alert is an ``error``, not infected); anything
    else an error."""
    if returncode == 0:
        return {"verdict": "clean", "signature": ""}
    if returncode == 1:
        sig = ""
        for line in stdout.splitlines():
            if line.endswith("FOUND"):
                sig = line.split(": ", 1)[-1].replace(" FOUND", "").strip()
                break
        return _detection_entry(sig, budget_hit)
    tail = (stderr or stdout or "").strip().splitlines()[-1:] or [""]
    return {
        "verdict": "error",
        "signature": "",
        "detail": f"clamscan rc={returncode}: {tail[0]}"[:200],
    }


def _download_scanned(s3, bucket: str, key: str, local: str) -> dict[str, Any]:
    """Stream ``key`` to ``local`` from ONE GetObject and return that response's identity (ETag,
    version, size): the bytes scanned are exactly those of this ETag. An object over
    ``MAX_FILESIZE`` is not downloaded (its identity is returned, ``local`` is not written).
    """
    resp = s3.get_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
    size = resp["ContentLength"]
    ident = {
        "etag": resp["ETag"],
        "version_id": resp.get("VersionId") or "",
        "size": size,
        "checksum_sha256": resp.get("ChecksumSHA256") or "",
    }
    if size > _size_bytes(MAX_FILESIZE):
        resp["Body"].close()
        return ident
    written = 0
    with open(local, "wb") as out:
        for chunk in resp["Body"].iter_chunks(_CHUNK):
            out.write(chunk)
            written += len(chunk)
    if written != size:
        raise OSError(f"short download of {key}: {written} of {size} bytes")
    return ident


def _left_s(deadline: "float | None") -> "float | None":
    """Seconds left until ``deadline`` (a ``time.monotonic()`` value); None without a deadline."""
    return None if deadline is None else deadline - time.monotonic()


def _clamscan_entry(local: str, deadline: "float | None") -> dict[str, str]:
    """Run clamscan over ``local`` inside the time left in the budget: the verdict entry, or
    ``scan_budget`` when the budget ran out (before it started or while it ran)."""
    left = _left_s(deadline)
    if left is not None and left <= 0:
        return _error_entry(SCAN_BUDGET)
    budget_ms = None if left is None else max(1, int(left * 1000))
    try:
        proc = subprocess.run(
            _clamscan_cmd(local, budget_ms),
            capture_output=True,
            text=True,
            timeout=SCAN_TIMEOUT_S if left is None else min(SCAN_TIMEOUT_S, left + 10),
        )
    except subprocess.TimeoutExpired:
        print(f"clamscan of {local} timed out", file=sys.stderr)
        return _error_entry(
            SCAN_BUDGET if deadline is not None else "clamscan timed out"
        )
    budget_hit = budget_ms is not None and budget_ms < int(MAX_SCANTIME_MS)
    return _verdict_entry(proc.returncode, proc.stdout, proc.stderr, budget_hit)


def _scan_one(
    s3, bucket: str, key: str, local: str, deadline: "float | None" = None
) -> dict[str, Any]:
    """The result entry of one key: its identity (when it could be read) plus the verdict. An
    error is an ``error`` entry that says why (never an omitted key). ``deadline``: the end of the
    scan budget (``time.monotonic()``): a file not started before it, or still being scanned at
    it, is ``error`` / ``scan_budget``; clamscan's own time limit is never longer than what is
    left of it."""
    entry: dict[str, Any] = {}
    try:
        left = _left_s(deadline)
        if left is not None and left <= 0:
            return _error_entry(SCAN_BUDGET)
        entry.update(_download_scanned(s3, bucket, key, local))
        if entry["size"] > _size_bytes(MAX_FILESIZE):
            # not downloaded: clamscan alone cannot be trusted to say so (see the module doc)
            entry.update(_error_entry(LIMITS_EXCEEDED))
        else:
            entry.update(_clamscan_entry(local, deadline))
    except (
        Exception
    ) as e:  # noqa: BLE001 - an error entry: fail-closed ERROR in the trigger
        print(f"scan error for {key}: {e}", file=sys.stderr)
        entry.update(_error_entry(f"{type(e).__name__}: {e}"[:200]))
    return entry


def _eicar() -> bytes:
    """The EICAR antivirus test string, assembled at run time from three parts (so this file, and
    the image layer, never hold it whole and no scanner flags them)."""
    return (
        "X5O!P%@AP[4\\PZX54(P^)7CC)7}$"
        + "EICAR-STANDARD-ANTIVIRUS-TEST-FILE!"
        + "$H+H*"
    ).encode("ascii")


def _canary(deadline: "float | None") -> dict[str, Any]:
    """Scan the EICAR string with the real scan command: ``{"verdict", "signature", "ok"}``. ``ok``
    is True only when ClamAV calls it infected with an EICAR signature, i.e. the scanner is alive
    and its signatures work. Never raises (a failure is a canary that is not ok)."""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, "canary.bin")
            Path(local).write_bytes(_eicar())
            entry = dict(_clamscan_entry(local, deadline))
    except Exception as e:  # noqa: BLE001 - a canary that is not ok
        print(f"canary scan error: {type(e).__name__}: {e}", file=sys.stderr)
        entry = _error_entry(f"{type(e).__name__}"[:200])
    sig = str(entry.get("signature", ""))
    entry["ok"] = entry.get("verdict") == "infected" and "eicar" in sig.lower()
    return entry


def _put_result(
    s3,
    bucket: str,
    result_key: str,
    db: dict,
    results: dict,
    canary: "dict | None" = None,
) -> None:
    """Write the result JSON: ``{"db", "results"}`` PLUS every entry flat at the top level (the
    previous release's layout), so a Lambda of either release reads it, PLUS the liveness
    ``canary`` when the task ran one. TODO (next release): drop the flat keys once no Lambda of
    the previous release remains."""
    flat = {k: v for k, v in results.items() if k not in ("db", "results", "canary")}
    doc: dict[str, Any] = {**flat, "db": db, "results": results}
    if canary is not None:
        doc["canary"] = canary
    body = json.dumps(doc).encode("utf-8")
    s3.put_object(Bucket=bucket, Key=result_key, Body=body)


def _size_of(s3, bucket: str, key: str) -> int:
    """The object's size for ordering the scan (0 when it cannot be read: its scan reports why)."""
    try:
        return int(s3.head_object(Bucket=bucket, Key=key)["ContentLength"])
    except Exception:  # noqa: BLE001 - the scan of this key says what is wrong
        return 0


def _smallest_first(s3, bucket: str, keys: list) -> list:
    """``keys`` ordered by size, the largest LAST: when the budget runs out the files left are the
    ones that cost the most, and the most files got a verdict."""
    sizes = {k: _size_of(s3, bucket, k) for k in dict.fromkeys(keys)}
    return sorted(sizes, key=lambda k: sizes[k])


def _scan_all(s3, bucket: str, keys: list, results: dict, deadline: float) -> None:
    """Scan ``keys`` in order into ``results`` (one file on disk at a time: 4 GB files)."""
    with tempfile.TemporaryDirectory() as tmp:
        for i, key in enumerate(keys):
            local = os.path.join(tmp, f"f{i}")
            results[key] = _scan_one(s3, bucket, key, local, deadline)
            if os.path.exists(local):
                os.unlink(local)


def _finish(keys: list, results: dict) -> dict:
    """``results`` for EVERY requested key: a key not reached is ``error`` / ``scan_budget``."""
    done = dict(results)
    return {k: done.get(k) or _error_entry(SCAN_BUDGET) for k in dict.fromkeys(keys)}


def _no_signatures(s3, bucket: str, result_key: str, keys: list, why: str) -> None:
    """Fail-closed with no usable signatures: every key is reported ``error`` / ``db_stale`` (not
    a property of the file: the trigger HOLDS it and the drain retries once the database is
    fixed) and the result carries no database date."""
    print(f"{why}; reporting every key unscanned (fail-closed)")
    _put_result(s3, bucket, result_key, {}, {k: _error_entry(DB_STALE) for k in keys})


def _scan() -> None:
    s3, bucket = _s3(), _bucket()
    keys = json.loads(os.environ.get("AV_KEYS", "[]"))
    result_key = os.environ["AV_RESULT_KEY"]
    deadline = time.monotonic() + SCAN_BUDGET_S

    try:
        have_sigs = _sync_signatures_from_s3(s3, bucket)
        why = "No signatures available"
    except (
        Exception
    ) as e:  # noqa: BLE001 - incomplete / unreadable / S3 error: all fail closed
        have_sigs = False
        why = f"Signature sync failed: {type(e).__name__}: {e}"
    if not have_sigs:
        _no_signatures(s3, bucket, result_key, keys, why)
        return

    canary = _canary(deadline)
    if not canary["ok"]:
        print(f"CANARY NOT OK: {canary}", file=sys.stderr)
    results: dict[str, dict[str, Any]] = {}
    worker = threading.Thread(
        target=_scan_all,
        args=(s3, bucket, _smallest_first(s3, bucket, keys), results, deadline),
        daemon=True,
    )
    worker.start()
    worker.join(timeout=max(0.0, deadline - time.monotonic()) + _BUDGET_GRACE_S)
    if worker.is_alive():
        print(
            "scan budget exceeded by a stuck step: writing the partial result",
            file=sys.stderr,
        )
    final = _finish(keys, results)
    _put_result(s3, bucket, result_key, _db_meta(), final, canary)
    left = sum(1 for e in final.values() if e.get("detail") == SCAN_BUDGET)
    print(
        f"Wrote {len(final)} verdicts to {result_key} ({left} not reached: scan budget)"
    )


def _freshclam_fail(reason: str) -> NoReturn:
    """A signature refresh that did not complete: alert (the standard path: observe_error ->
    phase2-complete -> email + Slack) and exit non-zero. Stale signatures make the trigger stop
    clearing files after AV_DB_MAX_AGE_DAYS, so this is the early, actionable warning.
    """
    observe_error(
        "av",
        "freshclam_failed",
        reason=reason[:200],
        note=f"the daily ClamAV signature refresh failed ({reason}). The signatures in "
        "s3://<bucket>/clamav-sigs/ get older each day and, past AV_DB_MAX_AGE_DAYS (3), no "
        "file is cleared. Read the AvSignatureUpdateTaskDef log (/ecs/<env>-wwii-av-scan, "
        "stream freshclam), fix it (egress to database.clamav.net, the task role's "
        "s3:PutObject on clamav-sigs/), then run the task once by hand",
    )
    raise SystemExit(f"freshclam failed: {reason}")


def _freshclam() -> None:
    s3, bucket = _s3(), _bucket()
    try:
        proc = subprocess.run(
            ["freshclam", "--datadir", SIG_DIR], check=False, timeout=1800
        )
    except subprocess.TimeoutExpired:
        _freshclam_fail("freshclam timed out after 1800 s")
    if proc.returncode != 0:
        # Do NOT silently succeed — a failed refresh means stale/no signatures.
        _freshclam_fail(f"freshclam rc={proc.returncode}; nothing uploaded")
    uploaded = 0
    try:
        for name in os.listdir(SIG_DIR):
            if name.endswith((".cvd", ".cld")):
                s3.upload_file(
                    os.path.join(SIG_DIR, name), bucket, f"{SIG_PREFIX}{name}"
                )
                uploaded += 1
    except Exception as e:  # noqa: BLE001 - alerted, then non-zero exit
        _freshclam_fail(
            f"upload to s3://{bucket}/{SIG_PREFIX} failed: {type(e).__name__}"
        )
    print(f"Uploaded {uploaded} signature files to s3://{bucket}/{SIG_PREFIX}")
    if uploaded == 0:
        _freshclam_fail("freshclam produced no .cvd/.cld signature files")


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "scan":
        _scan()
    elif cmd == "freshclam":
        _freshclam()
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

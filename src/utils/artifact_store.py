"""Durable artifact / document store (ARTIFACT_STORE_DESIGN.md).

ONE standard way to persist an acquired artifact (image, PDF, document, ...) so it
survives the ECS task and lands in S3. Layout under a SYNCED root:

    artifacts/<source>/<artifact_id>/
        original/<filename>     archival master (bytes exactly as acquired); a different
                                re-acquisition is kept as original/<sha8>-<filename>
        manifest.json           current master + provenance + sha256 + ... + history[] (prior masters)

The local root is a SIBLING of the pipeline ``output/`` dir, so the existing ECS
S3 sync (which now also syncs ``artifacts/``) carries it to
``s3://{bucket}/artifacts/...``. A CloudFormation lifecycle rule transitions
``original/`` to Glacier Deep Archive once processed (NOT this module's concern).

Design decisions (owner): artifacts are stored UNCOMPRESSED (byte-faithful master;
the data is predominantly already-compressed imagery and Deep Archive is ~$1/TB-mo
so compression savings are immaterial). Fail-safe: a storage error never raises
into the caller — it returns None so enrichment proceeds.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.utils.clock import utc_today_iso
from src.utils.file_lock import _exclusive, atomic_write_bytes
from src.utils.hashing import sha256_hex
from src.utils.observe import observe_error, observe_warn_counted
from src.utils.text_utils import safe_path_segment

logger = logging.getLogger(__name__)

# Local root for the store. In ECS the pipeline runs under /tmp/pipeline with
# output at /tmp/pipeline/output; artifacts/ is its sibling so the sync picks it
# up. Locally it resolves to ./artifacts. Callers may override via artifact_root().
_DEFAULT_ROOT = Path("artifacts")


def artifact_root(output_root: Optional[Path] = None) -> Path:
    """Resolve the artifact store root. If ``output_root`` (the pipeline output
    dir) is given, the store is its sibling (``<output_root>/../artifacts``) so it
    rides the same workdir + S3 sync; otherwise falls back to ``./artifacts``."""
    if output_root is not None:
        return output_root.parent / "artifacts"
    return _DEFAULT_ROOT


def store_master(
    data: bytes,
    *,
    source: str,
    artifact_id: str,
    filename: str,
    content_type: str = "",
    provenance: Optional[Dict[str, Any]] = None,
    status: str = "stored",
    root: Optional[Path] = None,
    output_root: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Store an artifact master + manifest. Returns the manifest dict (with
    ``local_path`` relative to the store root) or None on any failure (fail-safe).

    - ``source``      logical origin bucket (e.g. "openserp", "nara", "wikipedia").
    - ``artifact_id`` stable id within the source (e.g. a GroupID or a checksum).
    - ``filename``    name for the stored master under ``original/``.
    - ``provenance``  free-form dict (url, entity id, query, license, ...).
    - ``status``      lifecycle status; the Deep-Archive lifecycle keys off this.
    """
    if not data:
        return None
    if not provenance:
        observe_warn_counted(
            "artifact_store",
            "no_provenance",
            key=(source,),
            note="the artifact was NOT stored: a master with no provenance cannot be cited. Make "
            "the caller pass provenance (url, entity id, ...)",
            source=source,
            artifact_id=artifact_id,
        )
        return None
    try:
        base = (root or artifact_root(output_root)).resolve()
        src = safe_path_segment(source, "unknown-source")
        aid = safe_path_segment(artifact_id, "unknown-id")
        fname = safe_path_segment(filename, "artifact")
        art_dir = base / src / aid
        orig_dir = art_dir / "original"
        orig_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = art_dir / "manifest.json"
        entry: Dict[str, Any] = {
            "original_filename": fname,
            "sha256": sha256_hex(data),
            "size_bytes": len(data),
            "content_type": content_type or "",
            "status": status,
            "stored_at": utc_today_iso(),
            "provenance": provenance,
        }
        ident = {
            "source": src,
            "artifact_id": aid,
            "requested_source": source,
            "requested_artifact_id": artifact_id,
        }
        # check + writes under ONE lock: concurrent writers must not mix A's master with B's
        # manifest.
        with _exclusive(manifest_path):
            return _store_locked(data, base, orig_dir, manifest_path, ident, entry)
    except Exception as e:  # noqa: BLE001 - storage must never block enrichment
        observe_warn_counted(
            "artifact_store",
            "store_failed",
            key=(type(e).__name__,),
            note="the artifact was NOT stored (enrichment continues without it). Check disk "
            "space and permissions under the artifacts root",
            source=source,
            artifact_id=artifact_id,
            error=f"{type(e).__name__}: {e}"[:200],
        )
        return None


def _read_manifest(path: Path) -> Optional[Dict[str, Any]]:
    try:
        m = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return m if isinstance(m, dict) else None


_ENTRY_KEYS = (
    "original_filename",
    "local_path",
    "sha256",
    "size_bytes",
    "content_type",
    "status",
    "stored_at",
    "provenance",
)


def _entry_of(manifest: Dict[str, Any]) -> Dict[str, Any]:
    return {k: manifest[k] for k in _ENTRY_KEYS if k in manifest}


def _is_id_collision(old: Dict[str, Any], ident: Dict[str, Any]) -> bool:
    return any(
        old.get(k, ident[k]) != ident[k]
        for k in ("requested_source", "requested_artifact_id")
    )


def _is_current(current: Optional[Dict[str, Any]], sha: str, base: Path) -> bool:
    return bool(
        current
        and current["sha256"] == sha
        and (base / current.get("local_path", "")).is_file()
    )


def _name_taken_by_other(master: Path, sha: str) -> bool:
    return master.exists() and sha256_hex(master.read_bytes()) != sha


def _master_path(orig_dir: Path, fname: str, sha: str) -> Path:
    """Plain name when free or already these bytes; else ``<sha8>-<name>`` so no distinct
    original is ever overwritten (content-addressed)."""
    plain = orig_dir / fname
    if not plain.exists() or sha256_hex(plain.read_bytes()) == sha:
        return plain
    return orig_dir / f"{sha[:8]}-{fname}"


def _store_locked(
    data: bytes,
    base: Path,
    orig_dir: Path,
    manifest_path: Path,
    ident: Dict[str, Any],
    entry: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Caller holds the manifest lock. Current master + ``history`` of prior ones."""
    old = _read_manifest(manifest_path)
    if old and _is_id_collision(old, ident):
        observe_error(
            "artifact_store",
            "id_collision",
            note="two artifact ids sanitise to one directory and the new bytes were NOT "
            "stored. Give them distinct artifact_ids",
            source=ident["requested_source"],
            artifact_id=ident["requested_artifact_id"],
        )
        return None
    sha = entry["sha256"]
    history: List[Dict[str, Any]] = list(old.get("history") or []) if old else []
    current = _entry_of(old) if old and old.get("sha256") else None
    if _is_current(current, sha, base):
        return old  # identical bytes again: nothing to write
    master = _master_path(orig_dir, entry["original_filename"], sha)
    if _name_taken_by_other(master, sha):
        observe_error(
            "artifact_store",
            "sha8_collision",
            note="a different original already holds this content-addressed name; the new "
            "bytes were NOT stored. Use a different filename",
            source=ident["requested_source"],
            artifact_id=ident["requested_artifact_id"],
            path=str(master.relative_to(base)),
        )
        return None
    return _commit(data, base, manifest_path, master, ident, entry, history, current)


def _commit(
    data: bytes,
    base: Path,
    manifest_path: Path,
    master: Path,
    ident: Dict[str, Any],
    entry: Dict[str, Any],
    history: List[Dict[str, Any]],
    current: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    sha = entry["sha256"]
    if not master.exists():
        atomic_write_bytes(master, data)
    entry["local_path"] = str(master.relative_to(base))
    # a re-found earlier original becomes current again (no duplicate in history)
    history = [
        h
        for h in history + ([current] if current else [])
        if h.get("local_path") != entry["local_path"]
    ]
    manifest: Dict[str, Any] = {**ident, **entry, "history": history}
    atomic_write_bytes(
        manifest_path, json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    )
    logger.info(
        "artifact stored: %s (%d bytes, sha256=%s, %d prior)",
        entry["local_path"],
        len(data),
        sha[:12],
        len(history),
    )
    return manifest

"""Storage abstraction layer for local filesystem and S3."""

import json
import logging
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


@runtime_checkable
class Storage(Protocol):
    """Protocol for reading/writing JSON and files."""

    def read_json(self, path: str) -> dict[str, Any]: ...
    def write_json(self, path: str, data: dict[str, Any]) -> bool: ...
    def exists(self, path: str) -> bool: ...
    def list_files(self, prefix: str, pattern: str = "*.json") -> list[str]: ...
    def delete(self, path: str) -> None: ...
    def read_bytes(self, path: str) -> bytes: ...
    def write_bytes(self, path: str, data: bytes) -> None: ...


class LocalStorage:
    """Filesystem-backed storage."""

    def __init__(self, base_dir: Path):
        # Resolve ONCE so _resolve()/list_files operate on a single canonical base — _resolve returns
        # symlink-resolved paths, and list_files does relative_to(self.base_dir), so a symlinked/
        # relative base_dir (e.g. /tmp -> /private/tmp on macOS) would otherwise mismatch.
        self.base_dir = Path(base_dir).resolve()

    def _resolve(self, path: str) -> Path:
        # Defense in depth: never resolve outside base_dir (path-traversal guard). Callers that
        # accept untrusted paths (e.g. the SQS worker) validate too, but this is the backstop.
        base = self.base_dir
        resolved = (self.base_dir / path).resolve()
        if base != resolved and base not in resolved.parents:
            raise ValueError(f"path escapes storage base: {path!r}")
        # Return the RESOLVED path we actually validated (not a re-joined unresolved path) so a
        # symlink swapped between check and open can't be followed (TOCTOU) and the validated object
        # is the one used.
        return resolved

    def read_json(self, path: str) -> dict[str, Any]:
        return json.loads(self._resolve(path).read_text(encoding="utf-8"))

    def write_json(self, path: str, data: dict[str, Any]) -> bool:
        """True when written, False when the schema guard refused the record (nothing written).
        The write is crash-atomic (temp file + os.replace), never a truncate-in-place.
        """
        p = self._resolve(path)
        # Central write-time schema guard (same primitive as write_json_with_lock): a
        # schema-invalid entity record is BLOCKED + logged, never persisted. Non-entity
        # files (index/report/metadata) are passed through by the guard itself.
        from src.utils.file_lock import _validate_entity

        if not _validate_entity(p, data):
            return False
        from src.utils.file_lock import _atomic_write_json

        p.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(p, data)
        return True

    def exists(self, path: str) -> bool:
        return self._resolve(path).exists()

    def list_files(self, prefix: str, pattern: str = "*.json") -> list[str]:
        base = self._resolve(prefix)
        if not base.exists():
            return []
        return [
            str(f.relative_to(self.base_dir))
            for f in sorted(base.glob(pattern))
            if f.is_file()
        ]

    def delete(self, path: str) -> None:
        p = self._resolve(path)
        if p.exists():
            p.unlink()

    def read_bytes(self, path: str) -> bytes:
        return self._resolve(path).read_bytes()

    def write_bytes(self, path: str, data: bytes) -> None:
        p = self._resolve(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


class S3Storage:
    """S3-backed storage with same interface as LocalStorage."""

    def __init__(self, bucket: str, prefix: str = "", region: str = "us-east-1"):
        from src.utils.aws_clients import get_s3

        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.s3 = get_s3(region=region)

    def _key(self, path: str) -> str:
        # Defense in depth: reject absolute paths / '..' segments that would escape the prefix.
        import posixpath

        if path.startswith("/") or ".." in path.split("/"):
            raise ValueError(f"path escapes storage prefix: {path!r}")
        norm = posixpath.normpath(path)
        if norm.startswith("..") or posixpath.isabs(norm):
            raise ValueError(f"path escapes storage prefix: {path!r}")
        return f"{self.prefix}/{path}" if self.prefix else path

    def read_json(self, path: str) -> dict[str, Any]:
        resp = self.s3.get_object(Bucket=self.bucket, Key=self._key(path))
        return json.loads(resp["Body"].read().decode("utf-8"))

    def write_json(self, path: str, data: dict[str, Any]) -> bool:
        """True when written, False when the schema guard refused the record (nothing written)."""
        # Central write-time schema guard (shared with LocalStorage + write_json_with_lock):
        # entity resolved from the path's parent dir (e.g. people/x.json -> 'people'), which is
        # the same whether or not a bucket prefix is applied. Invalid records are blocked.
        from pathlib import Path as _Path

        from src.utils.file_lock import _validate_entity

        if not _validate_entity(_Path(path), data):
            return False
        body = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
        self.s3.put_object(Bucket=self.bucket, Key=self._key(path), Body=body)
        return True

    def exists(self, path: str) -> bool:
        """True when the object is at ``path``, or (a binary) still waiting in the AV staging area
        - written once, not written again while it waits for its scan. Only a not-found answer
        means missing; any other S3 error is raised."""
        from src.ingestion.av_scan import UNSCANNED_PREFIX
        from src.utils.aws_clients import is_s3_not_found

        key = self._key(path)
        for k in dict.fromkeys((key, UNSCANNED_PREFIX + key)):
            try:
                self.s3.head_object(Bucket=self.bucket, Key=k)
                return True
            except (
                Exception
            ) as e:  # noqa: BLE001 - re-raised unless it is a plain "not there"
                if is_s3_not_found(e):
                    continue
                # access denied / throttling / outage is NOT "missing": answering False would make
                # the caller re-create or skip the object on a wrong premise
                raise
        return False

    def list_files(self, prefix: str, pattern: str = "*.json") -> list[str]:
        full_prefix = self._key(prefix)
        if not full_prefix.endswith("/"):
            full_prefix += "/"
        results = []
        paginator = self.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=full_prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                # Strip the storage prefix to return relative paths
                rel = key[len(self.prefix) + 1 :] if self.prefix else key
                if fnmatch(rel.split("/")[-1], pattern):
                    results.append(rel)
        return sorted(results)

    def delete(self, path: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=self._key(path))

    def read_bytes(self, path: str) -> bytes:
        resp = self.s3.get_object(Bucket=self.bucket, Key=self._key(path))
        return resp["Body"].read()

    def write_bytes(self, path: str, data: bytes) -> None:
        """Anything that is not text goes to the AV staging area (``av_scan.staged_key``, judged by
        the key AND the bytes): readable at ``path`` only after a clean ClamAV scan promotes it
        (owner 2026-11-23: ClamAV on for every binary)."""
        from src.ingestion.av_scan import staged_key

        self.s3.put_object(
            Bucket=self.bucket, Key=staged_key(self._key(path), data), Body=data
        )

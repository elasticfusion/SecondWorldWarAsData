"""SHA-256 helpers: one owner for the hex digest forms stored across the corpus.

Stored formats differ per field and are never converted: bare hex (``sha256_hex``) or
``sha256:<hex>`` (``sha256_tagged``). Each caller keeps the form its field already stores.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Union

_CHUNK = 1 << 20  # 1 MiB


def sha256_hex(data: Union[bytes, str]) -> str:
    """Bare lowercase hex SHA-256 of ``data`` (str is UTF-8 encoded)."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def sha256_tagged(data: Union[bytes, str]) -> str:
    """``sha256:`` + the hex digest of ``data``."""
    return "sha256:" + sha256_hex(data)


def sha256_file(path: Union[str, Path]) -> str:
    """Bare hex SHA-256 of a file, read in 1 MiB chunks (never the whole file in memory)."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()

"""The ONE builder of a phase lock's DynamoDB key (the trigger Lambda takes it, the ECS task holds,
refreshes and frees it, the Phase 3 process reports its progress on it).

Serial mode (multi-doc off) or no book: the singleton ``lock#<family>``; multi-doc with a book:
``lock#<family>#<book>``, so different books hold the same phase at once while one book+phase is
still serialized. ``family`` is ``<env>-wwii-<phase suffix>`` (e.g. ``dev-wwii-phase3-enrich``).
Three copies of this rule had drifted: the Phase 3 status update wrote the singleton key in
multi-doc mode and so created a lock row nobody held.
"""

from __future__ import annotations

import os
from typing import Optional

PHASE3_SUFFIX = "phase3-enrich"


def family(suffix: str, env_name: Optional[str] = None) -> str:
    """``<env>-wwii-<suffix>`` (env from ``ENV_NAME``, default dev)."""
    return f"{env_name or os.environ.get('ENV_NAME', 'dev')}-wwii-{suffix}"


def multi_doc_enabled(config_path: str = "/app/config.yaml") -> bool:
    """The multi-document switch: the ``MULTI_DOC_ENABLED`` env var (the task definitions set it
    from the CFN parameter) first, else ``concurrency.multi_doc.enabled`` in ``config_path``.
    False when neither says so or the config cannot be read."""
    if os.environ.get("MULTI_DOC_ENABLED", "").lower() == "true":
        return True
    try:
        import yaml

        with open(config_path, encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
        return bool(
            cfg.get("concurrency", {}).get("multi_doc", {}).get("enabled", False)
        )
    except FileNotFoundError:
        return False  # no baked config (local / tests): serial
    except (
        Exception
    ) as e:  # noqa: BLE001 - unreadable/invalid config: the safe serial default
        from src.utils.observe import observe_warn

        observe_warn(
            "phase_lock",
            "config_unreadable",
            err=type(e).__name__,
            note="multi-doc read as OFF (serial lock keys); fix "
            f"{config_path} or set MULTI_DOC_ENABLED",
        )
        return False


def lock_key_for_family(
    phase_family: str, book: str = "", multi_doc: bool = False
) -> str:
    """The lock key of ``phase_family`` (see the module docstring)."""
    if multi_doc and book:
        return f"lock#{phase_family}#{book}"
    return f"lock#{phase_family}"


def lock_key(suffix: str, book: str = "", multi_doc: Optional[bool] = None) -> str:
    """The lock key of the phase ``suffix`` in this environment; ``multi_doc`` None reads the
    switch (``multi_doc_enabled``)."""
    if not suffix:
        return ""
    md = multi_doc_enabled() if multi_doc is None else multi_doc
    return lock_key_for_family(family(suffix), book, md)

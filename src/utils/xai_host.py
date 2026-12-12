"""The xAI inference host: ONE setting for every call (chat, batch files/batches, the model list,
speech-to-text, the key lookup), so an override - a proxy, a regional endpoint - moves all of them
to one host (owner 2026-12-03: "should batch_api.py use the hard-coded https://api.x.ai/v1?" -
no). Light on purpose (stdlib + config only): the batch poller Lambda imports it.

Setting: ``GROK_API_BASE_URL``, else config.yaml ``api.grok.base_url``, else the default. Do not
change it while batches are pending: a batch is polled on the host in force at poll time.
The billing host (management-api.x.ai, src/utils/grok_balance) is a separate service.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

DEFAULT_CHAT_URL = "https://api.x.ai/v1/chat/completions"
_CHAT_SUFFIX = "/chat/completions"

_URL_CONFIG: Dict[str, Dict[str, Any]] = {}


def chat_url(config: Optional[Dict[str, Any]]) -> str:
    """The chat-completions URL: ``GROK_API_BASE_URL``, else ``api.grok.base_url``."""
    grok = ((config or {}).get("api") or {}).get("grok") or {}
    return os.getenv("GROK_API_BASE_URL", grok.get("base_url", DEFAULT_CHAT_URL))


def _url_config() -> Dict[str, Any]:
    """config.yaml for ``api.grok.base_url``, read once per process once it reads (``api_root``
    runs on every batch request). Unreadable: the default host for this call, said, and read again
    next time (a transient failure must not pin the default host for a warm Lambda's life).
    """
    if "config" in _URL_CONFIG:
        return _URL_CONFIG["config"]
    try:
        from src.utils.config import load_config

        _URL_CONFIG["config"] = load_config() or {}
        return _URL_CONFIG["config"]
    except Exception as e:  # noqa: BLE001 - the default host still works
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "grok",
            "url_config_unreadable",
            key=("url",),
            error=type(e).__name__,
            note="config.yaml could not be read for api.grok.base_url, so xAI calls use "
            "GROK_API_BASE_URL or the default https://api.x.ai/v1. Fix config.yaml",
        )
        return {}


def api_root(config: Optional[Dict[str, Any]] = None) -> str:
    """The xAI inference API's root (``.../v1``) for every call. ``config`` None: the process's
    config.yaml."""
    url = chat_url(config if config is not None else _url_config()).rstrip("/")
    return url[: -len(_CHAT_SUFFIX)] if url.endswith(_CHAT_SUFFIX) else url


def require_https(url: str, what: str) -> None:
    """The API key goes in the header: never send it in clear (a mistyped GROK_API_BASE_URL)."""
    if not str(url).lower().startswith("https://"):
        raise ValueError(f"refusing an xAI call to a non-https URL ({what})")

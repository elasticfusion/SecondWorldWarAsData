"""ONE builder for a Grok answer's STABLE cache key that still changes when the question does.

A stable ``cache_key`` (instead of the prompt-hash key) lets a batch COLLECT pass and its RETRIEVE
pass find the same entry even when the prompt text is re-rendered with volatile parts. The price is
that the key must itself name everything that decides the answer, or an edited prompt template or a
changed text is served the OLD answer (and the RequestID, derived from this key, cannot catch it).
So the key carries: the model of THAT cache kind, the scope (what the call is about), a fingerprint
of the prompt TEMPLATE as ``render_prompt`` renders it (template + schema + the YAML ``rules``
list, plus the system prompt when the call sends one), and a fingerprint of the exact INPUTS.
Underscore-prefixed keys are bookkeeping that the pipeline stamps between the collect and retrieve
passes (``_schema_version``, ``_metadata``); they are not inputs and are ignored.
"""

import hashlib
import json
from typing import Any, Optional

from src.utils.prompt_loader import get_system_prompt, render_prompt

_FP_LEN = 16


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strip_private(obj: Any) -> Any:
    """``obj`` without underscore-prefixed dict keys, at every depth."""
    if isinstance(obj, dict):
        return {
            k: strip_private(v) for k, v in obj.items() if not str(k).startswith("_")
        }
    if isinstance(obj, (list, tuple)):
        return [strip_private(v) for v in obj]
    return obj


def template_fingerprint(name: str, *, system: bool = False) -> str:
    """Short hash of what prompt ``name`` sends: ``render_prompt`` with no variables (so it is the
    template, the injected schema and the appended ``rules``, exactly as sent, with the
    ``{placeholders}`` left in place), plus the system prompt when ``system`` (the call sends one).
    An edit to any of them changes it."""
    parts = [render_prompt(name)]
    if system:
        parts.append(get_system_prompt(name) or "")
    return _sha(json.dumps(parts))[:_FP_LEN]


def inputs_fingerprint(inputs: Any) -> str:
    """Short hash of the exact inputs (canonical JSON; key order and ``_``-keys do not matter)."""
    canon = json.dumps(strip_private(inputs), sort_keys=True, default=str)
    return _sha(canon)[:_FP_LEN]


def content_cache_key(
    namespace: str,
    model: str,
    scope: str,
    *,
    template: str,
    inputs: Any,
    system: bool = False,
) -> Optional[str]:
    """sha256 over the JSON list [namespace, model, scope, template fingerprint, inputs fingerprint]
    (a list, so a ``:`` inside a field cannot make two different keys collide).

    ``namespace`` names the kind and key version (``equipment:v3``), ``model`` is the model of the
    CACHE KIND the call uses, ``scope`` the stable identity of the call (event/sub-event/item),
    ``template`` the prompt name, ``inputs`` everything the user message is built from, ``system`` True when the call also sends
    the template's system prompt. Returns
    None when ``scope`` is empty (no stable identity: the caller falls back to the prompt-hash key).
    """
    if not scope:
        return None
    return _sha(
        json.dumps(
            [
                namespace,
                model,
                scope,
                template_fingerprint(template, system=system),
                inputs_fingerprint(inputs),
            ]
        )
    )

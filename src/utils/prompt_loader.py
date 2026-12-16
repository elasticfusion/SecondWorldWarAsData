"""Prompt template loader — S3 override with local fallback."""

import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

LOCAL_PROMPTS_DIR = Path(__file__).parent.parent.parent / "prompts"


@lru_cache(maxsize=32)
def load_prompt(name: str) -> Dict[str, Any]:
    """Load a prompt template by name. Checks S3 first, falls back to local.

    Args:
        name: Prompt name without extension (e.g., 'people', 'places')

    Returns:
        Dict with keys: prompt_template, schema, system_prompt, rules, etc.
    """
    # Try S3 override
    s3_content = _load_from_s3(name)
    if s3_content:
        logger.debug("Loaded prompt '%s' from S3", name)
        return s3_content

    # Fall back to local file
    local_path = LOCAL_PROMPTS_DIR / f"{name}.yaml"
    if local_path.exists():
        with open(local_path, "r", encoding="utf-8") as f:
            logger.debug("Loaded prompt '%s' from %s", name, local_path)
            return yaml.safe_load(f)

    raise FileNotFoundError(f"Prompt template '{name}' not found in S3 or {local_path}")


def render_prompt(name: str, **kwargs: Any) -> str:
    """Load and render a prompt template with variables.

    Args:
        name: Prompt name (e.g., 'people')
        **kwargs: Variables to interpolate (book, author, text, etc.)

    Returns:
        Rendered prompt string
    """
    tmpl = load_prompt(name)
    prompt = tmpl["prompt_template"]
    # shared, trusted prompt text every template may reference
    from src.utils.quote_match import QUOTE_RULE

    kwargs.setdefault("quote_rule", QUOTE_RULE)

    # Inject schema if referenced. The schema is a STATIC, trusted template (our own YAML), and its
    # worked example embeds structural placeholders ({event_id}/{sub_event_id}/{event_name}/
    # {sub_event_summary}) that must render to the REAL ids — otherwise the model copies the literal
    # placeholder from the example and emits an invalid ULID -> null Sub_eventID -> broken provenance
    # (XChannel-8 2026-10-30). The main pass below is SINGLE-PASS (never re-scans substituted text, to
    # keep untrusted source `text` from being re-interpolated), so placeholders INSIDE the injected
    # schema would never be reached. Pre-substitute ONLY the safe, server-controlled STRUCTURAL
    # placeholders into the schema value here, before injection. Untrusted kwargs (e.g. `text`) are
    # deliberately NOT applied to the schema.
    if "{schema}" in prompt and "schema" in tmpl:
        schema_text = tmpl["schema"]
        _STRUCTURAL = (
            "event_id",
            "sub_event_id",
            "event_name",
            "sub_event_summary",
        )
        for _k in _STRUCTURAL:
            if _k in kwargs:
                schema_text = schema_text.replace("{" + _k + "}", str(kwargs[_k]))
        kwargs.setdefault("schema", schema_text)

    # Append rules if present
    rules = tmpl.get("rules", [])
    if rules:
        rules_text = "\n".join(line for r in rules for line in rule_lines(r))
        prompt = prompt.rstrip() + "\n\n" + rules_text

    # SINGLE-PASS substitution: replace each {name} placeholder exactly once, left-to-right, so an
    # already-substituted value that happens to contain a literal '{otherkey}' is NOT re-scanned and
    # re-substituted (prompt-mutation hardening — untrusted source text flows in via some kwargs). An
    # unknown {name} (not a kwarg) is left intact, preserving JSON braces + unreferenced vars.
    subs = {k: str(v) for k, v in kwargs.items()}

    def _sub(m):
        key = m.group(1)
        return subs[key] if key in subs else m.group(0)

    prompt = re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", _sub, prompt)
    return prompt


def _entry_lines(key: Any, value: Any, indent: str) -> List[str]:
    """One ``key: value`` of a mapping rule; a list or mapping value as indented sub-bullets."""
    if isinstance(value, (list, dict)):
        items = value if isinstance(value, list) else [value]
        nested = [line for v in items for line in rule_lines(v, indent + "  ")]
        return [f"{indent}- {key}:", *nested]
    return [f"{indent}- {key}: {'' if value is None else value}".rstrip()]


def rule_lines(rule: Any, indent: str = "") -> List[str]:
    """A prompt rule as the bullet lines Grok reads. A YAML rule written ``- Key: value`` parses as
    a MAPPING (and was sent as a Python dict, "{'Key': 'value'}"); it is written as the text its
    author meant, "Key: value", and a nested list as indented sub-bullets (2026-12-16).
    """
    if isinstance(rule, dict):
        return [line for k, v in rule.items() for line in _entry_lines(k, v, indent)]
    if isinstance(rule, list):
        return [line for v in rule for line in rule_lines(v, indent + "  ")]
    return [f"{indent}- {rule}"]


def get_system_prompt(name: str) -> Optional[str]:
    """Get the system prompt for a template, if defined."""
    tmpl = load_prompt(name)
    return tmpl.get("system_prompt")


def _load_from_s3(name: str) -> Optional[Dict[str, Any]]:
    """Try to load prompt from S3. Returns None if not available."""
    from src.utils.aws_clients import data_bucket

    bucket = data_bucket()
    if not bucket:
        return None

    try:
        from src.utils.aws_clients import aws_mode, get_aws_region, get_s3
        from src.utils.config import load_config

        cfg = load_config()
        if not aws_mode(cfg):
            return None

        s3 = get_s3(region=get_aws_region(cfg))
        key = f"prompts/{name}.yaml"
        resp = s3.get_object(Bucket=bucket, Key=key)
        content = resp["Body"].read().decode("utf-8")
        return yaml.safe_load(content)
    except Exception:
        return None


def clear_cache() -> None:
    """Clear the prompt cache (useful after S3 updates)."""
    load_prompt.cache_clear()

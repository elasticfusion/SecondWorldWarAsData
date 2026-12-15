"""Reusable source-recheck gap-fill — for ANY entity type (people, people_groups,
places, equipment, events, …).

Principle (owner-confirmed, generalized): when an entity is missing a REQUIRED/critical
field, recover it from the **retained source text** (``event_mentions[].original_text``,
``original_text``, or a provided extractor — no re-fetch of the PDF) rather than guessing
externally. Source-FIRST; gap-fill ONLY (never overwrite a stated value); provenance
recorded (``_provenance[field] = {sourced_from, model, request_id, EventID}``); fail-safe.

Usage — declare a spec per entity type and reuse the engine:

    spec = FieldRecheckSpec(
        fields={
            "nationality": 'ISO 3166-1 alpha-3 (e.g. USA, DEU) or null',
            "parent_organization": 'the parent unit name or null',
        },
        needed=lambda rec: [f for f in (...) if not rec.get(f)],  # which are missing
    )
    SourceRechecker(spec).recheck(record, grok_client)

The group-specific logic (CC parent division) lives in the
caller's ``needed``/post-hooks, keeping this engine entity-agnostic.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from src.grok_client import BatchModeCollecting
from src.utils import service_outage
from src.utils.observe import observe_warn_counted

logger = logging.getLogger(__name__)


def answer_identity(
    grok_client: Any, prompt: str, cache_type: str, system_prompt: Optional[str] = None
) -> Dict[str, str]:
    """``{"model", "request_id"}`` of the Grok answer to this request, each ONLY when real: the
    model that serves ``cache_type`` (not "default"/empty/unknown) and the RequestID the client
    asked with (``GrokClient.request_id_for``; none for a kind that echoes no id, and no local
    prompt hash stands in for it)."""
    ident: Dict[str, str] = {}
    get_model = getattr(grok_client, "_get_model", None)
    model = get_model(cache_type) if callable(get_model) else None
    if isinstance(model, str) and model and model != "default":
        ident["model"] = model
    id_for = getattr(grok_client, "request_id_for", None)
    rid = id_for(prompt, system_prompt, cache_type) if callable(id_for) else None
    if isinstance(rid, str) and rid:
        ident["request_id"] = rid
    return ident


def _source_event_ids(record: Dict[str, Any], limit: int = 5) -> List[str]:
    """EventIDs of the mentions whose original_text was the source (a top-level EventID when the
    record has no mention text) - the events a filled value can be traced to."""
    ids: List[str] = []
    for m in record.get("event_mentions", []) or []:
        eid = (
            m.get("EventID") if isinstance(m, dict) and m.get("original_text") else None
        )
        if eid and eid not in ids:
            ids.append(eid)
    if not ids and record.get("EventID"):
        ids.append(record["EventID"])
    return ids[:limit]


def default_source_text(record: Dict[str, Any], limit: int = 6000) -> str:
    """Default extractor: concatenate retained source passages from event_mentions'
    original_text (falling back to a top-level original_text)."""
    chunks: List[str] = []
    for m in record.get("event_mentions", []) or []:
        t = m.get("original_text") or ""
        if t:
            chunks.append(t)
        if sum(len(c) for c in chunks) > limit:
            break
    if not chunks and record.get("original_text"):
        chunks.append(record["original_text"])
    return " ".join(chunks)[:limit]


@dataclass
class FieldRecheckSpec:
    """Describes, for one entity type, which fields can be source-rechecked and how."""

    #: field name -> human instruction for the extraction prompt
    fields: Dict[str, str]
    #: record -> list of field names currently MISSING (and thus to recheck)
    needed: Callable[[Dict[str, Any]], List[str]]
    #: how to pull the entity's retained source text (default: event_mentions)
    source_text: Callable[[Dict[str, Any]], str] = default_source_text
    #: entity label used in the prompt + cache_type (e.g. "people_group")
    label: str = "entity"
    #: name field candidates to describe the entity in the prompt
    name_fields: tuple = ("name", "group_name", "current_name")
    #: optional post-hook(record, filled_fields)->extra_filled for fallbacks. Runs after the
    #: LLM result is applied.
    post_hook: Optional[Callable[[Dict[str, Any], List[str]], int]] = None
    #: optional per-field type coercion applied to the stringified LLM value before it
    #: is stored (e.g. {"quantity": int}). A coercion that raises skips that field.
    coerce: Dict[str, Callable[[str], Any]] = field(default_factory=dict)
    #: field name -> the Python type(s) its schema allows (default: str). A value of another
    #: type is not stored (a list is never stored as its repr), unless ``coerce`` parses it.
    types: Dict[str, Any] = field(default_factory=dict)


class SourceRechecker:
    """Entity-agnostic engine that fills missing required fields from retained source."""

    def __init__(self, spec: FieldRecheckSpec):
        self.spec = spec

    def _entity_name(self, record: Dict[str, Any]) -> str:
        for f in self.spec.name_fields:
            if record.get(f):
                return record[f]
        return ""

    def recheck(self, record: Dict[str, Any], grok_client: Any) -> int:
        """Gap-fill the record's missing required fields from its retained source.
        Returns the count filled. Fail-safe."""
        needed = self.spec.needed(record)
        if not needed:
            return 0
        name = self._entity_name(record)
        source = self.spec.source_text(record)
        res = None
        ident: Dict[str, str] = {}
        if name and source:
            prompt = self._build_prompt(name, source, needed)
            cache_type = f"{self.spec.label}_source_recheck"
            try:
                res = grok_client.extract_json(
                    prompt=prompt, use_cache=True, cache_type=cache_type
                )
            except BatchModeCollecting:
                raise  # batch collect pass: queued; applying nothing would write a gap
            except Exception as e:  # noqa: BLE001 - fail-safe
                self._defer(e)
            if res is not None:
                ident = answer_identity(grok_client, prompt, cache_type)
        return self._apply(record, res, needed, ident)

    def _defer(self, error: Exception) -> None:
        """A Grok failure is an outage, not an answer: nothing is stored, the gap stays and is
        re-checked next run ("deferred yes, dropped never"). ``service_outage.failed`` raises the
        one actionable alert."""
        reason = type(error).__name__
        service_outage.failed("grok", f"{self.spec.label}_source_recheck", reason)

    def _build_prompt(self, name: str, source: str, needed: List[str]) -> str:
        asks = ", ".join(
            f'"{f}": {self.spec.fields[f]}' for f in needed if f in self.spec.fields
        )
        return (
            f"From this WWII source passage, about the {self.spec.label} '{name}', "
            f"extract ONLY what the text states (use null if not stated — do NOT "
            f"guess):\n{{{asks}}}\n\nPassage:\n{source}\n\nReturn ONLY valid JSON."
        )

    @staticmethod
    def _blank(val: Any) -> bool:
        return val is None or (
            isinstance(val, (str, list, dict))
            and (not val or str(val).strip().lower() == "null")
        )

    def _typed_value(self, f: str, val: Any) -> Any:
        """The value to store for field ``f``, or None when it is empty / not of the field's
        type. The real value is kept (never ``str()`` of a list/dict)."""
        if self._blank(val):
            return None
        want = self.spec.types.get(f, str)
        if isinstance(val, want) and (want is bool or not isinstance(val, bool)):
            return val.strip() if isinstance(val, str) else val
        coerce = self.spec.coerce.get(f)
        if coerce is None or not isinstance(val, (str, int, float)):
            return None
        try:
            return coerce(str(val).strip())
        except (ValueError, TypeError):
            return None  # unparseable for this field -> skip, don't store

    def _apply_field(
        self,
        record: Dict[str, Any],
        f: str,
        val: Any,
        ident: Optional[Dict[str, str]] = None,
    ) -> bool:
        """Attempt to fill one field on the record; return True if stored."""
        if val is None or record.get(f):
            return False
        stored = self._typed_value(f, val)
        if stored is None:
            if not self._blank(val):
                observe_warn_counted(
                    "source_recheck",
                    "wrong_type",
                    key=(self.spec.label, f),
                    note=f"Grok answered {type(val).__name__} for {self.spec.label}.{f} "
                    "(not the field's type); the value was not stored and is re-asked next "
                    "run. Fix the prompt/spec types if this repeats",
                    label=self.spec.label,
                    field=f,
                )
            return False
        record[f] = stored
        prov: Dict[str, Any] = {"sourced_from": "original_text", **(ident or {})}
        if event_ids := _source_event_ids(record):
            prov["EventID"] = event_ids
        record.setdefault("_provenance", {})[f] = prov
        return True

    def _apply(
        self,
        record: Dict[str, Any],
        res,
        needed: List[str],
        ident: Optional[Dict[str, str]] = None,
    ) -> int:
        filled: List[str] = []
        if isinstance(res, dict):
            for f in needed:
                if self._apply_field(record, f, res.get(f), ident):
                    filled.append(f)
        extra = 0
        if self.spec.post_hook:
            try:
                extra = self.spec.post_hook(record, filled) or 0
            except Exception as e:  # noqa: BLE001
                observe_warn_counted(
                    "source_recheck",
                    "post_hook_failed",
                    key=(self.spec.label, type(e).__name__),
                    note=f"the {self.spec.label} source-recheck post-hook raised "
                    f"{type(e).__name__}: {str(e)[:80]}; its fallback fill was skipped. "
                    "Fix the hook (a code bug), the LLM-filled fields are kept",
                    label=self.spec.label,
                )
        return len(filled) + extra


def set_sourced(
    record: Dict[str, Any], field_name: str, value, sourced_from: str, confidence: float
) -> None:
    """Helper for post-hooks: set a field + record its provenance."""
    record[field_name] = value
    record.setdefault("_provenance", {})[field_name] = {
        "sourced_from": sourced_from,
        "confidence": confidence,
    }

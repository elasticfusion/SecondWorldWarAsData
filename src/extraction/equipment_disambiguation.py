"""Runtime equipment designation disambiguator — CANONICAL LOOKUP ONLY.

Resolves a raw equipment designation (as it appears in a source) to a canonical identity:

    resolve_designation("Sherman V") -> {
        "canonical_name": "M4A2 Sherman",
        "nationality_of_origin": "USA",
        "equivalents": ["M4A2", "Sherman III"],
        "identity_source": "grok_disambiguation",   # or "alias" / "fuzzy" / "exact"
        "confidence": 0.9,
    }

Scope is deliberately narrow — **naming/identity only, no specs**. Specs, images and dedup
are handled downstream by the existing enrichment-on-identity call, which is fed the
canonical name this resolver returns. This exists because the US (M-number), German
(Pz.Kpfw./Ausf./Sd.Kfz.) and British (A-number / service name / Sherman-mark / census)
systems give one vehicle many valid names; see EQUIPMENT_DESIGNATION_SYSTEMS.md.

Fallback ordering (cheap→expensive): exact → curated alias table → fuzzy → **Grok**.
Grok is the long-tail fallback: ONE call per distinct unresolved designation, HARD-CACHED
(never re-run), flag-gated (`EQUIPMENT_DISAMBIGUATION`), and fail-open to the raw name.
Grok resolutions are written to a suggestions file for human promotion into the curated
alias YAML (never auto-edited).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.grok_client import BatchModeCollecting
from src.utils.clock import utc_now_iso

logger = logging.getLogger(__name__)

_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_LOCK = threading.Lock()

_SUGGESTIONS_PATH = Path("output/equipment/disambiguation_suggestions.jsonl")
# Learned-alias store: AUTO-persisted resolutions, SEPARATE from the human-curated
# config/equipment_aliases.yaml (which is never auto-edited). First resolution per
# designation wins -> deterministic + stable across runs, and no repeat Grok call.
#
# Where it lives: with S3_BUCKET set (ECS) it is ONE S3 object, LEARNED_S3_KEY, shared by every
# task and written with If-Match / If-None-Match (a concurrent task's entries are merged, never
# overwritten; the key is under a versioned bucket, so a bad write can be restored). Without
# S3_BUCKET (local dev) it is the YAML file below, written atomically under a file lock.
# An unreadable store is NEVER treated as empty and never written over (LearnedStoreUnreadable).
_LEARNED_PATH = Path("config/equipment_aliases_learned.yaml")
LEARNED_S3_KEY = "config-learned/equipment_aliases_learned.json"
_LEARNED_ATTEMPTS = 3
_FUZZY_THRESHOLD = 0.90  # conservative — avoid cross-type false matches
_DEFAULT_CONFIDENCE = 0.8  # what an answer without a usable confidence is stamped with

_LEARNED_CACHE: Optional[Dict[str, Dict[str, Any]]] = None
_LEARNED_LOCK = threading.Lock()


class LearnedStoreUnreadable(RuntimeError):
    """The learned-alias store exists but cannot be read or parsed. It is not read as empty (that
    would wipe every learned identity on the next write); the caller serves the raw name, uncached,
    and retries the store on its next call."""


def _unreadable(where: str, error: BaseException) -> LearnedStoreUnreadable:
    from src.utils.observe import observe_error

    observe_error(
        "equipment_disambiguation",
        "learned_store_unreadable",
        where=where,
        error=type(error).__name__,
        note="The learned equipment-alias store cannot be read, so designations beyond the curated table are not resolved "
        "from or saved to it. The raw name is served uncached; a paid Grok answer, if one is asked, is cached "
        "by the Grok cache but not stored. Fix or restore it (an S3 object: "
        "restore its last good version; locally: repair the YAML), then re-run",
    )
    return LearnedStoreUnreadable(f"{where}: {type(error).__name__}: {error}")


def _parse_learned(raw: str, where: str) -> Dict[str, Dict[str, Any]]:
    """The store text as {designation key: entry}; raises LearnedStoreUnreadable on anything else
    than a mapping of mappings (JSON is read as YAML)."""
    import yaml

    try:
        data = yaml.safe_load(raw)
        if not isinstance(data, dict):
            raise ValueError("not a mapping")
        learned = data.get("learned") or {}
        if not isinstance(learned, dict) or not all(
            isinstance(v, dict) for v in learned.values()
        ):
            raise ValueError("'learned' is not a mapping of entries")
    except (yaml.YAMLError, ValueError) as e:
        raise _unreadable(where, e) from e
    return {_designation_key(str(k)): v for k, v in learned.items()}


def _read_store() -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    """A fresh read of the store: ({key: entry}, S3 ETag or None). An absent store is empty."""
    from src.utils.aws_clients import is_s3_not_found, s3_and_bucket

    s3, bucket = s3_and_bucket()
    if s3 is not None:
        try:
            obj = s3.get_object(Bucket=bucket, Key=LEARNED_S3_KEY)
            raw = obj["Body"].read().decode("utf-8")
        except Exception as e:  # noqa: BLE001 - only "not there" is an empty store
            if is_s3_not_found(e):
                return {}, None
            raise _unreadable(LEARNED_S3_KEY, e) from e
        return _parse_learned(raw, LEARNED_S3_KEY), obj.get("ETag")
    try:
        raw = _LEARNED_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    except (OSError, UnicodeDecodeError) as e:
        raise _unreadable(str(_LEARNED_PATH), e) from e
    return _parse_learned(raw, str(_LEARNED_PATH)), None


def _load_learned() -> Dict[str, Dict[str, Any]]:
    """The learned-alias store (lowercased designation -> resolution dict), read once per process.
    Raises LearnedStoreUnreadable (alerted) rather than answering {} for a store it cannot read.
    """
    global _LEARNED_CACHE
    if _LEARNED_CACHE is None:
        _LEARNED_CACHE = _read_store()[0]
    return _LEARNED_CACHE


def _merge_entry(
    learned: Dict[str, Dict[str, Any]],
    key: str,
    result: Dict[str, Any],
    provenance: Dict[str, Any],
) -> Tuple[Dict[str, Any], bool]:
    """(the entry the store holds for ``key``, whether it changed). FIRST-WINS: an entry that has
    its lineage is kept; one learned before the lineage keeps its identity and gains the lineage.
    """
    old = learned.get(key)
    if old and "variant_of" in old:
        return old, False  # first resolution wins — stability
    base = old or result
    entry = {
        "canonical_name": base["canonical_name"],
        "nationality_of_origin": base.get("nationality_of_origin"),
        "equivalents": base.get("equivalents", []),
        **_lineage(result),
        "learned_from": (old or {}).get("learned_from") or provenance,
    }
    return entry, True


def _store_entry_s3(
    s3: Any,
    bucket: str,
    key: str,
    result: Dict[str, Any],
    provenance: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge the entry into the shared S3 object with a conditional put; on a lost race re-read
    (the other task's entries are kept) and merge again."""
    from src.utils.shared_record_upload import _put

    for _ in range(_LEARNED_ATTEMPTS):
        learned, etag = _read_store()
        entry, changed = _merge_entry(learned, key, result, provenance)
        if changed:
            learned[key] = entry
            body = json.dumps({"learned": learned}, sort_keys=True, indent=1)
            if _put(s3, bucket, LEARNED_S3_KEY, body.encode("utf-8"), etag) is None:
                continue  # another task wrote first: read it and merge again
        _set_cache(learned)
        return entry
    raise RuntimeError(
        f"{LEARNED_S3_KEY} changed under {_LEARNED_ATTEMPTS} conditional writes in a row"
    )


def _store_entry_local(
    key: str, result: Dict[str, Any], provenance: Dict[str, Any]
) -> Dict[str, Any]:
    """Merge the entry into the local YAML under its file lock: atomic temp + replace."""
    import tempfile

    import yaml

    from src.utils.file_lock import _exclusive

    with _exclusive(_LEARNED_PATH):
        learned, _ = _read_store()  # fresh: another process may have written
        entry, changed = _merge_entry(learned, key, result, provenance)
        if changed:
            learned[key] = entry
            fd, tmp = tempfile.mkstemp(dir=_LEARNED_PATH.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(yaml.safe_dump({"learned": learned}, sort_keys=True))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, _LEARNED_PATH)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        _set_cache(learned)
        return entry


def _set_cache(learned: Dict[str, Dict[str, Any]]) -> None:
    global _LEARNED_CACHE
    _LEARNED_CACHE = learned


def _persist_learned(
    key: str, result: Dict[str, Any], provenance: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Persist a resolution to the learned store, FIRST-WINS (never overwrite an existing
    learned entry -> stable canonical identity across runs). Separate from curated YAML.
    Returns the stored entry: an entry learned before the lineage keeps its identity and gains
    the lineage, so what the caller stamps is what every later run serves. Raises
    LearnedStoreUnreadable (the store is left untouched); any other failure to save is alerted and
    the unsaved entry returned (this process still uses it; the paid Grok answer is cached).
    """
    from src.utils.aws_clients import s3_and_bucket
    from src.utils.observe import observe_warn_counted

    provenance = provenance or {
        "source": result.get("identity_source"),
        "at": utc_now_iso(),
    }
    with _LEARNED_LOCK:
        try:
            s3, bucket = s3_and_bucket()
            if s3 is not None:
                return _store_entry_s3(s3, bucket, key, result, provenance)
            return _store_entry_local(key, result, provenance)
        except LearnedStoreUnreadable:
            raise
        except (
            Exception
        ) as e:  # noqa: BLE001 - alerted; the run goes on with the in-memory entry
            observe_warn_counted(
                "equipment_disambiguation",
                "learned_persist_failed",
                key=(type(e).__name__,),
                error=f"{type(e).__name__}: {e}",
                note="A Grok equipment identity was not saved to the learned-alias store, so a "
                "later task will ask Grok again (cost). Check S3 write access to "
                f"{LEARNED_S3_KEY} (or disk space and permissions for {_LEARNED_PATH}) and re-run",
            )
            return _merge_entry({}, key, result, provenance)[0]


def _aliases() -> Dict[str, str]:
    from src.extraction.equipment import _equipment_aliases

    return _equipment_aliases()


def _result(
    canonical: str,
    nationality: Optional[str],
    equivalents: List[str],
    source: str,
    conf: float,
    lineage: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "canonical_name": canonical,
        "nationality_of_origin": nationality,
        "equivalents": equivalents,
        "identity_source": source,
        "confidence": conf,
        **_lineage(lineage),
    }


# what makes a variant a variant: the base type and what physically sets it apart (Grok's
# disambiguation answer - its provenance is lineage_source; the curated alias table carries none)
_LINEAGE_KEYS = ("variant_of", "distinguishing_features", "lineage_source")


def _text(value: Any) -> Optional[str]:
    return (str(value).strip() or None) if value else None


def _lineage(source: Optional[Dict[str, Any]]) -> Dict[str, Optional[str]]:
    """The lineage fields of ``source``: none for a base type named as its own variant, and no
    lineage_source without a lineage."""
    source = source or {}
    out = {k: _text(source.get(k)) for k in _LINEAGE_KEYS}
    own = _designation_key(str(source.get("canonical_name") or ""))
    if _designation_key(out["variant_of"] or "") == own:
        out["variant_of"] = out["distinguishing_features"] = None  # a base type
    if not (out["variant_of"] or out["distinguishing_features"]):
        out["lineage_source"] = None
    return out


def resolve_designation(
    name: str, grok_client: Optional[Any] = None
) -> Optional[Dict[str, Any]]:
    """Resolve a raw designation to a canonical identity via exact → alias → fuzzy → Grok.
    Returns a result dict (fail-open: on total failure returns the raw name) or None for
    empty input. Canonical lookup only — no specs."""
    if not name or not name.strip():
        return None
    key = _designation_key(name)

    with _CACHE_LOCK:
        if key in _CACHE:
            return _CACHE[key]

    try:
        result = _resolve_uncached(name, key, grok_client)
    except LearnedStoreUnreadable:
        # alerted where it was found. The raw name is NOT cached: an unreadable store is an
        # outage, not an answer, and the next call retries the store
        return _result(name, None, [], "raw", 0.0)
    if result.get("_uncached"):
        return {k: v for k, v in result.items() if k != "_uncached"}

    with _CACHE_LOCK:
        _CACHE[key] = result
    return result


def _resolve_uncached(
    name: str, key: str, grok_client: Optional[Any]
) -> Dict[str, Any]:
    """The resolution of ``key`` (not yet in the process cache). A result marked ``_uncached`` is
    served but not cached."""
    legacy = _legacy_learned(key)
    if legacy is None:
        return _resolve_fresh(name, key, grok_client)
    # learned before the lineage was asked: upgraded when Grok can be asked; else served as
    # learned (never downgraded to raw) and NOT cached, so a later call with a client upgrades it
    upgraded = _try_grok(name, key, grok_client) if _can_ask(grok_client) else None
    return upgraded or {**legacy, "_uncached": True}


def _resolve_fresh(name: str, key: str, grok_client: Optional[Any]) -> Dict[str, Any]:
    """exact/alias -> learned -> fuzzy -> Grok -> the raw name (fail-open)."""
    return (
        _try_alias(key)
        or _try_learned(key)
        or _try_fuzzy(key)
        or _try_grok(name, key, grok_client)
        or _result(name, None, [], "raw", 0.0)
    )


def _as_stored(result: Dict[str, Any], stored: Dict[str, Any]) -> Dict[str, Any]:
    """``result``, or - when the learned store kept an earlier identity (first-wins) - that
    identity with this answer's lineage."""
    if stored.get("canonical_name") in (None, result["canonical_name"]):
        return result
    return _result(
        stored["canonical_name"],
        stored.get("nationality_of_origin"),
        stored.get("equivalents", []),
        "learned_alias",
        0.95,
        stored,
    )


def _can_ask(grok_client: Optional[Any]) -> bool:
    return (
        grok_client is not None
        and os.getenv("EQUIPMENT_DISAMBIGUATION", "true").lower() == "true"
    )


def _legacy_learned(key: str) -> Optional[Dict[str, Any]]:
    """A learned entry from before the lineage was asked (no ``variant_of`` key), as a
    learned_alias result without lineage; None for any other key."""
    if _try_alias(key) is not None:
        return None  # the curated table answers first, as always
    entry = _load_learned().get(key)
    if not (entry and entry.get("canonical_name")) or "variant_of" in entry:
        return None
    return _result(
        entry["canonical_name"],
        entry.get("nationality_of_origin"),
        entry.get("equivalents", []),
        "learned_alias",
        0.95,
    )


def _try_alias(key: str) -> Optional[Dict[str, Any]]:
    aliases = _aliases()
    # exact canonical already (a value in the table) -> treat as exact
    if key in set(aliases.values()):
        return _result(key, None, [], "exact", 1.0)
    canonical = aliases.get(key)
    if canonical:
        return _result(canonical, None, [key], "alias", 0.95)
    return None


def _try_learned(key: str) -> Optional[Dict[str, Any]]:
    """Served from the auto-persisted learned store (deterministic, no Grok call)."""
    entry = _load_learned().get(key)
    if not (entry and entry.get("canonical_name")) or "variant_of" not in entry:
        return None  # (a legacy entry: _legacy_learned)
    return _result(
        entry["canonical_name"],
        entry.get("nationality_of_origin"),
        entry.get("equivalents", []),
        "learned_alias",
        0.95,
        entry,
    )


def _try_fuzzy(key: str) -> Optional[Dict[str, Any]]:
    aliases = _aliases()
    best, best_ratio = None, 0.0
    for nick, canonical in aliases.items():
        for cand in (nick, canonical):
            ratio = SequenceMatcher(None, key, cand).ratio()
            if ratio > best_ratio:
                best_ratio, best = ratio, canonical
    if best and best_ratio >= _FUZZY_THRESHOLD:
        return _result(best, None, [key], "fuzzy", round(best_ratio, 2))
    return None


def _designation_key(name: str) -> str:
    """The designation as one identity: case and spacing do not make "Sherman", "SHERMAN" and
    "Sherman  " different requests."""
    return " ".join(name.split()).lower()


def _grok_cache_key(key: str, grok_client: Any) -> str:
    """Stable cache key for the Grok resolution of a designation: the normalised designation,
    not the prompt (which quotes the name as first written)."""
    import hashlib

    get_model = getattr(grok_client, "_get_model", None)
    model = get_model("equipment_disambiguation") if callable(get_model) else "default"
    return hashlib.sha256(
        # v2: the answer carries the lineage (variant_of, distinguishing_features)
        f"equipment_disambiguation:v2:{model}:{key}".encode("utf-8")
    ).hexdigest()


def _try_grok(
    name: str, key: str, grok_client: Optional[Any]
) -> Optional[Dict[str, Any]]:
    if grok_client is None:
        return None
    if os.getenv("EQUIPMENT_DISAMBIGUATION", "true").lower() != "true":
        return None
    try:
        from src.utils.prompt_loader import render_prompt

        prompt = render_prompt("equipment_disambiguation", designation=name.strip())
        res = grok_client.extract_json(
            prompt,
            temperature=0.0,
            use_cache=True,
            cache_type="equipment_disambiguation",
            cache_key=_grok_cache_key(key, grok_client),
        )
        if not isinstance(res, dict) or not res.get("canonical_name"):
            return None
        return _keep_grok_answer(name, key, res, grok_client)
    except LearnedStoreUnreadable:
        raise  # alerted; resolve_designation serves the raw name uncached (Grok's answer is cached)
    except BatchModeCollecting:
        # batch collect pass: the request is queued. Propagate - never fall through to the "raw"
        # result, which resolve_designation would cache for the rest of the process.
        raise
    except Exception as e:  # noqa: BLE001 - fail-open to the next fallback
        _grok_failed(name, e)
        return None


_MAX_KEY_CHARS = (
    200  # a designation / canonical name / equivalent: names are untrusted Grok output
)
_MAX_EQUIVALENTS = 20


def _oversize(key: str, canonical: str, equivalents: List[str]) -> Optional[str]:
    """Why a Grok answer is too large for the shared, permanent learned store (None = fine)."""
    if len(key) > _MAX_KEY_CHARS:
        return f"designation {len(key)} chars"
    if len(canonical) > _MAX_KEY_CHARS:
        return f"canonical_name {len(canonical)} chars"
    if len(equivalents) > _MAX_EQUIVALENTS:
        return f"{len(equivalents)} equivalents"
    if any(len(e) > _MAX_KEY_CHARS for e in equivalents):
        return f"an equivalent over {_MAX_KEY_CHARS} chars"
    return None


def _not_stored(name: str, why: str) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "equipment_disambiguation",
        "grok_answer_not_stored",
        key=(why.split()[0],),
        designation=name,
        why=why,
        note=f"A Grok equipment answer was used for this call only and NOT saved to the shared "
        f"learned-alias store ({why}); the store is permanent and cross-book. If it repeats, "
        "check the equipment_disambiguation prompt, or add the designation to the curated alias table",
    )


def _keep_grok_answer(
    name: str, key: str, res: Dict[str, Any], grok_client: Any
) -> Dict[str, Any]:
    """The result for Grok's answer, written to the suggestions file and the learned store. An
    answer with an unusable confidence or over-long fields is served for this call only (marked
    ``_uncached``, never persisted: the store is first-wins and permanent)."""
    equivalents = [str(e) for e in (res.get("equivalents") or [])]
    canonical = str(res["canonical_name"])
    conf = _confidence(res, name)
    why = (
        "unusable confidence"
        if conf is None
        else _oversize(key, canonical, equivalents)
    )
    result = _result(
        canonical,
        res.get("nationality_of_origin"),
        equivalents,
        "grok_disambiguation",
        _DEFAULT_CONFIDENCE if conf is None else conf,
        {**res, "lineage_source": "grok_disambiguation"},
    )
    if why:
        _not_stored(name, why)
        return {**result, "_uncached": True}
    _write_suggestion(name, result)
    provenance = {
        "source": "grok_disambiguation",
        "model": _grok_model(grok_client),
        "at": utc_now_iso(),
    }
    # auto-update learned coverage (first-wins): return the identity later runs serve
    return _as_stored(result, _persist_learned(key, result, provenance) or result)


def _grok_failed(name: str, e: Exception) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "equipment_disambiguation",
        "grok_failed",
        key=(type(e).__name__,),
        error=f"{type(e).__name__}: {e}",
        designation=name,
        note="Grok equipment disambiguation failed; the raw designation is used for now. "
        "Check the Grok service and the equipment_disambiguation prompt, then re-run",
    )


def _grok_model(grok_client: Any) -> Optional[str]:
    get_model = getattr(grok_client, "_get_model", None)
    model = get_model("equipment_disambiguation") if callable(get_model) else None
    return model if isinstance(model, str) else None


def _confidence(res: Dict[str, Any], name: str) -> Optional[float]:
    """Grok's confidence as a float; the default when absent; None when present but null or
    non-numeric (counted: the caller must not persist that answer)."""
    value = res.get("confidence")
    try:
        if value is not None and not isinstance(value, bool):
            return float(value)
    except (TypeError, ValueError):
        pass
    if "confidence" not in res:
        return _DEFAULT_CONFIDENCE
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "equipment_disambiguation",
        "confidence_unusable",
        key=(type(value).__name__,),
        designation=name,
        note="Grok returned a null or non-numeric confidence for an equipment designation; the "
        "answer is used for this call only and not saved. If this repeats, check the "
        "equipment_disambiguation prompt's confidence field",
    )
    return None


def _write_suggestion(raw: str, result: Dict[str, Any]) -> None:
    """Append a Grok resolution to a suggestions file for human promotion into the curated
    alias YAML. Never edits the curated table directly (suggestion-only)."""
    try:
        _SUGGESTIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "raw": raw,
            "canonical_name": result["canonical_name"],
            "nationality_of_origin": result.get("nationality_of_origin"),
            "equivalents": result.get("equivalents", []),
            **_lineage(result),
            "confidence": result.get("confidence"),
            "suggested_at": utc_now_iso(),
        }
        from src.utils.file_lock import _exclusive

        with _exclusive(
            _SUGGESTIONS_PATH
        ):  # parallel threads / processes append whole lines
            with open(_SUGGESTIONS_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
    except (
        Exception
    ) as e:  # noqa: BLE001 - suggestions are advisory, but the loss is counted
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            "equipment_disambiguation",
            "suggestion_write_failed",
            key=(type(e).__name__,),
            error=f"{type(e).__name__}: {e}",
            note="A Grok equipment resolution was not appended to the local suggestions file "
            f"{_SUGGESTIONS_PATH} (the learned store still has it). Check disk space and "
            "permissions in output/equipment",
        )

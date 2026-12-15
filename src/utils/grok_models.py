"""A model version that is gone fails LOUDLY and STOPS the run (owner, 2026-11-12).

xAI does not always refuse a retired model: it answers with another one (``grok-3-mini`` and
``grok-3-mini-fast`` are served by ``grok-4.3``, HTTP 200), or returns 404 (``grok-2-latest``).
Either way the pipeline would keep running on a model nobody chose - different answers, different
price, different cache keys - and the only trace was a warning. Now:

* every phase task starts with ``preflight``: each configured model must be in xAI's model list
  and must answer a 1-token request AS ITSELF;
* every answer is checked (``check_served``): live calls against the model that request asked
  for, batch results against the configured models; a 404 for a model is the same failure;
* a failure emits ``OBSERV grok.model_unavailable status=error`` (Slack + email via the
  phase2-complete topic) and an operator alert - once per model per process - and raises
  ``GrokModelUnavailable``.

``GrokModelUnavailable`` derives from ``BaseException`` ON PURPOSE (like ``KeyboardInterrupt``): the
extractors' fail-safe ``except Exception`` handlers must not turn it into "no entities found" -
it has to reach the phase and stop it. ``asyncio.gather(..., return_exceptions=True)`` returns it
as a result, so a gather must hand it on (``raise_if_unavailable``).
"""

from __future__ import annotations

import logging
import os
import re
import threading
from typing import Any, Dict, Iterable, Optional, Set
from src.utils.observe import observe, observe_warn_counted

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "grok-4.3"

# a dated release of the requested model: grok-4.3 answered as grok-4.3-0430 / grok-4.3-20260430
_DATED = re.compile(r"-\d{4}(?:\d{2}(?:\d{2})?)?")
# (requested, served/detail) already alerted in this process
_alerted: Set[tuple] = set()
_alert_lock = threading.Lock()
# set by the first stop: every later call in this process raises BEFORE touching the network (a
# thread pool's queued work would otherwise each make a billed call to the redirected model)
_stopped: Dict[str, Any] = {}


class GrokModelUnavailable(BaseException):
    """The requested model version is not served (retired, redirected or unknown). Stops the run:
    not an ``Exception``, so no fail-safe handler absorbs it. It is also the base of every other
    run-stopping Grok condition below, so the stop handling written for it (thread pools,
    ``asyncio.gather``, ``ensure_running``) stops for those too."""


class GrokUnreachable(GrokModelUnavailable):
    """Grok could not be reached after the shared client's retries: network, timeouts, xAI 5xx or
    429 (owner decision D8 and rule 3, 2026-11-18: retry, then stop - never count it as an answer).
    The phase exits ``stop_cause.EXIT_CONNECTIVITY``; the book is deferred and resumes when the
    network or xAI is back."""


class ServiceUnreachable(GrokUnreachable):
    """A REQUIRED external service is down (OpenSERP, owner decision D8c: stop the whole phase,
    stamp nothing, alert). Same exit and deferral as a Grok outage (connectivity)."""


class SearchDegraded(ServiceUnreachable):
    """OpenSERP answers, but its search engines do not (CAPTCHAs, an engine searching one word:
    ``search_answer``, owner 2026-12-12). Stops and defers like an OpenSERP outage; a caller that
    pauses and retries (the SQS worker) tells the two apart by this class."""


class GrokFundsExhausted(GrokModelUnavailable):
    """xAI refused for lack of credit (HTTP 402, or 403 naming credit), or the credit gate held a
    call over ``cost.budget_usd``. The phase exits ``stop_cause.EXIT_FUNDING``; the book is
    deferred and resumes after a top-up (or a budget raise)."""


class GrokGateMisconfigured(GrokFundsExhausted):
    """Credit gating is on but ``cost.budget_usd`` is unset or unreadable: no Grok call may be
    made, and waiting does not fix it. A kind of funding stop, so every handler of one (optional
    steps that skip, the OCR merge's stop alert) handles it too; a phase run exits
    ``stop_cause.EXIT_CONFIG`` instead of EXIT_FUNDING (``run_main`` catches it first) and the book
    is held for the operator (``config``) until the budget is set and it is resumed."""


TRANSIENT_STOP_SECONDS = 300


def transient_stop_class() -> Optional[type]:
    """The class of the transient stop in force (``stop_run``), or None."""
    with _alert_lock:
        rec = _stopped.get("transient")
    return rec.get("cls") if isinstance(rec, dict) else None


def clear_transient_stop() -> None:
    """Forget an outage or funding stop (a caller for which that Grok request was optional and
    that goes on without it). A missing model's stop is kept (it is recorded separately).
    """
    with _alert_lock:
        _stopped.pop("transient", None)


def stop_run(cls: type, where: str, detail: str, note: str = "") -> None:
    """Raise ``cls`` (an outage or funding stop) and make every later Grok call in this process
    raise it too, before touching the network (``ensure_running``), for TRANSIENT_STOP_SECONDS:
    queued work in a thread pool must not keep calling an unreachable or unfunded API, while a
    long-lived process (a warm Lambda, the OpenSERP worker) may call again later. Recorded apart
    from a missing model's stop, which is permanent and always wins. Logged once; the operator
    alert comes from the ECS wrapper's failure notice for the phase's exit code. ``note``: what
    the operator should check, when it is not the default funding / connectivity advice.
    """
    import time as _time

    with _alert_lock:
        first = "transient" not in _stopped
        if first:
            _stopped["transient"] = {
                "reason": f"{where}: {detail}",
                "cls": cls,
                "until": _time.time() + TRANSIENT_STOP_SECONDS,
            }
    if first:
        from src.utils.observe import observe_error

        # escalate=False: the ECS wrapper's "<phase> FAILED" notice for the exit code is the alert
        observe_error(
            "grok",
            "run_stopped",
            escalate=False,
            kind=cls.__name__,
            where=where,
            detail=detail[:200],
            note=note
            or (
                "Grok calls are stopped for this process: set cost.budget_usd (credit gating "
                "is on without a usable budget), then resume the book"
                if cls is GrokGateMisconfigured
                else "Grok calls are stopped for this process (funding or connectivity): top up "
                "at https://console.x.ai or restore the network; the book resumes on its own"
            ),
        )
    raise cls(f"{where}: {detail}")


class PreflightUnverified(RuntimeError):
    """The preflight could not verify a model (network, 429, 5xx, no model in the reply) - not
    proof it is gone: the caller proceeds, and every answer is still checked (``check_served``).
    """


def served_matches(requested: str, served: str) -> bool:
    """The answering model is the one requested, or a dated release of it (``grok-4.3`` answered
    by ``grok-4.3-0430``); ``-latest`` names whatever the latest dated release is. Another variant
    (``grok-4.3-mini``) is another model."""
    requested, served = (requested or "").strip(), (served or "").strip()
    base = requested[: -len("-latest")] if requested.endswith("-latest") else requested
    if served in (requested, base):
        return True
    return served.startswith(base) and bool(_DATED.fullmatch(served[len(base) :]))


def model_unavailable(requested: str, where: str, served: str = "", detail: str = ""):
    """Alert (OBSERV error + operator alert, once per model) and raise ``GrokModelUnavailable``."""
    from src.utils.observe import observe_error, publish_alert

    what = f"served by {served!r}" if served else (detail or "not available")
    note = (
        f"model {requested!r} is {what}: update config.yaml api.grok.model / model_map "
        "(src/utils/grok_models). The run is STOPPED - nothing was extracted with a model "
        "nobody chose."
    )
    # parallel chapters hit it together: alert once per model, stop every time
    with _alert_lock:
        first = (requested, served or detail) not in _alerted
        _alerted.add((requested, served or detail))
        _stopped.setdefault("reason", f"{where}: model {requested!r} is {what}")
    if first:
        observe_error(
            "grok",
            "model_unavailable",
            requested=requested,
            served=served or "-",
            where=where,
            note=note,
        )
        publish_alert(
            f"WWII Pipeline: Grok model {requested} unavailable - run stopped", note
        )
    raise GrokModelUnavailable(f"{where}: {note}")


# The ECS wrapper (the only process holding the xAI billing key) reads the balance during a run;
# under the floor it writes this file, and every Grok call of the phase - this process and any it
# starts - stops as out of funds (owner 2026-12-10: the floor holds for the whole run).
FUNDS_STOP_ENV = "GROK_FUNDS_STOP_FILE"


def _funds_stop_reason() -> str:
    """Why the wrapper stopped this run's Grok work ("" when it did not). Never raises: an
    unreadable stop file still stops (the wrapper only writes it to stop)."""
    path = os.environ.get(FUNDS_STOP_ENV, "")
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read(500).strip()
    except FileNotFoundError:
        return ""
    except OSError as e:
        text = f"the funds-stop file is unreadable ({type(e).__name__})"
    text = " ".join(text.split())  # one line, no control characters: it is logged
    return text or "the xAI credit balance is under the floor"


def ensure_running() -> None:
    """Raise ``GrokModelUnavailable`` (no network, no new alert) when this process already
    stopped on an unavailable model, and a funding stop when the ECS wrapper found the balance
    under the floor (``FUNDS_STOP_ENV``). Called before every Grok call."""
    reason = _stopped.get("reason")
    if reason:  # a missing model: permanent
        raise GrokModelUnavailable(f"stopped earlier - {reason}")
    transient = _stopped.get("transient")
    if transient:
        import time as _time

        if _time.time() < transient["until"]:
            raise transient["cls"](f"stopped earlier - {transient['reason']}")
        clear_transient_stop()  # expired: the floor is checked below before this call goes out
    funds = _funds_stop_reason()
    if funds:
        stop_run(GrokFundsExhausted, "credit_floor", funds)


def raise_if_unavailable(results: Iterable[Any]) -> None:
    """Re-raise the first ``GrokModelUnavailable`` among gathered results
    (``asyncio.gather(..., return_exceptions=True)`` returns it as a plain result - the run would
    otherwise go on). Call it once the completed work is saved."""
    for r in results:
        if isinstance(r, GrokModelUnavailable):
            raise r


def check_served(requested: str, result: Dict[str, Any], where: str) -> None:
    """A live answer must come from the model its request asked for."""
    served = str((result or {}).get("model") or "")
    if served and not served_matches(requested, served):
        model_unavailable(requested, where, served=served)


def is_model_missing(status: int, text: str) -> bool:
    """An HTTP 404 saying the requested MODEL does not exist (xAI: ``"code":"not-found"``,
    "The model X does not exist or your team ... does not have access to it")."""
    t = (text or "").lower()
    # the model name may hold dots (grok-4.3): match within the message, not up to a "."
    return status == 404 and bool(
        re.search(r"\bmodel\b.{0,200}?\b(does not exist|not found)\b", t, re.S)
    )


def check_batch_served(served: str, allowed: Iterable[str], where: str) -> None:
    """A batch result must come from one of the models the pipeline requests. LIMIT: a batch
    result does not say which model its request named, so an answer from the WRONG configured
    model passes here; the phase preflight is what checks each configured model answers as
    itself."""
    served = (served or "").strip()
    allowed = [m for m in allowed if m]
    if served and allowed and not any(served_matches(m, served) for m in allowed):
        model_unavailable(", ".join(sorted(set(allowed))), where, served=served)


def default_model(config: Optional[Dict[str, Any]] = None) -> str:
    """The pipeline's model: ``GROK_MODEL`` env over ``api.grok.model`` over ``DEFAULT_MODEL``."""
    if config is None:
        try:
            from src.utils.config import load_config

            config = load_config()
        except (
            Exception
        ) as exc:  # noqa: BLE001 - no config (e.g. a bare Lambda): the default
            observe_warn_counted(
                "grok_models",
                "default_model_config_unreadable",
                key=(type(exc).__name__,),
                note=f"config could not be loaded; using the built-in {DEFAULT_MODEL}, which may "
                "differ from api.grok.model: fix config.yaml (set GROK_MODEL to override)",
                error=str(exc)[:300],
                fallback=DEFAULT_MODEL,
            )
            config = {}
    grok = (config.get("api") or {}).get("grok") or {}
    env_model = os.getenv("GROK_MODEL")
    if env_model:
        _warn_env_override(env_model, grok.get("model") or DEFAULT_MODEL)
    return env_model or grok.get("model") or DEFAULT_MODEL


# (GROK_MODEL, config model) pairs already reported in this process: default_model runs per
# request, the warning must fire once
_override_reported: Set[tuple] = set()


def _warn_env_override(env_model: str, config_model: str) -> None:
    """``GROK_MODEL`` replacing a different ``api.grok.model`` is easy to miss (a stale value in a
    local ``.env`` asked a retired model, 2026-11-17): say so once per process. Never raises.
    """
    if env_model == config_model:
        return
    key = (env_model, config_model)
    with _alert_lock:
        if key in _override_reported:
            return
        _override_reported.add(key)
    from src.utils.observe import observe_warn

    observe_warn(
        "grok",
        "model_env_override",
        note=(
            "GROK_MODEL is set and replaces the model in config.yaml (api.grok.model); unset "
            "GROK_MODEL (check .env) unless this run must use another model"
        ),
        env_model=env_model,
        config_model=config_model,
    )


def configured_models(config: Optional[Dict[str, Any]] = None) -> Set[str]:
    """Every model the pipeline requests: the default and each ``api.grok.model_map`` value."""
    if config is None:
        from src.utils.config import load_config

        config = load_config()
    grok = (config.get("api") or {}).get("grok") or {}
    models = {default_model(config)}
    models |= {str(m) for m in (grok.get("model_map") or {}).values()}
    return {m for m in models if m}


def _listed_models(body: Dict[str, Any]) -> Set[str]:
    """Model ids and their aliases from xAI's model list."""
    listed: Set[str] = set()
    for m in body.get("models") or body.get("data") or []:
        listed.add(str(m.get("id") or ""))
        listed |= {str(a) for a in m.get("aliases") or []}
    return listed


def preflight(
    api_key: str,
    models: Iterable[str],
    timeout: float = 30.0,
    probed: Iterable[str] = (),
    config: Optional[Dict[str, Any]] = None,
) -> None:
    """Each model is listed by xAI AND answers a 1-token request as itself (a retired model may
    still be listed and silently redirected). ``probed``: models the caller already probed and
    checked (``check_served``) - list-checked only. Raises ``GrokModelUnavailable`` on the first
    that is gone; ``PreflightUnverified`` when it cannot tell; returns when every model is served.
    """
    import requests

    from src.grok_client import _gate_config, api_root, one_shot_chat, require_https

    # read once for every probe (the credit gate's settings)
    config = _gate_config(config)
    headers = {"Authorization": f"Bearer {api_key}"}
    list_url = f"{api_root(config)}/language-models"
    require_https(list_url, "the model list")
    resp = requests.get(list_url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    listed = _listed_models(resp.json())
    done = set(probed)
    for model in sorted(set(models)):
        if model not in listed:
            model_unavailable(model, "preflight", detail="not in xAI's model list")
        if model in done:
            continue
        probe = one_shot_chat(  # the credit gate holds the probe too
            api_key,
            model,
            [{"role": "user", "content": "hi"}],
            max_tokens=1,
            what=f"the preflight probe of {model}",
            config=config,
            timeout=timeout,
        )
        if is_model_missing(probe.status_code, probe.text):
            model_unavailable(model, "preflight", detail=f"HTTP {probe.status_code}")
        if probe.status_code != 200:
            raise PreflightUnverified(f"{model}: probe HTTP {probe.status_code}")
        reply = probe.json()
        if not reply.get("model"):
            raise PreflightUnverified(f"{model}: the reply names no model")
        check_served(model, reply, "preflight")
        observe(
            "grok",
            "model_preflight",
            status="ok",
            model=model,
        )

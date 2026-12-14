"""Which OpenSERP engines the pipeline asks, decided by a person (owner 2026-12-14).

The OpenSERP updater (scripts/openserp_updater/update.py) tests every engine daily, for text and
image searches, and writes a PROPOSAL row (``openserp_engines#proposal``) plus a report in S3
(``output/review/openserp_capabilities/<date>.md``); it alerts (Slack + email) when the proposal
changes. Nothing changes until a person runs::

    AWS_PROFILE=wwii CACHE_TABLE=dev-wwii-api-cache \\
        python3 scripts/approve_openserp_engines.py --go      # or --no-go

``--go`` copies the proposal's engine sets to the APPROVED row (``openserp_engines#approved``) and,
when the proposal carries a new OpenSERP build, moves ECR ``dev-latest`` to it (the updater's next
run restarts dev's OpenSERP when no Phase 3 task is running). ``--no-go`` marks the proposal
rejected: the same proposal is not alerted again.

Every OpenSERP request (``openserp_enrichment._live_search``: Phase 3 and the fill workers) sends
``engines=<approved set>`` for its kind (``search`` / ``image``). No approved row, an unreadable one
or an empty set for a kind: no ``engines`` parameter, so OpenSERP asks every engine it has enabled
(the behaviour before this module). The search cache key does not include the engines, so a change
of engines never re-sends a cached search.

Only an operator writes these rows: every task and Lambda role is denied ``openserp_engines#*``
writes (each deny list that protects ``rounds#*``, cloudformation/*.yaml); the updater role may
update the proposal row only. The proposal is data: on --go its candidate must be in ``REPO`` and be
the digest ECR holds under its version tag (``_check_candidate``).

Limit: the updater role keeps ``ecr:PutImage`` on the repository (it pushes the version tags and
moves ``dev-running``), and ECR has no IAM condition on the tag, so IAM alone does not stop that role
moving ``dev-latest``. The go / no-go is enforced by the updater's code; the build's untrusted
upstream code runs in a sandbox without the role's credentials (buildspec.yml blocks the credential
endpoints for containers).
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from src.utils.aws_clients import cache_table_or_none, get_dynamo_table
from src.utils.observe import observe, observe_warn_counted

APPROVED_KEY = "openserp_engines#approved"
PROPOSAL_KEY = (
    "openserp_engines#proposal"  # written by the updater (same literal in update.py)
)
KINDS = ("search", "image")
# OpenSERP's engines (openserp/<engine>/search.go Name()): an unknown name in a row is dropped
KNOWN_ENGINES = ("google", "bing", "duckduckgo", "ecosia", "yandex", "baidu")
REFRESH_S = 600  # an approval reaches a running task within this long

_lock = threading.Lock()
_state: Dict[str, Any] = {"at": 0.0, "engines": {}, "refused": {}}


def _table() -> Optional[Any]:
    """The cache table (CACHE_TABLE when set, as the operator scripts do), else the pipeline's."""
    name = os.environ.get("CACHE_TABLE", "").strip()
    if name:
        return get_dynamo_table(name)
    return cache_table_or_none()


def parse_engines(raw: Any) -> Dict[str, List[str]]:
    """``{kind: [engine, ...]}`` from a row's ``engines`` (a JSON string or a dict): known kinds and
    engines only, in the order given, without repeats."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, List[str]] = {}
    for kind in KINDS:
        names = raw.get(kind)
        if not isinstance(names, list):
            continue
        seen: List[str] = []
        for n in names:
            n = str(n).strip().lower()
            if n in KNOWN_ENGINES and n not in seen:
                seen.append(n)
        out[kind] = seen
    return out


def _read_approved() -> Dict[str, List[str]]:
    table = _table()
    if table is None:
        return {}
    item = table.get_item(Key={"cache_key": APPROVED_KEY}).get("Item") or {}
    return parse_engines(item.get("engines"))


def approved_engines(kind: str, now: Callable[[], float] = time.monotonic) -> str:
    """The approved engines for ``kind`` as OpenSERP's ``engines`` value ("google,bing"), or ""
    (none approved: OpenSERP asks all its enabled engines). Read at most every ``REFRESH_S``, by
    one thread (the others keep the current set meanwhile: a slow read never stalls the
    searches); a failed read keeps the last good set and is said (counted). Never raises.
    """
    with _lock:
        due = not _state["at"] or now() - _state["at"] >= REFRESH_S
        if due:
            _state["at"] = now()  # claimed: the other threads use the current set
        current = _state["engines"]
    if due:
        try:
            current = _read_approved()
            with _lock:
                _state["engines"] = current
        except Exception as e:  # noqa: BLE001 - said; the last good set stays
            observe_warn_counted(
                "openserp",
                "engines_unreadable",
                key=(type(e).__name__,),
                err=type(e).__name__,
                note=f"the approved engine row ({APPROVED_KEY}) could not be read: check "
                "the cache table and dynamodb:GetItem on the task role; the last good set "
                "(or all engines) is used meanwhile",
            )
    if _state["refused"].get(kind, -REFRESH_S) > now() - REFRESH_S:
        return (
            ""  # OpenSERP refused this set: all enabled engines until the next refresh
        )
    return ",".join(current.get(kind) or [])


def refuse(kind: str, now: Callable[[], float] = time.monotonic) -> None:
    """OpenSERP has none of ``kind``'s approved engines enabled: send no ``engines`` for it for
    ``REFRESH_S`` (one refused request per refresh, not one per search)."""
    with _lock:
        _state["refused"][kind] = now()


def forget() -> None:
    """Re-read the approved row on the next request (tests; a script that just changed it)."""
    with _lock:
        _state.update(at=0.0, engines={}, refused={})


# --- the operator's decision (scripts/approve_openserp_engines.py) ----------------------------


class DecisionError(Exception):
    """The decision was not recorded (nothing changed)."""


def read_proposal() -> Dict[str, Any]:
    """The updater's proposal row ({} when there is none)."""
    table = _table()
    if table is None:
        raise DecisionError(
            "CACHE_TABLE is not set: no table to read the proposal from"
        )
    return table.get_item(Key={"cache_key": PROPOSAL_KEY}).get("Item") or {}


REPO = "wwii-openserp"  # the only repository a decision may move dev-latest in


def _check_candidate(candidate: Dict[str, Any], ecr: Any) -> None:
    """The proposal row is data: its candidate must be in our repository, and its digest must be
    the one ECR holds under its version tag (the image the updater built and tested)."""
    if candidate.get("repo") != REPO:
        raise DecisionError(f"the candidate's repository is not {REPO}: {candidate!r}")
    digest, version = str(candidate.get("digest") or ""), str(
        candidate.get("version") or ""
    )
    if not digest.startswith("sha256:") or not version:
        raise DecisionError(
            f"the proposal's candidate has no image digest: {candidate!r}"
        )
    got = ecr.batch_get_image(
        repositoryName=REPO, imageIds=[{"imageTag": version}]
    ).get("images")
    held = (got or [{}])[0].get("imageId", {}).get("imageDigest", "")
    if held != digest:
        raise DecisionError(
            f"ECR {REPO}:{version} is {held[:19] or 'missing'}, not the tested {digest[:19]}"
        )


def _manifest(ecr: Any, image_id: Dict[str, str]) -> Optional[Dict[str, Any]]:
    got = ecr.batch_get_image(repositoryName=REPO, imageIds=[image_id]).get("images")
    return got[0] if got else None


def _tag(ecr: Any, image: Dict[str, Any], name: str) -> None:
    try:
        ecr.put_image(
            repositoryName=REPO,
            imageManifest=image["imageManifest"],
            imageTag=name,
            imageDigest=image["imageId"]["imageDigest"],
            **(
                {"imageManifestMediaType": image["imageManifestMediaType"]}
                if image.get("imageManifestMediaType")
                else {}
            ),
        )
    except ecr.exceptions.ImageAlreadyExistsException:
        pass


def _promote_candidate(candidate: Dict[str, Any], ecr: Any) -> str:
    """ECR: ``rollback-previous`` <- the current ``dev-latest``, then ``dev-latest`` <- the
    candidate. Idempotent: run again (a retried --go), ``dev-latest`` already is the candidate and
    ``rollback-previous`` is kept. Returns the digest ``rollback-previous`` holds."""
    digest = candidate["digest"]
    new = _manifest(ecr, {"imageDigest": digest})
    if not new:
        raise DecisionError(f"candidate image {digest[:19]} is no longer in ECR {REPO}")
    old = _manifest(ecr, {"imageTag": "dev-latest"})
    old_digest = (old or {}).get("imageId", {}).get("imageDigest", "")
    if old and old_digest != digest:
        _tag(ecr, old, "rollback-previous")
    else:  # already promoted (a retry): rollback-previous already holds the image before it
        kept = _manifest(ecr, {"imageTag": "rollback-previous"})
        old_digest = (kept or {}).get("imageId", {}).get("imageDigest", "")
    _tag(ecr, new, "dev-latest")
    return old_digest


def _pending_proposal(table: Any) -> Dict[str, Any]:
    prop = table.get_item(Key={"cache_key": PROPOSAL_KEY}).get("Item") or {}
    if prop.get("status") != "pending":
        raise DecisionError(
            f"no pending proposal (status: {prop.get('status') or 'none'}); the updater writes "
            "one when its daily test finds a change"
        )
    return prop


def _decision_writes(
    table: Any, prop: Dict[str, Any], go: bool, who: str, stamp: str
) -> List[Dict[str, Any]]:
    """The transaction: the proposal's status, only if it is still the one read (one the updater
    replaced meanwhile is never decided unseen), and on go the approved row."""

    def s(v: Any) -> Dict[str, str]:
        return {"S": str(v)}

    writes: List[Dict[str, Any]] = [
        {
            "Update": {
                "TableName": table.name,
                "Key": {"cache_key": s(PROPOSAL_KEY)},
                "UpdateExpression": "SET #s = :s, decided_by = :w, decided_at = :t",
                "ConditionExpression": "fingerprint = :fp AND #s = :pending",
                "ExpressionAttributeNames": {"#s": "status"},
                "ExpressionAttributeValues": {
                    ":s": s("approved" if go else "rejected"),
                    ":w": s(who[:80]),
                    ":t": s(stamp),
                    ":fp": s(prop.get("fingerprint") or ""),
                    ":pending": s("pending"),
                },
            }
        }
    ]
    if go:
        engines = parse_engines(prop.get("engines"))
        item = {
            "cache_key": APPROVED_KEY,
            "engines": json.dumps(engines),
            "fingerprint": prop.get("fingerprint") or "",
            "approved_by": who[:80],
            "approved_at": stamp,
            "report": prop.get("report") or "",
        }
        writes.append(
            {
                "Put": {
                    "TableName": table.name,
                    "Item": {k: s(v) for k, v in item.items()},
                }
            }
        )
    return writes


def _go_image(
    table: Any, engines: Dict[str, List[str]], candidate: Dict[str, Any], ecr: Any
) -> Optional[str]:
    """Before a go is recorded: refuse a proposal with no engine for a kind; move ``dev-latest``
    to a checked candidate. Returns what ``rollback-previous`` holds (None: no candidate).
    """
    if not all(engines.get(k) for k in KINDS):
        raise DecisionError(
            "the proposal has no working engine for "
            + ", ".join(k for k in KINDS if not engines.get(k))
            + "; --go would leave that kind to every enabled engine. Use --no-go and see the "
            "report"
        )
    if not candidate:
        return None
    if ecr is None:
        import boto3

        ecr = boto3.client("ecr")
    _check_candidate(candidate, ecr)
    _pending_proposal(table)  # still pending just before ECR moves
    return _promote_candidate(candidate, ecr)


def decide(go: bool, who: str, ecr: Any = None) -> Dict[str, Any]:
    """Record a person's go / no-go on the pending proposal. ``go``: the candidate image (if any,
    checked: ``_check_candidate``) becomes ``dev-latest`` first (idempotent), then one transaction
    marks the proposal decided and writes the approved row. A proposal with no engine for a kind
    is refused on go. Returns what was done."""
    table = _table()
    if table is None:
        raise DecisionError(
            "CACHE_TABLE is not set: no table to record the decision in"
        )
    prop = _pending_proposal(table)
    engines = parse_engines(prop.get("engines"))
    candidate = json.loads(prop.get("candidate") or "{}")
    done: Dict[str, Any] = {
        "fingerprint": prop.get("fingerprint") or "",
        "engines": engines,
        "candidate": candidate,
    }
    if go:
        rolled = _go_image(table, engines, candidate, ecr)
        if rolled is not None:
            done["rolled_back_from"] = rolled
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        table.meta.client.transact_write_items(
            TransactItems=_decision_writes(table, prop, go, who, stamp)
        )
    except Exception as e:  # noqa: BLE001 - said with what did and did not change
        moved = (
            f" ECR dev-latest WAS moved to the candidate (undo: retag rollback-previous "
            f"{done['rolled_back_from'][:19]} as dev-latest);"
            if "rolled_back_from" in done
            else ""
        )
        raise DecisionError(
            f"the decision was not recorded ({type(e).__name__}: the proposal may have been "
            f"replaced since it was read).{moved} Re-read it with --show and decide again"
        ) from e
    forget()
    _say_decided(go, done, who)
    return done


def _say_decided(go: bool, done: Dict[str, Any], who: str) -> None:
    engines, candidate = done["engines"], done["candidate"]
    observe(
        "openserp",
        "engines_decided",
        decision="go" if go else "no-go",
        fingerprint=done["fingerprint"],
        search=",".join(engines.get("search", [])) or "-",
        image=",".join(engines.get("image", [])) or "-",
        candidate=str(candidate.get("version") or "-"),
        by=who[:40],
    )

#!/usr/bin/env python3
"""Static audit: every AWS API call each Lambda can make, checked against its IAM role.

Offline (no AWS call, no credentials): reads ``cloudformation/*.yaml`` and the repo's Python source.
For each ``AWS::Lambda::Function`` it takes the Handler, computes the static import closure of repo
modules (lazy imports inside functions included, so it over-approximates), finds the AWS SDK calls
in every closure module by AST, maps each to an IAM action and checks it against the function's
role (Allow actions with wildcards, AWS managed policies, Deny statements).

How a call is found (see docs/current/LAMBDA_API_AUDIT.md for the limits):
  * exact: the receiver's type is known: ``boto3.client("svc")`` / ``boto3.resource("dynamodb")``
    / ``.Table()``, a variable, ``self.attr`` or module global assigned from one, or a repo helper
    whose return value is one (``get_s3``, ``get_dynamo_table``, ``_sns_client``...; inferred from
    the helper's ``return`` statements, across modules).
  * heuristic: the receiver is a parameter/attribute whose NAME says what it is (``s3``, ``table``,
    ``sns_client``...), or its type is unknown and the method name exists in exactly one AWS service
    (``.get_object(``, ``.run_task(``...).

Method names are validated against the botocore service model, so ``sns.append`` is not a call.
Resource-level checks (ARNs, key prefixes, conditions) are NOT done: action level only.

Usage:  python -m scripts.lambda_api_audit [--out docs/current/LAMBDA_API_AUDIT.md] [--check]
Exit:   0, or 1 with ``--check`` when an action is MISSING and not in ``ALLOWLIST``.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import functools
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, NamedTuple, Optional, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml  # noqa: E402
from botocore import xform_name  # noqa: E402
from botocore.loaders import Loader  # noqa: E402

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
CFN_DIR = ROOT / "cloudformation"
DEFAULT_OUT = ROOT / "docs" / "current" / "LAMBDA_API_AUDIT.md"

# Services the fallback "method name belongs to exactly one service" rule knows about.
FALLBACK_SERVICES = (
    "s3",
    "dynamodb",
    "sns",
    "sqs",
    "ecs",
    "ec2",
    "batch",
    "lambda",
    "secretsmanager",
    "stepfunctions",
    "scheduler",
    "service-quotas",
    "ce",
    "pricing",
    "events",
    "logs",
    "cloudformation",
)
# boto3 service name -> IAM action prefix, where they differ.
IAM_PREFIX = {
    "stepfunctions": "states",
    "service-quotas": "servicequotas",
    "logs": "logs",
}
# S3 client method -> IAM actions (S3 authorizes on API-specific names, not the method name).
S3_ACTIONS: Dict[str, Tuple[str, ...]] = {
    "head_object": ("GetObject",),
    "head_bucket": ("ListBucket",),
    "list_objects": ("ListBucket",),
    "list_objects_v2": ("ListBucket",),
    "list_object_versions": ("ListBucketVersions",),
    "list_multipart_uploads": ("ListBucketMultipartUploads",),
    "list_parts": ("ListMultipartUploadParts",),
    "copy_object": ("GetObject", "PutObject"),
    "copy": ("GetObject", "PutObject"),
    "upload_part_copy": ("GetObject", "PutObject"),
    "upload_file": ("PutObject",),
    "upload_fileobj": ("PutObject",),
    "create_multipart_upload": ("PutObject",),
    "upload_part": ("PutObject",),
    "complete_multipart_upload": ("PutObject",),
    "download_file": ("GetObject",),
    "download_fileobj": ("GetObject",),
    "get_object_attributes": ("GetObject",),
    "select_object_content": ("GetObject",),
    "delete_objects": ("DeleteObject",),
    "put_bucket_notification_configuration": ("PutBucketNotification",),
    "get_bucket_notification_configuration": ("GetBucketNotification",),
}
# Other clients whose method name is not the IAM action name.
OTHER_ACTIONS: Dict[Tuple[str, str], Tuple[str, ...]] = {
    ("lambda", "invoke"): ("InvokeFunction",),
    ("lambda", "invoke_async"): ("InvokeFunction",),
}
# DynamoDB ``Table`` resource methods -> actions (the rest map by name via the client model).
TABLE_ACTIONS: Dict[str, Tuple[str, ...]] = {
    "get_item": ("GetItem",),
    "put_item": ("PutItem",),
    "update_item": ("UpdateItem",),
    "delete_item": ("DeleteItem",),
    "query": ("Query",),
    "scan": ("Scan",),
    "batch_writer": ("BatchWriteItem",),
    "batch_get_item": ("BatchGetItem",),
    "load": ("DescribeTable",),
    "reload": ("DescribeTable",),
}
# Waiter -> the API it polls, when botocore's waiter model is not available.
WAITER_FALLBACK = {"nat_gateway_available": ("ec2", "DescribeNatGateways")}
# Variable / parameter / attribute names that say what an untyped value is (leading ``_`` ignored).
NAME_HINTS: Dict[str, str] = {
    "s3": "c:s3",
    "s3_client": "c:s3",
    "s3c": "c:s3",
    "table": "t",
    "ddb_table": "t",
    "dynamo_table": "t",
    "cache_table": "t",
    "ddb": "t",
    "dynamo": "t",
    "sns": "c:sns",
    "sns_client": "c:sns",
    "sqs": "c:sqs",
    "ecs": "c:ecs",
    "ecs_client": "c:ecs",
    "ec2": "c:ec2",
    "ec2_client": "c:ec2",
    "batch": "c:batch",
    "batch_client": "c:batch",
    "lam": "c:lambda",
    "lambda_client": "c:lambda",
    "sm": "c:secretsmanager",
    "secrets": "c:secretsmanager",
    "sfn": "c:stepfunctions",
    "scheduler": "c:scheduler",
    "pricing": "c:pricing",
    "ce": "c:ce",
    "sq": "c:service-quotas",
}
# Single-word operation names too generic to identify a service on an untyped receiver.
FALLBACK_SINGLE_WORDS = {"publish", "invoke"}
# Methods defined by boto3 itself (not in the service model) that are not API calls.
NON_API_METHODS = {
    "get_paginator",
    "get_waiter",
    "can_paginate",
    "close",
    "generate_presigned_url",
    "generate_presigned_post",
    "meta",
    "exceptions",
}

BASIC_LOGS = ("logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents")
MANAGED_POLICIES: Dict[str, Tuple[str, ...]] = {
    "AWSLambdaBasicExecutionRole": BASIC_LOGS,
    "AWSLambdaVPCAccessExecutionRole": BASIC_LOGS
    + (
        "ec2:CreateNetworkInterface",
        "ec2:DescribeNetworkInterfaces",
        "ec2:DescribeSubnets",
        "ec2:DeleteNetworkInterface",
        "ec2:AssignPrivateIpAddresses",
        "ec2:UnassignPrivateIpAddresses",
    ),
}

# (function logical id, "svc:Action") -> (the only file the call is found in, why it cannot run).
# Each entry was verified by reading the code (see the reason). The audit treats a pair as allowed
# ONLY while every call site for it is in that file, and the test fails on a stale entry (call no
# longer found, or now allowed by the role), so the list cannot rot silently.
_CLEAR = (
    "src/utils/cache_backend.py",
    "DynamoCacheBackend.clear is found only through the method-name over-approximation (a "
    "`.clear()` on a list/dict/set/Event somewhere in the closure). No Lambda calls it: the only "
    "cache-backend `.clear()` is the operator script scripts/cleanup_book_cache.py, which is in "
    "no Lambda's closure; every other `.clear()` in src/ and lambda_handlers/ is on a local "
    "container (grep checked), and the cache-backend consumers (grok_client) call "
    "get/set/in/pop only.",
)
_POP = (
    "src/utils/cache_backend.py",
    "DynamoCacheBackend.pop is found only through the `.pop(` over-approximation (`groups.pop(i)` "
    "etc. in the handler). The handler imports src.grok_client only transitively (src.extraction."
    "people top-level import); no GrokClient / create_cache_backend unit is reachable (Reach "
    "shows only the module top level of src.grok_client), and neither handler mentions grok, "
    "GrokClient or a cache backend, so no DynamoCacheBackend instance exists in this Lambda.",
)
ALLOWLIST: Dict[Tuple[str, str], Tuple[str, str]] = {
    ("TriggerFunction", "dynamodb:BatchWriteItem"): _CLEAR,
    ("OcrMergeFunction", "dynamodb:BatchWriteItem"): _CLEAR,
    ("OcrMergeFunction", "dynamodb:Scan"): _CLEAR,
    ("UrlReviewUIFunction", "dynamodb:BatchWriteItem"): _CLEAR,
    ("DedupUIFunction", "dynamodb:DeleteItem"): _POP,
    ("MdReviewUIFunction", "dynamodb:DeleteItem"): _POP,
}

Typed = Optional[
    Tuple[Any, bool]
]  # (type, exact); type: "c:<svc>", "r:<svc>", "t", ("tuple", ...)


class Finding(NamedTuple):
    """One SDK call site."""

    service: str
    action: str
    path: str
    line: int
    exact: bool

    @property
    def key(self) -> str:
        return f"{IAM_PREFIX.get(self.service, self.service)}:{self.action}"


# ---------------------------------------------------------------------------------------------
# botocore models (offline data shipped with botocore)
# ---------------------------------------------------------------------------------------------
_LOADER = Loader()


@functools.lru_cache(maxsize=None)
def operations(service: str) -> Dict[str, str]:
    """``{python method name: operation name}`` of ``service``; ``{}`` when botocore lacks it."""
    try:
        model = _LOADER.load_service_model(service, "service-2")
    except (
        Exception
    ):  # noqa: BLE001  (UnknownServiceError: the service is just unmodelled)
        logger.warning(
            "no botocore model for service %r: method names unchecked", service
        )
        return {}
    return {xform_name(op): op for op in model["operations"]}


@functools.lru_cache(maxsize=None)
def waiter_operation(service: str, waiter: str) -> Optional[str]:
    """The API operation a waiter polls (botocore waiter model), or None."""
    try:
        model = _LOADER.load_service_model(service, "waiters-2")
        return str(model["waiters"][_camel(waiter)]["operation"])
    except Exception:  # noqa: BLE001
        fallback = WAITER_FALLBACK.get(waiter)
        return fallback[1] if fallback and fallback[0] == service else None


def _camel(snake: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in snake.split("_"))


@functools.lru_cache(maxsize=None)
def fallback_methods() -> Dict[str, Tuple[str, Tuple[str, ...]]]:
    """Method names that identify one service on an untyped receiver: ``{method: (svc, actions)}``."""
    seen: Dict[str, List[str]] = {}
    for svc in FALLBACK_SERVICES:
        for method in operations(svc):
            seen.setdefault(method, []).append(svc)
    out: Dict[str, Tuple[str, Tuple[str, ...]]] = {}
    for method, svcs in seen.items():
        if len(svcs) == 1 and _specific_enough(method):
            out[method] = (svcs[0], client_actions(svcs[0], method))
    for method in S3_ACTIONS:
        if method not in {"copy"}:
            out[method] = ("s3", client_actions("s3", method))
    out["batch_writer"] = ("dynamodb", ("BatchWriteItem",))
    return out


def _specific_enough(method: str) -> bool:
    return "_" in method or method in FALLBACK_SINGLE_WORDS


def client_actions(service: str, method: str) -> Tuple[str, ...]:
    """IAM action names (without prefix) for ``client.<method>``; () when it is no API call."""
    if service == "s3" and method in S3_ACTIONS:
        return S3_ACTIONS[method]
    if (service, method) in OTHER_ACTIONS:
        return OTHER_ACTIONS[(service, method)]
    op = operations(service).get(method)
    return (op,) if op else ()


# ---------------------------------------------------------------------------------------------
# Repo modules, imports, closure
# ---------------------------------------------------------------------------------------------
class RepoIndex:
    """Dotted-module lookup, per-module analyzers and import closures."""

    def __init__(self, root: Path = ROOT) -> None:
        self.root = root
        self._analyzers: Dict[str, Optional["ModuleAnalyzer"]] = {}

    def module_file(self, dotted: str) -> Optional[Path]:
        base = self.root.joinpath(*dotted.split("."))
        for cand in (base.with_suffix(".py"), base / "__init__.py"):
            if cand.is_file():
                return cand
        return None

    def analyzer(self, dotted: str) -> Optional["ModuleAnalyzer"]:
        if dotted not in self._analyzers:
            path = self.module_file(dotted)
            self._analyzers[dotted] = (
                ModuleAnalyzer(self, dotted, path.read_text(encoding="utf-8"), path)
                if path
                else None
            )
        return self._analyzers[dotted]

    def closure(self, start: str) -> List[str]:
        """``start`` and every repo module it can import (transitively), sorted."""
        seen: Set[str] = set()
        todo = [start]
        while todo:
            mod = todo.pop()
            if mod in seen:
                continue
            analyzer = self.analyzer(mod)
            if analyzer is None:
                continue
            seen.add(mod)
            todo.extend(analyzer.repo_imports - seen)
        return sorted(seen)


def _parents(dotted: str) -> Iterator[str]:
    parts = dotted.split(".")
    for i in range(1, len(parts)):
        yield ".".join(parts[:i])


def iter_own_nodes(
    stmts: Iterable[ast.AST], skip_defs: bool = True
) -> Iterator[ast.AST]:
    """Walk ``stmts`` without descending into function bodies (class bodies are walked)."""
    stack = [
        n
        for n in stmts
        if not (skip_defs and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
    ]
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if skip_defs and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            stack.append(child)


class Scope:
    """Typed names of one function (or of the module's top level)."""

    def __init__(self, parent: Optional["Scope"] = None) -> None:
        self.names: Dict[str, Typed] = {}
        self.parent = parent

    def lookup(self, name: str) -> Typed:
        if self.names.get(name):
            return self.names[name]
        return self.parent.lookup(name) if self.parent else None


class ModuleAnalyzer:
    """Imports, typed names and SDK call sites of one module (or one inline Lambda source)."""

    def __init__(
        self, index: RepoIndex, name: str, source: str, path: Path | str
    ) -> None:
        self.index = index
        self.name = name
        self.path = path
        try:
            self.relpath = str(Path(path).relative_to(index.root))
        except ValueError:
            self.relpath = str(path)
        self.tree = ast.parse(source)
        self.is_package = Path(path).name == "__init__.py"
        self.alias: Dict[str, Tuple[str, Optional[str]]] = {}
        self.repo_imports: Set[str] = set()
        self._collect_imports()
        self.defs: Dict[str, List[ast.AST]] = {}
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.defs.setdefault(node.name, []).append(node)
        self.attrs: Dict[str, Typed] = {}
        self._scopes: Dict[int, Scope] = {}
        self._returns: Dict[str, Typed] = {}
        self._active: Set[str] = set()
        self._module_scope: Optional[Scope] = None
        self._units: Dict[int, ast.AST] = {}
        self._dunders: Optional[Dict[str, List[int]]] = None
        self._unit_findings: Dict[int, List[Finding]] = {}

    # -- imports ---------------------------------------------------------------------------
    def _add_repo(self, dotted: str) -> bool:
        if self.index.module_file(dotted) is None:
            return False
        self.repo_imports.add(dotted)
        self.repo_imports.update(
            p for p in _parents(dotted) if self.index.module_file(p)
        )
        return True

    def _base_of(self, node: ast.ImportFrom) -> str:
        if not node.level:
            return node.module or ""
        pkg = self.name.split(".")
        pkg = pkg if self.is_package else pkg[:-1]
        pkg = pkg[: len(pkg) - (node.level - 1)]
        return ".".join(pkg + ([node.module] if node.module else []))

    def _import_node(self, node: ast.AST) -> List[str]:
        """Record the aliases of an import statement; return the repo modules it loads."""
        if isinstance(node, ast.Import):
            return self._import_plain(node)
        if isinstance(node, ast.ImportFrom):
            return self._import_from(node)
        if isinstance(node, ast.Call) and _is_import_module(node):
            target = str(node.args[0].value)  # type: ignore[attr-defined]
            return [target] if self._add_repo(target) else []
        return []

    def _import_plain(self, node: ast.Import) -> List[str]:
        loaded = [a.name for a in node.names if self._add_repo(a.name)]
        for a in node.names:
            if a.asname and a.name in loaded:
                self.alias[a.asname] = (a.name, None)
        return loaded

    def _import_from(self, node: ast.ImportFrom) -> List[str]:
        loaded: List[str] = []
        base = self._base_of(node)
        for a in node.names:
            local = a.asname or a.name
            if self._add_repo(f"{base}.{a.name}"):
                self.alias[local] = (f"{base}.{a.name}", None)
                loaded.append(f"{base}.{a.name}")
            elif self._add_repo(base):
                self.alias[local] = (base, a.name)
                loaded.append(base)
        return loaded

    def _collect_imports(self) -> None:
        for node in ast.walk(self.tree):
            self._import_node(node)

    # -- typing ----------------------------------------------------------------------------
    def type_of(self, node: Optional[ast.AST], scope: Scope) -> Typed:
        if node is None:
            return None
        handler = getattr(self, f"_t_{type(node).__name__}", None)
        return handler(node, scope) if handler else None

    @staticmethod
    def _hint(name: str) -> Typed:
        hint = NAME_HINTS.get(name.lstrip("_").lower())
        return (hint, False) if hint else None

    def _t_Name(self, node: ast.Name, scope: Scope) -> Typed:  # noqa: N802
        return scope.lookup(node.id) or self._hint(node.id)

    def _t_Attribute(self, node: ast.Attribute, scope: Scope) -> Typed:  # noqa: N802
        return self.attrs.get(node.attr) or self._hint(node.attr)

    def _t_BoolOp(self, node: ast.BoolOp, scope: Scope) -> Typed:  # noqa: N802
        return next(
            (t for t in (self.type_of(v, scope) for v in node.values) if t), None
        )

    def _t_IfExp(self, node: ast.IfExp, scope: Scope) -> Typed:  # noqa: N802
        return self.type_of(node.body, scope) or self.type_of(node.orelse, scope)

    def _t_Await(self, node: ast.Await, scope: Scope) -> Typed:  # noqa: N802
        return self.type_of(node.value, scope)

    def _t_Tuple(self, node: ast.Tuple, scope: Scope) -> Typed:  # noqa: N802
        items = [self.type_of(e, scope) for e in node.elts]
        return (("tuple", *items), True) if any(items) else None

    def _t_Subscript(self, node: ast.Subscript, scope: Scope) -> Typed:  # noqa: N802
        base = self.type_of(node.value, scope)
        idx = node.slice
        if base and isinstance(base[0], tuple) and isinstance(idx, ast.Constant):
            items = base[0][1:]
            if isinstance(idx.value, int) and -len(items) <= idx.value < len(items):
                return items[idx.value]
        return None

    def _t_Call(self, node: ast.Call, scope: Scope) -> Typed:  # noqa: N802
        made = _sdk_constructor(node)
        if made:
            return made
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "Table":
            base = self.type_of(func.value, scope)
            return ("t", base[1]) if base and base[0] == "r:dynamodb" else None
        target = self._callee(func)
        return target[0].return_type(target[1]) if target else None

    def _callee(self, func: ast.AST) -> Optional[Tuple["ModuleAnalyzer", str]]:
        if isinstance(func, ast.Name):
            return self._callee_name(func.id)
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            owner = func.value.id
            if owner in ("self", "cls") and func.attr in self.defs:
                return self, func.attr
            mod = self.alias.get(owner)
            other = self.index.analyzer(mod[0]) if mod and mod[1] is None else None
            return (other, func.attr) if other else None
        return None

    def _callee_name(self, name: str) -> Optional[Tuple["ModuleAnalyzer", str]]:
        if name in self.defs:
            return self, name
        mod = self.alias.get(name)
        other = self.index.analyzer(mod[0]) if mod and mod[1] else None
        return (other, mod[1]) if other and mod and mod[1] else None

    def return_type(self, name: str) -> Typed:
        """Type of what function ``name`` of this module returns (first typed ``return``)."""
        if name in self._returns:
            return self._returns[name]
        if name in self._active:
            return None
        self._active.add(name)
        found: Typed = None
        for fn in self.defs.get(name, []):
            scope = self.scope_for(fn)
            for node in iter_own_nodes(fn.body):  # type: ignore[attr-defined]
                if isinstance(node, ast.Return) and node.value is not None:
                    found = found or self.type_of(node.value, scope)
        self._active.discard(name)
        self._returns[name] = found
        return found

    # -- scopes ----------------------------------------------------------------------------
    def module_scope(self) -> Scope:
        if self._module_scope is None:
            scope = Scope()
            self._module_scope = scope
            for _ in range(2):
                self._assign_pass(scope, iter_own_nodes(self.tree.body))
        return self._module_scope

    def scope_for(self, fn: ast.AST) -> Scope:
        if id(fn) not in self._scopes:
            scope = Scope(self.module_scope())
            self._scopes[id(fn)] = scope
            args = fn.args  # type: ignore[attr-defined]
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                typed = self._hint(arg.arg)
                if typed:
                    scope.names[arg.arg] = typed
            for _ in range(2):
                self._assign_pass(scope, ast.walk(fn))
        return self._scopes[id(fn)]

    def _assign_pass(self, scope: Scope, nodes: Iterable[ast.AST]) -> None:
        for node in list(nodes):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    self._bind(target, self.type_of(node.value, scope), scope)
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value:
                self._bind(node.target, self.type_of(node.value, scope), scope)

    def _bind(self, target: ast.AST, typed: Typed, scope: Scope) -> None:
        if typed is None:
            return
        if isinstance(target, ast.Name):
            scope.names.setdefault(target.id, typed)
        elif isinstance(target, ast.Attribute):
            self.attrs.setdefault(target.attr, typed)
        elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(typed[0], tuple):
            for sub, item in zip(target.elts, typed[0][1:]):
                self._bind(sub, item, scope)

    def top_level_functions(self) -> Iterator[ast.AST]:
        stack: List[ast.AST] = [self.tree]
        while stack:
            node = stack.pop()
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield child
                elif isinstance(child, ast.ClassDef):
                    stack.append(child)

    # -- units: the module's top level (lineno 0) and each function / method ---------------------
    def _prepare(self) -> None:
        """Build every scope once so ``self.x`` attributes are known before any call is typed."""
        if self._units:
            return
        self._units[0] = self.tree
        for fn in self.top_level_functions():
            self._units[fn.lineno] = fn  # type: ignore[attr-defined]
            self.scope_for(fn)
        self.module_scope()

    def unit_ids(self) -> List[int]:
        self._prepare()
        return sorted(self._units)

    def _unit_nodes(self, lineno: int) -> Iterable[ast.AST]:
        node = self._units[lineno]
        return iter_own_nodes(self.tree.body) if lineno == 0 else ast.walk(node)

    def unit_findings(self, lineno: int) -> List[Finding]:
        self._prepare()
        if lineno not in self._unit_findings:
            node = self._units[lineno]
            scope = self.module_scope() if lineno == 0 else self.scope_for(node)
            self._unit_findings[lineno] = list(
                self._calls_in(self._unit_nodes(lineno), scope)
            )
        return self._unit_findings[lineno]

    def unit_refs(
        self, lineno: int
    ) -> Tuple[List[str], List[Tuple[Optional[str], str]]]:
        """``(repo modules the unit imports, [(owner name or None, referenced name)])``."""
        self._prepare()
        imports: List[str] = []
        refs: List[Tuple[Optional[str], str]] = []
        for node in self._unit_nodes(lineno):
            imports.extend(self._import_node(node))
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                refs.append((None, node.id))
            elif isinstance(node, ast.Attribute):
                owner = node.value.id if isinstance(node.value, ast.Name) else ""
                refs.append((owner, node.attr))
        return imports, refs

    def class_dunders(self, name: str) -> List[int]:
        """Line numbers of the dunder methods of class ``name`` (run when it is instantiated)."""
        self._prepare()
        if self._dunders is None:
            self._dunders = {}
            for cls in ast.walk(self.tree):
                if isinstance(cls, ast.ClassDef):
                    self._dunders.setdefault(cls.name, []).extend(
                        n.lineno
                        for n in cls.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and n.name.startswith("__")
                        and n.lineno in self._units
                    )
        return self._dunders.get(name, [])

    def def_lines(self, name: str) -> List[int]:
        self._prepare()
        return [n.lineno for n in self.defs.get(name, []) if n.lineno in self._units]  # type: ignore[attr-defined]

    def findings(self) -> List[Finding]:
        """Every call site of the module (all units)."""
        return [f for lineno in self.unit_ids() for f in self.unit_findings(lineno)]

    def _calls_in(self, nodes: Iterable[ast.AST], scope: Scope) -> Iterator[Finding]:
        for node in nodes:
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                yield from self._call_findings(node, scope)

    def _call_findings(self, node: ast.Call, scope: Scope) -> Iterator[Finding]:
        func = node.func
        assert isinstance(func, ast.Attribute)
        recv = self.type_of(func.value, scope)
        if recv is not None and isinstance(recv[0], str):
            pairs = self._typed_actions(recv[0], func.attr, node)
            exact = recv[1]
        elif (
            recv is None
            and func.attr not in self.defs
            and func.attr in fallback_methods()
        ):
            svc, actions = fallback_methods()[func.attr]
            pairs = [(svc, a) for a in actions]
            exact = False
        else:
            return
        for svc, action in pairs:
            yield Finding(svc, action, self.relpath, node.lineno, exact)

    def _typed_actions(
        self, rtype: str, method: str, call: ast.Call
    ) -> List[Tuple[str, str]]:
        if rtype == "t":
            return [("dynamodb", a) for a in TABLE_ACTIONS.get(method, ())]
        if not rtype.startswith("c:"):
            return []
        svc = rtype[2:]
        arg = _const_str(call.args[0]) if call.args else None
        if method in ("get_paginator", "get_waiter"):
            return _named_op_actions(svc, method, arg)
        if method in NON_API_METHODS:
            return []
        return [(svc, a) for a in client_actions(svc, method)]


def _named_op_actions(
    svc: str, method: str, name: Optional[str]
) -> List[Tuple[str, str]]:
    """``get_paginator("list_objects_v2")`` / ``get_waiter("nat_gateway_available")``."""
    if not name:
        return []
    if method == "get_paginator":
        return [(svc, a) for a in client_actions(svc, name)]
    op = waiter_operation(svc, name)
    return [(svc, op)] if op else []


def _const_str(node: ast.AST) -> Optional[str]:
    return (
        node.value
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        else None
    )


def _is_import_module(node: ast.Call) -> bool:
    f = node.func
    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
    return (
        name in ("import_module", "__import__")
        and bool(node.args)
        and bool(_const_str(node.args[0]))
    )


def _sdk_constructor(node: ast.Call) -> Typed:
    """``X.client("svc", ...)`` / ``X.resource("svc", ...)`` -> ("c:svc"|"r:svc", exact)."""
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr in ("client", "resource")):
        return None
    svc = _const_str(node.args[0]) if node.args else None
    for kw in node.keywords:
        if kw.arg == "service_name":
            svc = _const_str(kw.value)
    if not svc:
        return None
    return (f"{func.attr[0]}:{svc}", True)


class Reach:
    """Function-level reachability from a handler: which units (module top levels, functions,
    methods) can run, following imports (lazy ones when their function is reached), direct calls,
    references (callbacks) and, for ``obj.method`` on an unknown ``obj``, every def of that name in
    a loaded module (over-approximation)."""

    def __init__(self, index: RepoIndex) -> None:
        self.index = index
        self.units: Set[Tuple[str, int]] = set()
        self.loaded: Set[str] = set()
        self.loose: Set[str] = set()
        self._todo: List[Tuple[str, int]] = []
        self.via: Dict[Tuple[str, int], str] = (
            {}
        )  # unit -> what reached it (for debugging)
        self._current = "handler"

    def _add(self, module: str, lineno: int, via: str = "") -> None:
        if (module, lineno) not in self.units:
            self.units.add((module, lineno))
            self.via[(module, lineno)] = via or self._current
            self._todo.append((module, lineno))

    def load(self, module: str) -> None:
        if module in self.loaded or self.index.analyzer(module) is None:
            return
        self.loaded.add(module)
        for parent in _parents(module):
            self.load(parent)
        self._add(module, 0)

    def run(self, module: str, func: str) -> None:
        self.load(module)
        analyzer = self.index.analyzer(module)
        for lineno in analyzer.def_lines(func) if analyzer else []:
            self._add(module, lineno)
        while True:
            while self._todo:
                self._process(*self._todo.pop())
            if not self._expand_loose():
                return

    def _expand_loose(self) -> bool:
        before = len(self.units)
        for module in list(self.loaded):
            analyzer = self.index.analyzer(module)
            for name in self.loose:
                for lineno in analyzer.def_lines(name) if analyzer else []:
                    self._add(module, lineno, f"loose .{name}")
        return len(self.units) != before

    def _process(self, module: str, lineno: int) -> None:
        self._current = f"{module}:{lineno}"
        analyzer = self.index.analyzer(module)
        if analyzer is None:
            return
        imports, refs = analyzer.unit_refs(lineno)
        for imp in imports:
            self.load(imp)
        for owner, name in refs:
            self._resolve(analyzer, owner, name)

    def _target(self, analyzer: ModuleAnalyzer, module: str, name: str) -> None:
        other = self.index.analyzer(module)
        if other is None:
            return
        self.load(module)
        for lineno in other.def_lines(name) + other.class_dunders(name):
            self._add(module, lineno)

    def _resolve(
        self, analyzer: ModuleAnalyzer, owner: Optional[str], name: str
    ) -> None:
        if owner is None:
            self._resolve_name(analyzer, name)
        elif not name.startswith(
            "__"
        ):  # ``super().__init__``: base class dunders run when named
            self._resolve_attr(analyzer, owner, name)

    def _resolve_name(self, analyzer: ModuleAnalyzer, name: str) -> None:
        hit = analyzer.alias.get(name)
        if hit and hit[1]:
            self._target(analyzer, hit[0], hit[1])
        elif hit is None:
            self._target(analyzer, analyzer.name, name)

    def _resolve_attr(self, analyzer: ModuleAnalyzer, owner: str, name: str) -> None:
        mod = analyzer.alias.get(owner)
        if owner in ("self", "cls"):
            self._target(analyzer, analyzer.name, name)
            return
        if mod:
            self._target(analyzer, mod[0], name)
        if not mod or mod[1]:
            self.loose.add(name)


# ---------------------------------------------------------------------------------------------
# CloudFormation: functions and roles
# ---------------------------------------------------------------------------------------------
class _CfnLoader(yaml.SafeLoader):
    pass


def _intrinsic(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Dict[str, Any]:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {suffix: value}


_CfnLoader.add_multi_constructor("!", _intrinsic)


def load_template(path: Path) -> Dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_CfnLoader)  # noqa: S506


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else [value]


@dataclass
class RoleModel:
    """The identity-policy grants of one role: Allow / Deny statements and managed policies."""

    logical: str
    allows: List[Tuple[List[str], bool, Dict[str, Any]]] = field(default_factory=list)
    denies: List[Dict[str, Any]] = field(default_factory=list)
    managed: List[str] = field(default_factory=list)
    unknown_managed: List[str] = field(default_factory=list)

    def add_statement(self, st: Dict[str, Any]) -> None:
        if st.get("Effect") == "Deny":
            self.denies.append(st)
            return
        negated = "NotAction" in st
        self.allows.append(
            (
                [str(a) for a in _as_list(st.get("Action", st.get("NotAction")))],
                negated,
                st,
            )
        )

    def add_managed(self, arn: Any) -> None:
        text = str(arn)
        known = next(
            (n for n in MANAGED_POLICIES if text.endswith("/" + n) or text == n), None
        )
        if known:
            self.managed.append(known)
        else:
            self.unknown_managed.append(text)

    def _managed_allows(self, action: str) -> bool:
        return any(
            fnmatch.fnmatchcase(action.lower(), a.lower())
            for n in self.managed
            for a in MANAGED_POLICIES[n]
        )

    def allowed(self, action: str) -> bool:
        low = action.lower()
        for patterns, negated, _st in self.allows:
            hit = any(fnmatch.fnmatchcase(low, p.lower()) for p in patterns)
            if hit != negated:
                return True
        return self._managed_allows(action)

    def fully_denied(self, action: str) -> bool:
        """A Deny on ``*`` resources with no Condition (a conditional / keyed Deny is partial)."""
        return any(
            not st.get("Condition")
            and st.get("Resource") in ("*", ["*"])
            and any(
                fnmatch.fnmatchcase(action.lower(), str(p).lower())
                for p in _as_list(st.get("Action", []))
            )
            for st in self.denies
        )

    def partly_denied(self, action: str) -> bool:
        return any(
            any(
                fnmatch.fnmatchcase(action.lower(), str(p).lower())
                for p in _as_list(st.get("Action", []))
            )
            for st in self.denies
        )


def build_role(resources: Dict[str, Any], logical: str) -> Optional[RoleModel]:
    """The role ``logical`` plus any ``AWS::IAM::Policy`` / ``ManagedPolicy`` attached to it."""
    node = resources.get(logical)
    if not node or node.get("Type") != "AWS::IAM::Role":
        return None
    role = RoleModel(logical)
    props = node.get("Properties", {})
    for arn in props.get("ManagedPolicyArns", []):
        role.add_managed(arn)
    for pol in props.get("Policies", []):
        for st in _as_list(pol["PolicyDocument"]["Statement"]):
            role.add_statement(st)
    for other in resources.values():
        _attach_policy(role, other)
    return role


def _attach_policy(role: RoleModel, res: Dict[str, Any]) -> None:
    if res.get("Type") not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
        return
    p = res.get("Properties", {})
    if {"Ref": role.logical} not in _as_list(p.get("Roles", [])):
        return
    for st in _as_list(p.get("PolicyDocument", {}).get("Statement", [])):
        role.add_statement(st)


@dataclass
class LambdaFn:
    """One ``AWS::Lambda::Function``."""

    template: str
    logical: str
    handler: str
    role_ref: Any
    role: Optional[RoleModel]
    inline_code: Optional[str]

    @property
    def name(self) -> str:
        return self.logical

    @property
    def module(self) -> str:
        return self.handler.rsplit(".", 1)[0]


def _inline_code(props: Dict[str, Any]) -> Optional[str]:
    zipfile = (props.get("Code") or {}).get("ZipFile")
    if isinstance(zipfile, dict):
        zipfile = next(iter(zipfile.values()), None)
    return zipfile if isinstance(zipfile, str) else None


def load_lambdas(cfn_dir: Path = CFN_DIR) -> List[LambdaFn]:
    out: List[LambdaFn] = []
    for path in sorted(cfn_dir.glob("*.yaml")):
        resources = load_template(path).get("Resources", {}) or {}
        for logical, res in resources.items():
            if res.get("Type") != "AWS::Lambda::Function":
                continue
            props = res["Properties"]
            role_ref = props.get("Role")
            getatt = role_ref.get("GetAtt") if isinstance(role_ref, dict) else None
            role_logical = str(getatt).split(".")[0] if getatt else ""
            out.append(
                LambdaFn(
                    path.name,
                    logical,
                    str(props.get("Handler", "")),
                    role_ref,
                    build_role(resources, role_logical),
                    _inline_code(props),
                )
            )
    return out


# ---------------------------------------------------------------------------------------------
# The audit
# ---------------------------------------------------------------------------------------------
@dataclass
class FunctionAudit:
    fn: LambdaFn
    closure: List[str]
    calls: Dict[str, List[Finding]]
    notes: List[str] = field(default_factory=list)

    def status(self, key: str) -> str:
        """``ok`` / ``MISSING`` / ``DENIED`` / ``norole``."""
        role = self.fn.role
        if role is None:
            return "norole"
        if not role.allowed(key):
            return "MISSING"
        return "DENIED" if role.fully_denied(key) else "ok"

    def missing(self) -> List[str]:
        return sorted(
            k for k in self.calls if self.status(k) in ("MISSING", "DENIED", "norole")
        )

    def heuristic_only(self) -> List[str]:
        return sorted(k for k, v in self.calls.items() if not any(f.exact for f in v))


def audit_function(index: RepoIndex, fn: LambdaFn) -> FunctionAudit:
    if fn.inline_code is not None:
        inline = ModuleAnalyzer(
            index,
            f"<inline:{fn.logical}>",
            fn.inline_code,
            f"{fn.template}#{fn.logical}",
        )
        modules, findings, notes = [inline.name], inline.findings(), []
    else:
        module, _, func = fn.handler.rpartition(".")
        reach = Reach(index)
        reach.run(module, func)
        modules = sorted(reach.loaded)
        findings = [
            f
            for mod, lineno in sorted(reach.units)
            for f in index.analyzer(mod).unit_findings(lineno)  # type: ignore[union-attr]
        ]
        notes = [] if modules else [f"handler module {module!r} not found in the repo"]
        notes.append(
            f"{len(reach.units)} reachable unit(s) (functions, methods, module top levels)"
        )
    calls: Dict[str, List[Finding]] = {}
    for f in findings:
        calls.setdefault(f.key, []).append(f)
    return FunctionAudit(fn, modules, calls, notes)


def run_audit(cfn_dir: Path = CFN_DIR, root: Path = ROOT) -> List[FunctionAudit]:
    index = RepoIndex(root)
    results = [audit_function(index, fn) for fn in load_lambdas(cfn_dir)]
    logger.info(
        "lambda_api_audit: %d functions, %d distinct calls, %d missing",
        len(results),
        sum(len(r.calls) for r in results),
        sum(len(r.missing()) for r in results),
    )
    return results


def is_allowlisted(r: "FunctionAudit", key: str) -> bool:
    """True when ``(function, key)`` is allowlisted AND every call site is in the allowed file."""
    entry = ALLOWLIST.get((r.fn.logical, key))
    return bool(entry) and all(f.path == entry[0] for f in r.calls.get(key, []))  # type: ignore[index]


def unallowlisted_missing(results: List[FunctionAudit]) -> List[Tuple[str, str]]:
    return [
        (r.fn.logical, key)
        for r in results
        for key in r.missing()
        if not is_allowlisted(r, key)
    ]


def stale_allowlist(results: List[FunctionAudit]) -> List[Tuple[str, str]]:
    """Allowlist entries whose call is no longer found, or is now allowed by the role."""
    by_name = {r.fn.logical: r for r in results}
    return [
        pair
        for pair in ALLOWLIST
        if pair[0] not in by_name or pair[1] not in by_name[pair[0]].missing()
    ]


# ---------------------------------------------------------------------------------------------
# Markdown report
# ---------------------------------------------------------------------------------------------
def _evidence(findings: List[Finding], limit: int = 3) -> str:
    uniq = sorted({(f.path, f.line) for f in findings})
    shown = ", ".join(f"`{p}:{n}`" for p, n in uniq[:limit])
    return shown + (f" (+{len(uniq) - limit} more)" if len(uniq) > limit else "")


def _call_row(r: FunctionAudit, key: str) -> str:
    found = r.calls[key]
    via = "exact" if any(f.exact for f in found) else "heuristic"
    status = r.status(key)
    if status != "ok" and is_allowlisted(r, key):
        status = "allowlisted"
    elif status == "ok" and r.fn.role and r.fn.role.partly_denied(key):
        status = "ok (partial Deny)"
    return f"| `{key}` | {via} | {status} | {_evidence(found)} |"


def _function_section(r: FunctionAudit) -> List[str]:
    role = r.fn.role.logical if r.fn.role else f"UNRESOLVED ({r.fn.role_ref!r})"
    lines = [
        f"### {r.fn.logical} ({r.fn.template})",
        f"Handler `{r.fn.handler}` | role `{role}` | closure {len(r.closure)} module(s) | "
        f"{len(r.calls)} distinct action(s)",
        "",
    ]
    lines += [f"NOTE: {n}" for n in r.notes]
    if r.fn.role and r.fn.role.unknown_managed:
        lines.append(
            f"NOTE: unknown managed policy {r.fn.role.unknown_managed}: its grants are not counted"
        )
    lines += ["| Action | Via | Status | Evidence |", "|---|---|---|---|"]
    lines += [_call_row(r, key) for key in sorted(r.calls)]
    return lines + [""]


def _summary_section(results: List[FunctionAudit]) -> List[str]:
    lines = [
        "## Summary",
        "",
        "| Function | Role | Actions | MISSING | Heuristic only |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        miss = [k for k in r.missing() if not is_allowlisted(r, k)]
        role = r.fn.role.logical if r.fn.role else "?"
        lines.append(
            f"| {r.fn.logical} | {role} | {len(r.calls)} | {', '.join(miss) or 'none'} | "
            f"{len(r.heuristic_only())} |"
        )
    return lines + [""]


def _allowlist_section() -> List[str]:
    lines = ["## Allowlisted: statically present, verified unreachable", ""]
    if not ALLOWLIST:
        return lines + ["None.", ""]
    for (fn, action), (path, why) in sorted(ALLOWLIST.items()):
        lines.append(f"- `{fn}` `{action}` (only in `{path}`): {why}")
    return lines + [""]


def _heuristic_section(results: List[FunctionAudit]) -> List[str]:
    lines = ["## Calls found only by heuristic (name hint or method-name match)", ""]
    for r in results:
        only = r.heuristic_only()
        if only:
            lines.append(f"- **{r.fn.logical}**: " + ", ".join(f"`{k}`" for k in only))
    return lines + [""]


LIMITS = """## What the static analysis cannot see

- Resource-level scope: only the action is checked, not the ARN, key prefix or Condition of the
  Allow statement that grants it (a grant on the wrong prefix passes).
- Module-level closure: every function of every imported module counts, so a call can be listed
  that the handler never reaches (over-approximation; see the allowlist).
- Receivers whose type is passed through containers, `*args`, dict lookups, `getattr`, `setattr`,
  or comprehension variables; they are found only by the method-name fallback (heuristic).
- Dynamic service names (`boto3.client(name)`), `exec`, string-built imports.
- S3 / DynamoDB resource attribute access that triggers a lazy API call (`table.item_count`,
  `bucket.objects`); boto3 `s3.Bucket(...)` resources are not in the repo today.
- Non-code permissions: the event-source-mapping poller (SQS), the DLQ (`sqs:SendMessage`), VPC
  network interfaces, KMS grants and the environment's own variables.
- Conditions that depend on the caller (`iam:PassRole` for `RunTask`: not an API call of its own).
- Presigned URLs (`generate_presigned_url`): the signed action depends on `ClientMethod`; ignored.
"""


def render_markdown(results: List[FunctionAudit]) -> str:
    lines = [
        "# Lambda API audit",
        "",
        "Generated by `python -m scripts.lambda_api_audit` (static, offline). Do not edit by hand;",
        "`tests/unit/test_lambda_api_audit.py` fails on a MISSING action that is not allowlisted.",
        "Method: see the module docstring of `scripts/lambda_api_audit.py`.",
        "",
    ]
    lines += _summary_section(results)
    lines += _allowlist_section()
    lines += _heuristic_section(results)
    lines += ["## Per function", ""]
    for r in results:
        lines += _function_section(r)
    return "\n".join(lines + [LIMITS])


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument(
        "--out", default=str(DEFAULT_OUT), help="markdown report path ('-' = stdout)"
    )
    ap.add_argument(
        "--check",
        action="store_true",
        help="exit 1 on a non-allowlisted MISSING action",
    )
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    results = run_audit()
    text = render_markdown(results)
    if args.out == "-":
        sys.stdout.write(text)
    else:
        Path(args.out).write_text(text, encoding="utf-8")
    bad = unallowlisted_missing(results)
    for fn, key in bad:
        logger.error(
            "MISSING %s: role lacks %s (add it to the role or allowlist with a reason)",
            fn,
            key,
        )
    return 1 if (bad and args.check) else 0


if __name__ == "__main__":
    sys.exit(main())

"""Every Lambda whose code can reach the cache table has ``CACHE_TABLE`` in its Environment.

In a Lambda, ``aws_clients.cache_table_or_none`` returns None (one warning) when ``CACHE_TABLE`` is
unset, so a function that needs the table without it silently skips cache/provenance/registry work.
Reads the templates and the handlers' import closure (an over-approximation); no AWS call.
"""

import ast
from pathlib import Path
from typing import Any, Dict, Iterator, Set, Tuple

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
USES = ("cache_table_or_none", "get_dynamo_table")

# Handler -> why it needs no CACHE_TABLE env although its import closure names a table helper.
# None calls cache_table_or_none. The two that open the table call get_dynamo_table directly, whose
# default name is the real ``{env}-wwii-api-cache``; the rest never open it on their path.
EXEMPT: Dict[str, str] = {
    "lambda_handlers.batch_poller.handler": "calls get_dynamo_table(cache_table_name()): the default name is the real table",
    "lambda_handlers.mdreview_ui_handler.handler": "no table call on its path (S3 only); role has no DynamoDB grant",
    "lambda_handlers.dedup_gate_handler.handler": "S3 and Lambda invoke only; role has no DynamoDB grant",
    "lambda_handlers.s3_validation_backstop.handler": "S3 only; role has no DynamoDB grant",
}


class _Loader(yaml.SafeLoader):
    pass


def _intrinsic(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    assert isinstance(node, yaml.MappingNode)
    return {suffix: loader.construct_mapping(node, deep=True)}


_Loader.add_multi_constructor("!", _intrinsic)


def _lambdas() -> Iterator[Tuple[str, str, bool]]:
    for path in sorted((ROOT / "cloudformation").glob("*.yaml")):
        doc = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)
        for name, res in (doc.get("Resources") or {}).items():
            if res.get("Type") != "AWS::Lambda::Function":
                continue
            props = res.get("Properties") or {}
            handler = props.get("Handler", "")
            env = ((props.get("Environment") or {}).get("Variables")) or {}
            if handler.startswith("lambda_handlers.") or handler.startswith("scripts."):
                yield f"{path.name}:{name}", handler, "CACHE_TABLE" in env


def _module_file(mod: str) -> Path | None:
    p = ROOT / (mod.replace(".", "/") + ".py")
    if p.is_file():
        return p
    p = ROOT / mod.replace(".", "/") / "__init__.py"
    return p if p.is_file() else None


def _imports(f: Path) -> Set[str]:
    found: Set[str] = set()
    for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
            found.update(f"{node.module}.{a.name}" for a in node.names)
    return found


def _closure(module: str) -> Set[Path]:
    seen: Set[Path] = set()
    todo = [module]
    while todo:
        f = _module_file(todo.pop())
        if f is not None and f not in seen:
            seen.add(f)
            todo.extend(_imports(f))
    return seen


def _uses_table_helper(module: str) -> bool:
    for f in _closure(module):
        if f.name == "aws_clients.py":
            continue
        text = f.read_text(encoding="utf-8")
        if any(u in text for u in USES):
            return True
    return False


def test_every_table_reaching_lambda_has_cache_table_env():
    missing = []
    for label, handler, has_env in _lambdas():
        module = handler.rsplit(".", 1)[0]
        if has_env or handler in EXEMPT:
            continue
        if _uses_table_helper(module):
            missing.append(f"{label} ({handler})")
    assert not missing, (
        "Lambdas that can reach cache_table_or_none/get_dynamo_table without CACHE_TABLE in their "
        "Environment (add it plus dynamodb grants in cloudformation, or list in EXEMPT with the "
        f"reason): {missing}"
    )


def test_exempt_entries_are_real_lambdas_without_env():
    by_handler = {h: env for _, h, env in _lambdas()}
    for handler in EXEMPT:
        assert handler in by_handler, f"stale EXEMPT entry {handler}"
        assert not by_handler[
            handler
        ], f"{handler} now has CACHE_TABLE: drop it from EXEMPT"


@pytest.mark.parametrize("handler", sorted(EXEMPT))
def test_exempt_reason_is_written(handler):
    assert len(EXEMPT[handler]) > 20

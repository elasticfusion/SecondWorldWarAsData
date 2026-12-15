"""Smoke tests: every operator script runs as its docstring says (``python3 scripts/x.py``).

A script that imports ``src.*`` without putting the repo root on ``sys.path`` dies with
``ModuleNotFoundError`` when run directly, which no in-process import test can see.
"""

# pylint: disable=missing-function-docstring

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from typing import List

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = sorted(
    p
    for p in (REPO / "scripts").glob("*.py")
    if p.name not in ("__init__.py",) and not p.name.startswith("_")
)

# Scripts that cannot support `--help` (with the reason). Keep empty unless a script truly cannot.
NO_HELP: dict[str, str] = {}

_STRIP_ENV = (
    "AWS_PROFILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "S3_BUCKET",
    "CACHE_TABLE",
)


def _uses_argparse(path: Path) -> bool:
    return "argparse.ArgumentParser" in path.read_text(encoding="utf-8")


ARGPARSE_SCRIPTS = [p for p in SCRIPTS if _uses_argparse(p) and p.name not in NO_HELP]


def _repo_imports(tree: ast.Module) -> List[tuple[int, str, bool]]:
    """(line, top-level package, at module level) of every ``src``/``scripts`` import ANYWHERE in
    the file: one inside a function runs when the script calls it, so it needs the bootstrap too.
    """
    found: List[tuple[int, str, bool]] = []
    top = {id(n) for n in tree.body}
    for node in ast.walk(tree):
        names: List[str] = []
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module]
        elif isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        found.extend(
            (node.lineno, n.split(".")[0], id(node) in top)
            for n in names
            if n.split(".")[0] in ("src", "scripts")
        )
    return sorted(found)


def _module_level_path_inserts(tree: ast.Module) -> List[int]:
    """Lines of ``sys.path.insert`` calls that run when the script starts (not inside a function
    or class body)."""
    out: List[int] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "sys.path.insert":
            out.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child)

    for stmt in tree.body:
        visit(stmt)
    return sorted(out)


@pytest.mark.parametrize("script", ARGPARSE_SCRIPTS, ids=lambda p: p.name)
def test_help_runs_without_module_errors(script: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.pop("PYTHONPATH", None)  # the script must find the repo root itself
    proc = subprocess.run(
        [sys.executable, str(script.relative_to(REPO)), "--help"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert "ModuleNotFoundError" not in proc.stderr, proc.stderr[-800:]
    assert proc.returncode == 0, proc.stderr[-800:]


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_script_importing_repo_packages_bootstraps_sys_path(script: Path) -> None:
    """A script with ANY ``src``/``scripts`` import (module level or inside a function) must put
    the repo root on ``sys.path`` at start-up, before its first module-level repo import (covers
    scripts without argparse, which the ``--help`` test cannot run)."""
    tree = ast.parse(script.read_text(encoding="utf-8"))
    imports = _repo_imports(tree)
    if not imports:
        pytest.skip("imports nothing from the repo")
    inserts = _module_level_path_inserts(tree)
    top_lines = [ln for ln, _m, at_top in imports if at_top]
    first = min(top_lines) if top_lines else imports[0][0]
    assert inserts and min(inserts) < first, (
        f"{script.name} imports {imports[0][1]} at line {imports[0][0]} without putting the repo "
        "root on sys.path first at module level; add "
        "`sys.path.insert(0, str(Path(__file__).resolve().parent.parent))`"
    )

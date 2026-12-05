"""Ratchet: hand-built ``logger.*("OBSERV ...")`` call sites may only shrink.

A line built by hand bypasses ``src.utils.observe.observe()``: it is not sanitised (log forging),
never escalates and often has no ``status=``. Use ``observe()`` / ``observe_error`` /
``observe_warn_counted`` / ``observe_anomaly`` instead. ``tools/observ_codemod.py`` converts the
mechanical ones. The baseline lives in ``scripts/.observ_logger_baseline``; lower it when you
convert sites (never raise it).
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BASELINE = REPO / "scripts" / ".observ_logger_baseline"
SCAN_DIRS = ("src", "ecs_modules", "lambda_handlers", "scripts", "tools")
EXEMPT = {
    "src/utils/observe.py",  # the sink itself
    "tools/observ_codemod.py",  # the converter quotes the pattern it rewrites
}
LOG_METHODS = {
    "debug",
    "info",
    "warning",
    "warn",
    "error",
    "critical",
    "exception",
    "log",
}
MARK = "OBSERV "


def _has_mark(node) -> bool:
    """True when any str constant inside the expression ``node`` contains ``OBSERV ``: covers
    plain strings, f-strings, ``%`` formats, ``+`` concatenation and prefixed text
    (``"   ⚠ OBSERV x"``)."""
    return any(
        isinstance(n, ast.Constant) and isinstance(n.value, str) and MARK in n.value
        for n in ast.walk(node)
    )


def _is_log_attr(node) -> bool:
    return isinstance(node, ast.Attribute) and node.attr in LOG_METHODS


def _marked_names(tree) -> set:
    """Names assigned an expression that holds an ``OBSERV `` constant (a line built into a
    variable and logged later)."""
    names = set()
    for node in ast.walk(tree):
        value = None
        targets = []
        if isinstance(node, ast.Assign):
            value, targets = node.value, node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value:
            value, targets = node.value, [node.target]
        if value is not None and _has_mark(value):
            names.update(t.id for t in targets if isinstance(t, ast.Name))
    return names


def _is_log_alias_value(node) -> bool:
    """``logger.info`` or a conditional choosing between log methods (``a if q else b``)."""
    if isinstance(node, ast.IfExp):
        return _is_log_alias_value(node.body) or _is_log_alias_value(node.orelse)
    return _is_log_attr(node)


def _alias_names(tree) -> set:
    """Names bound to a logging method (``log = logger.info``) so ``log("OBSERV ...")`` counts."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_log_alias_value(node.value):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return names


def _logs_observ(call: ast.Call, aliases: set, marked: set) -> bool:
    func = call.func
    if not (_is_log_attr(func) or (isinstance(func, ast.Name) and func.id in aliases)):
        return False
    for arg in list(call.args) + [k.value for k in call.keywords]:
        if _has_mark(arg):
            return True
        if any(isinstance(n, ast.Name) and n.id in marked for n in ast.walk(arg)):
            return True
    return False


def count_sites(files) -> list:
    """``file:line`` of every logging call (``<x>.<log method>(...)``, ``logger.log(level, ...)``,
    an alias of a log method, or a call passing a variable built from an ``OBSERV `` string) whose
    arguments carry ``OBSERV ``."""
    found = []
    for path in files:
        rel = path.relative_to(REPO).as_posix() if REPO in path.parents else path.name
        if rel in EXEMPT:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        aliases, marked = _alias_names(tree), _marked_names(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _logs_observ(node, aliases, marked):
                found.append(f"{rel}:{node.lineno}")
    return found


def _scan_files() -> list:
    files = sorted(REPO.glob("*.py"))
    for d in SCAN_DIRS:
        files += sorted((REPO / d).rglob("*.py"))
    return files


def test_count_sites_sees_each_logger_form(tmp_path):
    sample = tmp_path / "sample.py"
    sample.write_text(
        'logger.info("OBSERV a.b x=%s", 1)\n'
        'log.error(f"OBSERV a.c x={1}")\n'
        'logger.warning("OBSERV a.d x=%s" % 1)\n'
        'logger.info("not an observ line")\n'
        'observe("a", "e")\n'
        'logger.log(logging.INFO, "OBSERV a.e x=1")\n'
        "log = logger.info\n"
        'log("OBSERV a.f x=1")\n'
        "lg = logger.debug if q else logger.info\n"
        'lg("OBSERV a.j x=1")\n'
        'logger.warning("   \u26a0 OBSERV a.g x=%s", 1)\n'
        'logger.info("OBSERV a.h " + "y=1")\n'
        'line = "OBSERV a.i x=%d" % 1\n'
        "logger.info(line)\n"
        'logger.info("OBSERVED nothing")\n'
        'print("OBSERV not a logger")\n',
        encoding="utf-8",
    )
    assert len(count_sites([sample])) == 9


def test_observ_logger_sites_do_not_grow():
    baseline = int(BASELINE.read_text(encoding="utf-8").split()[0])
    sites = count_sites(_scan_files())
    assert len(sites) <= baseline, (
        f"{len(sites)} hand-built logger.*('OBSERV ...') call sites, baseline is {baseline}. "
        "Do not hand-build OBSERV lines: use src.utils.observe.observe() (or observe_error / "
        "observe_warn_counted / observe_anomaly / observe_info), which sanitises values, sets "
        "status= and escalates errors. `python3 tools/observ_codemod.py <file>` converts the "
        "mechanical ones. If you converted sites, lower scripts/.observ_logger_baseline to "
        f"{len(sites)}."
    )

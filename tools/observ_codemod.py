#!/usr/bin/env python3
"""Dev tool: rewrite hand-built ``logger.<level>("OBSERV ...")`` lines into ``observe(...)`` calls.

NOT imported by the pipeline. Pure standard library (ast + exact source slicing), so a rewritten
statement keeps its indentation, trailing comment and the rest of the file byte for byte.

Usage::

    python3 tools/observ_codemod.py --dry-run src/ ecs_modules/        # counts + residue, no writes
    python3 tools/observ_codemod.py --dry-run --list src/foo.py          # one line per site
    python3 tools/observ_codemod.py src/foo.py src/bar/                  # rewrite in place
    python3 tools/observ_codemod.py --repo-summary                       # the whole-repo census

After a rewrite run ``black`` on the changed files (output is black-stable: one argument per line,
a trailing comma, double quotes) and the tests of those files. Re-running the tool on a converted
file does nothing (idempotent): a converted statement is no longer a ``logger.*("OBSERV")`` call.

MECHANICAL pattern converted (a statement that is exactly one call)::

    logger.<info|warning>("OBSERV <scope>.<event> k1=%s k2=%d k3=%.1f k4=lit [status=<lit>|status=%s]
                           [- note text]", a1, a2, a3[, status_arg], extra=...)

  -> ``observe("<scope>", "<event>", status=<lit | arg | "ok" for info | "warn" for warning>,
                k1=a1, k2=a2, k3=round(a3, 1), k4="lit", note="note text")``

* the receiver may be any name (``logger``, ``log``, ``LOG``); ``extra=`` is dropped.
* ``%s``/``%d``/``%i`` -> the argument; ``%.Nf`` -> ``round(arg, N)``; ``%.Ns`` -> ``str(arg)[:N]``.
* a literal value (``mode=dry``) becomes a string; a note starts at a stand-alone `` - `` or ``—``.
* ``scope.event``: the scope is the text before the FIRST dot, the event is the rest
  (``fetch_find.batch_submit.anomaly`` -> ``observe("fetch_find", "batch_submit.anomaly", ...)``,
  which renders the same ``OBSERV fetch_find.batch_submit.anomaly`` token).

LEFT UNTOUCHED and reported with ``file:line`` and a reason (the residue): ``logger.debug`` (the
line is deliberately quiet), ``logger.error/critical/exception`` (convert by hand to
``observe_error``/``observe_anomaly`` with an actionable note, they escalate), f-strings, ``%r``,
``%x``, ``%(name)s`` dict formats, ``*args``/``**kwargs``, a computed (non-literal) format, a
value token that is not ``key=...`` (free text before the note), a ``%`` in the note,
``exc_info=`` (observe has no traceback), a repeated key, and a call that is not a statement.

Renames (a field name the observe() signature or Python reserves): ``status`` (when not the line's
status) -> ``state``, ``note`` -> ``note_``, ``escalate`` -> ``escalate_``, ``scope`` -> ``scope_``,
``event`` -> ``event_``, ``_delivered`` -> ``delivered_``, ``_dedup_key`` -> ``dedup_key_``, a
Python keyword (``from``, ``class`` ...) -> ``<kw>_``. Every rename is listed in the summary
(a log reader grepping the old ``event=`` now finds ``event_=``).

TEXT CONSUMERS of OBSERV lines (checked: ``cloudformation/``, ``.github/``, ``scripts/**.sh``,
``scripts/utils``): the CloudWatch metric filter ``"OBSERV batch.submission_error"``
(cloudformation/events.yaml) and ``scripts/utils/pipeline_watch.sh`` NOISE (``OBSERV autoscale``,
``av.gate_enabled``) match a PREFIX ``OBSERV <scope>.<event>``, which observe() emits unchanged:
SAFE. A consumer that also names text AFTER the event (``OBSERV pipeline.version sha=`` in
scripts/deploy_all.sh) depends on the field order: observe() writes ``status=<s>`` FIRST, then the
fields in call order, then `` — note``. The tool converts such a site only when the consumer text
is still a prefix of what observe() renders, else it SKIPS it (reason ``consumer``). Tests that match
caplog text (``"OBSERV x.y k=1" in caplog.text``) are counted per site as ``test-dep`` (reported
only: update the assertion to ``"OBSERV x.y"`` + ``"k=1"``).

observe() also differs from a hand-built line in: every value is passed through ``_safe`` (spaces
become ``_``, bounded to 200 chars, no log forging), ``None`` fields are omitted, an
``status=error`` escalates to Slack (rate-limited), and the line is logged by the observe module's
logger (``src.utils.observe``), not the caller's: a ``caplog.at_level(logger=...)`` test that scopes
to the caller's logger name must drop that scope.
"""

from __future__ import annotations

import argparse
import ast
import json
import keyword
import re
import sys
import textwrap
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("src", "ecs_modules", "lambda_handlers", "scripts")
SKIP_FILES = {"src/utils/observe.py"}
LEVELS = {"info": "ok", "warning": "warn", "warn": "warn"}
ALL_METHODS = {
    "debug",
    "info",
    "warning",
    "warn",
    "error",
    "critical",
    "exception",
    "log",
}
RESERVED = {
    "status": "state",
    "note": "note_",
    "escalate": "escalate_",
    "scope": "scope_",
    "event": "event_",
    "_delivered": "delivered_",
    "_dedup_key": "dedup_key_",
}
LINE_WIDTH = 88
SPEC = re.compile(
    r"^%(?P<flags>[-+ #0]*)(?P<width>\d*)(?:\.(?P<prec>\d+))?(?P<conv>[a-zA-Z%])$"
)
KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NOTE_SEP = {"-", "—", "–", "->"}


@dataclass
class Site:
    path: str
    line: int
    method: str
    text: str  # first 80 chars of the format
    converted: bool = False
    reason: str = ""  # why it was left (residue)
    renames: List[str] = field(default_factory=list)
    test_dep: bool = False
    scope_event: str = ""


@dataclass
class Plan:
    """A rewrite of one statement: [start, end) in the file's text."""

    start: int
    end: int
    new: str


class Skip(Exception):
    """The site is not mechanical: the message is the reason."""


# --------------------------------------------------------------------------- consumers
_CONSUMER = re.compile(
    r"OBSERV\s+(?P<scope>[A-Za-z_][\w]*)(?:\.(?P<event>[\w.]+))?(?P<rest>[^\n'\"\\]*)"
)


def load_consumers(root: Path = REPO) -> Dict[Tuple[str, str], List[str]]:
    """{(scope, event-or-''): [text after the event, ...]} named by non-Python text consumers."""
    found: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    files: List[Path] = []
    for pattern in (
        "cloudformation/**/*.y*ml",
        "cloudformation/**/*.json",
        ".github/**/*.y*ml",
        "scripts/**/*.sh",
        "scripts/**/*.yaml",
        "Dockerfile*",
    ):
        files += [p for p in root.glob(pattern) if p.is_file()]
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in _CONSUMER.finditer(text):
            rest = m.group("rest").strip().rstrip("`)").strip()
            found[(m.group("scope"), m.group("event") or "")].append(rest)
    return found


def load_test_deps(root: Path = REPO) -> set:
    """{(scope, event)} that a test matches textually (``"OBSERV scope.event`` in a test file)."""
    deps = set()
    for path in list((root / "tests").rglob("*.py")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in re.finditer(r"OBSERV ([A-Za-z_]\w*)\.([\w.]+)", text):
            deps.add((m.group(1), m.group(2)))
    return deps


# --------------------------------------------------------------------------- format parsing
@dataclass
class Parsed:
    scope: str
    event: str
    status: Optional[str]  # literal status, or None
    status_arg: Optional[int]  # index of the argument that is the status
    fields: List[Tuple[str, str, Optional[Tuple[int, str, Optional[int]]]]]
    # (name, literal, None) or (name, "", (arg index, conv, precision))
    note: str


def _first_constant(call: ast.Call) -> Optional[str]:
    if not call.args:
        return None
    a = call.args[0]
    if isinstance(a, ast.Constant) and isinstance(a.value, str):
        return a.value
    if (
        isinstance(a, ast.JoinedStr)
        and a.values
        and isinstance(a.values[0], ast.Constant)
    ):
        v = a.values[0].value
        return v if isinstance(v, str) else None
    return None


def _split_note(tokens: List[str]) -> Tuple[List[str], str]:
    for i, tok in enumerate(tokens):
        if tok in NOTE_SEP:
            return tokens[:i], " ".join(tokens[i + 1 :])
    return tokens, ""


def parse_format(fmt: str, nargs: int) -> Parsed:
    """Parse ``OBSERV scope.event k=%s ... - note``; raise Skip when it is not mechanical."""
    body = fmt.strip()[len("OBSERV") :].strip()
    tokens = body.split()
    if not tokens:
        raise Skip("empty")
    head, note = _split_note(tokens)
    if "%" in note:
        raise Skip("note has a % format")
    if (
        "." not in head[0]
        or "%" in head[0]
        or not re.match(r"^[A-Za-z_][\w]*\.[\w.]+$", head[0])
    ):
        raise Skip("no scope.event token")
    scope, event = head[0].split(".", 1)
    status: Optional[str] = None
    status_arg: Optional[int] = None
    fields: list = []
    seen: set = set()
    arg = 0
    for tok in head[1:]:
        if "=" not in tok:
            raise Skip("free text before the note")
        key, _, val = tok.partition("=")
        if not KEY.match(key):
            raise Skip(f"odd key {key!r}")
        if key in seen:
            raise Skip(f"repeated key {key}")
        seen.add(key)
        spec: Optional[Tuple[int, str, Optional[int]]] = None
        if "%" in val:
            m = SPEC.match(val)
            if not m or m["conv"] not in "sdif":
                raise Skip(f"unsupported format {val!r}")
            if m["flags"] or (m["conv"] in "sdi" and m["prec"] and m["conv"] != "s"):
                raise Skip(f"unsupported format {val!r}")
            prec = int(m["prec"]) if m["prec"] is not None else None
            spec = (arg, m["conv"], prec)
            arg += 1
        elif (
            not val
            or val.endswith((",", ";", ")", "("))
            or val.startswith(("'", '"', "("))
        ):
            raise Skip(f"unquoted literal {val!r}")
        if key == "status":
            if spec is None:
                status = val
            elif spec[1] == "s" and spec[2] is None:
                status_arg = spec[0]
            else:
                raise Skip("odd status format")
            continue
        fields.append((key, val, spec))
    if arg != nargs:
        raise Skip(f"{arg} format specs vs {nargs} arguments")
    return Parsed(scope, event, status, status_arg, fields, note)


# --------------------------------------------------------------------------- rendering
def _q(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _wrap_str(text: str, indent: str, prefix: str) -> List[str]:
    """``prefix`` + the text as one or more adjacent double-quoted pieces within the width."""
    room = max(30, LINE_WIDTH - len(indent) - len(prefix) - 4)
    pieces = textwrap.wrap(
        text, width=room, drop_whitespace=False, break_long_words=False
    )
    pieces = pieces or [""]
    if len(pieces) == 1:
        return [f"{indent}{prefix}{_q(pieces[0])},"]
    deeper = indent + "    "
    lines = [f"{indent}{prefix}("]
    lines.extend(f"{deeper}{_q(p)}" for p in pieces)
    lines.append(f"{indent}),")
    return lines


def render(
    p: Parsed, level_status: str, args: List[str], indent: str, renames: List[str]
) -> str:
    """The black-stable source of the observe(...) statement (no leading indent on line 1)."""
    status = p.status if p.status is not None else level_status
    inner = indent + "    "
    out = ["observe("]
    out.append(f"{inner}{_q(p.scope)},")
    out.append(f"{inner}{_q(p.event)},")
    out.append(
        f"{inner}status={args[p.status_arg]},"
        if p.status_arg is not None
        else f"{inner}status={_q(status)},"
    )
    for key, lit, spec in p.fields:
        name = RESERVED.get(key) or (key + "_" if keyword.iskeyword(key) else key)
        if name != key:
            renames.append(f"{key}->{name}")
        if spec is None:
            value = _q(lit)
        else:
            idx, conv, prec = spec
            a = args[idx]
            if conv == "f":
                value = f"round({a}, {prec if prec is not None else 6})"
            elif conv == "s" and prec is not None:
                value = f"str({a})[:{prec}]"
            else:
                value = a
        out.append(f"{inner}{name}={value},")
    if p.note:
        out.extend(_wrap_str(p.note, inner, "note="))
    out.append(f"{indent})")
    return "\n".join(out)


# --------------------------------------------------------------------------- file processing
def _offsets(text: str) -> List[int]:
    starts = [0]
    for line in text.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def _pos(text_lines: List[str], starts: List[int], lineno: int, col_utf8: int) -> int:
    line = text_lines[lineno - 1]
    return starts[lineno - 1] + len(
        line.encode("utf-8")[:col_utf8].decode("utf-8", "ignore")
    )


def _consumer_blocks(
    scope: str, event: str, rendered_head: str, consumers: dict
) -> bool:
    """True when a text consumer of this event names text that observe() would NOT render."""
    for key in ((scope, event), (scope, "")):
        for rest in consumers.get(key, []):
            if rest and not rendered_head.startswith(rest) and key[1]:
                return True
    return False


def _arg_sources(call: ast.Call, src: str) -> List[str]:
    out = []
    for a in call.args[1:]:
        if isinstance(a, ast.Starred):
            raise Skip("*args")
        seg = ast.get_source_segment(src, a)
        if seg is None:
            raise Skip("no source for an argument")
        if "\n" in seg:
            raise Skip("multi-line argument")
        out.append(
            seg
            if isinstance(
                a, (ast.Name, ast.Attribute, ast.Constant, ast.Call, ast.Subscript)
            )
            else f"({seg})"
        )
    return out


def _check_call(call: ast.Call) -> None:
    for kw in call.keywords:
        if kw.arg is None:
            raise Skip("**kwargs")
        if kw.arg == "exc_info":
            raise Skip("exc_info (observe has no traceback)")
        if kw.arg not in ("extra", "stacklevel"):
            raise Skip(f"keyword {kw.arg}=")


def convert_call(
    call: ast.Call, method: str, src: str, indent: str, consumers: dict
) -> Tuple[str, List[str]]:
    """The replacement statement for one call, plus the renames it needed. Raises Skip."""
    if method == "debug":
        raise Skip("debug (left quiet)")
    if method not in LEVELS:
        raise Skip(f"level {method} (convert by hand: observe_error/observe_anomaly)")
    fmt = _first_constant(call)
    if fmt is None or isinstance(call.args[0], ast.JoinedStr):
        raise Skip("f-string or computed format")
    _check_call(call)
    if isinstance(call.args[0], ast.BinOp):  # defensive: "..." % x
        raise Skip("inline % formatting")
    args = _arg_sources(call, src)
    parsed = parse_format(fmt, len(args))
    level_status = LEVELS[method]
    head = (
        f"status={parsed.status if parsed.status is not None else level_status} "
        + " ".join(f"{k}=" for k, _, _ in parsed.fields[:1])
    )
    if _consumer_blocks(parsed.scope, parsed.event, head.strip(), consumers):
        raise Skip("consumer (a metric filter / script matches text after the event)")
    renames: List[str] = []
    return render(parsed, level_status, args, indent, renames), renames


def _existing_import_fix(
    node: ast.ImportFrom, starts: List[int], lines: List[str]
) -> Optional[Plan]:
    """Add ``observe`` to an existing ``from src.utils.observe import ...`` (None: already in)."""
    names = [(a.name, a.asname) for a in node.names]
    if ("observe", None) in names:
        return None
    end_line = node.end_lineno or node.lineno
    if node.lineno != end_line:  # parenthesised: one more name before the closing line
        pos = starts[end_line - 1]
        return Plan(pos, pos, "    observe,\n")
    names.append(("observe", None))
    names.sort(key=lambda n: n[0])
    rendered = ", ".join(n if a is None else f"{n} as {a}" for n, a in names)
    line = lines[node.lineno - 1].rstrip("\n")
    comment = line[node.end_col_offset or len(line) :].strip()
    start = starts[node.lineno - 1] + node.col_offset
    end = starts[node.lineno - 1] + len(line)
    one = f"from src.utils.observe import {rendered}" + (
        f"  {comment}" if comment else ""
    )
    if len(one) <= LINE_WIDTH:
        return Plan(start, end, one)
    body = "".join(f"    {n if a is None else f'{n} as {a}'},\n" for n, a in names)
    head = "from src.utils.observe import (" + (f"  {comment}" if comment else "")
    return Plan(start, end, f"{head}\n{body})")


def _import_fix(
    tree: ast.Module, starts: List[int], lines: List[str]
) -> Optional[Plan]:
    """The edit that makes ``observe`` importable at module level, or None if it already is."""
    for node in tree.body:
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "src.utils.observe"
            and node.level == 0
        ):
            return _existing_import_fix(node, starts, lines)
    first_def = next(
        (
            n.lineno
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef))
        ),
        10**9,
    )
    imports = [
        n
        for n in tree.body
        if isinstance(n, (ast.Import, ast.ImportFrom)) and n.lineno < first_def
    ]
    if not imports:
        raise Skip("no module-level import to anchor the observe import")
    anchor = imports[-1]
    docstring = lambda n: isinstance(n, ast.Expr) and isinstance(
        n.value, ast.Constant
    )  # noqa: E731
    code_before = any(
        not isinstance(n, (ast.Import, ast.ImportFrom)) and not docstring(n)
        for n in tree.body
        if n.lineno < anchor.lineno
    )
    end = starts[anchor.end_lineno or anchor.lineno]
    noqa = "  # noqa: E402" if code_before else ""
    return Plan(end, end, f"from src.utils.observe import observe{noqa}\n")


def _bound_elsewhere(tree: ast.Module) -> bool:
    """True when ``observe`` is bound by something other than the observe import (a clash)."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "src.utils.observe":
            continue
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name == "observe":
            return True
        if (
            isinstance(node, ast.Name)
            and node.id == "observe"
            and isinstance(node.ctx, ast.Store)
        ):
            return True
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any((a.asname or a.name.split(".")[0]) == "observe" for a in node.names):
                if not (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "src.utils.observe"
                ):
                    return True
    return False


def process_text(
    path: str, src: str, consumers: dict, test_deps: set
) -> Tuple[str, List[Site]]:
    """(new text, the sites found). The text is unchanged when nothing converts."""
    tree = ast.parse(src)
    lines = src.splitlines(keepends=True)
    starts = _offsets(src)
    sites: List[Site] = []
    plans: List[Plan] = []
    stmt_of: Dict[int, ast.Expr] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            stmt_of[id(node.value)] = node
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr not in ALL_METHODS:
            continue
        fmt = _first_constant(node)
        if not fmt or not fmt.lstrip().startswith("OBSERV"):
            continue
        site = Site(path, node.lineno, node.func.attr, fmt.strip()[:80])
        m = re.match(r"OBSERV\s+([\w]+\.[\w.]+)", fmt.strip())
        site.scope_event = m.group(1) if m else ""
        if m:
            sc, ev = m.group(1).split(".", 1)
            site.test_dep = (sc, ev) in test_deps
        sites.append(site)
        try:
            stmt = stmt_of.get(id(node))
            if stmt is None:
                raise Skip("call is not a statement")
            if _bound_elsewhere(tree):
                raise Skip("observe is bound to something else in this file")
            indent = " " * stmt.col_offset
            new, renames = convert_call(node, node.func.attr, src, indent, consumers)
            start = _pos(lines, starts, stmt.lineno, stmt.col_offset)
            end = _pos(
                lines, starts, stmt.end_lineno or stmt.lineno, stmt.end_col_offset or 0
            )
            plans.append(Plan(start, end, new))
            site.converted, site.renames = True, renames
        except Skip as why:
            site.reason = str(why)
    if plans:
        try:
            fix = _import_fix(tree, starts, lines)
        except Skip as why:
            for s in sites:
                if s.converted:
                    s.converted, s.reason = False, str(why)
            return src, sites
        if fix:
            plans.append(fix)
    out = src
    for plan in sorted(plans, key=lambda p: (p.start, p.end), reverse=True):
        out = out[: plan.start] + plan.new + out[plan.end :]
    if plans:
        ast.parse(out)  # never write a file that no longer parses
    return out, sites


def iter_files(paths: List[str]) -> List[Path]:
    files: List[Path] = []
    for raw in paths:
        p = Path(raw)
        p = p if p.is_absolute() else Path.cwd() / p
        files += sorted(p.rglob("*.py")) if p.is_dir() else [p]
    return [f for f in files if "__pycache__" not in f.parts and ".venv" not in f.parts]


def repo_files() -> List[Path]:
    files = sorted(REPO.glob("*.py"))
    for d in SCAN_DIRS:
        files += sorted((REPO / d).rglob("*.py"))
    return files


def run(files: List[Path], write: bool) -> List[Site]:
    consumers, test_deps = load_consumers(), load_test_deps()
    all_sites: List[Site] = []
    for f in files:
        rel = str(f.relative_to(REPO)) if f.is_relative_to(REPO) else str(f)
        if rel in SKIP_FILES:
            continue
        try:
            src = f.read_text(encoding="utf-8")
            new, sites = process_text(rel, src, consumers, test_deps)
        except (SyntaxError, UnicodeDecodeError) as exc:
            print(f"SKIPFILE {rel}: {exc}", file=sys.stderr)
            continue
        all_sites += sites
        if write and new != src:
            f.write_text(new, encoding="utf-8")
    return all_sites


def summarize(sites: List[Site], listing: bool) -> None:
    done = [s for s in sites if s.converted]
    left = [s for s in sites if not s.converted]
    print(f"sites={len(sites)} convertible={len(done)} residue={len(left)}")
    reasons = Counter(s.reason.split(" (")[0] for s in left)
    print("residue by reason:")
    for reason, n in reasons.most_common():
        print(f"  {n:4d}  {reason}")
    by_dir: Counter = Counter()
    for s in left:
        parts = Path(s.path).parts
        by_dir[parts[0] if len(parts) > 1 else "(root)"] += 1
    print("residue by directory:", dict(by_dir.most_common()))
    conv_dir: Counter = Counter()
    for s in done:
        parts = Path(s.path).parts
        conv_dir[parts[0] if len(parts) > 1 else "(root)"] += 1
    print("convertible by directory:", dict(conv_dir.most_common()))
    renames = Counter(r for s in done for r in s.renames)
    print("renames:", dict(renames) or "none")
    print(
        f"convertible sites whose event a test matches textually (test-dep): "
        f"{sum(1 for s in done if s.test_dep)}"
    )
    consumer = [s for s in left if s.reason.startswith("consumer")]
    for s in consumer:
        print(f"  CONSUMER-SKIP {s.path}:{s.line} {s.scope_event}")
    if listing:
        for s in sites:
            tag = "CONVERT" if s.converted else f"LEFT[{s.reason}]"
            dep = " test-dep" if s.test_dep else ""
            print(f"{s.path}:{s.line}: {tag} {s.method} {s.text!r}{dep}")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Convert mechanical logger OBSERV lines to observe()."
    )
    ap.add_argument("paths", nargs="*", help="files or directories to rewrite")
    ap.add_argument(
        "--dry-run", action="store_true", help="write nothing; print counts and residue"
    )
    ap.add_argument(
        "--list", action="store_true", help="print every site with its verdict"
    )
    ap.add_argument(
        "--repo-summary",
        action="store_true",
        help="dry-run over the whole repo scan set",
    )
    args = ap.parse_args(argv)
    if not args.paths and not args.repo_summary:
        ap.error("give paths, or --repo-summary")
    files = repo_files() if args.repo_summary else iter_files(args.paths)
    write = not (args.dry_run or args.repo_summary)
    sites = run(files, write)
    summarize(sites, args.list)
    return 0


if __name__ == "__main__":
    sys.exit(main())

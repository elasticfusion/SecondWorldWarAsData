"""Shared runner for ``scripts/validate_phase2.py`` and ``scripts/validate_phase3.py``.

Both validators build a list of ``(label, check)`` pairs, run each one fail-safe, print one LOUD
``OBSERV`` summary line, then the WARN/FAIL detail. This module is the single owner of that loop
and of the :class:`Report` accumulator (re-exported by ``validate_phase2``).
"""

from __future__ import annotations


from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple


class Report:
    """Accumulates A-level failures (hard) and B-level warnings (soft). Each failure is also
    attributed: to the one record file it is about (``record_failures``: the file's path under the
    output root, e.g. ``people/x.json`` or ``content/<book>/<ch>-event.json`` -> lines) or to
    nothing in particular (``unattributed``: a check that crashed, a corpus-wide count, a schema
    that cannot be resolved)."""

    def __init__(self) -> None:
        self.failures: List[str] = []  # A - hard, non-zero exit
        self.record_failures: Dict[str, List[str]] = {}
        self.unattributed: List[str] = []
        self.root: Optional[Path] = None  # set by run_checks
        self.warnings: List[str] = []  # B - soft
        # Number of entity record files run through the A1/A2 schema check. It is NOT the count
        # of every file the other checks read, so the summary names it ``schema_files_checked``.
        self.checks_run = 0

    def fail(self, check: str, detail: str, record: Optional[Path] = None) -> None:
        """A hard failure; ``record``: the record file it is about (None: no single record)."""
        line = f"[{check}] {detail}"
        self.failures.append(line)
        rel = self._relative(record)
        if rel:
            self.record_failures.setdefault(rel, []).append(line)
        else:
            self.unattributed.append(line)

    def _relative(self, record: Optional[Path]) -> str:
        """``record``'s path under the output root ('' when there is none or it is outside)."""
        if record is None or self.root is None:
            return ""
        try:
            return Path(record).resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return ""

    def warn(self, check: str, detail: str) -> None:
        self.warnings.append(f"[{check}] {detail}")


Check = Tuple[str, Callable[[Path, Report], None]]


def run_checks(
    phase: str,
    output_root: str,
    checks: Sequence[Check],
    report: Optional[Report] = None,
) -> int:
    """Run ``checks`` (each ``fn(root, report)``) and print the summary; return the exit code.
    ``report``: filled in for the caller (the post-sync quarantine keeps the FAIL lines).

    ``phase`` is ``"phase2"``/``"phase3"`` and names the OBSERV line and banner. Each check is
    dispatched fail-safe: an unexpected exception becomes a HARD failure (never a silent crash)
    and does not abort the remaining checks or the summary.
    """
    root = Path(output_root)
    if not root.exists():
        print(
            f"OBSERV {phase}.validation result=FAIL - output root {root} does not exist. "
            "Pass --output-root <dir> pointing at the pipeline output/ tree."
        )
        if report is not None:
            report.fail("root", f"output root {root} does not exist")
        return 1
    rep = report if report is not None else Report()
    rep.root = root
    for label, fn in checks:
        try:
            fn(root, rep)
        except (
            Exception
        ) as ex:  # noqa: BLE001 - a crashing check is itself a hard failure
            rep.fail(label, f"check crashed: {type(ex).__name__}: {ex}")

    result = "FAIL" if rep.failures else "PASS"
    print(
        f"OBSERV {phase}.validation result={result} schema_files_checked={rep.checks_run} "
        f"failures={len(rep.failures)} warnings={len(rep.warnings)}"
    )
    for w in rep.warnings:
        print(f"  WARN  {w}")
    for fail in rep.failures:
        print(f"  FAIL  {fail}")
    banner = phase.upper()
    if rep.failures:
        print(f"=== {banner} VALIDATION FAIL: {len(rep.failures)} hard failure(s) ===")
        return 1
    print(f"=== {banner} VALIDATION PASS ===")
    return 0

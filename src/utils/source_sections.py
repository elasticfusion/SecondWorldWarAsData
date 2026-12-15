"""ONE place that knows where ``source_section`` records live.

The event pass writes them UNDER the content tree: ``output/content/<book>/source_section/<id>.json``.
An older/top-level layout (``output/source_section/*.json``) is still honoured. Several readers each
hard-coded ``out / "source_section"`` instead, found nothing in production and silently did nothing
(Phase 2 step 4b minted a ghost record + ghost-ID images; Phase 3 OpenSERP enrichment, image->place
links and the corpus-volume dedup all iterated an empty directory — XChannel-8 E2E, 2026-11-07).
Every reader/writer must go through this module so the layout is defined exactly once.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

# The real layout first, the legacy one last (a stale legacy copy must never shadow the real record).
SECTION_GLOBS = ("content/*/source_section/*.json", "source_section/*.json")
_SKIP = {"index.json"}


def iter_section_files(out: Path) -> Iterator[Path]:
    """Every source_section record file under the output root (deduped, stable order)."""
    seen: set = set()
    for pattern in SECTION_GLOBS:
        for sf in sorted(out.glob(pattern)):
            if sf.name in _SKIP or sf in seen:
                continue
            seen.add(sf)
            yield sf


def section_dirs(out: Path) -> List[Path]:
    """Existing directories that hold source_section records, real layout first."""
    dirs: List[Path] = sorted(
        p for p in out.glob("content/*/source_section") if p.is_dir()
    )
    legacy = out / "source_section"
    if legacy.is_dir():
        dirs.append(legacy)
    return dirs


def _section_unreadable(sf: Path, error: BaseException, scope: str) -> None:
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        scope,
        "section_unreadable",
        key=(type(error).__name__,),
        file=sf.name,
        err=type(error).__name__,
        note="a source_section record cannot be read, so what it describes loses its "
        "SourceSectionID (a provenance gap); repair or delete the file (and its S3 copy), then "
        "re-run the step",
    )


def section_index(
    out: Path,
    key_fn: Callable[[dict], Optional[Tuple[str, str]]],
    scope: str = "source_sections",
) -> Dict[str, str]:
    """``key -> SourceSectionID`` over every source_section record under ``out``: ``key_fn(rec)``
    returns ``(key, SourceSectionID)`` or None to skip the record. The first record of a key wins
    (stable order: real layout first). A record that cannot be read is said (counted, actionable:
    its key goes without a SourceSectionID); the build itself raises for the caller to report.
    """
    from src.utils.json_io import RAISE, read_json

    index: Dict[str, str] = {}
    for sf in iter_section_files(out):
        try:
            rec = read_json(sf, default=None, on_corrupt=RAISE)
        except (OSError, ValueError, RecursionError) as e:
            _section_unreadable(sf, e, scope)
            continue
        pair = key_fn(rec) if isinstance(rec, dict) else None
        if pair:
            index.setdefault(pair[0], pair[1])
    return index

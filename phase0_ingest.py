"""Phase 0: ingestion normalization — scanned OOB tables -> structured rows.

Runs ahead of Phase 1. For scanned Order-of-Battle sources whose tables live in
Chandra OCR+AI markdown, Phase 0 parses each section (command-staff, campaigns,
command-posts, statistics, organic-units) into structured rows, persists them to
``output/oob/<section>/``, and builds a non-destructive name->PersonID crosswalk.

This is the runnable entry point for the built ``src/ingestion`` front-end; it
executes locally (``python phase0_ingest.py``) and, in AWS, via
``ecs_entrypoint.py phase0_ingest.py`` (which handles S3 download/sync).

Scope note: this increment wires the OOB markdown structured-parsing path (the
fully built + tested capability). Generic media detection / PDF->markdown region
conversion also exist in ``src/ingestion`` and can be added to this orchestrator
as their end-to-end (Chandra OCR) path is wired.

See docs/current/dataquality/INGESTION_FRONT_END.md.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

from src.ingestion.oob_markdown.run import run_oob_markdown_file
from src.ingestion.pdf_pipeline import (
    STATUS_CONVERTED,
    STATUS_NEEDS_OCR,
    convert_pdf_to_markdown,
)
from src.ingestion.text_converters import (
    ConverterError,
    ConverterUnavailable,
    convert_to_markdown,
)
from src.utils.config import get_paths, load_config
from src.utils.logger import setup_logging

# OOB Chandra markdown lives in an ``ocr_output`` directory within the source.
_OCR_OUTPUT_DIRNAME = "ocr_output"


def _observe(logger, event: str, *, loud: bool = False, **fields) -> None:
    """Emit one ``OBSERV`` line (mirrors phase0_convert.py). Fail-safe: never
    raises into the phase. ``loud=True`` emits at WARNING (anomaly/empty/failure);
    otherwise INFO (a normal, non-anomalous decision)."""
    try:
        parts = " ".join(f"{k}={v}" for k, v in fields.items())
        line = f"OBSERV {event} {parts}".rstrip()
        (logger.warning if loud else logger.info)(line)
    except (
        Exception
    ):  # noqa: BLE001 - observability must never break the phase  # nosec B110 - benign fail-safe (observability/cleanup; loud OBSERV elsewhere)
        pass


# Markdown files that are not per-division/section OOB content. ``abbreviations``
# is a reference table. (``eto_order_of_battle`` is handled by content, not name:
# see ``_BOOK_NAMED_STEMS`` — one such file is a real single-division source.)
#
# ``1st_infantry`` is a confirmed misfiling: ``ocr_output/1st_infantry.md``
# contains no 1st Infantry data — its content is 14th Armored Division, byte-for-
# byte equivalent (17 staff rows, 22 valued statistics, identical names) to the
# correctly-named ``ETO_Order_of_Battle_chandra.md/14th_armored.md`` that already
# sources 14th Armored. The real 1st Infantry is recovered from the misnamed
# Chandra ``ETO_Order_of_Battle.md`` (see ``_BOOK_NAMED_STEMS``). Skipping this
# file removes the duplicate without losing any division.
_SKIP_STEMS = frozenset({"00-missing", "abbreviations", "1st_infantry"})

# Per-division OOB files are named for the division and end in its type. The
# aggregate/reference files in the same directory (``preface``, ``tables_of_*``,
# ``summary_of_*``, ``comparitive_statistics_*``, ``european_geographical_*``) are
# NOT per-division and must not be parsed by the per-division section parsers,
# which would otherwise emit thousands of misattributed rows (and, e.g., collide
# a reference table's statistics with a real division's). Their aggregate content
# is valuable but belongs to a dedicated parser, not this discovery path.
_DIVISION_STEM_SUFFIXES = ("infantry", "armored", "airborne")

# Some Chandra ``ETO_Order_of_Battle.md`` files are whole-book dumps or empty
# stubs (skip), but one is a real single-division file misnamed after the book
# (it holds the 1st Infantry Division — the only source for it). Such a
# book-named file is included only when its content actually names a division,
# which distinguishes the real per-division file from the empty stub without
# hard-coding a division. A single division title is required (a true whole-book
# dump would name many and is left to a dedicated parser).
_BOOK_NAMED_STEMS = frozenset({"eto_order_of_battle"})
_DIVISION_TITLE_RE = re.compile(
    r"\b\d{1,3}(?:st|nd|rd|d|th)\s+(?:Infantry|Armored|Airborne)\s+Division\b",
    re.IGNORECASE,
)


def _is_division_markdown(path: Path) -> bool:
    """True if a markdown file is a per-division OOB source worth parsing.

    Per-division files are normally named for the division and end in a division
    type (e.g. ``100th_infantry``, ``10th_armored``, ``82nd_airborne``);
    aggregate/reference files (``00-missing``, ``abbreviations``, ``preface``,
    ``tables_of_*``, ...) are not and are excluded by name.

    A book-named file (``ETO_Order_of_Battle.md``) is a special case: one such
    file is a real single-division source misnamed after the book. It is
    included only when its content names exactly one division (the real file),
    which excludes the empty stub and any multi-division whole-book dump.
    """
    stem = path.stem.lower()
    if stem in _SKIP_STEMS:
        return False
    if stem.endswith(_DIVISION_STEM_SUFFIXES):
        return True
    if stem in _BOOK_NAMED_STEMS:
        return _names_single_division(path)
    return False


def _names_single_division(path: Path) -> bool:
    """True if a file's content names exactly one division (a per-division file).

    Distinguishes a misnamed single-division source (include) from an empty stub
    (zero titles) or a whole-book dump (many titles) without hard-coding which
    division it is.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    titles = {m.group(0).lower() for m in _DIVISION_TITLE_RE.finditer(text)}
    return len(titles) == 1


def _converge_enabled(config: dict) -> bool:
    """Whether OOB command-staff rows should converge into output/people/.

    Off by default (crosswalk stays a read-only artifact). Enable via
    ``ingestion.converge_people: true`` in config.yaml, or the
    ``OOB_CONVERGE_PEOPLE`` env var (``1``/``true``/``yes``) which overrides.
    """
    env = os.environ.get("OOB_CONVERGE_PEOPLE")
    if env is not None:
        return env.strip().lower() in {"1", "true", "yes"}
    return bool(config.get("ingestion", {}).get("converge_people", False))


def _convert_pdfs_enabled(config: dict) -> bool:
    """Whether Phase 0 should convert source PDFs to markdown first.

    Off by default. Enable via ``ingestion.convert_pdfs: true`` in config.yaml,
    or the ``PHASE0_CONVERT_PDFS`` env var (``1``/``true``/``yes``) which
    overrides. Digital-text PDFs are converted in-process; scanned PDFs are
    detected and deferred to Chandra OCR (no in-process conversion).
    """
    env = os.environ.get("PHASE0_CONVERT_PDFS")
    if env is not None:
        return env.strip().lower() in {"1", "true", "yes"}
    return bool(config.get("ingestion", {}).get("convert_pdfs", False))


def _convert_documents_enabled(config: dict) -> bool:
    """Whether Phase 0 should convert docx/epub/txt sources to markdown first.

    Off by default. Enable via ``ingestion.convert_documents: true`` in
    config.yaml or the ``PHASE0_CONVERT_DOCUMENTS`` env var. Converts the
    non-PDF/HTML text formats (Word, EPUB, plain text) to markdown so they enter
    the same discovery path as everything else (requirement #6).
    """
    if os.environ.get("PHASE0_CONVERT_DOCUMENTS") == "1":
        return True
    return bool(config.get("ingestion", {}).get("convert_documents", False))


def _translate_enabled(config: dict) -> bool:
    """Whether Phase 0 detects language + translates non-English markdown: the shared switch
    (src/ingestion/translation.translation_enabled - on by default; ``ingestion.translate:
    false`` or ``PHASE0_TRANSLATE=0`` turns it off). English documents pass through at no cost.
    See docs/current/dataquality/LANGUAGE_TRANSLATION.md.
    """
    from src.ingestion.translation import translation_enabled

    return translation_enabled(config)


def discover_oob_markdown(content_root: Path) -> List[Path]:
    """Find OOB Chandra markdown files under the content repository.

    Discovers per-division/section markdown from the two Chandra OCR output
    layouts, de-duplicated by resolved path:

    * ``*/ocr_output/*.md`` — the original layout (infantry, airborne, and
      low-numbered armored divisions).
    * ``*/*_chandra.md/*.md`` — a second layout whose directory name ends with
      ``_chandra.md`` (the high-numbered armored divisions: 10th-20th). Without
      this, those divisions are never ingested.
    * ``*/*_chandra*/**/*.md`` — the same Chandra family including a sibling
      ``_chandra`` tree (no ``.md`` suffix) with a nested subfolder; one file
      there is the 1st Infantry Division misnamed ``ETO_Order_of_Battle.md``.

    Inclusion is decided by :func:`_is_division_markdown`: per-division files
    (stem ending in a division type) are included by name; aggregate/reference
    files (``preface``, ``tables_of_*``, ``summary_of_*``, the empty book stub)
    are excluded; a book-named file is included only when its content names a
    single division. De-duplicated by resolved path.
    """
    files: List[Path] = []
    seen: set = set()

    def _add_markdown(directory: Path, recurse: bool = False) -> None:
        pattern = "**/*.md" if recurse else "*.md"
        for md in sorted(directory.glob(pattern)):
            if not _is_division_markdown(md):
                continue
            key = md.resolve()
            if key in seen:
                continue
            seen.add(key)
            files.append(md)

    for ocr_dir in content_root.rglob(_OCR_OUTPUT_DIRNAME):
        if ocr_dir.is_dir():
            _add_markdown(ocr_dir)

    # Match the whole Chandra family: ``*_chandra.md`` and ``*_chandra`` dirs,
    # recursing so nested per-division files (e.g. the misnamed 1st Infantry
    # ``ETO_Order_of_Battle.md``) are found. The content-aware filter keeps only
    # real per-division files, so recursion does not admit aggregate noise.
    for chandra_dir in content_root.rglob("*_chandra*"):
        if chandra_dir.is_dir():
            _add_markdown(chandra_dir, recurse=True)

    return sorted(files)


def discover_pdfs(content_root: Path) -> List[Path]:
    """Find source PDFs under the content repository.

    Returns every ``*.pdf`` under ``content_root`` (case-insensitive), excluding
    anything already inside an ``ocr_output`` directory (those are outputs, not
    sources). Used by the optional PDF->markdown pre-step.
    """
    pdfs: List[Path] = []
    seen: set = set()
    for pattern in ("*.pdf", "*.PDF"):
        for pdf in content_root.rglob(pattern):
            if not pdf.is_file():
                continue
            if _OCR_OUTPUT_DIRNAME in pdf.parts:
                continue
            key = pdf.resolve()
            if key in seen:
                continue
            seen.add(key)
            pdfs.append(pdf)
    return sorted(pdfs)


def _convert_source_pdfs(content_root: Path, logger) -> Tuple[int, int, int]:
    """Convert digital source PDFs to markdown in their ``ocr_output/`` dir.

    Scanned PDFs are detected and deferred to Chandra (not converted here).
    Digital PDFs are written to ``<pdf-dir>/ocr_output/<stem>.md`` so the
    existing markdown discovery picks them up unchanged.

    Returns: ``(converted, needs_ocr, other)`` counts.
    """
    pdfs = discover_pdfs(content_root)
    logger.info("[phase0 pre-step] Found %d source PDF(s)", len(pdfs))
    converted = needs_ocr = other = 0
    for pdf in pdfs:
        source_id = pdf.stem
        ocr_dir = pdf.parent / _OCR_OUTPUT_DIRNAME
        markdown_out = ocr_dir / f"{pdf.stem}.md"
        outcome = convert_pdf_to_markdown(pdf, source_id, markdown_out)
        if outcome.status == STATUS_CONVERTED:
            converted += 1
            logger.info("  converted %s -> %s", pdf.name, markdown_out)
        elif outcome.status == STATUS_NEEDS_OCR:
            needs_ocr += 1
            logger.info(
                "  %s: scanned, deferred to Chandra OCR (manifest: %s)",
                pdf.name,
                outcome.manifest_path,
            )
        else:
            other += 1
            logger.info("  %s: %s (%s)", pdf.name, outcome.status, outcome.note)
    logger.info(
        "[phase0 pre-step] PDF routing: %d converted, %d need OCR (Chandra), %d other",
        converted,
        needs_ocr,
        other,
    )
    return converted, needs_ocr, other


# Extension -> the media_type token convert_to_markdown expects.
_DOC_EXT_MEDIA: dict = {
    ".docx": "docx",
    ".epub": "epub",
    ".txt": "text",
    ".text": "text",
}


def discover_text_documents(content_root: Path) -> List[Path]:
    """Find docx/epub/txt source documents under the content repository.

    Excludes anything already inside an ``ocr_output`` directory (outputs) and
    any file whose converted markdown already sits beside it. Used by the
    optional document->markdown pre-step.
    """
    docs: List[Path] = []
    seen: set = set()
    for ext in _DOC_EXT_MEDIA:
        for path in content_root.rglob(f"*{ext}"):
            if not path.is_file() or _OCR_OUTPUT_DIRNAME in path.parts:
                continue
            key = path.resolve()
            if key not in seen:
                seen.add(key)
                docs.append(path)
    return sorted(docs)


def _convert_text_documents(content_root: Path, logger) -> Tuple[int, int]:
    """Convert docx/epub/txt sources to markdown in their ``ocr_output/`` dir.

    Each document is written to ``<dir>/ocr_output/<stem>.md`` so existing
    markdown discovery picks it up unchanged. Conversion failures (bad file, or
    pandoc unavailable for docx/epub) are logged and skipped, never fatal.

    Returns: ``(converted, skipped)`` counts.
    """
    docs = discover_text_documents(content_root)
    logger.info(
        "[phase0 pre-step] Found %d text document(s) (docx/epub/txt)", len(docs)
    )
    converted = skipped = 0
    for doc in docs:
        media_type = _DOC_EXT_MEDIA[doc.suffix.lower()]
        ocr_dir = doc.parent / _OCR_OUTPUT_DIRNAME
        markdown_out = ocr_dir / f"{doc.stem}.md"
        try:
            markdown = convert_to_markdown(doc, media_type)
        except ConverterUnavailable as exc:
            skipped += 1
            logger.warning("  %s: skipped (%s)", doc.name, exc)
            continue
        except ConverterError as exc:
            skipped += 1
            logger.warning("  %s: conversion failed (%s)", doc.name, exc)
            continue
        ocr_dir.mkdir(parents=True, exist_ok=True)
        markdown_out.write_text(markdown, encoding="utf-8")
        converted += 1
        logger.info("  converted %s -> %s", doc.name, markdown_out)
    logger.info(
        "[phase0 pre-step] Document routing: %d converted, %d skipped",
        converted,
        skipped,
    )
    return converted, skipped


def _translate_converted_markdown(
    content_root: Path,
    config: dict,
    cache_dir: Path,
    logger,
    deferred: Optional[List[Path]] = None,
) -> tuple:
    """Detect language + translate converted markdown to English, **per page**.

    Operates on ``<dir>/ocr_output/*.md`` (whatever the converters produced).
    Detection/translation is per PHYSICAL PAGE (``--paginate_output`` separators)
    because a scanned roll/document can mix languages page to page (e.g. an
    English cover sheet + a German transcript). For each file:

    * split into physical pages; detect each page's language;
    * English pages pass through untouched (no Grok translation call);
    * non-English pages are translated and prefixed with an inert
      translation-provenance marker (`<!-- translated from X by grok -->`);
    * if ANY page was translated, write the original to ``<stem>.orig.md``,
      overwrite ``<stem>.md`` with the reassembled English, and write a
      ``<stem>.lang.json`` sidecar (per-page languages + translator).

    Files with an existing ``.orig.md`` are skipped (idempotent re-runs). A file whose translation
    FAILED is left untouched (no ``.orig.md``, so the next run retries it) and appended to
    ``deferred``: the caller must not parse it, or untranslated text would enter the English-only
    stack.
    Returns ``(files_translated, files_passthrough)`` counts.
    """
    from src.grok_client import GrokClient  # pylint: disable=import-outside-toplevel
    from src.ingestion.translation import (  # pylint: disable=import-outside-toplevel
        normalize_pages_to_english,
    )

    md_files = sorted(content_root.glob(f"**/{_OCR_OUTPUT_DIRNAME}/*.md"))
    md_files = [p for p in md_files if not p.name.endswith(".orig.md")]
    logger.info(
        "[phase0 pre-step] Per-page language pass over %d markdown file(s)",
        len(md_files),
    )
    grok = GrokClient(cache_dir)
    model_name = config.get("api", {}).get("grok", {}).get("model")
    translated = passthrough = errors = 0
    for md_path in md_files:
        orig_path = md_path.with_suffix(".orig.md")
        if orig_path.exists():
            continue  # already translated on a prior run — idempotent skip
        # Fail-safe PER FILE (mirrors _parse_one_source): one file's translate/network error must
        # NOT abort the whole phase for every remaining file, and must be surfaced LOUDLY, not
        # swallowed (anti-swallow rule). The file is skipped; the rest still process.
        try:
            # Each converted file is one document starting at physical page 1.
            result = normalize_pages_to_english(
                md_path.read_text(encoding="utf-8"), 1, grok, model_name=model_name
            )
        except Exception as exc:  # noqa: BLE001 - surface, never swallow, the failure
            errors += 1
            _translate_failed(md_path, exc, deferred, logger)
            continue
        if not result.translated:
            passthrough += 1
            continue
        orig_path.write_text(result.original_markdown or "", encoding="utf-8")
        md_path.write_text(result.english_markdown, encoding="utf-8")
        _write_lang_sidecar(md_path, result)
        translated += 1
        logger.info(
            "  translated %s (languages: %s; %d/%d page(s) translated; original -> %s)",
            md_path.name,
            ", ".join(result.source_languages),
            sum(1 for p in result.pages if p.translated),
            len(result.pages),
            orig_path.name,
        )
    logger.info(
        "[phase0 pre-step] Per-page language pass: %d file(s) translated, "
        "%d all-English, %d error(s)",
        translated,
        passthrough,
        errors,
    )
    return translated, passthrough


def _translate_failed(md_path: Path, exc: Exception, deferred, logger) -> None:
    """One file's translation failed: log loudly and queue it as deferred (see
    :func:`_without_deferred`)."""
    if deferred is not None:
        deferred.append(md_path)
    logger.error("Phase 0 translate FAILED for %s: %s", md_path.name, exc)
    _observe(
        logger,
        "phase0_ingest.translate",
        loud=True,
        decision="error",
        file=md_path.name,
        detail=str(exc)[:120],
    )


def _without_deferred(sources: List[Path], deferred: List[Path]) -> List[Path]:
    """``sources`` minus the files whose translation failed, with ONE actionable alert naming
    them: they are left as they are (no ``.orig.md``) and retried on the next run, never parsed
    untranslated ("deferred yes, dropped never")."""
    if not deferred:
        return sources
    held = {p.resolve() for p in deferred}
    from src.utils.observe import observe_error

    observe_error(
        "phase0_ingest",
        "translation_deferred",
        note=f"{len(held)} file(s) could not be translated to English and were NOT parsed: "
        "they stay untranslated and are retried on the next run (see the translation "
        "alert for the cause).",
        files=", ".join(sorted(p.name for p in deferred))[:300],
    )
    return [p for p in sources if p.resolve() not in held]


def _write_lang_sidecar(md_path: Path, result) -> None:
    """Write the per-page language/translation provenance sidecar."""
    sidecar = md_path.with_suffix(".lang.json")
    sidecar.write_text(
        json.dumps(
            {
                "source_languages": result.source_languages,
                "translated": result.translated,
                "translator": result.translator,
                "pages": [
                    {
                        "page": p.page,
                        "source_language": p.source_language,
                        "translated": p.translated,
                    }
                    for p in result.pages
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _log_file_summary(index, count, md_path, summary, logger) -> list:
    """Log one file's parse result (rows/review/crosswalk/gaps); return gaps."""
    rows = sum(s["rows"] for s in summary["sections"].values())
    review = sum(s["review"] for s in summary["sections"].values())
    gaps = summary.get("coverage_gaps", [])
    crosswalk = (
        f", crosswalk {summary['crosswalk']['matched']}/"
        f"{summary['crosswalk']['links']} matched"
        if "crosswalk" in summary
        else ""
    )
    gap_note = (
        f", {len(gaps)} coverage gap(s): {', '.join(g['section'] for g in gaps)}"
        if gaps
        else ""
    )
    logger.info(
        "  (%d/%d) %s: %d row(s), %d for review%s%s",
        index,
        count,
        md_path.name,
        rows,
        review,
        crosswalk,
        gap_note,
    )
    return gaps


def _parse_one_source(
    index, sources, md_path, output_root, people_dir, converge_people, logger, counts
) -> Tuple[dict, list]:
    """Parse one source file (fail-safe) + emit its per-file decision OBSERV.

    Returns ``(totals_delta, gaps)``. A parse exception is NOT swallowed: it is
    logged LOUDLY, counted as an error, emitted as an anomaly OBSERV, and the
    file is skipped (control flow preserved: the original code would have raised
    the whole phase; here the remaining files still process and the error is
    surfaced, never hidden)."""
    delta = {"rows": 0, "review": 0, "merged": 0, "created": 0}
    try:
        summary = run_oob_markdown_file(
            md_path, output_root, people_dir, converge_people=converge_people
        )
    except Exception as exc:  # noqa: BLE001 - surface, never swallow, the failure
        counts["errors"] += 1
        logger.error("Phase 0 parse FAILED for %s: %s", md_path.name, exc)
        _observe(
            logger,
            "phase0_ingest.file",
            loud=True,
            decision="error",
            file=md_path.name,
            detail=str(exc)[:120],
        )
        return delta, []
    rows = sum(s["rows"] for s in summary["sections"].values())
    delta["rows"] = rows
    delta["review"] = sum(s["review"] for s in summary["sections"].values())
    if "emit" in summary:
        delta["merged"] = summary["emit"]["merged"]
        delta["created"] = summary["emit"]["created"]
    gaps = _log_file_summary(index, len(sources), md_path, summary, logger)
    # A file that parsed to ZERO rows is an empty-yield: LOUD, never silent.
    if rows == 0:
        counts["skipped"] += 1
        _observe(
            logger,
            "phase0_ingest.file",
            loud=True,
            decision="skipped",
            file=md_path.name,
            reason="zero_rows",
            gaps=len(gaps),
        )
    else:
        counts["converted"] += 1
        _observe(
            logger,
            "phase0_ingest.file",
            decision="converted",
            file=md_path.name,
            rows=rows,
            gaps=len(gaps),
        )
    return delta, gaps


def _parse_all_sources(
    sources, output_root, people_dir, converge_people, logger
) -> Tuple[dict, List[dict], dict]:
    """Parse every source file, logging each; return (totals, coverage, counts).

    ``totals`` accumulates rows/review/merged/created across files;
    ``coverage_report`` collects per-file section-coverage gaps; ``counts``
    carries the per-file decisions (converted/skipped/errors) for the
    phase-summary OBSERV. Each file is parsed fail-safe (an error is surfaced
    loudly + counted, never swallowed) so one bad file cannot hide the rest.
    """
    totals = {"rows": 0, "review": 0, "merged": 0, "created": 0}
    counts = {"converted": 0, "skipped": 0, "errors": 0}
    coverage_report: List[dict] = []
    for index, md_path in enumerate(sources, start=1):
        delta, gaps = _parse_one_source(
            index,
            sources,
            md_path,
            output_root,
            people_dir,
            converge_people,
            logger,
            counts,
        )
        for key in totals:
            totals[key] += delta[key]
        if gaps:
            coverage_report.append({"source_file": md_path.name, "gaps": gaps})
    return totals, coverage_report, counts


def _write_coverage_report(output_root: Path, report: List[dict], logger) -> None:
    """Persist the per-file section-coverage gaps to output/oob/coverage.

    A coverage gap is a section marker present in a source file that produced no
    parsed rows (a silently-skipped region). Writing them makes the gaps a
    reviewable artifact rather than an invisible omission. Nothing is written
    when there are no gaps beyond an empty report (so a clean run is explicit).
    """
    from src.utils.file_lock import write_json_with_lock

    total_gaps = sum(len(entry["gaps"]) for entry in report)
    out_path = output_root / "oob" / "coverage" / "report.json"
    write_json_with_lock(
        out_path,
        {
            "files_with_gaps": len(report),
            "total_gaps": total_gaps,
            "reports": report,
        },
    )
    logger.info(
        "Coverage report: %d file(s) with gaps, %d total gap(s) -> %s",
        len(report),
        total_gaps,
        out_path,
    )


def _emit_phase_summary(logger, files_in: int, counts: dict) -> None:
    """Emit the phase-completion OBSERV summary (fail-safe, loud on anomaly).

    ``status=anomaly`` when any file errored, or when NO file converted while
    there were files to process (an empty-yield phase is never reported as a
    neutral ok). Otherwise ``status=ok``."""
    converted = counts["converted"]
    errors = counts["errors"]
    anomaly = errors > 0 or (converted == 0 and files_in > 0)
    _observe(
        logger,
        "phase0_ingest.summary",
        loud=anomaly,
        files_in=files_in,
        converted=converted,
        skipped=counts["skipped"],
        errors=errors,
        status="anomaly" if anomaly else "ok",
    )


def _reconcile_cross_file(output_root: Path, logger) -> None:
    """Run the cross-FILE OOB integrity pass over the persisted section rows and surface
    findings LOUDLY (anti-swallow). The per-file parsers cannot see the cross-file picture
    (misfiled byte-identical STATISTICS blocks = one division duplicated + another silently
    vanished; a source that produced zero rows; one division scattered across files). This
    wires the previously-unwired reconcile detector in so those silent-loss classes become a
    greppable, actionable report + OBSERV. Fail-safe: reconciliation must never abort the phase.
    """
    from src.ingestion.oob_markdown.reconcile import (
        reconcile_oob,
        write_reconcile_report,
    )

    try:
        report = reconcile_oob(output_root)
        write_reconcile_report(output_root, report)
    except (
        Exception
    ) as exc:  # noqa: BLE001 - reconcile is best-effort, never abort the phase
        _observe(
            logger,
            "phase0_ingest.reconcile",
            loud=True,
            decision="error",
            detail=str(exc)[:120],
        )
        return

    errors = report.error_count
    warnings = report.warning_count
    if errors:
        # A real data-integrity anomaly a human MUST resolve (misfiled duplicate / vanished
        # division). status=error — a genuine anomaly, not a benign 0.
        _observe(
            logger,
            "phase0_ingest.reconcile",
            loud=True,
            decision="integrity_error",
            errors=errors,
            warnings=warnings,
            status="error",
        )
    elif warnings:
        _observe(
            logger,
            "phase0_ingest.reconcile",
            loud=True,
            decision="integrity_warning",
            warnings=warnings,
            status="warn",
        )
    else:
        _observe(
            logger,
            "phase0_ingest.reconcile",
            decision="clean",
            status="ok",
        )


def main() -> None:
    """Main entry point for Phase 0."""
    base_dir = Path(__file__).parent
    config = load_config(base_dir / "config.yaml")
    paths = get_paths(config, base_dir)

    log_config = config.get("logging", {})
    logger = setup_logging(
        level=log_config.get("level", "INFO"),
        log_file=log_config.get("file"),
        console=log_config.get("console", True),
    )

    logger.info("Phase 0: ingestion normalization (OOB markdown -> structured rows)")

    content_root = paths["content_root"]
    output_root = paths["output_root"]
    people_dir = output_root / "people"
    output_root.mkdir(parents=True, exist_ok=True)

    converge_people = _converge_enabled(config)
    if converge_people:
        logger.info(
            "OOB->people convergence ENABLED: command-staff rows will be "
            "emitted/merged into %s for dedup unification",
            people_dir,
        )

    if _convert_pdfs_enabled(config):
        logger.info(
            "[phase0 pre-step] PDF->markdown conversion ENABLED "
            "(digital in-process; scanned deferred to Chandra)"
        )
        _convert_source_pdfs(content_root, logger)

    if _convert_documents_enabled(config):
        logger.info(
            "[phase0 pre-step] Document->markdown conversion ENABLED "
            "(docx/epub/txt via pandoc/text)"
        )
        _convert_text_documents(content_root, logger)

    deferred: List[Path] = []
    if _translate_enabled(config):
        logger.info(
            "[phase0 pre-step] Language detection + translation ENABLED "
            "(non-English markdown -> English via Grok; original kept)"
        )
        _translate_converted_markdown(
            content_root, config, paths["api_cache"], logger, deferred=deferred
        )

    logger.info("[phase0 step 1/2] Scanning for OOB markdown under %s", content_root)
    sources = _without_deferred(discover_oob_markdown(content_root), deferred)
    logger.info("Found %d OOB markdown file(s)", len(sources))

    logger.info("[phase0 step 2/2] Parsing %d file(s)", len(sources))
    totals, coverage_report, counts = _parse_all_sources(
        sources, output_root, people_dir, converge_people, logger
    )
    _write_coverage_report(output_root, coverage_report, logger)
    _reconcile_cross_file(output_root, logger)

    logger.info(
        "Phase 0 %s: %d file(s), %d row(s), %d flagged for review",
        "INCOMPLETE (files deferred)" if deferred else "complete",
        len(sources),
        totals["rows"],
        totals["review"],
    )
    _emit_phase_summary(logger, len(sources), counts)
    total_merged = totals["merged"]
    total_created = totals["created"]
    if converge_people:
        logger.info(
            "OOB->people convergence: %d merged into existing, %d new people minted "
            "(dedup will unify new ones)",
            total_merged,
            total_created,
        )
    _exit_if_deferred(deferred, logger)


def _exit_if_deferred(deferred: List[Path], logger) -> None:
    """Exit 1 (the code an ordinary failure gives, so the queue/alerting retries the run) when
    any file's translation was deferred. Called AFTER the other files were processed."""
    if deferred:
        logger.error(
            "Phase 0 exiting 1: %d file(s) deferred (untranslated, not parsed); the run is "
            "retried and picks them up again",
            len(deferred),
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()

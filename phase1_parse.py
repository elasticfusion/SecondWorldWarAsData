"""Phase 1: Parse markdown content into structured JSON."""

import json
import os
import re
from pathlib import Path

from src.discovery import discover_content_structure
from src.utils.deterministic_ids import book_id
from src.parser import parse_chapter
from src.utils.config import load_config, get_paths
from src.utils.logger import setup_logging
from src.utils.observe import observe, observe_error, observe_warn


def _repo_relative(file_path) -> str:
    """Return a repo-relative path string for provenance (avoids leaking the absolute host
    path into parsed JSON that syncs to S3). Falls back to the basename if the file is not
    under the current working directory, and to "" when there is no path."""
    if not file_path:
        return ""
    try:
        p = Path(file_path)
        return str(p.relative_to(Path.cwd()))
    except (ValueError, OSError, TypeError):
        try:
            return Path(file_path).name
        except (TypeError, OSError):
            return str(file_path)


def _doc_to_dict(doc):
    """Convert a MarkdownDocument to a serializable dict."""
    return {
        "book": doc.book,
        "BookID": book_id(doc.book),
        "chapter_number": doc.chapter_number,
        "chapter_title": doc.chapter_title,
        "section_id": doc.section_id,
        "author": doc.author,
        "series": doc.series,
        "license": doc.license,
        # the printing and the uploaded object: a reference to this text names its edition
        "copyright_date": getattr(doc, "copyright_date", "") or None,
        "edition": getattr(doc, "edition", "") or None,
        "source_key": getattr(doc, "source_key", "") or None,
        "source_format": getattr(doc, "source_format", "") or None,
        "source_file": _repo_relative(doc.file_path),
        "_source_url": doc.source_url,
        "paragraphs": [_paragraph_dict(p) for p in doc.paragraphs],
        "images": [img.to_dict() for img in doc.images],
        "maps": [
            {
                "url": m.url,
                "description": m.description,
                "map_id": m.map_id,
                "paragraph_number": m.paragraph_number,
                "references": m.references,
            }
            for m in doc.maps
        ],
        "footnotes": [f.to_dict() for f in doc.footnotes],
        # Page-marker provenance (anchor/separator -> paragraph mapping): a first-class populated
        # model field that was previously dropped from serialization, losing the explicit
        # page-structure provenance even though per-paragraph page_number survived.
        "page_markers": [
            {
                "page_number": pm.page_number,
                "paragraph_number": pm.paragraph_number,
                "marker_type": pm.marker_type,
            }
            for pm in doc.page_markers
        ],
        **({"table_hints": doc.table_hints} if doc.table_hints else {}),
    }


def _paragraph_dict(p) -> dict:
    """One paragraph of a parsed chapter (whole-chapter and chunk files alike)."""
    return {
        "absolute_number": p.absolute_number,
        "text": p.text,
        "page_number": p.page_number,
        **(
            {"page_end": p.page_end} if getattr(p, "page_end", None) is not None else {}
        ),
        "section_id": p.section_id,
        "source_file": p.source_file,
        **(
            {"page_numbers": p.page_numbers} if getattr(p, "page_numbers", None) else {}
        ),
        **({"is_quote": True} if p.is_quote else {}),
        **({"quote_attribution": p.quote_attribution} if p.quote_attribution else {}),
        **(
            {"translated_from": p.translated_from}
            if getattr(p, "translated_from", None)
            else {}
        ),
    }


def _is_footnotes_chapter(doc):
    """Check if a document is a footnotes/endnotes chapter."""
    title_match = any(
        kw in doc.chapter_title.lower() for kw in ["footnote", "endnote", "notes"]
    )
    text_match = doc.paragraphs and any(
        kw in doc.paragraphs[0].text.lower() for kw in ["footnote", "endnote"]
    )
    return title_match or text_match


def _save_footnotes_chapter(doc, section_suffix, book_output, logger):
    """Extract and save footnote/endnote definitions. Returns True if saved."""
    notes_content = []
    for para in doc.paragraphs:
        match = re.match(r"^\[?(\d+)\]?\.?\s+(.+)", para.text)
        if match:
            notes_content.append(
                {"number": int(match.group(1)), "text": match.group(2).strip()}
            )

    if not notes_content:
        return False

    is_endnotes = "endnote" in (
        doc.chapter_title.lower()
        + (doc.paragraphs[0].text.lower() if doc.paragraphs else "")
    )
    file_suffix = "endnotes" if is_endnotes else "footnotes"
    # Include the section suffix (like every other writer) so multiple footnotes/notes
    # subsections of one chapter (6a/6b/...) do NOT collide onto one path and silently
    # overwrite each other.
    notes_file = (
        book_output / f"chapter{doc.chapter_number}{section_suffix}-{file_suffix}.json"
    )
    notes_data = {
        "book": doc.book,
        "BookID": book_id(doc.book),
        "chapter_number": doc.chapter_number,
        "chapter_title": doc.chapter_title,
        file_suffix: notes_content,
    }
    from src.utils.file_lock import write_json_with_lock

    if not write_json_with_lock(notes_file, notes_data):
        # Guard/validation block -> LOUD, never a silent raw write (anti-swallow + raw-write gate).
        observe_error(
            "phase1",
            "footnotes_dropped",
            book=doc.book,
            chapter=doc.chapter_number,
            file=notes_file.name,
            note="the footnotes file was not written (schema guard or lock refused it); "
            "see the preceding refusal alert and re-run phase 1 for the book",
        )
        return False
    logger.info(
        f"  Saved: {notes_file.name} ({len(notes_content)} {file_suffix} with content)"
    )
    return True


def _save_split_chapter(doc, book_output, logger):
    """Split a large chapter into chunks and save. Returns True if split."""
    total_chars = sum(len(p.text) for p in doc.paragraphs)
    if total_chars <= 400000:
        return False

    logger.warning(
        f"  Large chapter: {total_chars:,} chars ({len(doc.paragraphs)} paragraphs)"
    )
    chunk_size = 50
    overlap = 3
    i = 0
    chunk_idx = 0
    # Estimate total chunks up front so the suffix width is stable and sortable.
    step = chunk_size - overlap
    total_chunks = max(1, (len(doc.paragraphs) + step - 1) // step)
    width = max(2, len(str(total_chunks - 1)))
    chunks_written = 0
    chunks_dropped = 0
    while i < len(doc.paragraphs):
        chunk_paras = doc.paragraphs[i : i + chunk_size]
        # Zero-padded numeric suffix (e.g. "c00", "c01", ...): filesystem-safe
        # and correctly ordered for any chunk count. A bare chr(97+idx) scheme
        # overflowed past 26 chunks into punctuation/non-ASCII bytes ({ | } ~ ...)
        # and could collide, corrupting large-document output.
        chunk_suffix = f"c{chunk_idx:0{width}d}"
        chunk_file = (
            book_output / f"chapter{doc.chapter_number}{chunk_suffix}-parsed.json"
        )
        chunk_data = _doc_to_dict(doc)
        chunk_data["section_id"] = f"{doc.section_id or 'full'}-{chunk_suffix}"
        chunk_data["paragraphs"] = [_paragraph_dict(p) for p in chunk_paras]
        _keep_chunk_figures(
            chunk_data, {p.absolute_number for p in chunk_paras}, chunk_idx == 0
        )
        from src.utils.file_lock import write_parsed_with_guard

        if write_parsed_with_guard(chunk_file, chunk_data):
            chunks_written += 1
            logger.info(
                f"  Saved: {chunk_file.name} ({len(chunk_paras)} paragraphs, chunk {chunk_idx + 1})"
            )
        else:
            chunks_dropped += 1
            logger.error(
                f"  DROPPED schema-invalid parse {chunk_file.name} — re-parse needed"
            )
        # Advance by chunk_size minus overlap (so chunks share boundary paragraphs)
        i += chunk_size - overlap
        chunk_idx += 1
    observe(
        "phase1",
        "split",
        status="ok",
        book=doc.book,
        chapter=doc.chapter_number,
        chunks_written=chunks_written,
        chunks_dropped=chunks_dropped,
    )
    return True


def _keep_chunk_figures(chunk_data, numbers, first: bool) -> None:
    """A chunk of a split chapter carries only the images anchored in its paragraphs, and the
    maps it cites or prints (their references narrowed to it) - never every figure of the
    chapter in every chunk. A figure with no anchor (paragraph 0: a leading image, or one the
    parser could not place) is the chapter's: kept in the ``first`` chunk only. A paragraph two
    chunks share (the overlap) may give both one."""

    def here(number) -> bool:
        return number in numbers or (not number and first)

    chunk_data["images"] = [
        i for i in chunk_data["images"] if here(i.get("paragraph_number"))
    ]
    maps = []
    for m in chunk_data["maps"]:
        refs = [r for r in m["references"] if r.get("paragraph_number") in numbers]
        if refs or here(m.get("paragraph_number")):
            maps.append({**m, "references": refs})
    chunk_data["maps"] = maps


def _save_endnote_refs(doc, section_suffix, book_output, logger):
    """Save endnote/footnote references from main content."""
    if not doc.footnotes:
        return
    has_urls = any(f.url for f in doc.footnotes)
    if not has_urls:
        return
    endnotes_file = (
        book_output / f"chapter{doc.chapter_number}{section_suffix}-endnotes.json"
    )
    endnotes_data = {
        "book": doc.book,
        "BookID": book_id(doc.book),
        "chapter_number": doc.chapter_number,
        "chapter_title": doc.chapter_title,
        "endnotes": [f.to_dict() for f in doc.footnotes],
    }
    from src.utils.file_lock import write_json_with_lock

    if not write_json_with_lock(endnotes_file, endnotes_data):
        observe_error(
            "phase1",
            "endnotes_dropped",
            book=doc.book,
            chapter=doc.chapter_number,
            file=endnotes_file.name,
            note="the endnotes file was not written (schema guard or lock refused it); "
            "see the preceding refusal alert and re-run phase 1 for the book",
        )
        return
    logger.info(f"  Saved: {endnotes_file.name} ({len(doc.footnotes)} endnotes)")


def _process_document(doc, book_output, logger):
    """Process a single parsed document — save as JSON, handling special cases."""
    section_suffix = doc.section_id if doc.section_id else "full"

    if _is_footnotes_chapter(doc):
        _save_footnotes_chapter(doc, section_suffix, book_output, logger)
        return

    if _save_split_chapter(doc, book_output, logger):
        # A split (>400k) chapter still has footnote URLs -> its endnote-refs artifact must be
        # written too (M3: the early return previously skipped it, silently losing endnotes for
        # every large chapter).
        _save_endnote_refs(doc, section_suffix, book_output, logger)
        return

    output_file = (
        book_output / f"chapter{doc.chapter_number}{section_suffix}-parsed.json"
    )
    output_data = _doc_to_dict(doc)

    # Skip if the parsed content hasn't changed (prevents an S3 notification cascade). Hash ALL
    # provenance-bearing fields (the serialized dict), NOT just paragraph text — otherwise a
    # re-parse that newly extracts a map/image/footnote/page-marker (unchanged prose) would be
    # skipped as "unchanged" and the new provenance never written (M4).
    import hashlib

    source_hash = hashlib.md5(
        json.dumps(output_data, sort_keys=True, ensure_ascii=False).encode(),
        usedforsecurity=False,
    ).hexdigest()
    output_data["_source_hash"] = source_hash
    if output_file.exists():
        try:
            existing = json.loads(output_file.read_text(encoding="utf-8"))
            if existing.get("_source_hash") == source_hash:
                logger.info(f"  Skipped: {output_file.name} (unchanged)")
                return
        except Exception as e:
            # NOT a parse failure — the existing file couldn't be read for the unchanged-skip
            # check; we fall through and re-write (safe). Surface it canonically (was a
            # mislabeled "Parse step failed" warning).
            observe(
                "phase1",
                "hash_compare_read_failed",
                status="warn",
                file=output_file.name,
                reason=type(e).__name__,
            )

    from src.utils.file_lock import write_parsed_with_guard

    if write_parsed_with_guard(output_file, output_data):
        logger.info(f"  Saved: {output_file.name} ({len(doc.paragraphs)} paragraphs)")
        if len(doc.paragraphs) == 0:
            observe(
                "phase1",
                "chapter_empty",
                status="warn",
                book=doc.book,
                chapter=doc.chapter_number,
                file=output_file.name,
            )
    else:
        logger.error(
            f"  DROPPED schema-invalid parse {output_file.name} — re-parse needed"
        )

    _save_endnote_refs(doc, section_suffix, book_output, logger)


def _observe_phase1_book(book_name, chapters, book_output, logger) -> None:
    """Emit canonical phase1.parsed (or phase1.skipped anomaly) for one book. Fail-safe."""
    try:
        produced = sum(1 for _ in book_output.glob("*-parsed.json"))
        paragraphs = 0
        read_failed = 0
        for pf in book_output.glob("*-parsed.json"):
            try:
                paragraphs += len(json.loads(pf.read_text()).get("paragraphs") or [])
            except Exception as _pe:  # noqa: BLE001
                read_failed += 1
                observe_warn(
                    "phase1",
                    "paragraph_count_read_failed",
                    file=pf.name,
                    reason=type(_pe).__name__,
                    note="paragraph total undercounted; fix or re-parse the file",
                )
        if produced:
            observe(
                "phase1",
                "parsed",
                status="ok",
                book=book_name,
                chapters=len(chapters),
                parsed_files=produced,
                paragraphs=paragraphs,
                read_failed=read_failed,
            )
        else:
            observe(
                "phase1",
                "skipped",
                status="warn",
                book=book_name,
                reason="no_parsed_output",
                chapters=len(chapters),
            )
    except Exception as _e:  # noqa: BLE001 - OBSERV must never crash the phase
        observe(
            "phase1",
            "observe_failed",
            status="warn",
            book=book_name,
            reason=type(_e).__name__,
        )


def _enforce_book_slug(doc, book_name: str) -> None:
    """A chapter's ``book`` IS its folder slug (immutable, src/ingestion/book_slug): the parsed
    data, its EventIDs (``event_id(book, ...)``) and its BookID all derive from it. A chapter meta
    naming another ``book`` (hand-written, legacy, an import script) would otherwise give the same
    book a second identity: the slug wins, loudly."""
    if not book_name or doc.book == book_name:
        return
    from src.utils.observe import observe_error

    observe_error(
        "phase1",
        "book_slug_mismatch",
        note=(
            "the chapter meta's book differs from its folder: the folder slug is used (the "
            "book's identity); correct the chapter meta's book to the slug"
        ),
        book=book_name,
        meta_book=str(doc.book)[:80],
        chapter=getattr(doc, "chapter_number", ""),
    )
    doc.book = book_name


def _book_figures(book_name, book_dir):
    """The book's own figures report (src/ingestion/book_figures.ensure: built once from an OCR'd
    PDF, stored under contentrepository/<book>/_figures/), else the stored one (a local run: no
    S3 to read the OCR from or store figures in - never a parse that drops them), else None.
    """
    from src.ingestion import book_figures

    bucket = os.environ.get("S3_BUCKET", "")
    in_task = os.environ.get("ECS_CONTAINER_METADATA_URI_V4") or os.environ.get(
        "ECS_TASK_ID"
    )
    if not (bucket and in_task):
        return book_figures.stored(Path(book_dir))
    import tempfile

    import boto3

    with tempfile.TemporaryDirectory(prefix="figures-") as work:
        return book_figures.ensure(
            boto3.client("s3"), bucket, book_name, Path(book_dir), Path(work)
        )


def _chapter_error(logger, book_name, chapter_group, error) -> None:
    logger.error(
        "phase1 chapter traceback (book=%s chapter=%s)",
        book_name,
        getattr(chapter_group, "chapter_number", "?"),
        exc_info=True,
    )
    observe_error(
        "phase1",
        "chapter_error",
        book=book_name,
        chapter=getattr(chapter_group, "chapter_number", "?"),
        reason=type(error).__name__,
        note="the chapter was not parsed; the traceback is in the log line before this one. "
        "Fix the cause and re-run phase 1 for the book",
    )


def _parse_one_book(
    book_name,
    chapters,
    book_output,
    parsed_offset,
    total_chapters,
    repair_structure,
    logger,
    figures=None,
):
    """Parse every chapter in one book, give the book's chapters its figures (``figures``: its
    figures report; assigned book-wide, src/ingestion/book_figures.attach_book), then save them.
    Fail-safe per chapter: one bad chapter (malformed meta/file) is logged + counted + skipped,
    never aborting the rest. Returns ``(chapters_processed, chapter_errors)``."""
    from src.ingestion import book_figures

    parsed, errors = [], 0
    for processed, chapter_group in enumerate(chapters):
        logger.info(
            "  Parsing %s ch%s (%d/%d)",
            book_name,
            chapter_group.chapter_number,
            parsed_offset + processed + 1,
            total_chapters,
        )
        try:
            documents = parse_chapter(
                chapter_group, apply_structure_repair=repair_structure
            )
        except Exception as _e:  # noqa: BLE001 - one bad chapter must not abort the run
            errors += 1
            _chapter_error(logger, book_name, chapter_group, _e)
            continue
        for doc in documents:
            _enforce_book_slug(doc, book_name)
            parsed.append((chapter_group, doc))
    narrative = [doc for _g, doc in parsed if not _is_footnotes_chapter(doc)]
    counts = book_figures.attach_book(narrative, figures, book_name)
    coverage = book_figures.Coverage(book_name)
    for doc in narrative:
        coverage.add(doc)
    coverage.observe(counts["unplaced"])
    failed = set()
    for chapter_group, doc in parsed:
        try:
            _process_document(doc, book_output, logger)
        except Exception as _e:  # noqa: BLE001 - one bad chapter must not abort the run
            if id(chapter_group) not in failed:
                errors += 1
                failed.add(id(chapter_group))
            _chapter_error(logger, book_name, chapter_group, _e)
    return len(chapters), errors


def main():
    """Main entry point for Phase 1."""
    base_dir = Path(__file__).parent
    config = load_config(base_dir / "config.yaml")
    paths = get_paths(config, base_dir)

    log_config = config.get("logging", {})
    logger = setup_logging(
        level=log_config.get("level", "INFO"),
        log_file=log_config.get("file"),
        console=log_config.get("console", True),
    )

    logger.info("Phase 1: file discovery and parsing")

    # Opt-in: in-memory Chandra markdown structure repair (block-quote
    # re-marking) during parsing. Off by default; enable via
    # ingestion.repair_markdown_structure: true in config.yaml or the
    # PHASE1_REPAIR_STRUCTURE env var. Mirrors the convert_pdfs/converge_people
    # opt-in convention.
    repair_structure = (
        bool(config.get("ingestion", {}).get("repair_markdown_structure", False))
        or os.environ.get("PHASE1_REPAIR_STRUCTURE") == "1"
    )
    if repair_structure:
        logger.info(
            "[phase1] markdown structure repair ENABLED "
            "(block quotes re-marked in-memory; preserved as is_quote paragraphs)"
        )

    content_root = paths["content_root"]
    logger.info("[phase1 step 1/2] Scanning content: %s", content_root)

    structure = discover_content_structure(content_root)

    total_chapters = sum(len(ch) for ch in structure.values())
    logger.info("Found %d book(s), %d chapter(s) total", len(structure), total_chapters)
    for book_name, chapters in structure.items():
        logger.info("  %s: %d chapter(s)", book_name, len(chapters))

    output_root = paths["output_root"]
    output_root.mkdir(exist_ok=True)

    from src.utils.config import get_content_root

    content_root_out = get_content_root(paths)
    content_root_out.mkdir(parents=True, exist_ok=True)

    logger.info("[phase1 step 2/2] Parsing %d chapters", total_chapters)
    parsed = 0
    chapter_errors = 0
    for book_name, chapters in structure.items():
        book_output = content_root_out / book_name
        book_output.mkdir(exist_ok=True)

        book_parsed, book_errors = _parse_one_book(
            book_name,
            chapters,
            book_output,
            parsed,
            total_chapters,
            repair_structure,
            logger,
            figures=_book_figures(book_name, content_root / book_name),
        )
        parsed += book_parsed
        chapter_errors += book_errors

        # Record the AUTHORITATIVE section count for this book = the number of parse artifacts
        # Phase 1 actually PRODUCED. This is the independent source of truth the run-scope guard
        # reconciles Phase 2's work-set against (Phase 1 reports its own output; Phase 2 does NOT
        # re-glob to derive the expectation). See src/utils/run_scope.py.
        try:
            from src.utils.run_scope import record_scope

            produced = sum(1 for _ in book_output.glob("*-parsed.json"))
            record_scope(output_root, book_name, produced, phase="phase1")
        except Exception as _e:  # noqa: BLE001 - recording must never crash the phase
            logger.debug("run_scope record skipped for %s: %s", book_name, _e)

        # Canonical domain observability (mirrors Phase 2/3). Fail-safe.
        _observe_phase1_book(book_name, chapters, book_output, logger)

    logger.info("Phase 1 complete: %d chapters parsed", parsed)
    observe(
        "phase1",
        "summary",
        status=("ok" if parsed else "error"),
        outcome=("parsed" if parsed else "zero_parsed"),
        books=len(structure),
        chapters_parsed=parsed,
        chapter_errors=chapter_errors,
        note=(
            ""
            if parsed
            else "Phase 1 parsed no chapter: check the book's chapter files under "
            "contentrepository/<book>/ and the chapter_error lines above, then re-run Phase 1"
        ),
    )
    try:
        from src.utils.referential_integrity import run_for_phase as _ref_enforce

        _ref_enforce(output_root, phase="Phase 1")
    except Exception as _e:  # enforcement must never crash a phase
        logger.warning("referential-integrity enforcement skipped: %s", _e)


if __name__ == "__main__":
    main()

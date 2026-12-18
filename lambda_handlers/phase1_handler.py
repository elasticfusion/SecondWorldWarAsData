"""Lambda handler for Phase 1: Parse markdown to JSON.

Triggered by S3 event (via SNS) when markdown files are uploaded to content/ prefix.
"""

import logging
import os
import re
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

from src.utils.observe import observe, observe_warn, observe_warn_counted  # noqa: E402
from src.utils.config import get_aws_region  # noqa: E402

logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))

# A book_name is a single S3 path segment used to build a prefix. Restrict it to
# a safe charset so a hostile/garbage key can't inject path separators or
# traversal into the storage prefix we list.
_BOOK_NAME_RE = re.compile(r"[A-Za-z0-9 _-]+")


def _safe_book_name(key: str) -> str:
    """Extract and validate the book name from an S3 key (``content/{Book}/...``).

    Guards against (1) keys with fewer than 2 segments (IndexError) and
    (2) book names outside the safe charset. On either failure emits a LOUD
    OBSERV phase1.book_rejected and returns a safe sentinel fallback.
    """
    segments = key.split("/")
    if len(segments) < 2 or not segments[1]:
        observe(
            "phase1",
            "book_rejected",
            status="warn",
            key=key,
            reason="too_few_segments",
        )
        return "_unknown_book"
    book_name = segments[1]
    if not _BOOK_NAME_RE.fullmatch(book_name):
        observe(
            "phase1",
            "book_rejected",
            status="warn",
            key=key,
            book=book_name,
            reason="invalid_charset",
        )
        return "_unknown_book"
    return book_name


def handler(event, _context):
    """Process SNS → S3 event: parse uploaded markdown content."""
    from src.utils.config import load_config
    from src.utils.storage import S3Storage

    config = load_config()
    region = get_aws_region(config)

    records = _extract_s3_records(event)
    results = {"processed": 0, "failed": 0}

    for bucket, key in records:
        try:
            storage = S3Storage(bucket=bucket, region=region)
            book_name = _safe_book_name(key)  # content/{BookName}/...
            logger.info("Parsing: %s/%s", bucket, key)

            # Download to temp dir for local parsing
            with tempfile.TemporaryDirectory() as tmpdir:
                skipped = _download_book(storage, book_name, Path(tmpdir))
                _run_parse(Path(tmpdir), book_name, storage)

            results["processed"] += 1
            if isinstance(skipped, int) and skipped:
                _say_partial(results, book_name, skipped)
        except Exception as e:
            logger.error("Failed to parse %s: %s", key, e)
            results["failed"] += 1

    return results


def _say_partial(results: dict, book_name: str, held: int) -> None:
    """The book was parsed WITHOUT ``held`` file(s) the AV gate holds back (not known clean, or
    blocked): say so in the result and in a counted warning, so a partial parse is never read as a
    complete one."""
    results["held"] = results.get("held", 0) + held
    results["partial"] = f"partial parse, {results['held']} held"
    observe_warn_counted(
        "phase1",
        "partial_parse",
        key=(book_name,),
        every=1,
        book=book_name,
        held=held,
        note=f"{book_name} was parsed without {held} file(s) the AV gate holds back (held or "
        "blocked: see the av.upload_refused lines). Re-run Phase 1 for the book once the 15-minute "
        "AV drain has cleared them",
    )


def _extract_s3_records(event: dict) -> list[tuple[str, str]]:
    """Extract (bucket, key) pairs from SNS → S3 event."""
    from lambda_handlers._handler_common import extract_s3_records

    return extract_s3_records(event)


def _download_book(storage, book_name: str, tmpdir: Path) -> int:
    """Download all content files for a book to local temp dir.

    ``path`` is a FULL S3 key from storage.list_files and may contain ``..``.
    Each resolved destination MUST stay under ``tmpdir`` or it is skipped with a
    loud OBSERV phase1.path_traversal_blocked (never write outside tmpdir).
    Returns how many files the AV gate refused (held or blocked), which were not downloaded.
    """
    tmp_root = tmpdir.resolve()
    prefix = f"contentrepository/{book_name}"
    from src.ingestion.av_scan import refuse_blocked

    contained = []
    for path in storage.list_files(prefix, "*"):
        resolved = (tmpdir / path).resolve()
        # Containment check BEFORE any read/write (and before any S3 lookup). is_relative_to 3.9+.
        if resolved != tmp_root and not resolved.is_relative_to(tmp_root):
            observe(
                "phase1",
                "path_traversal_blocked",
                status="warn",
                book=book_name,
                key=path,
                resolved=resolved,
            )
            continue
        contained.append(path)
    # an upload whose AV quarantine move failed is never parsed (the ONE check, av_scan)
    # (a marker that cannot be read raises, alerted: Phase 1 fails rather than parse zero files)
    allowed = refuse_blocked(
        storage.s3,
        storage.bucket,
        contained,
        then="Phase 1 for this book fails and is not recorded as parsed (zero files are NOT "
        "parsed silently); fix the Phase 1 role's s3:ListBucket on the bucket and s3:GetObject "
        "on av-scan/blocked/, then re-run Phase 1",
    )
    for path in allowed:
        local = tmpdir / path
        data = storage.read_bytes(path)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)
    return len(contained) - len(allowed)


def _run_parse(tmpdir: Path, book_name: str, storage) -> None:
    """Run Phase 1 parsing and upload results to storage."""
    from src.discovery import discover_content_structure
    from src.parser import parse_chapter

    output_dir = tmpdir / "output" / book_name
    output_dir.mkdir(parents=True, exist_ok=True)

    # Discover chapter structure within the downloaded book
    structure = discover_content_structure(tmpdir / "content")
    chapters = structure.get(book_name, [])
    if not chapters:
        observe_warn("phase1", "skipped", book=book_name, reason="no_chapters")
        logger.warning("No chapters found for %s", book_name)
        return

    parsed_files = 0
    for chapter_group in chapters:
        for doc in parse_chapter(chapter_group):
            if _write_parsed_doc(doc, book_name, storage):
                parsed_files += 1

    if parsed_files:
        observe(
            "phase1",
            "parsed",
            status="ok",
            book=book_name,
            chapters=len(chapters),
            parsed_files=parsed_files,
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


def _doc_to_output(doc) -> dict:
    """Build the serializable parsed-output dict for one document.

    Delegates to the CANONICAL phase1_parse._doc_to_dict so the Lambda path emits the SAME shape as
    the CLI path (incl. is_quote / quote_attribution / table_hints). Previously this was a divergent
    copy that silently dropped quote provenance (Phase-1 review P2-A drift). Fail-safe: falls back to
    a minimal local serialization only if the shared helper can't be imported.
    """
    try:
        from phase1_parse import _doc_to_dict

        return _doc_to_dict(doc)
    except Exception as e:  # noqa: BLE001 - never crash the Lambda on an import quirk
        observe(
            "phase1",
            "doc_serializer_fallback",
            status="warn",
            reason=type(e).__name__,
            note="using minimal shape (quote provenance may be omitted)",
        )
        return _doc_to_output_minimal(doc)


def _doc_to_output_minimal(doc) -> dict:
    """Minimal fallback serializer (only used if the canonical _doc_to_dict import fails)."""
    return {
        "book": doc.book,
        "chapter_number": doc.chapter_number,
        "chapter_title": doc.chapter_title,
        "section_id": doc.section_id,
        "author": doc.author,
        "series": doc.series,
        "license": doc.license,
        "source_file": str(doc.file_path),
        "paragraphs": [
            {
                "absolute_number": p.absolute_number,
                "text": p.text,
                "page_number": p.page_number,
                "section_id": p.section_id,
                "source_file": p.source_file,
            }
            for p in doc.paragraphs
        ],
        "images": [img.to_dict() for img in doc.images],
        "maps": [
            {"url": m.url, "description": m.description, "map_id": m.map_id}
            for m in doc.maps
        ],
        "footnotes": [f.to_dict() for f in doc.footnotes],
    }


def _write_parsed_doc(doc, book_name: str, storage) -> bool:
    """Guard + upload one parsed document. Returns True if written."""
    from src.utils.file_lock import guard_parsed_content

    section_suffix = doc.section_id if doc.section_id else "full"
    filename = f"chapter{doc.chapter_number}{section_suffix}-parsed.json"
    output_data = _doc_to_output(doc)
    dest = f"output/content/{book_name}/{filename}"

    if guard_parsed_content(filename, output_data):
        storage.write_json(dest, output_data)
        logger.info("Uploaded: %s", dest)
        return True
    logger.error(
        "DROPPED schema-invalid parse %s — re-parse needed (not uploaded)",
        dest,
    )
    return False

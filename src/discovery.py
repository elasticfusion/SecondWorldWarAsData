"""File discovery for nested markdown content structure."""

import logging
import re
from pathlib import Path
from typing import Dict, List, Optional

from src.models import ChapterGroup
from src.utils.observe import observe

logger = logging.getLogger(__name__)


def _find_pdf_files(book_dir: Path) -> List[Path]:
    """Find PDF files in book directory (excluding sourcedocument)."""
    return [pdf for pdf in book_dir.rglob("*.pdf") if "sourcedocument" not in pdf.parts]


def _extract_chapter_number(chapter_dir_name: str) -> Optional[str]:
    """Extract chapter number from directory name."""
    match = re.match(r"chapter(\d+|[IVXLCDM]+)", chapter_dir_name, re.IGNORECASE)
    return match.group(1) if match else None


def _find_meta_file(chapter_dir: Path) -> Optional[Path]:
    """Find meta file (YAML or legacy .md)."""
    meta_files = list(chapter_dir.glob("*-meta.yaml"))
    if not meta_files:
        meta_files = list(chapter_dir.glob("*-meta.md"))
    return meta_files[0] if meta_files else None


def _find_content_files(chapter_dir: Path, chapter_num: str) -> Dict[str, Path]:
    """Find content files (subsections or single file)."""
    content_files = {}

    # Discover ALL subsection letters dynamically. (Previously hardcoded to a-f, which
    # SILENTLY DROPPED real content in chapters that run past f — e.g. chapter6g..j are combat
    # narrative, never ingested. Glob + parse the trailing section letter(s) instead.)
    sub_pattern = re.compile(
        rf"^chapter{re.escape(chapter_num)}([a-z]+)-content\.md$", re.IGNORECASE
    )
    for match_file in chapter_dir.glob(f"chapter{chapter_num}*-content.md"):
        m = sub_pattern.match(match_file.name)
        if m:
            content_files[m.group(1).lower()] = match_file

    # Check for single content file if no subsections
    if not content_files:
        pattern = f"chapter{chapter_num}-content.md"
        matches = list(chapter_dir.glob(pattern))
        if matches:
            content_files[""] = matches[0]

    return content_files


def _roman_to_int(roman: str) -> Optional[int]:
    """Convert a Roman numeral to int, reusing the canonical round-trip-validated parser.

    Delegates to src.dedup.unit_key._parse_roman (the single battle-tested implementation —
    rejects malformed/non-numerals via int->roman round-trip) rather than maintaining a second
    roman parser here. Case-insensitive. Examples: II->2, IV->4, IX->9, XIV->14. Returns None
    if not a well-formed numeral. Fail-safe: any import/parse issue -> None (caller falls back).
    """
    if not roman:
        return None
    try:
        from src.dedup.unit_key import _parse_roman

        return _parse_roman(roman.strip().lower())
    except Exception:  # noqa: BLE001 - never crash discovery on a numeral parse
        return None


def _fallback_chapter_number(chapter_num: str) -> int:
    """Non-colliding fallback id for a genuinely unresolvable chapter token.

    LOUD OBSERV + a deterministic, non-zero hash-based id (never the constant 0
    that silently collapsed II/III/IV into chapter0 and overwrote each other).
    """
    import hashlib

    digest = hashlib.sha1(
        str(chapter_num).encode("utf-8"), usedforsecurity=False
    ).hexdigest()
    # Large positive offset keeps it clear of real chapter numbers AND of the
    # old constant-0 collision; distinct tokens -> distinct ids.
    fallback = 1_000_000 + (int(digest[:8], 16) % 1_000_000)
    observe(
        "discovery",
        "chapter_number_unresolved",
        status="warn",
        token=chapter_num,
        fallback=fallback,
        note="chapter number is not numeric: a hash-derived id is used; name the chapter "
        "folder chapterN",
    )
    return fallback


def _convert_chapter_number(chapter_num: str) -> int:
    """Convert chapter number to int, handling Roman numerals.

    Real subtractive Roman->int conversion (II->2, IV->4, IX->9, XIV->14) so
    distinct chapters no longer collapse into a single chapter0 and overwrite
    each other. Genuinely unresolvable tokens get a LOUD OBSERV + a non-zero,
    non-colliding fallback id.
    """
    if isinstance(chapter_num, int):
        return chapter_num
    if isinstance(chapter_num, str) and chapter_num.isdigit():
        return int(chapter_num)
    roman = _roman_to_int(chapter_num) if isinstance(chapter_num, str) else None
    if roman is not None:
        return roman
    return _fallback_chapter_number(chapter_num)


def _warn_about_pdfs(pdf_files: List[Path], content_root: Path) -> None:
    """Warn user about PDF files that need conversion."""
    if not pdf_files:
        return

    print("\n⚠️  PDF files detected in contentrepository:")
    for pdf_file in pdf_files:
        print(f"   {pdf_file.relative_to(content_root)}")
    print("\n💡 Convert PDFs to markdown first:")
    print("   python3 scripts/pdf_to_markdown.py <pdf_file> <book_name>")
    print("   See docs/current/PDF_CONVERSION.md for details\n")


def _process_chapter_dir(chapter_dir: Path, book_name: str) -> Optional[ChapterGroup]:
    """Process a single chapter directory."""
    # Extract chapter number
    chapter_num = _extract_chapter_number(chapter_dir.name)
    if not chapter_num:
        observe(
            "discovery",
            "chapter_skipped",
            status="warn",
            reason="no_chapter_num",
            dir=chapter_dir,
        )
        return None

    # Find meta file
    meta_file = _find_meta_file(chapter_dir)
    if not meta_file:
        observe(
            "discovery",
            "chapter_skipped",
            status="warn",
            reason="no_meta",
            dir=chapter_dir,
        )
        return None

    # Find content files
    content_files = _find_content_files(chapter_dir, chapter_num)
    if not content_files:
        observe(
            "discovery",
            "chapter_skipped",
            status="warn",
            reason="no_content",
            dir=chapter_dir,
        )
        return None

    # Create chapter group
    return ChapterGroup(
        book=book_name,
        chapter_number=_convert_chapter_number(chapter_num),
        meta_file=meta_file,
        content_files=content_files,
    )


def discover_content_structure(content_root: Path) -> Dict[str, List[ChapterGroup]]:
    """
    Discover all books, chapters, and sections in the content repository.

    Returns:
        Dict mapping book names to lists of ChapterGroups
    """
    structure = {}
    pdf_files_found = []

    for book_dir in content_root.iterdir():
        if not book_dir.is_dir() or book_dir.name.startswith("."):
            continue

        book_name = book_dir.name

        # Check for PDF files
        pdf_files_found.extend(_find_pdf_files(book_dir))

        chapters = _discover_book_chapters(book_dir, book_name)

        if chapters:
            structure[book_name] = sorted(chapters, key=lambda c: c.chapter_number)

    _warn_about_pdfs(pdf_files_found, content_root)
    return structure


def _discover_book_chapters(book_dir: Path, book_name: str) -> list:
    """Discover the chapters in one book dir (skipping dotfiles + sourcedocument). Falls back
    to a flat single-chapter book ({book}/*.md) when no chapter dir yielded one (A2)."""
    chapters = []
    # Process each chapter directory
    for chapter_dir in book_dir.iterdir():
        if not chapter_dir.is_dir() or chapter_dir.name.startswith("."):
            continue
        if chapter_dir.name in ("sourcedocument", "_figures"):
            continue  # the source / the book's extracted figures (src/ingestion/book_figures)

        chapter = _process_chapter_dir(chapter_dir, book_name)
        if chapter:
            chapters.append(chapter)

    # A2 defense-in-depth: if no chapter dirs yielded a chapter but the book has
    # a flat top-level markdown ({book}/*.md, e.g. {book}/{book}.md), treat it as
    # a single-chapter book so it still parses (no chapter subdir required).
    if not chapters:
        flat = _flat_book_chapter(book_dir, book_name)
        if flat:
            chapters.append(flat)
    return chapters


def _flat_book_chapter(book_dir: Path, book_name: str) -> Optional[ChapterGroup]:
    """Build a single-chapter ChapterGroup from a flat {book}/*.md file (no chapter
    subdir). Synthesizes minimal metadata so a flat book markdown still parses (A2).
    Prefers a *-content.md, else any non-meta .md; meta is optional (synthesized)."""
    md_files = [
        p
        for p in book_dir.glob("*.md")
        # Must be a FILE: a directory named "*.md" (e.g. an OCR output dir
        # like ETO_Order_of_Battle_chandra.md) would otherwise be fed to
        # read_text() and abort the entire parse phase (IsADirectoryError).
        if p.is_file()
        and not p.name.endswith("-meta.md")
        and not p.name.startswith(".")
    ]
    if not md_files:
        return None
    content = next((p for p in md_files if p.name.endswith("-content.md")), md_files[0])
    meta = _find_meta_file(book_dir)  # optional; may be None
    return ChapterGroup(
        book=book_name,
        chapter_number=1,
        meta_file=(
            meta if meta else content
        ),  # parser tolerates content-as-meta fallback
        content_files={"": content},
    )

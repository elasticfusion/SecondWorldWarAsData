"""Convert non-PDF text document formats to the pipeline's markdown contract.

Requirement #6 (see docs/current/dataquality/STRUCTURED_DATA_ROUTING.md): every
input format normalizes to markdown as the common substrate. Chandra covers
scanned PDFs; this module covers the remaining text-bearing formats so the
downstream stages (``src/parser.py`` and the markdown-structure repairs) are
format-agnostic:

* ``.txt`` / plain text  -> wrapped as markdown (trivial, no dependency).
* ``.docx`` (Word)       -> markdown via ``pandoc`` (tables/images preserved).
* ``.epub``              -> markdown via ``pandoc``.

Design choices:

* **pandoc, not new Python deps.** The ``pandoc`` binary is available and
  converts both docx and epub to GitHub-Flavored Markdown well, so we avoid
  adding ``mammoth`` / ``ebooklib`` / ``python-docx``. If ``pandoc`` is absent,
  the converters raise :class:`ConverterUnavailable` with a clear message rather
  than silently producing nothing.
* **Same output contract as Chandra.** Output is markdown text (GFM), so
  ``src/parser.py`` and ``markdown_structure`` consume it unchanged.
* **Provenance stays with SourceMetadata.** These functions only transform
  bytes->markdown; the source-of-truth record (author, capture_date, checksum,
  ...) is the caller's :class:`~src.ingestion.source_metadata.SourceMetadata`.

The handler table in STRUCTURED_DATA_ROUTING.md marks docx/epub/txt as
"to build"; this module builds them.
"""

from __future__ import annotations

from typing import Any, Dict
import logging
import re
import shutil
import subprocess  # nosec B404 - subprocess used list-form, no shell
from pathlib import Path
from src.utils.observe import observe, observe_info, observe_warn_counted

logger = logging.getLogger(__name__)

# pandoc output format: GitHub-Flavored Markdown, no source line wrapping (keep
# paragraphs on one line so the markdown-structure paragraph splitter works).
_PANDOC_TO = "gfm"
_PANDOC_WRAP = "--wrap=none"
_PANDOC_TIMEOUT = 120  # seconds; generous for a large docx/epub


class ConverterUnavailable(RuntimeError):
    """Raised when a required external converter (pandoc) is not installed."""


class ConverterError(RuntimeError):
    """Raised when conversion runs but fails (bad/corrupt input, pandoc error)."""


def pandoc_available() -> bool:
    """Return True if the ``pandoc`` binary is on PATH."""
    return shutil.which("pandoc") is not None


def txt_to_markdown(path: Path) -> str:
    """Wrap a plain-text file as markdown.

    Plain text is already valid markdown; this normalizes newlines and strips a
    trailing whitespace run so the output matches the contract other converters
    produce. No external dependency.
    """
    raw = Path(path).read_text(encoding="utf-8", errors="replace")
    # Normalize line endings; collapse a trailing run of blank lines to one.
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    return text.rstrip() + "\n"


def _run_pandoc(path: Path, from_format: str) -> str:
    """Convert ``path`` from ``from_format`` to markdown via pandoc.

    Args:
        path: Input document path.
        from_format: pandoc source format token (e.g. "docx", "epub").

    Returns:
        Markdown (GFM) text.

    Raises:
        ConverterUnavailable: pandoc is not installed.
        ConverterError: pandoc ran but failed.
    """
    if not pandoc_available():
        raise ConverterUnavailable(
            "pandoc is required to convert "
            f"{from_format} files but was not found on PATH. "
            "Install pandoc (https://pandoc.org/installing.html)."
        )
    path = Path(path)
    if not path.is_file():
        raise ConverterError(f"input file does not exist: {path}")

    cmd = [
        "pandoc",
        # --sandbox: run the reader in pandoc's sandbox so a crafted/attacker-
        # controlled input document cannot read local files or make network
        # requests during conversion (mitigates the pandoc SSRF/local-file-read
        # CVE class). Does not affect markdown output for normal docs.
        "--sandbox",
        "--from",
        from_format,
        "--to",
        _PANDOC_TO,
        _PANDOC_WRAP,
        str(path),
    ]
    try:
        proc = subprocess.run(  # nosec B603 - pandoc list-form argv + --sandbox, no untrusted interpolation
            cmd,
            capture_output=True,
            text=True,
            timeout=_PANDOC_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:  # pragma: no cover - env dependent
        raise ConverterError(
            f"pandoc timed out after {_PANDOC_TIMEOUT}s converting {path.name}"
        ) from exc

    if proc.returncode != 0:
        raise ConverterError(
            f"pandoc failed ({from_format} -> markdown) on {path.name}: "
            f"{proc.stderr.strip()[:500]}"
        )
    return proc.stdout.rstrip() + "\n"


def docx_to_markdown(path: Path) -> str:
    """Convert a Word ``.docx`` document to markdown (GFM) via pandoc.

    Tables and embedded structure are preserved by pandoc's GFM writer, so the
    downstream table handling and markdown-structure repairs apply uniformly.
    """
    return _run_pandoc(Path(path), "docx")


def epub_to_markdown(path: Path) -> str:
    """Convert an ``.epub`` book to markdown (GFM) via pandoc."""
    return _run_pandoc(Path(path), "epub")


# Non-content HTML elements whose text is page chrome (navigation, scripts, styling,
# sidebars) — stripped before conversion so web-page boilerplate never pollutes the corpus.
_HTML_BOILERPLATE_TAGS = (
    "script",
    "style",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "noscript",
    "iframe",
    "svg",
)


def _strip_inline_js(soup) -> None:
    """Strip inline JavaScript (owner policy): <script>/<noscript> are removed by the boilerplate
    pass, but inline event handlers (onclick/onerror/onload/...) and javascript:/vbscript: URLs
    survive into the markdown as raw HTML. Remove every on* attribute + neutralize script-scheme
    href/src (tabs/newlines in the scheme are collapsed first to defeat obfuscation)."""
    for el in soup.find_all(True):
        for attr in [a for a in el.attrs if a.lower().startswith("on")]:
            del el[attr]
        for uattr in ("href", "src"):
            val = el.get(uattr)
            if isinstance(val, str):
                norm = (
                    val.strip()
                    .lower()
                    .replace("\t", "")
                    .replace("\n", "")
                    .replace("\r", "")
                    .replace("\x00", "")
                )
                if norm.startswith(("javascript:", "vbscript:")):
                    del el[uattr]


# class / id words that mark an element as advertising or promotion, not the page's content
# (owner 2026-12-12: "is the page updated, exclusive of advertising"). Matched as whole words of
# the class / id split on spaces, "-" and "_", so "header" or "download" never match "ad".
_PROMO_WORDS = frozenset(
    "ad ads adv advert adverts advertisement advertising adslot adbox sponsor sponsored sponsors "
    "promo promos promotion promotions promoted cookie cookies newsletter related".split()
)
_PROMO_SPLIT = re.compile(r"[\s_-]+")
# never removed for a class / id: removing these would remove the whole page
_PROMO_KEEP_TAGS = frozenset({"html", "body", "main", "article"})


def _is_promotion(el) -> bool:
    if el.name in _PROMO_KEEP_TAGS or not getattr(el, "attrs", None):
        return False
    classes = el.get("class") or []
    names = " ".join(classes if isinstance(classes, list) else [str(classes)])
    names = f"{names} {el.get('id') or ''}".lower()
    return any(w in _PROMO_WORDS for w in _PROMO_SPLIT.split(names) if w)


# promotions may hold at most this share of the page's text: more, and the class / id words
# are on the content itself (a wrapper "related-wrap", a "post ad-free"), so nothing is removed
_PROMO_MAX_SHARE = 0.5


def _text_len(el) -> int:
    return len("".join(el.get_text(" ").split()))


def _promotions_are_content(soup, outer) -> bool:
    """True (said) when the marked elements hold over ``_PROMO_MAX_SHARE`` of the page's text."""
    total = _text_len(soup)
    promo = sum(_text_len(e) for e in outer)
    if not total or promo <= _PROMO_MAX_SHARE * total:
        return False
    observe(
        "convert",
        "promotions_kept",
        status="ok",
        share=round(promo / total, 2),
        elements=len(outer),
        note="elements marked as ads / promotions hold most of the page's text, so they are "
        "taken as its content and kept",
    )
    return True


def _drop_promotions(soup) -> None:
    """Remove the elements whose class or id marks them as ads or promotions (``_PROMO_WORDS``),
    unless together they hold over ``_PROMO_MAX_SHARE`` of the page's text (said)."""
    found = [e for e in soup.find_all(True) if _is_promotion(e)]
    outer = [e for e in found if not any(_is_promotion(p) for p in e.parents)]
    if outer and not _promotions_are_content(soup, outer):
        for el in outer:
            el.decompose()


def clean_html_soup(html: str, *, drop_promotions: bool = False):
    """The page's content region as a BeautifulSoup element: chrome (``_HTML_BOILERPLATE_TAGS``)
    and inline JavaScript removed, and with ``drop_promotions`` the ad / promotion elements too
    (``_drop_promotions``); the ``main`` / ``article`` region when the page marks one. Raises
    when the page cannot be parsed (``_strip_html_boilerplate`` is the fail-safe form).
    """
    from bs4 import BeautifulSoup  # pinned dependency (beautifulsoup4)

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(list(_HTML_BOILERPLATE_TAGS)):
        tag.decompose()
    _strip_inline_js(soup)
    if drop_promotions:
        _drop_promotions(soup)
    # Prefer the main content region when the page marks one; else the whole (cleaned) doc.
    return soup.find("main") or soup.find("article") or soup


def _strip_html_boilerplate(html: str, *, drop_promotions: bool = False) -> str:
    """Remove non-content chrome (scripts/styles/nav/header/footer/aside/...) from an HTML
    document, returning the cleaned HTML (``clean_html_soup``). Fail-safe: if BeautifulSoup is
    unavailable or parsing fails, return the original HTML unchanged (pandoc still converts it,
    just with more chrome).
    """
    try:
        return str(clean_html_soup(html, drop_promotions=drop_promotions))
    except Exception as e:  # noqa: BLE001 - never let cleaning block conversion
        # DEGRADED FALLBACK: we convert the raw (chrome-laden) HTML instead of a
        # cleaned document. Session anti-swallow rule -> LOUD, never debug.
        observe(
            "convert",
            "text",
            status="warn",
            kind="html",
            action="raw_html_fallback",
            reason=str(e)[:200],
            note="the raw HTML is converted without cleaning: check the source markup",
        )
        return html


def html_to_markdown(path: Path) -> str:
    """Convert an ``.html`` document to markdown (GFM).

    Robustness: web pages carry chrome (nav/scripts/sidebars) that would otherwise leak into the
    corpus as noise. We first strip boilerplate with BeautifulSoup, then convert the cleaned HTML
    to GFM via pandoc (``--sandbox`` hardened, tables/headings/lists preserved — far better than a
    raw markdown pass-through, which the old ingest path did by routing .html straight to the
    parser). Fail-safe: a cleaning error falls back to converting the raw HTML.

    Raises ConverterUnavailable/ConverterError consistent with the other converters.
    """
    path = Path(path)
    if not path.is_file():
        raise ConverterError(f"input file does not exist: {path}")
    raw = path.read_text(encoding="utf-8", errors="replace")
    # HyperWar transcriptions first, on the RAW page: the boilerplate pass re-serialises through
    # html.parser, which nests bare <p> tags (src/ingestion/hyperwar_html).
    raw = _normalise_hyperwar(raw, path.name)
    cleaned = _strip_html_boilerplate(raw)
    return _run_pandoc_text(cleaned, "html")


def _normalise_hyperwar(raw: str, name: str) -> str:
    """One paragraph per source paragraph for ibiblio HyperWar pages (others unchanged). A missing
    html5lib raises ConverterUnavailable: never a silent page-as-paragraph conversion.
    """
    from src.ingestion.hyperwar_html import (
        HyperWarParserUnavailable,
        normalise_hyperwar_html,
    )

    try:
        html, report = normalise_hyperwar_html(raw)
    except HyperWarParserUnavailable as e:
        raise ConverterUnavailable(str(e)) from e
    if report.labels and report.pages < report.labels:
        # Some page footers were NOT split into page breaks: those pages may still read as one
        # paragraph each. Never silent.
        observe(
            "convert",
            "hyperwar_unsplit",
            status="warn",
            file=name,
            labels=report.labels,
            pages=report.pages,
            note=(
                "some page footers were not recognised (unusual markup); check this "
                "page's footers and extend src/ingestion/hyperwar_html for it before"
                " parsing"
            ),
        )
    if report.labels:
        observe(
            "convert",
            "hyperwar",
            status="ok",
            file=name,
            pages=report.pages,
            paragraphs=report.paragraphs,
            joined=report.joined,
            kept_apart=report.kept_apart,
            figures_moved=report.figures_moved,
            quotes=report.quotes,
            captions=report.captions,
            labels_without_anchor=len(report.labels_without_anchor),
        )
    return html


def _run_pandoc_text(text: str, from_format: str) -> str:
    """Convert an in-memory string from ``from_format`` to markdown via pandoc (stdin).

    Mirrors _run_pandoc (same --sandbox hardening, GFM, --wrap=none, timeout) but feeds content on
    stdin so a cleaned/transformed document need not be re-written to disk first."""
    if not pandoc_available():
        raise ConverterUnavailable(
            f"pandoc is required to convert {from_format} but was not found on PATH. "
            "Install pandoc (https://pandoc.org/installing.html)."
        )
    cmd = [
        "pandoc",
        "--sandbox",
        "--from",
        from_format,
        "--to",
        _PANDOC_TO,
        _PANDOC_WRAP,
    ]
    try:
        proc = subprocess.run(  # nosec B603 - pandoc list-form argv + --sandbox, no untrusted interpolation
            cmd,
            input=text,
            capture_output=True,
            text=True,
            timeout=_PANDOC_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:  # pragma: no cover - env dependent
        raise ConverterError(
            f"pandoc timed out after {_PANDOC_TIMEOUT}s converting {from_format}"
        ) from exc
    if proc.returncode != 0:
        raise ConverterError(
            f"pandoc failed ({from_format} -> markdown): {proc.stderr.strip()[:500]}"
        )
    return proc.stdout.rstrip() + "\n"


# --- Observability (fail-safe; never raises into the conversion path) --------
# Canonical Phase-0 OBSERV: one greppable line per conversion decision. The
# session anti-swallow rule applies — an EMPTY output when input was present, or
# any converter failure, is a LOUD warning, never a silent/debug/count=0-as-ok.
_OBSERV_EMPTY_INPUT_CHARS = 1  # input had at least this many chars but output empty


def _observe_convert_text(
    path: Path, kind: str, chars: int, status: str, *, reason: str = ""
) -> None:
    """Emit ``OBSERV convert.text kind=<> chars=<> status=ok|empty|error``.

    LOUD (warning) when status is ``empty`` (input present, no output) or
    ``error`` (converter unavailable/failed); info only on a genuine ``ok``.
    Fail-safe: observability never raises into the convert path.
    """
    fields: Dict[str, Any] = {"kind": kind, "chars": chars, "outcome": status}
    if reason:
        fields["reason"] = str(reason)[:200]
    if status == "ok":
        observe_info("convert", "text", **fields)
    else:
        observe_warn_counted(
            "convert",
            "text",
            key=(kind, status),
            note="a text document converted to nothing or failed: check that the converter "
            "(pandoc/python lib) is installed and the file is readable, then re-run Phase 0",
            **fields,
        )


def _input_char_len(path: Path) -> int:
    """Best-effort source size (chars) to decide if empty output is an anomaly."""
    try:
        return len(Path(path).read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001 - size probe must not break conversion
        try:
            return int(Path(path).stat().st_size)
        except Exception:  # noqa: BLE001
            return 0


def _dispatch_convert(path: Path, media_type: str) -> str:
    """Pure dispatch by media type (no observability). See convert_to_markdown."""
    if media_type == "text":
        return txt_to_markdown(path)
    if media_type == "docx":
        return docx_to_markdown(path)
    if media_type == "epub":
        return epub_to_markdown(path)
    if media_type == "html":
        return html_to_markdown(path)
    raise ValueError(
        f"convert_to_markdown does not handle media_type={media_type!r}; "
        "expected one of: text, docx, epub, html"
    )


# Dispatch by media type, mirroring the source_format handler table. Callers
# resolve the media type first (media_detection), then convert.
def convert_to_markdown(path: Path, media_type: str) -> str:
    """Convert a text-bearing document to markdown by its media type.

    Args:
        path: Input document path.
        media_type: One of "text", "docx", "epub", "html".

    Raises:
        ValueError: media_type is not a text-producing format handled here.
        ConverterUnavailable / ConverterError: as documented on the converters.
    """
    try:
        markdown = _dispatch_convert(path, media_type)
    except (ConverterUnavailable, ConverterError) as exc:
        # DEGRADED/FAILURE path — LOUD with the reason, then re-raise so the
        # caller can off-ramp (md_correction / review). Never swallowed.
        _observe_convert_text(path, media_type, 0, "error", reason=str(exc))
        raise
    chars = len(markdown.strip())
    if chars == 0 and _input_char_len(path) >= _OBSERV_EMPTY_INPUT_CHARS:
        # Recognized input produced nothing — anomaly, not a neutral count=0.
        _observe_convert_text(path, media_type, 0, "empty")
    else:
        _observe_convert_text(path, media_type, chars, "ok")
    return markdown

"""Active content removed from a web page before it is kept (owner 2026-11-23: strip JavaScript).

A kept page (``find_pages``) is untrusted HTML that a reviewer may open and Phase 0 converts. It is
rebuilt from an ALLOWLIST by ``nh3`` (the Rust ``ammonia`` sanitizer on ``html5ever``, a browser-
conformant HTML5 parser): only the text-and-layout tags and attributes in ``TAGS`` / ``ATTRIBUTES``
survive, URLs only with ``http``/``https``/``mailto``, comments are dropped, and script and style
content is removed. Everything else - scripts, embeds, forms, event handlers, ``javascript:``
URLs, SVG/MathML, CSS - simply never makes it into the kept copy. The page's ``<title>`` is kept,
escaped.

Two earlier blocklist versions were bypassed in review (2026-11-23: an ``html.parser`` tree reads
``<!--><script>`` and duplicate attributes differently from a browser; an ``html5lib`` one could be
stalled for minutes by nesting). So the parse runs in a CHILD PROCESS with a hard wall-clock budget
(``BUDGET_S``) and is killed if it overruns, on input of at most ``MAX_PAGE_BYTES``: no page can
hold up a finder or worker. A page that cannot be stripped in time raises ``PageTooComplex``.
"""

from __future__ import annotations

import html as _html
import json
import re
import subprocess  # nosec B404 - the sanitizer runs in a bounded child process (see _clean)
import sys
import threading
from html.parser import HTMLParser

MAX_PAGE_BYTES = 2 * 1024 * 1024
BUDGET_S = 5.0
# the kept page is parsed again downstream (Phase 0 conversion, html5lib): a page nesting deeper
# than this is refused, so no later parser can be stalled by it either
MAX_DEPTH = 256
_VOID = frozenset(
    "area br col hr img wbr".split()
)  # the allowlisted elements with no end tag
_OUT_TAG = re.compile(r"<(/?)([a-z][a-z0-9]*)")
TAGS = frozenset(
    """a abbr article aside b blockquote br caption cite code col colgroup dd del details dfn div
    dl dt em figcaption figure footer h1 h2 h3 h4 h5 h6 header hr i img ins kbd li main mark nav
    ol p pre q s samp section small span strong sub summary sup table tbody td tfoot th thead time
    tr u ul var wbr""".split()
)
ATTRIBUTES = {
    "*": ["title", "lang", "dir"],
    "a": ["href"],
    "img": ["src", "alt", "title", "width", "height"],
    "td": ["colspan", "rowspan"],
    "th": ["colspan", "rowspan", "scope"],
    "time": ["datetime"],
}
URL_SCHEMES = ("http", "https", "mailto")
# removed WITH their text (other disallowed tags are unwrapped: their text stays, escaped); the
# title is kept separately, in the head
DROP_WITH_CONTENT = frozenset({"script", "style", "title", "template"})
_HEAD_CHARS = 64 * 1024  # a title is in the page's head
# the child: reads the page and the allowlist as JSON on stdin, writes the cleaned body to stdout
NOT_RUNNABLE_EXIT = 3  # the child's exit code when ``import nh3`` fails: infrastructure
_WORKER = (
    "import json, sys\n"
    "try:\n"
    "    import nh3\n"
    "except ImportError:\n"
    f"    sys.exit({NOT_RUNNABLE_EXIT})\n"
    "a = json.load(sys.stdin)\n"
    "sys.stdout.write(nh3.clean(a['html'], tags=set(a['tags']),"
    " attributes={k: set(v) for k, v in a['attributes'].items()},"
    " url_schemes=set(a['url_schemes']), strip_comments=True,"
    " clean_content_tags=set(a['drop_with_content'])))\n"
)


class PageTooComplex(ValueError):
    """A page too large, or too slow to strip within the budget: it is not kept."""


class SanitizerFailed(RuntimeError):
    """The sanitizer cannot run at all (nh3 not importable in the child): infrastructure, not the
    page. The caller retries later; it must never treat the page as too complex."""


_failure_said: set = set()  # alert causes already raised this process (once each)
_failure_lock = threading.Lock()


def reset_state() -> None:
    """Forget which alerts were raised (a new run, or tests)."""
    with _failure_lock:
        _failure_said.clear()


def _sanitizer_failed(code: int, stderr: str) -> SanitizerFailed:
    """The sanitizer cannot run (nh3 missing): every page would fail alike, so say it ONCE per
    process (thread-safe), and return the exception."""
    with _failure_lock:
        first = "not_runnable" not in _failure_said
        _failure_said.add("not_runnable")
    if first:
        from src.utils.observe import observe_error

        observe_error(
            "html_safety",
            "sanitizer_failed",
            exit_code=code,
            why=stderr[-200:],
            note="the sanitizer child could not import nh3, so no page can be kept (they are "
            "retried later): install nh3 in this image (pip install nh3) or run "
            "`python -I -c 'import nh3'` to see why the child fails",
        )
    return SanitizerFailed(
        f"the sanitizer is not runnable (exit {code}): {stderr[-200:]}"
    )


def _page_crashed(code: int, stderr: str) -> PageTooComplex:
    """This page made the sanitizer child exit non-zero while nh3 imports fine: the page is the
    cause and the crash reproduces, so the page is not kept (like a page too complex) after a
    counted warning, once per exit code (not per page)."""
    from src.utils.observe import observe_warn_counted

    observe_warn_counted(
        "html_safety",
        "page_crashed_sanitizer",
        key=(str(code),),
        exit_code=code,
        why=stderr[-200:],
        note="a page crashed the sanitizer child (exit code and stderr tail in this line); that "
        "page is not kept. If this repeats for many pages, check the nh3 version",
    )
    return PageTooComplex(f"crashed the sanitizer (exit {code})")


def _clean(html: str) -> str:
    """``nh3.clean`` with the allowlist, in an isolated child process (``-I``) that is killed
    after ``BUDGET_S`` seconds. Argv is fixed; the page travels on stdin, never on a command line.
    """
    payload = json.dumps(
        {
            "html": html,
            "tags": sorted(TAGS),
            "attributes": ATTRIBUTES,
            "url_schemes": list(URL_SCHEMES),
            "drop_with_content": sorted(DROP_WITH_CONTENT),
        }
    )
    try:
        proc = subprocess.run(  # nosec B603 - fixed argv (this interpreter, -I, a constant program)
            [sys.executable, "-I", "-X", "utf8", "-c", _WORKER],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=BUDGET_S,
            check=False,
            env={},  # the child needs nothing from ours (no AWS or Grok keys)
        )
    except subprocess.TimeoutExpired as e:  # the child is killed by subprocess.run
        raise PageTooComplex(f"not stripped within {BUDGET_S:.0f} s") from e
    if proc.returncode == NOT_RUNNABLE_EXIT:
        raise _sanitizer_failed(proc.returncode, proc.stderr or "")
    if proc.returncode != 0:
        raise _page_crashed(proc.returncode, proc.stderr or "")
    return proc.stdout


def _depth(body: str) -> int:
    """The deepest nesting of the CLEANED body. nh3's output is well-formed - every element
    closed, text and attribute values escaped - so counting its tags is exact."""
    depth = deepest = 0
    for m in _OUT_TAG.finditer(body):
        name = m.group(2)
        if name in _VOID:
            continue
        depth += -1 if m.group(1) else 1
        deepest = max(deepest, depth)
    return deepest


def _title(html: str) -> str:
    """The first ``<title>``'s text, escaped (a linear search of the head: no regex backtracking
    on a hostile page)."""
    head = html[:_HEAD_CHARS]
    low = head.lower()
    start = low.find("<title")
    opened = low.find(">", start) if start >= 0 else -1
    end = low.find("</title", opened) if opened >= 0 else -1
    if end < 0:
        return ""
    text = " ".join(_html.unescape(head[opened + 1 : end]).split())
    return _html.escape(text[:300], quote=True)


def strip_active_content(html: str) -> str:
    """The page rebuilt from the allowlist (a complete document: its escaped ``<title>`` and the
    cleaned body). Raises ``SanitizerFailed`` when the child cannot run (nh3 missing), and ``PageTooComplex`` for
    a page over ``MAX_PAGE_BYTES``, one that cannot be stripped within ``BUDGET_S``, or one that
    crashes the sanitizer."""
    size = len((html or "").encode("utf-8", errors="replace"))
    if size > MAX_PAGE_BYTES:
        raise PageTooComplex(f"{size} bytes (limit {MAX_PAGE_BYTES})")
    body = _clean(html or "")
    depth = _depth(body)
    if depth > MAX_DEPTH:
        raise PageTooComplex(f"nests {depth} deep (limit {MAX_DEPTH})")
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        f"<title>{_title(html or '')}</title></head><body>{body}</body></html>"
    )


class _TextOnly(HTMLParser):
    """Collects the text of a fragment: tags dropped, ``script``/``style`` content dropped, entity
    references kept verbatim (the caller has already decoded once; decoding again would turn
    ``&amp;lt;`` into ``<``)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "br":
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        if not self._skip:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._skip:
            self.parts.append(f"&#{name};")


_HTML_TO_TEXT_MAX = 20000  # the stored value is capped at 500 chars anyway


def html_to_text(fragment: str) -> str:
    """The plain text of an HTML fragment (a Commons Artist / Credit value), with no ``<`` or ``>``
    left in it. ``html.parser`` (not a regex) finds the tags; script and style content is dropped.
    Never raises: a fragment the parser cannot read is returned with its angle brackets removed.
    """
    fragment = str(fragment)[
        :_HTML_TO_TEXT_MAX
    ]  # bounded before parsing (html.parser cost)
    parser = _TextOnly()
    try:
        parser.feed(fragment or "")
        parser.close()
        text = "".join(parser.parts)
    except (
        Exception
    ):  # noqa: BLE001 - HTMLParser edge cases: fall back to the bare text
        text = fragment or ""
    return text.replace("<", " ").replace(">", " ")

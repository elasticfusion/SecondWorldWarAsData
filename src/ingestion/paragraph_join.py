"""Rejoin a sentence that a page break (and a figure) cut into two paragraphs.

Measured on Cross-Channel Attack chapter 8: paragraph 15 (page 290) ends "Winds then of 25 to", a
photo caption is paragraph 16 (page 292) and paragraph 17 starts "31 knots velocity would
moderate." Entity extraction read paragraph 15 alone and lost the wind speed. The Chandra
normaliser (src/ingestion/chandra_markdown) already rejoins a cut paragraph when the next one opens
lower-case; this is the deterministic pass over the PARSED paragraphs that catches the rest (a
continuation opening with a digit or a capital, HyperWar and PDF sources, a caption or map label
between the halves).

The rule, per document (a section is never joined to the next):

* HEAD - a narrative paragraph that ends mid-sentence: no terminal punctuation once note markers
  and closing emphasis are stripped, or a hyphenated word break;
* TAIL - the next NARRATIVE paragraph, looking past at most ``MAX_SKIPPED`` in-between blocks that
  are figures (caption, map label, image line, running header, bare page number). A tail that
  opens with a capital and follows the head directly on the same page is a new sentence whose
  period was lost, not a continuation, so it is not joined;
* NEVER joined across a heading, list item, table, note, or a quotation / non-quotation change.
  More than ``MAX_SKIPPED`` blocks in between: no join, counted and reported.

The joined paragraph keeps the HEAD's number and ``page_number``, records every page it spans
(``page_numbers``, ``page_end``) and the skipped blocks stay their own paragraphs, after it. All
paragraph numbers of the document are then renumbered and every anchor (image, map, note, page
marker) follows its paragraph. A hyphen at the break goes the way the Chandra normaliser decides
it (joined/hyphenated counts in the chapter's own text). The pass is idempotent.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from src.ingestion.chandra_markdown import _TERMINAL, NormaliseLog, _joined_text
from src.ingestion.ocr_sanitise import vocabulary
from src.ingestion.pdf_html_crosscheck import is_chandra_caption
from src.models import MarkdownDocument, Paragraph, add_language
from src.utils.observe import observe

_WORD_TAIL = (
    200  # the hyphen rules read only the last / first word: bounded, never quadratic
)
_MAX_EXAMPLES = 10  # example joins kept in the log (the dry run prints them)
MAX_SKIPPED = (
    2  # most figure/label blocks a sentence may run across and still be rejoined
)
_MIN_HEAD_WORDS = 6  # a shorter "paragraph" is a label or heading, not a sentence

_NOTE_REF = re.compile(r"<sup>.{0,300}?</sup>|\*\\--\d+--\*")
_HEADING = re.compile(r"^#{1,6}\s")
_WRAPPED_TITLE = re.compile(
    r"^(\*{1,3}|_{1,3})[^*_]{1,120}\1$"
)  # "**The Landing**" alone
_LIST_ITEM = re.compile(r"^\s*(?:[-*+•]\s|\(?\d{1,3}[.)]\s|\(?[a-z][.)]\s)")
_NOTE_ITEM = re.compile(r"^\\?\[\s*\d+\s*\\?\]")
_TABLE = re.compile(r"(?m)^[ \t]*\|")
_FENCE = re.compile(r"^\s*```")
_ROMAN = re.compile(r"^[IVXLC]+$")
_IMAGE_LINE = re.compile(r"^\s*(?:!\[|<img\b)")
_PAGE_NUMBER = re.compile(r"^\s*(?:page\s+)?\d{1,4}\s*$", re.I)
_CLASSIFY_CHARS = (
    2000  # a figure/barrier test reads at most this much of a block (ReDoS bound)
)


@dataclass
class JoinLog:
    """What one document's pass did (the one observe line)."""

    joins: int = 0
    # the HEAD paragraphs (objects: their final number is only known after the renumbering)
    skipped_too_many: List[Paragraph] = field(default_factory=list)
    glued_label: List[Paragraph] = field(
        default_factory=list
    )  # heads whose tail opens with a label
    hyphen_unsafe: List[Paragraph] = field(
        default_factory=list
    )  # heads whose hyphen break is unclear
    attribution_differs: List[Paragraph] = field(
        default_factory=list
    )  # heads whose tail quotes another source
    counts: Counter = field(default_factory=Counter)
    examples: List[tuple] = field(
        default_factory=list
    )  # (head tail text, tail start text)


def plain(text: str) -> str:
    """``text`` without note markers and closing emphasis: what a reader sees at its end."""
    t = _NOTE_REF.sub("", text)
    while (
        True
    ):  # closing emphasis and blanks, peeled until stable (linear, unlike a regex)
        peeled = t.rstrip().rstrip("*_")
        if peeled == t:
            return t
        t = peeled


def ends_mid_sentence(text: str) -> bool:
    """No terminal punctuation at the end (a hyphenated word break counts: "-" is not terminal)."""
    t = plain(text)
    return bool(t) and not t.endswith(_TERMINAL)


def _words(text: str) -> int:
    return len(text.split())


def _is_label(text: str) -> bool:
    """A map place label or running header: short, upper-case, no sentence (FONTENAY)."""
    t = plain(text).strip("*_ ")
    letters = [c for c in t if c.isalpha()]
    return (
        bool(letters)
        and _words(t) <= 6
        and "\n" not in t
        and not any(c.islower() for c in letters)
    )


_CAPS_TITLE_THEN_ITALIC = re.compile(
    r"^\*{0,3}[A-Z][A-Z0-9 .,'’&\-]{5,120}?[.:]?\*{0,3}[ ]+\*[^*\s]"
)


def _is_figure_block(text: str, captions: "set[str]") -> bool:
    """A block that is part of a figure or page furniture, not of the author's sentence."""
    t = text.strip()[:_CLASSIFY_CHARS]
    return (
        bool(_CAPS_TITLE_THEN_ITALIC.match(t))
        or _is_label(t)
        or bool(_IMAGE_LINE.match(t))
        or bool(_PAGE_NUMBER.match(t))
        or is_chandra_caption(t)
        or _is_leading_caps_title(t)
        or any(t.startswith(c) for c in captions)
    )


def _caps_word(word: str) -> bool:
    letters = [c for c in word if c.isalpha()]
    return (
        len(letters) >= 2
        and word.upper() == word
        and not _ROMAN.match("".join(letters))
    )


def opens_with_label(text: str) -> bool:
    """Prose that opens with an upper-case label glued on by the source ("STE. COLOMBE rect
    large-caliber fire"): two caps words. A single capitalised word is
    ambiguous ("OVERLORD planning began ...") and is NOT taken for a label."""
    words = re.sub(r"^[\s*_#]+", "", text[:_CLASSIFY_CHARS]).split()[:2]
    if not words or not _caps_word(words[0]):
        return False
    return len(words) > 1 and _caps_word(words[1])


def _is_leading_caps_title(text: str) -> bool:
    """An upper-case title opening the block and set off by emphasis: "**ALLIED INVASION CHIEFS.**
    *Left to right ..." or "*AZEVILLE FORTS* are located ..." (HyperWar)."""
    m = re.match(r"^(\*{1,3}|_{1,3})([^*_]{4,120})\1", text)
    return m is not None and _is_label(m.group(2))


def _is_barrier(text: str) -> bool:
    """A block a sentence never runs through: heading, list item, table, note."""
    t = text.strip()[:_CLASSIFY_CHARS]
    return bool(
        _HEADING.match(t)
        or _LIST_ITEM.match(t)
        or _TABLE.search(t)
        or _NOTE_ITEM.match(t)
        or _FENCE.match(t)
        or "  \n" in t  # hard line breaks: a form, legend or table, not prose
        or (_WRAPPED_TITLE.match(t) and not _is_label(t))
    )


def _is_narrative(p: Paragraph, captions: "set[str]") -> bool:
    return (
        not _is_barrier(p.text)
        and not _is_figure_block(p.text, captions)
        and not opens_with_label(p.text)
    )


def _pages(p: Paragraph) -> List[int]:
    seen: List[int] = []
    for n in [*(p.page_numbers or []), p.page_number, p.page_end]:
        if isinstance(n, int) and n not in seen:
            seen.append(n)
    return seen


def _last_page(p: Paragraph) -> Optional[int]:
    pages = _pages(p)
    return pages[-1] if pages else None


def is_head(p: Paragraph, captions: "set[str]") -> bool:
    return (
        _is_narrative(p, captions)
        and _words(p.text) >= _MIN_HEAD_WORDS
        and ends_mid_sentence(p.text)
    )


def hyphen_break_ok(head: str, tail: str) -> bool:
    """A word cut at the line end ("mar-" / "shaling") continues with a letter; a lower-case stem
    before a capital ("pro-" / "OVERLORD") is the author's hyphen, not a break."""
    stem = re.search(r"([^\W\d_]+)-$", head.rstrip()[-_WORD_TAIL:])
    start = re.match(r"[^\W\d_]+", tail[:_WORD_TAIL])
    return bool(
        stem and start and (start.group(0)[0].islower() or stem.group(1)[0].isupper())
    )


def _is_hyphen_break(text: str) -> bool:
    """A word cut at the line end: ends in ONE hyphen ("mar-"); "--" is a dash, a normal mid-sentence
    end."""
    t = text.rstrip()
    return t.endswith("-") and not t.endswith("--")


# Words a sentence cannot end on: a head ending in one is mid-sentence whatever the tail opens with
# ("...when and if the" + "United States became...", "...a total of" + "3,375 tons..."). Prepositions
# that also close sentences ("moved in", "held on", "came up") are left out on purpose.
# Pronouns and determiners that can stand alone at a sentence end ("told her", "took both",
# "those") are left out too. "a" counts only in lower case: "Company A" / "Plan A" end sentences.
_CANNOT_END = frozenset(
    "a an the of to and or nor but from with for than into onto upon between among toward towards "
    "against during whose his its their our my your either neither every".split()
)


def _ends_on_function_word(text: str) -> bool:
    words = plain(text).split()
    if not words:
        return False
    last = words[-1].strip(",")
    return last != "A" and last.lower() in _CANNOT_END


def _is_continuation(head: Paragraph, tail: Paragraph, skipped: int) -> bool:
    """A capital- or digit-opening tail directly after the head on the same page is a new sentence
    with a lost period; with a figure or a page break between, it continues the head. A lower-case
    opening always continues it, and so does any opening after a head that ends on a word no
    sentence ends on (``_CANNOT_END``)."""
    if tail.is_quote != head.is_quote:
        return False
    if _is_hyphen_break(head.text):
        return hyphen_break_ok(head.text, tail.text)
    if tail.text[:1].islower() or _ends_on_function_word(head.text):
        return True
    page_break = tail.page_number is not None and tail.page_number != _last_page(head)
    return skipped > 0 or page_break


def _figure_beyond_labels(
    paras: List[Paragraph], at: int, step: int, captions: "set[str]"
) -> bool:
    """Is the first non-label block from ``at`` in direction ``step`` an image line or a caption?"""
    k = at + step
    for _ in range(MAX_SKIPPED + 1):
        if not 0 <= k < len(paras):
            return False
        t = paras[k].text.strip()[:_CLASSIFY_CHARS]
        if _IMAGE_LINE.match(t):
            return True
        if not _is_label(t):
            return _is_figure_block(t, captions)
        k += step
    return False


def _is_unattached_label(paras: List[Paragraph], at: int, captions: "set[str]") -> bool:
    """An all-caps block of a few words with no image / caption beside it (past other labels) is a
    sub-heading the author set, not a map label: a sentence does not run through it."""
    return _is_label(paras[at].text[:_CLASSIFY_CHARS]) and not any(
        _figure_beyond_labels(paras, at, step, captions) for step in (-1, 1)
    )


def _find_tail(
    paras: List[Paragraph], start: int, captions: "set[str]"
) -> "tuple[Optional[int], int, bool]":
    """(index of the next narrative paragraph after ``start`` or None, blocks skipped, too many)."""
    skipped = 0
    for j in range(start + 1, len(paras)):
        if _is_barrier(paras[j].text) or _is_unattached_label(paras, j, captions):
            return None, skipped, False
        if _is_figure_block(paras[j].text, captions):
            skipped += 1
            if skipped > MAX_SKIPPED:
                return None, skipped, True
            continue
        return j, skipped, False
    return None, skipped, False


def _joined_text_at_break(
    head: str, tail: str, vocab: Counter, nlog: NormaliseLog
) -> str:
    """``head`` + ``tail`` the way the Chandra normaliser joins a break (DRY), except that a
    capitalised stem before a capital ("Riva-" / "Bella") is a name and keeps its hyphen.
    """
    stem = re.search(r"([^\W\d_]+)-$", head.rstrip()[-_WORD_TAIL:])
    if stem and tail[:1].isupper() and not stem.group(1).isupper():
        return head.rstrip() + tail
    return _joined_text(head.rstrip(), tail, vocab, nlog)


@dataclass
class _Chain:
    """One head being extended: its text in pieces (joined once at the end, never re-copied per
    join) and the pages it spans."""

    head: Paragraph
    parts: List[str]
    pages: Dict[int, None]

    @classmethod
    def start(cls, head: Paragraph) -> "_Chain":
        return cls(head, [head.text], dict.fromkeys(_pages(head)))

    def add(self, tail: Paragraph, vocab: Counter, nlog: NormaliseLog) -> None:
        """Join ``tail`` onto the last piece; only that piece's end can change (hyphen / blank)."""
        joined = _joined_text_at_break(self.parts[-1], tail.text, vocab, nlog)
        self.parts[-1] = joined[: len(joined) - len(tail.text)]
        self.parts.append(tail.text)
        self.pages.update(dict.fromkeys(_pages(tail)))
        for lang in (tail.translated_from or "").split(", "):
            if lang:
                add_language(self.head, lang)  # provenance of the translated passage

    def finish(self) -> None:
        pages = list(self.pages)
        self.head.text = "".join(self.parts)
        self.head.page_numbers = pages
        self.head.page_end = pages[-1] if len(pages) > 1 else None


def _renumber(
    doc: MarkdownDocument,
    out: List[Paragraph],
    first: int,
    old: Dict[int, int],
    merged_into: Dict[int, Paragraph],
) -> None:
    """Number ``out`` from ``first`` and move every anchor with its paragraph (0 = unknown)."""
    new_of_old = {old[id(p)]: first + offset for offset, p in enumerate(out)}
    for tail_number, head in merged_into.items():
        new_of_old[tail_number] = new_of_old[old[id(head)]]

    def moved(n: int) -> int:
        return new_of_old.get(n, n)

    for p in out:
        p.absolute_number = new_of_old[old[id(p)]]
    _move_anchors(doc, out, moved)


def _move_anchors(doc: MarkdownDocument, out: List[Paragraph], moved) -> None:
    for img in doc.images:
        img.paragraph_number = moved(img.paragraph_number)
    for note in doc.footnotes:
        note.paragraph_number = moved(note.paragraph_number)
    # a page that begins INSIDE a rejoined paragraph is cited at that paragraph (as the parser
    # does for a paragraph running onto a page)
    inside: Dict[int, int] = {}
    for (
        p
    ) in (
        out
    ):  # two paragraphs holding one page: the first (the joined paragraph) is cited
        for n in (p.page_numbers or [])[1:]:
            inside.setdefault(n, p.absolute_number)
    for pm in doc.page_markers:
        pm.paragraph_number = inside.get(pm.page_number) or moved(pm.paragraph_number)
    for m in doc.maps:
        m.paragraph_number = moved(m.paragraph_number)
        for ref in m.references:
            ref["paragraph_number"] = moved(ref["paragraph_number"])


def _tail_of(
    paras: List[Paragraph], first: int, at: int, captions: "set[str]", log: JoinLog
) -> "Optional[tuple[int, int]]":
    """(index of the paragraph that continues ``paras[at]``, blocks skipped), or None - and why not
    is recorded in ``log`` against the head ``paras[first]`` that ``paras[at]`` ends."""
    head = paras[first]
    j, skipped, too_many = _find_tail(paras, at, captions)
    if too_many:
        log.skipped_too_many.append(head)
    if j is None:
        return None
    if opens_with_label(paras[j].text):
        log.glued_label.append(head)
        return None
    if not _is_continuation(paras[at], paras[j], skipped):
        if _is_hyphen_break(paras[at].text):
            log.hyphen_unsafe.append(head)
        return None
    if paras[at].quote_attribution != paras[j].quote_attribution:
        log.attribution_differs.append(head)  # two sources: never merged into one
        return None
    return j, skipped


def _can_extend(paras: List[Paragraph], first: int, at: int, captions) -> bool:
    """The head itself must be prose of some length; a piece it took in only has to end mid-sentence
    (it was checked as narrative when it was found)."""
    if at == first:
        return is_head(paras[first], captions)
    return ends_mid_sentence(paras[at].text)


def _absorb(paras, i, captions, state, old, merged_into):
    """(paragraph, index of the last source paragraph in it, figure blocks it ran across) for the
    paragraph at ``i``: it takes in every continuation after it."""
    vocab, log, nlog = state
    chain, at, figures = _Chain.start(paras[i]), i, []
    while _can_extend(paras, i, at, captions):
        found = _tail_of(paras, i, at, captions, log)
        if found is None:
            break
        j, skipped = found
        if len(log.examples) < _MAX_EXAMPLES:
            log.examples.append((plain(paras[at].text)[-60:], paras[j].text[:60]))
        chain.add(paras[j], vocab, nlog)
        log.joins += 1
        merged_into[old[id(paras[j])]] = chain.head
        figures += paras[at + 1 : j]
        at = j
        log.counts["across_figure"] += 1 if skipped else 0
    if at != i:
        chain.finish()
    return chain.head, at, figures


def join_paragraphs(
    doc: MarkdownDocument, *, vocab: Optional[Counter] = None
) -> JoinLog:
    """Rejoin the cut sentences of ``doc`` in place and renumber it; one observe line.

    ``vocab`` is the text's own word counts (default: this document's paragraphs)."""
    log, nlog = JoinLog(), NormaliseLog()
    paras = doc.paragraphs
    if not paras:
        return log
    first = paras[0].absolute_number
    vocab = vocab if vocab is not None else vocabulary([p.text for p in paras])
    captions = {c.strip()[:40] for i in doc.images if len(c := i.caption or "") > 12}
    old = {id(p): p.absolute_number for p in paras}
    out: List[Paragraph] = []
    merged_into: Dict[int, Paragraph] = (
        {}
    )  # old number of a joined tail -> the head it joined
    i = 0
    while i < len(paras):
        head, at, figures = _absorb(
            paras, i, captions, (vocab, log, nlog), old, merged_into
        )
        out.append(head)
        out += figures
        i = at + 1
    log.counts.update(nlog.counts)
    _renumber(doc, out, first, old, merged_into)
    doc.paragraphs = out
    _observe(doc, log)
    return log


def _observe(doc: MarkdownDocument, log: JoinLog) -> None:
    """One line per document; a warn names the FINAL paragraph number, page and opening words of
    each head that was left cut, so the operator can find it in the parsed output."""
    unjoined = {
        id(p): p
        for p in (
            *log.skipped_too_many,
            *log.glued_label,
            *log.hyphen_unsafe,
            *log.attribution_differs,
        )
    }
    heads = sorted(unjoined.values(), key=lambda p: p.absolute_number)
    observe(
        "parser",
        "paragraph_join",
        status="warn" if heads else "ok",
        book=doc.book,
        chapter=doc.chapter_number,
        section=doc.section_id or "full",
        joins=log.joins,
        across_figure=log.counts["across_figure"],
        hyphen_removed=log.counts["hyphen_removed"],
        skipped_too_many=len(log.skipped_too_many),
        glued_label=len(log.glued_label),
        hyphen_unsafe=len(log.hyphen_unsafe),
        attribution_differs=len(log.attribution_differs),
        paragraphs=[p.absolute_number for p in heads[:10]],
        pages=[p.page_number for p in heads[:10]],
        text=heads[0].text[:40] if heads else "",
        note=(
            f"a sentence runs on but was NOT rejoined (more than {MAX_SKIPPED} figure blocks "
            "between, a label glued to the continuation, an unclear hyphen, or two quote "
            "attributions): check these paragraphs (numbers, pages and opening words above) in "
            "the source and join them in the markdown"
            if heads
            else ""
        ),
    )

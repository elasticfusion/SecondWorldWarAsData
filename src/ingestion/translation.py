"""Per-document language detection + Grok translation to English (Phase 0).

Normalizes non-English source documents to English **at ingest**, so the
English-centric Phase 1–3 stack (prompts + `text_utils` name matching) runs
unchanged. Strategy and rationale:
docs/current/dataquality/LANGUAGE_TRANSLATION.md.

Flow per document (operating on the original-language Markdown that the Phase 0
converters produce):

1. :func:`detect_language` — a deterministic check first (:func:`clearly_english`: English
   function words dominate, no other language's do, no non-Latin script), so an English page
   costs nothing; only a page that is not clearly English asks Grok for its language.
2. If English → **no-op** (no Grok translation call, no ``.orig.md``): the
   markdown passes straight through. This is the common, zero-cost case.
3. Else :func:`translate_markdown` — translate to English via Grok, chunked on
   Markdown boundaries so structure (headings, tables, image refs) survives, and
   proper nouns are rendered in conventional English forms.

The heavy work is delegated to an injected :class:`GrokClient`, so the chunking
and orchestration here are unit-testable with a fake client and no network.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from src.utils import item_attempts
from src.utils.observe import observe_error, observe_info, observe_warn_counted
from src.utils.prompt_loader import get_system_prompt, render_prompt

logger = logging.getLogger(__name__)

# Characters of leading text used for language detection — enough to be
# decisive, small enough to keep the detect call cheap.
_DETECT_SAMPLE_CHARS = 4000
# ... of which Grok is sent this much when the deterministic check cannot decide
_GROK_DETECT_CHARS = 1500

# Soft cap on characters per translation chunk. Long documents are split on
# Markdown boundaries below this size so each Grok call stays well within
# limits while never cutting mid-structure.
_TRANSLATE_CHUNK_CHARS = 12000

_ENGLISH_NAMES = {"english", "en", "eng"}

# A translation shorter than this share of its source is a refusal / summary / cut-off, not a
# translation (English runs longer than German or French; CJK prose is shorter in characters
# but never a quarter).
_MIN_TRANSLATION_SHARE = 0.25
# A rejected chunk is asked again once, uncached and at this temperature (a different cache
# key, so a batch run cannot re-serve the bad answer), then split in halves; a half that fails
# is split again, down to this depth (2**3 = 8 pieces at most) before the run stops.
_RETRY_TEMPERATURE = 0.2
_MAX_SPLIT_DEPTH = 3
_REFUSAL = re.compile(
    r"^\W*(?:i['\u2019]?m sorry|i am sorry|sorry|i apologi[sz]e|i cannot|i can['\u2019]?t|"
    r"i['\u2019]?m unable|i am unable|i won['\u2019]?t|as an ai)\b",
    re.IGNORECASE,
)
# A real translation may open like a refusal (a letter or diary: "I cannot go on", "Sorry, Mother").
# An opening alone is therefore not enough: the answer must be short against its source, or a
# short note that talks about the task itself.
_REFUSAL_MAX_SHARE = 0.5
_REFUSAL_NOTE_CHARS = 600
_REFUSAL_TASK_WORDS = re.compile(
    r"\b(?:help|assist|comply|translat\w*|polic(?:y|ies)|guidelines?|appropriate|"
    r"language model|fulfil\w*)\b",
    re.IGNORECASE,
)

# Languages Grok may name for a source page (English names). Anything else is not a detection.
_KNOWN_LANGUAGES = {
    name.lower()
    for name in (
        "English German French Italian Spanish Dutch Polish Czech Portuguese Danish Norwegian "
        "Swedish Finnish Icelandic Hungarian Romanian Bulgarian Serbian Croatian Slovak "
        "Slovenian Slovene Ukrainian Russian Belarusian Lithuanian Latvian Estonian Greek "
        "Turkish Latin Catalan Albanian Macedonian Bosnian Yiddish Hebrew Arabic Persian "
        "Hindi Japanese Chinese Korean Vietnamese Thai Indonesian Malay Tagalog Filipino "
        "Afrikaans Flemish Luxembourgish Esperanto"
    ).split()
} | _ENGLISH_NAMES
# Multi-word and hyphenated names Grok gives (matched as the whole answer).
_KNOWN_LANGUAGES |= {
    "serbo-croatian",
    "classical latin",
    "old english",
    "middle english",
    "old french",
    "middle high german",
    "low german",
    "swiss german",
    "ancient greek",
    "church slavonic",
    "old norse",
    "scottish gaelic",
    "brazilian portuguese",
    "simplified chinese",
    "traditional chinese",
}


_ATTEMPT_KIND = "translation"


class TranslationRejected(RuntimeError):
    """A chunk could not be translated into an acceptable answer after the bounded retries.
    Callers keep the source untranslated (never labelled English), do NOT promote it, and leave
    the document for the next run; the run is alerted.
    """


class LanguageUndetected(TranslationRejected):
    """Grok named no known language for a page that is not clearly English. The page's language
    is unknown, so it is neither translated nor recorded as English: the caller defers it.
    """


@dataclass
class TranslationResult:
    """Outcome of normalizing one document to English.

    Attributes:
        source_language: Detected primary language (English name, e.g. "German").
        translated: True when a Grok translation was applied.
        english_markdown: The English text that feeds Phase 1 (== input when the
            source was already English).
        original_markdown: The original-language markdown (kept for provenance)
            when translated; ``None`` when the source was already English.
        translator: Provenance tag, e.g. "grok:grok-4" (``None`` when not
            translated).
    """

    source_language: str
    translated: bool
    english_markdown: str
    original_markdown: Optional[str] = None
    translator: Optional[str] = None


def is_english(language: str) -> bool:
    """Return True if a detected language name denotes English."""
    return language.strip().lower() in _ENGLISH_NAMES


# Function words of English and of the languages a WWII source is most often in: a page is
# CLEARLY English when English's dominate and no other language's are common. Words two
# languages share ("in", "die", "a") are left out.
_FUNCTION_WORDS = {
    "English": {"the", "and", "of", "to", "was", "were", "with", "which", "that", "had",
                "from", "by", "on", "at", "for", "this", "their", "they", "been", "would"},
    "German": {"der", "und", "das", "nicht", "mit", "dem", "den", "ist", "auf", "sich", "wurde",
               "eine", "einer", "auch", "nach", "zu", "von", "bei", "wir", "sie"},
    "French": {"le", "les", "et", "des", "du", "une", "dans", "est", "pour", "qui", "sur",
               "au", "aux", "pas", "par", "ont", "été", "avec", "nous", "sont"},
    "Italian": {"il", "della", "che", "di", "del", "per", "una", "sono", "nel", "dei",
                "alla", "gli", "delle", "anche", "più", "non", "si", "ha", "dalla", "questo"},
    "Spanish": {"el", "los", "las", "del", "que", "por", "una", "con", "para", "se", "su",
                "fue", "como", "más", "pero", "sus", "este", "entre", "cuando", "muy"},
    "Dutch": {"het", "een", "van", "en", "niet", "zijn", "voor", "dat", "met", "wordt", "werd",
              "ook", "bij", "naar", "uit", "worden", "deze", "wij", "hij", "zij"},
    "Polish": {"w", "nie", "na", "się", "jest", "z", "do", "że", "jak", "dla", "przez",
               "był", "była", "oraz", "jego", "ale", "od", "po", "tak", "który"},
    "Czech": {"je", "se", "na", "že", "jako", "byl", "byla", "jsou", "pro", "jeho", "ale",
              "nebo", "který", "která", "také", "podle", "při", "až", "už", "jen"},
    "Portuguese": {"os", "as", "do", "da", "dos", "das", "em", "um", "uma", "não", "foi", "com",
                   "ao", "pelo", "pela", "seu", "sua", "mas", "como", "são"},
    "Scandinavian": {"og", "er", "ikke", "det", "som", "med", "har", "til", "av", "på", "var",
                     "fra", "jeg", "vi", "och", "inte", "att", "är", "den", "kan"},
}  # fmt: skip
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_LATIN_LETTER = re.compile(r"[A-Za-z\u00C0-\u024F]")
# a word with a letter English does not use (ä ö ü ß é è à ł ą ę ě ř æ ø å ç ñ ...): an English
# history prints some (Saint-Lô, la Fière), a foreign passage many
_ACCENTED = re.compile(r"[\u00C0-\u024F]")
_MAX_ACCENTED_SHARE = 0.02
# markup is not language: HTML tags (tables), image / link targets, code fences (charts)
_MARKUP = re.compile(r"<[^>]*>|!?\[[^\]]*\]\([^)]*\)|```.*?```", re.DOTALL)
_MIN_JUDGED_WORDS = 25  # below it, the share of function words says little
_MIN_ENGLISH_SHARE = (
    0.15  # English function words / all words; ordinary English prose ~0.3
)
_MAX_OTHER_SHARE = 0.02  # another language's function words above this: ask Grok
_LIST_ENGLISH_SHARE = 0.03  # a table or list: few function words, but only English ones
_LIST_OTHER_SHARE = 0.005


def clearly_english(text: str) -> bool:
    """True when ``text`` (markup removed) is English beyond doubt, deterministically: Latin
    script; English function words present, NO other language's common and few accented words.
    A short text needs two distinct English function words and nothing foreign. False means "ask Grok" -
    never "not English": a page of a mixed-language book that quotes a German order, or a
    German page, goes to Grok."""
    words = [w.lower() for w in _WORD.findall(_MARKUP.sub(" ", text or ""))]
    if not _latin("".join(words)):
        return False  # Cyrillic, Greek, CJK...: not English (Grok names the language)
    return _english_words(words) if words else True  # no text: nothing to translate


def _english_words(words: List[str]) -> bool:
    """``clearly_english`` for a text's (Latin-script) words."""
    english, other = _function_word_shares(words)
    accented = sum(1 for w in words if _ACCENTED.search(w)) / len(words)
    if len(words) < _MIN_JUDGED_WORDS:
        return _short_english(words, other, accented)
    prose = english >= _MIN_ENGLISH_SHARE and other <= _MAX_OTHER_SHARE
    listing = english >= _LIST_ENGLISH_SHARE and other <= _LIST_OTHER_SHARE
    return accented <= _MAX_ACCENTED_SHARE and (prose or listing)


def _short_english(words: List[str], other: float, accented: float) -> bool:
    """A few words prove little: two distinct English function words, nothing foreign."""
    distinct = {w for w in words if w in _FUNCTION_WORDS["English"]}
    return len(distinct) >= 2 and other == 0 and accented == 0


def _latin(letters: str) -> bool:
    """At least 90% of the letters are Latin script (an empty string is)."""
    return not letters or len(_LATIN_LETTER.findall(letters)) >= 0.9 * len(letters)


def _function_word_shares(words: List[str]) -> "tuple[float, float]":
    """(share of English function words, the highest share of another language's)."""
    share = {
        lang: sum(1 for w in words if w in vocab) / len(words)
        for lang, vocab in _FUNCTION_WORDS.items()
    }
    english = share.pop("English")
    return english, max(share.values())


def _language_name(answer: str) -> Optional[str]:
    """The known language ``answer`` names, capitalised ("serbo-croatian." -> "Serbo-Croatian"),
    or None. The WHOLE first line is matched against the set (after dropping a parenthetical and
    punctuation), so "Old English" is not read as "Old"."""
    lines = (answer or "").strip().splitlines()
    text = re.sub(r"\([^)]*\)", " ", lines[0] if lines else "")
    name = " ".join(re.sub(r"[^A-Za-z\- ]+", " ", text).lower().split()).strip("- ")
    return name.title() if name in _KNOWN_LANGUAGES else None


def _detect_name(markdown: str, grok, use_cache: bool) -> "tuple[Optional[str], str]":
    """(language name or None, Grok's last answer). "English" at no cost when the text is
    :func:`clearly_english` (or empty). An answer naming no known language is asked again once
    (at a different temperature, so a different cache key); no alert is raised here."""
    sample = markdown.strip()[:_DETECT_SAMPLE_CHARS]
    if not sample or clearly_english(sample):
        return "English", ""
    # Grok names a language from a short sample; the whole block is not needed
    prompt = render_prompt("language_detect", sample=sample[:_GROK_DETECT_CHARS])
    system = get_system_prompt("language_detect")
    resp = ""
    for temperature in (0.0, _RETRY_TEMPERATURE):
        resp, finish = _ask(
            grok,
            prompt,
            system,
            temperature,
            use_cache,
            accept=lambda a: _language_name(a) is not None,
        )
        name = _language_name(resp)
        if name:
            return name, resp
        _drop_rejected(grok, prompt, system, temperature, finish)
    return None, resp


def _undetected(answer: str) -> LanguageUndetected:
    """Alert (actionable) that a page/document/section's language is unknown and return the
    exception to raise: it is neither translated nor recorded as English; the caller defers.
    """
    observe_error(
        "translation",
        "language_undetected",
        note="Grok named no known language for a page that is not clearly English, so the "
        "document is deferred (not translated, not recorded as English). Re-run the book; if "
        "it repeats, check the page's text and the language_detect prompt, or add the "
        "language to _KNOWN_LANGUAGES.",
        answer=(answer or "")[:60],
    )
    return LanguageUndetected(
        f"no known language in Grok's answer: {(answer or '')[:60]!r}"
    )


def detect_language(
    markdown: str, grok, *, use_cache: bool = True, required: bool = True
) -> str:
    """The primary language of a Markdown document: "English" at no cost when it is
    :func:`clearly_english` (or empty), else Grok's answer.

    Returns the English name of the language (e.g. "German"). When Grok names no known language
    (after one retry) and ``required`` (the language of a whole page/document is needed),
    :class:`LanguageUndetected` is raised after an alert. It is NOT answered "English": that
    would record a failure as a finding and let a foreign page through untranslated. With
    ``required=False`` (a fragment inside text already judged) it returns "" with no alert: the
    caller decides what an unknown language means for that fragment and warns once.
    """
    name, answer = _detect_name(markdown, grok, use_cache)
    if name:
        return name
    if not required:
        return ""
    raise _undetected(answer)


def split_markdown_chunks(
    markdown: str, max_chars: int = _TRANSLATE_CHUNK_CHARS
) -> List[str]:
    """Split Markdown into translation chunks without breaking structure.

    Splits on blank-line block boundaries and accumulates blocks up to
    ``max_chars``. A single block larger than ``max_chars`` (e.g. a big table)
    is kept whole as its own chunk rather than cut mid-structure — better to
    send one oversized-but-intact block than to sever a table.
    """
    blocks = re.split(r"\n\s*\n", markdown)
    chunks: List[str] = []
    current: List[str] = []
    size = 0
    for block in blocks:
        block_len = len(block) + 2  # account for the blank-line separator
        if current and size + block_len > max_chars:
            chunks.append("\n\n".join(current))
            current, size = [], 0
        current.append(block)
        size += block_len
    if current:
        chunks.append("\n\n".join(current))
    return [c for c in chunks if c.strip()]


def translate_markdown(
    markdown: str, source_language: str, grok, *, use_cache: bool = True
) -> str:
    """Translate original-language Markdown to English via Grok, chunked.

    Each chunk is translated independently (structure-preserving prompt) and
    rejoined with blank lines. Proper nouns are rendered in conventional English
    forms per the prompt.
    """
    system = get_system_prompt("translation") or ""
    out: List[str] = []
    chunks = split_markdown_chunks(markdown)
    for i, chunk in enumerate(chunks):
        logger.info(
            "Translating chunk %d/%d (%d chars) from %s",
            i + 1,
            len(chunks),
            len(chunk),
            source_language,
        )
        out.append(_translate_tracked(chunk, source_language, grok, system, use_cache))
    return "\n\n".join(out)


def _chunk_attempt_key(chunk: str) -> str:
    """The held-item key of a chunk: the book (``BOOK_NAME``) + the chunk's text hash."""
    digest = hashlib.sha256(chunk.encode("utf-8")).hexdigest()[:16]
    return f"{os.environ.get('BOOK_NAME', '') or 'unknown'}/{digest}"


def _translate_tracked(
    chunk: str, language: str, grok, system: str, use_cache: bool
) -> str:
    """``_translate_chunk`` with the bounded-retry rule: a chunk rejected in
    ``item_attempts.max_failed_runs`` runs is held for review (no more Grok calls until a person
    releases it) and still raises :class:`TranslationRejected`, so the document stays deferred.
    """
    key = _chunk_attempt_key(chunk)
    if item_attempts.is_held(_ATTEMPT_KIND, key):
        logger.info("Translation chunk %s is held for review: not asked again", key)
        raise TranslationRejected(
            f"{len(chunk)}-char {language} chunk is held for review (failed repeatedly); "
            f"release it with: python -m src.utils.item_attempts release {_ATTEMPT_KIND} {key}"
        )
    try:
        answer = _translate_chunk(chunk, language, grok, system, use_cache, 0)
    except TranslationRejected as e:
        item_attempts.record_failure(
            _ATTEMPT_KIND,
            key,
            str(e),
            details={"book": key.split("/", 1)[0], "language": language},
        )
        raise
    item_attempts.record_success(_ATTEMPT_KIND, key)
    return answer


def _has_method(grok, name: str) -> bool:
    """True when ``grok`` really implements ``name`` (a bound method). A Mock invents every
    attribute, but its invented ones are not methods, so it falls back to ``chat_completion``.
    """
    return inspect.ismethod(getattr(grok, name, None))


def _ask(
    grok, prompt, system, temperature, use_cache, accept=None
) -> "tuple[str, Optional[str]]":
    """One completion and its finish_reason (None when the client cannot say). A real
    GrokClient caches the answer only when it was not cut off and ``accept`` approves it, so a
    rejected answer is never persisted. A client without ``chat_completion_with_finish`` (a
    fake) is asked through ``chat_completion``."""
    if _has_method(grok, "chat_completion_with_finish"):
        return grok.chat_completion_with_finish(
            prompt,
            system_prompt=system,
            temperature=temperature,
            use_cache=use_cache,
            cache_type="translation",
            accept=accept,
        )
    return (
        grok.chat_completion(
            prompt,
            system_prompt=system,
            temperature=temperature,
            use_cache=use_cache,
            cache_type="translation",
        ),
        None,
    )


def _drop_rejected(grok, prompt, system, temperature, finish) -> None:
    """Remove the cached copy of a rejected answer so a later run asks again. Needed only when
    the answer came FROM the cache (finish ``cached``, written before this check existed) or
    from a client that caches without ``accept`` (finish None); a live answer from
    ``chat_completion_with_finish`` was never written. Batch mode keeps its cache."""
    if finish not in ("cached", None) or getattr(grok, "batch_mode", False) is True:
        return
    if _has_method(grok, "discard_cached_completion"):
        grok.discard_cached_completion(
            prompt,
            system_prompt=system,
            temperature=temperature,
            cache_type="translation",
        )


def _is_refusal(text: str, source: str) -> bool:
    """A refusal opening AND (short against the source, or a short note about the task):
    a long answer that merely starts "I cannot ..." is a translated letter."""
    if not _REFUSAL.match(text):
        return False
    if len(text) < _REFUSAL_MAX_SHARE * len(source):
        return True
    return len(text) < _REFUSAL_NOTE_CHARS and bool(
        _REFUSAL_TASK_WORDS.search(text[:200])
    )


def _rejection(answer: str, finish: Optional[str], source: str) -> str:
    """Why ``answer`` is not a usable translation of ``source`` ("" when it is)."""
    text = (answer or "").strip()
    source = source.strip()
    if not text:
        return "empty answer"
    if finish == "length":
        return "cut off (finish_reason=length)"
    if len(text) < _MIN_TRANSLATION_SHARE * len(source):
        return f"too short ({len(text)} of {len(source)} source chars)"
    if _is_refusal(text, source):
        return "refusal"
    return ""


def _translate_chunk(
    chunk: str, language: str, grok, system: str, use_cache: bool, depth: int
) -> str:
    """Translate one chunk, never accepting a bad answer. Rejected: ask once more (own cache
    key, so it is cached when it passes), then translate the two halves (paragraph boundaries)
    so 100% of the chunk is covered; a piece that still fails raises
    :class:`TranslationRejected` after an alert."""
    prompt = render_prompt("translation", source_language=language, markdown=chunk)
    reason = ""
    finish: Optional[str] = None
    for attempt, temperature in enumerate((0.1, _RETRY_TEMPERATURE)):
        answer, finish = _ask(
            grok,
            prompt,
            system,
            temperature,
            use_cache,
            accept=lambda a: not _rejection(a, None, chunk),
        )
        reason = _rejection(answer, finish, chunk)
        if not reason:
            return answer.strip()
        logger.warning(
            "Translation rejected (%s); %s",
            reason,
            "retrying" if not attempt else "splitting",
        )
        _drop_rejected(grok, prompt, system, temperature, finish)
    halves = _halve(chunk) if depth < _MAX_SPLIT_DEPTH else None
    if halves is None:
        observe_error(
            "translation",
            "chunk_rejected",
            note=f"Grok's translation was rejected ({reason}) after a retry and splitting "
            f"to depth {depth}; the document is deferred (not promoted, NOT labelled English). "
            "Check the chunk's text (OCR garbage? content filter?) and re-run the book.",
            language=language,
            chunk_chars=len(chunk),
            reason=reason,
            finish_reason=finish if finish is not None else "unknown",
        )
        raise TranslationRejected(f"{reason}: {len(chunk)}-char {language} chunk")
    return "\n\n".join(
        _translate_chunk(part, language, grok, system, use_cache, depth + 1)
        for part in halves
    )


def _halve(text: str) -> Optional["tuple[str, str]"]:
    """Two parts of ``text`` that join back to all of it: cut at the paragraph boundary
    nearest the middle (else the line break nearest it). None when it cannot be cut."""
    for pattern in (r"\n\s*\n", r"\n"):
        cuts = [(m.start(), m.end()) for m in re.finditer(pattern, text.strip())]
        if cuts:
            body = text.strip()
            start, end = min(cuts, key=lambda c: abs(c[0] - len(body) / 2))
            if body[:start].strip() and body[end:].strip():
                return body[:start], body[end:]
    return None


# --- Foreign passages inside an English page / section --------------------------------------
# A page or section is judged by its main language, so a short quotation in another language (a
# German order quoted in an English narrative) would stay in the original. After the page is judged
# English, each sentence is checked for free (``foreign_sentence``); a run of foreign sentences -
# and only that - goes to Grok (detect + translate) and is replaced in place by its translation,
# marked with :func:`translation_marker`. The page's original is kept whole as before.
_SENTENCE_END = re.compile(r"(?<=[.!?:;])\s+(?=[\"'(\[]?[A-ZÀ-ÖØ-Þ0-9])")
# shorter: a name, a title, a citation fragment ("MS, II, 112 ff.")
_MIN_FOREIGN_WORDS = 8
_MIN_FOREIGN_SHARE = 0.2  # another language's function words / all words, at least ...
_MIN_FOREIGN_DISTINCT = (
    3  # ... of 3 different words ("General der Panzertruppen von X": 2)
)
_NAME_WORD = re.compile(r"[^\W\d_]+(?:[-'\u2019][^\W\d_]+)*", re.UNICODE)
_FOREIGN_OVER_ENGLISH = 2.0  # ... and this many times English's


# italic spans are names, titles and foreign terms the author kept on purpose ("*Grundlegender
# Befehl des Oberbefehlshabers West*", "*Seventh Army*"): never translated
_ITALIC = re.compile(r"(?<![*\w])\*[^*\n]+\*(?!\*)|(?<![_\w])_[^_\n]+_(?!\w)")
# a note definition ("<sup>12</sup> General der Kavallerie ...", "[12] ..."): a citation, kept as
# the book prints it (the bibliography quotes it verbatim)
_NOTE_DEFINITION = re.compile(r"^\s*(?:<sup>\s*\[?\d+[a-z]?\]?|\[\d+[a-z]?\])")


def foreign_sentence(sentence: str) -> bool:
    """True when ``sentence`` is in another language than English, for free: Latin script with
    another language's function words common and well above English's, or another script
    altogether - markup, italic spans (names, titles, terms the author kept) and short
    fragments are not judged. A name or unit designation ("352. Infanterie-Division", "*Seventh
    Army*") is not a sentence in another language."""
    text = _ITALIC.sub(" ", _MARKUP.sub(" ", sentence or ""))
    # a hyphenated or elided name ("Chef-du-Pont", "Pont l'Abbé") is one word, not "du"
    words = [w.lower() for w in _NAME_WORD.findall(text)]
    if len(words) < _MIN_FOREIGN_WORDS:
        return False
    letters = "".join(_WORD.findall(text))
    if len(_LATIN_LETTER.findall(letters)) < 0.5 * len(letters):
        return True  # mostly another script (a few look-alike letters are the OCR's)
    english, other, distinct = _foreign_shares(words)
    return (
        distinct >= _MIN_FOREIGN_DISTINCT
        and other >= _MIN_FOREIGN_SHARE
        and other > _FOREIGN_OVER_ENGLISH * english
    )


def _foreign_shares(words: List[str]) -> "tuple[float, float, int]":
    """(English function-word share, the most common other language's share, how many
    distinct function words of that language)."""
    english = sum(1 for w in words if w in _FUNCTION_WORDS["English"]) / len(words)
    best, distinct = 0.0, 0
    for lang, vocab in _FUNCTION_WORDS.items():
        if lang == "English":
            continue
        share = sum(1 for w in words if w in vocab) / len(words)
        if share > best:
            best, distinct = share, len({w for w in words if w in vocab})
    return english, best, distinct


# what starts a markdown line and is not prose: a heading, quote, list or table marker
_LINE_PREFIX = re.compile(r"[ \t]*(?:(?:#{1,6}|>|[-*+]|\d+[.)]|\|)[ \t]*)*")


def _sentence_spans(block: str) -> List[Tuple[int, int]]:
    """(start, end) of each sentence of ``block``: cut at a sentence end and at every line
    break; a line's markdown prefix (``#``, ``>``, ``-``, ``1.``, ``|``) and leading whitespace
    are not part of its sentence, so a translation never displaces them."""
    cuts = sorted(
        {0, len(block)}
        | {m.end() for m in _SENTENCE_END.finditer(block)}
        | {m.end() for m in re.finditer(r"\n", block)}
    )
    spans = []
    for a, b in zip(cuts, cuts[1:]):
        if a == 0 or block[a - 1] == "\n":
            prefix = _LINE_PREFIX.match(block, a)  # always matches (all optional)
            a = prefix.end() if prefix else a
        if a < b and block[a:b].strip():
            spans.append((a, b))
    return spans


def _foreign_runs(block: str) -> List[Tuple[int, int]]:
    """(start, end) character spans of the runs of consecutive foreign sentences in ``block``."""
    runs: List[Tuple[int, int]] = []
    for start, end in _sentence_spans(block):
        if not foreign_sentence(block[start:end]):
            continue
        if runs and runs[-1][1] == start:
            runs[-1] = (runs[-1][0], end)
        else:
            runs.append((start, end))
    return [(a, a + len(block[a:b].rstrip())) for a, b in runs]


def _one_paragraph(text: str) -> str:
    """A translation replacing a passage stays one paragraph (no blank line inside it)."""
    return re.sub(r"\n\s*\n", "\n", (text or "").strip())


def _warn_run_undetected(passage: str) -> None:
    """One counted warning (keyed, not per passage) for a foreign-looking run whose language
    Grok could not name; the run stays as written."""
    observe_warn_counted(
        "translation",
        "embedded_run_undetected",
        key=("embedded",),
        note="A foreign-looking passage (inside an English page, or a short section) had no "
        "determinable language: it was left as written / took its neighbour's language. If "
        "these recur, spot-check the book's pages for real foreign text, or add the language "
        "to _KNOWN_LANGUAGES.",
        sample=passage.strip()[:60],
    )


def translate_embedded(
    markdown: str, grok, *, tag: str = "grok", use_cache: bool = True
) -> Tuple[str, List[str]]:
    """``markdown`` (judged English) with each foreign passage translated in place (marked);
    returns (text, the languages translated). No foreign-looking sentence: unchanged, no call.
    A passage Grok calls English after all, or names no known language for (a name, quote or
    table inside an English page), is left as it is: the page's own language is already known,
    so one unclear fragment must not defer the whole book (:func:`_warn_run_undetected`).
    """
    out: List[str] = []
    languages: List[str] = []
    for block in re.split(r"(\n\s*\n)", markdown):
        pieces, last = [], 0
        runs = [] if _NOTE_DEFINITION.match(block) else _foreign_runs(block)
        for start, end in runs:
            passage = block[start:end]
            lang = detect_language(passage, grok, use_cache=use_cache, required=False)
            if not lang:
                _warn_run_undetected(passage)
                continue
            if is_english(lang):
                continue
            english = _one_paragraph(
                translate_markdown(passage, lang, grok, use_cache=use_cache)
            )
            # mid-line (after any line prefix): the marker right before the passage it covers
            pieces += [block[last:start], f"{translation_marker(lang, tag)} {english}"]
            last = end
            languages.append(lang)
        out.append("".join(pieces) + block[last:])
    return "".join(out), list(dict.fromkeys(languages))


_SHORT_SECTION_CHARS = 200  # below this a section is too little text to name a language


def _inherit_short(names: List[Optional[str]]) -> List[str]:
    """Fill the sections with no language (each too short to judge) from their neighbours: the
    previous section's, or the first known one for leading gaps. Nothing known at all: the
    document's language is undetermined, so it is deferred (:class:`LanguageUndetected`).
    """
    known = [n for n in names if n]
    if not known:
        raise _undetected("")
    out: List[str] = []
    prev = known[0]
    for n in names:
        prev = n or prev
        out.append(prev)
    return out


def _section_names(blocks: List[str], grok, use_cache: bool) -> List[Optional[str]]:
    """Each section's language (None for a short one that names none, with one warning);
    a long section that names none raises :class:`LanguageUndetected`."""
    names: List[Optional[str]] = []
    for block in blocks:
        name, answer = _detect_name(block, grok, use_cache)
        if name is None:
            if len(block.strip()) >= _SHORT_SECTION_CHARS:
                raise _undetected(answer)
            _warn_run_undetected(block)
        names.append(name)
    return names


def _language_runs(
    markdown: str, grok, use_cache: bool
) -> "tuple[List[str], List[str]]":
    """(sections, their languages): the document's blocks in detection-sized sections (each at
    most ``_DETECT_SAMPLE_CHARS``, so every character is looked at), neighbouring sections of
    one language merged - a translation request is one run of one language.

    A section of at least ``_SHORT_SECTION_CHARS`` whose language cannot be named defers the
    document (``LanguageUndetected``). A SHORT one (a tail fragment, a heading) is too little
    text to judge, so it takes its neighbour's language, with one counted warning; only a
    document with no determinable section at all defers."""
    blocks = split_markdown_chunks(markdown, max_chars=_DETECT_SAMPLE_CHARS) or [
        markdown
    ]
    names = _section_names(blocks, grok, use_cache)
    sections: List[str] = []
    languages: List[str] = []
    for block, lang in zip(blocks, _inherit_short(names)):
        lang = "English" if is_english(lang) else lang
        if languages and languages[-1] == lang:
            sections[-1] += "\n\n" + block
        else:
            sections.append(block)
            languages.append(lang)
    return sections, languages


def normalize_to_english(
    markdown: str,
    grok,
    *,
    model_name: Optional[str] = None,
    use_cache: bool = True,
) -> TranslationResult:
    """Detect the language of each SECTION (``_language_runs``) and translate the
    non-English ones to English - a book may mix languages (an English history quoting a German
    order, a German document with an English cover sheet): one language for the whole document
    from its first page would leave the rest untranslated. English sections pass through
    untouched (no translation call; clearly English ones no detection call either); each
    translated section is marked (:func:`translation_marker`); the original is kept whole.
    """
    sections, languages = _language_runs(markdown, grok, use_cache)
    tag = f"grok:{model_name}" if model_name else "grok"
    embedded: List[str] = []
    for i, (sec, lang) in enumerate(zip(sections, languages)):
        if is_english(lang):
            sections[i], found = translate_embedded(
                sec, grok, tag=tag, use_cache=use_cache
            )
            embedded += found
    foreign = [lang for lang in languages if not is_english(lang)] + embedded
    if not foreign:
        logger.info("Document detected as English — no translation")
        return TranslationResult(
            source_language="English",
            translated=False,
            english_markdown=markdown,
        )
    out = []
    for sec, lang in zip(sections, languages):
        if is_english(lang):
            out.append(sec)
            continue
        logger.info("Section detected as %s — translating to English", lang)
        out.append(
            mark_translated(
                translate_markdown(sec, lang, grok, use_cache=use_cache), lang, tag
            )
        )
    return TranslationResult(
        source_language=", ".join(dict.fromkeys(foreign)),
        translated=True,
        english_markdown="\n\n".join(out),
        original_markdown=markdown,
        translator=tag,
    )


# --- Per-page normalization (the unit for mixed-language rolls) ---------------
#
# A microfilm roll / multi-page scan is a container of many small documents in
# possibly-different languages (e.g. an English cover sheet + a German
# interrogation transcript). Detecting/translating per PAGE handles that
# correctly, where per-document would mis-detect the minority-language pages.
# Pages are the physical pages Chandra emits with ``--paginate_output`` (see
# src/ingestion/chunk_pages.split_pages).


@dataclass
class PageTranslation:
    """Per-page language outcome within a multi-page markdown document."""

    page: int
    source_language: str
    translated: bool


@dataclass
class PageNormalizationResult:
    """Outcome of per-page normalization of one multi-page markdown document.

    Attributes:
        english_markdown: Reassembled English markdown (feeds Phase 1). Each
            translated page is prefixed with an inert translation-provenance
            HTML comment (see :func:`translation_marker`); English pages are
            unchanged.
        original_markdown: The original (pre-translation) markdown, kept for
            provenance when ANY page was translated; ``None`` if all pages were
            already English.
        pages: Per-page language outcomes.
        translator: Provenance tag (``None`` when nothing was translated).
    """

    english_markdown: str
    original_markdown: Optional[str]
    pages: List[PageTranslation]
    translator: Optional[str] = None

    @property
    def translated(self) -> bool:
        """True when at least one page was translated."""
        return any(p.translated for p in self.pages)

    @property
    def source_languages(self) -> List[str]:
        """Distinct source languages seen across pages, in first-seen order."""
        seen: List[str] = []
        for p in self.pages:
            if p.source_language not in seen:
                seen.append(p.source_language)
        return seen


_MARKER = re.compile(r"<!--\s*translated from (?P<lang>.+?) by (?P<by>\S+?)\s*-->")
# a marker with the horizontal space around it ("A <!-- m --> B" -> "A B", "<!-- m --> B" -> "B")
_MARKER_WITH_SPACE = re.compile(
    r"([ \t]*)<!--\s*translated from .+? by \S+?\s*-->([ \t]*)"
)


def strip_translation_markers(text: str) -> "tuple[str, List[str]]":
    """(``text`` without its translation markers, the languages they name). A text without a
    marker comes back unchanged, byte for byte."""
    if not _MARKER.search(text or ""):
        return text, []
    languages = list(dict.fromkeys(m["lang"] for m in _MARKER.finditer(text)))
    cleaned = _MARKER_WITH_SPACE.sub(
        lambda m: " " if m.group(1) and m.group(2) else "", text
    )
    return cleaned, languages


# a line's text for matching it to a parsed paragraph: no markdown line prefix, no note markers,
# whitespace collapsed (the parser first removes its own page / footnote markers)
_NOTE_MARKUP = re.compile(r"<sup>.*?</sup>|\[\^?\d+[a-z]?\]", re.DOTALL)


def line_key(line: str) -> str:
    prefix = _LINE_PREFIX.match(line)
    body = line[prefix.end() :] if prefix else line
    return " ".join(_NOTE_MARKUP.sub(" ", body).split())


def lift_translation_markers(text: str) -> "tuple[str, List[tuple]]":
    """(``text`` with every translation marker removed, [(line number, language)] of the marked
    lines of the returned text, in order) - the parser reads the marker-free text with every
    detector as before, then gives the paragraphs holding those lines their provenance
    (``parser._mark_translated_paragraphs``). Unchanged, and no lines, when ``text`` has none.
    """
    if not _MARKER.search(text or ""):
        return text, []
    marked = []
    lines = []
    pending: List[str] = (
        []
    )  # a marker alone on its line (the older per-page form) -> next line
    for number, line in enumerate(text.split("\n")):
        cleaned, langs = strip_translation_markers(line)
        lines.append(cleaned.rstrip() if langs else cleaned)
        langs = pending + langs
        pending = langs if langs and not cleaned.strip() else []
        if not pending:
            marked += [(number, lang) for lang in langs]
    marked += [
        (len(lines) - 1, lang) for lang in pending
    ]  # nothing follows: reported lost
    return "\n".join(lines), marked


def mark_translated(text: str, language: str, translator: str) -> str:
    """``text`` (a translation) with the marker on EVERY paragraph, at the end of the paragraph's
    first line: each parsed paragraph carries its own provenance, whatever the page layout, and
    every line-start structure the parser reads (headings, note definitions, quote and list
    markers, tables, ``* * *`` separators) stays as it was. A block without letters (a
    separator, a rule) is not marked."""
    marker = translation_marker(language, translator)
    out = []
    for block in re.split(r"(\n\s*\n)", text):
        if _WORD.search(block) and not block.isspace():
            first, sep, rest = block.partition("\n")
            block = f"{first.rstrip()} {marker}{sep}{rest}"
        out.append(block)
    return "".join(out)


def translation_marker(language: str, translator: str) -> str:
    """Return the inert per-page translation-provenance marker.

    An HTML comment: visible to a human reading the markdown and parseable by
    tooling, but inert to ``src/parser.py`` and entity extraction (which ignore
    HTML comments — same mechanism as Chandra's ``<!-- Page N -->`` markers), so
    provenance is preserved without contaminating extracted entities.
    """
    return f"<!-- translated from {language} by {translator} -->"


def normalize_pages_to_english(  # pylint: disable=too-many-locals
    markdown: str,
    chunk_start_page: int,
    grok,
    *,
    model_name: Optional[str] = None,
    use_cache: bool = True,
) -> PageNormalizationResult:
    """Detect + translate a multi-page markdown document **per physical page**.

    Splits ``markdown`` into physical pages (``--paginate_output`` separators via
    :func:`chunk_pages.split_pages`), then for each page: detect language;
    English → pass through untouched; non-English → translate and prefix the
    inert :func:`translation_marker`. Pages are reassembled in order. The
    pre-translation markdown is retained as ``original_markdown`` whenever any
    page was translated.
    """
    # Local import to avoid a module-load cycle (chunk_pages imports table
    # detection, which is heavier than this module needs at import time).
    from src.ingestion.chunk_pages import (  # pylint: disable=import-outside-toplevel
        split_pages,
    )

    tag = f"grok:{model_name}" if model_name else "grok"
    pages = split_pages(markdown, chunk_start_page)
    out_pages: List[str] = []
    outcomes: List[PageTranslation] = []
    any_translated = False
    for physical_page, page_md in pages:
        language = detect_language(page_md, grok, use_cache=use_cache)
        if is_english(language):
            page_en, found = translate_embedded(
                page_md, grok, tag=tag, use_cache=use_cache
            )
            out_pages.append(page_en)
            label = "English" + (f" (with {', '.join(found)})" if found else "")
            outcomes.append(PageTranslation(physical_page, label, bool(found)))
            any_translated = any_translated or bool(found)
            continue
        english = translate_markdown(page_md, language, grok, use_cache=use_cache)
        out_pages.append(mark_translated(english, language, tag))
        outcomes.append(PageTranslation(physical_page, language, True))
        any_translated = True
    return PageNormalizationResult(
        english_markdown="\n\n".join(out_pages),
        original_markdown=markdown if any_translated else None,
        pages=outcomes,
        translator=tag if any_translated else None,
    )


# --- Shared per-track adapter -------------------------------------------------
#
# Each Phase-0 track (convert/OCR-narrative/video) produces original-language
# markdown and must normalize it to English BEFORE promote-to-parse, so the
# English-centric Phase 1-3 stack never sees a non-English document. This adapter
# is the single reuse point: config-gated, builds its own Grok client, picks
# per-document vs per-page. Disabled or English returns the markdown unchanged; a FAILED
# translation raises (the caller defers the document, never promotes foreign text).


# --- Observability (fail-safe; never raises into the phase) ------------------
# Canonical Phase-0 OBSERV: one greppable line per normalization decision.
# Anti-swallow rule — an error is LOUD, never silent (and is re-raised by the adapter).
def _observe_translation(lang: str, action: str, *, reason: str = "") -> None:
    """Emit ``OBSERV translation.normalized lang=<> action=<>``.

    ``translated``, ``unchanged`` (legitimately already-English), and
    ``disabled`` (a configured choice) are info; ``error`` and any unexpected
    action are LOUD. Fail-safe: never raises into the phase.
    """
    fields: Dict[str, Any] = {"lang": lang, "action": action}
    if reason:
        fields["reason"] = str(reason)[:200]
    if action in ("translated", "unchanged", "disabled"):
        observe_info("translation", "normalized", **fields)
    else:
        observe_warn_counted(
            "translation",
            "normalized",
            key=(action,),
            note="the document could not be normalised to English: check the 'reason' field "
            "and the Grok translation settings, then re-run Phase 0 for it",
            **fields,
        )


def translation_enabled(config: Optional[dict] = None) -> bool:
    """True unless Phase-0 translation is switched OFF (``ingestion.translate: false`` or
    ``PHASE0_TRANSLATE=0``): a non-English document is translated to English by default (the
    Phase 1-3 stack is English-centric), an English one costs nothing (:func:`clearly_english`).
    The ONE switch for every track (convert, OCR, video, OOB)."""
    import os

    env = os.environ.get("PHASE0_TRANSLATE")
    if env in ("0", "1"):
        return env == "1"
    if config is None:
        try:
            from src.utils.config import load_config

            config = load_config()
        except Exception:  # noqa: BLE001 - no config: the default
            return True
    return bool((config or {}).get("ingestion", {}).get("translate", True))


def normalize_markdown_to_english(
    markdown: str,
    *,
    per_page: bool = False,
    grok=None,
    config: Optional[dict] = None,
) -> str:
    """Normalize produced markdown to English for ANY track. Returns the English
    markdown (== input when disabled / already English).

    per_page=True uses physical-page detection (Chandra multi-page OCR); False
    uses whole-document detection (a single converted/transcript document).
    English pages/docs pass through untouched; translated output carries the
    inert provenance marker.

    A FAILED translation raises (``TranslationRejected`` / ``LanguageUndetected`` / any other
    error, after an alert): returning the foreign text would promote it into the English-only
    Phase 1-3 stack. The caller must not write or promote the document and leaves it for the
    next run. (A Grok funding / connectivity stop is a ``BaseException`` and passes through to
    ``stop_cause.run_main``, which defers the book.)
    """
    if not markdown or not markdown.strip():
        return markdown
    if not translation_enabled(config):
        _observe_translation("unknown", "disabled", reason="translation not enabled")
        return markdown
    try:
        if grok is None:
            from src.grok_client import GrokClient
            from src.utils.config import load_config, get_paths

            grok = GrokClient(get_paths(load_config())["api_cache"])
        model_name = None
        try:
            model_name = (config or {}).get("api", {}).get("grok", {}).get("model")
        except (
            Exception
        ):  # noqa: BLE001  # nosec B110 - benign fail-safe (observability/cleanup; loud OBSERV elsewhere)
            pass
        if per_page:
            return _normalize_per_page(markdown, grok, model_name)
        return _normalize_whole_doc(markdown, grok, model_name)
    except Exception as e:
        logger.error("Translation normalization FAILED (document deferred): %s", e)
        _observe_translation("unknown", "error", reason=str(e))
        raise


def _normalize_per_page(markdown: str, grok, model_name) -> str:
    """Per-page (Chandra multi-page OCR) normalization branch. Preserves log + return exactly."""
    page_res = normalize_pages_to_english(markdown, 1, grok, model_name=model_name)
    if page_res.translated:
        langs = ", ".join(page_res.source_languages)
        logger.info(
            "Translated non-English markdown (%s) to English",
            langs,
        )
        _observe_translation(langs, "translated")
    else:
        _observe_translation("English", "unchanged")
    return page_res.english_markdown


def _normalize_whole_doc(markdown: str, grok, model_name) -> str:
    """Whole-document normalization branch. Preserves log + return exactly."""
    doc_res = normalize_to_english(markdown, grok, model_name=model_name)
    if doc_res.translated:
        logger.info("Translated %s markdown to English", doc_res.source_language)
        _observe_translation(doc_res.source_language, "translated")
    else:
        _observe_translation(doc_res.source_language, "unchanged")
    return doc_res.english_markdown

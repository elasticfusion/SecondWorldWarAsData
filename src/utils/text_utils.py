"""Text utility functions for name normalization and string processing.

Centralized text processing utilities used across extraction modules.
Supports all European languages including Germanic, Romance, Slavic,
Baltic, Celtic, Uralic, and Hellenic language families.
"""

import re
import unicodedata
from functools import lru_cache
from typing import Optional

# European transliteration map for characters that unicodedata doesn't handle well
_EUROPEAN_TRANSLITERATIONS = {
    # Germanic: German, Dutch, Scandinavian, Icelandic
    "ä": "ae",
    "ö": "oe",
    "ü": "ue",
    "Ä": "Ae",
    "Ö": "Oe",
    "Ü": "Ue",
    "ß": "ss",
    "ij": "ij",
    "å": "aa",
    "Å": "Aa",
    "ø": "oe",
    "Ø": "Oe",
    "æ": "ae",
    "Æ": "Ae",
    "ð": "d",
    "Ð": "D",
    "þ": "th",
    "Þ": "Th",
    # Romance: French, Spanish, Portuguese, Italian, Romanian
    "œ": "oe",
    "Œ": "Oe",
    "ç": "c",
    "Ç": "C",
    "ñ": "n",
    "Ñ": "N",
    "ã": "a",
    "Ã": "A",
    "õ": "o",
    "Õ": "O",
    "ă": "a",
    "Ă": "A",
    "ș": "s",
    "Ș": "S",
    "ț": "t",
    "Ț": "T",
    "î": "i",
    "Î": "I",
    # Slavic: Polish, Czech, Slovak, Croatian, Serbian, Slovenian, Bulgarian
    "ł": "l",
    "Ł": "L",
    "ź": "z",
    "Ź": "Z",
    "ż": "z",
    "Ż": "Z",
    "ą": "a",
    "Ą": "A",
    "ę": "e",
    "Ę": "E",
    "ś": "s",
    "Ś": "S",
    "ć": "c",
    "Ć": "C",
    "ń": "n",
    "Ń": "N",
    "ř": "r",
    "Ř": "R",
    "š": "s",
    "Š": "S",
    "č": "c",
    "Č": "C",
    "ž": "z",
    "Ž": "Z",
    "ě": "e",
    "Ě": "E",
    "ů": "u",
    "Ů": "U",
    "ď": "d",
    "Ď": "D",
    "ť": "t",
    "Ť": "T",
    "ň": "n",
    "Ň": "N",
    "đ": "d",
    "Đ": "D",
    # Baltic: Lithuanian, Latvian
    # ("ą"/"ę" already mapped in the Slavic block above — do not re-add (duplicate dict keys).)
    "ė": "e",
    "Ė": "E",
    "į": "i",
    "Į": "I",
    "ų": "u",
    "Ų": "U",
    "ū": "u",
    "Ū": "U",
    "ķ": "k",
    "Ķ": "K",
    "ļ": "l",
    "Ļ": "L",
    "ņ": "n",
    "Ņ": "N",
    "ģ": "g",
    "Ģ": "G",
    # Celtic: Irish, Welsh
    "ẁ": "w",
    "ẃ": "w",
    "ŵ": "w",
    "ỳ": "y",
    "ý": "y",
    "ŷ": "y",
    "Ý": "Y",
    # Uralic: Hungarian, Finnish, Estonian
    "ő": "o",
    "Ő": "O",
    "ű": "u",
    "Ű": "U",
    # Greek transliteration
    "α": "a",
    "β": "v",
    "γ": "g",
    "δ": "d",
    "ε": "e",
    "ζ": "z",
    "η": "i",
    "θ": "th",
    "ι": "i",
    "κ": "k",
    "λ": "l",
    "μ": "m",
    "ν": "n",
    "ξ": "x",
    "ο": "o",
    "π": "p",
    "ρ": "r",
    "σ": "s",
    "ς": "s",
    "τ": "t",
    "υ": "y",
    "φ": "f",
    "χ": "ch",
    "ψ": "ps",
    "ω": "o",
    "Α": "A",
    "Β": "V",
    "Γ": "G",
    "Δ": "D",
    "Ε": "E",
    "Ζ": "Z",
    "Η": "I",
    "Θ": "Th",
    "Ι": "I",
    "Κ": "K",
    "Λ": "L",
    "Μ": "M",
    "Ν": "N",
    "Ξ": "X",
    "Ο": "O",
    "Π": "P",
    "Ρ": "R",
    "Σ": "S",
    "Τ": "T",
    "Υ": "Y",
    "Φ": "F",
    "Χ": "Ch",
    "Ψ": "Ps",
    "Ω": "O",
}


# Cyrillic -> Latin, ICAO Doc 9303 / GOST 7.79-2000 (system B, ASCII digraphs, no diacritics).
# Russian/Ukrainian/Belarusian/Serbian/Bulgarian/Macedonian letters; the soft/hard signs are
# dropped (ICAO practice). Example: Жуков -> Zhukov, Ярославль -> Yaroslavl.
_CYRILLIC_LOWER = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "iu",
    "я": "ia", "є": "ie", "і": "i", "ї": "i", "ґ": "g", "ў": "u", "ј": "j", "љ": "lj",
    "њ": "nj", "ћ": "c", "ђ": "dj", "џ": "dz", "ѕ": "dz", "ѣ": "e", "ѳ": "f", "ѵ": "i",
}  # fmt: skip
_CYRILLIC_TRANSLITERATIONS = {
    **_CYRILLIC_LOWER,
    **{k.upper(): v.capitalize() for k, v in _CYRILLIC_LOWER.items()},
}
_EUROPEAN_TRANSLITERATIONS.update(_CYRILLIC_TRANSLITERATIONS)

# Build regex pattern for transliteration (longest match first)
_TRANSLIT_PATTERN = re.compile(
    "|".join(
        re.escape(k) for k in sorted(_EUROPEAN_TRANSLITERATIONS, key=len, reverse=True)
    )
)


@lru_cache(maxsize=2000)
def transliterate(text: str) -> str:
    """Transliterate European characters (Latin, Greek, Cyrillic) to ASCII equivalents.

    Uses language-aware mappings (e.g., German ö→oe, not just o; Cyrillic per ICAO/GOST).
    Falls back to Unicode NFKD decomposition for unmapped characters; characters with no
    ASCII form (CJK, Arabic...) are dropped here - use ``normalize_name_ascii`` for a
    never-empty key.
    """
    result = _TRANSLIT_PATTERN.sub(
        lambda m: _EUROPEAN_TRANSLITERATIONS[m.group()], text
    )
    result = unicodedata.normalize("NFKD", result)
    return result.encode("ascii", "ignore").decode("ascii")


def _has_non_latin_letter(text: str) -> bool:
    """True if ``text`` has an alphabetic character outside the Latin script (Cyrillic, Greek,
    CJK, Arabic...). Such text cannot be ASCII-folded without losing it.

    Two things are NOT non-Latin, so Latin names keep the key they always had: modifier letters
    (category Lm: the transliteration marks in Muʿammar, ʿAziz, Hawaiʻi, which the ASCII fold
    drops) and compatibility forms of Latin (fullwidth ＪＯＨＮ, which NFKC folds to JOHN).
    """
    return any(
        ch.isalpha()
        and unicodedata.category(ch) != "Lm"
        and not unicodedata.name(ch, "LATIN").startswith("LATIN")
        for ch in unicodedata.normalize("NFKC", text)
    )


def _unicode_key(name: str) -> str:
    """Script-preserving key (NFKC + casefold, same punctuation strip as the Latin key)."""
    key = unicodedata.normalize("NFKC", name).casefold()
    return re.sub(r"\s+", " ", re.sub(r"[,.'\u2019]", "", key)).strip()


def _finish_key(key: str) -> str:
    """ "" unless the key holds at least one letter/digit (an all-punctuation name is no key)."""
    return key if any(ch.isalnum() for ch in key) else ""


@lru_cache(maxsize=1000)
def normalize_name(name: str) -> str:
    """Normalize person or group name for index keys (THE name-key rule).

    - Latin text: case-fold, NFKD ASCII-fold (ö -> o, Döllmann -> dollmann), strip , . '
      and collapse whitespace. Identical to the historical key, so existing Latin index keys
      and filenames do not change. (Umlaut rule: the INDEX key folds ö -> o; the cross-language
      MATCH key ``normalize_name_ascii`` uses ö -> oe. Both are pinned by tests; changing
      either re-keys data.)
    - Non-Latin text (Cyrillic, Greek, CJK, Arabic...): NFKC + casefold, script preserved
      (Жуков -> жуков), never the empty string.
    - Returns "" ONLY when the name has no letter or digit at all; callers MUST treat that as
      "no key" and skip + alert (see ``require_name_key``).
    """
    if _has_non_latin_letter(name):
        return _finish_key(_unicode_key(name))
    key = unicodedata.normalize("NFKD", name.strip().lower())
    key = key.encode("ascii", "ignore").decode()
    key = key.replace(",", "").replace(".", "").replace("'", "")
    return _finish_key(re.sub(r"\s+", " ", key).strip())


@lru_cache(maxsize=1000)
def normalize_name_ascii(name: str) -> str:
    """Normalize name to lowercase ASCII for cross-language matching (Dönitz ↔ Doenitz;
    Жуков ↔ Zhukov). Text with no ASCII form (CJK, Arabic) falls back to the Unicode key
    instead of "" so distinct names never collapse together."""
    key = transliterate(name).strip().lower()
    if _finish_key(key):
        return key
    return _finish_key(_unicode_key(name))


def require_name_key(name: str, scope: str, what: str) -> str:
    """``normalize_name(name)``, or "" after an actionable alert when no key can be built
    (the caller must then skip the record rather than index it under ""). Shared guard.
    """
    key = normalize_name(name or "")
    if not key:
        from src.utils.observe import observe_warn_counted

        observe_warn_counted(
            scope,
            "empty_name_key",
            key=(what,),
            note=f"a {what} name has no letters or digits so it cannot be indexed and was "
            "skipped; fix the extraction that produced the name (it is blank or punctuation)",
            what=what,
        )
    return key


@lru_cache(maxsize=500)
def normalize_whitespace(text: str) -> str:
    """Collapse multiple spaces to single space.

    Args:
        text: Text to normalize

    Returns:
        Text with normalized whitespace
    """
    return re.sub(r"\s+", " ", text.strip())


@lru_cache(maxsize=500)
def remove_special_chars(text: str, keep_spaces: bool = True) -> str:
    """Remove special characters from text, keeping only alphanumeric.

    Args:
        text: Text to clean
        keep_spaces: Whether to keep spaces (default: True)

    Returns:
        Cleaned text
    """
    if keep_spaces:
        return re.sub(r"[^a-zA-Z0-9\s]", "", text)
    return re.sub(r"[^a-zA-Z0-9]", "", text)


@lru_cache(maxsize=500)
def to_filename_safe(text: str, max_length: int = 50) -> str:
    """Convert text to filesystem-safe filename component.

    Transliterates European characters, removes special characters,
    and replaces spaces with underscores.

    Args:
        text: Text to convert
        max_length: Maximum length of result (default: 50)

    Returns:
        Filesystem-safe string
    """
    safe = transliterate(text)
    safe = re.sub(r"[^a-zA-Z0-9\s]", "", safe)
    safe = re.sub(r"\s+", "_", safe.strip())
    return safe[:max_length]


def truncate_text(text: str, max_length: int, suffix: str = "...") -> str:
    """Truncate text to maximum length with optional suffix.

    Args:
        text: Text to truncate
        max_length: Maximum length including suffix
        suffix: Suffix to add if truncated (default: "...")

    Returns:
        Truncated text
    """
    if len(text) <= max_length:
        return text
    return text[: max_length - len(suffix)] + suffix


@lru_cache(maxsize=200)
def extract_initials(name: str) -> str:
    """Extract initials from a name.

    Args:
        name: Full name

    Returns:
        Initials (uppercase)
    """
    parts = name.split()
    initials = []
    for part in parts:
        if part and part[0].isalpha():
            initials.append(part[0].upper() + ".")
    return "".join(initials)


def similarity_ratio(text1: str, text2: str) -> float:
    """Calculate similarity ratio between two texts.

    Compares both original and ASCII-transliterated versions,
    returning the higher score. This handles cross-language matching
    (e.g., Dönitz vs Donitz).

    Args:
        text1: First text
        text2: Second text

    Returns:
        Similarity ratio (0.0 to 1.0)
    """
    from difflib import SequenceMatcher

    original = SequenceMatcher(None, text1.lower(), text2.lower()).ratio()
    ascii_ratio = SequenceMatcher(
        None, normalize_name_ascii(text1), normalize_name_ascii(text2)
    ).ratio()
    return max(original, ascii_ratio)


# --- control characters, untrusted text, path segments -----------------------------------------

#: reject-if-present test for a control character (C0 controls and DEL). For CLEANING text use
#: ``collapse_text`` (stored/log text) or ``strip_control_chars`` (LLM JSON: keeps
#: TAB/LF/CR, which are legal JSON whitespace).
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_JSON_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]")


def strip_control_chars(text: str) -> str:
    """Remove non-whitespace control characters (0x00-0x1f except tab/newline/CR) from model
    output. Single source of truth for the control-char strip shared across batch-result handling
    (``batch_api`` re-exports it)."""
    return _JSON_CONTROL_CHARS_RE.sub("", text or "")


def collapse_text(value: object, limit: Optional[int] = None) -> str:
    """Untrusted text as one clean line: control characters and invisible/bidi format characters
    removed (``url_hygiene.scrub``), whitespace runs collapsed, capped at ``limit`` (None = no cap).
    Never raises."""
    from src.utils.url_hygiene import scrub

    text = " ".join(scrub(value).split())
    return text if limit is None else text[:limit]


def safe_path_segment(
    name: object,
    fallback: str = "unknown",
    limit: int = 128,
    *,
    strip: str = "._-",
    collapse: bool = True,
) -> str:
    """``name`` reduced to ``[A-Za-z0-9._-]`` so it is one path segment (never a separator),
    stripped of ``strip`` at both ends, capped at ``limit``; ``fallback`` when nothing is left.
    ``collapse`` turns a run of unsafe characters into one ``_`` (else one ``_`` each).
    """
    pattern = _UNSAFE_SEGMENT_RUN if collapse else _UNSAFE_SEGMENT_CHAR
    cleaned = pattern.sub("_", str(name or "").strip()).strip(strip)
    # cap first, then strip again: the cut must not leave the segment ending in "." / "-" / "_"
    return cleaned[:limit].rstrip(strip) or fallback


_UNSAFE_SEGMENT_RUN = re.compile(r"[^A-Za-z0-9._-]+")
_UNSAFE_SEGMENT_CHAR = re.compile(r"[^A-Za-z0-9._-]")

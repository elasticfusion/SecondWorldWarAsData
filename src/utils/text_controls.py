"""Leaf helpers for untrusted text: invisible/line-control scrubbing and credential masking.

LEAF MODULE: imports nothing from ``src`` (``src.utils.observe`` and ``src.utils.url_hygiene``
both import it; ``url_hygiene`` imports ``observe``, so neither may be imported here).

Text that came from a document, an LLM or the web must not carry anything that can forge or hide
a line, or change how a string reads. ONE definition for URLs, stored find text, answer text,
log fields and alerts:

* ``LINE_CONTROLS``: ASCII and C1 controls and the Unicode line/paragraph separators. Replaced by
  a space (they separate things).
* ``INVISIBLE``: every Unicode "format" (Cf) character that draws nothing: soft hyphen, zero-width
  space, direction marks and overrides, BOM, word joiner, tag characters... DELETED, so no word
  boundary is invented (``a<ZWSP>b`` -> ``ab``). U+200C/U+200D (zero-width non-joiner/joiner) are
  kept: Persian, Indic scripts and emoji sequences need them. Variation selectors are kept too:
  U+FE0F selects the emoji form. A test pins this list against ``unicodedata``.

``mask_secrets`` hides credentials in free text (an exception message that embeds a request URL,
a presigned S3 URL) before it leaves the platform.
"""

from __future__ import annotations

import re

LINE_CONTROLS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
INVISIBLE = re.compile(
    "[\u00ad\u0600-\u0605\u061c\u06dd\u070f\u0890\u0891\u08e2\u180e\u200b\u200e\u200f"
    "\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb\U000110bd\U000110cd"
    "\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0001"
    "\U000e0020-\U000e007f]"
)


def scrub(value: object) -> str:
    """``value`` as text with line controls replaced by a space and invisible format characters
    deleted. Never raises."""
    return INVISIBLE.sub(
        "", LINE_CONTROLS.sub(" ", str(value if value is not None else ""))
    )


# Query params that carry a CREDENTIAL (login token, signed-URL signature, session). The single
# rule used by url_hygiene (identity keys, redact_url) and by ``mask_secrets``.
SECRET_PARAMS = frozenset(
    {
        "token",
        "access_token",
        "id_token",
        "refresh_token",
        "auth",
        "api_key",
        "apikey",
        "key",
        "sig",
        "signature",
        "expires",
        "policy",
        "key-pair-id",
        "password",
        "passwd",
        "pwd",
        "session",
    }
)
SECRET_PREFIXES = (
    "x-amz-",
)  # X-Amz-Algorithm/Credential/Signature/Security-Token/Date/...
REDACTED = "REDACTED"
MASK = "***"


def is_secret_param(name: str) -> bool:
    """True when a query parameter NAME looks like a credential."""
    n = name.lower()
    return n in SECRET_PARAMS or n.startswith(SECRET_PREFIXES)


# --- mask_secrets -------------------------------------------------------------------------
# Every pattern is LINEAR: each starts at a lookbehind-guarded token start (so overlapping starts
# inside one long run are impossible) and every quantifier is bounded. A test pins 100k-character
# adversarial inputs under 0.5 s. A secret is masked up to the next whitespace/&/#/quote/;/, : a
# signature tail glued on by observe's ``_safe`` (``sig=abc_next_words``) is over-masked on purpose.
_MAX_CHUNK = (
    65536  # longer text is masked in chunks (observe already bounds its fields)
)
_VALUE_MAX = 4096
_NAME_MAX = 127

# ``?a=1&b=2`` / ``;sig=abc`` pairs: the URL rule (SECRET_PARAMS / SECRET_PREFIXES).
_QUERY_PAIR = re.compile(
    rf"([?&;])([\w.\-]{{1,{_NAME_MAX}}})=([^\s&#\"'<>]{{0,{_VALUE_MAX}}})"
)
# ``name = `` / ``"name": `` / ``name:`` in free text, JSON or Python repr. Only the name and
# separator are matched here: the value is read by ``_VALUE`` once the name is known to be secret.
_NAME_SEP = re.compile(
    rf"(?<![\w.\-])([\"']?)([A-Za-z][\w.\-]{{0,{_NAME_MAX - 1}}})\1[ \t]*[:=][ \t]*"
)
_VALUE = re.compile(
    rf"(?:([\"'])[^\"'\r\n]{{1,{_VALUE_MAX}}}|[^\s&#\"'<>,;]{{1,{_VALUE_MAX}}})"
)
_COOKIE = re.compile(
    rf"(?i)(?<![\w.\-])((?:set[-_])?cookie[ \t]*[:=][ \t]*)[^\r\n]{{1,{_VALUE_MAX}}}"
)
_SCHEME = re.compile(
    rf"(?i)(?<![A-Za-z0-9])(Bearer|Basic|Token)([\s_:]+)([A-Za-z0-9._~+/=\-]{{1,{_VALUE_MAX}}})"
)
_USERINFO = re.compile(
    r"(?i)(?<![\w+.\-])([a-z][a-z0-9+.\-]{0,20}://[^\s/:@]{1,256}:)[^\s/@]{1,256}(?=@)"
)
_AWS_SECRET_LABEL = re.compile(
    rf"(?i)(?<![\w])((?:aws_?)?secret_?(?:access_?)?key[\"']?(?:[ \t]*[:=][ \t]*|[ \t]+)[\"']?)"
    rf"[A-Za-z0-9/+=]{{20,{_VALUE_MAX}}}"
)
_TOKEN_SHAPES = re.compile(
    r"(?<![\w\-])(?:"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])"
    r"|xai-[A-Za-z0-9]{20,256}"
    r"|gh[pousr]_[A-Za-z0-9]{20,256}"
    r"|github_pat_\w{20,256}"
    r"|xox[bpars]-[\w\-]{10,256}"
    r"|eyJ[\w\-]{1,2048}\.eyJ[\w\-]{1,2048}\.[\w\-]{1,2048}"
    r"|(?:IQoJ|FwoG)[A-Za-z0-9/+=]{40,2048}"
    r")"
)

# A name is a credential when (lowercased, ``-``/``.`` -> ``_``) it equals or ends with one of these.
# ``max_tokens``, ``token_count``, ``secretary`` and ``book_key`` are NOT credentials.
_SECRET_NAMES = (
    "token", "access_token", "refresh_token", "id_token", "session_token", "auth_token",
    "api_key", "apikey", "x_api_key", "secret", "client_secret", "secret_key",
    "secret_access_key", "aws_secret_access_key", "private_key", "password", "passwd", "pwd",
    "signature", "x_amz_signature", "x_amz_credential", "x_amz_security_token",
    "x_goog_signature", "x_goog_credential", "credential", "sig", "cookie", "set_cookie",
)  # fmt: skip
_SECRET_COMPACT = tuple(n.replace("_", "") for n in _SECRET_NAMES if len(n) >= 5)
_SECRET_PREFIX_NAMES = ("x_amz_", "x_goog_")


def _is_secret_name(name: str) -> bool:
    n = name.lower().replace("-", "_").replace(".", "_")
    if n.startswith(_SECRET_PREFIX_NAMES):
        return True
    if any(n == k or n.endswith("_" + k) for k in _SECRET_NAMES):
        return True
    return n.replace("_", "").endswith(_SECRET_COMPACT)


def _looks_like_credential(value: str) -> bool:
    """A bare word ("granted", "Basic") is not a credential; digits, symbols or mixed case are."""
    return (
        len(value) >= 16
        or any(c.isdigit() or c in "+/=_~" for c in value)
        or any(c.isupper() for c in value[1:])
    )


def _mask_scheme(m: re.Match) -> str:
    scheme, sep, value = m.groups()
    if scheme.lower() == "bearer" or (
        len(value) >= 8 and _looks_like_credential(value)
    ):
        return f"{scheme}{sep}{MASK}"
    return m.group(0)


def _mask_query_pair(m: re.Match) -> str:
    sep, name, _value = m.groups()
    return f"{sep}{name}={MASK}" if is_secret_param(name) else m.group(0)


def _mask_named(text: str) -> str:
    """Mask the value after every credential-looking ``name=`` / ``name:``."""
    out: list[str] = []
    pos = 0
    for m in _NAME_SEP.finditer(text):
        if m.start() < pos or not _is_secret_name(m.group(2)):
            continue
        v = _VALUE.match(text, m.end())
        if v is None:
            continue
        out += (text[pos : m.end()], MASK)
        pos = v.end()
    out.append(text[pos:])
    return "".join(out)


def _mask_authorization(text: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _NAME_SEP.finditer(text):
        if m.start() < pos or m.group(2).lower() != "authorization":
            continue
        v = _VALUE.match(text, m.end())
        if v is None or not _looks_like_credential(v.group(0).strip("\"'")):
            continue
        out += (text[pos : m.end()], MASK)
        pos = v.end()
    out.append(text[pos:])
    return "".join(out)


def _mask_chunk(text: str) -> str:
    out = _SCHEME.sub(_mask_scheme, text)
    out = _USERINFO.sub(lambda m: m.group(1) + MASK, out)
    out = _TOKEN_SHAPES.sub(MASK, out)
    out = _QUERY_PAIR.sub(_mask_query_pair, out)
    out = _COOKIE.sub(lambda m: m.group(1) + MASK, out)
    out = _AWS_SECRET_LABEL.sub(lambda m: m.group(1) + MASK, out)
    return _mask_authorization(_mask_named(out))


def _chunks(text: str):
    """``text`` in pieces of at most ``_MAX_CHUNK``, cut at whitespace where one is near the end."""
    i, n = 0, len(text)
    while i < n:
        end = min(n, i + _MAX_CHUNK)
        if end < n:
            cut = max(text.rfind(" ", i, end), text.rfind("&", i, end))
            if cut > end - 4096:
                end = cut + 1
        yield text[i:end]
        i = end


def mask_secrets(text: object) -> str:
    """``text`` with credential values replaced by ``***``: URL query values whose names look
    like credentials, ``X-Amz-*``/``X-Goog-*`` values, ``token``/``api_key``/``secret``/
    ``password``/``signature``/``cookie``... pairs (``=`` or ``:``, plain, JSON or repr),
    ``Bearer``/``Basic``/``Token`` credentials, ``Authorization`` values, URL ``user:pw@``,
    labelled AWS secret keys, and well-known token shapes (AWS key/session ids, xAI, GitHub, Slack,
    JWT). Linear time; never raises.
    """
    try:
        return "".join(_mask_chunk(c) for c in _chunks(str(text)))
    except Exception:  # noqa: BLE001 - masking must never break the caller
        return MASK

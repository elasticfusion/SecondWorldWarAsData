"""Shared plumbing for the Basic-auth review UIs (dedup, urlreview): one place for the security
headers, the JSON body parse with type checks, the CSRF check, the safe-name check and the error
response that never returns an exception text to the client.

Same-origin rule (the UIs are fronted by the REST API ``DedupApi`` in cloudformation/compute.yaml
and are served from the same host as their API): a request is same-origin when its ``Origin``
equals ``https://<Host header>``. The API Gateway proxy event carries the caller's ``Host`` and
``Origin`` headers unchanged, so no deployment setting is needed. Browsers always send ``Origin``
on a cross-site POST (and ``Sec-Fetch-Site`` on current ones); a POST that carries neither is
refused (fail closed: a non-browser operator tool must send ``Origin: https://<host>``).
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from pathlib import Path

from src.dedup.merge import member_file_name
from src.ingestion.book_slug import is_safe_slug
from src.utils.entity_records import is_record_file
from src.utils.observe import observe_error

_SNAPSHOT_ID = re.compile(r"^[0-9]{10,16}$")

# The page's own inline script/style only; data only from this origin; no framing; no forms.
_BASE_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; {img}base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


class UiError(Exception):
    """A client mistake: ``message`` is safe to return as-is (a fixed string, never a caught
    exception's text)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def page_csp(
    *, allow_https_images: bool = False, allow_data_images: bool = False
) -> str:
    """The Content-Security-Policy for a UI page (images only when the page shows them:
    ``https:`` for remote images, ``data:`` for an image the API returns inline as base64).
    """
    sources = (["https:"] if allow_https_images else []) + (
        ["data:"] if allow_data_images else []
    )
    return _BASE_CSP.format(img=f"img-src {' '.join(sources)}; " if sources else "")


# Sent on every response (HTML and JSON): no framing, HTTPS only, no sniffing, no caching.
_COMMON_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
    "Cache-Control": "no-store",
}


def page_headers(
    *, allow_https_images: bool = False, allow_data_images: bool = False
) -> dict:
    return {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Security-Policy": page_csp(
            allow_https_images=allow_https_images, allow_data_images=allow_data_images
        ),
        "Referrer-Policy": "no-referrer",
        **_COMMON_HEADERS,
    }


def html_response(
    status: int,
    body: str,
    *,
    allow_https_images: bool = False,
    allow_data_images: bool = False,
) -> dict:
    return {
        "statusCode": status,
        "headers": page_headers(
            allow_https_images=allow_https_images, allow_data_images=allow_data_images
        ),
        "body": body,
    }


def json_response(status: int, body: Any) -> dict:
    """A JSON response. No CORS header: the UI is same-origin."""
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", **_COMMON_HEADERS},
        "body": json.dumps(body),
    }


def _header(event: dict, name: str) -> str:
    headers = event.get("headers") or {}
    if not isinstance(headers, dict):
        return ""
    want = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == want:
            return str(value or "").strip()
    return ""


def check_post(event: dict) -> None:
    """Refuse a state-changing request that is not a same-origin JSON POST (CSRF defence).
    Raises ``UiError(403/415)``; returns None when the request may proceed."""
    if not _header(event, "content-type").lower().startswith("application/json"):
        raise UiError(415, "Content-Type must be application/json")
    origin = _header(event, "origin")
    fetch_site = _header(event, "sec-fetch-site").lower()
    host = _header(event, "host")
    if origin:
        if not host or origin.lower() != f"https://{host}".lower():
            raise UiError(403, "cross-origin request refused")
    elif fetch_site:
        if fetch_site not in ("same-origin", "none"):
            raise UiError(403, "cross-origin request refused")
    else:
        raise UiError(403, "Origin header required")
    if fetch_site and fetch_site not in ("same-origin", "none"):
        raise UiError(403, "cross-origin request refused")


def parse_json_body(event: dict) -> dict:
    """The request body as a JSON object. A missing, non-JSON or non-object body is a 400."""
    raw = event.get("body")
    if not isinstance(raw, str) or not raw.strip():
        raise UiError(400, "a JSON object body is required")
    try:
        body = json.loads(raw)
    except ValueError:
        raise UiError(400, "invalid JSON body") from None
    if not isinstance(body, dict):
        raise UiError(400, "a JSON object body is required")
    return body


def body_str(body: dict, key: str, *, default: Optional[str] = None) -> str:
    """``body[key]`` as a string (a 400 when present but not a string)."""
    value = body.get(key, default)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise UiError(400, f"{key} must be a string")
    return value


def body_index(body: dict, key: str, *, default: int = 0) -> int:
    """``body[key]`` as a non-negative int (bool and strings are refused)."""
    value = body.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise UiError(400, f"{key} must be a non-negative integer")
    return value


def body_index_set(body: dict, key: str) -> set:
    """``body[key]`` as a set of non-negative ints (default empty)."""
    value = body.get(key, [])
    if not isinstance(value, list) or len(value) > 1000:
        raise UiError(400, f"{key} must be a list of integers")
    out = set()
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise UiError(400, f"{key} must be a list of integers")
        out.add(item)
    return out


def body_str_set(body: dict, key: str) -> set:
    """``body[key]`` as a set of file names (each a safe plain name; default empty)."""
    value = body.get(key, [])
    if not isinstance(value, list) or len(value) > 1000:
        raise UiError(400, f"{key} must be a list of file names")
    return {safe_name(item, key) for item in value}


def safe_name(value: Any, what: str = "filename") -> str:
    """``value`` as the file name of an entity RECORD (a plain ``.json`` name: no path, no '..',
    no control character, no leading dot), else a 400. Reuses ``member_file_name`` (the rule every
    merge path applies to a report member) and ``entity_records.is_record_file`` (the one list of
    non-record files: index.json, the duplicate/not-duplicate reports, curated lists, dotfiles),
    so a client can never name the index or a report as a record to read, move or delete.
    """
    name = member_file_name({"filename": value}) if isinstance(value, str) else ""
    if (
        not name
        or not name.endswith(".json")
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
        or not is_record_file(Path(name))
    ):
        raise UiError(400, f"invalid {what}")
    return name


def safe_book(value: Any) -> str:
    """``value`` as a book slug (``book_slug.is_safe_slug``: a single ``[A-Za-z0-9._-]`` segment,
    not '.'/'..'), else a 400. A book flows into S3 keys, so it is checked at every entry.
    """
    if not isinstance(value, str) or not is_safe_slug(value) or len(value) > 200:
        raise UiError(400, "invalid book")
    return value


def write_json_checked(storage: Any, path: str, data: dict) -> bool:
    """Write ``data`` and say whether it was stored. ``storage.write_json`` returns without
    raising when the write-time schema guard blocks a record, so the same guard runs first
    (``record_stats=False``: the write below is the one recording point). False = not written.
    """
    import copy

    from src.utils.file_lock import _validate_entity

    if not _validate_entity(Path(path), copy.deepcopy(data), record_stats=False):
        return False
    storage.write_json(path, data)
    return True


def safe_snapshot_id(value: Any) -> str:
    """A merge snapshot id (milliseconds since the epoch, digits only), else a 400."""
    if not isinstance(value, str) or not _SNAPSHOT_ID.match(value):
        raise UiError(400, "invalid snapshot_id")
    return value


def closed_choice(value: Any, allowed, what: str) -> str:
    """``value`` when it is one of ``allowed`` (a closed set, checked once), else a 400."""
    if not isinstance(value, str) or value not in allowed:
        raise UiError(400, f"unknown {what}")
    return value


def is_not_found(exc: BaseException) -> bool:
    """True when ``exc`` means the stored object does not exist (S3 NoSuchKey/404, a local missing
    file, or the in-memory test double's KeyError); any other failure is a real error.
    """
    if isinstance(exc, (KeyError, FileNotFoundError)):
        return True
    code = str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code", ""))
    return code in ("NoSuchKey", "404", "NotFound")


def error_response(scope: str, exc: BaseException, *, where: str = "") -> dict:
    """The response for an unexpected failure: observed (an actionable error alert naming the
    log), and a generic 500 to the client - never the exception text."""
    if isinstance(exc, UiError):
        return json_response(exc.status, {"error": exc.message})
    observe_error(
        scope,
        "unhandled",
        note=(
            "a review-UI request failed unexpectedly: open this Lambda's CloudWatch log for "
            "the traceback, then retry or fix the record it names"
        ),
        where=where,
        error_type=type(exc).__name__,
    )
    return json_response(500, {"error": "internal error (see the Lambda log)"})

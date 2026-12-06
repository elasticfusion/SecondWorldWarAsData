"""D37-4 (owner 2026-11-29): an exact match is downloaded and its original kept; a small one is
ingested at once, a larger one waits for the operator.

For each bibliography record an exact match resolved (D37-2: ``source_metadata.findings`` with
``verified_by: exact_match``) and not yet downloaded, the Phase 3 step ``exact_downloads``:

1. picks the file: an archive.org item's public EPUB, else its PDF (from the item's metadata; only
   under ``https://archive.org/download/<identifier>/``); a Gutenberg ebook's EPUB; a NARA
   record's page scans (built into one PDF; at most ``NARA_MAX_SCANS``);
2. downloads it (``fetch``): https only, every redirect hop SSRF-checked and kept on the source's
   own hosts, at most ``MAX_BYTES``, and the bytes must be what they claim (``%PDF-``; an EPUB is a
   zip whose ``mimetype`` says so);
3. keeps the original in the data bucket with its provenance (``source/exact/<source>/<BibID>/``:
   the file, named by its sha256, and ``<sha256>.provenance.json``: URL, where it redirected, when, sha256,
   bytes, the exact match it came from);
4. measures it (in a child process with a time limit: hostile PDFs are not parsed in the task):
   pages for a PDF, characters for an EPUB;
5. ingests it when it holds at most ``MAX_PAGES`` (25) pages, or ``MAX_CHARS`` (75,000) characters
   (about 12,500 words): it is copied to ``contentrepository/org-exact-downloads/<slug>.<ext>``, the
   normal intake (malware scan, Phase 0-3), and the record holds it (``download_path``, D7). The
   slug is readable (owner 2026-11-29: an upload's file name often says nothing): title, author's
   surname, year, then the source's id, e.g. ``Battle_of_the_Bulge_Cole_1965_ia-x2``;
6. else holds it for the operator (``download_status: gated``): a ``download-approval`` item on
   the URL review page; approving it copies the kept original to the same intake key, and the next
   run sees it there and marks the record downloaded.

An outage (a source that does not answer) leaves the record as it was: the next run downloads it
(D37-5 reruns the book). A file that is not what it claims, too big, or off the source's hosts is
recorded as ``error`` with the reason, and alerted once per run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess  # nosec B404 - the file is measured in a bounded child process
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from src.schemas import ULID_BODY, is_ulid
from src.utils.aws_clients import is_s3_not_found, s3_and_bucket
from src.utils.clock import utc_now_iso
from src.utils.hashing import sha256_file
from src.utils.observe import observe, observe_error, observe_warn_counted

logger = logging.getLogger(__name__)

MAX_PAGES = 25
MAX_CHARS = 75_000  # about 12,500 words: 25 pages of text
MAX_BYTES = 500 * 1024 * 1024
NARA_MAX_SCANS = MAX_PAGES  # more scans: held for the operator, not downloaded
MEASURE_TIMEOUT_S = 60
# a source segment (book_slug.is_source_segment): a file below it is named by its own stem, so each
# download is its own book (a plain folder would name every file after the folder)
INTAKE_PREFIX = "contentrepository/org-exact-downloads/"
MAX_SCAN_BYTES = 50 * 1024 * 1024  # one NARA page image
RECHECK_DAYS = 90  # a record with no file is looked at again (a scan may be added)
RETRY_HOURS = (
    12  # a record whose source did not answer waits this long before another try
)
DOWNLOAD_SECONDS = 600  # wall clock for one file
MAX_PER_RUN = 20  # files downloaded in one run (the rest wait for the next)
_CHILD_BYTES = 2 * 1024**3  # address space of a measuring child
STORE_PREFIX = "source/exact/"
PROVIDER = "download-approval"
_MAX_HOPS = 5
_TIMEOUT_S = 60
_CHUNK = 1 << 20
_SOURCES = ("archive_org", "gutenberg", "nara_catalog")
# the hosts a source's download may be on (a redirect elsewhere is refused)
_HOSTS = {
    # archive.org and its file servers (ia800000.us.archive.org); not web.archive.org (replays any page)
    "archive_org": re.compile(
        r"(?!(.+\.)?web\.archive\.org)([a-z0-9-]+\.)*archive\.org"
    ),
    "gutenberg": re.compile(r"(www\.)?gutenberg\.org"),
    "nara_catalog": re.compile(r"catalog\.archives\.gov|s3\.amazonaws\.com"),
}
# a bucket host is only NARA's for these paths (path-style S3 serves any bucket)
_S3_NARA_PATH = re.compile(r"/NARAprodstorage/")
_ARCHIVE_FILE = re.compile(
    r"https://archive\.org/download/([A-Za-z0-9._-]{1,100})/[^?#]+"
)
_STORED_KEY = re.compile(
    r"source/exact/(archive_org|gutenberg|nara_catalog)/" + ULID_BODY + "/"
    r"[0-9a-f]{64}\.(pdf|epub)"
)
_SLUG_KEY = re.compile(
    r"contentrepository/org-exact-downloads/[A-Za-z0-9._-]{1,150}\.(pdf|epub)"
)


class Unavailable(Exception):
    """The source did not answer: not an answer about the file; the next run tries again."""


class NotAvailable(Exception):
    """There is no file to take (a NARA record with no scans, a borrow-only item, an ebook with no
    file): not an error and not worth an alert; looked at again after ``RECHECK_DAYS``.
    """


class Refused(Exception):
    """The file is not one we take (too big, not what it claims, off the source's hosts)."""


# ---------------- what to fetch ----------------


def exact_finding(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    findings = (entry.get("source_metadata") or {}).get("findings") or []
    return next(
        (
            f
            for f in findings
            if isinstance(f, dict)
            and f.get("verified_by") == "exact_match"
            and f.get("source") in _SOURCES
        ),
        None,
    )


def file_url(finding: Dict[str, Any]) -> Tuple[str, str]:
    """(URL of the file, format) for an archive.org or Gutenberg exact match; ("", "") if none."""
    url = str(finding.get("url") or "")
    if finding.get("source") == "gutenberg":
        m = re.fullmatch(r"https://www\.gutenberg\.org/ebooks/([0-9]{1,8})", url)
        return (
            (f"https://www.gutenberg.org/ebooks/{m.group(1)}.epub3.images", "epub")
            if m
            else ("", "")
        )
    m = re.fullmatch(r"https://archive\.org/details/([A-Za-z0-9._-]{1,100})", url)
    return _archive_file(m.group(1)) if m else ("", "")


def _archive_file(identifier: str) -> Tuple[str, str]:
    """An archive.org item's public EPUB, else PDF, from its own metadata ("" when none)."""
    from src.extraction.supplemental_search import fetch_archive_org_metadata

    meta = fetch_archive_org_metadata(identifier)
    if meta is None:  # the answer is None for an outage and for a missing item alike
        raise Unavailable("archive.org metadata not read")
    if meta.get("archive_org_access") != "download":
        return "", ""
    for key, fmt in (("epub_url", "epub"), ("pdf_url", "pdf")):
        f = _ARCHIVE_FILE.fullmatch(str(meta.get(key) or ""))
        if f and f.group(1) == identifier:
            return f.group(0), fmt
    return "", ""


# ---------------- downloading ----------------


def _hop(url: str, source: str) -> Any:
    from src.utils.url_hygiene import (
        HOST_TRANSIENT,
        _pinned_get_once,
        resolve_host,
        vet_url_for_fetch,
    )

    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or parts.port not in (None, 443)
        or not _HOSTS[source].fullmatch(host)
        or (host == "s3.amazonaws.com" and not _S3_NARA_PATH.match(parts.path))
    ):
        raise Refused(f"not a {source} https URL: {_safe(host or url[:60])}")
    vet = vet_url_for_fetch(url, scope="exact.download")
    if vet is None:
        # vet_url_for_fetch says only None: ask again why. A DNS failure that may pass later is an
        # outage (tried again next run); a non-public or non-existent address is a permanent refusal.
        if resolve_host(host)[1] == HOST_TRANSIENT:
            raise Unavailable(f"DNS for {_safe(host)} did not answer")
        raise Refused("the host does not resolve to a public address")
    return _pinned_get_once(
        url, vet.host, vet.vetted, timeout=_TIMEOUT_S, headers={"User-Agent": _agent()}
    )


def _safe(text: Any) -> str:
    """Untrusted text (a redirect target) as one safe, printable line."""
    return "".join(c if c.isprintable() and c.isascii() else "?" for c in str(text))[
        :80
    ]


def _agent() -> str:
    from src.utils.url_fetch import (
        _USER_AGENT,
    )  # noqa: SLF001 - one identity for our fetches

    return _USER_AGENT


def fetch(
    url: str, source: str, dest: Path, max_bytes: int = MAX_BYTES
) -> Dict[str, Any]:
    """Download ``url`` to ``dest`` (redirects followed hop by hop on the source's hosts), within
    ``max_bytes`` and ``DOWNLOAD_SECONDS``. Returns ``{"resolved_url", "bytes", "sha256",
    "content_type"}``. Raises Unavailable / Refused."""
    from src.utils.link_safety import LinkFlagged

    deadline = time.monotonic() + DOWNLOAD_SECONDS
    current = url
    for _ in range(_MAX_HOPS + 1):
        try:
            resp = _hop(current, source)
        except Refused:
            raise
        except LinkFlagged as e:  # known-malicious URL: terminal, never retried
            raise Refused(f"link flagged: {_safe(e)}") from e
        except Exception as e:  # noqa: BLE001 - the network: try again next run
            raise Unavailable(type(e).__name__) from e
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get(
            "Location"
        ):
            current = urljoin(current, resp.headers["Location"])
            resp.close()
            continue
        try:
            return _save(resp, current, dest, max_bytes, deadline)
        except (Refused, Unavailable, NotAvailable):
            raise
        except (
            Exception
        ) as e:  # noqa: BLE001 - a dropped connection, a bad header: next run
            raise Unavailable(type(e).__name__) from e
        finally:
            resp.close()
    raise Refused("too many redirects")


def _check_complete(resp: Any, size: int) -> None:
    """A body shorter than its Content-Length (not for a compressed one) was cut off: an outage."""
    declared = int(resp.headers.get("Content-Length") or 0)
    plain = str(resp.headers.get("Content-Encoding") or "").lower() in ("", "identity")
    if declared and plain and declared != size:
        raise Unavailable(f"truncated body: {size} of {declared} bytes")


def _save(
    resp: Any, url: str, dest: Path, max_bytes: int, deadline: float
) -> Dict[str, Any]:
    if resp.status_code in (401, 403):  # restricted or borrow-only: no file to take
        raise NotAvailable(f"http {resp.status_code}")
    if resp.status_code in (404, 410):
        raise Refused(f"gone: http {resp.status_code}")
    if resp.status_code != 200:
        raise Unavailable(f"http {resp.status_code}")
    if int(resp.headers.get("Content-Length") or 0) > max_bytes:
        raise Refused(f"over {max_bytes} bytes")
    h, size = hashlib.sha256(), 0
    with open(dest, "wb") as f:
        for chunk in resp.iter_content(_CHUNK):
            size += len(chunk)
            if size > max_bytes:
                raise Refused(f"over {max_bytes} bytes")
            if time.monotonic() > deadline:
                raise Unavailable("too slow: over the time allowed for one file")
            h.update(chunk)
            f.write(chunk)
    _check_complete(resp, size)
    return {
        "resolved_url": url,
        "bytes": size,
        "sha256": h.hexdigest(),
        "content_type": str(resp.headers.get("Content-Type", ""))[:100],
    }


def check_format(path: Path, fmt: str) -> None:
    """The bytes are what they claim. Raises Refused."""
    with open(path, "rb") as f:
        head = f.read(8)
    if fmt == "pdf" and head.startswith(b"%PDF-"):
        return
    if fmt == "epub" and head.startswith(b"PK\x03\x04"):
        import zipfile

        try:
            with zipfile.ZipFile(path) as z:
                info = z.getinfo("mimetype")
                if info.file_size <= 64:  # never inflate a bomb in this process
                    with z.open(info) as f:
                        if f.read(65).strip() == b"application/epub+zip":
                            return
        except (zipfile.BadZipFile, KeyError, OSError) as e:
            raise Refused(f"not an EPUB: {type(e).__name__}") from e
    raise Refused(f"not a {fmt.upper()} file")


# ---------------- measuring (child process) ----------------

_MEASURE = r"""
import json, re, sys, zipfile
path, fmt = sys.argv[1], sys.argv[2]
if fmt == "pdf":
    import fitz
    with fitz.open(path) as d:
        print(json.dumps({"pages": d.page_count}))
else:
    chars, read, cut = 0, 0, False
    with zipfile.ZipFile(path) as z:
        entries = z.infolist()
        cut = len(entries) > 2000
        for i in entries[:2000]:
            if not i.filename.lower().endswith((".xhtml", ".html", ".htm")):
                continue
            data = z.open(i).read(20_000_001)
            read += len(data)
            cut = cut or len(data) > 20_000_000
            if read > 50_000_000:
                cut = True
                break
            text = re.sub(rb"<[^>]*>", b" ", data).decode("utf-8", "replace")
            chars += len(" ".join(text.split()))
    print(json.dumps({"chars": 10**9 if cut else chars}))  # unread text: not "small"
"""

_IMAGES_TO_PDF = r"""
import sys, fitz
out, paths = sys.argv[1], sys.argv[2:]
doc = fitz.open()
for p in paths:
    with fitz.open(p) as img:
        doc.insert_pdf(fitz.open("pdf", img.convert_to_pdf()))
doc.save(out)
"""


_LIMITS = (
    "import resource\n"
    f"resource.setrlimit(resource.RLIMIT_AS, ({_CHILD_BYTES}, {_CHILD_BYTES}))\n"
    f"resource.setrlimit(resource.RLIMIT_CPU, ({MEASURE_TIMEOUT_S}, {MEASURE_TIMEOUT_S}))\n"
    "resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 30, 1 << 30))\n"
)


def _child(script: str, *args: str) -> str:
    """Run ``script`` on a downloaded (untrusted, not yet malware-scanned) file: a separate
    process with a time limit, memory / CPU / output-size limits and NO credentials (a clean
    environment: the task role's AWS and API keys stay in this process)."""
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": tempfile.gettempdir()}
    try:
        done = subprocess.run(  # nosec B603 - our own script, fixed arguments, no shell
            [sys.executable, "-c", _LIMITS + script, *args],
            capture_output=True,
            timeout=MEASURE_TIMEOUT_S,
            check=True,
            env=env,
        )
    except subprocess.TimeoutExpired as e:
        raise Unavailable("the measuring child ran out of time") from e
    except (subprocess.SubprocessError, OSError) as e:
        raise Refused(f"could not be read: {type(e).__name__}") from e
    return done.stdout.decode("utf-8", "replace")


def measure(path: Path, fmt: str) -> Dict[str, int]:
    """``{"pages": N}`` (PDF) or ``{"chars": N}`` (EPUB). Raises Refused when it cannot be read."""
    try:
        got = json.loads(_child(_MEASURE, str(path), fmt).strip().splitlines()[-1])
    except (ValueError, IndexError) as e:
        raise Refused("could not be measured") from e
    return {k: int(v) for k, v in got.items() if k in ("pages", "chars")}


def small(size: Dict[str, int]) -> bool:
    """25 pages or fewer, or about the same amount of text."""
    if "pages" in size:
        return 0 < size["pages"] <= MAX_PAGES
    return 0 < size.get("chars", 0) <= MAX_CHARS


# ---------------- naming ----------------


def _words(text: Any, limit: int) -> str:
    t = unicodedata.normalize("NFKD", str(text or ""))
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[^A-Za-z0-9]+", "_", t).strip("_")
    return t[:limit].rstrip("_")


def slug(entry: Dict[str, Any], finding: Dict[str, Any]) -> str:
    """A readable, unique slug: ``<Title>_<Surname>_<Year>_<source id>``."""
    from src.enrichment import exact_match
    from src.ingestion.book_slug import is_safe_slug

    citation = entry.get("citation") or {}
    matched = finding.get("matched") or {}
    title = _words(matched.get("title") or citation.get("title"), 60) or "Untitled"
    who = _words(exact_match.surname(citation.get("author")).title(), 30)
    year = str(matched.get("year") or "")
    url = str(finding.get("url") or "")
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    tag = {"archive_org": "ia-", "gutenberg": "pg", "nara_catalog": "naid"}[
        finding["source"]
    ] + _words(tail, 40)
    unique = hashlib.sha256(url.encode("utf-8")).hexdigest()[
        :6
    ]  # long ids are cut above
    name = "_".join(p for p in (title, who, year, tag, unique) if p)
    if not is_safe_slug(name):
        raise Refused("no safe name")
    return name


# ---------------- the bucket ----------------


def store_original(
    s3: Any, bucket: str, entry: Dict[str, Any], finding: Dict[str, Any], path: Path,
    got: Dict[str, Any], fmt: str, url: str,
) -> str:  # fmt: skip
    """Keep the original and its provenance; returns its key."""
    bib = str(entry.get("BibliographyID") or "")
    if not is_ulid(bib):
        raise Refused("the record has no BibliographyID")
    base = f"{STORE_PREFIX}{finding['source']}/{bib}/"
    key = f"{base}{got['sha256']}.{fmt}"
    s3.upload_file(str(path), bucket, key)
    provenance = {
        "BibliographyID": bib,
        "url": url,
        **got,
        "format": fmt,
        "fetched_at": utc_now_iso(),
        "exact_match": finding,
        "key": key,
    }
    s3.put_object(
        Bucket=bucket,
        Key=f"{base}{got['sha256']}.provenance.json",
        Body=json.dumps(provenance, default=str).encode("utf-8"),
        ContentType="application/json",
    )
    return key


def submit(
    s3: Any, bucket: str, stored_key: str, intake_key: str, bib_id: str = ""
) -> None:
    """Copy a kept original to the intake (both keys checked: they may come from a stored item;
    ``bib_id``: the record the item is for - the original must be that record's own)."""
    if not _STORED_KEY.fullmatch(stored_key) or not _SLUG_KEY.fullmatch(intake_key):
        raise Refused("not a kept download or an intake key")
    if bib_id and f"/{bib_id}/" not in stored_key:
        raise Refused("the kept download is another record's")
    if stored_key.rsplit(".", 1)[1] != intake_key.rsplit(".", 1)[1]:
        raise Refused("format mismatch")
    s3.copy_object(
        Bucket=bucket, Key=intake_key, CopySource={"Bucket": bucket, "Key": stored_key}
    )


def exists(s3: Any, bucket: str, key: str) -> bool:
    """Whether the object exists. Only "not found" is False: any other error (access denied,
    throttling) is raised, so it is said and tried again, not read as "not approved yet".
    """
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except Exception as e:  # noqa: BLE001 - classified below
        if is_s3_not_found(e):
            return False
        raise


# ---------------- NARA ----------------


def nara_pdf(
    finding: Dict[str, Any], config: Dict[str, Any], work: Path
) -> Tuple[Path, str, Dict[str, Any]]:
    """The record's page scans, downloaded and built into one PDF; returns (path, URL, what the
    scans were: ``scans`` = [{url, size, sha256}] as fetched, and the ``manifest_sha256`` of the
    list NARA gave). NARA supplies no checksum, only each scan's size: a scan whose bytes differ
    in size, or a list that differs from the approved one, is refused (no PDF is used).
    """
    from src.enrichment import acquisition_fetchers as af

    naid = str(finding.get("naId") or "")
    key = str(config.get("nara_api_key") or "")
    if not naid.isdigit() or not key:
        raise Unavailable("no naId or NARA key")
    found = af.nara_digital_objects(naid, key)
    scans = _scan_list(found)
    _check_manifest(finding, naid, found)
    paths, kept = _fetch_scans(scans, work, naid)
    out = work / "nara.pdf"
    _child(_IMAGES_TO_PDF, str(out), *paths)
    if out.stat().st_size > MAX_BYTES:
        raise Refused(f"the built PDF is over {MAX_BYTES} bytes")
    manifest = str((found or {}).get("manifest_sha256") or "")
    return (
        out,
        str(finding.get("url") or ""),
        {"scans": kept, "manifest_sha256": manifest},
    )


_IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"II*\x00", b"MM\x00*", b"%PDF-")


def _scan_list(found: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The record's scans (url, declared size); raises when it was not read, has none (most are not digitized), or
    has more than are taken unasked."""
    if found is None:
        raise Unavailable("NARA record not read")
    urls: List[str] = list(found.get("object_urls") or [])
    if not urls:
        raise NotAvailable("no page scans")
    if len(urls) > NARA_MAX_SCANS:
        raise _TooLarge(len(urls))
    sizes = {s.get("url"): s.get("size") for s in found.get("scans") or []}
    return [{"url": u, "size": sizes.get(u)} for u in urls]


def _check_manifest(
    finding: Dict[str, Any], naid: str, found: Optional[Dict[str, Any]]
) -> None:
    """The scan list must be the one a person approved (the finding's ``manifest_sha256``, when
    it has one); otherwise nothing is built."""
    approved = finding.get("manifest_sha256")
    current = (found or {}).get("manifest_sha256")
    if not (isinstance(approved, str) and approved and approved != current):
        return
    if any(s.get("size") is None for s in (found or {}).get("scans") or []):
        # NARA left a size out of this reply: no full fingerprint, so no verdict; ask again later
        raise Unavailable("NARA's scan list came without every size")
    _mismatch(naid, "manifest_changed", "NARA's scan list is not the one approved")


def _mismatch(naid: str, event: str, why: str) -> None:
    observe_error(
        "exact_download",
        event,
        naId=naid,
        note=f"{why}; no PDF was built from it. Review the record's scans at "
        f"https://catalog.archives.gov/id/{naid} and re-approve, or leave it",
    )
    raise Refused(why)


def _check_image(path: Path) -> None:
    """A scan is a JPEG, PNG, TIFF or one-page PDF by its bytes (MuPDF would open anything)."""
    with open(path, "rb") as f:
        head = f.read(8)
    if not head.startswith(_IMAGE_MAGIC):
        raise Refused("a NARA scan is not a JPEG, PNG, TIFF or PDF")


def _fetch_scans(
    scans: List[Dict[str, Any]], work: Path, naid: str = ""
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Download each scan; returns (paths, [{url, size, sha256}] of the bytes got). A declared
    size of None or 0 is NARA's "unmeasured": not checked. A scan whose size differs from the
    declared one is fetched once more; if it differs again it is refused, and if the second fetch
    fails the record waits (Unavailable)."""
    paths, kept = [], []
    for i, scan in enumerate(scans):
        u = scan["url"]
        p = work / f"scan{i:03d}{Path(urlsplit(u).path).suffix.lower()[:5] or '.img'}"
        got = fetch(u, "nara_catalog", p, MAX_SCAN_BYTES)
        _check_image(p)
        declared = scan.get("size")
        if declared and declared != got["bytes"]:
            got = _refetch_scan(u, p, naid)
            if declared != got["bytes"]:
                _mismatch(
                    naid,
                    "scan_size_mismatch",
                    f"scan {i + 1} is {got['bytes']} bytes, NARA lists {declared}",
                )
        paths.append(str(p))
        kept.append({"url": u, "size": got["bytes"], "sha256": got["sha256"]})
    return paths, kept


def _refetch_scan(url: str, path: Path, naid: str) -> Dict[str, Any]:
    """The second fetch of a scan whose size differed; a failure of it is an outage."""
    try:
        got = fetch(url, "nara_catalog", path, MAX_SCAN_BYTES)
        _check_image(path)
    except (Refused, Unavailable) as e:
        raise Unavailable(f"scan re-fetch failed: {_safe(e)}"[:80]) from e
    return got


class _TooLarge(Exception):
    """More NARA scans than are downloaded unasked: held for the operator."""

    def __init__(self, pages: int):
        super().__init__(f"{pages} scans")
        self.pages = pages


# ---------------- one record ----------------


def _ready(s3: Any, bucket: str, entry: Dict[str, Any]) -> bool:
    """A held download the operator approved (its intake key exists now): the record holds it."""
    meta = (entry.get("source_metadata") or {}).get("download") or {}
    key = str(meta.get("intake_key") or "")
    if entry.get("download_status") != "gated" or not _SLUG_KEY.fullmatch(key):
        return False
    if not exists(s3, bucket, key):
        return False
    _hold(entry, key, meta)
    return True


def _hold(entry: Dict[str, Any], intake_key: str, meta: Dict[str, Any]) -> None:
    """The record holds the download - unless it already holds a copy (a local holding or a NARA
    visit scan, D7: that one stays; the download is kept beside it in ``download``)."""
    from src.enrichment.local_holdings import is_held_path

    entry["download_status"] = "downloaded"
    if not is_held_path(entry.get("download_path")):
        entry["download_path"] = intake_key
        entry["availability"] = "local"
    meta["ingested"] = True
    entry.setdefault("source_metadata", {})["download"] = meta


def _stale(entry: Dict[str, Any], finding: Dict[str, Any]) -> bool:
    """The recorded download is for another exact match than the record's current one (or none was
    recorded): start again, the old file stays kept in the bucket."""
    meta = (entry.get("source_metadata") or {}).get("download") or {}
    return bool(meta.get("finding_url")) and meta["finding_url"] != finding.get("url")


def _recent(meta: Dict[str, Any], key: str, hours: float) -> bool:
    try:
        return time.time() - float(meta.get(key) or 0) < hours * 3600
    except (TypeError, ValueError):
        return False


def _waiting_state(entry: Dict[str, Any]) -> str:
    """ "" (go on) or an outcome when the record's state says there is nothing to do now."""
    meta = (entry.get("source_metadata") or {}).get("download") or {}
    status = entry.get("download_status")
    if status in ("downloaded", "error"):
        return (
            "skipped"  # an error is not retried: the record says why (a person decides)
        )
    if status == "skipped" and _recent(meta, "checked_at", RECHECK_DAYS * 24):
        return "skipped"  # no file to take: looked at again after RECHECK_DAYS
    if status != "gated" and _recent(meta, "attempted_at", RETRY_HOURS):
        return "waiting"  # its source did not answer a moment ago
    return ""


def download_one(
    entry: Dict[str, Any], config: Dict[str, Any], s3: Any, bucket: str
) -> str:
    """Download, keep and route one record's exact match (see the module). Returns what happened:
    ``ingested`` | ``gated`` | ``approved`` | ``waiting`` | ``skipped`` | ``unavailable`` |
    ``none``. Raises Refused (and Unavailable from a source that did not answer)."""
    finding = exact_finding(entry)
    if finding is None:
        return "skipped"
    if _stale(entry, finding):
        entry.pop("download_status", None)
        (entry.get("source_metadata") or {}).pop("download", None)
    state = _waiting_state(entry)
    if state:
        return state
    if entry.get("download_status") == "gated":
        return "approved" if _ready(s3, bucket, entry) else "waiting"
    try:
        with tempfile.TemporaryDirectory(prefix="exactdl-") as tmp:
            return _download(entry, finding, config, s3, bucket, Path(tmp))
    except NotAvailable as e:
        entry["download_status"] = "skipped"
        entry.setdefault("source_metadata", {})["download"] = {
            "reason": str(e)[:120],
            "checked_at": int(time.time()),
            "finding_url": finding.get("url"),
        }
        observe(
            "exact_download",
            "none",
            status="ok",
            reason=_safe(e),
            source=finding["source"],
        )
        return "none"


def _download(entry, finding, config, s3, bucket, work: Path) -> str:
    name = slug(entry, finding)
    try:
        path, url, fmt, got = _fetched(finding, config, work)
    except _TooLarge as e:
        _gate(entry, finding, {"pages": e.pages}, None, name, "pdf")
        return "gated"
    check_format(path, fmt)
    size = measure(path, fmt)
    stored = store_original(s3, bucket, entry, finding, path, got, fmt, url)
    intake = f"{INTAKE_PREFIX}{name}.{fmt}"
    meta = {"url": url, "stored_key": stored, "intake_key": intake, "sha256": got["sha256"],
            "bytes": got["bytes"], "finding_url": finding.get("url"), **size,
            **{k: got[k] for k in ("scans", "manifest_sha256") if k in got}}  # fmt: skip
    if not small(size):
        _gate(entry, finding, size, meta, name, fmt)
        return "gated"
    submit(s3, bucket, stored, intake, str(entry.get("BibliographyID") or ""))
    _hold(entry, intake, meta)
    return "ingested"


def _hash(path: Path, url: str) -> Dict[str, Any]:
    return {
        "sha256": sha256_file(path),
        "bytes": path.stat().st_size,
        "resolved_url": url,
    }


def _fetched(finding, config, work: Path) -> Tuple[Path, str, str, Dict[str, Any]]:
    """(downloaded file, its URL, format, what the download learnt)."""
    if finding["source"] == "nara_catalog":
        path, url, scans = nara_pdf(finding, config, work)
        return path, url, "pdf", {**_hash(path, url), **scans}
    url, fmt = file_url(finding)
    if not url:
        raise NotAvailable("no downloadable file in the item")
    path = work / f"original.{fmt}"
    return path, url, fmt, fetch(url, finding["source"], path)


def _gate(entry, finding, size, meta, name: str, fmt: str) -> None:
    """Held for the operator: recorded, and an approval item on the URL review page."""
    from src.utils import find_queue

    meta = dict(
        meta
        or {
            "intake_key": f"{INTAKE_PREFIX}{name}.{fmt}",
            "finding_url": finding.get("url"),
            **size,
        }
    )
    origin = find_queue.entity_origin(
        "bibliography", entry, query=str(finding.get("url"))
    )
    approvable = origin is not None and bool(meta.get("stored_key"))
    if approvable:
        observe(
            "exact_download",
            "gated",
            status="ok",
            source=finding.get("source"),
            size=_size_text(size),
            note="waits for the operator (approve it on the URL review page)",
        )
    else:
        # no approval item exists (NARA scans over the limit, or no origin): say how to release it
        observe_warn_counted(
            "exact_download",
            "gated_no_approval",
            key=(
                finding.get("source"),
                "no_origin" if meta.get("stored_key") else "too_many",
            ),
            source=finding.get("source"),
            size=_size_text(size),
            bib=str(entry.get("BibliographyID") or "")[:26],
            note="held for the operator but NO approval item exists (too many NARA scans, or no "
            "record origin): copy the wanted file to source_metadata.download.intake_key "
            "(contentrepository/org-exact-downloads/) and the next run marks the record "
            "downloaded, or raise NARA_MAX_SCANS in exact_download.py",
        )
    entry["download_status"] = "gated"
    entry.setdefault("source_metadata", {})["download"] = {**meta, "ingested": False}
    if not approvable or origin is None:
        return  # nothing kept to approve (NARA scans over the limit): the record says why
    find_queue.enqueue_find(
        provider=PROVIDER,
        url=str(meta.get("url") or finding.get("url")),
        verdict=find_queue.RELEVANT,
        origin=origin,
        summary=f"{name}: exact match too large to ingest unasked ({_size_text(size)}); approve to ingest",
        params={
            # not named "...key": fetch_provenance redacts such params
            "kept_path": meta["stored_key"],
            "intake_path": meta["intake_key"],
            **size,
        },
    )


def _size_text(size: Dict[str, int]) -> str:
    if "pages" in size:
        return f"{size['pages']} pages"
    return f"{size.get('chars', 0):,} characters"


# ---------------- the step ----------------


def _needs_download(entry: Dict[str, Any]) -> bool:
    return entry.get("download_status") not in ("downloaded", "error", "gated")


def _attempt(
    entry: Dict[str, Any], config: Dict[str, Any], s3: Any, bucket: str
) -> str:
    """``download_one`` with an outage noted (the next run tries again, after ``RETRY_HOURS``), a
    refusal recorded, and any other error (S3 access, a bug) said and left to the next run: one
    record never stops the others."""
    from src.utils import service_outage
    from src.utils.observe import observe_error

    try:
        return download_one(entry, config, s3, bucket)
    except Unavailable as e:
        service_outage.failed(_service(entry), "download", str(e)[:80])
        entry.pop("download_status", None)  # not "skipped" any more: it is being tried
        entry.setdefault("source_metadata", {})["download"] = {
            "attempted_at": int(time.time()),
            "waiting": str(e)[:80],
            "finding_url": (exact_finding(entry) or {}).get("url"),
        }
        return "unavailable"
    except Refused as e:
        entry["download_status"] = "error"
        entry.setdefault("source_metadata", {})["download"] = {
            "error": _safe(e),
            "finding_url": (exact_finding(entry) or {}).get("url"),
        }
        return "refused"
    except Exception as e:  # noqa: BLE001 - this record only
        observe_error(
            "exact_download",
            "failed",
            bib=str(entry.get("BibliographyID") or "")[:26],
            err=type(e).__name__,
            note="this record's download failed unexpectedly and is tried again next run; if it "
            "repeats, check the task role's S3 access (PutObject/CopyObject on source/exact/ and "
            "contentrepository/org-exact-downloads/) and the log",
        )
        entry.setdefault("source_metadata", {})["download"] = {
            "attempted_at": int(time.time()),
            "waiting": type(e).__name__,
            "finding_url": (exact_finding(entry) or {}).get("url"),
        }
        return "failed"


_PERSISTED = ("ingested", "gated", "approved", "refused", "unavailable", "none")


def _tally(counts: Dict[str, int], outcome: str) -> None:
    counts[outcome] = counts.get(outcome, 0) + 1
    if outcome in ("ingested", "gated", "refused", "unavailable", "failed"):
        counts["started"] = counts.get("started", 0) + 1


def _say(counts: Dict[str, int]) -> None:
    from src.utils.observe import observe, observe_error

    shown = {k: v for k, v in counts.items() if k != "started"}
    observe(
        "exact_download",
        "summary",
        note=", ".join(f"{k}={v}" for k, v in sorted(shown.items())) or "nothing to do",
    )
    if counts.get("write_failed"):
        observe_error(
            "exact_download",
            "write_failed",
            count=counts["write_failed"],
            note="the bibliography record was not updated after its download (the schema guard "
            "refused it, see the update_refused alert, or the record was merged away): the file "
            "is kept under source/exact/ and the step downloads it again next run. Fix the "
            "schema violation the update_refused alert names",
        )
    if counts.get("refused"):
        observe_error(
            "exact_download",
            "refused",
            count=counts["refused"],
            note="exact matches whose file was not taken (too big, not what it claims, off the "
            "source's hosts): the record's source_metadata.download.error says why; ingest such a "
            "copy by hand if it is wanted",
        )


def run(bib_dir: Path, config: Dict[str, Any]) -> int:
    """The Phase 3 step: every exact match not downloaded yet (at most ``MAX_PER_RUN`` started a
    run). Returns how many records changed."""
    from src.utils.record_delta import persist_delta, snapshot
    from src.utils.entity_records import load_record

    s3, bucket = _bucket()
    if s3 is None:
        observe(
            "exact_download",
            "skipped",
            status="ok",
            reason="no_bucket",
        )
        return 0
    counts: Dict[str, int] = {}
    for f in sorted(Path(bib_dir).glob("*.json")):
        entry = load_record(f, "exact_download")
        if not isinstance(entry, dict) or exact_finding(entry) is None:
            continue
        if counts.get("started", 0) >= MAX_PER_RUN and _needs_download(entry):
            _tally(counts, "later")  # the next run
            continue
        before = snapshot(entry)
        outcome = _attempt(
            entry, config, s3, bucket
        )  # up to 20 downloads of up to 600 s
        # only this step's fields go onto the record as it is NOW (a whole-record write from the
        # snapshot would undo what another writer stored meanwhile); a refused write is no success
        if outcome in _PERSISTED and not persist_delta(
            f, before, entry, "exact_download"
        ):
            counts["started"] = counts.get("started", 0) + 1
            outcome = "write_failed"
        _tally(counts, outcome)
    _say(counts)
    return sum(counts.get(k, 0) for k in ("ingested", "approved"))


def _service(entry: Dict[str, Any]) -> str:
    source = (exact_finding(entry) or {}).get("source")
    return {
        "archive_org": "archive_org",
        "gutenberg": "gutendex",
        "nara_catalog": "nara",
    }.get(str(source), "archive_org")


_bucket = s3_and_bucket  # (client, bucket) or (None, ""): the one owner is aws_clients

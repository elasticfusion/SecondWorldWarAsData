"""Tests for the AV / malicious-document scanning gate.

Demand-launched, binary-only, fail-closed, quarantine-not-delete, freeze-submitter
hook. No real AV engine runs — the Scanner is mocked.
"""

import os
from unittest.mock import MagicMock, patch

os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from src.ingestion.av_scan import (
    ScanResult,
    Verdict,
    freeze_submitter,
    scan_and_gate,
)


def SR(key, verdict, **kw):
    """A scanner result that carries the ETag of the object it scanned (the fakes below say \"e1\")."""
    return ScanResult(key, verdict, etag=kw.pop("etag", '"e1"'), **kw)


def _s3(bodies=None, **head):
    """A MagicMock S3 whose objects have the ETag the scanner results carry, and whose text keys
    read back ``bodies[key]`` (default: plain text)."""
    import io

    s3 = MagicMock()
    s3.head_object.return_value = {
        "ContentLength": 1,
        "ETag": '"e1"',
        "Metadata": {},
        **head,
    }
    s3.get_object.side_effect = lambda Bucket, Key: {
        "Body": io.BytesIO((bodies or {}).get(Key, b"plain text\n"))
    }
    return s3


# --- the gate selects with needs_scan (deny by default), reading a text-suffix key's bytes ---

import pytest

from src.ingestion.av_scan import _gate_needs_scan


@pytest.mark.parametrize(
    "ext",
    [
        # documents
        ".pdf",
        ".epub",
        ".docx",
        ".doc",
        ".xlsx",
        ".xlsm",
        ".xls",
        ".pptx",
        ".ppt",
        ".rtf",
        # images (JPG + the rest)
        ".jpg",
        ".jpeg",
        ".png",
        ".tif",
        ".tiff",
        ".bmp",
        ".gif",
        ".webp",
        # video / audio
        ".mp4",
        ".mkv",
        ".mov",
        ".avi",
        ".webm",
        ".m4v",
        ".mp3",
        ".wav",
        ".m4a",
        # archive
        ".zip",
        # M6: the types the old allow-list let through unscanned
        ".svg",
        ".heic",
        ".jp2",
        ".odt",
        ".docm",
        ".pptm",
        ".7z",
        ".rar",
        ".gz",
        ".tar",
        ".exe",
        ".jar",
        ".ogg",
        ".flac",
        ".wmv",
        ".mpg",
        "",  # no suffix at all
    ],
)
def test_every_binary_type_is_scanned(ext):
    """Deny by default: every non-text suffix (and none) is scanned."""
    assert _gate_needs_scan(_s3(), "b", f"c/file{ext}") is True


@pytest.mark.parametrize("ext", [".txt", ".md", ".html", ".htm"])
def test_real_text_is_never_scanned(ext):
    """Inert text is never scanned (no practical virus risk in this pipeline)."""
    assert _gate_needs_scan(_s3(), "b", f"c/file{ext}") is False


@pytest.mark.parametrize(
    "body",
    [
        b"%PDF-1.7\n%\xe2\xe3",
        b"PK\x03\x04rest",
        b"MZ\x90\x00",
        b"\x89PNG\r\n",
        b"\x00\x01bin",
    ],
)
def test_a_binary_renamed_to_text_is_scanned(body):
    """M6: a PDF/zip/exe named .txt/.md/.html reaches the scanner, not a parser."""
    for name in ("c/renamed.txt", "c/renamed.md", "c/renamed.html"):
        assert _gate_needs_scan(_s3({name: body}), "b", name) is True


def test_an_unreadable_or_huge_text_key_is_scanned():
    s3 = _s3()
    s3.get_object.side_effect = RuntimeError("denied")
    assert (
        _gate_needs_scan(s3, "b", "c/notes.txt") is True
    )  # cannot read: not known text
    big = _s3(ContentLength=17 * 1024 * 1024)
    assert _gate_needs_scan(big, "b", "c/notes.txt") is True  # too big to sniff
    big.get_object.assert_not_called()


def test_a_renamed_binary_goes_through_the_whole_gate():
    scanner = MagicMock()
    scanner.scan.return_value = [SR("c/evil.txt", Verdict.INFECTED, signature="Exe")]
    s3 = _s3({"c/evil.txt": b"MZ\x90\x00\x03"})
    with patch("boto3.client", return_value=MagicMock()):
        out = scan_and_gate(s3, "buck", ["c/evil.txt", "c/ok.md"], scanner)
    assert scanner.scan.call_args.args[1] == ["c/evil.txt"]
    assert out.quarantined_keys == ["c/evil.txt"]
    assert out.clean_keys == ["c/ok.md"]


def test_a_suffixless_upload_is_scanned_and_cleared_by_the_gate():
    scanner = MagicMock()
    scanner.scan.return_value = [SR("c/README", Verdict.CLEAN)]
    out = scan_and_gate(_s3(), "buck", ["c/README"], scanner)
    assert scanner.scan.call_args.args[1] == ["c/README"]
    assert out.clean_keys == ["c/README"]


def test_infected_image_quarantined():
    """A malicious image (JPG) hits torch/Chandra — must be caught + quarantined."""
    scanner = MagicMock()
    scanner.scan.return_value = [
        SR("c/evil.jpg", Verdict.INFECTED, signature="Exploit.JPEG")
    ]
    s3 = _s3()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e1"', "Metadata": {}}
    with patch("boto3.client", return_value=MagicMock()):
        out = scan_and_gate(s3, "buck", ["c/evil.jpg"], scanner)
    assert out.quarantined_keys == ["c/evil.jpg"]
    assert s3.copy_object.call_args.kwargs["Key"] == "quarantine/c/evil.jpg"


def test_text_only_batch_launches_no_scan():
    """Text-only -> scanner never called, nothing scanned, all keys clear."""
    scanner = MagicMock()
    s3 = _s3()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e1"', "Metadata": {}}
    out = scan_and_gate(
        s3, "buck", ["contentrepository/a/notes.md", "x/y.txt"], scanner
    )
    assert out.scanned is False
    scanner.scan.assert_not_called()
    assert out.all_clear is True
    assert set(out.clean_keys) == {"contentrepository/a/notes.md", "x/y.txt"}


# --- clean path ---


def test_clean_binary_proceeds():
    scanner = MagicMock()
    scanner.scan.return_value = [SR("c/book.pdf", Verdict.CLEAN)]
    s3 = _s3()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e1"', "Metadata": {}}
    out = scan_and_gate(s3, "buck", ["c/book.pdf", "c/notes.md"], scanner)
    assert out.scanned is True
    assert out.all_clear is True
    assert "c/book.pdf" in out.clean_keys
    assert "c/notes.md" in out.clean_keys  # non-binary always clear
    s3.copy_object.assert_not_called()  # nothing quarantined


# --- infected path: quarantine + freeze ---


def test_infected_quarantined_and_freeze_hook_fires():
    scanner = MagicMock()
    scanner.scan.return_value = [
        SR("c/evil.pdf", Verdict.INFECTED, signature="Eicar-Test")
    ]
    s3 = _s3()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e1"', "Metadata": {}}
    # submitter identity present -> freeze marker written
    s3.head_object.return_value = {
        "ContentLength": 1,
        "ETag": '"e1"',
        "Metadata": {"api-key-id": "key-123"},
    }
    with patch("boto3.client", return_value=MagicMock()):
        out = scan_and_gate(s3, "buck", ["c/evil.pdf"], scanner)
    assert "c/evil.pdf" in out.quarantined_keys
    assert out.all_clear is False
    # moved to quarantine/ (copy + delete), not deleted outright
    s3.copy_object.assert_called_once()
    assert s3.copy_object.call_args.kwargs["Key"] == "quarantine/c/evil.pdf"
    s3.delete_object.assert_called_once()
    # freeze marker written for the identity
    put_keys = [c.kwargs.get("Key") for c in s3.put_object.call_args_list]
    assert any(k == "quarantine/frozen/key-123.json" for k in put_keys)
    # reject-to-review marker written under av-infected
    assert any("needs-review/av-infected/" in str(k) for k in put_keys)


def test_freeze_noop_without_identity():
    """S3-event upload (no principal) -> freeze hook records nothing, never raises."""
    s3 = _s3()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e1"', "Metadata": {}}
    freeze_submitter(s3, "buck", "", key="c/evil.pdf", signature="X")
    s3.put_object.assert_not_called()


# --- fail-closed ---


def test_scanner_error_fails_closed():
    scanner = MagicMock()
    scanner.scan.return_value = [SR("c/x.pdf", Verdict.ERROR, detail="engine down")]
    s3 = _s3()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e1"', "Metadata": {}}
    out = scan_and_gate(s3, "buck", ["c/x.pdf"], scanner)
    assert "c/x.pdf" in out.unscanned_keys  # unscannable, never "infected"
    assert out.quarantined_keys == []
    assert out.all_clear is False
    s3.copy_object.assert_called_once()  # moved to quarantine


def test_scanner_raises_fails_closed():
    scanner = MagicMock()
    scanner.scan.side_effect = RuntimeError("boom")
    s3 = _s3()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e1"', "Metadata": {}}
    out = scan_and_gate(s3, "buck", ["c/x.pdf"], scanner)
    assert "c/x.pdf" in out.unscanned_keys
    assert out.all_clear is False


def test_unreported_binary_fails_closed():
    """Scanner silently omits a key -> treated as ERROR -> quarantined."""
    scanner = MagicMock()
    scanner.scan.return_value = [SR("c/a.pdf", Verdict.CLEAN)]
    s3 = _s3()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e1"', "Metadata": {}}
    out = scan_and_gate(s3, "buck", ["c/a.pdf", "c/b.pdf"], scanner)
    assert "c/a.pdf" in out.clean_keys
    assert "c/b.pdf" in out.unscanned_keys


def test_mixed_batch_partitions_correctly():
    scanner = MagicMock()
    scanner.scan.return_value = [
        SR("c/good.pdf", Verdict.CLEAN),
        SR("c/bad.docx", Verdict.INFECTED, signature="Trojan"),
    ]
    s3 = _s3()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e1"', "Metadata": {}}
    s3.head_object.return_value = {"Metadata": {}, "ETag": '"e1"', "ContentLength": 1}
    with patch("boto3.client", return_value=MagicMock()):
        out = scan_and_gate(
            s3, "buck", ["c/good.pdf", "c/bad.docx", "c/notes.md"], scanner
        )
    assert "c/good.pdf" in out.clean_keys
    assert "c/notes.md" in out.clean_keys
    assert out.quarantined_keys == ["c/bad.docx"]


def test_gate_result_upload_identity_captured_before_delete():
    """M1 (upload path): scan_and_gate must read submitter identity BEFORE _quarantine
    copy-deletes the key, else the freeze marker is written for a blinded '' identity.
    """

    class KeyAwareS3:
        def __init__(self, key):
            self.objs = {key: b"x"}
            self.meta = {key: {"api-key-id": "key-ABC"}}
            self.put_keys = []

        def copy_object(self, Bucket, CopySource, Key, **extra):
            self.objs[Key] = self.objs[CopySource["Key"]]

        def delete_object(self, Bucket, Key, **extra):
            self.objs.pop(Key, None)
            self.meta.pop(Key, None)

        def head_object(self, Bucket, Key, **kw):
            if Key not in self.objs:
                return {"Metadata": {}}  # deleted -> blinded (the bug)
            return {
                "Metadata": self.meta.get(Key, {}),
                "ContentLength": len(self.objs[Key]),
                "ETag": '"e1"',
            }

        def put_object(self, Bucket, Key, Body=b""):
            self.put_keys.append(Key)

    scanner = MagicMock()
    scanner.scan.return_value = [
        SR("c/evil.pdf", Verdict.INFECTED, signature="Eicar-Test")
    ]
    s3 = KeyAwareS3("c/evil.pdf")
    with patch("boto3.client", return_value=MagicMock()):
        scan_and_gate(s3, "buck", ["c/evil.pdf"], scanner)
    assert (
        "quarantine/frozen/key-ABC.json" in s3.put_keys
    ), "freeze marker written for blinded identity -> identity read AFTER delete"

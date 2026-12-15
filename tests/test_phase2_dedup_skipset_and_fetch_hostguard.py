"""PR6: incremental dedup must not count aux files as 'new' (silent zero-comparison bug);
recorded_fetch must reject an unsafe endpoint host (SSRF defense-in-depth)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from src.dedup.incremental import get_new_files, should_compare


def test_aux_files_not_counted_as_new_records(tmp_path: Path):
    """Aux files (review_queue/coords/report) rewritten after `since` must NOT enter new_files —
    otherwise new_files is non-empty but holds 0 real records and should_compare silently returns
    False for every real pair (zero comparisons). A real record IS counted."""
    d = tmp_path / "people"
    d.mkdir()
    since = time.time() - 100
    # aux files 'modified now' (after since) — must be ignored
    for aux in [
        "review_queue.json",
        "coords.json",
        "duplicate_report.json",
        "surname_frequency_suggestions.json",
        "index.json",
        "not_related.json",
    ]:
        (d / aux).write_text("[]", encoding="utf-8")
    # one real record, also 'new'
    (d / "John_Smith_01HTEST.json").write_text(
        json.dumps({"PersonID": "01HTEST"}), "utf-8"
    )

    new = get_new_files(d, since)
    assert new == {"John_Smith_01HTEST.json"}, f"aux files leaked into new_files: {new}"
    # And with NO real record changed, new_files is empty -> full-mode compare (not silent-zero).
    # (Simulate: only aux changed -> empty set -> should_compare True.)
    assert should_compare("a.json", "b.json", set()) is True


def test_recorded_fetch_rejects_unsafe_host(monkeypatch):
    """recorded_fetch must refuse an endpoint resolving to a private/metadata host (SSRF DiD)."""
    from src.utils import fetch_provenance as fp

    # Stub the provenance persist so the test doesn't touch DynamoDB/disk.
    monkeypatch.setattr(fp, "record_fetch_event", lambda *a, **k: "evt")
    with pytest.raises(ValueError, match="unsafe endpoint host"):
        fp.recorded_fetch(
            "test", "http://169.254.169.254/latest/meta-data/", kind="test"
        )


def test_our_own_service_on_a_private_address_passes_only_when_internal(monkeypatch):
    """D22: OpenSERP is a sidecar at localhost:7001 (the SQS worker) or the OpenSERP task's
    private IP (Phase 3): the ordinary SSRF gate refused both, so every search failed.
    """
    from unittest import mock

    from src.utils import fetch_provenance as fp

    session = mock.Mock()
    session.request.return_value = mock.Mock(status_code=200)
    for url in (
        "http://localhost:7001/mega/search",
        "http://10.0.1.5:7001/mega/search",
    ):
        with pytest.raises(ValueError, match="unsafe endpoint host"):
            fp.recorded_fetch("openserp", url, kind=fp.TEXTUAL, session=session)
        assert fp.recorded_fetch(
            "openserp", url, kind=fp.TEXTUAL, session=session, internal=True
        )
    for url in (
        "http://169.254.169.254/latest/meta-data",
        "http://[fe80::1]/x",
        "file:///etc/passwd",
        "http://0x7f000001/x",
        "http://[fd00:ec2::254]/latest",  # the IPv6 metadata address
        "http://[::ffff:169.254.169.254]/latest",  # IPv4-mapped metadata
        "http://0.0.0.0:7001/x",
        "http://[::]:7001/x",
    ):
        with pytest.raises(ValueError, match="unsafe endpoint host"):
            fp.recorded_fetch(
                "openserp", url, kind=fp.TEXTUAL, session=session, internal=True
            )


def test_an_internal_fetch_never_follows_a_redirect():
    from unittest import mock

    from src.utils import fetch_provenance as fp

    session = mock.Mock()
    session.request.return_value = mock.Mock(status_code=200)
    fp.recorded_fetch(
        "openserp",
        "http://localhost:7001/mega/search",
        kind=fp.TEXTUAL,
        session=session,
        internal=True,
    )
    assert session.request.call_args.kwargs["allow_redirects"] is False

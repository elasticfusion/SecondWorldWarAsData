"""AV drain no-verdict guard against the REAL scan_staged_binaries (group O2).

A ClamAV outage (scanner returns ERROR) must: keep the keys in unscanned/ (never promoted), count
them as unscanned (not quarantined), stop after the first chunk (one Fargate task, not one per
chunk), and alert once with av.drain_no_verdict."""

from unittest.mock import MagicMock

from src.ingestion import av_scan
from src.ingestion.av_scan import ScanResult, Verdict

KEYS = [f"unscanned/output/images/files/{i}.jpg" for i in range(10)]


class _ErrScanner:
    def __init__(self):
        self.calls = []

    def scan(self, bucket, keys):
        self.calls.append(list(keys))
        return [ScanResult(k, Verdict.ERROR, detail="clamav down") for k in keys]


def _world(monkeypatch):
    monkeypatch.setattr(av_scan, "_acquire_drain_lock", lambda c, b: object())
    monkeypatch.setattr(av_scan, "_release_drain_lock", lambda c, b, lock: None)
    monkeypatch.setattr(av_scan, "_list_unscanned", lambda c, b: {k: "" for k in KEYS})
    alerts = []
    import src.utils.observe as observe

    monkeypatch.setattr(observe, "observe_error", lambda *a, **k: alerts.append((a, k)))
    return alerts


def test_outage_stops_after_one_chunk_and_alerts_once(monkeypatch):
    alerts = _world(monkeypatch)
    s3 = MagicMock()
    scanner = _ErrScanner()
    out = av_scan.drain_unscanned(s3, "b", scanner, chunk_size=3)
    assert len(scanner.calls) == 1  # no task launched for the later chunks
    assert out.quarantined_keys == [] and out.clean_keys == []
    assert sorted(out.unscanned_keys) == sorted(scanner.calls[0])
    assert out.all_clear is False and out.more is False
    assert [a[0][:2] for a in alerts] == [("av", "drain_no_verdict")]
    assert "unscanned/" in alerts[0][1]["note"]
    s3.copy_object.assert_not_called()  # never promoted
    s3.delete_object.assert_not_called()


def test_partial_verdicts_keep_draining(monkeypatch):
    alerts = _world(monkeypatch)
    monkeypatch.setattr(av_scan, "_rotated", lambda keys: keys)  # 0.jpg in chunk 1

    class Mixed:
        def scan(self, bucket, keys):
            return [
                ScanResult(
                    k,
                    Verdict.ERROR if k.endswith("0.jpg") else Verdict.CLEAN,
                    etag='"e"',
                )
                for k in keys
            ]

    s3 = MagicMock()
    s3.head_object.return_value = {"ContentLength": 1, "ETag": '"e"'}
    out = av_scan.drain_unscanned(s3, "b", Mixed(), chunk_size=3)
    assert alerts == []
    assert any(k.endswith("0.jpg") for k in out.unscanned_keys)

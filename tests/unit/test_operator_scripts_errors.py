"""Operator-script error paths print an actionable message and exit non-zero; the shared
validator runner counts, reports and fails safe."""

# pylint: disable=missing-function-docstring

from __future__ import annotations

from pathlib import Path

from scripts import _validate_common as vc
from scripts import approve_batch_rounds, pin_ghcnd, repoint_manifest


def test_approve_bad_scope_exits_2_with_hint(capsys) -> None:
    rc = approve_batch_rounds.main(
        ["--phase", "phase3", "--scope", "bad/scope", "--extra", "1"]
    )
    err = capsys.readouterr().err
    assert rc == 2 and "NOT recorded" in err and "re-run" in err


def test_approve_store_failure_exits_1(monkeypatch, capsys) -> None:
    def boom(*_a, **_k):
        raise OSError("no creds")

    monkeypatch.setattr(approve_batch_rounds.round_approval, "approve", boom)
    rc = approve_batch_rounds.main(
        ["--phase", "phase2", "--scope", "book", "--extra", "1"]
    )
    assert rc == 1 and "AWS credentials" in capsys.readouterr().err


def test_repoint_rejects_path_like_names(capsys) -> None:
    rc = repoint_manifest.main(["people", "../x.json", "new.json"])
    assert rc == 2 and "Nothing changed" in capsys.readouterr().err


def test_repoint_accepts_names_with_spaces(monkeypatch) -> None:
    calls = []

    class FakeManifest:
        def __init__(self, dynamo_table=None):
            pass

        def repoint(self, entity, mapping):
            calls.append((entity, mapping))
            return 1

    monkeypatch.setattr(repoint_manifest, "get_dynamo_table", lambda: object())
    monkeypatch.setattr(repoint_manifest, "BookManifest", FakeManifest)
    rc = repoint_manifest.main(["people", "Smith John_01A.json", "Smith J_01B.json"])
    assert rc == 0 and calls == [
        ("people", {"Smith John_01A.json": "Smith J_01B.json"})
    ]
    assert not repoint_manifest.is_entity_file_name("a/b.json")
    assert not repoint_manifest.is_entity_file_name("a b")


def test_repoint_store_failure_exits_1(monkeypatch, capsys) -> None:
    def boom():
        raise RuntimeError("table gone")

    monkeypatch.setattr(repoint_manifest, "get_dynamo_table", boom)
    rc = repoint_manifest.main(["people", "old.json", "new.json"])
    assert rc == 1 and "Re-running is safe" in capsys.readouterr().err


def test_pin_ghcnd_requires_bucket(monkeypatch, caplog) -> None:
    monkeypatch.delenv("S3_BUCKET", raising=False)
    assert pin_ghcnd.main([]) == 2
    assert "S3_BUCKET" in caplog.text


def test_pin_ghcnd_unexpected_error_exits_1(monkeypatch, caplog) -> None:
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setattr(
        pin_ghcnd, "parse_years", lambda _y: (_ for _ in ()).throw(ValueError("x"))
    )
    assert pin_ghcnd.main([]) == 1
    assert "nothing was activated" in caplog.text


def test_run_checks_missing_root(tmp_path: Path, capsys) -> None:
    assert vc.run_checks("phase3", str(tmp_path / "nope"), []) == 1
    assert "--output-root" in capsys.readouterr().out


def test_run_checks_crash_is_hard_failure_and_others_still_run(
    tmp_path: Path, capsys
) -> None:
    ran: list[str] = []

    def crash(_root, _rep):
        raise KeyError("k")

    def warn(_root, rep):
        ran.append("warn")
        rep.warn("B1", "w")

    assert vc.run_checks("phase2", str(tmp_path), [("A1", crash), ("B1", warn)]) == 1
    out = capsys.readouterr().out
    assert ran == ["warn"] and "check crashed: KeyError" in out
    assert "schema_files_checked=0 failures=1 warnings=1" in out
    assert "PHASE2 VALIDATION FAIL" in out


def test_run_checks_pass(tmp_path: Path, capsys) -> None:
    assert vc.run_checks("phase3", str(tmp_path), []) == 0
    assert "=== PHASE3 VALIDATION PASS ===" in capsys.readouterr().out

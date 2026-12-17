"""Test the dead-module reachability gate (scripts/check_unreachable_modules.py) — the durable guard
for the P1.1 never-imported-module class that vulture can't catch."""

import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "check_unreachable_modules",
    Path(__file__).resolve().parent.parent / "scripts" / "check_unreachable_modules.py",
)
chk = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(chk)


def test_current_tree_is_clean():
    # main must be clean (s3_lazy deleted; types allowlisted; entity_store/openserp_client cleared
    # by string-ref scan). If this fails, a NEW unreachable module was introduced.
    assert chk.main() == 0


def test_entry_point_detection():
    # __init__/__main__ and CloudFormation-deployed handlers are entry points (never flagged).
    assert chk._is_entry_point(Path("src/utils/__init__.py"), "src.utils.__init__")
    assert chk._is_entry_point(
        Path("lambda_handlers/trigger_handler.py"), "lambda_handlers.trigger_handler"
    )
    assert not chk._is_entry_point(Path("src/utils/geo.py"), "src.utils.geo")


def test_string_dotted_refs_counted(tmp_path, monkeypatch):
    # The import scan must register dotted PREFIXES of string literals (patch("a.b.c")) so a
    # test-only-patched module counts as reachable.
    f = tmp_path / "t.py"
    f.write_text('patch("src.utils.only_patched.fn")\nimport src.utils.geo\n')
    monkeypatch.setattr(chk, "_all_py_everywhere", lambda: [f])
    imported = chk._imported_module_keys()
    assert "src.utils.only_patched" in imported  # referenced via a patch("...") string
    assert "src.utils.geo" in imported  # normal import


def test_cfn_handler_modules_parses_handler_lines(tmp_path, monkeypatch):
    (tmp_path / "cloudformation").mkdir()
    (tmp_path / "cloudformation" / "a.yaml").write_text(
        "Resources:\n"
        "  F:\n"
        "    Properties:\n"
        "      Handler: lambda_handlers.live_one.handler\n"
        "      Handler: 'lambda_handlers.quoted.lambda_handler'\n"
        "      # Handler: lambda_handlers.commented.handler\n"
        "      Role: !GetAtt R.Arn\n"
    )
    monkeypatch.setattr(chk, "REPO", tmp_path)
    assert chk._cfn_handler_modules() == {
        "lambda_handlers.live_one",
        "lambda_handlers.quoted",
    }


def test_real_cfn_handlers_are_found():
    assert "lambda_handlers.trigger_handler" in chk._cfn_handler_modules()


def test_handler_without_a_cfn_handler_is_not_an_entry_point():
    # the old whole-prefix allow hid phase1_handler/phase2_handler/dedup_gate_handler, which no
    # template deployed
    p = Path("lambda_handlers/dead_handler.py")
    assert not chk._is_entry_point(p, "lambda_handlers.dead_handler", set())
    assert chk._is_entry_point(
        p, "lambda_handlers.dead_handler", {"lambda_handlers.dead_handler"}
    )


def test_dead_handler_is_reported_by_main(tmp_path, monkeypatch, capsys):
    (tmp_path / "cloudformation").mkdir()
    (tmp_path / "cloudformation" / "a.yaml").write_text(
        "      Handler: lambda_handlers.live.handler\n"
    )
    lh = tmp_path / "lambda_handlers"
    lh.mkdir()
    (lh / "live.py").write_text("def handler(e, c): ...\n")
    (lh / "dead.py").write_text("def handler(e, c): ...\n")
    monkeypatch.setattr(chk, "REPO", tmp_path)
    assert chk.main() == 1
    err = capsys.readouterr().err
    assert "lambda_handlers/dead.py" in err
    assert "lambda_handlers/live.py" not in err


def test_archive_dir_does_not_make_a_module_reachable(tmp_path, monkeypatch):
    (tmp_path / "archive" / "tests").mkdir(parents=True)
    (tmp_path / "archive" / "tests" / "test_x.py").write_text("import src.utils.geo\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    monkeypatch.setattr(chk, "REPO", tmp_path)
    assert tmp_path / "archive" / "tests" / "test_x.py" not in chk._all_py_everywhere()
    assert tmp_path / "src" / "a.py" in chk._all_py_everywhere()

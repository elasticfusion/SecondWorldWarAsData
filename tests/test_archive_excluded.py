"""archive/ holds retired code (see archive/README.md): it must stay out of every import, test run,
lint scope and shipped artifact. These guards fail if a live file starts depending on it.
"""

import ast
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_LIVE_DIRS = ("src", "lambda_handlers", "ecs_modules", "scripts", "tests")
_SKIP_PARTS = {".venv", "__pycache__", "archive"}


def _live_py_files():
    files = [p for p in ROOT.glob("*.py")]
    for d in _LIVE_DIRS:
        files += [
            p
            for p in (ROOT / d).rglob("*.py")
            if not (set(p.relative_to(ROOT).parts) & _SKIP_PARTS)
        ]
    return files


def test_archive_readme_exists_and_says_how_to_restore():
    text = (ROOT / "archive" / "README.md").read_text(encoding="utf-8")
    assert "git mv" in text and "imported" in text


def test_no_live_file_imports_from_archive():
    offenders = []
    for path in _live_py_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            if any(n == "archive" or n.startswith("archive.") for n in names):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == []


def test_archive_has_no_package_markers_and_mirrors_original_paths():
    # no __init__.py anywhere except the archived src/migrations package itself: archived code must
    # not become an importable top-level package
    inits = {
        p.relative_to(ROOT / "archive").as_posix()
        for p in (ROOT / "archive").rglob("__init__.py")
    }
    assert inits == {"src/migrations/__init__.py"}
    for rel in ("src", "tests", "prompts", "lambda_handlers"):
        assert (ROOT / "archive" / rel).is_dir(), rel


def test_pyproject_keeps_archive_out_of_pytest_black_coverage_vulture_pyright():
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "archive" in cfg["tool"]["pytest"]["ini_options"]["norecursedirs"]
    assert "archive/*" in cfg["tool"]["coverage"]["run"]["omit"]
    assert "archive" in cfg["tool"]["black"]["extend-exclude"]
    # no [tool.ruff] table on purpose: adding one makes ruff read requires-python (3.12) and turns
    # on rules (e.g. B905) across live code; ruff is scoped to src/ and lambda_handlers/ instead
    assert "ruff" not in cfg["tool"]
    for path in (
        ROOT / "scripts" / "gate.sh",
        ROOT / ".github" / "workflows" / "lint.yml",
    ):
        for line in path.read_text().splitlines():
            if "ruff check" in line:
                assert "archive" not in line and "src/ lambda_handlers/" in line, line
    assert "archive" in cfg["tool"]["vulture"]["exclude"]
    assert "archive" in cfg["tool"]["basedpyright"]["exclude"]


def test_archive_is_in_dockerignore_and_not_copied_by_the_dockerfile():
    assert "archive" in (ROOT / ".dockerignore").read_text().splitlines()
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        if line.startswith("COPY "):
            assert "archive" not in line, line


def test_lint_scopes_do_not_name_archive():
    for rel in ("scripts/gate.sh", ".github/workflows/lint.yml"):
        for line in (ROOT / rel).read_text().splitlines():
            if line.lstrip().startswith("#"):
                continue
            assert "archive/" not in line or "scripts/archive" in line, (rel, line)


def test_scripts_archive_is_kept_out_of_images_and_lambda_zips():
    # scripts/ is copied wholesale into the image and the CI Lambda zip: scripts/archive must not ship
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "scripts/archive" in [line.strip() for line in ignore]
    deploy = (ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    assert "rm -rf lambda_package/scripts/archive" in deploy
    update = (ROOT / "scripts" / "update_lambdas.sh").read_text(encoding="utf-8")
    assert "rm -rf lambda_package/scripts/archive" in update

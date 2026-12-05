"""tools/observ_codemod.py: convert sample snippets, leave the residue, stay idempotent."""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import black
import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "observ_codemod", REPO / "tools" / "observ_codemod.py"
)
cm = importlib.util.module_from_spec(_spec)
sys.modules["observ_codemod"] = cm
_spec.loader.exec_module(cm)

HEAD = "import logging\n\nlogger = logging.getLogger(__name__)\n\n\n"


def convert(body: str, consumers=None, head: str = HEAD):
    src = head + "def f(a, b):\n" + "".join(f"    {ln}\n" for ln in body.splitlines())
    out, sites = cm.process_text("x.py", src, consumers or {}, set())
    ast.parse(out)
    return out, sites


def test_info_becomes_status_ok_with_fields():
    out, sites = convert('logger.info("OBSERV scan.done n=%d name=%s", a, b)')
    assert sites[0].converted
    assert (
        'observe(\n        "scan",\n        "done",\n        status="ok",\n        n=a,\n        name=b,\n    )'
        in out
    )
    assert "from src.utils.observe import observe" in out


def test_warning_status_and_note_and_float_spec():
    out, _ = convert(
        'logger.warning("OBSERV x.slow ratio=%.1f mode=dry - check the queue", a)'
    )
    assert 'status="warn"' in out
    assert "ratio=round(a, 1)" in out
    assert 'mode="dry"' in out
    assert 'note="check the queue"' in out


def test_explicit_status_literal_and_status_argument():
    out, _ = convert('logger.info("OBSERV x.y status=error n=%d", a)')
    assert 'status="error"' in out
    out, _ = convert('logger.info("OBSERV x.y status=%s n=%d", a, b)')
    assert "status=a," in out and "n=b," in out


def test_dotted_event_keeps_the_rendered_token():
    out, _ = convert('logger.warning("OBSERV fetch.batch_submit.anomaly n=%d", a)')
    assert '"fetch",\n        "batch_submit.anomaly"' in out


def test_renames_are_reported_and_applied():
    out, sites = convert(
        'logger.info("OBSERV x.y event=%s note=%s from=%s status=%s", a, b, a, b)'
    )
    assert "event_=a" in out and "note_=b" in out and "from_=a" in out
    assert sorted(sites[0].renames) == ["event->event_", "from->from_", "note->note_"]


@pytest.mark.parametrize(
    "line,reason",
    [
        ('logger.debug("OBSERV x.y n=%d", a)', "debug"),
        ('logger.error("OBSERV x.y n=%d", a)', "level error"),
        ('logger.info(f"OBSERV x.y n={a}")', "f-string"),
        ('logger.info("OBSERV x.y n=%r", a)', "unsupported format"),
        ('logger.info("OBSERV x.y free text n=%d", a)', "free text"),
        ('logger.info("OBSERV x.y n=%d", a, exc_info=True)', "exc_info"),
        ('logger.info("OBSERV x.y n=%d - %s", a, b)', "note has a %"),
        ('logger.info("OBSERV x.y n=%d n=%d", a, b)', "repeated key"),
        ('logger.info("OBSERV x.y n=%d")', "format specs"),
        ('logger.info("OBSERV x.y n=%d", *a)', "*args"),
    ],
)
def test_residue_is_left_untouched_and_reported(line, reason):
    out, sites = convert(line)
    assert not sites[0].converted
    assert reason in sites[0].reason
    assert line in out
    assert "src.utils.observe" not in out


def test_idempotent():
    out, _ = convert('logger.info("OBSERV scan.done n=%d", a)')
    again, sites = cm.process_text("x.py", out, {}, set())
    assert again == out and sites == []


def test_output_is_black_stable():
    out, _ = convert(
        'logger.warning("OBSERV scan.done n=%d - " "a long note that has to wrap over '
        'more than one line because it is longer than the width of the line", a)'
    )
    assert black.format_str(out, mode=black.Mode()) == out


def test_extends_an_existing_import():
    head = "import logging\nfrom src.utils.observe import observe_error\n\nlogger = logging.getLogger(__name__)\n\n\n"
    out, _ = convert('logger.info("OBSERV scan.done n=%d", a)', head=head)
    assert "from src.utils.observe import observe, observe_error\n" in out
    assert out.count("src.utils.observe") == 1


def test_extends_a_parenthesised_import():
    head = (
        "import logging\nfrom src.utils.observe import (\n    observe_error,\n)\n\n"
        "logger = logging.getLogger(__name__)\n\n\n"
    )
    out, _ = convert('logger.info("OBSERV scan.done n=%d", a)', head=head)
    assert "    observe,\n)" in out
    ast.parse(out)


def test_import_after_a_path_bootstrap_gets_noqa():
    head = "import sys\n\nsys.path.insert(0, '.')\n\nimport logging  # noqa: E402\n\nlogger = logging.getLogger('x')\n\n\n"
    out, _ = convert('logger.info("OBSERV scan.done n=%d", a)', head=head)
    assert "from src.utils.observe import observe  # noqa: E402" in out


def test_consumer_text_after_the_event_blocks_the_site():
    consumers = {("pipeline", "version"): ["sha="]}
    out, sites = convert('logger.info("OBSERV pipeline.version sha=%s", a)', consumers)
    assert not sites[0].converted and sites[0].reason.startswith("consumer")
    # a prefix-only consumer (a metric filter on the event token) is safe
    out, sites = convert(
        'logger.info("OBSERV batch.submission_error n=%d", a)',
        {("batch", "submission_error"): [""]},
    )
    assert sites[0].converted


def test_a_clashing_observe_name_blocks_the_file():
    head = "import logging\n\nlogger = logging.getLogger(__name__)\n\n\ndef observe():\n    pass\n\n\n"
    out, sites = convert('logger.info("OBSERV scan.done n=%d", a)', head=head)
    assert not sites[0].converted and "bound to something else" in sites[0].reason


def test_real_consumers_are_found():
    consumers = cm.load_consumers()
    assert ("batch", "submission_error") in consumers


def test_cli_dry_run_writes_nothing(tmp_path, capsys):
    f = tmp_path / "m.py"
    src = HEAD + 'def f(a):\n    logger.info("OBSERV scan.done n=%d", a)\n'
    f.write_text(src)
    assert cm.main(["--dry-run", str(f)]) == 0
    assert f.read_text() == src
    assert "convertible=1" in capsys.readouterr().out
    assert cm.main([str(f)]) == 0
    assert "observe(" in f.read_text()

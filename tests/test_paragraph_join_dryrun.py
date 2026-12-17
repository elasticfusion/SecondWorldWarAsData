"""scripts/paragraph_join_dryrun.py: never writes over its source, skips a bad file and says so."""

import importlib.util
import json
from pathlib import Path

_SCRIPT = (
    Path(__file__).resolve().parent.parent / "scripts" / "paragraph_join_dryrun.py"
)
_spec = importlib.util.spec_from_file_location("paragraph_join_dryrun", _SCRIPT)
assert _spec is not None and _spec.loader is not None
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)

GOOD = {
    "book": "B",
    "chapter_number": 1,
    "paragraphs": [
        {
            "absolute_number": 1,
            "text": "The division moved north along the road toward the high ground and then the",
            "page_number": 1,
        },
        {
            "absolute_number": 2,
            "text": "corps commander ordered the attack to be delayed.",
            "page_number": 2,
        },
    ],
}


def test_refuses_when_out_dir_is_src_dir(tmp_path, capsys):
    (tmp_path / "c-full-parsed.json").write_text(json.dumps(GOOD))
    before = (tmp_path / "c-full-parsed.json").read_text()
    assert D.main(tmp_path, tmp_path) == 2
    assert "refusing" in capsys.readouterr().err
    assert (tmp_path / "c-full-parsed.json").read_text() == before


def test_refuses_through_a_symlink(tmp_path):
    link = tmp_path / "link"
    src = tmp_path / "src"
    src.mkdir()
    link.symlink_to(src)
    assert D.main(src, link) == 2


def test_bad_files_are_skipped_and_reported(tmp_path, capsys, caplog):
    src, out = tmp_path / "src", tmp_path / "out"
    src.mkdir()
    (src / "a-full-parsed.json").write_text(json.dumps(GOOD))
    (src / "b-full-parsed.json").write_text("{not json")
    (src / "c-full-parsed.json").write_text(json.dumps({"book": "B"}))
    assert D.main(src, out) == 0
    text = capsys.readouterr().out
    assert "SKIPPED b-full-parsed.json" in text and "SKIPPED c-full-parsed.json" in text
    assert "a-full-parsed.json: joins=1" in text
    assert sorted(p.name for p in out.iterdir()) == ["a-full-parsed.json"]
    assert "files_skipped=2" in caplog.text

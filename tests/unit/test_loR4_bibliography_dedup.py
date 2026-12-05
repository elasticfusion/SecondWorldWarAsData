"""R4: concurrent same-citation adds to a bibliography shard store one mention."""

import json
import threading

from src.extraction import bibliography as bib
from tests.unit.test_loG3_bibliography import _material


def _run(bib_dir, numbers):
    barrier = threading.Barrier(len(numbers))

    def work(n):
        barrier.wait()
        bib.store_bibliography_entry(bib_dir, _material(n), "Book_A", "chapter1")

    ts = [threading.Thread(target=work, args=(n,)) for n in numbers]
    [t.start() for t in ts]
    [t.join() for t in ts]
    files = list(bib_dir.glob("bib_*.json"))
    assert len(files) == 1
    return json.loads(files[0].read_text())["mentions"]


def test_same_mention_x8_stored_once(tmp_path):
    bib_dir = tmp_path / "bibliography"
    bib.store_bibliography_entry(bib_dir, _material(0), "Book_A", "chapter1")
    mentions = _run(bib_dir, [7] * 8)
    assert sorted(m["reference_number"] for m in mentions) == ["0", "7"]


def test_different_mentions_x8_all_kept(tmp_path):
    bib_dir = tmp_path / "bibliography"
    bib.store_bibliography_entry(bib_dir, _material(0), "Book_A", "chapter1")
    mentions = _run(bib_dir, list(range(1, 9)))
    assert len(mentions) == 9

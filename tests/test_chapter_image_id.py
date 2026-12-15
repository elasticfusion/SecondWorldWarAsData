"""A chapter's image has the same ImageID on every run (2026-12-09: a Phase 2 re-run of
USA-E-XChannel duplicated all 92 of the book's figures under new random ids)."""

from src.extraction import images
from src.utils.deterministic_ids import chapter_image_id

FIG = "contentrepository/USA-E-XChannel/_figures/files/p0313-0.png"
EV1, EV2 = "7VSJHRBMBC9B7XKW28R5XXFC8G", "55T9P3JJ6QVDXBG8GABT9QJBCK"


def test_the_same_image_in_the_same_chapter_is_one_id():
    assert chapter_image_id("B", EV1, FIG) == chapter_image_id("B", EV1, FIG)


def test_another_chapter_or_book_is_another_image_record():
    assert chapter_image_id("B", EV1, FIG) != chapter_image_id("B", EV2, FIG)
    assert chapter_image_id("B", EV1, FIG) != chapter_image_id("C", EV1, FIG)


def _run(tmp_path, url):
    event = {"Event": {"EventID": EV1, "Sub-events": []}, "Chapter": "Ch 3"}
    record, _ = images._process_single_image(
        {"url": url, "alt_text": "Omaha Beach"},
        event,
        "B",
        tmp_path / "places",
        tmp_path / "dates",
        False,
        tmp_path / "files",
    )
    return record["ImageID"]


def test_a_re_run_gives_the_image_the_same_record(tmp_path):
    assert _run(tmp_path, FIG) == _run(tmp_path, FIG) == chapter_image_id("B", EV1, FIG)

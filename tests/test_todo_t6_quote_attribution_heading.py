"""TODO B 1922 - quote_attribution is keyed by the detector's block index, but paragraphs drop
headings/blank blocks. A heading between a lead-in and its quote, or before a quote, must not move
the attribution onto a neighbour paragraph (only with apply_structure_repair)."""

from pathlib import Path

from src.models import Metadata
from src.parser import parse_content_file

LEAD1 = "In the words of General Ingersoll, Top Secret (pp. 270-271):"
Q1 = '"The enemy attack came at dawn and the line held firm," he wrote.'
LEAD2 = "According to Colonel Smith in his After Action Report (p. 12):"
Q2 = '"We withdrew across the river before noon and burned the bridge," he said.'


def _parse(tmp_path: Path, text: str):
    src = tmp_path / "c.md"
    src.write_text(text, encoding="utf-8")
    meta = Metadata(book="b", chapter_title="t", author="a", series="", license="")
    return parse_content_file(
        src,
        section_id="a",
        start_paragraph_num=1,
        metadata=meta,
        apply_structure_repair=True,
    )


def _attributed(doc):
    return {p.text: p.quote_attribution for p in doc.paragraphs if p.quote_attribution}


def test_heading_before_the_quote_keeps_the_attribution_on_the_quote(tmp_path):
    doc = _parse(
        tmp_path,
        f"# Chapter\n\nIntro prose here.\n\n## Section A\n\n{LEAD1}\n\n{Q1}\n\nAfter prose.",
    )
    got = _attributed(doc)
    assert len(got) == 1
    ((text, attribution),) = got.items()
    assert "enemy attack" in text and "Ingersoll" in str(attribution)


def test_two_quotes_separated_by_headings_each_get_their_own_attribution(tmp_path):
    doc = _parse(
        tmp_path,
        f"## One\n\n## Two\n\nProse one.\n\n{LEAD1}\n\n{Q1}\n\n## Three\n\n\n\n"
        f"Prose two.\n\n## Four\n\n{LEAD2}\n\n{Q2}\n\nEnd.",
    )
    got = _attributed(doc)
    by_text = {t[:20]: str(a) for t, a in got.items()}
    assert len(got) == 2
    q1 = next(a for t, a in got.items() if "enemy attack" in t)
    q2 = next(a for t, a in got.items() if "burned the bridge" in t)
    assert "Ingersoll" in str(q1) and "Smith" not in str(q1), by_text
    assert "Smith" in str(q2) and "Ingersoll" not in str(q2), by_text
    # no non-quote paragraph (the headings' neighbours) carries an attribution
    assert all(p.is_quote for p in doc.paragraphs if p.quote_attribution)

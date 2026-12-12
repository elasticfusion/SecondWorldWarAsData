"""Quote attribution lands on the quote paragraph, not a positional neighbour (P5)."""

from pathlib import Path
from unittest import mock

from src.models import Metadata, Paragraph
from src.parser import _attach_quote_attributions, parse_content_file

LEADIN = "In the words of General Ingersoll, Top Secret (pp. 270-271):"
QUOTE = '"The enemy attack came at dawn and the line held firm," he wrote.'

DOC = (
    "## Heading\n\n   \n\nOpening prose.\n\n## Another heading\n\n\n\n"
    f"{LEADIN}\n\n{QUOTE}\n\nClosing prose."
)


def _meta() -> Metadata:
    return Metadata(book="b", chapter_title="t", author="a", series="", license="")


def test_attribution_lands_on_quote_after_headings_and_blanks(tmp_path: Path) -> None:
    src = tmp_path / "c.md"
    src.write_text(DOC, encoding="utf-8")
    doc = parse_content_file(
        src,
        section_id="a",
        start_paragraph_num=1,
        metadata=_meta(),
        apply_structure_repair=True,
    )
    attributed = [p for p in doc.paragraphs if p.quote_attribution]
    assert len(attributed) == 1
    assert attributed[0].is_quote
    assert "Ingersoll" in str(attributed[0].quote_attribution)
    assert "enemy attack" in attributed[0].text


def test_unmapped_attribution_is_counted_and_dropped() -> None:
    paras = [
        Paragraph(absolute_number=1, text="Prose.", page_number=1, section_id="a"),
        Paragraph(
            absolute_number=2,
            text="Other quote.",
            page_number=1,
            section_id="a",
            is_quote=True,
        ),
    ]
    with mock.patch("src.utils.observe.observe_warn_counted") as warn:
        _attach_quote_attributions(
            paras, {"Missing quote.": ["Src"]}, "b", Path("c.md")
        )
    assert all(p.quote_attribution is None for p in paras)
    assert warn.call_count == 1
    assert warn.call_args.args[1] == "quote_attribution_unmapped"

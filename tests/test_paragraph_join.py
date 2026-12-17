"""Rejoin of a sentence cut by a page break and a figure (src/ingestion/paragraph_join)."""

import copy
import time
from pathlib import Path

from src.ingestion import paragraph_join as PJ
from src.ingestion.paragraph_join import (
    MAX_SKIPPED,
    ends_mid_sentence,
    join_paragraphs,
    plain,
)
from src.models import (
    Footnote,
    Image,
    Map,
    Metadata,
    MarkdownDocument,
    PageMarker,
    Paragraph,
)
from src.parser import parse_content_file

HEAD = (
    "On Sunday night, 4 June, at 2130 the high command met again in the library of Southwick "
    "House. A rain front over the assault area was expected to clear in two or three hours and "
    "the clearing would last until Tuesday morning. Winds then of 25 to"
)
CAPTION = (
    "**ALLIED INVASION CHIEFS.** *Left to right: General Bradley, Admiral Ramsey, Air Chief "
    "Marshal Tedder, General Eisenhower.*"
)
TAIL = (
    "31 knots velocity would moderate. Cloud conditions would permit heavy bombing during "
    "Monday night and Tuesday morning."
)
NEXT = (
    "All this was good news, but it indicated weather that might be barely tolerable."
)
PROSE = (
    "The 9th Division attacked at dawn and the enemy withdrew behind the river line."
)


def _doc(texts, pages=None, start=10):
    doc = MarkdownDocument(
        book="B",
        chapter_number=8,
        chapter_title="t",
        section_id="",
        author="",
        series="",
        license="",
    )
    pages = pages or [290] * len(texts)
    doc.paragraphs = [
        Paragraph(absolute_number=start + i, text=t, page_number=pg)
        for i, (t, pg) in enumerate(zip(texts, pages))
    ]
    return doc


def _nums(paras):
    return [p.absolute_number for p in paras]


def _texts(doc):
    return [p.text for p in doc.paragraphs]


def test_chapter8_case_joined_across_caption():
    doc = _doc([PROSE, HEAD, CAPTION, TAIL, NEXT], [289, 290, 292, 292, 292])
    doc.images = [
        Image(type="embedded", paragraph_number=11, caption="ALLIED INVASION CHIEFS.")
    ]
    doc.footnotes = [
        Footnote(number=1, url="", paragraph_number=13),
        Footnote(number=2, url="", paragraph_number=14),
    ]
    doc.page_markers = [
        PageMarker(289, 10, "anchor"),
        PageMarker(290, 11, "anchor"),
        PageMarker(292, 12, "anchor"),
    ]
    doc.maps = [
        Map(
            url="u",
            description="d",
            map_id="1",
            paragraph_number=14,
            references=[{"paragraph_number": 14, "text": "x"}],
        )
    ]

    log = join_paragraphs(doc)

    assert log.joins == 1
    joined, caption, nxt = doc.paragraphs[1], doc.paragraphs[2], doc.paragraphs[3]
    assert "Winds then of 25 to 31 knots velocity would moderate." in joined.text
    assert joined.page_number == 290 and joined.page_numbers == [290, 292]
    assert joined.page_end == 292
    assert (
        caption.text == CAPTION and caption.page_number == 292
    )  # kept, after the joined one
    assert [p.absolute_number for p in doc.paragraphs] == [10, 11, 12, 13]
    assert nxt.text == NEXT
    assert doc.images[0].paragraph_number == 11  # follows the joined paragraph
    assert [f.paragraph_number for f in doc.footnotes] == [
        11,
        13,
    ]  # tail's note -> joined; next 14 -> 13
    assert (
        doc.maps[0].paragraph_number == 13
        and doc.maps[0].references[0]["paragraph_number"] == 13
    )
    # page 292 begins inside the joined paragraph: cited there
    assert [(m.page_number, m.paragraph_number) for m in doc.page_markers] == [
        (289, 10),
        (290, 11),
        (292, 11),
    ]


def test_idempotent():
    doc = _doc([PROSE, HEAD, CAPTION, TAIL, NEXT], [289, 290, 292, 292, 292])
    join_paragraphs(doc)
    first = copy.deepcopy(doc.paragraphs)
    again = join_paragraphs(doc)
    assert again.joins == 0 and doc.paragraphs == first


def test_hyphen_break_removed_when_joined_is_a_word():
    doc = _doc(
        [
            "General Barber advanced along the road and the 4th Division had not yet taken Quinéville, so General Bar-",
            "ton, in view of success, decided to bypass them.",
        ],
        [409, 410],
    )
    join_paragraphs(doc)
    assert len(doc.paragraphs) == 1
    assert "General Barton, in view" in doc.paragraphs[0].text
    assert doc.paragraphs[0].page_numbers == [409, 410]


def test_hyphen_kept_for_a_name_and_not_joined_for_a_lower_stem_before_capital():
    stem = "The assault plan called for the coastal batteries at Grandcamp and Ouistreham-Riva-"
    doc = _doc(
        [stem, "Bella and the capture of Caen were its first objectives."], [5, 6]
    )
    join_paragraphs(doc)
    assert "Riva-Bella" in doc.paragraphs[0].text
    doc = _doc(
        [
            "Marshall wrote that the British and the Americans had become heavily pro-",
            "Overlord in all their planning for the spring.",
        ]
    )
    log = join_paragraphs(doc)
    assert len(doc.paragraphs) == 2 and _nums(log.hyphen_unsafe) == [10]


def test_lower_case_continuation_on_next_page_without_figure():
    doc = _doc(
        [
            "The 9th Division moved north along the road toward the high ground and then the",
            "corps commander ordered the attack to be delayed.",
        ],
        [5, 6],
    )
    assert join_paragraphs(doc).joins == 1


def test_capital_after_head_on_same_page_is_a_lost_period_not_a_join():
    doc = _doc(
        [
            "The 9th Division moved north along the road toward the high ground",
            "The corps commander ordered the attack to be delayed.",
        ]
    )
    assert join_paragraphs(doc).joins == 0 and len(doc.paragraphs) == 2


def test_capital_after_page_break_is_joined():
    doc = _doc(
        [
            "The corps commander would commit all his strength in the attack. Thus",
            "VII Corps would attack with three divisions at dawn.",
        ],
        [5, 6],
    )
    assert join_paragraphs(doc).joins == 1


def test_no_join_across_heading_list_table_note_fence():
    for barrier in (
        "## Section Two",
        "- the first item of a list",
        "1. the first numbered item",
        "| a | b |\n| - | - |",
        "\\[12\\] Hist Div files.",
        "```\ngraph TD\n```",
        "**The Landing**",
    ):
        doc = _doc(
            [HEAD, barrier, "and the winds moderated as forecast during the day."],
            [1, 1, 2],
        )
        assert join_paragraphs(doc).joins == 0, barrier
        assert len(doc.paragraphs) == 3


def test_too_many_skipped_blocks_not_joined_and_counted(caplog):
    figures = [
        f"**FIGURE {n}.** *Photograph number {n}.*" for n in range(MAX_SKIPPED + 1)
    ]
    doc = _doc([HEAD, *figures, TAIL])
    log = join_paragraphs(doc)
    assert log.joins == 0 and _nums(log.skipped_too_many) == [10]
    assert len(doc.paragraphs) == len(figures) + 2
    assert "OBSERV parser.paragraph_join status=warn" in caplog.text
    assert "skipped_too_many=1" in caplog.text


def test_up_to_max_skipped_blocks_joined():
    doc = _doc([HEAD, "FONTENAY", "**CAPTION ONE.** *A photo.*", TAIL], [1, 2, 2, 2])
    assert join_paragraphs(doc).joins == 1
    assert [p.text for p in doc.paragraphs[1:]] == [
        "FONTENAY",
        "**CAPTION ONE.** *A photo.*",
    ]


def test_glued_label_in_continuation_is_not_joined():
    doc = _doc(
        [HEAD, "STE. COLOMBE rect large-caliber fire was reported on the left flank."],
        [1, 2],
    )
    log = join_paragraphs(doc)
    assert log.joins == 0 and _nums(log.glued_label) == [10]


def test_quote_and_non_quote_not_mixed():
    doc = _doc([HEAD, TAIL], [1, 2])
    doc.paragraphs[1].is_quote = True
    assert join_paragraphs(doc).joins == 0


def test_complete_sentences_untouched_and_numbering_kept():
    doc = _doc([PROSE, NEXT], start=40)
    assert join_paragraphs(doc).joins == 0
    assert [p.absolute_number for p in doc.paragraphs] == [40, 41]


def test_chain_of_joins_and_note_marker_at_end():
    a = "The division advanced steadily through the hedgerows and by evening had reached the road.<sup>[3]</sup> The next"
    doc = _doc(
        [
            a,
            "morning the attack resumed and the regiment moved toward the",
            "river crossing at dawn.",
        ],
        [1, 2, 3],
    )
    log = join_paragraphs(doc)
    assert log.joins == 2 and len(doc.paragraphs) == 1
    assert doc.paragraphs[0].page_numbers == [1, 2, 3]


def test_ends_mid_sentence_ignores_markers_and_emphasis():
    assert not ends_mid_sentence("He left.<sup>[3]</sup>")
    assert not ends_mid_sentence('He said "go."*')
    assert ends_mid_sentence("He left for the")
    assert ends_mid_sentence("mar-")


# --- review fixes -----------------------------------------------------------------------------


def test_warn_line_names_final_number_page_and_text(caplog):
    figures = [f"**FIGURE {n}.** *Photograph number {n}.*" for n in range(3)]
    lead = "Intro one of the day ends here with a lead-in that runs on to the"
    # the join of the first two paragraphs moves the unjoined head from number 12 to 11
    doc = _doc(
        [lead, "and finishes the sentence here.", HEAD, *figures, TAIL],
        [1, 2, 3, 3, 3, 3, 3],
    )
    log = join_paragraphs(doc)
    assert log.joins == 1
    assert _nums(log.skipped_too_many) == [11]  # FINAL number (was 12 before the join)
    assert "status=warn" in caplog.text and "paragraphs=[11]" in caplog.text
    assert "pages=[3]" in caplog.text
    assert "text=On_Sunday_night,_4_June,_at_2130_the_hig" in caplog.text


def test_ok_line_has_no_paragraph_fields(caplog):
    join_paragraphs(_doc([PROSE, NEXT]))
    line = [r for r in caplog.text.splitlines() if "paragraph_join" in r][0]
    assert "status=ok" in line and "paragraphs=[]" in line


def test_digit_start_on_same_page_is_a_new_sentence_not_joined():
    doc = _doc(
        [
            "The 9th Division moved north along the coast road and reached Cherbourg",
            "6 June 1944 saw the first landings on the beaches of Normandy.",
        ]
    )
    assert join_paragraphs(doc).joins == 0 and len(doc.paragraphs) == 2


def test_a_head_ending_on_a_word_no_sentence_ends_on_joins_on_the_same_page():
    # "...Winds then of 25 to" + "31 knots", "...when and if the" + "United States became..."
    assert join_paragraphs(_doc([HEAD, TAIL])).joins == 1
    doc = _doc(
        [
            "Neither nation was prepared for combined conduct of the war when and if the",
            "United States became Great Britain's ally. The agreement held.",
        ]
    )
    assert join_paragraphs(doc).joins == 1
    assert "if the United States became" in doc.paragraphs[0].text


def test_a_head_ending_on_a_preposition_that_closes_sentences_is_not_forced():
    doc = _doc(
        [
            "The battalion dug in for the night and the patrols were all called in",
            "The next morning the attack resumed at first light.",
        ]
    )
    assert join_paragraphs(doc).joins == 0


def test_digit_start_joins_after_page_break():
    doc = _doc([HEAD, TAIL], [290, 291])
    assert join_paragraphs(doc).joins == 1


def test_dash_ending_head_is_not_hyphen_unsafe(caplog):
    for dash in ("--", "\u2014"):
        head = (
            "The regiment attacked at dawn and the Germans fell back toward the river"
            + dash
        )
        doc = _doc(
            [head, "Overlord planning had foreseen this outcome in the spring."], [1, 2]
        )
        log = join_paragraphs(doc)
        assert log.hyphen_unsafe == [] and log.joins == 1
    assert "status=warn" not in caplog.text


def test_all_caps_first_word_in_tail_is_not_a_glued_label(caplog):
    doc = _doc(
        [HEAD, "OVERLORD planning had foreseen this outcome in the spring."], [1, 2]
    )
    log = join_paragraphs(doc)
    assert log.glued_label == [] and log.joins == 1
    assert "status=warn" not in caplog.text


def test_translated_from_is_unioned():
    doc = _doc([HEAD, "knots velocity would moderate over the whole day."], [1, 2])
    doc.paragraphs[0].translated_from = "German"
    doc.paragraphs[1].translated_from = "French, German"
    join_paragraphs(doc)
    assert doc.paragraphs[0].translated_from == "German, French"


def test_tail_translation_is_not_lost_when_head_has_none():
    doc = _doc([HEAD, "knots velocity would moderate over the whole day."], [1, 2])
    doc.paragraphs[1].translated_from = "French"
    join_paragraphs(doc)
    assert doc.paragraphs[0].translated_from == "French"


def test_different_quote_attribution_refuses_the_join(caplog):
    doc = _doc([HEAD, "knots velocity would moderate over the whole day."], [1, 2])
    for p in doc.paragraphs:
        p.is_quote = True
    doc.paragraphs[0].quote_attribution = "Ramsay"
    doc.paragraphs[1].quote_attribution = "Tedder"
    log = join_paragraphs(doc)
    assert log.joins == 0 and len(doc.paragraphs) == 2
    assert _nums(log.attribution_differs) == [10]
    assert "attribution_differs=1" in caplog.text and "status=warn" in caplog.text


def test_same_quote_attribution_joins():
    doc = _doc([HEAD, "knots velocity would moderate over the whole day."], [1, 2])
    for p in doc.paragraphs:
        p.is_quote, p.quote_attribution = True, "Ramsay"
    assert join_paragraphs(doc).joins == 1


def test_page_marker_prefers_the_joined_paragraph_when_two_hold_the_page():
    doc = _doc([HEAD, CAPTION, TAIL], [290, 292, 292])
    doc.paragraphs[1].page_numbers = [291, 292]  # another paragraph also holds page 292
    doc.page_markers = [PageMarker(292, 12, "anchor")]
    join_paragraphs(doc)
    assert doc.page_markers[0].paragraph_number == doc.paragraphs[0].absolute_number


def test_unattached_all_caps_subheading_is_a_barrier():
    doc = _doc([HEAD, "THE LANDING", TAIL], [290, 291, 291])
    assert join_paragraphs(doc).joins == 0 and len(doc.paragraphs) == 3


def test_all_caps_label_beside_an_image_line_is_skipped():
    doc = _doc([HEAD, "![map](m.png)", "FONTENAY", TAIL], [1, 2, 2, 2])
    assert join_paragraphs(doc).joins == 1


def test_two_joins_renumber_images_and_footnotes():
    head2 = "The second regiment crossed the river at noon and the enemy fell back to the ridge and the"
    doc = _doc(
        [HEAD, CAPTION, TAIL, head2, "hills beyond the town in good order.", NEXT],
        [290, 292, 292, 293, 294, 294],
    )
    doc.images = [
        Image(type="embedded", paragraph_number=11, caption="ALLIED INVASION CHIEFS.")
    ]
    doc.footnotes = [
        Footnote(number=1, url="", paragraph_number=12),
        Footnote(number=2, url="", paragraph_number=14),
        Footnote(number=3, url="", paragraph_number=15),
    ]
    log = join_paragraphs(doc)
    assert log.joins == 2
    assert _nums(doc.paragraphs) == [10, 11, 12, 13]
    assert [f.paragraph_number for f in doc.footnotes] == [10, 12, 13]
    assert doc.images[0].paragraph_number == 11


def test_max_skipped_boundary_on_the_observe_line(caplog):
    figures = [f"**FIGURE {n}.** *Photograph number {n}.*" for n in range(MAX_SKIPPED)]
    join_paragraphs(_doc([HEAD, *figures, TAIL], [1] * 3 + [2]))
    assert "status=ok" in caplog.text and "skipped_too_many=0" in caplog.text
    caplog.clear()
    join_paragraphs(_doc([HEAD, *figures, "**FIGURE 9.** *Photograph nine.*", TAIL]))
    assert "status=warn" in caplog.text and "skipped_too_many=1" in caplog.text


def test_idempotent_with_an_unjoined_head():
    doc = _doc([HEAD, "## Heading", "tail of the sentence."], [1, 1, 2])
    join_paragraphs(doc)
    first = copy.deepcopy(doc.paragraphs)
    again = join_paragraphs(doc)
    assert again.joins == 0 and doc.paragraphs == first


def test_parse_content_file_joins_and_moves_anchors(tmp_path: Path):
    f = tmp_path / "chapter1.md"
    f.write_text(
        '<span id="page1"></span>\n\n' + PROSE + "\n\n"
        '<span id="page2"></span>\n\n' + HEAD + "\n\n"
        '<span id="page3"></span>\n\n' + CAPTION + "\n\n" + TAIL + "\n\n" + NEXT + "\n",
        encoding="utf-8",
    )
    doc = parse_content_file(f, "full", 1, Metadata(book="B", chapter_title="t"))
    assert (
        "Winds then of 25 to 31 knots velocity would moderate."
        in doc.paragraphs[1].text
    )
    assert [p.absolute_number for p in doc.paragraphs] == [1, 2, 3, 4]
    assert doc.paragraphs[1].page_numbers == [2, 3]
    by_page = {m.page_number: m.paragraph_number for m in doc.page_markers}
    assert (
        by_page[2] == 2 and by_page[3] == 2
    )  # page 3 begins inside the joined paragraph


def test_paragraph_dict_serialises_page_numbers():
    from phase1_parse import _paragraph_dict

    doc = _doc([HEAD, CAPTION, TAIL], [290, 292, 292])
    join_paragraphs(doc)
    d = _paragraph_dict(doc.paragraphs[0])
    assert d["page_numbers"] == [290, 292] and d["page_end"] == 292


def test_pdf_markup_regex_results_unchanged_for_normal_tags():
    from src.ingestion.pdf_html_crosscheck import _MD_MARKUP

    text = '<sup>3</sup> **bold** <a href="x">link</a> > quote | cell `code` <img src="a.png"/>'
    assert _MD_MARKUP.sub("", text) == "3 bold link  quote  cell code "


def _fast(fn, arg):
    t = time.perf_counter()
    fn(arg)
    assert time.perf_counter() - t < 2


def test_pathological_inputs_finish_fast():
    for text in ("<sup>" * 20000, "*" * 200000 + "a", "\n \n" * 50000, "<" * 50000):
        _fast(plain, text)
        _fast(lambda t: PJ._is_figure_block(t, set()), text)
        _fast(PJ._is_barrier, text)
        _fast(PJ.opens_with_label, text)
        _fast(PJ.ends_mid_sentence, text)
    from src.ingestion.pdf_html_crosscheck import _MD_MARKUP

    _fast(lambda t: _MD_MARKUP.sub(" ", t), "<" * 50000)
    _fast(lambda t: _MD_MARKUP.sub(" ", t), "<a" * 50000)


def test_long_unpunctuated_chain_is_fast_and_exact():
    words = [f"word{n}" for n in range(2000)]
    texts = [f"the regiment advanced with {w} toward the river and then" for w in words]
    doc = _doc(texts, [1 + n // 40 for n in range(2000)])
    t = time.perf_counter()
    log = join_paragraphs(doc)
    assert time.perf_counter() - t < 5
    assert len(doc.paragraphs) == 1 and log.joins == 1999
    assert doc.paragraphs[0].text == " ".join(texts)
    assert len(log.examples) == 10
    assert doc.paragraphs[0].page_numbers == list(range(1, 51))


def test_company_a_is_a_sentence_end_not_an_article():
    doc = _doc(
        [
            "The attack on the village was led by the men of Company A",
            "The battalion reserve stayed behind the hedgerow until dark.",
        ]
    )
    assert join_paragraphs(doc).joins == 0


def test_a_function_word_head_never_joins_across_a_heading_list_or_quote():
    head = "The division was ordered to hold the line north of the river and the"
    for tail in (
        "## Chapter Two",
        "- the first item of a list that follows",
        "| col | col |",
    ):
        assert join_paragraphs(_doc([head, tail])).joins == 0, tail
    doc = _doc([head, "United States forces moved up."])
    doc.paragraphs[1].is_quote = True
    assert join_paragraphs(doc).joins == 0


def test_a_function_word_join_is_idempotent():
    doc = _doc(
        [
            "Neither nation was prepared for combined conduct of the war when and if the",
            "United States became Great Britain's ally. The agreement held.",
        ]
    )
    assert join_paragraphs(doc).joins == 1
    assert join_paragraphs(doc).joins == 0 and len(doc.paragraphs) == 1


def test_hyphen_rules_are_linear_on_a_huge_letters_only_head():
    import time

    head = "x" * 200000 + "-"
    t0 = time.monotonic()
    join_paragraphs(_doc(["The long word here is " + head, "tail continues here."]))
    assert time.monotonic() - t0 < 2

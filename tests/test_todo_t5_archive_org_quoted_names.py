"""TODO 2284 [G1]: archive.org file names are item data (spaces, '#', '?', '%') and are
``quote()``d into every download URL (pdf, epub, djvu text) built by supplemental_search.
"""

from urllib.parse import unquote, urlsplit

import pytest

from src.extraction import supplemental_search as ss

ID = "item one"
BASE = "https://archive.org/download/item%20one/"


def test_pdf_url_quotes_the_file_name_and_the_identifier():
    url = ss._select_archive_pdf(ID, [{"name": "My Book #1?x=2%.pdf"}])
    assert url == BASE + "My%20Book%20%231%3Fx%3D2%25.pdf"


def test_epub_and_djvu_text_urls_are_quoted():
    files = [
        {"name": "a b#c.epub", "size": "10"},
        {"name": "a b?c_djvu.txt", "format": "DjVuTXT"},
    ]
    out = ss._archive_text_formats(ID, files)
    assert out["epub_url"] == BASE + "a%20b%23c.epub"
    assert out["djvu_txt_url"] == BASE + "a%20b%3Fc_djvu.txt"
    assert out["text_url"] == out["epub_url"]


def test_a_subdirectory_slash_is_kept_as_a_path_separator():
    assert ss._dl_url("x", "dir one/file two.pdf") == (
        "https://archive.org/download/x/dir%20one/file%20two.pdf"
    )


@pytest.mark.parametrize("name", ["a b.pdf", "q#f?.pdf", "100%.pdf", "ü.pdf"])
def test_a_quoted_name_never_leaks_a_fragment_or_query(name):
    parts = urlsplit(ss._dl_url("x", name))
    assert parts.fragment == "" and parts.query == ""
    assert " " not in parts.path
    assert unquote(parts.path) == f"/download/x/{name}"


def test_the_metadata_answer_carries_only_quoted_urls():
    data = {
        "metadata": {"title": "T"},
        "files": [
            {"name": "my scan #2.pdf", "source": "original", "format": "PDF"},
            {"name": "my scan #2.epub", "source": "original", "format": "EPUB"},
        ],
    }
    out = ss._archive_metadata("ident", data)
    for key in ("pdf_url", "epub_url", "text_url"):
        assert out[key].startswith(
            "https://archive.org/download/ident/my%20scan%20%232."
        )
        assert "#" not in out[key] and " " not in out[key]

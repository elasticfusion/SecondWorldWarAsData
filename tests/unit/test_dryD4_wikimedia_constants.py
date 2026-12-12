"""D4: one WIKIPEDIA_API / COMMONS_API constant; every site sends it through wikimedia_client."""

import inspect
from unittest.mock import patch

import pytest

from src.utils import wikimedia_client as wc
from src.utils.search_cache import TRANSIENT

_MODULES = [
    "src.enrichment._wikipedia_common",
    "src.extraction.source_section_articles",
    "src.extraction.source_section_media",
    "src.enrichment.equipment_images",
    "src.extraction.equipment_identity",
    "src.enrichment.situational_geocode",
]


def test_constants_values():
    assert wc.WIKIPEDIA_API == "https://en.wikipedia.org/w/api.php"
    assert wc.COMMONS_API == "https://commons.wikimedia.org/w/api.php"


@pytest.mark.parametrize("name", _MODULES)
def test_no_api_literal_left(name):
    import importlib

    src = inspect.getsource(importlib.import_module(name))
    assert "wikipedia.org/w/api.php" not in src
    assert "commons.wikimedia.org/w/api.php" not in src


def test_source_section_sites_hit_constants_and_defer_on_transient():
    from src.extraction import source_section_articles as a
    from src.extraction import source_section_media as m

    with patch.object(wc, "wikimedia_json_or_transient", return_value=TRANSIENT) as p:
        assert a.fetch_wikipedia_article("T") is TRANSIENT
        assert p.call_args.args[1] == wc.WIKIPEDIA_API
        assert (
            m._list_article_image_titles("T", 5) is None
        )  # transient, not "no images"
        assert p.call_args.args[1] == wc.WIKIPEDIA_API
        assert m._resolve_commons_image("File:x.jpg", 5) is TRANSIENT
        assert p.call_args.args[1] == wc.COMMONS_API


@pytest.mark.parametrize(
    "url",
    [
        "https://upload.wikimedia.org/x.jpg",
        "https://en.wikipedia.org/x.jpg",
        "https://wikimedia.org/x.jpg",
    ],
)
def test_image_download_uses_wikimedia_ua_on_wikimedia_hosts(url):
    from src.enrichment import equipment_images as ei

    with patch("src.utils.url_hygiene.safe_get", return_value=None) as g:
        assert ei._fetch_bytes(url) is None
    assert g.call_args.kwargs["headers"]["User-Agent"] == wc.USER_AGENT


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/x.jpg",
        "https://evilwikimedia.org/x.jpg",
        "https://wikimedia.org.evil.com/x.jpg",
        "https://example.com/wikipedia.org/x.jpg",
    ],
)
def test_image_download_hides_contact_ua_from_other_hosts(url):
    from src.enrichment import equipment_images as ei

    with patch("src.utils.url_hygiene.safe_get", return_value=None) as g:
        assert ei._fetch_bytes(url) is None
    ua = g.call_args.kwargs["headers"]["User-Agent"]
    assert ua == ei._GENERIC_UA == "SecondWorldWarAsData/1.0 (equipment image check)"
    assert ua != wc.USER_AGENT

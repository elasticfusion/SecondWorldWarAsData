"""P12: the one-word Grok questions in link_relevancy / image_place_link ask cache_type "default".
The client reads ``current_book`` but a "default" request is neither BOOK_BOUND nor REQUEST_BOUND,
so no BookID/RequestID block is stamped (a one-word answer cannot echo one). Pin that, and that
each call site passes no book / cache_type, so a future change is a deliberate one."""

from unittest.mock import MagicMock

import pytest

from src import grok_client as gc
from src.extraction import image_place_link, link_relevancy
from src.utils import request_identity


@pytest.fixture
def book():
    token = gc.current_book.set("Some_Book")
    yield "Some_Book"
    gc.current_book.reset(token)


def test_default_kind_is_not_identity_bound(book):
    assert "default" not in request_identity.BOOK_BOUND
    assert "default" not in request_identity.REQUEST_BOUND
    assert "default" not in request_identity.DOC_BOUND
    assert gc.GrokClient._identity("q?", None, "default", None) == ("q?", "", "")
    assert gc.GrokClient._identity("q?", None, "default", book) == ("q?", "", "")


def _fake(answer):
    client = MagicMock(spec=["chat_completion"])
    client.chat_completion.return_value = answer
    return client


def test_link_verdict_call_has_no_book_or_kind(book):
    client = _fake("YES")
    assert link_relevancy.grok_link_verdict(client, "t", "http://x/", "ctx") == "YES"
    args, kwargs = client.chat_completion.call_args
    assert len(args) == 1 and kwargs == {}


def test_terrain_call_has_no_book_or_kind(book):
    client = _fake("TERRAIN")
    assert image_place_link._grok_is_terrain("a ridge", client) == (True, "grok")
    args, kwargs = client.chat_completion.call_args
    assert len(args) == 1 and kwargs == {}


def test_unit_validation_call_has_no_book_or_kind(book):
    from src.extraction import enrich_biographies

    client = _fake('{"valid": true, "canonical_name": "4th Infantry Division"}')
    out = enrich_biographies._validate_and_canonicalize_unit(client, "4th Division")
    assert out == {"canonical": "4th Infantry Division", "echelon": ""}
    args, kwargs = client.chat_completion.call_args
    assert len(args) == 1 and kwargs == {}


def test_enrich_biographies_has_a_single_grok_call_site():
    import inspect

    from src.extraction import enrich_biographies

    assert inspect.getsource(enrich_biographies).count(".chat_completion(") == 1

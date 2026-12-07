"""Backlog batch A (G1): the search-cache key is a full, unambiguous digest (1544); a rejected
translation names its finish_reason in the alert (618)."""

from unittest import mock

import pytest

from src.utils import search_cache as sc


def test_the_key_is_the_full_digest():
    key = sc._make_key("openserp", "q")
    assert len(key.rsplit("#", 1)[1]) == 64


def test_source_and_query_cannot_swap_a_separator():
    assert sc._make_key("a:b", "c") != sc._make_key("a", "b:c")


def test_many_urls_do_not_collide():
    keys = {
        sc._make_key("link_allowed_v1", f"https://x.example/{i}") for i in range(5000)
    }
    assert len(keys) == 5000


def test_a_rejected_translation_alert_names_the_finish_reason():
    from src.ingestion import translation as tr

    class Grok:
        batch_mode = False

        def chat_completion(self, *a, **k):
            return ""  # an empty answer

    with mock.patch.object(tr, "observe_error") as err:
        with pytest.raises(tr.TranslationRejected):
            tr._translate_chunk(
                "Ein Satz ohne Teilung.", "German", Grok(), "sys", True, 99
            )
    assert err.call_args.kwargs["reason"] == "empty answer"
    assert err.call_args.kwargs["finish_reason"] == "unknown"

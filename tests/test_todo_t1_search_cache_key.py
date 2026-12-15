"""TODO 2296: the search_cache key is the FULL sha256 digest over an unambiguous
(length-prefixed) source, so security verdicts keyed on attacker-chosen URLs cannot collide.
"""

import re

from src.utils.search_cache import _make_key


def test_concatenation_collisions_get_different_keys():
    assert _make_key("a:b", "c") != _make_key("a", "b:c")
    assert _make_key("ab", "c") != _make_key("a", "bc")
    assert _make_key("a", "") != _make_key("", "a")


def test_digest_is_full_length_hex():
    key = _make_key("link_allowed_v1", "https://example.org/x")
    digest = key.rsplit("#", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{64}", digest)  # not a 16-hex (64-bit) prefix


def test_key_is_deterministic_and_keeps_source_prefix():
    k = _make_key("wikipedia", "Patton")
    assert k == _make_key("wikipedia", "Patton")
    assert k.startswith("search#wikipedia#")
    assert k != _make_key("wikipedia", "patton")

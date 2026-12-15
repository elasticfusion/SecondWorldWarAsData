"""Fixes from the reviews of the G1 batch (2026-12-07)."""

import threading
import time

import pytest


# --- image_map_vision: its own "handed to a person" marker -------------------------------------
def test_a_caption_flag_does_not_stop_the_map_decision():
    from src.extraction.image_map_vision import MAP_CHECK_PENDING, _needs_resolution

    captioned = {"map_check": MAP_CHECK_PENDING, "needs_review": True}
    assert _needs_resolution(captioned)  # low-confidence caption: still decided
    handed = dict(captioned, map_vision_needs_human=True)
    assert not _needs_resolution(handed)


def test_the_marker_is_in_the_images_schema():
    from src.schemas.entity_registry import ENTITY_REGISTRY, load_schema

    spec = next(s for s in ENTITY_REGISTRY if s.name == "images")
    assert "map_vision_needs_human" in load_schema(spec)["properties"]


# --- search cache: entries stored under the old key still hit ----------------------------------
def test_an_entry_under_the_old_key_is_still_read(monkeypatch):
    from src.utils import search_cache as sc

    store = {}

    class _B:
        def get(self, k):
            return store.get(k)

    monkeypatch.setattr(sc, "_get_backend", lambda: _B())
    store[sc._legacy_key("link_allowed_v1", "https://x")] = "ALLOWED"
    assert sc.get_cached("link_allowed_v1", "https://x") == "ALLOWED"
    store[sc._make_key("link_allowed_v1", "https://x")] = "NEW"
    assert sc.get_cached("link_allowed_v1", "https://x") == "NEW"  # the new key wins


def test_the_legacy_key_is_the_pre_2026_12_07_format():
    import hashlib

    from src.utils.search_cache import _legacy_key

    h = hashlib.sha256(b"src:q").hexdigest()[:16]
    assert _legacy_key("src", "q") == f"search#src#{h}"


# --- entity names from file stems never carry the id tail --------------------------------------
@pytest.mark.parametrize(
    "stem,name",
    [
        ("Aachen_01HZABCD", "Aachen"),
        ("Dwight_D_Eisenhower_01HZABCDEFGHJKMNPQRSTVWXYZ", "Dwight D Eisenhower"),
        ("Caen", "Caen"),
    ],
)
def test_stem_names_drop_the_id_tail(stem, name):
    from src.enrichment.places_grok_geocode import _stem_name
    from src.utils.entity_index import _parse_filename

    assert _parse_filename(stem)[0] == name
    assert _stem_name(stem) == name.replace(" ", "_")


# --- url_fetch: a charset Python does not know --------------------------------------------------
def test_an_unknown_charset_is_read_as_utf8(monkeypatch):
    from src.utils import url_fetch

    class _Resp:
        encoding = "bogus-enc"

    monkeypatch.setattr(url_fetch, "stream_capped", lambda *a, **k: (b"Bastogne", "ok"))
    assert url_fetch._read_hop_text(_Resp(), "https://x") == "Bastogne"


# --- stream_capped: a dripping host is cut at the deadline -------------------------------------
class _Drip:
    def __init__(self):
        self.closed = threading.Event()
        self.raw = None

    def iter_content(self, _n):
        while not self.closed.is_set():
            time.sleep(0.05)
            yield b"x"

    def close(self):
        self.closed.set()


def test_a_dripping_body_ends_at_the_deadline():
    from src.utils.url_hygiene import stream_capped

    start = time.monotonic()
    body, why = stream_capped(_Drip(), 10_000_000, deadline_s=0.5)
    assert why == "too_slow"
    assert time.monotonic() - start < 3
    assert body


def test_a_fast_body_is_ok_and_the_watchdog_is_cancelled():
    from src.utils.url_hygiene import stream_capped

    class _Fast:
        raw = None

        def iter_content(self, _n):
            yield b"abc"

        def close(self):
            pytest.fail("a body that arrived in time is not closed by the watchdog")

    assert stream_capped(_Fast(), 100, deadline_s=0.2) == (b"abc", "ok")
    time.sleep(0.4)


def test_a_blocked_read_raising_after_close_is_too_slow():
    from src.utils.url_hygiene import stream_capped

    class _Blocked:
        raw = None

        def __init__(self):
            self.gone = threading.Event()

        def iter_content(self, _n):
            yield b"a"
            self.gone.wait(5)
            raise ConnectionError("closed")

        def close(self):
            self.gone.set()

    assert stream_capped(_Blocked(), 100, deadline_s=0.3) == (b"a", "too_slow")

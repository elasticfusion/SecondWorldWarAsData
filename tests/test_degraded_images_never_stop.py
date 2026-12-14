"""Owner 2026-12-14: a degraded IMAGE answer (first query word only) is still judged, said and kept
out of the cache, but never counts toward the run-stopping streak. Photo searches for obscure
places (Bing, the one image engine answering from AWS) honestly find little that names them, and
the places sort together, so ten of them stopped a Phase 3 run meant to stop on a broken engine.
Text searches still stop it."""

from unittest import mock

import pytest

from src.utils import grok_models, search_answer


def _junk(first="Fort"):
    return [{"title": f"{first} photo {i}", "url": f"https://x/{i}"} for i in range(5)]


Q = '"Fort du Roule" WWII photograph'


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    search_answer.reset()
    monkeypatch.setattr("src.utils.observe.observe_warn_counted", mock.Mock())
    monkeypatch.setattr(search_answer, "_stop_after", lambda: 10)
    yield
    search_answer.reset()


def test_the_junk_is_still_judged_degraded():
    assert search_answer.degraded(Q, _junk()) is True


def test_ten_degraded_image_answers_never_stop_the_run():
    for _ in range(25):
        assert search_answer.check(
            Q, _junk(), "openserp_image", counts_toward_stop=False
        )
    assert search_answer._streak["n"] == 0


def test_ten_degraded_text_answers_still_stop_it(monkeypatch):
    stopped = mock.Mock(side_effect=grok_models.SearchDegraded("openserp", "x"))
    monkeypatch.setattr(grok_models, "stop_run", stopped)
    with pytest.raises(grok_models.SearchDegraded):
        for _ in range(10):
            search_answer.check(Q, _junk(), "openserp_search")
    stopped.assert_called_once()


def test_image_answers_neither_add_to_nor_reset_the_text_streak():
    for _ in range(4):
        search_answer.check(Q, _junk(), "openserp_search")
    good = [{"title": f"Fort du Roule Cherbourg 1944 {i}"} for i in range(5)]
    search_answer.check(
        Q, good, "openserp_image", counts_toward_stop=False
    )  # a good image
    search_answer.check(
        Q, _junk(), "openserp_image", counts_toward_stop=False
    )  # a bad one
    assert search_answer._streak["n"] == 4


def test_the_openserp_search_path_passes_the_image_flag(monkeypatch):
    from src.enrichment import openserp_enrichment as oe

    seen = []
    monkeypatch.setattr(
        oe.search_answer,
        "check",
        lambda q, rows, where, counts_toward_stop=True: seen.append(
            (where, counts_toward_stop)
        )
        or False,
    )
    oe._degraded(Q, _junk(), images=True)
    oe._degraded(Q, _junk())
    assert seen == [("openserp_image", False), ("openserp_search", True)]

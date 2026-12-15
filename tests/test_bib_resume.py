"""Phase 3 picks up where it left off: a citation searched to an answer is not searched again
inside the window (owner 2026-12-11: "if it doesn't [pick up where it left off] that would present
itself as a bug").

Seen 2026-12-11: after a mid-run stop and resume, bibliography_resolve searched ~1,100 citations
again (31 Grok requests and live NARA queries in 6 minutes) - every record not fully resolved
(not_found, reference_identified, resolved without a copy) was searched on every run.
"""

import json
import time
from unittest import mock

import pytest

from src.enrichment import bibliography_resolver as br

GOTO = "https://www.google.com/goto?gsessionid=abc&url=CAES"
CFG = {"search_archive_org": True, "llm_search": True, "nara_api_key": "k"}


def _stamped(age_s=0, cfg=None, **extra):
    """source_metadata as a search ``age_s`` seconds ago with ``cfg``'s sources would leave it."""
    return {
        br.RESOLVE_SEARCHED_AT: time.time() - age_s,
        br.RESOLVE_SEARCHED_WITH: br._search_fingerprint(CFG if cfg is None else cfg),
        **extra,
    }


def _rec(status="not_found", **meta):
    return {
        "BibliographyID": "01BIB",
        "search_status": status,
        "source_metadata": meta or None,
    }


def test_a_citation_searched_to_an_answer_is_stamped():
    data = _rec()
    before = int(time.time())
    br._stamp_searched(data, "not_found", CFG)
    assert data["source_metadata"][br.RESOLVE_SEARCHED_AT] >= before
    assert data["source_metadata"][br.RESOLVE_SEARCHED_WITH] == br._search_fingerprint(
        CFG
    )


def test_a_search_cut_short_by_an_outage_is_not_stamped():
    data = _rec()
    br._stamp_searched(data, "backend_down", CFG)
    assert data["source_metadata"] is None  # untouched: the next run tries again


@pytest.mark.parametrize(
    "age_days, skipped",
    [
        (1, True),
        (89, True),
        (91, False),
        (None, False),
        (-1, False),
    ],  # -1: a future stamp
)
def test_the_window_is_search_cache_days(age_days, skipped):
    meta = {} if age_days is None else _stamped(age_days * 86400)
    assert br._resolve_searched_recently(_rec(**meta), CFG) is skipped


def test_an_unreadable_stamp_means_search_again():
    meta = _stamped()
    meta[br.RESOLVE_SEARCHED_AT] = "x"
    assert br._resolve_searched_recently(_rec(**meta), CFG) is False


@pytest.mark.parametrize(
    "now",
    [
        {**CFG, "search_gutenberg": True, "use_openserp": True, "llm_search": False},
        {k: v for k, v in CFG.items() if k != "nara_api_key"},  # NARA key gone
        {**CFG, "search_open_library": False},
    ],
)
def test_a_source_switched_since_the_search_makes_the_stamp_stale(now):
    """A source switched on (or off), or a NARA key added: the citation is searched again."""
    assert br._resolve_searched_recently(_rec(**_stamped()), CFG) is True
    assert br._resolve_searched_recently(_rec(**_stamped()), now) is False


@pytest.mark.parametrize("status", ["not_found", "reference_identified", "resolved"])
def test_a_recently_searched_citation_is_idle_whatever_its_answer(tmp_path, status):
    f = tmp_path / "bib_01.json"
    data = _rec(status, **_stamped())
    f.write_text(json.dumps(data))
    with (
        mock.patch.object(br, "_reconcile_finds", return_value=False),
        mock.patch.object(br.nara_pull_list, "apply_scan", return_value=False),
        mock.patch.object(br.nara_pull_list, "bound_to_scan", return_value=False),
        mock.patch.object(br, "_adopt_if_changed", return_value=False),
        mock.patch.object(br, "_apply_copy_notes", return_value=False),
        mock.patch.object(br, "_waiting_for_review", return_value=False),
    ):
        assert br._nothing_to_search(f, data, CFG) == "skipped"


def test_a_reviewer_decision_sends_a_recent_citation_back_to_the_search(tmp_path):
    """A rejected find is new: the citation is searched again (the rejected URL is never queued
    again); the decision is applied and saved first."""
    f = tmp_path / "bib_01.json"
    data = _rec("not_found", **_stamped())
    f.write_text("{}")
    with (
        mock.patch.object(br, "_reconcile_finds", return_value=True) as decided,
        mock.patch.object(br.nara_pull_list, "apply_scan", return_value=False),
        mock.patch.object(br.nara_pull_list, "bound_to_scan", return_value=False),
        mock.patch.object(br, "_adopt_if_changed", return_value=False),
        mock.patch.object(br, "_apply_copy_notes", return_value=False),
        mock.patch.object(br, "_waiting_for_review", return_value=False),
        mock.patch.object(br, "_write_bib") as written,
    ):
        assert br._nothing_to_search(f, data, CFG) is None  # search it
    decided.assert_called_once()
    written.assert_not_called()  # the search writes the record (with the decision)


def test_a_pending_citation_whose_finds_were_all_rejected_is_searched_again(tmp_path):
    f = tmp_path / "bib_01.json"
    data = _rec("pending", **_stamped())
    with (
        mock.patch.object(br, "_reconcile_finds", return_value=False),  # all rejected
        mock.patch.object(br.nara_pull_list, "apply_scan", return_value=False),
        mock.patch.object(br.nara_pull_list, "bound_to_scan", return_value=False),
        mock.patch.object(br, "_adopt_if_changed", return_value=False),
        mock.patch.object(br, "_apply_copy_notes", return_value=False),
        mock.patch.object(br, "_waiting_for_review", return_value=False),
    ):
        assert br._nothing_to_search(f, data, CFG) is None


def test_a_batch_deferral_is_never_stamped(tmp_path):
    """A Grok request queued for the batch is no answer: the record is not stamped."""
    from src.grok_client import BatchModeCollecting

    f = tmp_path / "bib_01.json"
    data = _rec()
    with (
        mock.patch.object(br, "_idle_after_licence_check", return_value=None),
        mock.patch.object(br, "_resolve_watched", side_effect=BatchModeCollecting("q")),
        mock.patch.object(br, "_write_bib") as written,
    ):
        with pytest.raises(BatchModeCollecting):
            br._process_bib_record(f, data, None, CFG, {})
    assert data["source_metadata"] is None and not written.called


@pytest.mark.parametrize("down", [True, False])
def test_an_outage_during_the_search_is_never_stamped(tmp_path, down):
    """_resolve_watched marks the record down when a source failed: no stamp, retried."""
    f = tmp_path / "bib_01.json"
    data = _rec()

    def resolve(d, *a):
        if down:
            d["_backend_down"] = True
        return None

    with (
        mock.patch.object(br, "_idle_after_licence_check", return_value=None),
        mock.patch.object(br, "_resolve_watched", side_effect=resolve),
        mock.patch.object(br, "_write_bib"),
        mock.patch.object(br, "_observe_resolved"),
    ):
        br._process_bib_record(f, data, None, CFG, {})
    stamped = bool((data.get("source_metadata") or {}).get(br.RESOLVE_SEARCHED_AT))
    assert stamped is (not down)


# --- a copy cached before Google's redirects were resolved ------------------------------------


def test_a_cached_redirect_is_replaced_by_its_target():
    stored = {}
    with (
        mock.patch("src.utils.search_cache.get_cached", return_value=GOTO),
        mock.patch(
            "src.utils.search_cache.cache_result",
            lambda ns, k, v, **kw: stored.update({k: v}),
        ),
        mock.patch(
            "src.utils.search_redirect.unwrap", return_value="https://archive.org/x"
        ),
    ):
        assert br._search_openserp_archive("ref", "http://10.0.0.5:7001") == (
            "https://archive.org/x"
        )
    assert stored == {"ref": "https://archive.org/x"}


def test_a_cached_redirect_without_a_target_is_searched_again():
    with (
        mock.patch("src.utils.search_cache.get_cached", return_value=GOTO),
        mock.patch("src.utils.search_redirect.unwrap", return_value=""),
        mock.patch.object(br, "_openserp_breaker_open", return_value=True),
        mock.patch.object(br, "_openserp_skipped_while_open") as searched,
    ):
        assert br._search_openserp_archive("ref", "http://10.0.0.5:7001") is None
    searched.assert_called_once()  # reached the live search, not the cached redirect


def test_a_cached_page_is_returned_unchanged():
    with (
        mock.patch(
            "src.utils.search_cache.get_cached", return_value="https://archive.org/y"
        ),
        mock.patch(
            "src.utils.search_redirect.unwrap", side_effect=AssertionError("asked")
        ),
    ):
        assert br._search_openserp_archive("ref", "u") == "https://archive.org/y"

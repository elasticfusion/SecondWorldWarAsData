"""Group J: a run STOP (GrokUnreachable / ServiceUnreachable: a lasting DynamoDB outage) must
cross link_safety, url_fetch, url_registry and url_hygiene so the book is deferred, and a fetch
that fails after its claim must give the claim back."""

from unittest.mock import MagicMock

import pytest

import src.utils.link_safety as ls
import src.utils.url_fetch as uf
import src.utils.url_hygiene as uh
import src.utils.url_registry as reg
from src.utils import search_cache
from src.utils.grok_models import GrokUnreachable, ServiceUnreachable


def test_stops_are_not_exceptions():
    """Why the broad `except Exception` handlers cannot swallow a stop: it is a BaseException."""
    assert not issubclass(ServiceUnreachable, Exception)
    assert not issubclass(GrokUnreachable, Exception)
    with pytest.raises(ServiceUnreachable):
        search_cache._reraise_stop(ServiceUnreachable("dynamodb"))


# ---- link_safety -------------------------------------------------------------------------


def test_link_safety_cache_get_put_and_flagged_pass_stop(monkeypatch):
    stop = ServiceUnreachable("dynamodb", "down")

    def boom(*a, **k):
        raise stop

    monkeypatch.setattr(search_cache, "get_cached", boom)
    monkeypatch.setattr(search_cache, "cache_result", boom)
    with pytest.raises(ServiceUnreachable):
        ls._cache_get("s", "http://a.example/")
    with pytest.raises(ServiceUnreachable):
        ls._cache_put("s", "http://a.example/", "v", 1)
    monkeypatch.setattr(ls, "_flagged", boom)
    with pytest.raises(ServiceUnreachable):
        ls.flagged(["http://a.example/"])


def test_link_safety_ordinary_error_still_fails_safe(monkeypatch):
    monkeypatch.setattr(search_cache, "get_cached", MagicMock(side_effect=OSError("x")))
    assert ls._cache_get("s", "u") is None


# ---- url_registry ------------------------------------------------------------------------


def test_should_fetch_content_passes_stop(monkeypatch):
    def boom(url):
        raise ServiceUnreachable("dynamodb", "down")

    monkeypatch.setattr(reg, "decide", boom)
    with pytest.raises(ServiceUnreachable):
        reg.should_fetch_content("https://a.example/x")


def test_should_fetch_content_ordinary_error_fails_open(monkeypatch):
    monkeypatch.setattr(reg, "decide", MagicMock(side_effect=ValueError("x")))
    assert reg.should_fetch_content("https://a.example/x") is True


def test_denylist_read_stop_passes_decide(monkeypatch):
    """is_domain_excluded counts the read failure; the stop it raises is not turned into a defer."""
    table = MagicMock()
    table.get_item.side_effect = OSError("down")
    monkeypatch.setattr(reg, "_table", lambda: table)

    def stop(op, e):
        raise ServiceUnreachable("dynamodb", op)

    monkeypatch.setattr(reg.service_outage, "dynamodb_failed", stop)
    with pytest.raises(ServiceUnreachable):
        reg.decide("https://a.example/x")


# ---- url_hygiene -------------------------------------------------------------------------


def test_url_hygiene_safe_get_passes_stop(monkeypatch):
    monkeypatch.setattr(
        uh,
        "_vet_fetch_target",
        lambda u: (u, "a.example", ["93.184.216.34"], uh.HOST_OK),
    )

    def boom(*a, **k):
        raise ServiceUnreachable("dynamodb", "down")

    monkeypatch.setattr(uh, "_pinned_get", boom)
    with pytest.raises(ServiceUnreachable):
        uh.safe_get("https://a.example/x")


def test_url_hygiene_safe_get_ordinary_error_is_none(monkeypatch):
    monkeypatch.setattr(
        uh,
        "_vet_fetch_target",
        lambda u: (u, "a.example", ["93.184.216.34"], uh.HOST_OK),
    )
    monkeypatch.setattr(uh, "_pinned_get", MagicMock(side_effect=OSError("x")))
    assert uh.safe_get("https://a.example/x") is None


def test_record_pinned_fetch_passes_stop(monkeypatch):
    import src.utils.fetch_provenance as fp

    def boom(**k):
        raise ServiceUnreachable("dynamodb", "down")

    monkeypatch.setattr(fp, "record_fetch_event", boom)
    with pytest.raises(ServiceUnreachable):
        uh._record_pinned_fetch("https://a.example/x", 200, None)


# ---- url_fetch: the claim is given back --------------------------------------------------


def _claimed(monkeypatch):
    monkeypatch.setattr(ls, "is_flagged", lambda *a, **k: False)
    monkeypatch.setattr(reg, "decide", lambda u: (reg.GO, None))
    monkeypatch.setattr(reg, "claim", lambda u: True)
    release = MagicMock(return_value=True)
    monkeypatch.setattr(reg, "release", release)
    return release


def test_fetch_error_after_claim_releases_and_defers(monkeypatch):
    release = _claimed(monkeypatch)
    monkeypatch.setattr(uf, "_do_fetch", MagicMock(side_effect=ValueError("boom")))
    warned = MagicMock()
    monkeypatch.setattr(uf, "observe_warn_counted", warned)
    r = uf.fetch("https://a.example/page")
    assert r.source == uf.DEFERRED
    release.assert_called_once_with("https://a.example/page")
    args, kw = warned.call_args
    assert args[:2] == ("url_fetch", "fetch_failed")
    assert kw["key"] == ("ValueError",) and kw["note"]


def test_fetch_stop_after_claim_releases_and_propagates(monkeypatch):
    release = _claimed(monkeypatch)
    monkeypatch.setattr(
        uf, "_do_fetch", MagicMock(side_effect=ServiceUnreachable("dynamodb", "down"))
    )
    with pytest.raises(ServiceUnreachable):
        uf.fetch("https://a.example/page")
    release.assert_called_once_with("https://a.example/page")


def test_fetch_success_does_not_release(monkeypatch):
    release = _claimed(monkeypatch)
    ok = uf.FetchResult(url="https://a.example/page", source=uf.LIVE, content="x")
    monkeypatch.setattr(uf, "_do_fetch", MagicMock(return_value=ok))
    assert uf.fetch("https://a.example/page") is ok
    release.assert_not_called()


def test_lost_claim_is_not_released(monkeypatch):
    """A claim another task holds is never given back by us."""
    release = _claimed(monkeypatch)
    monkeypatch.setattr(reg, "claim", lambda u: False)
    assert uf.fetch("https://a.example/page").detail == "claim lost"
    release.assert_not_called()


def test_release_failure_never_masks_the_stop(monkeypatch):
    _claimed(monkeypatch)
    monkeypatch.setattr(reg, "release", MagicMock(side_effect=OSError("ddb down")))
    warned = MagicMock()
    monkeypatch.setattr(uf, "observe_warn_counted", warned)
    monkeypatch.setattr(
        uf, "_do_fetch", MagicMock(side_effect=ServiceUnreachable("dynamodb", "down"))
    )
    with pytest.raises(ServiceUnreachable):
        uf.fetch("https://a.example/page")
    assert warned.call_args[0][:2] == ("url_fetch", "release_failed")
    assert warned.call_args[1]["note"]


def test_release_failure_after_an_error_still_defers(monkeypatch):
    _claimed(monkeypatch)
    monkeypatch.setattr(reg, "release", MagicMock(side_effect=OSError("ddb down")))
    monkeypatch.setattr(uf, "observe_warn_counted", MagicMock())
    monkeypatch.setattr(uf, "_do_fetch", MagicMock(side_effect=ValueError("boom")))
    assert uf.fetch("https://a.example/page").source == uf.DEFERRED


def test_error_detail_masks_credentials(monkeypatch):
    _claimed(monkeypatch)
    monkeypatch.setattr(uf, "observe_warn_counted", MagicMock())
    monkeypatch.setattr(
        uf,
        "_do_fetch",
        MagicMock(side_effect=ValueError("GET https://h/p?token=SECRET123\nx failed")),
    )
    r = uf.fetch("https://a.example/page")
    assert "SECRET123" not in r.detail and "\n" not in r.detail

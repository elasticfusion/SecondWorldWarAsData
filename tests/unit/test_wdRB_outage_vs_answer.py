"""RB: a definite answer is not an outage (archive.org 404, Wikimedia 400/414, NARA 400, NOAA
400/404, bad hostnames), and a failure alerts once (nickname table, html sanitizer)."""

import threading
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

import pytest

from src.dedup import unit_key
from src.enrichment import bibliography_resolver as br
from src.enrichment import document_link as dl
from src.enrichment import noaa_weather as nw
from src.extraction import supplemental_search as ss
from src.utils import html_safety, service_outage, url_hygiene as uh
from src.utils import wikimedia_client as WC
from src.utils.observe import reset_counted_warnings
from src.utils.search_cache import TRANSIENT


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    reset_counted_warnings()
    service_outage.reset()
    nw.reset_run_state()
    br.reset_nara_run_state()
    html_safety.reset_state()
    unit_key.reset_nickname_state()
    dl.reset_budget()
    monkeypatch.setattr(nw, "_rate_limit", lambda: None)
    yield
    reset_counted_warnings()
    service_outage.reset()
    nw.reset_run_state()
    br.reset_nara_run_state()
    html_safety.reset_state()
    unit_key.reset_nickname_state()


# ---- 1. archive.org metadata: {} for a definite 404, None for an outage ----


def _archive(monkeypatch, status):
    resp = SimpleNamespace(status_code=status, json=lambda: {})
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch", lambda *a, **k: resp
    )
    return ss._fetch_archive_metadata("ident")


@pytest.mark.parametrize("status", [404, 410])
def test_archive_missing_item_is_an_empty_answer(monkeypatch, status):
    with service_outage.watch() as outages:
        assert _archive(monkeypatch, status) == {}
    assert not outages


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_archive_refusal_or_outage_is_none_and_an_outage(monkeypatch, status):
    with service_outage.watch() as outages:
        assert _archive(monkeypatch, status) is None
    assert outages


def test_document_link_missing_item_is_no_document_and_outage_is_unchecked(monkeypatch):
    page = "https://archive.org/details/gone"
    monkeypatch.setattr(
        "src.extraction.supplemental_search.fetch_archive_org_metadata", lambda i: {}
    )
    assert dl._site_candidates(page) == []
    monkeypatch.setattr(
        "src.extraction.supplemental_search.fetch_archive_org_metadata", lambda i: None
    )
    with pytest.raises(dl._Unchecked):
        dl._site_candidates(page)


# ---- 2. wikimedia ----


def _wiki(monkeypatch, status):
    monkeypatch.setattr(
        WC,
        "wikimedia_get",
        lambda *a, **k: SimpleNamespace(status_code=status, json=lambda: {}),
    )


@pytest.mark.parametrize("status", [400, 414])
def test_wikimedia_bad_subject_is_none_and_counted(monkeypatch, status):
    _wiki(monkeypatch, status)
    warn = MagicMock()
    monkeypatch.setattr("src.utils.observe.observe_warn_counted", warn)
    assert WC.wikimedia_json_or_transient("p", "https://x", {}, "Some Subject") is None
    assert warn.call_args.kwargs["subject"] == "Some Subject"


def test_wikimedia_401_stays_transient(monkeypatch):
    _wiki(monkeypatch, 401)
    assert WC.wikimedia_json_or_transient("p", "https://x", {}, "s") is TRANSIENT
    assert "wikimedia" in service_outage.this_run()["failed"]


# ---- 3. NARA 400 / auth breaker ----


def _nara(monkeypatch, status):
    monkeypatch.setattr(br, "_nara_rate_limit", lambda: None)
    session = MagicMock()
    session.request.return_value = SimpleNamespace(
        status_code=status,
        headers={"Content-Type": "application/json"},
        json=lambda: {},
    )
    monkeypatch.setattr(br, "get_session", lambda: session)
    store = {}
    monkeypatch.setattr(
        "src.utils.search_cache.get_cached", lambda ns, q: store.get((ns, q))
    )
    monkeypatch.setattr(
        "src.utils.search_cache.cache_result",
        lambda ns, q, v, **k: store.__setitem__((ns, q), v if v else "NOT_FOUND"),
    )
    return session, store


def test_nara_400_is_not_cached_not_re_asked_this_run_and_never_not_found(monkeypatch):
    # owner Q10 (2026-12-06): an invalid query is not cached; it is held for this run only and
    # reported for review
    session, store = _nara(monkeypatch, 400)
    assert br._search_nara("Bad Query", "key", MagicMock(), "v") is None
    assert br._search_nara("Bad Query", "key", MagicMock(), "v") is None
    assert session.request.call_count == 1  # not re-asked in this run
    assert not store  # nothing cached: no invalid marker, no not_found evidence
    br.reset_nara_run_state()
    br._search_nara("Bad Query", "key", MagicMock(), "v")
    assert session.request.call_count == 2  # a later run asks again


def test_nara_auth_refusal_stops_calls_for_the_run(monkeypatch):
    session, _ = _nara(monkeypatch, 401)
    err = MagicMock()
    monkeypatch.setattr(br, "observe_error", err)
    with service_outage.watch() as outages:
        assert br._search_nara("One", "key", MagicMock(), "v") is None
        assert br._search_nara("Two", "key", MagicMock(), "v") is None
    assert session.request.call_count == 1
    assert err.call_count == 1
    assert outages  # the skipped citation is an outage, not "not found"
    br.reset_nara_run_state()
    br._search_nara("Three", "key", MagicMock(), "v")
    assert session.request.call_count == 2


# ---- 4. NOAA ----


def _noaa(monkeypatch, status):
    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch",
        lambda *a, **k: SimpleNamespace(status_code=status, json=lambda: {}),
    )


@pytest.mark.parametrize("status", [400, 404])
def test_noaa_400_404_are_answers_and_never_open_the_breaker(monkeypatch, status):
    _noaa(monkeypatch, status)
    for _ in range(nw.BREAKER_AFTER + 2):
        assert nw._get("data", "t", {}) is None
    assert nw.halted() is None
    assert not service_outage.this_run()["failed"]


def test_noaa_400_404_do_not_reset_the_failure_streak(monkeypatch):
    _noaa(monkeypatch, 503)
    nw._get("data", "t", {})
    _noaa(monkeypatch, 404)
    nw._get("data", "t", {})
    assert nw._fail_streak == 1


def test_noaa_reset_run_state_closes_the_breaker(monkeypatch):
    _noaa(monkeypatch, 401)
    monkeypatch.setattr(nw, "observe_error", MagicMock())
    nw._get("data", "t", {})
    assert nw.halted() == "auth"
    nw.reset_run_state()
    assert nw.halted() is None and nw._fail_streak == 0


def test_noaa_200_that_is_not_json_is_an_outage(monkeypatch):
    """A 200 maintenance/proxy page is TRANSIENT and counts toward the breaker, never an answer."""
    from src.utils.search_cache import TRANSIENT

    def bad():
        raise ValueError("not json")

    monkeypatch.setattr(
        "src.utils.fetch_provenance.recorded_fetch",
        lambda *a, **k: SimpleNamespace(status_code=200, json=bad),
    )
    assert nw._get("data", "t", {}) is TRANSIENT
    assert nw._fail_streak == 1


# ---- 5. unit_key latch ----


def test_nickname_failure_alerts_once_but_keeps_raising(tmp_path, monkeypatch):
    err = MagicMock()
    monkeypatch.setattr("src.utils.observe.observe_error", err)
    monkeypatch.setenv("UNIT_NICKNAMES_PATH", str(tmp_path / "missing.yaml"))
    for _ in range(3):
        with pytest.raises(unit_key.NicknameTableError):
            unit_key.resolve_nickname("Screaming Eagles")
    assert err.call_count == 1


def test_nickname_alert_rearms_after_a_good_read(tmp_path, monkeypatch):
    err = MagicMock()
    monkeypatch.setattr("src.utils.observe.observe_error", err)
    p = tmp_path / "n.yaml"
    with pytest.raises(unit_key.NicknameTableError):
        unit_key._load_nicknames(str(p))
    p.write_text("nicknames:\n  Foo: 1st Infantry Division\n")
    unit_key._load_nicknames(str(p))
    p.unlink()
    unit_key._load_nicknames.cache_clear()
    with pytest.raises(unit_key.NicknameTableError):
        unit_key._load_nicknames(str(p))
    assert err.call_count == 2


def test_enrich_biographies_link_reraises_a_nickname_table_error(monkeypatch, tmp_path):
    from src.extraction import enrich_biographies as eb

    def boom(name, **k):
        raise unit_key.NicknameTableError("x")

    monkeypatch.setattr(unit_key, "derive_unit_key", boom)
    with pytest.raises(unit_key.NicknameTableError):
        eb._find_group_file("101st Airborne", {"x": "y.json"}, tmp_path)


# ---- 6. resolve_host ----


def test_overlong_idna_label_is_blocked_not_transient():
    ips, verdict = uh.resolve_host("a" * 70 + ".example.com")
    assert ips is None and verdict == uh.HOST_BLOCKED


def test_value_error_is_blocked_and_oserror_stays_transient(monkeypatch):
    for exc, want in (
        (UnicodeError("x"), uh.HOST_BLOCKED),
        (ValueError("x"), uh.HOST_BLOCKED),
        (OSError("x"), uh.HOST_TRANSIENT),
    ):
        monkeypatch.setattr("socket.getaddrinfo", mock.Mock(side_effect=exc))
        assert uh.resolve_host("example.com") == (None, want)


# ---- 7. html_safety ----


def _proc(code, err="boom"):
    return mock.Mock(returncode=code, stderr=err, stdout="")


def test_a_page_that_crashes_the_sanitizer_is_page_level_not_install_nh3():
    with (
        mock.patch.object(
            html_safety.subprocess, "run", return_value=_proc(101, "panic")
        ),
        mock.patch("src.utils.observe.observe_error") as err,
        mock.patch("src.utils.observe.observe_warn_counted") as warn,
    ):
        with pytest.raises(html_safety.PageTooComplex):
            html_safety.strip_active_content("<p>x</p>")
    err.assert_not_called()
    assert warn.call_args.args[1] == "page_crashed_sanitizer"


def test_a_page_crash_does_not_hide_a_later_not_runnable_alert():
    with (
        mock.patch.object(html_safety.subprocess, "run", return_value=_proc(101)),
        mock.patch("src.utils.observe.observe_error") as err,
        mock.patch("src.utils.observe.observe_warn_counted"),
    ):
        with pytest.raises(html_safety.PageTooComplex):
            html_safety.strip_active_content("<p>x</p>")
    with (
        mock.patch.object(
            html_safety.subprocess,
            "run",
            return_value=_proc(html_safety.NOT_RUNNABLE_EXIT),
        ),
        mock.patch("src.utils.observe.observe_error") as err2,
    ):
        with pytest.raises(html_safety.SanitizerFailed):
            html_safety.strip_active_content("<p>x</p>")
    assert err2.call_count == 1 and err.call_count == 0


def test_not_runnable_alerts_once_across_threads():
    barrier = threading.Barrier(8)

    def work():
        barrier.wait()
        with pytest.raises(html_safety.SanitizerFailed):
            html_safety.strip_active_content("<p>x</p>")

    with (
        mock.patch.object(
            html_safety.subprocess,
            "run",
            return_value=_proc(html_safety.NOT_RUNNABLE_EXIT),
        ),
        mock.patch("src.utils.observe.observe_error") as err,
    ):
        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    assert err.call_count == 1


def test_a_missing_nh3_exits_with_the_not_runnable_code(monkeypatch):
    monkeypatch.setattr(
        html_safety,
        "_WORKER",
        html_safety._WORKER.replace("import nh3", "import no_such_mod_xyz"),
    )
    with pytest.raises(html_safety.SanitizerFailed):
        html_safety._clean("<p>x</p>")

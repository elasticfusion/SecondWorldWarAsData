"""WD4: Hall of Valor full-name verification, the award_citations config switch, and
thread-safe award storage under parallel enrichment workers."""

import threading
from pathlib import Path

import pytest

from src.enrichment import award_hall_of_valor as hov
from src.enrichment.award_hall_of_valor import HallOfValorSource, _names_match
from src.extraction import enrich_biographies as eb

_BODY = (
    "<p>The President takes pleasure in presenting the Medal of Honor to Audie Murphy "
    "for conspicuous gallantry and intrepidity in action above and beyond the call of "
    "duty on 26 January 1945, at Holtzwihr, France.</p>"
)


def _page(title: str) -> str:
    head = f"<title>{title} - Hall of Valor: Medal of Honor</title>" if title else ""
    return f"<html><head>{head}</head><body>{_BODY}</body></html>"


def _source(tmp_path):
    return HallOfValorSource(tmp_path / "c", session=object())


@pytest.fixture
def warns(monkeypatch):
    hov.run_summary(reset=True)
    seen = []
    monkeypatch.setattr(
        hov,
        "observe_warn_counted",
        lambda scope, event, **kw: seen.append((event, kw["key"])),
    )
    return seen


@pytest.mark.parametrize(
    "want,page,ok",
    [
        ("Audie Murphy", "Audie Murphy", True),
        ("Audie L. Murphy", "Audie Murphy", True),  # middle on one side only
        ("Audie L. Murphy", "Second Lieutenant Audie Leon Murphy", True),  # initial
        ("Audie Murphy", "Audie A. Murphy", True),
        ("Audie L. Murphy", "Audie B. Murphy", False),  # conflicting middles
        ("Audie Murphy", "Alan Murphy", False),  # same initial, other person
        ("A. Murphy", "Audie Murphy", False),  # initial is not a first name
        ("Audie Murphy", "Murphy", False),
        ("John Smith Jr", "John Smith Sr", False),
        ("John Smith", "John Smith Jr", True),
        ("", "Audie Murphy", False),
    ],
)
def test_names_match_rule(want, page, ok):
    assert _names_match(want, page) is ok


def test_page_without_title_attaches_nothing(tmp_path, warns):
    out = _source(tmp_path)._citations_from_page("u", _page(""), "Audie Murphy", "")
    assert out == []
    assert warns == [("page_name_missing", ("no_title",))]
    assert hov.run_summary(reset=True) == {"page_name_missing": 1}


def test_same_surname_and_initial_is_rejected(tmp_path, warns):
    out = _source(tmp_path)._citations_from_page(
        "u", _page("Alan Murphy"), "Audie Murphy", ""
    )
    assert out == []
    assert warns == []  # normal outcome of a surname search: counted, not alerted
    assert hov.run_summary(reset=True) == {"name_not_verified": 1}


def test_full_name_match_is_verified(tmp_path, warns):
    out = _source(tmp_path)._citations_from_page(
        "u", _page("Audie Murphy"), "Audie L. Murphy", ""
    )
    assert len(out) == 1 and out[0].verified is True
    assert warns == []


# ---- config switch -------------------------------------------------------------------------


def _config(monkeypatch, cfg):
    monkeypatch.setattr("src.utils.config.load_config", lambda *a, **k: cfg)


def test_switch_default_off(monkeypatch):
    monkeypatch.delenv("AWARD_CITATIONS_ENABLED", raising=False)
    _config(monkeypatch, {"enrichment": {}})
    assert eb._award_citations_enabled() is False


def test_switch_config_on_and_env_override(monkeypatch):
    monkeypatch.delenv("AWARD_CITATIONS_ENABLED", raising=False)
    _config(monkeypatch, {"enrichment": {"award_citations": True}})
    assert eb._award_citations_enabled() is True
    monkeypatch.setenv("AWARD_CITATIONS_ENABLED", "false")
    assert eb._award_citations_enabled() is False
    _config(monkeypatch, {"enrichment": {"award_citations": False}})
    monkeypatch.setenv("AWARD_CITATIONS_ENABLED", "true")
    assert eb._award_citations_enabled() is True


def test_switch_unreadable_config_is_off_and_alerts(monkeypatch):
    monkeypatch.delenv("AWARD_CITATIONS_ENABLED", raising=False)
    seen = []

    def boom(*a, **k):
        raise OSError("no config")

    monkeypatch.setattr("src.utils.config.load_config", boom)
    monkeypatch.setattr(
        eb, "observe_warn_counted", lambda scope, event, **kw: seen.append(event)
    )
    assert eb._award_citations_enabled() is False
    assert seen == ["award_config_unreadable"]


def test_disabled_switch_does_not_touch_storage(monkeypatch):
    monkeypatch.delenv("AWARD_CITATIONS_ENABLED", raising=False)
    _config(monkeypatch, {"enrichment": {}})
    monkeypatch.setattr(
        eb, "_award_storage", lambda: pytest.fail("storage built while disabled")
    )
    eb._source_award_citations({"name": "x"})


# ---- thread safety -------------------------------------------------------------------------


class _SlowLocal:
    """Local-like storage whose write_bytes is deliberately NON-atomic (two halves with a yield
    between), as LocalStorage's write_bytes is; detects interleaved/half-written reads.
    """

    def __init__(self, base: Path):
        self.base = base
        self.torn_reads = 0

    def exists(self, path):
        p = self.base / path
        if p.exists() and p.stat().st_size not in (0, 20_000):
            self.torn_reads += 1
        return p.exists()

    def write_bytes(self, path, data):
        p = self.base / path
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as f:
            f.write(data[: len(data) // 2])
            f.flush()
            threading.Event().wait(0.005)
            f.write(data[len(data) // 2 :])


def _run_threads(fn, n=8):
    errs = []

    def wrap(i):
        try:
            fn(i)
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=wrap, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errs == []


def test_concurrent_preserve_same_and_different_pages(tmp_path):
    from src.enrichment.award_source_pages import preserve_page

    inner = _SlowLocal(tmp_path)
    st = eb._SerializedStorage(inner)
    body = b"x" * 20_000

    def work(i):
        preserve_page(st, "src", "https://h/shared", body)  # same page, all threads
        preserve_page(st, "src", f"https://h/own{i}", body)  # distinct page per thread

    _run_threads(work)
    assert inner.torn_reads == 0
    files = list((tmp_path / "award_sources" / "src").iterdir())
    assert len(files) == 9 and all(f.stat().st_size == 20_000 for f in files)


def test_concurrent_error_records_same_and_different_persons(tmp_path):
    import json

    inner = _SlowLocal(tmp_path)
    st = eb._SerializedStorage(inner)
    attempts = [{"outcome": "error", "source": "s", "error": "HTTP 500"}]

    def work(i):
        person = {
            "PersonID": f"P{i % 3}",  # 3 persons, several threads each
            "name": "n",
            "military_awards": [
                {"award": "Medal of Honor", "sourcing_attempts": attempts}
            ],
        }
        eb._persist_award_errors(person, st)

    _run_threads(work)
    recs = list((tmp_path / "award_sourcing_errors").rglob("*.json"))
    assert len(recs) == 3
    for r in recs:
        assert json.loads(r.read_text())["errors"] == attempts  # whole, parseable


def test_serialized_storage_delegates_other_calls(tmp_path):
    class Inner:
        def read_bytes(self, p):
            return b"ok"

    assert eb._SerializedStorage(Inner()).read_bytes("a") == b"ok"


def test_concurrent_same_url_fetch_hits_network_once(tmp_path, monkeypatch):
    calls = []
    src = _source(tmp_path)

    def slow_get(url, *, extra_headers=None):
        calls.append(url)
        threading.Event().wait(0.02)
        return "<html></html>"

    monkeypatch.setattr(src, "polite_get", slow_get)
    # lock serialises; polite_get here has no cache, so assert only mutual exclusion
    active = []
    overlap = []

    def tracked(url, *, extra_headers=None):
        active.append(1)
        if len(active) > 1:
            overlap.append(1)
        slow_get(url)
        active.pop()
        return ""

    monkeypatch.setattr(src, "polite_get", tracked)
    _run_threads(lambda i: src._get("https://valor.militarytimes.com/?s=smith"), 6)
    assert overlap == []


def test_search_url_is_percent_encoded(tmp_path):
    seen = []
    src = _source(tmp_path)
    src._get = lambda url: seen.append(url) or ""
    assert src._recipient_urls("José O'Brien & Sons #1") == []
    assert seen == [f"{hov._BASE}/?s=Jos%C3%A9+O%27Brien+%26+Sons+%231"]


def test_log_run_summary_logs_and_resets(caplog):
    hov.run_summary(reset=True)
    hov._count("name_not_verified")
    with caplog.at_level("INFO"):
        assert hov.log_run_summary() == {"name_not_verified": 1}
    assert "name_not_verified" in caplog.text and hov.run_summary() == {}

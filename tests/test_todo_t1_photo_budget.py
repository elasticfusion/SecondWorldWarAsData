"""TODO 1954 [G1]: ``find_photos`` checks the entity's budget BEFORE the Grok text prefilter
(that prefilter is a Grok call too): a spent budget makes no Grok call at all."""

from src.enrichment import web_photos as wp


class _Grok:
    def __getattr__(self, name):  # any Grok use is a failure of the test
        raise AssertionError(f"Grok used: {name}")


SUBJECT = wp.Subject(
    entity_key="person#01ARZ3NDEKTSV4RRFFQ69G5FAV",
    text_context="Gen. Smith",
    subject="Gen. Smith",
    what_counts="a portrait",
)
RESULTS = [{"url": "https://example.org/a.jpg", "title": "Smith", "page_url": "p"}]


def _trap(monkeypatch):
    calls = []
    monkeypatch.setattr(
        wp, "_prefilter", lambda *a, **k: calls.append("prefilter") or []
    )
    monkeypatch.setattr(wp, "_check", lambda *a, **k: calls.append("check"))
    return calls


def test_spent_budget_makes_no_prefilter_or_check_call(monkeypatch):
    calls = _trap(monkeypatch)
    b = wp.Budget(0)
    assert b.spent()
    assert wp.find_photos(RESULTS, SUBJECT, _Grok(), [], 3, budget=b) == []
    assert calls == []


def test_budget_spent_by_earlier_queries_makes_no_prefilter_call(monkeypatch):
    calls = _trap(monkeypatch)
    b = wp.Budget(1)
    b.spend()
    assert wp.find_photos(RESULTS, SUBJECT, _Grok(), [], 3, budget=b) == []
    assert calls == []


def test_unspent_budget_does_reach_the_prefilter(monkeypatch):
    calls = _trap(monkeypatch)
    monkeypatch.setattr(wp, "_fresh", lambda *a, **k: list(RESULTS))
    assert wp.find_photos(RESULTS, SUBJECT, object(), [], 3, budget=wp.Budget(2)) == []
    assert calls == ["prefilter"]

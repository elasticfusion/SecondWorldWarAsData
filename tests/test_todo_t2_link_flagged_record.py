"""TODO 3702: a flagged link is recorded as ``link_flagged_v1`` (10 years: threats, when, where seen,
"Advisory provided by Google") and alerted once."""

import json

from src.utils import link_safety, search_cache

BAD = "https://malware.example.com/payload"


def test_flagging_writes_the_link_flagged_v1_record_with_its_fields(monkeypatch):
    puts, alerts = [], []
    real_put = search_cache.cache_result

    def spy(source, query, value, **kw):
        puts.append((source, query, kw))
        return real_put(source, query, value, **kw)

    monkeypatch.setattr(search_cache, "cache_result", spy)
    monkeypatch.setattr(link_safety, "_alert", lambda rec: alerts.append(rec))

    record = link_safety._flag(BAD, ["SOCIAL_ENGINEERING", "MALWARE"], "book/ch1")

    flagged_puts = [p for p in puts if p[0] == "link_flagged_v1"]
    assert len(flagged_puts) == 1
    assert flagged_puts[0][1] == BAD
    assert flagged_puts[0][2]["positive_days"] == 3650  # 10 years

    stored = json.loads(search_cache.get_cached("link_flagged_v1", BAD))
    assert stored == record
    assert stored["url"] == BAD
    assert stored["threats"] == ["MALWARE", "SOCIAL_ENGINEERING"]  # sorted
    assert stored["provider"] == link_safety.PROVIDER
    assert stored["advisory"] == link_safety.ADVISORY
    assert "Advisory provided by Google" in stored["advisory"]
    assert stored["seen_in"] == ["book/ch1"]
    assert stored["flagged_at"]
    assert alerts == [record]  # alerted with the same record


def test_an_operator_allowed_url_is_not_recorded(monkeypatch):
    search_cache.cache_result(link_safety._ALLOWED_SOURCE, BAD, "{}", positive_days=1)
    monkeypatch.setattr(link_safety, "_alert", lambda rec: None)
    assert link_safety._flag(BAD, ["MALWARE"], "x") == {}
    assert search_cache.get_cached("link_flagged_v1", BAD) is None

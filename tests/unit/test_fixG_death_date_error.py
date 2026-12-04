"""A Grok error in the death-date lookup is never stored as a copyright answer."""

import pytest

from src.extraction import supplemental_advanced as sa
from src.grok_client import BatchModeCollecting

CITATION = {"author": ["A. Writer"], "publication_date": "1950", "type": "book"}
CONFIG = {"determine_copyright": True}


class Client:
    model = "grok-test"

    def __init__(self, answer=None, exc=None):
        self.answer, self.exc = answer, exc

    def extract_json(self, **kw):
        if self.exc:
            raise self.exc
        return self.answer


@pytest.fixture
def warns(monkeypatch):
    seen = []
    monkeypatch.setattr(
        sa, "observe_warn_counted", lambda *a, **k: seen.append((a, k)) or 1
    )
    return seen


def test_error_returns_none():
    assert sa.get_author_death_date("A", Client(exc=RuntimeError("boom"))) is None


@pytest.mark.parametrize("bad", ["text", {"death_date": "soon"}, {}, None, []])
def test_unusable_answer_returns_none(bad):
    assert sa.get_author_death_date("A", Client(answer=bad)) is None


def test_real_unknown_and_dates():
    unk = {"death_date": None, "unknown": True}
    assert sa.get_author_death_date("A", Client(unk)) == "UNKNOWN"
    assert sa.get_author_death_date("A", Client({"death_date": "1960"})) == "1960"
    assert (
        sa.get_author_death_date("A", Client({"death_date": "1960-02-03"}))
        == "1960-02-03"
    )


def test_batch_collecting_propagates():
    with pytest.raises(BatchModeCollecting):
        sa.get_author_death_date("A", Client(exc=BatchModeCollecting()))


def test_error_writes_no_status_and_alerts(warns):
    mat = {"BibliographyID": "B1"}
    assert not sa._enrich_copyright(mat, CITATION, CONFIG, Client(exc=OSError("x")))
    assert not mat.get("copyright_status")
    ((args, kw),) = warns
    assert kw["note"] and kw["author"] == "A. Writer"


def test_real_unknown_is_written_with_its_source(warns):
    mat = {}
    client = Client({"death_date": None, "unknown": True})
    assert sa._enrich_copyright(mat, CITATION, CONFIG, client)
    assert mat["copyright_status"]["author_death_date"] == "UNKNOWN"
    # CHANGED 2026-12-04: a real unknown carries its source, so it is not taken for an old error
    assert mat["copyright_status"]["death_date_source"]["source"] == "grok"
    assert not warns


def test_a_date_is_written_with_provenance(warns):
    mat = {}
    assert sa._enrich_copyright(
        mat, CITATION, CONFIG, Client({"death_date": "1940-01-02"})
    )
    cs = mat["copyright_status"]
    assert cs["author_death_date"] == "1940-01-02"
    src = cs["death_date_source"]
    assert src["source"] == "grok" and src["model"] == "grok-test"
    assert src["asked_at"] and not warns


class Evictable(Client):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.discarded = []

    def discard_cached_completion(self, prompt, **kw):
        self.discarded.append((prompt, kw))
        return True


def test_alert_is_keyed_on_error_type_not_author(monkeypatch):
    from src.utils import observe

    observe.reset_counted_warnings()
    warned = []
    monkeypatch.setattr(observe, "observe_warn", lambda *a, **k: warned.append(k))
    for i in range(50):
        sa.get_author_death_date(f"Author {i}", Client(exc=OSError("down")))
    assert len(warned) == 3  # counts 1, 25, 50 of ONE key, not 50 alerts
    assert warned[0]["author"] == "Author 0" and warned[0]["reason"] == "OSError"
    sa.get_author_death_date("Z", Client(exc=ValueError("x")))
    assert len(warned) == 4  # a different error type is its own key
    observe.reset_counted_warnings()


@pytest.mark.parametrize("bad", [{"foo": 1}, {"death_date": "1995-03"}])
def test_unusable_answer_is_evicted_from_the_cache(bad, warns):
    client = Evictable(answer=bad)
    assert sa.get_author_death_date("A", client) is None
    ((prompt, kw),) = client.discarded
    assert "A" in prompt and kw["cache_type"] == "supplemental_advanced"
    assert warns[0][1]["reason"] == "unusable_answer"


def test_usable_answers_and_errors_are_not_evicted(warns):
    for client in (
        Evictable({"death_date": "1960"}),
        Evictable({"death_date": None, "unknown": True}),
        Evictable(exc=OSError("x")),
    ):
        sa.get_author_death_date("A", client)
        assert not client.discarded


def test_eviction_failure_does_not_break_the_lookup(warns):
    class Boom(Evictable):
        def discard_cached_completion(self, *a, **k):
            raise RuntimeError("cache down")

    assert sa.get_author_death_date("A", Boom(answer={"foo": 1})) is None


def test_the_discard_key_is_the_key_extract_json_cached_under():
    """extract_json -> chat_completion caches under _make_cache_key(prompt, temp, model, '')."""
    from src.grok_client import GrokClient

    cache = {}

    class C:
        def _get_cache(self, t):
            return cache

        def _get_model(self, t):
            return "m"

        _make_cache_key = GrokClient._make_cache_key
        model = "m"

    c = C()
    key = c._make_cache_key("p", sa._DEATH_PROMPT_TEMPERATURE, "m", "")
    cache[key] = '{"foo": 1}'
    assert GrokClient.discard_cached_completion(
        c, "p", temperature=sa._DEATH_PROMPT_TEMPERATURE, cache_type="x"
    )
    assert not cache


def test_grokipedia_has_a_what_to_check_entry():
    from src.utils import service_outage

    assert "grokipedia.com" in service_outage._CHECK["grokipedia"]
    assert "NAT" in service_outage._CHECK["grokipedia"]


@pytest.mark.parametrize("literal", ["UNKNOWN", "unknown", " Unknown "])
def test_literal_unknown_string_is_the_real_unknown_and_not_evicted(literal, warns):
    client = Evictable({"death_date": literal})
    assert sa.get_author_death_date("A", client) == "UNKNOWN"
    assert not client.discarded and warns == []

"""Finding 9: a translation answer is validated; a bad one is neither kept nor cached."""

import pytest

from src.ingestion import translation as t

GERMAN = "Die Division wurde an der Küste eingesetzt und griff den Feind an. " * 4
GOOD = "The division was committed on the coast and attacked the enemy. " * 4


class ScriptedGrok:
    """Answers from a script; remembers what it was asked and what was discarded."""

    def __init__(self, answers, detect="German"):
        self.answers = list(answers)
        self.detect = detect
        self.calls = []
        self.discarded = []

    def chat_completion(
        self,
        prompt,
        system_prompt=None,
        temperature=0.1,
        use_cache=True,
        cache_type="x",
    ):
        self.calls.append((prompt, temperature, use_cache))
        if "Identify the PRIMARY language" in prompt:
            return self.detect
        return self.answers.pop(0) if self.answers else GOOD

    def discard_cached_completion(
        self, prompt, system_prompt=None, temperature=0.1, cache_type="x"
    ):
        self.discarded.append((prompt, temperature))


class FinishGrok(ScriptedGrok):
    """Also reports finish_reason and honours ``accept`` (the GrokClient method): an answer is
    "cached" (``self.cached``) only when ``accept`` approves it."""

    def __init__(self, answers, detect="German"):
        super().__init__(answers, detect)
        self.finishes = []
        self.cached = []

    def chat_completion_with_finish(
        self,
        prompt,
        system_prompt=None,
        temperature=0.1,
        use_cache=True,
        cache_type="x",
        accept=None,
    ):
        text = self.chat_completion(prompt, system_prompt, temperature, use_cache)
        finish = self.finishes.pop(0) if self.finishes else "stop"
        if use_cache and finish != "length" and (accept is None or accept(text)):
            self.cached.append((temperature, text))
        return text, finish


@pytest.fixture
def alerts(monkeypatch):
    seen = {"error": []}
    monkeypatch.setattr(
        t, "observe_error", lambda *a, **k: seen["error"].append((a, k))
    )
    return seen


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "Too short.",
        "I'm sorry, but I can't help with translating this text. " * 3,
    ],
)
def test_bad_answer_is_rejected_and_retry_succeeds(bad, alerts):
    g = ScriptedGrok([bad, GOOD])
    assert t.translate_markdown(GERMAN, "German", g) == GOOD.strip()
    assert g.calls[1][1] != g.calls[0][1]  # the retry has its own cache key
    assert g.calls[1][2] is True  # and is cached like any answer (no paying twice)
    assert (
        len(g.discarded) == 1
    )  # a client that cached the bad answer is told to drop it
    assert not alerts["error"]


def test_rejected_answer_is_never_cached_and_passing_retry_is(alerts):
    g = FinishGrok(["Too short.", GOOD])
    assert t.translate_markdown(GERMAN, "German", g) == GOOD.strip()
    assert g.cached == [(t._RETRY_TEMPERATURE, GOOD)]  # only the good retry
    assert not g.discarded  # nothing written, so nothing to discard
    assert g.calls[1][2] is True


def test_cached_rejected_answer_is_discarded(alerts):
    g = FinishGrok(["Too short.", GOOD])
    g.finishes = ["cached", "stop"]  # an old bad answer served from the cache
    assert t.translate_markdown(GERMAN, "German", g) == GOOD.strip()
    assert len(g.discarded) == 1


def test_truncated_answer_is_rejected(alerts):
    g = FinishGrok([GOOD, GOOD])
    g.finishes = ["length", "stop"]
    assert t.translate_markdown(GERMAN, "German", g) == GOOD.strip()
    assert len(g.calls) == 2 and g.cached == [(t._RETRY_TEMPERATURE, GOOD)]


def test_split_fallback_covers_the_whole_chunk(alerts):
    paras = [f"Absatz {i}: " + GERMAN for i in range(4)]
    source = "\n\n".join(paras)

    class Grok(ScriptedGrok):
        def chat_completion(
            self,
            prompt,
            system_prompt=None,
            temperature=0.1,
            use_cache=True,
            cache_type="x",
        ):
            body = prompt.split("Document:\n", 1)[-1]
            self.calls.append((body, temperature, use_cache))
            if all(p in body for p in paras):  # the whole chunk: always refused
                return ""
            return "EN " + body.strip()

    g = Grok([])
    out = t.translate_markdown(source, "German", g)
    for p in paras:
        assert p.strip() in out  # nothing dropped
    assert not alerts["error"]


def test_persistent_failure_alerts_and_raises(alerts):
    g = ScriptedGrok([""] * 100)
    with pytest.raises(t.TranslationRejected):
        t.translate_markdown(GERMAN, "German", g)
    assert alerts["error"] and alerts["error"][0][1]["note"]
    assert len(g.calls) <= 2 * (2 ** (t._MAX_SPLIT_DEPTH + 1))  # bounded cost


def test_failure_raises_so_foreign_text_is_never_promoted(alerts, monkeypatch):
    monkeypatch.setenv("PHASE0_TRANSLATE", "1")
    g = ScriptedGrok([""] * 100)
    with pytest.raises(t.TranslationRejected):
        t.normalize_markdown_to_english(
            GERMAN, grok=g, config={"ingestion": {"translate": True}}
        )
    assert alerts["error"]


@pytest.mark.parametrize("junk", ["Certainly! The language is", "!!!", ""])
def test_detect_language_junk_raises_and_is_not_english(junk, alerts):
    g = ScriptedGrok([], detect=junk)
    with pytest.raises(t.LanguageUndetected):
        t.detect_language(GERMAN, g)
    assert alerts["error"] and "note" in alerts["error"][0][1]
    assert len(g.calls) == 2  # asked again once, bounded


def test_detect_language_junk_never_cached():
    g = FinishGrok([], detect="Certainly! The language is")
    with pytest.raises(t.LanguageUndetected):
        t.detect_language(GERMAN, g)
    assert g.cached == []


def test_detect_language_failure_defers_the_page(alerts):
    g = ScriptedGrok([], detect="no idea")
    with pytest.raises(t.LanguageUndetected):
        t.normalize_pages_to_english(GERMAN, 1, g)


@pytest.mark.parametrize(
    "answer,expected",
    [
        ("german.", "German"),
        ("Serbo-Croatian", "Serbo-Croatian"),
        ("Classical Latin", "Classical Latin"),
        ("old english", "Old English"),
        ("French (Canadian)", "French"),
        ('"Russian"\n\nThe text is Russian.', "Russian"),
    ],
)
def test_detect_language_accepts_multiword_names(answer, expected):
    assert t.detect_language(GERMAN, ScriptedGrok([], detect=answer)) == expected


LETTER = (
    "I cannot go on like this any longer, Mother. Sorry for the silence; the roads are "
    "mud and the guns never stop. "
) * 3


@pytest.mark.parametrize(
    "answer", [LETTER, "Sorry, Mother, " + LETTER, "I can't sleep. " + LETTER]
)
def test_real_translation_starting_like_a_refusal_is_accepted(answer, alerts):
    source = "Ich kann so nicht weitermachen, Mutter. " * 8
    g = ScriptedGrok([answer])
    assert t.translate_markdown(source, "German", g) == answer.strip()
    assert len(g.calls) == 1


def test_short_task_refusal_is_still_rejected():
    refusal = "I'm sorry, but I can't help with translating this text."
    short_source = "Ich kann Ihnen dabei nicht helfen, leider."
    assert t._rejection(refusal, "stop", short_source) == "refusal"
    assert t._rejection("I cannot.", "stop", GERMAN * 5) != ""  # short vs source


def test_capability_check_uses_real_methods_not_mock_attributes():
    from unittest.mock import MagicMock

    m = MagicMock()
    m.chat_completion.return_value = "Hello there."
    assert t._ask(m, "p", "s", 0.1, True) == ("Hello there.", None)
    m.chat_completion_with_finish.assert_not_called()
    f = FinishGrok(["x"])
    assert t._has_method(f, "chat_completion_with_finish")
    assert not t._has_method(ScriptedGrok([]), "chat_completion_with_finish")


def _client(tmp_path, monkeypatch, replies):
    from src.grok_client import GrokClient

    client = GrokClient(cache_dir=tmp_path, api_key="k")
    sent = []

    def fake_call(messages, temperature, model):
        sent.append(temperature)
        text, finish = replies.pop(0)
        return {"choices": [{"message": {"content": text}, "finish_reason": finish}]}

    monkeypatch.setattr(client, "_call_api", fake_call)
    return client, sent


def test_real_client_never_caches_a_rejected_answer(tmp_path, monkeypatch, alerts):
    client, sent = _client(
        tmp_path, monkeypatch, [("Too short.", "stop"), (GOOD, "stop")]
    )
    assert t.translate_markdown(GERMAN, "German", client) == GOOD.strip()
    assert sent == [0.1, t._RETRY_TEMPERATURE]
    # second run: the passing retry is served from the cache; the bad first answer is not
    # (it was never written), so only the first ask goes live again
    client2, sent2 = _client(tmp_path, monkeypatch, [("Too short.", "stop")])
    assert t.translate_markdown(GERMAN, "German", client2) == GOOD.strip()
    assert sent2 == [0.1]


# --- an unnamed language only defers when the WHOLE page/document/section is unknown ---------

QUOTE = "Die Division wurde an der Küste eingesetzt und griff den Feind an. " * 2
ENGLISH_PAGE = (
    "The division crossed the river at dawn and the engineers worked through the night "
    "to bridge the canal while the artillery shelled the far bank. "
) * 3


def _page_english_quote_unknown():
    """Grok judges the whole page English but cannot name the language of the quote."""
    g = ScriptedGrok([])
    g.chat_completion = lambda prompt, *a, **k: (
        "Mixed" if "Küste" in prompt and "division crossed" not in prompt else "English"
    )
    return g


def test_detect_language_not_required_returns_empty_without_alert(alerts):
    g = ScriptedGrok([], detect="Unknown")
    assert t.detect_language(GERMAN, g, required=False) == ""
    assert alerts["error"] == []
    assert len(g.calls) == 2  # still asked again once, bounded


def test_embedded_undetected_run_is_left_unchanged_with_one_keyed_warning(
    alerts, monkeypatch
):
    warns = []
    monkeypatch.setattr(
        t, "observe_warn_counted", lambda *a, **k: warns.append((a, k)) or 1
    )
    text = f"{ENGLISH_PAGE}\n\n{QUOTE}\n\nMore English words follow here."
    g = _page_english_quote_unknown()
    assert t.translate_embedded(text, g) == (text, [])
    assert alerts["error"] == []  # no deferral alert
    assert warns and warns[0][1]["key"] == ("embedded",) and warns[0][1]["note"]


def test_english_page_with_undetected_quote_is_not_deferred(alerts):
    g = _page_english_quote_unknown()
    res = t.normalize_pages_to_english(f"{ENGLISH_PAGE}\n\n{QUOTE}", 1, g)
    assert res.pages[0].translated is False
    assert QUOTE.strip() in res.english_markdown
    assert alerts["error"] == []


def test_long_undetected_section_still_defers_the_document(alerts):
    g = ScriptedGrok([], detect="Unknown")
    with pytest.raises(t.LanguageUndetected):
        t.normalize_to_english(GERMAN, g)
    assert alerts["error"]


def test_short_undetected_section_takes_neighbour_language(alerts, monkeypatch):
    monkeypatch.setattr(t, "observe_warn_counted", lambda *a, **k: 1)
    short = "Zum Schluss."
    answers = {GERMAN.strip(): "German", short: "Unknown"}
    monkeypatch.setattr(
        t,
        "split_markdown_chunks",
        lambda md, max_chars=0: [GERMAN.strip(), short],
    )
    g = ScriptedGrok([])
    g.chat_completion = lambda prompt, *a, **k: next(
        (v for k, v in answers.items() if k in prompt), "Unknown"
    )
    sections, langs = t._language_runs(GERMAN + short, g, True)
    assert langs == ["German"] and short in sections[0]
    assert alerts["error"] == []


def test_all_sections_undetected_defers(alerts, monkeypatch):
    monkeypatch.setattr(t, "observe_warn_counted", lambda *a, **k: 1)
    g = ScriptedGrok([], detect="Unknown")
    with pytest.raises(t.LanguageUndetected):
        t._language_runs("Zum Schluss.", g, True)
    assert alerts["error"]

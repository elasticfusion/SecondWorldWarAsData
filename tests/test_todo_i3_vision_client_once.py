"""TODO 1093: the map vision backstop builds ONE Grok client per process (one per map used to
be built, and in ECS each construction preloads the whole cache table)."""

import src.extraction.map_link_source as mls


def test_the_vision_client_is_built_once(monkeypatch):
    built = []

    class Fake:
        def __init__(self, *a, **k):
            built.append(1)

    monkeypatch.setattr("src.grok_client.GrokClient", Fake)
    monkeypatch.setattr(mls, "_VISION_CLIENT", {})
    first = mls._grok_client_for_vision()
    assert mls._grok_client_for_vision() is first and built == [1]


def test_a_failed_build_is_retried_next_time(monkeypatch):
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("no key")
        return "client"

    monkeypatch.setattr("src.grok_client.GrokClient", flaky)
    monkeypatch.setattr(mls, "_VISION_CLIENT", {})
    assert mls._grok_client_for_vision() is None
    assert mls._grok_client_for_vision() == "client" and len(calls) == 2

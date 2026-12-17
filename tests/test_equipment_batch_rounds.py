"""Equipment under the xAI Batch API: each STAGE of a chapter (broad, refine, identity +
source re-check) is ONE batch round - every request of the stage is queued before the round ends
- and nothing is written until the requests a record depends on are answered. Before: refine
queued one item per round, and identity / source re-check swallowed the batch signal, so records
were written unresolved and without their re-checked fields (2026-11-12)."""

import hashlib
import json
import math
from pathlib import Path

import pytest

from src.extraction import equipment as eq
from src.extraction import equipment_disambiguation as dis
from src.extraction import sub_events as fan
from src.extraction.source_recheck import FieldRecheckSpec, SourceRechecker
from src.grok_client import BatchModeCollecting

TEXT = "The Zorbatron gun fired. Two Quexite carriers landed."
ANSWERS = {
    "equipment_broad": [
        {
            "name": "Zorbatron gun",
            "original_text": "The Zorbatron gun fired.",
            "paragraph_numbers": [1],
        },
        {
            "name": "Quexite carrier",
            "original_text": "Two Quexite carriers landed.",
            "paragraph_numbers": [1],
        },
    ],
    "equipment_disambiguation": {"canonical_name": "Zorbatron Mk I", "confidence": 0.9},
    "equipment_source_recheck": {"country_of_origin": "USA", "quantity": None},
}


def _refined(prompt):
    name = (
        "Zorbatron gun"
        if "Item name (as written): Zorbatron gun" in prompt
        else "Quexite carrier"
    )
    return {
        "Equipment": [
            {
                "common_name": name,
                "category": "artillery",
                "presence": "present",
                "assertion_source": "narrative",
            }
        ]
    }


class BatchClient:
    """Batch-mode stand-in: a request not yet answered is queued and raises BatchModeCollecting;
    ``submit()`` answers every queued request (as a completed batch does)."""

    def __init__(self):
        self.batch_mode, self.answered, self.queued, self.rounds = True, {}, {}, []
        self.caches = {}

    def _get_cache(self, kind):
        return self.caches.setdefault(kind, {})

    def _get_model(self, _kind):
        return "m"

    def extract_json(self, prompt, cache_type="default", cache_key=None, **_kw):
        key = cache_key or hashlib.sha256(f"{cache_type}|{prompt}".encode()).hexdigest()
        if key in self.answered:
            return json.loads(json.dumps(self.answered[key]))
        if not self.batch_mode:
            raise AssertionError(f"live call in the final pass: {cache_type}")
        self.queued[key] = (cache_type, prompt)
        raise BatchModeCollecting(key)

    def submit(self):
        kinds = sorted({ct for ct, _ in self.queued.values()})
        self.rounds.append((kinds, len(self.queued)))
        for key, (ct, prompt) in self.queued.items():
            self.answered[key] = _answer(ct, prompt)
        self.queued = {}


def _answer(ct, prompt):
    if ct == "equipment_refine":
        return _refined(prompt)
    if ct == "equipment_disambiguation" and "Zorbatron" not in prompt:
        return {"canonical_name": "Quexite Mk II", "confidence": 0.9}
    return ANSWERS.get(ct, {})


@pytest.fixture
def isolated_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(dis, "_LEARNED_PATH", tmp_path / "learned.yaml")
    monkeypatch.setattr(dis, "_SUGGESTIONS_PATH", tmp_path / "suggestions.jsonl")
    monkeypatch.setattr(dis, "_CACHE", {})
    monkeypatch.setattr(dis, "_LEARNED_CACHE", None)


@pytest.fixture
def chapter(tmp_path, monkeypatch, isolated_identity):
    # no encyclopedia text: enrichment makes no Grok call
    monkeypatch.setattr(eq, "_apply_grokipedia_text", lambda *a, **k: None)
    monkeypatch.setattr(eq, "_apply_wikipedia_text_extract", lambda *a, **k: None)
    ev = tmp_path / "chapter1a-event.json"
    ev.write_text(
        json.dumps(
            {
                "Event": {
                    "EventID": "01HZZZZZZZZZZZZZZZZZZZZZE0",
                    "Event_Name": "Landing",
                    "Sub-events": [
                        {
                            "Sub-eventID": "01HZZZZZZZZZZZZZZZZZZZZZS1",
                            "Sub-event_fulltext": {"Paragraph_1": TEXT},
                        }
                    ],
                }
            }
        )
    )
    return ev, tmp_path


def _run(ev, root, client):
    return eq.extract_equipment_from_event(
        event_file=ev,
        output_dir=root / "equipment",
        grok_client=client,
        output_root=root,
    )


def _records(root):
    return [
        p
        for p in (root / "equipment").glob("*.json")
        if p.name not in ("index.json", ".processed_events.json")
    ]


def test_each_stage_is_one_round_and_nothing_is_written_early(chapter):
    ev, root = chapter
    client = BatchClient()
    for _ in range(6):
        try:
            files = _run(ev, root, client)
            break
        except BatchModeCollecting:
            assert _records(root) == []  # no record before its requests are answered
            client.submit()
    else:
        pytest.fail("still collecting after 6 rounds")
    stages = [kinds for kinds, _n in client.rounds]
    # identity first, then the re-check: it asks only for fields still missing, and identity
    # resolution can fill country_of_origin
    assert stages == [
        ["equipment_broad"],
        ["equipment_refine"],
        ["equipment_disambiguation"],
        ["equipment_source_recheck"],
    ]
    counts = [n for _k, n in client.rounds]
    assert counts[1] == 2 and counts[3] == 2  # every item of a stage, in one round
    assert len(files) == 2
    zorbatron = [
        json.loads(p.read_text()) for p in _records(root) if "Zorbatron" in p.name
    ][0]
    assert zorbatron["canonical_name"] == "Zorbatron Mk I"  # resolved, not "raw"
    assert (
        zorbatron["country_of_origin"] == "USA"
    )  # the re-check was applied, not skipped


def test_identity_resolution_does_not_cache_raw_while_collecting(isolated_identity):
    client = BatchClient()
    with pytest.raises(BatchModeCollecting):
        dis.resolve_designation("Zorbatron gun", client)
    assert "zorbatron gun" not in dis._CACHE


def test_the_source_recheck_propagates_collecting():
    spec = FieldRecheckSpec(
        fields={"country_of_origin": "ISO alpha-3"},
        needed=lambda rec: ["country_of_origin"],
        label="equipment",
        name_fields=("common_name",),
    )
    record = {"common_name": "X", "event_mentions": [{"original_text": "X fired."}]}
    with pytest.raises(BatchModeCollecting):
        SourceRechecker(spec).recheck(record, BatchClient())


def test_the_injected_mention_is_removed_when_the_recheck_collects():
    data = {"common_name": "X", "category": "artillery"}
    with pytest.raises(BatchModeCollecting):
        eq._recheck_equipment_fields(data, {"original_text": "X fired."}, BatchClient())
    assert "event_mentions" not in data


def test_run_all_queues_every_item_then_raises_once_and_keeps_order():
    seen = []

    def one(i):
        seen.append(i)
        if i % 2:
            raise BatchModeCollecting(str(i))
        return i * 10

    with pytest.raises(BatchModeCollecting):
        fan.run_all(one, [1, 2, 3, 4], "x", {}, workers=1)
    assert seen == [1, 2, 3, 4]
    assert fan.run_all(lambda i: i * 10, [3, 1, 2], "x", {}) == [
        (3, 30),
        (1, 10),
        (2, 20),
    ]


def _rounds(ev, root, client, after_round=None, limit=8):
    for n in range(limit):
        try:
            return _run(ev, root, client)
        except BatchModeCollecting:
            if after_round:
                after_round(n)
            client.submit()
    pytest.fail(f"still collecting after {limit} rounds")


def test_a_persist_stage_request_defers_only_its_item_and_a_rerun_duplicates_nothing(
    chapter, monkeypatch
):
    """Enrichment is asked while records are written: the item waiting for it is written next
    round; the one already written is a no-op then (no second record, no second mention).
    """
    ev, root = chapter
    text = (
        "The Zorbatron gun was a WWII field gun.",
        "https://grokipedia.com/page/Zorbatron",
    )
    monkeypatch.setattr(
        eq,
        "_apply_grokipedia_text",
        lambda data, name: text if "Zorbatron" in name else None,
    )
    ANSWERS["equipment_enrichment"] = {"description": "A WWII field gun."}
    client = BatchClient()
    written = {}

    def snapshot(n):
        written[n] = sorted(p.name.split("_")[0] for p in _records(root))

    try:
        files = _rounds(ev, root, client, after_round=snapshot)
    finally:
        ANSWERS.pop("equipment_enrichment")
    enrich_round = next(
        i
        for i, (kinds, _n) in enumerate(client.rounds)
        if "equipment_enrichment" in kinds
    )
    assert written[enrich_round] == [
        "Quexite"
    ]  # written; Zorbatron waits for its enrichment
    assert len(files) == 2 and len(_records(root)) == 2
    for p in _records(root):
        assert len(json.loads(p.read_text())["event_mentions"]) == 1
    zorbatron = [
        json.loads(p.read_text()) for p in _records(root) if "Zorbatron" in p.name
    ][0]
    assert zorbatron["description"] == "A WWII field gun."


def test_a_failed_item_leaves_the_chapter_unmarked_for_a_retry(chapter, monkeypatch):
    ev, root = chapter
    client = BatchClient()
    real = eq._prepare_equipment_item

    def flaky(d, *a, **k):
        if "Quexite" in str(d.get("common_name")):
            raise ValueError("broken item")
        return real(d, *a, **k)

    monkeypatch.setattr(eq, "_prepare_equipment_item", flaky)
    files = _rounds(ev, root, client)
    assert len(files) == 1
    registry = root / "equipment" / ".processed_events.json"
    assert not registry.exists() or str(ev) not in json.loads(registry.read_text())


def test_a_refine_error_keeps_the_broad_find(monkeypatch):
    def boom(*a, **k):
        raise KeyError("shape")

    monkeypatch.setattr(eq, "_refine_equipment_item", boom)
    item = {
        "name": "LCT",
        "original_text": "The LCTs beached.",
        "paragraph_numbers": [3],
    }
    rec = eq._refine_or_fallback(item, {}, None)
    assert rec["common_name"] == "LCT" and rec["_refine_fallback"]
    assert rec["original_text"] == "The LCTs beached." and rec["paragraph_numbers"] == [
        3
    ]


def test_an_identity_mismatch_is_raised_not_counted():
    from src.grok_client import GrokIdentityError

    def one(i):
        if i == 2:
            raise GrokIdentityError("another request's answer")
        return i

    with pytest.raises(GrokIdentityError):
        fan.run_all(one, [1, 2, 3], "x", {})


def test_the_enrichment_key_names_the_record_urls_and_article_fingerprint():
    client = BatchClient()
    urls = ["https://grokipedia.com/page/X"]
    a = eq._enrichment_cache_key(client, "X", "X", "artillery", urls, "fp1")
    b = eq._enrichment_cache_key(client, "X", "X", "artillery", list(urls), "fp1")
    assert a == b and a != eq._enrichment_cache_key(
        client, "Y", "Y", "artillery", urls, "fp1"
    )
    assert a != eq._enrichment_cache_key(client, "X", "X", "artillery", urls, "fp2")
    assert eq._enrichment_cache_key(client, "X", "X", "artillery", None, "fp1") is None


ARTICLE = "[https://grokipedia.com/page/Zorb]\nThe Zorbatron was a WWII gun."


def _enrich(client, text):
    return eq._enrich_equipment_data(
        "Zorbatron",
        "Zorbatron Mk I",
        "artillery",
        client,
        source_text=text,
        source_urls=["https://grokipedia.com/page/Zorb"],
    )


def _keys(client, text):
    """The cache key the enrichment call asks under (the call is not answered)."""
    client.queued.clear()
    with _pytest.raises(BatchModeCollecting):
        _enrich(client, text)
    return set(client.queued)


def test_cosmetic_refetch_differences_keep_the_key_and_an_edit_changes_it():
    base = _keys(BatchClient(), ARTICLE)
    spaced = ARTICLE.replace(" ", "  ").replace("\n", "\n\n ") + " \n"
    assert _keys(BatchClient(), spaced) == base
    assert _keys(BatchClient(), ARTICLE + " It was revised.") != base


def test_collect_and_retrieve_pass_key_the_same_even_when_the_refetch_differs():
    ANSWERS["equipment_enrichment"] = {"description": "A WWII field gun."}
    try:
        client = BatchClient()
        with _pytest.raises(BatchModeCollecting):
            _enrich(client, ARTICLE)  # collect pass: queued
        (queued_key,) = client.queued
        client.submit()
        edited = ARTICLE + " Edited between the rounds."
        out = _enrich(client, edited)  # retrieve pass re-fetched a changed article
        assert out["description"] == "A WWII field gun."  # found the queued answer
        assert client.queued == {} and client.answered.keys() == {queued_key}
        assert client.caches["equipment_enrichment_pin"] == {}  # answered: pin released
        # a later run with the edited article asks again (fresh answer), then pins that
        client.batch_mode = True
        with _pytest.raises(BatchModeCollecting):
            _enrich(client, edited)
        assert set(client.queued) != {queued_key}
    finally:
        ANSWERS.pop("equipment_enrichment")


import pytest as _pytest  # noqa: E402


@_pytest.fixture(autouse=True)
def _local_learned_store(monkeypatch):
    """The learned-alias store is an S3 object when S3_BUCKET is set (another test module sets it
    at import time); these tests exercise the local YAML store."""
    monkeypatch.delenv("S3_BUCKET", raising=False)


# --- the pin's failure modes, expiry, scope ---------------------------------------------------

import time as _time  # noqa: E402

FP = "sha256:" + "a" * 64
URLS = ["https://grokipedia.com/page/Zorb", "https://en.wikipedia.org/wiki/Zorb"]


def _pin_id(client, urls=URLS):
    return eq._enrichment_cache_key(
        client, "Zorbatron Mk I", "Zorbatron", "artillery", urls, None
    )


def _enrich_urls(client, urls=URLS, text=ARTICLE):
    return eq._enrich_equipment_data(
        "Zorbatron",
        "Zorbatron Mk I",
        "artillery",
        client,
        source_text=text,
        source_urls=urls,
    )


@pytest.fixture
def warnings(monkeypatch):
    seen = []
    monkeypatch.setattr(
        eq,
        "observe_warn_counted",
        lambda scope, event, **k: seen.append((event, k["note"])),
    )
    return seen


class _FailingPins(dict):
    def __init__(self, fail):
        super().__init__()
        self.fail = fail

    def __setitem__(self, k, v):
        if "set" in self.fail:
            raise OSError("denied")
        super().__setitem__(k, v)

    def pop(self, k, default=None):
        if "pop" in self.fail:
            raise OSError("denied")
        return super().pop(k, default)


def test_pin_write_failure_still_raises_batch_collecting_and_warns(warnings):
    client = BatchClient()
    client.caches["equipment_enrichment_pin"] = _FailingPins({"set"})
    with _pytest.raises(BatchModeCollecting):
        _enrich_urls(client)
    assert len(client.queued) == 1  # the request is queued
    assert [e for e, _ in warnings] == ["pin_write_failed"]
    assert "DynamoDB" in warnings[0][1]


def _put_pin(client, fp, age_s=0.0):
    client.caches["equipment_enrichment_pin"] = {
        _pin_id(client): json.dumps({"fp": fp, "ts": _time.time() - age_s})
    }
    return client.caches["equipment_enrichment_pin"]


def test_a_stale_pin_is_ignored_and_dropped():
    client = BatchClient()
    pins = _put_pin(client, FP, age_s=eq._PIN_WINDOW_S + 60)
    with _pytest.raises(BatchModeCollecting):
        _enrich_urls(client)
    (key,) = client.queued
    assert key != eq._enrichment_cache_key(
        client, "Zorbatron Mk I", "Zorbatron", "artillery", URLS, FP
    )
    assert json.loads(next(iter(pins.values())))["fp"] != FP


def test_a_fresh_pin_is_used():
    client = BatchClient()
    _put_pin(client, FP)
    with _pytest.raises(BatchModeCollecting):
        _enrich_urls(client)
    assert set(client.queued) == {
        eq._enrichment_cache_key(
            client, "Zorbatron Mk I", "Zorbatron", "artillery", URLS, FP
        )
    }


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "bad-fingerprint",  # a fresh pin whose fp is not sha256:<64 hex>
        json.dumps({"fp": FP}),
        "[]",
    ],
    ids=["not-json", "bad-fingerprint", "no-ts", "not-a-dict"],
)
def test_a_malformed_pin_is_ignored_with_a_warning(warnings, raw):
    # the timestamp is taken at run time: a value in the parameter list differs per xdist worker
    if raw == "bad-fingerprint":
        raw = json.dumps({"fp": "sha256:xyz", "ts": _time.time()})
    client = BatchClient()
    client.caches["equipment_enrichment_pin"] = {_pin_id(client): raw}
    with _pytest.raises(BatchModeCollecting):
        _enrich_urls(client)
    assert warnings[0][0] == "pin_malformed"
    assert set(client.queued) != {
        eq._enrichment_cache_key(
            client, "Zorbatron Mk I", "Zorbatron", "artillery", URLS, FP
        )
    }


def test_url_order_changes_neither_pin_nor_key():
    client = BatchClient()
    assert _pin_id(client, URLS) == _pin_id(client, URLS[::-1]) is not None
    k = [
        eq._enrichment_cache_key(client, "X", "X", "artillery", u, FP)
        for u in (URLS, URLS[::-1])
    ]
    assert k[0] == k[1]
    assert _pin_id(client) != eq._enrichment_cache_key(
        client, "Zorbatron Mk I", "Zorbatron", "artillery", URLS, ""
    )


def test_two_books_do_not_share_a_pin():
    from src.grok_client import GrokClient, current_book

    g = GrokClient.__new__(GrokClient)
    g.caches, g._cache_lock = {}, __import__("threading").Lock()
    g.BOOK_CACHE_TYPES = {"equipment_enrichment_pin"}

    class _Backend:
        def get_sub_cache(self, name):
            return {}

    g._cache_backend = _Backend()
    tok = current_book.set("book_a")
    try:
        a = g._get_cache(eq._PIN_KIND)
        current_book.set("book_b")
        b = g._get_cache(eq._PIN_KIND)
    finally:
        current_book.reset(tok)
    assert a is not b


def test_the_pin_kind_is_book_scoped_in_the_client():
    import inspect

    from src.grok_client import GrokClient

    assert f'"{eq._PIN_KIND}"' in inspect.getsource(GrokClient.__init__)


def test_pin_delete_failure_still_returns_the_answer(warnings):
    ANSWERS["equipment_enrichment"] = {"description": "A WWII field gun."}
    try:
        client = BatchClient()
        pins = client.caches["equipment_enrichment_pin"] = _FailingPins(set())
        with _pytest.raises(BatchModeCollecting):
            _enrich_urls(client)
        client.submit()
        pins.fail = {"pop"}
        out = _enrich_urls(
            client, text=ARTICLE + " edited"
        )  # pinned: finds the queued answer
        assert out["description"] == "A WWII field gun."
        assert [e for e, _ in warnings] == ["pin_delete_failed"]
    finally:
        ANSWERS.pop("equipment_enrichment")


@pytest.mark.parametrize("ts", ["NaN", "Infinity", "future"])
def test_a_pin_with_a_non_finite_or_future_time_is_dropped(warnings, ts):
    stamp = _time.time() + 86400 if ts == "future" else float(ts)
    raw = json.dumps({"fp": FP, "ts": stamp})  # json.dumps writes NaN / Infinity as-is
    client = BatchClient()
    client.caches["equipment_enrichment_pin"] = {_pin_id(client): raw}
    with _pytest.raises(BatchModeCollecting):
        _enrich_urls(client)
    assert warnings[0][0] == "pin_malformed"
    # the bad pin is replaced by the one this collect pass writes: a finite time, not in the future
    fresh = json.loads(client.caches["equipment_enrichment_pin"][_pin_id(client)])
    assert math.isfinite(fresh["ts"]) and fresh["ts"] <= _time.time()

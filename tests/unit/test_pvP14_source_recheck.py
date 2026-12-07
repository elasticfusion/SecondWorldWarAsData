"""PV P14: source-recheck stores typed values with full provenance and defers Grok failures."""

from unittest import mock

import pytest

from src.extraction.source_recheck import FieldRecheckSpec, SourceRechecker
from src.grok_client import BatchModeCollecting
from src.utils import request_identity

EID = "01HZZZZZZZZZZZZZZZZZZZZZZZ"


def _spec(**kw):
    return FieldRecheckSpec(
        fields={"nationality": "alpha-3", "tags": "list", "quantity": "int"},
        needed=lambda r: [
            f for f in ("nationality", "tags", "quantity") if not r.get(f)
        ],
        label="thing",
        **kw,
    )


def _rec():
    return {
        "name": "X",
        "event_mentions": [
            {"EventID": EID, "original_text": "American X"},
            {"EventID": "NOTSOURCE", "original_text": ""},
        ],
    }


class Grok:
    def __init__(self, res=None, exc=None):
        self.res, self.exc, self.prompt = res, exc, None

    def _get_model(self, kind):
        return f"model-for-{kind}"

    def request_id_for(self, prompt, system_prompt, cache_type):
        return f"RID-{cache_type}-{len(prompt)}"

    def extract_json(self, prompt, use_cache=True, cache_type=""):
        self.prompt = prompt
        if self.exc:
            raise self.exc
        return self.res


def test_provenance_has_event_request_model_and_no_invented_confidence():
    rec, g = _rec(), Grok({"nationality": "USA"})
    assert SourceRechecker(_spec()).recheck(rec, g) == 1
    p = rec["_provenance"]["nationality"]
    assert p["sourced_from"] == "original_text"
    assert p["EventID"] == [EID]
    assert p["model"] == "model-for-thing_source_recheck"
    assert p["request_id"] == f"RID-thing_source_recheck-{len(g.prompt)}"
    assert "confidence" not in p


def test_unbound_kind_and_unknown_model_store_neither_id_nor_model():
    class Bare(Grok):
        def _get_model(self, kind):
            return "default"

        def request_id_for(self, prompt, system_prompt, cache_type):
            return None  # not a request-bound kind: nothing echoed an id

    rec = _rec()
    SourceRechecker(_spec()).recheck(rec, Bare({"nationality": "USA"}))
    p = rec["_provenance"]["nationality"]
    assert "model" not in p and "request_id" not in p and p["EventID"] == [EID]


def test_confidence_in_the_answer_is_not_read():
    rec = _rec()
    SourceRechecker(_spec()).recheck(
        rec, Grok({"nationality": "USA", "nationality_confidence": 0.65})
    )
    assert "confidence" not in rec["_provenance"]["nationality"]


def test_identity_failure_is_not_counted_as_a_grok_outage():
    class Broken(Grok):
        def request_id_for(self, *a):
            raise RuntimeError("id bug")

    rec = _rec()
    with mock.patch("src.extraction.source_recheck.service_outage.failed") as failed:
        with pytest.raises(RuntimeError):
            SourceRechecker(_spec()).recheck(rec, Broken({"nationality": "USA"}))
    failed.assert_not_called()


def test_list_is_not_stored_as_its_repr_for_a_string_field():
    rec = _rec()
    with mock.patch("src.extraction.source_recheck.observe_warn_counted") as w:
        n = SourceRechecker(_spec()).recheck(rec, Grok({"nationality": ["USA", "DEU"]}))
    assert n == 0 and "nationality" not in rec and "_provenance" not in rec
    assert w.call_args.args[:2] == ("source_recheck", "wrong_type")


def test_declared_list_type_stores_the_real_list_and_dict_is_rejected():
    rec = _rec()
    n = SourceRechecker(_spec(types={"tags": list})).recheck(
        rec, Grok({"tags": ["a", "b"], "nationality": {"x": 1}})
    )
    assert n == 1 and rec["tags"] == ["a", "b"] and "nationality" not in rec


def test_coerce_parses_a_string_and_a_bool_is_not_an_int():
    spec = _spec(types={"quantity": int}, coerce={"quantity": int})
    rec = _rec()
    SourceRechecker(spec).recheck(rec, Grok({"quantity": "12"}))
    assert rec["quantity"] == 12
    rec2 = _rec()
    assert SourceRechecker(spec).recheck(rec2, Grok({"quantity": True})) == 0


def test_null_string_ignored():
    rec = _rec()
    assert SourceRechecker(_spec()).recheck(rec, Grok({"nationality": " null "})) == 0


def test_grok_failure_is_deferred_counted_and_nothing_stored():
    rec = _rec()
    with mock.patch("src.extraction.source_recheck.service_outage.failed") as failed:
        n = SourceRechecker(_spec()).recheck(rec, Grok(exc=RuntimeError("down")))
    assert n == 0 and "nationality" not in rec and "_provenance" not in rec
    failed.assert_called_once()
    assert failed.call_args.args[0] == "grok"


def test_batch_collecting_still_propagates():
    with pytest.raises(BatchModeCollecting):
        SourceRechecker(_spec()).recheck(_rec(), Grok(exc=BatchModeCollecting()))


def test_post_hook_failure_is_counted_not_debug():
    def boom(rec, filled):
        raise ValueError("bad hook")

    rec = _rec()
    with mock.patch("src.extraction.source_recheck.observe_warn_counted") as warn:
        n = SourceRechecker(_spec(post_hook=boom)).recheck(
            rec, Grok({"nationality": "USA"})
        )
    assert n == 1  # the LLM fill is kept
    assert warn.call_args.args[:2] == ("source_recheck", "post_hook_failed")


def _bare_client():
    from src import grok_client as gc

    client = gc.GrokClient.__new__(gc.GrokClient)
    client.model = "m-default"
    client._model_map = {}
    return client


def test_request_id_for_matches_the_id_extract_json_stamps_with():
    client = _bare_client()
    kind = "people_group_source_recheck"
    key = client.cache_key_for("P", None, kind)
    rid = client.request_id_for("P", None, kind)
    assert rid and rid == client._identity("P", None, kind, None, key)[2]
    assert rid != request_identity.request_id(
        "P", None, kind
    )  # not the local prompt hash


def test_request_id_for_is_none_for_a_kind_that_echoes_no_id():
    assert _bare_client().request_id_for("P", None, "default") is None


def test_places_geocode_id_is_request_only_inside_a_book_scope():
    from src.enrichment import places_grok_geocode as g
    from src.grok_client import book_scope

    client = _bare_client()
    outside = client.request_id_for("P", "S", g.GEOCODE_KIND)
    with book_scope("Some_Book"):
        inside = client.request_id_for("P", "S", g.GEOCODE_KIND)
    assert (
        outside and outside == inside
    )  # no BookID: the cache and id are shared across books

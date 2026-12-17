"""Equipment cache keys name the prompt and the inputs; every dropped item is reported once."""

import json
from unittest import mock

import pytest

from src.extraction import equipment as eq
from src.utils import cache_identity as ci
from src.utils import prompt_loader as pl
from src.utils.drop_report import CODE, MODEL_OUTPUT, PROMPT_CONTRACT

EV = {"Event": {"EventID": "01EVENT0000000000000000000", "Sub-events": []}}
VIEW = {"Event": {"EventID": "01EVENT0000000000000000000", "text": "tanks"}}


def _client(model="m1"):
    gc = mock.Mock()
    gc._get_model.side_effect = lambda kind="default": f"{model}:{kind}"
    return gc


def _key(
    view=VIEW, gc=None, kind="equipment_broad", template="equipment_extract_broad"
):
    return eq._equipment_run_cache_key(
        EV, gc or _client(), "broad:S1", kind=kind, template=template, inputs=view
    )


def test_same_inputs_same_key():
    assert _key() == _key(dict(reversed(list(VIEW.items()))))


def test_stamped_private_keys_ignored():
    assert _key() == _key({**VIEW, "_schema_version": "2.6", "_metadata": {"a": 1}})


def test_changed_text_new_key():
    assert _key() != _key({"Event": {"EventID": "x", "text": "tanks and guns"}})


def test_changed_template_new_key():
    base = {"system_prompt": "s", "prompt_template": "t", "schema": "x"}
    with mock.patch.object(pl, "load_prompt", return_value=base):
        a = _key()
    with mock.patch.object(
        pl, "load_prompt", return_value={**base, "prompt_template": "t2"}
    ):
        b = _key()
    assert a != b


BASE = {"system_prompt": "s", "prompt_template": "t {x}", "schema": "x", "rules": ["a"]}


def _fp(tmpl, **kw):
    with mock.patch.object(pl, "load_prompt", return_value=tmpl):
        return ci.template_fingerprint("n", **kw)


def test_editing_only_rules_changes_fingerprint_and_key():
    assert _fp(BASE) != _fp({**BASE, "rules": ["a", "b"]})
    with mock.patch.object(pl, "load_prompt", return_value=BASE):
        a = _key()
    with mock.patch.object(pl, "load_prompt", return_value={**BASE, "rules": ["b"]}):
        b = _key()
    assert a != b


def test_fingerprint_follows_rendered_prompt():
    tmpl = {"prompt_template": "t {schema}", "schema": "S1"}
    assert _fp(tmpl) != _fp({**tmpl, "schema": "S2"})
    assert _fp({"prompt_template": "t"}) != _fp({"prompt_template": "t2"})


def test_system_prompt_only_when_sent():
    assert _fp(BASE) == _fp({**BASE, "system_prompt": "other"})
    assert _fp(BASE, system=True) != _fp(
        {**BASE, "system_prompt": "other"}, system=True
    )


def test_fields_cannot_collide_across_delimiters():
    with mock.patch.object(pl, "load_prompt", return_value=BASE):
        a = ci.content_cache_key("n:a", "m", "s", template="n", inputs=1)
        b = ci.content_cache_key("n", "a:m", "s", template="n", inputs=1)
    assert a != b


def test_model_is_of_the_kind():
    assert _key(gc=_client("a")) != _key(gc=_client("b"))
    seen = _client()
    _key(gc=seen, kind="equipment_refine")
    seen._get_model.assert_called_with("equipment_refine")


def test_no_event_id_no_key():
    assert (
        eq._equipment_run_cache_key(
            {}, _client(), "r", kind="k", template="equipment_refine", inputs=1
        )
        is None
    )


def test_enrichment_key_has_template():
    urls = ["u"]
    base = {"prompt_template": "t"}
    with mock.patch.object(pl, "load_prompt", return_value=base):
        a = eq._enrichment_cache_key(_client(), "X", "X", "c", urls)
    with mock.patch.object(pl, "load_prompt", return_value={"prompt_template": "t2"}):
        b = eq._enrichment_cache_key(_client(), "X", "X", "c", urls)
    assert a != b


def test_request_id_follows_key():
    from src.utils import request_identity as ri

    k1, k2 = _key(), _key({"Event": {"text": "other"}})
    assert k1 and k2
    assert ri.request_id(k1, "", "equipment_broad") != ri.request_id(
        k2, "", "equipment_broad"
    )


def test_dead_v1_key_removed():
    assert not hasattr(eq, "_equipment_cache_key")


# --- drops -------------------------------------------------------------------------------------
CTX = {"sub_event": "S1", "event_id": "E1", "book": "b"}


def _item(**kw):
    return {
        "common_name": "Sherman",
        "category": "armor",
        "assertion_source": "narrative",
        "original_text": "the Shermans advanced",
        **kw,
    }


def _validate(item):
    with mock.patch.object(eq, "report_drop") as rd:
        out = eq._validate_and_gate_equipment(item, CTX)
    return out, rd


def test_presence_null_kept_as_unknown_not_present():
    out, rd = _validate(_item(presence=None))
    assert out is not None and out.presence == "unknown"
    rd.assert_not_called()


@pytest.mark.parametrize("raw", ["maybe", "", 5, "PRESENT?"])
def test_presence_outside_the_values_becomes_unknown_counted(raw):
    with mock.patch.object(eq, "observe_warn_counted") as w:
        out, rd = _validate(_item(presence=raw))
        assert out is not None
    assert out.presence == "unknown"
    assert w.call_args.kwargs["action"] == "presence_unknown"
    assert w.call_args.kwargs["drop_class"] == MODEL_OUTPUT
    rd.assert_not_called()


@pytest.mark.parametrize("raw", ["Absent", " SHORTAGE ", "present", "Unknown"])
def test_presence_valid_any_case_kept_uncounted(raw):
    with mock.patch.object(eq, "observe_warn_counted") as w:
        out, _ = _validate(_item(presence=raw))
        assert out is not None
    assert out.presence == raw.strip().lower()
    w.assert_not_called()


def test_float_quantity_keeps_text():
    out, _ = _validate(_item(quantity=10.5))
    assert out is not None
    assert out.quantity is None and out.quantity_text == "10.5"


def test_refine_fallback_is_unknown_and_kept_by_gate():
    rec = eq._unwrap_refined_record({}, "Zorb")
    assert rec["presence"] == "unknown" and rec["_refine_fallback"]
    rec.pop("_refine_fallback")
    out, rd = _validate({**rec, "original_text": "the Zorb"})
    assert out is not None and out.presence == "unknown"
    rd.assert_not_called()


def test_bad_quantity_keeps_item_and_text():
    out, rd = _validate(_item(quantity="about 10"))
    assert out is not None
    assert out.quantity is None and out.quantity_text == "about 10"
    assert out.original_text == "the Shermans advanced"
    rd.assert_not_called()


def test_bad_paragraph_numbers_coerced():
    out, _ = _validate(_item(paragraph_numbers=["3", "x"]))
    assert out is not None
    assert out.paragraph_numbers == [3]


def test_other_bad_optional_field_dropped_item_kept():
    out, _ = _validate(_item(captured="maybe"))
    assert out is not None and out.captured is False


def test_missing_required_is_model_output_drop():
    out, rd = _validate({"original_text": "a quote", "category": "armor"})
    assert out is None
    args = rd.call_args
    assert args.args[:2] == ("equipment", MODEL_OUTPUT)
    assert args.kwargs["sub_event_id"] == "S1" and args.kwargs["quote"] == "a quote"


def test_gate_drop_reported():
    out, rd = _validate(_item(assertion_source=None))
    assert out is None and rd.call_args.args[:3] == (
        "equipment",
        MODEL_OUTPUT,
        "assertion_source",
    )


def test_non_object_is_model_output():
    out, rd = _validate("junk")
    assert out is None and rd.call_args.args[1] == MODEL_OUTPUT


def test_unexpected_exception_is_code():
    with mock.patch.object(
        eq.EquipmentExtraction, "model_validate", side_effect=RuntimeError("x")
    ):
        out, rd = _validate(_item())
    assert out is None and rd.call_args.args[1] == CODE


def test_repair_counts_prompt_contract_for_a_null_the_prompt_allows():
    with mock.patch.object(eq, "observe_warn_counted") as w:
        eq._validate_and_gate_equipment(_item(captured=None), CTX)
    assert w.call_args.kwargs["drop_class"] == PROMPT_CONTRACT
    assert w.call_args.args[:2] == ("equipment", "field_repaired")


def test_repair_counts_model_output_for_null_presence():
    with mock.patch.object(eq, "observe_warn_counted") as w:
        eq._validate_and_gate_equipment(_item(presence=None), CTX)
    assert w.call_args.kwargs["drop_class"] == MODEL_OUTPUT


def test_formation_leak_is_a_reported_counted_drop():
    eq._take_drop_tally("E1")
    with mock.patch.object(eq, "observe_warn_counted") as w:
        out, rd = _validate(_item(context="NOT_EQUIPMENT_FORMATION 352d Division"))
    assert out is None
    assert rd.call_args.args[:3] == ("equipment", MODEL_OUTPUT, "context")
    assert rd.call_args.args[3].startswith("formation_leak")
    w.assert_not_called()  # one report (report_drop), no second warning
    assert eq._take_drop_tally("E1") == {"formation_leak": 1}


def test_rollup_has_dropped_count():
    eq._take_drop_tally("E9")
    with mock.patch.object(eq, "report_drop"):
        eq._validate_and_gate_equipment({"category": "armor"}, {"event_id": "E9"})
    with mock.patch.object(eq, "observe") as ob:
        eq._observe_equipment_items_dropped(3, 2, {"Event": {"EventID": "E9"}})
    kw = ob.call_args.kwargs
    assert kw["validation_dropped"] == 1 and "required:common_name" in kw["by_reason"]
    assert kw["event_id"] == "E9"


def test_broad_run_ignores_stamped_keys_and_distinguishes_content():
    se = {"text": "a"}
    assert eq._broad_run(se) == eq._broad_run({**se, "_schema_version": "2.6"})
    assert eq._broad_run(se) != eq._broad_run({"text": "b"})
    assert eq._broad_run({"Sub-eventID": "S1"}) == "broad:S1"
    assert eq._broad_run({}) == "broad"


def test_aborted_event_does_not_leak_its_tally(tmp_path):
    ev = tmp_path / "ev.json"
    ev.write_text(json.dumps(EV))

    def boom(event_data, *a, **k):
        with mock.patch.object(eq, "report_drop"):
            eq._validate_and_gate_equipment(
                {"category": "armor"}, {"event_id": EV["Event"]["EventID"]}
            )
        raise RuntimeError("batch collecting")

    with (
        mock.patch.object(eq, "_load_event_indices", return_value=(1, 2, 3, 4, 5)),
        mock.patch.object(eq, "_extract_equipment_with_llm", side_effect=boom),
        mock.patch.object(eq, "observe_extraction"),
        pytest.raises(RuntimeError),
    ):
        eq.extract_equipment_from_event(ev, tmp_path / "out", _client())
    assert eq._take_drop_tally(EV["Event"]["EventID"]) == {}


def test_retrieve_pass_after_stamping_same_key_and_request_id():
    from src.schemas import inject_metadata
    from src.utils import request_identity as ri

    def ask(event):
        key = eq._equipment_run_cache_key(
            event,
            _client(),
            eq._broad_run(event["Event"]["Sub-events"][0]),
            kind="equipment_broad",
            template="equipment_extract_broad",
            inputs=event,
        )
        return key, ri.stamp("prompt", None, "equipment_broad", "Book", basis=key)[2]

    event = {
        "Event": {
            "EventID": "01EVENT0000000000000000000",
            "Sub-events": [{"text": "tanks"}],
        }
    }
    collect = ask(event)
    inject_metadata(event, "event")  # the pipeline's own stamping between the passes
    inject_metadata(event["Event"], "event")
    inject_metadata(event["Event"]["Sub-events"][0], "event")
    event["_metadata"] = {"stamped": True}
    assert "_schema_version" in event["Event"]["Sub-events"][0]
    assert ask(event) == collect
    event["Event"]["Sub-events"][0]["text"] = "tanks and guns"
    assert ask(event) != collect

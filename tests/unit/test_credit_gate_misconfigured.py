"""Credit gating on without a usable budget holds every Grok call for the OPERATOR (exit
EXIT_CONFIG -> queue cause 'config'), instead of deferring it as 'funding' (which retries hourly
and tells the operator to top up)."""

from __future__ import annotations

import pytest

from src.utils import credit_gate, grok_models, stop_cause


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("GROK_BUDGET_USD", raising=False)
    yield
    grok_models.clear_transient_stop()


@pytest.mark.parametrize(
    "cost,expected",
    [
        ({"credit_gating": False}, False),
        ({"credit_gating": True}, True),
        ({"credit_gating": True, "budget_usd": "abc"}, True),
        ({"credit_gating": True, "budget_usd": 25}, False),
    ],
)
def test_misconfigured(cost, expected):
    assert credit_gate.misconfigured({"cost": cost}) is expected


def test_the_stop_class_follows_the_configuration():
    assert (
        credit_gate.held_stop_class({"cost": {"credit_gating": True}})
        is grok_models.GrokGateMisconfigured
    )
    assert (
        credit_gate.held_stop_class({"cost": {"credit_gating": True, "budget_usd": 5}})
        is grok_models.GrokFundsExhausted
    )


def test_run_main_holds_a_misconfigured_gate_for_the_operator():
    def main():
        grok_models.stop_run(
            grok_models.GrokGateMisconfigured, "credit_gate", "no budget"
        )

    assert stop_cause.run_main(main) == stop_cause.EXIT_CONFIG
    assert stop_cause.cause_for_exit(stop_cause.EXIT_CONFIG) == "config"


def test_every_funding_handler_also_handles_a_misconfigured_gate():
    # optional steps (md correction, book metadata) skip it and the OCR merge alerts it, as
    # for a funding stop; run_main still holds a phase run for the operator (tested above)
    assert issubclass(grok_models.GrokGateMisconfigured, grok_models.GrokFundsExhausted)


def test_the_ocr_merge_alert_names_the_budget(monkeypatch):
    from unittest import mock

    import lambda_handlers.ocr_merge_handler as om

    with mock.patch.object(om, "observe_error") as err:
        om._alert_grok_stop("BookA", grok_models.GrokGateMisconfigured("x"))
    assert err.call_args.kwargs["cause"] == "config"
    assert "cost.budget_usd" in err.call_args.kwargs["note"]

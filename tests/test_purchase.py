import pytest

from trader.claims import ClaimsCoverage
from trader.models import dec
from trader.purchase import purchase_limit, purchase_objections

MARGIN = dec("0.15")


def claim(status="supported_conditional_treatment"):
    return {"status": status, "evidence_ids": ["s"], "as_of_date": "2026-09-30", "treatment_or_gap": "x"}


def item(worst="10", about=None):
    return {
        "issue": "Performance awards",
        "claim": about,
        "worst_case_usd_per_share": worst,
        "basis": "Maximum award delivery in the plan note",
        "evidence_ids": ["s"],
    }


def valuation(open_items=(), gap=False, **claims):
    return {
        "calculation_id": "calculation-1",
        "bear_value": "90",
        "base_value": "200",
        "bull_value": "260",
        "evidence_ids": ["s"],
        "open_items": list(open_items),
        "normalization_review": {
            "claims_coverage": {name: claim() for name in ClaimsCoverage.model_fields} | claims,
            "cash_flow_basis": "x",
            "debt_and_cash": "x",
            "dilution_and_sbc": "x",
            "nonrecurring_items": "x",
            "unresolved_material_gaps": gap,
            "evidence_ids": ["s"],
        },
    }


CRITIQUE = {"unresolved_material_gaps": False, "evidence_ids": ["s"]}


def test_limit_subtracts_every_worst_case_then_the_margin():
    assert purchase_limit(valuation(), MARGIN) == dec("170.00")
    assert purchase_limit(valuation([item("10"), item("4.5")]), MARGIN) == dec("157.67")


def test_clean_case_can_be_bought_up_to_its_limit_only():
    assert purchase_objections(valuation(), CRITIQUE, "170.00", MARGIN, {"s"}) == []
    assert "limit" in purchase_objections(valuation(), CRITIQUE, "170.01", MARGIN, {"s"})[0]


def test_unsettled_claim_needs_a_worst_case_of_its_own():
    gap = {"legacy_awards": claim("unsupported_treatment")}
    assert purchase_objections(valuation(**gap), CRITIQUE, "100", MARGIN, {"s"})
    assert purchase_objections(valuation([item()], **gap), CRITIQUE, "100", MARGIN, {"s"})
    assert (
        purchase_objections(valuation([item(about="legacy_awards")], **gap), CRITIQUE, "100", MARGIN, {"s"})
        == []
    )


@pytest.mark.parametrize(
    "case",
    [
        valuation() | {"calculation_id": None},
        valuation() | {"normalization_review": None},
        valuation(gap=True),
        valuation([item(None)]),
        valuation([item("200")]),
        # Unread means nobody looked, so no worst case can be trusted.
        valuation([item(about="legacy_awards")], legacy_awards=claim("unread")),
        {},
    ],
)
def test_missing_unread_or_unbounded_work_blocks_a_purchase(case):
    assert purchase_objections(case, CRITIQUE, "1", MARGIN, {"s"})


@pytest.mark.parametrize(
    "critique",
    [{}, None, CRITIQUE | {"unresolved_material_gaps": True}, CRITIQUE | {"evidence_ids": ["lost"]}],
)
def test_critic_keeps_its_veto(critique):
    assert purchase_objections(valuation(), critique, "100", MARGIN, {"s"})


def desk_for(price, limits=None):
    from trader.config import Settings
    from trader.research_team import Budget, ResearchDesk

    context = {
        "symbol": "ACME",
        "portfolio": {"limits": limits or {}},
        "research_reference": {"price": price},
    }
    return ResearchDesk(Settings(), None, context, {"sources": []}, Budget(Settings()), None)


def test_lead_is_told_the_most_it_may_pay():
    desk = desk_for("150")
    assert desk.purchase_limit() is None
    desk.reports["valuation"] = valuation([item("10")])
    assert desk.purchase_limit() == "161.50"
    desk.reports["valuation"] = valuation([item(None)])
    assert desk.purchase_limit() is None


@pytest.mark.parametrize("wanted,kept", [("50", "19"), ("12", "12")])
def test_oversized_purchase_is_trimmed_not_refused(wanted, kept):
    decision = {"quantity": wanted, "limit_price": "100"}
    desk_for("150", {"max_order_usd": "2000"}).trim_order(decision)
    assert decision["quantity"] == kept


def test_live_price_can_only_improve_on_the_approved_limit():
    from types import SimpleNamespace

    from trader.risk import priced

    class Trade(SimpleNamespace):
        def model_copy(self, update):
            return Trade(**{**vars(self), **update})

    quote = SimpleNamespace(bid=dec("99"), ask=dec("100"))
    for action, side, limit, expected in (
        ("BUY", "buy", "120", "100.25"),
        ("BUY", "buy", "98", "98"),
        ("SELL", "sell", "80", "98.76"),
        ("SELL", "sell", "105", "105"),
    ):
        trade = Trade(action=action, side=side, limit_price=dec(limit))
        assert priced(trade, quote, dec("0.005")).limit_price == dec(expected)


def test_stock_costing_more_than_one_order_allows_is_watched():
    decision = {"action": "BUY", "quantity": "3", "limit_price": "2500"}
    desk_for("2500", {"max_order_usd": "2000"}).trim_order(decision)
    assert decision["action"] == "WATCH" and decision["quantity"] == "0"


@pytest.mark.parametrize("amount", ["$3.50", "1,200", "unknown", "-1"])
def test_worst_case_must_be_a_plain_number_and_says_so(amount):
    from pydantic import ValidationError

    from trader.claims import OpenItem

    with pytest.raises(ValidationError, match="plain nonnegative number"):
        OpenItem(issue="x", claim=None, worst_case_usd_per_share=amount, basis="x", evidence_ids=["s"])

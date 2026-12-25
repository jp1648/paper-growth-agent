import pytest

from trader.claims import ClaimsCoverage
from trader.config import Settings
from trader.models import dec
from trader.purchase import price_test, purchase_objections, without_earlier_flags

CFG = Settings()  # 15% safety margin; 5% of base value for each risk without a figure.


def claim(status="supported_conditional_treatment"):
    return {"status": status, "evidence_ids": ["s"], "as_of_date": "2026-09-30", "treatment_or_gap": "x"}


def item(stress="10", about=None):
    return {
        "issue": "Performance awards",
        "claim": about,
        "stress_usd_per_share": stress,
        "basis": "Maximum award delivery in the plan note",
        "evidence_ids": ["s"],
    }


def valuation(open_items=(), **claims):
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
            "evidence_ids": ["s"],
        },
    }


CRITIQUE = {"thesis_broken": False, "value_reductions": [], "evidence_ids": ["s"]}


def limit(value, critique=CRITIQUE):
    return price_test(value, critique, "1", CFG, {"s"})["limit"]


def test_limit_subtracts_every_stated_amount_then_the_margin():
    assert limit(valuation()) == "170.00"
    assert limit(valuation([item("10"), item("4.5")])) == "157.67"


def test_clean_case_can_be_bought_up_to_its_limit_only():
    assert purchase_objections(valuation(), CRITIQUE, "170.00", CFG, {"s"}) == []
    assert "limit" in purchase_objections(valuation(), CRITIQUE, "170.01", CFG, {"s"})[0]


def test_a_risk_without_a_figure_costs_the_standard_allowance_and_never_blocks():
    test = price_test(valuation([item(None)]), CRITIQUE, "150", CFG, {"s"})
    assert test["limit"] == "161.50" and test["passes"] and not test["stops"]
    assert [(row["usd_per_share"], row["stated"]) for row in test["deductions"]] == [("10.00", False)]


@pytest.mark.parametrize("status", ["unread", "unsupported_treatment", "not_disclosed_in_inspected_sources"])
def test_an_unsettled_ownership_claim_is_priced_once(status):
    gap = {"legacy_awards": claim(status)}
    assert limit(valuation(**gap)) == "161.50"  # Nobody put a figure on it: the allowance.
    assert limit(valuation([item("3", about="legacy_awards")], **gap)) == "167.45"  # The analyst did.
    assert limit(valuation([item("3")], **gap)) == "158.95"  # An unrelated item does not cover it.


def test_a_report_with_no_claim_review_pays_for_all_four():
    value = valuation()
    del value["normalization_review"]["claims_coverage"]
    assert limit(value) == "136.00"


def test_the_critic_lowers_the_price_with_numbers():
    critique = CRITIQUE | {"value_reductions": [item("20"), item(None)]}
    test = price_test(valuation([item("10")]), critique, "136", CFG, {"s"})
    assert test["limit"] == "136.00" and test["passes"]
    assert [row["from"] for row in test["deductions"]] == ["valuation", "critic", "critic"]


def test_risks_larger_than_the_value_leave_nothing_to_pay():
    test = price_test(valuation([item("250")]), CRITIQUE, "1", CFG, {"s"})
    assert test["limit"] == "0.00" and not test["passes"]


@pytest.mark.parametrize(
    "case",
    [valuation() | {"calculation_id": None}, valuation() | {"normalization_review": None}, {}, None],
)
def test_a_missing_valuation_or_cash_flow_review_stops_a_purchase(case):
    assert purchase_objections(case, CRITIQUE, "1", CFG, {"s"})
    assert not price_test(case, CRITIQUE, "1", CFG, {"s"})["passes"]


@pytest.mark.parametrize(
    "critique", [{}, None, CRITIQUE | {"thesis_broken": True}, CRITIQUE | {"evidence_ids": ["lost"]}]
)
def test_only_a_broken_thesis_or_a_missing_critique_stops_a_purchase(critique):
    assert purchase_objections(valuation(), critique, "100", CFG, {"s"})
    assert not price_test(valuation(), critique, "100", CFG, {"s"})["passes"]


def test_reports_shaped_like_the_real_ones_still_reach_a_decision():
    """Every real review left its amounts empty and declared its gaps open. Six of six were blocked."""
    saved = valuation(
        [
            item(None, "legacy_awards") | {"worst_case_usd_per_share": None},
            item(None, "noncontrolling_interests"),
            item(None),
        ],
        legacy_awards=claim("unsupported_treatment"),
        noncontrolling_interests=claim("not_disclosed_in_inspected_sources"),
    )
    del saved["open_items"][0]["stress_usd_per_share"]  # Saved under the earlier field name.
    saved["normalization_review"]["unresolved_material_gaps"] = True
    critique = {"unresolved_material_gaps": True, "evidence_ids": ["s"]}
    # Saved research that called itself unresolved can never buy by itself...
    assert price_test(saved, critique, "100", CFG, {"s"})["stops"] == [
        "Research was saved as unresolved under the earlier rules"
    ]
    # ...but its numbers show whether fresh research is worth paying for.
    numbers = without_earlier_flags(saved, critique)
    cheap, dear = (price_test(*numbers, price, CFG, {"s"}) for price in ("100", "160"))
    assert cheap["limit"] == dear["limit"] == "144.50"
    assert cheap["passes"] and not dear["passes"] and not cheap["stops"]


def test_no_calculated_valuation_is_named_as_the_reason():
    uncalculated = valuation() | {"calculation_id": None}
    assert purchase_objections(uncalculated, CRITIQUE, "1", CFG, {"s"}) == [
        "Research has no calculated valuation"
    ]


def test_no_price_means_no_purchase():
    assert not price_test(valuation(), CRITIQUE, None, CFG, {"s"})["passes"]


def desk_for(price, limits=None, **portfolio):
    from trader.config import Security, Settings
    from trader.research_team import Budget, ResearchDesk

    context = {
        "symbol": "ACME",
        "portfolio": {"limits": limits or {}, **portfolio},
        "research_reference": {"price": price},
    }
    cfg = Settings(universe={name: Security(sector="Technology", cik="1") for name in ("ACME", "PEER")})
    return ResearchDesk(cfg, None, context, {"sources": []}, Budget(cfg), None)


def holding(symbol, value):
    return {"symbol": symbol, "qty": "1", "market_value": value}


@pytest.mark.parametrize(
    ("portfolio", "most"),
    [
        ({}, "19"),  # $2,000 per order, less 2% slack, at $100.
        ({"available_capital": "301"}, "3"),  # Cash, less the $1 fee buffer.
        ({"available_capital": "50"}, "0"),
        # Equity $100,000: one position may reach 10%, one sector 40%, both less 2% slack.
        ({"snapshot": {"account": {"equity": "100000"}, "positions": [holding("ACME", "9500")]}}, "3"),
        ({"snapshot": {"account": {"equity": "100000"}, "positions": [holding("PEER", "38900")]}}, "3"),
        (
            {
                "snapshot": {
                    "account": {"equity": "100000"},
                    "positions": [holding(f"S{i}", "100") for i in range(10)],
                }
            },
            "0",  # Ten names are held already; an eleventh would be refused.
        ),
    ],
)
def test_purchase_is_sized_to_the_room_the_portfolio_has(portfolio, most):
    desk = desk_for("100", {"max_order_usd": "2000"}, **portfolio)
    assert desk.most_shares("100") == dec(most)


def test_default_allowance_keeps_the_fingerprint_existing_records_are_bound_to():
    from trader.config import Settings
    from trader.paper_dispatch import fingerprint

    assert "unquantified_risk_allowance" not in Settings().model_dump(mode="json")
    changed = Settings(unquantified_risk_allowance=dec("0.08"))
    assert changed.model_dump(mode="json")["unquantified_risk_allowance"] == "0.08"
    assert fingerprint(changed) != fingerprint(Settings())


def test_code_does_not_plan_a_purchase_the_risk_check_would_refuse():
    desk = desk_for("100", {"max_order_usd": "2000"}, available_capital="50")
    decision = {"action": "WATCH", "why_now": "Scripted", "quantity": "0"}
    desk.code_purchase(decision, {"limit": "120.00"})
    assert decision["action"] == "WATCH"
    assert desk.budget.events[-1][0] == "code_purchase_refused"


def test_lead_is_told_the_most_it_may_pay():
    desk = desk_for("150")
    assert desk.price_test()["limit"] is None
    desk.sources = {"s": {}}
    desk.reports = {"valuation": valuation([item("10")]), "adversarial": CRITIQUE}
    assert desk.price_test()["limit"] == "161.50" and desk.price_test()["passes"]
    assert not desk.price_test("161.51")["passes"]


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


@pytest.mark.parametrize(
    "action,side,shown,sent",
    [
        ("BUY", "buy", "40", "4"),  # Real exchange quotes often show 40 shares; a tenth may be taken.
        ("ADD", "buy", "100", "9"),
        ("BUY", "buy", "1000", "9"),  # Plenty on display never raises the order above what was approved.
        ("BUY", "buy", "5", "9"),  # Less than one share fits: left alone for the risk check to refuse.
        ("BUY", "buy", None, "9"),
        ("SELL", "sell", "40", "9"),  # A sale must close the position, so it is never cut.
    ],
)
def test_purchase_is_cut_to_the_shares_on_display_never_raised(action, side, shown, sent):
    from types import SimpleNamespace

    from trader.risk import priced

    class Trade(SimpleNamespace):
        def model_copy(self, update):
            return Trade(**{**vars(self), **update})

    size = shown and dec(shown)
    quote = SimpleNamespace(bid=dec("99"), ask=dec("100"), ask_size=size, bid_size=size)
    trade = Trade(action=action, side=side, limit_price=dec("120"), quantity=dec("9"))
    assert priced(trade, quote, dec("0.005"), dec("0.10")).quantity == dec(sent)


def test_stock_costing_more_than_one_order_allows_is_watched():
    decision = {"action": "BUY", "quantity": "3", "limit_price": "2500"}
    desk_for("2500", {"max_order_usd": "2000"}).trim_order(decision)
    assert decision["action"] == "WATCH" and decision["quantity"] == "0"


@pytest.mark.parametrize("amount", ["$3.50", "1,200", "unknown", "-1"])
def test_an_amount_must_be_a_plain_number_and_says_so(amount):
    from pydantic import ValidationError

    from trader.claims import OpenItem

    with pytest.raises(ValidationError, match="plain nonnegative number"):
        OpenItem(issue="x", claim=None, stress_usd_per_share=amount, basis="x", evidence_ids=["s"])


def test_reports_saved_with_the_earlier_names_still_load():
    from trader.claims import OpenItem
    from trader.research_team import Critique

    old = {"issue": "x", "claim": None, "worst_case_usd_per_share": "2", "basis": "x", "evidence_ids": ["s"]}
    assert OpenItem.model_validate(old).stress_usd_per_share == "2"
    critique = Critique.model_validate(
        {
            "objections": [],
            "thesis_breakers": [],
            "unresolved_material_gaps": True,
            "conclusion": "x",
            "evidence_ids": ["s"],
        }
    )
    assert critique.thesis_broken is False and critique.value_reductions == []


def test_identical_stress_copied_by_critic_only_charged_once():
    original = item("10") | {"evidence_ids": ["s", "t"]}
    copy = original | {"stress_usd_per_share": "10.00", "evidence_ids": ["t", "s"]}
    additional = item("3") | {"basis": "Increment from ten to thirteen per share"}
    critique = CRITIQUE | {"value_reductions": [copy, additional]}
    test = price_test(valuation([original]), critique, "160", CFG, {"s", "t"})
    assert test["limit"] == "158.95"
    assert not test["passes"]
    assert [r["usd_per_share"] for r in test["deductions"]] == ["10", "3"]


def test_combined_downside_warning_before_margin_is_descriptive_only():
    from trader.purchase import stress_summary

    saved = valuation([item("110")])
    test = price_test(saved, CRITIQUE, "70", CFG, {"s"})
    assert not stress_summary(test, saved)["below_bear"]
    saved["open_items"].append(item("2") | {"issue": "Incremental tax"})
    test = price_test(saved, CRITIQUE, "70", CFG, {"s"})
    summary = stress_summary(test, saved)
    assert summary["below_bear"] and summary["remaining"] == "88"
    assert test["passes"] and test["limit"] == "74.80"


def test_cited_cost_changes_under_bear_assumptions():
    from trader.purchase import bear_comparisons

    inputs = {
        "years": 10,
        "discount_rate": "0.09",
        "growth_rates": ["0", "0.05", "0.10"],
        "terminal_multiples": ["10", "14", "18"],
        "financial_period_end": "2026-01-01",
        "financial_source_id": "s",
    }
    saved = valuation([item("10") | {"basis": "Extra tax per calculation-2."}])
    calculations = {
        "calculation-1": {"inputs": inputs, "base_value": "200", "bear_value": "90"},
        "calculation-2": {"inputs": dict(inputs), "base_value": "190", "bear_value": "86"},
    }
    assert bear_comparisons(saved, calculations) == [
        {"open_item": 1, "calculation_id": "calculation-2", "base_loss": "10", "bear_loss": "4"}
    ]
    calculations["calculation-2"]["inputs"]["years"] = 5
    assert bear_comparisons(saved, calculations) == []


WEIGHTED = Settings(scenario_weights={"downside": "0.25", "base": "0.50", "upside": "0.25"})


@pytest.mark.parametrize(
    "weights",
    [
        {"downside": "0.25", "base": "0.5", "upside": "0.249999"},
        {"downside": "-0.1", "base": "0.5", "upside": "0.6"},
        {"downside": "0", "base": "0.5", "upside": "0.5"},
        {"downside": "0.3", "base": "0.7"},
        {"downside": "NaN", "base": "0.5", "upside": "0.5"},
    ],
)
def test_invalid_probabilities_are_refused(weights):
    with pytest.raises(ValueError):
        Settings(scenario_weights=weights)


def test_weighted_price_uses_one_joint_downside_and_one_margin():
    from trader.paper_dispatch import fingerprint

    assert "scenario_weights" not in CFG.model_dump(mode="json")
    assert fingerprint(WEIGHTED) != fingerprint(CFG)
    assert Settings.model_validate(WEIGHTED.model_dump(mode="json")) == WEIGHTED
    value = valuation([item("120")])
    test = price_test(value, CRITIQUE, "157.25", WEIGHTED, {"s"})
    assert test["scenarios"]["values"] == {"downside": "80", "base": "200", "upside": "260"}
    assert dec(test["scenarios"]["expected_value"]) == 185
    assert test["limit"] == "157.25" and test["passes"]
    assert purchase_objections(value, CRITIQUE, "157.26", WEIGHTED, {"s"})
    assert price_test(value, CRITIQUE, "157.25", CFG, {"s"})["limit"] == "68.00"
    assert not price_test(value, CRITIQUE | {"thesis_broken": True}, "1", WEIGHTED, {"s"})["passes"]


def test_weighted_bear_is_a_ceiling_and_reserve_applies_to_each_case():
    test = price_test(valuation([item(None)]), CRITIQUE, "1", WEIGHTED, {"s"})
    assert test["scenarios"]["values"] == {"downside": "80.00", "base": "190.00", "upside": "250.00"}
    test = price_test(valuation([item("210")]), CRITIQUE, "1", WEIGHTED, {"s"})
    assert dec(test["scenarios"]["values"]["downside"]) == 0


@pytest.mark.parametrize("bull", [None, "NaN", "100", "Infinity"])
def test_weighting_needs_ordered_complete_equity_values(bull):
    test = price_test(valuation() | {"bull_value": bull}, CRITIQUE, "1", WEIGHTED, {"s"})
    assert test["stops"] and not test["passes"] and test["limit"] is None

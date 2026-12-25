"""Rules for the code-built starting valuation."""

from datetime import UTC, datetime

import pytest

from trader.evidence import retained_facts
from trader.models import dec
from trader.valuation_baseline import (
    filing_sections,
    growth_rates,
    price_check,
    required_growth,
    starting_requests,
)

CUTOFF = datetime(2026, 12, 16, tzinfo=UTC)
ACCESSION = "0000000001-26-000001"


def annual(value, year=2025):
    return {
        "start": f"{year}-01-01",
        "end": f"{year}-12-31",
        "filed": f"{year + 1}-02-01",
        "form": "10-K",
        "accn": ACCESSION,
        "val": value,
    }


def source(**values):
    facts = {
        "Revenues": {"USD": [annual(v, 2022 + i) for i, v in enumerate((1000, 1100, 1210, 1331))]},
        "NetCashProvidedByUsedInOperatingActivities": {"USD": [annual(values.get("cash", 300))]},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"USD": [annual(values.get("capex", 100))]},
        "ShareBasedCompensation": {"USD": [annual(20)]},
        "Depreciation": {"USD": [annual(values.get("depreciation", 60))]},
        "WeightedAverageNumberOfDilutedSharesOutstanding": {"shares": [annual(10)]},
    }
    return {"id": "sec", "content": {"facts": facts}}


def test_quarterly_filings_cannot_push_out_annual_facts():
    quarters = [
        {
            "start": "2026-01-01",
            "end": "2026-09-30",
            "filed": f"2027-{month:02}-01",
            "form": "10-Q",
            "val": month,
        }
        for month in range(1, 13)
    ]
    kept = retained_facts([annual(1, 2024), annual(2), *quarters])
    assert {r["val"] for r in kept if r["form"] == "10-K"} == {1, 2}
    assert sum(r["form"] == "10-Q" for r in kept) == 12


def test_one_strong_year_is_not_a_growth_trend():
    history = {f"{y}-12-31": {"Revenues": annual(v, y)} for y, v in ((2024, 100), (2025, 150))}
    assert growth_rates(history) is None


def test_skipped_years_are_not_read_as_consecutive_growth():
    years = ((2018, 100), (2023, 200), (2024, 210), (2025, 220))
    assert growth_rates({f"{y}-12-31": {"Revenues": annual(v, y)} for y, v in years}) is None


def test_old_annual_facts_are_refused():
    plan = starting_requests(source(), datetime(2027, 6, 1, tzinfo=UTC), {})
    assert not plan["available"] and "too old" in plan["reason"]


def test_replacement_spending_cannot_also_fund_fast_growth():
    plan = starting_requests(source(), CUTOFF, {})
    reported, replacement = (r["inputs"]["growth_rates"] for r in plan["requests"])
    assert reported[1] == "0.1000" and replacement[1] == "0.0500"


def test_low_spending_is_not_given_the_favorable_case():
    plan = starting_requests(source(capex=40), CUTOFF, {})
    assert plan["requests"][1]["inputs"]["growth_rates"][1] == "0.1000"


def test_negative_owner_cash_is_listed_not_valued():
    plan = starting_requests(source(cash=100), CUTOFF, {})
    assert [r["label"] for r in plan["requests"]] == ["capital spending equal to depreciation"]
    assert plan["not_valued"][0]["owner_cash_flow_usd"] == "-20"
    assert not starting_requests(source(cash=50), CUTOFF, {})["available"]


def test_contents_page_is_not_mistaken_for_the_statement():
    contents = (
        "Consolidated Statements of Cash Flows 36 Notes 37 "
        + "depreciation investing financing net income. " * 3
    )
    statement = "Consolidated Statements of Cash Flows Net income $ 9,000 Depreciation 2,000 Investing (3,000) Financing (4,000)"
    text = contents + "filler " * 1500 + statement
    start, passage = filing_sections(text)["cash_flow_statement"]
    assert start > len(contents) and "9,000" in passage


def saved(bear, base, bull):
    return {
        "bear_value": bear,
        "base_value": base,
        "bull_value": bull,
        "inputs": {
            "cash_flow_per_share": "5",
            "discount_rate": ".09",
            "years": 10,
            "growth_rates": ["0", ".05", ".1"],
            "terminal_multiples": ["14", "17", "19"],
        },
    }


@pytest.mark.parametrize(
    ("price", "status"),
    [
        ("200", "price_above_every_tested_value"),
        ("120", "price_above_every_base_value"),
        ("90", "depends_on_the_chosen_case"),
        ("70", "price_at_or_below_every_base_value"),
    ],
)
def test_price_is_compared_with_every_saved_value(price, status):
    values = {"a": saved("50", "80", "110"), "b": saved("60", "100", "150")}
    assert price_check(values, price)["status"] == status


def test_required_growth_is_bounded():
    inputs = saved("1", "2", "3")["inputs"]
    assert 0 < float(required_growth(inputs, "17", 100)) < 0.1
    assert required_growth(inputs, "17", 10**9) is None


def evidence(**values):
    facts = source(**values)
    facts["source"] = "SEC EDGAR"
    facts["content"]["filings"] = []
    return {"symbol": "ACME", "sources": [facts]}


def test_free_estimate_uses_the_higher_case_so_only_expensive_stocks_are_skipped():
    from trader.config import Settings
    from trader.research_team import free_estimate

    estimate = free_estimate(Settings(), None, evidence(), dec("200"), CUTOFF)
    assert estimate["available"] and estimate["price"] == "200"
    assert dec(estimate["value_to_price"]) == (dec(estimate["base_value"]) / 200).quantize(dec("0.01"))
    assert not free_estimate(Settings(), None, evidence(cash=50), dec("200"), CUTOFF)["available"]


def test_recent_dilution_uses_quarter_and_year_to_date_and_ignores_future_cover():
    from trader.valuation_baseline import SHARES, share_base

    company = source()
    facts = company["content"]["facts"]
    quarter = annual(8) | {"start": "2026-07-01", "end": "2026-09-30", "filed": "2026-10-30", "form": "10-Q"}
    ytd = quarter | {"start": "2026-01-01", "val": 9}
    facts[SHARES]["shares"].extend([quarter, ytd])
    cover = quarter | {"end": "2026-10-20", "val": 7}
    facts["EntityCommonStockSharesOutstanding"] = {
        "shares": [cover, cover | {"filed": "2026-12-16", "val": 19}]
    }
    assert share_base(company, "2025-12-31", CUTOFF)[:2] == (9, "2026-10-20")
    cover["val"] = 11
    assert share_base(company, "2025-12-31", CUTOFF)[0] == 11
    cover["val"] = 7
    facts[SHARES]["shares"].append(quarter | {"val": 6})
    assert share_base(company, "2025-12-31", CUTOFF)[0] == 10


def test_only_unambiguous_dated_commitments_become_finite_cash():
    from trader.valuation_baseline import investment_schedule

    text = (
        "Future commitments by fiscal year as of October 25, 2026, were as follows: "
        "Remainder of 2027 2028 2029 2030 2031 2032 and thereafter Total (In billions) "
        "Supply 2 1 1 1 1 1 7 Equity investments 5 11 2 2 — — 20 Capital expenditures 6"
    )
    assert investment_schedule(text, CUTOFF) == [
        (1, 2027, "-5000000000"),
        (2, 2028, "-11000000000"),
        (3, 2029, "-2000000000"),
        (4, 2030, "-2000000000"),
    ]
    for invalid in ["5 11 2 2 — — 21", "5 11 2 2 — 1 21", "5 11 2 — — 20"]:
        assert not investment_schedule(text.replace("5 11 2 2 — — 20", invalid), CUTOFF)
    assert not investment_schedule(text.replace("2029", "2030"), CUTOFF)
    assert not investment_schedule(text.replace("billions", "unknown"), CUTOFF)
    assert not investment_schedule(text, datetime(2027, 6, 1, tzinfo=UTC))

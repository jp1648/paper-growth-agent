"""A free first estimate of value from SEC filings, used to choose what deserves paid research."""

from datetime import date, timedelta

from .financials import MissingAnnualFact, annual_facts, valuation_components
from .models import dec

OPERATING_CASH = "NetCashProvidedByUsedInOperatingActivities"
CAPITAL_SPENDING = ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets")
STOCK_PAY = ("ShareBasedCompensation", "AllocatedShareBasedCompensationExpense")
REVENUE = ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues")
SHARES = "WeightedAverageNumberOfDilutedSharesOutstanding"

# The same plain assumptions for every company, so results are comparable and cannot be tuned per stock.
DISCOUNT_RATE = dec("0.09")
YEARS = 5
MAX_GROWTH = dec("0.15")
CASES = {  # case: (share of past revenue growth that continues, multiple of final-year cash)
    "bear": (dec("0"), dec("12")),
    "base": (dec("0.75"), dec("18")),
    "bull": (dec("1"), dec("24")),
}
MAX_YIELD = dec("0.15")  # Above this, suspect debt, a share split or a one-off before a bargain.
MAX_AGE = timedelta(days=500)


def is_annual(record):
    if record.get("form") not in {"10-K", "10-K/A"} or not record.get("start") or not record.get("end"):
        return False
    return 350 <= (date.fromisoformat(record["end"]) - date.fromisoformat(record["start"])).days <= 380


def annual_values(facts, tags, unit="USD"):
    """Latest reported value for each fiscal year end, from the first tag that has the newest year."""
    best = {}
    for tag in tags:
        values = {}
        for record in sorted(facts.get(tag, {}).get(unit, []), key=lambda r: r.get("filed", "")):
            if is_annual(record):
                values[record["end"]] = dec(record["val"])
        if values and (not best or max(values) > max(best)):
            best = values
    return best


def revenue_growth(facts, period_end):
    """Compound yearly growth over the two or three years before period_end, or zero if unknown."""
    values = annual_values(facts, REVENUE)
    end = date.fromisoformat(period_end)
    earlier = {
        round((end - date.fromisoformat(day)).days / 365): value
        for day, value in values.items()
        if 700 <= (end - date.fromisoformat(day)).days <= 1110 and value > 0
    }
    if period_end not in values or not earlier:
        return dec(0)
    years = max(earlier)
    return (values[period_end] / earlier[years]) ** (dec(1) / years) - 1


def baseline_valuation(source, price, at):
    """Value a share from its last annual report, or say why that cannot be done safely.

    Owner cash is operating cash less capital spending and stock pay. This ranks
    companies and gives research a starting point. It is never enough to buy on.
    """

    def unavailable(reason):
        return {"available": False, "reason": reason}

    facts, price = source["content"]["facts"], dec(price)
    years = annual_values(facts, (OPERATING_CASH,))
    if not years or at.date() - date.fromisoformat(max(years)) > MAX_AGE:
        return unavailable("No recent annual operating cash flow")
    period_end = max(years)
    spending_tag = next((t for t in CAPITAL_SPENDING if period_end in annual_values(facts, (t,))), None)
    pay_tag = next((t for t in STOCK_PAY if period_end in annual_values(facts, (t,))), None)
    if spending_tag is None:
        return unavailable("No matching annual capital spending")
    if pay_tag is None:
        return unavailable("No matching annual stock compensation")
    try:
        selected = annual_facts(
            source,
            period_end,
            at,
            ((OPERATING_CASH, "USD"), (spending_tag, "USD"), (pay_tag, "USD"), (SHARES, "shares")),
        )
    except (MissingAnnualFact, ValueError) as error:
        return unavailable(str(error))
    cash, spending, pay, shares = (dec(record["val"]) for record in selected.values())
    outstanding = facts.get("EntityCommonStockSharesOutstanding", {}).get("shares", [])
    if outstanding:
        latest = dec(max(outstanding, key=lambda r: r["end"])["val"])
        if not shares / 2 <= latest <= shares * 2:
            return unavailable("Latest share count differs from the annual report; check for a split")
    owner_cash = cash - spending - pay
    if owner_cash <= 0:
        return unavailable("Operating cash does not exceed capital spending and stock pay")
    per_share = (owner_cash / shares).quantize(dec("0.000001"))
    if per_share / price > MAX_YIELD:
        return unavailable("Looks implausibly cheap; check debt, share count and one-off cash")
    growth = revenue_growth(facts, period_end)
    usable = max(dec(0), min(growth, MAX_GROWTH))
    inputs = {"cash_flow_per_share": str(per_share), "discount_rate": str(DISCOUNT_RATE), "years": YEARS}
    values = {}
    for case, (share, multiple) in CASES.items():
        annual, terminal_unit = valuation_components(inputs, usable * share)
        values[case + "_value"] = str((annual + terminal_unit * multiple).quantize(dec("0.01")))
    return {
        "available": True,
        "source_id": source["id"],
        "period_end": period_end,
        "owner_cash_per_share": str(per_share),
        "formula": "(operating cash flow - capital spending - stock pay) / diluted shares",
        "inputs_usd": {tag: str(record["val"]) for tag, record in selected.items()},
        "revenue_growth": str(growth.quantize(dec("0.0001"))),
        "assumptions": {
            "discount_rate": str(DISCOUNT_RATE),
            "years": YEARS,
            "cases": {
                case: {"growth": str(usable * s), "multiple": str(m)} for case, (s, m) in CASES.items()
            },
        },
        **values,
        "price": str(price),
        "value_to_price": str((dec(values["base_value"]) / price).quantize(dec("0.01"))),
    }
